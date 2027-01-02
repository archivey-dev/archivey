"""``open_pipe()`` on a ZIP: members are read as they arrive, and what only the index at
the end says raises until then."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import io
import lzma
import pickle
import random
import struct
import tracemalloc
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import archivey
from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticCode,
    DiagnosticPolicy,
    EncryptionError,
    MemberType,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.config import (
    AcceleratorMode,
    DecoderLimits,
    FormatPolicy,
    ListingLimits,
)
from archivey.cost import StreamCapability
from archivey.exceptions import DiagnosticRaisedError, StreamNotSeekableError
from archivey.internal.backends.zip import pipe_reader
from archivey.internal.backends.zip.pipe_reader import (
    _FROM_INDEX,
    ZipPipeReader,
    _LateCheck,
)
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError
from archivey.internal.windows_reparse import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    IO_REPARSE_TAG_MOUNT_POINT,
    IO_REPARSE_TAG_SYMLINK,
)
from archivey.types import CompressionAlgorithm, Verification
from tests.conftest import requires
from tests.memory_util import traced_peak
from tests.streams_util import NonSeekableBytesIO
from tests.test_windows_reparse import _JUNCTION_DIR, _reparse_buffer
from tests.zip_aes_fixture import build_aes_zip
from tests.zip_descriptors import with_data_descriptor, without_descriptor_signatures
from tests.zipcrypto import (
    bit3_stored_zipcrypto,
    build_stored_zipcrypto_zip,
    build_zipcrypto_zip,
    find_check_byte_collision,
)

METHODS = [
    pytest.param(zipfile.ZIP_STORED, id="stored"),
    pytest.param(zipfile.ZIP_DEFLATED, id="deflate"),
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
]
LONG = bytes(range(256)) * 1000


def _entry(name: str, mode: int, **fields: Any) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 2, 3, 4, 6))
    info.create_system = 3
    info.external_attr = mode << 16
    for field, value in fields.items():
        setattr(info, field, value)
    return info


class _PipeOut(io.RawIOBase):
    """Cannot seek, so ``zipfile`` writes each member's sizes after its data."""

    def __init__(self, out: io.BytesIO) -> None:
        super().__init__()
        self._out = out

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        return self._out.write(data)


def _zip(
    method: int = zipfile.ZIP_DEFLATED,
    *,
    late: bool = False,
    comment: bytes = b"",
    level: int | None = None,
) -> bytes:
    """A folder, files, a symlink and a comment. ``late``: sizes after the data."""
    out = io.BytesIO()
    with zipfile.ZipFile(_PipeOut(out) if late else out, "w", method) as archive:
        archive.writestr(_entry("dir/", 0o040755), b"")
        for name, mode, data in (
            ("dir/a.txt", 0o100640, b"hello\n" * 50),
            ("dir/long.bin", 0o100755, LONG),
            ("empty", 0o100644, b""),
        ):
            about = b"about " + name.encode()
            info = _entry(name, mode, compress_type=method, comment=about)
            archive.writestr(info, data, compresslevel=level)
        archive.writestr(_entry("link", 0o120777), b"dir/a.txt")
        archive.comment = comment
    return out.getvalue()


def _late_zip(content: bytes, method: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(_PipeOut(out), "w", method) as archive:
        archive.writestr("big", content)
        archive.writestr("next", b"next")
    return out.getvalue()


def _read(archive: archivey.ArchiveReader) -> list[tuple[str, bytes | None]]:
    return [
        (member.name, None if stream is None else stream.read())
        for member, stream in archive.stream_members()
    ]


def _open_pipe(data: bytes, **kwargs: Any) -> archivey.ArchiveReader:
    return archivey.open_pipe(NonSeekableBytesIO(data), **kwargs)


def _fields(member: ArchiveMember) -> dict[str, object]:
    return {
        field.name: getattr(member, field.name)
        for field in dataclasses.fields(member)
        if field.name[0] != "_"
    }


# --- The same archive, read as a file and from a pipe --------------------------------


@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
@pytest.mark.parametrize("method", METHODS)
def test_the_loop_and_the_final_list_match_the_file_read(
    method: int, late: bool
) -> None:
    data = _zip(method, late=late, comment=b"the comment")
    with archivey.open_archive(io.BytesIO(data)) as archive:
        listed = [_fields(member) for member in archive.members()]
        contents = [
            (m.name, archive.read(m) if m.is_file else None) for m in archive.members()
        ]
        info = archive.info
    with _open_pipe(data) as archive:
        assert archive.info.comment is None
        assert archive.cost.stream_capability is StreamCapability.FORWARD_ONLY
        read = _read(archive)
        report = archive.members_report()
        assert archive.info.comment == info.comment == "the comment"
    assert report.error is None
    assert [_fields(member) for member in report.members] == listed
    # A symlink's data is its target, handed out like any member's.
    by_name = dict(read)
    assert by_name.pop("link") == b"dir/a.txt"
    assert by_name.pop("dir/") in (None, b"")
    assert by_name == {
        name: content for name, content in contents if name not in ("link", "dir/")
    }


def test_descriptors_without_a_signature() -> None:
    data = without_descriptor_signatures(_zip(late=True))
    with _open_pipe(data) as archive:
        assert dict(_read(archive))["dir/long.bin"] == LONG


def test_a_program_in_front_of_the_archive_is_skipped() -> None:
    with _open_pipe(b"MZ" + bytes(5000) + _zip()) as archive:
        assert dict(_read(archive))["dir/long.bin"] == LONG
        assert archive.members_report().error is None


def test_an_archive_with_no_members() -> None:
    out = io.BytesIO()
    zipfile.ZipFile(out, "w").close()
    with _open_pipe(out.getvalue()) as archive:
        assert _read(archive) == []
        assert archive.members_report().members == ()


def test_zip64_sizes_after_the_data() -> None:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive,
        archive.open(_entry("big", 0o100644), "w", force_zip64=True) as stream,
    ):
        stream.write(LONG)
    with _open_pipe(out.getvalue()) as archive:
        assert _read(archive) == [("big", LONG)]
        (member,) = archive.members_report().members
    assert member.size == len(LONG)


_4_GIB = 1 << 32


def _zip64_member(
    *,
    late: bool,
    local: int,
    descriptor: str = "<4sLQQ",
    listed_size: int = _4_GIB + 5,
    made_by: int = 45,
    index_extra: bytes = b"",
) -> bytes:
    """A member of 5 bytes. Its index entry says ``listed_size``, its local header (or
    its descriptor, when ``late``) says ``local``. A size past 4 GiB is in a ZIP64
    field."""
    text = b"hello"
    packer = zlib.compressobj(wbits=-15)
    body = packer.compress(text) + packer.flush()
    crc, flags = zlib.crc32(text), 8 if late else 0
    listed, size_field = index_extra, listed_size
    if listed_size > 0xFFFFFFFF:
        listed += struct.pack("<HHQ", 1, 8, listed_size)
        size_field = 0xFFFFFFFF
    sizes, local_extra = (crc, len(body), local), b""
    if late:
        sizes = (0, 0, 0)
    elif local > 0xFFFFFFFF:
        sizes = (crc, 0xFFFFFFFF, 0xFFFFFFFF)
        local_extra = struct.pack("<HHQQ", 1, 16, local, len(body))
    data = struct.pack(
        "<4s5H3L2H",
        b"PK\x03\x04",
        *(45, flags, 8, 0, 0x21, *sizes, 1, len(local_extra)),
    ) + (b"a" + local_extra + body)
    if late:
        data += struct.pack(descriptor, b"PK\x07\x08", crc, len(body), local)
    entry = struct.pack(
        "<4s6H3L5H2L",
        b"PK\x01\x02",
        *(made_by, 45, flags, 8, 0, 0x21, crc, len(body), size_field),
        *(1, len(listed), 0, 0, 0, 0, 0),
    ) + (b"a" + listed)
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, len(entry), len(data), 0)
    return data + entry + end


_LOCAL_SIZE = _zip64_member(late=False, local=5)
_WIDE_DESCRIPTOR = _zip64_member(late=True, local=_4_GIB + 5)
_DESCRIPTOR = _zip64_member(late=True, local=5, descriptor="<4sLLL")


@pytest.mark.parametrize(
    ("data", "read"),
    [
        pytest.param(_LOCAL_SIZE, True, id="local-header"),
        pytest.param(_LOCAL_SIZE, False, id="local-header-skipped"),
        # Index and descriptor agree, so, as in a file, only a read tells.
        pytest.param(_WIDE_DESCRIPTOR, True, id="wide-descriptor"),
        pytest.param(_DESCRIPTOR, True, id="descriptor"),
        pytest.param(_DESCRIPTOR, False, id="descriptor-skipped"),
    ],
)
def test_a_size_wrong_by_4_gib_is_refused(data: bytes, read: bool) -> None:
    with (
        archivey.open_archive(io.BytesIO(data)) as archive,
        pytest.raises(TruncatedError),
    ):
        archive.read("a")
    with _open_pipe(data) as archive, pytest.raises(CorruptionError):
        for _, stream in archive.stream_members():
            if read:
                assert stream is not None
                stream.read()


# What marks an index entry as one of macOS Archive Utility, which keeps the low 32 bits
# of a size there (tests/test_zip_offset_wrap.py reads such an archive from a pipe).
_MAC: dict[str, Any] = {
    "made_by": 0x0315,
    "index_extra": b"UX" + struct.pack("<H2L", 8, 0, 0),
}


@pytest.mark.parametrize("read", [False, True], ids=["skipped", "read"])
@pytest.mark.parametrize("mac", [{}, _MAC], ids=["any-writer", "mac-fields"])
@pytest.mark.parametrize("late", [False, True], ids=["local-header", "descriptor"])
def test_a_stated_size_4_gib_over_the_index_ends_the_pass(
    late: bool, mac: dict[str, Any], read: bool
) -> None:
    """A file read goes by the index, so the pass must not end as if the two agreed."""
    data = _zip64_member(late=late, local=_4_GIB + 5, listed_size=5, **mac)
    with archivey.open_archive(io.BytesIO(data)) as archive:
        assert archive.members()[0].size == 5
        assert archive.read("a") == b"hello"
    with _open_pipe(data) as archive:
        with pytest.raises(CorruptionError, match="another size than"):
            for _, stream in archive.stream_members():
                if read:
                    assert stream is not None
                    with pytest.raises((CorruptionError, TruncatedError)):
                        stream.read()
        assert isinstance(archive.members_report().error, CorruptionError)


@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
def test_unread_and_partly_read_members_do_not_lose_the_next(late: bool) -> None:
    names = []
    with _open_pipe(_zip(late=late)) as archive:
        for member, stream in archive.stream_members():
            names.append(member.name)
            if member.name == "dir/long.bin":
                assert stream is not None
                assert stream.read(10) == LONG[:10]
        assert archive.members_report().error is None
    assert names == ["dir/", "dir/a.txt", "dir/long.bin", "empty", "link"]


def test_a_break_still_leaves_the_full_list() -> None:
    with _open_pipe(_zip(late=True)) as archive:
        for _ in archive.stream_members():
            break
        report = archive.members_report()
    assert report.error is None
    assert [member.type for member in report.members] == [
        MemberType.DIRECTORY,
        MemberType.FILE,
        MemberType.FILE,
        MemberType.FILE,
        MemberType.SYMLINK,
    ]


def test_the_loops_members_are_completed_when_it_ends() -> None:
    """What the docs tell a caller to do: sort out the links after the loop."""
    with _open_pipe(_zip()) as archive:
        kept = [member for member, _ in archive.stream_members()]
        assert [member.is_link for member in kept] == [False] * 4 + [True]
        listed = archive.members_report().members
    assert all(a is b for a, b in zip(kept, listed, strict=True))
    assert all(type(member) is ArchiveMember for member in kept)


_AES = requires("cryptography")


# --- Windows links --------------------------------------------------------------------

_BUFFER = _reparse_buffer(IO_REPARSE_TAG_SYMLINK, "dir\\a.txt", "dir\\a.txt")
_JUNCTION = _reparse_buffer(IO_REPARSE_TAG_MOUNT_POINT, "\\??\\C:\\t", "C:\\t")
_CUT_BUFFER = _BUFFER[:30]


def _dos_entry(name: str, attributes: int, **fields: Any) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(2026, 1, 2, 3, 4, 6))
    info.create_system = 0
    info.external_attr = attributes
    for field, value in fields.items():
        setattr(info, field, value)
    return info


def _windows_zip(
    method: int = zipfile.ZIP_DEFLATED,
    *,
    late: bool = False,
    members: list[tuple[str, bytes]] | None = None,
) -> bytes:
    """Members the index marks as Windows links, and two it does not. The names say what
    the data is."""
    out = io.BytesIO()
    with zipfile.ZipFile(_PipeOut(out) if late else out, "w", method) as archive:
        for name, data in members or [
            ("dir/a.txt", b"hello\n" * 50),
            ("link", _BUFFER),
            ("junction", _JUNCTION),
            ("cut", _CUT_BUFFER),
            ("padded", _BUFFER + b"x"),
            ("text", b"text of a file\n" * 9),
            ("long", LONG),
            ("short", b"abc"),
            ("nothing", b""),
            ("nothing/", b""),
        ]:
            info = _dos_entry(name, FILE_ATTRIBUTE_REPARSE_POINT, compress_type=method)
            if name == "dir/a.txt":
                info.external_attr = 0x20
            archive.writestr(info, data)
        if members is None:
            archive.writestr(_dos_entry("a file", 0x20, compress_type=method), _BUFFER)
    return out.getvalue()


def _links(archive: archivey.ArchiveReader) -> list[object]:
    report = archive.members_report()
    assert report.error is None
    return [
        (
            m.name,
            m.type,
            m.link_target,
            m.link_target_member and m.link_target_member.name,
            m.link_target_unrecorded,
            m.is_junction,
            m.is_reparse_point,
            m.size,
            [d.code for d in m.diagnostics],
        )
        for m in report.members
    ]


def _pass_whole(archive: archivey.ArchiveReader) -> None:
    for _ in _read(archive):
        pass


def _pass_whole_or_fail(archive: archivey.ArchiveReader) -> None:
    for _, stream in archive.stream_members():
        if stream is not None:
            with contextlib.suppress(CorruptionError):
                stream.read()


def _pass_partly(archive: archivey.ArchiveReader) -> None:
    for _, stream in archive.stream_members():
        if stream is not None:
            stream.read(3)


def _pass_unread(archive: archivey.ArchiveReader) -> None:
    for _ in archive.stream_members():
        pass


def _pass_members(archive: archivey.ArchiveReader) -> None:
    for _ in archive:
        pass


_PASSES = [_pass_whole, _pass_partly, _pass_unread, _pass_members]


@pytest.mark.parametrize("run", _PASSES)
@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
@pytest.mark.parametrize("method", METHODS)
def test_windows_links_match_the_file_read(
    method: int, late: bool, run: Callable[[archivey.ArchiveReader], None]
) -> None:
    if (
        not late
        and method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)
        and run is not _pass_whole
    ):
        pytest.skip("not decoded for this: test_a_slow_method_is_decoded_once")
    data = _windows_zip(method, late=late)
    with archivey.open_archive(io.BytesIO(data)) as archive:
        listed = _links(archive)
    with _open_pipe(data) as archive:
        run(archive)
        found = _links(archive)
        members = archive.members_report().members
    assert found == listed
    by_name = {member.name: member for member in members}
    link = by_name["link"]
    assert (link.type, link.link_target) == (MemberType.SYMLINK, "dir/a.txt")
    # The listed member itself, not the pass's own copy of it.
    assert link.link_target_member is by_name["dir/a.txt"]
    assert by_name["text"].type is by_name["a file"].type is MemberType.FILE


@pytest.mark.parametrize("run", _PASSES)
def test_a_slow_method_is_decoded_once(
    run: Callable[[archivey.ArchiveReader], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check for a Windows link opens no decoder of its own for these."""
    opened: list[str] = []
    real = ZipPipeReader._open_member

    def counting(self: ZipPipeReader, member: ArchiveMember) -> Any:
        opened.append(member.name)
        return real(self, member)

    monkeypatch.setattr(ZipPipeReader, "_open_member", counting)
    data = _windows_zip(
        zipfile.ZIP_BZIP2, members=[("text", b"text" * 99), ("link", _BUFFER)]
    )
    with _open_pipe(data) as archive:
        run(archive)
        _, link = archive.members_report().members
    reads = run in (_pass_whole, _pass_partly)
    assert opened == (["text", "link"] if reads else [])
    assert link.link_target == ("dir/a.txt" if run is _pass_whole else None)


def _encrypted(kind: str, content: bytes) -> bytes:
    """One encrypted member that the index marks as a Windows link."""
    if kind == "zipcrypto":
        data = bytearray(build_zipcrypto_zip(b"right", b"stub", content))
    else:
        version = 1 if kind == "ae1" else 2
        data = bytearray(
            build_aes_zip(
                [(b"stub", content)], password=b"right", vendor_version=version
            )
        )
    entry = data.rindex(b"PK\x01\x02")
    data[entry + 5] = 0  # made on DOS
    data[entry + 38 : entry + 42] = struct.pack("<I", FILE_ATTRIBUTE_REPARSE_POINT)
    return bytes(data)


_KINDS = [
    "zipcrypto",
    pytest.param("ae1", marks=_AES),
    pytest.param("ae2", marks=_AES),
]


@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize("kind", _KINDS)
def test_an_encrypted_windows_link_has_its_target_when_it_was_read(
    kind: str, read: bool
) -> None:
    with _open_pipe(_encrypted(kind, _BUFFER), password=b"right") as archive:
        (_pass_whole if read else _pass_unread)(archive)
        (link,) = archive.members_report().members
    assert link.type is MemberType.SYMLINK
    assert link.link_target == ("dir/a.txt" if read else None)


@pytest.mark.parametrize("content", [b"abc", b"text" * 30, bytes(70_000)], ids=len)
@pytest.mark.parametrize("kind", _KINDS)
def test_an_encrypted_file_only_marked_as_a_link_is_a_file_once_read(
    kind: str, content: bytes
) -> None:
    data = _encrypted(kind, content)
    with archivey.open_archive(io.BytesIO(data), password=b"right") as archive:
        listed = _links(archive)
    with _open_pipe(data, password=b"right") as archive:
        _pass_whole(archive)
        assert _links(archive) == listed
        assert archive.members_report().members[0].type is MemberType.FILE
    with _open_pipe(data, password=b"right") as archive:
        _pass_unread(archive)
        assert archive.members_report().members[0].type is MemberType.SYMLINK


@requires("rapidgzip")
def test_a_deflated_link_has_no_target_when_rapidgzip_is_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rapidgzip needs a seekable source, so the caller's read raises, and the pass does
    not decode the member with another decoder behind the caller's back."""
    monkeypatch.setattr(pipe_reader, "_Inflating", None)
    config = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON)
    data = _windows_zip(members=[("link", _BUFFER)])
    with _open_pipe(data, config=config) as archive:
        _pass_unread(archive)
        (link,) = archive.members_report().members
    assert link.type is MemberType.SYMLINK
    assert link.link_target is None
    with (
        _open_pipe(data, config=config) as archive,
        pytest.raises(StreamNotSeekableError, match="use_rapidgzip"),
    ):
        _pass_whole(archive)


def test_a_real_windows_archive() -> None:
    path = _JUNCTION_DIR / "junction_7zip_snl.zip"
    with archivey.open_archive(path) as archive:
        listed = _links(archive)
    with _open_pipe(path.read_bytes()) as archive:
        _pass_unread(archive)
        assert _links(archive) == listed


def test_a_link_to_a_name_only_the_index_spells_with_slashes() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(_dos_entry("dir/a.txt", 0x20), b"hello")
        archive.writestr(_dos_entry("link", FILE_ATTRIBUTE_REPARSE_POINT), _BUFFER)
    with _open_pipe(out.getvalue().replace(b"dir/a.txt", b"dir\\a.txt")) as pipe:
        _pass_unread(pipe)
        file, link = pipe.members_report().members
    assert file.name == "dir/a.txt"
    assert link.link_target_member is file


def test_windows_links_stay_unread_when_the_config_says_so() -> None:
    config = ArchiveyConfig(read_link_targets=False)
    with _open_pipe(_windows_zip(), config=config) as archive:
        _pass_whole(archive)
        by_name = {m.name: m for m in archive.members_report().members}
    assert by_name["link"].link_target is None
    assert by_name["text"].type is MemberType.SYMLINK
    # The index alone says that these have no target.
    assert by_name["nothing"].link_target_unrecorded


@pytest.mark.parametrize("read", [False, True])
def test_a_damaged_windows_link_has_no_target(read: bool) -> None:
    data = _windows_zip(
        zipfile.ZIP_STORED, members=[("link", _BUFFER), ("link2", _JUNCTION)]
    )
    data = data.replace("a.txt".encode("utf-16-le"), "b.txt".encode("utf-16-le"))
    with _open_pipe(data) as archive:
        for _, stream in archive.stream_members():
            if read and stream is not None:
                with contextlib.suppress(CorruptionError):
                    stream.read()
        damaged, whole = archive.members_report().members
    assert (damaged.type, damaged.link_target) == (MemberType.SYMLINK, None)
    assert whole.link_target == "C:/t"


_SPOILT = [("whole", _BUFFER), ("link", _BUFFER)]


@pytest.mark.parametrize("run", [_pass_whole_or_fail, _pass_unread])
@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
@pytest.mark.parametrize("size", [5, 8])
def test_short_damaged_data_does_not_make_a_windows_link_a_file(
    size: int, late: bool, run: Callable[[archivey.ArchiveReader], None]
) -> None:
    """As in a file read: what failed its check says nothing of the member's type."""
    data = _windows_zip(
        zipfile.ZIP_STORED, late=late, members=[("short", b"abcdefgh"[:size])]
    )
    data = data.replace(b"abcde", b"abcXe")
    with archivey.open_archive(io.BytesIO(data)) as archive:
        (listed,) = archive.members()
    with _open_pipe(data) as archive:
        run(archive)
        (short,) = archive.members_report().members
    for member in (listed, short):
        assert (member.type, member.link_target) == (MemberType.SYMLINK, None)
    assert not short.diagnostics


@pytest.mark.parametrize("size", [5, 5000])
def test_a_strong_encrypted_unix_link_is_reported_as_from_a_file(size: int) -> None:
    data = bytearray(_unix_zip(zipfile.ZIP_STORED, [("link", b"x" * size)]))
    data[data.index(b"link") - 24] |= 0x41  # the flags of its two headers
    data[data.rindex(b"link") - 38] |= 0x41
    with archivey.open_archive(io.BytesIO(data)) as archive:
        listed = _links(archive)
    with _open_pipe(bytes(data)) as archive:
        _pass_unread(archive)
        assert _links(archive) == listed


@pytest.mark.parametrize("read", [False, True])
@pytest.mark.parametrize(
    "method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2]
)
def test_a_link_with_a_damaged_local_signature_has_no_target(
    method: int, read: bool
) -> None:
    data = _windows_zip(method, members=_SPOILT)
    _assert_no_target_as_from_a_file(data, at=data.index(b"PK", 4) + 1, read=read)


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_link_with_damage_after_its_content_has_no_target(method: int) -> None:
    """The decoder gives every byte of the content, and then fails."""
    data = _windows_zip(method, members=_SPOILT)
    _assert_no_target_as_from_a_file(data, at=data.index(b"PK\x01\x02") - 3, read=True)


def _assert_no_target_as_from_a_file(data: bytes, *, at: int, read: bool) -> None:
    """Damage the byte ``at`` of ``data``, in the second of its two links."""
    damaged = bytearray(data)
    damaged[at] ^= 0x10
    with archivey.open_archive(io.BytesIO(damaged)) as archive:
        listed = archive.members()[1]
    with _open_pipe(bytes(damaged)) as archive:
        for member, stream in archive.stream_members():
            if read:
                assert stream is not None
                with (
                    pytest.raises(CorruptionError)
                    if member.name == "link"
                    else contextlib.nullcontext()
                ):
                    stream.read()
        report = archive.members_report()
    assert report.error is None
    whole, link = report.members
    for member in (listed, link):
        assert (member.type, member.link_target) == (MemberType.SYMLINK, None)
    if read:
        assert whole.link_target == "dir/a.txt"


@pytest.mark.parametrize("run", _PASSES)
def test_possible_links_count_as_metadata(
    run: Callable[[archivey.ArchiveReader], None],
) -> None:
    """Data that can be a link is held to the listing limit while it is kept, and other
    data is not kept at all."""
    target = "d\\" * 1500 + "x"
    buffer = _reparse_buffer(IO_REPARSE_TAG_SYMLINK, target, target)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=100_000))
    many = [(f"{i}", b"text" * 1500) for i in range(40)]
    with _open_pipe(_windows_zip(members=many), config=config) as archive:
        run(archive)
    links = [(f"{i}", buffer) for i in range(40)]
    with (
        _open_pipe(_windows_zip(members=links), config=config) as archive,
        pytest.raises(ResourceLimitError, match="can be a Windows link"),
    ):
        run(archive)


@pytest.mark.parametrize("run", _PASSES)
def test_looking_for_a_link_counts_as_decoding(
    run: Callable[[archivey.ArchiveReader], None],
) -> None:
    """A deflated member decoded for its link target counts toward the limits, and one
    that the caller reads whole is decoded, and counted, once."""
    target = "d\\" * 1500 + "x"
    buffer = _reparse_buffer(IO_REPARSE_TAG_SYMLINK, target, target)
    data = _windows_zip(members=[("link", buffer), ("file", b"text\n" * 800)])
    again = {_pass_whole: 0, _pass_partly: 3}.get(run, 0)
    # Eight bytes tell that the second member is no link.
    total = len(buffer) + again + (4000 if run is _pass_whole else 8 + again)
    for make in (
        lambda cap: ArchiveyConfig(
            decoder_limits=DecoderLimits(max_nest_decoded_bytes=cap)
        ),
        lambda cap: ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=cap)),
    ):
        with _open_pipe(data, config=make(total)) as archive:
            run(archive)
            link, _ = archive.members_report().members
            assert link.link_target == target.replace("\\", "/")
        if run is _pass_whole and make(1).listing_limits.max_decoded_bytes == 1:
            continue  # the caller's own reads are not the listing's
        with (
            _open_pipe(data, config=make(len(buffer) - 1)) as archive,
            pytest.raises(ResourceLimitError, match="decoded_bytes"),
        ):
            run(archive)


def _pass_whole_or_refused(archive: archivey.ArchiveReader) -> None:
    for _, stream in archive.stream_members():
        if stream is not None:
            with contextlib.suppress(ResourceLimitError):
                stream.read()


@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
@pytest.mark.parametrize("run", [_pass_whole_or_refused, _pass_partly, _pass_unread])
def test_looking_for_a_link_is_held_to_the_ratio(
    run: Callable[[archivey.ArchiveReader], None], late: bool
) -> None:
    """Past it, the link has no target and a diagnostic, and the pass goes on."""
    target = "d\\" * 1500 + "x"
    buffer = _reparse_buffer(IO_REPARSE_TAG_SYMLINK, target, target)

    def config(max_ratio: float) -> ArchiveyConfig:
        return ArchiveyConfig(
            decoder_limits=DecoderLimits(
                max_ratio=max_ratio,
                ratio_activation_threshold=1,
                live_ratio_activation_threshold=1,
            )
        )

    data = _windows_zip(late=late, members=[("link", buffer), ("after", b"x")])
    with _open_pipe(data, config=config(1000)) as archive:
        run(archive)
        assert _links(archive)[0][2] == target.replace("\\", "/")
    with _open_pipe(data, config=config(2)) as archive:
        if late and run is not _pass_whole_or_refused:
            # Only decoding it shows where the next member starts.
            with pytest.raises(ResourceLimitError, match="max_ratio"):
                run(archive)
            return
        run(archive)
        link, after = archive.members_report().members
    assert (link.type, after.type) == (MemberType.SYMLINK, MemberType.FILE)
    reasons = [cast("Any", d.context).reason for d in link.diagnostics]
    if late:
        # Decoded once, for the caller, who got the error. That decode gave the target.
        assert (link.link_target, reasons) == (target.replace("\\", "/"), [])
    else:
        assert (link.link_target, reasons) == (None, ["target_over_ratio_limit"])


@pytest.mark.parametrize("run", [_pass_whole_or_refused, _pass_partly, _pass_unread])
def test_a_unix_link_past_the_ratio_is_reported(
    run: Callable[[archivey.ArchiveReader], None],
) -> None:
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(
            max_ratio=2, ratio_activation_threshold=1, live_ratio_activation_threshold=1
        )
    )
    data = _unix_zip(zipfile.ZIP_DEFLATED, [("link", b"a" * 4000)])
    with _open_pipe(data, config=config) as archive:
        run(archive)
        _, link, _ = archive.members_report().members
    assert (link.type, link.link_target) == (MemberType.SYMLINK, None)
    (diagnostic,) = link.diagnostics
    assert cast("Any", diagnostic.context).reason == "target_over_ratio_limit"


def test_a_provider_is_not_asked_for_a_member_nobody_reads() -> None:
    asked = []

    def provider(request: object) -> bytes:
        asked.append(request)
        return b"right"

    data = build_zipcrypto_zip(b"right", b"a.txt", _BUFFER)
    with _open_pipe(data, password=provider) as archive:
        _pass_unread(archive)
        assert archive.members_report().error is None
    assert asked == []


def test_a_strict_policy_refuses_a_windows_link_with_no_target() -> None:
    data = _windows_zip(members=[("text", b"text of a file")])
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with _open_pipe(data, config=config) as archive:
        with pytest.raises(DiagnosticRaisedError):
            _pass_unread(archive)
        with pytest.raises(ArchiveyError):
            archive.members_report()


# --- Unix links -----------------------------------------------------------------------


def _unix_zip(
    method: int, links: list[tuple[str, bytes]], *, late: bool = False
) -> bytes:
    """A file, links and a file with the data of a link."""
    out = io.BytesIO()
    with zipfile.ZipFile(_PipeOut(out) if late else out, "w", method) as archive:
        for name, mode, data in (
            ("a.txt", 0o100644, b"hello\n"),
            *((name, 0o120777, data) for name, data in links),
            ("one line", 0o100644, b"a.txt"),
        ):
            archive.writestr(_entry(name, mode, compress_type=method), data)
    return out.getvalue()


_LONGEST = b"d/" * 2047 + b"xy"
_UNIX_LINKS = [
    ("link", b"a.txt"),
    ("to a link", b"link"),
    ("dangling", b"../no such file"),
    ("name of 1", b"x"),
    ("not UTF-8", b"caf\xe9/x"),
    ("control", b"a\x1b[1m"),
    ("empty", b""),
    ("longest", _LONGEST),
    ("too long", _LONGEST + b"z"),
    ("far too long", b"x" * 100_000),
]


@pytest.mark.parametrize("run", _PASSES)
@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
@pytest.mark.parametrize("method", METHODS)
def test_unix_links_match_the_file_read(
    method: int, late: bool, run: Callable[[archivey.ArchiveReader], None]
) -> None:
    slow = method in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA)
    if slow and not late and run is not _pass_whole:
        pytest.skip("not decoded for this: test_a_slow_method_is_decoded_once")
    data = _unix_zip(method, _UNIX_LINKS, late=late)
    with archivey.open_archive(io.BytesIO(data)) as archive:
        listed = _links(archive)
    with _open_pipe(data) as archive:
        run(archive)
        assert _links(archive) == listed
        by_name = {m.name: m for m in archive.members_report().members}
    assert by_name["to a link"].link_target == "link"
    assert by_name["to a link"].link_target_member is by_name["a.txt"]
    assert by_name["longest"].link_target == _LONGEST.decode()
    assert by_name["too long"].link_target is None
    assert by_name["one line"].type is MemberType.FILE


def _assert_not_kept(link: ArchiveMember) -> None:
    (diagnostic,) = link.diagnostics
    assert diagnostic.code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
    assert diagnostic.context.reason == "target_not_kept"  # type: ignore[union-attr]  # the code's own context type


def test_a_unix_link_with_a_line_break_or_nul_gets_no_target() -> None:
    """The documented limit. In a file read these are targets."""
    links = [("nl", b"a\nb"), ("nul", b"a\0b"), ("long nul", b"abcdefghijkl\0")]
    data = _unix_zip(zipfile.ZIP_DEFLATED, links)
    with _open_pipe(data) as archive:
        _pass_whole(archive)
        members = archive.members_report().members
    found = [m for m in members if m.is_link]
    assert len(found) == len(links)
    for link in found:
        assert link.link_target is None
        assert not link.link_target_unrecorded
        _assert_not_kept(link)
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with (
        _open_pipe(data, config=config) as archive,
        pytest.raises(DiagnosticRaisedError),
    ):
        _pass_whole(archive)


def test_a_unix_link_nobody_looked_at_is_not_reported() -> None:
    links = [("link", b"a.txt"), ("other", b"not/a.txt")]
    with _open_pipe(_unix_zip(zipfile.ZIP_BZIP2, links)) as archive:
        _pass_unread(archive)
        members = archive.members_report().members
    assert [(m.link_target, m.diagnostics) for m in members if m.is_link] == [
        (None, ())
    ] * 2


@pytest.mark.parametrize("read", [False, True])
def test_an_encrypted_unix_link_has_its_target_when_it_was_read(read: bool) -> None:
    data = bytearray(build_zipcrypto_zip(b"right", b"link", b"a.txt"))
    entry = data.index(b"PK\x01\x02")
    data[entry + 5] = 3  # made on Unix
    data[entry + 38 : entry + 42] = struct.pack("<I", 0o120777 << 16)
    with _open_pipe(bytes(data), password=b"right") as archive:
        (_pass_whole if read else _pass_unread)(archive)
        (link,) = archive.members_report().members
    assert link.type is MemberType.SYMLINK
    assert link.link_target == ("a.txt" if read else None)


def test_unix_links_stay_unread_when_the_config_says_so() -> None:
    config = ArchiveyConfig(read_link_targets=False)
    data = _unix_zip(zipfile.ZIP_DEFLATED, _UNIX_LINKS)
    with _open_pipe(data, config=config) as archive:
        _pass_whole(archive)
        members = archive.members_report().members
    assert {member.link_target for member in members} == {None}


@pytest.mark.parametrize("read", [False, True])
def test_a_damaged_unix_link_has_no_target(read: bool) -> None:
    data = _unix_zip(zipfile.ZIP_STORED, [("link", b"target"), ("link2", b"b.txt")])
    data = data.replace(b"target", b"tarnet")
    with _open_pipe(data) as archive:
        for _, stream in archive.stream_members():
            if read and stream is not None:
                with contextlib.suppress(CorruptionError):
                    stream.read()
        by_name = {m.name: m for m in archive.members_report().members}
    assert by_name["link"].link_target is None
    assert by_name["link2"].link_target == "b.txt"


@pytest.mark.parametrize("read", [False, True])
def test_a_unix_link_with_a_damaged_local_signature_has_no_target(read: bool) -> None:
    data = bytearray(_unix_zip(zipfile.ZIP_DEFLATED, [("link", b"a.txt")]))
    data[data.index(b"link") - 30] ^= 1  # the signature of its local header
    with _open_pipe(bytes(data)) as archive:
        for _, stream in archive.stream_members():
            if read and stream is not None:
                with contextlib.suppress(CorruptionError):
                    stream.read()
        _, link, _ = archive.members_report().members
    assert (link.type, link.link_target) == (MemberType.SYMLINK, None)


@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
def test_small_files_do_not_use_up_the_listing_limit(late: bool) -> None:
    """The text of files is not metadata: past its own bound the longest is dropped.
    That a link loses its target to it is an error."""
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=20_000))
    files = [(f"{i}", b"x" * 3000) for i in range(100)]

    def build(*members: tuple[str, bytes]) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(_PipeOut(out) if late else out, "w") as archive:
            for name, data in members:
                mode = 0o100644 if name.isdigit() else 0o120777
                archive.writestr(_entry(name, mode), data)
        return out.getvalue()

    with _open_pipe(build(("link", b"a.txt"), *files), config=config) as archive:
        kept = 0
        for _ in archive.stream_members():
            held = [
                read.link_data or b""
                for read in cast("ZipPipeReader", archive)._read.values()
            ]
            kept = max(kept, sum(map(len, held)))
        by_name = {m.name: m for m in archive.members_report().members}
        assert archive.members_report().error is None
    assert kept <= 20_000 // 4 + len(files)
    assert by_name["link"].link_target == "a.txt"

    long = ("long", b"d/" * 1500)
    for data in (build(long, *files), build(*files, long)):
        for run in _PASSES:
            with (
                _open_pipe(data, config=config) as archive,
                pytest.raises(
                    ResourceLimitError,
                    match=r"'long' was not kept.* 5000 bytes.*max_metadata_bytes=20000",
                ),
            ):
                run(archive)
        roomy = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=2**21))
        with _open_pipe(data, config=roomy) as archive:
            _pass_unread(archive)
            by_name = {m.name: m for m in archive.members_report().members}
        assert by_name["long"].link_target == "d/" * 1500
        unread = dataclasses.replace(config, read_link_targets=False)
        with _open_pipe(data, config=unread) as archive:
            _pass_unread(archive)
            assert archive.members_report().error is None


# --- What is unknown raises -----------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [*_FROM_INDEX, "is_file", "is_dir", "is_link", "is_other", "is_reparse_point"],
)
@pytest.mark.parametrize("loop", ["stream_members", "iter"])
def test_a_field_the_index_decides_raises_in_the_loop(name: str, loop: str) -> None:
    with _open_pipe(_zip()) as archive:
        members = (
            iter(archive)
            if loop == "iter"
            else (member for member, _ in archive.stream_members())
        )
        for member in members:
            with pytest.raises(ArchiveyUsageError, match=r"members_report\(\)"):
                getattr(member, name)
            with pytest.raises(ArchiveyUsageError):  # not hidden as a missing field
                hasattr(member, name)
        getattr(member, name)


def test_what_the_local_header_says_is_there_in_the_loop() -> None:
    with _open_pipe(_zip()) as archive:
        for member, stream in archive.stream_members():
            if member.name == "dir/a.txt":
                assert (member.size, member.modified.year) == (300, 2026)  # type: ignore[union-attr]
                assert member.hashes
                assert stream is not None and stream.read() == b"hello\n" * 50
                assert member.verified is Verification.CHECKSUM


def test_late_sizes_reach_the_callers_member_once_the_pass_moves_on() -> None:
    seen = []
    with _open_pipe(_zip(late=True)) as archive:
        for member, _ in archive.stream_members():
            seen.append((member, member.size))
    long, size_in_the_loop = seen[2]
    assert size_in_the_loop is None
    assert long.size == len(LONG)


def test_a_predicate_on_the_type_raises_and_one_on_the_name_works() -> None:
    with (
        _open_pipe(_zip()) as archive,
        pytest.raises(ArchiveyUsageError, match=r"member\.type is not known"),
    ):
        list(archive.stream_members(lambda member: member.is_file))
    with _open_pipe(_zip()) as archive:
        got = [m.name for m, _ in archive.stream_members(lambda m: "a" in m.name)]
    assert got == ["dir/a.txt"]


def test_the_loops_member_prints_copies_and_compares() -> None:
    with _open_pipe(_zip()) as archive:
        kept = [
            (member, copy.copy(member), member.replace(name=member.name))
            for member, _ in archive.stream_members()
        ]
    (final, first, same), (_, second, _) = kept[:2]
    assert "name='dir/'" in repr(first)
    assert "unknown until the ZIP's end: type, mode" in repr(first)
    assert first == same == copy.copy(first) == pickle.loads(pickle.dumps(first))
    assert first != second
    assert first != final
    renamed = first.replace(name="x")
    assert (renamed.name, first.name) == ("x", "dir/")
    with pytest.raises(ArchiveyUsageError):
        renamed.type  # noqa: B018
    with pytest.raises(ArchiveyUsageError, match=r"member\.mode"):
        first.replace(mode=0o644)
    with pytest.raises(TypeError, match="nope"):
        first.replace(nope=1)


def test_extract_all_is_refused_and_a_copy_extracts(tmp_path: Path) -> None:
    with (
        _open_pipe(_zip()) as archive,
        pytest.raises(StreamNotSeekableError, match="allow_temp_copy=True"),
    ):
        archive.extract_all(tmp_path / "out")
    assert not (tmp_path / "out").exists()
    with _open_pipe(_zip(), allow_temp_copy=True) as archive:
        archive.extract_all(tmp_path / "out")
    assert (tmp_path / "out/dir/long.bin").read_bytes() == LONG


def test_members_of_a_copy_are_complete_in_the_loop() -> None:
    with _open_pipe(_zip(), allow_temp_copy=True) as archive:
        types = [member.type for member, _ in archive.stream_members()]
    assert types[0] is MemberType.DIRECTORY
    assert types[-1] is MemberType.SYMLINK


def test_verify_all_reports_members_in_full() -> None:
    data = bytearray(_zip(zipfile.ZIP_STORED))
    data[data.index(b"hello")] ^= 1
    with _open_pipe(bytes(data)) as archive:
        report = archive.verify_all()
    ((member, error),) = report.failures
    assert (member.name, member.is_file) == ("dir/a.txt", True)
    assert isinstance(error, CorruptionError)

    with _open_pipe(bytes(data[:-10])) as archive:  # its index ends early
        report = archive.verify_all()
    assert report.structure_error is not None
    ((member, _),) = report.failures
    with pytest.raises(ArchiveyUsageError):
        member.type  # noqa: B018


# --- Damage -----------------------------------------------------------------------------


# A late member's decoder must reach its end before the pass goes on, and damage makes
# these two stop before it (``test_the_pass_ends_where_a_late_member_does_not_decode``).
_FAILS_ALONE = [
    pytest.param(method, late, id=f"{name}-{'late' if late else 'sized'}")
    for name, method, late in (
        ("stored", zipfile.ZIP_STORED, False),
        ("stored", zipfile.ZIP_STORED, True),
        ("deflate", zipfile.ZIP_DEFLATED, False),
        ("deflate", zipfile.ZIP_DEFLATED, True),
        ("bzip2", zipfile.ZIP_BZIP2, False),
        ("lzma", zipfile.ZIP_LZMA, False),
    )
]


@pytest.mark.parametrize(("method", "late"), _FAILS_ALONE)
def test_a_damaged_member_fails_alone(method: int, late: bool) -> None:
    # At level 0 DEFLATE keeps the bytes as they are, so the damage changes content and
    # the data still decodes to its end. In compressed data that depends on the zlib
    # that wrote it: zlib-ng is in python.org's Python 3.14 for Windows.
    data = bytearray(_zip(method, late=late, level=0 if late else None))
    at = data.index(b"dir/long.bin")
    data[at + 200] ^= 0xFF
    failed, good = [], []
    with _open_pipe(bytes(data)) as archive:
        for member, stream in archive.stream_members():
            assert stream is not None or member.name == "dir/"
            try:
                content = None if stream is None else stream.read()
            except CorruptionError:
                failed.append(member.name)
            else:
                good.append((member.name, content))
        assert archive.members_report().error is None
    assert failed == ["dir/long.bin"]
    assert [name for name, _ in good] == ["dir/", "dir/a.txt", "empty", "link"]


# How a caller's loop treats a member's stream.
_USES = [
    pytest.param(lambda stream: None, id="skipped"),
    pytest.param(lambda stream: stream.read(10), id="partly-read"),
    pytest.param(lambda stream: stream.read(), id="read"),
]


def _names_until_the_error(
    data: bytes, use: Callable[[Any], object], error: type[Exception], **kwargs: Any
) -> list[str]:
    """The members the loop gives when it goes on past each member's own errors."""
    names = []
    with _open_pipe(data, **kwargs) as archive:
        with pytest.raises(error):
            for member, stream in archive.stream_members():
                names.append(member.name)
                if stream is not None:
                    with contextlib.suppress(archivey.ArchiveyError):
                        use(stream)
        assert (
            archive._current is None
            or archive._current.decoder is None
            or (  # type: ignore[attr-defined]
                archive._current.decoder.closed  # type: ignore[attr-defined]
            )
        )
    return names


@pytest.mark.parametrize("use", _USES)
@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_the_pass_ends_where_a_late_member_does_not_decode(
    method: int, use: Callable[[Any], object]
) -> None:
    data = bytearray(_zip(method, late=True))
    data[data.index(b"dir/long.bin") + 200] ^= 0xFF
    names = _names_until_the_error(bytes(data), use, CorruptionError)
    assert names == ["dir/", "dir/a.txt", "dir/long.bin"]


def _with_planted_member(method: int) -> bytes:
    """An honest archive streamed by ``zipfile``. The content of its first member, which
    DEFLATE stores as it is, holds a data descriptor that fits where it stands, and a
    whole member after it."""
    head, tail = random.Random(1).randbytes(1000), random.Random(2).randbytes(9000)
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("evil.sh", b"echo pwned")
    planted = evil.getvalue()[: archive.start_dir]

    def build(stored_size: int) -> bytes:
        descriptor = struct.pack(
            "<4sLLL", b"PK\x07\x08", zlib.crc32(head), stored_size, len(head)
        )
        out = io.BytesIO()
        with zipfile.ZipFile(_PipeOut(out), "w", method) as archive:
            archive.writestr("upload.bin", head + descriptor + planted + tail)
            archive.writestr("readme.txt", b"hello")
        return out.getvalue()

    data_start = 30 + len("upload.bin")
    return build(build(0).index(b"PK\x07\x08") - data_start)


@pytest.mark.parametrize("use", _USES)
def test_a_member_planted_in_anothers_content_is_not_handed_out(
    use: Callable[[Any], object],
) -> None:
    data = _with_planted_member(zipfile.ZIP_DEFLATED)
    with archivey.open_archive(io.BytesIO(data)) as archive:
        assert [m.name for m in archive.members()] == ["upload.bin", "readme.txt"]
    assert _names_until_the_error(data, use, CorruptionError) == ["upload.bin"]
    with _open_pipe(data) as archive:
        report = archive.members_report()
    assert isinstance(report.error, CorruptionError)
    assert [member.name for member in report.members] == ["upload.bin"]


@pytest.mark.parametrize("use", _USES)
def test_a_member_planted_in_stored_content_fails_the_pass_at_its_end(
    use: Callable[[Any], object],
) -> None:
    """The documented limit: a STORED member with its sizes after it has nothing that
    tells the planted end from the real one before the index does."""
    data = _with_planted_member(zipfile.ZIP_STORED)
    names = _names_until_the_error(data, use, CorruptionError)
    assert names == ["upload.bin", "evil.sh"]


def _as_method(data: bytes, method: int) -> bytes:
    """``data`` with its first member's method changed in both its headers."""
    changed = bytearray(data)
    for at in (8, _index_at(data) + 10):
        changed[at : at + 2] = method.to_bytes(2, "little")
    return bytes(changed)


@pytest.mark.parametrize("use", _USES)
def test_a_late_member_that_cannot_decode_here_ends_the_pass(
    use: Callable[[Any], object],
) -> None:
    data = _late_zip(LONG, zipfile.ZIP_BZIP2)
    unknown = _as_method(data, 77)
    assert _names_until_the_error(unknown, use, UnsupportedFeatureError) == ["big"]
    excluded = ArchiveyConfig(
        formats=FormatPolicy(exclude={CompressionAlgorithm.BZIP2})
    )
    names = _names_until_the_error(data, use, UnsupportedFeatureError, config=excluded)
    assert names == ["big"]


@pytest.mark.parametrize("use", _USES)
def test_a_limit_the_decoder_meets_while_reading_ends_the_pass(
    use: Callable[[Any], object],
) -> None:
    """The xz decoder reads its dictionary size with its first block, not at open."""
    packed = lzma.compress(LONG)
    out = io.BytesIO()
    for name, method, content, crc, size in (
        (b"big", 95, packed, zlib.crc32(LONG), len(LONG)),
        (b"next", 0, b"next", zlib.crc32(b"next"), 4),
    ):
        header = (b"PK\x03\x04", 63, 8, method, 0, 0x5C22, 0, 0, 0, len(name), 0)
        out.write(struct.pack("<4s5H3L2H", *header) + name + content)
        out.write(struct.pack("<4s3L", b"PK\x07\x08", crc, len(content), size))
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1 << 20))
    names = _names_until_the_error(
        out.getvalue(), use, ResourceLimitError, config=config
    )
    assert names == ["big"]


def test_lzma_without_an_end_marker_needs_its_size_first() -> None:
    data = bytearray(_zip(zipfile.ZIP_LZMA, late=True))
    at = data.index(b"dir/a.txt") - 30
    data[at + 6] &= ~2
    with (
        _open_pipe(bytes(data)) as archive,
        pytest.raises(UnsupportedFeatureError, match="allow_temp_copy=True"),
    ):
        _read(archive)


# --- Decompression limits -------------------------------------------------------------


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2])
def test_a_late_member_is_held_to_the_ratio(method: int) -> None:
    data = _late_zip(bytes(20 << 20), method)
    for archive in (archivey.open_archive(io.BytesIO(data)), _open_pipe(data)):
        with archive:
            members = archive.stream_members()
            _, stream = next(members)
            assert stream is not None
            with pytest.raises(ResourceLimitError, match="max_ratio") as caught:
                stream.read()
        assert not isinstance(caught.value, AlwaysStopResourceLimitError)
        assert caught.value.member_name == "big"


@pytest.mark.parametrize("use", _USES)
def test_a_late_member_over_the_ratio_ends_the_pass(
    use: Callable[[Any], object],
) -> None:
    """Its end cannot be reached within the limit, so what follows it is not known."""
    data = _late_zip(bytes(20 << 20), zipfile.ZIP_DEFLATED)
    assert _names_until_the_error(data, use, ResourceLimitError) == ["big"]


def test_a_late_members_blank_start_is_not_judged_before_the_rest_arrives() -> None:
    content = bytes(20 << 20) + random.Random(2).randbytes(1 << 20)
    with _open_pipe(_late_zip(content, zipfile.ZIP_DEFLATED)) as archive:
        assert _read(archive) == [("big", content), ("next", b"next")]


def test_a_failed_late_check_fails_again() -> None:
    data = bytearray(_zip(zipfile.ZIP_STORED, late=True))
    data[data.index(b"hello")] ^= 1
    with _open_pipe(bytes(data)) as archive:
        for member, stream in archive.stream_members():
            if member.name == "dir/a.txt":
                assert stream is not None
                for _ in range(2):
                    with pytest.raises(CorruptionError):
                        stream.read()


@pytest.mark.parametrize("late", [False, True], ids=["sized", "late"])
def test_a_stream_that_ends_early_is_truncated(late: bool) -> None:
    data = _zip(zipfile.ZIP_STORED, late=late)
    with _open_pipe(data[: data.index(b"dir/long.bin") + 5000]) as archive:
        with pytest.raises(TruncatedError):
            _read(archive)
        report = archive.members_report()
    assert isinstance(report.error, TruncatedError)
    # Unknown stays unknown when the index never came.
    with pytest.raises(ArchiveyUsageError):
        report.members[0].type  # noqa: B018


def _index_at(data: bytes) -> int:
    return data.index(b"PK\x01\x02")


def _index_names_another(data: bytes) -> bytes:
    at = data.index(b"dir/a.txt", _index_at(data))
    return data[:at] + b"dir/b.txt" + data[at + 9 :]


def _index_renames_with_a_unicode_path(data: bytes) -> bytes:
    """The name bytes agree. A Unicode Path field in the index alone gives another."""
    at = data.index(b"dir/a.txt", _index_at(data)) - 46
    name = b"dir/b.txt"
    field = struct.pack("<HHBI", 0x7075, 5 + 9, 1, zlib.crc32(b"dir/a.txt")) + name
    (old,) = struct.unpack_from("<H", data, at + 30)
    changed = bytearray(data)
    struct.pack_into("<H", changed, at + 30, old + len(field))
    end = data.rindex(b"PK\x05\x06")
    (size,) = struct.unpack_from("<I", data, end + 12)
    struct.pack_into("<I", changed, end + 12, size + len(field))
    return bytes(changed[: at + 55]) + field + bytes(changed[at + 55 :])


def _index_says_another_crc(data: bytes) -> bytes:
    at = data.index(b"dir/a.txt", _index_at(data)) - 46 + 16
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1 :]


def _index_leaves_out_the_first(data: bytes) -> bytes:
    at = _index_at(data)
    second = data.index(b"PK\x01\x02", at + 4)
    end = data.rindex(b"PK\x05\x06")
    record = bytearray(data[end:])
    count, _, size = struct.unpack_from("<HHI", record, 8)
    struct.pack_into("<HHI", record, 8, count - 1, count - 1, size - (second - at))
    return data[:at] + data[second:end] + bytes(record)


def _index_lists_one_twice(data: bytes) -> bytes:
    """The first member's record again over the third's: the count still fits."""
    at = _index_at(data)
    starts = [at]
    for _ in range(3):
        starts.append(data.index(b"PK\x01\x02", starts[-1] + 4))
    first, third = data[at : starts[1]], data[starts[2] : starts[3]]
    end = data.rindex(b"PK\x05\x06")
    record = bytearray(data[end:])
    (size,) = struct.unpack_from("<I", record, 12)
    struct.pack_into("<I", record, 12, size + len(first) - len(third))
    return data[: starts[2]] + first + data[starts[3] : end] + bytes(record)


def _index_points_elsewhere(data: bytes) -> bytes:
    at = data.index(b"dir/a.txt", _index_at(data)) - 46 + 42
    (offset,) = struct.unpack_from("<I", data, at)
    return data[:at] + struct.pack("<I", offset + 1) + data[at + 4 :]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param(_index_names_another, "another name", id="name"),
        pytest.param(
            _index_renames_with_a_unicode_path, "another name", id="unicode-path"
        ),
        pytest.param(_index_says_another_crc, "another CRC-32", id="crc"),
        pytest.param(_index_leaves_out_the_first, "leaves out 'dir/'", id="left-out"),
        pytest.param(_index_lists_one_twice, "'dir/', twice", id="twice"),
        pytest.param(_index_points_elsewhere, "no member was read", id="offset"),
        pytest.param(lambda data: data[:-22], None, id="no-end-record"),
        pytest.param(lambda data: data[: _index_at(data)], None, id="no-index"),
    ],
)
def test_an_index_that_does_not_fit_the_members_fails_the_pass(
    change: Callable[[bytes], bytes], message: str | None
) -> None:
    names = []
    with _open_pipe(change(_zip())) as archive:
        with pytest.raises(CorruptionError, match=message):
            for member, stream in archive.stream_members():
                names.append(member.name)
        report = archive.members_report()
    assert len(names) == 5
    assert isinstance(report.error, CorruptionError)
    assert [member.name for member in report.members] == names
    for member in report.members:
        with pytest.raises(ArchiveyUsageError):
            member.type  # noqa: B018
    with _open_pipe(change(_zip())) as archive:
        verified = archive.verify_all()
    with pytest.raises(CorruptionError, match=message):
        verified.raise_for_failure()


@pytest.mark.parametrize("name", ["b", "empty"])
def test_a_damaged_local_signature_fails_that_member_only(name: str) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for member in ("a", "b", "empty", "c"):
            archive.writestr(member, b"" if member == "empty" else member * 100)
        offset = archive.getinfo(name).header_offset
    data = bytearray(out.getvalue())
    data[offset + 1] ^= 1

    def errors(reader: archivey.ArchiveReader) -> dict[str, str | None]:
        found: dict[str, str | None] = {}
        with reader:
            for member, stream in reader.stream_members():
                assert stream is not None
                try:
                    stream.read()
                except CorruptionError as exc:
                    found[member.name] = exc.message
                else:
                    found[member.name] = None
        return found

    from_pipe = errors(_open_pipe(bytes(data)))
    assert [member for member, error in from_pipe.items() if error] == [name]
    assert "Bad magic number" in str(from_pipe[name])
    assert from_pipe == errors(archivey.open_archive(io.BytesIO(data), streaming=True))


def test_a_repeated_name_is_reported_and_its_last_copy_is_current() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("a", b"old")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("a", b"new")
    with _open_pipe(out.getvalue()) as archive:
        assert _read(archive) == [("a", b"old"), ("a", b"new")]
        report = archive.members_report()
        assert [member.is_current for member in report.members] == [False, True]
        codes = archive.diagnostics.counts
    assert codes.get(DiagnosticCode.MEMBER_NAME_DUPLICATE) == 1


# --- Limits -----------------------------------------------------------------------------


def test_max_members_is_counted_as_they_arrive() -> None:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=3))
    names = []
    with (
        _open_pipe(_zip(), config=config) as archive,
        pytest.raises(ResourceLimitError, match="max_members"),
    ):
        for member, _ in archive.stream_members():
            names.append(member.name)
    assert len(names) == 3


def _with_local_extra(name: bytes, extra: bytes) -> bytes:
    """An empty member whose local header alone has ``extra``."""
    return struct.pack(
        "<4s5H3L2H", b"PK\x03\x04", 20, 0, 0, 0, 0, 0, 0, 0, len(name), len(extra)
    ) + (name + extra)


def test_local_extra_fields_are_not_kept() -> None:
    limit = 200_000
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=limit))
    field = struct.pack("<HH", 0x9999, 60_000) + bytes(60_000)
    data = b"".join(_with_local_extra(b"%03d" % i, field) for i in range(200))
    archive = _open_pipe(data, config=config)
    tracemalloc.start()
    try:
        with archive:
            for _ in archive.stream_members():
                held, _peak = tracemalloc.get_traced_memory()
                assert held < 3_000_000
    except ArchiveyError:
        pass  # no index
    finally:
        tracemalloc.stop()


def test_a_member_nobody_reads_is_not_held() -> None:
    """It is decoded to find where it ends, and none of it is kept."""
    size = 8 << 20
    whole = io.BytesIO()
    with zipfile.ZipFile(whole, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr("big", random.Random(1).randbytes(size))
    data = with_data_descriptor(whole.getvalue())

    def list_names() -> None:
        with _open_pipe(data) as archive:
            assert [m.name for m, _ in archive.stream_members()] == ["big"]

    # The source keeps ``data`` itself, outside the measured window.
    assert traced_peak(list_names) < size // 2


def test_a_local_name_a_unicode_path_field_replaces_is_counted() -> None:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=200_000))
    data = b""
    for i in range(10):
        name = b"%060000d" % i
        path = struct.pack("<BI", 1, zlib.crc32(name)) + b"%d" % i
        data += _with_local_extra(name, struct.pack("<HH", 0x7075, len(path)) + path)
    names = []
    with (
        _open_pipe(data, config=config) as archive,
        pytest.raises(ResourceLimitError, match="local header"),
    ):
        for member, _ in archive.stream_members():
            names.append(member.name)
    assert names == ["0", "1", "2", "3"]


def _index_extra(data: bytes, field: bytes) -> bytes:
    """``data`` with ``field`` added to the extra fields of its first index entry."""
    at = _index_at(data)
    name_len, extra_len = struct.unpack_from("<HH", data, at + 28)
    end = data.rindex(b"PK\x05\x06")
    changed = bytearray(data)
    struct.pack_into("<H", changed, at + 30, extra_len + len(field))
    (size,) = struct.unpack_from("<I", data, end + 12)
    struct.pack_into("<I", changed, end + 12, size + len(field))
    put = at + 46 + name_len + extra_len
    return bytes(changed[:put]) + field + bytes(changed[put:])


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(_zip, id="member-comments"),
        pytest.param(
            lambda: _index_extra(
                _zip(), struct.pack("<HH", 0x9999, 3000) + b"e" * 3000
            ),
            id="extra-field",
        ),
        pytest.param(lambda: _zip(comment=b"c" * 3000), id="archive-comment"),
    ],
)
def test_the_text_of_the_index_counts_as_from_a_file(
    build: Callable[[], bytes],
) -> None:
    """``max_metadata_bytes`` refuses the same archives from a pipe and from a file, to
    the byte."""
    data = build()

    def refused(pipe: bool, most: int) -> bool:
        config = ArchiveyConfig(
            listing_limits=ListingLimits(max_metadata_bytes=most),
            read_link_targets=False,  # a pipe keeps none, so it counts none
        )
        source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
        opener = archivey.open_pipe if pipe else archivey.open_archive
        with opener(source, config=config) as archive:
            try:
                assert archive.members_report().error is None
            except ResourceLimitError:
                return True
            return False

    low, high = 0, 100_000
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if refused(False, middle) else (low, middle)
    assert refused(True, low)
    assert not refused(True, high)


def test_a_refused_index_leaves_its_fields_unknown() -> None:
    # The first member's index entry fits, with a field that its local header does not
    # have, and a later one's does not.
    data = _index_extra(_zip(), struct.pack("<HH", 0x9999, 4) + b"eeee")
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=145))
    members, before = [], []
    with (
        _open_pipe(data, config=config) as archive,
        pytest.raises(ResourceLimitError, match="max_metadata_bytes=145"),
    ):
        for member, _ in archive.stream_members():
            members.append(member)
            before.append((dict(member.extra), member.modified))
    assert len(members) == 5
    assert [(member.extra, member.modified) for member in members] == before
    for member in members:
        with pytest.raises(ArchiveyUsageError):
            member.comment  # noqa: B018


def test_the_bytes_held_after_the_members_have_a_bound_without_max_members() -> None:
    config = ArchiveyConfig(
        listing_limits=ListingLimits(max_members=None, max_metadata_bytes=10_000)
    )
    with (
        _open_pipe(_zip() + bytes(2_000_000), config=config) as archive,
        pytest.raises(
            ResourceLimitError,
            match="follow the ZIP's last member.*for the 5 members that were read, "
            r"within ListingLimits\.max_metadata_bytes=10000 takes",
        ),
    ):
        _read(archive)


def test_bytes_after_the_members_are_held_up_to_the_listing_limits() -> None:
    config = ArchiveyConfig(
        listing_limits=ListingLimits(max_members=10, max_metadata_bytes=10_000)
    )
    with (
        _open_pipe(_zip() + bytes(2_000_000), config=config) as archive,
        pytest.raises(
            ResourceLimitError,
            match="follow the ZIP's last member.*"
            "max_members=10 and max_metadata_bytes=10000",
        ),
    ):
        _read(archive)


# --- Passwords --------------------------------------------------------------------------

_TEXT = b"secret text " * 40
_ENCRYPTED = [
    pytest.param(
        lambda: build_zipcrypto_zip(b"right", b"a.txt", _TEXT), id="zipcrypto"
    ),
    pytest.param(lambda: bit3_stored_zipcrypto(b"right", _TEXT), id="zipcrypto-late"),
    pytest.param(
        lambda: build_aes_zip([(b"a.txt", _TEXT)], password=b"right"),
        id="aes",
        marks=_AES,
    ),
    pytest.param(
        lambda: build_aes_zip([(b"a.txt", _TEXT)], password=b"right", method=0),
        id="aes-stored",
        marks=_AES,
    ),
]


@pytest.mark.parametrize("build", _ENCRYPTED)
@pytest.mark.parametrize(
    "password",
    [
        pytest.param(b"right", id="one"),
        pytest.param([b"wrong", b"right"], id="several"),
        pytest.param(lambda request: b"right", id="provider"),
    ],
)
def test_an_encrypted_member_reads_with_its_password(
    build: Callable[[], bytes], password: Any
) -> None:
    with _open_pipe(build(), password=password) as archive:
        assert _read(archive) == [("a.txt", _TEXT)]
        report = archive.members_report()
    assert report.error is None
    assert report.members[0].is_encrypted


@pytest.mark.parametrize("build", _ENCRYPTED)
@pytest.mark.parametrize("password", [None, b"wrong"], ids=["none", "wrong"])
def test_without_the_password_the_member_fails_and_the_list_is_whole(
    build: Callable[[], bytes], password: bytes | None
) -> None:
    with _open_pipe(build(), password=password) as archive:
        for _, stream in archive.stream_members():
            assert stream is not None
            with pytest.raises(EncryptionError):
                stream.read()
        report = archive.members_report()
    assert report.error is None
    assert report.members[0].is_file


def test_of_several_passwords_the_first_the_header_accepts_is_used() -> None:
    """The data cannot be read again to try the next one, so the read fails."""
    data = build_stored_zipcrypto_zip([(b"right", b"a.txt", _TEXT)])
    collider = find_check_byte_collision(data, "a.txt", b"right")
    with _open_pipe(data, password=[collider, b"right"]) as archive:
        for _, stream in archive.stream_members():
            assert stream is not None
            with pytest.raises((EncryptionError, CorruptionError)):
                stream.read()
        assert archive.members_report().error is None


def _with_index_flags(data: bytes, flip: int) -> bytes:
    """``data`` with ``flip`` flipped in the flags of its first index entry."""
    changed = bytearray(data)
    at = _index_at(data) + 8
    (flags,) = struct.unpack_from("<H", data, at)
    struct.pack_into("<H", changed, at, flags ^ flip)
    return bytes(changed)


def _strong_in_the_local_header_only() -> bytes:
    """PKWARE Strong Encryption is bit 6."""
    data = bytearray(build_zipcrypto_zip(b"right", b"a.txt", _TEXT))
    data[6] ^= 1 << 6
    return bytes(data)


def test_strong_encryption_in_the_local_header_only_ends_the_pass() -> None:
    """Stricter than a read from a file, which goes by the index. The pass read the
    member by the header that says it cannot be decrypted."""
    data = _strong_in_the_local_header_only()
    with archivey.open_archive(io.BytesIO(data), password=b"right") as archive:
        assert archive.read("a.txt") == _TEXT
    with (
        _open_pipe(data, password=b"right") as archive,
        pytest.raises(CorruptionError, match="another encryption than"),
    ):
        for _ in archive.stream_members():
            pass


def _with_index_aes(data: bytes, at: int, value: int) -> bytes:
    """``data`` with one byte of the AES record in its only index entry set."""
    changed = bytearray(data)
    record = data.index(b"\x01\x99\x07\x00", _index_at(data)) + 4
    assert changed[record + at] != value
    changed[record + at] = value
    return bytes(changed)


@pytest.mark.parametrize("read", [False, True], ids=["skipped", "read"])
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda: _with_index_flags(_late_zip(_TEXT, zipfile.ZIP_STORED), 1),
            id="index-only",
        ),
        pytest.param(
            lambda: _with_index_flags(
                build_zipcrypto_zip(b"right", b"a.txt", _TEXT), 1
            ),
            id="local-header-only",
        ),
        # Bit 6 is PKWARE Strong Encryption, which no read here can decrypt.
        pytest.param(
            lambda: _with_index_flags(
                build_zipcrypto_zip(b"right", b"a.txt", _TEXT), 1 << 6
            ),
            id="strong-in-the-index-only",
        ),
        pytest.param(
            lambda: _with_index_aes(
                build_aes_zip([(b"a.txt", _TEXT)], password=b"right"), 4, 1
            ),
            id="aes-strength",
            marks=_AES,
        ),
        pytest.param(
            lambda: _with_index_aes(
                build_aes_zip([(b"a.txt", _TEXT)], password=b"right"), 5, 0
            ),
            id="aes-method",
            marks=_AES,
        ),
    ],
)
def test_headers_that_disagree_on_the_encryption_end_the_pass(
    build: Callable[[], bytes], read: bool
) -> None:
    """A read from a file refuses such a member, so the pass must not end cleanly."""
    data = build()
    with (
        archivey.open_archive(io.BytesIO(data), password=b"right") as archive,
        pytest.raises((CorruptionError, UnsupportedFeatureError)),
    ):
        archive.read(archive.members()[0])
    with _open_pipe(data, password=b"right") as archive:
        with pytest.raises(CorruptionError, match="another encryption than"):
            for _, stream in archive.stream_members():
                if read and stream is not None:
                    stream.read()
        assert isinstance(archive.members_report().error, CorruptionError)


@_AES
def test_aes_with_sizes_after_the_data_is_refused_when_read() -> None:
    data = with_data_descriptor(
        build_aes_zip([(b"a.txt", _TEXT)], password=b"right", vendor_version=1)
    )
    with _open_pipe(data, password=b"right") as archive:
        for _, stream in archive.stream_members():
            assert stream is not None
            with pytest.raises(UnsupportedFeatureError, match="allow_temp_copy=True"):
                stream.read()


def test_the_check_after_the_data_uses_the_descriptor() -> None:
    """A descriptor that disagrees with the data fails the read, however it is read."""
    data = bytearray(_zip(late=True))
    crc = zlib.crc32(LONG).to_bytes(4, "little")
    at = data.index(b"PK\x07\x08" + crc)
    data[at + 4] ^= 1
    with _open_pipe(bytes(data)) as archive, pytest.raises(CorruptionError):
        for member, stream in archive.stream_members():
            if member.name == "dir/long.bin":
                assert stream is not None
                while stream.read(1000):
                    pass


@pytest.mark.parametrize("chunk", [-1, 1000])
def test_a_late_member_that_ends_early_is_truncated_as_from_a_file(chunk: int) -> None:
    """Its data decodes to fewer bytes than the descriptor and the index say."""
    data = _late_zip(_TEXT, zipfile.ZIP_DEFLATED)
    size = struct.pack("<I", len(_TEXT))
    assert data.count(size) == 2
    data = data.replace(size, struct.pack("<I", len(_TEXT) + 100))

    def outcome(archive: archivey.ArchiveReader) -> list[tuple[str, str]]:
        seen = []
        for member, stream in archive.stream_members():
            assert stream is not None
            try:
                while stream.read(chunk) and chunk > 0:
                    pass
                seen.append((member.name, "read"))
            except ArchiveyError as exc:
                # The error stays: the stream does not end after it as if whole.
                with pytest.raises(type(exc)):
                    stream.read(1)
                seen.append((member.name, f"{type(exc).__name__}: {exc.message}"))
        return seen

    with archivey.open_archive(io.BytesIO(data)) as archive:
        from_file = outcome(archive)
    with _open_pipe(data) as archive:
        from_pipe = outcome(archive)
    assert from_file[0][1].startswith("TruncatedError")
    assert from_pipe == from_file


def test_a_stored_size_the_data_does_not_have_ends_the_pass() -> None:
    """The descriptor and the index give the same wrong stored size. The CRC-32 finds the
    end of the data, and a file read takes the stated number of bytes, and fails."""
    data = bytearray(_late_zip(_TEXT, zipfile.ZIP_STORED))
    wrong = struct.pack("<I", len(_TEXT) + 5)
    at = data.index(b"PK\x07\x08")
    data[at + 8 : at + 12] = wrong
    index = _index_at(bytes(data))
    data[index + 20 : index + 24] = wrong
    with (
        archivey.open_archive(io.BytesIO(data)) as archive,
        pytest.raises(CorruptionError),
    ):
        archive.read("big")
    with (
        _open_pipe(bytes(data)) as archive,
        pytest.raises(CorruptionError, match="another compressed size than"),
    ):
        _read(archive)


@pytest.mark.parametrize(
    ("low_only", "error"), [(False, TruncatedError), (True, CorruptionError)]
)
def test_a_late_member_past_4_gib_that_ends_early(
    low_only: bool, error: type[ArchiveyError]
) -> None:
    """Truncated against a descriptor with the full size. One with 4 bytes holds the
    size modulo 2**32, which says nothing of data past 4 GiB."""

    class Data:
        low_size_only = low_only
        unproven = True
        link_scan = None
        decoder: Any = None

        def finish(self) -> Any:
            size = 2 * _4_GIB
            return SimpleNamespace(crc=1, file_size=6 if low_only else size)

        def check_count(self) -> None:
            pass

        def stopped_by(self, exc: BaseException) -> None:
            assert isinstance(exc, ArchiveyError)  # no interrupt

    check = _LateCheck(io.BytesIO(b"hello"), cast("Any", Data()))
    check.size = _4_GIB  # as if that much was read already
    with pytest.raises(error):
        check.read()
