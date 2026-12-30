"""What ``open()`` has decoded of each solid run, so that a second decode is reported.

Opening one member of a solid run (a 7z folder, a solid RAR archive) decodes the members
before it. An ``open()`` that decodes again bytes an earlier one decoded is reported as
``SOLID_OPEN_REDECOMPRESSES``. :class:`SolidOpens` is the reader's record of that: per
run, what finished opens decoded and skipped, which opens have been judged and are still
running, and which streams are still open on a member. A backend says where an open
starts (:class:`SolidRun`, from ``BaseArchiveReader._solid_run``); the reader's
``open()`` calls :meth:`SolidOpens.note` before the open and :meth:`SolidOpens.settle`
after it.
"""

from __future__ import annotations

import threading
from bisect import bisect_left, bisect_right
from collections.abc import Hashable, Iterable, Iterator
from typing import TYPE_CHECKING, NamedTuple

from archivey.diagnostics import DiagnosticCode
from archivey.internal import logs
from archivey.internal.diagnostic_contexts import SolidReopenContext

if TYPE_CHECKING:
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.types import ArchiveMember

logger = logs.backends


class SolidRun(NamedTuple):
    """Where an ``open()`` starts decoding: :meth:`BaseArchiveReader._solid_run`.

    ``key`` names the run (a 7z folder, a solid RAR archive). ``offset`` is the member's
    first byte in the run's decoded output, ``size`` its length. ``start`` is where this
    open's decode begins: 0, the run's start, unless the backend goes on from where an
    earlier open left its decoder, or starts at a restart point. ``reports_stop``: the
    backend calls :meth:`SolidOpens.stopped` when the open's stream
    closes, with how far it decoded.
    """

    key: Hashable
    offset: int
    size: int
    start: int = 0
    reports_stop: bool = False


class _Ranges:
    """A set of offsets, as sorted and disjoint ranges."""

    __slots__ = ("_starts", "_stops")

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._stops: list[int] = []

    def add_all(self, other: _Ranges) -> None:
        for start, stop in zip(other._starts, other._stops, strict=True):
            self.add(start, stop)

    def add(self, start: int, stop: int) -> None:
        if start >= stop:
            return
        # The ranges that touch the new one, which joins them.
        first = bisect_left(self._stops, start)
        last = bisect_right(self._starts, stop)
        if first < last:
            start = min(start, self._starts[first])
            stop = max(stop, self._stops[last - 1])
        self._starts[first:last] = [start]
        self._stops[first:last] = [stop]

    def _inside(self, start: int, stop: int) -> Iterator[tuple[int, int]]:
        """The ranges cut to ``start`` to ``stop``, in order."""
        for i in range(bisect_right(self._stops, start), len(self._starts)):
            if self._starts[i] >= stop:
                return
            yield max(start, self._starts[i]), min(stop, self._stops[i])

    def count(
        self, start: int, stop: int, others: Iterable[tuple[int, int]] = ()
    ) -> int:
        """How many offsets in ``start`` to ``stop`` are in the set or in ``others``."""
        ranges = list(self._inside(start, stop))
        ranges += [(max(start, low), min(stop, high)) for low, high in others]
        total, at = 0, start
        for low, high in sorted(ranges):
            total += max(0, high - max(low, at))
            at = max(at, high)
        return total


class SolidDecoded:
    """What opens have decoded of one solid run, and of that what they decoded only to
    skip. An open can start past bytes no open has decoded (a restart point in a 7z
    folder), so both are ranges."""

    __slots__ = ("decoded", "skipped")

    def __init__(self) -> None:
        self.decoded = _Ranges()
        self.skipped = _Ranges()

    def add(self, run: SolidRun) -> None:
        """Record an open that has decoded ``run``."""
        self.decoded.add(run.start, run.offset + run.size)
        self.skipped.add(run.start, run.offset)

    def add_all(self, other: SolidDecoded) -> None:
        self.decoded.add_all(other.decoded)
        self.skipped.add_all(other.skipped)

    def bytes_again(
        self,
        run: SolidRun,
        others: Iterable[SolidRun] = (),
        claims: Iterable[tuple[int, int]] = (),
    ) -> int:
        """How many of the bytes ``run`` would decode were decoded before, counting
        ``others`` and the ranges ``claims`` as decoded too. The member's own count only
        where they were skipped: a read of the same member again pays for them in an
        archive that is not solid too."""
        others = tuple(others)
        decoded = [(other.start, other.offset + other.size) for other in others]
        prefix = self.decoded.count(run.start, run.offset, [*decoded, *claims])
        skipped = [(other.start, other.offset) for other in others]
        return prefix + self.skipped.count(run.offset, run.offset + run.size, skipped)


class SolidOpens:
    """One reader's record of what its opens decoded of each solid run.

    Every method takes the record's own lock, so opens on several threads may call
    them at once. ``archive_name`` is the reader's, for the message.
    """

    def __init__(
        self, collector: DiagnosticCollector, archive_name: str | None
    ) -> None:
        self._collector = collector
        self._archive_name = archive_name
        # How far open() has decoded each solid run. The first open that decodes again
        # bytes an earlier one decoded records SOLID_OPEN_REDECOMPRESSES (an INFO log
        # line); later ones only escalate it, the rule for every once-per-reader code
        # (``escalate_only``).
        self._decoded: dict[Hashable, SolidDecoded] = {}
        # Per run, every open judged but not yet settled: ``note`` adds it, ``settle``
        # moves it into ``_decoded`` once the open succeeded, or drops it when it
        # failed.
        self._inflight: dict[Hashable, list[SolidRun]] = {}
        # Per run, the bytes of each stream's member while it is open, for a backend
        # that reports where a stream stopped (``SolidRun.reports_stop``): it may read
        # that far, so another open counts it as decoded until ``stopped``.
        self._claims: dict[Hashable, list[tuple[int, int]]] = {}
        self._reported = False
        self._lock = threading.Lock()

    def note(self, member: ArchiveMember, run: SolidRun) -> None:
        """Report when an ``open()`` decodes again what an earlier open decoded.

        ``run`` is ``member``'s :meth:`BaseArchiveReader._solid_run`. The open decodes
        the run from ``run.start`` through ``run.offset + run.size``. Per run the reader
        keeps what opens have decoded and what they skipped (:class:`SolidDecoded`).
        This open decodes again the part of its skipped prefix that an earlier open
        decoded, plus the part of its own member an earlier open decoded and skipped. A
        member's own bytes do not count when the same member is read again, since a
        non-solid archive pays that too; the prefix it decodes again does.

        The first open that decodes anything again records
        ``SOLID_OPEN_REDECOMPRESSES``, logged at INFO on ``archivey.backends``: the
        caller may have chosen the pattern, and ``reader.cost`` and the ``open()``
        docstring already carry the cost. Every later one is passed to the policy only
        (``escalate_only``), so ``raise_on`` stops each such open. Called before the
        member is opened, so a refused open decodes nothing.

        The judgement counts the opens still in flight on the run, and the members of
        streams still open (``_claims``), as decoded to the member's end, and
        puts this one among them in the same locked step, so two opens judged while
        neither has finished see each other, as they would see a finished one. The
        caller then settles it with :meth:`settle`: into the run's record
        once the open succeeded, dropped when it failed, or here when the policy
        refuses it.
        """
        with self._lock:
            known = self._decoded.get(run.key) or SolidDecoded()
            inflight = self._inflight.setdefault(run.key, [])
            claims = self._claims.get(run.key, ())
            again = known.bytes_again(run, inflight, claims)
            inflight.append(run)
            if again <= 0:
                return
            first = not self._reported
            self._reported = True
        archive = self._archive_name or "(unnamed source)"
        message = (
            f"Archive {archive!r} is solid: opening {member.name!r} decoded again "
            f"{again} bytes an earlier open() on this reader had decoded, because it "
            "started its member's solid block over. Reading many members this way is "
            "quadratic in the block size; stream_members() decodes each block once."
        )
        context = SolidReopenContext(
            archive_name=self._archive_name,
            member_name=member.name,
            member_id=member._member_id,
            bytes_again=again,
        )
        collector = self._collector
        try:
            if first:
                collector.emit(
                    code=DiagnosticCode.SOLID_OPEN_REDECOMPRESSES,
                    message=message,
                    context=context,
                    logger=logger,
                )
            else:
                collector.escalate_only(
                    code=DiagnosticCode.SOLID_OPEN_REDECOMPRESSES,
                    message=message,
                    context=context,
                )
        except BaseException:
            # Refused: the open does not happen, so nothing is decoded.
            self.settle(run, decoded=False)
            raise

    def settle(self, run: SolidRun, *, decoded: bool) -> None:
        """Take the open :meth:`note` judged against ``run`` off the
        in-flight ledger, into the run's record when ``decoded``, else dropped.

        An open that fails is not recorded. Most fail before decoding (a member the
        backend refuses, a wrong password: 7z raises ``EncryptionError`` from
        ``open()``), and recording them would make the next open of the run report a
        re-decode, or be refused under ``raise_on``, for bytes never decoded. One
        that fails after decoding part of its run (a 7z folder that cannot seek and
        hits damage) is not recorded either, so a later re-decode of that part goes
        unreported. That miss is accepted: it loses an advisory, where recording it
        could refuse an open.

        A second call for one open does nothing: an interrupt (Ctrl-C) can land after
        the first and before ``open()`` notes that it ran.
        """
        with self._lock:
            entries = self._inflight.get(run.key, [])
            # By identity: another open of the same member has an equal run.
            at = next((i for i, entry in enumerate(entries) if entry is run), None)
            if at is None:
                return
            del entries[at]
            if not entries:
                del self._inflight[run.key]
            if decoded:
                if run.reports_stop:
                    # The member's own bytes are not decoded yet, and may never be.
                    claim = (run.offset, run.offset + run.size)
                    self._claims.setdefault(run.key, []).append(claim)
                    run = run._replace(size=0)
                self._decoded.setdefault(run.key, SolidDecoded()).add(run)

    def decodes_again(self, run: SolidRun) -> bool:
        """Whether an open that decodes ``run`` would decode again what an earlier one
        did, as :meth:`note` judges it. Reports nothing."""
        with self._lock:
            known = self._decoded.get(run.key) or SolidDecoded()
            others = self._inflight.get(run.key, ())
            return known.bytes_again(run, others, self._claims.get(run.key, ())) > 0

    def add_decoded(self, key: Hashable, decoded: SolidDecoded) -> None:
        """Record what opens decoded of the run ``key`` that :meth:`note` never saw."""
        with self._lock:
            self._decoded.setdefault(key, SolidDecoded()).add_all(decoded)

    def starts(self, key: Hashable, offset: int) -> set[int]:
        """Where the opens in flight of the member at ``offset`` in the run ``key`` were
        judged to start decoding (``SolidRun.start``)."""
        with self._lock:
            runs = self._inflight.get(key, ())
            return {run.start for run in runs if run.offset == offset}

    def stopped(self, key: Hashable, offset: int, end: int, position: int) -> None:
        """A stream of the member at ``offset`` to ``end`` in the run ``key`` closed,
        with the member decoded through ``position``.

        Does nothing for a stream whose open was not settled as decoded: it failed, or
        nothing judged it.
        """
        with self._lock:
            claims = self._claims.get(key)
            if claims is None or (offset, end) not in claims:
                return
            claims.remove((offset, end))
            if not claims:
                del self._claims[key]
            self._decoded[key].decoded.add(offset, position)
