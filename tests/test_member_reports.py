"""``MemberReports`` on its own: each finding a reader reports about a member, with
its code, its context and the member it is attached to. The format tests cover the
cases that raise them; these hold what each report says."""

from __future__ import annotations

import base64

import pytest

from archivey.diagnostics import Diagnostic, DiagnosticCode
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.member_reports import MemberReports
from archivey.internal.timestamps import TimestampIssue
from archivey.types import EXTRA_SPECIAL_FILE_TYPE, ArchiveMember, MemberType


def _reports() -> tuple[MemberReports, list[Diagnostic]]:
    seen: list[Diagnostic] = []
    collector = DiagnosticCollector(on_diagnostic=seen.append)
    return MemberReports(collector, "a.zip"), seen


def _member(name: str = "m", type: MemberType = MemberType.FILE) -> ArchiveMember:
    return ArchiveMember(type=type, name=name)


def _only(seen: list[Diagnostic], member: ArchiveMember) -> Diagnostic:
    (diagnostic,) = seen
    # Attached to the member, as well as sent to the collector.
    assert [d.code for d in member.diagnostics] == [diagnostic.code]
    assert diagnostic.context.archive_name == "a.zip"
    assert diagnostic.context.member_name == member.name
    return diagnostic


def test_a_timestamp_that_cannot_be_kept() -> None:
    reports, seen = _reports()
    member = _member()
    issue = TimestampIssue(
        field="modified", source="dos", value_repr="0", message="no such day"
    )
    reports.timestamp_invalid(member, 3, issue)
    diagnostic = _only(seen, member)
    assert diagnostic.code is DiagnosticCode.MEMBER_TIMESTAMP_INVALID
    assert diagnostic.message == "no such day"
    context = diagnostic.context
    assert (context.member_id, context.field, context.source) == (3, "modified", "dos")


@pytest.mark.parametrize(
    ("size", "compressed_size", "says"),
    [(5, 5, "declares 5 bytes of data"), (0, 2, "stores a 2-byte body")],
)
def test_a_directory_that_stores_data(
    size: int, compressed_size: int, says: str
) -> None:
    reports, seen = _reports()
    member = _member("d", MemberType.DIRECTORY)
    member.size, member.compressed_size = size, compressed_size
    reports.directory_data_ignored(member, 1)
    diagnostic = _only(seen, member)
    assert diagnostic.code is DiagnosticCode.MEMBER_DATA_IGNORED
    assert says in diagnostic.message
    assert (diagnostic.context.size, diagnostic.context.compressed_size) == (
        size,
        compressed_size,
    )


@pytest.mark.parametrize(
    ("special", "kind"),
    [("fifo", "a fifo"), ("char_device", "a char device"), ("unknown", "an unrec")],
)
def test_a_special_file_that_stores_data(special: str, kind: str) -> None:
    reports, seen = _reports()
    member = _member()
    member.size = 4
    member.extra[EXTRA_SPECIAL_FILE_TYPE] = special
    reports.special_file_has_data(member, None)
    diagnostic = _only(seen, member)
    assert diagnostic.code is DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA
    assert f"as {kind}" in diagnostic.message
    assert "stores 4 bytes" in diagnostic.message
    assert diagnostic.context.special_file_type == special
    assert diagnostic.context.member_id is None


@pytest.mark.parametrize(
    ("codec", "how"),
    [
        ("cp437", "with the fallback encoding 'cp437'"),
        ("surrogateescape", "with surrogate escapes"),
    ],
)
def test_a_name_decoded_with_a_fallback(codec: str, how: str) -> None:
    reports, seen = _reports()
    member = _member("caf\ufffd")
    member.raw_name = b"caf\xe9"
    reports.name_fallback_encoding(member, 2, codec=codec, format_label="TAR")
    diagnostic = _only(seen, member)
    assert diagnostic.code is DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING
    assert diagnostic.message.startswith("TAR member name is not valid UTF-8")
    assert how in diagnostic.message
    context = diagnostic.context
    assert base64.b64decode(context.raw_name_base64) == b"caf\xe9"
    assert context.fallback_encoding == codec
    # The member records which codec read its name, and that this was reported.
    assert member.name_encoding == codec
    assert member._name_fallback_reported


def test_a_name_that_is_not_the_utf8_it_declares() -> None:
    reports, seen = _reports()
    member = _member("caf\u00e9")
    member.raw_name = b"caf\xe9"
    reports.name_encoding_mismatch(member, 2, codec="cp1252")
    diagnostic = _only(seen, member)
    assert diagnostic.code is DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH
    assert "decoded as an unflagged name with 'cp1252'" in diagnostic.message
    context = diagnostic.context
    assert (context.declared_encoding, context.fallback_encoding) == ("utf-8", "cp1252")
