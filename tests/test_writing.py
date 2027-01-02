"""``archivey.writing``: TAR archives and single compressed streams.

Every kind of output is read back by archivey and by an independent reader: Python's
``tarfile``, GNU tar and 7-Zip where they are installed, and the standard library's
decompressors.
"""

from __future__ import annotations

import bz2
import errno
import gzip
import io
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import tracemalloc
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    MemberType,
    UnsupportedFeatureError,
)
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import DiagnosticRaisedError
from archivey.internal.streams.codecs import deps
from archivey.internal.writing import destination, exclusive_rename, tar
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, OverwritePolicy, TarExtra
from archivey.writing import ArchiveWriter, create_archive, create_stream
from tests.conftest import run_7z

if TYPE_CHECKING:
    from collections.abc import Callable

needs_zstd = pytest.mark.skipif(
    not deps.zstd.available(), reason="zstd is not installed"
)
#: GNU tar on Linux, bsdtar on Windows and macOS.
TAR = shutil.which("tar")
GNU_TAR = (
    TAR is not None
    and "GNU tar"
    in subprocess.run(
        ["tar", "--version"], capture_output=True, text=True, check=False
    ).stdout
)

TAR_FORMATS = [
    "tar",
    "tar.gz",
    "tar.bz2",
    "tar.xz",
    pytest.param("tar.zst", marks=needs_zstd),
]
STREAM_FORMATS = ["gz", "bz2", "xz", pytest.param("zst", marks=needs_zstd)]

WHEN = datetime(2024, 5, 6, 7, 8, 9, tzinfo=UTC)


def _decompress(data: bytes, fmt: str) -> bytes:
    """The stdlib's reading of a compressed file, which refuses a cut one."""
    if fmt.endswith("gz"):
        return gzip.decompress(data)
    if fmt.endswith("bz2"):
        return bz2.decompress(data)
    if fmt.endswith("xz"):
        return lzma.decompress(data)
    if fmt.endswith("zst"):
        return deps.zstd.load().decompress(data)
    return data


def _build(fmt: str, fill: Callable[[ArchiveWriter], object], **kwargs: Any) -> bytes:
    out = io.BytesIO()
    with create_archive(out, fmt, **kwargs) as archive:
        fill(archive)
    return out.getvalue()


def _stdlib(data: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {info.name: info for info in tar}


def _listing(data: bytes, fmt: str | None = None) -> dict[str, ArchiveMember]:
    with archivey.open_archive(io.BytesIO(data), format=fmt) as reader:
        return {m.name: m for m in reader.members()}


class _WriteOnly:
    """A pipe: it takes bytes and offers nothing else."""

    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> int:
        self.data += bytes(data)
        return len(data)


class _Breaking(io.RawIOBase):
    """Gives ``good`` and then fails, as a source whose checksum is wrong does."""

    def __init__(self, good: bytes) -> None:
        self._good = io.BytesIO(good)

    def read(self, size: int = -1) -> bytes:
        data = self._good.read(size)
        if not data:
            raise OSError("bad source")
        return data


# -- archives that are complete ---------------------------------------------------------


@pytest.mark.parametrize("fmt", TAR_FORMATS)
def test_round_trip(fmt: str, tmp_path: Path) -> None:
    path = tmp_path / f"out.{fmt}"
    big = os.urandom(3_000_000)
    with create_archive(path) as archive:
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name="d"))
        archive.add_bytes("d/a.txt", b"hello", modified=WHEN, mode=0o600)
        archive.add_stream("d/big", io.BytesIO(big), size=len(big))
        archive.add_bytes("empty", b"")
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="link", link_target="d/a.txt")
        )
        archive.add_member(
            ArchiveMember(type=MemberType.HARDLINK, name="hard", link_target="d/a.txt")
        )
        assert not path.exists()  # Only a complete archive appears at its path.
    assert os.listdir(tmp_path) == [path.name]

    with archivey.open_archive(path) as reader:
        assert [m.name for m in reader.members()] == [
            "d/",
            "d/a.txt",
            "d/big",
            "empty",
            "link",
            "hard",
        ]
        assert reader.read("d/a.txt") == b"hello"
        assert reader.read("d/big") == big
        assert reader.read("hard") == b"hello"
        member = reader.get("d/a.txt")
        assert member is not None
        assert (member.modified, member.mode) == (WHEN, 0o600)
    with archivey.open_archive(path) as reader:
        assert reader.verify_all().ok
        assert not reader.diagnostics.counts

    data = _decompress(path.read_bytes(), fmt)
    assert len(data) % 10240 == 0
    infos = _stdlib(data)
    assert infos["link"].linkname == "d/a.txt"
    assert infos["hard"].islnk()
    assert infos["d"].mode == 0o755

    if TAR:
        (tmp_path / "plain.tar").write_bytes(data)
        out = tmp_path / "x"
        out.mkdir()
        subprocess.run(
            [TAR, "-xf", "../plain.tar"], cwd=out, check=True, capture_output=True
        )
        assert (out / "d/big").read_bytes() == big
        assert (out / "link").readlink() == Path("d/a.txt")


@pytest.mark.parametrize("fmt", TAR_FORMATS)
def test_empty_archive(fmt: str) -> None:
    data = _build(fmt, lambda _: None)
    # Nothing but zeros is no TAR anyone can recognize, so the format is given.
    assert _listing(data, fmt) == {}
    assert _decompress(data, fmt) == b"\0" * 10240


NAMES = [
    "a" * 100,
    "a" * 101,
    "d" * 90 + "/" + "f" * 90,  # Fits ustar's prefix.
    "d" * 155 + "/" + "f" * 100,
    "d" * 156 + "/" + "f" * 100,
    "/".join(["long"] * 80),
    "caf\u00e9/\u65e5\u672c.txt",
    "caf\u00e9" * 60,
    "back\\slash",
    " spaces and\nnewline ",
    "raw\udcff\udcfe",
]


@pytest.mark.parametrize("name", NAMES)
def test_names(name: str) -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes(name, b"x")
        archive.add_member(
            ArchiveMember(type=MemberType.SYMLINK, name="s", link_target=name)
        )
        archive.add_member(ArchiveMember(type=MemberType.DIRECTORY, name=name + "x"))

    data = _build("tar", fill)
    infos = _stdlib(data)
    assert set(infos) == {name, "s", name + "x"}
    assert infos["s"].linkname == name
    members = _listing(data)
    if "\udcff" not in name:
        assert set(members) == {name, "s", name + "x/"}
        assert members["s"].link_target == name
    if TAR and GNU_TAR:
        listed = subprocess.run(
            [TAR, "-tf", "-", "--quoting-style=literal", "--null"],
            input=data,
            capture_output=True,
            check=True,
        ).stdout
        assert name.encode("utf-8", "surrogateescape") in listed


@pytest.mark.parametrize(
    "when",
    [
        WHEN,
        WHEN + timedelta(microseconds=1),
        WHEN + timedelta(microseconds=500_000),
        datetime(1969, 12, 31, 23, 59, 58, 250_000, tzinfo=UTC),
        datetime(1900, 1, 1, tzinfo=UTC),
        datetime(2300, 1, 1, tzinfo=UTC),
        datetime(2024, 5, 6, tzinfo=timezone(timedelta(hours=-3))),
    ],
)
def test_times_are_exact(when: datetime) -> None:
    member = ArchiveMember(
        type=MemberType.FILE, name="a", modified=when, accessed=when, ctime=when
    )
    data = _build("tar", lambda a: a.add_member(member, b""))
    read = _listing(data)["a"]
    assert (read.modified, read.accessed, read.ctime) == (when, when, when)
    assert _stdlib(data)["a"].mtime == pytest.approx(when.timestamp())


def test_a_time_that_is_not_given_is_zero_in_every_header() -> None:
    """Not blank: p7zip 16.02 takes a header with a blank time for damage."""
    long = "n" * 150
    data = _build("tar", lambda a: a.add_bytes(long, b"x"))
    # The pax header, its records, the member's own header.
    assert [data[at + 136 : at + 148] for at in (0, 1024)] == [b"0" * 11 + b"\0"] * 2
    assert _listing(data)[long].modified == datetime(1970, 1, 1, tzinfo=UTC)
    assert _stdlib(data)[long].mtime == 0


def test_metadata_round_trip() -> None:
    member = ArchiveMember(
        type=MemberType.FILE,
        name="a",
        mode=0o4755,
        uid=3_000_000,
        gid=20,
        uname="davi" * 10,
        gname="b\u00e4r",
        created=WHEN,
        comment="note",
        extra={TarExtra.PAX_HEADERS: {"SCHILY.xattr.user.x": "v", "path": "evil"}},
    )
    read = _listing(_build("tar", lambda a: a.add_member(member, b"1")))["a"]
    for field in ("mode", "uid", "gid", "uname", "gname", "created"):
        assert getattr(read, field) == getattr(member, field), field
    headers = read.extra[TarExtra.PAX_HEADERS]
    assert headers["SCHILY.xattr.user.x"] == "v"
    assert headers["comment"] == "note"  # The reader has no field for it.


def test_special_files() -> None:
    def fill(archive: ArchiveWriter) -> None:
        for kind, extra in (
            ("fifo", {}),
            ("char_device", {TarExtra.DEVMAJOR: 1, TarExtra.DEVMINOR: 3}),
            ("block_device", {TarExtra.DEVMAJOR: 8, TarExtra.DEVMINOR: 0}),
        ):
            archive.add_member(
                ArchiveMember(
                    type=MemberType.OTHER,
                    name=kind,
                    extra={EXTRA_SPECIAL_FILE_TYPE: kind, **extra},
                )
            )
        for kind in ("socket", "char_device"):  # The second has no numbers.
            with pytest.raises(UnsupportedFeatureError, match=kind + "|numbers"):
                archive.add_member(
                    ArchiveMember(
                        type=MemberType.OTHER,
                        name=f"no {kind}",
                        extra={EXTRA_SPECIAL_FILE_TYPE: kind},
                    )
                )

    infos = _stdlib(_build("tar", fill))
    assert set(infos) == {"fifo", "char_device", "block_device"}
    assert infos["fifo"].isfifo()
    assert (infos["char_device"].devmajor, infos["char_device"].devminor) == (1, 3)


def test_size_past_8_gib() -> None:
    # Only the header is written: the point is the size field.
    out = _WriteOnly()
    archive = create_archive(out, "tar")  # ty: ignore[invalid-argument-type]
    size = 9 * 1024**3
    with pytest.raises(OSError, match="bad source"):
        archive.add_stream("big", _Breaking(b"x"), size=size)  # ty: ignore[invalid-argument-type]
    with tarfile.open(fileobj=io.BytesIO(out.data)) as tar:
        info = tar.next()
        assert info is not None
        assert info.size == size


@pytest.mark.parametrize("fmt", TAR_FORMATS)
def test_same_calls_same_bytes(fmt: str, tmp_path: Path) -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("a" * 200, b"x" * 100_000, modified=WHEN)

    first = _build(fmt, fill)
    assert _build(fmt, fill) == first
    with create_archive(tmp_path / "other-name", fmt) as archive:
        fill(archive)
    assert (tmp_path / "other-name").read_bytes() == first


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
def test_what_depends_on_the_machines_time_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def build(when: datetime, fmt: str = "tar", **kwargs: Any) -> set[bytes]:
        found = set()
        for zone in ("UTC", "<-03>3"):
            with monkeypatch.context() as patched:
                patched.setenv("TZ", zone)
                time.tzset()
                out = io.BytesIO()
                with create_archive(out, fmt, **kwargs) as archive:
                    archive.add_bytes("a", b"x", modified=when)
                found.add(out.getvalue())
        time.tzset()
        return found

    assert len(build(WHEN)) == 1
    assert len(build(WHEN.replace(tzinfo=None))) == 2
    assert len(build(WHEN.replace(tzinfo=None), reproducible=True)) == 1
    # A ZIP's DOS field has no zone, and holds the local time.
    assert len(build(WHEN, "zip")) == 2
    assert len(build(WHEN, "zip", reproducible=True)) == 1


def test_reproducible(monkeypatch: pytest.MonkeyPatch) -> None:
    def fill(archive: ArchiveWriter) -> None:
        archive.add_member(
            ArchiveMember(
                type=MemberType.FILE,
                name="a",
                mode=0o4711,
                uid=5,
                uname="me",
                modified=WHEN,
                accessed=WHEN,
            ),
            b"",
        )

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    read = _listing(_build("tar", fill, reproducible=True))["a"]
    assert read.modified == datetime(1980, 1, 1, tzinfo=UTC)
    assert (read.mode, read.uid, read.uname, read.accessed) == (0o755, 0, None, None)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1000000000")
    read = _listing(_build("tar", fill, reproducible=True))["a"]
    assert read.modified == datetime.fromtimestamp(1_000_000_000, UTC)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "soon")
    with pytest.raises(ArchiveyUsageError, match="SOURCE_DATE_EPOCH"):
        _build("tar", fill, reproducible=True)


@pytest.mark.parametrize("level", ["fast", "default", "max", 1, 9])
@pytest.mark.parametrize("fmt", TAR_FORMATS[1:])
def test_levels(fmt: str, level: Any) -> None:
    data = _build(fmt, lambda a: a.add_bytes("a", b"abc" * 1000), level=level)
    assert _listing(data)["a"].size == 3000


def test_memory_stays_flat() -> None:
    class Zeros(io.RawIOBase):
        left = 60_000_000

        def read(self, size: int = -1) -> bytes:
            size = min(size, self.left)
            self.left -= size
            return bytes(size)

    class Null:
        def write(self, data: bytes) -> int:
            return len(data)

    with create_archive(Null(), "tar") as archive:  # ty: ignore[invalid-argument-type]
        tracemalloc.start()
        try:
            archive.add_stream("z", Zeros(), size=Zeros.left)  # ty: ignore[invalid-argument-type]
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert peak < 8_000_000


# -- archives that failed ---------------------------------------------------------------


def _fail_mid_member(archive: ArchiveWriter) -> None:
    archive.add_bytes("good", b"g" * 5000)
    archive.add_stream("bad", _Breaking(b"b" * 700), size=700)  # ty: ignore[invalid-argument-type]


def _fail_between(archive: ArchiveWriter) -> None:
    archive.add_bytes("good", b"g" * 5000)
    raise OSError("bad source")


def _fail_at_once(archive: ArchiveWriter) -> None:
    raise OSError("bad source")


FAILURES = [_fail_mid_member, _fail_between, _fail_at_once]


@pytest.mark.parametrize("fail", FAILURES)
@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("fmt", TAR_FORMATS)
def test_failure_leaves_the_path_alone(
    fail: Callable[[ArchiveWriter], None], exists: bool, fmt: str, tmp_path: Path
) -> None:
    path = tmp_path / f"out.{fmt}"
    if exists:
        path.write_bytes(b"old")
    with (
        pytest.raises(OSError, match="bad source"),
        create_archive(path, overwrite="replace") as archive,
    ):
        fail(archive)
    assert os.listdir(tmp_path) == ([path.name] if exists else [])
    if exists:
        assert path.read_bytes() == b"old"


@pytest.mark.parametrize("fail", FAILURES)
@pytest.mark.parametrize("fmt", TAR_FORMATS)
def test_failed_stream_output_is_refused(
    fail: Callable[[ArchiveWriter], None], fmt: str, tmp_path: Path
) -> None:
    out = _WriteOnly()
    with (
        pytest.raises(OSError, match="bad source"),
        create_archive(out, fmt) as archive,  # ty: ignore[invalid-argument-type]
    ):
        fail(archive)
    data = out.data
    assert data

    try:
        with archivey.open_archive(io.BytesIO(data), format=fmt) as reader:
            complete = reader.verify_all().ok
    except ArchiveyError:
        complete = False
    assert not complete

    with pytest.raises((tarfile.TarError, EOFError, OSError, lzma.LZMAError)):
        if fmt == "tar.zst":
            data = b""  # tarfile reads zstd from Python 3.14 on.
            raise EOFError
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(tmp_path / "x", filter="data")

    if TAR and fmt in ("tar", "tar.gz", "tar.bz2", "tar.xz"):
        flag = {"tar": [], "tar.gz": ["-z"], "tar.bz2": ["-j"], "tar.xz": ["-J"]}[fmt]
        run = subprocess.run(
            [TAR, *flag, "-tf", "-"], input=data, capture_output=True, check=False
        )
        assert run.returncode != 0


def test_a_caught_failure_cannot_be_closed_over(tmp_path: Path) -> None:
    path = tmp_path / "out.tar"
    archive = create_archive(path)
    with pytest.raises(OSError, match="bad source"):
        _fail_mid_member(archive)
    for call in (
        lambda: archive.add_bytes("next", b""),
        archive.close,
        archive.close,
    ):
        with pytest.raises(ArchiveyUsageError, match="cannot be"):
            call()
    archive.abort()
    assert os.listdir(tmp_path) == []
    with pytest.raises(ArchiveyUsageError), create_archive(path) as archive:  # noqa: SIM117
        with pytest.raises(OSError, match="bad source"):
            _fail_mid_member(archive)


@pytest.mark.parametrize("extra", [-1, 1])
@pytest.mark.parametrize("size", [1, 10, 2 << 20])
def test_wrong_size(extra: int, size: int) -> None:
    out = io.BytesIO()
    archive = create_archive(out, "tar")
    with pytest.raises(ArchiveyUsageError, match="announced"):
        archive.add_stream("a", io.BytesIO(bytes(size + extra)), size=size)
    archive.abort()
    with pytest.raises(tarfile.TarError):
        _stdlib(out.getvalue())


def test_bytes_of_another_size_than_the_member_says() -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", size=10)
    out = io.BytesIO()
    with create_archive(out, "tar") as archive:
        with pytest.raises(ArchiveyUsageError, match="got 3 bytes"):
            archive.add_member(member, b"abc")
        archive.add_member(member, b"0123456789")
        archive.add_member(member.replace(name="b", size=None), b"abc")
    with archivey.open_archive(io.BytesIO(out.getvalue())) as reader:
        assert [(m.name, m.size) for m in reader] == [("a", 10), ("b", 3)]


def test_a_view_with_steps() -> None:
    view = memoryview(b"abcdef")[::2]
    out = io.BytesIO()
    with create_archive(out, "tar") as archive:
        archive.add_bytes("a", view)
    with archivey.open_archive(io.BytesIO(out.getvalue())) as reader:
        assert reader.read("a") == b"ace"
    packed = io.BytesIO()
    with create_stream(packed, "gz") as stream:
        assert stream.write(view) == 3
    assert gzip.decompress(packed.getvalue()) == b"ace"


@pytest.mark.parametrize("exists", [False, True])
def test_a_replaced_file_is_safe_from_a_power_cut(
    exists: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The data is on the disk before the rename, and only a replacement pays."""
    path = tmp_path / "a.tar"
    events = []
    fsync, replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("sync"), fsync(fd)))
    monkeypatch.setattr(
        os, "replace", lambda a, b: (events.append("rename"), replace(a, b))
    )
    if exists:
        path.write_bytes(b"old")
    with create_archive(path, overwrite="replace" if exists else "error") as archive:
        archive.add_bytes("a", b"x")
    assert events == (["sync", "rename"] if exists else [])
    with archivey.open_archive(path) as reader:
        assert reader.read("a") == b"x"


@pytest.mark.skipif(not shutil.which("7z"), reason="needs 7z")
def test_7_zip_reads_it(tmp_path: Path) -> None:
    path = tmp_path / "a.tar"
    names = ["a.txt", "d/" + "n" * 150, "日本.txt"]
    with create_archive(path) as archive:
        for name in names:
            archive.add_bytes(name, name.encode())
    done = run_7z(["x", "-y", "-oout", path.name], cwd=tmp_path, check=True)
    if b"p7zip" in done.stdout:
        # The old port skips pax records, in the archives of Python's tarfile too: 16.02
        # cuts the long name, and reads the last one in the encoding of the locale.
        names = names[:1]
    for name in names:
        assert (tmp_path / "out" / name).read_bytes() == name.encode()


class _Interrupted(BaseException):
    pass


@pytest.mark.parametrize("error", [RuntimeError, _Interrupted])
def test_an_error_while_the_header_is_made_costs_one_member(
    error: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the member is out then, so what is there must not look complete."""
    make = tar.TarWriteBackend._header

    def failing(self: Any, member: ArchiveMember, size: int) -> bytes:
        if member.name == "bad":
            raise error
        return make(self, member, size)

    monkeypatch.setattr(tar.TarWriteBackend, "_header", failing)
    given_up, finished = io.BytesIO(), io.BytesIO()
    with pytest.raises(error), create_archive(given_up, "tar") as archive:
        archive.add_bytes("a", b"a")
        archive.add_bytes("bad", b"b")
    with create_archive(finished, "tar") as archive:
        archive.add_bytes("a", b"a")
        with pytest.raises(error):
            archive.add_bytes("bad", b"b")
        archive.add_bytes("c", b"c")
    with tarfile.open(fileobj=io.BytesIO(finished.getvalue())) as tf:
        assert tf.getnames() == ["a", "c"]
    with (
        pytest.raises(tarfile.ReadError),
        tarfile.open(fileobj=io.BytesIO(given_up.getvalue())) as tf,
    ):
        tf.getmembers()


@pytest.mark.parametrize(
    ("field", "value"),
    [("modified", 1.7e9), ("uid", "0"), ("uname", b"me"), ("comment", 1)],
)
def test_a_field_of_a_wrong_type_is_named(field: str, value: Any) -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", size=1, **{field: value})
    with create_archive(io.BytesIO(), "tar") as archive:
        with pytest.raises(ArchiveyUsageError, match=f"the member's {field}, but got"):
            archive.add_member(member, b"a")
        archive.add_bytes("a", b"a")


def test_a_name_is_what_is_stored() -> None:
    """The second name's surrogate escapes stand for the first one's UTF-8 bytes."""
    with create_archive(io.BytesIO(), "tar") as archive:
        archive.add_bytes("\u00e9", b"")
        with pytest.raises(ArchiveyUsageError, match="a second time"):
            archive.add_bytes("\udcc3\udca9", b"")


def test_errors_before_the_first_byte_leave_the_writer_usable() -> None:
    def fill(archive: ArchiveWriter) -> None:
        with pytest.raises(OSError, match="bad source"):
            archive.add_stream("a", _Breaking(b""), size=3)  # ty: ignore[invalid-argument-type]
        with pytest.raises(ArchiveyUsageError, match="needs size="):
            archive.add_stream("a", io.BytesIO(b""))
        with pytest.raises(UnsupportedFeatureError, match="UTF-16"):
            archive.add_bytes("\ud800", b"")
        with pytest.raises(UnsupportedFeatureError, match="link target"):
            archive.add_member(
                ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="\ud800")
            )
        with pytest.raises(ArchiveyUsageError, match="hard link"):
            archive.add_member(
                ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="later")
            )
        archive.add_bytes("a", b"ok")
        with pytest.raises(ArchiveyUsageError, match="second time"):
            archive.add_bytes("./a", b"")

    assert set(_listing(_build("tar", fill))) == {"a"}


@pytest.mark.parametrize(
    "name", ["", ".", "/etc/x", "a/../b", "..", "C:\\x", "c:/x", "a\0b", "dir/"]
)
def test_refused_names(name: str) -> None:
    with pytest.raises(ArchiveyUsageError, match="refuses the name"):
        _build("tar", lambda a: a.add_bytes(name, b""))


def test_an_archive_nobody_closed_is_given_up(tmp_path: Path) -> None:
    archive = create_archive(tmp_path / "out.tar")
    with pytest.warns(ResourceWarning, match="unclosed"):
        archive.__del__()
    assert os.listdir(tmp_path) == []


def test_reentry_is_refused() -> None:
    archive = create_archive(io.BytesIO(), "tar")

    class Reentrant(io.RawIOBase):
        def read(self, size: int = -1) -> bytes:
            archive.add_bytes("inner", b"")
            return b""

    with pytest.raises(ArchiveyUsageError, match="busy"):
        archive.add_stream("a", Reentrant(), size=0)  # ty: ignore[invalid-argument-type]
    archive.close()


def test_dropped_metadata_is_reported() -> None:
    member = ArchiveMember(type=MemberType.FILE, name="a", windows_attrs=2)
    archive = create_archive(io.BytesIO(), "tar")
    archive.add_member(member, b"")
    archive.close()
    assert archive.diagnostics.counts == {DiagnosticCode.MEMBER_METADATA_DROPPED: 1}

    policy = DiagnosticPolicy(raise_on={DiagnosticCode.MEMBER_METADATA_DROPPED})
    config = ArchiveyConfig(diagnostic_policy=policy)
    archive = create_archive(io.BytesIO(), "tar", config=config)
    with pytest.raises(DiagnosticRaisedError):
        archive.add_member(member, b"")
    archive.add_bytes("a", b"")  # Nothing was written for the refused one.
    archive.close()


@pytest.mark.parametrize(
    ("attrs", "type_", "reported"),
    [
        (0x800, MemberType.FILE, True),  # Compressed.
        (0x2000 | 0x20, MemberType.FILE, True),  # Not indexed.
        (0x20, MemberType.FILE, False),
        (0x80, MemberType.FILE, False),
        (0x10, MemberType.DIRECTORY, False),
        (0x400, MemberType.SYMLINK, False),
        (0x400, MemberType.FILE, True),
    ],
)
def test_windows_attributes_that_are_lost(
    attrs: int, type_: MemberType, reported: bool
) -> None:
    link = "a" if type_ is MemberType.SYMLINK else None
    member = ArchiveMember(type=type_, name="m", windows_attrs=attrs, link_target=link)
    with create_archive(io.BytesIO(), "tar") as archive:
        archive.add_member(member, b"" if type_ is MemberType.FILE else None)
    assert bool(archive.diagnostics.counts) is reported


def test_a_hard_link_has_its_files_metadata(tmp_path: Path) -> None:
    file = ArchiveMember(
        type=MemberType.FILE,
        name="run",
        mode=0o755,
        uid=os.getuid() if hasattr(os, "getuid") else 0,
        gid=os.getgid() if hasattr(os, "getgid") else 0,
        uname="someone",
        gname="group",
        modified=WHEN,
        created=WHEN,
    )
    link = ArchiveMember(type=MemberType.HARDLINK, name="b", link_target="run")
    with create_archive(tmp_path / "x.tar") as archive:
        archive.add_member(file, b"1")
        archive.add_member(link)
        archive.add_member(file.replace(type=link.type, name="c", link_target="./run"))
        assert archive.diagnostics.counts == {}
        other = link.replace(name="d", mode=0o600, modified=WHEN.replace(year=1999))
        archive.add_member(other)
    (dropped,) = archive.diagnostics.retained
    assert dropped.context.fields == ("mode", "modified")  # ty: ignore[unresolved-attribute]

    members = _listing((tmp_path / "x.tar").read_bytes())
    for name in "bcd":
        for field in ("mode", "uid", "gid", "uname", "gname", "modified", "created"):
            assert getattr(members[name], field) == getattr(file, field), (name, field)
    with tarfile.open(tmp_path / "x.tar") as tar:
        tar.extractall(tmp_path / "out", filter="tar")
    st = (tmp_path / "out/run").stat()
    assert st.st_mtime == pytest.approx(WHEN.timestamp(), abs=1)
    if os.name != "nt":
        assert st.st_mode & 0o777 == 0o755


@pytest.mark.parametrize("reproducible", [False, True])
def test_a_hard_link_that_loses_nothing_is_not_reported(reproducible: bool) -> None:
    file = ArchiveMember(type=MemberType.FILE, name="f", mode=0o755, modified=WHEN)
    link = ArchiveMember(type=MemberType.HARDLINK, name="h", link_target="f")
    local = WHEN.astimezone().replace(tzinfo=None)  # The same moment.
    out = io.BytesIO()
    with create_archive(out, "tar", reproducible=reproducible) as archive:
        archive.add_member(file, b"x")
        archive.add_member(link)
        archive.add_member(link.replace(name="i", mode=0o755, modified=local))
    assert archive.diagnostics.counts == {}
    assert {info.mode for info in _stdlib(out.getvalue()).values()} == {0o755}


def test_a_hard_link_can_give_what_its_file_got_by_default() -> None:
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.MEMBER_METADATA_DROPPED})
    link = ArchiveMember(
        type=MemberType.HARDLINK,
        name="h",
        link_target="f",
        mode=0o644,
        uid=0,
        gid=0,
        uname="",
        gname="",
    )
    config = ArchiveyConfig(diagnostic_policy=policy)
    with create_archive(io.BytesIO(), "tar", config=config) as archive:
        archive.add_bytes("f", b"x")
        archive.add_member(link)
        for changed in (
            {"mode": 0o600},
            {"uid": 1},
            {"gname": "g"},
            {"modified": WHEN},
        ):
            with pytest.raises(DiagnosticRaisedError, match=next(iter(changed))):
                archive.add_member(link.replace(name="i", **changed))


def test_a_hard_link_target_follows_the_rules_of_a_name() -> None:
    def link(target: str, name: str = "h") -> ArchiveMember:
        return ArchiveMember(type=MemberType.HARDLINK, name=name, link_target=target)

    def fill(archive: ArchiveWriter) -> None:
        archive.add_bytes("d/a", b"1")
        for target in ("d/a/", "/d/a", "d/../d/a"):
            with pytest.raises(ArchiveyUsageError, match="refuses the link target"):
                archive.add_member(link(target))
        archive.add_member(link("./d//a"))

    data = _build("tar", fill)
    assert _listing(data)["h"].link_target == "d/a"
    with archivey.open_archive(io.BytesIO(data)) as archive:
        assert archive.read("h") == b"1"


def test_a_tar_members_comment_survives_a_rewrite() -> None:
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("a")
        info.pax_headers = {"comment": "note"}
        tar.addfile(info)
    member = _listing(source.getvalue())["a"]
    for given, stored in ((None, "note"), ("mine", "mine"), ("", None)):
        changed = member.replace(comment=given)
        data = _build("tar", lambda a, m=changed: a.add_member(m, b""))
        headers = _listing(data)["a"].extra.get(TarExtra.PAX_HEADERS, {})
        assert headers.get("comment") == stored


# -- destinations -----------------------------------------------------------------------


def test_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "out.tar"
    path.write_bytes(b"old")
    path.chmod(0o600)
    with pytest.raises(FileExistsError, match="overwrite="):
        create_archive(path)
    with create_archive(path, overwrite=OverwritePolicy.REPLACE):  # ty: ignore[invalid-argument-type]
        assert path.read_bytes() == b"old"
    assert len(path.read_bytes()) == 10240
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ArchiveyUsageError, match="skip"):
        create_archive(path, overwrite="skip")  # ty: ignore[invalid-argument-type]
    with pytest.raises(IsADirectoryError):
        create_archive(tmp_path, "tar")
    assert os.listdir(tmp_path) == ["out.tar"]


def test_a_file_that_appears_meanwhile_survives(tmp_path: Path) -> None:
    path = tmp_path / "out.tar"
    archive = create_archive(path)
    path.write_bytes(b"theirs")
    with pytest.raises(FileExistsError):
        archive.close()
    assert os.listdir(tmp_path) == ["out.tar"]
    assert path.read_bytes() == b"theirs"


def _no_such_call(src: object, dst: object) -> None:
    raise OSError(errno.EOPNOTSUPP, "not here")


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="no such call elsewhere"
)
def test_without_hard_links_a_replacing_program_keeps_its_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, path = tmp_path / "source", tmp_path / "out.tar"
    source.write_bytes(b"ours")
    try:
        exclusive_rename.rename_exclusive(str(source), str(path))
    except FileExistsError:
        raise
    except OSError as error:
        pytest.skip(f"no exclusive rename here: {error}")
    assert path.read_bytes() == b"ours"
    path.unlink()
    monkeypatch.setattr(os, "link", _no_such_call)
    create_archive(path).close()
    assert os.listdir(tmp_path) == ["out.tar"]
    path.unlink()

    # The other program publishes with a rename at the last moment, and the final name
    # never shows anything unfinished before that.
    archive = create_archive(path)
    real_rename = destination.rename_exclusive

    def rename_late(src: str, dst: str) -> None:
        assert not path.exists()
        source.write_bytes(b"theirs")
        os.replace(source, path)
        real_rename(src, dst)

    monkeypatch.setattr(destination, "rename_exclusive", rename_late)
    with pytest.raises(FileExistsError, match="overwrite="):
        archive.close()
    assert os.listdir(tmp_path) == ["out.tar"]
    assert path.read_bytes() == b"theirs"


@pytest.mark.skipif(os.name == "nt", reason="a rename refuses a taken name there")
def test_a_file_system_without_hard_links_or_exclusive_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "link", _no_such_call)
    monkeypatch.setattr(destination, "rename_exclusive", _no_such_call)
    path = tmp_path / "out.tar"
    create_archive(path).close()
    assert os.listdir(tmp_path) == ["out.tar"]
    assert path.stat().st_size == 10240
    path.unlink()

    # A file that appears at the last moment, right before the name is taken.
    archive = create_archive(path)
    real_open = os.open

    def open_late(name: Any, flags: int, *args: Any) -> int:
        if name == os.path.realpath(path):
            path.write_bytes(b"theirs")
        return real_open(name, flags, *args)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_late)
        with pytest.raises(FileExistsError, match="overwrite="):
            archive.close()
    assert os.listdir(tmp_path) == ["out.tar"]
    assert path.read_bytes() == b"theirs"
    path.unlink()

    # A program that replaces the empty file before it is checked.
    archive = create_archive(path)

    def replaced_after(name: Any, flags: int, *args: Any) -> int:
        fd = real_open(name, flags, *args)
        if name == os.path.realpath(path):
            (tmp_path / "theirs").write_bytes(b"theirs")
            os.replace(tmp_path / "theirs", path)
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replaced_after)
        with pytest.raises(FileExistsError, match="overwrite="):
            archive.close()
    assert os.listdir(tmp_path) == ["out.tar"]
    assert path.read_bytes() == b"theirs"
    path.unlink()

    def no_replace(src: object, dst: object) -> None:
        raise OSError(errno.EIO, "the disk is gone")

    archive = create_archive(path)
    monkeypatch.setattr(os, "replace", no_replace)
    with pytest.raises(OSError, match="the disk is gone"):
        archive.close()
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_a_symlink_destination_stays_a_link(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real/x.tar").write_bytes(b"old")
    (tmp_path / "x.tar").symlink_to("real/x.tar")
    create_archive(tmp_path / "x.tar", overwrite="replace").close()
    assert (tmp_path / "x.tar").is_symlink()
    assert (tmp_path / "real/x.tar").stat().st_size == 10240


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_named_pipe_destination(tmp_path: Path) -> None:
    pipe = tmp_path / "p.tar"
    os.mkfifo(pipe)
    got: list[bytes] = []
    reader = threading.Thread(target=lambda: got.append(pipe.read_bytes()))
    reader.start()
    with create_archive(pipe) as archive:
        archive.add_bytes("a", b"x")
    reader.join(10)
    assert set(_listing(got[0])) == {"a"}


@pytest.mark.parametrize("fmt", ["tar", "tar.gz", "zip"])
def test_a_stream_that_fails_while_given_up_does_not_hide_the_first_error(
    fmt: str,
) -> None:
    class Refusing(io.RawIOBase):
        writes = 0

        def writable(self) -> bool:
            return True

        def write(self, data: Any, /) -> int:
            self.writes += 1
            raise RuntimeError("the stream")

    out = Refusing()
    with (
        pytest.raises(LookupError, match="the first error"),
        create_archive(out, fmt),  # ty: ignore[invalid-argument-type]
    ):
        raise LookupError("the first error")
    assert out.writes


def test_stream_destinations() -> None:
    class Short(io.RawIOBase):
        data = b""

        def writable(self) -> bool:
            return True

        def write(self, data: Any) -> int:
            piece = bytes(data[:7])
            self.data += piece
            return len(piece)

    out = Short()
    with create_archive(out, "tar") as archive:  # ty: ignore[invalid-argument-type]
        archive.add_bytes("a", b"x" * 100)
    assert not out.closed
    assert set(_listing(out.data)) == {"a"}
    with pytest.raises(ArchiveyUsageError, match="binary stream"):
        create_archive(io.StringIO(), "tar")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ArchiveyUsageError, match="path or a writable"):
        create_archive(3, "tar")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ArchiveyUsageError, match="needs format="):
        create_archive(io.BytesIO())


def test_format_choice(tmp_path: Path) -> None:
    with pytest.raises(ArchiveyUsageError, match="cannot tell"):
        create_archive(tmp_path / "out.bin")
    with pytest.raises(ArchiveyUsageError, match="create_stream"):
        create_archive(tmp_path / "out.gz", "gz")
    # The endings a caller types, not the names of the enum.
    with pytest.raises(UnsupportedFeatureError, match=r"\.rar files yet.*\.tar\.gz"):
        create_archive(tmp_path / "out.rar", "rar")
    with pytest.raises(UnsupportedFeatureError, match="cannot write DIRECTORY"):
        create_archive(io.BytesIO(), ArchiveFormat.DIRECTORY)
    with pytest.raises(UnsupportedFeatureError, match="cannot write"):
        create_archive(tmp_path / "out", "tar.lz4")
    with pytest.raises(ArchiveyUsageError, match="nothing is compressed"):
        create_archive(tmp_path / "out.tar", level=3)
    with pytest.raises(ArchiveyUsageError, match="from 0 to 9"):
        create_archive(tmp_path / "out.tgz", level=10)
    with pytest.raises(ArchiveyUsageError):
        create_archive(tmp_path / "out.tgz", level=True)
    for ending in ("tgz", "tbz", "tbz2", "txz", "tzst", "tar"):
        with pytest.raises(ArchiveyUsageError, match="names an archive"):
            create_stream(tmp_path / f"out.{ending}")
    assert os.listdir(tmp_path) == []
    # The caller may have a TAR to compress.
    create_stream(tmp_path / "out.tgz", "gz").close()
    create_stream(tmp_path / "out.tar.gz").close()


# -- create_stream ----------------------------------------------------------------------


@pytest.mark.parametrize("fmt", STREAM_FORMATS)
def test_stream_round_trip(fmt: str, tmp_path: Path) -> None:
    path = tmp_path / f"a.txt.{fmt}"
    data = os.urandom(1000) * 3000
    with create_stream(path) as out:
        shutil.copyfileobj(io.BytesIO(data), out)
        assert out.write(memoryview(b"")) == 0
        assert out.tell() == len(data)
    assert _decompress(path.read_bytes(), fmt) == data
    with archivey.open_stream(path) as stream:
        assert stream.read() == data
    target = io.BytesIO()
    with create_stream(target, fmt) as out:
        out.write(data)
    assert target.getvalue() == path.read_bytes()


@pytest.mark.parametrize("fmt", STREAM_FORMATS)
def test_stream_of_nothing(fmt: str) -> None:
    target = io.BytesIO()
    create_stream(target, fmt).close()
    assert _decompress(target.getvalue(), fmt) == b""


@pytest.mark.parametrize("size", [0, 10, 3_000_000])
@pytest.mark.parametrize("fmt", STREAM_FORMATS)
def test_stream_given_up(fmt: str, size: int, tmp_path: Path) -> None:
    path = tmp_path / f"a.{fmt}"
    target = io.BytesIO()
    for dest in (path, target):
        with pytest.raises(OSError, match="stop"), create_stream(dest, fmt) as out:
            out.write(os.urandom(size))
            raise OSError("stop")
        assert out.closed
    assert os.listdir(tmp_path) == []
    assert target.getvalue()
    with pytest.raises((EOFError, lzma.LZMAError, ValueError, OSError, Exception)):
        _decompress(target.getvalue(), fmt)
        pytest.fail("the output reads as complete")
    with (
        pytest.raises(ArchiveyError),
        archivey.open_stream(io.BytesIO(target.getvalue()), format=fmt) as stream,
    ):
        stream.read()


def test_stream_destination_that_fails() -> None:
    class Full:
        def write(self, data: bytes) -> int:
            raise OSError("disk full")

    out = create_stream(Full(), "gz")  # ty: ignore[invalid-argument-type]
    with pytest.raises(OSError, match="disk full"):
        out.write(b"x")
    with pytest.raises(ArchiveyUsageError, match="cannot be completed"):
        out.write(b"x")
    with pytest.raises(ArchiveyUsageError, match="cannot be completed"):
        out.close()


def test_stream_nobody_closed(tmp_path: Path) -> None:
    out = create_stream(tmp_path / "a.gz")
    with pytest.warns(ResourceWarning, match="unclosed"):
        out.__del__()  # ty: ignore[unresolved-attribute]
    assert os.listdir(tmp_path) == []


def test_stream_format_choice(tmp_path: Path) -> None:
    with pytest.raises(ArchiveyUsageError, match="create_archive"):
        create_stream(tmp_path / "a", "tar.gz")
    with pytest.raises(ArchiveyUsageError, match="cannot tell"):
        create_stream(tmp_path / "a.txt")


@pytest.mark.parametrize("reproducible", [False, True])
@pytest.mark.parametrize("fmt", ["tar", "zip", "7z"])
def test_a_symlink_with_no_mode_gets_0777(fmt: str, reproducible: bool) -> None:
    link = ArchiveMember(type=MemberType.SYMLINK, name="now", link_target="v2")
    out = io.BytesIO()
    with create_archive(out, fmt, reproducible=reproducible) as archive:
        archive.add_member(link)
    with archivey.open_archive(io.BytesIO(out.getvalue())) as reader:
        assert reader.members()[0].mode == 0o777
