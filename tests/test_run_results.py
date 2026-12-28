"""``RunResults`` on its own: a run's results, and the counts that follow them."""

from __future__ import annotations

from pathlib import Path

from archivey.internal.run_results import RunResults
from archivey.types import (
    ArchiveMember,
    ExtractionResult,
    ExtractionStatus,
    MemberType,
)


def _member(name: str, member_id: int | None = None) -> ArchiveMember:
    member = ArchiveMember(type=MemberType.FILE, name=name)
    member._member_id = member_id
    return member


def _result(
    name: str,
    status: ExtractionStatus,
    *,
    member_id: int | None = None,
    path: Path | None = None,
) -> ExtractionResult:
    return ExtractionResult(_member(name, member_id), path, status, None)


def _counts(results: RunResults) -> tuple[int, int]:
    return results.extracted, results.blocked


def test_results_are_kept_in_order_and_counted() -> None:
    results = RunResults()
    assert results.append(_result("a", ExtractionStatus.EXTRACTED)) == 0
    assert results.append(_result("b", ExtractionStatus.BLOCKED)) == 1
    assert results.append(_result("c", ExtractionStatus.FAILED)) == 2
    assert results.append(_result("d", ExtractionStatus.EXTRACTED)) == 3
    assert [r.member.name for r in results.recorded] == ["a", "b", "c", "d"]
    assert _counts(results) == (2, 1)


def test_a_replaced_result_moves_the_counts() -> None:
    results = RunResults()
    index = results.append(_result("a", ExtractionStatus.EXTRACTED))
    blocked = _result("a", ExtractionStatus.BLOCKED)
    results.replace(index, blocked)
    assert results.recorded[index] is blocked
    assert _counts(results) == (0, 1)
    results.replace(index, _result("a", ExtractionStatus.FAILED))
    assert _counts(results) == (0, 0)
    results.replace(index, _result("a", ExtractionStatus.EXTRACTED))
    assert _counts(results) == (1, 0)


def test_a_result_is_found_by_its_members_id() -> None:
    results = RunResults()
    results.append(_result("no id", ExtractionStatus.EXTRACTED))
    results.append(_result("a", ExtractionStatus.EXTRACTED, member_id=7))
    assert results.index_of(7) == 1
    assert results.index_of(8) is None
    # A member recorded twice (a streaming pass's later copy) is found at the later.
    results.append(_result("a", ExtractionStatus.BLOCKED, member_id=7))
    assert results.index_of(7) == 2


def test_a_failure_keeps_what_the_first_result_decided(tmp_path: Path) -> None:
    results = RunResults()
    first = ExtractionResult(
        _member("link"),
        tmp_path / "link",
        ExtractionStatus.EXTRACTED,
        None,
        requested_path=tmp_path / "asked",
        presented_name="link",
    )
    index = results.append(first)
    error = OSError("no source")
    results.revise_to_failure(
        index, ExtractionStatus.FAILED, error, group_id="g", group_size=2
    )
    revised = results.recorded[index]
    assert revised.path is None
    assert revised.status is ExtractionStatus.FAILED
    assert revised.error is error
    assert (revised.failure_group_id, revised.failure_group_size) == ("g", 2)
    assert revised.requested_path == tmp_path / "asked"
    assert revised.presented_name == "link"
    assert _counts(results) == (0, 0)


def test_an_overwritten_result_reports_where_it_had_written(tmp_path: Path) -> None:
    results = RunResults()
    index = results.append(
        _result("a", ExtractionStatus.EXTRACTED, path=tmp_path / "a")
    )
    results.revise_to_overwritten(index)
    revised = results.recorded[index]
    assert revised.status is ExtractionStatus.OVERWRITTEN
    assert revised.path is None
    assert revised.requested_path == tmp_path / "a"
    assert _counts(results) == (0, 0)


def test_an_overwritten_partial_file_stays_failed(tmp_path: Path) -> None:
    results = RunResults()
    index = results.append(_result("a", ExtractionStatus.FAILED, path=tmp_path / "a"))
    results.revise_to_overwritten(index)
    revised = results.recorded[index]
    assert revised.status is ExtractionStatus.FAILED
    assert revised.path is None
    assert revised.requested_path == tmp_path / "a"


def test_a_superseded_result_is_not_overwritten(tmp_path: Path) -> None:
    results = RunResults()
    superseded = _result("a", ExtractionStatus.SUPERSEDED, path=tmp_path / "a")
    index = results.append(superseded)
    results.revise_to_overwritten(index)
    assert results.recorded[index] is superseded
