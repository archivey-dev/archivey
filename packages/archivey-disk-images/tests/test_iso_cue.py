"""CD images described by a ``.cue`` sheet (``archivey_disk_images/cue_sheet.py``).

Single-session discs are built with pycdlib and turned into raw sectors. Multisession
and Enhanced CD discs need images whose addresses start past an earlier session, which
``xorriso -as mkisofs -C`` writes; those tests skip without it (CI installs it).
"""

from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path

import pytest
from archivey_disk_images import ISO, cue_sheet
from archivey_disk_images.cue_sheet import parse_cue

from archivey import (
    CorruptionError,
    DiagnosticCode,
    TruncatedError,
    UnsupportedFeatureError,
    open_archive,
)
from tests.conftest import requires, requires_binary
from tests.iso_util import (
    CUE_PAYLOAD as _PAYLOAD,
    cue_iso as _plain_iso,
    raw_sector as _sector,
    to_raw,
)


def _msf(frames: int) -> str:
    return f"{frames // 4500:02d}:{frames // 75 % 60:02d}:{frames % 75:02d}"


def _contents(path: Path) -> dict[str, bytes]:
    with open_archive(path) as archive:
        assert archive.format == ISO
        assert archive.diagnostics.retained == ()
        return {m.name: archive.read(m) for m in archive.members() if m.is_file}


def _audio(sectors: int) -> bytes:
    return os.urandom(2352 * sectors)  # noise: never a sector sync


# --- parsing -----------------------------------------------------------------------


def test_parse_reads_files_tracks_sessions_and_pregaps() -> None:
    files = parse_cue(
        'REM GENRE Game\nREM SESSION 01\nFILE "Disc (Track 1).bin" BINARY\n'
        "  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n"
        'FILE "Disc (Track 2).bin" BINARY\n  TRACK 02 AUDIO\n    PREGAP 00:02:00\n'
        "    INDEX 01 00:00:00\nREM SESSION 02\nFILE t3.bin BINARY\n"
        "  TRACK 03 MODE1/2048\n    INDEX 00 00:00:00\n    INDEX 01 00:02:10\n"
    )
    assert [f.name for f in files] == [
        "Disc (Track 1).bin",
        "Disc (Track 2).bin",
        "t3.bin",
    ]
    track2 = files[1].tracks[0]
    assert (track2.mode, track2.pregap, track2.session) == ("AUDIO", 150, 1)
    track3 = files[2].tracks[0]
    assert (track3.session, track3.index0, track3.index1) == (2, 0, 160)


@pytest.mark.parametrize(
    ("text", "error", "match"),
    [
        ("TRACK 01 MODE1/2352\n", CorruptionError, "bad TRACK"),
        ('FILE "a.bin" BINARY\n  TRACK 01 MODE1/2352\n', CorruptionError, "INDEX 01"),
        (
            'FILE "a.bin" BINARY\n  TRACK 01 MODE1/2352\n  INDEX 01 00:61:00\n',
            CorruptionError,
            "bad time",
        ),
        (
            'FILE "a.bin" BINARY\n  TRACK 01 MODE9/2352\n  INDEX 01 00:00:00\n',
            UnsupportedFeatureError,
            "MODE9",
        ),
        ("REM nothing\n", CorruptionError, "no tracks"),
        ("REM SESSION 0\n", CorruptionError, "bad REM SESSION"),
        ("REM SESSION 100\n", CorruptionError, "bad REM SESSION"),
        # More digits than ``int()`` takes.
        pytest.param(
            "REM SESSION " + "9" * 5000,
            CorruptionError,
            "bad REM SESSION",
            id="session-5000-digits",
        ),
        pytest.param(
            f'FILE "a.bin" BINARY\n  TRACK {"9" * 5000} MODE1/2352\n',
            CorruptionError,
            "bad TRACK",
            id="track-5000-digits",
        ),
        pytest.param(
            f'FILE "a.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX {"9" * 5000} 00:00:00\n',
            CorruptionError,
            "bad INDEX",
            id="index-5000-digits",
        ),
    ],
)
def test_parse_refuses_a_bad_sheet(
    text: str, error: type[Exception], match: str
) -> None:
    with pytest.raises(error, match=match):
        parse_cue(text)


def test_parse_splits_an_unquoted_name_from_its_type_at_a_tab() -> None:
    files = parse_cue(
        "FILE t.bin\tBINARY\n  TRACK 01 MODE1/2352\n  INDEX 01 00:00:00\n"
    )
    assert files[0].name == "t.bin"


def test_parse_refuses_more_than_99_tracks() -> None:
    body = "".join(
        f"  TRACK {n:02d} AUDIO\n    INDEX 01 00:00:00\n" for n in range(100)
    )
    with pytest.raises(CorruptionError, match="99 tracks"):
        parse_cue('FILE "a.bin" BINARY\n' + body)


@pytest.mark.parametrize(
    "text",
    [
        # A FILE with no TRACK, then one that has a track.
        (
            'FILE "a.bin" BINARY\nFILE "b.bin" BINARY\n  TRACK 01 MODE1/2352\n'
            "    INDEX 01 00:00:00\n"
        ),
        # A FILE with no TRACK at the end of the sheet.
        (
            'FILE "a.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
            'FILE "b.bin" BINARY\n'
        ),
    ],
    ids=["before-a-file", "at-the-end"],
)
def test_parse_refuses_a_file_with_no_track(text: str) -> None:
    with pytest.raises(CorruptionError, match="no TRACK"):
        parse_cue(text)


@pytest.mark.parametrize(
    "numbers",
    [(1, 1), (2, 1), (1, 3, 2)],
    ids=["repeated", "decreasing", "decreasing-later"],
)
def test_parse_refuses_track_numbers_that_do_not_increase(
    numbers: tuple[int, ...],
) -> None:
    # Tracks are found by number, so a repeated number would make the choice of
    # session depend on how the sheet numbers its tracks.
    body = "".join(
        f'FILE "t{n}.bin" BINARY\n  TRACK {n:02d} MODE1/2048\n    INDEX 01 00:00:00\n'
        for n in numbers
    )
    with pytest.raises(CorruptionError, match="must increase"):
        parse_cue(body)


def test_parse_reads_numbers_with_any_count_of_leading_zeros() -> None:
    """``int()`` counts them toward its limit of 4,300 digits."""
    zeros = "0" * 5000
    (sheet_file,) = parse_cue(
        f'REM SESSION {zeros}2\nFILE "a.bin" BINARY\n  TRACK {zeros}3 MODE1/2352\n'
        f"    INDEX {zeros} 00:00:00\n    INDEX {zeros}1 00:02:00\n"
    )
    (track,) = sheet_file.tracks
    assert (track.number, track.session) == (3, 2)
    assert (track.index0, track.index1) == (0, 150)
    with pytest.raises(CorruptionError, match="bad REM SESSION"):
        parse_cue(f"REM SESSION {zeros}\n")


def test_parse_reads_track_numbers_that_skip() -> None:
    files = parse_cue(
        'FILE "a.bin" BINARY\n  TRACK 02 MODE1/2048\n    INDEX 01 00:00:00\n'
        "  TRACK 05 AUDIO\n    INDEX 01 00:01:00\n"
    )
    assert [t.number for t in files[0].tracks] == [2, 5]


def _count_track_files(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The path of each track file the cue reader opens, as it opens it."""
    opened: list[Path] = []
    real = cue_sheet._TrackFile.__init__

    def counting(self: cue_sheet._TrackFile, path: Path) -> None:
        opened.append(path)
        real(self, path)

    monkeypatch.setattr(cue_sheet._TrackFile, "__init__", counting)
    return opened


def test_a_sheet_of_file_lines_opens_no_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A sheet of bare FILE lines is refused before any track file is opened;
    # otherwise a 64 KiB sheet could hold about 5 000 descriptors.
    (tmp_path / "x.bin").write_bytes(b"\0" * 2352)
    cue = tmp_path / "a.cue"
    # Bytes, not text: Windows text mode would write CRLF and take the sheet over the
    # 64 KiB cap, which refuses it before the FILE lines are read.
    sheet = b"FILE x.bin B\n" * 5000 + b"  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n"
    assert len(sheet) <= cue_sheet.MAX_CUE_SIZE
    cue.write_bytes(sheet)
    opened = _count_track_files(monkeypatch)
    with pytest.raises(CorruptionError, match="no TRACK"):
        open_archive(cue)
    assert opened == []


@requires("pycdlib")
def test_a_file_named_twice_is_opened_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = to_raw(_plain_iso())
    (tmp_path / "disc.bin").write_bytes(data)
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        'FILE "DISC.BIN" BINARY\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n'
    )
    opened = _count_track_files(monkeypatch)
    assert _contents(cue)["big.dat"] == _PAYLOAD
    # One handle, whichever spelling opened it: on a case-folding volume the exact
    # name "DISC.BIN" exists too.
    assert len(opened) == 1


@requires("pycdlib")
@pytest.mark.parametrize("link", ["symlink", "hard link"])
def test_a_file_named_through_a_link_is_opened_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, link: str
) -> None:
    (tmp_path / "disc.bin").write_bytes(to_raw(_plain_iso()))
    try:
        if link == "symlink":
            (tmp_path / "alias.bin").symlink_to(tmp_path / "disc.bin")
        else:
            os.link(tmp_path / "disc.bin", tmp_path / "alias.bin")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot make a {link} here: {exc}")
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        'FILE "alias.bin" BINARY\n  TRACK 02 AUDIO\n    INDEX 01 00:00:00\n'
    )
    opened = _count_track_files(monkeypatch)
    assert _contents(cue)["big.dat"] == _PAYLOAD
    assert opened == [tmp_path / "disc.bin"]


# --- single session ------------------------------------------------------------------


@requires("pycdlib")
@pytest.mark.parametrize(
    ("mode", "convert"),
    [
        ("MODE1/2352", lambda iso: to_raw(iso, mode=1)),
        ("MODE2/2352", lambda iso: to_raw(iso, mode=2)),
        ("MODE1/2048", lambda iso: iso),
    ],
)
def test_a_single_track_sheet_reads_like_the_iso(
    mode: str, convert: object, tmp_path: Path
) -> None:
    iso = _plain_iso()
    (tmp_path / "plain.iso").write_bytes(iso)
    (tmp_path / "disc.bin").write_bytes(convert(iso))  # type: ignore[operator]
    cue = tmp_path / "disc.cue"
    cue.write_text(
        f'FILE "disc.bin" BINARY\n  TRACK 01 {mode}\n    INDEX 01 00:00:00\n'
    )
    assert _contents(cue) == _contents(tmp_path / "plain.iso")


@requires("pycdlib")
def test_a_mixed_mode_disc_reads_its_data_track(tmp_path: Path) -> None:
    data = to_raw(_plain_iso())
    sectors = len(data) // 2352
    (tmp_path / "game.bin").write_bytes(data + _audio(300))
    cue = tmp_path / "game.cue"
    cue.write_text(
        'FILE "game.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        f"  TRACK 02 AUDIO\n    INDEX 00 {_msf(sectors)}\n"
        f"    INDEX 01 {_msf(sectors + 150)}\n"
    )
    assert _contents(cue)["big.dat"] == _PAYLOAD
    # The .bin opened by itself finds the sheet beside it.
    assert _contents(tmp_path / "game.bin")["a.txt"] == b"hello\n"


@requires("pycdlib")
@pytest.mark.parametrize("sheet", [True, False], ids=["cue", "raw"])
def test_a_disc_whose_volume_space_is_larger_than_its_track_is_silent(
    sheet: bool, tmp_path: Path
) -> None:
    """Only a plain image is checked for a cut: a data track's volume may count the
    whole disc. Without ``_report_cut``'s ``CookedSource``/``DiscSource`` guard both
    cases report ``ARCHIVE_EOF_MARKER_MISSING``."""
    iso = bytearray(_plain_iso())
    at = 16 * 2048 + 80  # the primary volume descriptor's volume space size
    space = int.from_bytes(iso[at : at + 4], "little") + 151
    iso[at : at + 8] = space.to_bytes(4, "little") + space.to_bytes(4, "big")
    (tmp_path / "disc.bin").write_bytes(to_raw(bytes(iso)))
    path = tmp_path / "disc.bin"
    if sheet:
        path = tmp_path / "disc.cue"
        path.write_text(
            'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        )
    assert _contents(path)["big.dat"] == _PAYLOAD


@requires("pycdlib")
def test_data_past_the_volume_in_its_track_is_trailing_data(tmp_path: Path) -> None:
    (tmp_path / "disc.bin").write_bytes(to_raw(_plain_iso() + b"\x01" * 2048))
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    with open_archive(cue) as archive:
        codes = [d.code for d in archive.diagnostics.retained]
    assert codes == [DiagnosticCode.ARCHIVE_TRAILING_DATA]


@requires("pycdlib")
def test_a_form2_postgap_after_the_volume_is_not_read(tmp_path: Path) -> None:
    # A Mode 2 mixed-mode disc: the data track ends in a two-second Form 2 postgap,
    # then the audio. The trailing-data scan stops at the postgap, as without the .cue.
    data = to_raw(_plain_iso(), mode=2)
    sectors = len(data) // 2352
    postgap = b"".join(_sector(sectors + i, mode=2, form2=True) for i in range(150))
    (tmp_path / "game.bin").write_bytes(data + postgap + _audio(100))
    cue = tmp_path / "game.cue"
    cue.write_text(
        'FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n'
        f"  TRACK 02 AUDIO\n    INDEX 00 {_msf(sectors + 150)}\n"
        f"    INDEX 01 {_msf(sectors + 300)}\n"
    )
    assert _contents(cue)["big.dat"] == _PAYLOAD
    assert _contents(tmp_path / "game.bin")["a.txt"] == b"hello\n"


@requires("pycdlib")
def test_run_out_sectors_at_the_end_of_the_track_are_not_read(tmp_path: Path) -> None:
    (tmp_path / "disc.bin").write_bytes(to_raw(_plain_iso()) + b"\0" * 2352 * 2)
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    assert _contents(cue)["a.txt"] == b"hello\n"


@requires("pycdlib")
def test_a_track_file_is_found_without_case(tmp_path: Path) -> None:
    (tmp_path / "disc.bin").write_bytes(to_raw(_plain_iso()))
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "DISC.BIN" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    assert _contents(cue)["a.txt"] == b"hello\n"
    assert _contents(tmp_path / "disc.bin")["a.txt"] == b"hello\n"


@requires("pycdlib")
@pytest.mark.parametrize(
    ("stem", "prefix"),
    [("disc", "\ufeff"), ("café", "")],
    ids=["bom", "non-ascii-name"],
)
def test_a_bin_finds_its_sheet_in_utf8(stem: str, prefix: str, tmp_path: Path) -> None:
    from archivey_disk_images.iso import _cue_for

    (tmp_path / f"{stem}.bin").write_bytes(to_raw(_plain_iso()))
    cue = tmp_path / f"{stem}.cue"
    cue.write_bytes(
        (
            f'{prefix}FILE "{stem}.bin" BINARY\n  TRACK 01 MODE1/2352\n'
            "    INDEX 01 00:00:00\n"
        ).encode()
    )
    assert _cue_for(tmp_path / f"{stem}.bin", True) == cue


@requires("pycdlib")
def test_a_symlinked_track_file_is_followed(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x.bin").write_bytes(to_raw(_plain_iso()))
    (tmp_path / "disc.bin").symlink_to(elsewhere / "x.bin")
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    assert _contents(cue)["a.txt"] == b"hello\n"


def test_a_dangling_symlink_track_file_is_truncation(tmp_path: Path) -> None:
    (tmp_path / "x.bin").symlink_to(tmp_path / "nonexistent.bin")
    cue = tmp_path / "d.cue"
    cue.write_text(
        'FILE "x.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    with pytest.raises(TruncatedError, match="x.bin.*, which is not beside it"):
        open_archive(cue)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFOs")
def test_a_fifo_track_file_is_refused_without_blocking(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "f.bin")
    cue = tmp_path / "f.cue"
    cue.write_text(
        'FILE "f.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    with pytest.raises(UnsupportedFeatureError, match="not a regular file"):
        open_archive(cue)


# --- refusals -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["../disc.bin", "sub/disc.bin", "/etc/passwd", ".."])
def test_a_file_outside_the_sheets_directory_is_refused(
    name: str, tmp_path: Path
) -> None:
    cue = tmp_path / "disc.cue"
    cue.write_text(
        f'FILE "{name}" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    with pytest.raises(UnsupportedFeatureError, match="only a file beside the sheet"):
        open_archive(cue)


def test_a_missing_track_file_is_truncation(tmp_path: Path) -> None:
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "gone.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    with pytest.raises(TruncatedError, match="gone.bin.*, which is not beside it"):
        open_archive(cue)


@pytest.mark.parametrize("held", [0, 100])
def test_a_data_track_with_no_sector_is_truncation(tmp_path: Path, held: int) -> None:
    """The sheet names a data track, so an empty or short file is not an audio CD."""
    (tmp_path / "cd.bin").write_bytes(bytes(held))
    cue = tmp_path / "cd.cue"
    cue.write_text(
        'FILE "cd.bin" BINARY\n  TRACK 01 MODE1/2048\n    INDEX 01 00:00:00\n'
    )
    with pytest.raises(TruncatedError, match="data track 1 has no whole sector in"):
        open_archive(cue)


def test_an_audio_cd_has_no_filesystem(tmp_path: Path) -> None:
    (tmp_path / "cd.bin").write_bytes(_audio(10))
    cue = tmp_path / "cd.cue"
    cue.write_text('FILE "cd.bin" BINARY\n  TRACK 01 AUDIO\n    INDEX 01 00:00:00\n')
    with pytest.raises(UnsupportedFeatureError, match="no data track"):
        open_archive(cue)


@pytest.mark.parametrize("mode", ["MODE2/2336", "CDI/2352"])
def test_a_disc_of_unreadable_data_tracks_is_not_called_an_audio_cd(
    tmp_path: Path, mode: str
) -> None:
    (tmp_path / "cd.bin").write_bytes(bytes(2352 * 336))
    cue = tmp_path / "cd.cue"
    cue.write_text(f'FILE "cd.bin" BINARY\n  TRACK 01 {mode}\n    INDEX 01 00:00:00\n')
    with pytest.raises(UnsupportedFeatureError, match=mode) as caught:
        open_archive(cue)
    assert "audio" not in str(caught.value)


def test_an_oversized_sheet_is_refused(tmp_path: Path) -> None:
    cue = tmp_path / "big.cue"
    cue.write_text("REM " + "x" * 70_000 + "\n")
    with pytest.raises(UnsupportedFeatureError, match="not a .cue sheet"):
        open_archive(cue)


# --- multisession and Enhanced CD (xorriso) ------------------------------------------


def _xorriso(out: Path, tree: Path, *args: str) -> bytes:
    subprocess.run(
        [
            "xorriso",
            "-as",
            "mkisofs",
            "-quiet",
            "-R",
            "-J",
            *args,
            "-o",
            str(out),
            str(tree),
        ],
        check=True,
        capture_output=True,
    )
    return out.read_bytes()


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    root.mkdir()
    for name, data in files.items():
        (root / name).write_bytes(data)
    return root


def _two_sessions(tmp_path: Path, gap: int) -> Path:
    old = os.urandom(50_000)
    first = _xorriso(
        tmp_path / "a.iso",
        _tree(tmp_path / "s1", {"one.txt": b"one\n", "old.bin": old}),
    )
    start = len(first) // 2048 + gap
    second = _xorriso(
        tmp_path / "b.iso",
        _tree(tmp_path / "s2", {"two.txt": b"two\n"}),
        "-C",
        f"0,{start}",
        "-M",
        str(tmp_path / "a.iso"),
    )
    (tmp_path / "t1.bin").write_bytes(to_raw(first))
    (tmp_path / "t2.bin").write_bytes(to_raw(second))
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'REM SESSION 01\nFILE "t1.bin" BINARY\n  TRACK 01 MODE1/2352\n'
        '    INDEX 01 00:00:00\nREM SESSION 02\nFILE "t2.bin" BINARY\n'
        "  TRACK 02 MODE1/2352\n    INDEX 01 00:00:00\n"
    )
    (tmp_path / "old.expected").write_bytes(old)
    return cue


@requires_binary("xorriso")
@pytest.mark.parametrize(
    "gap",
    [
        pytest.param(11_400, id="standard-gap"),
        # A recorder that left another gap: found by the root directory's own address.
        pytest.param(11_250, id="other-gap"),
    ],
)
def test_a_multisession_disc_reads_its_last_session(gap: int, tmp_path: Path) -> None:
    cue = _two_sessions(tmp_path, gap)
    contents = _contents(cue)
    # Session 2's tree lists the file session 1 wrote, read from track 1.
    assert contents == {
        "one.txt": b"one\n",
        "two.txt": b"two\n",
        "old.bin": (tmp_path / "old.expected").read_bytes(),
    }


@requires_binary("xorriso")
def test_an_enhanced_cd_reads_the_data_session(tmp_path: Path) -> None:
    audio_sectors = 300
    data = _xorriso(
        tmp_path / "e.iso",
        _tree(tmp_path / "s", {"extra.txt": b"bonus\n"}),
        "-C",
        f"0,{audio_sectors + 11_400}",
    )
    (tmp_path / "audio.bin").write_bytes(_audio(audio_sectors))
    (tmp_path / "data.bin").write_bytes(to_raw(data))
    cue = tmp_path / "cdextra.cue"
    cue.write_text(
        'REM SESSION 01\nFILE "audio.bin" BINARY\n  TRACK 01 AUDIO\n'
        '    INDEX 01 00:00:00\nREM SESSION 02\nFILE "data.bin" BINARY\n'
        "  TRACK 02 MODE1/2352\n    INDEX 01 00:00:00\n"
    )
    assert _contents(cue) == {"extra.txt": b"bonus\n"}


def test_a_sheet_is_detected_by_its_name(tmp_path: Path) -> None:
    from archivey import detect_format

    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    info = detect_format(cue)
    assert (info.format, info.detected_by) == (ISO, "extension")


def _iso_with(name: str, data: bytes) -> bytes:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3)
    iso.add_fp(io.BytesIO(data), len(data), f"/{name};1")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


@requires("pycdlib")
def test_a_bin_read_without_its_sheet_reports_the_session_it_does_not_read(
    tmp_path: Path,
) -> None:
    # Two data sessions in one .bin. From a path the sheet beside it is used, and the
    # last session is listed. From a file object there is no sheet: the first track
    # is listed, and the other volume after it is reported, so the caller learns that
    # the two readings differ.
    first = to_raw(_iso_with("OLD.TXT", b"old\n"))
    second = to_raw(_iso_with("NEW.TXT", b"new\n"))
    disc = tmp_path / "disc.bin"
    disc.write_bytes(first + second)
    (tmp_path / "disc.cue").write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
        "REM SESSION 02\n  TRACK 02 MODE1/2352\n"
        f"    INDEX 01 {_msf(len(first) // 2352)}\n"
    )
    with open_archive(disc) as archive:
        assert [m.name for m in archive.members()] == ["NEW.TXT"]
        assert archive.diagnostics.retained == ()
    with open_archive(io.BytesIO(disc.read_bytes())) as archive:
        assert [m.name for m in archive.members()] == ["OLD.TXT"]
        (diagnostic,) = archive.diagnostics.retained
    assert diagnostic.code is DiagnosticCode.ARCHIVE_UNREAD_SESSION
    assert diagnostic.context.sector == len(first) // 2352 + 16


@requires("pycdlib")
@pytest.mark.parametrize("protocol", ["file", "memory"])
def test_a_sheet_opened_through_fsspec_is_refused_by_name(
    protocol: str, tmp_path: Path
) -> None:
    """A sheet's track files are found on local disk beside it, by path. A sheet
    opened through fsspec has no such directory, so it is refused with a message that
    says so, not read as an ISO image cut short. The track file itself still reads."""
    fsspec = pytest.importorskip("fsspec")
    raw = to_raw(_plain_iso())
    sheet = b'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    memory = fsspec.filesystem("memory")
    if protocol == "file":
        (tmp_path / "disc.bin").write_bytes(raw)
        (tmp_path / "disc.cue").write_bytes(sheet)
        base = f"file://{tmp_path.as_posix()}"
    else:
        memory.pipe("/cue-test/disc.bin", raw)
        memory.pipe("/cue-test/disc.cue", sheet)
        base = "memory:///cue-test"
    try:
        with pytest.raises(UnsupportedFeatureError, match="only from a local path"):
            open_archive(fsspec.open(f"{base}/disc.cue"))
        with open_archive(fsspec.open(f"{base}/disc.bin")) as archive:
            assert archive.read("a.txt") == b"hello\n"
    finally:
        if memory.exists("/cue-test"):
            memory.rm("/cue-test", recursive=True)
