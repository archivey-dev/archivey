"""How a decoder child ends, and what its caller is told.

These run on every platform; ``test_decoder_child.py`` has the pool, the re-run and
recycling. A package's codec asks for a child with ``CodecHandler.native_isolation``,
so the tests that read a stream register one.
"""

from __future__ import annotations

import bz2
import gc
import io
import marshal
import os
import signal
import subprocess
import sys
import textwrap
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

from archivey import open_stream
from archivey.exceptions import (
    CorruptionError,
    ReadError,
    ResourceUnavailableError,
)
from archivey.formats import CodecCall, CodecHandler, Decompressor, register_codec
from archivey.internal.format_adapter import registration_scope
from archivey.internal.streams import child_process
from archivey.internal.streams.child_process import is_crash, is_no_verdict
from archivey.internal.streams.codecs import decoder_child
from archivey.internal.streams.codecs.decoder_child import (
    POOL,
    DecoderChild,
    DecoderChildReportedError,
    DecoderChildStartError,
    decoder_child_unavailable_reason,
    start_error,
)
from archivey.internal.streams.codecs.decoder_worker import CALL
from archivey.types import ArchiveFormat, ContainerFormat, StreamFormat
from tests.corruption_util import raises_corruption_not_truncation

_BZ2 = "bz2:BZ2Decompressor"
_TEXT = b"hello child " * 50


@pytest.fixture(autouse=True)
def _empty_pool() -> Iterator[None]:
    POOL.close_idle()
    yield
    POOL.close_idle()


class _ChildBz2Handler(CodecHandler):
    """bzip2 in a decoder child under the default setting, as bzip3 is."""

    stream_format = StreamFormat("childbz")
    native = _BZ2
    native_isolation = "known_crashes"

    def decompressor(self, call: CodecCall) -> Decompressor:
        return call.native()


def _read_through_child() -> bytes:
    fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("childbz"))
    with registration_scope():
        register_codec(_ChildBz2Handler)
        with open_stream(io.BytesIO(bz2.compress(_TEXT)), format=fmt) as stream:
            return stream.read()


def _process(child: DecoderChild) -> decoder_child._Process:
    process = child._lease.process
    assert process is not None
    return process


# A stand-in worker: the real one, with every native object replaced by one whose
# ``decompress`` runs ``decode``. The real frame and serve loop answer, so a protocol
# change reaches the fake too.
_STAND_IN = """\
import importlib.util, os, signal, sys
spec = importlib.util.spec_from_file_location("decoder_worker", {worker!r})
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
class Fake:
    eof = False
    needs_input = True
    def decompress(self, data, max_length=-1):
        {decode}
worker._load_native = lambda target: Fake
worker.main()
"""


def _stand_in_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, decode: str
) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(
        _STAND_IN.format(worker=str(decoder_child.WORKER), decode=decode),
        encoding="utf-8",
    )
    monkeypatch.setattr(decoder_child, "WORKER", worker)


def test_a_child_crash_is_corruption_and_the_caller_lives_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``faulthandler._sigsegv`` faults for real on every platform: on Windows
    ``os.kill`` ends the process with a plain exit status, and ctypes turns a read of
    address 0 into ``OSError``."""
    assert _read_through_child() == _TEXT
    POOL.close_idle()
    _stand_in_worker(monkeypatch, tmp_path, "__import__('faulthandler')._sigsegv()")
    with raises_corruption_not_truncation(match="crashed"):
        _read_through_child()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize(
    ("sig", "expected", "match"),
    [
        ("SIGSEGV", CorruptionError, "crashed.*killed by SIGSEGV"),
        ("SIGABRT", CorruptionError, "crashed.*killed by SIGABRT"),
        ("SIGBUS", CorruptionError, "crashed.*killed by SIGBUS"),
        ("SIGKILL", ResourceUnavailableError, "killed by SIGKILL.*out-of-memory"),
        ("SIGTERM", ReadError, "killed by SIGTERM.*did not crash"),
        ("SIGHUP", ReadError, "killed by SIGHUP.*did not crash"),
    ],
)
def test_a_child_death_names_its_signal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sig: str,
    expected: type[Exception],
    match: str,
) -> None:
    """A crash signal is corruption; a signal from outside the decoder is not."""
    _stand_in_worker(monkeypatch, tmp_path, f"os.kill(os.getpid(), signal.{sig})")
    with pytest.raises(expected, match=match) as caught:
        _read_through_child()
    assert type(caught.value) is expected


def test_a_child_death_names_its_exit_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A plain non-zero exit is not a crash, so not a verdict on the data."""
    _stand_in_worker(monkeypatch, tmp_path, "os._exit(7)")
    with pytest.raises(ReadError, match="exit status 7.*did not crash") as caught:
        _read_through_child()
    assert not isinstance(caught.value, CorruptionError)


def test_is_crash_reads_fault_signals_and_ntstatus_as_crashes() -> None:
    assert is_crash(0xC0000005)  # Windows access violation
    assert not is_crash(7)
    assert not is_crash(None)
    if sys.platform != "win32":
        assert is_crash(-signal.SIGSEGV)
        assert not is_crash(-signal.SIGTERM)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize(
    ("decode", "expected"),
    [
        ("os.kill(os.getpid(), signal.SIGKILL)", ResourceUnavailableError),
        ("os._exit(7)", ReadError),
        ("os.kill(os.getpid(), signal.SIGSEGV)", CorruptionError),
    ],
)
def test_a_call_after_a_child_death_raises_the_same_error_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    decode: str,
    expected: type[Exception],
) -> None:
    _stand_in_worker(monkeypatch, tmp_path, decode)
    child = DecoderChild(_BZ2)
    try:
        errors = []
        for _ in range(2):
            with pytest.raises(expected) as caught:
                child.call("decompress", b"\x00" * 16)
            errors.append(caught.value)
    finally:
        child.close()
    assert type(errors[0]) is type(errors[1]) is expected
    assert str(errors[0]) == str(errors[1])


def test_a_dead_child_decoder_is_freed_without_the_garbage_collector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Raising the recorded death again must not tie it to the decoder in a cycle.

    A raised exception holds its traceback, whose frames hold the decoder. Were the
    decoder's recorded instance the one raised, the decoder would live until the
    collector ran, however promptly the caller dropped it.
    """
    _stand_in_worker(monkeypatch, tmp_path, "os._exit(7)")
    child = DecoderChild(_BZ2)
    for _ in range(2):
        with pytest.raises(ReadError):
            child.call("decompress", b"\x00" * 16)
    alive = weakref.ref(child)
    gc.disable()
    try:
        del child
        if sys.implementation.name == "pypy":
            gc.collect()
        assert alive() is None
    finally:
        gc.enable()


class _NeedsTwoArguments(Exception):
    def __init__(self, first: str, second: str) -> None:
        super().__init__(f"{first} {second}")


def test_the_recorded_death_is_raised_as_a_copy() -> None:
    """``_unraised`` copies the error types a death records, mark included, and falls
    back to the instance itself for a type ``copy`` cannot rebuild."""
    recorded = start_error("no child")
    raised = decoder_child._unraised(recorded)
    assert raised is not recorded
    assert type(raised) is type(recorded)
    assert str(raised) == str(recorded)
    death = decoder_child.isolation_error("no child")
    copied = decoder_child._unraised(death)
    assert copied is not death
    assert is_no_verdict(copied)
    uncopyable = _NeedsTwoArguments("a", "b")
    assert decoder_child._unraised(uncopyable) is uncopyable


def test_a_child_error_of_unknown_type_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exception the child reports with no mapping is not called corruption."""
    monkeypatch.setattr(decoder_child, "_BUILTIN_ERRORS", {})
    child = DecoderChild(_BZ2)
    try:
        with pytest.raises(DecoderChildReportedError, match="^builtins.OSError: "):
            child.call("decompress", b"not bzip2 data")
    finally:
        child.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl and /proc")
def test_the_child_writes_no_core_dump() -> None:
    """A child may crash on hostile input, and its core is about as large as what the
    archive made it allocate. A crash handler that ``core_pattern`` pipes to gets it
    whatever ``RLIMIT_CORE`` says, while the parent waits. The child turns its dumps
    off: a core limit of 0, and not dumpable, which is what stops a piped dump."""
    child = DecoderChild(_BZ2)
    try:
        limits = Path(f"/proc/{_process(child).proc.pid}/limits").read_text()
    finally:
        child.close()
    core = next(line for line in limits.splitlines() if line.startswith("Max core"))
    assert core.split()[4:6] == ["0", "0"], core
    # Whether a process is dumpable shows only to itself (PR_GET_DUMPABLE), so the
    # worker's function is run in a fresh interpreter.
    probe = textwrap.dedent(
        """
        import ctypes
        from archivey.internal.streams.codecs.decoder_worker import disable_core_dumps
        disable_core_dumps()
        print(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))  # PR_GET_DUMPABLE
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "0"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_sigint_to_the_child_does_not_stop_it() -> None:
    """A terminal's Ctrl-C signals the whole foreground process group, the decoder child
    included. The child ignores it: the parent decides what an interrupt means."""
    child = DecoderChild(_BZ2)
    try:
        assert child.call("decompress", bz2.compress(_TEXT), (100,)) == _TEXT[:100]
        process = _process(child).proc
        os.kill(process.pid, signal.SIGINT)
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.5)
        assert child.call("decompress", b"") == _TEXT[100:]
    finally:
        child.close()


def test_close_with_an_unread_reply_does_not_wait_for_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child blocked writing a reply nobody reads is ended at once by ``close``: a
    wait for the timeout, an hour here, would run into the test's time limit."""
    monkeypatch.setattr(child_process, "REAP_TIMEOUT", 3600)
    child = DecoderChild(_BZ2)
    header = marshal.dumps(("decompress", (), {}, True))
    packed = bz2.compress(b"hello child " * 200_000)
    _process(child).send(CALL, len(header), header, packed)
    # A request is never left in flight but by an interrupt, which ends the child.
    child._abandon()
    child.close()


@pytest.mark.parametrize("failure", ["spawn", "handshake"])
def test_a_child_that_cannot_start_is_a_shortage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    """A spawn refused by the OS, or a child that dies before its decoder is ready, is
    the same ``ResourceUnavailableError`` as no child."""
    if failure == "spawn":

        def refuse(*args: object, **kwargs: object) -> None:
            raise PermissionError("fork refused by policy")

        monkeypatch.setattr(subprocess, "Popen", refuse)
    else:
        worker = tmp_path / "worker.py"
        worker.write_text("raise SystemExit(3)\n")
        monkeypatch.setattr(decoder_child, "WORKER", worker)
    with pytest.raises(ResourceUnavailableError, match="cannot start the") as caught:
        _read_through_child()
    assert "ProcessIsolation.NONE" in str(caught.value)


def test_without_sys_executable_a_member_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An embedded interpreter may not know its path: no child, a clean refusal."""
    monkeypatch.setattr(sys, "executable", None)
    assert decoder_child_unavailable_reason(_BZ2) is not None
    with pytest.raises(DecoderChildStartError, match="sys.executable"):
        DecoderChild(_BZ2)
    with pytest.raises(ResourceUnavailableError, match="sys.executable is not set"):
        _read_through_child()
