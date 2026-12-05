"""Unix ``compress`` (``.Z``) in Python, as ``archivey_speedups.lzw``. The twin lives
with the ``.Z`` codec, which leaves core with it
(:mod:`archivey.internal.streams.codecs.unix_compress_decoder`); this name keeps the
kernel switch's place for it."""

from __future__ import annotations

from archivey.internal.streams.codecs.unix_compress_decoder import Decompressor

__all__ = ["Decompressor"]
