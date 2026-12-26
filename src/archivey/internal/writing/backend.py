"""What one format's writer implements. ``archivey.writing.ArchiveWriter`` drives it.

The order of calls is ``refusal``, ``dropped`` and ``begin`` for each member, then
``data`` zero or more times and ``end``; ``finish`` or ``poison`` comes last. The writer
has checked by then that a file's data comes to its declared size, and holds the last
piece back until the source has ended cleanly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from archivey.internal.writing.destination import Sink
    from archivey.types import ArchiveMember, CompressionAlgorithm

#: The name of the unfinished member that ``poison`` writes.
INCOMPLETE_NAME = "archivey-incomplete-archive"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


class WriteBackend:
    """The base. ``add`` calls arrive one at a time."""

    #: Whether ``begin`` takes a file whose size is not known yet.
    unknown_size = False
    #: Whether each member picks its own compression.
    member_compression = False
    #: Whether a hard link can point at an earlier member.
    hard_links = False

    def __init__(self, out: Sink, *, naive_as_utc: bool = False) -> None:
        self._out = out
        self._naive_as_utc = naive_as_utc

    def refusal(self, member: ArchiveMember) -> str | None:
        """Why the format cannot hold ``member`` at all, or ``None``."""
        raise NotImplementedError

    def dropped(self, member: ArchiveMember) -> tuple[str, ...]:
        """The fields of ``member`` the format cannot hold."""
        raise NotImplementedError

    def begin(
        self,
        member: ArchiveMember,
        size: int | None,
        *,
        compression: CompressionAlgorithm | None,
        level: object,
    ) -> None:
        """Write what comes before the data. ``size`` is 0 for anything but a file.

        Everything that can be refused is refused before the first byte is written."""
        raise NotImplementedError

    def data(self, chunk: bytes) -> None:
        raise NotImplementedError

    def end(self) -> None:
        raise NotImplementedError

    def finish(self) -> None:
        """Write what ends the archive."""
        raise NotImplementedError

    @property
    def member_unseen(self) -> bool:
        """Whether nothing of a member that was begun is in the output yet, so that the
        output does not show that it was cut off there."""
        return False

    def poison(self) -> None:
        """Called in place of ``finish``, between members or while ``member_unseen``, for
        output that cannot be taken back: write what makes every reader see that the
        archive is cut short."""

    def microseconds(self, moment: datetime | None) -> int | None:
        """``moment`` as microseconds since 1970. Exact: no float is involved.

        A time without a zone, such as one read from a ZIP, is this machine's local
        time, as extraction reads it, or UTC in reproducible output."""
        if moment is None:
            return None
        if moment.tzinfo is None:
            if self._naive_as_utc:
                moment = moment.replace(tzinfo=UTC)
            else:
                try:
                    moment = moment.astimezone()
                except (OSError, OverflowError, ValueError):
                    # The platform knows no local offset for so early or late a year.
                    moment = moment.replace(tzinfo=UTC)
        return (moment - _EPOCH) // _MICROSECOND
