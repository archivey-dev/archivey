"""xz blocks decoded on threads: the :class:`BlockFinder` for ``block_ahead``, and the
decompressor that takes their output.

``xz -T`` writes each block's sizes into its header, so the finder steps from one block
to the next. A block without them, which ``xz`` writes when it uses one thread, ends the
search until the decoder reaches a block that has them.

liblzma decodes whole streams only, and checks a stream's index against the blocks it
decoded. So a block decodes behind a stream header, index and footer made for it alone,
and :class:`XzBlocksDecompressor` checks the real index and footer once it took a block.
"""

from __future__ import annotations

import functools
import lzma
import zlib
from typing import TYPE_CHECKING, cast

from archivey.exceptions import CorruptionError
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead, Reserve
from archivey.internal.streams.codecs.xz_decoder import (
    _STREAM_FOOTER_SIZE,
    STREAM_HEADER_SIZE,
    _block_dictionary,
    _check_size,
    _parse_xz_footer,
    _ReservedFooterFlagsError,
    _XzBlockWalker,
    block_sizes,
    new_capped_decompressor,
    single_block_end,
    synthetic_stream_header,
)
from archivey.internal.streams.decompressor_stream import release_decoder

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.config import DecoderLimits

# A block with less input than this decodes faster than a thread takes it over.
_MIN_PACKED = 8 << 10
# The largest block header.
_MAX_HEADER = 1024
# Each thread holds this much output twice.
_CALL = 1 << 18


def _decode_block(
    pieces: list[memoryview],
    check: int,
    unpadded: int,
    size: int,
    limits: DecoderLimits,
    reserve: Reserve,
) -> bytearray | None:
    """The block in ``pieces``, from its header to its check, when liblzma accepts all
    of it. Its header gives ``size``, and liblzma holds the block to that."""
    decomp = new_capped_decompressor(limits)
    out = bytearray(size)
    done = 0
    for data in (
        synthetic_stream_header(check),
        *pieces,
        single_block_end(check, unpadded, size),
    ):
        # liblzma takes a view as it is. A copy would be one more of each piece.
        piece = decomp.decompress(cast("bytes", data), _CALL)
        while piece:
            if done + len(piece) > size or not reserve(size):
                return None
            out[done : done + len(piece)] = piece
            done += len(piece)
            piece = b"" if decomp.eof else decomp.decompress(b"", _CALL)
    return out if decomp.eof and done == size else None


class XzBlockFinder:
    """``origin`` is where the source starts in the file. Offsets here are in the file,
    as :class:`~.xz_decoder._XzState` counts, and so are the keys of the jobs."""

    input: InputAhead

    def __init__(
        self, jobs: BlockJobs[bytearray], limits: DecoderLimits, origin: int = 0
    ) -> None:
        self.jobs = jobs
        self._limits = limits
        self._origin = origin
        # Where the block after the one the decoder is in starts, and the check of its
        # stream.
        self._after: int | None = None
        self._check = 0
        # Where the next block starts, or ``None`` while that is not known.
        self._next: int | None = None
        # How far the input has to come before the block there is looked at again.
        self._need = 0
        # No job takes the block before ``_next``.
        self._passing = False
        self.restart(0)

    def restart(self, offset: int) -> None:
        self.jobs.clear()
        self._go_on(offset)

    def _go_on(self, read_to: int) -> None:
        """Look for blocks from the one after the decoder's, if it is still to come."""
        self._next = None
        self._passing = False
        if self._after is not None and self._after >= self._origin + read_to:
            self._step_to(self._after)

    def _step_to(self, start: int) -> None:
        self._next = start
        self._need = start + 1

    def decompressor(
        self, inner: Decompressor, check: int, start: int
    ) -> XzBlocksDecompressor:
        """The decompressor of the stream at ``start``, whose header ``inner`` has."""
        return XzBlocksDecompressor(inner, check, start, self, self._limits)

    def reached(self, at: int, header: bytes, check: int) -> int | None:
        """The decoder is at the block at ``at``: where that ends, if it has a job."""
        self._check = check
        sizes = block_sizes(header)
        self._after = None
        if sizes is not None:
            self._after = at + len(header) + _padded(sizes[0]) + _check_size(check)
        if self._next is None:
            self._go_on(self.input.read_to)
        return self.jobs.end_of(at)

    @property
    def needs_from(self) -> int | None:
        return None if self._next is None else self._next - self._origin

    def give_up(self) -> None:
        self._next = None

    @property
    def full(self) -> bool:
        if self._next is None or self.jobs.full:
            return True
        # The input up to there is held for the decoder, which is in the block before.
        # Not past a block that no job takes: the next one may be the same.
        return self._passing and self._next > self._origin + self.input.read_to

    def feed(self, data: bytes) -> None:
        read_to = self._origin + self.input.read_to
        while self._next is not None and self._need <= read_to:
            self._at_block(self._next, read_to)

    def end(self) -> None:
        pass  # a stream's last block ends before its index

    def _at_block(self, start: int, read_to: int) -> None:
        """Read the block at ``start`` and move ``_next`` past it, or ``_need`` to where
        what is still to come of it ends."""
        at = start - self._origin
        header = b"".join(self.input.between(at, at + _MAX_HEADER))
        size = (header[0] + 1) * 4
        if header[0] == 0:  # the index
            self._next = None
            return
        if size > len(header):
            self._need = start + size
            return
        header = header[:size]
        sizes = block_sizes(header)
        if sizes is None:
            self._next = None
            return
        packed, unpacked = sizes
        check_size = _check_size(self._check)
        whole = size + _padded(packed) + check_size
        dictionary = _block_dictionary(header) or 0
        self._passing = not (
            whole >= _MIN_PACKED
            and unpacked
            and self.jobs.fits(whole, unpacked, dictionary)
        )
        if not self._passing:
            if start + whole > read_to:
                self._need = start + whole
                return
            self.jobs.add(
                start,
                at,
                start + whole,
                functools.partial(
                    _decode_block,
                    self.input.between(at, at + whole),
                    self._check,
                    size + packed + check_size,
                    unpacked,
                    self._limits,
                ),
                size=unpacked,
                memory=dictionary,
            )
        self._step_to(start + whole)


def _padded(size: int) -> int:
    return size + -size % 4


class XzBlocksDecompressor:
    """One xz stream, some of whose blocks threads decoded.

    ``inner`` is given its input a block at a time. At each block's start this takes the
    block from its job, and drops ``inner``, which has not seen it. A block without one
    is decoded by ``inner``, or by a new one behind a stream header made for it. liblzma
    then cannot check the stream's index and footer, so :meth:`_read_index` does."""

    def __init__(
        self,
        inner: Decompressor,
        check: int,
        start: int,
        finder: XzBlockFinder,
        limits: DecoderLimits,
    ) -> None:
        self._inner: Decompressor | None = inner
        self._check = check
        self._start = start
        self._finder = finder
        self._limits = limits
        # Finds where each block ends, and compares the index to the blocks.
        # Until a block is taken it may give up on tiny chunks: ``inner`` then decodes
        # the rest of the stream, and checks its index.
        self._walker = _XzBlockWalker(check)
        self._walker.keep_ended = False
        self._walker.checks_only = True
        # Input not used yet, and its offset in the stream.
        self._held = bytearray()
        self._pos = STREAM_HEADER_SIZE
        # The block end the input was last cut at, until what starts there is known.
        self._boundary: int | None = self._pos
        # What is held is too little to go on with.
        self._waits = False
        # The output of a block taken, not given out yet.
        self._ready = memoryview(b"")
        self._took = False
        # The index bytes dropped from ``_held``, and their CRC so far.
        self._index_read = 0
        self._index_crc = 0
        self.eof = False
        self.unused_data = b""

    @property
    def needs_input(self) -> bool:
        if self.eof or self._ready:
            return False
        if self._inner is not None and not self._inner.needs_input:
            return False
        return self._waits or not self._held

    def close(self) -> None:
        inner, self._inner = self._inner, None
        self._ready = memoryview(b"")
        if inner is not None:
            release_decoder(inner)

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self.eof:
            raise EOFError("Already at end of stream")
        if data:
            self._walker.feed(data)
            self._held += data
        self._waits = False
        while True:
            if self._ready:
                size = len(self._ready) if max_length < 0 else max_length
                out = bytes(self._ready[:size])
                # An empty rest would keep the whole block.
                self._ready = self._ready[size:] or memoryview(b"")
                return out
            inner = self._inner
            # ``inner`` has given out all of what it took.
            drained = inner is None or inner.needs_input
            if drained and self._boundary is not None:
                if not self._at_boundary():
                    self._waits = True
                    return b""
                continue
            if drained and self._took and self._pos == self._walker.index_at:
                self._waits = not self._read_index()
                return b""
            assert inner is not None
            out = inner.decompress(
                self._next_input() if inner.needs_input else b"", max_length
            )
            if inner.eof:
                self._finder.jobs.decoder_takes(0)
                self.eof = True
                self.unused_data = inner.unused_data + bytes(self._held)
            if out or self.eof or self.needs_input:
                return out

    def _next_input(self) -> bytes:
        """The input held, up to the end of the block it starts in."""
        if self._walker.uncut_from is not None and not self._took:
            # Blocks of chunks this small have no jobs. ``inner`` gets the rest as it
            # comes: input held back here is input the walk that names a damaged block
            # (``_XzState._fail_in_stream``) has gone past when it fails.
            piece = bytes(self._held)
            self._finder.jobs.decoder_takes(None)  # it meets blocks unseen here
            self._use(len(piece))
            return piece
        ends = self._walker.block_ends
        size = len(self._held)
        if ends:
            end = ends[0][1]
            if end - self._pos <= size:
                size = end - self._pos
                self._boundary = end
        piece = bytes(self._held[:size])
        self._use(size)
        return piece

    def _use(self, size: int) -> None:
        del self._held[:size]
        self._pos += size
        ends = self._walker.block_ends
        while ends and ends[0][1] <= self._pos:
            ends.popleft()

    def _at_boundary(self) -> bool:
        """Read what starts at ``_boundary``: take the block, or have ``_inner`` ready
        for it. ``False`` when more input is needed for that."""
        held = self._held
        if not held:
            return False
        if held[0] == 0:  # the index
            self._boundary = None
            return True
        size = (held[0] + 1) * 4
        if len(held) < size:
            return False
        at = self._start + self._pos
        end = self._finder.reached(at, bytes(held[:size]), self._check)
        if end is not None and not self._walker.gave_up:
            if len(held) < end - at:
                return False
            out = self._finder.jobs.take(at)
            if out is not None:
                self._use(end - at)
                self._boundary = self._pos
                self._ready = memoryview(out)
                self._took = True
                self._walker.checks_only = False
                if self._inner is not None:
                    release_decoder(self._inner)
                    self._inner = None
                    self._finder.jobs.decoder_takes(0)
                return True
        self._boundary = None
        self._finder.jobs.decoder_takes(_block_dictionary(bytes(held[:size])))
        if self._inner is None:
            self._inner = new_capped_decompressor(self._limits)
            self._inner.decompress(synthetic_stream_header(self._check))
        return True

    def _read_index(self) -> bool:
        """Check the stream's index and footer as liblzma does, and end the stream.
        ``False`` when more input is needed for that."""
        walker, held = self._walker, self._held
        if walker.failed:
            raise _corrupt()
        # The padding and the CRC, the last 8 bytes or less, are looked at below.
        if not walker.done:
            size = len(held) - 8
            if size > 0:
                self._index_crc = zlib.crc32(bytes(held[:size]), self._index_crc)
                del held[:size]
                self._index_read += size
            return False
        assert walker.index_at is not None
        size = walker.index_end - walker.index_at
        left = size - self._index_read
        if len(held) < left + _STREAM_FOOTER_SIZE:
            return False
        padding = walker.index_padding
        crc = zlib.crc32(bytes(held[: left - 4]), self._index_crc)
        if crc != int.from_bytes(held[left - 4 : left], "little") or any(
            held[left - 4 - padding : left - 4]
        ):
            raise _corrupt()
        try:
            check, backward = _parse_xz_footer(
                bytes(held[left : left + _STREAM_FOOTER_SIZE])
            )
        except _ReservedFooterFlagsError as exc:
            raise lzma.LZMAError("Invalid or unsupported options") from exc
        except CorruptionError as exc:
            raise _corrupt() from exc
        if check != self._check or backward != size:
            raise _corrupt()
        self.eof = True
        self.unused_data = bytes(held[left + _STREAM_FOOTER_SIZE :])
        return True


def _corrupt() -> lzma.LZMAError:
    """What liblzma raises for an index or a footer that does not hold."""
    return lzma.LZMAError("Corrupt input data")
