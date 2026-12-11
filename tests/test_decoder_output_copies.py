"""A decoder hands its output on without copying it again.

A ``.Z`` read of a long zero run produces about a megabyte per call, and each extra
copy of it costs a pass over memory. The Python LZW decoder and core's wrapper around
a codec's decompressor once copied every piece twice and once more: those copies made
the zero-run read about 20% slower than in 0.5.1 on the same instruction count.
"""

from __future__ import annotations

from archivey.internal.streams.codecs.framed_decoder import FramedDecoder, never_starts
from archivey.internal.streams.codecs.unix_compress_decoder import (
    Decompressor as PythonLzw,
    LzwState,
)


class _OnePiece:
    """A decompressor that returns one piece of output for its input, then asks for
    more."""

    eof = False
    needs_input = True
    unused_data = b""

    def __init__(self, piece: bytes) -> None:
        self.piece = piece

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del data, max_length
        return self.piece


def test_a_feed_hands_a_lone_piece_on_as_it_is() -> None:
    piece = bytes(1 << 20)
    decoder = FramedDecoder(lambda _restart: _OnePiece(piece), magic=never_starts)
    assert decoder.feed(b"input").data is piece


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
