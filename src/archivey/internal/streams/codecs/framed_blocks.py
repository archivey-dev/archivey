"""Give a zstd or LZ4 frame decoder its input one block at a time.

libzstd and liblz4 write a block's last byte and go on to the next block's header in the
same call when they have that input. When the header is damaged that call raises, and
the binding drops the byte. :class:`BlockwiseFrameDecompressor` stops the input at each
block's end until the library has handed out all of the block, so damage behind an
intact block costs none of it. For the second decode up to an error only
(``FramedDecoder.stop_at_units``): an ordinary decode does not pay for a walk over the
block headers and a call per block. xz has its own (``xz_decoder``), as its blocks do
not all state their size.

The walk reads only sizes, and never judges the data: where it cannot follow the frame
(another format, a skippable frame, a reserved block type) the rest of the input goes on
uncut, and the library reports what is wrong with it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from archivey.internal.streams.codecs.zstd_framing import FRAME_MAGIC as ZSTD_MAGIC

if TYPE_CHECKING:
    # Under the check: ``archivey.formats`` imports the codec modules.
    from archivey.formats import Decompressor

_LZ4_MAGIC = b"\x04\x22\x4d\x18"
_MAGIC_SIZE = 4
_ZSTD_BLOCK_HEADER = 3
_LZ4_BLOCK_HEADER = 4


def _zstd_header_size(descriptor: int) -> int:
    """The size of a zstd frame header, magic included (RFC 8878 §3.1.1.1)."""
    single_segment = bool(descriptor & 0x20)
    window = 0 if single_segment else 1
    dictionary = (0, 1, 2, 4)[descriptor & 0x03]
    content_size = (1 if single_segment else 0, 2, 4, 8)[descriptor >> 6]
    return _MAGIC_SIZE + 1 + window + dictionary + content_size


def _zstd_block(header: bytes) -> tuple[int, bool] | None:
    """The size of a zstd block, header included, and whether it is the frame's last;
    ``None`` for the reserved block type (RFC 8878 §3.1.1.2)."""
    field = int.from_bytes(header, "little")
    kind = (field >> 1) & 3
    if kind == 3:
        return None
    # An RLE block stores one byte, and its size field is what that repeats to.
    stored = 1 if kind == 1 else field >> 3
    return _ZSTD_BLOCK_HEADER + stored, bool(field & 1)


def _lz4_header_size(flags: int) -> int:
    """The size of an LZ4 frame header, magic included: FLG, BD, the optional content
    size (FLG bit 3) and dictionary id (bit 0), and the header checksum."""
    return _MAGIC_SIZE + 3 + (8 if flags & 0x08 else 0) + (4 if flags & 0x01 else 0)


def _lz4_block(header: bytes, checksum: int) -> tuple[int, bool]:
    """The size of an LZ4 block, header and ``checksum`` included, and whether it is
    the end mark. The top bit of the size field marks a stored block, also one of no
    bytes, so only a field of 0 is the end mark."""
    field = int.from_bytes(header, "little")
    if not field:
        return _LZ4_BLOCK_HEADER, True
    return _LZ4_BLOCK_HEADER + (field & 0x7FFF_FFFF) + checksum, False


class BlockwiseFrameDecompressor:
    """``inner``, a one-frame decompressor fed nothing yet, given its input a block at
    a time. Anything but ``decompress``, ``eof``, ``unused_data`` and ``needs_input``
    is ``inner``'s own (``end_input``, ``block_starts``)."""

    def __init__(self, inner: Decompressor) -> None:
        self._inner = inner
        self._held = bytearray()
        # The last call filled its ``max_length``, so ``inner`` may hold more output.
        # lz4's ``needs_input`` does not say: it is true once the input is taken.
        self._full = False
        # What is left to give of the piece being given: the frame header, or a block.
        self._left = 0
        # Set where the walk ends: the rest of the input goes on as it comes.
        self._uncut = False
        self._zstd = False
        self._in_blocks = False
        self._lz4_checksum = 0

    def _start_piece(self) -> None:
        """Set ``_left`` or ``_uncut`` for the piece ``_held`` starts with; neither
        while the bytes that tell are not all there."""
        held = self._held
        if self._in_blocks:
            width = _ZSTD_BLOCK_HEADER if self._zstd else _LZ4_BLOCK_HEADER
            if len(held) < width:
                return
            header = bytes(held[:width])
            block = (
                _zstd_block(header)
                if self._zstd
                else _lz4_block(header, self._lz4_checksum)
            )
            if block is None:
                self._uncut = True
                return
            self._left, last = block
            # Past the last block comes at most the frame's checksum. It is not given
            # with the block, so a wrong one costs none of the block either.
            self._uncut = last
            return
        magic = bytes(held[:_MAGIC_SIZE])
        if not ZSTD_MAGIC.startswith(magic) and not _LZ4_MAGIC.startswith(magic):
            self._uncut = True
            return
        if len(held) <= _MAGIC_SIZE:
            return
        flags = held[_MAGIC_SIZE]
        self._zstd = magic == ZSTD_MAGIC
        if self._zstd:
            self._left = _zstd_header_size(flags)
        else:
            self._left = _lz4_header_size(flags)
            self._lz4_checksum = 4 if flags & 0x10 else 0
        self._in_blocks = True

    def _ready(self) -> int:
        """How many bytes of ``_held`` ``inner`` may be given next."""
        if not self._left and not self._uncut and self._held:
            self._start_piece()
        if self._left:
            return min(self._left, len(self._held))
        return len(self._held) if self._uncut else 0

    def _wants_input(self) -> bool:
        return self._inner.needs_input and not self._full

    def _next_input(self) -> bytes:
        size = self._ready()
        piece = bytes(self._held[:size])
        del self._held[:size]
        if self._left:
            self._left -= size
        return piece

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self._held += data
        while True:
            piece = self._next_input() if self._wants_input() else b""
            out = self._inner.decompress(piece, max_length)
            self._full = 0 <= max_length <= len(out)
            # Output goes out before a later block's input can raise.
            if out or self._inner.eof or self.needs_input:
                return out
            if not piece and not self._wants_input():
                return out  # it neither gives nor takes: the caller decides

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def unused_data(self) -> bytes:
        # lz4 reports no leftover as None.
        return (self._inner.unused_data or b"") + bytes(self._held)

    @property
    def needs_input(self) -> bool:
        return self._wants_input() and not self._ready()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
