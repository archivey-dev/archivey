"""A decoder hands its output on without copying it again.

A ``.Z`` read of a long zero run produces about a megabyte per call, and each extra
copy of it costs a pass over memory. Core's wrapper around a codec's decompressor
copied every piece twice, and the Python LZW decoder copied each step once more: those
three copies made the zero-run read about 20% slower than in 0.5.1 at nearly the same
instruction count.
"""

from __future__ import annotations

import array

from archivey.internal.streams.codecs.framed_decoder import FramedDecoder, never_starts
from archivey.internal.streams.codecs.unix_compress_decoder import (
    Decompressor as PythonLzw,
    LzwState,
    _take,
)


class _OnePiece:
    """A decompressor that returns one piece of output for its input, then asks for
    more."""

    piece: bytes | memoryview

    eof = False
    needs_input = True
    unused_data = b""

    def __init__(self, piece: bytes | memoryview) -> None:
        self.piece = piece

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del data, max_length
        return self.piece  # type: ignore[return-value]  # a view, against the protocol


def test_a_feed_hands_a_lone_piece_on_as_it_is() -> None:
    piece = bytes(1 << 20)
    decoder = FramedDecoder(lambda _restart: _OnePiece(piece), magic=never_starts)
    assert decoder.feed(b"input").data is piece


def test_a_feed_counts_the_bytes_of_a_wide_view_it_hands_on() -> None:
    """A decompressor that returns a view of two-byte items, against its ``bytes``
    return type, still has its output counted in bytes: the offsets the seek points
    carry count what the feed hands on."""
    view = memoryview(array.array("H", [1, 2, 3, 4]))
    decoder = FramedDecoder(lambda _restart: _OnePiece(view), magic=never_starts)
    out = decoder.feed(b"input")
    assert out.data == view.tobytes()
    assert decoder.feed(b"").data == view.tobytes()
    assert decoder._produced == 2 * len(view.tobytes())


def test_take_hands_back_the_whole_bytes_and_copies_a_part() -> None:
    data = bytes(range(10))
    assert _take(memoryview(data), len(data)) is data
    tail = _take(memoryview(data)[1:], len(data) - 1)
    assert tail == data[1:]
    assert tail is not data
    assert _take(memoryview(data), 3) == data[:3]
    assert type(_take(memoryview(bytearray(data)), len(data))) is bytes


def test_the_python_lzw_decoder_hands_a_step_on_as_it_is(monkeypatch) -> None:
    piece = bytes(1 << 20)
    steps = iter([(b"", []), (piece, [])])

    def feed(self: LzwState, data: bytes, max_length: int = -1):
        del max_length
        self.queue(data)
        return next(steps)

    monkeypatch.setattr(LzwState, "feed", feed)
    monkeypatch.setattr(LzwState, "needs_input", property(lambda self: False))
    assert PythonLzw().decompress(b"input", 1 << 20) is piece
