"""A plugin codec whose check is optional per frame (``CodecHandler.frame_check``) and
whose further streams start with more magics than the file (``further_stream_magic``),
as LZ4's frames, legacy streams and skippable frames do.

The toy: a frame is ``FRM`` + a flag byte (1: checked, 0: not) + a length byte + that
many bytes + (when checked) their CRC-32 byte sum mod 256; a skip frame is ``SKP`` + a
length byte + that many ignored bytes."""

from __future__ import annotations

import io
import zlib
from collections.abc import Iterator
from typing import Any

import pytest

from archivey import ArchiveyUsageError, CorruptionError, open_stream
from archivey.formats import (
    CodecCall,
    CodecHandler,
    FrameCheck,
    Magic,
    register_codec,
)
from archivey.internal.format_adapter import registration_scope
from archivey.types import PluginStream, Verification

_FRAME = b"FRM"
_SKIP = b"SKP"


class FramesStream(PluginStream):
    FRM = "frm"


def frame(data: bytes, *, checked: bool = True) -> bytes:
    out = _FRAME + bytes([int(checked), len(data)]) + data
    return out + (bytes([zlib.crc32(data) & 0xFF]) if checked else b"")


def skip(data: bytes) -> bytes:
    return _SKIP + bytes([len(data)]) + data


class FramesDecompressor:
    """One frame or skip frame, decoded once all of it is buffered."""

    def __init__(self) -> None:
        self._in = b""
        self.eof = False
        self.unused_data = b""

    @property
    def needs_input(self) -> bool:
        return not self.eof

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del max_length
        self._in += data
        head = self._in[:3]
        if len(self._in) < 5:
            return b""
        if head == _SKIP:
            end = 4 + self._in[3]
            if len(self._in) < end:
                return b""
            self.eof, self.unused_data = True, self._in[end:]
            return b""
        if head != _FRAME:
            raise ValueError("not a frame")
        checked, size = self._in[3], self._in[4]
        end = 5 + size + checked
        if len(self._in) < end:
            return b""
        body = self._in[5 : 5 + size]
        if checked and self._in[5 + size] != zlib.crc32(body) & 0xFF:
            raise ValueError("bad frame check")
        self.eof, self.unused_data = True, self._in[end:]
        return body


def _judge(head: bytes) -> bool | None:
    if head.startswith(_FRAME) and len(head) > 3:
        return bool(head[3])
    return None


class FramesHandler(CodecHandler):
    stream_format = FramesStream.FRM
    magic = (Magic(0, _FRAME),)
    further_stream_magic = (_FRAME, _SKIP)
    frame_check = FrameCheck(head=4, judge=_judge)

    def decompressor(self, call: CodecCall) -> FramesDecompressor:
        del call
        return FramesDecompressor()

    def translate_exception(self, exc: Exception) -> CorruptionError | None:
        if isinstance(exc, ValueError):
            return CorruptionError(f"bad frm data: {exc}")
        return None


@pytest.fixture
def registered() -> Iterator[None]:
    with registration_scope():
        register_codec(FramesHandler)
        yield


def test_a_skip_frame_between_frames_is_another_stream(registered: None) -> None:
    data = frame(b"one ") + skip(b"ignored") + frame(b"two")
    with open_stream(io.BytesIO(data)) as stream:
        assert stream.read() == b"one two"


def test_without_the_hook_a_skip_frame_ends_the_data() -> None:
    class OnlyFrames(FramesHandler):
        further_stream_magic = None

    with registration_scope():
        register_codec(OnlyFrames)
        data = frame(b"one ") + skip(b"ignored") + frame(b"two")
        with open_stream(io.BytesIO(data)) as stream:
            assert stream.read() == b"one "


def test_a_further_magic_one_byte_off_is_damage(registered: None) -> None:
    data = frame(b"one ") + b"SKQ" + bytes([1]) + b"x"
    with (
        pytest.raises(CorruptionError),
        open_stream(io.BytesIO(data)) as stream,
    ):
        stream.read()


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (frame(b"a") + frame(b"b"), Verification.CHECKSUM),
        (frame(b"a") + skip(b"s") + frame(b"b"), Verification.CHECKSUM),
        (frame(b"a") + frame(b"b", checked=False), Verification.LENGTH),
    ],
    ids=["checked", "skip-does-not-count", "one-unchecked"],
)
def test_a_read_reaches_what_its_frames_check(
    registered: None, data: bytes, expected: Verification
) -> None:
    with open_stream(io.BytesIO(data)) as stream:
        assert stream.verifiable == Verification.CHECKSUM
        assert stream.read() == b"ab"
        assert (stream.verified, stream.verifiable) == (expected, expected)


def test_a_last_frame_shorter_than_the_head_counts_as_unchecked() -> None:
    """A frame that ends before ``head`` bytes was never judged; counted as checked,
    the read claimed ``CHECKSUM`` for bytes nothing checked."""

    class LongHead(FramesHandler):
        frame_check = FrameCheck(head=8, judge=_judge)

    data = frame(b"abc") + frame(b"d", checked=False)
    with registration_scope():
        register_codec(LongHead)
        with open_stream(io.BytesIO(data)) as stream:
            assert stream.read() == b"abcd"
            assert stream.verified == Verification.LENGTH


@pytest.mark.parametrize(
    ("attrs", "match"),
    [
        ({"frame_check": (4, _judge)}, "FrameCheck"),
        ({"frame_check": FrameCheck(0, _judge)}, "positive int"),
        ({"frame_check": FrameCheck(4, "no")}, "callable"),  # type: ignore[arg-type]  # bad on purpose
        ({"checks_content": True}, "one of them"),
        ({"further_stream_magic": (b"",)}, "non-empty bytes"),
        ({"further_stream_magic": [_FRAME]}, "tuple"),
        ({"further_stream_magic": ()}, "non-empty tuple"),
        ({"concatenated": False}, "needs concatenated"),
        ({"further_stream_magic": (_FRAME, b"\x00SK")}, "zero byte"),
        (
            {"magic": (Magic(0, b"\x00FR"),), "further_stream_magic": None},
            "zero byte",
        ),
    ],
    ids=[
        "not-record",
        "zero-head",
        "judge",
        "both",
        "empty-magic",
        "list",
        "empty",
        "not-concatenated",
        "further-magic-starts-with-zero",
        "concatenated-magic-starts-with-zero",
    ],
)
def test_bad_frame_declarations_are_refused_at_registration(
    attrs: dict[str, object], match: str
) -> None:
    bad = type("BadFrames", (FramesHandler,), attrs)
    with registration_scope(), pytest.raises(ArchiveyUsageError, match=match):
        register_codec(bad)


# --- a frame shorter than the head: whichever way it ends, however it is read ------


class _Trickle(io.RawIOBase):
    """A source that returns at most 7 bytes per read."""

    def __init__(self, data: bytes) -> None:
        self._data = memoryview(data)
        self._at = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        n = min(7, len(buffer), len(self._data) - self._at)
        buffer[:n] = self._data[self._at : self._at + n]
        self._at += n
        return n


class _LongHead(FramesHandler):
    frame_check = FrameCheck(head=8, judge=_judge)


@pytest.mark.parametrize("pad", [0, 3, 17, 101, 190])
@pytest.mark.parametrize("source", ["bytesio", "trickle"])
def test_a_short_frame_counts_as_unchecked_however_the_reads_fall(
    pad: int, source: str
) -> None:
    """A checked frame shorter than ``head`` was judged on its own bytes plus the next
    frame's, or noted unchecked, depending on where the source's reads ended."""
    data = frame(b"x" * 200) * 300 + frame(b"y" * pad) + frame(b"a") + frame(b"abc")
    raw = io.BytesIO(data) if source == "bytesio" else _Trickle(data)
    with registration_scope():
        register_codec(_LongHead)
        with open_stream(raw) as stream:  # type: ignore[arg-type]  # a raw source
            assert stream.read()[-4:] == b"aabc"[-4:]
            assert stream.verified == Verification.LENGTH


@pytest.mark.parametrize("pad", [0, 4, 5, 11, 12, 13, 101, 190])
@pytest.mark.parametrize("source", ["bytesio", "trickle"])
def test_an_empty_unchecked_frame_shorter_than_the_head_is_not_judged(
    pad: int, source: str
) -> None:
    """An unchecked frame with no content, shorter than ``head``, is judged on the next
    frame's bytes or not at all, depending on where reads end. It has no content, so
    it counts for neither, and every read size gives the same level."""
    empty = frame(b"", checked=False)
    data = frame(b"x" * 200) * 300 + frame(b"y" * pad) + empty + frame(b"abc")
    raw = io.BytesIO(data) if source == "bytesio" else _Trickle(data)
    with registration_scope():
        register_codec(_LongHead)
        with open_stream(raw) as stream:  # type: ignore[arg-type]  # a raw source
            assert stream.read()[-3:] == b"abc"
            assert stream.verified == Verification.CHECKSUM


_OPEN = b"OPN"


class _OpenEnded:
    """``OPN`` then data to the end of the input: its end is ``end_input()``."""

    def __init__(self) -> None:
        self._in = b""
        self._ended = False
        self.eof = False
        self.unused_data = b""
        self.needs_input = True

    def end_input(self) -> None:
        self._ended = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        del max_length
        self._in += data
        if not self._ended:
            return b""
        self.eof = True
        self.needs_input = False
        return self._in[len(_OPEN) :]


class _FramesOrOpen:
    """A frame, or an open-ended stream, picked by the first bytes."""

    def __init__(self) -> None:
        self._inner: Any = None
        self._head = b""

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        inner = self.__dict__.get("_inner")
        if inner is None:
            if name in ("eof",):
                return False
            if name == "needs_input":
                return True
            if name == "unused_data":
                return b""
            if name == "end_input":
                return lambda: None
            raise AttributeError(name)
        return getattr(inner, name)

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._inner is None:
            self._head += data
            if len(self._head) < 3:
                return b""
            self._inner = (
                _OpenEnded() if self._head.startswith(_OPEN) else FramesDecompressor()
            )
            data, self._head = self._head, b""
        return self._inner.decompress(data, max_length)


class _WithOpen(_LongHead):
    further_stream_magic = (_FRAME, _SKIP, _OPEN)

    def decompressor(self, call: CodecCall) -> _FramesOrOpen:  # type: ignore[override]  # a wider toy
        del call
        return _FramesOrOpen()


def test_a_short_stream_that_ends_with_the_input_counts_as_unchecked() -> None:
    """A stream whose end is the end of the input (``end_input()``) was never judged
    when shorter than ``head``, and the read claimed ``CHECKSUM``."""
    data = frame(b"abc") + _OPEN + b"x"
    with registration_scope():
        register_codec(_WithOpen)
        with open_stream(io.BytesIO(data)) as stream:
            assert stream.read() == b"abcx"
            assert stream.verified == Verification.LENGTH


def test_an_unhashable_handler_decodes() -> None:
    """A handler may be a mutable dataclass, whose instances have no hash."""
    from dataclasses import dataclass

    @dataclass
    class Unhashable(FramesHandler):
        note: str = ""

    with registration_scope():
        register_codec(Unhashable)
        data = frame(b"one ") + skip(b"ignored") + frame(b"two")
        with open_stream(io.BytesIO(data)) as stream:
            assert stream.read() == b"one two"
            assert stream.verified == Verification.CHECKSUM


@pytest.mark.parametrize("source", ["bytesio", "trickle"])
def test_the_judge_sees_only_bytes_of_its_own_frame(source: str) -> None:
    """A frame shorter than ``head`` is never judged, even when the next frame's
    bytes arrive in the same read."""
    judged: list[bytes] = []

    def spy(head: bytes) -> bool | None:
        judged.append(head)
        return _judge(head)

    class Spied(FramesHandler):
        frame_check = FrameCheck(head=8, judge=spy)

    first, second = frame(b"one "), frame(b"two")
    data = first + skip(b"") + second
    raw = io.BytesIO(data) if source == "bytesio" else _Trickle(data)
    with registration_scope():
        register_codec(Spied)
        with open_stream(raw) as stream:  # type: ignore[arg-type]  # a raw source
            assert stream.read() == b"one two"
    # Detection decodes the start once more, so a head may be judged twice.
    assert set(judged) == {first[:8], second[:8]}


class _LateEofDecompressor(FramesDecompressor):
    """Hands a frame's output back first and reports its end on the next call, with
    the bytes after the frame still held, as a decoder may."""

    def __init__(self) -> None:
        super().__init__()
        self._ended = False

    @property
    def needs_input(self) -> bool:
        return not self._ended and not self.eof

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._ended:
            self.eof = True
            return b""
        out = super().decompress(data, max_length)
        if self.eof:
            self.eof, self._ended = False, True
        return out


def test_the_judge_waits_for_a_late_end_of_frame() -> None:
    """A decoder that has output but has not yet reported its frame's end may still
    hold the next frame's bytes: the head is judged only once the frame still runs
    after taking them, or has ended."""
    judged: list[bytes] = []

    def spy(head: bytes) -> bool | None:
        judged.append(head)
        return _judge(head)

    class Late(FramesHandler):
        frame_check = FrameCheck(head=8, judge=spy)

        def decompressor(self, call: CodecCall) -> FramesDecompressor:
            del call
            return _LateEofDecompressor()

    first, second = frame(b"x", checked=False), frame(b"two two")
    assert len(first) == 6
    with registration_scope():
        register_codec(Late)
        with open_stream(io.BytesIO(first + second)) as stream:
            assert stream.read() == b"xtwo two"
            assert stream.verified == Verification.LENGTH
    assert first + second[:2] not in judged
    assert set(judged) == {second[:8]}
