"""LZ4: the frame format and the legacy format, as ``.lz4`` files and 7z coders.

A frame decodes in ``lz4.frame``; a legacy stream (``lz4 -l``), which ``lz4.frame``
does not read, decodes block by block in ``lz4.block``. Both come from one native
function (``lz4_worker.lz4_native``), and the caller's process isolation can put
what it builds in a decoder child. Each stream gets its own decompressor; a frame or
a legacy stream may follow another, and a skippable frame may come between them.

The legacy format is the one the ``lz4`` command wrote before the frame format
existed, and the one Linux kernel images and initramfs files still use
(``doc/lz4_Frame_format.md``, §Legacy frame)::

    02 21 4c 18   size(4, little-endian)  block   size(4)  block   …

There is no frame header, no checksum and no end mark. Every block is compressed on its
own from at most 8 MiB of input, so it decodes on its own and nothing carries over from
one block to the next. The stream ends where the input does, or at a size field no
writer could have produced: over ``LZ4_COMPRESSBOUND(8 MiB)``, which is how the ``lz4``
command finds another frame's magic after a legacy one (``LZ4IO_decodeLegacyStream`` in
``programs/lz4io.c``). A zero size ends it too, as zeros after a stream are padding.

**What the archive can make this allocate.** The size field is 32 bits, so a crafted
stream can declare a 4 GiB block, and a decoder that believed it would buffer that much
before decoding a byte. A size over the bound is not a block here, so the compressed
input held for one block never exceeds about 8 MiB, and each block decodes into an
8 MiB buffer whatever its header says. Both numbers are the format's, not the
archive's, so there is nothing for :class:`~archivey.config.DecoderLimits` to cap.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the compressors package (``openspec/changes/plugin-platform``). Until
the manifest exists, core's codec table names :class:`Lz4Handler` and loads it on the
first decode (``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    BlockStart,
    CodecCall,
    CodecHandler,
    FrameCheck,
    Magic,
    NativeError,
    StreamChecksumError,
)

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

LZ4_FRAME_MAGIC = b"\x04\x22\x4d\x18"
LEGACY_MAGIC = b"\x02\x21\x4c\x18"
# The 16 magics of a skippable frame, which holds no content.
SKIPPABLE_MAGICS = tuple(bytes([b]) + b"\x2a\x4d\x18" for b in range(0x50, 0x60))
LEGACY_BLOCK_SIZE = 8 * 2**20
# LZ4_COMPRESSBOUND(8 MiB) in lz4.h: the largest compressed block a writer can emit.
LEGACY_BLOCK_BOUND = LEGACY_BLOCK_SIZE + LEGACY_BLOCK_SIZE // 255 + 16

# The state of a block a decode can start at in a legacy stream (``BlockStart.state``).
LEGACY_BLOCK = "lz4-legacy-block"

_SIZE_FIELD = 4
# What ``_block_end`` returns for a size field that ends the stream.
_STREAM_END = -1


def _frame_has_checksum(head: bytes) -> bool | None:
    """Whether an LZ4 frame checks every byte: its FLG byte (after the magic) sets the
    content checksum (bit 2) or the block checksum (bit 4), which then covers every
    block. liblz4 checks both when set. A legacy stream carries no checksum; a
    skippable frame holds no content (``None``)."""
    if head[:4] == LZ4_FRAME_MAGIC:
        return bool(head[4] & 0x14)
    if head[:4] == LEGACY_MAGIC:
        return False
    return None


class Lz4LegacyDecompressor:
    """One legacy LZ4 stream, behind the one-stream decompressor interface.

    ``eof`` is set at a size field that ends the stream, and by :meth:`end_input`
    when the input ends where the stream may. ``decode_block`` decodes one block
    into a buffer of the given size; a damaged one raises what it raises.
    """

    def __init__(
        self,
        decode_block: Callable[[bytes, int], bytes],
        *,
        restart: BlockStart | None = None,
    ) -> None:
        self._decode_block = decode_block
        # Starts with the magic until it has been checked.
        self._input = bytearray()
        self._magic_checked = False
        self._output = memoryview(b"")
        self.eof = False
        self.unused_data = b""
        # Input bytes parsed and output bytes decoded since this decompressor started,
        # and the blocks begun since :meth:`block_starts` last asked.
        self._consumed = 0
        self._decoded = 0
        self._block_starts: list[BlockStart] = []
        if restart is not None:
            # Starts inside a stream: the input begins at a block's size field.
            assert restart.state == LEGACY_BLOCK
            self._magic_checked = True

    def block_starts(self) -> list[BlockStart]:
        """The blocks decoded since the last call: their input and output offsets from
        this decompressor's start, and :data:`LEGACY_BLOCK`. Every block is compressed
        on its own and nothing carries over, so a decode can start at any block."""
        starts, self._block_starts = self._block_starts, []
        return starts

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self.eof:
            raise EOFError("End of stream already reached")
        self._input += data
        out = bytearray()
        while True:
            if self._output:
                room = len(self._output) if max_length < 0 else max_length - len(out)
                out += self._output[:room]
                self._output = self._output[room:]
                if not self._output:
                    # An empty slice still holds the whole block's buffer.
                    self._output = memoryview(b"")
            if max_length >= 0 and len(out) >= max_length:
                break
            if not self._next_block():
                break
        return bytes(out)

    def _block_end(self) -> int | None:
        """Where the next block ends in ``_input``, read from its size field.

        ``None`` while the magic or the size field is not all buffered, and
        ``_STREAM_END`` for a size that ends the stream: zero, or more than any
        writer emits.
        """
        if not self._magic_checked:
            if len(self._input) < len(LEGACY_MAGIC):
                return None
            if self._input[: len(LEGACY_MAGIC)] != LEGACY_MAGIC:
                raise CorruptionError(
                    "Error reading lz4 stream: not a legacy LZ4 stream (bad magic)"
                )
            del self._input[: len(LEGACY_MAGIC)]
            self._consumed += len(LEGACY_MAGIC)
            self._magic_checked = True
        if len(self._input) < _SIZE_FIELD:
            return None
        size = int.from_bytes(self._input[:_SIZE_FIELD], "little")
        if size == 0 or size > LEGACY_BLOCK_BOUND:
            return _STREAM_END
        return _SIZE_FIELD + size

    def _next_block(self) -> bool:
        """Decode the next buffered block into ``_output``; False when there is none."""
        end = self._block_end()
        if end is None:
            return False
        if end == _STREAM_END:
            self.eof = True
            self.unused_data = bytes(self._input)
            self._input.clear()
            return False
        if len(self._input) < end:
            return False
        block = bytes(self._input[_SIZE_FIELD:end])
        del self._input[:end]
        self._output = memoryview(self._decode_block(block, LEGACY_BLOCK_SIZE))
        if self._output:
            self._block_starts.append(
                BlockStart(self._consumed, self._decoded, LEGACY_BLOCK)
            )
        self._consumed += end
        self._decoded += len(self._output)
        return True

    @property
    def needs_input(self) -> bool:
        if self.eof or self._output:
            return self.eof
        end = self._block_end()
        return end is None or (end != _STREAM_END and len(self._input) < end)

    def end_input(self) -> None:
        """The input ended: the stream is complete when that is between blocks, or in
        zeros after one.

        The format has no end mark, so a stream cut exactly between two blocks is
        complete by this test too: that truncation cannot be seen, and the read comes
        out short with no error, as it does with ``lz4 -dc``.
        """
        if (
            self._magic_checked
            and not self.eof
            and not self._output
            and not self._input.strip(b"\x00")
        ):
            self.eof = True
            self._input.clear()


class Lz4Decompressor:
    """One LZ4 stream of either kind, picked from its first four bytes.

    A legacy magic gets :class:`Lz4LegacyDecompressor`; anything else goes to
    ``lz4.frame``, so a file that is not LZ4 fails with that library's own error.
    ``native`` builds the native object (:meth:`CodecCall.native`) once the kind is
    known.
    """

    def __init__(
        self, native: Callable[[str], Any], *, restart: BlockStart | None = None
    ) -> None:
        self._native = native
        self._head = b""
        self._inner: Any = None
        # The last call returned all it was asked for, so more may wait inside.
        self._filled = False
        if restart is not None:
            # Only a legacy stream's blocks are reported, so a restart is inside one.
            self._inner = self._legacy(restart)

    def _legacy(self, restart: BlockStart | None = None) -> Lz4LegacyDecompressor:
        blocks = self._native("block")
        return Lz4LegacyDecompressor(blocks.decompress_block, restart=restart)

    def _pick(self, data: bytes) -> bytes:
        """Choose the decompressor once ``data`` tells; return what it should be fed."""
        data = self._head + data
        if len(data) < len(LEGACY_MAGIC) and LEGACY_MAGIC.startswith(data):
            self._head = data
            return b""
        self._head = b""
        if data.startswith(LEGACY_MAGIC):
            self._inner = self._legacy()
        else:
            self._inner = self._native("frame")
        return data

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._inner is None:
            data = self._pick(data)
            if self._inner is None:
                return b""
        out = self._inner.decompress(data, max_length)
        self._filled = 0 <= max_length <= len(out)
        return out

    @property
    def eof(self) -> bool:
        return self._inner is not None and bool(self._inner.eof)

    @property
    def unused_data(self) -> bytes:
        if self._inner is None:
            return b""
        return self._inner.unused_data or b""

    @property
    def needs_input(self) -> bool:
        if self._inner is None:
            return True
        # ``lz4.frame`` asks for input once it has taken what it was given, also while
        # it holds output past ``max_length``: a call with no input gives that first.
        return not self._filled and bool(self._inner.needs_input)

    def end_input(self) -> None:
        if isinstance(self._inner, Lz4LegacyDecompressor):
            self._inner.end_input()

    def block_starts(self) -> list[BlockStart]:
        """A legacy stream's blocks; a frame reports none."""
        if isinstance(self._inner, Lz4LegacyDecompressor):
            return self._inner.block_starts()
        return []


class Lz4Handler(CodecHandler):
    """LZ4 frames and legacy streams, in any order, with skippable frames between."""

    # No ``stream_format``: LZ4 keeps the built-in ``StreamFormat.LZ4``, which a
    # handler cannot declare and ``register_codec`` would refuse. Core's table gives
    # it, with the lz4 requirement and the check for a payload behind a shell script
    # (``core_handler``).
    magic = (
        Magic(0, LZ4_FRAME_MAGIC),
        # The legacy stream ``lz4 -l`` writes, and Linux kernel images use.
        Magic(0, LEGACY_MAGIC),
    )
    # Every frame is content, in a .lz4 file and in a 7z coder alike: the LZ4 frame
    # format lets frames be appended. A skippable frame may come between them.
    further_stream_magic = (LZ4_FRAME_MAGIC, LEGACY_MAGIC, *SKIPPABLE_MAGICS)
    frame_check = FrameCheck(head=5, judge=_frame_has_checksum)
    # A legacy stream's blocks: every block is compressed on its own, so a decode can
    # start at any block. A frame reports none: a decode that starts inside a frame
    # could not check its xxHash32 checksums.
    restart_points = True
    native = "archivey.internal.streams.codecs.lz4_worker:lz4_native"
    native_errors = ("RuntimeError", "LZ4BlockError")

    @override
    def decompressor(self, call: CodecCall) -> Lz4Decompressor:
        # A frame or a legacy stream, whichever the data starts with.
        return Lz4Decompressor(call.native, restart=call.restart)

    @override
    def further_stream_restarts(self, head: bytes) -> bool:
        # A further frame is a seek point; a legacy stream's first block is one
        # already, and a skippable frame has no output.
        return head.startswith(LZ4_FRAME_MAGIC)

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if not isinstance(exc, NativeError):
            return None
        message = exc.message or exc.type_name
        if exc.type_name == "RuntimeError" and message.startswith("LZ4"):
            if "headerVersion_wrong" in message:
                # The frame's version bits are not 01, the only version the LZ4 frame
                # format defines; the lz4 CLI's decoder refuses it the same way.
                return UnsupportedFeatureError(
                    f"Unsupported lz4 frame version: {message}; a damaged header "
                    "reads the same way"
                )
            if "contentChecksum" in message:
                # The frame's content checksum, over everything the frame decoded; a
                # block checksum covers one block and stays a plain corruption.
                return StreamChecksumError(f"Error reading lz4 stream: {message}")
            return CorruptionError(f"Error reading lz4 stream: {message}")
        if exc.type_name == "LZ4BlockError":
            # A block of a legacy stream; it has no checksum to fail.
            return CorruptionError(f"Error reading lz4 stream: {message}")
        return None


__all__ = [
    "LEGACY_BLOCK",
    "LEGACY_BLOCK_BOUND",
    "LEGACY_BLOCK_SIZE",
    "LEGACY_MAGIC",
    "Lz4Decompressor",
    "Lz4Handler",
    "Lz4LegacyDecompressor",
]
