"""LHA's and ARJ's methods in Python, as ``archivey_speedups.lzh``. The twin lives with
the LHA and ARJ readers, which leave core with it
(:func:`archivey.internal.streams.codecs.lzh_decoder.decompressor`); this name keeps
the kernel switch's place for it."""

from __future__ import annotations

from archivey.internal.streams.codecs.lzh_decoder import decompressor as Decompressor

__all__ = ["Decompressor"]
