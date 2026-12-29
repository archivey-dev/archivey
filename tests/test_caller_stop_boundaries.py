"""A caller's callback stop reaches the caller as itself at every public entry point.

Inside archivey the stop travels wrapped in ``CallerStop``, which no ``except
Exception`` catches; the public call unwraps it (``internal/caller_stop.py``). A
public entry point that misses the unwrap shows a ``CallerStop`` to the caller, and a
row here fails. The stop is a ``CorruptionError``: the kind archivey's own recovery
would take for archive damage if it ever saw the stop as itself.
"""

from __future__ import annotations

import contextlib
import copy
import gzip
import io
import random
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, Literal, cast

import pytest

from archivey import (
    ArchiveReader,
    ArchiveyError,
    CorruptionError,
    Diagnostic,
    DiagnosticCode,
    ResourceLimitError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
    open_stream,
)
from archivey.internal.caller_stop import CallerStop, SourceFailure, public_boundary
from archivey.internal.extraction import ExtractionCoordinator
from archivey.internal.overrides import override
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.types import SourceProgress
from archivey.writing import create_archive

_BODY = bytes(range(256)) * 512  # 128 KiB: reading it takes source reads of its own


class _CallerStop(CorruptionError):
    """The caller's own exception: a ``CorruptionError`` it met elsewhere."""


def _zip() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.bin", _BODY)
        archive.writestr("b.bin", _BODY[::-1])
    return data.getvalue()


def _tar(*, duplicate: bool = False) -> bytes:
    data = io.BytesIO()
    names = ("a.bin", "a.bin") if duplicate else ("a.bin", "b.bin")
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = len(_BODY)
            archive.addfile(info, io.BytesIO(_BODY))
    return data.getvalue()


class _ChecksumStop(StreamChecksumError):
    """The caller's own exception: a ``StreamChecksumError`` it met elsewhere."""


class _ArmedStop:
    """``on_source_read`` that raises one stop on every report once armed."""

    def __init__(self) -> None:
        self.armed = False
        self.stop: Exception = _CallerStop("caller stop")

    def __call__(self, progress: SourceProgress) -> None:
        if self.armed:
            raise self.stop


def _read_all(reader: ArchiveReader, tmp: Path) -> Any:
    return [reader.read(m) for m in reader.members() if m.is_file]


def _open_read(reader: ArchiveReader, tmp: Path) -> Any:
    with reader.open("a.bin") as stream:
        return stream.read()


def _stream_members(reader: ArchiveReader, tmp: Path) -> Any:
    for _, stream in reader.stream_members():
        if stream is not None:
            stream.read()


def _extract_all(reader: ArchiveReader, tmp: Path) -> Any:
    return reader.extract_all(tmp / "out")


def _verify_all(reader: ArchiveReader, tmp: Path) -> Any:
    return reader.verify_all()


def _member_verify(reader: ArchiveReader, tmp: Path) -> Any:
    with reader.open("a.bin") as stream:
        return stream.verify()


_READER_CALLS: dict[str, Callable[[ArchiveReader, Path], Any]] = {
    "read": _read_all,
    "open-read": _open_read,
    "stream_members": _stream_members,
    "extract_all": _extract_all,
    "verify_all": _verify_all,
    "stream.verify": _member_verify,
}

_ARCHIVES = {"zip": _zip, "tar": _tar}


@pytest.mark.parametrize("call", sorted(_READER_CALLS))
@pytest.mark.parametrize("archive", sorted(_ARCHIVES))
def test_a_source_read_stop_reaches_each_reader_call_as_itself(
    tmp_path: Path, archive: str, call: str
) -> None:
    on_source_read = _ArmedStop()
    with open_archive(
        io.BytesIO(_ARCHIVES[archive]()),
        on_source_read=on_source_read,
        source_read_step=0,
        seekable_members=True,
    ) as reader:
        reader.members()
        on_source_read.armed = True
        with pytest.raises(_CallerStop) as caught:
            _READER_CALLS[call](reader, tmp_path)
    assert caught.value is on_source_read.stop
    assert not isinstance(caught.value.__context__, CallerStop)


def test_a_source_read_stop_reaches_open_archive_as_itself() -> None:
    on_source_read = _ArmedStop()
    on_source_read.armed = True
    with pytest.raises(_CallerStop) as caught:
        open_archive(io.BytesIO(_zip()), on_source_read=on_source_read)
    assert caught.value is on_source_read.stop


def test_a_source_read_stop_reaches_a_streaming_pass_as_itself() -> None:
    on_source_read = _ArmedStop()
    with (
        open_archive(
            io.BytesIO(_tar()),
            streaming=True,
            on_source_read=on_source_read,
            source_read_step=0,
        ) as reader,
        pytest.raises(_CallerStop) as caught,
    ):
        for _, stream in reader.stream_members():
            on_source_read.armed = True
            if stream is not None:
                stream.read()
    assert caught.value is on_source_read.stop


def test_a_source_read_stop_reaches_open_stream_as_itself() -> None:
    on_source_read = _ArmedStop()
    with open_stream(
        io.BytesIO(gzip.compress(_BODY * 8)),
        on_source_read=on_source_read,
        source_read_step=0,
    ) as stream:
        on_source_read.armed = True
        with pytest.raises(_CallerStop) as caught:
            stream.read()
    assert caught.value is on_source_read.stop


def _stop_on(code: DiagnosticCode) -> tuple[Callable[[Any], None], _CallerStop]:
    stop = _CallerStop("caller stop")

    def on_diagnostic(diagnostic: Any) -> None:
        if diagnostic.code is code:
            raise stop

    return on_diagnostic, stop


def test_a_diagnostic_stop_reaches_detect_format_as_itself(tmp_path: Path) -> None:
    path = tmp_path / "really-a-tar.zip"
    path.write_bytes(_tar())
    on_diagnostic, stop = _stop_on(DiagnosticCode.FORMAT_EXTENSION_CONFLICT)
    with pytest.raises(_CallerStop) as caught:
        detect_format(path, on_diagnostic=on_diagnostic)
    assert caught.value is stop


def test_a_diagnostic_stop_reaches_the_members_iterator_as_itself() -> None:
    on_diagnostic, stop = _stop_on(DiagnosticCode.MEMBER_NAME_DUPLICATE)
    with (
        open_archive(
            io.BytesIO(_tar(duplicate=True)),
            streaming=True,
            on_diagnostic=on_diagnostic,
        ) as reader,
        pytest.raises(_CallerStop) as caught,
    ):
        for _ in reader.stream_members():
            pass
    assert caught.value is stop


def test_a_diagnostic_stop_reaches_the_fsspec_file_system_as_itself() -> None:
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    on_diagnostic, stop = _stop_on(DiagnosticCode.MEMBER_NAME_DUPLICATE)
    with pytest.raises(_CallerStop) as caught:
        fs = ArchiveyFileSystem(
            fo=io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
        )
        fs.ls("")
    assert caught.value is stop


def test_a_public_call_a_callback_makes_unwraps_for_the_callback() -> None:
    """A callback that opens an archive of its own and meets a stop there sees the
    stop as itself, not the carrier: counting starts again at the callback."""
    seen: list[BaseException] = []
    inner_stop = _ArmedStop()
    inner_stop.armed = True

    def on_diagnostic(diagnostic: Any) -> None:
        try:
            open_archive(io.BytesIO(_zip()), on_source_read=inner_stop)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assert
            seen.append(exc)

    with open_archive(
        io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
    ) as reader:
        reader.members()
    assert seen
    assert seen[0] is inner_stop.stop


def test_a_public_call_a_log_handler_makes_unwraps_for_the_handler() -> None:
    """Antigravity A4: a log handler on the ``archivey`` logger is caller code like
    ``on_diagnostic``; a public call it makes raises its own stop as itself."""
    import logging

    seen: list[BaseException] = []
    inner_stop = _ArmedStop()
    inner_stop.armed = True

    class Handler(logging.Handler):
        @override
        def emit(self, record: logging.LogRecord) -> None:
            if getattr(record, "diagnostic_code", None) is not (
                DiagnosticCode.MEMBER_NAME_DUPLICATE
            ):
                return
            try:
                open_archive(io.BytesIO(_zip()), on_source_read=inner_stop)
            except BaseException as exc:  # noqa: BLE001 - recorded for the assert
                seen.append(exc)

    logger = logging.getLogger("archivey")
    handler = Handler()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)  # a duplicate name is logged at INFO
    try:
        with open_archive(io.BytesIO(_tar(duplicate=True))) as reader:
            reader.members()
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    assert seen
    assert seen[0] is inner_stop.stop


def test_a_second_stop_in_a_cleanup_loop_is_noted_as_itself() -> None:
    """Antigravity A5: when several cleanup steps stop, the note for the second
    names the caller's exception, not the carrier."""
    from archivey.internal.caller_stop import raise_collected

    first, second = _CallerStop("first"), _CallerStop("second")
    with pytest.raises(CallerStop) as caught:
        raise_collected([CallerStop(first), CallerStop(second)], "closing failed")
    assert caught.value.error is first
    notes = "\n".join(first.__notes__)
    assert "_CallerStop: second" in notes
    assert "CallerStop:" not in notes.replace("_CallerStop:", "")


def _zip_with_bad_crc_first() -> bytes:
    import os
    import struct

    body = os.urandom(1 << 20)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.bin", body)
        archive.writestr("b.bin", body[::-1])
    raw = bytearray(data.getvalue())
    crc = zipfile.ZipFile(io.BytesIO(bytes(raw))).getinfo("a.bin").CRC
    packed, bad = struct.pack("<I", crc), struct.pack("<I", crc ^ 1)
    raw[:] = raw.replace(packed, bad)  # the local header and the directory entry
    return bytes(raw)


@pytest.mark.parametrize("streaming", [False, True])
def test_a_stop_during_keep_partial_still_names_the_partial_files(
    tmp_path: Path, streaming: bool
) -> None:
    """Opus round 5 K8: a stop that ends ``extract_all(on_problem="keep_partial")``
    carries the note naming the partial files it left, as any other error does."""
    dest = tmp_path / "out"
    stop = _CallerStop("caller stop")

    def on_source_read(progress: SourceProgress) -> None:
        if (dest / "a.bin").exists():
            raise stop

    with (
        open_archive(
            io.BytesIO(_zip_with_bad_crc_first()),
            streaming=streaming,
            on_source_read=on_source_read,
            source_read_step=0,
        ) as reader,
        pytest.raises(_CallerStop) as caught,
    ):
        reader.extract_all(dest, on_problem="keep_partial")
    assert caught.value is stop
    assert (dest / "a.bin").exists()
    notes = getattr(caught.value, "__notes__", [])
    assert any("a.bin" in note for note in notes), notes


def test_a_retried_streaming_listing_after_a_stop_raises_the_stop_again() -> None:
    """Opus round 5 K9, then proof pass P9: a listing retried after a stop raises the
    caller's stop again, never an error naming or chained from the carrier."""
    on_diagnostic, stop = _stop_on(DiagnosticCode.MEMBER_NAME_DUPLICATE)
    with open_archive(
        io.BytesIO(_tar(duplicate=True)), streaming=True, on_diagnostic=on_diagnostic
    ) as reader:
        with pytest.raises(_CallerStop):
            list(reader.members_report().members)
        with pytest.raises(_CallerStop) as caught:
            reader.members_report()
    assert caught.value is stop


@pytest.mark.parametrize("streaming", [False, True])
def test_a_lazy_member_open_a_stop_ended_raises_the_stop_again(
    streaming: bool,
) -> None:
    """Proof pass P4: a lazy member open that a stop ended raises the caller's stop
    again on a retry, not a usage error naming an interruption by the carrier."""
    on_source_read = _ArmedStop()
    with open_archive(
        io.BytesIO(_zip()),
        streaming=streaming,
        on_source_read=on_source_read,
        source_read_step=0,
    ) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            on_source_read.armed = True
            with pytest.raises(_CallerStop) as first:
                stream.read(10)
            on_source_read.armed = False
            with pytest.raises(_CallerStop) as again:
                stream.read(10)
            break
    assert first.value is on_source_read.stop
    assert again.value is on_source_read.stop


def test_a_consuming_verify_a_stop_ended_raises_the_stop_again() -> None:
    """Proof pass P5: a consuming ``verify()`` that a stop ended keeps the stop, so a
    second ``verify()`` raises it again rather than naming an interruption."""
    import os

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name in ("a.bin", "b.bin"):
            body = os.urandom(4 << 20)
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
    on_source_read = _ArmedStop()
    with open_archive(
        io.BytesIO(data.getvalue()),
        streaming=True,
        on_source_read=on_source_read,
        source_read_step=0,
    ) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            stream.read(1)
            on_source_read.armed = True
            with pytest.raises(_CallerStop):
                stream.verify()
            on_source_read.armed = False
            with pytest.raises(_CallerStop) as again:
                stream.verify()
            break
    assert again.value is on_source_read.stop


def test_a_diagnostic_stop_in_a_read_holds_for_every_later_read() -> None:
    """Proof pass P6: a diagnostic stop that ends a read raises again on every later
    read of that stream, as an ``on_source_read`` stop does. The gatherers below drop
    the read's bytes on a stop, so a later read that returned ``b""`` would hand the
    caller an empty stream for a member that has data."""
    import random

    body = random.Random(2).randbytes(5 << 20)
    on_diagnostic, stop = _stop_on(DiagnosticCode.ARCHIVE_TRAILING_DATA)
    with open_stream(
        io.BytesIO(gzip.compress(body, 1) + b"JUNKJUNK" * 10),
        on_diagnostic=on_diagnostic,
    ) as stream:
        with pytest.raises(_CallerStop):
            stream.read()
        for _ in range(2):
            with pytest.raises(_CallerStop) as again:
                stream.read()
            assert again.value is stop


def _opens_a_stopping_archive(seen: list[BaseException]) -> None:
    """Caller code that opens an archive of its own whose callback stops, and catches
    the stop."""
    on_diagnostic, stop = _stop_on(DiagnosticCode.MEMBER_NAME_DUPLICATE)
    try:
        with open_archive(
            io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
        ) as inner:
            inner.members()
    except BaseException as exc:
        seen.append(exc)
        if not isinstance(exc, _CallerStop):
            raise
    assert seen and seen[-1] is stop


@pytest.mark.parametrize("call", ["stream_members", "extract_all"])
def test_a_public_call_a_members_predicate_makes_unwraps_for_it(
    tmp_path: Path, call: str
) -> None:
    """Proof pass P7: a ``members=`` predicate is caller code; a public call it makes
    raises the predicate's own stop as itself, so its ``except`` catches it."""
    seen: list[BaseException] = []

    def predicate(member: Any) -> bool:
        _opens_a_stopping_archive(seen)
        return True

    with open_archive(io.BytesIO(_zip())) as reader:
        if call == "stream_members":
            for _ in reader.stream_members(predicate):
                pass
        else:
            reader.extract_all(tmp_path / "out", members=predicate)
    assert seen and all(isinstance(exc, _CallerStop) for exc in seen)


def test_a_public_call_a_members_iterable_makes_unwraps_for_it(tmp_path: Path) -> None:
    """Proof pass P7: the caller's iterable of names is caller code too."""
    seen: list[BaseException] = []

    def names() -> Any:
        _opens_a_stopping_archive(seen)
        yield "a.bin"

    with open_archive(io.BytesIO(_zip())) as reader:
        reader.extract_all(tmp_path / "out", members=names())
    assert seen and isinstance(seen[0], _CallerStop)


def _tar_with_trailing_junk() -> bytes:
    return _tar() + b"\x01junk" * 320


@pytest.mark.parametrize("streaming", [False, True])
def test_a_listing_stop_holds_for_every_later_listing(streaming: bool) -> None:
    """Proof pass P9: a stop that ends a listing raises again on every later call
    that lists, in random access as in streaming, so a retry cannot pass the policy
    the stop enforced (the logged diagnostic is not delivered twice)."""
    on_diagnostic, stop = _stop_on(DiagnosticCode.ARCHIVE_TRAILING_DATA)
    with open_archive(
        io.BytesIO(_tar_with_trailing_junk()),
        streaming=streaming,
        on_diagnostic=on_diagnostic,
    ) as reader:
        for _ in range(3):
            with pytest.raises(_CallerStop) as caught:
                reader.members_report()
            assert caught.value is stop


def test_a_public_call_a_callers_source_makes_unwraps_for_it() -> None:
    """Proof pass P8: a caller's source object is caller code too. Its own public
    call raises its own stop as itself, so its ``except CorruptionError`` catches it,
    whether the caller or archivey called the source."""
    on_diagnostic, stop = _stop_on(DiagnosticCode.ARCHIVE_TRAILING_DATA)
    seen: list[BaseException] = []
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("x.txt", b"x" * 100)
    outer_bytes = gzip.compress(inner.getvalue()) + b"JUNKJUNK" * 10

    class Wrapper(io.RawIOBase):
        def __init__(self, stream: Any) -> None:
            self.stream = stream

        @override
        def readable(self) -> bool:
            return True

        @override
        def readinto(self, b: Any) -> int:
            try:
                data = self.stream.read(len(b))
            except BaseException as exc:
                seen.append(exc)
                if isinstance(exc, CorruptionError):
                    return 0
                raise
            b[: len(data)] = data
            return len(data)

    with open_stream(io.BytesIO(outer_bytes), on_diagnostic=on_diagnostic) as outer:
        source = io.BufferedReader(Wrapper(outer))
        # The wrapper turns the stop into the end of its input, so the inner archive
        # is cut short: its own verdict on that (no format, or a cut ZIP) is expected.
        with (
            contextlib.suppress(ArchiveyError),
            open_archive(source, pipe=True) as reader,
        ):
            for _, stream in reader.stream_members():
                if stream is not None:
                    stream.read()
    assert seen and seen[0] is stop


class _Forwarding(io.RawIOBase):
    """A caller's own source object: forwards every read to ``stream`` and lets
    whatever it raises pass, as most wrappers do."""

    def __init__(self, stream: Any) -> None:
        self.stream = stream

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: Any) -> int:
        data = self.stream.read(len(b))
        b[: len(data)] = data
        return len(data)


@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "caller_wrapper"])
def test_a_stop_through_a_callers_wrapper_into_another_reader_stays_a_stop(
    wrapped: bool,
) -> None:
    """A stop out of stream A, read by reader B through a source object of the
    caller's that lets it pass, reaches B's caller as itself. A's public read unwraps
    it for the wrapper (caller code), so B meets it as a plain exception from its
    source: B must carry it again, not take a ``StreamChecksumError`` stop for its
    own checksum failure."""
    stop = _ChecksumStop("caller stop")

    def on_trailing(diagnostic: Any) -> None:
        if diagnostic.code is DiagnosticCode.ARCHIVE_TRAILING_DATA:
            raise stop

    outer_bytes = gzip.compress(_tar()) + b"JUNKJUNK" * 10

    with open_stream(io.BytesIO(outer_bytes), on_diagnostic=on_trailing) as member:
        source: Any = _Forwarding(member) if wrapped else member
        with (
            pytest.raises(StreamChecksumError) as caught,
            open_archive(source, pipe=True) as b,
        ):
            b.verify_all()
    assert caught.value is stop


class _RaisingSource(io.RawIOBase):
    """A caller's source object that lets a stop out of another archive pass on
    every read and seek: the exception it raises carries the caller-stop mark."""

    def __init__(self, stop: Exception, *, seekable: bool) -> None:
        self.stop = stop
        self._seekable = seekable

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return self._seekable

    @override
    def readinto(self, b: Any) -> int:
        raise self.stop

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        if offset == 0 and whence == 0:
            return 0  # the probes at construction
        raise self.stop

    @override
    def tell(self) -> int:
        return 0


@pytest.mark.parametrize(
    ("seekable", "call"),
    [
        pytest.param(True, lambda s: s.read(10), id="read"),
        pytest.param(True, lambda s: s.read(), id="read_all"),
        pytest.param(True, lambda s: s.readinto(bytearray(10)), id="readinto"),
        pytest.param(True, lambda s: s.seek(5), id="seek"),
        pytest.param(False, lambda s: s.peek(10), id="peek"),
        pytest.param(False, lambda s: s.peek_arrived(10), id="peek_arrived"),
        pytest.param(False, lambda s: s.read_arrived(10), id="read_arrived"),
    ],
)
def test_the_source_carries_again_a_stop_its_caller_object_lets_pass(
    seekable: bool, call: Callable[[Any], Any]
) -> None:
    """Each read and seek of the source carries a marked exception from the caller's
    object in a new ``CallerStop``, so the reader above it does not take it for
    damage (one row per guarded method). Any other ``ArchiveyError`` goes in a
    ``SourceFailure``, unless archivey raised it."""
    from archivey.internal.source import ArchiveSource
    from archivey.internal.streams.callers_source import mark_diagnostic_delivery

    stop = _CallerStop("caller stop")
    mark_diagnostic_delivery(stop)
    source = ArchiveSource.for_stream(
        cast("BinaryIO", _RaisingSource(stop, seekable=seekable))
    )
    with pytest.raises(CallerStop) as caught:
        call(source)
    assert caught.value.error is stop

    plain = _CallerStop("source damage")
    source = ArchiveSource.for_stream(
        cast("BinaryIO", _RaisingSource(plain, seekable=seekable))
    )
    with pytest.raises(SourceFailure) as failed:
        call(source)
    assert failed.value.error is plain

    # An error that archivey raised, let pass by the caller's object, is a verdict.
    @public_boundary
    def archivey_raises() -> None:
        raise plain

    with pytest.raises(_CallerStop):
        archivey_raises()
    source = ArchiveSource.for_stream(
        cast("BinaryIO", _RaisingSource(plain, seekable=seekable))
    )
    with pytest.raises(_CallerStop) as raised:
        call(source)
    assert raised.value is plain


def test_a_source_failure_copies_with_what_it_carries() -> None:
    """A decoder that keeps the error raises a copy of it later (``KeptError``)."""
    error = _CallerStop("source damage")
    again = copy.copy(SourceFailure(error))
    assert again.error is error
    assert str(again) == "source damage"


# Under PyPy the source fills a buffer with the caller's ``read``, never its
# ``readinto`` (``source._readinto_or_stall``), so the guarded call is not made.
_READINTO_NOT_CALLED_UNDER_PYPY = pytest.mark.skipif(
    sys.implementation.name == "pypy",
    reason="PyPy: ArchiveSource does not call the caller's readinto",
)


class _OneShotStop(io.BufferedIOBase):
    """A caller's buffered source object that lets one marked stop pass from the
    named method, then serves ``data``. Records each call, so a fallback read after
    the stop shows."""

    def __init__(self, stop: Exception, method: str, data: bytes = b"") -> None:
        self.stop: Exception | None = stop
        self.method = method
        self.calls: list[str] = []
        self._data = io.BytesIO(data)

    def _maybe_stop(self, name: str) -> None:
        self.calls.append(name)
        if name == self.method and self.stop is not None:
            stop, self.stop = self.stop, None
            raise stop

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return False

    @override
    def read(self, size: int | None = -1) -> bytes:
        self._maybe_stop("read")
        return self._data.read(size)

    @override
    def read1(self, size: int = -1) -> bytes:
        self._maybe_stop("read1")
        return self._data.read1(size)

    @override
    def readinto(self, b: Any) -> int:
        self._maybe_stop("readinto")
        return self._data.readinto(b)


@pytest.mark.parametrize(
    ("error", "method", "call"),
    [
        pytest.param(
            NotImplementedError,
            "readinto",
            lambda s: s.readinto(bytearray(10)),
            id="readinto-NotImplementedError",
            marks=_READINTO_NOT_CALLED_UNDER_PYPY,
        ),
        pytest.param(
            io.UnsupportedOperation,
            "readinto",
            lambda s: s.readinto(bytearray(10)),
            id="readinto-UnsupportedOperation",
            marks=_READINTO_NOT_CALLED_UNDER_PYPY,
        ),
        pytest.param(
            io.UnsupportedOperation,
            "read1",
            lambda s: s.read_arrived(10),
            id="read_arrived-UnsupportedOperation",
        ),
        pytest.param(
            io.UnsupportedOperation,
            "read1",
            lambda s: s.peek_arrived(10),
            id="peek_arrived-UnsupportedOperation",
        ),
    ],
)
def test_a_stop_of_a_refusal_type_is_not_taken_for_a_missing_method(
    error: type[Exception], method: str, call: Callable[[Any], Any]
) -> None:
    """A marked stop whose type also means "no such method" (``NotImplementedError``
    from ``readinto``, ``io.UnsupportedOperation`` from ``readinto`` or ``read1``)
    reaches the caller as a stop, with no fallback read of the caller's object."""
    from archivey.internal.source import ArchiveSource
    from archivey.internal.streams.callers_source import mark_diagnostic_delivery

    stop = error("caller stop")
    mark_diagnostic_delivery(stop)
    caller = _OneShotStop(stop, method, data=b"0123456789")
    source = ArchiveSource.for_stream(cast("BinaryIO", caller))
    with pytest.raises(CallerStop) as caught:
        call(source)
    assert caught.value.error is stop
    assert caller.calls == [method]


class _StopOnSecondRead(io.RawIOBase):
    """A caller's seekable source object over ``data`` that lets a marked stop pass
    on its second read."""

    def __init__(self, data: bytes, stop: Exception) -> None:
        self._data = io.BytesIO(data)
        self.stop = stop
        self.reads = 0

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def seek(self, offset: int, whence: int = 0) -> int:
        return self._data.seek(offset, whence)

    @override
    def tell(self) -> int:
        return self._data.tell()

    @override
    def readinto(self, b: Any) -> int:
        self.reads += 1
        if self.reads == 2:
            raise self.stop
        return self._data.readinto(b)


@pytest.mark.parametrize(
    "error",
    [ResourceLimitError, UnsupportedFeatureError, MemoryError],
    ids=lambda e: e.__name__,
)
def test_detect_format_raises_a_stop_its_probes_would_take_for_cant_tell(
    error: type[Exception],
) -> None:
    """``detect_format`` of a caller's stream raises a marked stop out of the
    inner-container probe's read as itself, not as the probe's "can't tell" (the
    answer GZ). The stream is not wrapped in an ``ArchiveSource`` there, so the
    probe's own arms must carry it."""
    from archivey.internal.streams.callers_source import mark_diagnostic_delivery

    # Incompressible, so the gzip outgrows detection's first read and the probe
    # reads the stream again.
    payload = random.Random(0).randbytes(300_000)
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w") as tf:
        info = tarfile.TarInfo("a.bin")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    stop = error("caller stop")
    mark_diagnostic_delivery(stop)
    with pytest.raises(error) as caught:
        detect_format(
            cast("BinaryIO", _StopOnSecondRead(gzip.compress(tar.getvalue()), stop))
        )
    assert caught.value is stop


class _OSErrorStop(TimeoutError):
    """The caller's own exception: an ``OSError``, which fsspec's ``walk`` omits."""


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda fs: fs.isfile("a.bin"), id="isfile"),
        pytest.param(lambda fs: fs.exists("a.bin"), id="exists"),
        pytest.param(lambda fs: fs.lexists("a.bin"), id="lexists"),
        pytest.param(lambda fs: fs.isdir("a.bin"), id="isdir"),
        pytest.param(lambda fs: list(fs.walk("")), id="walk"),
        pytest.param(lambda fs: fs.find(""), id="find"),
        pytest.param(lambda fs: fs.du(""), id="du"),
        pytest.param(lambda fs: fs.glob("*.bin"), id="glob"),
        pytest.param(lambda fs: fs.cat(["a.bin"], on_error="omit"), id="cat_omit"),
    ],
)
@pytest.mark.parametrize("error", [_CallerStop, _OSErrorStop])
def test_a_diagnostic_stop_reaches_each_inherited_fsspec_call_as_itself(
    call: Callable[[Any], Any], error: type[Exception]
) -> None:
    """The names fsspec's own base class defines (``exists``, ``walk``...) answer a
    stop as the caller's exception too, though fsspec turns an exception into
    False or an omitted path there."""
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    stop = error("caller stop")

    def on_diagnostic(diagnostic: Any) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
            raise stop

    fs = ArchiveyFileSystem(
        fo=io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
    )
    with pytest.raises(error) as caught:
        call(fs)
    assert caught.value is stop


def test_no_inherited_fsspec_method_catches_every_exception() -> None:
    """A base method with a bare ``except:`` or ``except BaseException`` catches the
    carrier inside its own boundary and turns the caller's stop into an answer, so
    ``ArchiveyFileSystem`` overrides each one (``exists``; ``isfile`` on fsspec
    before 2026.9). A new fsspec release adding one fails here."""
    pytest.importorskip("fsspec")
    import ast
    import inspect
    import textwrap

    from archivey.fsspec import ArchiveyFileSystem

    catching_all = []
    for name, value in vars(ArchiveyFileSystem).items():
        base = getattr(value, "__wrapped__", None)
        if base is None or base.__module__.startswith("archivey"):
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(base)))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and (
                node.type is None
                or (isinstance(node.type, ast.Name) and node.type.id == "BaseException")
            ):
                catching_all.append(name)
    assert catching_all == []


class _MissingLikeStop(FileNotFoundError):
    """The caller's own exception: a ``FileNotFoundError``, which fsspec's mapper turns
    into a missing key."""


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda m: m["a.bin"], id="getitem"),
        pytest.param(lambda m: m.get("a.bin"), id="get"),
        pytest.param(lambda m: m.pop("a.bin", None), id="pop"),
        pytest.param(lambda m: m.getitems(["a.bin"]), id="getitems"),
        pytest.param(lambda m: "a.bin" in m, id="contains"),
        pytest.param(lambda m: list(m), id="iter"),
        pytest.param(len, id="len"),
        pytest.param(lambda m: list(m.values()), id="values"),
        pytest.param(lambda m: list(m.items()), id="items"),
    ],
)
@pytest.mark.parametrize("error", [_CallerStop, _MissingLikeStop])
def test_a_diagnostic_stop_reaches_each_fsspec_mapper_call_as_itself(
    call: Callable[[Any], Any], error: type[Exception]
) -> None:
    """``get_mapper()`` answers a stop as the caller's exception: fsspec's mapper turns
    a ``FileNotFoundError`` from the file system into a missing key (``KeyError``, or
    the default of ``get`` and ``pop``)."""
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    stop = error("caller stop")

    def on_diagnostic(diagnostic: Any) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
            raise stop

    fs = ArchiveyFileSystem(
        fo=io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
    )
    mapper = fs.get_mapper()
    with pytest.raises(error) as caught:
        call(mapper)
    assert caught.value is stop


class _KeyErrorStop(KeyError):
    """The caller's own exception: a ``KeyError``, which a mapping's views take for a
    missing key."""


def test_a_key_error_stop_reaches_items_view_membership_as_itself() -> None:
    """``(key, value) in mapper.items()`` raises a ``KeyError`` stop as itself: the
    view's ``__contains__`` runs after ``items()`` returned, and takes a ``KeyError``
    from the lookup for a missing key. A key an archive lacks still answers False."""
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    stop = _KeyErrorStop("caller stop")

    def on_diagnostic(diagnostic: Any) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_NAME_DUPLICATE:
            raise stop

    fs = ArchiveyFileSystem(
        fo=io.BytesIO(_tar(duplicate=True)), on_diagnostic=on_diagnostic
    )
    mapper = fs.get_mapper()
    with pytest.raises(_KeyErrorStop) as caught:
        ("a.bin", b"x") in mapper.items()  # noqa: B015 - the membership test raises
    assert caught.value is stop
    plain = ArchiveyFileSystem(fo=io.BytesIO(_tar())).get_mapper()
    assert ("missing.bin", b"x") not in plain.items()


class _FailsToClose(io.BytesIO):
    """A caller's source that raises ``error`` for each read once it is set."""

    error: Exception | None = None

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        if self.error is not None:
            raise self.error
        return super().read(size)


def _reads_while_it_closes(reader: ArchiveReader, monkeypatch: Any) -> None:
    """Have the backend's close read the source, as a decoder that winds down can."""
    inner = cast("Any", reader)
    close = inner._close_archive

    def reads_then_closes() -> None:
        try:
            inner._source.seek(0)
            inner._source.read(1)
        finally:
            close()

    monkeypatch.setattr(inner, "_close_archive", reads_then_closes)


def test_a_source_error_in_a_group_is_the_callers_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two failures of one ``close()``, a member stream's and the source's: the group
    holds the error the caller's source raised, so ``except* CorruptionError`` finds
    it, and the other failure as it was."""
    source = _FailsToClose(_zip())
    reader = open_archive(source)
    stream_failure = OSError("the member stream did not close")

    inner = cast("Any", reader)
    monkeypatch.setattr(inner, "_finish_stream_shutdown_step", lambda: stream_failure)
    _reads_while_it_closes(reader, monkeypatch)
    source.error = CorruptionError("the caller's")
    with pytest.raises(ExceptionGroup) as caught:
        reader.close()
    assert list(caught.value.exceptions) == [stream_failure, source.error]
    assert caught.value.exceptions[1] is source.error


def test_no_carrier_is_left_where_the_caller_can_look() -> None:
    """In a nested group, as a cause and as a context, with the rest kept as it was."""
    error, plain = CorruptionError("the caller's"), OSError("plain")
    inner = ExceptionGroup("inner", [SourceFailure(error), plain])
    inner.add_note("a note")
    group = ExceptionGroup("outer", [inner, KeyError("k")])
    group.__cause__ = SourceFailure(error)
    failed = ValueError("closed")
    failed.__context__ = group

    @public_boundary
    def call(exc: Exception) -> None:
        raise exc

    with pytest.raises(ValueError, match="closed") as raised:
        call(failed)
    assert raised.value is failed
    assert not failed.__suppress_context__
    shown = cast("ExceptionGroup[Exception]", failed.__context__)
    assert shown.message == "outer"
    assert shown.__cause__ is error
    nested = cast("ExceptionGroup[Exception]", shown.exceptions[0])
    assert nested.exceptions == (error, plain)
    assert nested.__notes__ == ["a note"]
    assert shown.exceptions[1] is group.exceptions[1]


def test_no_carrier_is_in_the_errors_of_an_extraction_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report hands its errors to the caller as values, which no boundary sees."""
    error, failed = CorruptionError("the caller's"), CorruptionError("failed")

    def fails(*_args: Any, **_kwargs: Any) -> None:
        raise failed from SourceFailure(error)

    monkeypatch.setattr(ExtractionCoordinator, "_copy_to_fileobj", fails)
    with open_archive(io.BytesIO(_tar())) as reader:
        report = reader.extract_all(tmp_path, on_problem="continue")
    assert report.results[0].error is failed
    assert failed.__cause__ is error


@pytest.mark.parametrize("how", ["error", "carried stop", "interrupt"])
def test_an_error_raised_over_a_source_failure_shows_the_callers_own(how: str) -> None:
    """Whatever leaves the outermost call, what it was raised over is shown as the
    caller knows it."""
    error = CorruptionError("the caller's")
    raised: BaseException = KeyboardInterrupt() if how == "interrupt" else ValueError()

    @public_boundary
    def call() -> None:
        try:
            raise SourceFailure(error)
        except SourceFailure:
            try:
                raise raised
            except ValueError as stop:
                if how == "carried stop":
                    raise CallerStop(stop) from None
                raise

    with pytest.raises(type(raised)) as caught:
        call()
    assert caught.value is raised
    assert raised.__context__ is error


def test_a_group_with_no_carrier_is_raised_as_it_is() -> None:
    group = ExceptionGroup("closing", [OSError("a"), OSError("b")])

    @public_boundary
    def call() -> None:
        raise group

    with pytest.raises(ExceptionGroup) as raised:
        call()
    assert raised.value is group


# --- the writer ---------------------------------------------------------------------


def _unsafe_and_plain() -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("../up.txt", b"up")
        archive.writestr("a.bin", _BODY)
    return data.getvalue()


@pytest.mark.parametrize("on_problem", ["stop", "continue"])
def test_a_writers_diagnostic_stop_reaches_the_caller_as_itself(
    on_problem: Literal["stop", "continue"],
) -> None:
    stop = _CallerStop("caller stop")

    def on_diagnostic(diagnostic: Diagnostic) -> None:
        raise stop

    with (
        open_archive(io.BytesIO(_unsafe_and_plain())) as reader,
        create_archive(io.BytesIO(), "zip", on_diagnostic=on_diagnostic) as writer,
    ):
        with pytest.raises(_CallerStop) as caught:
            writer.add_members(reader, on_problem=on_problem)
        assert caught.value is stop
        writer.abort()


@pytest.mark.parametrize("error", [_CallerStop, OSError])
def test_a_source_read_stop_ends_add_members_that_goes_on(
    error: type[Exception],
) -> None:
    """``on_problem="continue"`` leaves out a member that cannot be read. The caller's
    own stop says nothing about the member, so it ends the call."""
    on_source_read = _ArmedStop()
    on_source_read.stop = stop = error("caller stop")
    with (
        open_archive(
            io.BytesIO(_zip()), on_source_read=on_source_read, source_read_step=0
        ) as reader,
        create_archive(io.BytesIO(), "zip") as writer,
    ):
        reader.members()
        on_source_read.armed = True
        with pytest.raises(error) as caught:
            writer.add_members(reader, on_problem="continue")
        assert caught.value is stop
        assert writer.diagnostics.total_count == 0
        writer.abort()
