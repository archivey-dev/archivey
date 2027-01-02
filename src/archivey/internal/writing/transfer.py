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
from archivey.internal.writing.writer import CHUNK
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

    #: Which data of the source a member stands for. See `data_key`.
    DataKey = int | str

    #: Opens a member's data: its size, when known, and its pieces.
    OpenData = Callable[[], tuple[int | None, Pieces]]

    class ReportSkipped(Protocol):
        def __call__(
            self, member: ArchiveMember, reason: str, *, failed: bool = True
        ) -> None: ...


def data_key(member: ArchiveMember) -> DataKey:
    """The data that ``member``, as the source gives it, stands for: the same key for a
    file and for every hard link that leads to it.

    A name is not enough in an archive. A name can repeat with other data, and a hard
    link can lead through another one. In a folder on disk every link names the first
    path.
    """
    if member.type is not MemberType.HARDLINK:
        return member.name if member._member_id is None else member._member_id
    end = member.link_target_member
    if end is None or end._member_id is None:
        return member.link_target or ""
    return end._member_id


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
        only_copy: bool = False,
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
        #: The new archive replaces the source, so a member left out is lost.
        self._only_copy = only_copy
        self._limits = limits
        self._entries = 0
        self._bytes = 0
        #: The name in the new archive of each file's data.
        self._written: dict[DataKey, str] = {}
        #: The newest name of it, a hard link's included: used when the other is taken.
        self._latest: dict[DataKey, str] = {}
        #: What a name in the new archive stands for, and the other way round: a later
        #: member can take the name, and a link to it would then give that one's data.
        #: Without a final "/", because a folder takes the name of a file too.
        self._holds: dict[str, DataKey] = {}
        #: Where in the source the last member written under each name was.
        self._places: dict[str, int] = {}

    def can_link(self, key: DataKey) -> bool:
        """Whether a hard link to this data can be one here."""
        return self._link_name(key) is not None

    def _link_name(self, key: DataKey) -> str | None:
        if self._writer.backend.hard_links:
            for names in (self._written, self._latest):
                name = names.get(key)
                if name is not None and self._holds.get(name.rstrip("/")) == key:
                    return name
        return None

    def choose(self, member: ArchiveMember) -> ArchiveMember | None:
        """What the filter makes of ``member``: called once for each, in the source's
        order, since a filter can count them."""
        if self._filter is None:
            return member
        kept = self._filter(member)
        if kept is not None and kept.name != member.name:
            kept = kept.replace(name=self._renamed(kept))
        return kept

    def put(
        self,
        source: ArchiveMember,
        member: ArchiveMember,
        data: OpenData | None,
    ) -> None:
        """Write ``member``, which is what :meth:`choose` made of ``source``. ``data``
        is ``None`` when it cannot be read here."""
        backend = self._writer.backend
        if set(member.name.split("/")) <= {"", "."}:
            if member.type is not MemberType.DIRECTORY:
                # Extracting it would fail on the destination folder itself.
                refusal = "its name names no file"
                if self._only_copy:
                    raise self._would_be_lost(member, refusal)
                self._report_skipped(member, refusal, failed=False)
                return
            if not backend.root_entry:
                # Not reported: every ``tar cf x.tar .`` has one, and it holds nothing.
                return
        if member.type is MemberType.OTHER:
            # No choice of the caller's helps: the format has no place for it.
            refusal = backend.refusal(member)
            if refusal is not None:
                if self._only_copy:
                    raise self._would_be_lost(member, refusal)
                self._report_skipped(member, refusal, failed=False)
                return
        try:
            self._put(data_key(source), member, data, source._member_id or 0)
        except (DiagnosticRaisedError, ResourceLimitError):
            raise
        except (ArchiveyError, OSError) as exc:
            # A failed writer means that part of the member is in the output.
            if not self._go_on or not self._writer.is_open:
                raise
            if self._only_copy:
                raise self._would_be_lost(member, str(exc)) from exc
            self._report_skipped(member, str(exc))

    def _would_be_lost(
        self, member: ArchiveMember, reason: str
    ) -> UnsupportedFeatureError:
        return UnsupportedFeatureError(
            f"{quoted(member.name)} cannot go into the new archive: {reason}. The new "
            f"archive replaces the one that is read, so leaving the member out would "
            f"lose it. Exclude it yourself, or write the new archive under another "
            f"name.",
            member_name=member.name,
        )

    def _renamed(self, member: ArchiveMember) -> str:
        """The name a filter chose. For the caller's own files it follows the rules of
        a name that is typed; for another archive's it can be as unsafe as they are."""
        is_dir = member.type is MemberType.DIRECTORY
        if not self._names_from_archive:
            return checked_name(member.name, is_dir=is_dir, call=self._call)
        if is_dir and not member.name.endswith("/"):
            return member.name + "/"
        return member.name

    def _put(
        self, key: DataKey, member: ArchiveMember, data: OpenData | None, place: int
    ) -> None:
        backend = self._writer.backend
        slot = member.name.rstrip("/")
        self._count_entry()
        if member.type is MemberType.HARDLINK:
            name = self._link_name(key)
            if name is not None:
                self._add(member.replace(link_target=name), iter(()), 0)
                self._latest[key] = member.name
                self._holds[slot] = key
                self._places[slot] = place
                return
            if self._places.get(slot, 0) > place:
                if self._only_copy and key not in self._written:
                    raise UnsupportedFeatureError(
                        f"{quoted(member.name)} is a hard link whose name a later member "
                        f"has, and its data is under no other name in the new archive",
                        member_name=member.name,
                    )
                # Its copy comes after all other members, so it would take the name
                # back.
                self._report_skipped(
                    member, "a later member of the source has its name", failed=False
                )
                return
            first = self._written.get(key)
            if data is None:
                gone = "has gone by" if first is not None else "was left out"
                raise UnsupportedFeatureError(
                    f"{quoted(member.name)} is a hard link to "
                    f"{quoted(member.link_target or '')}, whose data {gone}. Open the "
                    f"source from a file, without streaming=True, to write a copy.",
                    member_name=member.name,
                )
            member = member.replace(type=MemberType.FILE, link_target=None)
            if first is not None:
                self._report_dropped(member, ("hardlink",))
        if member.type is not MemberType.FILE:
            if member.is_link and member.link_target is None:
                raise UnsupportedFeatureError(
                    f"The target of the link {quoted(member.name)} is not known in one "
                    f"forward pass. Open the source from a file, without "
                    f"streaming=True.",
                    member_name=member.name,
                )
            self._add(member, iter(()), 0)
            self._holds.pop(slot, None)
            self._places[slot] = place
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
                    f"and a TAR stores it first. Write a ZIP or a 7z, or extract the file.",
                    member_name=member.name,
                )
            self._add(member, self._counted(member, size, iter(pieces)), size)
        finally:
            pieces.close()
        self._written[key] = self._latest[key] = member.name
        self._holds[slot] = key
        self._places[slot] = place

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
            # One piece is not enough to pass over a damaged member: a stream returns
            # the bytes before the damage first, and raises on the next read.
            read_ahead=CHUNK,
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
