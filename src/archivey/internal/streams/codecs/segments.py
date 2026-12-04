"""Salvage stream segments: decoding a compressed stream again past a unit that failed.

A **segment** is a run of a compressed stream's units (bzip2 blocks) that decode one
after the other with no lost bytes between them. An intact stream is one segment,
however many units it has; a stream splits only where a unit fails its check. Segment 1
is the stream as the default decodes it, unchanged (salvage is add-only). Where its
decode raises on damage, :func:`find_next_segment` looks for the next unit that passes,
and :func:`open_segment` reads the segment that starts there through a stream of its
own, whose offsets count from the segment's first byte.

**Finding the next segment** (design §2 of
``openspec/changes/salvage-stream-segments``). The search starts one bit after the start
of the unit that failed (``after_bit``, from ``DecompressorStream.damaged_unit_bit``).
The codec's finder gives each position where a unit header passes its check (for bzip2,
the 48-bit block magic at any bit). Each candidate is then **trial-decoded** to the end
of its first unit: when the unit passes its check, it starts the next segment; when it
fails, the candidate claims nothing and the search goes on after it, since an end
computed from damaged data could step over a real unit. The compressed bytes from the
failed unit to the next segment are one ``ARCHIVE_REGION_SKIPPED`` with
``reason="undecodable"``, in the layer of the codec's input; when no unit passes before
the input ends, that record runs to the end.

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

Only bzip2 is here (:data:`BZIP2_SEGMENTS`). A codec whose stream stores where its next
unit starts (the xz index, a BGZF member size) adds that structure step with its own
PR; so does the rule that a failed unit's size field is a hint, not a known offset.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol

from archivey.exceptions import CorruptionError, ResourceLimitError
from archivey.internal.overrides import override
from archivey.internal.salvage import ARCHIVE_LAYER, WINDOW_SIZE
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.base import CodecParams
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
from archivey.internal.streams.decompressor_stream import (
    Decoder,
    DecompressorStream,
    SeekPoint,
    release_decoder,
)
from archivey.internal.streams.streamtools.slice import SlicingStream
from archivey.types import BlockStart

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.salvage import SalvageState

__all__ = [
    "BZIP2_SEGMENTS",
    "SegmentCodec",
    "StreamSegment",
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
_TRIAL_FIRST_CHUNK = 1 << 10
# The read buffer of a segment's view of the codec input (``open_segment``).
_READ_BUFFER = 8 << 10
_TRIAL_CHUNK = 64 << 10
# The pure check of a block header (``_plausible_block``) reads this much first, and
# at most ``_HEADER_CHECK_MAX``.
_HEADER_CHECK_FIRST = 32
_HEADER_CHECK_MAX = 40 << 10
# The bound on the work of trials that fail (proof pass P1, DR-9): the bytes their
# header checks read, the input they are fed, and a share for each decoder built
# (``_DECODER_WORK`` in process, ``_ISOLATED_DECODER_WORK`` in a child process under
# ``process_isolation``, whose round trips cost about 60 ms a decoder) stay within
# ``_TRIAL_WORK_PER_BYTE`` times the bytes the finder examined, plus
# ``_TRIAL_WORK_ALLOWANCE`` (a damaged real block fed whole, before the finder walks
# its bytes). A trial that passes starts a segment: its input is a real block, which
# no later search reads again, and its output counts through ``draw``.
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
    ``every_unit_checked``: each of its units carries a data check.
    ``sizes_stored``: each of its units stores its decoded size."""

    number: int
    compressed_start: int
    start: Hashable
    decoded_start: int | None
    every_unit_checked: bool
    sizes_stored: bool


@dataclass(frozen=True)
class Trial:
    """How one trial decode ended. ``start`` is ``(compressed_start, token)`` of the
    segment the candidate starts, when its first unit passed; ``None`` when it did not.
    ``fed`` is the input it read. ``limit_reached``: the search budget ran out before
    the unit ended. ``work``: what it cost, for the bound on failed trials' work
    (``fed``, the bytes its header check read, and a share for each decoder built)."""

    start: tuple[int, Hashable] | None
    fed: int
    limit_reached: bool = False
    work: int = 0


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
    ) -> Trial:
        """Decode the unit whose header is at input bit ``bit`` to its end, reading at
        most ``max_input`` bytes, and say whether it passes its check. Its output goes
        to ``draw`` as it is decoded, a unit that fails its check included.
        ``input_end``, when known, is where the input ends: the trial ends its input
        there without a read the budget would have to pay for."""
        ...

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
    ) -> BinaryIO:
        """The decoded bytes of ``segment``, from its first byte, read from the
        seekable codec input ``source``. ``repeat_verdict`` as for
        ``open_codec_stream``."""
        ...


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
    raises. ``config`` gives the trial its decoder limits and process isolation.
    """
    from archivey.internal.config import StreamConfig

    config = config or StreamConfig()
    failed_byte = max(0, after_bit) // 8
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

    def pay(to: int) -> bool:
        """Count the bytes up to ``to`` as examined, within the budget; ``False`` when
        the budget stops short of it."""
        nonlocal counted_to
        if to <= counted_to:
            return True
        left = state.remaining_bytes()
        reach = to if left is None else min(to, counted_to + left)
        state._examined(layer, counted_to, reach, volume_index)
        state.segment_scanned += reach - counted_to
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

    if state.limit_reached:
        return None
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
            trial = codec.trial(
                read_at,
                bit,
                max_input=state.remaining_bytes(),
                draw=draw,
                config=config,
                input_end=input_end,
            )
            state.spend(trial.fed)
            if trial.start is not None:
                compressed_start, token = trial.start
                skipped(compressed_start)
                return StreamSegment(
                    number=number,
                    compressed_start=compressed_start,
                    start=token,
                    decoded_start=None,
                    every_unit_checked=codec.every_unit_checked,
                    sizes_stored=codec.sizes_stored,
                )
            if trial.limit_reached:
                limit()
                return None
            state.trial_work += trial.work
            allowed = _TRIAL_WORK_PER_BYTE * state.segment_scanned
            if state.trial_work > allowed + _TRIAL_WORK_ALLOWANCE:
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
) -> BinaryIO:
    """Read ``segment`` of the seekable codec input ``source``: a stream whose offsets
    count from the segment's first byte, whose seek points are its unit starts, and
    whose read raises where the codec raises (design §1). ``repeat_verdict=False``, as
    for ``open_codec_stream``, raises each error as the decoder raises it: a container
    walk reads the segment only through views, and a repeated verdict would drop the
    prefix of a read that reaches the damage."""
    return codec.open(source, segment, config, repeat_verdict=repeat_verdict)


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
            passed, used, limit_reached = _decode_first_block(
                read_at,
                start,
                restart,
                room=room,
                draw=draw,
                config=config,
                end=input_end,
            )
            fed += used
            work += used + (
                _ISOLATED_DECODER_WORK if config.natives.isolated else _DECODER_WORK
            )
            if passed:
                return Trial((start, start_token), fed, work=work)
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
            return _SegmentDecoder(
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
                io.BufferedReader(raw, buffer_size=_READ_BUFFER),
                make_decoder=make_decoder,
                collector=config.collector,
                codec_name=codec.stream_name,
                report_trailing_data=config.report_trailing_data,
                refuse_input_after_end=config.refuse_input_after_end,
                owns_inner=True,
                source_origin=config.source_origin + segment.compressed_start,
            )

        # As ``open_codec_stream`` wraps a codec's stream: the codec's errors come out
        # as archivey's (``CorruptionError``, ``TruncatedError``).
        return ArchiveStreamImpl(
            engine,
            translate=codec.translate,
            lazy=False,
            seekable=True,
            rewind_warning=None,
            collector=config.collector,
            checks_content=codec.checks_content,
            repeat_verdict=repeat_verdict,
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
    chunk_size = _TRIAL_FIRST_CHUNK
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
                    chunk_size = min(2 * chunk_size, _TRIAL_CHUNK)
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


class _SegmentDecoder(FramedDecoder):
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


def segment_codec(codec: object) -> SegmentCodec | None:
    """The :class:`SegmentCodec` of ``codec`` (a ``Codec``), or ``None`` when no
    segment search is built for it yet."""
    from archivey.internal.streams.codecs import Codec

    return BZIP2_SEGMENTS if codec == Codec.BZIP2 else None
