"""LZ4's native decoder object: ``lz4.frame``'s frame decompressor and
``lz4.block``'s block function behind one class, which
:meth:`archivey.formats.CodecCall.native` can build in process or in a decoder child
(``Lz4Handler.native`` names it).

It imports ``lz4`` and nothing else, no ``archivey`` module included: a decoder child
loads this file by path (``decoder_worker._load_native``), and importing any
``archivey`` module would import the whole package into every child. It moves with
LZ4 to its package (``openspec/changes/plugin-platform``).
"""

from __future__ import annotations

from typing import Any


class Lz4Native:
    """One LZ4 frame's decompressor (``kind="frame"``), or a decoder of the blocks of
    a legacy stream (``kind="block"``), which ``lz4.frame`` does not read."""

    def __init__(self, kind: str) -> None:
        self._frame: Any = None
        if kind == "frame":
            import lz4.frame

            self._frame = lz4.frame.LZ4FrameDecompressor()
        elif kind == "block":
            import lz4.block

            self._block = lz4.block.decompress
        else:
            raise ValueError(f"Lz4Native kind is 'frame' or 'block', not {kind}")

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        """The frame's next output, as ``LZ4FrameDecompressor.decompress`` gives it;
        raises ``RuntimeError`` for a damaged frame."""
        return self._frame.decompress(data, max_length)

    def decompress_block(self, block: bytes, uncompressed_size: int) -> bytes:
        """One legacy block decoded into a buffer of ``uncompressed_size`` bytes;
        raises ``lz4.block.LZ4BlockError`` when it is damaged or decodes to more."""
        return self._block(block, uncompressed_size=uncompressed_size)

    @property
    def eof(self) -> bool:
        return bool(self._frame is not None and self._frame.eof)

    @property
    def needs_input(self) -> bool:
        return bool(self._frame is None or self._frame.needs_input)

    @property
    def unused_data(self) -> bytes:
        if self._frame is None:
            return b""
        # lz4.frame keeps None until it has some.
        return self._frame.unused_data or b""
