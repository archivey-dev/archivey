"""PPMd, one stream at a time: 7z's PPMd7 (variant H) and ZIP method 98's PPMd8 (variant
I), with the :class:`lzma.LZMADecompressor` interface plus ``end_input()`` for the end of
the input."""

from archivey_speedups._speedups import PpmdDecompressor as Decompressor

__all__ = ["Decompressor"]
