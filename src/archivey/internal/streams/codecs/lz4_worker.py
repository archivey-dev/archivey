"""LZ4's native decoder objects: ``lz4.frame``'s frame decompressor, or
``lz4.block``'s block function, from one function, which
:meth:`archivey.formats.CodecCall.native` calls in process or in a decoder child
(``Lz4Handler.native`` names it).

It imports ``lz4`` and nothing else, no ``archivey`` module included: a decoder child
loads this file by path (``decoder_worker._load_native``), and importing any
``archivey`` module would import the whole package into every child. It moves with
LZ4 to its package (``openspec/changes/plugin-platform``).
"""

from __future__ import annotations

from typing import Any

_frame_decompressor: Any = None
_block_decompress: Any = None


def lz4_native(kind: str) -> Any:
    """One LZ4 frame's decompressor, ``lz4.frame``'s own (``kind="frame"``), or a
    decoder of the blocks of a legacy stream (``kind="block"``), which ``lz4.frame``
    does not read.

    A function, not a class: a frame's object is the library's, with no layer of
    ours around it, and a stream of many small frames builds one per frame."""
    global _frame_decompressor
    if kind == "frame":
        if _frame_decompressor is None:
            import lz4.frame

            _frame_decompressor = lz4.frame.LZ4FrameDecompressor
        return _frame_decompressor()
    if kind == "block":
        return Lz4Blocks()
    raise ValueError(f"lz4_native kind is 'frame' or 'block', not {kind}")


class Lz4Blocks:
    """The blocks of a legacy stream, decoded by ``lz4.block``."""

    def __init__(self) -> None:
        global _block_decompress
        if _block_decompress is None:
            import lz4.block

            _block_decompress = lz4.block.decompress
        self._block = _block_decompress

    def decompress_block(self, block: bytes, uncompressed_size: int) -> bytes:
        """One legacy block decoded into a buffer of ``uncompressed_size`` bytes;
        raises ``lz4.block.LZ4BlockError`` when it is damaged or decodes to more."""
        return self._block(block, uncompressed_size=uncompressed_size)
