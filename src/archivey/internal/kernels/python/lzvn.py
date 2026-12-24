"""LZVN in Python, as ``archivey_speedups.lzvn``: the decoder is
:func:`archivey.internal.streams.codecs.lzfse_decoder.lzvn_decompress`."""

from __future__ import annotations

from archivey.internal.kernels.python._buffers import decompress_sized


def decompress(
    data: bytes | bytearray | memoryview,
    /,
    *,
    out_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    """Decode raw LZVN (opcodes up to the end-of-stream opcode, nothing after it), as
    HFS+ compressed files store it: exactly ``out_size`` bytes, or at most ``max_size``.
    Exactly one of the two is given. Damage raises ``CorruptionError`` or
    ``TruncatedError``."""
    from archivey.internal.streams.codecs.lzfse_decoder import lzvn_decompress

    return decompress_sized("lzvn", lzvn_decompress, data, out_size, max_size)
