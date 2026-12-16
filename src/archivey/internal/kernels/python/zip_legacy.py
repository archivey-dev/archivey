"""ZIP's DOS-era methods in Python, as ``archivey_speedups.zip_legacy``: Shrink,
Reduce, Implode and DCL Implode
(:func:`archivey.internal.streams.codecs.zip_legacy_decoder.decompressor`), which leave
core with the legacy formats; this name keeps the kernel switch's place for
them."""

from __future__ import annotations

from archivey.internal.streams.codecs.zip_legacy_decoder import (
    decompressor as Decompressor,
)

__all__ = ["Decompressor"]
