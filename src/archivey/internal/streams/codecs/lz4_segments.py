"""The segments of a damaged LZ4 stream, for salvage (:mod:`.segments`): frames, found
by their header (the magic, version 01, the header checksum byte), and the blocks inside
a frame whose blocks are independent.

**Inside a frame** (design §3 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``). Each block is stored
behind its size, so the block after a failed one starts where that size says. When the
frame's flags set block independence (the ``lz4`` tool's default), it decodes on its
own. ``liblz4`` decodes only from a frame's start, so such a block is decoded behind a
made-up frame header, with the frame's block size and block checksums: the library then
checks each block as it does in the whole file. The content checksum and content size
cover the whole frame, and are left out.

The library does not say which block failed. The blocks before the one that holds the
last byte the frame gave are passed over by their sizes, and the ones after are decoded
until one fails. Where none does, only the content checksum found the damage, and only
the next frame is a place to start again. So it is where a block's size is damaged, and
in a frame with linked blocks (``lz4 -BD``), each of which needs the 64 KiB before it.

Legacy LZ4 streams (``lz4 -l``) have no segments."""

from __future__ import annotations

import struct
from collections.abc import Callable, Hashable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.formats import BlockStart
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.base import CodecParams
from archivey.internal.streams.codecs.frame_segments import FrameSegments
from archivey.internal.streams.codecs.lz4_codec import LZ4_FRAME_MAGIC
from archivey.internal.streams.codecs.segments import (
    TRIAL_CHUNK,
    CountedReads,
    ReadBudgetSpent,
    SegmentCodec,
    SegmentDecoder,
    StreamSegment,
    Trial,
    decoder_work,
)
from archivey.internal.streams.codecs.skippable_frames import skippable_frame_size
from archivey.internal.streams.decompressor_stream import (
    BlockState,
    Decoder,
    DecompressorStream,
    SeekPoint,
)

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import StreamCodec
    from archivey.internal.streams.codecs.whole_unit_segments import UnitDecode

__all__ = ["LZ4_SEGMENTS"]

# The FLG byte: version 01 in the top two bits.
_VERSION = 0x40
_VERSION_MASK = 0xC0
_INDEPENDENT = 0x20
_BLOCK_CHECKSUM = 0x10
_CONTENT_SIZE = 0x08
_CONTENT_CHECKSUM = 0x04
_RESERVED = 0x02
_DICTIONARY = 0x01

# The magic, FLG, BD, an 8-byte content size, a 4-byte dictionary ID, the checksum byte.
_MAX_HEADER = 19
# The size field's top bit: the block is stored, not compressed.
_STORED = 0x80000000
_FIELD = 4
_END_MARK = bytes(_FIELD)
# How many bytes of blocks each pass that looks for the failed block decodes per call.
_RUN_SIZES = (TRIAL_CHUNK, 1 << 10, 1)
_FIRST_RUN = 64
# The most one of those calls hands out.
_RUN_OUTPUT = 1 << 20

_MASK = 0xFFFFFFFF


def _rotl(value: int, bits: int) -> int:
    return (value << bits | value >> (32 - bits)) & _MASK


def _xxh32_short(data: bytes) -> int:
    """xxHash32, seed 0, of fewer than 16 bytes: a frame header's descriptor takes 2 to
    14. Neither the standard library nor ``lz4`` offers the hash."""
    assert len(data) < 16
    h = 374761393 + len(data)
    whole = len(data) & ~3
    for (word,) in struct.iter_unpack("<I", data[:whole]):
        h = _rotl((h + word * 3266489917) & _MASK, 17) * 668265263 & _MASK
    for byte in data[whole:]:
        h = _rotl((h + byte * 374761393) & _MASK, 11) * 2654435761 & _MASK
    h = (h ^ h >> 15) * 2246822519 & _MASK
    h = (h ^ h >> 13) * 3266489917 & _MASK
    return h ^ h >> 16


def _header_checksum(descriptor: bytes) -> int:
    return _xxh32_short(descriptor) >> 8 & 0xFF


@dataclass(frozen=True, slots=True)
class _Lz4BlockStart:
    """A decode that starts at a block of a frame with independent blocks: what the
    frame's header says of its blocks."""

    size_code: int
    """The header's BD byte: the most a block decodes to."""
    block_checksum: bool
    content_checksum: bool

    @property
    def block_max(self) -> int:
        return 1 << (8 + 2 * (self.size_code >> 4))

    @property
    def check_size(self) -> int:
        return _FIELD if self.block_checksum else 0

    def header(self) -> bytes:
        """A frame header for these blocks alone."""
        flags = _VERSION | _INDEPENDENT
        if self.block_checksum:
            flags |= _BLOCK_CHECKSUM
        descriptor = bytes([flags, self.size_code])
        return LZ4_FRAME_MAGIC + descriptor + bytes([_header_checksum(descriptor)])


def _header_size(head: bytes) -> int | None:
    """The size of the frame header ``head`` starts with, or ``None`` when it does not
    start with one that passes its checksum."""
    if len(head) < 7 or head[:4] != LZ4_FRAME_MAGIC:
        return None
    flags, size_code = head[4], head[5]
    if flags & _VERSION_MASK != _VERSION or flags & _RESERVED:
        return None
    if size_code & 0x8F or not 4 <= size_code >> 4 <= 7:
        return None
    end = 6 + (8 if flags & _CONTENT_SIZE else 0) + (4 if flags & _DICTIONARY else 0)
    if len(head) <= end or head[end] != _header_checksum(head[4:end]):
        return None
    return end + 1


def _blocks_of(head: bytes) -> _Lz4BlockStart:
    """What the frame header ``head`` says of the frame's blocks."""
    return _Lz4BlockStart(
        size_code=head[5],
        block_checksum=bool(head[4] & _BLOCK_CHECKSUM),
        content_checksum=bool(head[4] & _CONTENT_CHECKSUM),
    )


class _RestOfFrame:
    """The decompressor of a frame from one of its blocks on: ``frame``, a new frame
    decompressor, behind a made-up header. A content checksum at the frame's end covers
    bytes this never saw: it is passed over."""

    def __init__(self, frame: Decompressor, start: _Lz4BlockStart) -> None:
        self._frame = frame
        self._pending = start.header()
        self._checksum_left = _FIELD if start.content_checksum else 0
        self._after = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._frame.eof:
            self._take_checksum(data)
            return b""
        data, self._pending = self._pending + data, b""
        out = self._frame.decompress(data, max_length)
        if self._frame.eof:
            self._take_checksum(self._frame.unused_data or b"")
        return out

    def _take_checksum(self, data: bytes) -> None:
        taken = min(self._checksum_left, len(data))
        self._checksum_left -= taken
        self._after = data[taken:]

    @property
    def eof(self) -> bool:
        return self._frame.eof and not self._checksum_left

    @property
    def unused_data(self) -> bytes:
        return self._after

    @property
    def needs_input(self) -> bool:
        if self._frame.eof:
            return bool(self._checksum_left)
        return self._frame.needs_input


class _ReadAhead:
    """``read_at`` through a buffer: the walk reads a size field and a block at a time,
    and each may be a few bytes. Each fill reads twice as much as the one before, for a
    walk that ends early."""

    def __init__(self, read_at: Callable[[int, int], bytes]) -> None:
        self._read_at = read_at
        self._start = 0
        self._data = b""
        self._fill = 4 * _FIRST_RUN

    def __call__(self, offset: int, size: int) -> bytes:
        at = offset - self._start
        if at < 0 or at + size > len(self._data):
            self._data = self._read_at(offset, max(size, self._fill))
            self._fill = min(2 * self._fill, TRIAL_CHUNK)
            self._start, at = offset, 0
        return self._data[at : at + size]


class _Lz4Segments(FrameSegments):
    """LZ4's segments (module docstring)."""

    name = "lz4"
    unit = "lz4 frame or block"
    magic = LZ4_FRAME_MAGIC
    header_bytes = _MAX_HEADER
    sizes_stored = False  # a frame may leave it out: ``segment_flags`` reads each

    @override
    def starts_unit(self, head: bytes) -> bool:
        return _header_size(head) is not None

    @override
    def stream_codec(self) -> StreamCodec:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        return stream_codec(Codec.LZ4)

    @override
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
        """The trial of the first block that decodes after the one that failed, by the
        blocks' sizes (module docstring). A block counts only where another block's
        size or the end mark follows it: without a block checksum, damaged bytes can
        decode by chance."""
        counted = CountedReads(_ReadAhead(read_at), max_input)
        # Kept for a segment that starts at a block and ends in damage: no header there
        # says what its blocks are.
        starts: dict[int, _Lz4BlockStart] = memo.setdefault("lz4_blocks", {})
        failed: int | None = None
        try:
            found = self._first_block(counted, failed_byte, starts)
            if found is None:
                return None
            at, blocks = found
            # Never past the block that holds the last byte handed out: a stored block
            # is handed out before its checksum, so the one that failed may be whole.
            for _ in range(max(0, failed_output - 1) // blocks.block_max):
                size = _block_size(counted, at, blocks)
                if not size:
                    return Trial(None, counted.used), None
                at += size
            # Not charged as a failed trial's work: a few decoders, over the bytes the
            # frame's reader just decoded and at most about as many past them.
            failed = self._failed_block(counted, at, blocks, draw_again, config)
            if failed is None:
                return Trial(None, counted.used), None
            at = failed
            size = _block_size(counted, at, blocks)
            while size:
                after = at + size
                if at > failed:
                    output = self._block_output(counted, at, size, blocks, draw, config)
                    if output and _block_size(counted, after, blocks) is not None:
                        starts[at] = blocks
                        trial = Trial(
                            (at, blocks), counted.used, output=output, failed=failed
                        )
                        return trial, None
                    if not charge(size + decoder_work(config), at, after):
                        break
                at = after
                size = _block_size(counted, at, blocks)
        except ReadBudgetSpent:
            return Trial(None, counted.used, limit_reached=True, failed=failed), None
        return Trial(None, counted.used, failed=failed), None

    def _failed_block(
        self,
        read_at: Callable[[int, int], bytes],
        at: int,
        blocks: _Lz4BlockStart,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
    ) -> int | None:
        """Where the first block from ``at`` on that does not decode starts, or whose
        size is damaged or cut off; ``None`` when each decodes up to the end mark. Each
        pass gives one decoder runs of blocks, and the next pass goes through the run
        that failed in shorter ones, down to single blocks: a frame may hold a block
        every 5 bytes, and each call is a round trip under ``process_isolation``. The
        first pass starts with a short run and doubles it, so that what it reads past
        the failed block is no more than what lies before it: a frame may also fail
        every few bytes."""
        config = replace(config, seekable=False, usage=None)
        failed_run = None
        growing = _FIRST_RUN
        for longest in _RUN_SIZES:
            run_size = min(growing, longest)
            if failed_run is not None and failed_run <= longest:
                continue  # that pass would fail on the same run
            unit = self.decode_unit(config)
            head = blocks.header()
            try:
                while True:
                    run: list[bytes] = []
                    start, held = at, 0
                    size: int | None = 0
                    while held < run_size:
                        size = _block_size(read_at, at, blocks)
                        data = read_at(at, size) if size else b""
                        if not size or len(data) < size:
                            size = size and None
                            break
                        run.append(data)
                        held += size
                        at += size
                    data = head + b"".join(run)
                    if not self._decodes(unit, data, draw, config):
                        at = start
                        break
                    if not size:
                        return at if size is None else None
                    head = b""
                    run_size = min(2 * run_size, longest)
            finally:
                unit.close()
            if len(run) == 1:
                break
            failed_run = growing = held
        return at

    def _decodes(
        self,
        unit: UnitDecode,
        data: bytes,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
    ) -> bool:
        """Whether ``unit`` takes ``data``, whole blocks, without an error. ``draw``
        counts what they decode to, and its limit error ends the search."""
        while True:
            try:
                out = unit.decompress(data, _RUN_OUTPUT)
            except Exception as exc:
                if from_source_callback(exc) or not self.refuses(exc, config):
                    raise
                return False
            if not out:
                return True
            if draw is not None:
                draw(len(out))
            data = b""

    def _first_block(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        starts: dict[int, _Lz4BlockStart],
    ) -> tuple[int, _Lz4BlockStart] | None:
        """The first block of the unit that starts at ``failed_byte``, or ``None`` when
        its header is damaged or its blocks need the ones before them."""
        known = starts.get(failed_byte)
        if known is not None:
            return failed_byte, known
        head = read_at(failed_byte, _MAX_HEADER)
        size = _header_size(head)
        if size is None or not head[4] & _INDEPENDENT or head[4] & _DICTIONARY:
            return None
        return failed_byte + size, _blocks_of(head)

    def _block_output(
        self,
        read_at: Callable[[int, int], bytes],
        at: int,
        size: int,
        blocks: _Lz4BlockStart,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
    ) -> int:
        """The decoded size of the block of ``size`` bytes at ``at``; 0 when it does not
        decode, or fails its checksum when the frame has them."""
        data = read_at(at, size)
        if len(data) < size:
            return 0
        frame = blocks.header() + data + _END_MARK
        trial = self.trial(
            lambda offset, n: frame[offset : offset + n],
            0,
            max_input=None,
            draw=draw,
            config=config,
        )
        return trial.output

    @override
    def stored_sizes(
        self, read_at: Callable[[int, int], bytes], start: int
    ) -> tuple[int, int] | None:
        """From the frame's content size, when it stores one (the ``lz4`` tool does not
        unless asked), and its blocks followed by their sizes to the end mark."""
        head = read_at(start, _MAX_HEADER)
        skipped = skippable_frame_size(head)
        if skipped is not None:
            return skipped, 0
        header = _header_size(head)
        if header is None or not head[4] & _CONTENT_SIZE:
            return None
        blocks = _blocks_of(head)
        at = start + header
        while size := _block_size(read_at, at, blocks):
            at += size
        if size is None:
            return None
        at += _FIELD + (_FIELD if blocks.content_checksum else 0)
        return at - start, int.from_bytes(head[6:14], "little")

    @override
    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        """What the segment's first frame carries: a checksum of its blocks or, from
        its start, of its content; and its content size."""
        if isinstance(token, _Lz4BlockStart):
            return token.block_checksum, False
        flags = read_at(start + len(LZ4_FRAME_MAGIC), 1)[0]
        checks = _BLOCK_CHECKSUM | _CONTENT_CHECKSUM
        return bool(flags & checks), bool(flags & _CONTENT_SIZE)

    @override
    def engine(
        self, source: BinaryIO, segment: StreamSegment, config: StreamConfig
    ) -> DecompressorStream:
        token = segment.start
        if not isinstance(token, _Lz4BlockStart):
            return super().engine(source, segment, config)
        config = replace(
            config, seekable=False, restart_points=config.records_restart_points
        )
        codec = self.stream_codec()
        params = CodecParams()
        factory = codec.decompressor_factory(params, config)

        def new(restart: BlockStart | None) -> Decompressor:
            if restart is not None and isinstance(restart.state, _Lz4BlockStart):
                return _RestOfFrame(factory(None), restart.state)
            return factory(restart)

        def make_decoder(point: SeekPoint, _inner: BinaryIO | None = None) -> Decoder:
            if point.decompressed_offset == 0 and point.state is None:
                # The stream's origin is a block, not a frame's header.
                point = SeekPoint(0, 0, BlockState(token))
            decoder = SegmentDecoder(
                make_decoder,
                new,
                magic=codec.stream_start(params),
                index=codec.stream_index(params, config),
                start=point,
                frame_check=codec.frame_check(),
                restart_points=codec.restart_points,
                holds_back_errors=codec.holds_back_errors,
                codec_name=codec.stream_name,
            )
            if point.state == BlockState(token) and decoder.frame_checks is not None:
                decoder.frame_checks.note(token.block_checksum)
            return decoder

        return DecompressorStream(
            source,
            make_decoder=make_decoder,
            collector=config.collector,
            codec_name=codec.stream_name,
            report_trailing_data=config.report_trailing_data,
            refuse_input_after_end=config.refuse_input_after_end,
            owns_inner=True,
            source_origin=config.source_origin,
        )


def _block_size(
    read_at: Callable[[int, int], bytes], at: int, blocks: _Lz4BlockStart
) -> int | None:
    """The bytes the block at ``at`` takes, its size field and checksum included: 0 at
    the frame's end mark, ``None`` when no writer stores that size or the input ends."""
    field = read_at(at, _FIELD)
    if len(field) < _FIELD:
        return None
    size = int.from_bytes(field, "little")
    if not size:
        return 0
    size &= ~_STORED
    if not 0 < size <= blocks.block_max:
        return None
    return _FIELD + size + blocks.check_size


LZ4_SEGMENTS: SegmentCodec = _Lz4Segments()
