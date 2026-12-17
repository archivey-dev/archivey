"""mozlz4's native decoder object: ``lz4.block.decompress``, which is a function, as a
method of a class that :meth:`archivey.formats.CodecCall.native` can build in process
or in a decoder child (``MozLz4Handler.native`` names it).

It imports ``lz4.block`` and nothing else, no ``archivey`` module included: a decoder
child loads this file by path (``decoder_worker._load_native``), and importing any
``archivey`` module would import the whole package into every child. It moves with
mozlz4 to its package (``openspec/changes/plugin-platform``).
"""

from __future__ import annotations


class Lz4Block:
    """One raw LZ4 block decoder, as ``lz4.block`` offers it."""

    def __init__(self) -> None:
        import lz4.block

        self._decompress = lz4.block.decompress

    def decompress(self, block: bytes, uncompressed_size: int) -> bytes:
        """``block`` decoded into a buffer of ``uncompressed_size`` bytes; raises
        ``lz4.block.LZ4BlockError`` when it is damaged or decodes to more."""
        return self._decompress(block, uncompressed_size=uncompressed_size)
