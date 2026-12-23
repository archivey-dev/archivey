"""Cabinets split over several files (a CAB set), found and read as one archive.

The sets come from ``cab_util.write_cab_set``, which ``7z`` reads too.
"""

from __future__ import annotations

import io
import random
import shutil
import struct
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig, ListingLimits
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import (
    CorruptionError,
    OpenError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends import cab_reader
from tests.cab_util import CabFile, CabFolder, write_cab, write_cab_set

_RNG = random.Random(20261223)
# Compressible, and over one 32 KiB block.
_LONG = b"".join(_RNG.choice([b"alpha ", b"beta ", b"gamma\n"]) for _ in range(12000))
_FILES = [
    CabFile("first.txt", b"first" * 40),
    CabFile("dir\\long.txt", _LONG),
    CabFile("empty", b""),
    CabFile("last.bin", _RNG.randbytes(900)),
]
_CONTENTS = {
    "first.txt": b"first" * 40,
    "dir/long.txt": _LONG,
    "empty": b"",
    "last.bin": _FILES[3].data,
}
_METHODS = ["none", "mszip", "lzx"]


def _set(method: str = "mszip", parts: int = 3, **kwargs: object) -> list[bytes]:
    # ``_FILES`` store well over 1000 bytes with any method; the cuts fall inside
    # blocks.
    cuts = [300 + 1501 * n for n in range(parts - 1)]
    return write_cab_set(_FILES, [CabFolder(method)], cuts=cuts, **kwargs)  # type: ignore[arg-type]


def _write(
    folder: Path, cabs: Sequence[bytes], names: Sequence[str] = ()
) -> list[Path]:
    paths = [
        folder / (names[n] if names else f"set{n + 1}.cab") for n in range(len(cabs))
    ]
    for path, data in zip(paths, cabs, strict=True):
        path.write_bytes(data)
    return paths


def _read(source: object, **kwargs: object) -> dict[str, bytes]:
    with open_archive(source, **kwargs) as reader:  # type: ignore[arg-type]
        assert reader.info.is_multivolume
        return {member.name: reader.read(member) for member in reader.members()}


@pytest.mark.parametrize("method", _METHODS)
def test_a_set_opens_from_any_cabinet(tmp_path: Path, method: str) -> None:
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    for path in _write(tmp_path, _set(method, 4)):
        assert _read(path, config=strict) == _CONTENTS


@pytest.mark.parametrize("method", _METHODS)
def test_a_set_opens_from_a_list(tmp_path: Path, method: str) -> None:
    cabs = _set(method)
    assert _read([io.BytesIO(cab) for cab in cabs]) == _CONTENTS
    # Under names that are not the ones in the headers.
    assert _read(_write(tmp_path, cabs, ["a.cab", "b.cab", "c.cab"])) == _CONTENTS
    with open_archive([io.BytesIO(cab) for cab in cabs]) as reader:
        in_order = {
            member.name: stream.read() if stream else None
            for member, stream in reader.stream_members()
        }
        assert in_order == _CONTENTS
        assert reader.verify_all().ok


@pytest.mark.skipif(shutil.which("7z") is None, reason="needs 7z")
@pytest.mark.parametrize("method", _METHODS)
def test_7z_reads_the_sets_the_same(tmp_path: Path, method: str) -> None:
    first, *_ = _write(tmp_path, _set(method, 4, reserves=[0, 8, 3, 0]))
    out = tmp_path / "out"
    subprocess.run(
        ["7z", "x", "-y", f"-o{out}", str(first)], check=True, capture_output=True
    )
    assert _read(first) == _CONTENTS
    for name, data in _CONTENTS.items():
        assert (out / name).read_bytes() == data


def test_one_block_over_five_cabinets() -> None:
    files = [CabFile("a", bytes(range(200)))]
    cabs = write_cab_set(files, cuts=[10, 40, 41, 120], reserves=[4, 0, 9, 0, 1])
    assert _read([io.BytesIO(cab) for cab in cabs]) == {"a": bytes(range(200))}


def test_the_names_case_and_folder_do_not_matter(tmp_path: Path) -> None:
    names = ["DISK1\\Set1.CAB", "SET2.CAB", "C:\\x\\set3.cab"]
    for path in _write(tmp_path, _set(names=names)):
        assert _read(path) == _CONTENTS


def test_a_header_cannot_name_a_file_outside_the_folder(tmp_path: Path) -> None:
    inside = tmp_path / "in"
    inside.mkdir()
    cabs = _set(parts=2, names=["set1.cab", "../set2.cab"])
    (tmp_path / "set2.cab").write_bytes(cabs[1])
    (inside / "set1.cab").write_bytes(cabs[0])
    with open_archive(inside / "set1.cab") as reader:
        assert not reader.info.is_multivolume
        with pytest.raises(TruncatedError, match="set2.cab"):
            reader.members()


def test_a_file_of_another_set_is_left_out(tmp_path: Path) -> None:
    cabs = _set()
    paths = _write(tmp_path, cabs)
    for other in (_set(set_id=7)[1], cabs[0], cabs[2], b"not a cabinet", b"MSCF"):
        paths[1].write_bytes(other)
        with open_archive(paths[0]) as reader:
            assert not reader.info.is_multivolume
            with pytest.raises(TruncatedError, match="set2.cab"):
                reader.members()


def test_a_cabinet_that_is_a_link_is_refused(tmp_path: Path) -> None:
    cabs = _set()
    paths = _write(tmp_path, cabs)
    elsewhere = tmp_path / "elsewhere"
    paths[1].rename(elsewhere)
    try:
        paths[1].symlink_to(elsewhere)
    except OSError:
        pytest.skip("needs symlinks")
    with pytest.raises(OpenError, match="symbolic link"):
        open_archive(paths[0])
    assert _read(paths) == _CONTENTS


def test_one_cabinet_without_discovery(tmp_path: Path) -> None:
    paths = _write(tmp_path, _set())
    config = ArchiveyConfig(discover_volumes=False)
    with (
        open_archive(paths[0], config=config) as reader,
        pytest.raises(TruncatedError, match="set2.cab"),
    ):
        reader.members()


def test_a_cabinet_alone_reads_what_it_holds() -> None:
    # The first block, with ``first.txt`` in it, is whole in the first cabinet.
    first, _, last = write_cab_set(_FILES, [CabFolder("none")], cuts=[33_000, 36_000])
    with open_archive(io.BytesIO(first)) as reader:
        with pytest.raises(TruncatedError, match="'set2.cab' of that set is not here"):
            reader.members()
        listed = reader.members_report().members
        assert [member.name for member in listed] == ["first.txt", "dir/long.txt"]
        assert reader.read("first.txt") == _CONTENTS["first.txt"]
        with pytest.raises(TruncatedError, match="set2.cab"):
            reader.read("dir/long.txt")
    with open_archive(io.BytesIO(last)) as reader:
        with pytest.raises(TruncatedError, match="'set1.cab' of that set is not here"):
            reader.members()
        for name in ("dir/long.txt", "last.bin"):
            with pytest.raises(TruncatedError, match="set1.cab"):
                reader.read(name)
    with open_archive([io.BytesIO(first), io.BytesIO(last)]) as reader:
        with pytest.raises(TruncatedError, match="'set2.cab' of that set is not here"):
            reader.members()
        names = [member.name for member in reader.members_report().members]
        assert sorted(names) == sorted(_CONTENTS)


def test_cabinets_out_of_order_or_of_two_sets_are_refused() -> None:
    first, middle, last = _set()
    other = _set(set_id=7)[1]
    for cabs in ([first, last, middle], [first, first], [first, other, last]):
        with pytest.raises(CorruptionError, match="not one set"):
            open_archive([io.BytesIO(cab) for cab in cabs])


def test_the_two_halves_of_a_folder_must_agree() -> None:
    first, _ = write_cab_set(_FILES, [CabFolder("none")], cuts=[300])
    other = write_cab_set(_FILES, [CabFolder("mszip")], cuts=[300])[1]
    with pytest.raises(CorruptionError, match="another compression"):
        open_archive([io.BytesIO(first), io.BytesIO(other)])


@pytest.mark.parametrize("flag", [1, 2])
def test_a_plain_cabinet_flagged_as_part_of_a_set(flag: int) -> None:
    raw = write_cab(_FILES[:1], flags=flag, set_names=b"x.cab\0\0")
    with open_archive(io.BytesIO(raw)) as reader:
        with pytest.raises(TruncatedError, match="'x.cab' of that set is not here"):
            reader.members()
        assert reader.read("first.txt") == _CONTENTS["first.txt"]


def test_a_damaged_piece_of_a_block_fails_its_checksum() -> None:
    cabs = write_cab_set([CabFile("a", bytes(500))], cuts=[100, 200])
    for number in range(3):
        damaged = [bytearray(cab) for cab in cabs]
        damaged[number][-1] ^= 1
        with (
            open_archive([io.BytesIO(bytes(cab)) for cab in damaged]) as reader,
            pytest.raises(CorruptionError, match="checksum"),
        ):
            reader.read("a")


@pytest.mark.parametrize("size", [0, 0x40, 0xFFFFFFFF])
def test_a_wrong_size_in_a_cabinet_of_the_set(size: int) -> None:
    def resized(cab: bytes) -> bytes:
        return cab[:8] + struct.pack("<I", size) + cab[12:]

    first, second, last = _set()
    for tail, reports in ((b"", 0), (b"\0JUNK", 1)):
        cabs = [first, second, resized(last) + tail]
        with open_archive([io.BytesIO(cab) for cab in cabs]) as reader:
            assert {m.name: reader.read(m) for m in reader.members()} == _CONTENTS
            assert reader.diagnostics.total_count == reports
    # The next cabinet is not found from a wrong size.
    cabs = [first, resized(second), last]
    with (
        open_archive([io.BytesIO(cab) for cab in cabs]) as reader,
        pytest.raises(TruncatedError, match="set3.cab"),
    ):
        reader.members()


def test_data_after_a_cabinet_of_the_set() -> None:
    first, middle, last = _set()
    # Zeros between cabinets, as padding to a disk's sector is.
    padded = [io.BytesIO(first + bytes(100)), io.BytesIO(middle), io.BytesIO(last)]
    assert _read(padded) == _CONTENTS
    junk = [io.BytesIO(cab) for cab in (first, middle, last + b"junk")]
    with open_archive(junk) as reader:
        reader.members()
        counts = reader.diagnostics.counts
        assert counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


def _signed(cab: bytes, gap: bytes) -> bytes:
    """``cab``, which has no reserve area, given one that places a signature after
    ``gap``."""
    added = 24
    raw = bytearray(cab)
    (size, files_at, folders, flags) = (
        *struct.unpack_from("<I4xI", raw, 8),
        *struct.unpack_from("<H2xH", raw, 26),
    )
    assert not flags & 4
    struct.pack_into("<I4xI", raw, 8, size + added, files_at + added)
    struct.pack_into("<H", raw, 30, flags | 4)
    for at in range(files_at - 8 * folders, files_at, 8):
        (start,) = struct.unpack_from("<I", raw, at)
        struct.pack_into("<I", raw, at, start + added)
    signature = b"PKCS7"
    raw[36:36] = struct.pack(
        "<HBBIIIQ", 20, 0, 0, 0x00100000, len(raw) + added + len(gap), len(signature), 0
    )
    return bytes(raw) + gap + signature


@pytest.mark.parametrize("number", [0, 1, 2])
@pytest.mark.parametrize(("gap", "found"), [(b"", []), (bytes(3), []), (b"\0gap", [1])])
def test_bytes_before_a_signature_in_the_set_are_reported(
    gap: bytes, found: list[int], number: int
) -> None:
    cabs = _set()
    cabs[number] = _signed(cabs[number], gap)
    with open_archive([io.BytesIO(cab) for cab in cabs]) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == _CONTENTS
        contexts = [d.context for d in reader.diagnostics.retained]
    assert [getattr(context, "observed_bytes", None) for context in contexts] == found


def test_a_block_in_many_pieces_is_read_in_linear_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A small file can cut one block over tens of thousands of cabinets."""
    count = 300
    data = bytes(range(256)) * 2
    cabs = write_cab_set(
        [CabFile("a", data)], [CabFolder("none")], cuts=range(1, count)
    )
    steps = {"pieces": 0, "folders": 0}
    stored = cab_reader._Piece.stored
    replace = cab_reader._Folder._replace

    def counted(piece: cab_reader._Piece) -> int:
        steps["pieces"] += 1
        return stored.__get__(piece)  # type: ignore[attr-defined]

    def copied(folder: cab_reader._Folder, **changes: object) -> cab_reader._Folder:
        steps["folders"] += 1
        return replace(folder, **changes)

    monkeypatch.setattr(cab_reader._Piece, "stored", property(counted))
    monkeypatch.setattr(cab_reader._Folder, "_replace", copied)
    assert _read([io.BytesIO(cab) for cab in cabs]) == {"a": data}
    assert steps["pieces"] <= 4 * count
    assert steps["folders"] <= 4


def test_the_slices_of_one_cabinet_are_not_a_set(tmp_path: Path) -> None:
    """``split`` made them, so the archive has the name before the slices' suffix."""
    data = write_cab(_FILES)
    paths = _write(tmp_path, [data[:700], data[700:]], ["x.cab.part1", "x.cab.part2"])
    with open_archive(paths[0]) as reader:
        assert {m.name: reader.read(m) for m in reader.members()} == _CONTENTS
        assert Path(str(reader._archive_name)).name == "x.cab"


def test_the_records_of_a_set_are_weighed() -> None:
    cabs = write_cab_set([CabFile("a", bytes(100))], cuts=list(range(1, 60)))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=20_000))
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        open_archive([io.BytesIO(cab) for cab in cabs], config=config)


def test_a_list_of_another_format_is_still_refused() -> None:
    whole = write_cab(_FILES)
    # Two whole cabinets are not a set: the second is data after the first.
    with open_archive([io.BytesIO(whole), io.BytesIO(whole)]) as reader:
        reader.members()
        assert DiagnosticCode.ARCHIVE_TRAILING_DATA in reader.diagnostics.counts
    with pytest.raises(UnsupportedFeatureError, match="multi-volume"):
        open_archive([io.BytesIO(b"!<arch>\n"), io.BytesIO(b"x")])


@pytest.mark.parametrize("seed", range(60))
def test_any_cabinets_of_a_set_read_what_they_hold(tmp_path: Path, seed: int) -> None:
    """A random set with random cabinets missing: a file reads whole or raises
    ``TruncatedError``, and the listing raises unless the set is whole."""
    rng = random.Random(seed)
    folders = [CabFolder(rng.choice(_METHODS)) for _ in range(rng.randrange(1, 4))]
    files = []
    for number in range(rng.randrange(len(folders), 9)):
        folder = min(number, len(folders) - 1)
        if number >= len(folders):
            folder = rng.randrange(len(folders))
        size = rng.choice([0, 1, 50, 700, 40_000])
        unit = rng.randbytes(rng.choice([3, 5000]))
        data = (unit * (size // len(unit) + 1))[:size] or b""
        files.append(CabFile(f"f{number}", data, folder))
    files.sort(key=lambda file: file.folder)
    for folder in range(len(folders)):
        files.append(CabFile(f"end{folder}", b"end", folder))
    files.sort(key=lambda file: file.folder)
    contents = {file.name: file.data for file in files}
    stored = len(write_cab(files, folders))
    cuts = sorted(rng.sample(range(1, max(stored // 3, 8)), rng.randrange(1, 6)))
    reserves = [rng.choice([0, 0, 5]) for _ in range(len(cuts) + 1)]
    cabs = write_cab_set(files, folders, cuts=cuts, reserves=reserves)
    paths = _write(tmp_path, cabs)
    for source in (rng.choice(paths), paths):
        assert _read(source) == contents

    kept = sorted(rng.sample(range(len(cabs)), rng.randrange(1, len(cabs))))
    alone = ArchiveyConfig(discover_volumes=False)
    with open_archive([paths[n] for n in kept], config=alone) as reader:
        with pytest.raises(TruncatedError, match="of that set is not here"):
            reader.members()
        for member in reader.members_report().members:
            try:
                data = reader.read(member)
            except TruncatedError:
                continue
            assert data == contents[member.name]
