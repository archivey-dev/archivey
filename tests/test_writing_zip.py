"""``archivey.writing``: ZIP archives, read back by archivey, ``zipfile``, ``unzip`` and
7-Zip."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import zipfile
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
    PackageNotInstalledError,
    UnsupportedFeatureError,
)
from archivey.diagnostics import DiagnosticCode
from archivey.internal.streams.codecs import deps
from archivey.internal.writing import zip as zip_writer
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, CompressionAlgorithm, TarExtra
from archivey.writing import ArchiveWriter, create_archive
from tests.conftest import run_7z

if TYPE_CHECKING:
    from collections.abc import Callable

METHODS = [
    "stored",
    "deflate",
    "bzip2",
    "lzma",
    pytest.param(
        "zstd",
        marks=pytest.mark.skipif(
            not deps.zstd.available(), reason="zstd is not installed"
        ),
    ),
]
WHEN = datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC)
BIG = bytes(range(256)) * 12_000


class _Pipe(io.RawIOBase):
    """A stream that can only be read forward."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        return self._data.readinto(buffer)


def _build(fill: Callable[[ArchiveWriter], object], **kwargs: Any) -> bytes:
    out = io.BytesIO()
    with create_archive(out, "zip", **kwargs) as archive:
        fill(archive)
    return out.getvalue()


def _one(data: bytes) -> ArchiveMember:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        (member,) = reader.members()
    return member


def _check_with_tools(path: Path, method: str) -> None:
    if method in ("stored", "deflate", "bzip2") and shutil.which("unzip"):
        run = subprocess.run(["unzip", "-tq", path], check=False, capture_output=True)
        # 81: this build doesn't know the method. The unzip of macOS has no bzip2.
        assert run.returncode == 0 or (run.returncode, method) == (81, "bzip2")
    seven = shutil.which("7zz") or shutil.which("7z")
    if seven and method != "zstd":
        listed = run_7z(["t", str(path)], check=True, text=True, program=seven)
        assert "Warning" not in listed.stdout


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("method", METHODS)
def test_round_trip(method: str, known: bool, tmp_path: Path) -> None:
    path = tmp_path / "out.zip"
    with create_archive(path, compression=method) as archive:
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="d"))
        archive.add_bytes("d/a.txt", b"hello" * 50, modified=WHEN, mode=0o600)
        archive.add_stream("big", io.BytesIO(BIG), size=len(BIG) if known else None)
        archive.add_bytes("empty", b"")
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="caf\u00e9", link_target="big")
        )
    data = path.read_bytes()

    with archivey.open_archive(path) as reader:
        members = {m.name: m for m in reader.members()}
        assert list(members) == ["d/", "d/a.txt", "big", "empty", "caf\u00e9"]
        assert reader.verify_all().ok
        assert not reader.diagnostics.counts
        assert reader.read("big") == BIG
        assert members["caf\u00e9"].link_target == "big"
        assert members["d/a.txt"].mode == 0o600
        assert members["d/a.txt"].modified == WHEN
        assert members["d/a.txt"].compression[0].algo.value == method
    # A pipe too, unless a stored member of unknown size left no end to find.
    if known or method != "stored":
        pipe: Any = io.BufferedReader(_Pipe(data))
        read = {}
        with archivey.open_pipe(pipe) as reader:
            for member, stream in reader.stream_members():
                if stream is not None:
                    read[member.name] = stream.read()
        assert read["big"] == BIG
        assert read["d/a.txt"] == b"hello" * 50

    if method != "zstd":
        with zipfile.ZipFile(path) as oracle:
            assert oracle.testzip() is None
            assert oracle.read("big") == BIG
            assert oracle.getinfo("d/a.txt").external_attr >> 16 == 0o100600
    _check_with_tools(path, method)


def test_small_members_need_no_descriptor() -> None:
    data = _build(lambda a: a.add_stream("a", io.BytesIO(b"abc")))
    with zipfile.ZipFile(io.BytesIO(data)) as oracle:
        assert oracle.getinfo("a").flag_bits & 8 == 0
    data = _build(lambda a: a.add_bytes("a", BIG))
    with zipfile.ZipFile(io.BytesIO(data)) as oracle:
        assert oracle.getinfo("a").flag_bits & 8


def test_empty_archive() -> None:
    data = _build(lambda _: None)
    assert data == b"PK\x05\x06" + bytes(18)


def test_member_options() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("s", b"x" * 100, compression="stored")
        archive.add_bytes("b", b"x" * 100, compression=CompressionAlgorithm.BZIP2)
        archive.add_bytes("d", b"x" * 100, level="max")
        archive.add_bytes("m", b"x" * 100, compression="bzip2", level=1)
        for wrong in (
            {"compression": "brotli"},
            {"compression": 8},
            {"compression": "stored", "level": 5},
            {"compression": "deflate", "level": 10},
            {"level": "best"},
        ):
            with pytest.raises(ArchiveyUsageError):
                archive.add_bytes("no", b"x", **wrong)  # ty: ignore[invalid-argument-type]

    with zipfile.ZipFile(io.BytesIO(_build(fill, level=1))) as oracle:
        assert oracle.testzip() is None
        assert [i.compress_type for i in oracle.infolist()] == [0, 12, 8, 12]


def test_tar_refuses_a_members_own_compression() -> None:
    archive = create_archive(io.BytesIO(), "tar")
    with pytest.raises(ArchiveyUsageError, match="as a whole"):
        archive.add_bytes("a", b"", compression="deflate")
    with pytest.raises(ArchiveyUsageError, match="as a whole"):
        archive.add_bytes("a", b"", level=1)
    with pytest.raises(ArchiveyUsageError, match="as a whole"):
        create_archive(io.BytesIO(), "tar", compression="deflate")
    archive.close()


def test_stored_of_unknown_size_to_a_stream_is_refused(tmp_path: Path) -> None:
    def fill(archive: ArchiveWriter) -> None:
        with pytest.raises(ArchiveyUsageError, match="needs size="):
            archive.add_stream("a", io.BytesIO(b"x"))
        archive.add_stream("a", io.BytesIO(b"x"), size=1)

    assert _one(_build(fill, compression="stored")).size == 1


@pytest.mark.parametrize(
    "when",
    [
        WHEN,
        WHEN + timedelta(microseconds=123_456),
        datetime(1975, 1, 1, tzinfo=UTC),
        datetime(1960, 1, 1, tzinfo=UTC),
        datetime(2050, 1, 1, tzinfo=UTC),
        datetime(2024, 5, 6, 7, 8, 10),  # No zone: ZIP's own kind of time.
        datetime(2150, 1, 1, tzinfo=UTC),
        # What the DOS field cannot hold of a time without a zone.
        datetime(2024, 5, 6, 7, 8, 9),
        datetime(1970, 5, 6, 7, 8, 9),
    ],
)
def test_times(when: datetime) -> None:
    read = _one(_build(lambda a: a.add_bytes("a", b"", modified=when)))
    if when.microsecond:
        # The archive holds the fraction, in the NTFS field. archivey's reader prefers
        # the whole seconds of the other field, as other tools do.
        ticks = (int(when.timestamp()) + 11_644_473_600) * 10**7 + 1_234_560
        assert ticks.to_bytes(8, "little") in _build(
            lambda a: a.add_bytes("a", b"", modified=when)
        )
        when = when.replace(microsecond=0)
    if when.tzinfo is None and read.modified is not None and read.modified.tzinfo:
        when = when.astimezone()  # Stored as this machine's local time.
        assert when.second % 2 or when.year < 1980
    assert read.modified == when


def test_times_without_a_zone_are_all_kept() -> None:
    times = {
        "modified": datetime(2024, 5, 6, 7, 8, 9, 500_000),
        "accessed": datetime(2024, 5, 7, 1, 2, 3),
        "created": datetime(2020, 1, 1, 1, 1, 1),
    }
    member = ArchiveMember(type=MemberType.FILE, name="a", **times)
    archive = create_archive(out := io.BytesIO(), "zip")
    archive.add_member(member, b"")
    archive.close()
    assert not archive.diagnostics.counts
    read = _one(out.getvalue())
    assert read.accessed == times["accessed"].astimezone()
    # The NTFS field holds this one, which archivey's reader does not read.
    ticks = (int(times["created"].timestamp()) + 11_644_473_600) * 10**7
    assert ticks.to_bytes(8, "little") in out.getvalue()


def test_a_time_before_1601_is_reported() -> None:
    old = datetime(1500, 6, 1, tzinfo=UTC)
    member = ArchiveMember(type=MemberType.FILE, name="a", modified=old, created=old)
    archive = create_archive(io.BytesIO(), "zip")
    archive.add_member(member, b"")
    archive.close()
    (record,) = archive.diagnostics.retained
    assert record.context.fields == ("modified", "created")  # ty: ignore[unresolved-attribute]


@pytest.mark.parametrize("size", [5_000, 5_000_000], ids=["held", "streamed"])
@pytest.mark.parametrize("failure", ["short", "raises"])
def test_a_member_that_fails_on_a_stream_is_seen(size: int, failure: str) -> None:
    class Failing(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            data = super().read(n)
            if not data and failure == "raises":
                raise OSError("stop")
            return data

    archive = create_archive(out := io.BytesIO(), "zip", compression="stored")
    archive.add_bytes("good", b"g")
    with pytest.raises((OSError, ArchiveyUsageError)):
        archive.add_stream("bad", Failing(b"b" * size), size=size + 5)
    data = out.getvalue()
    # Either a header with a missing byte, or the member's own header and part of it.
    unfinished = data.endswith(b"archivey-incomplete-archive")
    assert unfinished is (size == 5_000)
    assert (b"bad" in data) is not unfinished


def test_metadata() -> None:
    member = ArchiveMember(
        type=MemberType.FILE,
        name="a",
        modified=WHEN,
        accessed=WHEN + timedelta(days=1),
        uid=1000,
        gid=70_000,
        windows_attrs=0x22,
        comment="caf\u00e9",
        uname="me",
        ctime=WHEN,
    )
    archive = create_archive(out := io.BytesIO(), "zip")
    archive.add_member(member, b"")
    archive.close()
    read = _one(out.getvalue())
    for field in ("modified", "accessed", "uid", "gid", "comment"):
        assert getattr(read, field) == getattr(member, field), field
    # The numbers stand for the names, and no tool can restore a ctime. Reported, they
    # would hide every other loss of a packed folder.
    assert not archive.diagnostics.counts


@pytest.mark.parametrize(("attrs", "reported"), [(0x27, False), (0x820, True)])
def test_windows_attributes(attrs: int, reported: bool) -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", windows_attrs=attrs)
    link = member.replace(
        name="l", type=MemberType.SYMLINK, link_target="a", windows_attrs=0x400
    )
    out = io.BytesIO()
    with create_archive(out, "zip") as archive:
        archive.add_member(link)
        archive.add_member(member, b"")
    assert bool(archive.diagnostics.counts) is reported
    info = zipfile.ZipFile(io.BytesIO(out.getvalue())).getinfo("a")
    assert info.external_attr & 0xFFFF == attrs & 0xFF


def test_a_tar_members_comment_is_kept() -> None:
    headers = {TarExtra.PAX_HEADERS: {"comment": "note"}}
    member = ArchiveMember(type=MemberType.FILE, name="a", extra=headers)  # ty: ignore[invalid-argument-type]
    out = io.BytesIO()
    with create_archive(out, "zip") as archive:
        archive.add_member(member, b"")
    assert _one(out.getvalue()).comment == "note"


def test_an_owner_of_names_alone_is_reported() -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", uname="me", gname="us")
    archive = create_archive(io.BytesIO(), "zip")
    archive.add_member(member, b"")
    archive.close()
    (record,) = archive.diagnostics.retained
    assert record.code is DiagnosticCode.MEMBER_METADATA_DROPPED
    assert record.context.fields == ("uname", "gname")  # ty: ignore[unresolved-attribute]


def test_what_zip_cannot_hold() -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"x")
        for member in (
            ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="a"),
            ArchiveMember(
                type=MemberType.OTHER, name="f", extra={EXTRA_SPECIAL_FILE_TYPE: "fifo"}
            ),
        ):
            with pytest.raises(UnsupportedFeatureError, match="ZIP has no"):
                archive.add_member(member)
        with pytest.raises(UnsupportedFeatureError, match="not text"):
            archive.add_bytes("raw\udcff", b"")

    assert _one(_build(fill)).name == "a"


def test_reproducible_does_not_depend_on_the_time_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    if not hasattr(time, "tzset"):
        pytest.skip("needs tzset")

    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a", b"x", modified=WHEN)

    outputs = set()
    try:
        for zone in ("UTC", "<-03>3", "<+09>-9"):
            monkeypatch.setenv("TZ", zone)
            time.tzset()
            outputs.add(_build(fill, reproducible=True))
            assert _one(_build(fill)).modified == WHEN
    finally:
        monkeypatch.undo()
        time.tzset()
    assert len(outputs) == 1


def test_many_members_use_zip64(tmp_path: Path) -> None:
    path = tmp_path / "many.zip"
    with create_archive(path) as archive:
        for i in range(66_000):
            archive.add_bytes(str(i), b"")
    with zipfile.ZipFile(path) as oracle:
        assert len(oracle.infolist()) == 66_000
    with archivey.open_archive(path) as reader:
        assert len(reader.members()) == 66_000
    _check_with_tools(path, "stored")


def test_a_large_announced_size_uses_64_bit_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(zip_writer, "_ZIP64_FROM", 2_000_000)
    path = tmp_path / "wide.zip"
    for method in ("stored", "deflate"):
        with create_archive(path, compression=method, overwrite="replace") as archive:
            archive.add_bytes("big", BIG)
        with archivey.open_archive(path) as reader:
            assert reader.read("big") == BIG
            assert not reader.diagnostics.counts
        _check_with_tools(path, method)


@pytest.mark.parametrize("extra", [b"", b"x" * 5000, BIG], ids=["none", "small", "big"])
def test_failed_output_is_refused(extra: bytes, tmp_path: Path) -> None:
    out = io.BytesIO()
    path = tmp_path / "out.zip"
    for dest in (out, path):
        with (
            pytest.raises(OSError, match="stop"),
            create_archive(dest, "zip") as archive,
        ):
            archive.add_bytes("good", b"g" * 100)
            archive.add_bytes("more", extra)
            raise OSError("stop")
    assert os.listdir(tmp_path) == []
    data = out.getvalue()
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(data))
    with (
        pytest.raises(ArchiveyError),
        archivey.open_archive(io.BytesIO(data)) as reader,
    ):
        reader.members()
    # A reader that walks the members meets one whose data is missing.
    assert data.endswith(b"archivey-incomplete-archive")
    pipe: Any = io.BufferedReader(_Pipe(data))
    with (
        pytest.raises(ArchiveyError),
        archivey.open_pipe(pipe) as reader,
    ):
        for _, stream in reader.stream_members():
            assert stream is None or stream.read() is not None
    path.write_bytes(data)
    if shutil.which("unzip"):
        run = subprocess.run(["unzip", "-t", path], check=False, capture_output=True)
        assert run.returncode != 0


def test_an_owner_no_reader_takes_is_dropped() -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", uid=2**32, gid=5)
    out = io.BytesIO()
    with create_archive(out, "zip") as archive:
        archive.add_member(member, b"")
    context = archive.diagnostics.retained[0].context
    assert context.fields == ("uid", "gid")  # ty: ignore[unresolved-attribute]
    with archivey.open_archive(io.BytesIO(out.getvalue())) as reader:
        assert reader.members()[0].uid is None
        assert not reader.diagnostics.retained


def test_a_missing_compressor_costs_only_its_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = io.BytesIO()
    with create_archive(out, "zip") as archive:
        with monkeypatch.context() as patched:
            patched.setattr(deps.zstd, "load", lambda: None)
            with pytest.raises(PackageNotInstalledError):
                archive.add_bytes("a", b"x", compression="zstd")
        archive.add_bytes("b", b"x")
    assert zipfile.ZipFile(io.BytesIO(out.getvalue())).namelist() == ["b"]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux"
)
def test_one_compressor_at_a_time() -> None:
    """Each of LZMA's at level 9 takes 674 MB, so two don't fit under this limit."""
    code = """
import io, resource
from archivey.writing import create_archive
with open("/proc/self/statm") as f:
    now = int(f.read().split()[0]) * resource.getpagesize()
limit = now + (900 << 20)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
with create_archive(io.BytesIO(), "zip", compression="lzma", level=9) as archive:
    for name in "abc":
        archive.add_bytes(name, b"data")
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("compression", [None, "bzip2"])
def test_a_wrong_level_is_refused_for_a_member_with_no_data(compression: Any) -> None:
    with create_archive(io.BytesIO(), "zip") as archive:
        for level in ("bogus", 99):
            with pytest.raises(ArchiveyUsageError, match="level="):
                archive.add_bytes("a", b"", compression=compression, level=level)  # type: ignore[arg-type]
            # A folder or a link has no data either.
            folder = ArchiveMember(type=MemberType.DIRECTORY, name="d/")
            with pytest.raises(ArchiveyUsageError, match="level="):
                archive.add_member(folder, compression=compression, level=level)  # type: ignore[arg-type]
        archive.add_bytes("a", b"", compression=compression, level="max")
