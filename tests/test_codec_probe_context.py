"""The two calls a codec with no signature gets to find its own data
(``archivey.formats``): a probe that takes a :class:`ProbeContext`, and
:meth:`CodecCall.reopen_input`, which Brotli's handler uses to tell bytes after its
stream from damage."""

from __future__ import annotations

import io
import struct
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ContainerFormat,
    FormatDetectionError,
    detect_format,
    open_stream,
)
from archivey.detection import DetectionConfidence
from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Magic,
    ProbeContext,
    register_codec,
)
from archivey.internal.codec_adapter import takes_context
from archivey.internal.format_adapter import registration_scope
from archivey.types import StreamFormat
from tests.streams_util import NonSeekableBytesIO, SourceStop, StoppingSource
from tests.test_codec_api import (
    _PROBED_MAGIC,
    _TEXT,
    ProbedDecompressor,
    ProbedHandler,
    ToyError,
    _probed,
)

_PROBE_ALL = ArchiveyConfig(always_probe_content=True)


_CONTEXT = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("toyctx"))


class _Seen:
    """What the probe saw on its last call."""

    prefix: bytes = b""
    context: ProbeContext | None = None
    answers: ClassVar[list[Any]] = []


def _context_probe(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    _Seen.prefix = prefix
    _Seen.context = context
    _Seen.answers.clear()
    if not prefix.startswith(_PROBED_MAGIC):
        return DetectionConfidence.REJECTED
    length = context.source_length
    _Seen.answers.append(length)
    # Past the bytes handed over: the stream's last byte, read under the budget.
    if length is not None:
        _Seen.answers.append(context.read_at(length - 1, 4))
    window = context.decodes()
    further = context.decodes(len(prefix) + 100)
    _Seen.answers += [window, further]
    if not window or further is False:
        return DetectionConfidence.REJECTED
    return DetectionConfidence.PROBABLE


class ContextHandler(CodecHandler):
    stream_format = StreamFormat("toyctx")
    probe = staticmethod(_context_probe)

    def decompressor(self, call: CodecCall) -> ProbedDecompressor:
        return ProbedDecompressor()

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, ToyError):
            return CorruptionError(f"bad TOY stream: {exc}")
        return None


@pytest.fixture
def context_codec() -> Any:
    _Seen.prefix, _Seen.context = b"", None
    with registration_scope():
        register_codec(ContextHandler)
        yield _CONTEXT


def test_a_probe_opts_in_by_a_parameter_named_context() -> None:
    assert takes_context(_context_probe)
    assert takes_context(lambda prefix, context=None: None)
    assert not takes_context(lambda prefix: None)
    assert not takes_context(len)
    # Another second parameter is not an opt-in: such a probe gets the bytes alone.
    assert not takes_context(lambda prefix, extra=None: None)
    assert not takes_context(lambda prefix, *args, **kwargs: None)
    # A positional-only ``context`` cannot be passed by keyword: not an opt-in.
    assert not takes_context(lambda prefix, context, /: None)


def test_a_probe_without_a_context_parameter_gets_the_bytes_alone(
    tmp_path: Path,
) -> None:
    seen: list[tuple[bytes, object]] = []

    def probe(prefix: bytes, extra: object = "unset") -> DetectionConfidence:
        seen.append((prefix, extra))
        return DetectionConfidence.REJECTED

    class Handler(ContextHandler):
        pass

    Handler.probe = staticmethod(probe)  # type: ignore[assignment]
    path = tmp_path / "data.bin"
    path.write_bytes(_probed(_TEXT))
    with registration_scope(), pytest.raises(FormatDetectionError):
        register_codec(Handler)
        detect_format(path, config=_PROBE_ALL)
    assert seen
    assert all(extra == "unset" for _, extra in seen)


def test_the_context_reads_past_the_prefix_and_decodes(
    context_codec: ArchiveFormat, tmp_path: Path
) -> None:
    # Longer than the 64 KiB detection completes a probe with, so the probe never
    # holds the whole source, and its end is a read past the bytes handed over.
    text = _TEXT * 8
    data = _probed(text)
    path = tmp_path / "notes.toyctx"
    path.write_bytes(data)
    info = detect_format(path)
    assert info.format == context_codec
    assert len(_Seen.prefix) < len(data)
    length, last, window, further = _Seen.answers
    assert length == len(data)
    assert last == data[-1:]
    # The handler's own decompressor decodes the window, and the first bytes past it.
    assert window is True
    assert further is True


def test_damage_fails_the_decode(context_codec: ArchiveFormat) -> None:
    data = bytearray(_probed(_TEXT * 8))
    data[4] = 0  # the end record at once, with a CRC that does not match
    with pytest.raises(FormatDetectionError):
        detect_format(io.BytesIO(bytes(data)), config=_PROBE_ALL)
    assert _Seen.answers[-2:] == [False, False]


def test_an_unreachable_decode_is_none(context_codec: ArchiveFormat) -> None:
    # Over the 1 MiB a probe may decode.
    detect_format(io.BytesIO(_probed(_TEXT * 100)), config=_PROBE_ALL)
    context = _Seen.context
    assert context is not None
    # Past the reach: not run, so it cannot disprove.
    assert context.decodes(2 << 20) is None


@pytest.mark.parametrize("copies", [1, 8], ids=["held-whole", "prefix"])
def test_a_decode_past_the_source_is_none(
    context_codec: ArchiveFormat, tmp_path: Path, copies: int
) -> None:
    # The source does not reach ``end``: no verdict, whether the probe holds the
    # whole source (its window decode already passed) or a prefix of it.
    data = _probed(_TEXT * copies)
    path = tmp_path / "notes.toyctx"
    path.write_bytes(data)
    detect_format(path, config=_PROBE_ALL)
    context = _Seen.context
    assert context is not None
    assert (len(_Seen.prefix) == len(data)) is (copies == 1)
    assert context.decodes(len(data)) is True
    assert context.decodes(len(data) + 1) is None
    assert context.decodes(2 << 20) is None


def test_a_bad_read_is_the_probes_bug(context_codec: ArchiveFormat) -> None:
    detect_format(io.BytesIO(_probed(_TEXT)), config=_PROBE_ALL)
    context = _Seen.context
    assert context is not None
    from archivey import ArchiveyUsageError

    with pytest.raises(ArchiveyUsageError):
        context.read_at(-1, 4)
    with pytest.raises(ArchiveyUsageError):
        context.decodes(-1)


def test_a_one_argument_probe_still_gets_the_bytes_alone() -> None:
    seen: list[tuple[Any, ...]] = []

    def probe(*args: Any) -> DetectionConfidence:
        seen.append(args)
        return DetectionConfidence.PROBABLE

    class OneArgument(ProbedHandler):
        pass

    def one(prefix: bytes) -> DetectionConfidence:
        return probe(prefix)

    OneArgument.probe = staticmethod(one)
    with registration_scope():
        register_codec(OneArgument)
        detect_format(io.BytesIO(_probed(_TEXT)), config=_PROBE_ALL)
    assert seen and all(len(args) == 1 for args in seen)


# --- reopen_input -----------------------------------------------------------------------


class _AgainDecompressor(ProbedDecompressor):
    """Reads its whole input again on its first call, and records it."""

    read: ClassVar[list[bytes | None]] = []

    def __init__(self, call: CodecCall) -> None:
        super().__init__()
        self._call = call
        self._looked = False

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if not self._looked:
            self._looked = True
            again = self._call.reopen_input()
            if again is None:
                _AgainDecompressor.read.append(None)
            else:
                again.seek(10)
                assert again.tell() == 10
                again.seek(0)
                _AgainDecompressor.read.append(again.read())
        return super().decompress(data, max_length)


class AgainHandler(CodecHandler):
    stream_format = StreamFormat("toyagain")
    # So a further stream is found after the first.
    magic = (Magic(0, _PROBED_MAGIC),)

    def decompressor(self, call: CodecCall) -> _AgainDecompressor:
        return _AgainDecompressor(call)


def test_reopen_input_reads_the_input_from_its_start() -> None:
    _AgainDecompressor.read.clear()
    data = _probed(_TEXT)
    with registration_scope():
        register_codec(AgainHandler)
        with open_stream(io.BytesIO(data), format="toyagain") as stream:
            # Reading it again does not move the decode.
            assert stream.read() == _TEXT
    assert _AgainDecompressor.read == [data]


class _ClosedAgainDecompressor(ProbedDecompressor):
    """Closes the reader ``reopen_input()`` gives, then uses it."""

    errors: ClassVar[list[str]] = []

    def __init__(self, call: CodecCall) -> None:
        super().__init__()
        self._call = call
        self._looked = False

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if not self._looked:
            self._looked = True
            again = self._call.reopen_input()
            assert again is not None
            again.close()
            for use in (lambda: again.read(1), again.tell, lambda: again.seek(0)):
                try:
                    use()
                except ValueError:
                    _ClosedAgainDecompressor.errors.append("ValueError")
        return super().decompress(data, max_length)


class ClosedAgainHandler(AgainHandler):
    def decompressor(self, call: CodecCall) -> _ClosedAgainDecompressor:
        return _ClosedAgainDecompressor(call)


def test_a_closed_reopened_input_refuses_reads() -> None:
    _ClosedAgainDecompressor.errors.clear()
    with registration_scope():
        register_codec(ClosedAgainHandler)
        with open_stream(io.BytesIO(_probed(_TEXT)), format="toyagain") as stream:
            # Closing it leaves the decode's own input alone.
            assert stream.read() == _TEXT
    assert _ClosedAgainDecompressor.errors == ["ValueError"] * 3


def test_reopen_input_is_none_on_a_pipe() -> None:
    _AgainDecompressor.read.clear()
    with registration_scope():
        register_codec(AgainHandler)
        with open_stream(
            NonSeekableBytesIO(_probed(_TEXT)), format="toyagain"
        ) as stream:
            assert stream.read() == _TEXT
    assert _AgainDecompressor.read == [None]


def test_reopen_input_is_none_outside_a_decode() -> None:
    assert CodecCall().reopen_input() is None


def test_reopen_input_starts_at_each_concatenated_streams_own_start() -> None:
    _AgainDecompressor.read.clear()
    first, second = _probed(_TEXT), _probed(_TEXT[::-1])
    with registration_scope():
        register_codec(AgainHandler)
        with open_stream(io.BytesIO(first + second), format="toyagain") as stream:
            assert stream.read() == _TEXT + _TEXT[::-1]
    assert _AgainDecompressor.read == [first + second, second]


def test_reopen_input_starts_at_the_stream_not_the_file_position() -> None:
    _AgainDecompressor.read.clear()
    data = _probed(_TEXT)
    source = io.BytesIO(b"x" * 10 + data)
    source.seek(10)
    with registration_scope():
        register_codec(AgainHandler)
        with open_stream(source, format="toyagain") as stream:
            assert stream.read() == _TEXT
    assert _AgainDecompressor.read == [data]


def test_reopen_input_starts_at_the_block_a_seek_restarts_from() -> None:
    from tests.test_codec_api_restart import (
        _BLOCKS,
        _DATA,
        _IN,
        _OUT,
        BlockHandler,
        blk_compress,
    )

    seen: list[bytes | None] = []

    class Handler(BlockHandler):
        def decompressor(self, call: CodecCall) -> Any:
            again = call.reopen_input()
            seen.append(None if again is None else again.read())
            return super().decompressor(call)

    data = blk_compress(*_BLOCKS)
    with registration_scope():
        register_codec(Handler)
        with open_stream(io.BytesIO(data), format="blk", seekable=True) as stream:
            assert stream.read() == _DATA
            stream.seek(_OUT[1] + 2)
            assert stream.read(3) == _DATA[_OUT[1] + 2 : _OUT[1] + 5]
    assert seen[0] == data
    assert seen[-1] == data[_IN[1] :]


def test_a_pickled_call_reads_no_reopen_input() -> None:
    import copy
    import pickle

    call = CodecCall(_reopen_input=lambda: io.BytesIO(b"x"))
    assert call.reopen_input() is not None
    assert pickle.loads(pickle.dumps(call)).reopen_input() is None
    assert copy.deepcopy(call).reopen_input() is None
    # A shallow copy stays in this process, so it keeps the reader.
    assert copy.copy(call).reopen_input() is not None


def _far_probe(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    context.read_at(100_000, 4)
    return DetectionConfidence.REJECTED


class FarHandler(CodecHandler):
    stream_format = StreamFormat("toyfar")
    probe = staticmethod(_far_probe)

    def decompressor(self, call: CodecCall) -> ProbedDecompressor:
        return ProbedDecompressor()


def test_what_the_source_raises_in_a_probe_ends_the_detection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A probe that raises is no match, but the caller's source stopping the probe's
    read is no failure of the probe."""
    with registration_scope():
        register_codec(FarHandler)
        with pytest.raises(SourceStop):
            detect_format(StoppingSource(bytes(300_000), 90_000), config=_PROBE_ALL)
    assert not caplog.records


def _nowhere_probe(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    """Reads where the header says, as a format with a 64-bit offset field does."""
    (offset,) = struct.unpack_from("<Q", prefix)
    _Seen.answers = [context.read_at(offset, 4), context.read_available(offset, 4)]
    return DetectionConfidence.REJECTED


class NowhereHandler(CodecHandler):
    stream_format = StreamFormat("toynowhere")
    probe = staticmethod(_nowhere_probe)

    def decompressor(self, call: CodecCall) -> ProbedDecompressor:
        return ProbedDecompressor()


@pytest.mark.parametrize("offset", [108, 1 << 62, sys.maxsize - 4, sys.maxsize])
@pytest.mark.parametrize("given", ["path", "stream", "stream past its start"])
def test_a_probe_read_past_the_source_is_empty(
    given: str, offset: int, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An offset from the file's bytes can be one that no file reaches, where ``seek``
    raises an error that is not archivey's (``OverflowError``, ``OSError``)."""
    data = struct.pack("<Q", offset) + bytes(100)
    source: Path | io.BytesIO
    if given == "path":
        source = tmp_path / "far.bin"
        source.write_bytes(data)
    else:
        skipped = b"X" if given == "stream past its start" else b""
        source = io.BytesIO(skipped + data)
        source.seek(len(skipped))
    with registration_scope():
        register_codec(NowhereHandler)
        with pytest.raises(FormatDetectionError):
            detect_format(source, config=_PROBE_ALL)
    assert _Seen.answers == [b"", (b"", True)]
    assert not caplog.records


def _greedy_probe(prefix: bytes, *, context: ProbeContext) -> DetectionConfidence:
    _Seen.answers = [
        context.read_at(0, 2 << 20),
        context.read_available(0, 2 << 20),
        context.read_at(0, 1 << 40),
    ]
    return DetectionConfidence.REJECTED


class GreedyHandler(CodecHandler):
    stream_format = StreamFormat("toygreedy")
    probe = staticmethod(_greedy_probe)

    def decompressor(self, call: CodecCall) -> ProbedDecompressor:
        return ProbedDecompressor()


def test_a_probe_read_past_the_probe_reach_is_none(tmp_path: Path) -> None:
    """A length a probe took from the bytes it reads cannot make detection read past
    the 1 MiB probe reach, or allocate it, on a file whose every byte it could
    reach."""
    path = tmp_path / "big.bin"
    path.write_bytes(bytes(3 << 20))
    with registration_scope():
        register_codec(GreedyHandler)
        with pytest.raises(FormatDetectionError):
            detect_format(path, config=_PROBE_ALL)
    assert _Seen.answers == [None, None, None]
