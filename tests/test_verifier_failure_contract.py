"""What the next call does after a failure, through both member-verifier shapes.

A member's checks run either in a standalone :class:`VerifyingStream` or fused into
the public :class:`ArchiveStreamImpl` (one I/O layer less). Both must give the same
answer to "what happens on the next call" after:

- a source error before the inner stream moved: the retry continues where the
  failed call started, and the checks cover exactly the bytes returned;
- a source error after the inner stream moved and lost bytes: the retry never
  finishes cleanly with wrong bytes; the length check refuses the short member;
- a checksum failure, then a rewind: the reread returns the member and the verdict
  is raised again at the end;
- a failed close: the stream is closed anyway and refuses further I/O.

Each case runs through every public read method.
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Callable
from typing import BinaryIO

import pytest

from archivey import ArchiveyError, TruncatedError
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.verify import _SIZED_DRAIN_CHUNK, VerifyingStream
from archivey.types import HashAlgorithm

_PAYLOAD = bytes(range(256)) * ((2 * _SIZED_DRAIN_CHUNK) // 256 + 7)


def _crc(data: bytes) -> bytes:
    return zlib.crc32(data).to_bytes(4, "big")


_GOOD = _crc(_PAYLOAD)
_BAD = _crc(_PAYLOAD + b"x")


class _FailsOnce(io.BytesIO):
    """A seekable source whose ``fail_at``-th read (from 1) raises once.

    With ``moves``, that read first takes up to ``moves`` bytes and drops them, as a
    source that fails after its cursor moved; otherwise it raises before moving."""

    def __init__(self, data: bytes, fail_at: int, *, moves: int = 0) -> None:
        super().__init__(data)
        self.fail_at = fail_at
        self.moves = moves
        self.reads = 0

    def _maybe_fail(self) -> None:
        self.reads += 1
        if self.reads == self.fail_at:
            if self.moves:
                super().read(self.moves)
            raise OSError("transient source failure")

    def read(self, size: int | None = -1, /) -> bytes:
        self._maybe_fail()
        return super().read(size)

    def readinto(self, buffer, /) -> int:  # type: ignore[override]
        self._maybe_fail()
        return super().readinto(buffer)


class _CloseRaises(io.BytesIO):
    def close(self) -> None:
        super().close()
        raise OSError("close failed")


def _standalone(inner: BinaryIO, digest: bytes) -> BinaryIO:
    return VerifyingStream(  # type: ignore[return-value]
        inner, {HashAlgorithm.CRC32: digest}, expected_size=len(_PAYLOAD)
    )


def _fused(inner: BinaryIO, digest: bytes) -> BinaryIO:
    return ArchiveStreamImpl(  # type: ignore[return-value]
        lambda: inner,
        translate=lambda _exc: None,
        expected_hashes={HashAlgorithm.CRC32: digest},
        expected_size=len(_PAYLOAD),
    )


_SHAPES: dict[str, Callable[[BinaryIO, bytes], BinaryIO]] = {
    "standalone": _standalone,
    "fused": _fused,
}


def _readinto_once(stream: BinaryIO) -> bytes:
    buffer = bytearray(65536)
    n = stream.readinto(buffer)  # type: ignore[attr-defined]
    return bytes(buffer[:n])


# One call of each public read method: ``b""`` at the end.
_METHODS: dict[str, Callable[[BinaryIO], bytes]] = {
    "read(n)": lambda stream: stream.read(65536),
    "read()": lambda stream: stream.read(),
    "readall()": lambda stream: stream.readall(),  # type: ignore[attr-defined]
    "readinto": _readinto_once,
}


def _drain_with_retries(
    stream: BinaryIO, method: Callable[[BinaryIO], bytes], *, exact: bool = True
) -> tuple[bytes, list[BaseException]]:
    """Call ``method`` until it returns ``b""``, calling it again after each
    ``OSError``: the bytes the calls returned, in order, and what the failed calls
    raised. With ``exact``, a failed call must leave the position where it
    started."""
    got = bytearray()
    raised: list[BaseException] = []
    for _ in range(1000):
        start = stream.tell()
        if exact:
            assert start == len(got), "the position is not after the bytes returned"
        try:
            chunk = method(stream)
        except OSError as exc:
            raised.append(exc)
            if exact:
                assert stream.tell() == start, "a failed call moved the position"
            continue
        if not chunk:
            return bytes(got), raised
        got += chunk
    pytest.fail("the reads never reached the end")


@pytest.mark.parametrize("method", sorted(_METHODS))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_retry_after_a_source_error_before_the_cursor_moved_returns_the_member(
    shape: str, method: str, fail_at: int
) -> None:
    source = _FailsOnce(_PAYLOAD, fail_at)
    with _SHAPES[shape](source, _GOOD) as stream:
        got, raised = _drain_with_retries(stream, _METHODS[method])
        assert got == _PAYLOAD
        assert stream.tell() == len(_PAYLOAD)
        assert stream.read() == b""
    assert source.reads >= fail_at, "the failure was never reached"
    assert len(raised) == 1


@pytest.mark.parametrize("method", sorted(_METHODS))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_retry_after_a_source_error_before_the_cursor_moved_keeps_the_verdict(
    shape: str, method: str, fail_at: int
) -> None:
    source = _FailsOnce(_PAYLOAD, fail_at)
    with _SHAPES[shape](source, _BAD) as stream, pytest.raises(ArchiveyError):
        _drain_with_retries(stream, _METHODS[method])


@pytest.mark.parametrize("method", sorted(_METHODS))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_retry_after_a_source_lost_bytes_never_finishes_cleanly(
    shape: str, method: str, fail_at: int
) -> None:
    """The inner stream moved before it raised, so the bytes it took are gone: the
    retry must not hand over a member short of them as if it were whole."""
    source = _FailsOnce(_PAYLOAD, fail_at, moves=1000)
    # Both shapes refuse the short member at the length check. A shape that
    # handed the retry's shifted bytes over as whole, or refused the retry as a
    # closed stream (a ValueError), fails here.
    with (
        _SHAPES[shape](source, _GOOD) as stream,
        pytest.raises(TruncatedError),
    ):
        _drain_with_retries(stream, _METHODS[method], exact=False)


@pytest.mark.parametrize("method", sorted(_METHODS))
@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_checksum_failure_then_a_rewind_rereads_and_raises_again(
    shape: str, method: str
) -> None:
    with _SHAPES[shape](io.BytesIO(_PAYLOAD), _BAD) as stream:
        for _ in range(2):
            with pytest.raises(ArchiveyError):
                while _METHODS[method](stream):
                    pass
            assert stream.seek(0) == 0
            # The reread returns the bytes up to the verdict again.
            assert stream.read(10) == _PAYLOAD[:10]
            assert stream.seek(0) == 0


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_failed_close_closes_and_refuses_further_io(shape: str) -> None:
    stream = _SHAPES[shape](_CloseRaises(_PAYLOAD), _GOOD)
    assert stream.read(10) == _PAYLOAD[:10]
    with pytest.raises(OSError, match="close failed"):
        stream.close()
    assert stream.closed
    with pytest.raises(ValueError):
        stream.read(1)
    stream.close()  # a second close is a no-op


class _ProbeFailsOnce(io.BytesIO):
    """A source whose first read at the end of the data (the verifier's over-run
    probe) raises once."""

    failed = False

    def read(self, size: int | None = -1, /) -> bytes:
        if not self.failed and self.tell() >= len(self.getbuffer()):
            self.failed = True
            raise OSError("transient source failure")
        return super().read(size)

    def readinto(self, buffer, /) -> int:  # type: ignore[override]
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_a_verdict_after_a_failed_probe_does_not_pin_the_withheld_bytes(
    shape: str,
) -> None:
    """A read of the whole member whose over-run probe fails once holds the member
    for the retry; the retry's checksum verdict withholds it. No library frame on
    that verdict's traceback keeps the withheld bytes alive."""
    stream = _SHAPES[shape](_ProbeFailsOnce(_PAYLOAD), _BAD)
    with pytest.raises(OSError, match="transient source failure"):
        stream.read(len(_PAYLOAD))
    with pytest.raises(ArchiveyError) as caught:
        stream.read(10)
    pinned = []
    tb = caught.value.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename != __file__:
            for name, value in tb.tb_frame.f_locals.items():
                held = getattr(value, "held", value)
                if isinstance(held, bytes) and len(held) >= len(_PAYLOAD) // 2:
                    pinned.append((tb.tb_frame.f_code.co_name, name))
        tb = tb.tb_next
    del caught
    stream.close()
    assert pinned == []


class _SeekMovesThenRaises(io.BytesIO):
    """Once armed, a seek moves to 1 and raises; the first position query after it
    answers, the second raises once."""

    armed = False
    tells_after = 0

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if self.armed:
            self.armed = False
            super().seek(1)
            self.tells_after = 1
            raise OSError("transient seek failure")
        return super().seek(offset, whence)

    def tell(self) -> int:
        if self.tells_after:
            self.tells_after += 1
            if self.tells_after == 3:
                self.tells_after = 0
                raise OSError("transient tell failure")
        return super().tell()


def test_a_fused_stream_takes_the_verifier_position_after_a_raised_seek() -> None:
    """A seek that moved the inner and raised: the stream counts from the position
    the verifier recorded, not from a second position query, so a later failing
    query cannot leave its position stale. A read that then reaches a checksum
    verdict leaves tell() where that read started."""
    body = b"abcdefghij"
    src = _SeekMovesThenRaises(body)
    stream = ArchiveStreamImpl(
        lambda: src,
        translate=lambda _exc: None,
        expected_hashes={HashAlgorithm.CRC32: _crc(body + b"x")},
        expected_size=len(body),
    )
    assert stream.read(4) == body[:4]
    src.armed = True
    with pytest.raises(OSError, match="transient seek failure"):
        stream.seek(2)
    assert stream.tell() == 1
    with pytest.raises(ArchiveyError, match="Digest mismatch"):
        stream.read(9)
    assert stream.tell() == 1
    stream.close()


class _SeekMovesThenInterrupts(io.BytesIO):
    """Once armed, a seek moves to 1 and raises ``KeyboardInterrupt``."""

    armed = False

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if self.armed:
            self.armed = False
            super().seek(1)
            raise KeyboardInterrupt
        return super().seek(offset, whence)


def test_a_fused_stream_follows_an_interrupted_seek_that_moved() -> None:
    """A Ctrl-C from a seek that moved the inner: the stream's position follows it
    as the verifier's does, so a read that then reaches a checksum verdict leaves
    tell() where that read started."""
    body = b"abcdefghij"
    src = _SeekMovesThenInterrupts(body)
    stream = ArchiveStreamImpl(
        lambda: src,
        translate=lambda _exc: None,
        expected_hashes={HashAlgorithm.CRC32: _crc(body + b"x")},
        expected_size=len(body),
    )
    assert stream.read(4) == body[:4]
    src.armed = True
    with pytest.raises(KeyboardInterrupt):
        stream.seek(2)
    with pytest.raises(ArchiveyError, match="Digest mismatch"):
        stream.read()
    assert stream.tell() == 1
    stream.close()
