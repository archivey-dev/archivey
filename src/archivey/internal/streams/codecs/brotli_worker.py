"""Brotli's native decoder object: a ``brotli.Decompressor`` whose ``process`` also
says where the decoder stands, so a decoder child answers in one round trip. It is
the class :meth:`archivey.formats.CodecCall.native` builds in process or in a decoder
child (``BrotliHandler.native`` names it).

It imports ``brotli`` and nothing else, no ``archivey`` module included: a decoder
child loads this file by path (``decoder_worker._load_native``), and importing any
``archivey`` module would import the whole package into every child. It moves with
Brotli to its package (``openspec/changes/plugin-platform``).
"""

from __future__ import annotations

import importlib

# What a ``brotli.Decompressor`` most likely holds outside PyPy's heap: the ring
# buffer of the default 22-bit window (``dev-docs/known-issues.md``, "PyPy: native
# decoder memory").
DECODER_MEMORY = 4 << 20


def _note_memory(nbytes: int) -> None:
    """Tell PyPy's GC that a decoder just built holds ``nbytes`` outside its heap,
    so a run that drops many decoders collects them in time. Nothing elsewhere."""
    try:
        pypy = importlib.import_module("__pypy__")
    except ImportError:
        return
    pypy.add_memory_pressure(nbytes)


class BrotliNative:
    """One Brotli stream's decoder, as ``brotli.Decompressor`` offers it.

    brotli 1.2.0 added ``output_buffer_limit`` and ``can_accept_more_data()`` (the
    CVE-2025-6176 fix); with an older brotli, :meth:`limited` is false, a call
    returns all its output, and the decoder always takes more input.
    """

    def __init__(self) -> None:
        import brotli

        self._decompressor = brotli.Decompressor()
        self._limited = callable(
            getattr(self._decompressor, "can_accept_more_data", None)
        )
        _note_memory(DECODER_MEMORY)

    def limited(self) -> bool:
        """Whether :meth:`process` honours an output limit (brotli 1.2.0 or later)."""
        return self._limited

    def process(self, data: bytes, limit: int = -1) -> tuple[bytes, bool, bool]:
        """Decode ``data``, returning about ``limit`` bytes at most when it is not
        negative (the limit is a block's worth, not exact), with whether the stream
        has finished and whether the decoder takes more input. Raises
        ``brotli.error`` on damage and on input past the end of the stream."""
        decompressor = self._decompressor
        if not self._limited:
            out = decompressor.process(data)
            return out, bool(decompressor.is_finished()), True
        if limit >= 0:
            out = decompressor.process(data, output_buffer_limit=limit)
        else:
            out = decompressor.process(data)
        return (
            out,
            bool(decompressor.is_finished()),
            bool(decompressor.can_accept_more_data()),
        )
