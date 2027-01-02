"""bzip2 blocks decoded on threads: the :class:`BlockFinder` for ``block_ahead``.

A block's end is not written anywhere, so the finder scans for the magics as
``bzip2_blocks`` does, and takes each block to run from one marker to the next. A match
can also lie inside a block, and damage can leave bits between a block's end and the
next marker. The job then gives no output, or fails, and
:class:`~.bzip2_blocks.Bzip2BlockDecompressor` decodes the block itself. It uses a job's
output only for a block start it has reached, so a false start costs time and nothing
else.
"""

from __future__ import annotations

import functools

from archivey.formats import Decompressor
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead, Reserve
from archivey.internal.streams.codecs.bzip2_blocks import (
    BLOCK_MAGIC,
    HEADER_BITS,
    MAGIC_BITS,
    MARKER_BITS,
    STREAM_HEADER,
    find_markers,
    shifted_bits,
)
from archivey.internal.streams.codecs.isolated import IN_PROCESS

# A block with less input than this decodes faster than a thread takes it over.
_MIN_PACKED = 8 << 10
# No writer's block is larger: 900 000 bytes that do not compress.
_MAX_PACKED = 2 << 20
# Each thread holds this much output twice.
_CALL = 1 << 20


def _decode_block(
    pieces: list[memoryview], shift: int, size: int, level: int, reserve: Reserve
) -> bytearray | None:
    """The block that starts at bit ``shift`` of ``pieces``. The ``size`` bytes from
    there hold it and the next marker's magic. ``bz2`` gives output only for a block
    that is whole, and raises when its CRC fails or when the magic does not follow its
    last bit."""
    decomp: Decompressor = IN_PROCESS.bz2_decompressor()
    out = bytearray()
    # Shifted whole, which is faster than piece by piece. So each thread at work has
    # its block twice, and no block is larger than ``_MAX_PACKED``.
    data = shifted_bits(b"".join(pieces), shift, size)
    data = STREAM_HEADER + b"%d" % level + data
    while reserve(len(out) + _CALL):
        piece = decomp.decompress(data, _CALL)
        if not piece:
            return out or None
        out += piece
        data = b""
    return None


class Bzip2BlockFinder:
    """Offsets here are bits from the start of the source."""

    input: InputAhead

    def __init__(self, jobs: BlockJobs[bytearray]) -> None:
        self.jobs = jobs
        # The level of the stream being decoded, as its decompressor read it. Inside
        # one stream the finder starts with it.
        self.level: int | None = None
        self.restart(0)

    def restart(self, offset: int) -> None:
        self.jobs.clear()
        # The last bytes fed: a marker can go on in the next ones, and a stream header
        # is read once the marker after it is found.
        self._tail = b""
        self._bit = self._scanned = 8 * offset
        # Where the last marker was found, or the first byte fed.
        self._last = self._bit
        # The end of the last block large enough for a job, or the first byte fed.
        self._last_large = self._bit
        self._block: int | None = None
        self._level = self.level
        # Where a stream has just ended, so the next header starts. With no level read
        # yet, the decoder waits for the first header, and so does this.
        self._stream_end = self._bit if self.level is None else None

    @property
    def needs_from(self) -> int | None:
        return None if self._block is None else self._block // 8

    def give_up(self) -> None:
        self._block = None

    @property
    def full(self) -> bool:
        # A long way with no block a job could take, such as many small streams.
        return self._scanned - self._last_large > 8 * _MAX_PACKED or self.jobs.full

    def feed(self, data: bytes) -> None:
        held = self._tail + data
        last = self._bit + 8 * len(held) - MARKER_BITS + 1
        if last > self._scanned:
            first = self._scanned
            self._scanned = last
            for bit, magic, _crc in find_markers(
                held, first - self._bit, last - self._bit
            ):
                self._at_marker(self._bit + bit, magic == BLOCK_MAGIC, held)
        if self._scanned - self._last > 8 * _MAX_PACKED:
            # More than a block holds, or than there is between two streams.
            self._block = None
            if self._stream_end is not None:
                self._stream_end = self._level = None
        drop = (self._scanned - self._bit - HEADER_BITS) // 8
        if drop > 0:
            held = held[drop:]
            self._bit += 8 * drop
        self._tail = held

    def end(self) -> None:
        pass  # a stream's end marker has ended its last block

    def _at_marker(self, bit: int, is_block: bool, held: bytes) -> None:
        block, level = self._block, self._level
        self._last = bit
        if (
            block is not None
            and level is not None
            and 8 * _MIN_PACKED <= bit - block <= 8 * _MAX_PACKED
        ):
            self._last_large = bit
            start, shift = divmod(block, 8)
            through = -(-(bit + MAGIC_BITS - block) // 8)
            pieces = self.input.between(start, start + through + 1)
            self.jobs.add(
                (block, level),
                start,
                bit,
                functools.partial(_decode_block, pieces, shift, through, level),
            )
        if is_block:
            if self._stream_end is not None:
                self._level = self._header_level(self._stream_end, bit, held)
                self._stream_end = None
            self._block = bit
        else:
            self._block = None
            self._stream_end = -(-(bit + MARKER_BITS) // 8) * 8

    def _header_level(self, start: int, block: int, held: bytes) -> int | None:
        """The level of the stream whose header is at ``start``, when its first block
        is at ``block``."""
        at = (start - self._bit) // 8
        header = held[max(at, 0) : at + 4]
        if block - start != HEADER_BITS or not header.startswith(STREAM_HEADER):
            return None
        level = header[3] - 0x30
        return level if 1 <= level <= 9 else None
