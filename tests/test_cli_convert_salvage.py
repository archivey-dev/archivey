"""``archivey convert --salvage``: a new archive of what a damaged one still holds.

Every file in the new archive must be right, and the command must name each one that it
leaves out (``dev-docs/topics/salvage.md`` §2).
"""

from __future__ import annotations

import bz2
import gzip
import io
import os
import random
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

import archivey
from archivey.cli import repair
from archivey.cli.exit_codes import EXIT_FAIL, EXIT_OK, EXIT_USAGE
from archivey.cli.main import main
from archivey.config import ArchiveyConfig, SalvageLimits
from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from archivey.writing import create_archive
from tests.conftest import requires_zstd, zstd_backend
from tests.test_cli_salvage import _tar, _text

# Enough for several bzip2 blocks.
TEXTS = {f"dir/file{i:02}.txt": _text(30_000 + 2000 * i, i) for i in range(16)}
SALVAGE = ArchiveyConfig(salvage=SalvageLimits())


def _convert(source: Path, *options: str) -> tuple[int, str, dict[str, bytes] | None]:
    """The exit code, what was printed, and the files of the new archive."""
    output = source.with_name("new.zip")
    output.unlink(missing_ok=True)
    err = io.StringIO()
    argv = ["convert", str(source), str(output), "--salvage", *options]
    code = main(argv, out=io.StringIO(), err=err)
    return code, err.getvalue(), _files(output) if output.exists() else None


def _files(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _zip(files: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return out.getvalue()


def _flip(data: bytes, at: int, length: int = 64) -> bytes:
    raw = bytearray(data)
    raw[at : at + length] = bytes(b ^ 0xA5 for b in raw[at : at + length])
    return bytes(raw)


_ARCHIVES = {
    "zip": lambda: _zip(TEXTS),
    "tar.gz": lambda: _tar(TEXTS, "w:gz"),
    "tar.bz2": lambda: bz2.compress(_tar(TEXTS, "w"), 1),
    "tar.xz": lambda: _tar(TEXTS, "w:xz"),
}


@pytest.mark.parametrize("ending", _ARCHIVES)
def test_an_archive_without_damage_is_copied(ending: str, tmp_path: Path) -> None:
    source = tmp_path / f"x.{ending}"
    source.write_bytes(_ARCHIVES[ending]())
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_OK, TEXTS)
    assert f"wrote {len(TEXTS)} members\n" in err
    assert "left out" not in err
    salvaged = (tmp_path / "new.zip").read_bytes()
    argv = ["convert", str(source), str(tmp_path / "plain.zip")]
    assert main(argv, out=io.StringIO(), err=io.StringIO()) == EXIT_OK
    assert (tmp_path / "plain.zip").read_bytes() == salvaged


@pytest.mark.parametrize("kind", ["cut", "bytes", "bit", "zeros"])
@pytest.mark.parametrize("ending", _ARCHIVES)
def test_what_is_written_is_right(ending: str, kind: str, tmp_path: Path) -> None:
    data = _ARCHIVES[ending]()
    source = tmp_path / f"x.{ending}"
    written = 0
    for seed in range(5):
        at = random.Random(seed).randrange(len(data) // 5, len(data) * 4 // 5)
        if kind == "cut":
            raw = data[:at]
        elif kind == "zeros":
            raw = data[:at] + bytes(1000) + data[at + 1000 :]
        else:
            raw = _flip(data, at, 64 if kind == "bytes" else 1)
        source.write_bytes(raw)
        code, err, files = _convert(source)
        assert code == EXIT_FAIL
        assert source.read_bytes() == raw
        if files is None:
            assert "\narchivey: " in err or err.startswith("archivey: ")
            continue
        assert files.items() <= TEXTS.items()
        written += len(files)
        assert f"wrote {len(files)} member" in err
        if ending == "zip" and kind != "cut":
            # The index survives, so every missing file is named.
            for name in TEXTS.keys() - files.keys():
                assert f"left out {name}" in err
    assert written or kind == "bit"


def test_a_damaged_large_file_is_left_out(tmp_path: Path) -> None:
    """Its damage shows past the 1 MiB that convert holds back, which used to end the
    whole conversion."""
    big = random.Random(1).randbytes(3 << 20)
    data = _zip({"a": b"first", "big": big, "z": b"last"}, zipfile.ZIP_STORED)
    source = tmp_path / "x.zip"
    source.write_bytes(_flip(data, len(data) - 100_000))
    code, err, files = _convert(source)
    assert code == EXIT_FAIL
    assert files == {"a": b"first", "z": b"last"}
    assert "warning: left out big: " in err
    assert "wrote 2 members, left out 1 damaged" in err


def _parts(data: bytes, step: int = 20_000) -> list[bytes]:
    """``data`` as gzip members with a checksum each, as ``bgzip`` writes them."""
    return [gzip.compress(data[i : i + step]) for i in range(0, len(data), step)]


@pytest.mark.parametrize("how", ["missing", "doubled", "swapped"])
def test_the_file_at_a_part_out_of_place_is_left_out(how: str, tmp_path: Path) -> None:
    """Every part passes its checksum, so the file before the gap counts as checked."""
    parts = _parts(_tar(TEXTS, "w"))
    if how == "missing":
        del parts[3]
    elif how == "doubled":
        parts.insert(3, parts[3])
    else:
        parts[3], parts[4] = parts[4], parts[3]
    source = tmp_path / "x.tar.gz"
    source.write_bytes(b"".join(parts))
    code, err, files = _convert(source, "--keep-unchecked")
    assert code == EXIT_FAIL
    assert files is not None
    wrong = {name for name, data in files.items() if TEXTS[name] != data}
    assert wrong
    for name in wrong:
        assert f"warning: may have wrong contents: {name}\n" in err
    code, err, files = _convert(source)
    assert code == EXIT_FAIL
    assert files is not None
    assert files.items() <= TEXTS.items()
    # Only the files at the seams are left out. Two swapped parts make three.
    assert err.count("warning: left out") == (3 if how == "swapped" else 1)


def _as_damage(damaged: bytes, original: bytes) -> bytes:
    """A ``.tar.gz`` of ``original`` whose damage makes it decode to ``damaged``."""
    return gzip.compress(damaged)[:-8] + gzip.compress(original)[-8:]


def test_damage_that_looks_like_the_end_marker(tmp_path: Path) -> None:
    """The walk ends there with no error, and the checksum at the end is not reached."""
    original = _tar(TEXTS, "w")
    at = original.index(b"dir/file05.txt")
    damaged = bytearray(original)
    damaged[at - 2000 : at + 1024] = bytes(3024)
    source = tmp_path / "x.tar.gz"
    source.write_bytes(_as_damage(bytes(damaged), original))
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, None)
    assert "left out 5 members that may have wrong contents" in err


def test_bytes_after_the_compressed_stream_put_no_file_in_doubt(tmp_path: Path) -> None:
    """Such as a signature. The stream's checksum passed before them."""
    source = tmp_path / "x.tar.gz"
    source.write_bytes(_tar(TEXTS, "w:gz") + b"-----a signature-----\n")
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, TEXTS)
    assert "left out" not in err


def test_a_damaged_header_that_still_parses(tmp_path: Path) -> None:
    """A TAR header's checksum is a plain sum, which a shift by one keeps. The damage is
    then before the last member that was read."""
    original = _tar({**TEXTS, "dir/file06.txt": b""}, "w")
    at = original.index(b"dir/file06.txt")
    damaged = bytearray(original)
    damaged[at - 1000 : at - 600] = bytes(400)
    # Swapped bytes keep the sum: another name, and a byte after the end of the size.
    damaged[at : at + 1], damaged[at + 1 : at + 2] = b"i", b"d"
    damaged[at + 135], damaged[at + 134] = damaged[at + 134], damaged[at + 135]
    damaged[at + 512 : at + 1024] = b"\xa5" * 512
    source = tmp_path / "x.tar.gz"
    source.write_bytes(_as_damage(bytes(damaged), original))
    code, err, files = _convert(source)
    assert code == EXIT_FAIL
    assert files is not None
    assert files.items() <= TEXTS.items()
    assert files.keys() == {f"dir/file{i:02}.txt" for i in range(5)}
    assert "left out dir/file05.txt" in err
    assert "left out idr/file06.txt" in err


def _with_bad_end(files: dict[str, bytes]) -> bytes:
    """A ``.tar.gz`` whose only damage is in the checksum at its end."""
    return _flip(data := _tar(files, "w:gz"), len(data) - 8, 1)


def test_files_that_may_be_wrong_need_the_flag(tmp_path: Path) -> None:
    source = tmp_path / "x.tar.gz"
    source.write_bytes(_with_bad_end(TEXTS))
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, None)
    assert f"left out {len(TEXTS)} members that may have wrong contents" in err
    assert "--keep-unchecked" in err
    assert "no file is left to write" in err
    code, err, files = _convert(source, "--keep-unchecked")
    assert (code, files) == (EXIT_FAIL, TEXTS)
    assert f"any of {len(TEXTS)} files may have wrong contents" in err


@requires_zstd()
def test_a_file_that_cannot_be_decoded_is_no_sign_of_damage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other files have no checksum, and nothing says that one is wrong."""
    zstd = zstd_backend()
    source = tmp_path / "x.tar.zst"
    options = {zstd.CompressionParameter.checksum_flag: 0}
    source.write_bytes(zstd.compress(_tar(TEXTS, "w"), options=options))
    refused = min(TEXTS)
    read = repair._Reads.read

    def refuse_one(self, member, stream) -> None:
        read(self, member, stream)
        if member.name == refused:
            self.failed[member.member_id] = UnsupportedFeatureError("no decoder")

    monkeypatch.setattr(repair._Reads, "read", refuse_one)
    code, err, files = _convert(source)
    assert code == EXIT_FAIL
    assert files == {n: data for n, data in TEXTS.items() if n != refused}
    assert "wrong contents" not in err


def test_the_flag_without_salvage_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "x.zip"
    source.write_bytes(_zip(TEXTS))
    err = io.StringIO()
    argv = ["convert", str(source), str(tmp_path / "y.zip"), "--keep-unchecked"]
    assert main(argv, out=io.StringIO(), err=err) == EXIT_USAGE
    assert "--keep-unchecked goes with --salvage" in err.getvalue()


@pytest.mark.parametrize("hard_link", [False, True], ids=["same", "link"])
def test_the_damaged_archive_is_never_replaced(hard_link: bool, tmp_path: Path) -> None:
    source = tmp_path / "x.zip"
    source.write_bytes(data := _zip(TEXTS)[:-60])
    output = source
    if hard_link:
        output = tmp_path / "other-name.zip"
        os.link(source, output)
    argv = ["convert", str(source), str(output), "--salvage", "--overwrite", "replace"]
    err = io.StringIO()
    assert main(argv, out=io.StringIO(), err=err) == EXIT_USAGE
    assert "cannot replace an archive that is being salvaged" in err.getvalue()
    assert source.read_bytes() == data


def test_stop_on_error_writes_nothing(tmp_path: Path) -> None:
    source = tmp_path / "x.zip"
    source.write_bytes(_flip(_zip(TEXTS), 200, 8))
    code, _, files = _convert(source, "--stop-on-error")
    assert (code, files) == (EXIT_FAIL, None)


def test_patterns_choose_what_is_written_and_named(tmp_path: Path) -> None:
    names = list(TEXTS)
    source = tmp_path / "x.zip"
    source.write_bytes(_flip(_zip(TEXTS), 200, 8))  # in the first file
    code, err, files = _convert(source, "--exclude", names[0])
    # The damage is in a file that nobody asked for.
    assert code == EXIT_OK
    assert files == {name: TEXTS[name] for name in names[1:]}
    code, err, files = _convert(source, "nope")
    assert (code, files) == (EXIT_FAIL, None)
    assert "no member matches the patterns" in err


def test_max_size_stops_the_first_pass(tmp_path: Path) -> None:
    source = tmp_path / "x.tar.gz"
    source.write_bytes(_tar(TEXTS, "w:gz"))
    code, err, files = _convert(source, "--max-size", "100K")
    assert (code, files) == (EXIT_FAIL, None)
    assert "Pass --max-size to allow more." in err


@pytest.mark.parametrize("damaged", [False, True])
def test_standard_output_gets_only_a_whole_archive(
    damaged: bool, tmp_path: Path
) -> None:
    source = tmp_path / "x.zip"
    data = _zip(TEXTS)
    source.write_bytes(data[: len(data) // 2] if damaged else b"PK" + bytes(100))
    argv = ["-m", "archivey", "convert", str(source), "-", "--salvage"]
    done = subprocess.run(
        [sys.executable, *argv, "--format", "zip"],
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert done.returncode == EXIT_FAIL
    if not damaged:
        assert done.stdout == b""
        return
    with zipfile.ZipFile(io.BytesIO(done.stdout)) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    assert files
    assert files.items() <= TEXTS.items()


def _with_links() -> tuple[bytes, int]:
    """A TAR with two files and two hard links to each, and where its last file ends."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 3000
            tar.addfile(info, io.BytesIO(name.encode() * 3000))
            for link in "12":
                info = tarfile.TarInfo(name + link)
                info.type = tarfile.LNKTYPE
                info.linkname = name
                tar.addfile(info)
        info = tarfile.TarInfo("last")
        info.size = 5000
        tar.addfile(info, io.BytesIO(b"x" * 5000))
        end = out.tell()
    return out.getvalue(), end


def test_hard_links_are_written_from_a_cut_archive(tmp_path: Path) -> None:
    """A ZIP holds no hard links, so each becomes a copy, after the damage was met."""
    data, end = _with_links()
    source = tmp_path / "x.tar"
    source.write_bytes(data[: end - 1000])
    code, err, files = _convert(source)
    assert code == EXIT_FAIL
    assert files == {
        name: name[0].encode() * 3000 for name in ("a", "a1", "a2", "b", "b1", "b2")
    }
    assert "left out last: " in err
    # The link's target is not selected, so the link's own copy holds the data.
    code, _, files = _convert(source, "b1")
    assert files == {"b1": b"b" * 3000}


def test_a_hard_link_to_a_file_left_out_is_left_out(tmp_path: Path) -> None:
    source = tmp_path / "x.tar.gz"
    data, _ = _with_links()
    packed = gzip.compress(data)
    source.write_bytes(_flip(packed, len(packed) - 8, 1))
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, None)
    assert "left out 7 members that may have wrong contents" in err


def test_an_older_copy_in_a_zip_is_left_out(tmp_path: Path) -> None:
    """Python's ``zipfile`` in append mode leaves the replaced copy in the file."""
    first = _zip({"a": b"old", "b": b"kept"}, zipfile.ZIP_STORED)
    out = io.BytesIO(first)
    with zipfile.ZipFile(out, "a") as archive:
        archive.filelist = [i for i in archive.filelist if i.filename != "a"]
        del archive.NameToInfo["a"]
        archive.writestr("a", b"new")
    source = tmp_path / "x.zip"
    source.write_bytes(out.getvalue())
    _, err, files = _convert(source)
    assert files == {"a": b"new", "b": b"kept"}
    assert "left out 1 older copy of a file" in err
    assert "left out an older copy of a, which salvage found" in err


@pytest.mark.parametrize("options", [(), ("--keep-unchecked",)])
def test_an_older_copy_never_stands_in_for_a_damaged_one(
    options: tuple[str, ...], tmp_path: Path
) -> None:
    old = _zip({"a": b"old" * 100}, zipfile.ZIP_STORED)
    old = old[: old.index(b"PK\x01\x02")]
    new = _zip({"a": b"new" * 100, "b": b"kept"}, zipfile.ZIP_STORED)
    source = tmp_path / "x.zip"
    source.write_bytes(old + _flip(new, 100, 1))
    code, err, files = _convert(source, *options)
    assert code == EXIT_FAIL
    assert files == {"b": b"kept"}
    assert "left out a: " in err
    assert "left out an older copy of a, which salvage found" in err


def _listed_twice(ending: str) -> bytes:
    """An archive that lists an old and a new ``a``, with the new one damaged."""
    members = [("a", b"old" * 100), ("a", b"new" * 100), ("b", b"kept")]
    out = io.BytesIO()
    if ending == "tar":
        with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        # The second header's mode, with its checksum as it was.
        data = bytearray(out.getvalue())
        data[1024 + 106] ^= 1
        return bytes(data)
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(*members[0])
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(*members[1])
        archive.writestr(*members[2])
    return _flip(out.getvalue(), out.getvalue().index(b"new"), 1)


@pytest.mark.parametrize("ending", ["zip", "tar"])
def test_a_listed_older_copy_never_stands_in_for_a_damaged_one(
    ending: str, tmp_path: Path
) -> None:
    source = tmp_path / f"x.{ending}"
    source.write_bytes(_listed_twice(ending))
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, {"b": b"kept"})
    assert "left out a: " in err
    assert "left out an older copy of a, because the current one is left out" in err


def test_a_file_with_a_damaged_header_needs_the_flag(tmp_path: Path) -> None:
    """Its name may be wrong. A hard link to it shares its data, and is left out too."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in ("a.txt", "b.txt", "link"):
            info = tarfile.TarInfo(name)
            if name == "link":
                info.type, info.linkname = tarfile.LNKTYPE, "a.txu"
            else:
                info.size = 500
            tar.addfile(info, io.BytesIO(name.encode() * 100))
    # The name becomes "a.txu", and the checksum stays.
    source = tmp_path / "x.tar"
    source.write_bytes(out.getvalue().replace(b"a.txt", b"a.txu", 1))
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, {"b.txt": b"b.txt" * 100})
    assert "left out a.txu: its header failed its checksum" in err
    assert "wrote 1 member, left out 2 that may be wrong" in err
    code, err, files = _convert(source, "--keep-unchecked")
    assert code == EXIT_FAIL
    assert files is not None and set(files) == {"a.txu", "b.txt", "link"}


def test_add_members_from_a_cut_zip_adds_all_and_then_raises(tmp_path: Path) -> None:
    """The writing page's recipe: the error does not end the writer."""
    data = _zip(TEXTS)
    source = tmp_path / "x.zip"
    source.write_bytes(data[: len(data) * 7 // 10])
    output = tmp_path / "new.zip"
    with archivey.open_archive(source, config=SALVAGE) as reader:
        whole = set()
        with pytest.raises(CorruptionError):
            for member, stream in reader.stream_members():
                try:
                    if stream is not None:
                        stream.read()
                except CorruptionError:
                    continue
                whole.add(member.member_id)
        with create_archive(output) as archive, pytest.raises(CorruptionError):
            archive.add_members(
                reader,
                members=lambda member: member.member_id in whole,
                on_problem="continue",
            )
    files = _files(output)
    assert len(files) == len(whole) > 5
    assert files.items() <= TEXTS.items()


def test_add_members_without_salvage_adds_nothing_from_a_cut_zip(
    tmp_path: Path,
) -> None:
    source = tmp_path / "x.zip"
    source.write_bytes(_zip(TEXTS)[:-100])
    with (
        pytest.raises(CorruptionError),
        archivey.open_archive(source) as reader,
        create_archive(tmp_path / "new.zip") as archive,
    ):
        archive.add_members(reader, on_problem="continue")
    assert not (tmp_path / "new.zip").exists()


def test_add_members_from_a_cut_zip_adds_nothing_when_told_to_stop(
    tmp_path: Path,
) -> None:
    source = tmp_path / "x.zip"
    data = _zip(TEXTS)
    source.write_bytes(data[: len(data) * 7 // 10])
    output = tmp_path / "new.zip"
    with (
        archivey.open_archive(source, config=SALVAGE) as reader,
        create_archive(output) as archive,
        pytest.raises(CorruptionError),
    ):
        archive.add_members(reader, on_problem="stop")
    assert _files(output) == {}


@pytest.mark.parametrize("files", [0, 1])
def test_a_tar_cut_inside_a_header_is_damaged(files: int, tmp_path: Path) -> None:
    """Only a missing end marker shows it: nothing fails to read. An archive with
    nothing but the folders is not written."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        for index in range(files):
            info = tarfile.TarInfo(f"a/file{index}")
            info.size = 512
            tar.addfile(info, io.BytesIO(b"x" * 512))
        end = out.tell()
        tar.addfile(tarfile.TarInfo("lost"))
    source = tmp_path / "x.tar"
    source.write_bytes(out.getvalue()[: end + 100])
    code, err, written = _convert(source)
    assert code == EXIT_FAIL
    assert "may be truncated" in err
    if files:
        assert written == {"a/": b"", "b/": b"", "a/file0": b"x" * 512}
    else:
        assert written is None
        assert "no file is left to write" in err


@pytest.mark.parametrize("name", ["link", "."])
def test_no_archive_when_the_writer_would_refuse_the_last_file(
    name: str, tmp_path: Path
) -> None:
    """A hard link whose file was lost has no data, and "." names no file."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo("lost")
        info.size = 512
        tar.addfile(info, io.BytesIO(b"x" * 512))
        info = tarfile.TarInfo(name)
        if name == "link":
            info.type, info.linkname = tarfile.LNKTYPE, "lost"
        else:
            info.size = 512
        tar.addfile(info, io.BytesIO(b"y" * 512))
    source = tmp_path / "x.tar"
    source.write_bytes(b"\xee" * 512 + out.getvalue()[512:])
    code, err, files = _convert(source)
    assert (code, files) == (EXIT_FAIL, None)
    assert "no file is left to write" in err


def _to_stdout(source: Path, format: str, *options: str) -> tuple[int, bytes, str]:
    argv = ["-m", "archivey", "convert", str(source), "-", "--salvage", *options]
    done = subprocess.run(
        [sys.executable, *argv, "--format", format],
        capture_output=True,
        check=False,
        timeout=60,
    )
    return done.returncode, done.stdout, done.stderr.decode()


@pytest.mark.parametrize("format", ["zip", "tar", "tar.gz"])
def test_standard_output_stays_empty_when_the_writer_refuses_the_last_file(
    format: str, tmp_path: Path
) -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo("folder")
        info.type = tarfile.DIRTYPE
        tar.addfile(info)
        info = tarfile.TarInfo(".")
        info.size = 512
        tar.addfile(info, io.BytesIO(b"y" * 512))
        end = out.tell()
        info = tarfile.TarInfo("good")
        info.size = 512
        tar.addfile(info, io.BytesIO(b"z" * 512))
    source = tmp_path / "x.tar"
    source.write_bytes(out.getvalue()[:end])
    code, stdout, err = _to_stdout(source, format)
    assert (code, stdout) == (EXIT_FAIL, b"")
    assert "no file is left to write" in err
    # With a file that goes in, the folder before it is not lost.
    source.write_bytes(out.getvalue()[: end + 1024])
    code, stdout, _ = _to_stdout(source, format)
    assert code == EXIT_FAIL
    with archivey.open_archive(io.BytesIO(stdout)) as reader:
        assert [member.name for member in reader] == ["folder/", "good"]
        assert reader.read("good") == b"z" * 512


@pytest.mark.parametrize("writes", [False, True])
def test_a_7z_goes_into_a_redirected_file(writes: bool, tmp_path: Path) -> None:
    """A 7z ends at its first bytes, so what is held back has to seek as the file does.
    The archive starts where the file stood."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in ("folder", ".", "good"):
            info = tarfile.TarInfo(name)
            if name == "folder":
                info.type = tarfile.DIRTYPE
            else:
                info.size = 512
            end = out.tell()
            tar.addfile(info, io.BytesIO(b"z" * info.size))
    source = tmp_path / "x.tar"
    source.write_bytes(out.getvalue()[: end + 1024 * writes])
    argv = [sys.executable, "-m", "archivey", "convert", str(source), "-"]
    with open(tmp_path / "out", "wb") as file:
        file.write(b"before")
        file.flush()
        done = subprocess.run(
            [*argv, "--salvage", "--format", "7z"],
            stdout=file,
            stderr=subprocess.PIPE,
            check=False,
            timeout=60,
        )
    assert done.returncode == EXIT_FAIL
    data = (tmp_path / "out").read_bytes()
    assert data.startswith(b"before")
    if writes:
        with archivey.open_archive(io.BytesIO(data[6:])) as reader:
            assert [member.name for member in reader] == ["folder/", "good"]
            assert reader.read("good") == b"z" * 512
    else:
        assert data == b"before"
        assert b"no file is left to write" in done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="os.mkfifo is Unix-only")
@pytest.mark.parametrize("writes", [False, True])
def test_a_named_pipe_stays_empty_too_when_no_file_goes_in(
    writes: bool, tmp_path: Path
) -> None:
    """The plan keeps "." and the writer refuses it. The reader of the pipe still sees
    its end."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(".")
        info.size = 512
        tar.addfile(info, io.BytesIO(b"y" * 512))
        end = out.tell()
        info = tarfile.TarInfo("good")
        info.size = 512
        tar.addfile(info, io.BytesIO(b"z" * 512))
    source = tmp_path / "x.tar"
    source.write_bytes(out.getvalue()[: end + 1024 * writes])
    pipe = tmp_path / "out.tgz"
    os.mkfifo(pipe)
    shown = io.StringIO()
    assert main(["convert", str(source), str(pipe), "--salvage"], err=shown) == (
        EXIT_USAGE
    )
    assert "needs --format" in shown.getvalue()
    argv = ["-m", "archivey", "convert", str(source), str(pipe), "--salvage"]
    argv += ["--format", "tar.gz"]
    with subprocess.Popen([sys.executable, *argv], stderr=subprocess.PIPE) as process:
        data = pipe.read_bytes()
        _, err = process.communicate(timeout=60)
    assert process.returncode == EXIT_FAIL
    if writes:
        with archivey.open_archive(io.BytesIO(data)) as reader:
            assert reader.read("good") == b"z" * 512
    else:
        assert data == b""
        assert b"no file is left to write" in err


def test_stop_on_error_stops_for_a_tar_without_its_end(tmp_path: Path) -> None:
    """Nothing fails to read there: only a warning says that the end is missing."""
    data = _tar({"a": b"x" * 512}, "w")
    source = tmp_path / "x.tar"
    source.write_bytes(data[:1024])
    code, err, files = _convert(source, "--stop-on-error")
    assert (code, files) == (EXIT_FAIL, None)
    assert "seems damaged or cut short. No archive was written" in err
    # What went to standard output stays there.
    code, _, err = _to_stdout(source, "zip", "--stop-on-error")
    assert code == EXIT_FAIL
    assert "Throw away what was written" in err
    source.write_bytes(data)
    assert _convert(source, "--stop-on-error")[0] == EXIT_OK
