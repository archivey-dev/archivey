"""Sweep S88 (area 1): failing tests for correctness bugs introduced since v0.7.0.

Each test asserts the promised behavior and is marked ``xfail(strict=True)`` against
today's failure. No production code is changed in this sweep.
"""

from __future__ import annotations

import io

import pytest

import archivey
from archivey.exceptions import CorruptionError, TruncatedError
from archivey.formats import WrapperStream, decoder_stream, prefixed_stream
from tests.zoo_util import Entry, build_zoo


class _EchoDecompressor:
    """Minimal Decompressor that echoes input bytes and never sets ``eof``."""

    def __init__(self) -> None:
        self.eof = False
        self.needs_input = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self.needs_input = True
        return data[:max_length] if max_length >= 0 else data


class _FailingDecompressor:
    """Minimal Decompressor that raises ``CorruptionError`` on its first call."""

    eof = False
    needs_input = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        raise CorruptionError("bad compressed block")


@pytest.mark.xfail(
    strict=True,
    raises=TruncatedError,
    reason=(
        "DecoderStream._read raises TruncatedError immediately instead of returning "
        "already-decoded bytes on a sized read (and leaves them in _kept so a later "
        "smaller read returns data after raising TruncatedError)"
    ),
)
def test_s88_1_decoder_stream_truncation_drops_prefix_and_reads_after_error() -> None:
    """Severity: high.

    Promise broken: dev-docs/topics/member-streams.md §Guarantees ("Reads and errors"):
    "Data that ends early is delivered, then reported. A sized read returns what there
    is, and the next read raises TruncatedError", and "The error stays. After one of
    these errors every read that asks for bytes raises it again."

    Bug location: src/archivey/internal/streams/helper_streams.py:232-248, 314-333
    (DecoderStream._read / DecoderStream._end_input). When ``data`` hits EOF after some
    bytes have already been decoded in the same sized ``read(n)``, ``_end_input`` raises
    ``TruncatedError`` without calling ``_fail()``. ``_read`` catches it, withholds the
    decoded prefix in ``_kept``, and re-raises ``TruncatedError`` immediately; a
    subsequent smaller ``read()`` then returns the withheld bytes after the error.
    """
    stream = decoder_stream(io.BytesIO(b"hello"), _EchoDecompressor())
    # Promised behavior: sized read returns the 5 good bytes before EOF,
    # and the next read raises TruncatedError (and keeps raising it).
    assert stream.read(10) == b"hello"
    with pytest.raises(TruncatedError):
        stream.read(5)
    with pytest.raises(TruncatedError):
        stream.read(5)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "ZooLzwStream._decode discards buffered output when _refill hits EOF, so "
        "read(10) loses the good bytes that read(1) delivers before TruncatedError"
    ),
)
def test_s88_1_zoo_lzw_truncation_drops_decoded_prefix_on_larger_reads() -> None:
    """Severity: high.

    Promise broken: dev-docs/topics/member-streams.md §Guarantees ("Reads and errors"):
    "Data that ends early is delivered, then reported. A sized read returns what there
    is, and the next read raises TruncatedError" and "Reading in chunks gives the bytes
    before damaged compressed data first, the same ones for every chunk size, on a
    source that can seek and with no seek by an index before it."

    Bug location:
    packages/archivey-legacy-formats/src/archivey_legacy_formats/zoo_lzw_decoder.py:79-139
    (ZooLzwStream._decode). Decoded bytes accumulate in a local ``bytearray``; when
    ``_refill()`` raises ``TruncatedError`` (or a bad code raises ``CorruptionError``),
    every byte decoded earlier in that call is dropped.
    """
    pytest.importorskip("archivey_legacy_formats")

    # 9-bit LSB-first Zoo LZW codes: CLEAR (256), 'A'..'E', truncated before END (257).
    codes = [256, ord("A"), ord("B"), ord("C"), ord("D"), ord("E")]
    bits = 0
    n_bits = 0
    for code in codes:
        bits |= code << n_bits
        n_bits += 9
    packed = bits.to_bytes((n_bits + 7) // 8, "little")
    archive_bytes = build_zoo(
        [Entry(name=b"cut.txt", data=packed, method=1, org_size=10)]
    )

    def read_until_truncated(chunk_size: int) -> bytes:
        got = bytearray()
        with (
            archivey.open_archive(io.BytesIO(archive_bytes)) as reader,
            reader.open("cut.txt") as stream,
            pytest.raises(TruncatedError),
        ):
            while chunk := stream.read(chunk_size):
                got += chunk
        return bytes(got)

    one_byte_chunks = read_until_truncated(1)
    ten_byte_chunks = read_until_truncated(10)
    assert one_byte_chunks == b"ABCDE"
    assert ten_byte_chunks == one_byte_chunks


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "WrapperStream.tell() delegates to inner.tell() even when seekable() is "
        "overridden to return False"
    ),
)
def test_s88_1_wrapper_stream_tell_ignores_non_seekable_override() -> None:
    """Severity: medium.

    Promise broken: src/archivey/formats.py (WrapperStream docstring) and Python's
    io.IOBase contract. WrapperStream instructs stateful subclasses to override
    ``seekable()`` to return ``False`` (and ``seek()`` checks ``self.seekable()`` and
    raises ``io.UnsupportedOperation``), but ``tell()`` skips that check and delegates
    to ``self.inner.tell()``, returning a position (even ahead of buffered ``_kept``
    bytes after a failed ``readall()``) on a non-seekable stream.

    Bug location: src/archivey/formats.py:3964-3968 (WrapperStream.tell).
    """

    class _StatefulWrapper(WrapperStream):
        def seekable(self) -> bool:
            return False

    stream = _StatefulWrapper(io.BytesIO(b"abcdef"))
    assert not stream.seekable()
    with pytest.raises(io.UnsupportedOperation):
        stream.seek(0)
    try:
        pos = stream.tell()
    except io.UnsupportedOperation:
        return
    raise AssertionError(
        f"tell() returned {pos} on a WrapperStream with seekable() == False"
    )


@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason=(
        "PrefixedStream.read(0) enters read_keeping when a held error is owed, raising "
        "and clearing the error instead of returning b''"
    ),
)
def test_s88_1_prefixed_stream_read_zero_raises_and_consumes_held_error() -> None:
    """Severity: medium.

    Promise broken: dev-docs/topics/member-streams.md §Guarantees ("Reads and errors")
    and dev-docs/invariants.md (Q2): "read(0) returns b'', reads nothing and raises no
    data error" / "read(0) is a no-op on every stream, as on any io stream."

    Bug location: src/archivey/internal/streams/helper_streams.py:77-83
    (PrefixedStream.read) and src/archivey/internal/streams/streamtools/kept.py:194-203
    (_kept_alone_answer). When ``_kept.error`` is held with no buffered bytes left,
    ``read(0)`` raises the held error and clears it instead of returning ``b""``.
    """

    class _FailingTail:
        def read(self, n: int = -1) -> bytes:
            raise OSError("tail read failed")

    stream = prefixed_stream(b"abc", _FailingTail())
    with pytest.raises(OSError, match="tail read failed"):
        stream.read()
    # Delivers the buffered prefix and holds the OSError for the next non-zero read.
    assert stream.read(10) == b"abc"
    # read(0) must be a no-op and must not consume the held error.
    assert stream.read(0) == b""
    with pytest.raises(OSError, match="tail read failed"):
        stream.read(1)


@pytest.mark.xfail(
    strict=True,
    raises=CorruptionError,
    reason=(
        "DecoderStream.read(0) checks _spent before n == 0 and raises the latched "
        "decoder error instead of returning b''"
    ),
)
def test_s88_1_decoder_stream_read_zero_raises_spent_error() -> None:
    """Severity: medium.

    Promise broken: dev-docs/topics/member-streams.md §Guarantees ("Reads and errors")
    and dev-docs/invariants.md (Q2): "read(0) is a no-op on every stream, as on any io
    stream. It returns b'' and never raises a content error, before or after a verdict;
    the next read that asks for bytes raises it."

    Bug location: src/archivey/internal/streams/helper_streams.py:215-220
    (DecoderStream.read). ``self._spent.raise_again()`` runs before checking ``n == 0``.
    """
    stream = decoder_stream(io.BytesIO(b"xxxx"), _FailingDecompressor())
    with pytest.raises(CorruptionError, match="bad compressed block"):
        stream.read(4)
    assert stream.read(0) == b""
    with pytest.raises(CorruptionError, match="bad compressed block"):
        stream.read(1)
