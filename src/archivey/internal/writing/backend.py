"""What one format's writer implements. ``archivey.writing.ArchiveWriter`` drives it.

The order of calls is ``refusal``, ``dropped`` and ``begin`` for each member, then
``data`` zero or more times and ``end``; ``finish`` or ``poison`` comes last. The writer
has checked by then that a file's data comes to its declared size, and holds the last
piece back until the source has ended cleanly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from archivey.types import MemberType, TarExtra

if TYPE_CHECKING:
    from archivey.internal.writing.destination import Sink
    from archivey.types import ArchiveMember, CompressionAlgorithm

#: The name of the unfinished member that ``poison`` writes.
INCOMPLETE_NAME = "archivey-incomplete-archive"
#: Windows attributes whose loss is not reported. "Folder" and "normal" say nothing that
#: the entry doesn't. "Archive" means that no backup tool has seen the file yet: nearly
#: every file has it, so reporting it would hide the rest.
_QUIET_ATTRIBUTES = 0x10 | 0x80 | 0x20
_REPARSE_POINT = 0x400

#: From 1601, where Windows file times start, to 1970.
FILETIME_EPOCH_MICROS = 11_644_473_600 * 1_000_000

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def loses_attributes(member: ArchiveMember, *, kept: int) -> bool:
    """Whether ``member`` has a Windows attribute worth a report that is not among the
    bits ``kept``."""
    quiet = _QUIET_ATTRIBUTES
    if member.type is MemberType.SYMLINK:
        quiet |= _REPARSE_POINT  # That is how Windows marks a symlink.
    return bool((member.windows_attrs or 0) & ~(quiet | kept))


def member_comment(member: ArchiveMember) -> str | None:
    """The comment, which the TAR reader leaves in the source's own records."""
    if member.comment is not None:
        return member.comment
    return member.extra.get(TarExtra.PAX_HEADERS, {}).get("comment")


def has_tar_attributes(member: ArchiveMember) -> bool:
    """Whether ``member`` has extended attributes or ACLs, which a TAR source keeps in
    its own records."""
    return any(
        key.startswith(("SCHILY.", "LIBARCHIVE.xattr."))
        for key in member.extra.get(TarExtra.PAX_HEADERS, {})
    )


def times_before_1601(backend: WriteBackend, member: ArchiveMember) -> list[str]:
    """The times of ``member`` that are too early for a Windows file time."""
    return [
        field
        for field in ("modified", "accessed", "created")
        if (micros := backend.microseconds(getattr(member, field))) is not None
        and micros <= -FILETIME_EPOCH_MICROS
    ]


class WriteBackend:
    """The base. ``add`` calls arrive one at a time."""

    #: Whether ``begin`` takes a file whose size is not known yet.
    unknown_size = False
    #: The compression of a member that picks none, or ``None`` when the format has no
    #: compression of its own for each member.
    member_method: CompressionAlgorithm | None = None
    #: The compressions a member can pick.
    member_methods: tuple[CompressionAlgorithm, ...] = ()
    #: Whether a hard link can point at an earlier member.
    hard_links = False
    #: Whether an entry for the archive's root, a TAR's ``./``, can be stored.
    root_entry = True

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

    def poison(self) -> None:
        """Called in place of ``finish``, or after one that failed, for output that
        cannot be taken back: write what makes every reader see that the archive is cut
        short. The write before this one can have been cut short itself, by an interrupt
        or an error, with none of its bytes out or all of them."""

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
