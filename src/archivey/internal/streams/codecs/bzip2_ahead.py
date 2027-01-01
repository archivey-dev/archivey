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
from archivey.internal.streams.block_ahead import BlockJobs, Reserve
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
_CALL = 1 << 20


def _decode_block(
    data: bytes, shift: int, size: int, level: int, reserve: Reserve
) -> bytearray | None:
    """The block that starts at bit ``shift`` of ``data``. The ``size`` bytes from there
    hold it and the next marker's magic. ``bz2`` gives output only for a block that is
    whole, and raises when its CRC fails or when the magic does not follow its last
    bit."""
    decomp: Decompressor = IN_PROCESS.bz2_decompressor()
    out = bytearray()
    piece = decomp.decompress(
        STREAM_HEADER + b"%d" % level + shifted_bits(data, shift, size), _CALL
    )
    while piece:
        if not reserve(len(piece)):
            return None
        out += piece
        piece = decomp.decompress(b"", _CALL)
    return out or None


class Bzip2BlockFinder:
    """Offsets here are bits from the start of the source."""

    def __init__(self, jobs: BlockJobs[bytearray]) -> None:
        self.jobs = jobs
        # The level of the stream being decoded, as its decompressor read it. Inside
        # one stream the finder starts with it.
        self.level: int | None = None
        self.restart(0)

    def restart(self, offset: int) -> None:
        self.jobs.clear()
        self._data = bytearray()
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
    def full(self) -> bool:
        # A long way with no block a job could take, such as many small streams.
        return self._scanned - self._last_large > 8 * _MAX_PACKED or self.jobs.full

    def feed(self, data: bytes) -> None:
        held = self._data
        held += data
        self.jobs.found = len(held)
        last = self._bit + 8 * len(held) - MARKER_BITS + 1
        if last > self._scanned:
            first = self._scanned
            self._scanned = last
            for bit, magic, _crc in find_markers(
                held, first - self._bit, last - self._bit
            ):
                self._at_marker(self._bit + bit, magic == BLOCK_MAGIC)
        if self._scanned - self._last > 8 * _MAX_PACKED or not self.jobs.input_fits:
            # More than a block holds, or than there is between two streams, or than
            # the jobs may hold.
            self._block = None
            if self._stream_end is not None:
                self._stream_end = self._level = None
        # The stream header after an end is read once its first block is found.
        keep = self._scanned
        for bit in (self._block, self._stream_end):
            if bit is not None:
                keep = min(keep, bit)
        drop = (keep - self._bit) // 8
        if drop > 0:
            del held[:drop]
            self._bit += 8 * drop
        self.jobs.found = len(held)

    def end(self) -> None:
        pass  # a stream's end marker has ended its last block

    def _at_marker(self, bit: int, is_block: bool) -> None:
        block, level = self._block, self._level
        self._last = bit
        if block is not None:
            size = -(-(bit - block) // 8)
            if level is not None and size >= _MIN_PACKED:
                self._last_large = bit
                at = (block - self._bit) // 8
                through = -(-(bit + MAGIC_BITS - block) // 8)
                data = bytes(self._data[at : at + through + 1])
                self.jobs.add(
                    (block, level),
                    bit,
                    len(data),
                    functools.partial(
                        _decode_block,
                        data,
                        block % 8,
                        through,
                        level,
                    ),
                )
        if is_block:
            if self._stream_end is not None:
                self._level = self._header_level(self._stream_end, bit)
                self._stream_end = None
            self._block = bit
        else:
            self._block = None
            self._stream_end = -(-(bit + MARKER_BITS) // 8) * 8

    def _header_level(self, start: int, block: int) -> int | None:
        """The level of the stream whose header is at ``start``, when its first block
        is at ``block``."""
        at = (start - self._bit) // 8
        header = self._data[at : at + 4]
        if block - start != HEADER_BITS or not header.startswith(STREAM_HEADER):
            return None
        level = header[3] - 0x30
        return level if 1 <= level <= 9 else None
