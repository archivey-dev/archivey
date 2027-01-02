"""The decoded ranges of a compressed stream whose every byte passed a block or frame
check, so a reader can raise the members they cover to ``CHECKSUM`` as soon as the
check passes, rather than when a decode from the start reaches the stream's end.

A codec whose decoder hands out only checked bytes (bzip2 one block at a time, bzip3)
says so with ``checks_every_byte``; ``DecompressorStream`` then adds each call's output
to its :class:`CheckedSpans`. A decoder that hands out bytes before their check runs
reports the ranges whose check has passed since instead (``DecodeOut.checked``: xz
blocks, gzip members, zstd and LZ4 frames that carry a check), and the stream adds
those. The reader of a compressed TAR, CPIO or ar archive keeps its listed members in a
:class:`CheckedRangeLevels`, which watches the spans (:meth:`CheckedSpans.watch`), asks
for those added since it last asked (:meth:`CheckedSpans.take_new`), and raises each
listed member whose data lies inside the spans.

What a block check proves: every byte of the member came out of a block whose stored CRC
matched it. It does not prove the blocks are in the order the writer put them, or that
none is missing. In one bzip2 or xz stream, the check over the whole stream (bzip2's
combined CRC, xz's index) proves that, at its end. Nothing proves it for the sequence of
gzip members, of zstd or LZ4 frames, of bzip3 blocks, or of joined bzip2 or xz streams:
with a whole one missing, every check passes when what is left is a valid archive. The
``CHECKSUM`` level says "every byte passed a checksum stored with the data", which a
block CRC is. So a bzip2 or xz stream with one whole block cut out between two intact
markers can raise a member that straddles the gap, with the next block's bytes in place
of its own, before the whole-stream check fails. Such damage removes exactly a block,
which random damage rarely does, and it keeps the whole-stream check from passing:
``verify_all()`` then returns every member the block checks raised as a failure
(:meth:`CheckedRangeLevels.unconfirmed_ids`).
"""

from __future__ import annotations

import bisect
import io
import threading
from collections.abc import Callable
from operator import attrgetter
from typing import TYPE_CHECKING

from archivey.internal.streams.verification import (
    MAX_WRAPPER_DEPTH,
    raise_member_level,
)
from archivey.types import Verification

if TYPE_CHECKING:
    from archivey.types import ArchiveMember

# The most disjoint spans kept: a stream read in many separate places (random access
# over a huge archive) drops the one nearest its start. Dropping a span only loses a
# proof.
MAX_SPANS = 4096


class CheckedSpans:
    """Disjoint, sorted ``[start, end)`` ranges of decoded offsets, merged as they
    grow, and the ranges added since :meth:`take_new` last ran."""

    def __init__(self) -> None:
        self._starts: list[int] = []
        self._ends: list[int] = []
        self._new: list[tuple[int, int]] = []
        # Whether a reader takes the new ranges (:meth:`watch`): until then none are
        # logged, so a stream nobody watches keeps only the merged spans.
        self._watched = False
        self._lock = threading.Lock()

    def watch(self) -> None:
        """Log the ranges added from now on, for :meth:`take_new`. A reader that
        watches tests what it starts tracking later against :meth:`covers`."""
        with self._lock:
            self._watched = True

    def add(self, start: int, end: int) -> None:
        """Record that every byte of ``[start, end)`` passed its check."""
        if end <= start:
            return
        with self._lock:
            new = self._new
            if self._watched and new and new[-1][1] == start:
                new[-1] = (new[-1][0], end)
            elif self._watched:
                new.append((start, end))
                if len(new) > MAX_SPANS:
                    # A reader that stopped asking: the oldest range loses its raise.
                    del new[0]
            self._merge(start, end)

    def _merge(self, start: int, end: int) -> None:
        """Put ``[start, end)`` in the two sorted lists. Its own function: a ``try``
        straight under ``with`` has a line that the ``with`` does not cover."""
        starts, ends = self._starts, self._ends
        # The spans that touch or overlap [start, end) merge with it.
        lo = bisect.bisect_left(ends, start)
        hi = bisect.bisect_right(starts, end)
        if lo < hi:
            start = min(start, starts[lo])
            end = max(end, ends[hi - 1])
        # An interrupt (Ctrl-C) between the two assignments is undone, so the
        # lists stay one index. Undoing an add that had finished only forgets a
        # checked span.
        old_starts, old_ends = starts[lo:hi], ends[lo:hi]
        one, count = hi - lo == 1, len(starts)
        try:
            starts[lo:hi] = [start]
            ends[lo:hi] = [end]
        except BaseException:
            if one or len(starts) != count:
                starts[lo : lo + 1] = old_starts
            if one or len(ends) != count:
                ends[lo : lo + 1] = old_ends
            raise
        if len(starts) > MAX_SPANS:
            try:
                del starts[0]
                del ends[0]
            except BaseException:
                if len(ends) > len(starts):
                    del ends[0]
                raise

    def covers(self, start: int, end: int) -> bool:
        """Whether every byte of ``[start, end)`` lies in one checked span."""
        if not self._starts:
            # Until the first check passes, which for most streams is at their end.
            return False
        with self._lock:
            i = bisect.bisect_right(self._starts, start) - 1
            return i >= 0 and self._ends[i] >= end

    def take_new(self) -> list[tuple[int, int]]:
        """The ranges added since the last call, merged where they touch."""
        if not self._new:
            # The usual answer, once per listed member: no lock for it. A range that
            # another thread adds meanwhile is there for the next call.
            return []
        with self._lock:
            new, self._new = self._new, []
        return new


class _TrackedRange:
    """The ``[start, end)`` a listed member's data takes in the decoded stream."""

    __slots__ = ("end", "member", "raised", "spanning", "start")

    def __init__(
        self, member: ArchiveMember, start: int, end: int, spanning: bool
    ) -> None:
        self.member = member
        self.start = start
        self.end = end
        self.spanning = spanning
        self.raised = False


_range_end = attrgetter("end")


class CheckedRangeLevels:
    """The listed members whose data are a compressed stream's own bytes, each raised
    to ``CHECKSUM`` once ``spans`` covers its data, without waiting for the walk to
    reach the stream's end.

    Made before the first member is listed: the spans log what they add from here on.
    """

    def __init__(self, spans: CheckedSpans) -> None:
        spans.watch()
        self._spans = spans
        # In listing order, which is offset order. One list, so an interrupt (Ctrl-C)
        # never leaves a member beside another one's range.
        self._tracked: list[_TrackedRange] = []
        self._lock = threading.Lock()

    def track(
        self, member: ArchiveMember, start: int, end: int, *, spanning: bool
    ) -> None:
        """Keep ``member``, whose data is ``[start, end)``. ``spanning`` says that a
        check over the whole stream covers it too (:meth:`unconfirmed_ids`).

        A walk started over lists the same members again, and adds nothing here.
        """
        entry = _TrackedRange(member, start, end, spanning)
        with self._lock:
            if self._tracked:
                last = self._tracked[-1]
                if last.member is member or start < last.start or end < last.end:
                    # Listed before, or not in offset order, which the lookup in
                    # ``refresh`` needs: left to the check at the walk's end.
                    return
            # A check that passed before the member was listed (the walk decodes
            # ahead of the headers it parses) was taken already: test it here.
            entry.raised = self._spans.covers(start, end)
            self._tracked.append(entry)
        if entry.raised:
            raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def refresh(self) -> None:
        """Raise every tracked member whose data the checks now cover.

        Only the members a newly checked range touches are looked at, so listing *n*
        files costs about *n* tests, not its square. A member's range is tested against
        all the checked spans, so a member that two decodes covered in two pieces rises
        too. An empty file where the new range starts or ends is one of those it
        touches.
        """
        tracked = self._tracked
        if not tracked:
            return
        # Raised under the lock: a second thread that finds no new range here then
        # finds the members of the ranges the first one took at their new level.
        with self._lock:
            for start, end in self._spans.take_new():
                i = bisect.bisect_left(tracked, start, key=_range_end)
                while i < len(tracked) and tracked[i].start <= end:
                    entry = tracked[i]
                    if not entry.raised and self._spans.covers(entry.start, entry.end):
                        entry.raised = True
                        raise_member_level(
                            entry.member, Verification.CHECKSUM, Verification.CHECKSUM
                        )
                    i += 1

    def unconfirmed_ids(self) -> set[int]:
        """The ids of the members raised here that the check over the whole stream
        has still to confirm.

        A block check proves the block's bytes, not that the blocks are all there and
        in order: a whole block cut out between two intact markers leaves a file that
        straddles the gap at ``CHECKSUM`` with the next block's bytes. The whole-stream
        check (bzip2's combined CRC, xz's index) shows that. Damage that keeps it from
        running (``_note_spanning_unreachable``) makes these files failures of
        ``verify_all()``; their level stays. Once it passes, nothing is noted.
        """
        with self._lock:
            return {id(e.member) for e in self._tracked if e.raised and e.spanning}


def find_checked_spans(stream: object) -> CheckedSpans | None:
    """The :class:`CheckedSpans` of the decoder stream under ``stream``, following
    ``_inner`` and a ``BufferedReader``'s raw stream; ``None`` when there is none.

    Only for a stack whose layers keep the decoded offsets (the codec stream of a
    compressed TAR or CPIO): a layer that moved them would make the spans name other
    bytes.
    """
    for _ in range(MAX_WRAPPER_DEPTH):
        if stream is None:
            return None
        spans = getattr(stream, "checked_spans", None)
        if isinstance(spans, CheckedSpans):
            return spans
        if isinstance(stream, io.BufferedReader):
            stream = stream.raw
        else:
            stream = getattr(stream, "_inner", None)
    return None


# The refresh a reader gives its member streams, to run before they read the member's
# level (``StreamLevel.refresh``).
LevelRefresh = Callable[[], None]
