"""A decoder hands its output on without copying it again.

A ``.Z`` read of a long zero run produces about a megabyte per call, and each extra
copy of it costs a pass over memory. Core's wrapper around a codec's decompressor
copied every piece twice, and the Python LZW decoder (tested in archivey-legacy-formats)
copied each step once more: those three copies made the zero-run read about 20% slower
than in 0.5.1 at nearly the same instruction count.
"""

from __future__ import annotations

import array

from archivey.internal.streams.codecs.framed_decoder import FramedDecoder, never_starts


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
