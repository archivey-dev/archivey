"""Brotli (RFC 7932), one stream at a time, with the :class:`lzma.LZMADecompressor`
interface: ``unused_data`` is the input after the stream's end."""

from archivey_speedups._speedups import BrotliDecompressor as Decompressor

__all__ = ["Decompressor"]
