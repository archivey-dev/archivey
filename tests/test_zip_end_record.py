"""ZIP end record and central directory that disagree (``dev-docs/formats/zip.md``, Guarantees).

stdlib zipfile reads entries until it has consumed the directory size the end record
gives and ignores the rest. Info-ZIP unzip and 7-Zip list and test every member, then
report the damage; archivey lists the members and reports ``ARCHIVE_EOF_MARKER_MISSING``
after them, so ``STRICT`` refuses the archive.
"""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveFormat, open_archive
from archivey.config import ArchiveyConfig
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy, DiagnosticSummary
from archivey.exceptions import ArchiveyError, CorruptionError, DiagnosticRaisedError
from archivey.internal.backends.zip.parser import (
    EOCD_SEARCH_WINDOW,
    locate_classic_record,
)
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    ArchiveStructureContext,
)
from tests.streams_util import NonSeekableBytesIO

_STRICT = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
_EOCD = b"PK\x05\x06"


def _zip(comment: bytes = b"") -> bytearray:
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as zf:
        zf.writestr("a.txt", b"AAAA")
        zf.writestr("b.txt", b"BBBB")
        zf.writestr("c.txt", b"CCCC")
        zf.comment = comment
    return bytearray(bio.getvalue())


def _with_eocd_count(count: int) -> bytes:
    data = _zip()
    eocd = data.rfind(_EOCD)
    struct.pack_into("<HH", data, eocd + 8, count, count)
    return bytes(data)


def _with_zip64_count(count: int) -> bytes:
    """The archive with a ZIP64 end record and locator declaring ``count`` entries,
    and the classic record's fields set to their ZIP64 sentinels."""
    data = _zip()
    eocd = data.rfind(_EOCD)
    cd_size, cd_offset = struct.unpack_from("<II", data, eocd + 12)
    body = bytes(data[:eocd])
    record = struct.pack(
        "<4sQHHIIQQQQ",
        b"PK\x06\x06",
        44,
        45,
        45,
        0,
        0,
        count,
        count,
        cd_size,
        cd_offset,
    )
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, len(body), 1)
    classic = struct.pack(
        "<4sHHHHIIH", _EOCD, 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0
    )
    return body + record + locator + classic


def _last_cd_entry_field(offset: int, value: int) -> bytes:
    """The archive with one length field of its last central directory entry set."""
    data = _zip(comment=b"hi there")
    entry = data.rfind(b"PK\x01\x02")
    struct.pack_into("<H", data, entry + offset, value)
    return bytes(data)


def _list(data: bytes) -> tuple[list[str], DiagnosticSummary]:
    with open_archive(io.BytesIO(data)) as reader:
        names = [member.name for member in reader.members()]
        for member in reader.members():
            reader.read(member)
        return names, reader.diagnostics


def _end_record_contexts(summary: DiagnosticSummary) -> list[ArchiveEofContext]:
    contexts = []
    for diagnostic in summary.retained:
        if diagnostic.code is DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING:
            assert isinstance(diagnostic.context, ArchiveEofContext)
            contexts.append(diagnostic.context)
    return contexts


@pytest.mark.parametrize("declared", [2, 4])
def test_entry_count_mismatch_is_reported(declared: int) -> None:
    data = _with_eocd_count(declared)
    names, summary = _list(data)
    assert names == ["a.txt", "b.txt", "c.txt"]
    (context,) = _end_record_contexts(summary)
    assert context.format == "zip"
    assert context.expected_marker == "end_of_central_directory"
    assert context.observed_kind == "nonzero"
    assert context.observed_bytes == data.rfind(_EOCD)
    (diagnostic,) = summary.retained
    assert f"declares {declared} entries" in diagnostic.message
    assert "holds 3" in diagnostic.message


def _classic_only_zip(entries: int, declared: int) -> bytes:
    """``entries`` empty stored members behind a classic end record alone (no ZIP64
    record), its entry count fields set to ``declared``."""
    local = bytearray()
    central = bytearray()
    for i in range(entries):
        name = b"%05d" % i
        central += struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            20,
            10,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            len(name),
            0,
            0,
            0,
            0,
            0,
            len(local),
        )
        central += name
        local += struct.pack(
            "<4sHHHHHIIIHH", b"PK\x03\x04", 10, 0, 0, 0, 0, 0, 0, 0, len(name), 0
        )
        local += name
    eocd = struct.pack(
        "<4sHHHHIIH", _EOCD, 0, 0, declared, declared, len(central), len(local), 0
    )
    return bytes(local + central + eocd)


@pytest.mark.parametrize(
    ("declared", "reported"),
    [(65537 & 0xFFFF, False), (5, True)],
    ids=["wrapped", "wrong"],
)
def test_classic_count_compared_modulo_65536(declared: int, reported: bool) -> None:
    """Old 7-Zip wrote a count above 65535 as its low 16 bits without ZIP64; current
    7-Zip lists such an archive with an overflow note, not a Headers Error."""
    data = _classic_only_zip(65537, declared)
    with open_archive(io.BytesIO(data)) as reader:
        assert len(reader.members()) == 65537
        contexts = _end_record_contexts(reader.diagnostics)
    assert len(contexts) == (1 if reported else 0)


def test_zip64_entry_count_mismatch_is_reported() -> None:
    names, summary = _list(_with_zip64_count(5))
    assert names == ["a.txt", "b.txt", "c.txt"]
    (context,) = _end_record_contexts(summary)
    assert context.expected_marker == "end_of_central_directory"
    assert "ZIP64" in summary.retained[0].message


def test_consistent_zip64_end_record_is_clean() -> None:
    names, summary = _list(_with_zip64_count(3))
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert summary.total_count == 0


def test_archive_comment_past_end_of_file_is_reported() -> None:
    data = _zip(comment=b"hi there")
    eocd = data.rfind(_EOCD)
    struct.pack_into("<H", data, eocd + 20, 5000)
    names, summary = _list(bytes(data))
    assert names == ["a.txt", "b.txt", "c.txt"]
    (context,) = _end_record_contexts(summary)
    assert context.expected_marker == "end_of_central_directory"
    assert context.observed_kind == "short"
    assert context.expected_bytes == 22 + 5000
    assert context.observed_bytes == 22 + len(b"hi there")


@pytest.mark.parametrize(
    ("offset", "field"),
    [(28, "name"), (30, "extra field"), (32, "comment")],
    ids=["name", "extra", "comment"],
)
def test_central_directory_field_past_the_directory_is_damage(
    offset: int, field: str
) -> None:
    """Cutting the field at the directory's end, as stdlib does, would list a wrong
    name or field: the last entry is listed from its local header, then the damage
    is raised."""
    with open_archive(io.BytesIO(_last_cd_entry_field(offset, 3000))) as reader:
        report = reader.members_report()
    assert [member.name for member in report.members] == ["a.txt", "b.txt", "c.txt"]
    assert isinstance(report.error, CorruptionError)
    assert f"'s {field} runs" in str(report.error)


def _names_and_reports(
    data: bytes, *, pipe: bool = False
) -> tuple[list[str], list[tuple[str, int]]]:
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with open_archive(source, pipe=pipe, format=ArchiveFormat.ZIP) as reader:
        names = [member.name for member, _ in reader.stream_members()]
        assert [m.name for m in reader.members_report().members] == names
        reports = []
        for record in reader.diagnostics.retained:
            context = record.context
            assert isinstance(context, ArchiveStructureContext)
            reports.append((context.structure, context.offset))
    return names, reports


def _other_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("inner.txt", b"inner")
    return buffer.getvalue()


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    "comment",
    [
        _EOCD + bytes(18),
        b"junk" + _EOCD + bytes(30),
        _other_zip(),
        b"see: " + _other_zip() + b".",
    ],
    ids=["empty-record", "empty-record-inside", "archive", "archive-inside"],
)
def test_an_end_record_in_the_comment_does_not_hide_the_members(
    comment: bytes, pipe: bool
) -> None:
    """The bytes a record's comment covers are the comment, an end record included
    (7-Zip reads it so; Info-ZIP unzip and stdlib take the last record). The second
    reading is reported, and ``STRICT`` refuses it."""
    data = bytes(_zip(comment=comment))
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert reports == [("end_record", data.rindex(_EOCD))]
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), config=_STRICT)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    "comment", [_EOCD + bytes(18), _other_zip()], ids=["empty-record", "archive"]
)
@pytest.mark.parametrize("past", [1, 8, 60000])
def test_an_end_record_in_a_comment_longer_than_the_file(
    comment: bytes, past: int, pipe: bool
) -> None:
    """A comment that runs past the end of the file is still the comment."""
    data = _zip(comment=comment)
    struct.pack_into("<H", data, data.index(_EOCD) + 20, len(comment) + past)
    source = NonSeekableBytesIO(bytes(data)) if pipe else io.BytesIO(data)
    with open_archive(source, pipe=pipe, format=ArchiveFormat.ZIP) as reader:
        names = [member.name for member, _ in reader.stream_members()]
        counts = reader.diagnostics.counts
        (offset,) = [
            record.context.offset
            for record in reader.diagnostics.retained
            if isinstance(record.context, ArchiveStructureContext)
        ]
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert offset == data.rindex(_EOCD)
    assert counts[DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING] == 1
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), config=_STRICT, format=ArchiveFormat.ZIP)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_signature_in_the_comment_that_is_no_record_is_silent(pipe: bool) -> None:
    text = b"a PK\x05\x06 in a text that is longer than an end record is"
    assert _names_and_reports(bytes(_zip(comment=text)), pipe=pipe) == (
        ["a.txt", "b.txt", "c.txt"],
        [],
    )


def test_an_end_record_in_the_comment_before_trailing_data() -> None:
    """The comment need not reach the end of the file to cover the last signature."""
    text = b"a PK\x05\x06 in a text that is longer than an end record is"
    names, summary = _list(bytes(_zip(comment=text)) + b"JUNK")
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert [d.code for d in summary.retained] == [DiagnosticCode.ARCHIVE_TRAILING_DATA]


def _zip_with_records_in_a_member(records: list[bytes], comment: bytes) -> bytes:
    """A ZIP whose stored ``inner.bin`` holds ``records``, each declaring the rest of
    the file, the archive's own end included, as its comment."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("a.txt", b"one")
        zf.writestr("inner.bin", b"".join(records))
        zf.comment = comment
    data = bytearray(buffer.getvalue())
    at = data.index(b"".join(records))
    for record in records:
        assert record[-22:].startswith(_EOCD)
        at += len(record)
        struct.pack_into("<H", data, at - 2, len(data) - at)
    return bytes(data)


_NO_DIRECTORY = struct.pack("<4s4H2LH", _EOCD, 0, 0, 1, 1, 5, 0, 0)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    "records",
    [
        [_EOCD + bytes(18)],
        [_other_zip()],
        [_EOCD + bytes(18)] * 40,
        [_NO_DIRECTORY] * 16,
        [_NO_DIRECTORY] * 200,
    ],
    ids=["empty", "archive", "many-empty", "no-directory", "many-no-directory"],
)
def test_end_records_in_a_members_data_never_decide_the_listing(
    records: list[bytes], pipe: bool
) -> None:
    """The archive that spans them keeps its record. One that names a directory is
    reported from a file, unless the archive's own record is an ordinary one that ends
    the file, which is taken with no search. A pipe is past the members by then. A
    record in the comment is still the comment's."""
    data = _zip_with_records_in_a_member(records, b"")
    assert _names_and_reports(data, pipe=pipe) == (["a.txt", "inner.bin"], [])
    data = _zip_with_records_in_a_member(records, b"note")
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "inner.bin"]
    inside = data.rindex(_EOCD, 0, data.rindex(_EOCD))
    silent = pipe or _NO_DIRECTORY in records
    assert reports == ([] if silent else [("end_record", inside)])
    decoy = _EOCD + bytes(18)
    data = _zip_with_records_in_a_member(records, decoy)
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "inner.bin"]
    assert reports == [("end_record", data.rindex(_EOCD))]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("count", [1, 20, 500])
@pytest.mark.parametrize(
    "record", [_EOCD + bytes(18), _NO_DIRECTORY], ids=["empty", "no"]
)
def test_a_comment_full_of_end_records_does_not_hide_the_members(
    record: bytes, count: int, pipe: bool
) -> None:
    """Past the bound on checks the end record is found from the members instead."""
    size = 22 * (count + 1)
    comment = b"".join(
        record[:-2] + struct.pack("<H", size - 22 * (n + 1)) for n in range(count)
    )
    data = bytes(_zip(comment=comment + _EOCD + bytes(18)))
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert reports == [("end_record", data.rindex(_EOCD))]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("tail", [b"", b"see PK\x05\x06 here"], ids=["", "text"])
def test_a_record_before_many_others_in_a_comment_is_reported(
    tail: bytes, pipe: bool
) -> None:
    """Records that name no directory use up the checks, and do not hide it."""
    record = struct.pack("<4s4H2L", _EOCD, 0, 0, 1, 1, 1, 0)
    comment = _EOCD + bytes(18)
    for left in range(39, -1, -1):
        comment += record + struct.pack("<H", 22 * left + len(tail))
    data = bytes(_zip(comment=comment + tail))
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert [structure for structure, _ in reports] == ["end_record"]
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), config=_STRICT)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("record_offset", [0, 200, 1 << 40])
def test_a_zip64_locator_in_the_comment_does_not_hide_the_members(
    record_offset: int, pipe: bool
) -> None:
    """No ZIP64 record is where it points, so it spans nothing."""
    locator = b"PK\x06\x07" + struct.pack("<LQL", 0, record_offset, 1)
    data = bytes(_zip(comment=locator + _EOCD + bytes(16) + b"\x01\x00Q"))
    names, reports = _names_and_reports(data, pipe=pipe)
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert reports == [("end_record", data.rindex(_EOCD))]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    "comment", [b"note", _EOCD + bytes(18)], ids=["text", "record"]
)
@pytest.mark.parametrize("fields", [(4, 6), (8, 10)], ids=["disks", "counts"])
def test_an_end_record_with_zip64_placeholders_keeps_its_members(
    fields: tuple[int, int], comment: bytes, pipe: bool
) -> None:
    """A classic record whose disk or count fields hold 0xFFFF with no ZIP64 record is
    read as it is, so a record in a member or in the comment does not replace it."""
    data = bytearray(_zip_with_records_in_a_member([_EOCD + bytes(18)], comment))
    end = len(data) - len(comment) - 22
    for field in fields:
        struct.pack_into("<H", data, end + field, 0xFFFF)
    source = NonSeekableBytesIO(bytes(data)) if pipe else io.BytesIO(data)
    with open_archive(source, pipe=pipe, format=ArchiveFormat.ZIP) as reader:
        assert [m.name for m, _ in reader.stream_members()] == ["a.txt", "inner.bin"]
        codes = set(reader.diagnostics.counts)
    second = not pipe or comment != b"note"
    assert (DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT in codes) == second
    assert (DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING in codes) == (fields == (8, 10))
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), config=_STRICT, format=ArchiveFormat.ZIP)


# Named ids: the ZIP holds the time it was built, so two xdist workers would collect
# different ids.
@pytest.mark.parametrize(
    "record", [b"", _EOCD + bytes(18), _other_zip()], ids=["none", "empty", "zip"]
)
@pytest.mark.parametrize(
    "comment", [_EOCD + bytes(18), _other_zip()], ids=["empty", "zip"]
)
@pytest.mark.parametrize(
    ("field", "value"), [(16, 0), (16, 0xFFFFFFF0), (12, 7), (12, 2**31)]
)
def test_a_record_in_the_comment_does_not_replace_a_damaged_one(
    field: int, value: int, comment: bytes, record: bytes
) -> None:
    if record:
        data = bytearray(_zip_with_records_in_a_member([record], comment))
        expected = ["a.txt", "inner.bin"]
    else:
        data = _zip(comment=comment)
        expected = ["a.txt", "b.txt", "c.txt"]
    struct.pack_into("<L", data, len(data) - len(comment) - 22 + field, value)
    with open_archive(io.BytesIO(data), format=ArchiveFormat.ZIP) as reader:
        report = reader.members_report()
        codes = set(reader.diagnostics.counts)
    assert [m.name for m in report.members] == expected
    assert (report.error is None) == (field == 16)
    if field == 16:
        assert DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT in codes


@pytest.mark.parametrize("past", [0, 8], ids=["whole-comment", "comment-past-the-end"])
@pytest.mark.parametrize(
    "record", [_EOCD + bytes(18), _other_zip()], ids=["empty-record", "archive"]
)
@pytest.mark.parametrize(
    ("field", "value"), [(16, 0xFFFFFFF0), (12, 7)], ids=["offset", "size"]
)
def test_a_record_in_a_member_does_not_replace_a_damaged_one(
    field: int, value: int, record: bytes, past: int
) -> None:
    """The archive's own record, with a wrong directory offset or size, is still the
    one that is read: the damage is what it is without the record in the member."""
    data = bytearray(_zip_with_records_in_a_member([record], b"note"))
    end = len(data) - 4 - 22
    struct.pack_into("<L", data, end + field, value)
    struct.pack_into("<H", data, end + 20, 4 + past)
    with open_archive(io.BytesIO(data), format=ArchiveFormat.ZIP) as reader:
        report = reader.members_report()
        codes = set(reader.diagnostics.counts)
    assert [m.name for m in report.members] == ["a.txt", "inner.bin"]
    # A wrong offset is read past: the directory is where its size says.
    assert (report.error is None) == (field == 16)
    if field == 16:
        assert DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT in codes
        with pytest.raises(DiagnosticRaisedError):
            open_archive(io.BytesIO(data), config=_STRICT, format=ArchiveFormat.ZIP)


class _ForwardWriter(io.RawIOBase):
    """``zipfile`` writes sizes in data descriptors to a file that cannot seek."""

    def __init__(self) -> None:
        self.data = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        self.data += data
        return len(data)


@pytest.mark.parametrize("streamed", [False, True], ids=["sizes", "descriptors"])
def test_a_signature_in_the_comment_of_an_archive_behind_a_stub(streamed: bool) -> None:
    """The archive does not start the file, so the search leaves it to the members."""
    text = b"a PK\x05\x06 in a text that is longer than an end record is"
    data = b"#!/bin/sh\n" * 99
    if streamed:
        out = _ForwardWriter()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in ("a.txt", "b.txt", "c.txt"):
                zf.writestr(name, b"text" * 50)
            zf.comment = text
        data += out.data
    else:
        data += _zip(comment=text)
    names, summary = _list(data)
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert not summary.retained


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_damaged_record_that_ends_the_comment_is_reported(pipe: bool) -> None:
    data = bytes(_zip(comment=b"text " + _NO_DIRECTORY))
    assert _names_and_reports(data, pipe=pipe) == (
        ["a.txt", "b.txt", "c.txt"],
        [("end_record", data.rindex(_EOCD))],
    )


@pytest.mark.parametrize(
    ("comment", "looks"),
    [
        (b"release notes", 0),
        (b"PK\x05\x06 in a text longer than an end record is", 2),
        (b"PK\x05\x06 in a text longer than an end record is" * 2, 2),
        (b"PK\x05\x06 in a text longer than an end record is" * 5, 2),
    ],
    ids=["none", "one", "two", "five"],
)
def test_a_comment_costs_two_looks_at_the_directory_at_most(
    comment: bytes, looks: int
) -> None:
    """The directory is larger than the search window, so a look at its start is one
    more request on a remote file. How often a text holds the signature does not count."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for i in range(2000):
            zf.writestr(f"member-{i:04}", b"")
        zf.comment = comment
    data = buffer.getvalue()
    reads = []

    def read_at(offset: int, n: int) -> bytes:
        reads.append(offset)
        return data[offset : offset + n]

    found = locate_classic_record(read_at, len(data))
    assert found is not None
    end = len(data) - len(comment) - 22
    assert (found.offset, found.other_offset) == (end, None)
    assert reads[:2] == [len(data) - 22, len(data) - EOCD_SEARCH_WINDOW]
    assert len(reads) == 2 + looks


def _shifted_zip(by: int) -> bytes:
    """A ZIP whose offsets count from ``by`` bytes before it, with a comment."""
    buffer = io.BytesIO(bytes(by))
    buffer.seek(0, io.SEEK_END)
    with zipfile.ZipFile(buffer, "a") as zf:
        zf.writestr("x.txt", b"x")
        zf.comment = b"Q"
    return buffer.getvalue()[by:]


def test_a_record_that_claims_the_whole_file_is_reported() -> None:
    """An archive in the comment, with offsets that count from the start of the file,
    is the one read; the record its span reaches back over is reported."""
    outer = len(_zip())
    data = bytes(_zip(comment=_shifted_zip(outer)))
    names, reports = _names_and_reports(data)
    assert names == ["x.txt"]
    assert reports == [("end_record", data.index(_EOCD))]
    with pytest.raises(DiagnosticRaisedError):
        open_archive(io.BytesIO(data), config=_STRICT)


def test_a_damaged_zip64_archive_is_not_replaced_by_its_comment() -> None:
    """Its locator points nowhere, and it still outranks a record in its comment."""
    data = bytearray(_with_zip64_count(3))
    locator = data.index(b"PK\x06\x07")
    data[data.index(b"PK\x06\x06")] ^= 1
    comment = _EOCD + bytes(18)
    struct.pack_into("<H", data, len(data) - 2, len(comment))
    with open_archive(io.BytesIO(data + comment), format=ArchiveFormat.ZIP) as reader:
        report = reader.members_report()
    assert locator < data.rindex(_EOCD)
    assert [m.name for m in report.members] == ["a.txt", "b.txt", "c.txt"]


def test_a_zip_stored_in_a_zip_reports_nothing() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("a.zip", _other_zip())
        zf.comment = b"note"
    assert _names_and_reports(buffer.getvalue()) == (["a.zip"], [])


@pytest.mark.parametrize("behind", ["", "stub"])
@pytest.mark.parametrize("counted", [False, True], ids=["not-counted", "counted"])
def test_a_digital_signature_record_is_passed_over(counted: bool, behind: str) -> None:
    """APPNOTE 4.3.13. 7-Zip and Info-ZIP unzip list such a file too, with the
    directory's size counting the record or not."""
    data = _zip(comment=b"note")
    eocd = data.rindex(_EOCD)
    signature = b"PK\x05\x05" + struct.pack("<H", 300) + b"PK\x05\x05" + bytes(296)
    if counted:
        (cd_size,) = struct.unpack_from("<L", data, eocd + 12)
        struct.pack_into("<L", data, eocd + 12, cd_size + len(signature))
    data[eocd:eocd] = signature
    names, reports = _names_and_reports(behind.encode() * 100 + bytes(data))
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert reports == []


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_counted_signature_record_before_zip64_records_is_passed_over(
    pipe: bool,
) -> None:
    data = _with_zip64_count(3)
    record_at = data.index(b"PK\x06\x06")
    signature = b"PK\x05\x05" + struct.pack("<H", 3) + b"sig"
    body = bytearray(data[:record_at] + signature + data[record_at:])
    zip64 = record_at + len(signature)
    (cd_size,) = struct.unpack_from("<Q", body, zip64 + 40)
    struct.pack_into("<Q", body, zip64 + 40, cd_size + len(signature))
    struct.pack_into("<Q", body, zip64 + 56 + 8, zip64)
    names, reports = _names_and_reports(bytes(body), pipe=pipe)
    assert (names, reports) == (["a.txt", "b.txt", "c.txt"], [])


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("stub", [0, 100], ids=["", "stub"])
@pytest.mark.parametrize(
    ("counted", "zip64"),
    [(False, False), (True, False), (True, True)],
    ids=["not-counted", "counted", "counted-zip64"],
)
def test_a_signature_record_in_an_archive_with_no_members_is_passed_over(
    counted: bool, zip64: bool, stub: int, pipe: bool
) -> None:
    """The record is then all that the directory's size counts."""
    signature = b"PK\x05\x05" + struct.pack("<H", 3) + b"sig"
    cd_size = len(signature) if counted else 0
    data = bytes(stub) + signature
    if zip64:
        at = len(data)
        data += b"PK\x06\x06" + struct.pack(
            "<QHHLLQQQQ", 44, 45, 45, 0, 0, 0, 0, cd_size, stub
        )
        data += b"PK\x06\x07" + struct.pack("<LQL", 0, at, 1)
        data += _EOCD + struct.pack("<4H2LH", 0, 0, *[0xFFFF] * 2, *[0xFFFFFFFF] * 2, 0)
    else:
        data += _EOCD + struct.pack("<4H2LH", 0, 0, 0, 0, cd_size, stub, 0)
    with open_archive(
        io.BytesIO(data), format=ArchiveFormat.ZIP, streaming=pipe, pipe=pipe
    ) as reader:
        assert [m.name for m in reader] == []
        codes = {d.code for d in reader.diagnostics.retained}
    assert codes == {DiagnosticCode.EMPTY_ARCHIVE}


def test_a_signature_record_with_a_wrong_length_is_damage() -> None:
    data = _zip()
    eocd = data.rindex(_EOCD)
    data[eocd:eocd] = b"PK\x05\x05" + struct.pack("<H", 9) + b"sig"
    with (
        open_archive(io.BytesIO(data)) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.members()


def test_clean_archive_with_comment_reports_nothing() -> None:
    names, summary = _list(bytes(_zip(comment=b"a comment")))
    assert names == ["a.txt", "b.txt", "c.txt"]
    assert summary.total_count == 0


def test_end_record_mismatch_refused_under_strict() -> None:
    with (
        open_archive(io.BytesIO(_with_eocd_count(2)), config=_STRICT) as reader,
        pytest.raises(DiagnosticRaisedError),
    ):
        reader.members()


_STUB = b"#!/usr/bin/env python3\n"


def _zip64_counting_its_stub(
    monkeypatch: pytest.MonkeyPatch, *, saturated: bool
) -> bytearray:
    """What stdlib writes for a zipapp of more than 65535 members, with three: ZIP64
    end records, and offsets that count the ``#!`` stub. ``saturated``: the classic
    record's counts are the ZIP64 sentinel, as they are at that size."""
    monkeypatch.setattr(zipfile, "ZIP_FILECOUNT_LIMIT", 2)
    target = io.BytesIO()
    target.write(_STUB)
    with zipfile.ZipFile(target, "w") as archive:
        for index in range(3):
            info = zipfile.ZipInfo(f"f{index}.txt")
            info.create_system = 3
            info.external_attr = 0o100755 << 16
            archive.writestr(info, b"data %d" % index)
    data = bytearray(target.getvalue())
    if saturated:
        end = data.rfind(_EOCD)
        data[end + 8 : end + 12] = b"\xff" * 4
    return data


@pytest.mark.parametrize("saturated", [False, True], ids=["counted", "saturated"])
def test_a_zip64_whose_offsets_count_its_stub_reads_clean(
    monkeypatch: pytest.MonkeyPatch, saturated: bool
) -> None:
    """Detection cuts the stub off, so the locator's record offset is past the record
    by the stub's length. The archive is sound: ``STRICT`` lists and reads it."""
    data = bytes(_zip64_counting_its_stub(monkeypatch, saturated=saturated))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
    with open_archive(io.BytesIO(data), config=_STRICT) as reader:
        report = reader.members_report()
        assert report.error is None
        assert [(member.name, member.mode) for member in report.members] == [
            (f"f{index}.txt", 0o755) for index in range(3)
        ]
        for index, member in enumerate(report.members):
            assert reader.read(member) == b"data %d" % index
        assert reader.diagnostics.counts == {}


def test_a_zip64_locator_past_a_record_that_does_not_end_there_is_corrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record right before the locator stands in only when its directory ends at
    the offset the locator stores: a locator that is merely damaged is refused."""
    data = _zip64_counting_its_stub(monkeypatch, saturated=True)
    locator = data.rfind(b"PK\x06\x07")
    (record_at,) = struct.unpack_from("<Q", data, locator + 8)
    struct.pack_into("<Q", data, locator + 8, record_at + 1)
    with open_archive(io.BytesIO(bytes(data))) as reader:
        error = reader.members_report().error
    assert isinstance(error, CorruptionError)
    assert "Corrupt ZIP64 end of central directory locator" in str(error)


def _zip64_counting_cut_bytes(cut: int) -> bytes:
    """A one-member ZIP64 archive whose offsets all count ``cut`` bytes that are not
    in the file: the directory is found by its place before the end records."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.txt", b"hello")
    data = buffer.getvalue()
    end = data.rfind(b"PK\x05\x06")
    cd = data.find(b"PK\x01\x02")
    members = data[:cd]
    central = bytearray(data[cd:end])
    struct.pack_into("<L", central, 42, 0xFFFFFFFF)
    extra = struct.pack("<HHQ", 1, 8, cut)
    name_len, extra_len, _ = struct.unpack_from("<3H", central, 28)
    central = central[: 46 + name_len] + extra + central[46 + name_len + extra_len :]
    struct.pack_into("<H", central, 30, len(extra))
    cd_size = len(central)
    cd_offset = cut + len(members)
    zip64 = struct.pack(
        "<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 1, 1, cd_size, cd_offset
    )
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, cd_offset + cd_size, 1)
    eocd = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, cd_size, 0xFFFFFFFF, 0)
    return members + bytes(central) + zip64 + locator + eocd


@pytest.mark.parametrize("on_disk", [False, True], ids=["bytesio", "path"])
@pytest.mark.parametrize(
    "cut", [(1 << 63) - 10**6, 1 << 63, (1 << 64) - 10**6], ids=["below", "at", "over"]
)
def test_a_stored_directory_offset_no_file_can_hold_is_not_looked_at(
    tmp_path: Path, on_disk: bool, cut: int
) -> None:
    """The look for a second directory at the stored offset seeks nowhere past the end
    of the file: a seek to 2**63 raises ``OverflowError`` on ``BytesIO`` and
    ``OSError`` on a file, which is no archive error."""
    data = _zip64_counting_cut_bytes(cut)
    source: Path | io.BytesIO = io.BytesIO(data)
    if on_disk:
        source = tmp_path / "huge-offset.zip"
        source.write_bytes(data)
    try:
        with open_archive(source) as archive:
            names = [member.name for member in archive.members()]
    except ArchiveyError:
        return
    assert names == ["a.txt"]
