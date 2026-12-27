"""The diagnostic codes merged in 0.6.0.

Seven codes became three (DR-13: a caller would not branch on them differently, and the
context's field already tells them apart).
"""

from __future__ import annotations

import warnings

import pytest

from archivey.diagnostics import (
    ARCHIVE_INTEGRITY_CODES,
    DiagnosticCode,
    DiagnosticPolicy,
    DiagnosticSummary,
    _validate_code_context,
)
from archivey.exceptions import ArchiveyUsageError
from archivey.internal.diagnostic_contexts import (
    DirectoryDataContext,
    LinkDataContext,
    LocalHeaderContext,
    ScanRaceContext,
)

_MERGED = {
    "SCAN_DIRECTORY_VANISHED": "SCAN_ENTRY_VANISHED",
    "MEMBER_LOCAL_NAME_DIFFERS": "MEMBER_LOCAL_HEADER_DIFFERS",
    "MEMBER_LOCAL_METHOD_DIFFERS": "MEMBER_LOCAL_HEADER_DIFFERS",
    "MEMBER_LOCAL_OFFSET_SHIFTED": "MEMBER_LOCAL_HEADER_DIFFERS",
    "MEMBER_DIRECTORY_DATA_IGNORED": "MEMBER_DATA_IGNORED",
    "MEMBER_LINK_DATA_IGNORED": "MEMBER_DATA_IGNORED",
}


def test_the_enum_has_52_codes() -> None:
    assert len(DiagnosticCode) == 52
    names = {code.name for code in DiagnosticCode}
    assert names.isdisjoint(_MERGED)
    assert {"SCAN_ENTRY_VANISHED", "MEMBER_LOCAL_HEADER_DIFFERS"} <= names
    assert "MEMBER_DATA_IGNORED" in names


def test_the_new_values() -> None:
    assert DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS.value == (
        "member_local_header_differs"
    )
    assert DiagnosticCode.MEMBER_DATA_IGNORED.value == "member_data_ignored"


def test_the_merged_codes_keep_their_integrity_side() -> None:
    assert DiagnosticCode.SCAN_ENTRY_VANISHED in ARCHIVE_INTEGRITY_CODES
    assert DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS in ARCHIVE_INTEGRITY_CODES
    assert DiagnosticCode.MEMBER_DATA_IGNORED in ARCHIVE_INTEGRITY_CODES
    assert DiagnosticCode.MEMBER_LOCAL_CRC_USED not in ARCHIVE_INTEGRITY_CODES


@pytest.mark.parametrize(
    ("code", "context"),
    [
        (DiagnosticCode.SCAN_ENTRY_VANISHED, ScanRaceContext(entry_kind="directory")),
        (DiagnosticCode.SCAN_ENTRY_VANISHED, ScanRaceContext(entry_kind="entry")),
        (DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS, LocalHeaderContext(field="name")),
        (
            DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
            LocalHeaderContext(field="method"),
        ),
        (
            DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
            LocalHeaderContext(field="offset"),
        ),
        (DiagnosticCode.MEMBER_DATA_IGNORED, DirectoryDataContext()),
        (DiagnosticCode.MEMBER_DATA_IGNORED, LinkDataContext()),
    ],
    ids=lambda value: getattr(value, "name", getattr(value, "kind", "")),
)
def test_a_merged_code_takes_each_context_it_replaced(code, context) -> None:
    _validate_code_context(code, context)


def test_the_local_crc_code_stays_apart() -> None:
    with pytest.raises(ValueError, match="MEMBER_LOCAL_HEADER_DIFFERS requires field"):
        _validate_code_context(
            DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
            LocalHeaderContext(field="crc32"),
        )
    with pytest.raises(ValueError, match="MEMBER_LOCAL_CRC_USED requires field"):
        _validate_code_context(
            DiagnosticCode.MEMBER_LOCAL_CRC_USED, LocalHeaderContext(field="name")
        )


def test_a_current_code_never_warns() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for code in DiagnosticCode:
            assert getattr(DiagnosticCode, code.name) is code
            assert DiagnosticCode(code.value) is code
        DiagnosticPolicy(raise_on={"scan_entry_vanished"})


def test_an_unknown_name_still_fails() -> None:
    with pytest.raises(AttributeError):
        DiagnosticCode.NO_SUCH_CODE  # type: ignore[attr-defined]  # noqa: B018
    with pytest.raises(KeyError):
        DiagnosticCode["NO_SUCH_CODE"]
    with pytest.raises(ValueError):
        DiagnosticCode("no_such_code")


@pytest.mark.parametrize("old", sorted(_MERGED))
def test_an_old_spelling_is_gone(old: str) -> None:
    assert not hasattr(DiagnosticCode, old)
    with pytest.raises(ValueError):
        DiagnosticCode(old.lower())
    with pytest.raises(ArchiveyUsageError):
        DiagnosticPolicy(raise_on={old.lower()})


def test_the_scan_race_code_checks_its_entry_kind() -> None:
    with pytest.raises(ValueError, match="SCAN_ENTRY_VANISHED requires entry_kind"):
        _validate_code_context(
            DiagnosticCode.SCAN_ENTRY_VANISHED,
            ScanRaceContext(entry_kind="unknown"),  # type: ignore[arg-type]
        )


def test_a_summary_whose_counts_miss_its_total_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="add up to 0, not total_count=1"):
        DiagnosticSummary(total_count=1)


def test_a_replayed_emit_keeps_a_shared_key_for_each_case() -> None:
    # A listing's replay log keeps one key per emit until its walk ends, so equal
    # cases share one object rather than allocating one each.
    from archivey.diagnostics import _diagnostic_case
    from archivey.internal.diagnostic_contexts import (
        DirectoryDataContext,
        LocalHeaderContext,
        NameNormalizationContext,
    )

    one = NameNormalizationContext(presented_name="a", normalized_name="b")
    assert _diagnostic_case(DiagnosticCode.MEMBER_NAME_NORMALIZED, one) is (
        DiagnosticCode.MEMBER_NAME_NORMALIZED
    )
    for code, context in (
        (DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS, LocalHeaderContext(field="name")),
        (DiagnosticCode.MEMBER_DATA_IGNORED, DirectoryDataContext()),
    ):
        first = _diagnostic_case(code, context)
        assert _diagnostic_case(code, context) is first
    assert _diagnostic_case(
        DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS, LocalHeaderContext(field="name")
    ) != _diagnostic_case(
        DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS, LocalHeaderContext(field="offset")
    )
