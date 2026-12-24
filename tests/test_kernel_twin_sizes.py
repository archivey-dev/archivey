"""The size checks the one-shot Python twins share (``_buffers.decompress_sized``)."""

from __future__ import annotations

import importlib

import pytest

from archivey import CorruptionError
from archivey.internal.kernels.python import _buffers, adc


@pytest.mark.parametrize("kernel", ["adc", "lzfse", "lzvn", "lzo1x"])
@pytest.mark.parametrize("sizes", [{}, {"out_size": 1, "max_size": 1}])
def test_a_twin_takes_exactly_one_size(kernel: str, sizes: dict[str, int]) -> None:
    twin = importlib.import_module(f"archivey.internal.kernels.python.{kernel}")
    with pytest.raises(
        TypeError, match=rf"^{kernel}\.decompress\(\) takes exactly one"
    ):
        twin.decompress(b"", **sizes)


def test_out_size_is_exact_and_max_size_a_bound() -> None:
    """Each reaches the decoder as the most it may give; only ``out_size`` refuses a
    shorter result."""
    limits = []

    def decode(data: bytes, limit: int) -> bytes:
        limits.append(limit)
        return data

    def call(out_size: int | None, max_size: int | None) -> bytes:
        return _buffers.decompress_sized(
            "k", decode, b"abc", out_size, max_size, noun="block"
        )

    assert call(3, None) == b"abc"
    assert call(None, 9) == b"abc"
    with pytest.raises(CorruptionError, match="the block decodes to 3 bytes, not 5"):
        call(5, None)
    assert limits == [3, 9, 5]
    with pytest.raises(CorruptionError, match="the data decodes to 0 bytes, not 5"):
        adc.decompress(b"", out_size=5)
