"""What the local headers say, held against the central directory.

- The overlap guard's bounds (:class:`_DataBounds`): where each member's data must end.
- The checks a local header must pass to stand for a directory entry
  (:func:`_local_header_confirms`, :func:`_local_crc_stands_in`), and the bound for a
  header read from its stored offset when the directory has moved
  (:func:`_shifted_bound`).
- Salvage: the members a walk over the local headers found (:class:`_WalkedMembers`),
  past a damaged directory (:class:`_PastDamage`) or with no end record at all.
- A directory-entry view of a local header (:func:`_central_from_local`), for a member
  listed without its directory entry: a member past a damaged directory, or of a ZIP
  with no end record.

``ZipReader`` (``zip.reader``) owns the reads and the reports.
"""

from __future__ import annotations

from array import array
from bisect import bisect_right
from dataclasses import dataclass
from typing import TYPE_CHECKING

from archivey.exceptions import ArchiveyError, CorruptionError, ResourceLimitError
from archivey.internal.backends.zip.local_walk import (
    DataDescriptor,
    LocalEntry,
)
from archivey.internal.backends.zip.methods import _ZIP_MASK_USE_DATA_DESCRIPTOR
from archivey.internal.backends.zip.parser import (
    MAX_DATA_OFFSET,
    CentralEntry,
    EndRecord,
    LocalHeader,
    ReadAt,
    _local_sizes,
    read_local_header,
)
from archivey.internal.streams.callers_source import from_source_callback

if TYPE_CHECKING:
    from archivey.internal.backends.zip.members import _ZipLocator


def _local_crc_stands_in(
    central: CentralEntry, local_flags: int, local_crc: int
) -> bool:
    """Whether a local header's CRC-32 replaces its directory entry's 0.

    The directory stores 0 over some data and the local header a non-zero value that
    no data descriptor defers (bit 3 clear). 0 is the CRC-32 of no data, so an empty
    member's 0 needs nothing, and a listing reads no local header for one. unzip checks
    the data against the local value and archivey does too, reporting
    ``MEMBER_LOCAL_CRC_USED``. Adobe AIR's packager writes ``META-INF/AIR/hash``
    this way: it fills the local header after the directory entry was made.
    """
    return (
        central.crc == 0
        and central.file_size > 0
        and local_crc != 0
        and not local_flags & _ZIP_MASK_USE_DATA_DESCRIPTOR
    )


def _local_header_confirms(
    header: LocalHeader | _ZipLocator, loc: _ZipLocator | CentralEntry
) -> bool:
    """Whether the local ``header`` holds ``loc``'s name, method, CRC-32 and sizes, as
    stored: a header with bit 3 on either side may store zeros for the last three, and a
    ZIP64 one ``0xFFFFFFFF`` for a size (:meth:`ZipReader._shifted_local_header`)."""
    if header.name != loc.name or header.method != loc.method:
        return False
    deferred = bool((header.flags | loc.flags) & _ZIP_MASK_USE_DATA_DESCRIPTOR)
    if header.crc != loc.crc and not (deferred and header.crc == 0):
        return False
    for local_size, central_size in (
        (header.compressed_size, loc.compressed_size),
        (header.file_size, loc.file_size),
    ):
        if local_size not in (central_size & 0xFFFFFFFF, 0xFFFFFFFF) and not (
            deferred and local_size == 0
        ):
            return False
    return True


def _local_sizes_differ(
    header: LocalHeader, loc: _ZipLocator
) -> tuple[int, int] | None:
    """The sizes the local ``header`` gives, compressed first, when they differ from
    the directory's and no data descriptor holds them (bit 3 clear); else ``None``.

    Compared modulo 2**32, as :func:`_local_header_confirms` does: Archive Utility
    stores a size past 4 GiB so, and the directory walk corrects its own copy."""
    if header.flags & _ZIP_MASK_USE_DATA_DESCRIPTOR:
        return None
    local = _local_sizes(header.extra, header.compressed_size, header.file_size)
    for local_size, central_size in zip(
        local, (loc.compressed_size, loc.file_size), strict=True
    ):
        if local_size not in (central_size, central_size & 0xFFFFFFFF):
            return local
    return None


def _shifted_bound(bounds: _DataBounds, listed: int, index: int, end: EndRecord) -> int:
    """Where the data of the entry at directory position ``index`` must end when it is
    read from its stored offset, ``listed`` less ``end.base``: before the next stored
    offset above it, or the directory (``ZipReader._shifted_local_header``)."""
    if bounds.moved is not None:
        # The bounds are where the headers are, stored offsets included.
        return bounds.end_after(listed - end.base, index)
    return min(bounds.next_after(listed, index) - end.base, end.cd_start)


def _bound_offset(offset: int) -> int:
    """``offset`` clamped into a signed 64-bit range that keeps its order.

    A local-header offset past ``MAX_DATA_OFFSET`` or below 0 is refused when its
    member opens; as a bound for its neighbours only its order matters, and
    ``MAX_DATA_OFFSET`` is the largest value the array holds. A negative offset keeps
    its value: a member the directory puts before the file's start may still sit at
    its stored offset (``ZipReader._shifted_local_header``), whose bound is the next
    offset above this one, less ``EndRecord.base``.
    """
    return min(max(offset, -MAX_DATA_OFFSET), MAX_DATA_OFFSET)


@dataclass(frozen=True, slots=True)
class _PastDamage:
    """The members a walk over the local headers found past a damaged directory
    (``ZipReader._past_damage``)."""

    walked: _WalkedMembers
    #: The directory's offsets (a moved member's stored one, ``_DataBounds.moved``),
    #: then those of the members past the damage.
    offsets: array[int]
    #: The overlap guard's, one per member as ``offsets`` is, but -1, which bounds
    #: nothing, for a directory entry that points at no local header.
    bounds: _DataBounds
    #: Each member past the damage's position in ``walked``.
    positions: list[int]
    #: The id of the member whose data the walk could not get past, if listed.
    cut: int | None


class _DataBounds:
    """Where each member's data must end, for the overlap guard.

    The next local header above the member's own, or the central directory for the
    last one. stdlib sets the same bound as ``ZipInfo._end_offset``. Two entries over
    one local header: the first in directory order reads and each later one is an
    overlap, because many directory entries over one local header is the
    overlapping-entry amplification shape (DR-9a). stdlib warns and reads both from
    3.12.10, 3.13.3 and 3.14.

    A walk that stops early at ``max_members`` gives the offsets of the entries before
    the stop. Every walk stops at the same entry, so those are every member ever handed
    out; no member past the stop opens. The bound only loosens for a listed member
    whose next header is past the stop: its data may then run over entries that never
    open, so no byte still reads as two members' data. A walk that stops at damage
    gives those offsets and then the ones the local headers hold past it
    (``ZipReader._past_damage``), one per member that listing hands out, but -1 for a
    directory entry that points at no local header: it reads nothing, and bounds
    nothing. The index pass stops at the entry the listing stops at, so the two
    give the same bounds.
    """

    __slots__ = ("_cd_start", "_first_at", "_sorted", "_walked", "moved")

    def __init__(
        self,
        offsets: array[int],
        *,
        cd_start: int,
        moved: frozenset[int] | None = None,
        walked: tuple[int, int] | None = None,
    ) -> None:
        #: Set past a damaged directory that does not sit at its stored offset: the
        #: positions of the entries whose local header is at their stored offset. The
        #: offsets are then where each header was found, so each entry reads from
        #: there and nowhere else: read from the other place, one that did not count
        #: there could share another member's bytes. ``None``: the offsets are the
        #: directory's own, and an entry's read finds out which place holds its header
        #: (``ZipReader._checked_local_header``).
        self.moved = moved
        self._sorted = array("q", sorted(offsets))
        self._cd_start = cd_start
        # Past a damaged directory: the position of the first member the walk over the
        # local headers added, and where that walk saw the members end (``last_end``).
        self._walked = walked
        ordered = self._sorted
        shared = {
            ordered[i] for i in range(1, len(ordered)) if ordered[i] == ordered[i - 1]
        }
        # For each shared offset, the first entry over it: the one that reads.
        self._first_at: dict[int, int] = {}
        if shared:
            for index, offset in enumerate(offsets):
                if offset in shared:
                    self._first_at.setdefault(offset, index)

    def end_for(self, loc: _ZipLocator) -> int:
        """The offset ``loc``'s data must not run past: the next local header above
        its own, or the directory. A later entry over an earlier entry's header gets
        that header's own offset, so any data it has overlaps."""
        return self.end_after(loc.header_offset, loc.index)

    def end_after(self, header_offset: int, index: int) -> int:
        """:meth:`end_for` for the entry at directory position ``index`` whose local
        header the directory puts at ``header_offset``.

        A header at or past :meth:`last_end` has no room, whatever offsets another
        entry lists above it: no member's data is there. An offset listed past it is no
        header either, so it does not extend the room of the one below."""
        last = self.last_end(index)
        if header_offset >= last:
            return _bound_offset(header_offset)
        return min(self.next_after(header_offset, index), last)

    def next_after(self, header_offset: int, index: int) -> int:
        """:meth:`end_after` without its rule for a header past the directory: only the
        next offset listed above. For a member read from its stored offset, whose
        listed one can be anywhere (:func:`_shifted_bound`)."""
        offset = _bound_offset(header_offset)
        first = self._first_at.get(offset)
        if first is not None and first != index:
            return offset
        ordered = self._sorted
        above = bisect_right(ordered, offset)
        return ordered[above] if above < len(ordered) else self.last_end(index)

    def last_end(self, index: int) -> int:
        """The offset the local header of the member at position ``index`` is before,
        and that its data must not run past: the directory's start.

        A directory that lost its first bytes, or whose stated size is wrong, is
        computed to start over the last members. So one the walk added past the damage
        ends where the walk saw the members end, when that is later: the walk passes
        each byte once, so no two of those share one. A directory entry can point
        anywhere, inside another member's data too, and keeps the directory's start."""
        walked = self._walked
        if walked is not None and index >= walked[0]:
            return max(self._cd_start, walked[1])
        return self._cd_start


class _WalkedMembers:
    """What the walk over the local headers found (``ZipReader._walk_past_members``).

    For a ZIP with no end record, the members it found are listed from their local
    headers and then ``error`` is raised (``ZipReader._iter_walked``). Kept in arrays, a
    few bytes a member, since the walk may meet up to ``max_members`` of them.
    """

    __slots__ = (
        "after",
        "compressed_sizes",
        "crcs",
        "cut",
        "damaged_signatures",
        "error",
        "file_sizes",
        "members_end",
        "offsets",
    )

    def __init__(self) -> None:
        #: Each member's local header offset, in file order.
        self.offsets: array[int] = array("q")
        #: A bit-3 member's CRC and sizes, from its data descriptor; 0 for any other.
        self.crcs: array[int] = array("L")
        #: Unsigned, both: an 8-byte descriptor's sizes are whatever it states, up to
        #: 2**64 - 1, and a read checks the data against them.
        self.compressed_sizes: array[int] = array("Q")
        self.file_sizes: array[int] = array("Q")
        #: Where the last member the walk passed whole ends.
        self.members_end = 0
        #: Where that is, for a message: "after member #n".
        self.after = ""
        #: The member whose data or descriptor the walk could not get past: listed
        #: last, and its read raises ``error``.
        self.cut: int | None = None
        #: The members the walk followed over a damaged signature
        #: (``LocalEntry.damaged_signature``): listed, and their reads fail.
        self.damaged_signatures: set[int] = set()
        #: Why the walk stopped short of the directory; ``None`` when it reached
        #: bytes that are no local header.
        self.error: ArchiveyError | None = None

    def add(self, offset: int, descriptor: DataDescriptor | None) -> None:
        self.offsets.append(_bound_offset(offset))
        if descriptor is None:
            self.crcs.append(0)
            self.compressed_sizes.append(0)
            self.file_sizes.append(0)
        else:
            self.crcs.append(descriptor.crc)
            self.compressed_sizes.append(descriptor.compressed_size)
            self.file_sizes.append(descriptor.file_size)


def _central_from_local(entry: LocalEntry) -> CentralEntry:
    """A central-entry view of what ``entry``'s local header says.

    The fields only the directory holds are zero: no host, no attributes, no comment.
    It feeds the name and time decoders, which read the same fields from either."""
    header = entry.header
    return CentralEntry(
        index=entry.index,
        version_made_by=0,
        version_needed=header.version_needed,
        flags=header.flags,
        method=header.method,
        dos_time=header.dos_time,
        dos_date=header.dos_date,
        crc=header.crc,
        compressed_size=header.compressed_size,
        file_size=header.file_size,
        header_offset=entry.offset,
        disk_start=0,
        internal_attr=0,
        external_attr=0,
        name=header.name,
        extra=header.extra,
        comment=b"",
    )


def local_header_or_none(
    read_at: ReadAt, offset: int, cd_start: int
) -> LocalHeader | None:
    """The local header at ``offset``, or ``None`` when no whole one is there. Every
    local header comes before the directory, at ``cd_start``."""
    if not 0 <= offset < cd_start:
        return None
    try:
        return read_local_header(read_at, offset)
    except CorruptionError as exc:
        if from_source_callback(exc):
            raise
        return None


def _max_members_error(
    max_members: int, counted: str = "ZIP central directory holds"
) -> ResourceLimitError:
    """``counted`` names what crossed the limit: the directory, or the local headers a
    walk over them met."""
    return ResourceLimitError(
        f"Listing limit reached: max_members={max_members} ({counted} more than "
        f"{max_members} entries)"
    )
