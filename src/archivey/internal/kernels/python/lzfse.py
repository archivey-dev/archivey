"""LZFSE in Python, as ``archivey_speedups.lzfse``: the decoder is
:func:`archivey.internal.streams.codecs.lzfse_decoder.lzfse_decompress`."""

from __future__ import annotations

from archivey.internal.kernels.python._buffers import decompress_sized


def decompress(
    data: bytes | bytearray | memoryview,
    /,
    *,
    out_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    """Decode a whole LZFSE stream (blocks up to ``bvx$``, nothing after it): exactly
    ``out_size`` bytes, or at most ``max_size``. Exactly one of the two is given. Damage
    raises ``CorruptionError`` or ``TruncatedError``."""
    from archivey.internal.streams.codecs.lzfse_decoder import lzfse_decompress

    return decompress_sized("lzfse", lzfse_decompress, data, out_size, max_size)
