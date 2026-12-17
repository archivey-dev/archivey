"""ADC in Python, as ``archivey_speedups.adc``: the decoder is
:func:`archivey.internal.streams.codecs.adc_decoder.adc_decompress`."""

from __future__ import annotations

from archivey.exceptions import CorruptionError
from archivey.internal.kernels.python._buffers import raw_bytes, sizes


def decompress(
    data: bytes | bytearray | memoryview,
    /,
    *,
    out_size: int | None = None,
    max_size: int | None = None,
) -> bytes:
    """Decode one ADC run, the whole input, as old UDIF images store it: exactly
    ``out_size`` bytes, or at most ``max_size``. Exactly one of the two is given.
    Damage raises ``CorruptionError`` or ``TruncatedError``."""
    from archivey.internal.streams.codecs.adc_decoder import adc_decompress

    out_size, max_size = sizes(out_size, max_size)
    if (out_size is None) == (max_size is None):
        raise TypeError("adc.decompress() takes exactly one of out_size= and max_size=")
    limit = out_size if out_size is not None else max_size
    assert limit is not None
    out = adc_decompress(raw_bytes(data), limit)
    if out_size is not None and len(out) != out_size:
        raise CorruptionError(f"the data decodes to {len(out)} bytes, not {out_size}")
    return out
