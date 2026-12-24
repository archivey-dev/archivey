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

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig
from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    DiagnosticPolicy,
    DiagnosticSummary,
)
from archivey.exceptions import CorruptionError, DiagnosticRaisedError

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


def test_decoy_end_record_in_comment_lists_empty() -> None:
    """The checks use the record stdlib chose; a decoy signature in the comment is
    a self-consistent empty record, so the archive lists as empty with no end-record
    finding (Info-ZIP unzip likewise; 7-Zip searches further back)."""
    data = _zip(comment=b"junk" + _EOCD + b"\x00" * 30)
    names, summary = _list(bytes(data))
    assert names == []
    assert _end_record_contexts(summary) == []
    assert [d.code for d in summary.retained] == [DiagnosticCode.EMPTY_ARCHIVE]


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
