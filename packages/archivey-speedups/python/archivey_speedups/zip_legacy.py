"""ZIP's DOS-era methods, one member at a time: Shrink (1), Reduce (2 to 5), Implode
(6) and PKWARE DCL Implode (10), with the :class:`lzma.LZMADecompressor` interface plus
``end_input()`` for the end of the input."""

from archivey_speedups._speedups import ZipLegacyDecompressor as Decompressor

__all__ = ["Decompressor"]
