"""The decompression-bomb guards: the limits that stop a small archive from writing or
decoding far more data than it is worth.

Three users share one archive-wide ratio rule (:func:`archive_ratio_refusal`).
:class:`BombTracker` and :class:`MemberRatioCheck` also check a per-member ratio, each
with its own code:

- :class:`BombTracker`: the byte and entry-count limits one extraction enforces as it
  writes (``ExtractionLimits``), and the ratio it holds them to (``DecoderLimits``).
  The extraction coordinator builds one per call and counts every chunk through it
  before writing.
- :class:`DecodeRatioGuard`: the archive-wide ratio a compressed container's decode
  (a ``.tar.gz``) is held to in every use, listing included. The reader wraps the
  decoded stream in it.
- :class:`MemberRatioCheck`: the ratio member reads are held to outside extraction
  (``open()``, ``stream_members()``). The reader builds one per member stream, which
  drives it from its own reads and seeks (``ArchiveStreamImpl._hold_ratio``).
"""

from __future__ import annotations

import io
import math
import threading
from contextlib import suppress
from typing import TYPE_CHECKING, BinaryIO, cast

from archivey.config import (
    DecoderLimits,
    ExtractionLimits,
)
from archivey.exceptions import ArchiveyUsageError, ResourceLimitError
from archivey.internal.callback_scope import own_refusal
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
)
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.resume import ask_resume_offset, tell_expected_seek
from archivey.internal.streams.streamtools import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_cheap_size,
    decode_to,
    dropping_reads,
    hold_output,
    read_blocking,
    read_held_to_end,
    resolve_seek,
    source_byte_size,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.nesting import NestDraws
    from archivey.internal.streams.readahead import _ReadsAhead
    from archivey.types import ArchiveMember


# What every ratio refusal ends with: a file of zeros crosses the limit honestly.
RAISE_RATIO_HINT = (
    "; a file of zeros can be this small too, so for an archive you trust, raise "
    "DecoderLimits.max_ratio (None turns the check off)"
)


def archive_ratio_refusal(
    output: int,
    *,
    max_ratio: float | None,
    floor: int,
    live_floor: int,
    static_size: int | None,
    consumed: Callable[[], int | None] | None,
) -> str | None:
    """Why ``output`` decoded bytes break the archive-wide ratio, or ``None``.

    The rule extraction's archive-wide check and a compressed container's decode
    (:class:`DecodeRatioGuard`) share. The denominator is the archive's size when it is
    cheaply known (``static_size``), otherwise the compressed bytes read so far
    (``consumed``, asked only when needed). Nothing is judged before ``floor`` bytes of
    output, and the live denominator not before ``live_floor`` either: it is what has
    been read so far, so a blank run at the start of the source reads far above the
    ratio it will end at once the data after it arrives. Waiting for the live floor lets
    such a start pass as it does when the whole size is known; once a pipe is read to
    its end, ``consumed`` is that whole size and the two checks agree (codec-layer
    re-reads elsewhere only make it larger).
    """
    if max_ratio is None or output <= floor:
        return None
    if static_size and static_size > 0:
        if output / static_size > max_ratio:
            return (
                f"Archive-wide decompression ratio {output / static_size:.0f}:1 "
                f"exceeds limit max_ratio={max_ratio:.0f}:1"
            )
        return None
    if consumed is None or output <= live_floor:
        return None
    read = consumed()
    if read and read > 0 and output / read > max_ratio:
        return (
            f"Live decompression ratio {output / read:.0f}:1 exceeds limit "
            f"max_ratio={max_ratio:.0f}:1"
        )
    return None


def refuse_past_archive_ratio(
    total: int,
    *,
    limits: DecoderLimits,
    static_size: int | None,
    consumed: Callable[[], int | None] | None,
    counted: str,
    member_name: str | None = None,
    owner: object | None,
) -> None:
    """Raise :class:`AlwaysStopResourceLimitError` when ``total`` decoded bytes break
    the archive-wide ratio (:func:`archive_ratio_refusal`, with ``limits``' fields),
    stamped with ``owner``, the reader's refusal stamp
    (``NestDraws.refusal_stamp``, ``callback_scope.own_refusal``).

    ``counted`` says what ``total`` counts, for the message. One place for the step the
    archive-wide guards share: a compressed container's decode, member reads, and a
    link read judged at its size (``BaseArchiveReader._hold_to_ratio``).
    """
    refusal = archive_ratio_refusal(
        total,
        max_ratio=limits.max_ratio,
        floor=limits.ratio_activation_threshold,
        live_floor=limits.live_ratio_activation_threshold,
        static_size=static_size,
        consumed=consumed,
    )
    if refusal is not None:
        raise own_refusal(
            AlwaysStopResourceLimitError(
                f"{refusal} ({total} bytes of {counted}){RAISE_RATIO_HINT}",
                member_name=member_name,
            ),
            owner,
        )


class AlwaysStopResourceLimitError(ResourceLimitError):
    """A cumulative/global bomb guard: halts extraction even under ``OnProblem.CONTINUE``.

    A subclass of ``ResourceLimitError`` so callers catching that type (or
    ``ArchiveyError``) still catch it; the coordinator uses the type to distinguish it
    from a *skippable* per-member ratio failure.
    """


class BombTracker:
    """Cumulative byte / per-member ratio / archive-wide ratio / entry-count guards.

    Constructed once per extraction call. ``start_member()`` is called (with the
    **original** member) before each member; ``count()`` is called with each chunk
    written.
    """

    def __init__(
        self,
        max_bytes: int | None,
        max_ratio: float | None,
        # The defaults come from the limit classes, the one place the limits are set.
        ratio_activation_threshold: int = DecoderLimits.ratio_activation_threshold,
        max_entries: int | None = ExtractionLimits.max_entries,
        *,
        source: BaseArchiveReader | None = None,
        live_ratio_activation_threshold: int = (
            DecoderLimits.live_ratio_activation_threshold
        ),
    ) -> None:
        self._max_bytes = max_bytes
        self._max_ratio = max_ratio
        self._ratio_floor = ratio_activation_threshold
        self._live_ratio_floor = live_ratio_activation_threshold
        # Archive-wide ratio denominators, taken from the reader so the coordinator just
        # hands over the source: the static outer compressed size when it is cheaply known
        # (captured once), otherwise a LIVE sample of the compressed bytes consumed from the
        # source (read fresh on each count(), since it grows as extraction proceeds).
        self._source = source
        self._compressed_source_size = (
            source.compressed_source_size if source is not None else None
        )
        # The reader's draws on its nest, which counts this extraction as one pass.
        self._nest = getattr(source, "_nest", None)
        # What its refusals are stamped with: the reader's refusal stamp
        # (``NestDraws.refusal_stamp``, ``own_refusal``).
        self._owner = None if self._nest is None else self._nest.refusal_stamp
        self._max_entries = max_entries
        self._entry_count = 0
        self._total_bytes = 0  # decoded output, cumulative across all members
        # Bytes copied from a file this run already wrote (the hardlink copy fallback).
        # They count toward the byte cap. The part copied at the filesystem's link-count
        # limit also counts toward the archive-wide ratio (``count_copy``).
        self._copied_bytes = 0
        self._link_limit_copied_bytes = 0
        self._member_bytes = 0  # output bytes for the current member
        self._member: ArchiveMember | None = None
        # Output of members a streaming pass wrote and then did not keep (see
        # ``refund``). Subtracted for the byte cap only.
        self._refunded_bytes = 0

    @property
    def total_bytes(self) -> int:
        """Every byte written to the destination, decoded or copied."""
        return self._total_bytes + self._copied_bytes

    @property
    def member_bytes(self) -> int:
        return self._member_bytes

    def start_member(self, member: ArchiveMember, *, entry: bool = True) -> None:
        """Start counting ``member``'s output, and count it toward the entry limit.

        The caller passes the original member, not a filter copy, so
        ``compressed_size`` and any late-bound fields are accurate. The entry-count
        guard, like the cumulative byte guard, halts even under ``OnProblem.CONTINUE``.
        ``entry=False`` counts the output only: a member that the overwrite policy can
        still keep out is counted as an entry once it is let in (``count_entry``), and
        the hard-link fill reads an excluded source into names whose links were counted
        as entries when they were placed.
        """
        self._member = member
        self._member_bytes = 0
        if entry:
            self.count_entry()

    def count_entry(self) -> None:
        """Count the entry the current member is about to make (``check_entry_room``)."""
        self.check_entry_room()
        self._entry_count += 1

    def count_folders(self, made: int) -> None:
        """Count ``made`` folders that a member's path needs and no member has made:
        each is an entry the extraction creates. Refused as a whole, before the first
        is made, when they do not all fit under ``max_entries`` (always-stop)."""
        if (
            self._max_entries is not None
            and self._entry_count + made > self._max_entries
        ):
            raise own_refusal(
                AlwaysStopResourceLimitError(
                    f"Entry-count limit reached: max_entries={self._max_entries} "
                    f"(would write {made} parent folders after "
                    f"{self._entry_count} entries)"
                ),
                self._owner,
            )
        self._entry_count += made

    @property
    def counts_entries(self) -> bool:
        """Whether ``max_entries`` is set, so a count of entries can refuse."""
        return self._max_entries is not None

    def check_entry_room(self, entries: int = 1, folders: int = 0) -> None:
        """Refuse past ``max_entries`` (always-stop), counting nothing: ``entries``
        more members (one, or none for a member counted already) and the ``folders``
        that its path needs made."""
        if self._max_entries is None:
            return
        if entries and self._entry_count >= self._max_entries:
            raise own_refusal(
                AlwaysStopResourceLimitError(
                    f"Entry-count limit reached: max_entries={self._max_entries} "
                    f"(would write entry {self._entry_count + 1})"
                ),
                self._owner,
            )
        if folders and self._entry_count + entries + folders > self._max_entries:
            raise own_refusal(
                AlwaysStopResourceLimitError(
                    f"Entry-count limit reached: max_entries={self._max_entries} "
                    f"(would write {folders} parent folders after "
                    f"{self._entry_count + entries} entries)"
                ),
                self._owner,
            )

    def refund(self, member_bytes: int, *, entry: bool = True) -> None:
        """Stop counting one member that a streaming pass wrote and then did not keep.

        A streaming pass takes back a member as superseded: random access never writes a
        shadowed duplicate, so it never counts one (``dev-docs/topics/extraction.md``:
        no bomb-limit counting for the skip). The entry is gone from the destination, so
        the entry count stops counting it (``entry=False`` leaves that count, for a
        refund of the bytes alone). Its bytes are gone too unless a hardlink made to it
        still holds them, so the caller passes ``member_bytes`` as 0 in that case and
        the byte cap keeps them. The archive-wide ratio counts them either way: those
        bytes were decoded, and a name repeated many times must not decode for free.
        ``total_bytes``, which progress reports, is not reduced: it counts what was
        written.
        """
        if entry:
            self._entry_count -= 1
        self._refunded_bytes += member_bytes

    def recount(self, member_bytes: int) -> None:
        """Count ``member_bytes`` toward the byte cap again after a ``refund`` of them:
        a hard link was made to the file, so they stay on disk. Raises like a write of
        them when they no longer fit."""
        self._check_cumulative_bytes(member_bytes)
        self._refunded_bytes -= member_bytes

    def check_recorded_size(self) -> None:
        """Refuse the current member before its data is read, when its recorded size
        is over the per-member ratio.

        Called once the member is about to be decoded, after every check that could
        still skip it, so a member that would not be decoded is never refused here.
        A member's output never passes its recorded size: the member stream refuses
        a byte past it (``CorruptionError``). So a member whose recorded size is over
        the per-member ratio is one ``count()`` would refuse after decoding past the
        activation threshold, and it is refused now instead, with the same skippable
        error. The one difference is a member whose data stops short of its recorded
        size: ``count()`` might never refuse it, and the read would fail as damaged
        instead. Both fail that member alone.

        The archive-wide ratios are left to ``count()``. Refusing early on the archive's
        recorded sizes would stop the whole run on a size nothing has verified, losing
        the intact members after a damaged one; and ``count()`` already stops at the
        chunk that crosses the archive-wide limit, so an early check would save little.
        ``count()`` still runs on every chunk.
        """
        member = self._member
        if self._max_ratio is None or member is None:
            return
        size = member.size
        compressed_size = member.compressed_size
        if size is None or not compressed_size or compressed_size <= 0:
            return
        if size > max(self._ratio_floor, self._max_ratio * compressed_size):
            raise own_refusal(
                ResourceLimitError(
                    f"Decompression ratio {size / compressed_size:.0f}:1 exceeds limit "
                    f"max_ratio={self._max_ratio:.0f}:1 (from recorded sizes: "
                    f"{size} bytes from {compressed_size} compressed)"
                    f"{RAISE_RATIO_HINT}",
                    member_name=member.name,
                ),
                self._owner,
            )

    def count(self, chunk_bytes: int) -> None:
        """Count a chunk that is about to be written; raise instead if it may not be."""
        self._check_cumulative_bytes(chunk_bytes)
        self._total_bytes += chunk_bytes
        self._member_bytes += chunk_bytes

        # Per-member ratio: activates on THIS member's output; a per-member failure
        # (skippable under OnProblem.CONTINUE).
        member = self._member
        compressed_size = member.compressed_size if member is not None else None
        if (
            self._max_ratio is not None
            and member is not None
            and self._member_bytes > self._ratio_floor
            and compressed_size
            and compressed_size > 0
        ):
            ratio = self._member_bytes / compressed_size
            if ratio > self._max_ratio:
                raise own_refusal(
                    ResourceLimitError(
                        f"Decompression ratio {ratio:.0f}:1 exceeds limit "
                        f"max_ratio={self._max_ratio:.0f}:1{RAISE_RATIO_HINT}",
                        member_name=member.name,
                    ),
                    self._owner,
                )
        self._check_archive_ratio()

    def count_copy(self, chunk_bytes: int, *, at_link_limit: bool) -> None:
        """Count bytes copied from a file this run already wrote, not decoded.

        A hard link that cannot be made writes a second full copy of content already
        on disk: across a device boundary, or past the filesystem's link-count limit.
        Those bytes land on the filesystem, so they count toward ``max_extracted_bytes``
        like any other write.

        A copy made at the link-count limit (``at_link_limit``) also counts toward the
        archive-wide ratio. The archive drives it: one that declares enough links to
        one member makes a copy per limit's worth of links, so a small archive could
        otherwise write far more than its size while staying under the byte cap, which
        is the case the ratio exists for. A cross-device copy does not: whether it
        happens depends on where the caller extracts to, not on the archive. Neither
        counts toward the per-member ratio, since a link member's compressed size says
        nothing about the copy's size.
        """
        self._check_cumulative_bytes(chunk_bytes)
        self._copied_bytes += chunk_bytes
        if at_link_limit:
            self._link_limit_copied_bytes += chunk_bytes
            self._check_archive_ratio()

    def _check_cumulative_bytes(self, chunk_bytes: int) -> None:
        """Cumulative byte guard (always-stop), checked before ``chunk_bytes`` is written.

        Both callers count a chunk before they write it, so a refused chunk never
        reaches the destination and is not counted. The message says what is on disk
        and what the refused write would have made it.
        """
        written = self.total_bytes - self._refunded_bytes
        would_be = written + chunk_bytes
        if self._max_bytes is not None and would_be > self._max_bytes:
            raise own_refusal(
                AlwaysStopResourceLimitError(
                    f"Extraction limit reached: max_extracted_bytes={self._max_bytes} "
                    f"(written {written} bytes; the next {chunk_bytes}-byte chunk would "
                    f"make {would_be})"
                ),
                self._owner,
            )

    def _check_archive_ratio(self) -> None:
        """Archive-wide ratio guard (always-stop), judged on the cumulative output.

        The denominator is the static outer compressed size when it is cheaply known,
        otherwise a live one: the compressed bytes consumed from the source so far,
        which works for a streaming or pipe source whose total size is unknown. Only one
        of the two is used, so the ratio is never counted twice.
        """
        # Decoded output plus the copies made at the link-count limit (``count_copy``).
        output = self._total_bytes + self._link_limit_copied_bytes
        # Says which part was not decoded, so a trip on a store-only archive with many
        # hard links is not read as a decompression bomb.
        copies = self._link_limit_copied_bytes
        detail = (
            f" ({self._total_bytes} bytes decoded, plus {copies} bytes copied for hard "
            f"links past the filesystem's link-count limit)"
            if copies
            else ""
        )
        source = self._source
        refusal = archive_ratio_refusal(
            output,
            max_ratio=self._max_ratio,
            floor=self._ratio_floor,
            live_floor=self._live_ratio_floor,
            static_size=self._compressed_source_size,
            consumed=(
                (lambda: source.compressed_bytes_consumed)
                if source is not None
                else None
            ),
        )
        if refusal is not None:
            raise own_refusal(
                AlwaysStopResourceLimitError(refusal + detail + RAISE_RATIO_HINT),
                self._owner,
            )
        if self._nest is not None:
            # This extraction's output is one pass over the archive: the nest ratio
            # counts the most any one pass decoded.
            self._nest.report_pass(output)


# How far a forward seek moves the decoder before the guard checks again. A codec
# serves a forward seek by decoding the gap, so one seek over a huge member would
# decode all of it before a check after the seek could refuse.
_GUARD_STEP = 1 << 20
# The most one decoder read asks for when the guard reads on to an end it does not know.
# The room can reach gigabytes, and a decoder may allocate what a read asks for before
# it reads: ``RawIOBase.read`` does, and under PyPy that buffer is real memory, not
# pages the kernel hands out as they are touched.
#
# One step, the most a ``DecompressorStream`` decoder call gives on a file
# (``_SEEKABLE_FEED_OUTPUT``). When one decoder call fills the step (a feed slice that
# decodes to 1 MiB or more, as on highly compressible data), the read comes back as the
# decoder's own bytes, and the join below is the only copy of the output. A larger step
# makes the decoder join several calls into it first, which copies the whole output a
# second time. On data that compresses less, the decoder still joins several calls
# into each step.
_READ_TO_END_STEP = _GUARD_STEP


def _archive_limit(
    limits: DecoderLimits,
    static_size: int | None,
    consumed: Callable[[], int | None] | None,
) -> float:
    """The most decoded bytes :func:`refuse_past_archive_ratio` never refuses."""
    if limits.max_ratio is None:
        return math.inf
    if static_size and static_size > 0:
        return max(limits.ratio_activation_threshold, limits.max_ratio * static_size)
    if consumed is not None:
        return max(
            limits.ratio_activation_threshold, limits.live_ratio_activation_threshold
        )
    return math.inf


# This module's reads of the decoder go through these two.
_OWN_READ_CODES = (read_blocking.__code__, read_held_to_end.__code__)


def _raised_inside(inner: object, error: BaseException) -> bool:
    """Whether ``error`` was raised while a method of ``inner`` that this module
    called was still running, so that the call returned nothing to this module.

    The traceback runs from the frame that caught the error to the one that raised
    it. Below this module's frames (and the ``read_blocking`` it calls) the next one
    must be a method of ``inner``. A signal handler written in Python adds a frame
    of its own wherever the interrupt landed, so a frame alone proves nothing; and
    an ``inner`` written in C has no frame, so it is never trusted: the answer errs
    towards ``False``, which only makes the caller refuse.
    """
    tb = error.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if code.co_filename != __file__ and code not in _OWN_READ_CODES:
            if not code.co_argcount:
                return False
            return tb.tb_frame.f_locals.get(code.co_varnames[0]) is inner
        tb = tb.tb_next
    return False


class _RatioCheck:
    """The reads and seeks of a decoded stream, refused once the furthest offset it has
    decoded breaks a ratio rule (:meth:`_judge`).

    Not a stream itself: :class:`DecodeRatioGuard` is one that runs these checks, and
    a member stream drives :class:`MemberRatioCheck` from its own reads and seeks, with
    no wrapper stream between them (``ArchiveStreamImpl._hold_ratio``).

    The measure is the furthest offset decoded, so a backward seek that decodes again
    costs nothing here. Near the limit, reads and seeks forward go to the decoder in
    steps of at most 1 MiB, a seek to the end included, so a refusal comes within a step
    of the limit, from the call that crosses it, whose bytes are withheld. Further from
    it, a read toward an end the check cannot see asks for at most 1 MiB per call
    (``_READ_TO_END_STEP``). A seek to the end moves a room at a time until a
    move stops at the end (:meth:`_find_end`).
    """

    # Whether the decoder's error after a whole step is held for the next call, on a
    # bounded read; a read to the end raises at once and keeps the steps (``_unread``).
    _holds_errors = True
    _inner: BinaryIO

    def _start_checks(self, *, max_ratio: float | None) -> None:
        self._max_ratio = max_ratio
        self._pos = 0  # over a decoder that has not started
        self._decoded = 0  # the furthest offset decoded
        # The decoder's error after a read that already returned bytes: raised by
        # the next read (a seek drops it), so the prefix a damaged stream decodes is not lost
        # (the hazard ReadAheadStream holds its error for).
        self._held: Exception | None = None
        # Bytes a read decoded and did not return, because a later step of it raised
        # and holding the error behind them was not allowed (the ``except`` in
        # ``read``): the next read returns them first. ``_pos`` is past them, the
        # caller is not.
        self._unread = b""
        # An interrupt stopped a read and the decoder could not say where it stood
        # (``_after_interrupt``). A seek that the decoder serves places it again.
        self._position_lost = False
        # The limit a read or a seek went over. Until the next seek every read raises it
        # again: the bytes of the refused read are gone, so a read that went on would
        # skip them, and after a seek the decoder may stand past its data.
        self._refused: KeptError | None = None
        # Where the caller stands after a refused read, whose bytes ``_pos`` is past.
        # Set only while ``_refused`` is.
        self._caller_at: int | None = None
        # The decoded length when known, so a read to the end inside the room stays
        # one read; a subclass sets it.
        self._size: int | None = None

    def try_get_size(self) -> int | None:
        """The inner stream's cheap size, as ``ArchiveStreamImpl.size`` asks it: a
        guard changes no bytes, so the decoded length is the decoder's."""
        return ask_cheap_size(self._inner)

    def _judge(self, position: int) -> None:
        """Raise if ``position`` decoded bytes break the rule; called as it grows."""
        raise NotImplementedError

    def _room(self) -> float:
        """How far past the current position one call may decode before a check.

        At least a step; more where no position before it can break the rule, so a
        large read takes few reads of the decoder (``math.inf``: the rest of it, in
        one). A read toward an end the guard cannot see still asks for at most
        ``_READ_TO_END_STEP`` per call (:meth:`_step`).
        """
        return _GUARD_STEP

    def _step(self, left: int) -> int:
        """The size of the next decoder read toward ``left`` bytes (``-1``: the end)."""
        room = self._room()
        if left < 0:
            size = self._size
            if room == math.inf or (size is not None and self._pos + room >= size):
                return -1
            return int(min(room, _READ_TO_END_STEP))
        return int(min(left, room, _READ_TO_END_STEP))

    def _check(self, position: int) -> None:
        """Judge ``position`` if it is past the furthest offset judged so far."""
        if position <= self._decoded or self._max_ratio is None:
            return
        # Recorded once judged: an offset refused stays unjudged, so a later read that
        # reaches it again (a new member stream over the shared decode) raises too.
        try:
            self._judge(position)
        except ResourceLimitError as e:
            self._refused = KeptError.of(e)
            raise
        self._decoded = position

    def _raise_held(self) -> None:
        if self._position_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped a read part "
                "way, and the stream cannot say how many bytes that read took. Open "
                "it again."
            )
        if self._refused is not None:
            self._refused.raise_again()
        if self._held is not None:
            err, self._held = self._held, None
            raise err

    def _after_failed_read(self, start: int, e: BaseException) -> None:
        """Say where the caller stands after a read from ``start`` raised ``e``."""
        if not isinstance(e, Exception):
            self._after_interrupt(e)
        elif self._refused is not None and self._caller_at is None:
            # Set already when ``read`` came here through ``_read_unread``: the nested
            # ``read`` set it, and ``_read_unread`` moved it back over the kept bytes.
            # This ``start`` is past them.
            self._caller_at = start

    def read(self, n: int = -1, /) -> bytes:
        self._raise_held()
        start = self._pos
        try:
            if self._unread:
                return self._read_unread(n)
            # The bound is at least a step, so a read of at most a step needs no
            # ``_room``.
            if n is not None and 0 <= n and (n <= _GUARD_STEP or n <= self._room()):
                data = read_blocking(self._inner, n)
                if data:  # an empty read past the end reached nothing
                    self._pos += len(data)
                    self._check(self._pos)
                return data
            if n is not None and n >= 0:
                return self._read_steps(n)
            return self._read_to_end()
        except BaseException as e:
            self._after_failed_read(start, e)
            raise

    def _read_to_end(self) -> bytes:
        """``read(-1)``: the steps, held back where the decoder may still find that
        its data ended before them (:func:`read_held_to_end`)."""
        held = False
        start = self._pos
        try:
            held = hold_output(self._inner, True)
            if not held:
                return self._read_steps(-1)
            data = read_held_to_end(self._inner, lambda: self._read_steps(-1))
            # One store, and nothing after it but the return: an interrupt before it
            # leaves a position past the end, which ``_after_interrupt`` takes from
            # the decoder.
            self._pos = start + len(data)
            return data
        except BaseException as e:
            if not isinstance(e, Exception):
                # An interrupt can land after the decoder was told to hold and
                # before ``read_held_to_end`` took over, or before ``held`` was
                # stored: its bytes are the caller's again.
                with suppress(Exception):
                    hold_output(self._inner, False)
            if held:
                # A report about the bytes past an earlier end can raise
                # (``STRICT``): the steps kept for the retry end there too.
                with suppress(Exception):
                    end = self._inner.tell()
                    if end < self._pos:
                        self._unread = self._unread[: max(0, end - start)]
                        self._pos = end
            raise

    def _read_steps(self, left: int) -> bytes:
        """``read(left)`` (``-1``: to the end) in judged steps."""
        parts: list[bytes] = []
        while left != 0:
            step = self._step(left)
            try:
                data = read_blocking(self._inner, step)
            except BaseException as e:
                # A stop from ``on_source_read`` raises from this read: it is the
                # caller's, not a decoder error that waits behind the bytes gathered
                # before it. Those bytes are dropped, and the position stays past
                # them, which is safe: every later read raises the stop again.
                if not parts or from_source_callback(e):
                    raise
                if (
                    self._holds_errors
                    and left >= 0
                    and isinstance(e, Exception)
                    and not from_callers_source(e)
                ):
                    self._held = e
                    break
                # A read to the end, whose caller expects every byte from this one
                # call (``readall()`` drops the bytes of a read the next one raises
                # after); a stream that raises from the call that meets the error;
                # an interrupt; the caller's source failing, which may not fail
                # again: raise now, and keep the bytes for the retry. The frame's
                # own references go first: the raise's traceback keeps the frame.
                self._unread = b"".join(parts)
                parts.clear()
                data = b""
                raise
            if not data:
                break
            parts.append(data)
            self._pos += len(data)
            self._check(self._pos)
            if step < 0:
                break
            if left > 0 and len(data) < step:
                # A full-count decoder's short read is its end; its error, if any,
                # comes from the next read, as when the call went to it whole. A read
                # to the end goes on to that read.
                break
            if left > 0:
                left -= len(data)
        return b"".join(parts)

    def _after_interrupt(self, interrupt: BaseException) -> None:
        """Count from where the decoder stands, after an interrupt (Ctrl-C) stopped a
        read. It can land between the decoder's read and the line that counts its
        bytes: the bytes are lost to the caller, and the position must still say
        where the next read starts. Bytes kept for a retry (``_unread``) sit right
        before the counted position, so they go when it moves."""
        try:
            position = self._inner.tell()
        except Exception:  # noqa: BLE001 - whatever the reason, the position is unknown
            # The decoder cannot say where it stands (a member of a pass over a pipe).
            # An interrupt raised while the decoder's own call was running gave this
            # layer no bytes, so the count is right, and what the decoder does next is
            # its own to answer (the TAR walk refuses). Any other may have landed after
            # the decoder returned bytes that were not counted yet: every later read
            # raises (``_raise_held``), as after any failed read of a pipe.
            if not _raised_inside(self._inner, interrupt):
                self._position_lost = True
            return
        if position != self._pos:
            self._pos = position
            self._unread = b""

    def _read_unread(self, n: int) -> bytes:
        """``read(n)`` that returns the bytes a failed read kept first (``_unread``),
        and keeps them, with any it reads after, if that read raises."""
        unread = self._unread
        if n is not None and 0 <= n <= len(unread):
            self._unread = unread[n:]
            return unread[:n]
        self._unread = b""
        before = self._pos
        try:
            more = self.read(-1 if n is None or n < 0 else n - len(unread))
        except BaseException:
            if self._pos - len(self._unread) == before:
                # The failed read kept every byte it took: the old ones go first.
                self._unread = unread + self._unread
            else:
                # It dropped bytes past them (a ratio refusal, a caller's stop),
                # which every later read raises again: the kept bytes no longer
                # sit right before the position, so they go too.
                self._unread = b""
                if self._caller_at is not None:
                    self._caller_at -= len(unread)
            raise
        return unread + more

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        # A seek drops the held error, as ReadAheadStream's does: it describes the
        # position the caller is leaving, and a rewind re-decodes from a resume point.
        # Unlike there, a refused seek drops it too; a decoder that has raised
        # raises again on the next read, and a limit the seek went over is kept here
        # (``_refused``).
        self._held = None
        refused, caller_at = self._refused, self._caller_at
        before, unread = self._pos, self._unread
        if whence == io.SEEK_CUR and (unread or caller_at is not None):
            # The decoder is past the kept or refused bytes, the caller is not.
            offset, whence = max(0, self.tell() + offset), io.SEEK_SET
        self._refused = None
        self._caller_at = None
        try:
            with dropping_reads(self._inner):
                position = self._seek_steps(offset, whence)
        except BaseException as e:
            if isinstance(e, ResourceLimitError):
                self._refused = KeptError.of(e)
            # It may have moved the decoder part of the way, which only the decoder
            # knows. The kept bytes are then behind it; a seek refused before moving
            # leaves them for the next read, except at a limit: reads raise
            # ``_refused`` until the next seek.
            with suppress(Exception):
                self._pos = self._inner.tell()
            if self._pos != before:
                self._unread = b""
            else:
                # It moved nothing, so the bytes a refused read took are still missing.
                self._refused = self._refused or refused
                self._caller_at = caller_at
            raise
        self._unread = b""
        self._position_lost = False  # the decoder placed itself
        return position

    def _seek_steps(self, offset: int, whence: int) -> int:
        """The seek. A gap that could reach past what the rules allow is decoded first, a
        room at a time, and each offset reached is judged.

        A decoder's seek can take any target and decode nothing before the next read,
        so the position it returns is not judged: only bytes that were decoded count.
        Up to :meth:`_limit` nothing could be refused, and the read after the seek
        judges what it reached.
        """
        if whence == io.SEEK_END:
            # Not from the recorded size: a member can decode past it, and the decoder
            # serves this seek by decoding to its real end in one call.
            if self._limit() != math.inf:
                self._decode_to(max(0, self._find_end() + offset))
            # Once the end is found, this costs the decoder nothing more.
            self._pos = self._inner.seek(offset, whence)
            return self._pos
        start = self._pos
        self._decode_to(resolve_seek(offset, whence, pos=start, end=self._find_end))
        if whence == io.SEEK_CUR:
            # The steps moved the decoder; what is left of the offset is from there.
            offset -= self._pos - start
        # As the caller asked for it: a target before 0 is the decoder's to answer.
        self._pos = self._inner.seek(offset, whence)
        return self._pos

    def _decode_to(self, target: int) -> None:
        """Decode forward to ``target`` or the end, judging each step, when a rule could
        refuse on the way."""
        if self._size is not None:
            # Past the member's end there is nothing to decode.
            target = min(target, self._size)
        while target > self._pos and target > max(self._decoded, self._limit()):
            if target - self._pos == 1:
                # A read tells the last byte from a target one past the end. Left to the
                # seek, a decoder that decodes there at once would decode it unjudged.
                if read_blocking(self._inner, 1):
                    self._pos += 1
                    self._check(self._pos)
                return
            # One short: ``decode_to`` may go one past what it is asked for.
            if not self._move_to(min(target - 1, self._pos + int(self._room()))):
                return

    def _move_to(self, step_to: int) -> bool:
        """Decode to ``step_to`` and judge the offset reached; ``False`` at the end."""
        try:
            self._pos = decode_to(self._inner, step_to)
        except BaseException:
            # What was decoded before the raise stays decoded.
            with suppress(Exception):
                self._pos = self._inner.tell()
            raise
        self._check(self._pos)
        return self._pos >= step_to

    def _find_end(self) -> int:
        """The decoded size: the decoder's cheap size, else found by decoding to the end
        a room at a time, since one call to the decoder would decode all of it."""
        size = source_byte_size(self._inner)
        if size is not None:
            return size
        if not self._inner.seekable():
            # Refused before the drain, not after decoding it all.
            raise io.UnsupportedOperation("seek")
        # The caller gets none of these bytes, so a decoder that learns only at the end
        # that its data ended earlier moves back there (:func:`read_held_to_end`).
        held = False
        try:
            held = hold_output(self._inner, True)
            # Called under a finite limit only.
            while self._move_to(
                self._pos + int(max(self._room(), self._limit() - self._pos))
            ):
                pass
        finally:
            hold_output(self._inner, False)
        if held:
            self._pos = self._inner.tell()
        return self._pos

    def _limit(self) -> float:
        """The furthest offset at which no rule can refuse, whatever was read."""
        return 0

    def tell(self, /) -> int:
        if self._caller_at is not None:
            return self._caller_at
        return self._pos - len(self._unread)

    def read_ahead(self, need: int, n: int, /) -> bytes:
        """The decoder's ``read_ahead`` (:class:`ReadAheadStream` with
        ``fill_arrived``): at least ``need`` bytes, up to ``n``, of what has arrived."""
        self._raise_held()
        if self._unread:
            # The kept bytes first; ``read(need)`` waits for no more than ``need``.
            return self._read_unread(min(max(need, len(self._unread)), n))
        start = self._pos
        try:
            data = cast("_ReadsAhead", self._inner).read_ahead(need, n)
            if data:
                self._pos += len(data)
                self._check(self._pos)
        except BaseException as e:
            self._after_failed_read(start, e)
            raise
        return data


class DecodeRatioGuard(_RatioCheck, DelegatingStream):
    """A compressed container's decoded stream (a ``.tar.gz``), refused once it has
    decoded past :attr:`~archivey.config.DecoderLimits.max_ratio` of the archive's size.

    Listing such an archive decodes all of it, member data included, before
    extraction counts a byte, so a few hundred bytes of bzip2 could keep ``members()``
    decoding for minutes. This refuses it while listing, reading or extracting, at
    the reader's ratio.

    With a ``tally``, the guard is one of several whose decoded bytes count toward one
    total, each under its own ``key`` (as member reads count, :class:`ReadRatioTally`):
    the rule judges the total, not this stream's bytes alone.

    ``open_stream()`` uses it too, for a bare compressed stream judged against the
    stream's size. That caller passes ``holds_errors=False``, so a single ``read()``
    raises the decoder's error rather than holding it for a later read, and
    ``counted="the stream decoded"`` for its message (see ``__init__``).
    """

    forwards_resume_offset = True
    # Changes no bytes and no positions: verification and resume offsets look
    # through, and so do a cheap size and seek cost (``source_byte_size``,
    # ``seek_is_expensive``), which are the decoder's.
    forwards_verification = True
    peel_for_source_size = True
    readinto_passthrough = False

    def __init__(
        self,
        inner: BinaryIO,
        *,
        limits: DecoderLimits,
        static_size: int | None,
        consumed: Callable[[], int | None] | None,
        tally: ReadRatioTally | None = None,
        key: int = 0,
        nest: NestDraws | None = None,
        holds_errors: bool = True,
        counted: str = "the archive decoded",
    ) -> None:
        DelegatingStream.__init__(self, inner)
        self._start_checks(max_ratio=limits.max_ratio)
        # A container's decode holds the decoder's error after a whole step for the
        # next call on a bounded read, so the members before the damage are not lost
        # with the step; a read to the end raises at once and keeps the steps. A
        # stream handed to the caller raises it from the call that meets it, as a
        # member stream does (MemberRatioCheck): a single ``read()`` must not return
        # damaged data without an error.
        self._holds_errors = holds_errors
        self._counted = counted
        self._limits = limits
        self._static_size = static_size
        self._consumed = consumed
        self._tally = tally
        self._key = key
        self._nest = nest
        # Decoded bytes the rule leaves out (:meth:`leave_out_padding`).
        self._padding = 0

    def leave_out_padding(self, nbytes: int) -> None:
        """Judge the decode without up to ``nbytes`` bytes of it from now on: a reader's
        bounded look at the padding past an archive's end. Zeros compress about 1000:1,
        so the padding of an intact archive could pass the ratio its members do not.
        A second call does not add to the first."""
        self._padding = max(self._padding, nbytes)

    def ahead_limit(self) -> float:
        """The offset a buffer over this stream may read ahead to with no refusal.
        Bytes past it are only for a caller that needs them, so that what is refused
        does not depend on how far a buffer reads."""
        limits = self._limits
        limit = self._limit()
        if not self._static_size and self._consumed is not None:
            # ``_limit`` is where the live rule starts; past it, what was read counts.
            consumed = self._consumed()
            if consumed and limits.max_ratio is not None:
                live = limits.max_ratio * consumed + self._padding
                if self._tally is not None:
                    live -= self._tally.others(self._key)
                limit = max(limit, live)
        return max(limit, self._decoded)

    # ``_RatioCheck`` is not a stream and knows nothing of ``closed``: the stream
    # refuses a closed call here, before the checks run. The ty ignore: ty reports
    # this ``read`` as an invalid override of a writable attribute; both bases define
    # ``read`` as a method with this signature, and pyright and Pyrefly accept it.
    @override
    def read(self, n: int = -1, /) -> bytes:  # ty: ignore[invalid-mutable-override]
        self._checkClosed()
        return super().read(n)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        return super().seek(offset, whence)

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        return super().tell()

    def expect_seek_to(self, offset: int) -> None:
        tell_expected_seek(self._inner, offset)

    @override
    def _move_to(self, step_to: int) -> bool:
        # Read, not ``decode_to``: when the source raises on the way, the position is
        # where the last read ended, and the caller goes on from there.
        if self._pos > self._decoded:
            # Where a seek pointed, not where the decoder is: maybe past the end.
            self._pos = self._inner.seek(self._decoded)
        while self._pos < step_to:
            data = read_blocking(self._inner, min(_GUARD_STEP, step_to - self._pos))
            if not data:
                return False
            self._pos += len(data)
            self._check(self._pos)
        return True

    @override
    def _limit(self) -> float:
        others = 0 if self._tally is None else self._tally.others(self._key)
        limit = _archive_limit(self._limits, self._static_size, self._consumed)
        return limit - others + self._padding

    @override
    def _judge(self, position: int) -> None:
        limits = self._limits
        position = max(0, position - self._padding)
        if self._tally is not None:
            position = self._tally.advance(self._key, position)
        refuse_past_archive_ratio(
            position,
            limits=limits,
            static_size=self._static_size,
            consumed=self._consumed,
            counted=self._counted,
            owner=None if self._nest is None else self._nest.refusal_stamp,
        )
        if self._nest is not None:
            self._nest.report_pass(position)


class ReadRatioTally:
    """The bytes a reader's member reads have decoded, for the archive-wide ratio.

    Each member the caller reads counts once, at the furthest offset any read of it
    reached, so reading a member again or seeking back in it adds nothing. A link the
    read follows, or a file copy, counts as its own member: N members that hand out one
    member's data count N times, as their output is N times those bytes. A member that
    gets no guard because its data is the archive stream's own bytes
    (``_hold_to_ratio``) counts at its recorded size instead, read or not, so the total
    can pass what was decoded but never what reading each member once hands out. The
    last member of a listing that ended on damage can record more bytes than it has: it
    is not counted, and loses what was counted for it (:meth:`forget`).
    Shared by every member stream of one reader, from any thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._furthest: dict[int, int] = {}
        self._total = 0

    def others(self, key: int) -> int:
        """The total, less member ``key``'s part of it. Read without the lock: it only
        sizes a step (``MemberRatioCheck._room``), and ``advance`` judges."""
        return self._total - self._furthest.get(key, 0)

    def advance(self, key: int, position: int) -> int:
        """Record that member ``key`` has reached ``position`` bytes (decoded, or its
        recorded size for an unguarded member); the new total."""
        with self._lock:
            before = self._furthest.get(key, 0)
            if position > before:
                self._furthest[key] = position
                self._total += position - before
            return self._total

    def try_advance(self, key: int, position: int, cap: float) -> int | None:
        """:meth:`advance`, only if the new total stays within ``cap``: judged and
        counted under one lock, so racing reads cannot both fit in the same room.
        ``None``, with nothing counted, when it does not."""
        with self._lock:
            before = self._furthest.get(key, 0)
            total = self._total + max(0, position - before)
            if total > cap:
                return None
            if position > before:
                self._furthest[key] = position
                self._total = total
            return total

    def forget(self, key: int) -> None:
        """Drop what member ``key`` counted at its recorded size, which turned out to
        be more than the archive may hold (``BaseArchiveReader._end_walk``). The total
        is then short by the bytes of it that a read returns: no more than the archive
        stream holds, which that stream's own guard has judged."""
        with self._lock:
            self._total -= self._furthest.pop(key, 0)

    def move(self, count: int, old: int, new: int) -> None:
        """Make ``count`` bytes counted as ``old``'s the first bytes of ``new``, which
        decodes the same ones again. The total stands. Nothing to move where no
        ratio is set, so nothing was counted."""
        with self._lock:
            counted = self._furthest.get(old, 0)
            count = min(count, counted)
            self._furthest[old] = counted - count
            self._furthest[new] = self._furthest.get(new, 0) + count


class MemberRatioCheck(_RatioCheck):
    """The reads and seeks of a member's decoded stream on ``open()`` or
    ``stream_members()``, held to :attr:`~archivey.config.DecoderLimits.max_ratio` as
    extraction holds what it writes.

    The member stream (``ArchiveStreamImpl``) drives it: its reads, seeks and its
    verifier's go through this check to the decoder, and every question about the
    data (proofs, resume offsets, size, seekability) goes to the decoder directly. It
    is not a stream, so building one per member costs no ``IOBase``.

    Two rules, the same two ``BombTracker`` applies on write. The member's own output
    against its recorded compressed size (where the archive records one) fails this
    member only: a plain :exc:`~archivey.exceptions.ResourceLimitError`, so a pass can
    go on to the next member. Where that size comes after the data, ``stored_size``
    gives what has been read of it. That is judged as a recorded size once it is all
    there, and until then only past ``live_ratio_activation_threshold``, as an archive
    of unknown size is. The output of all the reader's member reads together
    (:class:`ReadRatioTally`) against the archive's size raises
    ``AlwaysStopResourceLimitError``.

    The decoder's error raises from the call that meets it, as it would with no check
    in between: a ``read()`` of the whole member that reaches damage raises rather than
    returning the steps before it.
    """

    _holds_errors = False

    def __init__(
        self,
        *,
        limits: DecoderLimits,
        member: ArchiveMember,
        tally_key: int,
        member_name: str,
        tally: ReadRatioTally,
        static_size: int | None,
        consumed: Callable[[], int | None] | None,
        nest: NestDraws | None = None,
        stored_size: Callable[[], tuple[int, bool]] | None = None,
    ) -> None:
        # The decoder, set when the member stream opens it (``attach``). Every caller
        # attaches before the first read: ``_hold_ratio`` when the stream is already
        # open, ``_ensure_open`` otherwise.
        self._inner = cast("BinaryIO", None)
        self._start_checks(max_ratio=limits.max_ratio)
        self._limits = limits
        self._nest = nest
        # The member the caller asked for, which errors name.
        self._member_name = member_name
        self._compressed_size = member.compressed_size
        self._stored_size = stored_size
        # Bounds a seek's target (``_decode_to``): past it the decoder only notes the
        # position. The end itself is found from the decoder (``_find_end``), since a
        # member can decode past its recorded size.
        self._size = member.size
        # The member the caller asked for, which may be a link to ``member`` or a copy
        # of it: the tally counts each member read, not each member's data once.
        self._key = tally_key
        self._tally = tally
        self._static_size = static_size
        self._consumed = consumed
        # The furthest output each rule allows without a look (``_room``): the
        # member's own, and the archive-wide one, less what other members read.
        floor = limits.ratio_activation_threshold
        max_ratio = limits.max_ratio
        compressed_size = member.compressed_size
        self._member_safe: float = math.inf
        self._archive_safe = _archive_limit(limits, static_size, consumed)
        if max_ratio is not None and compressed_size and compressed_size > 0:
            self._member_safe = max(floor, max_ratio * compressed_size)

    def attach(self, inner: BinaryIO, *, at: int = 0) -> None:
        """Check the reads of ``inner``, the decoder the member stream opened, which has
        given ``at`` bytes already."""
        self._inner = inner
        self._pos = at

    def _member_rule(self) -> tuple[float, int | None]:
        """The most output the member's own rule never judges, and the compressed size
        it judges by."""
        if self._stored_size is None:
            return self._member_safe, self._compressed_size
        stored, complete = self._stored_size()
        limits = self._limits
        floor = limits.ratio_activation_threshold
        if not complete:
            floor = max(floor, limits.live_ratio_activation_threshold)
        assert limits.max_ratio is not None  # no check runs otherwise
        return max(floor, limits.max_ratio * stored), stored

    def close(self) -> None:
        inner = self._inner
        if inner is not None:  # else the member's open never got as far as ``attach``
            inner.close()

    def nearest_resume_offset(self, target: int) -> int | None:
        # Asked by the verifier as it plans a seek through this check.
        return ask_resume_offset(self._inner, target)

    @override
    def _room(self) -> float:
        # The first position either rule could refuse at, less the current one.
        return max(_GUARD_STEP, self._limit() - self._pos)

    @override
    def _limit(self) -> float:
        safe = self._member_safe
        if self._stored_size is not None and self._max_ratio is not None:
            safe, _ = self._member_rule()
        if self._archive_safe != math.inf:
            safe = min(safe, self._archive_safe - self._tally.others(self._key))
        return safe

    @override
    def _judge(self, position: int) -> None:
        limits = self._limits
        max_ratio = limits.max_ratio
        assert max_ratio is not None  # _check returns first otherwise
        unjudged, compressed_size = self._member_rule()
        if position > unjudged and compressed_size:
            ratio = position / compressed_size
            if ratio > max_ratio:
                raise own_refusal(
                    ResourceLimitError(
                        f"Decompression ratio {ratio:.0f}:1 exceeds limit "
                        f"max_ratio={max_ratio:.0f}:1{RAISE_RATIO_HINT}",
                        member_name=self._member_name,
                    ),
                    None if self._nest is None else self._nest.refusal_stamp,
                )
        # Raised above before the tally counts this call's output. That leaves at most
        # one step uncounted per refused member: every step before it was counted, and
        # ``_room`` keeps a step within reach of the first refusable position.
        total = self._tally.advance(self._key, position)
        refuse_past_archive_ratio(
            total,
            limits=limits,
            static_size=self._static_size,
            consumed=self._consumed,
            counted="member data read",
            member_name=self._member_name,
            owner=None if self._nest is None else self._nest.refusal_stamp,
        )
        if self._nest is not None:
            self._nest.report_pass(total)
