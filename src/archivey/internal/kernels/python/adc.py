"""ADC in Python, as ``archivey_speedups.adc``: the decoder is
:func:`archivey.internal.streams.codecs.adc_decoder.adc_decompress`."""

from __future__ import annotations

from archivey.internal.kernels.python._buffers import decompress_sized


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

    return decompress_sized("adc", adc_decompress, data, out_size, max_size)
