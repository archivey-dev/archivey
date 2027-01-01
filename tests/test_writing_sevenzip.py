"""``archivey.writing``: 7z archives, read back by archivey, 7-Zip, bsdtar and
``py7zr``."""

from __future__ import annotations

import errno
import gzip
import io
import os
import random
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import archivey
from archivey import (
    ArchiveMember,
    ArchiveyError,
    ArchiveyUsageError,
    MemberType,
    UnsupportedFeatureError,
)
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import DiagnosticRaisedError, StreamNotSeekableError
from archivey.internal.backends.sevenzip.parser import _Cursor
from archivey.internal.writing import destination, sevenzip
from archivey.internal.writing.destination import PathDestination, StreamDestination
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, TarExtra
from archivey.writing import ArchiveWriter, create_archive
from tests.conftest import run_7z

if TYPE_CHECKING:
    from collections.abc import Callable

WHEN = datetime(2024, 5, 6, 7, 8, 9, 123_456, tzinfo=UTC)
SEVEN_ZIPS = [p for p in ("7z", "7zz") if shutil.which(p)]


def _noise(size: int, seed: int = 1) -> bytes:
    """Data that compresses to about 60%."""
    return bytes(random.Random(seed).choices(b"abcdefghijklmnopqrstuvwxyz", k=size))


def _build(fill: Callable[[ArchiveWriter], object], **kwargs: Any) -> bytes:
    out = io.BytesIO()
    with create_archive(out, "7z", **kwargs) as archive:
        fill(archive)
    return out.getvalue()


def _members(data: bytes) -> list[ArchiveMember]:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        assert reader.verify_all().ok
        assert not reader.diagnostics.counts
        return list(reader.members())


def _check_with_tools(path: Path, names: list[str]) -> None:
    for program in SEVEN_ZIPS:
        run = run_7z(["t", str(path)], check=True, text=True, program=program)
        assert "Warning" not in run.stdout
    # macOS has bsdtar too, of a version that depends on the system.
    if sys.platform == "linux" and shutil.which("bsdtar"):
        run = subprocess.run(
            ["bsdtar", "-tf", path],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C.UTF-8"},
        )
        assert [n.rstrip("/") for n in run.stdout.splitlines()] == names
        assert not run.stderr
    py7zr = pytest.importorskip("py7zr")
    with py7zr.SevenZipFile(path) as oracle:
        assert oracle.getnames() == names
        assert oracle.testzip() is None


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"compression": "stored"},
        {"level": "max"},
        {"level": 0},
        {"block_size": 100_000},
    ],
    ids=str,
)
def test_round_trip(options: dict[str, Any], tmp_path: Path) -> None:
    path = tmp_path / "out.7z"
    big = _noise(1_500_000)
    with create_archive(path, **options) as archive:
        archive.add_bytes("empty", b"")
        archive.add_member(
            ArchiveMember(type=MemberType.DIRECTORY, name="d", modified=WHEN)
        )
        archive.add_bytes("d/a.txt", b"hello" * 50, modified=WHEN, mode=0o600)
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="café", link_target="d/a.txt")
        )
        archive.add_stream("unknown", io.BytesIO(big))
        archive.add_stream("nothing", io.BytesIO())
        archive.add_bytes("other", b"o" * 10, compression="stored")
        archive.add_stream("big", io.BytesIO(big), size=len(big))
        archive.add_bytes(
            "last", b"l", level=1 if "compression" not in options else None
        )
    names = ["empty", "d", "d/a.txt", "café", "unknown", "nothing", "other", "big"]
    names.append("last")

    data = path.read_bytes()
    members = {m.name.rstrip("/"): m for m in _members(data)}
    assert list(members) == names  # In the order they were added.
    with archivey.open_archive(path) as reader:
        assert reader.read("big") == reader.read("unknown") == big
    assert members["d"].is_dir
    assert members["empty"].size == members["nothing"].size == 0
    assert members["empty"].is_file
    assert members["empty"].modified is None
    assert members["café"].link_target == "d/a.txt"
    assert members["d/a.txt"].mode == 0o600
    assert members["d/a.txt"].modified == WHEN
    assert members["other"].compression[0].algo.value == "stored"
    _check_with_tools(path, names)


@pytest.mark.skipif(not SEVEN_ZIPS, reason="needs 7-Zip")
def test_7_zip_extracts_it(tmp_path: Path) -> None:
    path = tmp_path / "out.7z"
    with create_archive(path) as archive:
        archive.add_bytes("d/é", b"x" * 1000, modified=WHEN, mode=0o640)
        archive.add_bytes("empty", b"")
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="e"))
    before = os.umask(0o022)  # What 7-Zip takes from a mode.
    try:
        run_7z(
            ["x", f"-o{tmp_path / 'x'}", str(path)], check=True, program=SEVEN_ZIPS[0]
        )
    finally:
        os.umask(before)
    file = tmp_path / "x/d/é"
    assert file.read_bytes() == b"x" * 1000
    # The 7z on the macOS runner sets whole seconds. test_metadata checks the rest.
    assert int(file.stat().st_mtime) == int(WHEN.timestamp())
    assert (tmp_path / "x/empty").read_bytes() == b""
    assert (tmp_path / "x/e").is_dir()
    if os.name != "nt":
        assert file.stat().st_mode & 0o777 == 0o640


def test_empty_archive(tmp_path: Path) -> None:
    path = tmp_path / "out.7z"
    create_archive(path).close()
    assert path.stat().st_size == 32
    with archivey.open_archive(path) as reader:
        assert reader.members() == []
    for program in SEVEN_ZIPS:
        run_7z(["t", str(path)], check=True, program=program)


def test_only_members_without_data() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="d"))
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="e"))

    assert [m.name for m in _members(_build(fill))] == ["d/", "e/"]


def _blocks(data: bytes) -> list[list[str]]:
    """The names in each solid block, in order."""
    with archivey.open_archive(io.BytesIO(data)) as reader:
        blocks: dict[int, list[str]] = {}
        for member in reader.members():
            folder: int | None = member._raw.folder_index  # ty: ignore[unresolved-attribute]
            if folder is not None:
                blocks.setdefault(folder, []).append(member.name)
        assert list(blocks) == sorted(blocks)
        return list(blocks.values())


def test_blocks() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"a" * 3000)
        archive.add_bytes("b", b"b" * 1096)  # Fills the block to its last byte.
        archive.add_bytes("c", b"c" * 1000)
        archive.add_bytes("stored", b"s", compression="stored")
        archive.add_bytes("stored too", b"s", compression="stored")
        archive.add_bytes("d", b"d" * 1000)
        archive.add_bytes("nothing", b"")
        archive.add_bytes("other level", b"e" * 1000, level=1)
        archive.add_bytes("large", _noise(20_000))
        archive.add_bytes("f", b"f")

    data = _build(fill, block_size=4096)
    assert _blocks(data) == [
        ["a", "b"],
        ["c"],
        ["stored"],
        ["stored too"],
        ["d"],
        ["other level"],
        ["large"],
        ["f"],
    ]
    assert all(m.size is not None for m in _members(data))


def test_the_size_of_a_block_follows_the_level() -> None:
    def fill(archive: ArchiveWriter) -> None:
        for name in "abc":
            archive.add_bytes(name, bytes(9 << 20))

    assert _blocks(_build(fill, level="fast")) == [["a"], ["b"], ["c"]]
    assert _blocks(_build(fill, level="default")) == [["a", "b", "c"]]


def test_a_large_file_can_be_read_from_the_middle() -> None:
    """Each ``block_size`` bytes of it start the dictionary anew."""
    size, block = 6 << 20, 2 << 20
    content = _noise(size)
    data = bytearray(
        _build(lambda a: a.add_stream("a", io.BytesIO(content)), block_size=block)
    )
    # Damage near the start: a decode from there can't reach the end.
    data[2000:2016] = bytes(16)
    with archivey.open_archive(
        io.BytesIO(bytes(data)), seekable_members=True
    ) as reader:
        with reader.open("a") as stream:
            stream.seek(size - 100)
            assert stream.read(100) == content[-100:]
        with pytest.raises(ArchiveyError):
            reader.read("a")


def test_the_dictionary_is_no_larger_than_a_block() -> None:
    (member,) = _members(_build(lambda a: a.add_bytes("a", b"x"), block_size=1 << 20))
    assert member.compression[0].properties == b"\x10"  # 1 MiB
    (member,) = _members(_build(lambda a: a.add_bytes("a", b"x")))
    assert member.compression[0].properties == b"\x16"  # 8 MiB


@pytest.mark.parametrize("level", range(10))
def test_the_dictionary_of_each_level_is_liblzmas(level: int) -> None:
    import lzma

    filters = [{"id": lzma.FILTER_LZMA2, "preset": level}]
    prop = getattr(lzma, "_encode_filter_properties")(filters[0])  # noqa: B009
    assert sevenzip.Lzma2Encoder(level, 1 << 30).prop == prop


@pytest.mark.parametrize(
    "value",
    [0, 1, 0x7F, 0x80, 0x3FFF, 0x4000, 2**21, 2**32, 2**49, 2**56 - 1, 2**56, 2**63],
)
def test_numbers(value: int) -> None:
    assert _Cursor(sevenzip._number(value)).uint64() == value


def test_a_size_not_given_starts_a_block() -> None:
    """The next file's size can be unknown, and then it may not fit."""

    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", bytes(3000))
        archive.add_stream("unknown", io.BytesIO(bytes(2000)))
        archive.add_stream("known", io.BytesIO(bytes(2000)), size=2000)
        archive.add_stream("nothing", io.BytesIO())
        archive.add_bytes("b", b"x")
        archive.add_bytes("c", b"x", compression="lzma2", level="default")

    assert _blocks(_build(fill, block_size=4096)) == [
        ["a"],
        ["unknown", "known", "b", "c"],
    ]


def test_member_options() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"x")
        for wrong in (
            {"compression": "deflate"},
            {"compression": 8},
            {"compression": "stored", "level": 5},
            {"level": 10},
            {"level": "best"},
        ):
            for data in (b"", b"x"):
                with pytest.raises(ArchiveyUsageError):
                    archive.add_bytes("no", data, **wrong)  # ty: ignore[invalid-argument-type]

    assert [m.name for m in _members(_build(fill))] == ["a"]
    for wrong in (
        {"compression": "zstd"},
        {"level": 10},
        {"block_size": 100},
        {"block_size": "1M"},
    ):
        with pytest.raises(ArchiveyUsageError):
            create_archive(io.BytesIO(), "7z", **wrong)  # ty: ignore[invalid-argument-type]


def test_metadata() -> None:
    def one(member: ArchiveMember) -> tuple[ArchiveMember, tuple[str, ...]]:
        archive = create_archive(out := io.BytesIO(), "7z")
        archive.add_member(member, b"x")
        archive.close()
        (read,) = _members(out.getvalue())
        fields = [d.context.fields for d in archive.diagnostics.retained]  # ty: ignore[unresolved-attribute]
        return read, fields[0] if fields else ()

    whole = ArchiveMember(
        type=MemberType.FILE,
        name="a",
        mode=0o4750,
        modified=WHEN,
        accessed=WHEN + timedelta(days=1),
        ctime=WHEN + timedelta(days=2),
        windows_attrs=0x21,
    )
    read, lost = one(whole)
    assert lost == ()
    for field in ("mode", "modified", "accessed", "ctime"):
        assert getattr(read, field) == getattr(whole, field), field
    assert read.windows_attrs == 0x8021

    # With no mode they are stored as 7-Zip on Windows does, and nothing is lost.
    windows = whole.replace(mode=None, ctime=None, created=WHEN, windows_attrs=0x80020)
    read, lost = one(windows)
    assert lost == ()
    for field in ("mode", "created", "ctime", "windows_attrs"):
        assert getattr(read, field) == getattr(windows, field), field

    # A tool that reads this bit as a link would look for one in the data.
    read, lost = one(windows.replace(windows_attrs=0x420))
    assert read.windows_attrs == 0x20 and read.is_file
    assert lost == ("windows_attrs",)
    _, lost = one(whole.replace(windows_attrs=0x80020))
    assert lost == ("windows_attrs",)
    # A RAR from Windows can hold any bits. Readers take these for a Unix mode.
    for bits in (0o104777 << 16, 0o104777 << 16 | 0x8000, 0x8000, 0x20000000):
        read, lost = one(windows.replace(windows_attrs=bits | 0x20))
        assert read.mode is None and read.is_file, hex(bits)
        assert read.windows_attrs == (bits | 0x20) & 0x0FFF7FFF
        assert read.created == WHEN
        assert lost == ("windows_attrs",)
    old = datetime(1500, 6, 1, tzinfo=UTC)
    read, lost = one(whole.replace(modified=old, comment="note", uid=0, gid=5))
    assert lost == ("uid", "gid", "modified", "comment")
    assert read.modified is None
    # The "Created" field takes ctime where nothing else is in it.
    _, lost = one(whole.replace(ctime=old))
    assert lost == ("ctime",)
    _, lost = one(whole.replace(created=WHEN, ctime=old))
    assert lost == ()  # Documented: a source that has both has them on every file.
    read, lost = one(windows.replace(created=None, ctime=WHEN))
    assert read.created is None and lost == ("ctime",)
    _, lost = one(whole.replace(uid=0, gid=0))  # Root.
    assert lost == ("uid", "gid")
    _, lost = one(
        whole.replace(extra={TarExtra.PAX_HEADERS: {"SCHILY.xattr.user.a": "b"}})
    )
    assert lost == ("extra",)


def test_reproducible_output_loses_no_owner() -> None:
    archive = create_archive(io.BytesIO(), "7z", reproducible=True)
    archive.add_member(ArchiveMember(type=MemberType.FILE, name="a", uid=7), b"x")
    archive.close()
    assert not archive.diagnostics.counts


def test_a_lost_owner_is_reported_once() -> None:
    def fill(archive: ArchiveWriter) -> None:
        for name in "abc":
            archive.add_member(
                ArchiveMember(type=MemberType.FILE, name=name, uid=1, gid=1), b"x"
            )

    archive = create_archive(io.BytesIO(), "7z")
    fill(archive)
    archive.close()
    (report,) = archive.diagnostics.retained
    assert report.message == "7z cannot hold uid, gid of 'a'"

    # A policy that raises on it refuses each of them, not the first alone.
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.MEMBER_METADATA_DROPPED})
    config = archivey.ArchiveyConfig(diagnostic_policy=policy)
    with create_archive(io.BytesIO(), "7z", config=config) as archive:
        for _ in range(3):
            with pytest.raises(DiagnosticRaisedError):
                fill(archive)


def test_what_7z_cannot_hold() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"x")
        for member, reason in (
            (
                ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="a"),
                "no hard links",
            ),
            (
                ArchiveMember(
                    type=MemberType.OTHER,
                    name="f",
                    extra={EXTRA_SPECIAL_FILE_TYPE: "fifo"},
                ),
                "no special files",
            ),
            (ArchiveMember(type=MemberType.DIRECTORY, name="raw\udcff"), "not text"),
            # Every reader would take it for a file "c" in a folder "b".
            (ArchiveMember(type=MemberType.DIRECTORY, name="b\\c"), "backslash"),
        ):
            with pytest.raises(UnsupportedFeatureError, match=reason):
                archive.add_member(member)
        archive.add_bytes("\U0001f600", b"x")

    assert [m.name for m in _members(_build(fill))] == ["a", "\U0001f600"]


def test_same_calls_same_bytes(tmp_path: Path) -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"x" * 1000, modified=WHEN)
        archive.add_stream("b", io.BytesIO(_noise(200_000)))

    data = _build(fill, block_size=50_000)
    with create_archive(tmp_path / "out.7z", block_size=50_000) as archive:
        fill(archive)
    assert (tmp_path / "out.7z").read_bytes() == data


# -- where it is written, and what is left of an unfinished one --------------------------


def test_a_stream_keeps_what_was_before_the_archive() -> None:
    out = io.BytesIO(b"program")
    out.seek(0, io.SEEK_END)
    with create_archive(out, "7z") as archive:
        archive.add_bytes("a", b"x")
    assert out.tell() == len(out.getvalue())  # The caller goes on after it.
    assert out.getvalue().startswith(b"program7z")
    out.seek(0)
    with archivey.open_archive(out, format="7z") as reader:
        assert reader.read("a") == b"x"


def test_a_stream_that_cannot_go_back_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Pipe(io.RawIOBase):
        written = b""

        def writable(self) -> bool:
            return True

        def write(self, data: Any, /) -> int:
            self.written += bytes(data)
            return len(data)

    pipe = Pipe()
    with pytest.raises(StreamNotSeekableError, match="7z .* cannot seek"):
        create_archive(pipe, "7z")  # ty: ignore[invalid-argument-type]
    assert pipe.written == b""

    path = tmp_path / "log"
    path.write_bytes(b"old")
    with (
        path.open("ab") as stream,
        pytest.raises(StreamNotSeekableError, match="appends"),
    ):
        create_archive(stream, "7z")
    if os.name != "nt":  # As a shell's ">>" opens it.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        with (
            os.fdopen(fd, "wb") as stream,
            pytest.raises(StreamNotSeekableError, match="appends"),
        ):
            create_archive(stream, "7z")
    assert path.read_bytes() == b"old"

    # Windows has no fcntl, and a stream around another one shows no flags: what the
    # output does tells.
    monkeypatch.setattr(destination, "fcntl", None)
    for buffering in (-1, 0):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        with (
            os.fdopen(fd, "wb", buffering) as stream,
            pytest.raises(StreamNotSeekableError, match="appends"),
        ):
            create_archive(stream, "7z")  # ty: ignore[invalid-argument-type]

    # It says that it can seek. Better now than after the last member.
    with (
        gzip.open(tmp_path / "x.gz", "wb") as stream,
        pytest.raises(StreamNotSeekableError, match="refused to go back") as caught,
    ):
        create_archive(stream, "7z")  # ty: ignore[invalid-argument-type]
    assert isinstance(caught.value.__cause__, OSError)


def test_a_full_disk_is_not_a_stream_that_cannot_seek() -> None:
    """The last bytes of the index can wait in a buffer until the stream goes back."""

    class Disk(io.BytesIO):
        full = False

        def write(self, data: Any, /) -> int:
            if self.full:
                raise OSError(errno.ENOSPC, "No space left on device")
            return super().write(data)

    disk = Disk()
    # A BytesIO serves as the raw stream of a buffer.
    out = io.BufferedWriter(disk, 1 << 16)  # ty: ignore[invalid-argument-type]
    archive = create_archive(out, "7z")
    archive.add_bytes("a", b"x")
    disk.full = True
    with pytest.raises(OSError, match="No space") as caught:
        archive.close()
    assert caught.value.errno == errno.ENOSPC
    disk.full = False  # For the buffer, which writes as it is collected.


@pytest.mark.parametrize("kind", ["stream", "path"])
def test_a_patch_leaves_the_output_at_its_end(kind: str, tmp_path: Path) -> None:
    path, stream = tmp_path / "x", io.BytesIO()
    out = (
        StreamDestination(stream)
        if kind == "stream"
        else PathDestination(str(path), replace=False)
    )
    out.open()
    out.allow_patch("7z")
    out.write(b"....abc")
    out.patch(b"head")
    out.write(b"def")
    out.commit()
    written = stream.getvalue() if kind == "stream" else path.read_bytes()
    assert written == b"headabcdef"


@pytest.mark.parametrize("last", ["text", "archive"])
def test_failed_output_is_refused(last: str, tmp_path: Path) -> None:
    """Also when the last thing in it is a whole 7z, which a reader that searches the
    end for an index would find."""
    inner = _build(lambda a: a.add_bytes("inner", b"x"))
    out = io.BytesIO()
    with (
        pytest.raises(OSError, match="stop"),
        create_archive(out, "7z", compression="stored") as archive,
    ):
        archive.add_bytes("good", b"g" * 100)
        archive.add_bytes("last", inner if last == "archive" else b"text")
        raise OSError("stop")
    data = out.getvalue()
    assert data.startswith(b"7z\xbc\xaf\x27\x1c")
    with pytest.raises(ArchiveyError):
        archivey.open_archive(io.BytesIO(data))
    path = tmp_path / "out.7z"
    path.write_bytes(data)
    for program in SEVEN_ZIPS:
        assert run_7z(["l", str(path)], program=program).returncode != 0


def test_a_member_that_fails_ends_the_archive() -> None:
    archive = create_archive(out := io.BytesIO(), "7z")
    archive.add_bytes("good", b"g")
    with pytest.raises(ArchiveyUsageError, match="announced"):
        archive.add_stream("bad", io.BytesIO(bytes(5 << 20)), size=6 << 20)
    with pytest.raises(ArchiveyUsageError, match="cannot be"):
        archive.close()
    with pytest.raises(ArchiveyError):
        archivey.open_archive(io.BytesIO(out.getvalue()))


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_AS is enforced on Linux")
def test_one_compressor_at_a_time() -> None:
    """Each at level 9 takes 674 MB, and 370 MB at level 8, so no two of them fit under
    this limit."""
    code = """
import io, resource
from archivey.writing import create_archive
with open("/proc/self/statm") as f:
    now = int(f.read().split()[0]) * resource.getpagesize()
limit = now + (900 << 20)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
# The block has to be this large for the dictionary to be.
with create_archive(io.BytesIO(), "7z", level=9, block_size=64 << 20) as archive:
    archive.add_bytes("a", b"x")
    archive.add_bytes("b", b"x", level=8)
    archive.add_bytes("large", bytes((64 << 20) + 1))
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
