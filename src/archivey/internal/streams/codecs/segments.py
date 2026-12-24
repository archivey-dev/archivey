"""Salvage stream segments: decoding a compressed stream again past a unit that failed.

A **segment** is a run of a compressed stream's units (bzip2 blocks) that decode one
after the other with no lost bytes between them. An intact stream is one segment,
however many units it has; a stream splits only where a unit fails its check. Segment 1
is the stream as the default decodes it, unchanged (salvage is add-only). Where its
decode raises on damage, :func:`find_next_segment` looks for the next unit that passes,
and :func:`open_segment` reads the segment that starts there through a stream of its
own, whose offsets count from the segment's first byte.

**Finding the next segment** (design §2 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``). The search starts one
bit after the start of the unit that failed (``after_bit``, from
``DecompressorStream.damaged_unit_bit``). The codec's finder gives each position where a
unit header passes its check (for bzip2, the 48-bit block magic at any bit). Each
candidate is then **trial-decoded** to the end of its first unit: when the unit passes
its check, it starts the next segment; when it fails, the candidate claims nothing and
the search goes on after it, since an end computed from damaged data could step over a
real unit. The compressed bytes from the failed unit to the next segment are one
``ARCHIVE_REGION_SKIPPED`` with ``reason="undecodable"``, in the layer of the codec's
input; when no unit passes before the input ends, that record runs to the end.

**What it costs** (design §7). The codec's input is searched once per layer, forward
only: the search position of the input's layer is ``SalvageState``'s, so a second search
starts where the first one stopped. The bytes the finder examines and the input each
trial decode is fed count against ``SalvageLimits.max_search_bytes`` (the maintainer's
ruling on Open question 2). So a byte the finder examined counts again in each trial
that is fed it: a trial is fed 1 KiB first and twice as much each call after (64 KiB at
most), so one that fails in its first bytes charges little, and one that fails late
charges what it decoded. Before a trial builds a decoder, a pure check of the block
header (``_plausible_block``) refuses most false candidates. The work of the trials that
fail (each decoder built counts 4 KiB, or 64 KiB in a child process under
``process_isolation``) is bounded by four times the bytes the finder examined, plus 1
MiB, with ``max_search_bytes`` or without it: past that, the search ends with a
``search_limit`` record, so its cost stays linear in the input (DR-9). The trial's
output counts toward the listing's decoded bytes through ``draw``, the caller's tally: a
limit error there ends the search with that error, as any limit ends a listing. A trial
decodes a segment's first unit, which the segment's read decodes again: a decoder's
state cannot be kept or copied.

**Decoders** (design §11). Segments and trials use archivey's own decode of the codec
(bzip2 one block at a time), never an accelerator, which decodes a whole stream from
its start; ``process_isolation`` applies as for any decode.

**Codecs.** bzip2 (:data:`BZIP2_SEGMENTS`), xz (:data:`XZ_SEGMENTS`), gzip
(:mod:`.gzip_segments`: its members, those of BGZF and mgzip included), lzip
(:mod:`.lzip_segments`), zstd (:mod:`.zstd_segments`) and LZ4
(:mod:`.lz4_segments`). xz stores where its units
start: a codec that does (:class:`StructuredCodec`) is asked first for the unit after
the failed one (the xz index), and that unit is trial-decoded as a found candidate is;
when it fails, the jump is dropped and the search runs from the failed unit (design §2,
step 1). The same structure gives a segment's ``decoded_start`` (design §4): an index
whose CRC-32 passes and whose stream header lies where its sizes put it, or the failed
block's header sizes when they land on the segment found. A size no check covers is
never an offset.
"""

from __future__ import annotations

import io
import lzma
import struct
import zlib
from collections.abc import Callable, Hashable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, cast, runtime_checkable

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.overrides import override
from archivey.internal.salvage import ARCHIVE_LAYER, WINDOW_SIZE
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.base import CodecParams, StreamCodec
from archivey.internal.streams.codecs.bzip2_blocks import (
    BLOCK_MAGIC,
    MARKER_BITS,
    STREAM_HEADER,
    Bzip2BlockDecompressor,
    Bzip2BlockStart,
    OutputCallbackError,
    find_markers,
)
from archivey.internal.streams.codecs.framed_decoder import (
    BLOCKS_ONLY,
    BlockState,
    FramedDecoder,
)
from archivey.internal.streams.codecs.xz_decoder import (
    _XZ_STREAM_MAGIC,
    STREAM_HEADER_SIZE,
    IndexWalks,
    XzBlockStart,
    XzDecoder,
    _block_filters,
    _check_size,
    _decode_mbi,
    _index_end,
    _read_xz_index_backwards,
    _round_up_4,
    _XzBlockBounds,
    decode_one_block,
    filter_refusal,
    xz_filters_off,
)
from archivey.internal.streams.decompressor_stream import (
    Decoder,
    DecompressorStream,
    SeekPoint,
    release_decoder,
)
from archivey.internal.streams.streamtools.binaryio import resolve_seek
from archivey.internal.streams.streamtools.slice import SlicingStream
from archivey.types import BlockStart

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.salvage import SalvageState

__all__ = [
    "BZIP2_SEGMENTS",
    "XZ_SEGMENTS",
    "SegmentCodec",
    "StreamSegment",
    "StructuredCodec",
    "Trial",
    "find_next_segment",
    "open_segment",
    "segment_codec",
]

# The first window of a search; each later one doubles, up to ``WINDOW_SIZE``. Small,
# so a search that finds a unit in its first bytes scans little past it: a file of
# many tiny segments scans about each byte once, not one window per segment.
_FIRST_WINDOW = 1 << 10
# The input a trial decode is fed first, and the most one call is fed: each call
# after the first doubles it. A false candidate usually fails in its first bytes
# (``bz2`` refuses its tables), so a trial charges the search budget little for it.
TRIAL_FIRST_CHUNK = 1 << 10
# The read buffer of a segment's view of the codec input (``open_segment``).
READ_BUFFER = 8 << 10
TRIAL_CHUNK = 64 << 10
# The pure check of a block header (``_plausible_block``) reads this much first, and
# at most ``_HEADER_CHECK_MAX``.
_HEADER_CHECK_FIRST = 32
_HEADER_CHECK_MAX = 40 << 10
# The bound on the work of trials that fail (proof pass P1, DR-9): the bytes their
# header checks read, the input they are fed, and a share for each decoder built
# (``_DECODER_WORK`` in process, ``_ISOLATED_DECODER_WORK`` in a child process under
# ``process_isolation``, whose round trips cost about 60 ms a decoder) stay within
# ``_TRIAL_WORK_PER_BYTE`` times the bytes the finder examined or a structure step
# passed over with a failed trial, plus ``_TRIAL_WORK_ALLOWANCE`` (a damaged real block
# fed whole, before the finder walks its bytes). A trial that passes starts a segment:
# its input is a real block, which no later search reads again, and its output counts
# through ``draw``.
_DECODER_WORK = 4 << 10
_ISOLATED_DECODER_WORK = 64 << 10
_TRIAL_WORK_PER_BYTE = 4
_TRIAL_WORK_ALLOWANCE = 1 << 20
_TRIAL_WORK_CAUSE = (
    "the trial decodes of candidates that failed did more work than "
    f"{_TRIAL_WORK_PER_BYTE} times the bytes searched, plus "
    f"{_TRIAL_WORK_ALLOWANCE >> 20} MiB"
)


@dataclass(frozen=True)
class StreamSegment:
    """One segment of a damaged compressed stream, after segment 1 (the stream from
    its start, which the default decode reads).

    ``number``: 2 for the first segment after a gap, then 3, 4 and so on.
    ``compressed_start``: the byte of the codec's input that holds the segment's first
    bit. ``start``: the codec's token for a decode that starts there (for bzip2 a
    :class:`Bzip2BlockStart`), or ``None`` when the segment starts at a stream header
    and decodes as a stream from its start. ``decoded_start``: the offset of its first
    byte in the decoded stream, or ``None`` when the decoded size of the bytes lost
    before it is not known (always, for bzip2: block sizes are not stored).
    ``decoded_hint``: where sizes no check covers put that first byte, when
    ``decoded_start`` is ``None``. A container walk that finds the header it expected at
    the place the hint gives makes it the ``decoded_start`` (design §4); nothing else
    reads it. ``every_unit_checked``: each of its units in the stream it starts in
    carries a data check. ``sizes_stored``: its first unit stores its decoded size
    (where a later unit's size is needed, it is read from that unit's own header). A
    segment runs on into the streams after that one, which the search did not read:
    the flags say nothing of them, and the segment's ``CheckedSpans`` (its
    ``DecompressorStream.checked_spans``) cover only the output a check passed.
    ``trial_output``: the decoded bytes of its first unit, which the trial that found it
    decoded and a read of the segment decodes again."""

    number: int
    compressed_start: int
    start: Hashable
    decoded_start: int | None
    every_unit_checked: bool
    sizes_stored: bool
    trial_output: int
    decoded_hint: int | None = None


@dataclass(frozen=True)
class Trial:
    """How one trial decode ended. ``start`` is ``(compressed_start, token)`` of the
    segment the candidate starts, when its first unit passed; ``None`` when it did not.
    ``fed`` is the input it read. ``limit_reached``: the search budget ran out before
    the unit ended. ``work``: what it cost, for the bound on failed trials' work
    (``fed``, the bytes its header check read, and a share for each decoder built).
    ``output``: the decoded bytes of the unit that passed.
    ``failed``: where, inside the unit that failed, the part that failed starts, when a
    structure step found it (an LZ4 frame's block); the bytes before it decoded."""

    start: tuple[int, Hashable] | None
    fed: int
    limit_reached: bool = False
    work: int = 0
    output: int = 0
    failed: int | None = None


class SegmentCodec(Protocol):
    """What :func:`find_next_segment` and :func:`open_segment` need of a codec."""

    # The codec's name: the layer its decoded bytes are (``RegionSkippedContext``).
    name: str
    # The unit a region record names (``"bzip2 block"``).
    unit: str
    # The most bytes, from the byte a candidate starts in, its header check reads.
    header_bytes: int
    every_unit_checked: bool
    sizes_stored: bool

    def candidates(self, data: bytes, first_bit: int, end_bit: int) -> list[int]:
        """The bits of ``data`` in ``[first_bit, end_bit)``, in order, where a unit
        header passes the codec's check. Pure on bytes; ``data`` holds
        ``header_bytes - 1`` bytes past ``end_bit`` where the input has them."""
        ...

    def trial(
        self,
        read_at: Callable[[int, int], bytes],
        bit: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        input_end: int | None = None,
        memo: dict[str, Any] | None = None,
    ) -> Trial:
        """Decode the unit whose header is at input bit ``bit`` to its end, reading at
        most ``max_input`` bytes, and say whether it passes its check. Its output goes
        to ``draw`` as it is decoded, a unit that fails its check included.
        ``input_end``, when known, is where the input ends: the trial ends its input
        there without a read the budget would have to pay for. ``memo``: what the
        codec keeps for the input's layer across searches
        (``SalvageState.structures``); ``None`` keeps nothing."""
        ...

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
        stamp: Callable[[ArchiveyError], None] | None = None,
    ) -> BinaryIO:
        """The decoded bytes of ``segment``, from its first byte, read from the
        seekable codec input ``source``. ``repeat_verdict`` and ``stamp`` as for
        ``open_codec_stream``."""
        ...


@runtime_checkable
class StructuredCodec(SegmentCodec, Protocol):
    """A :class:`SegmentCodec` whose stream stores where its units start and what
    they decode to (the xz index, block header sizes): :func:`find_next_segment`
    asks it first, and asks it for the decoded offset of a segment it finds."""

    def jump(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
        charge: Callable[[int, int, int], bool],
        failed_output: int = 0,
        draw_again: Callable[[int], None] | None = None,
    ) -> tuple[Trial, int | None] | None:
        """The trial of the unit the stream's structure puts after the unit that
        failed at ``failed_byte``, and the decoded offset the structure gives it;
        ``None`` when the structure does not say. ``memo`` is kept for the input's
        layer across its searches (``SalvageState.structures``): the structure is
        read once there, not once per search. ``failed_output``: the bytes the failed
        unit handed out before it failed, as far as the caller knows (at least that
        many), for a unit made of smaller ones (an LZ4 frame's blocks).
        ``draw_again`` takes the place of ``draw`` for output the failed unit handed
        out before, which the step decodes again.

        A step that tries several units calls ``charge(work, start, end)`` after each
        that failed, before it builds the next decoder: the trial's ``work``, and where
        the unit it passed over starts and ends. ``False`` says the bound on failed
        trials' work is spent, and the step stops. The ``work`` of the trial it returns
        is what it has not charged."""
        ...

    def decoded_start(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int | None,
        found_start: int,
        token: Hashable,
        memo: dict[str, Any],
    ) -> int | None:
        """The decoded offset of a segment found at ``found_start`` by the search,
        when a field a check covers gives it (design §4); else ``None``."""
        ...

    def decoded_hint(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int,
        found_start: int,
        memo: dict[str, Any],
    ) -> int | None:
        """Where the sizes stored in the lost units put the decoded offset of a
        segment found at ``found_start``, when the units they frame run from
        ``failed_byte`` up to it exactly; ``None`` when they do not say. No check
        covers those sizes (:attr:`StreamSegment.decoded_hint`)."""
        ...

    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        """``(every_unit_checked, sizes_stored)`` for the segment starting there."""
        ...

    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """Whether the stream gives the decoded size of each unit that passes."""
        ...


def later_unit_damage(exc: UnsupportedFeatureError) -> CorruptionError:
    """``exc``, which a unit after a damaged one raised, as damage: a unit whose header
    was overwritten reads as one that asks for what archivey does not support, and the
    search goes on at the next unit either way."""
    damage = CorruptionError(exc.raw_message)
    damage.__cause__ = exc
    return damage


def find_next_segment(
    state: SalvageState,
    codec: SegmentCodec,
    read_at: Callable[[int, int], bytes],
    *,
    after_bit: int,
    number: int,
    layer: str = ARCHIVE_LAYER,
    volume_index: int | None = None,
    draw: Callable[[int], None] | None = None,
    config: StreamConfig | None = None,
    failed_decoded: int | None = None,
    failed_output: int = 0,
    draw_again: Callable[[int], None] | None = None,
) -> StreamSegment | None:
    """The next segment of the codec's input after the unit that failed at
    ``after_bit``, or ``None`` when no unit passes before the input ends or the
    search budget runs out (module docstring).

    ``read_at(offset, size)`` returns the codec's input from byte ``offset``: ``size``
    bytes, or fewer only where it ends. ``layer`` is the input's layer, the one the
    search position and the region records count in. ``after_bit`` is ``-1`` when the
    stream's start is lost: the search starts at bit 0, and the region record at byte
    0. ``number`` is the number the segment found gets. ``draw`` counts a trial's
    output toward the listing's decoded bytes and may raise a limit error, which this
    raises; ``draw_again`` (``draw`` when not given) counts output that the failed
    unit's reader counted before, decoded again. ``config`` gives the trial its
    decoder limits and process isolation.
    ``failed_output``: the bytes that unit handed out (:meth:`StructuredCodec.jump`).
    ``failed_decoded``: the offset in the decoded stream where the failed unit's
    output starts, when known (``DecompressorStream.damaged_unit_offset`` plus the
    failed segment's ``decoded_start``); a codec whose units store their sizes turns
    it into the next segment's ``decoded_start`` (design §4).

    A codec whose stream stores where its units start (:class:`StructuredCodec`:
    the xz index) is asked first where the unit after the failed one is: when the
    unit there passes its trial, it starts the segment, at the decoded offset the
    structure gives, and nothing is searched. When it fails, the jump is dropped and
    the search runs from the failed unit as for any codec (design §2, step 1).
    """
    from archivey.internal.config import StreamConfig

    config = config or StreamConfig()
    # Where the unit that failed starts; ``failed_byte`` moves on to the part of it that
    # failed, once a structure step finds it.
    unit_byte = failed_byte = max(0, after_bit) // 8
    # The search position is in whole bytes: the bits of a byte the position has
    # passed were examined. Bytes before it are not examined again (Q7).
    counted_to = max(failed_byte, state.position(layer, volume_index))
    cursor = max(after_bit + 1, 8 * counted_to)
    first_byte = cursor // 8
    counted_to = max(counted_to, first_byte)

    def limit(cause: str | None = None) -> None:
        state.limit_reached = True
        state.record_search_limit(
            layer=layer,
            started_at=failed_byte,
            examined_from=first_byte,
            stopped_at=counted_to,
            volume_index=volume_index,
            cause=cause,
        )

    # The end of what a structure step passed over with its failed trials, which counts
    # as examined once: the search that follows reads those bytes for headers.
    passed_to = 0

    def pay(to: int) -> bool:
        """Count the bytes up to ``to`` as examined, within the budget; ``False`` when
        the budget stops short of it."""
        nonlocal counted_to
        if to <= counted_to:
            return True
        left = state.remaining_bytes()
        reach = to if left is None else min(to, counted_to + left)
        state._examined(layer, counted_to, reach, volume_index)
        state.segment_scanned += max(0, reach - max(counted_to, passed_to))
        counted_to = reach
        return reach == to

    def skipped(end: int) -> None:
        if end > failed_byte:
            state.record_region(
                layer=layer,
                offset=failed_byte,
                length=end - failed_byte,
                volume_index=volume_index,
                undecodable=codec.unit,
            )

    def found(trial: Trial, decoded: int | None) -> StreamSegment:
        assert trial.start is not None
        compressed_start, token = trial.start
        skipped(compressed_start)
        if decoded is None and isinstance(codec, StructuredCodec) and after_bit >= 0:
            decoded = codec.decoded_start(
                read_at, unit_byte, failed_decoded, compressed_start, token, memo
            )
        checked, sizes = codec.every_unit_checked, codec.sizes_stored
        hint = None
        if isinstance(codec, StructuredCodec):
            if decoded is None and after_bit >= 0 and failed_decoded is not None:
                hint = codec.decoded_hint(
                    read_at, unit_byte, failed_decoded, compressed_start, memo
                )
            checked, sizes = codec.segment_flags(read_at, compressed_start, token)
        return StreamSegment(
            number=number,
            compressed_start=compressed_start,
            start=token,
            decoded_start=decoded,
            every_unit_checked=checked,
            sizes_stored=sizes,
            trial_output=trial.output,
            decoded_hint=hint,
        )

    def overworked() -> bool:
        """Whether failed trials cost more than the bytes searched allow."""
        allowed = _TRIAL_WORK_PER_BYTE * state.segment_scanned
        return state.trial_work > allowed + _TRIAL_WORK_ALLOWANCE

    spent = False

    def charge(work: int, start: int, end: int) -> bool:
        """Count a structure step's failed trial (:meth:`StructuredCodec.jump`)."""
        nonlocal spent, passed_to
        state.trial_work += work
        state.segment_scanned += max(0, end - max(start, passed_to))
        passed_to = max(passed_to, end)
        spent = overworked()
        return not spent

    memo = state.structures.setdefault((layer, volume_index), {})
    if state.limit_reached:
        return None
    if isinstance(codec, StructuredCodec) and after_bit >= 0:
        jumped = codec.jump(
            read_at,
            failed_byte,
            max_input=state.remaining_bytes(),
            draw=draw,
            config=config,
            memo=memo,
            charge=charge,
            failed_output=failed_output,
            draw_again=draw_again or draw,
        )
        if jumped is not None:
            trial, decoded = jumped
            state.spend(trial.fed)
            if trial.failed is not None:
                # What the failed unit gave whole before this one was read.
                failed_byte = trial.failed
                counted_to = max(counted_to, failed_byte)
                # Its first byte too: it may be the next unit's header, read as a part
                # of the failed one that lost bytes.
                cursor = max(cursor, 8 * failed_byte)
            if trial.start is not None:
                return found(trial, decoded)
            if trial.limit_reached:
                limit()
                return None
            if spent:
                limit(_TRIAL_WORK_CAUSE)
                return None
            state.trial_work += trial.work
    window = _FIRST_WINDOW
    while True:
        left = state.remaining_bytes()
        if left == 0:
            limit()
            return None
        byte0 = cursor // 8
        want = window if left is None else min(window, left)
        data = read_at(byte0, want + codec.header_bytes - 1)
        at_end = len(data) < want + codec.header_bytes - 1
        scan_end = byte0 + (len(data) if at_end else want)
        input_end = scan_end if at_end else None
        for rel in codec.candidates(data, cursor - 8 * byte0, 8 * (scan_end - byte0)):
            bit = 8 * byte0 + rel
            if not pay(bit // 8):
                limit()
                return None
            # A structure step's failed trials, charged before any byte was searched.
            if overworked():
                limit(_TRIAL_WORK_CAUSE)
                return None
            trial = codec.trial(
                read_at,
                bit,
                max_input=state.remaining_bytes(),
                draw=draw,
                config=config,
                input_end=input_end,
                memo=memo,
            )
            state.spend(trial.fed)
            if trial.start is not None:
                return found(trial, None)
            if trial.limit_reached:
                limit()
                return None
            state.trial_work += trial.work
            if overworked():
                limit(_TRIAL_WORK_CAUSE)
                return None
        if not pay(scan_end):
            limit()
            return None
        if at_end:
            skipped(scan_end)
            return None
        cursor = 8 * scan_end
        window = min(2 * window, WINDOW_SIZE)


def open_segment(
    codec: SegmentCodec,
    source: BinaryIO,
    segment: StreamSegment,
    config: StreamConfig,
    *,
    repeat_verdict: bool = True,
    stamp: Callable[[ArchiveyError], None] | None = None,
) -> BinaryIO:
    """Read ``segment`` of the seekable codec input ``source``: a stream whose offsets
    count from the segment's first byte, whose seek points are its unit starts, and
    whose read raises where the codec raises (design §1). ``repeat_verdict=False``, as
    for ``open_codec_stream``, raises each error as the decoder raises it: a container
    walk reads the segment only through views, and a repeated verdict would drop the
    prefix of a read that reaches the damage. ``stamp`` is called with each error the
    stream raises, as there."""
    return codec.open(
        source, segment, config, repeat_verdict=repeat_verdict, stamp=stamp
    )


def segment_stream(
    engine: Callable[[], BinaryIO],
    codec: StreamCodec,
    config: StreamConfig,
    *,
    repeat_verdict: bool,
    stamp: Callable[[ArchiveyError], None] | None,
) -> BinaryIO:
    """A segment's decoder as ``open_codec_stream`` wraps a codec's stream: the codec's
    errors come out as archivey's (``CorruptionError``, ``TruncatedError``)."""
    return ArchiveStreamImpl(
        engine,
        translate=codec.translate,
        stamp=stamp,
        lazy=False,
        seekable=True,
        rewind_warning=None,
        collector=config.collector,
        checks_content=codec.checks_content,
        repeat_verdict=repeat_verdict,
    )


def decoder_work(config: StreamConfig) -> int:
    """What building one trial decoder counts toward the bound on failed trials'
    work."""
    return _ISOLATED_DECODER_WORK if config.natives.isolated else _DECODER_WORK


class _Bzip2Segments:
    """bzip2's segments: blocks found by their 48-bit magic at any bit, checked by the
    block CRC, decoded behind a made-up stream header (``Bzip2BlockStart``)."""

    name = "bzip2"
    unit = "bzip2 block"
    # A marker starts at bit 0 to 7 of its byte and is 80 bits long.
    header_bytes = -(-(7 + MARKER_BITS) // 8)
    every_unit_checked = True
    sizes_stored = False

    def candidates(self, data: bytes, first_bit: int, end_bit: int) -> list[int]:
        return [
            bit
            for bit, magic, _crc in find_markers(data, first_bit, end_bit)
            if magic == BLOCK_MAGIC
        ]

    def trial(
        self,
        read_at: Callable[[int, int], bytes],
        bit: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        input_end: int | None = None,
        memo: dict[str, Any] | None = None,
    ) -> Trial:
        """Decode the block at ``bit``, once its header passes :func:`_plausible_block`
        (no decoder is built for one that does not). A block that follows a stream
        header (``BZh`` and a level digit, byte-aligned right before it) is tried
        first as a segment that starts at that header, which decodes as a stream from
        its start and checks its combined CRC. When that fails (a level digit damaged
        downward refuses the block as too long), and for any other block, the block
        decodes as level 9, which accepts every block size, and ends its stream
        unchecked (``Bzip2BlockStart.unchecked_end``)."""
        looked = 0

        def counted(offset: int, size: int) -> bytes:
            nonlocal looked
            data = read_at(offset, size)
            looked += len(data)
            return data

        output = 0

        def drawn(count: int) -> None:
            nonlocal output
            output += count
            if draw is not None:
                draw(count)

        if not _plausible_block(counted, bit):
            return Trial(None, 0, work=looked)
        byte = bit // 8
        head = read_at(byte - 4, 4) if bit % 8 == 0 and byte >= 4 else b""
        token = Bzip2BlockStart(bit % 8, 9, None, unchecked_end=True)
        tries: list[tuple[int, Bzip2BlockStart | None, BlockStart | None]] = []
        if len(head) == 4 and head[:3] == STREAM_HEADER and 0x31 <= head[3] <= 0x39:
            tries.append((byte - 4, None, None))
        tries.append((byte, token, BlockStart(0, 0, token)))
        fed = 0
        work = looked
        for start, start_token, restart in tries:
            room = None if max_input is None else max_input - fed
            output = 0
            passed, used, limit_reached = _decode_first_block(
                read_at,
                start,
                restart,
                room=room,
                draw=drawn,
                config=config,
                end=input_end,
            )
            fed += used
            work += used + decoder_work(config)
            if passed:
                return Trial((start, start_token), fed, work=work, output=output)
            if limit_reached:
                return Trial(None, fed, limit_reached=True, work=work)
        return Trial(None, fed, work=work)

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
        stamp: Callable[[ArchiveyError], None] | None = None,
    ) -> BinaryIO:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        codec = stream_codec(Codec.BZIP2)
        params = CodecParams()
        token = segment.start
        origin = None if token is None else SeekPoint(0, 0, BlockState(token))

        def new(restart: BlockStart | None) -> Bzip2BlockDecompressor:
            return Bzip2BlockDecompressor(
                config.natives.bz2_decompressor,
                memory_cap=config.decoder_limits.max_decoder_memory,
                restart=restart,
            )

        def make_decoder(point: SeekPoint, _inner: BinaryIO | None = None) -> Decoder:
            if (
                origin is not None
                and point.decompressed_offset == 0
                and point.state is None
            ):
                # The stream's origin is the segment's first block, not a stream
                # header.
                point = origin
            return SegmentDecoder(
                make_decoder,
                new,
                magic=codec.stream_start(params),
                # Its blocks are its seek points whatever the config asks: the
                # segment's stream is seekable (``open_segment``).
                index=BLOCKS_ONLY,
                start=point,
                restart_points=True,
                holds_back_errors=True,
            )

        def engine() -> BinaryIO:
            # A read buffer of a set size: a salvage walk keeps each segment's stream
            # open with the reader, and the default buffer (128 KiB from Python 3.15)
            # would be most of what it keeps. The decoder reads in larger slices,
            # past the buffer.
            raw = SlicingStream(source, segment.compressed_start)
            return DecompressorStream(
                io.BufferedReader(raw, buffer_size=READ_BUFFER),
                make_decoder=make_decoder,
                collector=config.collector,
                codec_name=codec.stream_name,
                report_trailing_data=config.report_trailing_data,
                refuse_input_after_end=config.refuse_input_after_end,
                owns_inner=True,
                source_origin=config.source_origin + segment.compressed_start,
            )

        return segment_stream(
            engine, codec, config, repeat_verdict=repeat_verdict, stamp=stamp
        )


class _ShortHeader(Exception):
    """The input ends, or the header check's read limit is reached, inside a block
    header."""


def _plausible_block(read_at: Callable[[int, int], bytes], bit: int) -> bool:
    """Whether the bzip2 block header whose marker starts at input bit ``bit`` passes
    the checks ``libbz2`` makes before it decodes the block's data: the start pointer
    within a level-9 block, at least one byte value in use, 2 to 6 Huffman tables, at
    least one selector, each selector naming a table, and each code length within 1
    to 20. Pure Python, on bytes: a candidate that fails builds no decoder (proof pass
    P1: a false block magic every few bytes would otherwise build one each). Reads at
    most ``_HEADER_CHECK_MAX`` bytes, more than a header the bzip2 encoder writes
    takes; a header longer than that, or cut by the input's end, fails."""
    byte = bit // 8
    buf = b""
    pos = bit % 8 + MARKER_BITS

    def take(count: int) -> int:
        nonlocal buf, pos
        end = pos + count
        need = (end + 7) // 8
        if need > len(buf):
            size = min(max(need, 2 * len(buf), _HEADER_CHECK_FIRST), _HEADER_CHECK_MAX)
            if need > size:
                raise _ShortHeader
            buf += read_at(byte + len(buf), size - len(buf))
            if need > len(buf):
                raise _ShortHeader
        value = int.from_bytes(buf[pos // 8 : need], "big") >> (8 * need - end)
        pos = end
        return value & ((1 << count) - 1)

    try:
        take(1)  # randomised
        if take(24) > 10 + 9 * 100_000:  # origPtr, as libbz2 checks it
            return False
        in_use = 0
        for _ in range(take(16).bit_count()):
            in_use += take(16).bit_count()
        if not in_use:
            return False
        groups = take(3)
        if not 2 <= groups <= 6:
            return False
        selectors = take(15)
        if not selectors:
            return False
        for _ in range(selectors):
            table = 0
            while take(1):
                table += 1
                if table >= groups:
                    return False
        for _ in range(groups):
            length = take(5)
            for _ in range(in_use + 2):
                while True:
                    if not 1 <= length <= 20:
                        return False
                    if not take(1):
                        break
                    length += -1 if take(1) else 1
    except _ShortHeader:
        return False
    return True


def _decode_first_block(
    read_at: Callable[[int, int], bytes],
    start: int,
    restart: BlockStart | None,
    *,
    room: int | None,
    draw: Callable[[int], None] | None,
    config: StreamConfig,
    end: int | None = None,
) -> tuple[bool, int, bool]:
    """Decode from input byte ``start`` (a stream header when ``restart`` is
    ``None``, else the block ``restart`` names) to the end of the first block, reading
    at most ``room`` bytes. Returns whether the block passed its CRC, the input fed,
    and whether ``room`` ran out first. The decoder's output goes to ``draw`` as
    ``bz2`` gives it, before its CRC is checked (a block that fails counts too).

    The input ends where a read returns short (``read_at`` returns fewer bytes only
    at the input's end) or at ``end``, when known: a final block whose end-of-stream
    marker is cut short is released only then, so the budget need not pay for a read
    past the last byte.

    Only the decoder's refusal of the data fails the block: ``OSError`` and
    ``EOFError`` from ``bz2``, and archivey's ``CorruptionError``. Any other error,
    ``MemoryError`` included, propagates as from the default decode (proof pass P2),
    and so do limit errors and errors from a caller's source. What ``draw`` raises
    propagates as that same exception, whatever its type (review C7)."""
    decomp = Bzip2BlockDecompressor(
        config.natives.bz2_decompressor,
        memory_cap=config.decoder_limits.max_decoder_memory,
        restart=restart,
        on_output=draw,
    )
    fed = 0
    chunk_size = TRIAL_FIRST_CHUNK
    ended = False
    try:
        while True:
            chunk = b""
            at_end = False
            if decomp.needs_input:
                if ended:
                    return False, fed, False
                ask = chunk_size if end is None else min(chunk_size, end - start - fed)
                if ask > 0 and room is not None and room - fed <= 0:
                    # The budget is spent. Where the input's end is not known, a
                    # read of one byte, not fed, tells whether it ends here: a final
                    # block whose end-of-stream marker is cut short is released only
                    # at the end (review K9).
                    if end is not None or read_at(start + fed, 1):
                        return False, fed, True
                    ask = 0
                    at_end = True
                if ask > 0:
                    if room is not None:
                        ask = min(ask, room - fed)
                    chunk = read_at(start + fed, ask)
                    chunk_size = min(2 * chunk_size, TRIAL_CHUNK)
                    fed += len(chunk)
                    at_end = len(chunk) < ask
                at_end = at_end or (end is not None and start + fed >= end)
            failed: Exception | None = None
            out = b""
            try:
                # One byte asked for: the call stops at the first block that passes,
                # and holds the rest of its output.
                out = decomp.decompress(chunk, 1)
            except OutputCallbackError as exc:
                # ``draw`` failed: its own exception, never a refusal of the data.
                # Raised below, outside this handler, so its cause and context stay
                # as ``draw`` left them (reviews K11, C8).
                failed = exc.error
            except ResourceLimitError:
                raise
            except (OSError, EOFError, CorruptionError) as exc:
                if from_source_callback(exc):
                    raise
                return False, fed, False
            if failed is not None:
                raise failed
            if out:
                # The first block passed its CRC (``draw`` was told its output).
                return True, fed, False
            if decomp.eof:
                return False, fed, False
            if at_end:
                decomp.end_input()
                ended = True
    finally:
        release_decoder(decomp)


class SegmentDecoder(FramedDecoder):
    """A :class:`FramedDecoder` whose restart at the stream's origin starts at the
    segment's first unit: a seek back to offset 0 builds it again through ``remake``,
    which maps the origin point to the segment's start."""

    def __init__(
        self, remake: Callable[[SeekPoint], Decoder], *args: Any, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._remake = remake

    @override
    def recreate(self, point: SeekPoint, inner: BinaryIO) -> Decoder:
        del inner
        return self._remake(point)


BZIP2_SEGMENTS: SegmentCodec = _Bzip2Segments()


# -- xz -----------------------------------------------------------------------------------

# The LZMA2 filter flags that end every block header liblzma writes or reads: filter ID
# 0x21, one property byte (the dictionary, at most 40).
_LZMA2_FLAGS = b"\x21\x01"
# The most bytes from a block header's start to its LZMA2 filter flags: the size byte,
# the flags, both sizes (nine bytes each at most) and up to three filters before LZMA2.
_XZ_FILTERS_REACH = 40
_XZ_CHECKS_TRIED = (lzma.CHECK_CRC64, lzma.CHECK_CRC32, lzma.CHECK_SHA256)


class _XzSegments:
    """xz's segments: blocks found by their header (anchored on the LZMA2 filter
    flags, at any byte, checked by the header's CRC-32) and stream headers, checked by
    the block's check and the sizes its header stores, decoded behind a synthetic
    stream header (:class:`XzBlockStart`). The index, when intact, is the structure
    step: it says where the block after the failed one starts and its decoded offset
    (design §3 and §4)."""

    name = "xz"
    unit = "xz block"
    # A header's CRC ends within 64 bytes of its start (``_XZ_FILTERS_REACH`` to the
    # filter flags, three bytes of them, padding, four bytes of CRC).
    header_bytes = 64
    every_unit_checked = True
    sizes_stored = False

    def candidates(self, data: bytes, first_bit: int, end_bit: int) -> list[int]:
        first = -(-first_bit // 8)
        end = -(-end_bit // 8)
        found: set[int] = set()
        at = data.find(_XZ_STREAM_MAGIC, first)
        while 0 <= at < end:
            if _stream_header_check(data[at : at + STREAM_HEADER_SIZE]) is not None:
                found.add(at)
            at = data.find(_XZ_STREAM_MAGIC, at + 1)
        at = data.find(_LZMA2_FLAGS, first + 2)
        while at >= 0 and at - 2 < end:
            if at + 2 < len(data) and data[at + 2] <= 40:
                for start in range(
                    max(first, at - _XZ_FILTERS_REACH), min(at - 1, end)
                ):
                    if _block_header_at(data, start, at) is not None:
                        found.add(start)
            at = data.find(_LZMA2_FLAGS, at + 1)
        return [8 * byte for byte in sorted(found)]

    def trial(
        self,
        read_at: Callable[[int, int], bytes],
        bit: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        input_end: int | None = None,
        memo: dict[str, Any] | None = None,
    ) -> Trial:
        # The layer's size, which ``input_end`` gives when the search window
        # reaches the end, is in the layer's memo (``layer_size``).
        del input_end
        return self._try(
            read_at,
            bit // 8,
            None,
            max_input=max_input,
            draw=draw,
            config=config,
            memo={} if memo is None else memo,
        )

    def _try(
        self,
        read_at: Callable[[int, int], bytes],
        start: int,
        check: int | None,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
    ) -> Trial:
        """Decode the unit at byte ``start`` (a stream header and its first block, or
        a block) to the end of its first block. ``check``: the check type the
        structure gives; else the order :func:`_xz_check_order` gives, each tried
        until one verifies (design §3, "xz check type").

        What the header check and the check-type evidence read counts in ``fed``, as
        the block's own input does, and stops at ``max_input``. A block whose stored
        size ends it past the input's end cannot pass: it fails as a candidate, and
        does not count against the search budget's limit. A block that runs a filter
        the format policy excludes raises the refusal a read of it raises, before any
        of it is decoded."""
        counted = CountedReads(read_at, max_input)
        try:
            walks = _index_walks(counted, memo)
            head: bytes | None = None
            block = start
            stream_check = _stream_header_check(counted(start, STREAM_HEADER_SIZE))
            if stream_check is not None:
                head = read_at(start, STREAM_HEADER_SIZE)
                block = start + STREAM_HEADER_SIZE
                check = stream_check
            parsed = _read_block_header(
                counted, block, xz_filters_off(config.excluded_methods)
            )
            if parsed is None:
                return Trial(None, counted.used, work=counted.used)
            header_size, compressed, _uncompressed = parsed
            if compressed is not None:
                data_end = block + header_size + compressed
            else:
                data_end = _lzma2_end(counted, block + header_size, max_input)
                if data_end is None:
                    return Trial(None, counted.used, work=counted.used)
            padded = data_end + (-(data_end - block) % 4)
            order = (
                [check]
                if check is not None
                else _xz_check_order(counted, padded, walks)
            )
        except ReadBudgetSpent:
            return Trial(None, counted.used, limit_reached=True, work=counted.used)
        fed = counted.used
        work = fed
        size = layer_size(counted, memo)
        for kind in order:
            if padded + _check_size(kind) > size:
                continue
            need = padded + _check_size(kind) - start
            if max_input is not None and fed + need > max_input:
                return Trial(None, fed, limit_reached=True, work=work)
            verdict, used, output = decode_one_block(
                read_at,
                block,
                data_end,
                kind,
                limits=config.decoder_limits,
                natives=config.natives,
                head=head,
                draw=draw,
            )
            fed += used
            work += used + decoder_work(config)
            if verdict == "pass":
                token = None if head is not None else XzBlockStart(kind, walks)
                return Trial((start, token), fed, work=work, output=output)
            if verdict == "data":
                break
        return Trial(None, fed, work=work)

    def jump(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
        charge: Callable[[int, int, int], bool],
        failed_output: int = 0,
        draw_again: Callable[[int], None] | None = None,
    ) -> tuple[Trial, int | None] | None:
        # The index walk reads the input's end once per layer; it counts as searched
        # and stops at the budget, as a trial's reads do.
        counted = CountedReads(read_at, max_input)
        try:
            blocks = _xz_index(counted, memo)
        except ReadBudgetSpent:
            return Trial(None, counted.used, limit_reached=True), None
        target = _index_next(blocks, failed_byte) if blocks else None
        if target is None:
            return (Trial(None, counted.used), None) if counted.used else None
        start, check, decoded = target
        left = None if max_input is None else max_input - counted.used
        trial = self._try(
            read_at, start, check, max_input=left, draw=draw, config=config, memo=memo
        )
        return replace(trial, fed=trial.fed + counted.used), decoded

    def decoded_start(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int | None,
        found_start: int,
        token: Hashable,
        memo: dict[str, Any],
    ) -> int | None:
        """From the index, when it puts a block (or a stream's first block) where the
        segment starts; else from the failed block's header, when it passes its
        CRC-32, stores both sizes, and its compressed size lands on the segment's
        start (design §4, "xz, index lost")."""
        blocks = _xz_index(read_at, memo)
        if blocks:
            first_block = found_start + (STREAM_HEADER_SIZE if token is None else 0)
            for block in blocks:
                if block.compressed_start == first_block:
                    return block.decompressed_start
        if failed_decoded is None or not isinstance(token, XzBlockStart):
            return None
        parsed = _read_block_header(read_at, failed_byte)
        if parsed is None:
            return None
        header_size, compressed, uncompressed = parsed
        if compressed is None or uncompressed is None:
            return None
        end = failed_byte + header_size + compressed
        end += -(end - failed_byte) % 4 + _check_size(token.check)
        return failed_decoded + uncompressed if end == found_start else None

    def decoded_hint(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int,
        found_start: int,
        memo: dict[str, Any],
    ) -> int | None:
        """None: every size xz stores is under a CRC-32 (:meth:`decoded_start`)."""
        return None

    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        """Checked: the check type of the stream the segment starts in is one
        liblzma runs. Sizes: its first block's header stores both sizes. Later
        streams the segment runs on into are not read here (:class:`StreamSegment`)."""
        block = start
        if isinstance(token, XzBlockStart):
            check = token.check
        else:
            check = _stream_header_check(read_at(start, STREAM_HEADER_SIZE)) or 0
            block += STREAM_HEADER_SIZE
        parsed = _read_block_header(read_at, block)
        sizes = parsed is not None and None not in parsed[1:]
        checked = check != lzma.CHECK_NONE and lzma.is_check_supported(check)
        return checked, sizes

    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """When the index parses: a block's own header may store no size."""
        return bool(_xz_index(read_at, memo))

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
        stamp: Callable[[ArchiveyError], None] | None = None,
    ) -> BinaryIO:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        codec = stream_codec(Codec.XZ)
        token = segment.start
        start = token if isinstance(token, XzBlockStart) else None
        reported: set[int] = set()
        origin = config.source_origin + segment.compressed_start
        filters_off = xz_filters_off(config.excluded_methods)

        def make_decoder(point: SeekPoint, inner: BinaryIO) -> Decoder:
            return XzDecoder.from_point(
                point,
                inner,
                index_enabled=False,
                # Later streams' blocks are seek points as they decode.
                walk_blocks=True,
                collector=config.collector,
                index_built=lambda: False,
                limits=config.decoder_limits,
                reported_checks=reported,
                natives=config.natives,
                filters_off=filters_off,
                origin=origin,
                segment_start=start,
            )

        def engine() -> BinaryIO:
            return DecompressorStream(
                SlicingStream(source, segment.compressed_start),
                make_decoder=make_decoder,
                collector=config.collector,
                codec_name="xz",
                owns_inner=True,
                file_index=False,
                source_origin=origin,
            )

        return segment_stream(
            engine, codec, config, repeat_verdict=repeat_verdict, stamp=stamp
        )


class ReadBudgetSpent(Exception):
    """A :class:`CountedReads` read past its budget."""


class CountedReads:
    """``read_at`` that counts the bytes it returns (``used``) and raises
    :class:`ReadBudgetSpent` on a read once ``limit`` bytes have been returned:
    a search's structure reads stop at most one read past the search budget."""

    def __init__(self, read_at: Callable[[int, int], bytes], limit: int | None) -> None:
        self._read_at = read_at
        self._limit = limit
        self.used = 0

    def __call__(self, offset: int, size: int) -> bytes:
        if self._limit is not None and self.used >= self._limit:
            raise ReadBudgetSpent
        data = self._read_at(offset, size)
        self.used += len(data)
        return data


def _stream_header_check(data: bytes) -> int | None:
    """The check ID of the xz stream header ``data`` starts with, when its magic,
    reserved bits and CRC-32 pass."""
    if len(data) < STREAM_HEADER_SIZE or data[:6] != _XZ_STREAM_MAGIC:
        return None
    flags = data[6:8]
    if flags[0] or flags[1] & 0xF0:
        return None
    if zlib.crc32(flags) != struct.unpack_from("<I", data, 8)[0]:
        return None
    return flags[1]


def _block_header_at(data: bytes, start: int, lzma2_at: int) -> bytes | None:
    """The block header at ``start`` of ``data`` whose LZMA2 filter flags are at
    ``lzma2_at``: its size byte ends it at the first 4-byte boundary after them
    (zero padding between), its CRC-32 passes, and its filter chain parses and ends
    in LZMA2 (design §3, "xz block finder")."""
    size = (data[start] + 1) * 4
    crc_at = start + size - 4
    flags_end = lzma2_at + 3
    if not 0 <= crc_at - flags_end < 4 or start + size > len(data):
        return None
    header = data[start : start + size]
    if zlib.crc32(header[:-4]) != struct.unpack_from("<I", header, size - 4)[0]:
        return None
    try:
        chain = _block_filters(header)
    except ArchiveyError:
        return None
    if not chain or chain[-1][0] != lzma.FILTER_LZMA2:
        return None
    return header


def _read_block_header(
    read_at: Callable[[int, int], bytes],
    start: int,
    filters_off: frozenset[int] = frozenset(),
) -> tuple[int, int | None, int | None] | None:
    """The block header at ``start``: ``(its size, compressed size, uncompressed
    size)``, the sizes ``None`` where it stores none; ``None`` when there is no
    header there whose CRC-32 passes and whose chain ends in LZMA2. Raises the format
    policy's refusal when the chain runs a filter in ``filters_off``
    (:func:`xz_filters_off`)."""
    first = read_at(start, 1)
    if not first or first[0] == 0:
        return None
    size = (first[0] + 1) * 4
    header = read_at(start, size)
    if len(header) < size:
        return None
    if zlib.crc32(header[:-4]) != struct.unpack_from("<I", header, size - 4)[0]:
        return None
    try:
        chain = _block_filters(header)
        flags = header[1]
        pos = 2
        sizes: list[int | None] = []
        for bit in (0x40, 0x80):
            if flags & bit:
                value, used = _decode_mbi(iter(header[pos : pos + 9]), "block header")
                sizes.append(value)
                pos += used
            else:
                sizes.append(None)
    except ArchiveyError:
        return None
    if not chain or chain[-1][0] != lzma.FILTER_LZMA2:
        return None
    for filter_id, _props in chain:
        if filter_id in filters_off:
            raise filter_refusal(filter_id)
    return size, sizes[0], sizes[1]


def _lzma2_end(
    read_at: Callable[[int, int], bytes], pos: int, limit: int | None
) -> int | None:
    """Where the LZMA2 data from ``pos`` ends, after its 0x00 end marker, walked from
    its chunk headers (as :class:`_XzBlockWalker` does); ``None`` at a control byte
    LZMA2 does not define, at the input's end, or past ``limit`` bytes."""
    start = pos
    while limit is None or pos - start <= limit:
        head = read_at(pos, 6)
        if not head:
            return None
        control = head[0]
        if control == 0:
            return pos + 1
        if len(head) < 6:
            return None
        if control in (1, 2):
            pos += 3 + int.from_bytes(head[1:3], "big") + 1
        elif control >= 0x80:
            header = 6 if control >= 0xC0 else 5
            pos += header + int.from_bytes(head[3:5], "big") + 1
        else:
            return None
    return None


def _xz_check_order(
    read_at: Callable[[int, int], bytes], padded: int, walks: IndexWalks
) -> list[int]:
    """The check types to try for a block whose data (with its padding) ends at
    ``padded``, when no stream header gives it: each type whose check size puts a block
    header that passes its CRC-32, or an index that parses, right after it. Only when
    none does (the next header is damaged or lost), the file's first stream header's
    type when liblzma runs it, then CRC-64, CRC-32 and SHA-256: each type tried decodes
    the block again, so the fallback types are tried only without that evidence.
    ``CHECK_NONE`` only when a header or index follows at distance 0: it verifies
    nothing, so the distance is its only evidence (design §3)."""
    order: list[int] = []
    for kind in (lzma.CHECK_NONE, *_XZ_CHECKS_TRIED):
        at = padded + _check_size(kind)
        if _read_block_header(read_at, at) is not None or (
            read_at(at, 1) == b"\x00"
            and _index_end(read_at, at, kind, walks) is not None
        ):
            order.append(kind)
    if order:
        return order
    first = _stream_header_check(read_at(0, STREAM_HEADER_SIZE))
    for kind in (first, *_XZ_CHECKS_TRIED):
        if (
            kind is not None
            and kind != lzma.CHECK_NONE
            and lzma.is_check_supported(kind)
            and kind not in order
        ):
            order.append(kind)
    return order


def _input_size(read_at: Callable[[int, int], bytes]) -> int:
    """The size of the input ``read_at`` reads, by bisection on one-byte reads."""
    low, step = 0, 1 << 20
    while read_at(low + step - 1, 1):
        low += step
        step *= 2
    high = low + step - 1  # no byte here
    while low < high:
        mid = (low + high) // 2
        if read_at(mid, 1):
            low = mid + 1
        else:
            high = mid
    return low


class ReadAtIO(io.RawIOBase):
    """A seekable reader over ``read_at`` for the index walk."""

    def __init__(self, read_at: Callable[[int, int], bytes], size: int) -> None:
        super().__init__()
        self._read_at = read_at
        self._size = size
        self._pos = 0

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=lambda: self._size)
        return self._pos

    @override
    def tell(self) -> int:
        return self._pos

    @override
    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = max(0, self._size - self._pos)
        data = self._read_at(self._pos, size)
        self._pos += len(data)
        return data

    @override
    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def layer_size(read_at: Callable[[int, int], bytes], memo: dict[str, Any]) -> int:
    """The size of the layer's input, found once per layer (:func:`_input_size`)."""
    if "size" not in memo:
        memo["size"] = _input_size(read_at)
    return memo["size"]


def _index_walks(
    read_at: Callable[[int, int], bytes], memo: dict[str, Any]
) -> IndexWalks:
    """The layer's bound on index walks, shared by its searches and its segments'
    readers (:class:`IndexWalks`)."""
    if "index_walks" not in memo:
        memo["index_walks"] = IndexWalks(layer_size(read_at, memo))
    return memo["index_walks"]


def _xz_index(
    read_at: Callable[[int, int], bytes], memo: dict[str, Any]
) -> list[_XzBlockBounds] | None:
    """Every block the input's xz indexes list, walked back from its end, or ``None``
    when a footer, index or header on the way does not pass (the bytes moved or the
    structure is damaged): an index whose CRC-32 passes and whose stream header lies
    where its sizes put it. Read once per layer and kept in ``memo``."""
    if "xz_index" in memo:
        return memo["xz_index"]
    size = layer_size(read_at, memo)
    try:
        blocks = _read_xz_index_backwards(cast(BinaryIO, ReadAtIO(read_at, size)), size)
    except ArchiveyError:
        blocks = None
    memo["xz_index"] = blocks
    return blocks


def _index_next(
    blocks: list[_XzBlockBounds], failed: int
) -> tuple[int, int | None, int] | None:
    """Where the unit after the block that starts at ``failed`` starts, its check
    type (``None`` for a stream header) and its decoded offset, from the index:
    the next block of the stream, or the next stream's header when the failed block
    is its stream's last. ``None`` when no indexed block starts at ``failed``, or the
    walk kept only some blocks and the one after is not among them."""
    for at, block in enumerate(blocks):
        if block.compressed_start != failed:
            continue
        end = block.compressed_start + _round_up_4(block.unpadded_size)
        if at + 1 >= len(blocks):
            return None
        after = blocks[at + 1]
        if after.blocks_end == block.blocks_end:
            if after.compressed_start != end:
                return None
            return after.compressed_start, after.check, after.decompressed_start
        if (
            end != block.blocks_end
            or after.decompressed_start != block.stream_decompressed_end
        ):
            return None
        return (
            after.compressed_start - STREAM_HEADER_SIZE,
            None,
            after.decompressed_start,
        )
    return None


XZ_SEGMENTS: SegmentCodec = _XzSegments()


def segment_codec(codec: object) -> SegmentCodec | None:
    """The :class:`SegmentCodec` of ``codec`` (a ``Codec``), or ``None`` when no
    segment search is built for it yet."""
    from archivey.internal.streams.codecs import Codec

    if codec == Codec.BZIP2:
        return BZIP2_SEGMENTS
    if codec == Codec.XZ:
        return XZ_SEGMENTS
    if codec == Codec.GZIP:
        from archivey.internal.streams.codecs.gzip_segments import GZIP_SEGMENTS

        return GZIP_SEGMENTS
    if codec == Codec.LZIP:
        from archivey.internal.streams.codecs.lzip_segments import LZIP_SEGMENTS

        return LZIP_SEGMENTS
    if codec == Codec.ZSTD:
        from archivey.internal.streams.codecs.zstd_segments import ZSTD_SEGMENTS

        return ZSTD_SEGMENTS
    if codec == Codec.LZ4:
        from archivey.internal.streams.codecs.lz4_segments import LZ4_SEGMENTS

        return LZ4_SEGMENTS
    return None
