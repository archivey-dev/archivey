"""LZX in Python, as ``archivey_speedups.lzx``. The twin lives with CAB's LZX decoder,
which leaves core with the CAB reader
(:mod:`archivey.internal.streams.codecs.lzx_decoder`); this name keeps the kernel
switch's place for it."""

from __future__ import annotations

from archivey.internal.streams.codecs.lzx_decoder import Decompressor

__all__ = ["Decompressor"]
