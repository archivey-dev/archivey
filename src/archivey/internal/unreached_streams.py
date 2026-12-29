"""The compressed streams a damaged listing did not read to their end.

A listing walk that ends on damage may stop inside a compressed stream the members sit
in (a ``.tar.gz``'s gzip stream), before that stream's checksum. A member found by name
afterwards is returned, with a report for each such stream a read of it goes through.
:class:`UnreachedStreams` is the reader's record of that: the streams, which of them a
report has gone through for, and, per member, which of them a lookup of that member
reads through. The reader makes one when a walk ends on damage
(``BaseArchiveReader._end_walk``) and asks it on each lookup by name
(``BaseArchiveReader._judge_found_by_name``), which also makes the reports.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from archivey.types import ArchiveMember, StreamFormat

# Whether a member's data is read through the stream given with this codec stream:
# ``BaseArchiveReader._stream_holds_member``.
Holds = Callable[["BinaryIO | None", "ArchiveMember"], bool]
# The member a link's target names, or ``None``:
# ``BaseArchiveReader._find_link_target``.
FindTarget = Callable[["ArchiveMember"], "ArchiveMember | None"]


class UnreachedStreams:
    """The streams a walk that ended on damage had not read to their end.

    The record keeps no reference to the reader: each call takes the reader's hooks
    and its walk lock as arguments, so a reader and its record do not hold each other.
    """

    def __init__(
        self,
        streams: tuple[tuple[StreamFormat, BinaryIO | None], ...],
        *,
        reported: set[int] | None = None,
    ) -> None:
        # Each stream with its codec stream, or ``None`` where the reader holds none
        # to ask. The other fields name a stream by its position here.
        self.streams = streams
        # The positions whose report has gone through. The reader adds one after its
        # report, under the walk lock, and gives the set to the record that replaces
        # this one. Internal state: only the reader changes it.
        self.reported: set[int] = set() if reported is None else reported
        # By member id, the positions of the streams a lookup of that member reads
        # through, its chain of links included (``_chain``).
        self._kept: dict[int, frozenset[int]] = {}
        # The same for a chain that stops at a link with no target: the streams so
        # far, and that link. Read only while the link still has no target.
        self._waiting: dict[int, tuple[frozenset[int], ArchiveMember]] = {}

    def all_reported(self) -> bool:
        """Whether a report has gone through for every stream, so that no lookup has
        anything left to say. True when there is no stream."""
        return not self.streams or len(self.reported) == len(self.streams)

    def holding(self, member: ArchiveMember, holds: Holds) -> frozenset[int]:
        """The positions of the streams ``member`` sits in."""
        return frozenset(
            at
            for at, (_stream, codec) in enumerate(self.streams)
            if holds(codec, member)
        )

    def a_name_reads_through(
        self,
        found: ArchiveMember,
        *,
        holds: Holds,
        find_target: FindTarget,
        lock: AbstractContextManager[object],
    ) -> frozenset[int]:
        """The positions of the streams that ``found``, a link its chain passes
        through, or the member the chain ends at sits in.

        A link's target text chooses which bytes a read by name returns, so a link in a
        stream whose check was not reached counts as much as the member read at the
        end: ``link_target_member`` alone names only that end. A cycle or a dead end
        stops the walk where it is; the read that follows raises for those.

        The answer for a chain is kept by member id, for every member on it: a walk
        depends only on the node it is at, and the names it looks up are fixed once
        the listing has ended, as in ``BaseArchiveReader._resolve_link``. So a lookup
        follows each link of the archive once, however many lookups there are and
        however long the chain: a report that a policy refuses is made again on every
        lookup, and a chain outside every unreached stream is never reported, so
        neither can end the question by itself.

        A chain that stops at a link with no target is kept as well, with that link:
        most such links never get one (an empty or refused target), and a lookup then
        costs one check of the link. One whose target arrives later, read from member
        data, is followed from there on the next lookup, so no answer worked out
        without the target outlives it.

        ``lock`` is the reader's walk lock: a ``CONCURRENT`` reader's threads share
        what is kept."""
        streams = self._chain(found, holds=holds, find_target=find_target, lock=lock)
        end = found.link_target_member
        if end is not None:
            streams |= self.holding(end, holds)
        return streams

    def _chain(
        self,
        found: ArchiveMember,
        *,
        holds: Holds,
        find_target: FindTarget,
        lock: AbstractContextManager[object],
    ) -> frozenset[int]:
        """:meth:`a_name_reads_through` without the chain's recorded end: the streams
        of ``found`` and of each member its links lead to in turn."""
        kept = self._kept
        waiting = self._waiting
        if found._member_id is not None:
            known = kept.get(found._member_id)
            if known is not None:
                return known
        with lock:
            path: list[ArchiveMember] = []
            # Beside ``path``: the streams of the members a step from that member
            # passed over, when it went straight to the link a kept answer waited on.
            passed: list[frozenset[int]] = []
            on_path: dict[int, int] = {}
            streams: frozenset[int] = frozenset()
            cycle_from: int | None = None
            # The link the chain stops at for want of a target. One stored as member
            # data may still get it on a later read, so the answer is kept with the
            # link (``_waiting``) and holds while that has no target.
            waits_on: ArchiveMember | None = None
            current = found
            while True:
                member_id = current._member_id
                held = None
                if member_id is not None:
                    known = kept.get(member_id)
                    if known is not None:
                        streams = known
                        break
                    held = waiting.get(member_id)
                    if held is not None and not held[1].link_target:
                        streams, waits_on = held
                        break
                on_path[id(current)] = len(path)
                path.append(current)
                passed.append(frozenset())
                if held is not None and held[1] is not current:
                    # The link this answer waited on has its target now: what was
                    # kept still covers the way to it, and the walk goes on from it.
                    passed[-1] = held[0]
                    target = held[1]
                else:
                    if not current.is_link:
                        break
                    if not current.link_target:
                        waits_on = current
                        break
                    target = find_target(current)
                    if target is None:
                        break
                cycle_from = on_path.get(id(target))
                if cycle_from is not None:
                    break
                current = target
            if cycle_from is not None:
                # From any member of a cycle the walk passes every other one.
                for at in range(cycle_from, len(path)):
                    streams |= self.holding(path[at], holds) | passed[at]
            for at in range(len(path) - 1, -1, -1):
                member = path[at]
                if cycle_from is None or at < cycle_from:
                    own = self.holding(member, holds) | passed[at]
                    if not own <= streams:
                        streams |= own
                if member._member_id is None:
                    continue
                if waits_on is None:
                    kept[member._member_id] = streams
                    waiting.pop(member._member_id, None)
                else:
                    waiting[member._member_id] = (streams, waits_on)
            return streams
