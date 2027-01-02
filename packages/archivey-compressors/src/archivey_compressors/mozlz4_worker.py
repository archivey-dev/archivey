"""mozlz4's native decoder object: ``lz4.block.decompress``, which is a function, as a
method of a class that :meth:`archivey.formats.CodecCall.native` can build
(``MozLz4Handler.native`` names it).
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
