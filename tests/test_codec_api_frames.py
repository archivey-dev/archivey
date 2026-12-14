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
