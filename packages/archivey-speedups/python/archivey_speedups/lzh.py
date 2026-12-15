"""LHA's static-Huffman methods (``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``) and ARJ's
methods 1 to 3 (``"arj"``), one member at a time, with the
:class:`lzma.LZMADecompressor` interface plus ``flush()`` for the end of the input."""

from archivey_speedups._speedups import LzhDecompressor as Decompressor

__all__ = ["Decompressor"]
