"""LHA's static-Huffman methods and ARJ's methods 1 to 3 in Python, as
``archivey_speedups.lzh``. The twin lives with the LHA and ARJ readers, which leave
core with it (:class:`archivey.internal.streams.codecs.lzh_decoder.LzhDecoder`); this
name keeps the kernel switch's place for it."""

from __future__ import annotations

from archivey.internal.streams.codecs.lzh_decoder import LzhDecoder as Decompressor

__all__ = ["Decompressor"]
