"""Members that come from somewhere else: a folder on disk, or an archive being read.

Both arrive in one forward pass. What needs care is the hard link: its first name holds
the data, and that name can be left out by a filter, renamed, or unwritable as a link in
the new format.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    DiagnosticRaisedError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.writing.names import checked_name
from archivey.terminal import quoted
from archivey.types import MemberType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from typing import Protocol

    from archivey.config import ExtractionLimits
    from archivey.internal.writing.writer import MemberWriter
    from archivey.types import ArchiveMember, MemberFilter

    class Pieces(Protocol):
        """A member's data. ``close`` is called whether or not any of it was read."""

        def __iter__(self) -> Iterator[bytes]: ...

        def close(self) -> None: ...

    #: Opens a member's data: its size, when known, and its pieces.
    OpenData = Callable[[], tuple[int | None, Pieces]]

    class ReportSkipped(Protocol):
        def __call__(
            self, member: ArchiveMember, reason: str, *, failed: bool = True
        ) -> None: ...


def check_total(members: Iterable[ArchiveMember], limits: ExtractionLimits) -> None:
    """Refuse a listing that already says it holds more than ``limits`` allow."""
    most = limits.max_extracted_bytes
    total = sum(m.size or 0 for m in members if m.type is MemberType.FILE)
    if most is not None and total > most:
        raise ResourceLimitError(
            f"The members hold {total} bytes together, more than the {most} allowed "
            f"(ExtractionLimits.max_extracted_bytes)"
        )


class Transfer:
    """One ``add_path()`` or ``add_members()`` call."""

    def __init__(
        self,
        writer: MemberWriter,
        *,
        call: str,
        filter: MemberFilter | None,
        go_on: bool,
        names_from_archive: bool,
        report_skipped: ReportSkipped,
        report_dropped: Callable[[ArchiveMember, tuple[str, ...]], None],
        limits: ExtractionLimits | None = None,
    ) -> None:
        self._writer = writer
        self._call = call
        self._filter = filter
        self._go_on = go_on
        #: The members come from another archive, whose names are kept as they are: also
        #: one that repeats or is unsafe, and one that a filter gives.
        self._names_from_archive = names_from_archive
        self._report_skipped = report_skipped
        self._report_dropped = report_dropped
        self._limits = limits
        self._entries = 0
        self._bytes = 0
        #: The source's name of each file's data, to its name in the new archive.
        self._written: dict[str, str] = {}

    def can_link(self, member: ArchiveMember) -> bool:
        """Whether a hard link of the source can be one here."""
        return self._writer.backend.hard_links and (
            (member.link_target or "") in self._written
        )

    def put(self, key: str, member: ArchiveMember, data: OpenData | None) -> bool:
        """Write ``member``, whose name in the source is ``key``. A hard link's
        ``link_target`` is still the source's name. ``data`` is ``None`` when it cannot
        be read here. Returns whether the filter kept the member."""
        if self._filter is not None:
            kept = self._filter(member)
            if kept is None:
                return False
            if kept.name != member.name:
                kept = kept.replace(name=self._renamed(kept))
            member = kept
        backend = self._writer.backend
        if member.type is MemberType.OTHER:
            # No choice of the caller's helps: the format has no place for it.
            refusal = backend.refusal(member)
            if refusal is not None:
                self._report_skipped(member, refusal, failed=False)
                return True
        try:
            self._put(key, member, data)
        except (DiagnosticRaisedError, ResourceLimitError):
            raise
        except (ArchiveyError, OSError) as exc:
            # A failed writer means that part of the member is in the output.
            if not self._go_on or not self._writer.is_open:
                raise
            self._report_skipped(member, str(exc))
        return True

    def _renamed(self, member: ArchiveMember) -> str:
        """The name a filter chose. For the caller's own files it follows the rules of
        a name that is typed; for another archive's it can be as unsafe as they are."""
        is_dir = member.type is MemberType.DIRECTORY
        if not self._names_from_archive:
            return checked_name(member.name, is_dir=is_dir, call=self._call)
        if is_dir and not member.name.endswith("/"):
            return member.name + "/"
        return member.name

    def _put(self, key: str, member: ArchiveMember, data: OpenData | None) -> None:
        backend = self._writer.backend
        self._count_entry()
        if member.type is MemberType.HARDLINK:
            key = member.link_target or ""
            first = self._written.get(key)
            if first is not None and backend.hard_links:
                self._add(member.replace(link_target=first), iter(()), 0)
                return
            if data is None:
                gone = "has gone by" if first is not None else "was left out"
                raise UnsupportedFeatureError(
                    f"{quoted(member.name)} is a hard link to {quoted(key)}, whose data "
                    f"{gone}. Open the source without "
                    f"streaming=True to write a copy.",
                    member_name=member.name,
                )
            member = member.replace(type=MemberType.FILE, link_target=None)
            if first is not None:
                self._report_dropped(member, ("hardlink",))
        if member.type is not MemberType.FILE:
            if member.is_link and member.link_target is None:
                raise UnsupportedFeatureError(
                    f"The target of the link {quoted(member.name)} is not known in one "
                    f"forward pass. Open the source without streaming=True.",
                    member_name=member.name,
                )
            self._add(member, iter(()), 0)
            return
        if data is None:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} has no data to read", member_name=member.name
            )
        size, pieces = data()
        try:
            if size is None and not backend.unknown_size:
                raise UnsupportedFeatureError(
                    f"The size of {quoted(member.name)} is not known before it is read, "
                    f"and a TAR stores it first. Write a ZIP, or extract the file.",
                    member_name=member.name,
                )
            self._add(member, self._counted(member, size, iter(pieces)), size)
        finally:
            pieces.close()
        self._written.setdefault(key, member.name)

    def _add(
        self, member: ArchiveMember, chunks: Iterator[bytes], size: int | None
    ) -> None:
        self._writer.add(
            member,
            chunks,
            size,
            compression=None,
            level=None,
            call=self._call,
            names_from_archive=self._names_from_archive,
            # A file on disk changed, or the archive says something wrong.
            size_error=CorruptionError if self._names_from_archive else OSError,
        )

    def _count_entry(self) -> None:
        self._entries += 1
        most = None if self._limits is None else self._limits.max_entries
        if most is not None and self._entries > most:
            raise ResourceLimitError(
                f"The archive has more than {most} members "
                f"(ExtractionLimits.max_entries)"
            )

    def _counted(
        self, member: ArchiveMember, size: int | None, chunks: Iterator[bytes]
    ) -> Iterator[bytes]:
        most = None if self._limits is None else self._limits.max_extracted_bytes
        # A size known to be too much stops the call before the member is begun.
        if most is not None and self._bytes + (size or 0) > most:
            raise self._too_much(member, most)
        for chunk in chunks:
            self._bytes += len(chunk)
            if most is not None and self._bytes > most:
                raise self._too_much(member, most)
            yield chunk

    def _too_much(self, member: ArchiveMember, most: int) -> ResourceLimitError:
        return ResourceLimitError(
            f"The members hold more than {most} bytes together, reached at "
            f"{quoted(member.name)} (ExtractionLimits.max_extracted_bytes)"
        )
