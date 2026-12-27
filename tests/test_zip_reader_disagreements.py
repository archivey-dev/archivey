"""ZIP shapes that two readers take differently, reported and refused under ``STRICT``.

Each one read without a report until the ZipDiff corpus showed it ("My ZIP isn't your
ZIP", USENIX Security 2025).
"""

from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass

import pytest

from archivey import ArchiveyConfig, DiagnosticPolicy, open_archive
from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.exceptions import CorruptionError, DiagnosticRaisedError
from archivey.internal.diagnostic_contexts import (
    ArchiveStructureContext,
    HeaderAmbiguityContext,
    LocalHeaderContext,
)
from tests.streams_util import NonSeekableBytesIO

_BIT3, _UTF8 = 0x8, 0x800
_ALL32 = 0xFFFF_FFFF


@dataclass
class _Entry:
    """A member, stored or (``method=8``) deflated. ``local`` and ``listed`` are
    the sizes the two headers give (compressed, uncompressed), the data's own when ``None``."""

    name: bytes
    data: bytes
    flags: int = 0
    local: tuple[int, int] | None = None
    listed: tuple[int, int] | None = None
    local_extra: bytes = b""
    extra: bytes = b""
    descriptor: tuple[int, int] | None = None
    external: int = 0
    method: int = 0

    @property
    def packed(self) -> bytes:
        if self.method == 0:
            return self.data
        deflate = zlib.compressobj(wbits=-15)
        return deflate.compress(self.data) + deflate.flush()

    def local_bytes(self) -> bytes:
        crc, sizes = zlib.crc32(self.data), (len(self.packed), len(self.data))
        after = b""
        if self.descriptor is not None:
            after = struct.pack("<4s3L", b"PK\x07\x08", crc, *self.descriptor)
            crc, sizes = 0, (0, 0)
        return (
            struct.pack(
                "<4s5H3L2H",
                *(b"PK\x03\x04", 20, self.flags, self.method, 0, 0x5A21, crc),
                *(self.local or sizes),
                *(len(self.name), len(self.local_extra)),
            )
            + self.name
            + self.local_extra
            + self.packed
            + after
        )

    def directory_bytes(self, offset: int) -> bytes:
        return (
            struct.pack(
                "<4s6H3L5H2L",
                *(b"PK\x01\x02", 0x314, 20, self.flags, self.method, 0, 0x5A21),
                zlib.crc32(self.data),
                *(self.listed or (len(self.packed), len(self.data))),
                *(len(self.name), len(self.extra), 0, 0, 0),
                *(self.external, offset),
            )
            + self.name
            + self.extra
        )


def _end(count: int, size: int, offset: int) -> bytes:
    return struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, count, count, size, offset, 0)


def _zip(*entries: _Entry) -> bytes:
    body, directory = b"", b""
    for entry in entries:
        directory += entry.directory_bytes(len(body))
        body += entry.local_bytes()
    return body + directory + _end(len(entries), len(directory), len(body))


def _read(
    data: bytes, *, pipe: bool = False, strict: bool = False
) -> tuple[dict[str, bytes], list[Diagnostic]]:
    """Every member's data, and the reports."""
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy.STRICT if strict else DiagnosticPolicy()
    )
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    found = {}
    with open_archive(source, config=config, pipe=pipe) as reader:
        for member, stream in reader.stream_members():
            found[member.name] = b"" if stream is None else stream.read()
        return found, list(reader.diagnostics.retained)


def _refused_when_strict(data: bytes, code: DiagnosticCode, *, pipe: bool) -> None:
    with pytest.raises(DiagnosticRaisedError) as raised:
        _read(data, pipe=pipe, strict=True)
    assert raised.value.diagnostic.code is code


# -- the local header's sizes ---------------------------------------------------------


@pytest.mark.parametrize("local", [(0, 0), (4, 8), (8, 4), (_ALL32, _ALL32)])
def test_local_sizes_that_differ_are_reported(local: tuple[int, int]) -> None:
    data = _zip(_Entry(b"a", b"12345678", local=local), _Entry(b"b", b"x"))
    found, reports = _read(data)
    assert found == {"a": b"12345678", "b": b"x"}
    (report,) = reports
    assert report.code is DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS
    assert isinstance(report.context, LocalHeaderContext)
    assert (report.context.field, report.context.member_name) == ("size", "a")
    _refused_when_strict(data, report.code, pipe=False)
    # The pipe has only the local sizes.
    with pytest.raises(CorruptionError):
        _read(data, pipe=True)


def test_a_file_the_directory_calls_empty_is_reported() -> None:
    # Data whose CRC-32 is 0, the CRC-32 of no data.
    entry = _Entry(b"a", b"test\x91t\xa6\xb5", local=(8, 8), listed=(0, 0))
    found, reports = _read(_zip(entry))
    assert found == {"a": b""}
    assert [r.code for r in reports] == [DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS]


def test_local_sizes_are_reported_once_a_member() -> None:
    data = _zip(_Entry(b"a", b"12345678", local=(0, 0)))
    with open_archive(io.BytesIO(data)) as reader:
        for _ in range(2):
            assert reader.read("a") == b"12345678"
        assert len(reader.diagnostics.retained) == 1


@pytest.mark.parametrize(
    "entry",
    [
        _Entry(b"a", b"1234", flags=_BIT3, descriptor=(4, 4)),
        _Entry(
            b"a",
            b"1234",
            local=(_ALL32, _ALL32),
            local_extra=struct.pack("<2H2Q", 1, 16, 4, 4),
        ),
        _Entry(b"a/", b"", local=(4, 4), external=0x10),
    ],
    ids=["deferred", "zip64", "directory"],
)
def test_local_sizes_with_a_reason_are_silent(entry: _Entry) -> None:
    assert _read(_zip(entry))[1] == []


# -- the data descriptor --------------------------------------------------------------


@pytest.mark.parametrize("method", [0, 8], ids=["stored", "deflated"])
@pytest.mark.parametrize("size", [0, 3, 9])
def test_a_wrong_stored_size_in_descriptor_and_directory_fails_a_pipe(
    size: int, method: int
) -> None:
    """As it fails a file read, which takes that many bytes."""
    entry = _Entry(
        b"a",
        b"12345678",
        flags=_BIT3,
        method=method,
        descriptor=(size, 8),
        listed=(size, 8),
    )
    with pytest.raises(CorruptionError):
        _read(_zip(entry))
    with pytest.raises(CorruptionError, match=f"both give {size} bytes stored"):
        _read(_zip(entry), pipe=True)


# -- the Unicode Path field -----------------------------------------------------------


def _path(stored: bytes, name: bytes, *, version: int = 1, crc: int | None = None):
    crc = zlib.crc32(stored) if crc is None else crc
    data = struct.pack("<BL", version, crc) + name
    return struct.pack("<2H", 0x7075, len(data)) + data


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize(
    ("stored", "flags", "extra", "listed"),
    [
        (b"old", 0, _path(b"old", b"new"), "new"),
        (b"\x82old", 0, _path(b"\x82old", b"new"), "new"),
        (b"old", 0, _path(b"old", b"new", version=0), "old"),
        (b"old", 0, _path(b"old", b"new", version=2), "old"),
        (b"old", _UTF8, _path(b"old", b"new"), "old"),
        (
            b"#U00e9",
            0,
            _path(b"#U00e9", "é".encode()) + _path(b"#U00e9", "ü".encode()),
            "é",
        ),
        (b"old", 0, _path(b"old", b"x", crc=1) + _path(b"old", b"new"), "old"),
    ],
    ids=[
        "ascii",
        "ascii-over-other",
        "version-0",
        "version-2",
        "flagged",
        "two",
        "second-only",
    ],
)
def test_a_unicode_path_field_readers_disagree_on_is_reported(
    stored: bytes, flags: int, extra: bytes, listed: str, pipe: bool
) -> None:
    data = _zip(_Entry(stored, b"1", flags=flags, extra=extra, local_extra=extra))
    found, reports = _read(data, pipe=pipe)
    assert found == {listed: b"1"}
    (report,) = reports
    assert report.code is DiagnosticCode.MEMBER_HEADER_AMBIGUOUS
    assert isinstance(report.context, HeaderAmbiguityContext)
    assert report.context.ambiguity == "unicode_path"
    _refused_when_strict(data, report.code, pipe=pipe)


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize(
    ("stored", "flags", "extra", "local_extra"),
    [
        # What Info-ZIP's zip and 7-Zip write for a name their code page lacks.
        *(
            (stored, 0, _path(stored, "é".encode()), _path(stored, "é".encode()))
            for stored in (b"#U00e9", b"?", b"\x82")
        ),
        ("é".encode(), _UTF8, *[_path("é".encode(), "é".encode())] * 2),
        (b"a", 0, *[_path(b"a", b"a") * 2] * 2),
        (b"renamed", 0, *[_path(b"renamed", b"old", crc=1)] * 2),
        # In one header only.
        (b"?", 0, _path(b"?", "é".encode()), b""),
        (b"?", 0, b"", _path(b"?", "é".encode())),
    ],
)
def test_a_unicode_path_field_with_a_reason_is_silent(
    stored: bytes, flags: int, extra: bytes, local_extra: bytes, pipe: bool
) -> None:
    data = _zip(_Entry(stored, b"1", flags=flags, extra=extra, local_extra=local_extra))
    assert _read(data, pipe=pipe)[1] == []


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize(
    ("stored", "central"),
    [(b"old", "é".encode()), (b"old", None), (b"\x82old", None)],
    ids=["other", "absent", "absent-non-ascii"],
)
def test_a_local_unicode_path_with_another_name_is_reported(
    stored: bytes, central: bytes | None, pipe: bool
) -> None:
    extra = b"" if central is None else _path(stored, central)
    data = _zip(_Entry(stored, b"1", extra=extra, local_extra=_path(stored, b"local")))
    found, reports = _read(data, pipe=pipe)
    assert found.values() and len(found) == 1
    # A name the fallback encoding decoded has that report too.
    code = DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS
    (report,) = (r for r in reports if r.code is code)
    assert isinstance(report.context, LocalHeaderContext)
    assert report.context.field == "name"
    _refused_when_strict(data, report.code, pipe=pipe)


# -- two directories ------------------------------------------------------------------


def _structure(report: Diagnostic) -> tuple[str, int | None]:
    assert report.code is DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT
    assert isinstance(report.context, ArchiveStructureContext)
    return report.context.structure, report.context.offset


def _two_directories() -> tuple[bytes, int, bytes]:
    """The members ``one`` and ``two`` with a directory each: the bytes before the end
    record, where the first directory starts, and the second one's bytes."""
    one, two = _Entry(b"one", b"1"), _Entry(b"two", b"2")
    body = one.local_bytes()
    first = one.directory_bytes(0)
    at = len(body)
    # Read as moved by the bytes between the two directories, as every offset is.
    gap = len(first) + len(two.local_bytes())
    second = two.directory_bytes(at + len(first) - gap)
    return body + first + two.local_bytes() + second, at, second


def test_a_directory_at_the_stored_offset_and_one_at_the_end_are_reported() -> None:
    data, first_at, second = _two_directories()
    data += _end(1, len(second), first_at)
    found, reports = _read(data)
    assert found == {"two": b"2"}
    assert [_structure(r) for r in reports] == [("directory", first_at)]
    _refused_when_strict(
        data, DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT, pipe=False
    )


_STUB = b"#!/bin/sh\n".ljust(300, b"#")


def _behind_stub(stub: bytes, stored_offset: int | None) -> bytes:
    """Two members behind ``stub``, the directory's offset set to ``stored_offset``.
    The local header offsets follow it, as every offset is read as moved alike."""
    entries = _Entry(b"a", b"1"), _Entry(b"b", b"2")
    body = b"".join(entry.local_bytes() for entry in entries)
    shift = 0 if stored_offset is None else stored_offset - len(body)
    directory = b"".join(
        entry.directory_bytes((at + shift) & _ALL32)
        for entry, at in zip(entries, (0, len(entries[0].local_bytes())), strict=True)
    )
    return stub + body + directory + _end(2, len(directory), len(body) + shift)


def _open_reports(
    data: bytes, *, format: str | None = None, pipe: bool = False
) -> list[Diagnostic]:
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive(source, format=format, pipe=pipe) as reader:
        read = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
        assert read == {"a": b"1", "b": b"2"}
        return list(reader.diagnostics.retained)


@pytest.mark.parametrize("format", [None, "zip"])
@pytest.mark.parametrize("counts_stub", [False, True])
def test_a_stub_reports_no_second_directory(
    format: str | None, counts_stub: bool
) -> None:
    # Offsets counted from the archive's start, or from the file's, as `zip -A` does.
    at = len(_STUB) + 64 if counts_stub else None
    data = _behind_stub(_STUB, at)
    assert (data[len(_STUB) + 64 :][:4]) == b"PK\x01\x02"
    assert _open_reports(data, format=format) == []
    assert _open_reports(data, format=format, pipe=True) == []


@pytest.mark.parametrize("format", [None, "zip"])
def test_a_directory_inside_a_stub_is_reported(format: str | None) -> None:
    hidden = _Entry(b"hidden", b"3").directory_bytes(0)
    stub = _STUB[:200] + hidden + _STUB[200 + len(hidden) :]
    data = _behind_stub(stub, 200)
    reports = _open_reports(data, format=format)
    assert [_structure(r) for r in reports] == [("directory", 200)]
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), format=format, config=config)
    # A pipe has passed the stub when the end record names it.
    assert _open_reports(data, format=format, pipe=True) == []


def test_a_directory_inside_a_member_is_reported_from_a_file() -> None:
    entry = _Entry(b"a", _Entry(b"hidden", b"3").directory_bytes(0))
    # The stub gives the member's own offset room to move with the directory's.
    body, at = _STUB + entry.local_bytes(), len(_STUB) + 31
    directory = entry.directory_bytes(len(_STUB) + at - len(body))
    data = body + directory + _end(1, len(directory), at)
    assert [_structure(r) for r in _read(data)[1]] == [("directory", at)]
    # A pipe has passed the member's data when the end record names it.
    assert _read(data, pipe=True) == ({"a": entry.data}, [])


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize("place", ["extra", "signature-record"])
def test_a_header_inside_the_directory_that_starts_no_entry_is_reported(
    place: str, pipe: bool
) -> None:
    hidden = _Entry(b"evil.exe", b"3").directory_bytes(0)
    extra = struct.pack("<2H", 0xCAFE, len(hidden)) + hidden
    record = struct.pack("<4sH", b"PK\x05\x05", len(hidden)) + hidden
    if place == "extra":
        record = b""
    else:
        extra = b""
    first, second = _Entry(b"b", b"2"), _Entry(b"a", b"1", extra=extra)
    body = first.local_bytes() + second.local_bytes()

    def directory_moved(over: int) -> bytes:
        return (
            first.directory_bytes(over)
            + second.directory_bytes(over + len(first.local_bytes()))
            + record
        )

    over = directory_moved(0).index(hidden[:28])
    directory = directory_moved(over)
    at = len(body) + over
    data = body + directory + _end(2, len(directory), at)
    assert data[at:].startswith(hidden)
    found, reports = _read(data, pipe=pipe)
    assert found == {"a": b"1", "b": b"2"}
    assert [_structure(r) for r in reports] == [("directory", at)]
    _refused_when_strict(data, reports[0].code, pipe=pipe)
    if not pipe:
        # The walk over the entries finds it, and opening walks none (DR-15b).
        with open_archive(io.BytesIO(data)) as reader:
            assert not reader.diagnostics.retained
            reader.members()
            reader.members()
            assert len(reader.diagnostics.retained) == 1


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize("entries_over", [1, 2])
def test_an_offset_too_large_by_whole_entries_is_silent(
    entries_over: int, pipe: bool
) -> None:
    # What cutting the stub off a `zip -A` self-extractor leaves.
    entries = [_Entry(b"file%d" % n, b"1") for n in range(4)]
    size = len(entries[0].directory_bytes(0))
    over, body, directory = size * entries_over, b"", b""
    for entry in entries:
        directory += entry.directory_bytes(len(body) + over)
        body += entry.local_bytes()
    data = body + directory + _end(4, len(directory), len(body) + over)
    found, reports = _read(data, pipe=pipe)
    assert (len(found), reports) == (4, [])


# -- ZIP64 records --------------------------------------------------------------------


def _zip64(count: int, size: int, offset: int, record_at: int) -> bytes:
    return struct.pack(
        "<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, offset
    ) + struct.pack("<4sLQL", b"PK\x06\x07", 0, record_at, 1)


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize(
    "classic",
    [(9, 47, 32), (0xFFFF, 46, 32), (1, _ALL32, 0), (9, _ALL32, _ALL32)],
)
def test_a_zip64_record_that_contradicts_the_end_record_is_reported(
    classic: tuple[int, int, int], pipe: bool
) -> None:
    entry = _Entry(b"a", b"1")
    body, directory = entry.local_bytes(), entry.directory_bytes(0)
    assert (len(body), len(directory)) == (32, 47)
    data = body + directory + _zip64(1, 47, 32, 79) + _end(*classic)
    found, reports = _read(data, pipe=pipe)
    assert found == {"a": b"1"}
    assert [_structure(r) for r in reports] == [
        ("zip64_end_record", data.rfind(b"PK\x05\x06"))
    ]
    _refused_when_strict(data, reports[0].code, pipe=pipe)


@pytest.mark.parametrize("pipe", [False, True])
@pytest.mark.parametrize(
    "classic", [(1, 47, 32), (0xFFFF, 47, 32), (0xFFFF, _ALL32, _ALL32)]
)
def test_a_zip64_record_that_agrees_or_is_deferred_to_is_silent(
    classic: tuple[int, int, int], pipe: bool
) -> None:
    entry = _Entry(b"a", b"1")
    body, directory = entry.local_bytes(), entry.directory_bytes(0)
    data = body + directory + _zip64(1, 47, 32, 79) + _end(*classic)
    assert _read(data, pipe=pipe) == ({"a": b"1"}, [])
