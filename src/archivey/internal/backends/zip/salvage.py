"""Salvage mode for ZIP: the local headers no listed member accounts for.

The default read lists the directory's entries, or, past damage, the members a walk over
the local headers reaches (``zip.reader``). In salvage mode archivey works out which
bytes of the file those members, the directory and the end records take
(:class:`UnclaimedSearch`), and :class:`LocalHeaderSalvage` searches the rest,
the *gaps*, for local headers: members past damage, and in an intact archive the ones
the directory leaves out (an archive with another one appended, an entry a tool deleted
from the directory alone).

A local header has no checksum, so a header found is *confirmed* by what follows its
data: a ZIP signature that may follow a member, the gap's end, or, for stored data, its
own CRC-32. A member of bit 3 stores its size after its data, so its end is where a data
descriptor states the distance from its start (:class:`_Descriptors`). A confirmed
member claims its bytes and the search goes on after them; an unconfirmed one is listed
too, and the search goes on inside it (salvage design §0, Q16).

:class:`LocalHeaderSalvage` counts every offset from the start of the file, as salvage
records name them. :class:`UnclaimedSearch` counts from the archive's start, past a
self-extractor's stub, as the reader does.
"""

from __future__ import annotations

import unicodedata
import zlib
from array import array
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, NamedTuple

from archivey.config import ListingLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError, ResourceLimitError
from archivey.internal.backends.zip.detect import (
    LOCAL_HEADER_SIGNATURE,
    LOCAL_HEADER_SIZE,
    validate_zip_local_header,
)
from archivey.internal.backends.zip.local_headers import (
    _central_from_local,
    _DataBounds,
    _local_header_confirms,
    _max_members_error,
    _PastDamage,
    _shifted_bound,
    _WalkedMembers,
    local_header_or_none,
)
from archivey.internal.backends.zip.local_walk import (
    _AFTER_MEMBER,
    _DESCRIPTOR_LENGTHS,
    _DESCRIPTOR_LONGEST,
    DATA_DESCRIPTOR_SIGNATURE,
    DataDescriptor,
    LocalEntry,
    local_entry_at,
    match_descriptor,
)
from archivey.internal.backends.zip.members import ZipMembers, set_deferred_fields
from archivey.internal.backends.zip.methods import (
    _METHOD_STORED,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
)
from archivey.internal.backends.zip.parser import (
    EOCD_SIZE,
    OFFSET_WRAP,
    CentralEntry,
    EndRecord,
    ReadAt,
    local_header_variable_length,
    step_over_directory,
)
from archivey.internal.backends.zip.passwords import HeaderEncryption
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.logs import backends as logger
from archivey.internal.salvage import (
    HeaderSearch,
    SalvageState,
    SearchLookahead,
    search_forward,
)
from archivey.internal.sfx import HitOutcome
from archivey.internal.streams.callers_source import from_source_callback
from archivey.terminal import quoted
from archivey.types import ArchiveFormat, ArchiveMember

# One read of the scan for the signatures a data descriptor may stand before, and of
# the CRC-32 check of stored data.
_CHUNK = 1 << 18
# The most signature positions held for the descriptor lookups of one gap: 8 bytes
# each. Positions a confirmed member passed are dropped, so only crafted bytes
# (signatures back to back) reach it.
_MAX_HELD_SIGNATURES = 1 << 20
# Descriptor lookups that fail may compare this many signature positions, plus one per
# 16 bytes the searches examined: without a bound, headers and signatures planted
# together would cost their product. Each comparison is a small read, about 6 µs, so the
# fixed part costs a file of any size at most about half a second.
_FREE_FAILED_CHECKS = 1 << 16


def _find_local_header(window: bytes, start: int, stop: int) -> int | None:
    """``HeaderSearch.find_header``: the first local header whose fixed 30 bytes pass
    the check detection makes. Whether its name and extra field fit is checked once it
    is found (``LocalHeaderSalvage._accept``), so the windows need not overlap by 128 KiB."""
    at = window.find(LOCAL_HEADER_SIGNATURE, start, stop - 1 + LOCAL_HEADER_SIZE)
    while 0 <= at < stop:
        if _fixed_fields_pass(window[at : at + LOCAL_HEADER_SIZE]):
            return at
        at = window.find(LOCAL_HEADER_SIGNATURE, at + 1, stop - 1 + LOCAL_HEADER_SIZE)
    return None


def _fixed_fields_pass(fixed: bytes) -> bool:
    # ``remaining`` past any name and extra length: they are not judged here.
    outcome = validate_zip_local_header(lambda n: fixed[:n], 1 << 20)
    return outcome is HitOutcome.VALID


LOCAL_HEADER_SEARCH = HeaderSearch(
    find_header=_find_local_header, step=1, max_header_size=LOCAL_HEADER_SIZE
)


@dataclass(slots=True)
class FoundHeader:
    """A local header the search found, listed as a member."""

    offset: int
    confirmed: bool
    #: What confirmed it, or why nothing did, for its record's message.
    how: str
    #: A bit-3 member's CRC and sizes, when its data descriptor was found.
    descriptor: DataDescriptor | None
    #: The member's sizes are in a data descriptor that was not found, so where its
    #: data ends is not known: a read fails.
    unbounded: bool
    #: Where the data must end, as the overlap guard bounds a listed member's: the
    #: next header listed, or the end of the gap. ``None`` in a gap that ends with the
    #: file, where data past it is a cut member's.
    bound: int | None
    #: The fields in which it disagrees with the directory entry over the same data,
    #: for a second account of a listed member; empty for a member found by the search.
    differs: tuple[str, ...] = ()


def unclaimed(claims: Iterable[tuple[int, int]], size: int) -> list[tuple[int, int]]:
    """The ranges of ``[0, size)`` that no range of ``claims`` covers, in order. An
    empty claim splits nothing."""
    gaps: list[tuple[int, int]] = []
    at = 0
    for start, end in sorted(claims):
        if end <= start:
            continue
        if start > at:
            gaps.append((at, min(start, size)))
        at = max(at, end)
        if at >= size:
            return gaps
    gaps.append((at, size))
    return gaps


def descriptor_length(
    read_at: ReadAt,
    at: int,
    *,
    crc: int,
    compressed_size: int,
    file_size: int,
) -> int:
    """How many bytes the data descriptor at ``at`` takes, for a member whose CRC and
    sizes the directory gives; 0 when none with those values is there.

    Unlike :func:`match_descriptor` it asks nothing of the bytes after it, which may be
    a gap. The 8-byte sizes come first: they match a 4-byte descriptor only when it is
    an empty member's and zeros follow it."""
    data = read_at(at, _DESCRIPTOR_LONGEST)
    signed = data[:4] == DATA_DESCRIPTOR_SIGNATURE
    for lead in (4, 0) if signed else (0,):
        for width in (8, 4):
            end = lead + 4 + 2 * width
            if len(data) < end:
                continue
            mask = (1 << (8 * width)) - 1
            got_crc = int.from_bytes(data[lead : lead + 4], "little")
            got_compressed = int.from_bytes(data[lead + 4 : lead + 4 + width], "little")
            got_size = int.from_bytes(data[lead + 4 + width : end], "little")
            if (
                got_compressed == compressed_size & mask
                and got_size == file_size & mask
                # A signed one whose sizes agree is the member's even where the CRC
                # differs (WinZip AE-2 stores 0 in one of the two).
                and (lead or got_crc == crc)
            ):
                return end
    return 0


class _PaidRanges:
    """The bytes read ahead of the header search, counted once against
    ``SalvageLimits.max_search_bytes`` (``salvage.PaidBytes``): the search examines
    them later, inside an unconfirmed member, without counting them again."""

    def __init__(self, state: SalvageState) -> None:
        self._state = state
        # Disjoint, in order.
        self._ranges: list[tuple[int, int]] = []

    def pay(self, low: int, high: int) -> int:
        """Count the bytes from ``low`` to ``high`` that are not counted yet, and
        return ``high``, or how far the budget reaches."""
        left = self._state.remaining_bytes()
        if left is not None:
            high = min(high, self.reach(low, left))
        if high > low:
            self._state.searched_bytes += self.unpaid(low, high)
            self._add(low, high)
        return high

    def _add(self, low: int, high: int) -> None:
        ranges = self._ranges
        after: list[tuple[int, int]] = []
        while ranges and ranges[-1][1] >= low:
            start, stop = ranges.pop()
            if start > high:
                after.append((start, stop))
            else:
                low, high = min(low, start), max(high, stop)
        ranges.append((low, high))
        ranges.extend(reversed(after))

    def _from(self, low: int) -> list[tuple[int, int]]:
        """The ranges that end after ``low``, in order: few, near the last ones."""
        found: list[tuple[int, int]] = []
        for part in reversed(self._ranges):
            if part[1] <= low:
                break
            found.append(part)
        found.reverse()
        return found

    def unpaid(self, low: int, high: int) -> int:
        paid = sum(
            max(0, min(high, stop) - max(low, start)) for start, stop in self._from(low)
        )
        return high - low - paid

    def reach(self, low: int, budget: int) -> int:
        at = low
        for start, stop in self._from(low):
            if start > at:
                if budget < start - at:
                    break
                budget -= start - at
            at = max(at, stop)
        return at + budget


class _Descriptors:
    """Finds where the data of one gap's bit-3 members ends, reading the gap forward
    at most once however many members ask.

    A data descriptor is taken where :func:`match_descriptor` takes one: its compressed
    size is the distance from the data's start, and a ZIP signature that may follow a
    member comes after it. So only the bytes before each such signature are compared.
    """

    def __init__(
        self, read_at: ReadAt, state: SalvageState, paid: _PaidRanges, size: int
    ) -> None:
        self._read_at = read_at
        self._state = state
        self._paid = paid
        self._size = size
        self._failed_checks = 0
        self.enter(0, 0)

    def enter(self, start: int, end: int) -> None:
        """Start on the gap from ``start`` to ``end``."""
        self._scanned = start
        self._end = end
        # The signatures' offsets, from ``_head`` on; the ones before it are passed.
        self._held: array[int] = array("q")
        self._head = 0
        self._done = False

    def find(self, entry: LocalEntry) -> DataDescriptor | None:
        """The data descriptor of ``entry``, or ``None``."""
        if self._failed_checks > _FREE_FAILED_CHECKS + (
            self._state.searched_bytes >> 4
        ):
            return None
        # From the end of the fixed 30 bytes, not of the name and extra field: those
        # lengths may be damaged, and a header found inside them asks next.
        self._drop_before(entry.offset + LOCAL_HEADER_SIZE)
        checks = 0
        index = self._head
        while True:
            more = index < len(self._held) or self._scan(entry.offset)
            # A scan the budget cuts short still leaves the signatures it paid for.
            if index < len(self._held):
                checks += 1
                found = self._ending_at(self._held[index], entry)
                if found is not None:
                    return found
                index += 1
            elif not more:
                self._failed_checks += checks
                return None

    def _drop_before(self, offset: int) -> None:
        held = self._held
        while self._head < len(held) and held[self._head] < offset:
            self._head += 1
        if self._head > 4096 and self._head * 2 > len(held):
            del held[: self._head]
            self._head = 0

    def _scan(self, start: int) -> bool:
        """Read one more piece of the gap for signatures, past the header at
        ``start``; ``False`` when there is
        nothing more to read, or no budget or room for it."""
        if self._done or len(self._held) - self._head >= _MAX_HELD_SIGNATURES:
            return False
        low = max(self._scanned, start + LOCAL_HEADER_SIZE)
        want = min(low + _CHUNK, self._end)
        high = self._paid.pay(low, want)
        data = self._read_at(low, high - low + 3) if high > low else b""
        at = data.find(b"PK")
        while 0 <= at < high - low:
            if data[at : at + 4] in _AFTER_MEMBER:
                self._held.append(low + at)
            at = data.find(b"PK", at + 1)
        self._scanned = high
        if high >= self._end:
            # What the gap ends at follows its last member: a listed member's
            # header, the directory, or the end of the file.
            self._held.append(self._end)
            self._done = True
        return high >= want

    def _ending_at(self, end: int, entry: LocalEntry) -> DataDescriptor | None:
        header = entry.header
        if end < header.data_start + _DESCRIPTOR_LENGTHS[-1]:
            return None
        base = max(header.data_start, end - _DESCRIPTOR_LONGEST)
        data = self._read_at(base, end - base + 4)
        stored = header.method == _METHOD_STORED and not (
            header.flags & _ZIP_MASK_ENCRYPTED
        )
        for length in _DESCRIPTOR_LENGTHS:
            compressed_size = end - length - header.data_start
            if compressed_size < 0:
                continue
            found = match_descriptor(
                data,
                end - length - base,
                compressed_size=compressed_size,
                crc=None,
                file_size=compressed_size if stored else None,
                zip64=entry.zip64,
                at_end=end == self._size,
            )
            if found is not None and found.length == length:
                return found
        return None


class LocalHeaderSalvage:
    """One listing's searches of a file for local headers. ``size`` is the file's.

    The searches charge ``state`` and record the ranges they step over
    (``search_forward``). Each byte of a gap is read by the header search once, and at
    most once more each by the descriptor lookups and the CRC-32 check of stored
    data."""

    def __init__(self, state: SalvageState, read_at: ReadAt, size: int) -> None:
        self._state = state
        self._read_at = read_at
        self.size = size
        self._paid = _PaidRanges(state)
        # How far the CRC-32 check has read: no byte is checked twice.
        self._checked_to = 0
        # The entry of the header a search accepted last.
        self._accepted: LocalEntry | None = None
        #: The name and extra-field bytes of the headers found, which the listing
        #: weighs against ``max_metadata_bytes``.
        self.text = 0
        #: The listing limit that stopped the search, or ``None``.
        self.stopped_by: Literal["members", "text"] | None = None

    def confirms(self, entry: LocalEntry, data_end: int, member_end: int) -> str | None:
        """What confirms that ``entry``'s data ends at ``data_end`` and what follows
        it at ``member_end``, for a message, or ``None``."""
        if member_end == self.size:
            return "its data ends where the file does"
        if self._read_at(member_end, 4) in _AFTER_MEMBER:
            return "a ZIP record follows its data"
        data_start = entry.header.data_start
        if data_start < self._checked_to:
            return None
        matches = self._stored_crc_matches(entry)
        self._checked_to = max(self._checked_to, data_end)
        return "its data matches its CRC-32" if matches else None

    def finds_a_header(self, start: int) -> bool:
        """Whether the file holds a local header at all from ``start``, the archive's
        first byte."""
        return self._next_header(start, self.size, SearchLookahead()) is not None

    def admit(
        self,
        copies: Iterable[FoundHeader],
        read_at: ReadAt,
        *,
        max_found: int | None,
        max_text: int | None,
    ) -> list[FoundHeader]:
        """The ``copies`` that fit in the limits :meth:`search` holds to, counted as it
        counts what it finds. ``read_at`` reads by the copies' own offsets."""
        kept: list[FoundHeader] = []
        for copy in copies:
            if max_found is not None and len(kept) >= max_found:
                self.stopped_by = "members"
                break
            fixed = read_at(copy.offset, LOCAL_HEADER_SIZE)
            self.text += local_header_variable_length(fixed)
            if max_text is not None and self.text > max_text:
                self.stopped_by = "text"
                break
            kept.append(copy)
        return kept

    def search(
        self,
        gaps: list[tuple[int, int]],
        *,
        max_found: int | None = None,
        max_text: int | None = None,
    ) -> list[FoundHeader]:
        """The local headers in ``gaps``, in file order. Stops before listing more than
        ``max_found`` of them, or once their text is more than ``max_text`` bytes
        (``stopped_by``)."""
        found: list[FoundHeader] = []
        descriptors = _Descriptors(self._read_at, self._state, self._paid, self.size)
        for start, end in gaps:
            descriptors.enter(start, end)
            lookahead = SearchLookahead()
            # The last member found in this gap, while nothing confirms it: the next
            # header found bounds its data.
            unconfirmed: FoundHeader | None = None
            at = start
            while at < end:
                entry = self._next_header(at, end, lookahead)
                if entry is None:
                    break
                if max_found is not None and len(found) >= max_found:
                    self.stopped_by = "members"
                    return found
                self.text += len(entry.header.name) + len(entry.header.extra)
                if max_text is not None and self.text > max_text:
                    self.stopped_by = "text"
                    return found
                if unconfirmed is not None:
                    unconfirmed.bound = entry.offset
                member, at = self._judge(entry, end, descriptors)
                unconfirmed = None if member.confirmed else member
                found.append(member)
            if self._state.limit_reached:
                break
        return found

    def _next_header(
        self, start: int, end: int, lookahead: SearchLookahead
    ) -> LocalEntry | None:
        """The first local header from ``start`` that parses and ends by ``end``."""
        result = search_forward(
            self._state,
            self._read_at,
            LOCAL_HEADER_SEARCH,
            start=start,
            end=end,
            accept=lambda offset: self._accept(offset, end),
            lookahead=lookahead,
            paid=self._paid,
        )
        return None if result.found is None else self._accepted

    def _accept(self, offset: int, end: int) -> bool:
        """``search_forward``'s ``accept``: whether the whole header at ``offset``
        parses and ends by ``end``. Keeps it in ``_accepted``."""
        fixed = self._read_at(offset, LOCAL_HEADER_SIZE)
        # Lengths alone first: a run of headers near the end would otherwise read up
        # to 128 KiB each to be refused.
        if (
            len(fixed) < LOCAL_HEADER_SIZE
            or offset + LOCAL_HEADER_SIZE + local_header_variable_length(fixed) > end
        ):
            return False
        try:
            self._accepted = local_entry_at(self._read_at, 0, offset)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            return False
        return True

    def _judge(
        self, entry: LocalEntry, end: int, descriptors: _Descriptors
    ) -> tuple[FoundHeader, int]:
        """The member of the header found, in a gap that ends at ``end``, and where the
        search goes on: after a confirmed member, inside any other."""
        header = entry.header
        descriptor: DataDescriptor | None = None
        how: str | None = None
        data_end = member_end = header.data_start
        if entry.deferred:
            descriptor = descriptors.find(entry)
            if descriptor is not None:
                data_end += descriptor.compressed_size
                member_end = data_end + descriptor.length
                how = "a data descriptor and a ZIP record follow its data"
        else:
            data_end = member_end = data_end + header.compressed_size
            if data_end == end:
                how = "its data ends where the searched range does"
            elif data_end < end:
                how = self.confirms(entry, data_end, member_end)
        if how is not None:
            return (
                FoundHeader(entry.offset, True, how, descriptor, False, data_end),
                member_end,
            )
        unbounded = entry.deferred
        why = (
            "no data descriptor says where its data ends"
            if unbounded
            else "nothing confirms where its data ends"
        )
        bound = None if end == self.size else end
        return (
            FoundHeader(entry.offset, False, why, None, unbounded, bound),
            entry.offset + 1,
        )

    def _stored_crc_matches(self, entry: LocalEntry) -> bool:
        """Whether ``entry`` is stored, unencrypted data that its header's CRC-32
        matches.

        Only stored data is checked: it can be a ZIP itself, whose headers the search
        would list as members beside it, and checking it takes no decoding."""
        header = entry.header
        length = header.compressed_size
        if (
            header.method != _METHOD_STORED
            or header.flags & _ZIP_MASK_ENCRYPTED
            or header.file_size != length
            or not length
        ):
            return False
        at, end = header.data_start, header.data_start + length
        if self._paid.pay(at, end) < end:
            return False
        crc = 0
        while at < end:
            data = self._read_at(at, min(_CHUNK, end - at))
            if not data:
                return False
            crc = zlib.crc32(data, crc)
            at += len(data)
        return crc == header.crc


def file_read_at(read_at: ReadAt, origin: int) -> ReadAt:
    """``read_at``, which counts from the archive's start, by offsets in the file."""
    return lambda offset, n: read_at(offset - origin, n)


#: What may stand before the first local header: the spanning marker, and PKZIP's for
#: a set that ended up as one segment (APPNOTE 8.5.4).
_SEGMENT_MARKERS = frozenset({b"PK\x07\x08", b"PK00"})


@dataclass(frozen=True, slots=True)
class _FoundMembers:
    """What :class:`UnclaimedSearch` found."""

    headers: list[FoundHeader]
    #: The position of the first one (``_ZipLocator.index``): after every listed one.
    first_index: int
    #: The positions of the listed members whose read always fails: no local header
    #: there, one with a damaged signature, or one the overlap guard or the walk
    #: stops at.
    unreadable: frozenset[int]
    #: Whether the archive is otherwise whole, so each is one its directory leaves out.
    hidden: bool
    #: The listing limit that stopped the search.
    stop: ResourceLimitError | None

    def replaces(self, index: int, held: int) -> bool:
        """Whether the member at ``index`` is current rather than the one of its name
        before it, at ``held``. The listed members come first, so ``held`` ends as the
        one the default makes current, and a found one replaces it only when it cannot
        be read: salvage never changes which of two listed copies is current."""
        return (
            index < self.first_index
            or held >= self.first_index
            or held in self.unreadable
        )


class _EntryClaim(NamedTuple):
    """What a directory entry accounts for (``UnclaimedSearch._entry_claim``)."""

    #: The bytes of its local header, data and data descriptor; ``None`` when it points
    #: at no local header.
    span: tuple[int, int] | None = None
    #: Whether a read gets past its local header.
    reads: bool = False
    #: Where its data must end, for the local header's own account of the member.
    bound: int = 0


class UnclaimedSearch:
    """Salvage mode's work for one listing: which bytes of the archive the members the
    default lists take, and the members in the rest.

    ``read_at`` and every offset here but :class:`LocalHeaderSalvage`'s count from the
    archive's start, ``origin`` in the file. ``size`` is the archive's."""

    def __init__(
        self,
        read_at: ReadAt,
        size: int,
        *,
        origin: int,
        end: EndRecord,
        limits: ListingLimits,
        mode: SalvageState,
        members: ZipMembers,
        collector: DiagnosticCollector,
        archive_name: str | None,
    ) -> None:
        self._read_at = read_at
        self._origin = origin
        self._end = end
        self._limits = limits
        self._mode = mode
        self._members = members
        self._collector = collector
        self._archive_name = archive_name
        self._read_file_at = file_read_at(read_at, origin)
        self._headers = LocalHeaderSalvage(mode, self._read_file_at, origin + size)

    def past_directory(
        self,
        entries: Sequence[CentralEntry | ArchiveMember | None],
        listed: array[int],
        past: _PastDamage | None,
        bounds: _DataBounds,
        *,
        damaged: bool,
    ) -> _FoundMembers:
        """Search the bytes no member of the directory, or found past its damage,
        accounts for (:meth:`_search`). ``damaged``: the default raises after this listing."""
        end = self._end
        claims: list[tuple[int, int]] = []
        unreadable: set[int] = set()
        # The entries' local headers that disagree with them, by offset; ``None`` for
        # one that agrees with some entry over it.
        copies: dict[int, FoundHeader | None] = {}
        for slot, entry in enumerate(entries):
            # A salvage listing has no member built by the walk.
            assert isinstance(entry, CentralEntry)
            claim = self._entry_claim(entry, slot, bounds)
            if claim.span is not None:
                claims.append(claim.span)
                offset = claim.span[0]
                if copies.get(offset, True) is not None:
                    copies[offset] = self._second_copy(entry, slot, claim)
            if not claim.reads:
                unreadable.add(slot)
        damaged = damaged or bool(unreadable)
        if past is not None:
            claims += self._walked_claims(past.walked)
            if past.cut is not None:
                unreadable.add(past.cut)
            first = len(past.offsets) - len(past.positions)
            unreadable.update(
                first + i
                for i, position in enumerate(past.positions)
                if position in past.walked.damaged_signatures
            )
        if entries or end.cd_size == 0:
            claims.append((end.cd_start, end.eocd_offset))
        # With no entry read, what the end record calls the directory may be members.
        claims.append(
            (end.eocd_offset, end.eocd_offset + EOCD_SIZE + end.comment_declared)
        )
        return self._search(
            claims,
            listed,
            unreadable,
            copies=[copy for copy in copies.values() if copy is not None],
            damaged=damaged,
        )

    def past_walk(self, walked: _WalkedMembers) -> _FoundMembers:
        """Search the bytes the members of a ZIP with no end record, and the part of a
        directory after them, do not account for (:meth:`_search`)."""
        claims = self._walked_claims(walked)
        members_end = walked.members_end
        size = self._headers.size - self._origin
        record, stopped = step_over_directory(self._read_at, size, members_end)
        if record is not None:
            stopped = record[0] + EOCD_SIZE + len(record[2])
        claims.append((members_end, stopped))
        unreadable = set(walked.damaged_signatures)
        if walked.cut is not None:
            unreadable.add(walked.cut)
        return self._search(claims, walked.offsets, unreadable, damaged=True)

    def _entry_claim(
        self, entry: CentralEntry, slot: int, bounds: _DataBounds
    ) -> _EntryClaim:
        """The bytes the directory's ``entry`` accounts for, whether a read gets past its
        local header, and where that header's own account of the data must end
        (``bound``). ``span`` is ``None`` when the entry points at no local header:
        whatever is there, no listed member reads it.

        Takes the header a read takes (``ZipReader._checked_local_header``): the one at
        the listed offset, or at the stored offset when that one confirms the entry and
        the listed one does not. Data the overlap guard refuses is not claimed: its
        size may be the damage."""
        end = self._end
        listed = entry.header_offset
        header = local_header_or_none(self._read_at, listed, end.cd_start)
        bound = bounds.end_after(listed, slot)
        fits = header is not None and (
            header.data_start + entry.compressed_size <= bound
        )
        if end.base and not (header is not None and fits and header.name == entry.name):
            stored = local_header_or_none(
                self._read_at, listed - end.base, end.cd_start
            )
            if stored is not None and _local_header_confirms(stored, entry):
                shifted_bound = _shifted_bound(bounds, listed, slot, end)
                if stored.data_start + entry.compressed_size <= shifted_bound:
                    header, listed, fits = stored, listed - end.base, True
                    bound = shifted_bound
        if header is None:
            return _EntryClaim()
        if not fits:
            return _EntryClaim((listed, header.data_start), False, bound)
        member_end = header.data_start + entry.compressed_size
        if (header.flags | entry.flags) & _ZIP_MASK_USE_DATA_DESCRIPTOR:
            member_end += descriptor_length(
                self._read_at,
                member_end,
                crc=entry.crc,
                compressed_size=entry.compressed_size,
                file_size=entry.file_size,
            )
        return _EntryClaim((listed, member_end), True, bound)

    def _second_copy(
        self, entry: CentralEntry, slot: int, claim: _EntryClaim
    ) -> FoundHeader | None:
        """The local header of ``entry`` as a member of its own, when it really
        disagrees with the directory; ``None`` when the two say the same.

        The directory decides the listed member, and either copy may be the damaged or
        the planted one, so salvage lists both. Not a disagreement: the same name in
        another encoding, separator or Unicode form; fields a writer left zero in one
        copy (the CRC-32 and sizes of a bit-3 local header, whose data descriptor is not
        compared); sizes that differ by a multiple of 2³²; a method other than WinZip
        AES, since a read already goes by the local one; and anything in a member both
        headers mark with
        strong encryption, which can mask the local one's fields."""
        assert claim.span is not None
        offset = claim.span[0]
        try:
            local = local_entry_at(self._read_at, slot, offset)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            return None
        header = local.header
        local_encryption = HeaderEncryption.of(header)
        encryption = HeaderEncryption.of(entry)
        if local_encryption.strong and encryption.strong:
            return None
        differs: list[str] = []
        if header.name and header.name != entry.name:
            texts = {
                unicodedata.normalize(
                    "NFC", self._members.decode_name(copy).text.replace("\\", "/")
                )
                for copy in (_central_from_local(local), entry)
            }
            if len(texts) > 1:
                differs.append("name")
        descriptor: DataDescriptor | None = None
        if local.deferred:
            descriptor = DataDescriptor(
                entry.crc,
                entry.compressed_size,
                entry.file_size,
                length=0,
                measured=entry.compressed_size,
            )
        else:
            if header.crc and entry.crc and header.crc != entry.crc:
                differs.append("CRC-32")
            # A writer that never went back to fill its local header left them zero.
            if (header.crc or header.compressed_size or header.file_size) and (
                (header.compressed_size - entry.compressed_size) % OFFSET_WRAP
                or (header.file_size - entry.file_size) % OFFSET_WRAP
            ):
                differs.append("sizes")
        if local_encryption.differs_from(encryption):
            differs.append("encryption")
        if not differs:
            return None
        return FoundHeader(
            offset, True, "", descriptor, False, claim.bound, tuple(differs)
        )

    def _walked_claims(self, walked: _WalkedMembers) -> list[tuple[int, int]]:
        """The bytes the members the walk passed take. The walk steps by the sizes the
        local headers state, and each next header confirms the one before, so only
        the last member needs a check of its own: a damaged size there may have
        stepped over members. Its data, and that of the member the walk could not get
        past, is claimed only once checked."""
        offsets = walked.offsets
        claims: list[tuple[int, int]] = []
        whole = len(offsets) if walked.cut is None else walked.cut
        if walked.cut is not None:
            entry = local_entry_at(self._read_at, 0, offsets[walked.cut])
            claims.append((entry.offset, entry.header.data_start))
        if whole:
            origin = self._origin
            entry = local_entry_at(
                self._read_file_at,
                0,
                origin + offsets[whole - 1],
                damaged_signature=whole - 1 in walked.damaged_signatures,
            )
            member_end = origin + walked.members_end
            confirmed = self._headers.confirms(entry, member_end, member_end)
            claims.append(
                (
                    offsets[0],
                    (member_end if confirmed else entry.header.data_start) - origin,
                )
            )
        return claims

    def _search(
        self,
        claims: list[tuple[int, int]],
        listed: array[int],
        unreadable: set[int],
        *,
        damaged: bool,
        copies: Sequence[FoundHeader] = (),
    ) -> _FoundMembers:
        """Search the bytes that ``claims`` leaves for members the default does not list.

        A member found is flagged ``MEMBER_FOUND_BY_SCAN`` when the archive is
        ``damaged``, and ``MEMBER_HIDDEN`` otherwise: ``damaged`` is that the default's
        listing raises, or an entry's local header cannot be read. ``unreadable`` holds
        the positions in ``listed`` of members that cannot be read
        (``_FoundMembers.replaces``). ``copies`` are the local headers that disagree
        with their directory entries (:meth:`_second_copy`): listed too, and counted
        against
        the limits first."""
        origin, salvage = self._origin, self._headers
        if self._read_at(0, 4) in _SEGMENT_MARKERS:
            claims.append((0, 4))
        gaps = [
            (origin + start, origin + end)
            for start, end in unclaimed(claims, salvage.size - origin)
        ]
        limits = self._limits
        max_members = limits.max_members
        room = None if max_members is None else max(0, max_members - len(listed))
        kept = salvage.admit(
            copies, self._read_at, max_found=room, max_text=limits.max_metadata_bytes
        )
        headers: list[FoundHeader] = []
        if salvage.stopped_by is None:
            headers = salvage.search(
                gaps,
                max_found=None if room is None else room - len(kept),
                max_text=limits.max_metadata_bytes,
            )
        stop: ResourceLimitError | None = None
        if salvage.stopped_by == "members":
            assert max_members is not None
            stop = _max_members_error(max_members, "ZIP salvage found")
        elif salvage.stopped_by == "text":
            stop = ResourceLimitError(
                f"Listing limit reached: max_metadata_bytes="
                f"{limits.max_metadata_bytes} (the ZIP local headers salvage found "
                f"hold {salvage.text} bytes of names and extra fields)"
            )
        self._mode.finish()
        for header in headers:
            header.offset -= origin
            if header.bound is not None:
                header.bound -= origin
        # The copies last: of several found under one name, the entry's own local header
        # is current (``_FoundMembers.replaces``).
        headers += kept
        return _FoundMembers(
            headers, len(listed), frozenset(unreadable), not damaged, stop
        )

    def member(self, found: _FoundMembers, member_id: int, index: int) -> ArchiveMember:
        """The member salvage found at position ``index``, built from its local header
        as ``ZipReader._iter_walked`` builds one, and recorded."""
        header = found.headers[index - found.first_index]
        member = self._members.from_local(
            local_entry_at(self._read_at, index, header.offset), index
        )
        descriptor = header.descriptor
        if descriptor is not None:
            set_deferred_fields(
                member,
                descriptor.crc,
                descriptor.compressed_size,
                descriptor.file_size,
            )
        if self._mode.repeat:
            return member
        offset = self._origin + header.offset
        code = (
            DiagnosticCode.MEMBER_HIDDEN
            if found.hidden
            else DiagnosticCode.MEMBER_FOUND_BY_SCAN
        )
        if header.differs:
            method = "second_copy"
            text = (
                f"is what the local header at offset {offset} says; the directory "
                "entry for the same data says otherwise "
                f"({', '.join(header.differs)}), so salvage lists both"
            )
        elif found.hidden:
            method = "unlisted_header"
            text = (
                "is not listed by the archive's directory; salvage found its local "
                f"header at offset {offset}: {header.how}"
            )
        else:
            method = "header_search"
            text = (
                "was found by a salvage search past damage, which found its local "
                f"header at offset {offset}: {header.how}"
            )
        self._collector.emit(
            code=code,
            message=f"ZIP member {quoted(member.name)} {text}.",
            context=SalvageScanContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                format=ArchiveFormat.ZIP.display_name,
                method=method,
                offset=offset,
                confirmed=header.confirmed,
            ),
            member=member,
            logger=logger,
        )
        return member
