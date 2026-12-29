"""The stream helpers of ``archivey.formats``: ``ReadStream`` and ``WrapperStream`` to
subclass, and ``decoder_stream``, ``read_at_stream``, ``prefixed_stream`` and
``resolve_seek``."""

from __future__ import annotations

import bz2
import io
import lzma
from typing import Any, cast

import pytest

from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    PluginError,
    StreamChecksumError,
    TruncatedError,
)
from archivey.formats import (
    ForwardStream,
    ReadStream,
    WrapperStream,
    buffered_stream,
    decoder_stream,
    prefixed_stream,
    read_at_stream,
    resolve_seek,
)
from archivey.internal import format_adapter
from archivey.internal.streams import helper_streams

# ── ReadStream ─────────────────────────────────────────────────────────────────────
from archivey.internal.streams.callers_source import mark_source_read
from archivey.internal.streams.helper_streams import DecoderStream
from archivey.internal.streams.kept_errors import is_failed_check
from archivey.internal.streams.streamtools import binaryio
from tests.streams_util import hold_views


class _Pieces(ReadStream):
    """Hands out ``data`` at most ``step`` bytes a read, and records each ask."""

    def __init__(self, data: bytes, step: int = 3) -> None:
        super().__init__()
        self._data = data
        self._step = step
        self.asked: list[int] = []

    def read(self, n: int = -1, /) -> bytes:
        self.asked.append(n)
        out = self._data[: min(n, self._step)]
        self._data = self._data[len(out) :]
        return out


def test_a_read_stream_s_read_is_asked_only_for_a_byte_or_more() -> None:
    stream = _Pieces(b"abcdefgh")
    assert stream.read(0) == b""
    assert stream.read(2) == b"ab"
    assert stream.read(5) == b"cde"  # a short read is the subclass's to make
    assert stream.read(-1) == b"fgh"
    assert stream.read(None) == b""  # type: ignore[arg-type]
    assert stream.readall() == b""
    assert all(n >= 1 for n in stream.asked)


def test_a_read_stream_is_a_raw_stream_a_buffer_takes() -> None:
    stream = _Pieces(b"abcdefgh")
    assert isinstance(stream, io.RawIOBase)
    assert stream.readable()
    assert not stream.writable()
    assert not stream.seekable()
    buffer = bytearray(5)
    assert stream.readinto(buffer) == 3
    assert buffer[:3] == b"abc"
    assert buffered_stream(stream).read(4) == b"defg"


def test_a_closed_read_stream_refuses_a_read_before_the_subclass_sees_it() -> None:
    stream = _Pieces(b"abc")
    stream.close()
    with pytest.raises(ValueError, match="closed"):
        stream.read(1)
    with pytest.raises(ValueError, match="closed"):
        stream.read(-1)
    assert stream.asked == []


def test_a_read_stream_releases_its_views_of_the_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``RawIOBase.read`` resizes the buffer after ``readinto`` returns. PyPy frees a
    dropped view only at a collection, so a view still alive makes the resize raise
    ``BufferError``. ``hold_views`` keeps every view alive, which shows that on
    CPython too."""
    held = hold_views(monkeypatch, binaryio)
    stream = _Pieces(b"abcd")
    for want in (b"abc", b"d", b""):
        buffer = bytearray(8)
        n = stream.readinto(buffer)
        del buffer[n:]  # BufferError while a view of it is alive
        assert buffer == want
    assert held


def test_a_read_stream_whose_init_raised_still_closes() -> None:
    class Refusing(ReadStream):
        def __init__(self) -> None:
            raise RuntimeError("refused")

        def read(self, n: int = -1, /) -> bytes:
            return b""

    stream = Refusing.__new__(Refusing)
    with pytest.raises(RuntimeError):
        stream.__init__()  # type: ignore[misc]
    stream.close()
    assert stream.closed


def test_a_read_stream_with_no_read_says_so() -> None:
    class Forgot(ReadStream):
        pass

    try:
        stream = Forgot()
    except TypeError:
        return  # Python 3.12 and later refuse to build it at all.
    with pytest.raises(NotImplementedError):
        stream.read(1)


def test_a_subclass_of_a_subclass_reads_through_super() -> None:
    class Upper(_Pieces):
        def read(self, n: int = -1, /) -> bytes:
            return super().read(n).upper()

    stream = Upper(b"abcdefgh")
    assert stream.read(2) == b"AB"
    assert stream.read() == b"CDEFGH"
    assert all(n >= 1 for n in stream.asked)


class _FailsOnce(io.BytesIO):
    """Reads 4 bytes at most, and raises once, from the first read that starts at
    ``at``."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at: int | None = at

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() == self._at:
            self._at = None
            raise OSError("transient")
        return super().read(4 if n is None or n < 0 else min(n, 4))


def test_a_failed_read_to_the_end_of_a_forward_stream_keeps_its_bytes() -> None:
    class Forward(ReadStream):
        def __init__(self, inner: io.BytesIO) -> None:
            super().__init__()
            self._inner = inner

        def read(self, n: int = -1, /) -> bytes:
            return self._inner.read(n)

    stream = Forward(_FailsOnce(b"abcdefghij", 6))
    assert stream.read(2) == b"ab"
    with pytest.raises(OSError, match="transient"):
        stream.readall()
    # The four bytes the failed call took come first, whatever the next read is.
    assert stream.read(3) == b"cde"
    assert stream.read() == b"fghij"
    assert stream.read() == b""


def test_a_failed_read_to_the_end_of_a_seekable_stream_goes_back() -> None:
    stream = _Counting(_FailsOnce(b"abcdefghij", 6))
    assert stream.read(2) == b"ab"
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert stream.tell() == 2
    assert stream.read() == b"cdefghij"


# ── WrapperStream ──────────────────────────────────────────────────────────────────


class _Counting(WrapperStream):
    """Counts the bytes that pass."""

    def __init__(self, inner: Any) -> None:
        self.count = 0
        super().__init__(inner)

    def read(self, n: int = -1, /) -> bytes:
        data = super().read(n)
        self.count += len(data)
        return data


def test_a_wrapper_stream_forwards_to_its_inner_stream() -> None:
    inner = io.BytesIO(b"abcdefgh")
    stream = WrapperStream(inner)
    assert stream.inner is inner
    assert stream.seekable()
    assert stream.read(2) == b"ab"
    assert stream.tell() == 2
    assert stream.seek(-2, io.SEEK_END) == 6
    buffer = bytearray(4)
    assert stream.readinto(buffer) == 2
    assert stream.seek(0) == 0
    assert stream.read() == b"abcdefgh"
    stream.close()
    assert inner.closed


@pytest.mark.parametrize(
    "read",
    [
        lambda s: s.read(100),
        lambda s: s.read(),
        lambda s: s.readall(),
        lambda s: bytes(b[: s.readinto(b)]) if (b := bytearray(100)) else b"",
        lambda s: io.BufferedReader(s).read(),
    ],
    ids=["read", "read-all", "readall", "readinto", "buffered"],
)
def test_no_read_goes_around_a_wrapper_s_own_read(read: Any) -> None:
    stream = _Counting(io.BytesIO(b"abcdefgh"))
    assert read(stream) == b"abcdefgh"
    assert stream.count == 8


def test_a_wrapper_with_no_read_of_its_own_fills_the_buffer_directly() -> None:
    class Inner(io.BytesIO):
        into = 0

        def readinto(self, buffer: Any) -> int:
            self.into += 1
            return super().readinto(buffer)

    inner = Inner(b"abcd")
    buffer = bytearray(4)
    assert WrapperStream(inner).readinto(buffer) == 4
    assert inner.into == 1


class _ForwardFailsOnce(io.RawIOBase):
    """Cannot seek, gives 4 bytes a read, and raises once before the third read."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._inner = io.BytesIO(data)
        self._reads = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int:
        self._reads += 1
        if self._reads == 3:
            raise OSError("transient")
        data = self._inner.read(min(len(buffer), 4))
        buffer[: len(data)] = data
        return len(data)


@pytest.mark.parametrize(
    "retry",
    [
        lambda s: s.read(100),
        lambda s: bytes(b[: s.readinto(b)]) if (b := bytearray(100)) else b"",
        lambda s: io.BufferedReader(s).read(100),
    ],
    ids=["read", "readinto", "buffered"],
)
def test_a_plain_wrapper_gives_the_kept_bytes_first_however_it_is_read(
    retry: Any,
) -> None:
    stream = WrapperStream(_ForwardFailsOnce(b"aaaabbbbcccc"))
    with pytest.raises(OSError, match="transient"):
        stream.readall()
    assert retry(stream).startswith(b"aaaabbbb")


def test_a_wrapper_that_keeps_state_and_says_it_cannot_seek_sees_each_byte_once() -> (
    None
):
    class Summed(_Counting):
        def seekable(self) -> bool:
            return False

    stream = Summed(_FailsOnce(b"abcdefgh", 4))
    with pytest.raises(OSError, match="transient"):
        stream.readall()
    assert stream.readall() == b"abcdefgh"
    assert stream.count == 8
    # Its inner stream can seek, and it is still not moved.
    with pytest.raises(io.UnsupportedOperation):
        stream.seek(0)
    assert stream.read() == b""
    assert stream.count == 8


def test_a_wrapper_over_a_stream_that_cannot_seek_cannot_seek() -> None:
    stream = WrapperStream(_Pieces(b"abc"))
    assert not stream.seekable()
    assert stream.read() == b"abc"


def test_a_wrapper_whose_init_raised_before_its_inner_was_set_still_closes() -> None:
    class Refusing(WrapperStream):
        def __init__(self, inner: Any) -> None:
            raise RuntimeError("refused")

    stream = Refusing.__new__(Refusing)
    with pytest.raises(RuntimeError):
        stream.__init__(io.BytesIO())  # type: ignore[misc]
    assert not stream.seekable()
    stream.close()
    assert stream.closed
    stream.close()


def test_a_wrapper_closes_itself_when_its_inner_close_raises() -> None:
    class Failing(io.BytesIO):
        def close(self) -> None:
            super().close()
            raise OSError("close failed")

    stream = WrapperStream(Failing())
    with pytest.raises(OSError, match="close failed"):
        stream.close()
    assert stream.closed


# ── decoder_stream ─────────────────────────────────────────────────────────────────

_PLAIN = bytes(range(256)) * 600


class _Watched:
    """A decompressor that records each ``max_length``, and what else it was told."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.limits: list[int] = []
        self.closed = 0

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self.limits.append(max_length)
        return self._inner.decompress(data, max_length)

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def needs_input(self) -> bool:
        return self._inner.needs_input

    @property
    def unused_data(self) -> bytes:
        return self._inner.unused_data

    def close(self) -> None:
        self.closed += 1


@pytest.mark.parametrize(
    ("compress", "decompressor"),
    [(lzma.compress, lzma.LZMADecompressor), (bz2.compress, bz2.BZ2Decompressor)],
    ids=["lzma", "bz2"],
)
def test_a_decoder_stream_reads_what_a_library_decompressor_decodes(
    compress: Any, decompressor: Any
) -> None:
    stream = decoder_stream(io.BytesIO(compress(_PLAIN)), decompressor())
    assert not stream.seekable()
    # Full reads: more than one input chunk and many decompress calls give 100 000.
    assert stream.read(100_000) == _PLAIN[:100_000]
    assert stream.read() == _PLAIN[100_000:]
    assert stream.read(1) == b""


def test_a_decoder_stream_decodes_no_more_than_a_read_returns() -> None:
    watched = _Watched(lzma.LZMADecompressor())
    stream = decoder_stream(io.BytesIO(lzma.compress(_PLAIN)), watched)
    assert stream.read(128) == _PLAIN[:128]
    assert watched.limits == [128]


def test_a_decoder_stream_asks_a_short_source_again() -> None:
    stored = lzma.compress(_PLAIN)
    stream = decoder_stream(_Pieces(stored, step=7), lzma.LZMADecompressor())  # type: ignore[arg-type]
    assert stream.read(5000) == _PLAIN[:5000]


def test_a_decoder_stream_s_data_that_ends_early_is_truncated() -> None:
    stored = lzma.compress(_PLAIN)[:-20]
    stream = decoder_stream(io.BytesIO(stored), lzma.LZMADecompressor())
    with pytest.raises(TruncatedError, match="ends inside"):
        stream.read()


def test_a_decoder_stream_returns_the_bytes_before_damage_then_raises() -> None:
    cut = lzma.compress(_PLAIN)[:-20]
    for size in (1000, len(_PLAIN)):
        stream = decoder_stream(io.BytesIO(cut), lzma.LZMADecompressor())
        got = b""
        with pytest.raises(TruncatedError):
            while chunk := stream.read(size):
                got += chunk
        assert _PLAIN.startswith(got)
        assert got
        # The error stays, and a read of nothing does not raise it.
        assert stream.read(0) == b""
        with pytest.raises(TruncatedError):
            stream.read(1)

    # What the decompressor raises waits the same way, except a failed checksum.
    stream = decoder_stream(_FourAtATime(b"aaaabbbb"), _Stored(CorruptionError("bad")))
    assert stream.read(8) == b"aaaa"
    with pytest.raises(CorruptionError):
        stream.read(8)
    # An ``EncryptionError`` for a password that may be wrong has it as the cause.
    maybe_password = EncryptionError("password")
    maybe_password.__cause__ = StreamChecksumError("sum")
    for failed in (StreamChecksumError("sum"), maybe_password):
        for returned in (False, True):
            stream = decoder_stream(_FourAtATime(b"aaaabbbb"), _Stored(failed))
            if returned:
                cast(DecoderStream, stream).return_failed_chunks()
                assert stream.read(8) == b"aaaa"
            for _ in range(2):
                with pytest.raises(type(failed)):
                    stream.read(8)


def test_a_checksum_error_of_the_callers_source_is_no_failed_check() -> None:
    """It says nothing about the bytes that a read took before it, so they are kept."""

    def damage_wrapping(cause: Exception) -> Exception:
        error = EncryptionError("password")
        error.__cause__ = cause
        return error

    for make in (lambda error: error, damage_wrapping):
        assert is_failed_check(make(StreamChecksumError("sum")))
        own = StreamChecksumError("the source's own")
        mark_source_read(own)
        assert not is_failed_check(make(own))


@pytest.mark.parametrize(
    "wrap",
    [
        lambda stream: stream,
        WrapperStream,
        lambda stream: prefixed_stream(b"", stream),
    ],
    ids=["alone", "wrapper", "prefixed"],
)
def test_the_bytes_of_a_failed_check_come_through_archiveys_wrappers(wrap: Any) -> None:
    """A plugin's ``decoder_stream()`` gives them at ``recover_partial_data=ALL``
    however it is wrapped."""
    for returned in (False, True):
        checks = format_adapter._FailedChecks()
        fails = _Stored(StreamChecksumError("sum"))
        inner = decoder_stream(_FourAtATime(b"aaaabbbb"), fails)
        stream = format_adapter._full_count(wrap(inner), checks)
        if returned:
            checks.return_failed()
            assert stream.read(8) == b"aaaa"
        with pytest.raises(StreamChecksumError):
            stream.read(8)


class _NoEndMark:
    """Doubles each byte, and holds the last one back until the input ends."""

    def __init__(self, *, ends: bool = True) -> None:
        self._out = b""
        self._held = b""
        self._ended = False
        self._ends = ends
        self.eof = False
        self.unused_data = b""

    @property
    def needs_input(self) -> bool:
        return not self._out and not self._ended

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        data = self._held + data
        if not self._ended and data:
            data, self._held = data[:-1], data[-1:]
        else:
            self._held = b""
        self._out += bytes(b for byte in data for b in (byte, byte))
        cut = len(self._out) if max_length < 0 else max_length
        out, self._out = self._out[:cut], self._out[cut:]
        self.eof = self._ended and self._ends and not self._out
        return out

    def end_input(self) -> None:
        self._ended = True


def test_a_decoder_stream_tells_a_decompressor_with_no_end_mark_where_data_ends() -> (
    None
):
    stream = decoder_stream(io.BytesIO(b"abc"), _NoEndMark())
    assert stream.read(3) == b"aab"
    assert stream.read() == b"bcc"
    assert stream.read() == b""


def test_a_decoder_that_does_not_end_after_end_input_is_truncated() -> None:
    stream = decoder_stream(io.BytesIO(b"abc"), _NoEndMark(ends=False))
    assert stream.read(6) == b"aabbcc"
    with pytest.raises(TruncatedError):
        stream.read(1)


def test_a_decoder_that_makes_no_progress_is_a_plugin_error() -> None:
    class Stuck:
        eof = False
        needs_input = False
        unused_data = b""

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            return b""

    with pytest.raises(PluginError, match="Stuck"):
        decoder_stream(io.BytesIO(b"abc"), Stuck()).read(1)


class _Stored:
    """Passes its input through, 4 bytes a call at most, and raises ``fails`` on its
    second call that is given input."""

    eof = False
    unused_data = b""

    def __init__(self, fails: BaseException) -> None:
        self._fails = fails
        self._fed = 0
        self._held = b""

    @property
    def needs_input(self) -> bool:
        return not self._held

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if data:
            self._fed += 1
            if self._fed == 2:
                raise self._fails
        self._held += data
        out, self._held = self._held[:max_length], self._held[max_length:]
        return out

    def end_input(self) -> None:
        self.eof = True


class _FourAtATime(io.BytesIO):
    def read(self, n: int | None = -1, /) -> bytes:
        return super().read(4)


@pytest.mark.parametrize(
    ("fails", "later"),
    [
        (OSError("decoder broke"), OSError),
        (KeyboardInterrupt(), ArchiveyUsageError),
    ],
    ids=["error", "interrupt"],
)
def test_a_decoder_stream_whose_decompressor_raised_returns_nothing_after_the_gap(
    fails: BaseException, later: type[BaseException]
) -> None:
    stream = decoder_stream(_FourAtATime(b"aaaabbbbcccc"), _Stored(fails))
    assert stream.read(4) == b"aaaa"
    with pytest.raises(type(fails)):
        stream.read(4)
    # ``bbbb`` left the data and never came out: no later read returns ``cccc``.
    for _ in range(2):
        with pytest.raises(later):
            stream.read(4)


@pytest.mark.parametrize("lost", [KeyboardInterrupt(), MemoryError()], ids=repr)
def test_a_decoder_stream_refuses_after_decoded_output_was_lost_on_the_way(
    lost: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt between the decoder's call and the line that takes its output."""
    stream = decoder_stream(_FourAtATime(b"aaaabbbbcccc"), _NoEndMark())
    assert stream.read(8) == b"aaaaaaaa"  # it writes each byte twice
    decompress = helper_streams.DecoderStream._decompress
    fails: list[BaseException] = [lost]

    def after(self: Any, chunk: bytes, want: int) -> bytes:
        out = decompress(self, chunk, want)
        if out and fails:
            raise fails.pop()
        return out

    monkeypatch.setattr(helper_streams.DecoderStream, "_decompress", after)
    with pytest.raises(type(lost)):
        stream.read(8)
    for _ in range(2):
        with pytest.raises(ArchiveyUsageError, match="cannot continue"):
            stream.read(8)


def test_a_decoder_stream_refuses_after_an_interrupt_at_the_hand_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt after the last decoder call, while the output is put together."""
    monkeypatch.setattr(_Trap, "asked", 0)
    stream = decoder_stream(io.BytesIO(lzma.compress(b"abcdef")), _InterruptedJoin())
    with pytest.raises(KeyboardInterrupt) as raised:
        stream.read(3)
    # It did land after the read loop, in the hand-off.
    assert raised.traceback[-2].name == "_read"
    assert "len(out)" in str(raised.traceback[-2].statement)
    with pytest.raises(ArchiveyUsageError, match="cannot continue"):
        stream.read(3)


class _InterruptedJoin:
    """``lzma``'s decompressor, whose output is a ``bytes`` that raises
    ``KeyboardInterrupt`` when it is measured after the read loop."""

    def __init__(self) -> None:
        self._inner = lzma.LZMADecompressor()

    eof = property(lambda self: self._inner.eof)
    needs_input = property(lambda self: self._inner.needs_input)
    unused_data = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        out = self._inner.decompress(data, max_length)
        return _Trap(out) if out else out


class _Trap(bytes):
    """Its fourth ``len()`` raises: the decode and the read loop take three (two
    truth tests and a count), and the fourth is taken after the loop, when the
    output is handed on."""

    asked = 0

    def __len__(self) -> int:
        _Trap.asked += 1
        if _Trap.asked == 4:
            raise KeyboardInterrupt
        return super().__len__()


def test_a_decoder_that_ends_in_end_input_is_not_asked_again() -> None:
    class EndsAtInputEnd:
        eof = False
        needs_input = True
        unused_data = b""

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            if self.eof:
                raise EOFError("asked after the end")
            return data

        def end_input(self) -> None:
            self.eof = True

    assert decoder_stream(io.BytesIO(b"abc"), EndsAtInputEnd()).read() == b"abc"


def test_a_decoder_stream_goes_on_after_its_data_raised_an_error() -> None:
    stream = decoder_stream(_FailsOnce(b"aaaabbbbcccc", 8), _NoEndMark())
    with pytest.raises(OSError, match="transient"):
        stream.read()
    assert stream.read() == b"".join(bytes([b, b]) for b in b"aaaabbbbcccc")


def test_closing_a_decoder_stream_closes_its_data_and_its_decompressor() -> None:
    data = io.BytesIO(lzma.compress(_PLAIN))
    watched = _Watched(lzma.LZMADecompressor())
    stream = decoder_stream(data, watched)
    stream.close()
    stream.close()
    assert data.closed
    assert watched.closed == 1
    # ``lzma``'s decompressor has no close(), and needs none.
    decoder_stream(io.BytesIO(), lzma.LZMADecompressor()).close()


def test_a_decoder_stream_closes_its_data_when_the_decompressor_s_close_raises() -> (
    None
):
    class Failing(_Watched):
        def close(self) -> None:
            raise OSError("close failed")

    data = io.BytesIO()
    stream = decoder_stream(data, Failing(lzma.LZMADecompressor()))
    with pytest.raises(OSError, match="close failed"):
        stream.close()
    assert data.closed
    assert stream.closed


# ── read_at_stream ─────────────────────────────────────────────────────────────────


def test_a_read_at_stream_reads_and_seeks_within_its_size() -> None:
    data = b"0123456789"
    asked: list[tuple[int, int]] = []

    def read_at(offset: int, n: int) -> bytes:
        asked.append((offset, n))
        return data[offset : offset + n]

    stream = read_at_stream(read_at, 8)
    assert stream.seekable()
    assert stream.read(3) == b"012"
    assert stream.seek(-2, io.SEEK_END) == 6
    assert stream.read(100) == b"67"  # nothing past the size
    assert stream.read(1) == b""
    assert stream.seek(2) == 2
    assert stream.tell() == 2
    assert stream.read() == b"234567"
    assert stream.seek(50) == 50
    assert stream.read(1) == b""
    assert all(offset + n <= 8 for offset, n in asked)


def test_a_read_at_stream_asks_a_short_read_at_again() -> None:
    data = b"0123456789"
    stream = read_at_stream(lambda offset, n: data[offset : offset + min(n, 3)], 10)
    assert stream.read(8) == b"01234567"
    # A source that ends before the size ends the read.
    assert (
        read_at_stream(lambda offset, n: data[offset : offset + n], 20).read() == data
    )


def test_a_read_at_stream_refuses_more_bytes_than_it_asked_for() -> None:
    stream = read_at_stream(lambda offset, n: b"x" * (n + 5), 10)
    with pytest.raises(binaryio.OverReadError):
        stream.read(4)
    assert stream.tell() == 0


def test_a_read_at_stream_stays_where_a_read_that_raised_started() -> None:
    data = bytes(range(200))
    calls = 0

    def read_at(offset: int, n: int) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("transient")
        return data[offset : offset + min(n, 50)]

    stream = read_at_stream(read_at, 200)
    with pytest.raises(OSError, match="transient"):
        stream.read(180)
    assert stream.tell() == 0
    assert stream.read(180) == data[:180]


def test_a_read_at_stream_fills_a_buffer_as_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``readinto()`` follows the rules of ``read()``: short answers are asked again,
    nothing past the size, an over-long answer is refused, and a call that raises
    leaves the position. Its views of the buffer are released before it returns."""
    held = hold_views(monkeypatch, helper_streams)
    data = bytes(range(200))
    fails: list[BaseException] = []

    def read_at(offset: int, n: int) -> bytes:
        if fails and offset >= 100:
            raise fails.pop()
        return data[offset : offset + min(n, 50)]

    stream = read_at_stream(read_at, 180)
    buffer = bytearray(120)
    assert stream.readinto(buffer) == 120  # type: ignore[attr-defined]
    del buffer[100:]  # BufferError while a view of it is alive
    assert buffer == data[:100]
    assert len(held) == 2
    fails.append(OSError("transient"))
    with pytest.raises(OSError, match="transient"):
        stream.readinto(bytearray(10))  # type: ignore[attr-defined]
    assert stream.tell() == 120
    buffer = bytearray(100)
    assert stream.readinto(buffer) == 60  # type: ignore[attr-defined]
    assert buffer[:60] == data[120:180]
    long = read_at_stream(lambda offset, n: b"x" * (n + 1), 10)
    with pytest.raises(binaryio.OverReadError):
        long.readinto(bytearray(4))  # type: ignore[attr-defined]
    assert long.tell() == 0


def test_a_read_at_stream_refuses_a_negative_size() -> None:
    with pytest.raises(ValueError, match="size of 0 or more"):
        read_at_stream(lambda offset, n: b"", -1)


# ── prefixed_stream ────────────────────────────────────────────────────────────────


def test_a_prefixed_stream_gives_its_head_then_the_rest() -> None:
    rest = io.BytesIO(b"cdef")
    stream = prefixed_stream(b"ab", rest)
    assert not stream.seekable()
    assert stream.read(1) == b"a"
    assert stream.read(3) == b"b"
    assert stream.read() == b"cdef"
    assert stream.read() == b""
    assert prefixed_stream(b"ab", io.BytesIO(b"cdef")).read() == b"abcdef"


def test_a_prefixed_stream_reads_to_the_end_for_none() -> None:
    stream = prefixed_stream(b"ab", io.BytesIO(b"cdef"))
    assert stream.read(None) == b"abcdef"  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]


def test_a_prefixed_stream_makes_one_read_of_its_stream_per_read() -> None:
    """A read that looped until it was full would meet a cut payload's missing end
    before it handed on the bytes ahead of it."""

    class Cut(io.RawIOBase):
        def __init__(self) -> None:
            self._parts = [b"cd"]

        def readable(self) -> bool:
            return True

        def readinto(self, buffer: Any) -> int:
            if not self._parts:
                raise TruncatedError("cut")
            data = self._parts.pop()
            buffer[: len(data)] = data
            return len(data)

    stream = prefixed_stream(b"ab", Cut())
    assert stream.read(2) == b"ab"
    assert stream.read(10) == b"cd"
    with pytest.raises(TruncatedError):
        stream.read(10)

    # A buffered stream's ``read1`` is its one read.
    class Buffered(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            raise AssertionError("read1 is the one read")

    assert prefixed_stream(b"", Buffered(b"xyz")).read(2) == b"xy"


def test_a_prefixed_stream_reads_a_buffered_stream_that_has_no_read1() -> None:
    class Source(io.BufferedIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = io.BytesIO(data)

        def read(self, n: int | None = -1, /) -> bytes:
            return self._data.read(n)

    assert prefixed_stream(b"ab", Source(b"cdef")).read() == b"abcdef"
    stream = prefixed_stream(b"ab", Source(b"cdef"))
    assert [stream.read(2) for _ in range(4)] == [b"ab", b"cd", b"ef", b""]


def test_a_prefixed_stream_read_of_nothing_leaves_a_held_error() -> None:
    class Failing(io.RawIOBase):
        def read(self, n: int = -1, /) -> bytes:
            raise OSError("no")

    stream = prefixed_stream(b"abc", Failing())
    with pytest.raises(OSError, match="no"):
        stream.read()
    assert stream.read(10) == b"abc"
    assert stream.read(0) == b""
    with pytest.raises(OSError, match="no"):
        stream.read(1)


def test_a_prefixed_stream_reads_a_forward_stream() -> None:
    data = io.BytesIO(b"abcdef")
    forward = ForwardStream(data.read, lambda n, at: None)
    head = forward.read(2)
    stream = prefixed_stream(head, forward)
    assert io.BufferedReader(stream).read() == b"abcdef"  # type: ignore[arg-type]
    stream.close()
    with pytest.raises(TypeError, match="close"):
        prefixed_stream(head, forward, close_stream=True)


def test_closing_a_prefixed_stream_leaves_its_stream_open_unless_asked() -> None:
    rest = io.BytesIO(b"cdef")
    stream = prefixed_stream(b"ab", rest)
    stream.close()
    assert stream.closed
    assert not rest.closed
    with pytest.raises(ValueError, match="closed"):
        stream.read(1)

    owning = prefixed_stream(b"ab", rest, close_stream=True)
    owning.close()
    assert rest.closed
    with pytest.raises(TypeError, match="close_stream"):
        prefixed_stream(b"", io.BytesIO(), close_stream=1)  # type: ignore[arg-type]


def test_a_prefixed_stream_releases_its_views_of_the_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = hold_views(monkeypatch, binaryio)
    stream = prefixed_stream(b"ab", io.BytesIO(b"cdef"))
    for want in (b"ab", b"cdef", b""):
        buffer = bytearray(8)
        n = stream.readinto(buffer)
        del buffer[n:]  # BufferError while a view of it is alive
        assert buffer == want
    assert len(held) == 6  # the view and its cast, for each of the three calls


# ── resolve_seek ───────────────────────────────────────────────────────────────────


def test_resolve_seek_follows_bytesio() -> None:
    def no_end() -> int:
        raise AssertionError("the end is asked for only by SEEK_END")

    assert resolve_seek(7, io.SEEK_SET, pos=3, end=no_end) == 7
    assert resolve_seek(2, io.SEEK_CUR, pos=3, end=no_end) == 5
    assert resolve_seek(-9, io.SEEK_CUR, pos=3, end=no_end) == 0
    assert resolve_seek(-4, io.SEEK_END, pos=3, end=lambda: 10) == 6
    assert resolve_seek(-40, io.SEEK_END, pos=3, end=lambda: 10) == 0
    assert resolve_seek(40, io.SEEK_SET, pos=3, end=no_end) == 40
    with pytest.raises(ValueError, match="Negative"):
        resolve_seek(-1, io.SEEK_SET, pos=3, end=no_end)
    with pytest.raises(ValueError, match="whence"):
        resolve_seek(0, 9, pos=3, end=no_end)
    with pytest.raises(TypeError):
        resolve_seek(1.5, io.SEEK_SET, pos=3, end=no_end)  # type: ignore[arg-type]


# ── What the adapter takes at its word ─────────────────────────────────────────────


def test_only_the_helpers_that_read_full_skip_the_full_count_wrapper() -> None:
    """``format_adapter`` puts no ``FullCountStream`` over a stream of archivey's own.
    So each helper's result either returns ``n`` bytes unless it ends (the tests
    above), or is not taken at its word."""
    full = [
        decoder_stream(io.BytesIO(), lzma.LZMADecompressor()),
        read_at_stream(lambda offset, n: b"", 0),
    ]
    short = [
        prefixed_stream(b"ab", io.BytesIO()),
        # Used as it is, it reads as its inner stream does, which may be raw.
        WrapperStream(_Pieces(b"")),
        # A plugin's own subclass, wherever its module is.
        _Pieces(b""),
        _Counting(io.BytesIO()),
    ]
    assert all(format_adapter._reads_full(stream) for stream in full)
    assert not any(format_adapter._reads_full(stream) for stream in short)
