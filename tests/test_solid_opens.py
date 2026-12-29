"""``SolidOpens`` on its own: what counts as decoding a solid run again, when it is
reported, and what an open that fails or is refused leaves behind. The 7z and RAR
tests cover real archives; these hold the record's rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from archivey import open_archive
from archivey.diagnostics import Diagnostic, DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import ArchiveyError
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.solid_opens import SolidOpens, SolidRun
from archivey.types import ArchiveMember, MemberType

_CODE = DiagnosticCode.SOLID_OPEN_REDECOMPRESSES


def _opens(
    policy: DiagnosticPolicy | None = None,
) -> tuple[SolidOpens, list[Diagnostic]]:
    seen: list[Diagnostic] = []
    collector = DiagnosticCollector(policy=policy, on_diagnostic=seen.append)
    return SolidOpens(collector, "a.7z"), seen


def _member(name: str = "m") -> ArchiveMember:
    return ArchiveMember(type=MemberType.FILE, name=name)


def _open(opens: SolidOpens, run: SolidRun, name: str = "m") -> None:
    """One whole successful open of ``run``."""
    opens.note(_member(name), run)
    opens.settle(run, decoded=True)


def test_the_first_open_of_a_run_reports_nothing() -> None:
    opens, seen = _opens()
    _open(opens, SolidRun("k", offset=100, size=50))
    assert seen == []


def test_a_later_member_decodes_the_earlier_ones_prefix_again() -> None:
    opens, seen = _opens()
    _open(opens, SolidRun("k", offset=0, size=100), "first")
    _open(opens, SolidRun("k", offset=100, size=50), "second")
    (diagnostic,) = seen
    assert diagnostic.code is _CODE
    assert diagnostic.context.archive_name == "a.7z"
    assert diagnostic.context.member_name == "second"
    # The first member's 100 bytes: the second open starts the run over.
    assert diagnostic.context.bytes_again == 100


def test_reading_the_same_first_member_twice_is_not_a_re_decode() -> None:
    # A member with nothing before it: the second read pays what a read of a member
    # of its own would.
    opens, seen = _opens()
    run = SolidRun("k", offset=0, size=100)
    _open(opens, run)
    _open(opens, run)
    assert seen == []


def test_an_open_that_goes_on_from_a_kept_decoder_decodes_nothing_again() -> None:
    opens, seen = _opens()
    _open(opens, SolidRun("k", offset=0, size=100))
    _open(opens, SolidRun("k", offset=100, size=50, start=100))
    assert seen == []


def test_runs_are_kept_apart_by_key() -> None:
    opens, seen = _opens()
    _open(opens, SolidRun("a", offset=0, size=100))
    _open(opens, SolidRun("b", offset=100, size=50))
    assert seen == []


def test_only_the_first_re_decode_is_recorded() -> None:
    opens, seen = _opens()
    _open(opens, SolidRun("k", offset=0, size=100))
    _open(opens, SolidRun("k", offset=100, size=50))
    _open(opens, SolidRun("k", offset=150, size=50))
    assert [d.code for d in seen] == [_CODE]


def test_a_failed_open_is_not_counted_as_decoded() -> None:
    opens, seen = _opens()
    failed = SolidRun("k", offset=0, size=100)
    opens.note(_member(), failed)
    opens.settle(failed, decoded=False)
    _open(opens, SolidRun("k", offset=100, size=50))
    assert seen == []
    assert opens._inflight == {}


def test_two_opens_judged_before_either_finishes_see_each_other() -> None:
    opens, seen = _opens()
    first = SolidRun("k", offset=0, size=100)
    second = SolidRun("k", offset=100, size=50)
    opens.note(_member("first"), first)
    opens.note(_member("second"), second)
    assert [d.context.bytes_again for d in seen] == [100]
    assert opens.starts("k", 100) == {0}
    opens.settle(first, decoded=True)
    opens.settle(second, decoded=True)
    assert opens.starts("k", 100) == set()


def test_a_refused_open_raises_and_leaves_nothing_in_flight() -> None:
    policy = DiagnosticPolicy(raise_on=frozenset({_CODE}))
    opens, _ = _opens(policy)
    _open(opens, SolidRun("k", offset=0, size=100))
    refused = SolidRun("k", offset=100, size=50)
    with pytest.raises(ArchiveyError):
        opens.note(_member(), refused)
    assert opens._inflight == {}
    # Refused, so not decoded: the same open is judged the same way again.
    with pytest.raises(ArchiveyError):
        opens.note(_member(), refused)


def test_a_stream_that_reports_its_stop_counts_only_what_it_decoded() -> None:
    opens, seen = _opens()
    first = SolidRun("k", offset=0, size=100, reports_stop=True)
    _open(opens, first)
    # While the stream is open, its member counts as decoded to its end.
    probe = SolidRun("k", offset=100, size=10)
    opens.note(_member("probe"), probe)
    opens.settle(probe, decoded=False)
    assert [d.context.bytes_again for d in seen] == [100]
    # It closed after 40 bytes: a later open decodes only those again.
    opens.stopped("k", 0, 100, 40)
    assert opens._claims == {}
    # The code is recorded once per reader, so the count is read from the record.
    later = SolidRun("k", offset=100, size=10)
    assert opens._decoded["k"].bytes_again(later) == 40


def test_a_stop_for_a_stream_nothing_judged_is_ignored() -> None:
    opens, _ = _opens()
    opens.stopped("k", 0, 100, 40)
    assert opens._decoded == {}


def test_an_interrupt_after_an_open_was_settled_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``open()`` settles again on its way out: a Ctrl-C between the two came out as a
    ``KeyError``."""
    settle = SolidOpens.settle

    def interrupted(self: SolidOpens, run: SolidRun, *, decoded: bool) -> None:
        settle(self, run, decoded=decoded)
        if decoded:
            raise KeyboardInterrupt

    path = Path(__file__).parent / "fixtures" / "sevenzip" / "solid_three_members.7z"
    with open_archive(path) as reader:
        with monkeypatch.context() as patched:
            patched.setattr(SolidOpens, "settle", interrupted)
            with pytest.raises(KeyboardInterrupt):
                reader.open("b.txt")
        assert len(reader.read("b.txt")) == 50


def test_settling_one_open_twice_leaves_another_open_of_the_member() -> None:
    opens, _ = _opens()
    # Two opens at once of one member have equal runs, each its own object.
    first, other = (SolidRun("k", offset=100, size=50) for _ in range(2))
    opens.note(_member(), first)
    opens.note(_member(), other)
    opens.settle(first, decoded=False)
    opens.settle(first, decoded=False)
    assert opens.starts("k", 100) == {0}
    opens.settle(other, decoded=True)
    assert opens.starts("k", 100) == set()
