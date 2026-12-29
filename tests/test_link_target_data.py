"""The reader-free parts of reading a link target from member data: how many bytes
the read may take, and what a Windows reparse buffer makes of a member. The ZIP and
7z tests cover real archives; these hold each rule."""

from __future__ import annotations

import io

import pytest

from archivey.diagnostics import Diagnostic, DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import ArchiveyError
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.link_target_data import (
    MAX_LINK_TARGET_BYTES,
    apply_reparse_data,
    link_data_refused_by_size,
    read_bounded_link_data,
    settle_empty_reparse_point,
)
from archivey.internal.member_reports import MemberReports
from archivey.internal.windows_reparse import junction_reparse_data
from archivey.types import ArchiveMember, MemberType

_UNAVAILABLE = DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE


def _reports(
    policy: DiagnosticPolicy | None = None,
) -> tuple[MemberReports, list[Diagnostic]]:
    seen: list[Diagnostic] = []
    collector = DiagnosticCollector(policy=policy, on_diagnostic=seen.append)
    return MemberReports(collector, "a.zip"), seen


def _link(size: int | None = None) -> ArchiveMember:
    return ArchiveMember(type=MemberType.SYMLINK, name="link", size=size)


def test_a_declared_size_over_the_cap_is_refused_unopened() -> None:
    over = _link(MAX_LINK_TARGET_BYTES + 1)
    assert link_data_refused_by_size(over, is_reparse_point=False)
    assert not link_data_refused_by_size(
        _link(MAX_LINK_TARGET_BYTES), is_reparse_point=False
    )
    assert not link_data_refused_by_size(_link(None), is_reparse_point=False)
    # A reparse buffer's data may be ordinary content, readable at any length.
    assert not link_data_refused_by_size(over, is_reparse_point=True)


def test_a_plain_target_read_takes_one_byte_past_the_cap() -> None:
    stream = io.BytesIO(b"x" * (MAX_LINK_TARGET_BYTES + 50))
    data = read_bounded_link_data(stream, is_reparse_point=False)
    assert len(data) == MAX_LINK_TARGET_BYTES + 1


def test_a_reparse_read_takes_what_the_buffers_header_declares_and_one_more() -> None:
    buffer = junction_reparse_data("C:\\\\target")
    data = read_bounded_link_data(io.BytesIO(buffer + b"tail"), is_reparse_point=True)
    assert data == buffer + b"t"


def test_a_junction_buffer_sets_the_target_and_the_junction_mark() -> None:
    reports, seen = _reports()
    member = _link()
    buffer = junction_reparse_data("C:\\\\target")
    apply_reparse_data(reports, member, buffer, fallback_type=MemberType.FILE)
    assert seen == []
    assert member.link_target
    assert member.is_junction
    assert member._link_target_resolved


def test_data_that_is_no_reparse_buffer_makes_the_member_its_fallback_type() -> None:
    reports, seen = _reports()
    member = _link(5)
    apply_reparse_data(reports, member, b"hello", fallback_type=MemberType.FILE)
    assert member.type is MemberType.FILE
    assert [d.context.reason for d in seen] == ["reparse_data_unrecognized"]
    assert member._link_target_absent


def test_a_directory_shaped_entry_with_unknown_data_stays_a_link() -> None:
    reports, seen = _reports()
    member = _link(5)
    apply_reparse_data(reports, member, b"hello", fallback_type=MemberType.DIRECTORY)
    assert member.type is MemberType.SYMLINK
    assert [d.context.reason for d in seen] == ["reparse_data_unrecognized"]


def test_no_data_is_reported_as_no_target_stored() -> None:
    reports, seen = _reports()
    member = _link(0)
    settle_empty_reparse_point(
        reports, member, reparse_fallback=MemberType.FILE, member_id=3
    )
    (diagnostic,) = seen
    assert diagnostic.context.reason == "reparse_data_absent"
    assert diagnostic.context.member_id == 3
    assert member._link_target_resolved


def test_settling_leaves_alone_a_plain_link_and_a_reparse_point_with_data() -> None:
    reports, seen = _reports()
    settle_empty_reparse_point(reports, _link(0), reparse_fallback=None, member_id=0)
    settle_empty_reparse_point(
        reports, _link(12), reparse_fallback=MemberType.FILE, member_id=0
    )
    assert seen == []


def test_a_report_that_raises_leaves_the_member_as_listed_and_unresolved() -> None:
    reports, _ = _reports(DiagnosticPolicy(raise_on=frozenset({_UNAVAILABLE})))
    member = _link(5)
    with pytest.raises(ArchiveyError):
        apply_reparse_data(reports, member, b"hello", fallback_type=MemberType.FILE)
    # A later lookup answers the same and raises again.
    assert member.type is MemberType.SYMLINK
    assert not member._link_target_resolved
