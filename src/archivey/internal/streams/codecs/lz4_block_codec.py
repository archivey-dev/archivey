"""A raw LZ4 block as a block format stores it (a SquashFS block): no frame, decoded
whole to at most the size the container gives.

The block is held until the input ends and then decoded by ``lz4.block`` through
``call.native()`` (``mozlz4_worker.Lz4Block``, mozlz4's native object), in this
process or in a decoder child as the caller's process isolation says.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with lz4 and mozlz4 in the compressors package
(``openspec/changes/plugin-platform``). Until the manifest exists, core's codec table
names :class:`Lz4BlockHandler` for a block call's ``LZ4``
(``ReaderContext.decompress_block``) and loads it on the first decode
(``internal/streams/codecs/core_handler.py``).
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
from archivey.formats import CodecCall, CodecHandler, NativeError

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)


# The most an LZ4 block decodes to per byte of it, and the largest buffer size
# ``lz4.block.decompress`` takes (a C ``int``).
_MAX_RATIO = 255
_INT_MAX = 2**31 - 1


class Lz4BlockDecompressor:
    """One raw LZ4 block, decoded once its input has ended, to at most ``size``
    bytes. ``native`` builds the ``lz4.block`` decoder object (``call.native``).

    The input is not bounded here: a block call hands over bytes its reader has read
    and bounded already (a SquashFS block is no longer than the block size)."""

    def __init__(self, native: Callable[[], Any], size: int) -> None:
        # ``size`` is a cap the caller gives, up to ``max_decoder_memory``, and
        # ``lz4.block`` takes the buffer it decodes into as a C ``int`` and allocates
        # it whole. :meth:`end_input` asks for no more than the block can decode to.
        self._native = native
        self._size = size
        self._in = bytearray()
        self._out: bytes | None = None
        self._pos = 0

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        out = self._out
        if out is None:
            self._in += data
            return b""
        if data:
            raise CorruptionError("LZ4 block: input after the block's end")
        start = self._pos
        end = len(out) if max_length < 0 else min(len(out), start + max_length)
        self._pos = end
        return out[start:end]

    def end_input(self) -> None:
        data = bytes(self._in)
        self._in = bytearray()
        # An LZ4 sequence decodes to at most 255 bytes per byte it holds (each
        # length byte adds at most 255), so a buffer of ``_MAX_RATIO * len(data)``
        # bytes holds any block this input can be, and no buffer passes ``INT_MAX``.
        capacity = min(self._size, _MAX_RATIO * len(data), _INT_MAX)
        try:
            self._out = self._native().decompress(data, capacity)
        except NativeError as exc:
            raise CorruptionError(
                f"LZ4 block: {exc.message or exc.type_name}"
            ) from None

    @property
    def eof(self) -> bool:
        return self._out is not None and self._pos == len(self._out)

    @property
    def needs_input(self) -> bool:
        return self._out is None

    @property
    def unused_data(self) -> bytes:
        return b""


class Lz4BlockHandler(CodecHandler):
    """A raw LZ4 block with no frame, as SquashFS stores one. A block method only.

    Needs :attr:`~archivey.formats.CodecCall.size`, the most the block may decode
    to: an LZ4 block does not store its decoded length.
    """

    # No ``stream_format``: a raw block is not a file format. Core's table gives it.
    concatenated = False
    requires = ("lz4",)
    native = "archivey.internal.streams.codecs.mozlz4_worker:Lz4Block"
    native_errors = ("LZ4BlockError",)

    @override
    def decompressor(self, call: CodecCall) -> Lz4BlockDecompressor:
        size = call.size
        if size is None:
            raise UnsupportedFeatureError(
                "a raw LZ4 block cannot be read without its decoded size"
            )
        call.check_decoder_memory(size, what="a raw LZ4 block's size")
        return Lz4BlockDecompressor(call.native, size)

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # The decompressor raises ``CorruptionError`` itself.
        del exc
        return None
