"""Reading on from a decoded stream after a call that raised.

After a failed source read or seek, or an interrupt, the next read returns the bytes at
``tell()`` or raises: never other bytes, and never a verdict on a file that is intact.
``dev-docs/topics/member-streams.md`` §3.
"""

from __future__ import annotations

import bz2
import contextlib
import dis
import functools
import gc
import gzip
import hashlib
import importlib
import io
import linecache
import lzma
import os
import random
import sys
import tarfile
import threading
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType, ModuleType
from typing import Any, BinaryIO, cast

import pytest

import archivey
from archivey import (
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyUsageError,
    ForwardArchiveReader,
    open_archive,
    open_pipe,
    open_stream,
)
from archivey.config import DecoderLimits
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    SourceChangedError,
    StreamChecksumError,
    TruncatedError,
)
from archivey.internal import (
    base_reader,
    bomb_tracker,
    caller_stop,
    diagnostics_collector,
    reader_state,
    walk_handoff,
)
from archivey.internal.backends.sevenzip import reader as sevenzip_reader
from archivey.internal.backends.tar import parser as tar_parser
from archivey.internal.backends.zip import reader as zip_reader
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.source import ArchiveSource
from archivey.internal.streams import (
    archive_stream,
    blocks,
    checked_spans,
    counting,
    decompressor_stream,
    kept_ranges,
    readahead,
    verify,
)
from archivey.internal.streams.callers_source import (
    mark_source_callback,
    mark_source_read,
)
from archivey.internal.streams.codecs import zlib_codec
from archivey.internal.streams.codecs.deflate_decoder import GzipDecompressorStream
from archivey.internal.streams.codecs.framed_decoder import FramedDecoder
from archivey.internal.streams.codecs.xz_decoder import XzDecoder
from archivey.internal.streams.decompressor_stream import DecodeOut, DecompressorStream
from archivey.internal.streams.small_member_stream import SmallMemberStream
from archivey.internal.streams.streamtools import (
    binaryio,
    kept,
    slice as slice_stream,
    sparse as sparse_stream,
)
from archivey.types import Verification
from tests.conftest import requires, requires_binary, requires_for
from tests.memory_util import collector_paused
from tests.sevenzip_salvage_util import write_7z
from tests.streams_util import (
    FailsAfter,
    NonSeekableBytesIO,
    TransientSourceError,
    make_multi_member_lzip,
    make_multi_stream_xz,
)

_NO_ACCELERATOR = ArchiveyConfig(use_rapidgzip="off")


_PARTS = [random.Random(82).randbytes(n) for n in (7_000, 5, 20_000, 15_000)]
_NOISE = random.Random(83).randbytes(100_000)


@pytest.mark.parametrize(
    "error", [TransientSourceError("once"), KeyboardInterrupt()], ids=repr
)
@pytest.mark.parametrize("on", ["read", "seek"])
@pytest.mark.parametrize("case", ["lzip", "lzip-start", "xz", "gzip"])
def test_a_read_after_a_source_error_reads_on_from_the_position(
    case: str, on: str, error: BaseException
) -> None:
    """Each source call from a seek and the read after it fails in turn. The read that
    follows gives the bytes at ``tell()``. The one other answer is xz's: a source error
    met inside the decoder call is kept, and raised again, until a seek."""
    if case == "gzip":
        raw, data = gzip.compress(_NOISE), _NOISE
        warm, target = 10, 99_000
    else:
        data = b"".join(_PARTS)
        build = make_multi_stream_xz if case == "xz" else make_multi_member_lzip
        raw, warm, target = build(_PARTS), 7_100, 7_000
        if case == "lzip-start":
            warm = target = 0

    fired = 0
    for size_first in (False, True):
        for fail_after in range(40):
            source = FailsAfter(raw)
            source.on, source.error = on, error
            with open_stream(source, seekable=True, config=_NO_ACCELERATOR) as stream:
                assert stream.read(warm) == data[:warm]
                source.fail_after = fail_after
                try:
                    if size_first:
                        stream.seek(0, io.SEEK_END)
                    stream.seek(target)
                    stream.read(10)
                except type(error):
                    pass
                if not source.fired:
                    break
                fired += 1
                at = stream.tell()
                try:
                    got = stream.read(1000)
                except TransientSourceError:
                    assert case == "xz"
                    stream.seek(at)
                    got = stream.read(1000)
                assert got == data[at : at + 1000]
                assert stream.read() == data[at + 1000 :]
        else:
            pytest.fail("the source calls never ended")
    assert fired


class _FailsOnceRaw(io.RawIOBase):
    """:class:`FailsAfter` as a raw stream: a short read may have more behind it, so its
    end is only known once a read returns nothing."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = io.BytesIO(data)
        self.fail_after: int | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._data.seek(offset, whence)

    def readinto(self, buffer: Any, /) -> int:
        if self.fail_after is not None:
            if self.fail_after == 0:
                self.fail_after = None
                raise TransientSourceError("the source failed once")
            self.fail_after -= 1
        return self._data.readinto(buffer)


def test_a_source_error_at_the_end_is_not_a_truncation() -> None:
    """The buffer between the source and the decoder makes several source reads for one
    feed. The one that fails at the end of the file drops the bytes of those before it,
    and the retry reads them again."""
    payload = random.Random(1).randbytes(3000)
    raw = gzip.compress(payload)
    fired = 0
    for fail_after in range(40):
        source = _FailsOnceRaw(raw)
        with open_stream(source, seekable=True, config=_NO_ACCELERATOR) as stream:
            source.fail_after = fail_after
            try:
                stream.read()
            except TransientSourceError:
                fired += 1
                assert stream.tell() == 0
                assert stream.read() == payload
            else:
                break
    assert fired > 1


def test_a_source_error_after_xz_moved_the_source_itself() -> None:
    """A resume at an xz block ends with that block's stream, and the decoder then moves
    the source to the next stream. A source read that fails after that is made again
    from there."""
    parts = [random.Random(i).randbytes(150_000) for i in range(3)]
    data, raw = b"".join(parts), make_multi_stream_xz(parts)
    fired = 0
    for fail_after in range(40):
        source = FailsAfter(raw)
        with open_stream(source, seekable=True) as stream:
            stream.seek(0, io.SEEK_END)
            stream.seek(100_000)
            assert stream.read(100_000) == data[100_000:200_000]
            source.fail_after = fail_after
            got = b""
            while True:
                try:
                    chunk = stream.read(10_000)
                except TransientSourceError:
                    fired += 1
                    assert stream.tell() == 200_000 + len(got)
                    continue
                if not chunk:
                    break
                got += chunk
            assert got == data[200_000:]
            if not source.fired:
                break
    assert fired


def test_a_source_error_while_looking_for_the_bytes_before_damage() -> None:
    """Damaged data is decoded a second time to find the last good byte. A source error
    there is the source's own: it does not leave the data error behind as the answer
    for a member that ends before the damage."""
    content = random.Random(1).randbytes(9000)
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, body in (("a", content), ("b", bytes(900))):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    raw = bytearray(gzip.compress(out.getvalue()))
    raw[-8] ^= 0xFF  # the gzip CRC-32

    fired = 0
    for fail_after in range(20):
        source = FailsAfter(raw)
        with open_archive(source) as reader:
            report = reader.members_report()
            assert report.error is not None
            # By name the failed checksum raises: the member comes from the report.
            member = report.members[0]
            source.fail_after = fail_after
            try:
                reader.read(member)
            except TransientSourceError:
                fired += 1
            else:
                break
            assert reader.read(member) == content
    assert fired


# --- interrupts -------------------------------------------------------------------------


def _interrupt_one_feed(monkeypatch: pytest.MonkeyPatch, decoder: type) -> None:
    """Have the next decoder call decode, and lose its result to an interrupt: Python
    raises for a signal that arrives in library code as the call returns."""
    real = decoder.feed

    def interrupted(self: Any, chunk: bytes, max_length: int = -1) -> DecodeOut:
        monkeypatch.setattr(decoder, "feed", real)
        real(self, chunk, max_length)
        raise KeyboardInterrupt

    monkeypatch.setattr(decoder, "feed", interrupted)


_STEPS = ["read", "read-all", "size", "gap"]


def _alone(data: bytes) -> bytes:
    return lzma.compress(data, format=lzma.FORMAT_ALONE)


@pytest.mark.parametrize(
    ("fmt", "compress", "decoder", "step"),
    [
        *(("lzma", _alone, FramedDecoder, step) for step in _STEPS),
        # xz knows its size without a decode.
        *(("xz", lzma.compress, XzDecoder, s) for s in _STEPS if s != "size"),
    ],
)
def test_a_read_after_an_interrupted_decode_skips_nothing(
    monkeypatch: pytest.MonkeyPatch,
    fmt: str,
    compress: Callable[[bytes], bytes],
    decoder: type,
    step: str,
) -> None:
    """The decoder has moved past output that nobody got, so the next read replaces it
    and decodes back to the position. The interrupted call is a read, a read to the
    end, a seek to the end or the decode of a seek's gap."""
    data = random.Random(5).randbytes(200_000)
    with open_stream(io.BytesIO(compress(data)), format=fmt, seekable=True) as stream:
        assert stream.read(10_000) == data[:10_000]
        while stream.tell() < 100_000 and step == "read":
            stream.read(7_000)
        at = stream.tell()
        _interrupt_one_feed(monkeypatch, decoder)
        with pytest.raises(KeyboardInterrupt):
            if step == "read":
                while chunk := stream.read(10_000):
                    at += len(chunk)
            elif step == "read-all":
                stream.read()
            elif step == "size":
                stream.seek(0, io.SEEK_END)
                stream.read()
            else:
                at = stream.seek(150_000)
                stream.read(10)
        if step != "size":
            assert stream.tell() == at
        at = stream.tell()
        assert stream.read(1000) == data[at : at + 1000]
        assert stream.read() == data[at + 1000 :]


def test_a_seek_after_an_interrupted_decode_restarts_the_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seek that would decode nothing, to the position or into the buffered bytes,
    does not go on with the interrupted decoder."""
    data = random.Random(5).randbytes(200_000)
    for ahead in (0, 10, 50_000):
        source = io.BytesIO(_alone(data))
        with open_stream(source, format="lzma", seekable=True) as stream:
            assert stream.read(10) == data[:10]
            _interrupt_one_feed(monkeypatch, FramedDecoder)
            with pytest.raises(KeyboardInterrupt):
                stream.read()
            assert stream.seek(ahead, io.SEEK_CUR) == 10 + ahead
            assert stream.read(1000) == data[10 + ahead : 1010 + ahead]


def test_a_pipe_refuses_to_read_on_after_an_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe cannot be decoded again, so the bytes the interrupt took are lost: every
    later read says so, and the position does not move."""
    data = random.Random(5).randbytes(200_000)
    with open_stream(NonSeekableBytesIO(_alone(data)), format="lzma") as stream:
        assert stream.read(10) == data[:10]
        _interrupt_one_feed(monkeypatch, FramedDecoder)
        with pytest.raises(KeyboardInterrupt):
            stream.read()
        for n in (10, -1):
            with pytest.raises(ArchiveyUsageError, match="interrupted"):
                stream.read(n)
        assert stream.tell() == 10


class _FailingPipe(io.RawIOBase):
    """A pipe whose read number ``fail_at`` (with no ``error``, the one after it too, as
    a buffer over the pipe hides a lone stall) takes ``taken`` bytes, then raises
    ``error``, or returns ``None`` when there is none."""

    def __init__(
        self, data: bytes, fail_at: int, taken: int = 0, error: OSError | None = None
    ) -> None:
        super().__init__()
        self._data = io.BytesIO(data)
        self._reads_left = fail_at
        self._taken = taken
        self._error = error

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int | None:
        self._reads_left -= 1
        if self._error is None and self._reads_left in (0, -1):
            return None
        if self._reads_left == 0 and self._error is not None:
            self._data.read(self._taken)
            raise self._error
        with memoryview(buffer) as view, view[:20_000] as part:
            return self._data.readinto(part)


def _pipe_bytes(kind: str, data: bytes) -> bytes:
    out = io.BytesIO()
    if kind == "gz":
        return gzip.compress(data)
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo("a")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return gzip.compress(out.getvalue()) if kind == "tar.gz" else out.getvalue()


@contextmanager
def _one_content(kind: str, source: Any) -> Iterator[Any]:
    if kind == "gz":
        with open_stream(source) as stream:
            yield stream
        return
    with open_pipe(source) as reader:
        for _member, stream in reader.stream_members():
            yield stream
            return  # the rest of the pipe is not asked for


_PIPE_KINDS = ["gz", "tar", "tar.gz"]


@pytest.mark.parametrize("error", [TransientSourceError, BlockingIOError])
@pytest.mark.parametrize("buffered", [False, True], ids=["raw", "buffered"])
@pytest.mark.parametrize("kind", _PIPE_KINDS)
def test_a_pipe_refuses_to_read_on_after_a_source_error(
    kind: str, buffered: bool, error: type[OSError]
) -> None:
    """A read that raised may have taken bytes, and nothing can go back to them: every
    later read says so. Reading on gave wrong bytes. An ``io.BufferedReader`` loses
    bytes even when the pipe under it does not: it drops what it had gathered, also when
    that pipe raises ``BlockingIOError``."""
    data = random.Random(5).randbytes(300_000)
    raw = _pipe_bytes(kind, data)
    met = 0
    for fail_at in range(2, 12):
        taken = 0 if buffered else 5
        pipe = _FailingPipe(raw, fail_at, taken, error("once"))
        source = io.BufferedReader(pipe, 50_000) if buffered else pipe
        got = b""
        try:
            with _one_content(kind, source) as stream:
                try:
                    while chunk := stream.read(5000):
                        got += chunk
                except error:
                    met += 1
                    # What was decoded before the failure may still come out.
                    for size in (1000, 1):
                        with pytest.raises(ArchiveyUsageError, match="seek back"):
                            while chunk := stream.read(size):
                                got += chunk
                    for n in (10, -1):
                        with pytest.raises(
                            ArchiveyUsageError, match="cannot seek back"
                        ):
                            stream.read(n)
                    assert stream.tell() == len(got)
        except error:
            pass  # the open, or the walk to the member, met it
        assert data.startswith(got), fail_at
    assert met


@pytest.mark.parametrize("buffered", [False, True], ids=["raw", "buffered"])
@pytest.mark.parametrize("kind", _PIPE_KINDS)
def test_a_pipe_reads_on_after_a_stall(kind: str, buffered: bool) -> None:
    """``None`` from the pipe says that nothing was ready, so nothing was taken: the
    read raises ``BlockingIOError`` and the next one goes on from the first byte not
    returned."""
    data = random.Random(5).randbytes(300_000)
    raw = _pipe_bytes(kind, data)
    met = 0
    for fail_at in range(2, 12):
        pipe = _FailingPipe(raw, fail_at)
        source = io.BufferedReader(pipe, 50_000) if buffered else pipe
        got = b""
        try:
            with _one_content(kind, source) as stream:
                while True:
                    try:
                        chunk = stream.read(5000)
                    except BlockingIOError:
                        met += 1
                        continue
                    if not chunk:
                        break
                    got += chunk
        except BlockingIOError:
            continue  # the open, or the walk to the member, met it
        assert got == data, fail_at
    assert met


def test_a_refused_seek_does_not_stop_the_reads_of_a_pipe() -> None:
    """The refusal does not touch the pipe."""
    source = ArchiveSource.for_stream(NonSeekableBytesIO(b"abc"))
    assert source.read(1) == b"a"
    with pytest.raises(io.UnsupportedOperation):
        source.seek(0)
    assert source.read() == b"bc"


def test_a_pipe_whose_read_raised_a_verdict_raises_it_again() -> None:
    """A nested archive's data ends early: the reader inside gives up the member, and
    its next read says "truncated" again, not that the source was misused."""

    class _Cut(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def readinto(self, b: bytearray) -> int:  # type: ignore[override]
            raise TruncatedError("the archive ends here")

    source = ArchiveSource.for_stream(_Cut())  # type: ignore[arg-type]
    source.reads_archiveys_own()
    for _ in range(2):
        with pytest.raises(TruncatedError, match="the archive ends here"):
            source.read(10)


def test_an_archivey_stream_as_a_pipe_is_read_on_after_its_error() -> None:
    """A member stream that failed goes on from its position, so an archive read from
    it as a pipe does too."""
    data = random.Random(5).randbytes(300_000)
    inner = gzip.compress(data)
    source = FailsAfter(_pipe_bytes("tar", inner))
    with (
        open_archive(source) as outer,
        outer.open("a") as member,
        open_stream(member) as stream,
    ):
        assert not member.seekable()
        got = stream.read(10)
        source.fail_after = 1
        with pytest.raises(TransientSourceError):
            stream.read()
        assert got + stream.read() == data


def test_memory_that_runs_out_after_the_decode_loses_no_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decoder has moved on when the stream fails to take its output."""
    data = random.Random(5).randbytes(200_000)
    stream = GzipDecompressorStream(io.BytesIO(gzip.compress(data)))
    with stream:
        assert stream.read(10) == data[:10]
        real = DecompressorStream._ingest_decode

        def fails(self: DecompressorStream, out: DecodeOut) -> bytes:
            monkeypatch.setattr(DecompressorStream, "_ingest_decode", real)
            real(self, out)
            raise MemoryError

        monkeypatch.setattr(DecompressorStream, "_ingest_decode", fails)
        with pytest.raises(MemoryError):
            stream.read(100_000)
        assert stream.tell() == 10
        assert stream.read(100_000) == data[10:100_010]


def test_a_restart_that_fails_is_tried_again() -> None:
    """The seek back of a restart fails, once after it moved the source: a seek to
    where the old decoder stood does not go on with it from the wrong place."""

    class _MovesThenFails(io.BytesIO):
        armed = False

        def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
            at = super().seek(offset, whence)
            if self.armed:
                self.armed = False
                raise TransientSourceError("moved, then failed")
            return at

    data = random.Random(5).randbytes(400_000)
    source = _MovesThenFails(zlib.compress(data))
    with open_stream(source, format="zlib", seekable=True) as stream:
        assert stream.read(100_000) == data[:100_000]
        stream.seek(0)
        source.armed = True
        with pytest.raises(TransientSourceError):
            stream.read(10)
        assert stream.tell() == 0
        stream.seek(100_000)
        assert stream.read() == data[100_000:]


class _Interrupt(BaseException):
    """What a signal handler raises, on any line of the code it stops."""


def _in_its_own_thread(test: Callable[..., None]) -> Callable[..., None]:
    """Run ``test`` in a new thread. CPython 3.11 keeps the exception being handled when
    a trace function raises inside an ``except`` block's own bookkeeping, and every
    later error in that thread then gets it as its ``__context__``, also in other
    tests."""

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        raised: list[BaseException] = []

        def body() -> None:
            try:
                test(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - raised again below
                raised.append(exc)

        thread = threading.Thread(target=body)
        thread.start()
        thread.join()
        if raised:
            raise raised[0]

    return run


_PYPY = sys.implementation.name == "pypy"


def _set_jit(param: str) -> None:
    """``pypyjit.set_param(param)``; nothing on CPython."""
    if _PYPY:
        importlib.import_module("pypyjit").set_param(param)


_NOP = dis.opmap["NOP"]


def _no_interrupt_here(frame: FrameType) -> bool:
    """Whether a trace function must not raise at this line of ``frame``.

    Under a finalizer (``__del__``, which PyPy runs at any line) a raise never reaches
    the call under test: the interpreter reports it as unraisable and goes on.

    PyPy 7.3.23 turns an exception that ``__exit__`` raises into ``TypeError: 'bytes'
    object is not callable`` when the ``with`` block is left by a ``return`` of some
    shapes (``DecompressorStream._read`` has one). That is the interpreter's fault,
    with or without a trace function, so no line of an ``__exit__`` is taken there.

    CPython 3.12 comes back to the line of a ``return`` in a ``try`` once its value is
    there, for a ``NOP`` that the block's handlers do not cover. A signal handler runs
    at a call or a jump back, never at a ``NOP``, so only a trace function can raise
    there.
    """
    if _PYPY:
        if frame.f_code.co_name == "__exit__":
            return True
    elif (
        linecache.getline(frame.f_code.co_filename, frame.f_lineno)
        .lstrip()
        .startswith("return ")
        and frame.f_code.co_code[frame.f_lasti] == _NOP
    ):
        return True
    at: FrameType | None = frame
    while at is not None:
        if at.f_code.co_name == "__del__":
            return True
        at = at.f_back
    return False


@functools.cache
def _never_counted(path: str, lineno: int) -> bool:
    """Whether the trace functions pass over this line: a ``with`` line, or one that
    names a lock. A trace function can raise between a lock's ``__enter__`` and its
    block, where no signal handler runs."""
    text = linecache.getline(path, lineno).strip()
    return text.startswith("with ") or "lock" in text.lower()


@contextmanager
def _tracing(
    each_line: Callable[..., Any], ran: list[int], line: int
) -> Iterator[None]:
    """Run the block under the trace function ``each_line``, which raises
    :class:`_Interrupt` when ``ran[0]`` reaches ``line``.

    PyPy finalizes an abandoned generator or stream at any line, not where the last
    reference went. An interrupt raised while it does so never reaches the call under
    test: the interpreter hands it to ``sys.unraisablehook``. Here that interrupt is
    taken back, and the next counted line raises it. When no counted line follows,
    the count stays at ``line``, as after an interrupt nothing caught: the caller's
    walk goes on to the next line.

    CPython's cyclic collector is off meanwhile. It can run inside the traced call and
    close a stream that an earlier test dropped, and ``IOBase``'s finalizer is C code:
    no ``__del__`` frame tells its ``close()`` from a line of the call under test.

    PyPy's JIT is off meanwhile. It gains nothing from a traced walk, and with it on,
    each walk makes the next ones slower, until one passes the suite's time limit."""
    hook = sys.unraisablehook
    owed = False
    collects = not _PYPY and gc.isenabled()

    def taken_back(unraisable: Any) -> None:
        nonlocal owed
        if isinstance(unraisable.exc_value, _Interrupt):
            ran[0] = line - 1
            owed = True
        else:
            hook(unraisable)

    before = sys.gettrace()
    sys.unraisablehook = taken_back
    _set_jit("off")
    if collects:
        gc.disable()
    sys.settrace(each_line)
    try:
        yield
    finally:
        sys.settrace(before)
        if collects:
            gc.enable()
        _set_jit("default")
        sys.unraisablehook = hook
        if owed and ran[0] < line:
            ran[0] = line


@contextmanager
def _interrupt_at(line: int) -> Iterator[list[int]]:
    """Raise :class:`_Interrupt` before the ``line``-th line of the decompressor
    stream's module that runs inside this block; gives how many lines ran."""
    module, ran = decompressor_stream.__file__, [0]

    def each_line(frame: FrameType, event: str, arg: object) -> Any:
        if frame.f_code.co_filename != module:
            return None
        if event == "line":
            if _no_interrupt_here(frame):
                return each_line
            ran[0] += 1
            if ran[0] == line:
                raise _Interrupt
        return each_line

    with _tracing(each_line, ran, line):
        yield ran


_CALLS: dict[str, Callable[[DecompressorStream], object]] = {
    "read": lambda s: (s.read(9_000), s.read(20)),
    "read-all": lambda s: s.read(),
    "seek-back": lambda s: (s.seek(3), s.read(20)),
    "seek-on": lambda s: (s.seek(25_000), s.read(20)),
    "size": lambda s: (s.seek(0, io.SEEK_END), s.seek(5), s.read(20)),
}


@_in_its_own_thread
@pytest.mark.parametrize("call", _CALLS)
def test_an_interrupt_on_any_line_loses_no_bytes(
    monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """A signal lands anywhere in a read, not only in the decoder call: also between
    the call and the lines that take its output and move the position."""
    monkeypatch.setattr(decompressor_stream, "FEED_SLICE", 8192)
    monkeypatch.setattr(decompressor_stream, "_SEEKABLE_FEED_OUTPUT", 4096)
    data = random.Random(5).randbytes(30_000)
    raw = gzip.compress(data)
    for line in range(1, 100_000):
        with GzipDecompressorStream(io.BytesIO(raw)) as stream:
            assert stream.read(10) == data[:10]
            with _interrupt_at(line) as ran, contextlib.suppress(_Interrupt):
                _CALLS[call](stream)
            at = stream.tell()
            got = stream.read(100)
            # Compared outside the assert: a diff of the bytes says nothing.
            right = got == data[at : at + 100] and stream.read() == data[at + 100 :]
            assert right, f"line {line}, at {at}"
            if ran[0] < line:
                break
    assert line > 10


@_in_its_own_thread
def test_an_interrupt_on_any_line_before_damage_keeps_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bytes before a decode error wait in the buffer with the error behind them.
    An interrupt while a read takes some of them does not shift the rest."""
    monkeypatch.setattr(decompressor_stream, "_SEEKABLE_FEED_OUTPUT", 64)
    data = random.Random(5).randbytes(1_500)
    raw = bytearray(gzip.compress(data))
    raw[-8] ^= 0xFF  # the CRC-32

    def rest(stream: DecompressorStream) -> bytes:
        got = b""
        while True:
            try:
                got += stream.read(400)
            except CorruptionError:
                return got

    with GzipDecompressorStream(io.BytesIO(raw)) as stream:
        whole = rest(stream)
    assert data.startswith(whole) and len(whole) > 1_000
    for line in range(1, 100_000, _ANYWHERE_STEP):
        with GzipDecompressorStream(io.BytesIO(raw)) as stream:
            assert stream.read(10) == data[:10]
            with _interrupt_at(line) as ran, contextlib.suppress(_Interrupt):
                rest(stream)
            at = stream.tell()
            got = rest(stream)
            right = got == whole[at:]
            assert right, f"line {line}, at {at}"
            if ran[0] < line:
                break
    assert line > 10


# The layers above the decoder count positions of their own. The tests below interrupt
# a call of the public stream on each line of one of those layers in turn.

_LAYER_DATA = random.Random(86).randbytes(30_000)
_LAYER_MEMBERS = {"a.bin": b"a" * 4000, "b.bin": _LAYER_DATA, "c.bin": b"c" * 3000}


@contextmanager
def _interrupt_in(module: ModuleType, line: int) -> Iterator[list[int]]:
    """Raise :class:`_Interrupt` before the ``line``-th line of ``module`` that runs
    inside this block; gives how many lines ran. A ``with`` line and a line that names
    a lock do not count: a trace function can raise between a lock's ``__enter__`` and
    its block, where no signal handler runs."""
    path, ran = module.__file__, [0]
    assert path is not None

    def each_line(frame: FrameType, event: str, arg: object) -> Any:
        if frame.f_code.co_filename != path:
            return None
        if event == "line":
            if _never_counted(path, frame.f_lineno):
                return each_line
            if _no_interrupt_here(frame):
                return each_line
            ran[0] += 1
            if ran[0] == line:
                raise _Interrupt
        return each_line

    with _tracing(each_line, ran, line):
        yield ran


class _LayerPipe(io.RawIOBase):
    """A source that cannot seek."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._inner = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any, /) -> int:
        return self._inner.readinto(b)


def _layer_zip(method: int = zipfile.ZIP_STORED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, data in _LAYER_MEMBERS.items():
            archive.writestr(name, data)
    return out.getvalue()


def _layer_tar(mode: str) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as archive:
        for name, data in _LAYER_MEMBERS.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


@contextmanager
def _whole_stream(raw: bytes) -> Iterator[BinaryIO]:
    with open_stream(io.BytesIO(raw), config=_NO_ACCELERATOR) as stream:
        yield stream


@contextmanager
def _held_stream(
    raw: bytes, format: str | None = None, *, seekable: bool = False
) -> Iterator[BinaryIO]:
    with open_stream(
        io.BytesIO(raw),
        format=format,
        seekable=seekable,
        config=ArchiveyConfig(use_rapidgzip="on"),
    ) as stream:
        yield stream


def _open_pass(
    raw: bytes, *, pipe: bool, config: ArchiveyConfig = _NO_ACCELERATOR
) -> ForwardArchiveReader:
    if pipe:
        return open_pipe(cast("BinaryIO", _LayerPipe(raw)), config=config)
    return open_archive(io.BytesIO(raw), streaming=True, config=config)


@contextmanager
def _member_of_pass(raw: bytes, *, pipe: bool) -> Iterator[BinaryIO]:
    """The stream of ``b.bin`` in a ``stream_members()`` pass over ``raw``."""
    with _open_pass(raw, pipe=pipe) as reader:
        for member, stream in reader.stream_members():
            if member.name == "b.bin":
                assert stream is not None
                yield stream
                return
        raise AssertionError("b.bin not found")


@contextmanager
def _member_opened(raw: bytes) -> Iterator[BinaryIO]:
    """``open("b.bin")`` of a reader with ``seekable_members=True``."""
    with (
        open_archive(
            io.BytesIO(raw), seekable_members=True, config=_NO_ACCELERATOR
        ) as reader,
        reader.open("b.bin") as stream,
    ):
        yield stream


@contextmanager
def _member_opened_forward(raw: bytes) -> Iterator[BinaryIO]:
    """``open("b.bin")`` of a reader with no ``seekable_members``."""
    with (
        open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader,
        reader.open("b.bin") as stream,
    ):
        yield stream


def _size_then_back(stream: BinaryIO) -> object:
    stream.seek(0, io.SEEK_END)
    return stream.seek(5)


# name: (the layer's module, how the stream is opened, the calls that are interrupted)
_LAYERS: dict[
    str,
    tuple[
        ModuleType,
        Callable[[], contextlib.AbstractContextManager[BinaryIO]],
        list[Callable[[BinaryIO], object]],
    ],
] = {
    "ratio guard of open_stream()": (
        bomb_tracker,
        lambda: _whole_stream(gzip.compress(_LAYER_DATA)),
        [lambda s: s.read(9_000), lambda s: s.read()],
    ),
    # A read to the end of a zlib stream under rapidgzip is held back until its end
    # check ran (``read_held_to_end``): the guard counts it at the end, in one store.
    "ratio guard of a held read to the end (rapidgzip)": (
        bomb_tracker,
        lambda: _held_stream(zlib.compress(_LAYER_DATA)),
        [lambda s: s.read(), lambda s: (s.read(9_000), s.read())],
    ),
    "held read to the end under the ratio guard (rapidgzip)": (
        binaryio,
        lambda: _held_stream(zlib.compress(_LAYER_DATA)),
        [lambda s: s.read(), lambda s: (s.read(9_000), s.read())],
    ),
    # The end check takes bytes from rapidgzip and then counts them, in reads and in
    # the read-through of a seek forward.
    "end check of a zlib stream (rapidgzip)": (
        zlib_codec,
        lambda: _held_stream(zlib.compress(_LAYER_DATA)),
        [lambda s: (s.read(9_000), s.read()), lambda s: s.read()],
    ),
    "end check of a zlib stream that seeks (rapidgzip)": (
        zlib_codec,
        lambda: _held_stream(zlib.compress(_LAYER_DATA), seekable=True),
        [
            lambda s: (s.read(9_000), s.read()),
            lambda s: s.read(),
            lambda s: (s.read(9_000), s.seek(20_000), s.read(100)),
            lambda s: (s.read(9_000), s.seek(0, io.SEEK_END)),
        ],
    ),
    "read buffer of a TAR pass": (
        readahead,
        lambda: _member_of_pass(_layer_tar("w"), pipe=False),
        [lambda s: [s.read(3_000) for _ in range(6)]],
    ),
    "TAR walk on a pipe": (
        tar_parser,
        lambda: _member_of_pass(_layer_tar("w"), pipe=True),
        [lambda s: [s.read(3_000) for _ in range(6)]],
    ),
    # The ratio guard above a member stream that cannot say where it is.
    "ratio guard of a gzipped TAR on a pipe": (
        bomb_tracker,
        lambda: _member_of_pass(_layer_tar("w:gz"), pipe=True),
        [lambda s: (s.read(9_000), s.read(20)), lambda s: s.read()],
    ),
    "blocking read under the ratio guard of a gzipped TAR on a pipe": (
        binaryio,
        lambda: _member_of_pass(_layer_tar("w:gz"), pipe=True),
        [lambda s: (s.read(9_000), s.read(20)), lambda s: s.read()],
    ),
    "blocking read of a TAR on a pipe": (
        binaryio,
        lambda: _member_of_pass(_layer_tar("w"), pipe=True),
        [lambda s: (s.read(9_000), s.read(20)), lambda s: s.read()],
    ),
    # The layers under a pipe's walk cannot ask the pipe again either.
    "byte count under a gzipped TAR on a pipe": (
        counting,
        lambda: _member_of_pass(_layer_tar("w:gz"), pipe=True),
        [lambda s: (s.read(9_000), s.read(20)), lambda s: s.read()],
    ),
    "kept ranges of a compressed TAR": (
        kept_ranges,
        lambda: _member_opened(_layer_tar("w:gz")),
        [
            lambda s: s.read(),
            lambda s: s.read(9_000),
            # A seek back starts keeping: the reads then fill and use the store.
            lambda s: (
                s.read(9_000),
                s.seek(1_000),
                s.read(15_000),
                s.seek(500),
                s.read(3_000),
            ),
        ],
    ),
    "verifier of a deflated member": (
        verify,
        lambda: _member_opened(_layer_zip(zipfile.ZIP_DEFLATED)),
        [lambda s: (s.read(9_000), s.read(20)), lambda s: s.read()],
    ),
    "verifier seek": (
        verify,
        lambda: _member_opened(_layer_zip()),
        [
            _size_then_back,
            lambda s: (s.read(9_000), s.seek(20_000), s.read(20), s.seek(100)),
            lambda s: s.read(),
        ],
    ),
    # A seek forward in a deflated member is deferred: the next read decodes the
    # gap through the hashers first. The stored member above plans no such read.
    "verifier read-through of a deferred seek": (
        verify,
        lambda: _member_opened(_layer_zip(zipfile.ZIP_DEFLATED)),
        [
            lambda s: (
                s.read(9_000),
                s.seek(100),
                s.read(15_000),
                s.seek(20_000),
                s.read(50),
            )
        ],
    ),
    # A whole read() keeps the chunks it has when a later one raises.
    "kept chunks of a whole read of a CPIO on a pipe": (
        kept,
        lambda: _member_of_pass(_layer_cpio(), pipe=True),
        [lambda s: s.read()],
    ),
    # The read buffer above a source that seeks: the layers under it lose the bytes
    # of an interrupted fill unless the buffer puts the source back.
    "walk handoff under the read buffer of a compressed TAR": (
        walk_handoff,
        lambda: _member_opened_forward(_layer_tar("w:gz")),
        [lambda s: [s.read(3_000) for _ in range(6)]],
    ),
    "slice under the read buffer of a compressed TAR": (
        slice_stream,
        lambda: _member_opened_forward(_layer_tar("w:gz")),
        [lambda s: [s.read(3_000) for _ in range(6)]],
    ),
}


@_in_its_own_thread
@pytest.mark.parametrize(
    "layer",
    [
        pytest.param(layer, marks=requires("archivey_package_formats"))
        if "CPIO" in layer
        else pytest.param(layer, marks=requires("rapidgzip"))
        if "rapidgzip" in layer
        else layer
        for layer in _LAYERS
    ],
)
def test_an_interrupt_on_any_line_of_a_layer_above_the_decoder(layer: str) -> None:
    """Each layer between the decoder and the caller counts the bytes it passed on. An
    interrupt between its read of the layer below and that count must not leave it
    behind: the reads that follow return the bytes from ``tell()`` on, or refuse. They
    never call the data damaged. So does a read after a seek back to the start."""
    module, opened, calls = _LAYERS[layer]
    wrong: list[str] = []
    for call in calls:
        for line in range(1, 100_000):
            with opened() as stream:
                interrupted = False
                with _interrupt_in(module, line) as ran:
                    try:
                        call(stream)
                    except _Interrupt:
                        interrupted = True
                if ran[0] < line:
                    break
                if not interrupted:
                    continue
                try:
                    at = stream.tell()
                    rest = stream.read()
                    # A stream that seeks serves the same bytes again, also from
                    # what a layer kept while the interrupted call ran.
                    again = stream.seek(0) if stream.seekable() else None
                    whole = _LAYER_DATA if again is None else stream.read()
                except ArchiveyError as e:
                    # A verdict on the data, which is sound.
                    wrong.append(f"line {line}: {type(e).__name__}: {e}")
                    continue
                except Exception:  # noqa: BLE001, S112 - a refusal keeps the rule
                    continue
                if rest != _LAYER_DATA[at:]:
                    wrong.append(
                        f"line {line}: tell()={at}, then {len(rest)} bytes that are "
                        f"not the {len(_LAYER_DATA) - at} from there"
                    )
                elif whole != _LAYER_DATA:
                    wrong.append(f"line {line}: wrong bytes after a seek to 0")
        assert line > 5, "the call never ran the module"
    assert not wrong, wrong


def _sparse_tar(data: bytes) -> tuple[bytes, bytes]:
    """A TAR with one GNU sparse member that stores ``data`` in two chunks, and the
    member's bytes: a hole, a chunk, a hole, a chunk, a hole."""
    from tests.test_audit_tar_streams import _sparse_member

    half, hole = len(data) // 2, 4096
    second = hole + half + hole
    raw = _sparse_member(
        "gnu-old", [(hole, half), (second, half)], second + half + hole, data
    )
    zeros = bytes(hole)
    return raw + bytes(1024), zeros + data[:half] + zeros + data[half:] + zeros


@contextmanager
def _only_member(raw: bytes, how: str) -> Iterator[BinaryIO]:
    if how == "open()":
        with (
            open_archive(
                io.BytesIO(raw), seekable_members=True, config=_NO_ACCELERATOR
            ) as reader,
            reader.open(reader.members()[0]) as stream,
        ):
            yield stream
        return
    with _open_pass(raw, pipe=how == "pipe") as pass_:
        for _, stream in pass_.stream_members():
            assert stream is not None
            yield stream
            return


@_in_its_own_thread
@pytest.mark.parametrize("how", ["pipe", "streaming", "open()"])
def test_an_interrupt_while_a_sparse_tar_member_is_read(how: str) -> None:
    """After an interrupt on any line of the sparse stream, the next reads return the
    member's bytes from ``tell()`` on, or raise the ``ArchiveyUsageError`` that says to
    open the archive again. Never a plain ``ValueError``, a damage error, or the bytes
    of another place. A stream that seeks always reads on."""
    raw, expected = _sparse_tar(_LAYER_DATA[:8192])
    calls: list[Callable[[BinaryIO], object]] = [
        lambda s: [s.read(3_000) for _ in range(7)],
        lambda s: s.read(),
    ]
    if how == "open()":
        calls.append(lambda s: (s.seek(6_000), s.read(9), s.seek(14_000), s.read(9)))
        calls.append(lambda s: (s.seek(14_000), s.read(9), s.seek(6_000), s.read(9)))
    wrong: list[str] = []
    for call in calls:
        for line in range(1, 100_000):
            with _only_member(raw, how) as stream:
                assert stream.read(1) == b"\0"  # The first read opens the stream.
                interrupted = False
                with _interrupt_in(sparse_stream, line) as ran:
                    try:
                        call(stream)
                    except _Interrupt:
                        interrupted = True
                if ran[0] < line:
                    break
                if not interrupted:
                    continue
                problem = _problem_reading_on(stream, expected)
                if problem == "refused" and how != "open()":
                    continue
                if problem is not None:
                    wrong.append(f"line {line}: {problem}")
        assert line > 5, "the call never ran the module"
    assert not wrong, wrong


def _problem_reading_on(stream: BinaryIO, expected: bytes) -> str | None:
    """What is wrong with the sized reads of ``stream`` from ``tell()`` to its end:
    ``"refused"`` for the refusal that says to open the archive again."""
    try:
        at = stream.tell()
        while piece := stream.read(700):
            if piece != expected[at : at + len(piece)]:
                return f"wrong bytes at {at}"
            at += len(piece)
    except ArchiveyUsageError as e:
        return "refused" if "Open the archive again" in str(e) else str(e)
    except Exception as e:  # noqa: BLE001 - reported by the caller
        return f"{type(e).__name__}: {e}"
    return None if at == len(expected) else f"ended at {at}"


class _FailsOnceFrom(io.RawIOBase):
    """A source that seeks, whose first read from ``at`` on raises once and takes
    nothing."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__()
        self._inner = io.BytesIO(data)
        self._at: int | None = at

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._inner.seek(offset, whence)

    def tell(self) -> int:
        return self._inner.tell()

    def readinto(self, b: Any, /) -> int:
        if self._at is not None and self.tell() >= self._at:
            self._at = None
            raise OSError("transient")
        return self._inner.readinto(b)


def test_a_streamed_sparse_tar_member_reads_on_after_a_source_error() -> None:
    """A source that can seek is read again after an error, by a streaming pass too:
    a sparse member goes on where it was, as an ordinary member does."""
    raw, expected = _sparse_tar(random.Random(5).randbytes(600_000))
    source = cast("BinaryIO", _FailsOnceFrom(raw, 400_000))
    with open_archive(source, streaming=True, config=_NO_ACCELERATOR) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            with pytest.raises(OSError, match="transient"):
                stream.read()
            assert stream.tell() == 0
            assert stream.read() == expected


@_in_its_own_thread
@requires("rapidgzip")
@pytest.mark.parametrize(
    "call",
    [
        lambda s: (s.read(9_000), s.read()),
        lambda s: s.read(),
        lambda s: (s.read(9_000), s.seek(0, io.SEEK_END)),
    ],
    ids=["two reads", "one read", "a seek to the end"],
)
def test_an_interrupt_in_the_zlib_end_check_does_not_lose_the_adler_check(
    call: Callable[[BinaryIO], object],
) -> None:
    """A zlib stream with a wrong Adler-32, decoded by rapidgzip, is refused after an
    interrupt in the end check's module too: a read to the end that follows raises
    (the check, or a refusal), from where the stream stands and after a seek back to
    the start.

    This guards the whole stack, not the end check alone. rapidgzip 0.17 checks each
    stream's Adler-32 itself, so on this input its own error comes first and the read
    goes to the standard library. That the end check still sums every byte after an
    interrupt is shown by the layer table: a gap summed wrongly raises on sound data
    there."""
    raw = bytearray(zlib.compress(_LAYER_DATA))
    raw[-1] ^= 0xFF
    with (
        _held_stream(bytes(raw), "zlib", seekable=True) as stream,
        pytest.raises(StreamChecksumError),
    ):
        stream.read()
    passed: list[str] = []
    for line in range(1, 100_000):
        with _held_stream(bytes(raw), "zlib", seekable=True) as stream:
            interrupted = False
            with _interrupt_in(zlib_codec, line) as ran:
                try:
                    call(stream)
                except _Interrupt:
                    interrupted = True
                except StreamChecksumError:
                    pass
            if ran[0] < line:
                break
            if not interrupted:
                continue
            for back in (False, True):
                try:
                    if back:
                        stream.seek(0)
                    rest = stream.read()
                except (StreamChecksumError, ArchiveyUsageError):
                    continue
                passed.append(
                    f"line {line}: {len(rest)} bytes and no error"
                    + (" after a seek to 0" if back else "")
                )
    assert line > 5, "the call never ran the module"
    assert not passed, passed


@requires("rapidgzip")
def test_the_zlib_end_check_refuses_when_the_decoder_cannot_say_where_it_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an interrupt the end check takes its position from the decoder. When the
    decoder cannot give one, a read would return bytes from a position nobody knows:
    the reads refuse until a seek places the decoder again."""
    with _held_stream(zlib.compress(_LAYER_DATA), seekable=True) as stream:
        assert stream.read(9_000) == _LAYER_DATA[:9_000]
        layer: Any = stream
        while not hasattr(layer, "_held_from"):
            layer = layer._inner

        def no_tell() -> int:
            raise OSError("no position")

        with monkeypatch.context() as patched:
            patched.setattr(layer._inner, "tell", no_tell)
            layer._after_interrupt(_Interrupt())
        # Bounded or to the end, and as often as asked: a read to the end seeks back
        # to where it started when it fails, and that seek is not the caller's.
        for size in (100, -1, -1, 100):
            with pytest.raises(ArchiveyUsageError, match="interrupt stopped a read"):
                layer.read(size)
        assert stream.seek(0) == 0
        assert stream.read() == _LAYER_DATA


@requires("rapidgzip")
def test_a_callers_stop_under_the_zlib_end_check_is_not_answered_as_an_interrupt() -> (
    None
):
    """A stop that the caller's own ``on_source_read`` raises while a seek reads
    through the stream is no interrupt: the end check keeps no refusal of its own for
    it, and the next read says what the caller's callback raised."""
    data = random.Random(87).randbytes(3_000_000)
    calls = 0

    def stops_on_the_second_read(*_: object) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("the caller's stop")

    with open_stream(
        io.BytesIO(zlib.compress(data, 1)),
        format="zlib",
        seekable=True,
        config=ArchiveyConfig(use_rapidgzip="on"),
        on_source_read=stops_on_the_second_read,
    ) as stream:
        with pytest.raises(ValueError, match="the caller's stop"):
            stream.seek(2_500_000)
        with pytest.raises(Exception, match="the caller's stop") as raised:
            stream.read(100)
        assert not isinstance(raised.value, ArchiveyUsageError)


@requires("rapidgzip")
def test_a_callers_stop_while_the_zlib_end_check_sums_a_gap_is_raised_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an interrupt the end check reads the bytes it did not sum again. A stop of
    the caller's own that ends that, with no way back to the position, is what every
    later read raises until a seek, not a refusal that names an interrupt."""
    with _held_stream(zlib.compress(_LAYER_DATA), seekable=True) as stream:
        assert stream.read(9_000) == _LAYER_DATA[:9_000]
        layer: Any = stream
        while not hasattr(layer, "_held_from"):
            layer = layer._inner
        # Bytes taken from the decoder and not counted, as an interrupt leaves them.
        assert len(layer._inner.read(5_000)) == 5_000
        layer._after_interrupt(_Interrupt())
        assert layer.tell() == 14_000
        seek = layer._inner.seek

        def stops(*_: object) -> bytes:
            raise caller_stop.CallerStop(ValueError("the caller's stop"))

        def no_way_back(offset: int, whence: int = io.SEEK_SET) -> int:
            if offset == 14_000:
                raise OSError("no seek")
            return seek(offset, whence)

        with monkeypatch.context() as patched:
            patched.setattr(layer._inner, "read", stops)
            patched.setattr(layer._inner, "seek", no_way_back)
            with pytest.raises(caller_stop.CallerStop):
                layer.read(100)
        for size in (100, -1):
            with pytest.raises(caller_stop.CallerStop, match="the caller's stop"):
                layer.read(size)
        assert stream.seek(0) == 0
        assert stream.read() == _LAYER_DATA


@requires("rapidgzip")
@pytest.mark.parametrize(
    "tell_error",
    [OSError("no position"), ArchiveyUsageError("refused")],
    ids=["an error", "a refusal of the decoder's own"],
)
def test_the_zlib_end_check_keeps_no_refusal_for_an_interrupt_the_caller_raised(
    tell_error: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``KeyboardInterrupt`` that the caller's own callback raised is kept by the
    layer it passed through, which raises it again on every later read. When the
    decoder cannot say where it stands after it, the end check adds no refusal of
    its own, which would hide that stop."""
    with _held_stream(zlib.compress(_LAYER_DATA), seekable=True) as stream:
        assert stream.read(9_000) == _LAYER_DATA[:9_000]
        layer: Any = stream
        while not hasattr(layer, "_held_from"):
            layer = layer._inner

        def no_tell() -> int:
            raise tell_error

        stop = KeyboardInterrupt()
        mark_source_callback(stop)
        with monkeypatch.context() as patched:
            patched.setattr(layer._inner, "tell", no_tell)
            layer._after_interrupt(stop)
            assert layer._position_lost is None
            # The same with an interrupt that is nobody's: the reads refuse.
            layer._after_interrupt(_Interrupt())
            assert layer._position_lost is not None


@requires("rapidgzip")
@pytest.mark.parametrize("module", [bomb_tracker, binaryio], ids=["guard", "helper"])
def test_an_interrupted_read_to_the_end_leaves_no_hold_on_the_decoder(
    module: ModuleType,
) -> None:
    """A read to the end tells the zlib end check to hold its bytes back
    (``hold_output``). An interrupt can land after that and before the read that
    releases the hold took over: the hold must not outlast the call, since the bytes
    of every later read are the caller's."""
    raw = zlib.compress(_LAYER_DATA)
    held: list[int] = []
    for line in range(1, 100_000):
        with _held_stream(raw) as stream:
            interrupted = False
            with _interrupt_in(module, line) as ran:
                try:
                    stream.read()
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            layer: Any = stream
            while not hasattr(layer, "_held_from"):
                layer = layer._inner
            if interrupted and layer._held_from is not None:
                held.append(line)
    assert line > 5, "the call never ran the module"
    assert not held, held


@_in_its_own_thread
@pytest.mark.parametrize("compress", [bz2.compress, lzma.compress], ids=["bz2", "xz"])
def test_an_interrupt_between_the_two_lists_of_checked_spans_keeps_them_in_step(
    compress: Callable[[bytes], bytes],
) -> None:
    """The checked spans are two lists, starts and ends. An interrupt between the two
    assignments left one longer than the other, and the next read raised
    ``IndexError``: not an archivey error. The lists stay in step now."""
    raw = compress(_LAYER_DATA)
    for line in range(1, 100_000):
        with open_stream(io.BytesIO(raw), config=_NO_ACCELERATOR) as stream:
            interrupted = False
            with _interrupt_in(checked_spans, line) as ran:
                try:
                    stream.read()
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                at = stream.tell()
                rest = stream.read()
            except ArchiveyUsageError:
                continue
            assert rest == _LAYER_DATA[at:], f"line {line}"
    assert line > 5, "the read never ran the module"


@_in_its_own_thread
@pytest.mark.parametrize("module", [archive_stream, diagnostics_collector])
def test_an_interrupt_as_a_call_enters_its_scope_leaves_close_working(
    module: ModuleType,
) -> None:
    """A call on a member stream puts its scope on the thread's stack and takes it
    off as it returns. The scope went on before the ``try`` that takes it off: an
    interrupt between the two left it there for good, and every later ``close()`` of
    the stream was refused as one made from a callback inside a call. An interrupt
    on the lines that take the scope off is answered by one more try."""
    raw = _layer_tar("w")
    refused: list[str] = []
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            stream = reader.open("b.bin")
            interrupted, where = False, ""
            with _interrupt_in(module, line) as ran:
                try:
                    stream.read(10)
                except _Interrupt as e:
                    interrupted = True
                    tb = e.__traceback__
                    while tb is not None:
                        if tb.tb_frame.f_code.co_filename == module.__file__:
                            # With the line after: the ``try:`` above the call that
                            # takes the scope off is that same last step.
                            where = "".join(
                                linecache.getline(module.__file__, tb.tb_lineno + i)
                                for i in (0, 1)
                            )
                        tb = tb.tb_next
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                stream.close()
            except ArchiveyUsageError as e:
                refused.append(f"{where.splitlines()[0].strip()!r}: {e}")
    assert line > 5, "the read never ran the module"
    assert not refused, refused


@_in_its_own_thread
def test_an_interrupt_while_the_ratio_check_takes_the_decoder_leaves_close_working() -> (
    None
):
    """The first read of a member counts it toward the decode ratio, then opens its
    decoder and hands it to the ratio check. After an interrupt at any line of that,
    the stream closes without an error, and a later read gives the bytes at ``tell()``
    or refuses. An interrupt at the hand-over itself refuses."""
    data = _LAYER_MEMBERS["b.bin"]
    refused = 0
    for line in range(1, 200):
        with _member_of_pass(_layer_tar("w:gz"), pipe=True) as stream:
            interrupted = False
            with _interrupt_in(bomb_tracker, line) as ran:
                try:
                    stream.read(9_000)
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if interrupted:
                try:
                    at = stream.tell()
                    assert stream.read() == data[at:], line
                except ArchiveyUsageError:
                    refused += 1
            stream.close()
    assert line > 5, "the read never ran the module"
    assert refused, "no line of the hand-over was reached"


def _layer_cpio() -> bytes:
    """``_LAYER_MEMBERS`` as a ``newc`` CPIO archive."""

    def entry(name: str, data: bytes, inode: int) -> bytes:
        path = name.encode() + b"\0"
        fields = (inode, 0o100644, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(path), 0)
        head = b"070701" + b"".join(b"%08X" % field for field in fields) + path
        head += b"\0" * (-len(head) % 4)
        return head + data + b"\0" * (-len(data) % 4)

    members = [
        entry(name, data, at + 1)
        for at, (name, data) in enumerate(_LAYER_MEMBERS.items())
    ]
    return b"".join(members) + entry("TRAILER!!!", b"", 0)


def _layer_ar() -> bytes:
    """``_LAYER_MEMBERS`` as an ``ar`` archive."""
    out = b"!<arch>\n"
    for name, data in _LAYER_MEMBERS.items():
        head = b"%-16s%-12d%-6d%-6d%-8s%-10d`\n"
        out += head % ((name + "/").encode(), 0, 0, 0, b"100644", len(data))
        out += data + b"\n" * (len(data) % 2)
    return out


_PACKAGE_FORMATS = requires("archivey_package_formats")
_PASS_ARCHIVES: dict[str, Any] = {
    "zip": _layer_zip,
    "zip-deflated": lambda: _layer_zip(zipfile.ZIP_DEFLATED),
    "tar": lambda: _layer_tar("w"),
    "tar.gz": lambda: _layer_tar("w:gz"),
    "tar.xz": lambda: _layer_tar("w:xz"),
    "tar.bz2": lambda: _layer_tar("w:bz2"),
    "cpio": _layer_cpio,
    "ar": _layer_ar,
    "cpio.gz": lambda: gzip.compress(_layer_cpio()),
    "7z": lambda: write_7z(_LAYER_MEMBERS, solid=True),
}
# A ZIP is not read from a pipe: its pass reads the directory at the end of a file. Nor
# is a 7z. Both can be decoded ahead on threads.
_PASS_CASES = [
    pytest.param(
        kind,
        pipe,
        threads,
        marks=_PACKAGE_FORMATS if kind.startswith(("cpio", "ar")) else (),
        id=f"{kind}-{'pipe' if pipe else 'file'}" + ("-threads" if threads > 1 else ""),
    )
    for kind in _PASS_ARCHIVES
    for pipe in (True, False)
    for threads in ((1, 2) if kind in ("zip-deflated", "7z") else (1,))
    if not (pipe and kind.startswith(("zip", "7z")))
]


@pytest.fixture
def small_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """Threads take the small members of these archives too."""
    monkeypatch.setattr(zip_reader, "MIN_UNIT_SIZE", 1_000)
    monkeypatch.setattr(sevenzip_reader, "MIN_UNIT_SIZE", 1_000)
    monkeypatch.setattr(zip_reader, "_reads_in_one_step", lambda loc: False)
    monkeypatch.setattr(BaseArchiveReader, "_SMALL_MEMBER_SIZE", 0)


def _pass_config(threads: int) -> ArchiveyConfig:
    return ArchiveyConfig(use_rapidgzip="off", decode_threads=threads)


_ARCHIVEY_ROOT = os.path.dirname(os.path.abspath(archivey.__file__))


@contextmanager
def _interrupt_anywhere(
    line: int, skip: ModuleType | None = None
) -> Iterator[tuple[list[int], list[str]]]:
    """:func:`_interrupt_in` for every module of archivey at once: raise before the
    ``line``-th line of archivey's own code that runs inside this block. Gives how
    many lines ran, and where the interrupt landed."""
    ran, where = [0], [""]
    skipped = None if skip is None else skip.__file__

    def each_line(frame: FrameType, event: str, arg: object) -> Any:
        path = frame.f_code.co_filename
        if not path.startswith(_ARCHIVEY_ROOT) or path == skipped:
            return None
        if event == "line":
            if _never_counted(path, frame.f_lineno):
                return each_line
            if _no_interrupt_here(frame):
                return each_line
            ran[0] += 1
            if ran[0] == line:
                where[0] = f"{os.path.relpath(path, _ARCHIVEY_ROOT)}:{frame.f_lineno}"
                raise _Interrupt
        return each_line

    with _tracing(each_line, ran, line):
        yield ran, where


#: Every line under CPython. Without its JIT (:func:`_tracing`), PyPy takes long over
#: the walk over every line of archivey, so it takes every fourth line: its leg is
#: there for what the interpreter does differently, and the tables above still take
#: every line of each layer on it.
_ANYWHERE_STEP = 4 if _PYPY else 1


@_in_its_own_thread
@pytest.mark.usefixtures("small_units")
@pytest.mark.parametrize(("kind", "pipe", "threads"), _PASS_CASES)
def test_an_interrupt_on_any_line_under_a_pass_member_never_gives_a_wrong_answer(
    kind: str, pipe: bool, threads: int
) -> None:
    """member-streams.md, section 3, for a ``stream_members()`` pass, whichever layer
    the interrupt lands in: the walk, its read-ahead, a decoder under it, a count or a
    limit. The table above takes one module at a time, and a layer nobody listed is how
    each of these faults was left. Here every line of archivey that runs under two reads
    of a member (every third where a round is slow) is interrupted in turn. The next
    read then returns the bytes at ``tell()``, or raises ``ArchiveyUsageError``: no
    other bytes, no verdict on sound data, and no other error type. ``tell()`` is how
    many bytes the reads gave the caller. A read that went on is followed by the rest
    of the walk, which yields the last member or refuses the same way."""
    raw = _PASS_ARCHIVES[kind]()
    # A round that starts threads, or opens a 7z, takes several times as long.
    step = _ANYWHERE_STEP * (3 if threads > 1 or kind == "7z" else 1)
    wrong: list[str] = []
    read_on = refused = ahead = 0
    for line in range(1, 100_000, step):
        with _open_pass(raw, pipe=pipe, config=_pass_config(threads)) as reader:
            walk = reader.stream_members()
            stream = next(s for member, s in walk if member.name == "b.bin")
            assert stream is not None
            interrupted = False
            got = 0
            with _interrupt_anywhere(line) as (ran, where):
                try:
                    got += len(stream.read(9_000))
                    got += len(stream.read(20))
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if not interrupted:
                continue
            ahead += "decode_ahead.py" in where[0]
            try:
                at = stream.tell()
                if at != got:
                    wrong.append(f"{where[0]}: tell()={at}, but {got} came out")
                rest = stream.read()
            except ArchiveyUsageError:
                refused += 1
                continue
            except Exception as e:  # noqa: BLE001 - every other type is the fault
                wrong.append(f"{where[0]}: {type(e).__name__}: {e}")
                continue
            if rest != _LAYER_DATA[at:]:
                wrong.append(f"{where[0]}: tell()={at}, then {len(rest)} wrong bytes")
                continue
            read_on += 1
            try:
                left = [member.name for member, _ in walk]
            except ArchiveyUsageError:
                continue
            except Exception as e:  # noqa: BLE001 - every other type is the fault
                wrong.append(f"{where[0]}: the walk after: {type(e).__name__}: {e}")
                continue
            if left != ["c.bin"]:
                wrong.append(f"{where[0]}: the walk after yields {left}")
    assert not wrong, wrong
    assert bool(ahead) == (threads > 1), "the threads were not used as asked"
    # Lines above the walk's own read lose nothing, and must not start to refuse.
    assert read_on * step > 100, (read_on, refused)
    assert refused * step > 20, (read_on, refused)


def _fill(stream: io.RawIOBase, n: int) -> bytes:
    buffer = bytearray(n)
    return bytes(buffer[: stream.readinto(buffer)])


def _verify(stream: Any) -> bytes:
    stream.verify()
    return b""


_TAKES: dict[str, Callable[[Any], bytes]] = {
    "read": lambda stream: stream.read(3_000),
    "readline": lambda stream: stream.readline(),
    "readlines": lambda stream: b"".join(stream.readlines(200)),
    "readinto": lambda stream: _fill(stream, 3_000),
    "verify": _verify,
}


#: A forward-only stream does not seek for the caller, and gives no more bytes once
#: ``verify()`` has started.
_SEEKABLE_CASES = [
    (kind, take, then)
    for kind in ("zip", "tar.gz", "open_stream")
    for take in _TAKES
    for then in ("read", "relative seek", "seek back")
] + [("tar.gz forward", take, "read") for take in _TAKES if take != "verify"]


@_in_its_own_thread
@pytest.mark.parametrize(("kind", "take", "then"), _SEEKABLE_CASES)
def test_an_interrupted_read_of_a_seekable_stream_costs_no_bytes(
    kind: str, take: str, then: str
) -> None:
    """Whatever line of archivey the interrupt lands on, ``tell()`` is how many bytes
    came out, a relative seek counts from there, and every byte after can be read. The
    few refusals are an interrupt in a call claim or in a digest's update.

    A TAR member lies over more layers that count, and the read in front of the
    interrupt is long enough for them to have dropped what they held at the start."""
    member = kind != "open_stream"
    lines = (random.Random(n).randbytes(40).hex() for n in range(300))
    data = "\n".join(lines).encode()
    packed = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("m", data)
        raw = packed.getvalue()
    elif member:
        with tarfile.open(fileobj=packed, mode="w:gz") as t:
            info = tarfile.TarInfo("m")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        raw = packed.getvalue()
    else:
        raw = gzip.compress(data)
    wrong: list[str] = []
    rounds = refused = 0
    for line in range(1, 100_000, 2 * _ANYWHERE_STEP):
        with contextlib.ExitStack() as opened:
            if member:
                reader = opened.enter_context(
                    open_archive(
                        io.BytesIO(raw),
                        seekable_members=kind != "tar.gz forward",
                        config=_NO_ACCELERATOR,
                    )
                )
                stream = opened.enter_context(reader.open("m"))
            else:
                stream = opened.enter_context(
                    open_stream(io.BytesIO(raw), seekable=True, config=_NO_ACCELERATOR)
                )
            out = stream.read(100)
            if member and kind != "zip":
                out += stream.read(20_000)
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                out += _TAKES[take](stream)
                out += _TAKES[take](stream)
            if ran[0] < line:
                break
            rounds += 1
            at = len(out)
            try:
                if stream.tell() != at:
                    wrong.append(
                        f"{where[0]}: tell()={stream.tell()}, but {at} came out"
                    )
                if then == "relative seek":
                    assert stream.seek(5, io.SEEK_CUR) == at + 5, where[0]
                    at += 5
                elif then == "seek back":
                    assert stream.seek(50) == 50
                    at = 50
                if stream.read() != data[at:]:
                    wrong.append(f"{where[0]}: other bytes than those at {at}")
            except ArchiveyUsageError:
                refused += 1
    assert not wrong, wrong
    assert rounds > 30
    assert refused < rounds / 10, (refused, rounds)


def _broken_end(packed: bytes, at: int) -> bytes:
    broken = bytearray(packed)
    broken[at] ^= 1
    return bytes(broken)


@pytest.mark.parametrize("inside", [False, True], ids=["on entry", "bytes taken"])
@pytest.mark.parametrize("as_archive", [False, True], ids=["stream", "archive"])
@pytest.mark.parametrize(
    ("pack", "checksum_at"),
    [(gzip.compress, -8), (bz2.compress, -3), (lzma.compress, -60)],
    ids=["gz", "bz2", "xz"],
)
def test_an_interrupted_read_leaves_the_end_checks_in_force(
    pack: Callable[[bytes], bytes], checksum_at: int, as_archive: bool, inside: bool
) -> None:
    """The seek back after an interrupt skips nothing, so a read to the end proves as
    much as with no interrupt, and still finds a damaged checksum."""
    data = b"".join(
        random.Random(n).randbytes(40).hex().encode() for n in range(20_000)
    )
    good = pack(data)

    def read(raw: bytes) -> tuple[bytes, Any]:
        with contextlib.ExitStack() as opened:
            source = io.BytesIO(raw)
            if as_archive:
                reader = opened.enter_context(
                    open_archive(source, seekable_members=True, config=_NO_ACCELERATOR)
                )
                stream = opened.enter_context(reader.open(reader.members()[0]))
            else:
                stream = opened.enter_context(
                    open_stream(source, seekable=True, config=_NO_ACCELERATOR)
                )
            out = stream.read(1_200_000)
            inner = cast("Any", stream)._inner
            take = inner.read

            def interrupted(n: int = -1) -> bytes:
                if inside:
                    take(200_000)
                raise _Interrupt

            inner.read = interrupted
            with pytest.raises(_Interrupt):
                stream.read(1_000)
            del inner.read
            return out + stream.read(), stream.verified

    assert read(good) == (data, Verification.CHECKSUM)
    with pytest.raises(CorruptionError):
        read(_broken_end(good, checksum_at))


class _Unseekable(io.RawIOBase):
    """Makes ``zipfile`` write each member's sizes after its data."""

    def __init__(self) -> None:
        super().__init__()
        self.data = io.BytesIO()

    def writable(self) -> bool:
        return True

    def write(self, b: Any, /) -> int:
        return self.data.write(b)


@_in_its_own_thread
@pytest.mark.parametrize("read_on", [True, False], ids=["read on", "next member"])
@pytest.mark.parametrize("sizes_after", [False, True])
@pytest.mark.parametrize(
    "method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2]
)
def test_an_interrupted_read_of_a_zip_from_a_pipe_is_no_damage(
    method: int, sizes_after: bool, read_on: bool
) -> None:
    """After an interrupt on any line of a read, the member's rest and the next member
    are right or refused with ``ArchiveyUsageError``, never reported as damaged."""
    data = "\n".join(random.Random(n).randbytes(40).hex() for n in range(300)).encode()
    packed = _Unseekable() if sizes_after else io.BytesIO()
    with zipfile.ZipFile(packed, "w", method) as z:
        z.writestr("m", data)
        z.writestr("next", b"next")
    raw = (packed.data if isinstance(packed, _Unseekable) else packed).getvalue()
    wrong: list[str] = []
    rounds = right = 0
    for line in range(1, 100_000, _ANYWHERE_STEP):
        with _open_pass(raw, pipe=True) as reader:
            walk = reader.stream_members()
            _, stream = next(walk)
            assert stream is not None
            out = stream.read(100)
            out += stream.read(20_000)
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                out += stream.read(3_000)
            if ran[0] < line:
                break
            rounds += 1
            try:
                if read_on:
                    # First a few, which a decoder can give with no more of the source.
                    few = stream.read(50)
                    if few != data[len(out) : len(out) + 50]:
                        wrong.append(f"{where[0]}: other bytes at {len(out)}")
                    elif stream.read() != data[len(out) + 50 :]:
                        wrong.append(f"{where[0]}: other bytes past {len(out) + 50}")
                member, stream = next(walk)
                assert stream is not None
                if (member.name, stream.read()) != ("next", b"next"):
                    wrong.append(f"{where[0]}: another next member")
                right += 1
            except ArchiveyUsageError:
                pass
            except Exception as e:  # noqa: BLE001 - every other type is the fault
                wrong.append(f"{where[0]}: {type(e).__name__}: {e}")
    assert not wrong, wrong
    assert right
    # Only 2 of 296 lines are refused in one case, so steps of several lines can miss
    # them.
    assert rounds > right or _ANYWHERE_STEP > 1


@_in_its_own_thread
@pytest.mark.parametrize("tell_first", [False, True])
@pytest.mark.parametrize("take", ["read", "readinto", "readline", "readlines"])
@pytest.mark.parametrize("kind", ["zip", "tar"])
def test_an_interrupted_whole_read_of_a_small_member_is_done_again(
    kind: str, take: str, tell_first: bool
) -> None:
    """A pass reads a small member in one step. An interrupt that kept those bytes from
    the caller leaves them to the next read, or that read refuses: never an end of the
    data, and never other bytes."""
    data = b"one\ntwo\nthree\n"
    packed = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("m", data)
    else:
        with tarfile.open(fileobj=packed, mode="w") as t:
            info = tarfile.TarInfo("m")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    wrong: list[str] = []
    rounds = right = 0
    for line in range(1, 100_000, _ANYWHERE_STEP):
        # Not ``streaming=True``, which never reads in one step.
        with open_archive(
            io.BytesIO(packed.getvalue()), config=_NO_ACCELERATOR
        ) as reader:
            _, stream = next(walk := reader.stream_members())
            assert stream is not None
            out = b""
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                out = stream.read() if take == "read" else _TAKES[take](stream)
            if ran[0] < line:
                break
            rounds += 1
            try:
                if tell_first and stream.tell() != len(out):
                    wrong.append(f"{where[0]}: tell()={stream.tell()}")
                rest = stream.read()
                if stream.tell() != len(data):
                    wrong.append(f"{where[0]}: tell()={stream.tell()} at the end")
            except ArchiveyUsageError:
                continue
            finally:
                walk.close()
            if out + rest != data:
                wrong.append(f"{where[0]}: {out!r}, then {rest!r}")
            right += 1
    assert not wrong, wrong
    assert right > rounds / 2, (right, rounds)


@_in_its_own_thread
@pytest.mark.parametrize("take", ["read", "readline", "readinto", "seek"])
def test_an_interrupted_call_on_a_kept_file_leaves_one_position(take: str) -> None:
    """A small file that ``open()`` serves from memory: whatever line the interrupt
    lands on, the next read gives the bytes at ``tell()``. No byte came out of the
    call, and a seek was done or not."""
    data = b"one\ntwo\nthree\nfour\n"
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("m", data)
    calls: dict[str, Callable[[Any], object]] = {
        "read": lambda stream: stream.read(5),
        "readline": lambda stream: stream.readline(),
        "readinto": lambda stream: _fill(stream, 5),
        "seek": lambda stream: stream.seek(10),
    }
    rounds = refused = 0
    for line in range(1, 100_000):
        with open_archive(
            io.BytesIO(packed.getvalue()), seekable_members=True, config=_NO_ACCELERATOR
        ) as reader:
            reader.members()
            stream = reader.open("m")
            assert type(stream) is SmallMemberStream
            assert stream.read(2) == data[:2]
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                calls[take](stream)
            if ran[0] < line:
                break
            rounds += 1
            try:
                at = stream.tell()
                rest = stream.read()
            except ArchiveyUsageError:
                # The interrupt landed as the call claimed the stream.
                refused += 1
                continue
            assert at == 2 or (take == "seek" and at == 10), where[0]
            assert rest == data[at:], where[0]
    assert rounds > 10
    assert refused <= 2, (refused, rounds)


@_in_its_own_thread
def test_an_interrupted_whole_read_that_turned_ordinary_gives_no_other_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another thread's call can turn the stream ordinary while the one step reads the
    member. After an interrupt the ordinary stream reads the kept bytes again, or opens
    the member, or refuses."""
    small = BaseArchiveReader._whole_small_member

    def turned_meanwhile(self: Any, *args: Any, **kwargs: Any) -> bytes | None:
        data = small(self, *args, **kwargs)
        SmallMemberStream._become_ordinary(kwargs["stream"])
        return data

    monkeypatch.setattr(BaseArchiveReader, "_whole_small_member", turned_meanwhile)
    data = b"one\ntwo\nthree\n"
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("m", data)
    # No ratio check, which would stop a read of other bytes in its own way.
    config = ArchiveyConfig(
        use_rapidgzip="off", decoder_limits=DecoderLimits(max_ratio=None)
    )
    refused = 0
    # Every line on PyPy too: the walk is short, and few of its lines refuse.
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(packed.getvalue()), config=config) as reader:
            _, stream = next(walk := reader.stream_members())
            assert stream is not None
            out = b""
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                out = stream.read()
            if ran[0] < line:
                break
            try:
                assert out + stream.read() == data, where[0]
            except ArchiveyUsageError:
                refused += 1
            finally:
                walk.close()
    assert refused


@_in_its_own_thread
@pytest.mark.parametrize("take", ["read", "readline"])
def test_an_interrupt_with_a_failed_check_waiting_leaves_the_position(
    monkeypatch: pytest.MonkeyPatch, take: str
) -> None:
    """``recover_partial_data="all"`` returns the bytes before a failed check and leaves
    its error to the next read. An interrupt that kept those bytes from the caller
    leaves ``tell()``, and a relative seek, where the call began."""
    # The search for the failing byte makes over 100 one-byte calls, about half the
    # lines of a round, and nothing here depends on them.
    monkeypatch.setattr(decompressor_stream, "_REDECODE_RESTART_CALLS", 1)
    data = random.Random(3).randbytes(1_000).replace(b"\n", b"-")
    raw = _broken_end(gzip.compress(data), -8)
    config = ArchiveyConfig(use_rapidgzip="off", recover_partial_data="all")

    def interrupted_at(line: int) -> tuple[int, str, bool]:
        with (
            open_archive(io.BytesIO(raw), seekable_members=True, config=config) as r,
            r.open(r.members()[0]) as stream,
        ):
            assert stream.read(100) == data[:100]
            with _interrupt_anywhere(line) as (ran, where):
                try:
                    _ = stream.read() if take == "read" else stream.readline()
                except _Interrupt:
                    pass
                else:
                    return ran[0], "", False
            try:
                assert stream.tell() == 100, where[0]
            except ArchiveyUsageError:
                return ran[0], where[0], False  # the interrupt kept the call claim
            waiting = cast("Any", stream)._tell_after_verdict is not None
            assert stream.seek(5, io.SEEK_CUR) == 105, where[0]
            assert stream.read(50) == data[105:155], where[0]
            return ran[0], where[0], waiting

    # The check fails near the end of the call, so the lines before that are left out.
    with collector_paused():
        lines, _, _ = interrupted_at(sys.maxsize)
    window = range(lines - 200, lines + 1, _ANYWHERE_STEP)
    waiting = [interrupted_at(line)[2] for line in window]
    assert any(waiting)


def test_an_interrupt_at_the_end_of_a_source_seek_leaves_the_position() -> None:
    """A seek that raised did not happen: an ``io.BufferedReader`` over the source keeps
    its own position then, and would read on from the wrong place if the source moved."""
    data = random.Random(7).randbytes(60_000)
    packed = lzma.compress(data)
    seen = 0
    for line in range(1, 100_000, _ANYWHERE_STEP):
        with open_stream(
            io.BytesIO(packed), seekable=True, config=_NO_ACCELERATOR
        ) as stream:
            out = stream.read(100)
            with (
                _interrupt_anywhere(line) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                out += stream.read()
            if ran[0] < line:
                break
            # Windows separates with a backslash.
            if not where or "internal/source.py" not in where[0].replace("\\", "/"):
                continue
            seen += 1
            assert out + stream.read() == data, where[0]
    assert seen > 10


def test_an_interrupt_after_decode_to_goes_on_from_the_byte_it_reached() -> None:
    """``decode_to(10)`` reads one byte more to see that there is one, so the stream
    stands at 11, and the read that an interrupt stopped is done again from there."""
    data = bytes(range(200))
    with open_stream(
        io.BytesIO(gzip.compress(data)), seekable=True, config=_NO_ACCELERATOR
    ) as stream:
        assert stream.read(3) == data[:3]
        assert binaryio.decode_to(stream, 10) == 11
        inner = cast("Any", stream)._inner
        take = inner.read

        def interrupted(n: int = -1) -> bytes:
            take(n)
            raise _Interrupt

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(inner, "read", interrupted)
            with pytest.raises(_Interrupt):
                stream.read(5)
        assert stream.tell() == 11
        assert stream.read(5) == data[11:16]


@_in_its_own_thread
@requires_binary("unrar")
def test_an_interrupt_under_a_solid_rar_pass_never_gives_a_wrong_answer() -> None:
    """The test above for a solid RAR, whose members are parts of the output of one
    ``unrar``. Not on the lines of ``archive_stream``: an interrupt as a call claims the
    member there keeps the reader from closing ``unrar`` (concurrency.md, "Three things
    an interrupt can still leave"), and the leak check reports it. Each round starts an
    ``unrar``, so this takes every second line. The first read, which starts it, is left
    alone."""
    path = Path(__file__).parent / "fixtures" / "rar" / "solid_groups__.rar"
    with open_archive(path) as reader:
        content = {member.name: reader.read(member) for member in reader}
    wrong: list[str] = []
    refused = 0
    for line in range(1, 100_000, 2):
        with open_archive(path) as reader:
            walk = reader.stream_members()
            name, stream = next((m.name, s) for m, s in walk if m.name == "b.txt")
            assert stream is not None
            assert stream.read(1) == content[name][:1]
            with (
                _interrupt_anywhere(line, skip=archive_stream) as (ran, where),
                contextlib.suppress(_Interrupt),
            ):
                stream.read(100)
                stream.read(20)
            if ran[0] < line:
                break
            try:
                at = stream.tell()
                if stream.read() != content[name][at:]:
                    wrong.append(f"{where[0]}: other bytes than those at {at}")
                for member, later in walk:
                    if later is not None and later.read() != content[member.name]:
                        wrong.append(f"{where[0]}: wrong bytes of {member.name}")
            except ArchiveyUsageError:
                refused += 1
            except Exception as e:  # noqa: BLE001 - every other type is the fault
                wrong.append(f"{where[0]}: {type(e).__name__}: {e}")
    assert not wrong, wrong
    assert line > 30
    assert refused


@pytest.mark.usefixtures("small_units")
@pytest.mark.parametrize(("kind", "pipe", "threads"), _PASS_CASES)
def test_a_callers_interrupt_from_its_callback_holds_under_a_pass_member(
    kind: str, pipe: bool, threads: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``KeyboardInterrupt`` that the caller's own ``on_source_read`` raises is the
    caller's stop, not an interrupt that landed between two lines: the layer it
    passed through keeps it, and every later read raises it again. The refusal after
    an interrupt (the test above) must not answer in its place."""
    # Large enough that source reads, and so reports, happen inside the member's reads.
    big = random.Random(87).randbytes(2 << 20)
    members = {"a.bin": b"a" * 4000, "b.bin": big, "c.bin": b"c" * 3000}
    monkeypatch.setitem(globals(), "_LAYER_MEMBERS", members)
    raw = _PASS_ARCHIVES[kind]()
    stopped = 0
    for n in range(1, 10_000):
        calls = 0
        stop = KeyboardInterrupt("stop from callback")

        def callback(
            progress: object, stop: KeyboardInterrupt = stop, n: int = n
        ) -> None:
            nonlocal calls
            calls += 1
            if calls == n:
                raise stop

        how: Any = {
            "config": _pass_config(threads),
            "on_source_read": callback,
            "source_read_step": 0,
        }
        try:
            reader = (
                open_pipe(cast("BinaryIO", _LayerPipe(raw)), **how)
                if pipe
                else open_archive(io.BytesIO(raw), streaming=True, **how)
            )
        except KeyboardInterrupt:
            continue
        with reader:
            walk = reader.stream_members()
            try:
                stream = next(s for member, s in walk if member.name == "b.bin")
            except KeyboardInterrupt:
                continue
            assert stream is not None
            raised = False
            for size in (9_000, 1 << 20, 1, 1 << 20, -1):
                if raised:
                    with pytest.raises(KeyboardInterrupt) as again:
                        stream.read(size)
                    assert again.value is stop, f"report {n}"
                    continue
                try:
                    stream.read(size)
                except KeyboardInterrupt as error:
                    assert error is stop
                    raised = True
                    stopped += 1
            if calls < n:
                break
    assert stopped


@_in_its_own_thread
def test_an_interrupt_while_a_member_opens_is_not_blamed_on_another_caller() -> None:
    """The first read of a member opens its decoder. An interrupt on any line of
    that open leaves a stream that reads on, or says the open was interrupted: a
    reader's member stream has one caller at a time, so "another caller is opening
    it" is never the reason."""
    refused = 0
    for line in range(1, 100_000):
        raw = _layer_tar("w:gz")
        with _member_of_pass(raw, pipe=True) as stream:
            interrupted = False
            with _interrupt_in(archive_stream, line) as ran:
                try:
                    stream.read(9_000)
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                stream.read(10)
            except ArchiveyUsageError as e:
                assert "another caller" not in str(e), f"line {line}: {e}"
                refused += "interrupted" in str(e)
    assert refused, "no line of the open made the stream refuse"


@_in_its_own_thread
@pytest.mark.parametrize("sized", [True, False], ids=["sized", "unsized"])
def test_an_interrupt_in_a_verifier_over_a_stream_that_cannot_tell(sized: bool) -> None:
    """The verifier follows its inner stream after an interrupt by asking where it
    stands. Over an inner that cannot say (a pipe), bytes the interrupt took are gone
    and nobody knows how many: the next read returns the whole data, when none were
    lost, or raises ``ArchiveyUsageError``. It never gives a length or digest verdict
    on sound data, and never returns the data short."""
    data = random.Random(86).randbytes(20_000)
    digest = {"sha256": hashlib.sha256(data).digest()}
    wrong: list[str] = []
    refused = 0
    for line in range(1, 100_000):
        stream = verify.VerifyingStream(
            cast("BinaryIO", _LayerPipe(data)),
            digest,
            expected_size=len(data) if sized else None,
        )
        interrupted = False
        with _interrupt_in(verify, line) as ran:
            try:
                stream.read(5_000)
            except _Interrupt:
                interrupted = True
        if ran[0] < line:
            break
        if not interrupted:
            continue
        try:
            rest = stream.read()
        except ArchiveyUsageError:
            refused += 1
            continue
        except ArchiveyError as e:
            wrong.append(f"line {line}: {type(e).__name__}: {e}")
            continue
        if rest != data:
            wrong.append(f"line {line}: {len(rest)} of {len(data)} bytes, no error")
    assert not wrong, wrong
    assert refused, "no line of the read made the stream refuse"


_WHOLE_READ_STEP = 4096
# Three steps of a whole read and a short last one.
_WHOLE_READ_DATA = random.Random(88).randbytes(3 * _WHOLE_READ_STEP + 100)


def _verifier_over(source: type, *, sized: bool) -> BinaryIO:
    data = _WHOLE_READ_DATA
    return verify.VerifyingStream(
        cast("BinaryIO", source(data)),
        {"sha256": hashlib.sha256(data).digest()},
        expected_size=len(data) if sized else None,
    )


@contextmanager
def _zip_member_opened(method: int) -> Iterator[BinaryIO]:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        archive.writestr("m", _WHOLE_READ_DATA)
    with (
        open_archive(io.BytesIO(out.getvalue()), config=_NO_ACCELERATOR) as reader,
        reader.open("m") as stream,
    ):
        yield stream


_WHOLE_READS: dict[str, Callable[[], contextlib.AbstractContextManager[BinaryIO]]] = {
    "verifier over a pipe, sized": lambda: contextlib.closing(
        _verifier_over(_LayerPipe, sized=True)
    ),
    "verifier over a pipe, unsized": lambda: contextlib.closing(
        _verifier_over(_LayerPipe, sized=False)
    ),
    "verifier over a file, sized": lambda: contextlib.closing(
        _verifier_over(io.BytesIO, sized=True)
    ),
    "verifier over a file, unsized": lambda: contextlib.closing(
        _verifier_over(io.BytesIO, sized=False)
    ),
    "stored ZIP member": lambda: _zip_member_opened(zipfile.ZIP_STORED),
    "deflated ZIP member": lambda: _zip_member_opened(zipfile.ZIP_DEFLATED),
}


@_in_its_own_thread
@pytest.mark.parametrize("kind", _WHOLE_READS)
def test_an_interrupt_in_a_whole_read_of_several_steps_keeps_every_piece(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole ``read()`` of a sized member takes the data in steps and collects the
    pieces. An interrupt between "take a piece" and "collect it", or between "collect"
    and "count", must not leave the bytes held for the retry short of what the stream
    below gave: the next read returns the bytes at ``tell()``, or the whole data
    where the stream cannot say where it stands, or raises ``ArchiveyUsageError``. It
    never gives a length verdict on sound data, and never returns bytes from another
    place with a digest that passes."""
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    data = _WHOLE_READ_DATA
    wrong: list[str] = []
    read_on = 0
    for line in range(1, 100_000):
        with _WHOLE_READS[kind]() as stream:
            interrupted = False
            with _interrupt_in(verify, line) as ran:
                try:
                    stream.read()
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                at = stream.tell()
            except (OSError, ValueError):
                at = 0  # the interrupted read returned nothing
            try:
                rest = stream.read()
            except ArchiveyUsageError:
                continue
            except ArchiveyError as e:
                wrong.append(f"line {line}: {type(e).__name__}: {e}")
                continue
            if rest != data[at:]:
                wrong.append(f"line {line}: {len(rest)} bytes that are not data[{at}:]")
            read_on += 1
    assert not wrong, wrong
    assert read_on > 20, read_on


def _damaged_zip_member(method: int) -> contextlib.AbstractContextManager[BinaryIO]:
    """A ZIP member whose data does not match its CRC: one data byte flipped in a
    stored member, the stored CRC changed in a deflated one."""
    data = _WHOLE_READ_DATA
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        archive.writestr("m", data)
    raw = bytearray(out.getvalue())
    if method == zipfile.ZIP_STORED:
        at = raw.index(data[:64]) + 100
        raw[at] ^= 0x01
    else:
        crc = zlib.crc32(data).to_bytes(4, "little")
        other = (zlib.crc32(data) ^ 1).to_bytes(4, "little")
        assert raw.count(crc) == 2  # the local header and the directory
        raw = raw.replace(crc, other)

    @contextmanager
    def opened() -> Iterator[BinaryIO]:
        with (
            open_archive(io.BytesIO(bytes(raw)), config=_NO_ACCELERATOR) as reader,
            reader.open("m") as stream,
        ):
            yield stream

    return opened()


def _verifier_over_damage(
    source: Callable[[bytes], object], *, sized: bool, over_run: bool
) -> BinaryIO:
    """A verifier whose member must fail: one byte too many (sized), or a digest of
    other bytes."""
    data = _WHOLE_READ_DATA
    stored = data + b"x" if over_run else data
    digest = hashlib.sha256(data if over_run else data[::-1]).digest()
    return verify.VerifyingStream(
        cast("BinaryIO", source(stored)),
        {"sha256": digest},
        expected_size=len(data) if sized else None,
    )


_DAMAGED_WHOLE_READS: dict[
    str, Callable[[], contextlib.AbstractContextManager[BinaryIO]]
] = {
    "stored ZIP member, a byte flipped": lambda: _damaged_zip_member(
        zipfile.ZIP_STORED
    ),
    "deflated ZIP member, wrong CRC": lambda: _damaged_zip_member(zipfile.ZIP_DEFLATED),
    "over-run over a file": lambda: contextlib.closing(
        _verifier_over_damage(io.BytesIO, sized=True, over_run=True)
    ),
    "over-run over a pipe": lambda: contextlib.closing(
        _verifier_over_damage(_LayerPipe, sized=True, over_run=True)
    ),
    "wrong digest over a file, sized": lambda: contextlib.closing(
        _verifier_over_damage(io.BytesIO, sized=True, over_run=False)
    ),
    "wrong digest over a pipe, sized": lambda: contextlib.closing(
        _verifier_over_damage(_LayerPipe, sized=True, over_run=False)
    ),
    "wrong digest over a file, unsized": lambda: contextlib.closing(
        _verifier_over_damage(io.BytesIO, sized=False, over_run=False)
    ),
    "wrong digest over a pipe, unsized": lambda: contextlib.closing(
        _verifier_over_damage(_LayerPipe, sized=False, over_run=False)
    ),
}


@_in_its_own_thread
@pytest.mark.parametrize("kind", _DAMAGED_WHOLE_READS)
@pytest.mark.parametrize("steps", [True, False], ids=["in steps", "one step"])
def test_an_interrupt_in_the_end_check_of_a_whole_read_does_not_lose_the_verdict(
    kind: str, steps: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole ``read()`` of a member that must fail (a wrong digest, a byte past the
    declared size) gives that verdict at its end. An interrupt while the verifier
    hashes the last piece, probes past the size or gives the verdict must not leave
    the check marked as run: the next ``read()`` raises the verdict, or refuses with
    ``ArchiveyUsageError``. It never returns the member's bytes with no error."""
    if steps:
        monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    data = _WHOLE_READ_DATA
    wrong: list[str] = []
    judged = refused = cleared = 0
    seeks = False
    for line in range(1, 100_000):
        with _DAMAGED_WHOLE_READS[kind]() as stream:
            interrupted = False
            with _interrupt_in(verify, line) as ran:
                try:
                    stream.read()
                except _Interrupt:
                    interrupted = True
                except CorruptionError:
                    pass  # the interrupt landed nowhere: the verdict
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                rest = stream.read()
            except ArchiveyUsageError:
                refused += 1
                seeks = stream.seekable()
                if seeks:
                    # The way out of a refusal: a seek to the start, and the read
                    # from there gives the verdict.
                    stream.seek(0)
                    try:
                        stream.read()
                    except CorruptionError:
                        cleared += 1
                    except ArchiveyUsageError as e:
                        wrong.append(f"line {line}: still refused after seek(0): {e}")
                    else:
                        wrong.append(f"line {line}: no verdict after seek(0)")
                continue
            except CorruptionError:
                judged += 1
                continue
            if len(rest) >= len(data):
                wrong.append(f"line {line}: {len(rest)} bytes and no error")
    assert not wrong, wrong
    assert judged > 20, (judged, refused)
    assert cleared == refused or not seeks, (cleared, refused)
    if "over a file" in kind:
        assert cleared > 0, (cleared, refused)


@pytest.mark.parametrize(
    ("before", "size"),
    [(0, len(_WHOLE_READ_DATA)), (500, len(_WHOLE_READ_DATA)), (0, 0)],
    ids=["a whole read", "a bounded read to the size", "a declared size of 0"],
)
def test_tell_after_an_interrupted_over_run_check_is_not_a_byte_ahead(
    before: int, size: int
) -> None:
    """The check past the declared size reads one byte of the stream below. When it
    finds one and an interrupt then stops the conclusion, the stream below stands a
    byte past what was read for the caller. ``tell()`` still counts from what the
    caller got, and a relative seek counts from ``tell()``: never one byte on."""
    data = _WHOLE_READ_DATA[:size]
    # What the caller has, or the end: an interrupt that took the read's bytes leaves
    # the position after them (member-streams.md, section 3).
    allowed = {before, size}
    wrong: list[str] = []
    ahead_of_inner = 0
    for line in range(1, 100_000):
        stream = verify.VerifyingStream(
            io.BytesIO(data + b"x"),
            {"sha256": hashlib.sha256(data).digest()},
            expected_size=size,
        )
        with contextlib.closing(stream):
            if before:
                stream.read(before)
            interrupted = False
            with _interrupt_in(verify, line) as ran:
                try:
                    stream.read(size - before) if before else stream.read()
                except _Interrupt:
                    interrupted = True
                except CorruptionError:
                    pass  # the interrupt landed nowhere: the verdict
            if ran[0] < line:
                break
            if not interrupted:
                continue
            at = stream.tell()
            if at not in allowed:
                wrong.append(f"line {line}: tell() is {at}")
            elif cast("Any", stream)._inner.tell() != at + len(
                cast("Any", stream)._verifier._owing().held
            ):
                ahead_of_inner += 1
            if stream.seek(0, io.SEEK_CUR) != at:
                wrong.append(f"line {line}: seek(0, SEEK_CUR) left tell() at {at}")
    assert not wrong, wrong
    assert ahead_of_inner > 5, "no interrupt landed after the check read its byte"


class _StopsOnceAtTheEnd(io.BytesIO):
    """A source whose first read at its end raises a caller's stop, carried."""

    stopped = False

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() == len(self.getbuffer()) and not self.stopped:
            self.stopped = True
            raise caller_stop.CallerStop(RuntimeError("the caller's stop"))
        return super().read(n)


def test_a_callers_stop_in_the_over_run_check_is_not_taken_for_a_lost_answer() -> None:
    """A caller's stop raised under the check past the declared size is no interrupt:
    the check gave no answer and the retry asks again. An interrupt that later lands
    before that check starts must not make the stream refuse as if the check's read
    had been out."""
    data = _WHOLE_READ_DATA
    wrong: list[str] = []
    read_on = 0
    for line in range(1, 100_000):
        stream = verify.VerifyingStream(
            cast("BinaryIO", _StopsOnceAtTheEnd(data)),
            {"sha256": hashlib.sha256(data).digest()},
            expected_size=len(data),
        )
        with contextlib.closing(stream):
            with pytest.raises(caller_stop.CallerStop):
                stream.read()
            in_the_check = interrupted = False
            with _interrupt_in(verify, line) as ran:
                try:
                    stream.read()
                except _Interrupt as e:
                    interrupted = True
                    tb = e.__traceback__
                    while tb is not None:
                        in_the_check |= tb.tb_frame.f_code.co_name == "_probe_once"
                        tb = tb.tb_next
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                at = stream.tell()
                rest = stream.read()
            except ArchiveyUsageError as e:
                if not in_the_check:
                    wrong.append(f"line {line}: {e}")
                continue
            if rest != data[at:]:
                wrong.append(f"line {line}: {len(rest)} bytes that are not at {at}")
            read_on += 1
    assert not wrong, wrong
    assert read_on > 5, read_on


def test_an_interrupt_in_a_late_digest_check_leaves_it_owed_to_bounded_reads() -> None:
    """A read that skipped bytes gives the length verdict and leaves the digest
    waiting. A later bounded read brings the hashing frontier to the end, and an
    interrupt stops its digest check. The verdict is still owed: a ``read(n)`` at the
    end raises it, or refuses; none reports a clean end once every byte is hashed."""
    data = _WHOLE_READ_DATA
    size = len(data)
    wrong: list[str] = []
    judged = 0
    for line in range(1, 100_000):
        stream = _verifier_over_damage(io.BytesIO, sized=True, over_run=False)
        with contextlib.closing(stream):
            stream.read(10)
            stream.seek(size - 10)
            stream.read()
            stream.seek(10)
            interrupted = False
            with _interrupt_in(verify, line) as ran:
                try:
                    stream.read(size - 10)
                except _Interrupt:
                    interrupted = True
                except CorruptionError:
                    pass  # the interrupt landed nowhere: the verdict
            if ran[0] < line:
                break
            if not interrupted:
                continue
            try:
                while stream.read(4096):
                    pass
            except CorruptionError:
                judged += 1
            except ArchiveyUsageError:
                pass
            else:
                # The window that member-streams.md section 3 leaves open: the
                # interrupt took the piece before the hashers saw it, so the digest
                # waits for a seek back, as after any read that skipped bytes.
                if cast("Any", stream)._verifier._hashed_to == size:
                    wrong.append(f"line {line}: a clean end, every byte hashed")
    assert not wrong, wrong
    assert judged > 5, judged


class _FailsOncePastTheEnd(io.BytesIO):
    """A source whose first read at ``fail_at`` raises ``OSError``."""

    fail_at = -1

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() == self.fail_at:
            self.fail_at = -1
            raise OSError("the source failed once")
        return super().read(n)


@_in_its_own_thread
def test_a_probe_that_failed_with_an_error_does_not_make_an_interrupt_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe past the declared size can fail with an error of the source's own.
    That probe took nothing, so an interrupt in the retry's end check, before it
    probes again, must not be answered with a refusal: the read after it returns the
    data or gives the verdict."""
    data = _WHOLE_READ_DATA
    digest = hashlib.sha256(data).digest()
    refused: list[str] = []
    interrupts = 0
    probes: list[int] = []
    probe = verify._probe_past_declared

    def counted(inner: BinaryIO) -> bytes | None:
        probes.append(1)
        return probe(inner)

    monkeypatch.setattr(verify, "_probe_past_declared", counted)
    for line in range(1, 100_000):
        source = _FailsOncePastTheEnd(data)
        source.fail_at = len(data)
        stream = verify.VerifyingStream(
            cast("BinaryIO", source), {"sha256": digest}, expected_size=len(data)
        )
        with pytest.raises(OSError, match="failed once"):
            stream.read()
        del probes[:]
        interrupted = False
        with _interrupt_in(verify, line) as ran:
            try:
                stream.read()
            except _Interrupt:
                interrupted = True
        if ran[0] < line:
            break
        if not interrupted or probes:
            # Not interrupted, or inside the retry's own probe or after it.
            continue
        interrupts += 1
        try:
            stream.read()
        except ArchiveyUsageError as e:
            if "declared size" in str(e):
                refused.append(f"line {line}: {e}")
    assert interrupts > 5, interrupts
    assert len(refused) <= 2, refused


@_in_its_own_thread
def test_an_interrupt_inside_the_probe_past_the_size_names_the_probe() -> None:
    """An interrupt inside the one read that probes past the declared size leaves
    that check's answer unknown. The refusal says so, and does not blame the stream
    below, which may well say where it stands. Any seek is the way out."""
    data = _WHOLE_READ_DATA

    class _InterruptsThePastRead(io.BytesIO):
        armed = True

        def read(self, n: int | None = -1, /) -> bytes:
            if self.armed and self.tell() == len(data):
                self.armed = False
                super().read(n)
                raise _Interrupt
            return super().read(n)

    stream = verify.VerifyingStream(
        cast("BinaryIO", _InterruptsThePastRead(data + b"x")),
        {"sha256": hashlib.sha256(data).digest()},
        expected_size=len(data),
    )
    with pytest.raises(_Interrupt):
        stream.read()
    with pytest.raises(ArchiveyUsageError, match="check past its declared size"):
        stream.read()
    stream.seek(10)
    with pytest.raises(CorruptionError):
        stream.read()


@_in_its_own_thread
def test_a_seek_after_an_interrupted_end_check_lets_the_verifier_follow_again() -> None:
    """An end check that an interrupt stopped keeps its probe's answer for the retry,
    and the verifier does not follow the stream below while it holds one. A seek
    places the stream below and drops that answer: an interrupt in a later read is
    followed again, so the position does not fall behind."""
    data = _WHOLE_READ_DATA
    digest = hashlib.sha256(data).digest()
    wrong: list[str] = []
    interrupts = 0
    for first in range(1, 100_000):
        stream = verify.VerifyingStream(
            io.BytesIO(data), {"sha256": digest}, expected_size=len(data)
        )
        interrupted = False
        with _interrupt_in(verify, first) as ran:
            try:
                stream.read()
            except _Interrupt:
                interrupted = True
        if ran[0] < first:
            break
        if not interrupted:
            continue
        for second in range(1, 100_000):
            # The same state again for each line of the second read.
            again = verify.VerifyingStream(
                io.BytesIO(data), {"sha256": digest}, expected_size=len(data)
            )
            with _interrupt_in(verify, first), contextlib.suppress(_Interrupt):
                again.read()
            try:
                again.seek(10)
            except ArchiveyUsageError:
                break
            hit = False
            with _interrupt_in(verify, second) as ran2:
                try:
                    again.read(100)
                except _Interrupt:
                    hit = True
                except (ArchiveyError, ArchiveyUsageError):
                    break
            if ran2[0] < second:
                break
            if not hit:
                continue
            interrupts += 1
            # The drift returns no wrong bytes (``tell`` asks the stream below), so
            # the verifier's own count is read: the cap of a whole read and the end
            # test work from it.
            checker = again._verifier
            assert checker is not None
            if (
                checker._owed is None
                and not checker._concluded
                and checker._pos != again._inner.tell()
            ):
                wrong.append(
                    f"lines {first}, {second}: counts {checker._pos}, "
                    f"stream below at {again._inner.tell()}"
                )
            try:
                at = again.tell()
                rest = again.read()
            except (ArchiveyError, ArchiveyUsageError):
                continue
            if rest != data[at:]:
                wrong.append(f"lines {first}, {second}: wrong bytes from {at}")
        if interrupts > 3_000:
            break
    assert interrupts > 100, interrupts
    assert not wrong, wrong[:5]


@_in_its_own_thread
def test_an_interrupt_in_a_whole_read_after_an_over_run_keeps_every_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After an over-run verdict and a seek, a whole ``read()`` takes the bytes up to
    the declared size in steps (and raises the verdict again at the end). An
    interrupt between two of its lines must leave the next read returning the bytes
    at ``tell()``."""
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    data = _WHOLE_READ_DATA
    wrong: list[str] = []
    read_on = 0
    for line in range(1, 100_000):
        stream = verify.VerifyingStream(
            io.BytesIO(data + b"x" * 500), {}, expected_size=len(data)
        )
        with pytest.raises(CorruptionError):
            stream.read()
        stream.seek(10)
        interrupted = False
        with _interrupt_in(verify, line) as ran:
            try:
                stream.read()
            except _Interrupt:
                interrupted = True
            except CorruptionError:
                pass  # the verdict again, at the end
        if ran[0] < line:
            break
        if not interrupted:
            continue
        try:
            at = stream.tell()
            rest = stream.read(2_000)
        except (ArchiveyUsageError, CorruptionError):
            continue
        if rest != data[at : at + 2_000]:
            wrong.append(f"line {line}: {len(rest)} bytes that are not data[{at}:]")
        read_on += 1
    assert not wrong, wrong
    assert read_on > 20, read_on


class _RunsOnThenInterrupts(io.BytesIO):
    """A source whose ``at``-th read takes its bytes and is then interrupted: the
    interrupt lands inside the read, or as it returns, after the source moved."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._reads_left = at

    def read(self, n: int | None = -1, /) -> bytes:
        self._reads_left -= 1
        data = super().read(n)
        if not self._reads_left:
            raise _Interrupt
        return data


class _RunsOnWithoutTell(_RunsOnThenInterrupts):
    def tell(self) -> int:
        raise io.UnsupportedOperation("tell")

    def seekable(self) -> bool:
        return False


@pytest.mark.parametrize("source", [_RunsOnThenInterrupts, _RunsOnWithoutTell])
@pytest.mark.parametrize("after_over_run", [False, True], ids=["sized", "capped"])
def test_an_interrupt_inside_a_later_read_of_a_whole_read_is_not_replayed_short(
    source: type, after_over_run: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole ``read()`` in steps holds the pieces it has when an interrupt stops
    it. An interrupt inside a later step's read of the stream below, after that
    stream moved, costs bytes that are in neither the hold nor the count. The retry
    must not return the held pieces and read on past the gap: it returns the bytes
    at ``tell()``, or raises ``ArchiveyUsageError``. It never calls sound data short."""
    if after_over_run and source is _RunsOnWithoutTell:
        pytest.skip("the seek after the over-run verdict needs a source that seeks")
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    data = _WHOLE_READ_DATA
    wrong: list[str] = []
    refused = 0
    # The capped read comes after a whole read (4 steps, the end, the probe).
    first = 7 if after_over_run else 1
    for at in range(first, first + 5):
        raw = data + b"x" * 500 if after_over_run else data
        stream = verify.VerifyingStream(
            cast("BinaryIO", source(raw, at)), {}, expected_size=len(data)
        )
        if after_over_run:
            with pytest.raises(CorruptionError):
                stream.read()
            stream.seek(10)
        try:
            stream.read()
        except _Interrupt:
            pass
        except CorruptionError:
            continue  # the read finished before the source's ``at``-th read
        else:
            continue
        try:
            start = stream.tell()
        except (OSError, ValueError):
            start = 0
        try:
            rest = stream.read()
        except ArchiveyUsageError:
            refused += 1
            continue
        except CorruptionError as e:
            if not after_over_run or "declared size" not in str(e):
                wrong.append(f"read {at}: {type(e).__name__}: {e}")
            continue
        except ArchiveyError as e:
            wrong.append(f"read {at}: {type(e).__name__}: {e}")
            continue
        if rest != data[start:]:
            wrong.append(f"read {at}: {len(rest)} bytes that are not data[{start}:]")
    assert not wrong, wrong
    assert refused, "no read made the stream refuse"


@_in_its_own_thread
@pytest.mark.parametrize("step", [4, _WHOLE_READ_STEP])
def test_an_interrupt_after_the_steps_of_a_capped_whole_read_keeps_the_declared_end(
    step: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an over-run verdict and a seek, a whole ``read()`` takes the bytes up
    to the declared size. An interrupt after its last step, before the bytes are
    counted, must not leave the position at the seek's target with the stream
    below at the declared end: a bounded retry would then hand over the bytes past
    the declared size. The retry returns bytes of the member, at ``tell()``, or
    raises."""
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", step)
    data = b"abcdefghijklmn" if step == 4 else _WHOLE_READ_DATA
    wrong: list[str] = []
    read_on = 0
    for line in range(1, 100_000):
        stream = verify.VerifyingStream(
            io.BytesIO(data + b"extra"), {}, expected_size=len(data)
        )
        with pytest.raises(CorruptionError):
            stream.read()
        stream.seek(1)
        interrupted = False
        with _interrupt_in(verify, line) as ran:
            try:
                stream.read()
            except _Interrupt:
                interrupted = True
            except CorruptionError:
                pass  # the verdict again, at the end
        if ran[0] < line:
            break
        if not interrupted:
            continue
        try:
            at = stream.tell()
            rest = stream.read(4)
        except (ArchiveyUsageError, CorruptionError):
            continue
        if rest != data[at : at + 4]:
            wrong.append(f"line {line}: {rest!r} is not the member's bytes at {at}")
        read_on += 1
    assert not wrong, wrong
    assert read_on > 10, read_on


class _InterruptsOnSchedule(io.BytesIO):
    """A source that is interrupted on the reads named in ``plan``, by number:
    ``"before"`` the read takes anything, or ``"after"`` it took its bytes (inside
    the read, or as it returns, after the source moved)."""

    def __init__(self, data: bytes, plan: dict[int, str]) -> None:
        super().__init__(data)
        self._plan = plan
        self._reads = 0

    def read(self, n: int | None = -1, /) -> bytes:
        self._reads += 1
        when = self._plan.get(self._reads)
        if when == "before":
            raise _Interrupt
        data = super().read(n)
        if when == "after":
            raise _Interrupt
        return data


class _ScheduleWithoutTell(_InterruptsOnSchedule):
    def tell(self) -> int:
        raise io.UnsupportedOperation("tell")

    def seekable(self) -> bool:
        return False


def _reads_on_or_refuses(stream: BinaryIO, data: bytes, what: str) -> list[str]:
    """What is wrong with the next reads of ``stream``, a verifier over ``data``
    plus bytes past its declared size, after an interrupt: each returns the
    member's bytes at ``tell()``, or raises ``ArchiveyUsageError`` or the kept
    over-run verdict. Never sound data called short, and no byte past the size."""
    wrong: list[str] = []
    for _ in range(4):
        try:
            at = stream.tell()
        except (OSError, ValueError):
            at = None
        try:
            rest = stream.read(4)
        except ArchiveyUsageError:
            return wrong
        except CorruptionError as e:
            if "declared size" not in str(e):
                wrong.append(f"{what}: {type(e).__name__}: {e}")
            return wrong
        except ArchiveyError as e:
            wrong.append(f"{what}: {type(e).__name__}: {e}")
            return wrong
        if at is not None and rest != data[at : at + 4]:
            wrong.append(f"{what}: {rest!r} is not the member's bytes at {at}")
            return wrong
    return wrong


@pytest.mark.parametrize("source", [_InterruptsOnSchedule, _ScheduleWithoutTell])
def test_an_interrupt_inside_a_bounded_read_after_bytes_are_held_is_not_replayed_short(
    source: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A whole ``read()`` stopped by an interrupt holds the pieces it has. A bounded
    read then returns them and asks the stream below for more. An interrupt inside
    that read, after the stream below moved, costs bytes that are in neither the
    hold nor the count: the next read returns the bytes at ``tell()`` or raises
    ``ArchiveyUsageError``. It never calls sound data short."""
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    data = _WHOLE_READ_DATA
    # Read 2 stops the whole read with one step held; read 3 is the bounded one's.
    raw = source(data, {2: "before", 3: "after"})
    stream = verify.VerifyingStream(cast("BinaryIO", raw), {}, expected_size=len(data))
    with pytest.raises(_Interrupt):
        stream.read()
    try:
        stream.read(_WHOLE_READ_STEP + 900)
    except _Interrupt:
        pass
    except ArchiveyUsageError:
        return  # over a stream that cannot tell, the first interrupt already refuses
    else:
        pytest.fail("the bounded read was not interrupted")
    try:
        at = stream.tell()
    except (OSError, ValueError):
        at = None
    try:
        rest = stream.read()
    except ArchiveyUsageError:
        return
    assert at is not None
    assert rest == data[at:]


def test_an_interrupt_inside_a_bounded_read_after_an_over_run_keeps_the_declared_end() -> (
    None
):
    """After an over-run verdict and a seek, a bounded read is capped at the
    declared size by the verifier's own count. An interrupt inside that read, after
    the stream below moved, must not leave the count behind: the reads that follow
    would hand over the bytes past the declared size before the kept verdict."""
    data = b"abcdefghijklmn"
    # Reads 1 and 2 are the whole read and its probe past the size.
    raw = _InterruptsOnSchedule(data + b"extra", {3: "after"})
    stream = verify.VerifyingStream(cast("BinaryIO", raw), {}, expected_size=len(data))
    with pytest.raises(CorruptionError):
        stream.read()
    stream.seek(1)
    with pytest.raises(_Interrupt):
        stream.read(4)
    assert not _reads_on_or_refuses(stream, data, "after the interrupt")


@pytest.mark.parametrize("source", [_InterruptsOnSchedule, _ScheduleWithoutTell])
def test_an_interrupt_inside_a_whole_read_after_an_unsized_end_reads_on_or_refuses(
    source: type,
) -> None:
    """With no declared size, a whole ``read()`` after the end was seen and a seek
    back is one read of the stream below. An interrupt inside it, after that stream
    moved, leaves a stream that reads on from ``tell()`` or refuses."""
    data = _WHOLE_READ_DATA
    digest = {"sha256": hashlib.sha256(data).digest()}
    seeks = source is _InterruptsOnSchedule
    raw = source(data, {2: "after"})
    stream = verify.VerifyingStream(cast("BinaryIO", raw), digest, expected_size=None)
    if seeks:
        assert stream.read() == data
        stream.seek(10)
    else:
        assert stream.read(100) == data[:100]
    with pytest.raises(_Interrupt):
        stream.read()
    try:
        at = stream.tell()
    except (OSError, ValueError):
        at = None
    try:
        rest = stream.read()
    except ArchiveyUsageError:
        return
    assert at is not None
    assert rest == data[at:]


@_in_its_own_thread
@pytest.mark.parametrize("state", ["held", "after an over-run"])
def test_an_interrupt_on_any_line_of_a_bounded_read_with_something_owed(
    state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same two states, with the interrupt on each line of the verifier in
    turn: it can land as the read of the stream below returns, or after the bytes
    are stored and before they are counted. The reads that follow return the
    member's bytes at ``tell()``, or raise ``ArchiveyUsageError`` or the kept
    verdict."""
    monkeypatch.setattr(verify, "_SIZED_DRAIN_CHUNK", _WHOLE_READ_STEP)
    held = state == "held"
    data = _WHOLE_READ_DATA if held else b"abcdefghijklmn"
    wrong: list[str] = []
    read_on = 0
    for line in range(1, 100_000):
        raw = _InterruptsOnSchedule(data + b"extra", {2: "before"} if held else {})
        stream = verify.VerifyingStream(
            cast("BinaryIO", raw), {}, expected_size=len(data)
        )
        if held:
            with pytest.raises(_Interrupt):
                stream.read()
            n = _WHOLE_READ_STEP + 900
        else:
            with pytest.raises(CorruptionError):
                stream.read()
            stream.seek(1)
            n = 4
        interrupted = False
        with _interrupt_in(verify, line) as ran:
            try:
                stream.read(n)
            except _Interrupt:
                interrupted = True
        if ran[0] < line:
            break
        if not interrupted:
            continue
        found = _reads_on_or_refuses(stream, data, f"line {line}")
        wrong += found
        read_on += not found
    assert not wrong, wrong
    assert read_on > 5, read_on


@_in_its_own_thread
@pytest.mark.parametrize(
    "opened",
    [
        lambda: _member_of_pass(_layer_zip(), pipe=False),
        lambda: _member_of_pass(_layer_tar("w:gz"), pipe=True),
    ],
    ids=["stored ZIP from a file", "gzipped TAR on a pipe"],
)
def test_an_interrupt_while_a_member_opens_closes_what_the_open_made(
    opened: Callable[[], contextlib.AbstractContextManager[BinaryIO]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first read of a lazy member handle opens the member's data and takes it
    over. An interrupt between the two leaves the data stream with no owner but the
    interrupted open, which closes it: closing the handle afterwards cannot, since
    the handle never held it."""
    # The steps of the handle's own open. A line under the reader's opener, which
    # still owns what it made, and the line that ends the call are other windows.
    handoff = {"_ensure_open", "_adopt", "_publish_inner", "_keep_open_failure"}
    made: list[BinaryIO] = []
    init = archive_stream.MemberStreamParts.__init__

    def recording(self: Any, inner: BinaryIO, *args: Any, **kwargs: Any) -> None:
        made.append(inner)
        init(self, inner, *args, **kwargs)

    monkeypatch.setattr(archive_stream.MemberStreamParts, "__init__", recording)
    left_open: list[int] = []
    interrupts = 0
    for line in range(1, 100_000):
        made.clear()
        with opened() as stream:
            where = ""
            with _interrupt_in(archive_stream, line) as ran:
                try:
                    stream.read(9_000)
                except _Interrupt as e:
                    tb = e.__traceback__
                    while tb is not None:
                        if tb.tb_frame.f_code.co_filename == archive_stream.__file__:
                            where = tb.tb_frame.f_code.co_name
                        tb = tb.tb_next
            if ran[0] < line:
                break
            stream.close()
            if where in handoff and made:
                interrupts += 1
                if not all(inner.closed for inner in made):
                    left_open.append(line)
    assert interrupts > 5, "no interrupt landed between the open and the handle"
    assert not left_open, left_open


class _RaisesOnce(io.BytesIO):
    """A caller's own source that raises ``error`` once, ``skip`` reads after it is set."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.error: Exception | None = None
        self.skip = 0

    def _check(self) -> None:
        if self.error is None:
            return
        if self.skip:
            self.skip -= 1
            return
        error, self.error = self.error, None
        raise error

    def read(self, n: int | None = -1, /) -> bytes:
        self._check()
        return super().read(n)

    def readinto(self, buffer: Any, /) -> int:
        self._check()
        return super().readinto(buffer)


def _one_member_archive(kind: str) -> bytes:
    data = random.Random(91).randbytes(150_000).hex().encode()
    out = io.BytesIO()
    if kind.startswith("zip"):
        method = {"zip-stored": 0, "zip-deflate": 8, "zip-bzip2": 12, "zip-lzma": 14}
        with zipfile.ZipFile(out, "w", method[kind]) as archive:
            archive.writestr("a.bin", data)
    else:
        mode = cast(Any, "w:" + kind.removeprefix("tar").removeprefix("."))
        with tarfile.open(fileobj=out, mode=mode) as tar:
            info = tarfile.TarInfo("a.bin")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


_FIXTURES = Path(__file__).parent / "fixtures"
_ONE_TIME_CASES = [
    "zip-stored",
    "zip-deflate",
    "zip-bzip2",
    "zip-lzma",
    "tar",
    "tar.gz",
    "tar.bz2",
    "tar.xz",
    pytest.param("external/zoo_210/multiblock.zoo", id="zoo"),
]


@requires_for("archivey_legacy_formats", "zoo")
@pytest.mark.parametrize("level", ["off", "before_damage", "all"])
@pytest.mark.parametrize("size", [1000, 1 << 20])
@pytest.mark.parametrize("case", _ONE_TIME_CASES)
@pytest.mark.parametrize(
    "error_type", [CorruptionError, StreamChecksumError, TruncatedError]
)
def test_a_corruption_error_of_the_callers_source_is_raised_once(
    error_type: type[CorruptionError], case: str, size: int, level: Any
) -> None:
    """A caller's own object may raise any type. A ``CorruptionError`` from it says
    nothing about the member, so the next read goes on, as after an ``OSError``."""
    path = _FIXTURES / case
    raw = path.read_bytes() if path.is_file() else _one_member_archive(case)
    config = ArchiveyConfig(recover_partial_data=level, use_rapidgzip="off")
    fired = 0
    for skip in range(3):
        source = _RaisesOnce(raw)
        with open_archive(source, config=config) as archive:
            member = max(archive.members(), key=lambda m: m.size or 0)
            data = archive.read(member)
            with archive.open(member) as stream:
                error = error_type("the caller's object")
                source.error, source.skip = error, skip
                got, raised = b"", []
                while len(raised) < 3:
                    try:
                        piece = stream.read(size)
                    except CorruptionError as exc:
                        raised.append(exc)
                        assert stream.tell() == len(got)
                        continue
                    if not piece:
                        break
                    got += piece
                if source.error is None:
                    fired += 1
                    assert raised == [error]
                assert got == data
    assert fired


@pytest.mark.parametrize("kind", ["zip-stored", "tar", "tar.gz"])
@pytest.mark.parametrize("error_type", [CorruptionError, StreamChecksumError])
def test_a_listing_starts_over_after_the_callers_source_raised_once(
    error_type: type[CorruptionError], kind: str
) -> None:
    """The error ends that call, as an ``OSError`` does, and is not kept as damage."""
    source = _RaisesOnce(_one_member_archive(kind))
    with open_archive(source) as archive:
        source.error = error = error_type("the caller's object")
        with pytest.raises(error_type) as raised:
            archive.members_report()
        assert raised.value is error
        report = archive.members_report()
        assert [m.name for m in report.members] == ["a.bin"]
        assert report.error is None


def test_detection_raises_what_the_callers_source_raised() -> None:
    """At any read, and not taken by a probe for data that does not match."""
    raw = _one_member_archive("tar.gz")
    for skip in range(20):
        source = _RaisesOnce(raw)
        source.error = error = CorruptionError("the caller's object")
        source.skip = skip
        try:
            archivey.detect_format(source)
        except CorruptionError as raised:
            assert raised is error
        else:
            break
    assert skip
    assert source.error is error


class _RaisesAtCall(io.BytesIO):
    """A caller's own source, ``error`` raised once by call number ``at`` of any of its
    methods that detection uses."""

    def __init__(self, data: bytes, at: int, *, seekable: bool) -> None:
        super().__init__(data)
        self.error = CorruptionError("the caller's object")
        self._at = at
        self._seekable = seekable
        self.fired: str | None = None

    def _call(self, name: str) -> None:
        self._at -= 1
        if self._at == -1:
            self.fired = name
            raise self.error

    def seekable(self) -> bool:
        return self._seekable

    def read(self, n: int | None = -1, /) -> bytes:
        self._call("read")
        return super().read(n)

    def read1(self, n: int | None = -1, /) -> bytes:
        self._call("read")
        return super().read1(-1 if n is None else n)

    def readinto(self, buffer: Any, /) -> int:
        self._call("read")
        return super().readinto(buffer)

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if not self._seekable:
            raise io.UnsupportedOperation("seek")
        self._call("seek")
        return super().seek(offset, whence)

    def tell(self, /) -> int:
        if not self._seekable:
            raise io.UnsupportedOperation("tell")
        self._call("tell")
        return super().tell()


def _tar_gz_with_a_long_comment() -> bytes:
    """Its compressed data starts past the bytes detection reads first."""
    raw = gzip.compress(gzip.decompress(_one_member_archive("tar.gz")))
    assert raw[3] == 0
    return raw[:3] + b"\x10" + raw[4:10] + b"c" * 5000 + b"\0" + raw[10:]


@pytest.mark.parametrize("seekable", [False, True], ids=["pipe", "seekable"])
@pytest.mark.parametrize("kind", ["tar.gz", "tar.gz-comment", "tar.xz", "zip-deflate"])
def test_detection_raises_the_callers_error_at_every_call(
    kind: str, seekable: bool
) -> None:
    """Whichever call of the source raises it: a read for what a pipe has, a ``tell()``
    or a ``seek()`` too."""
    raw = (
        _tar_gz_with_a_long_comment()
        if kind == "tar.gz-comment"
        else _one_member_archive(kind)
    )
    fired = set()
    for at in range(200):
        source = _RaisesAtCall(raw, at, seekable=seekable)
        try:
            archivey.detect_format(source)
        except CorruptionError as raised:
            assert raised is source.error, (at, source.fired)
        else:
            assert source.fired is None, (at, source.fired)
            break
        fired.add(source.fired)
    else:
        pytest.fail("detection never got through")
    assert fired == ({"read", "seek", "tell"} if seekable else {"read"})


def test_an_extraction_reports_what_the_callers_source_raised(tmp_path: Path) -> None:
    source = _RaisesOnce(_one_member_archive("zip-deflate"))
    with open_archive(source) as archive:
        archive.members()
        source.error, source.skip = CorruptionError("the caller's object"), 1
        error = source.error
        (result,) = archive.extract_all(tmp_path, on_problem="continue").results
        assert result.error is error

        source.error = error = CorruptionError("the caller's object")
        with pytest.raises(CorruptionError) as raised:
            archive.extract_all(tmp_path)
        assert raised.value is error


class _Wrapper(io.RawIOBase):
    """A caller's own object around a member stream of another archive."""

    def __init__(self, stream: BinaryIO) -> None:
        super().__init__()
        self._stream = stream

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._stream.seek(offset, whence)

    def readinto(self, buffer: Any, /) -> int:
        data = self._stream.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


@pytest.mark.parametrize(
    "wrap", [_Wrapper, lambda stream: io.BufferedReader(stream)], ids=["own", "io"]
)
def test_damage_under_a_callers_wrapper_is_still_damage(
    wrap: Callable[[Any], BinaryIO],
) -> None:
    """archivey raised that error itself, further down, so the listing ends on it: it
    gives the members before the damage, each time."""
    members = [random.Random(n).randbytes(200_000).hex().encode() for n in range(6)]
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w") as tar:
        for n, data in enumerate(members):
            info = tarfile.TarInfo(str(n))
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_BZIP2) as archive:
        archive.writestr("a.tar", inner.getvalue())
    raw = bytearray(out.getvalue())
    raw[len(raw) // 2 : len(raw) // 2 + 40] = b"\xff" * 40

    with (
        open_archive(io.BytesIO(raw), seekable_members=True) as outer,
        outer.open("a.tar") as stream,
        open_archive(wrap(stream)) as archive,
    ):
        for _ in range(2):
            report = archive.members_report()
            assert isinstance(report.error, CorruptionError)
            assert "bzip2" in str(report.error)
            assert 1 <= len(report.members) < len(members)
        assert not archive.verify_all().ok


def _landed_on(e: BaseException, module: ModuleType) -> str:
    """The text of the line of ``module`` that the interrupt ``e`` landed on."""
    path, text = module.__file__, ""
    assert path is not None
    tb = e.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == path:
            text = linecache.getline(path, tb.tb_lineno).strip()
        tb = tb.tb_next
    return text


#: Calls on a reader that run its own steps inside a scope of its diagnostics: a
#: listing, a one-step read of a small member by name, and such reads in a pass.
_READER_SCOPE_CALLS: dict[str, Callable[[Any], object]] = {
    "listing": lambda reader: reader.members(),
    "read by name": lambda reader: reader.read("a.bin"),
    "pass": lambda reader: [s.read() for _, s in reader.stream_members() if s],
}


@_in_its_own_thread
@pytest.mark.parametrize("call", _READER_SCOPE_CALLS)
def test_an_interrupt_in_a_step_of_the_reader_leaves_no_scope_behind(call: str) -> None:
    """A step of the listing and a one-step read of a small member run inside a scope
    of the reader's diagnostics, and the listing step also marks the reader as
    listing and counts what it decodes toward the listing's cap. Each of these went
    on before the ``try`` that takes it off, and came off by one bare call. An
    interrupt in between left it for good. With the small member's scope on the
    stack, every later ``close()`` of a member stream and every pass was refused as
    made from a callback inside a call. With the mark set, every later listing and
    open was refused as a reader re-entered from a callback.

    A ``try:`` line is passed over. CPython compiles it to an instruction that no
    handler covers, also inside another ``try``, so a trace function can raise there
    and skip the outer ``finally``. A signal cannot: no check runs on that
    instruction."""
    raw = _layer_zip()
    wrong: list[str] = []
    interrupts = 0
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            if call == "read by name":
                # The one-step read runs once the archive is listed.
                reader.members()
            where = ""
            with _interrupt_in(base_reader, line) as ran:
                try:
                    _READER_SCOPE_CALLS[call](reader)
                except _Interrupt as e:
                    where = _landed_on(e, base_reader)
            if ran[0] < line:
                break
            if not where or where == "try:":
                continue
            interrupts += 1
            impl = cast("Any", reader)
            if impl._diagnostics_collector.scope_stack():
                wrong.append(f"{where!r}: a scope is left on the stack")
                # So the next line starts clean: the stack belongs to the thread.
                impl._diagnostics_collector.scope_stack().clear()
            if impl._walk_pulling:
                wrong.append(f"{where!r}: the reader is left marked as listing")
            decode = impl._listing_decode
            if decode is not None and decode._active():
                wrong.append(f"{where!r}: the listing's decode count is left on")
    assert interrupts > (5 if call == "read by name" else 20), interrupts
    assert not wrong, wrong


@_in_its_own_thread
def test_an_interrupt_in_a_one_step_read_leaves_close_and_passes_working() -> None:
    """What the caller sees of a scope left behind (the test above): after an
    interrupt on any line of a one-step read of a small member, a member stream of
    the same reader still closes, and a pass still runs. The archive is listed first:
    a read by name takes the one step only then. Lines that keep the token
    of the interrupted call itself are not judged here: the reader then refuses
    the next call as made from inside the first, which names the cause."""
    raw = _layer_zip()
    refused: list[str] = []
    interrupts = 0
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            # The one-step read runs once the archive is listed.
            reader.members()
            where = ""
            with _interrupt_in(base_reader, line) as ran:
                try:
                    reader.read("a.bin")
                except _Interrupt as e:
                    where = _landed_on(e, base_reader)
            if ran[0] < line:
                break
            if not where or where == "try:":
                continue
            interrupts += 1
            try:
                stream = reader.open("b.bin")
                assert stream.read(5) == _LAYER_DATA[:5]
                stream.close()
                names = [member.name for member, _ in reader.stream_members()]
                assert names == list(_LAYER_MEMBERS)
            except ArchiveyUsageError as e:
                if "from a callback that runs inside a call" in str(e):
                    refused.append(f"{where!r}: {e}")
    assert interrupts > 5, "the read never ran the module"
    assert not refused, refused


@_in_its_own_thread
@pytest.mark.parametrize("module", [base_reader, reader_state])
def test_an_interrupt_in_a_one_step_read_leaves_other_threads_reading(
    module: ModuleType,
) -> None:
    """The step counts as an open member stream while it runs. An interrupt on any line
    of it ends that: a claim left behind would refuse every later ``read()`` and
    ``open()`` on other threads, because of a read that is over. The line on which the
    state hands the claim over is not judged: it is taken, and the read does not have
    it yet (``dev-docs/topics/concurrency.md`` §2)."""
    raw = _layer_zip()
    wrong: list[str] = []
    interrupts = 0
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            reader.members()
            where = ""
            with _interrupt_in(module, line) as ran:
                try:
                    reader.read("a.bin")
                except _Interrupt as e:
                    where = _landed_on(e, module)
            if ran[0] < line:
                break
            if not where or where == "return token":
                continue
            interrupts += 1

            def other(reader: ArchiveReader = reader, where: str = where) -> None:
                try:
                    data = reader.read("b.bin")
                    with reader.open("b.bin") as stream:
                        assert stream.read() == data
                # Every type, a failed assertion included: an error left on this thread
                # would not fail the test.
                except BaseException as e:  # noqa: BLE001
                    wrong.append(f"{where!r}: {type(e).__name__}: {e}")

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
    assert interrupts > 5, "the read never ran the module"
    assert not wrong, wrong


@_in_its_own_thread
def test_an_interrupt_as_a_listing_completes_keeps_the_listing() -> None:
    """The listing is published, then the reader's state says so. An interrupt after
    that store took the published list away and left the state: every later listing
    and open then failed an assertion. After an interrupt on any line of a listing,
    the next one returns the members, or raises ``ArchiveyUsageError`` where the
    interrupted call kept its token (the reader then names that call)."""
    raw = _layer_zip()
    wrong: list[str] = []
    listed = 0
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            where = ""
            with _interrupt_in(base_reader, line) as ran:
                try:
                    reader.members()
                except _Interrupt as e:
                    where = _landed_on(e, base_reader)
            if ran[0] < line:
                break
            if not where or where == "try:":
                continue
            try:
                names = [member.name for member in reader.members()]
            except ArchiveyUsageError as e:
                if "listing its members" in str(e):
                    wrong.append(f"{where!r}: {e}")
                continue
            except BaseException as e:  # noqa: BLE001 - every other type is the fault
                wrong.append(f"{where!r}: {type(e).__name__}: {e}")
                continue
            if names != list(_LAYER_MEMBERS):
                wrong.append(f"{where!r}: listed {names}")
            listed += 1
    assert listed > 100, listed
    assert not wrong, wrong


def _list_with_a_waiter(
    raw: bytes,
    line: int,
    step: str = "complete_materialization",
    call: Callable[[Any], object] = lambda reader: reader.members(),
) -> tuple[list[object], bool, int]:
    """Run ``call`` (a listing) on a ``concurrent_operations=True`` reader while a
    second thread waits for that listing, and interrupt the ``line``-th line of the
    function ``step`` that ends it, or of what the condition's ``notify_all`` runs under
    it. Gives what the waiter ended with (the member names, an exception, or nothing
    when it never returned), whether it was seen waiting, and how many lines of the step
    ran."""
    reader = open_archive(
        io.BytesIO(raw), config=_NO_ACCELERATOR, concurrent_operations=True
    )
    impl = cast("Any", reader)
    ended: list[object] = []
    seen_waiting: list[bool] = []

    def wait_for_the_listing() -> None:
        try:
            ended.append([member.name for member in reader.members()])
        except BaseException as e:  # noqa: BLE001 - the test judges it
            ended.append(e)

    waiter = threading.Thread(target=wait_for_the_listing, daemon=True)
    drain = impl._drain_walk

    def drain_with_a_waiter() -> None:
        # Once: the waiter runs the reader's own drain if it lists the archive itself.
        impl._drain_walk = drain
        waiter.start()
        # Until the waiter sleeps on the listing: it holds nothing while it does.
        for _ in range(20_000):
            if impl._state._materialization_cv._waiters:
                seen_waiting.append(True)
                break
            threading.Event().wait(0.001)
        drain()

    impl._drain_walk = drain_with_a_waiter
    ran = [0]

    def each_line(frame: FrameType, event: str, arg: object) -> Any:
        name = frame.f_code.co_name
        if name in ("notify_all", "notify"):
            outer = frame.f_back
            while outer is not None and outer.f_code.co_name != step:
                outer = outer.f_back
            if outer is None:
                return each_line if event == "call" else None
        elif name != step:
            return each_line if event == "call" else None
        if event == "line":
            if _never_counted(frame.f_code.co_filename, frame.f_lineno):
                return each_line
            ran[0] += 1
            if ran[0] == line:
                raise _Interrupt
        return each_line

    with _tracing(each_line, ran, line):
        try:
            call(reader)
        except _Interrupt:
            pass
    waiter.join(20)
    if not waiter.is_alive():
        reader.close()
    return ended, bool(seen_waiting), ran[0]


@_in_its_own_thread
def test_an_interrupt_as_a_listing_completes_wakes_a_thread_that_waits_for_it() -> None:
    """On a ``concurrent_operations=True`` reader, a second thread that asks for the
    listing waits for the first one's. The state said "listed" before the waiters
    were told: an interrupt between the two left a state that no handler undoes and
    a waiter that nothing wakes. The store is now the last step, so an interrupt
    before it leaves a listing that failed, and the handler tells the waiters. The
    waiter then gets the members: the first thread's list, or one it makes itself."""
    raw = _layer_zip()
    wrong: list[str] = []
    for line in range(1, 50):
        ended, seen_waiting, ran = _list_with_a_waiter(raw, line)
        assert seen_waiting, f"line {line}: the second thread never waited"
        if ended != [list(_LAYER_MEMBERS)]:
            wrong.append(f"line {line}: the waiter ended with {ended!r}")
        if ran < line:
            break
    assert line > 2, "the listing never completed under the tracer"
    assert not wrong, wrong


@contextmanager
def _interrupt_in_function(name: str, line: int) -> Iterator[list[int]]:
    """Raise :class:`_Interrupt` before the ``line``-th line that runs inside this
    block in a function called ``name``; gives how many lines ran. A ``with`` line
    and a line that names a lock do not count, as in :func:`_interrupt_in`."""
    ran = [0]

    def each_line(frame: FrameType, event: str, arg: object) -> Any:
        if frame.f_code.co_name != name:
            return each_line if event == "call" else None
        if event == "line":
            if _never_counted(frame.f_code.co_filename, frame.f_lineno):
                return each_line
            ran[0] += 1
            if ran[0] == line:
                raise _Interrupt
        return each_line

    with _tracing(each_line, ran, line):
        yield ran


@_in_its_own_thread
def test_an_interrupt_as_a_listing_is_claimed_leaves_the_claim_free() -> None:
    """The first caller that asks for the listing claims it
    (``ReaderState.begin_materialization``), and the others wait for that caller or
    are refused. The claim was taken before the ``try`` whose handler gives it back,
    so an interrupt in between left it taken for good: on this thread every later
    listing was refused as a reader re-entered from a callback, and on a
    ``concurrent_operations=True`` reader another thread waited for a listing that
    nobody was making. The claim is now taken inside that ``try``, and it names its
    thread before the state says it is taken, so the handler gives back its own
    claim and never another thread's."""
    raw = _layer_zip()
    wrong: list[str] = []
    interrupts = 0
    for line in range(1, 100_000):
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            where = ""
            with _interrupt_in_function("begin_materialization", line) as ran:
                try:
                    reader.members()
                except _Interrupt as e:
                    where = _landed_on(e, reader_state)
            if ran[0] < line:
                break
            interrupts += 1
            state = cast("Any", reader)._state
            if state._materializing_thread is not None:
                wrong.append(f"{where!r}: the claim still names this thread")
            try:
                names = [m.name for m in reader.members()]
            except ArchiveyUsageError as e:
                wrong.append(f"{where!r}: the next listing was refused: {e}")
                continue
            if names != list(_LAYER_MEMBERS):
                wrong.append(f"{where!r}: the next listing gave {names!r}")
    assert interrupts > 3, interrupts
    assert not wrong, wrong


@_in_its_own_thread
def test_an_interrupt_as_listing_work_is_entered_leaves_no_count_or_scope() -> None:
    """Listing work the caller did not ask for by name (the directory read at open,
    link targets read to finish a listing) runs in a block that puts the listing's
    scope on the stack and turns the listing's decode count on. The block was a
    generator, and its ``finally`` runs only once the ``with`` has it. An interrupt
    as ``contextlib`` took the generator's first step back left the generator
    suspended with both still on, for as long as anything kept the traceback. The
    block now takes both back itself when its entry does not finish.

    The interrupt is raised as a C call made by the block's ``__enter__`` returns,
    where CPython checks for signals."""
    raw = _layer_zip()
    wrong: list[str] = []
    interrupts = 0
    for nth in range(1, 1000):
        seen = [0]

        def on_return(
            frame: FrameType,
            event: str,
            arg: object,
            seen: list[int] = seen,
            nth: int = nth,
        ) -> None:
            if event != "c_return" or frame.f_code.co_name != "__enter__":
                return
            owner = frame.f_locals.get("self")
            gen = getattr(owner, "gen", None)
            if gen is not None:
                if gen.gi_code.co_name != "_listing_work":
                    return
            elif type(owner).__name__ != "_ListingWork":
                return
            seen[0] += 1
            if seen[0] == nth:
                raise _Interrupt

        kept: list[BaseException] = []
        with open_archive(io.BytesIO(raw), config=_NO_ACCELERATOR) as reader:
            impl = cast("Any", reader)
            stack = impl._diagnostics_collector.scope_stack()
            sys.setprofile(on_return)
            try:
                reader.members()
            except _Interrupt as e:
                # Kept: the traceback holds the frames, and what they hold with them.
                kept.append(e)
            finally:
                sys.setprofile(None)
            if seen[0] < nth:
                break
            interrupts += 1
            if stack:
                wrong.append(f"call {nth}: a scope is left on the stack")
                stack.clear()
            decode = impl._listing_decode
            if decode is not None and decode._active():
                wrong.append(f"call {nth}: the listing's decode count is left on")
                decode.entered_by = None
    assert interrupts, "no interrupt landed as listing work was entered"
    assert not wrong, wrong


@_in_its_own_thread
@pytest.mark.parametrize("concurrent", [False, True], ids=["default", "concurrent"])
def test_an_interrupt_as_a_listing_claim_is_given_back_leaves_it_free(
    concurrent: bool,
) -> None:
    """A call that walks the archive without publishing the listing
    (``members_report_if_available()`` as the first call) gives its claim back on
    the normal way out. That give-back was one bare call, and it cleared the owner
    before the state: an interrupt inside it left the claim taken, and after the
    owner was cleared no later call could give it back. The next listing was then
    refused, or on a ``concurrent_operations=True`` reader waited for good. The
    give-back now clears the owner last, so it is safe to run twice, and the caller
    runs it once more after an interrupt."""
    raw = _layer_zip()
    wrong: list[str] = []
    interrupts = 0
    for line in range(1, 100):
        with open_archive(
            io.BytesIO(raw), config=_NO_ACCELERATOR, concurrent_operations=concurrent
        ) as reader:
            interrupted = False
            with _interrupt_in_function("fail_materialization", line) as ran:
                try:
                    reader.members_report_if_available()
                except _Interrupt:
                    interrupted = True
            if ran[0] < line:
                break
            if not interrupted:
                continue
            interrupts += 1
            ended: list[object] = []

            def list_it(reader: Any = reader, ended: list[object] = ended) -> None:
                try:
                    ended.append([m.name for m in reader.members()])
                except ArchiveyUsageError as e:
                    ended.append(e)

            # In a thread: on a concurrent reader a claim left taken makes it wait.
            other = threading.Thread(target=list_it, daemon=True)
            other.start()
            other.join(5)
            if other.is_alive():
                wrong.append(f"line {line}: the next listing waits")
                # Not closed: the close would wait for it too.
                cast(
                    "Any", reader
                )._state.cache_state = reader_state.CacheState.UNMATERIALIZED
                continue
            if ended != [list(_LAYER_MEMBERS)]:
                wrong.append(f"line {line}: the next listing ended with {ended!r}")
    assert interrupts > 2, interrupts
    assert not wrong, wrong


@_in_its_own_thread
def test_an_interrupt_as_a_listing_claim_is_given_back_wakes_a_waiting_thread() -> None:
    """As the test before, with a second thread that already waits for the listing
    when the claim is given back. The give-back stored the state before it told the
    waiters, so after an interrupt between the two its second try found nothing to
    give back and told nobody: the waiter slept until some other call listed the
    archive. The waiters are now told first, while the state still says the claim
    is taken, so the second try tells them again."""
    raw = _layer_zip()
    wrong: list[str] = []
    for line in range(1, 80):
        ended, seen_waiting, ran = _list_with_a_waiter(
            raw,
            line,
            step="fail_materialization",
            call=lambda reader: reader.members_report_if_available(),
        )
        assert seen_waiting, f"line {line}: the second thread never waited"
        if ended != [list(_LAYER_MEMBERS)]:
            # The first one ends the walk: a waiter left asleep costs its timeout.
            wrong.append(f"line {line}: the waiter ended with {ended!r}")
            break
        if ran < line:
            break
    assert wrong or line > 4, "the claim was never given back under the tracer"
    assert not wrong, wrong


def _three_member_zip(size: int = 50_000) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in ("a", "b", "c"):
            zf.writestr(name, random.Random(name).randbytes(size))
    return buf.getvalue()


@pytest.mark.parametrize("kind", ["remote object", "volume"])
def test_what_archivey_says_about_its_own_source_is_not_a_failed_read(
    kind: str, tmp_path: Path
) -> None:
    """A remote object that changed and a volume that got shorter: archivey finds both
    itself, below the source's reads. They keep the member's name, and
    ``verify_all()`` reports them instead of ending, unlike an error of the caller's
    own file object."""
    # Larger than a file object's buffer, 128 KiB on Python 3.15, so that the read
    # after the change goes to the file. The cut is inside "b".
    data, cut = _three_member_zip(400_000), 450_000
    config = ArchiveyConfig(max_read_through=0)
    source: Any
    if kind == "volume":
        half = len(data) // 2
        source = [tmp_path / "x.zip.001", tmp_path / "x.zip.002"]
        source[0].write_bytes(data[:half])
        source[1].write_bytes(data[half:])

        def change() -> None:
            source[0].write_bytes(data[:cut])

        expected: type[ArchiveyError] = TruncatedError
    else:
        fsspec = pytest.importorskip("fsspec")
        fs = fsspec.filesystem("memory")
        fs.pipe("/own-error/x.zip", data)
        source = fsspec.open("memory://own-error/x.zip")

        def change() -> None:
            fs.pipe("/own-error/x.zip", data[:cut])

        expected = SourceChangedError
    with open_archive(source, config=config) as ar:
        assert len(ar.members()) == 3
        change()
        with pytest.raises(expected) as caught:
            ar.read("b")
        assert caught.value.member_name == "b"
        assert not ar.verify_all().ok


def test_an_error_of_the_callers_source_names_the_member() -> None:
    """The caller gets its own error back, with the archive's format and the member
    written on it, whichever of the member's reads failed."""
    data = _three_member_zip()

    class _Source(io.BytesIO):
        fail_at: int | None = None

        def read(self, size: int | None = -1, /) -> bytes:
            if self.fail_at is not None and self.tell() + (size or 0) > self.fail_at:
                raise raised
            return super().read(size)

    for fail_at in (data.index(b"PK\x03\x04", 1), data.index(b"PK\x03\x04", 1) + 5000):
        raised = CorruptionError("the caller's")
        source = _Source(data)
        with open_archive(source) as ar:
            ar.members()
            source.fail_at = fail_at
            with pytest.raises(CorruptionError) as caught:
                ar.read("b")
        assert caught.value is raised
        assert raised.member_name == "b"
        assert raised.source_format == archivey.ArchiveFormat.ZIP


# Streams that hand on bytes from a buffer or a list of their own. The tests interrupt
# one read on each line of their module in turn.


class _GivesBack:
    """An LZH decompressor whose output is its input."""

    def __init__(self, method: str, size: int) -> None:
        self._waiting = b""
        self._left = size

    @property
    def eof(self) -> bool:
        return not self._left

    @property
    def needs_input(self) -> bool:
        return not self._waiting

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        data = self._waiting + data
        out, self._waiting = data[:max_length], data[max_length:]
        self._left -= len(out)
        return out

    def flush(self, max_length: int = -1) -> bytes:
        return self.decompress(b"", max_length)

    def close(self) -> None:
        pass


def _in_chunks(stream: BinaryIO, size: int) -> Iterator[bytes]:
    while chunk := stream.read(size):
        yield chunk


def _wrong_after_an_interrupt(
    module: ModuleType,
    opened: Callable[[], contextlib.AbstractContextManager[BinaryIO]],
    data: bytes,
    size: int,
) -> list[str]:
    """Read ``data`` in reads of ``size`` bytes, interrupt one on each line of
    ``module`` in turn, and read on: which lines lost bytes, or made sound data raise
    anything but a refusal (``ArchiveyUsageError``)."""
    wrong: list[str] = []
    for line in range(1, 100_000):
        got = bytearray()
        with opened() as stream:
            with _interrupt_in(module, line) as ran, contextlib.suppress(_Interrupt):
                for chunk in _in_chunks(stream, size):
                    got += chunk
            if ran[0] < line:
                break
            try:
                for chunk in _in_chunks(stream, size):
                    got += chunk
            except ArchiveyUsageError:
                right = data.startswith(got)
            except Exception as e:  # noqa: BLE001
                wrong.append(f"line {line}: {type(e).__name__}: {e}")
                continue
            else:
                right = got == data
            if not right:
                wrong.append(f"line {line}: other bytes, {len(got)} of {len(data)}")
    assert line > 5, "the call never ran the module"
    return wrong


@_in_its_own_thread
def test_an_interrupt_in_a_block_stream_loses_no_bytes() -> None:
    data = _LAYER_DATA[:1000]
    wrong = _wrong_after_an_interrupt(
        blocks,
        lambda: contextlib.closing(
            blocks.BlockStream(len(data), 64, lambda i: data[i * 64 : (i + 1) * 64])
        ),
        data,
        100,
    )
    assert not wrong, wrong


@_in_its_own_thread
@requires("archivey_disk_images")
def test_an_interrupt_in_a_squashfs_read_loses_no_bytes() -> None:
    from archivey_disk_images import squashfs

    with open_archive(_FIXTURES / "squashfs/gzip.sqfs") as reader:
        data = reader.read("dir/blocks.bin")

        @contextmanager
        def opened() -> Iterator[BinaryIO]:
            with reader.open("dir/blocks.bin") as stream:
                yield stream

        wrong = _wrong_after_an_interrupt(squashfs, opened, data, 3000)
    assert not wrong, wrong


@_in_its_own_thread
@requires("archivey_legacy_formats")
def test_an_interrupt_in_an_lzh_read_loses_no_bytes() -> None:
    from archivey_legacy_formats import lzh_decoder

    data = _LAYER_DATA[:1000]
    wrong = _wrong_after_an_interrupt(
        lzh_decoder,
        lambda: lzh_decoder.LzhStream(
            io.BytesIO(data), "-lh5-", len(data), cast(Any, _GivesBack)
        ),
        data,
        300,
    )
    assert not wrong, wrong


@_in_its_own_thread
@requires("archivey_legacy_formats")
def test_an_interrupt_in_an_arj_read_loses_no_bytes() -> None:
    from archivey_legacy_formats import arj

    with open_archive(_FIXTURES / "external/arj_310/method1.arj") as reader:
        data = reader.read("words.txt")

        @contextmanager
        def opened() -> Iterator[BinaryIO]:
            with reader.open("words.txt") as stream:
                yield stream

        wrong = _wrong_after_an_interrupt(arj, opened, data, 5000)
    assert not wrong, wrong


@_in_its_own_thread
@requires("archivey_legacy_formats")
def test_an_interrupt_in_a_zoo_lzw_read_loses_no_bytes() -> None:
    from archivey_legacy_formats import lzh_decoder, zoo_lzw_decoder

    data = b"abcdefghijklmnopqrstuvwxyz"
    codes = [256, *data, 257]  # 9 bits each: a clear, the bytes, the end
    raw = sum(code << 9 * i for i, code in enumerate(codes)).to_bytes(32, "little")
    wrong = _wrong_after_an_interrupt(
        zoo_lzw_decoder,
        lambda: lzh_decoder.LzhStream(
            io.BytesIO(raw), "zoo_lzw", len(data), lzh_decoder.decompressor
        ),
        data,
        7,
    )
    assert not wrong, wrong


@requires("archivey_legacy_formats")
def test_an_lzh_read_goes_on_after_the_callers_source_raised_an_interrupt() -> None:
    """A read of the source that raised took nothing from the decoder."""
    from archivey_legacy_formats import lzh_decoder

    class Source(io.BytesIO):
        armed = False

        def read(self, n: int | None = -1, /) -> bytes:
            data = super().read(n)
            if self.armed and data:
                self.armed = False
                raise KeyboardInterrupt
            return data

    data = random.Random(7).randbytes(200_000)
    source = Source(data)
    stream = lzh_decoder.LzhStream(source, "-lh5-", len(data), cast(Any, _GivesBack))
    got = stream.read(10)
    source.armed = True
    with pytest.raises(KeyboardInterrupt):
        while True:
            got += stream.read(30_000)
    got += b"".join(_in_chunks(stream, 30_000))
    assert got == data


@requires("archivey_legacy_formats")
def test_a_retry_after_a_failed_source_read_still_doubts_the_arj_password() -> None:
    """``EncryptionError`` for a wrong password, not ``CorruptionError``, also when an
    earlier read of the archive's file failed."""

    class FailsOnce(io.BytesIO):
        armed = False

        def read(self, n: int | None = -1, /) -> bytes:
            if self.armed:
                self.armed = False
                raise OSError("once")
            return super().read(n)

    source = FailsOnce((_FIXTURES / "external/arj_310/garbled_m1.arj").read_bytes())
    with open_archive(source, password="wrong") as reader:
        reader.members()
        with pytest.raises(EncryptionError):
            reader.read("words.txt")
        with reader.open("words.txt") as stream:
            source.armed = True
            with pytest.raises(OSError, match="once"):
                stream.read(100)
            with pytest.raises(EncryptionError):
                stream.read()


# A large read of blocks that decode on their own.


def _damaged_blocks(error: Exception) -> tuple[BinaryIO, bytes]:
    data = _LAYER_DATA[:1000]

    def read_block(index: int) -> bytes:
        if index == 5:
            raise error
        return data[index * 100 : (index + 1) * 100]

    return blocks.BlockStream(len(data), 100, read_block), data


def _failed_source_read() -> OSError:
    error = OSError("the source")
    mark_source_read(error)
    return error


@pytest.mark.parametrize("size", [30, 100, 450, 1000, 5000])
def test_a_sized_read_returns_the_blocks_before_a_damaged_one(size: int) -> None:
    stream, data = _damaged_blocks(CorruptionError("block 5"))
    got = b""
    with pytest.raises(CorruptionError, match="block 5"):
        while True:
            got += stream.read(size)
    assert got == data[:500]
    with pytest.raises(CorruptionError, match="block 5"):
        stream.read(size)
    stream.seek(600)
    assert stream.read(400) == data[600:]


def test_a_whole_read_of_blocks_raises_at_a_damaged_one() -> None:
    stream, data = _damaged_blocks(CorruptionError("block 5"))
    with pytest.raises(CorruptionError, match="block 5"):
        stream.read()
    assert stream.tell() == 0
    assert stream.read(1000) == data[:500]


@pytest.mark.parametrize(
    "error",
    [
        ArchiveyUsageError("no"),
        MemoryError(),
        BlockingIOError(),
        _failed_source_read(),
    ],
    ids=repr,
)
def test_a_sized_read_of_blocks_tells_an_error_that_is_not_damage_at_once(
    error: Exception,
) -> None:
    stream, _ = _damaged_blocks(error)
    with pytest.raises(type(error)):
        stream.read(1000)
    assert stream.tell() == 0


class _OneFailedSeek(io.BytesIO):
    """Raises at the next seek to ``at``, once."""

    at: int | None = None

    def seek(self, offset: int, whence: int = 0) -> int:
        if (offset, whence) == (self.at, 0):
            self.at = None
            raise OSError("once")
        return super().seek(offset, whence)


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(lzma.compress, id="xz"),
        pytest.param(lambda data: make_multi_member_lzip([data]), id="lzip"),
    ],
)
def test_trailing_data_is_reported_at_its_place_after_a_failed_seek(
    compress: Callable[[bytes], bytes],
) -> None:
    # The first read feeds the rest of the stream and some of what follows it. The scan
    # for the size then leaves the source elsewhere, and no later read feeds anything.
    # The stream is larger than the buffer over the source (128 KiB since Python 3.15),
    # so that the seek back reaches the source.
    data = random.Random(1).randbytes(300_000)
    blob = compress(data)
    source = _OneFailedSeek(blob + b"other" * 100_000)
    told: list[Any] = []
    with open_stream(
        source,
        seekable=True,
        config=ArchiveyConfig(use_rapidgzip="off"),
        on_diagnostic=lambda diagnostic: told.append(diagnostic.context),
    ) as stream:
        assert stream.read(len(data) - 10) == data[:-10]
        step = decompressor_stream.FEED_SLICE
        source.at = (len(blob) // step + 1) * step
        with pytest.raises(OSError, match="once"):
            stream.seek(0, io.SEEK_END)
        assert stream.read() == data[-10:]
    assert [context.observed_bytes for context in told] == [len(blob)]
