"""LZO1X blocks in Python, as ``archivey_speedups.lzo1x``: the decoder is
:func:`archivey.internal.streams.codecs.lzo_decoder.lzo1x_decompress_python`."""

from __future__ import annotations

from archivey.exceptions import CorruptionError
from archivey.internal.kernels.python._buffers import decompress_sized


def decompress(
    block: bytes | bytearray | memoryview,
    /,
    *,
    out_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    """One LZO1X block: exactly ``out_size`` bytes (lzop records each block's size), or
    at most ``max_size`` (SquashFS records only the most a block may decode to). Exactly
    one of the two is given. Damage raises ``CorruptionError``."""
    from archivey.internal.streams.codecs.lzo_decoder import (
        LzoError,
        lzo1x_decompress_python,
    )

    def decode(data: bytes, limit: int) -> bytes:
        try:
            return lzo1x_decompress_python(data, limit)
        except LzoError as exc:
            raise CorruptionError(str(exc)) from None

    return decompress_sized("lzo1x", decode, block, out_size, max_size, noun="block")
