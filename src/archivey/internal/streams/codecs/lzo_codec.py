"""Raw LZO1X as a member method: a SquashFS block, decoded whole to at most the size
the container gives.

LZO1X has no stream framing of its own, and its end marker (17, 0, 0) can also occur
inside the data, so the decompressor holds the input and decodes it when the input
ends (``end_input()``). A block is decoded by the decoder ``lzop_codec`` picks for a
``.lzo`` file: archivey-speedups' LZO1X kernel, else compress-utils when it is installed
and built with LZO1X, else archivey's decoder in Python.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with lzop in the compressors package (``openspec/changes/plugin-platform``).
Until the manifest exists, core's codec table names :class:`Lzo1xHandler` for the
``LZO`` method and loads it on the first decode
(``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from collections.abc import Callable
from typing import TYPE_CHECKING

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
)
from archivey.formats import CodecCall, CodecHandler
from archivey.internal.streams.codecs.lzo_decoder import LzoError
from archivey.internal.streams.codecs.lzop_codec import block_decoder

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)


def max_input(size: int) -> int:
    """The most input any decodable LZO1X stream takes for ``size`` bytes, so longer
    input is refused as it arrives rather than held.

    Only a literal run's instruction byte takes input that is not output; a run (4
    bytes or more, after the first) is always followed by a match of 3 bytes or more,
    which takes no more input than it writes. So at most one byte in 7 is extra, plus
    the first run's byte and the 3-byte end marker. liblzo2's ``lzo1x_worst_compress``
    (``size // 16``) bounds what its compressor writes, not what its decoder accepts,
    and a valid stream can be longer.
    """
    return size + size // 7 + 64 + 3


class Lzo1xDecompressor:
    """One raw LZO1X block, decoded once its input has ended.

    ``size`` is the most the block may decode to: a SquashFS block's decoded length is
    the block size or less. It also bounds the input held (:func:`max_input`). The
    container stores the block's length, so input that ends inside an instruction is
    a damaged block, not a cut-off one.
    """

    def __init__(self, decode_block: Callable[[bytes, int], bytes], size: int) -> None:
        self._decode_block = decode_block
        self._size = size
        self._max_input = max_input(size)
        self._in = bytearray()
        # The decoded block once the input has ended, and how much of it was returned.
        self._out: bytes | None = None
        self._pos = 0

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        out = self._out
        if out is None:
            if len(self._in) + len(data) > self._max_input:
                raise CorruptionError(
                    f"LZO block: over {self._max_input} bytes of input, more than "
                    f"LZO1X takes to store {self._size} bytes"
                )
            self._in += data
            return b""
        if data:
            # Nothing follows a block: archivey ends the input before it asks again.
            raise CorruptionError("LZO block: input after the block's end")
        start = self._pos
        end = len(out) if max_length < 0 else min(len(out), start + max_length)
        self._pos = end
        return out[start:end]

    def end_input(self) -> None:
        # Released before the decode, so the input is not held twice while it runs.
        data = bytes(self._in)
        self._in = bytearray()
        try:
            self._out = self._decode_block(data, self._size)
        except LzoError as exc:
            raise CorruptionError(f"LZO block: {exc}") from None

    @property
    def eof(self) -> bool:
        return self._out is not None and self._pos == len(self._out)

    @property
    def needs_input(self) -> bool:
        return self._out is None

    @property
    def unused_data(self) -> bytes:
        return b""


class Lzo1xHandler(CodecHandler):
    """Raw LZO1X with no header, as SquashFS stores a block. A member method only.

    Needs :attr:`~archivey.formats.CodecCall.size`: LZO1X does not store its decoded
    length, and the data may decode to at most that many bytes. A SquashFS block
    passes its block size, which a file's last block decodes to less than.
    """

    # No ``stream_format``: raw LZO1X is not a file format. Core's table gives its
    # method (``Codec.LZO``, ``CompressionAlgorithm.LZO``).
    concatenated = False
    native = "archivey.internal.streams.codecs.lzop_worker:LzoNative"
    native_errors = ("CompressError",)
    speedups = ("compress_utils",)

    @override
    def decompressor(self, call: CodecCall) -> Lzo1xDecompressor:
        size = call.size
        if size is None:
            raise UnsupportedFeatureError(
                "raw LZO1X data cannot be read without its decoded size"
            )
        call.check_decoder_memory(size, what="a raw LZO1X block's size")
        return Lzo1xDecompressor(block_decoder(call), size)

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # The decompressor raises ``CorruptionError`` itself.
        del exc
        return None
