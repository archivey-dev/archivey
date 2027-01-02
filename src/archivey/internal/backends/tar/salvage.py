"""Salvage mode's walk of a TAR past damage (``ArchiveyConfig(salvage=...)``).

The ordinary walk is ``TarReader._walk_members``. Where it ends on damage,
:class:`TarSalvage` searches on for the next header that passes its checks, lists the
members from there, and searches again at the next damage. ``TarWalker`` does the
reading (``tar/parser.py``) and ``tar/search.py`` says what passes for a header.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyError, CorruptionError, ResourceLimitError
from archivey.internal.backends.tar.fields import BLOCKSIZE, MAX_OFFSET
from archivey.internal.backends.tar.parser import (
    SPARSE_ENTRY_BYTES,
    GlobalRecords,
    TarEnd,
    TarEndKind,
    TarEntry,
    TarWalker,
)
from archivey.internal.backends.tar.search import tar_header_search
from archivey.internal.backends.tar.walk_stream import SearchSpace
from archivey.internal.callback_scope import is_own_refusal
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.listing_limits import TEXT_ENTRY_BYTES, metadata_limit_error
from archivey.internal.logs import backends as backends_logger
from archivey.internal.salvage import noting_search_limit
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.segmented import SEGMENT_SPAN
from archivey.internal.unix_mode import special_file_type_from_tar_typeflag
from archivey.terminal import quoted
from archivey.types import ArchiveFormat, ArchiveMember

if TYPE_CHECKING:
    from archivey.internal.backends.tar.reader import TarReader

# What a salvage walk keeps per found header offset it holds for the second pass
# (``TarSalvage._note_found``): about what CPython keeps for an int in a set.
_FOUND_OFFSET_BYTES = 64


def _held_weight(entry: TarEntry) -> int:
    """At least the metadata the member typed from ``entry`` keeps
    (:func:`member_metadata_bytes`, and the sparse map ``_register_member`` adds):
    its name twice (the name and ``raw_name``), its link target, owner names, PAX
    records (``extra["tar.pax_headers"]``) and special file type, and its sparse
    map."""
    total = len(entry.name) + _text_weight(entry.name) + len(entry.typeflag)
    special = special_file_type_from_tar_typeflag(entry.typeflag)
    if special is not None:
        total += len(special)
    uname = entry.uname if entry.uname_pax is None else entry.uname_pax.value
    gname = entry.gname if entry.gname_pax is None else entry.gname_pax.value
    for raw in (entry.linkname, uname, gname):
        if raw:
            total += _text_weight(raw)
    for key, value in entry.pax.items():
        total += TEXT_ENTRY_BYTES + _text_weight(key) + _text_weight(value.value)
    if entry.sparse is not None:
        total += len(entry.sparse) * SPARSE_ENTRY_BYTES
    return total


def _text_weight(raw: bytes) -> int:
    """At least what the text decoded from ``raw`` weighs in the listing limits
    (``str_retained_bytes``). Valid UTF-8 is what the member keeps (a valid UTF-8
    name wins over ``encoding=``), so it weighs exactly that. Other bytes may
    decode to one character each, so they weigh the upper bound, four per byte."""
    if raw.isascii():
        return len(raw)
    try:
        return 4 * len(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return 4 * len(raw)


@dataclass(frozen=True)
class _Gap:
    """A range of a found member's data the first salvage pass read past without
    searching it (``TarSalvage._gaps``), and the PAX global records a search from its
    start uses (:meth:`TarSalvage._search_records`), which the second pass puts back
    before it searches there. The re-walk after the gap before it may end with
    other PAX global records (``TarSalvage._rewalk``)."""

    start: int
    stop: int
    records: GlobalRecords


@dataclass(frozen=True)
class _Found:
    """What :meth:`TarSalvage._check_found` decided for a member listed past the
    ordinary walk's end, for its ``MEMBER_FOUND_BY_SCAN`` record: where its chain
    starts, whether a search found it, what confirms it, and where the next search
    starts (``None``: the normal walk goes on)."""

    offset: int
    confirmed: bool
    unchecked: tuple[str, ...]
    how: str
    search_from: int | None
    searched: bool
    method: Literal["header_search", "stream_segment"] = "header_search"


@dataclass(frozen=True)
class _Held:
    """An entry a salvage pass holds until the second pass is done, with what
    :meth:`TarSalvage._check_found` decided for it. ``records`` are the PAX global
    records the first pass parsed its chain with, for the re-walk after a gap
    (:meth:`TarSalvage._rewalk`); ``None`` for an entry the second pass found."""

    entry: TarEntry
    found: _Found
    records: GlobalRecords | None


def _held_offset(item: _Held) -> int:
    return item.found.offset


class TarSalvage:
    """One walk's salvage mode: where the ordinary walk ended, and what the searches
    past it have found. A walk started over gets a new one. Only a random-access walk
    salvages, so the reads here take no handle guard (``TarReader._walk_guard``).

    ``TarReader`` walks as it does without salvage and hands over at the first damage:
    :meth:`begin` keeps the end that walk would stop on and searches on from it, and
    :meth:`walk` lists what is found, then ends in the error of that end (Q3).
    :meth:`first_entry` does the same for an archive damaged at its first header.

    A found chain is provisional until its member is confirmed: what it changes for
    the rest of the walk (the PAX global records) is kept as it stood before the search
    found it, put back when the next search starts (:meth:`_search_starts`), and
    dropped when the member is confirmed (:meth:`_confirm`). Every way a found member
    ends up unconfirmed (its chain makes no member, or the block after its data does not
    confirm it) leads to a next search, so that one point puts the state back on every
    path. A gap the first pass leaves is such a search, deferred: it keeps the state
    that search starts from (:meth:`_search_records`), and the second pass starts from
    it.

    The two-pass rule (design.md, "Notes from the TAR PR"): on a plain file or a
    codec stream the first pass reads the layer forward once, and ``_gaps`` holds, in
    order, the ranges of found members' data it read past without searching them,
    which the second pass searches (:meth:`_second_pass`).
    """

    def __init__(self, reader: TarReader, walker: TarWalker) -> None:
        assert not reader._streaming, "only a random-access walk salvages"
        self._reader = reader
        self._walker = walker
        self._mode = reader._salvage_mode
        self._tracker = reader._listing_tracker
        # The layer the search runs on: the archive's bytes, or the codec's decoded
        # stream for a compressed tar (``RegionSkippedContext.layer``).
        self._layer = reader._salvage_layer
        # Per later segment of a compressed stream, where its 512-byte blocks fall,
        # once a header there proves it.
        self._phases: dict[int, int] = {}
        if reader._segments is not None:
            walker.io.spaces = self.space_of

        # Where the ordinary walk ended, with the last member and the member count
        # there, and its own error when codec damage ended it (a damaged bzip2 block).
        self._default_end: TarEnd | None = None
        self._default_last: ArchiveMember | None = None
        self._default_count = 0
        self._default_error: ArchiveyError | None = None

        # The search. Where the chain of the entry about to be listed starts, when a
        # search found it.
        self._found_at: int | None = None
        # The global records from before the found chain the walk is on, until its
        # member is confirmed.
        self._provisional: GlobalRecords | None = None
        # Where the walk expected its next header when codec damage ended a segment
        # (``damaged_step``, ``_step``): past the lost bytes, in a segment whose decoded
        # start is known, the walk goes on there (``_segment_jump``).
        self._expected: int | None = None
        # The header the walk went on at after lost bytes, without a search, while the
        # chain it starts is walked: its members are flagged ``"stream_segment"``.
        self._jumped: int | None = None
        # ``max_search_bytes`` stopped a search.
        self._limit_reached = False
        # It stopped the search for the next segment in the codec's input: its stop is
        # no offset of the decoded stream, and every member listed lies before it.
        self._codec_limit = False

        # What the first pass leaves for the second.
        self._gaps: list[_Gap] = []
        # Where the chain of each member the first pass listed past the ordinary
        # walk's end starts, and every header its searches found past its first gap, a
        # chain that made no member included (``_note_found``).
        self._known: set[int] = set()
        # ``_known`` sorted, made once per walk: nothing adds to it after the first
        # pass (``_note_found`` returns inside a gap, and the re-walk does not search),
        # so every re-walk shares it.
        self._sorted_known: list[int] | None = None
        # The offsets ``_note_found`` charged, in order: what ``_drop_furthest`` can
        # drop.
        self._noted: list[int] = []
        # The first offset it dropped from ``_known``: a member whose data ends there
        # or past it can no longer be confirmed as in a listing without the limit.
        self._forgot_from: int | None = None
        # Where a step found the clean end, and where it can start in the zeros the
        # first pass read to the stream's end: the second pass confirms from them a
        # member whose data ends past the range it searches.
        self._clean_end: int | None = None
        self._clean_span: tuple[int, int] | None = None
        # The members the first pass lists after its first gap, held until the second
        # pass has searched the gaps, so the listing keeps archive order.
        self._held: list[_Held] = []
        # The listing limit's refusal of a held entry (``_hold_found``), raised once the
        # members before ``_cutoff``, in archive order, are listed.
        self._refused: ResourceLimitError | None = None
        self._cutoff: int | None = None

        # The second pass. The gap it is in, and, while the re-walk decides held entries
        # again (``_rewalk``), the offsets in ``_known``, sorted, where its look
        # through a member's claim stops.
        self._gap: tuple[int, int] | None = None
        self._stops: list[int] | None = None

    # What TarReader calls -----------------------------------------------------------

    @property
    def begun(self) -> bool:
        """Whether the ordinary walk has ended on damage."""
        return self._default_end is not None

    def first_entry(self) -> TarEntry | TarEnd:
        """The walk's first entry. A first header that does not parse is damage at the
        archive's start, such as a lost start (design decision 9): the search runs from
        there at once, so a file in which it finds no header fails at open as it does
        without salvage."""
        try:
            first = self._reader._step(self._walker)
        except CorruptionError as exc:
            # A damaged first unit of the codec (design §10): segment 1 holds no
            # header, and the walk goes on in the next segment.
            if from_source_callback(exc) or not self._codec_damage(exc):
                raise
            self._default_error = exc
            end = TarEnd(TarEndKind.REJECTED, 0, reason=str(exc))
            found = self.begin(end, None, 0)
            if found is None:
                raise
            return found
        if isinstance(first, TarEnd) and first.kind is TarEndKind.REJECTED:
            return self.begin(first, None, 0) or first
        return first

    def damaged_step(self, exc: CorruptionError) -> TarEnd | None:
        """The end of the ordinary walk when ``exc``, raised by its step, is codec
        damage that ends a segment of the compressed stream: the search from here meets
        it again and moves to the next segment (:meth:`_search`), where the walk may go
        on at the header it expected (:meth:`_segment_jump`). ``None`` for any other
        error, which is the ordinary walk's own."""
        if from_source_callback(exc) or not self._codec_damage(exc):
            return None
        self._default_error = exc
        self._expected = self._walker.position
        return TarEnd(TarEndKind.REJECTED, self._walker.position, reason=str(exc))

    def begin(
        self, end: TarEnd, last: ArchiveMember | None, count: int
    ) -> TarEntry | None:
        """The ordinary walk ended on ``end``, damage, after ``count`` members, the
        last of them ``last``: keep that, and search on. Return the first entry found
        past it, for :meth:`walk`."""
        assert end.kind is TarEndKind.REJECTED, "salvage starts at damage"
        self._default_end = end
        self._default_last = last
        self._default_count = count
        return self._search(end.offset)

    def walk(self, entry: TarEntry | TarEnd | None) -> Iterator[ArchiveMember]:
        """List ``entry``, the first one past the ordinary walk's end, and what the
        walk and the searches find after it. It always ends by raising: in the ordinary
        walk's error, whatever was found after it, or in a limit's."""
        reader, walker = self._reader, self._walker
        assert self._default_end is not None
        index = self._default_count
        while entry is not None:
            # A ResourceLimitError in the first pass while it holds members (a
            # listing limit on a held member or a found header's offset, or a
            # decoder's archive-wide ratio refusal) keeps the members before it in
            # archive order.
            try:
                if isinstance(entry, TarEnd):
                    start = self._search_start(entry)
                    if start is None:
                        break
                    entry = self._search(start)
                    continue
                reader._expect_member_at(entry.data_end)
                self._known.add(entry.header_offset)
                defer = bool(self._gaps)
                found = self._check_found(entry)
                if defer:
                    if not self._hold_found(entry, found):
                        # The listing limit: the second pass may still list members
                        # before this one, in the gaps.
                        break
                    self._held.append(_Held(entry, found, walker.chain_records))
                else:
                    yield self._list(entry, index, found)
                    index += 1
                if found.search_from is not None:
                    entry = self._search(found.search_from)
                else:
                    entry = self._step()
                # The step decoded through the member's data: its blocks may cover it.
                reader._refresh_member_levels()
            except ResourceLimitError as exc:
                # Only a refusal of archivey's own limits is recovered from: one out of
                # a callback, a logging handler or the caller's source leaves the read
                # here. It is recovered from while a gap before it is still to search,
                # whether or not a member is held yet.
                if not (self._held or self._gaps) or not is_own_refusal(
                    exc, reader._nest.refusal_stamp
                ):
                    raise
                self._first_pass_refused(exc)
                break
        for item in self._after_second_pass():
            self._tracker.release(item.entry)
            yield self._list(item.entry, index, item.found)
            index += 1
        if self._refused is not None:
            raise self._refused
        reader._refresh_member_levels()
        self._mode.finish()
        if self._default_error is not None:
            # Codec damage ended the ordinary walk: the pass ends in its error.
            raise noting_search_limit(self._mode, self._default_error)
        reader._verify_tar_eof(
            walker,
            self._default_end,
            last_member=self._default_last,
            member_count=self._default_count,
            past_damage=(
                "and salvage mode searched past it: the members it found are flagged "
                "with MEMBER_FOUND_BY_SCAN."
                + (
                    " SalvageLimits.max_search_bytes stopped the search, so nothing "
                    "after that point is listed."
                    if self._limit_reached
                    else ""
                )
            ),
        )
        raise AssertionError("a salvaged TAR walk ended without its error")

    def space_of(self, offset: int) -> SearchSpace:
        """The search space of ``offset`` (``WalkStream.spaces``): segment 1 is the
        decoded stream's own offsets. A later segment whose decoded start ``S`` is known
        (the xz index or the damaged block's stored sizes give it, design §4) counts in
        those offsets too: its space's origin is the segment's origin less ``S``, and
        its phase is the archive's own, proven (design §5). Any other later segment
        counts from its origin, and its phase is that of the header that started the
        chain the walk is on."""
        segments = self._reader._segments
        assert segments is not None
        number = segments.segment_at(offset)
        origin = segments.origin(number)
        if number == 1:
            return SearchSpace(end=origin + SEGMENT_SPAN)
        segment = segments.segment(number)
        assert segment is not None
        if segment.decoded_start is not None:
            return SearchSpace(
                origin - segment.decoded_start,
                number,
                0,
                known=True,
                end=origin + SEGMENT_SPAN,
            )
        return SearchSpace(
            origin,
            number,
            self._phases.get(number),
            known=False,
            end=origin + SEGMENT_SPAN,
        )

    # The walk and its searches ------------------------------------------------------

    def _list(self, entry: TarEntry, index: int, found: _Found) -> ArchiveMember:
        """The member of ``entry``, flagged, for its place ``index`` in the listing."""
        member = self._reader._to_member(entry, index)
        self._emit_found(member, index, found)
        return member

    def _step(self) -> TarEntry | TarEnd:
        """The walk's next entry. Damage inside a chain ends the chain as a header that
        does not parse ends it, so the search runs on from there."""
        try:
            with self._reader._translated_errors():
                return self._reader._step(self._walker)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            if self._codec_damage(exc):
                # As for the ordinary walk (``damaged_step``).
                self._expected = self._walker.position
            return TarEnd(TarEndKind.REJECTED, self._walker.position, reason=str(exc))

    def _read_member(self) -> TarEntry | None:
        """The entry of the chain where the walk stands, or ``None`` when it makes no
        member or damage ends it."""
        try:
            with self._reader._translated_errors():
                entry = self._reader._step(self._walker)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            return None
        return entry if isinstance(entry, TarEntry) else None

    def _search_starts(self) -> None:
        """Before a search: the found chain before it, if not confirmed, changed
        nothing that outlives it. Its member was not confirmed, so the PAX global
        records go back to where they stood before it."""
        before, self._provisional = self._provisional, None
        if before is not None:
            self._walker.globals = before
        self._jumped = None

    def _chain_found(self) -> None:
        """A search found a chain: what it changes is provisional from here."""
        self._provisional = self._walker.globals

    def _search_records(self) -> GlobalRecords:
        """The global records a search from here starts from: the ones before the
        pending found chain, whose member is not confirmed, or the walk's own."""
        if self._provisional is not None:
            return self._provisional
        return self._walker.globals

    def _confirm(self) -> None:
        """The found member is confirmed: what its chain changed stands."""
        self._provisional = None

    def _search_start(self, end: TarEnd) -> int | None:
        """Where a search starts after the walk ended on ``end``, or ``None`` when
        the walk is over.

        A header that does not parse starts one at its block (design decision 6). A
        zero block does only when it is no clean end: a nested tar's end marker, with
        the outer archive's members after it. Any end of the stream starts none.
        """
        if self._limit_reached:
            return None
        if end.kind is TarEndKind.REJECTED:
            return end.offset
        if end.kind is not TarEndKind.ZERO_BLOCK:
            return None
        try:
            with self._reader._translated_errors():
                clean = self._walker.zeros_to_end(end.offset + BLOCKSIZE)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            # Codec damage after the zero block: the search from it moves on to
            # the next segment.
            return end.offset if self._codec_damage(exc) else None
        if clean:
            self._clean_end = end.offset
            return None
        return end.offset

    def _search(
        self,
        start: int,
        *,
        end: int | None = None,
    ) -> TarEntry | None:
        """Search from ``start`` and parse what the search finds, as the walk parses
        any header. Return the first found member's entry, with
        ``_found_at`` set to where its chain starts, or ``None`` when the
        search finds no more.

        A found header whose chain does not make a member (it does not parse, or
        names data past the end) is passed over: the search goes on at the block
        after it, or at the next byte where the search runs at every byte. Each
        search first puts back what the found chain before it changed
        (:meth:`_search_starts`). Damage to a codec stream around the
        tar ends the search, as it ends the ordinary walk, except where the stream
        has segments (salvage step 6): in the first pass the search then goes on
        in the next segment, from its first byte (:meth:`_next_segment`).
        """
        # The header the walk expected when codec damage ended its segment, if this
        # search starts there: the next segment may go on at it.
        expected = self._expected if self._expected == start else None
        self._expected = None
        while True:
            self._search_starts()
            if end is not None and start >= end:
                return None
            self._forget_phase(start)
            try:
                with self._reader._translated_errors():
                    result = self._walker.salvage_search(
                        self._mode,
                        start,
                        layer=self._layer,
                        end=end,
                    )
            except CorruptionError as exc:
                if from_source_callback(exc):
                    raise
                if not self._codec_damage(exc):
                    return None
                origin = self._next_segment(exc, expected)
                if origin is None:
                    return None
                jumped = self._segment_jump(expected, origin, end)
                expected = None
                if jumped is not None:
                    return jumped
                start = origin
                continue
            if result.found is None:
                damage = self._walker.io.take_search_damage()
                if (
                    damage is not None
                    and not result.limit_reached
                    and self._codec_damage(damage)
                ):
                    # The segment ends on damage after the bytes searched.
                    origin = self._next_segment(damage, expected)
                    if origin is not None:
                        jumped = self._segment_jump(expected, origin, end)
                        expected = None
                        if jumped is not None:
                            return jumped
                        start = origin
                        continue
                self._limit_reached = self._limit_reached or result.limit_reached
                return None
            found = result.found
            self._note_found(found)
            self._chain_found()
            entry = self._read_member()
            if entry is not None:
                self._realign(found)
                self._found_at = found
                return entry
            start = found + self._walker.search_step(found)

    def _check_found(self, entry: TarEntry) -> _Found:
        """Decide what confirms a member listed past the ordinary walk's end, and
        where the next search starts (:class:`_Found`); :meth:`_emit_found` records
        it once the member has its place in the listing.

        Every such member is flagged (the add-only rule): one a search found, and one
        the normal walk reached after a confirmed found member. For a member a search
        found, the next search starts at the block after its header when nothing
        confirms it (design decision 6); ``None`` lets the normal walk go on. A
        member the normal walk reached is followed by the walk when the block at its
        claimed end confirms it. Otherwise it is searched inside, as a found member
        that nothing confirms: its size points past the archive's end, or the block
        at its claimed end is not a header.

        By the two-pass rule (design.md, "Notes from the TAR PR"), the first pass looks
        at the block after a found member's data by moving forward to it, whatever its
        size (a codec decodes, a plain file seeks to the hold before it). When that
        block does not confirm it, the search goes on from the first byte the walk's
        window still keeps, at most 4 MiB before the block, and the data before that is
        a gap for the second pass. The second pass does not decode past the gap it
        searches to look: a member whose data ends past the gap is confirmed when the
        first pass listed a member there or found the clean end there.
        """
        searched = self._found_at is not None
        found = self._found_at if searched else entry.header_offset
        assert found is not None
        self._found_at = None
        gap = self._gap
        try:
            with self._reader._translated_errors():
                looked = self._walker.salvage_confirms(
                    far_to=None if gap is None else gap[1],
                    keep=None if gap is None else entry.header.offset + BLOCKSIZE,
                    stops=self._stops,
                    budget=self._mode,
                    layer=self._layer,
                )
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            looked = False
        far = self._walker.looked_far
        # The second pass, past its gap and the hold: what the first pass listed
        # there answers. A member the walk reached that it does not confirm is
        # searched inside, since the walk cannot go on past the gap.
        known = looked is None
        if known:
            pos = self._walker.position
            span = self._clean_span
            looked = (
                pos in self._known
                or pos == self._clean_end
                or (span is not None and span[0] <= pos <= span[1])
            )
            forgot = self._forgot_from
            if not looked and forgot is not None and pos >= forgot:
                # A found offset there was dropped to make room (_drop_furthest):
                # without the limit it may have confirmed this member, so the listing
                # ends before it, in the limit's error.
                assert self._refused is not None
                raise self._refused
        confirmed = bool(looked)
        provisional = self._provisional
        # Whether a g header in the found chain changed the global records.
        global_in_chain = (
            searched
            and provisional is not None
            and self._walker.globals.records is not provisional.records
        )
        if confirmed and searched:
            self._confirm()
        # Otherwise the chain stays provisional: an unconfirmed member's next search
        # puts back what it changed.
        #
        # A member the walk reached whose size points past the archive's end, or
        # whose claimed end holds a block that is not a header: the walk cannot go
        # on from there, so the search goes inside its data, as for a found member
        # that nothing confirms (recall-first). A member inside the claim is then
        # listed, not lost behind it.
        reached = not searched and not confirmed
        beyond = reached and (known or self._walker.points_past_end())
        search_from: int | None = None
        unread = 0
        if not confirmed:
            # After the member's own header: its data is searched, and the chain
            # before it is not found again.
            after_header = entry.header.offset + BLOCKSIZE
            search_from = after_header
            if far:
                search_from = self._walker.search_floor(search_from)
                unread = search_from - after_header
                if gap is None and unread:
                    # A search deferred to the second pass: it starts from what a
                    # search from here would, without this chain if unconfirmed.
                    self._gaps.append(
                        _Gap(after_header, search_from, self._search_records())
                    )
        # Reached at the header the walk expected past a stream's lost bytes, at a
        # decoded offset the stream's structure gives, or by the walk on from that
        # member: its position is checked.
        at_jump = searched and self._jumped == found
        walked = self._jumped is not None
        unchecked: tuple[str, ...] = () if walked else ("position",)
        if searched and entry.header.offset == found and self._walker.found_name_full:
            unchecked += ("name",)
        if at_jump:
            how = (
                "the walk went on at the header it expected after the bytes the "
                "compressed stream lost, at the decoded offset the compressed "
                "stream's structure gives (its index or the damaged block's stored "
                "sizes)"
                + (
                    ", and the header after its data passes the same checks"
                    if confirmed
                    else "; nothing after its data confirms its size, so the search "
                    "goes on inside its data"
                )
            )
        elif reached:
            how = (
                "the walk reached it from a member the search found, and its size "
                + (
                    "points past the end of the archive"
                    if beyond
                    else "ends where no header passes the same checks"
                )
                + ", so the search goes on inside its data"
            )
        elif not searched:
            how = (
                "the walk reached it from a member it went on to past the bytes the "
                "compressed stream lost"
                if self._jumped is not None
                else "the walk reached it from a member the search found"
            ) + (
                ", and the header after its data passes the same checks"
                if confirmed
                else ""
            )
        elif confirmed:
            how = (
                "the header after its data passes the same checks, so its size is "
                "confirmed"
            )
        elif unread and gap is None:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside the last of its data that the walk still holds, and a "
                "second pass over the stream searches the rest"
            )
        elif unread:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside the last of its data that the walk still holds"
            )
        else:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside its data"
            )
        if searched and not confirmed and global_in_chain:
            how += (
                "; a global PAX header in its chain applies to it alone, "
                "because nothing confirms it"
            )
        return _Found(
            found,
            confirmed,
            unchecked,
            how,
            search_from,
            searched,
            "stream_segment" if walked else "header_search",
        )

    def _emit_found(self, member: ArchiveMember, index: int, found: _Found) -> None:
        """Record ``MEMBER_FOUND_BY_SCAN`` for ``member``, listed at ``index``."""
        # A repeat reader (an inner tar built again to reach member data) finds the
        # members the listing's reader found and flagged (``SalvageRequest.repeat``).
        if self._mode.repeat:
            return
        space = self._walker.io.space(found.offset)
        offset = found.offset - space.origin
        where = f"at offset {offset}"
        if space.segment is not None and space.known:
            where += (
                f" of the {self._layer} stream, in its segment "
                f"{space.segment} (the compressed stream's structure, its index or "
                "the damaged block's stored sizes, gives the size of the bytes lost "
                "before it)"
            )
        elif space.segment is not None:
            where += (
                f" of segment {space.segment} of the {self._layer} stream "
                "(counted from the segment's first byte: the size of the bytes lost "
                "before it is not known)"
            )
        self._reader._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_FOUND_BY_SCAN,
            message=(
                f"TAR member {quoted(member.name)} was "
                + (
                    "reached by salvage's walk"
                    if found.method == "stream_segment"
                    else "found by salvage's header search"
                )
                + f" {where}, past damage: {found.how}."
                + (
                    " Nothing says it belongs at this level of the archive (it may "
                    "be a member of an archive stored inside another member)."
                    if "position" in found.unchecked
                    else ""
                )
            ),
            context=SalvageScanContext(
                archive_name=self._reader._archive_name,
                member_name=member.name,
                member_id=index,
                format=ArchiveFormat.TAR.display_name,
                method=found.method,
                offset=offset,
                confirmed=found.confirmed,
                unchecked=found.unchecked,
                segment=space.segment,
                decoded_offset_known=space.known,
            ),
            member=member,
            logger=backends_logger,
        )

    # Stream segments (salvage step 6) -------------------------------------------------

    def _codec_damage(self, exc: BaseException) -> bool:
        """Whether ``exc`` is codec damage that ends a segment, to walk on from in the
        next one: in salvage mode's first pass over a segmented stream. The second
        pass searches only gaps inside segments, which codec damage ends as it ends a
        search on main."""
        segments = self._reader._segments
        return (
            segments is not None
            and self._gap is None
            and segments.failed(exc) is not None
        )

    def _next_segment(self, exc: BaseException, expected: int | None) -> int | None:
        """The origin of the segment after the one whose codec damage raised ``exc``,
        found by the codec's segment search and mounted on the walk's stream
        (:meth:`SalvageSegments.next_origin`); ``None`` when no unit passes before
        the input ends, or a limit stopped the search. Unless the segment's decoded
        start is known, its phase is not proven: the next search in it runs at every
        byte offset. The header the walk expected at ``expected`` can make a start that
        was only hinted known (:meth:`SalvageSegments.confirm_hint`)."""
        found = self._reader._salvage_segments
        assert found is not None
        origin = found.next_origin(exc)
        if origin is None and found.codec_limit:
            self._limit_reached = True
            self._codec_limit = True
        if origin is not None and expected is not None:
            found.confirm_hint(expected, origin, tar_header_search(), self._mode)
        return origin

    def _segment_jump(
        self,
        expected: int | None,
        origin: int,
        end: int | None,
    ) -> TarEntry | None:
        """The entry at the header the walk expected after codec damage
        (``expected``), read in the segment just mounted at ``origin``, when both
        that header's segment and this one count in the decoded stream's offsets and
        the header lies past the lost bytes (design §5, first row): the walk goes on
        there as the normal walk, without a search. ``None`` when it does not apply,
        or the header there makes no member: the search then runs from the
        segment's first byte, which covers the bytes before it. ``end`` bounds it as
        it bounds the search the jump stands in for."""
        if expected is None:
            return None
        before = self._walker.io.space(expected)
        space = self._walker.io.space(origin)
        if not (before.known and space.known):
            return None
        target = space.origin + (expected - before.origin)
        if target < origin or (space.end is not None and target >= space.end):
            return None
        if end is not None and target >= end:
            return None
        self._walker.resume_at(target)
        self._chain_found()
        entry = self._read_member()
        if entry is None:
            self._search_starts()
            return None
        self._note_found(target)
        self._found_at = target
        self._jumped = target
        return entry

    def _realign(self, found: int) -> None:
        """A header found where the walk's phase is not proven made a member: the
        chain it starts is walked at its phase (design §5, "a header found by an
        unaligned search"), until the walk falls back to a search
        (:meth:`_forget_phase`)."""
        space = self._walker.io.space(found)
        if space.segment is not None and space.phase is None:
            self._phases[space.segment] = (found - space.origin) % BLOCKSIZE

    def _forget_phase(self, start: int) -> None:
        """A search from ``start`` in a later segment runs at every byte offset
        again: the phase a found header proved holds only for its own chain. A tar
        stored in a member at an offset that is not a multiple of 512 makes a chain
        at its own phase, and the outer tar's headers after it are at another."""
        space = self._walker.io.space(start)
        if space.segment is not None:
            self._phases.pop(space.segment, None)

    def _search_position(self, at: int) -> int:
        """The search position of the space ``at`` is in, in the walk's offsets."""
        space = self._walker.io.space(at)
        return space.origin + self._mode.position(space.place(self._layer))

    def _limit_at(self) -> int | None:
        """Where ``max_search_bytes`` stopped a search, in the walk's offsets: nothing
        found at or past it is listed. ``None`` when it stopped none, or stopped the
        search for the next segment in the codec's input, past every member found."""
        state = self._mode
        if state.limit_at is None or self._codec_limit:
            return None
        segment = state.limit_segment
        if segment is None:
            return state.limit_at
        assert self._reader._segments is not None
        space = self.space_of(self._reader._segments.origin(segment))
        return space.origin + state.limit_at

    # The second pass, and what the first holds for it -----------------------------------

    def _after_second_pass(self) -> list[_Held]:
        """Run the second pass where the first left gaps, and return the members held
        for it and found by it, in archive order, up to where a limit stopped."""
        if self._gaps and not self._limit_reached:
            # Where the first pass's read reached the stream's end inside a search,
            # no step saw the clean end: the zeros it read there say where it is.
            self._clean_span = self._walker.clean_end_span()
            # What the first pass keeps past a header the second pass parses gives
            # way to it, furthest first, before the header's bytes are read: the
            # members first in archive order win.
            self._walker.make_room = self._make_room
            try:
                found = self._second_pass()
            finally:
                self._walker.make_room = None
            self._held += found
            self._held.sort(key=_held_offset)
        # Where the search stopped for max_search_bytes, which lists nothing after it,
        # or the listing limit holds nothing more from: a member the first pass found
        # past it is dropped.
        limit_at = self._limit_at()
        if limit_at is not None:
            self._cut_at(limit_at)
        cutoff = self._cutoff
        if cutoff is None:
            return self._held
        for item in self._held:
            if item.found.offset >= cutoff:
                self._tracker.release(item.entry)
        return [item for item in self._held if item.found.offset < cutoff]

    def _cut_at(self, offset: int) -> None:
        """Nothing from ``offset`` on is listed."""
        if self._cutoff is None or offset < self._cutoff:
            self._cutoff = offset

    def _note_found(self, found: int) -> None:
        """Keep the offset of a block the search found for the second pass.

        Such a block confirms a member whose data ends there, whether or not its chain
        makes a member, and the second pass answers from these past its gap. Only the
        first pass of a walk that has left a gap keeps them: the second pass asks only
        about positions past a gap's end. Each one is charged to ``max_metadata_bytes``
        (``_FOUND_OFFSET_BYTES``), so a flood of headers that make no member cannot grow
        memory the listing limits do not see."""
        if not self._gaps or self._gap is not None or found in self._known:
            return
        self._tracker.charge_walk(
            _FOUND_OFFSET_BYTES, "offsets of headers the salvage search found"
        )
        self._known.add(found)
        bisect.insort(self._noted, found)

    def _hold_entry(self, entry: TarEntry) -> None:
        """Charge an entry a salvage pass holds until the second pass is done to the
        listing limits, as one member and at least the metadata its member will keep
        (:func:`_held_weight`), so the walk's header budget counts it. Registration
        takes the charge off and counts the member itself."""
        self._tracker.hold(
            entry,
            _held_weight(entry),
            "held for the second salvage pass",
            name=entry.name.decode("utf-8", "replace"),
        )

    def _hold_found(
        self,
        entry: TarEntry,
        found: _Found,
    ) -> bool:
        """Hold ``entry`` (:meth:`_hold_entry`), found at ``found.offset``, for the
        listing after the second pass. Where the listing limits refuse it, the members
        first in archive order win, as in a one-pass listing: the entry of ``_held``, the
        first pass's, furthest in the archive past this one is dropped to make room, and
        nothing from its offset on is listed (``_cutoff``). ``False`` when
        nothing held lies past this entry, or it lies past the cutoff: it is not listed,
        and the walk searches no further. The listing raises the first refusal once the
        members before the cutoff are listed (``_refused``)."""
        offset = found.offset
        while self._cutoff is None or offset < self._cutoff:
            try:
                self._hold_entry(entry)
            except ResourceLimitError as exc:
                if not is_own_refusal(exc, self._reader._nest.refusal_stamp):
                    raise
                if self._refused is None:
                    self._refused = exc
                if self._drop_furthest(offset) is None:
                    break
                continue
            return True
        self._cut_at(offset)
        return False

    def _drop_furthest(self, past: int) -> int | None:
        """Drop what the first pass keeps for the listing furthest in the archive
        past offset ``past``, to make room for what lies before it: the members first in
        archive order win, as in a one-pass listing. That is the last held entry, or the
        last offset of a header its search found (``_note_found``), whichever lies
        further. Nothing from its offset on is listed (``_cutoff``), and the
        listing ends in the limit's error. Returns the bytes freed, or ``None`` when
        nothing lies past ``past``."""
        held_at = self._held[-1].found.offset if self._held else -1
        noted_at = self._noted[-1] if self._noted else -1
        at = max(held_at, noted_at)
        if at <= past:
            return None
        tracker = self._tracker
        before = tracker.metadata_bytes
        if held_at == at:
            tracker.release(self._held.pop().entry)
        else:
            self._noted.pop()
            tracker.release_walk(_FOUND_OFFSET_BYTES)
            self._known.discard(at)
            self._sorted_known = None
            self._forgot_from = (
                at if self._forgot_from is None else min(self._forgot_from, at)
            )
        self._cut_at(at)
        if self._refused is None:
            cap = self._reader._config.listing_limits.max_metadata_bytes
            assert cap is not None
            self._refused = metadata_limit_error(
                cap,
                f"what salvage held from offset {at} on gave way to earlier data",
                owner=self._reader._nest.refusal_stamp,
            )
        return before - tracker.metadata_bytes

    def _make_room(self, nbytes: int, at: int) -> int:
        """Free at least ``nbytes`` of what the listing retains for a header the
        second pass parses at offset ``at`` (:data:`MakeRoom`), dropping what the
        first pass keeps past it, furthest first (:meth:`_drop_furthest`). Returns
        the bytes freed, fewer when nothing more lies past ``at``: the header's
        parse is then refused, and nothing from it on is listed."""
        freed = 0
        while freed < nbytes:
            dropped = self._drop_furthest(at)
            if dropped is None:
                break
            freed += dropped
        return freed

    def _pass_refused(self, exc: ResourceLimitError, stood: int) -> None:
        """End a salvage pass at a ``ResourceLimitError`` that no hold made room
        for: keep the first refusal for the listing to raise, and list nothing from
        ``stood``, where the refusing pass stood (``_cutoff``)."""
        if self._refused is None:
            self._refused = exc
        self._cut_at(stood)

    def _first_pass_refused(self, exc: ResourceLimitError) -> None:
        """End the first pass at a ``ResourceLimitError`` while it holds members
        or has left a gap: a listing limit (a held member, a found header's offset,
        which can come before any member is held), or a decoder's archive-wide ratio
        refusal. The second pass still searches the gaps before it, and the listing
        lists what it can hold up to where the first pass's search had reached, then
        raises ``exc`` (:meth:`_hold_found`). After a decoder refusal the second pass
        stays bounded: it decodes only offsets the ratio guard already judged, and a
        read past the refused offset raises again. No ``revisiting`` block is open, so
        the position is the first pass's own."""
        stood = self._search_position(self._walker.position)
        if self._held:
            stood = max(stood, self._held[-1].found.offset + 1)
        self._pass_refused(exc, stood)

    def _second_pass(self) -> list[_Held]:
        """The second salvage pass of a random-access walk: search the gaps the first pass
        recorded (``_gaps``), in order, and return what it lists there.
        After each gap, the entries the first pass held after it (``_held``) are
        decided again when the gap held a PAX global header, or when a member found
        there ends where the one pass goes on (:meth:`_rewalk`).

        The walk goes back to the first gap once, which on a codec stream decodes
        again from a restart point, and reads forward from there: each search is bounded
        by its gap's end, and a member found in a gap is followed by the normal walk
        while that walk stays in the gap. So the layer decodes at most twice,
        whatever the member count. A search the second pass would need behind where
        it stands searches the window it keeps instead (``_check_found``); there is
        no third pass."""
        out: list[_Held] = []
        reached = 0
        # The records in force at the first pass's end, for the walk after this one.
        final = self._walker.globals
        # The records the re-walk after the last gap ended with, at this gap's start.
        rewalked: GlobalRecords | None = None
        gaps = self._gaps
        for number, gap in enumerate(gaps):
            at_start, rewalked = rewalked, None
            gap_stop = gap.stop
            if self._cutoff is not None and gap.start >= self._cutoff:
                # The listing limit lists nothing from here (_hold_found).
                break
            if gap_stop <= reached:
                continue
            if gap.start >= reached:
                # A global header the first pass read after this gap does not
                # apply to what the search finds in it. A walk that ran on into the
                # gap from the one before has the state in force already.
                self._walker.globals = gap.records if at_start is None else at_start
                self._provisional = None
            start = max(gap.start, reached)
            self._gap = (start, gap_stop)
            confirmed_end: int | None = None
            space = self._walker.io.space(start)
            try:
                with self._mode.revisiting(
                    space.place(self._layer),
                    start - space.origin,
                    gap_stop - space.origin,
                ):
                    # A refusal no hold made room for (a header bigger than the
                    # cap, say) ends the pass where it stood, read here before
                    # revisiting puts the first pass's position back.
                    try:
                        entry = self._search(start, end=gap_stop)
                        while entry is not None:
                            found = self._check_found(entry)
                            if not self._hold_found(entry, found):
                                break
                            out.append(_Held(entry, found, None))
                            confirmed_end = None
                            if found.search_from is None:
                                confirmed_end = self._walker.position
                            if found.search_from is not None:
                                entry = self._search(found.search_from, end=gap_stop)
                                continue
                            reached = max(reached, self._walker.position)
                            if self._walker.position >= gap_stop:
                                break
                            step = self._step()
                            if isinstance(step, TarEntry):
                                entry = step
                                continue
                            after = self._search_start(step)
                            if after is None:
                                break
                            entry = self._search(after, end=gap_stop)
                    except ResourceLimitError as exc:
                        if not is_own_refusal(exc, self._reader._nest.refusal_stamp):
                            raise
                        stood = max(
                            self._search_position(start),
                            out[-1].found.offset + 1 if out else start,
                        )
                        self._pass_refused(exc, stood)
            finally:
                self._gap = None
            if (
                self._limit_reached
                or self._refused is not None
                and (self._cutoff is not None and self._cutoff <= gap_stop)
            ):
                break
            in_force = self._walker.globals
            following = gaps[number + 1].start if number + 1 < len(gaps) else None
            # A member the second pass confirmed whose data ends past the gap: the
            # one-pass walk goes on there.
            reached_at = (
                confirmed_end
                if confirmed_end is not None and confirmed_end >= gap_stop
                else None
            )
            rewalked = self._rewalk(gap_stop, following, reached_at)
            self._walker.globals = in_force
        self._walker.globals = final
        return out

    def _rewalk(
        self,
        start: int,
        stop: int | None,
        reached_at: int | None,
    ) -> GlobalRecords | None:
        """Decide again the entries the first pass held from ``start``, a gap's end,
        to ``stop``, the next gap's start, as the one-pass walk decides them, now
        that the second pass has searched the gap; replace them in ``_held``, and
        return the PAX global records in force at the next gap's start, or ``None``
        when that gap's own (``_Gap.records``) stay right.

        Two things the first pass could not know change how the one-pass walk
        reads a held entry. A global header inside the gap reached only the second
        pass, so the held entries were parsed with older records (design.md, "the
        two-pass rule"). And a member the second pass confirmed ends where the one
        pass goes on (``reached_at``): the held entries before that end are inside
        its data and dropped, and the entry there is reached, not found by a
        search, so its chain is no longer provisional. Each entry decided again can
        change the next one the same way: its records, and whether it is confirmed
        and so reaches the next.

        Each entry is decided by :meth:`_check_found`, with its chain provisional
        when it was found (``_chain_found``), as in the first pass. The
        re-walk stops where the walk's state equals the first pass's (the same
        records, and the entry reached or found as there), and the first pass's
        entries stand from there. It reads forward from where the second pass
        stands, never back past what the window keeps, so the layer still decodes
        at most twice. A confirmed end past the next gap's start, a chain that no
        longer makes a member, or one behind what the walk's window keeps stops the
        re-walk; the first pass's entries from there keep its decisions. A chain the
        first pass passed over as noise, and a header it read as data inside a
        member that is now confirmed, are not looked at again, and no new gap is
        recorded.
        """
        # ``_held`` is in archive order: a bisection finds where the gap's held
        # entries start and end, so the re-walks look at each entry a bounded
        # number of times, not once per gap.
        index = bisect.bisect_left(self._held, start, key=_held_offset)
        end = len(self._held)
        if stop is not None:
            end = bisect.bisect_left(self._held, stop, lo=index, key=_held_offset)
        # Where the last confirmed member's data ends, while the walk goes on there.
        confirmed_end = reached_at
        changed = False
        try:
            while True:
                # Any parse below can drop held entries past it to make room for its
                # headers (_make_room), so the bound is read again before each step.
                end = min(end, len(self._held))
                if index >= end and confirmed_end is None:
                    break
                if confirmed_end is not None:
                    if stop is not None and confirmed_end > stop:
                        return None
                    # The held entries inside a confirmed member's data: the one pass
                    # never reads them as headers.
                    inside = next(
                        (
                            i
                            for i in range(index, end)
                            if self._held[i].found.offset >= confirmed_end
                        ),
                        end,
                    )
                    for item in self._held[index:inside]:
                        self._tracker.release(item.entry)
                    del self._held[index:inside]
                    end -= inside - index
                    if index == end or self._held[index].found.offset != confirmed_end:
                        # No held entry where the one pass goes on: the first pass
                        # passed a chain there over as noise, or read no header there.
                        # The one pass reaches it: a global header in it applies.
                        if not self._reread_reached_chain(confirmed_end):
                            return None
                        changed = True
                        confirmed_end = None
                        continue
                old = self._held[index]
                offset = old.found.offset
                reached = confirmed_end == offset
                records = self._walker.globals
                if old.records == records and reached != old.found.searched:
                    # The state the first pass read this entry in: its decisions
                    # stand from here.
                    return None
                if not self._walker.reread_at(offset):
                    return None
                if not reached:
                    self._found_at = offset
                    self._chain_found()
                # Pass 1 already recorded each damaged header this chain follows.
                followed = len(self._walker.followed)
                entry = self._read_member()
                del self._walker.followed[followed:]
                if entry is None or entry.data_offset != old.entry.data_offset:
                    self._found_at = None
                    self._search_starts()
                    return None
                self._gap = (start, MAX_OFFSET if stop is None else stop)
                # Outside every gap: the look past the member's claim stops only where
                # the first pass found a header.
                if self._sorted_known is None:
                    self._sorted_known = sorted(self._known)
                self._stops = self._sorted_known
                try:
                    found = self._check_found(entry)
                finally:
                    self._gap = None
                    self._stops = None
                changed = True
                self._tracker.release(old.entry)
                # The old entry keeps its slot while the new one is charged, so a
                # replacement moves no entry after it; an eviction pops only entries
                # past it.
                if not self._hold_found(entry, found):
                    del self._held[index]
                    return None
                self._held[index] = _Held(entry, found, records)
                index += 1
                if found.search_from is None:
                    self._confirm()
                    confirmed_end = entry.data_end
                else:
                    # Its chain was found and nothing confirms it: what it changed goes
                    # back, as at the search that follows it in the first pass. A
                    # member the walk reached keeps what its chain changed.
                    if found.searched:
                        self._search_starts()
                    confirmed_end = None
        except ResourceLimitError as exc:
            # A refusal no hold made room for, while the entry at ``index`` is
            # parsed again: nothing from it on is listed.
            if not is_own_refusal(exc, self._reader._nest.refusal_stamp):
                raise
            # A confirmed member's data ends where the walk stands, and the held
            # entries from there on lie past it. The cutoff is that end, even with
            # no held entry left, so the members the re-walk confirmed stay listed.
            if confirmed_end is not None:
                stood = confirmed_end
            else:
                stood = (
                    self._held[index].found.offset if index < len(self._held) else start
                )
            self._pass_refused(exc, stood)
            return None
        return self._walker.globals if changed else None

    def _reread_reached_chain(self, offset: int) -> bool:
        """Read the chain at ``offset``, where a confirmed member's data ends and the
        first pass listed nothing, as the one-pass walk reaches it (``_rewalk``):
        a global header in it applies to what follows, as in any reached chain,
        and the walk ends there, so the next entry is found by a search. ``False``
        when the window no longer keeps it, or when it makes a member the first
        pass did not list: the re-walk stops there."""
        if not self._walker.reread_at(offset):
            return False
        # Pass 1 already recorded each damaged header this chain follows.
        followed = len(self._walker.followed)
        entry = self._read_member()
        del self._walker.followed[followed:]
        return entry is None
