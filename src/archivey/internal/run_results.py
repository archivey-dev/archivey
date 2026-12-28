"""The results one extraction run records, and the counts progress reports of them.

A run records one :class:`~archivey.types.ExtractionResult` per member it handles, in
the order it handles them, and other state names a result by its index in that list.
A result is not final when it is recorded: a later member can replace the file an
earlier one wrote, a link recheck can refuse a link that had landed, and the second
pass fills or fails a held hard link. Each of those revises the earlier result in
place. :class:`RunResults` is the list and its rules:

- Progress reports how many results are ``EXTRACTED`` and how many ``BLOCKED``. They
  are counts of results, not of writes attempted, so every revision that changes a
  status moves them (``replace``).
- A hard link reads what the run did with its source by the source's member id
  (``index_of``).
- A revision keeps the facts the first result decided and changes only the outcome
  (``revise_to_failure``, ``revise_to_overwritten``).
"""

from __future__ import annotations

from archivey.exceptions import ArchiveyError
from archivey.internal.dataclass_copy import copy_with
from archivey.types import ExtractionResult, ExtractionStatus


class RunResults:
    """One run's results, in the order recorded, with the tallies of them."""

    def __init__(self) -> None:
        # The live list, not a copy or a read-only view: the coordinator reads it by
        # index on every member. Change it only through the methods here: an append
        # or an assignment made straight on the list leaves the tallies and the
        # member-id index behind. A caller of ``extract_all`` receives this list only
        # as the finished run's return value, when nothing reads the tallies again.
        self.recorded: list[ExtractionResult] = []
        # Running counts of EXTRACTED and BLOCKED results.
        self.extracted = 0
        self.blocked = 0
        # Member id -> the index of the result recorded for it.
        self._index_of: dict[int, int] = {}

    def append(self, new: ExtractionResult) -> int:
        """Record ``new`` as the next result, tallied, and return its index."""
        self._tally(None, new.status)
        recorded = self.recorded
        recorded.append(new)
        index = len(recorded) - 1
        member_id = new.member._member_id
        if member_id is not None:
            self._index_of[member_id] = index
        return index

    def replace(self, index: int, new: ExtractionResult) -> None:
        """Replace recorded result ``index`` with ``new``. The progress tallies count
        the results, so they follow the change; a report already sent is not resent."""
        recorded = self.recorded
        if recorded[index].status is not new.status:
            self._tally(recorded[index].status, new.status)
        recorded[index] = new

    def index_of(self, member_id: int) -> int | None:
        """The index of the result recorded for the member ``member_id``, or ``None``
        when the run recorded none (a selector or filter left the member out)."""
        return self._index_of.get(member_id)

    def _tally(
        self, old: ExtractionStatus | None, new: ExtractionStatus | None
    ) -> None:
        """Move the EXTRACTED and BLOCKED counts from status ``old`` to ``new`` (either
        can be ``None``: no result)."""
        for status, step in ((old, -1), (new, 1)):
            if status is ExtractionStatus.EXTRACTED:
                self.extracted += step
            elif status is ExtractionStatus.BLOCKED:
                self.blocked += step

    def revise_to_failure(
        self,
        index: int,
        status: ExtractionStatus,
        error: ArchiveyError | OSError,
        *,
        group_id: str | None = None,
        group_size: int | None = None,
    ) -> None:
        """Revise result ``index``, a held link's, to the failure the second pass met.

        Derived from the first-pass result, so every fact the first pass decided
        stays: the path the member asked for (``requested_path``), the entry it
        collided with (``collided_with``) and its name rewrite. Only the outcome
        changes: no path, ``status`` and ``error``, and the failure group when the
        link failed with its source."""
        self.replace(
            index,
            copy_with(
                self.recorded[index],
                path=None,
                status=status,
                error=error,
                failure_group_id=group_id,
                failure_group_size=group_size,
            ),
        )

    def revise_to_overwritten(self, index: int) -> None:
        """Revise result ``index`` to OVERWRITTEN, keeping where it had written."""
        clobbered = self.recorded[index]
        if clobbered.status is ExtractionStatus.SUPERSEDED:
            # A superseded copy still on disk (a file the filesystem would not remove,
            # or a directory other members were written into): it keeps its status.
            return
        requested = (
            clobbered.requested_path
            if clobbered.requested_path is not None
            else clobbered.path
        )
        if clobbered.status is ExtractionStatus.FAILED:
            # A partial file ``OnProblem.KEEP_PARTIAL`` kept: it is gone, and the member
            # still failed.
            self.replace(
                index, copy_with(clobbered, path=None, requested_path=requested)
            )
            return
        # The clobbered member was tallied as EXTRACTED when it completed, and is
        # no longer: ``replace`` moves the tally, or the final report would claim
        # more extracted members than ``recorded`` contains.
        self.replace(
            index,
            copy_with(
                clobbered,
                path=None,
                status=ExtractionStatus.OVERWRITTEN,
                requested_path=requested,
            ),
        )
