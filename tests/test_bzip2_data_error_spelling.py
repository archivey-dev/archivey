"""PyPy 7.3's ``bz2`` spells its damaged-data error in lower case.

CPython's and PyPy 8's ``bz2`` raise ``OSError("Invalid data stream")`` on damaged data
and PyPy 7.3's raises ``OSError("invalid data stream")``. Both are a verdict on the
data, so both must become a ``CorruptionError`` and both may be decoded again up to the
damage. The end-to-end test runs on whichever interpreter runs the suite; the two others
fix each spelling, so CPython runs cover PyPy 7.3's too.
"""

from __future__ import annotations

import bz2
import io

import pytest

import archivey
from archivey.exceptions import CorruptionError
from archivey.internal.streams import decompressor_stream
from archivey.internal.streams.codecs.bzip2_codec import Bzip2Codec

SPELLINGS = ["Invalid data stream", "invalid data stream"]


@pytest.mark.parametrize("message", SPELLINGS)
def test_either_spelling_translates_to_corruption(message: str) -> None:
    assert isinstance(Bzip2Codec().translate(OSError(message)), CorruptionError)


@pytest.mark.parametrize("message", SPELLINGS)
def test_either_spelling_may_be_decoded_again(message: str) -> None:
    assert decompressor_stream._may_recover(OSError(message))


def test_another_os_error_is_not_a_data_verdict() -> None:
    assert not decompressor_stream._may_recover(OSError("No space left on device"))


def test_a_damaged_bzip2_stream_raises_corruption_on_this_interpreter() -> None:
    data = bytearray(bz2.compress(bytes(range(256)) * 64))
    data[len(data) // 2] ^= 0xFF
    with (
        archivey.open_stream(io.BytesIO(bytes(data))) as stream,
        pytest.raises(CorruptionError),
    ):
        stream.read()
