"""LHA's compressed methods (``-lh1-``, ``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``,
``-lzs-``, ``-lz5-``), ARJ's methods 1 to 3 (``"arj"``) and 4 (``"arj4"``), and Zoo's
LZW (``"zoo_lzw"``), one member at a time, with the :class:`lzma.LZMADecompressor`
interface plus ``flush()`` for the end of the input and ``ends_clean`` for whether
anything but zero bits follows the member's data."""

from archivey_speedups._speedups import LzhDecompressor as Decompressor

__all__ = ["Decompressor"]
