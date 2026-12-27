"""The orders the stream close rules must hold (openspec stream-close-rules, tasks 2.1
to 2.4b; design §3.2 to §3.4).

The gated plugin of ``test_close_deferred`` blocks a member-stream read or close on an
event, so each order is forced, not hoped for. Every thread is joined with a
timeout: a deadlock fails the test instead of hanging the suite.
"""

from __future__ import annotations

import gc
import io
import logging
import os
import random
import tarfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import tests.test_close_deferred as deferred
from archivey import open_archive
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyUsageError
from archivey.formats import MemberData, ReaderContext, ReaderSource, register_format
from archivey.internal import base_reader
from archivey.internal.diagnostic_contexts import MemberTimestampContext
from archivey.internal.format_adapter import registration_scope
from archivey.internal.streams.streamtools.locked import HandleLock
from tests.conftest import requires, requires_unrar_cli
from tests.test_close_deferred import TIMEOUT, _run
from tests.test_format_api import _ENTRIES, build_toya
from tests.zipcrypto import build_zipcrypto_zip

_CORPUS = Path(__file__).parent / "fixtures" / "corpus" / "rar"
# The busy-path test's run count (task 2.2).
RUNS = 1000


def _hooks() -> deferred._Hooks:
    return deferred._HOOKS


def _closes() -> list[str]:
    return [e for e in _hooks().events if "close" in e or e == "cleanup"]


def _leases(reader: object) -> int:
    return reader._state._lease_count  # type: ignore[attr-defined]


@pytest.fixture
def gated(tmp_path: Path) -> Iterator[Path]:
    deferred._HOOKS = deferred._Hooks()
    path = tmp_path / "t.toya"
    path.write_bytes(build_toya(_ENTRIES))
    with registration_scope():
        register_format(deferred._GatedHandler)
        yield path


@pytest.fixture
def cleanup_seen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Record a pass's cleanup (the backend pass's ``close``) as a ``cleanup`` event."""
    real_closer_of = base_reader._closer_of

    def recording_closer_of(it: Iterator[object]) -> Callable[[], None]:
        real = real_closer_of(it)

        def cleanup() -> None:
            _hooks().events.append("cleanup")
            if real is not None:
                real()

        return cleanup

    monkeypatch.setattr(base_reader, "_closer_of", recording_closer_of)


def _first_stream(passes: Iterator[tuple[object, object]]) -> object:
    _member, stream = next(passes)
    while stream is None:
        _member, stream = next(passes)
    return stream


def _blocked_read(stream: object) -> tuple[threading.Thread, list[object]]:
    _hooks().block_read = True
    thread, out = _run(lambda: stream.read(1))  # type: ignore[attr-defined]
    assert _hooks().entered.wait(TIMEOUT)
    return thread, out


def _joined(thread: threading.Thread) -> None:
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the thread did not finish: a deadlock?"


# --- 2.1 callbacks inside a member-stream call run under its scope ---------------


class _ReportingStream(deferred._GatedStream):
    """Reports a diagnostic from inside its first read."""

    context: ReaderContext | None = None

    def readinto(self, b: bytearray) -> int:  # type: ignore[override]
        context, type(self).context = type(self).context, None
        if context is not None:
            context.report(
                DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
                "reported inside a read",
                MemberTimestampContext(
                    member_name=self._name,
                    field="modified",
                    source="toya",
                    value_repr="0",
                ),
            )
        return super().readinto(b)


class _ReportingReader(deferred._GatedReader):
    def open_member(self, member: object, locator: tuple[int, int]) -> MemberData:
        data = super().open_member(member, locator)  # type: ignore[arg-type]
        stream = data.stream
        stream.__class__ = _ReportingStream
        if member.name == "b.bin":  # type: ignore[attr-defined]
            _ReportingStream.context = self._context
        return data


class _ReportingHandler(deferred._GatedHandler):
    def open(
        self, source: ReaderSource, context: ReaderContext
    ) -> deferred._GatedReader:
        return _ReportingReader(source, context)


class _Probe:
    """What a callback saw: whether it ran inside a member-stream call, and what
    closing an open sibling stream from it raised."""

    def __init__(self) -> None:
        self.reader: object = None
        self.sibling: object = None
        self.inside: list[bool] = []
        self.refused: list[BaseException | None] = []

    def __call__(self, *_args: object) -> None:
        if self.reader is None or self.inside:
            return
        self.inside.append(
            self.reader._state.in_member_stream_call()  # type: ignore[attr-defined]
        )
        try:
            self.sibling.close()  # type: ignore[attr-defined]
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            self.refused.append(exc)
        else:
            self.refused.append(None)

    def check(self) -> None:
        assert self.inside == [True], self.inside
        assert isinstance(self.refused[0], ArchiveyUsageError), self.refused
        assert not self.sibling.closed  # type: ignore[attr-defined]


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("callback", ["source_read", "diagnostic", "log_handler"])
def test_a_callback_inside_a_member_read_runs_under_its_scope(
    tmp_path: Path, concurrent: bool, callback: str
) -> None:
    """Every callback that can run inside a member-stream read sees itself inside a
    call of that stream (the scope walk), so closing a stream from it is refused
    (design §3.3)."""
    deferred._HOOKS = deferred._Hooks()
    path = tmp_path / "t.toya"
    path.write_bytes(build_toya(_ENTRIES))
    probe = _Probe()
    handler: logging.Handler | None = None
    kwargs: dict[str, object] = {"concurrent_operations": concurrent}
    if callback == "source_read":
        kwargs.update(on_source_read=probe, source_read_step=0)
    elif callback == "diagnostic":
        kwargs.update(on_diagnostic=probe)
    else:

        class _Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                probe()

        handler = _Handler()
        logging.getLogger("archivey").addHandler(handler)
    try:
        with registration_scope():
            register_format(_ReportingHandler)
            with open_archive(path, **kwargs) as reader:  # type: ignore[arg-type]
                stream = reader.open("b.bin")
                # Without the flag a reader has one stream open at a time: the
                # callback closes the stream whose read runs it.
                probe.sibling = reader.open("docs/a.txt") if concurrent else stream
                probe.reader = reader
                if callback == "source_read":
                    _hooks().read_in_read = True
                assert stream.read(1) == b"\x00"
                probe.check()
    finally:
        if handler is not None:
            logging.getLogger("archivey").removeHandler(handler)


@pytest.mark.parametrize("streaming", [False, True])
def test_a_password_provider_inside_a_pass_read_runs_under_its_scope(
    streaming: bool,
) -> None:
    """A pass's stream opens its member on its first read, so the password provider
    runs inside that read: it sees the stream's scope, and closing the stream from
    it is refused."""
    blob = build_zipcrypto_zip(
        b"secret", b"x.txt", b"hello world", compression=zipfile.ZIP_STORED
    )
    probe = _Probe()

    def provider(_request: object) -> bytes:
        probe()
        return b"secret"

    with open_archive(io.BytesIO(blob), password=provider, streaming=streaming) as r:
        for _member, stream in r.stream_members():
            assert stream is not None
            probe.reader, probe.sibling = r, stream
            assert stream.read() == b"hello world"
            probe.check()


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_callback_inside_a_pass_stream_read_cannot_move_it_on(
    gated: Path, concurrent: bool
) -> None:
    """K6: a callback inside a read of the pass's stream that calls ``next()`` on
    the pass is refused (the stream's scope), before the walk moves. Inside a pass
    step the generator itself refuses the re-entry."""
    seen: list[BaseException | None] = []
    passes: list[Iterator[object]] = []
    armed: list[bool] = []

    def on_read(_progress: object) -> None:
        if armed:
            armed.clear()
            try:
                next(passes[0])
            except BaseException as exc:  # noqa: BLE001 - the test inspects it
                seen.append(exc)
            else:
                seen.append(None)

    with open_archive(
        gated,
        on_source_read=on_read,
        source_read_step=0,
        concurrent_operations=concurrent,
    ) as reader:
        passes.append(iter(reader.stream_members()))
        stream = _first_stream(passes[0])  # type: ignore[arg-type]
        armed.append(True)
        _hooks().read_in_read = True
        assert stream.read(1) == b"a"  # type: ignore[attr-defined]
        assert len(seen) == 1, seen
        assert isinstance(seen[0], ArchiveyUsageError), seen


@pytest.mark.parametrize("fmt", ["zip", "tar"])
@pytest.mark.parametrize("op", ["extract_all", "verify_all"])
def test_extract_all_and_verify_all_close_their_streams_without_a_refusal(
    tmp_path: Path, fmt: str, op: str
) -> None:
    """``extract_all()`` and ``verify_all()`` move on and close streams under their
    report scopes, which carry no owner: no close of theirs is refused (§3.3)."""
    path = tmp_path / f"a.{fmt}"
    if fmt == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i in range(5):
                zf.writestr(f"m{i}.txt", f"member {i}\n" * 50)
    else:
        with tarfile.open(path, "w") as tf:
            for i in range(5):
                data = f"member {i}\n".encode() * 50
                info = tarfile.TarInfo(f"m{i}.txt")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    with open_archive(path) as reader:
        if op == "extract_all":
            reader.extract_all(tmp_path / "out")
            assert sorted(os.listdir(tmp_path / "out")) == [
                f"m{i}.txt" for i in range(5)
            ]
        else:
            reader.verify_all()
        assert _leases(reader) == 0


# --- 2.2 the busy path, many times --------------------------------------------------


def test_reader_close_beside_a_read_closes_after_it_every_time(tmp_path: Path) -> None:
    """``reader.close()`` from another thread while a read is in its inner layer: the
    inner close runs after the read, and teardown after that, on every run. Run on
    free-threaded CPython by the CI's free-threaded jobs."""
    path = tmp_path / "t.toya"
    path.write_bytes(build_toya(_ENTRIES))
    with registration_scope():
        register_format(deferred._GatedHandler)
        for run in range(RUNS):
            deferred._HOOKS = deferred._Hooks()
            reader = open_archive(path, concurrent_operations=run % 2 == 1)
            stream = reader.open("b.bin")
            thread, out = _blocked_read(stream)
            closer, closed = _run(reader.close)
            _joined(closer)
            assert closed == [None]
            deferred._HOOKS.go.set()
            _joined(thread)
            assert isinstance(out[0], ValueError), (run, out)
            events = deferred._HOOKS.events
            assert [e for e in events if e != "archive_info"] == [
                "read b.bin done",
                "stream close b.bin",
                "plugin close",
            ], (run, events)


# --- 2.3 the collector inside a sibling's read, per backend -------------------------


# A's data: random, so a close under A's read that disturbed it would show, and
# built once, so the test can compare against it.
# Past the size a ZIP reads whole at open, so a read of it reads the source.
_A_DATA = random.Random(0).randbytes(65 << 10)


def _member_data(i: int) -> bytes:
    return _A_DATA if i == 0 else bytes([i]) * (64 << 10)


_NAMES = ("a.bin", "b.bin")


def _write_archive(tmp_path: Path, backend: str) -> Path:
    names = _NAMES
    if backend == "zip":
        path = tmp_path / "c.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, name in enumerate(names):
                zf.writestr(name, _member_data(i))
    elif backend == "tar":
        path = tmp_path / "c.tar"
        with tarfile.open(path, "w") as tf:
            for i, name in enumerate(names):
                data = _member_data(i)
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    elif backend == "rar":
        path = tmp_path / "c.rar"
        path.write_bytes((_CORPUS / "compressed.rar").read_bytes())
    elif backend == "7z":
        import py7zr

        path = tmp_path / "c.7z"
        with py7zr.SevenZipFile(path, "w") as sz:
            for i, name in enumerate(names):
                sz.writestr(_member_data(i), name)
    else:
        path = tmp_path / "t.toya"
        path.write_bytes(
            build_toya(
                [
                    (name, _ENTRIES[1][1], _member_data(i))
                    for i, name in enumerate(names)
                ]
            )
        )
    return path


@pytest.mark.parametrize(
    "backend",
    [
        "zip",
        "tar",
        pytest.param("7z", marks=requires("py7zr")),
        pytest.param("rar", marks=requires_unrar_cli()),
        "plugin",
    ],
)
def test_a_sibling_collected_inside_a_read_closes_after_it(
    tmp_path: Path, backend: str
) -> None:
    """A callback inside a read of A drops the last reference to B, which has read
    data, so its inner close takes the backend's locks (``_LEVEL_LOCK`` through the
    level sync, the TAR level lock, RAR's spool lock, which ``compressed.rar``'s
    member close takes, the adapter's data-walk lock, the handle lock) while the
    read may hold them. The collector's close is queued to the read's way
    out instead (§3.4): the read finishes, and B's close then drops its lease."""
    path = _write_archive(tmp_path, backend)
    a_name, b_name = ("zeros.bin", "repeated.txt") if backend == "rar" else _NAMES
    if backend == "rar":
        with open_archive(path) as plain:
            a_data = plain.open(a_name).read()
    else:
        a_data = _A_DATA
    held: list[object] = []
    dropped: list[str] = []
    leases_in_callback: list[int] = []

    def on_read(_progress: object) -> None:
        if held:
            reader = held[0]
            # Automatic collection off from the drop to the collect: on a free-threaded
            # build another thread's collection can find B first and close it there,
            # outside A's read, so nothing is queued to the read's way out.
            was_enabled = gc.isenabled()
            gc.disable()
            try:
                held.clear()
                gc.collect()
            finally:
                if was_enabled:
                    gc.enable()
            dropped.append("dropped")
            leases_in_callback.append(_leases(reader))

    with registration_scope():
        if backend == "plugin":
            deferred._HOOKS = deferred._Hooks()
            register_format(deferred._GatedHandler)
        with open_archive(
            path,
            on_source_read=on_read,
            source_read_step=0,
            concurrent_operations=True,
        ) as reader:
            a = reader.open(a_name)
            if backend == "rar":
                # ``unrar`` reads the archive itself, so no source read runs inside
                # A's read: drop B from inside A's call instead, as a collection
                # triggered there would.
                real_read = a._read  # type: ignore[attr-defined]

                def read_after_a_collection(n: int | None) -> bytes:
                    on_read(None)
                    return real_read(n)

                a._read = read_after_a_collection  # type: ignore[attr-defined]

            def open_b_then_read_a() -> bytes:
                # B is made on the reading thread. On a free-threaded build an object
                # belongs to the thread that made it, and a drop on another thread
                # only queues it to that thread: a B made here on the main thread
                # would be freed, and closed, by the main thread as soon as it runs
                # any bytecode, outside A's read.
                b = reader.open(b_name)
                assert len(b.read(1)) == 1
                held.extend((reader, b))
                del b
                assert _leases(reader) == 2
                if backend == "plugin":
                    # Its data is read at open: make A's read reach the source.
                    _hooks().read_in_read = True
                return a.read()

            thread, out = _run(open_b_then_read_a)
            # The main thread only waits here: no spin loop. PyPy can run B's
            # finalizer on any thread that runs bytecode, outside A's read.
            _joined(thread)
            assert not (out and isinstance(out[0], BaseException)), out
            assert dropped == ["dropped"], "no source read inside A's read"
            # Not closed inside the read: queued to its way out.
            assert leases_in_callback == [2]
            assert out == [a_data]
            # B's close ran on the read's way out: only A's lease is left.
            assert _leases(reader) == 1
            a.close()
            assert _leases(reader) == 0


def test_a_stream_collected_on_another_thread_waits_one_handle_operation(
    gated: Path,
) -> None:
    """C11, other thread: the collector finalizing B on a thread that is in no call
    of this reader closes B there: B's close waits for the one sibling operation
    holding the shared handle, then runs; no queue is involved."""
    with open_archive(gated, concurrent_operations=True) as reader:
        a = reader.open("b.bin")
        held = [reader.open("docs/a.txt")]
        assert held[0].read(1) == b"a"  # type: ignore[attr-defined]
        thread, _out = _blocked_read(a)

        def drop() -> None:
            # The finalizer, called as the collector would on this thread. Called
            # directly: a free-threaded build may free the stream later, or layer
            # by layer, so a dropped reference does not reach it on cue.
            held.pop().__del__()  # type: ignore[attr-defined]

        dropper, _dropped = _run(drop)
        dropper.join(0.2)
        assert dropper.is_alive(), "the close did not wait for the handle"
        _hooks().go.set()
        _joined(thread)
        _joined(dropper)
        assert _closes().count("stream close docs/a.txt") == 1
        assert _leases(reader) == 1
        a.close()


# --- 2.4 the orders of §3.2 ---------------------------------------------------------


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("retry", ["before release", "after release"])
def test_a_stream_close_and_the_reader_shutdown_close_it_once(
    gated: Path, concurrent: bool, retry: str
) -> None:
    """A closer against a closer: the stream's ``close()`` is in its inner close on
    B while ``reader.close()`` runs on the main thread, then the stream's ``close()``
    is retried, before or after B lets the claim go. The inner close runs once, no
    lease is left, and teardown runs after it."""
    reader = open_archive(gated, concurrent_operations=concurrent)
    stream = reader.open("b.bin")
    _hooks().block_close = True
    closer, closed = _run(stream.close)
    assert _hooks().close_entered.wait(TIMEOUT)
    reader.close()
    assert "plugin close" not in _hooks().events
    if retry == "before release":
        stream.close()
    _hooks().close_go.set()
    _joined(closer)
    assert closed == [None]
    if retry == "after release":
        stream.close()
    assert _closes() == ["stream close b.bin", "plugin close"]
    assert _leases(reader) == 0


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("closer", ["stream close", "reader close"])
def test_a_close_whose_second_try_takes_the_claim_drops_the_lease_once(
    gated: Path, concurrent: bool, closer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closer's retry succeeds: the read lets the claim go, and finishes, between
    the closer's first try and its lease. The inner close runs once, and the lease
    taken after the read's way out is dropped by the closer's second try (without
    it, the lease is never dropped and teardown never runs)."""
    from archivey.internal.reader_state import ReaderState

    real_take = ReaderState.take_hand_off_lease
    finished: list[threading.Thread] = []

    def let_the_read_out_then_take(self: ReaderState, stream: object) -> None:
        # The read's way out comes after the closer's first try and before its
        # lease: it closes the stream, finding no lease to drop.
        _hooks().go.set()
        _joined(finished[0])
        real_take(self, stream)

    reader = open_archive(gated, concurrent_operations=concurrent)
    stream = reader.open("b.bin")
    thread, out = _blocked_read(stream)
    finished.append(thread)
    monkeypatch.setattr(ReaderState, "take_hand_off_lease", let_the_read_out_then_take)
    if closer == "stream close":
        stream.close()
    else:
        # The shutdown's close is the owner's (``_close_owned``).
        reader.close()
    monkeypatch.undo()
    assert _leases(reader) == 0
    if closer == "stream close":
        assert out == [b"\x00"]
        assert _closes() == ["stream close b.bin"]
        reader.close()
    else:
        assert isinstance(out[0], ValueError), out
    assert _closes() == ["stream close b.bin", "plugin close"]


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_call_and_next_during_an_inline_close_on_another_thread(
    gated: Path, concurrent: bool
) -> None:
    """A pass's stream in its inline ``close()`` on B: a read meanwhile raises the
    closed error, and ``next()`` goes on to the next member; the inner close runs
    once."""
    with open_archive(gated, concurrent_operations=concurrent) as reader:
        passes = reader.stream_members()
        stream = _first_stream(passes)
        assert stream.read(1) == b"a"  # type: ignore[attr-defined]
        _hooks().block_close = True
        closer, closed = _run(stream.close)  # type: ignore[attr-defined]
        assert _hooks().close_entered.wait(TIMEOUT)
        assert stream.closed  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match="closed file"):
            stream.read(1)  # type: ignore[attr-defined]
        stepper, stepped = _run(lambda: next(passes))
        _hooks().close_go.set()
        _joined(closer)
        _joined(stepper)
        assert closed == [None]
        member, nxt = stepped[0]  # type: ignore[misc]
        assert member.name == "b.bin"
        assert nxt.read(1) == b"\x00"
        passes.close()
    assert _closes() == [
        "stream close docs/a.txt",
        "stream close b.bin",
        "plugin close",
    ]


# --- 2.4a pass cleanup ----------------------------------------------------------------


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("ender", ["reader close", "pass close"])
def test_a_pass_ended_beside_a_read_cleans_up_after_it(
    gated: Path, cleanup_seen: None, concurrent: bool, ender: str
) -> None:
    """C1: with a read of a solid pass's current stream held on another thread,
    ``reader.close()`` or the pass's close returns with the cleanup not yet run.
    When the read ends it raises the reader's closed error after ``reader.close()``
    (K2) or returns its bytes after a pass-only close; then the stream closes, the
    cleanup runs, then teardown."""
    _hooks().is_solid = True
    reader = open_archive(gated, concurrent_operations=concurrent)
    passes = reader.stream_members()
    stream = _first_stream(passes)
    thread, out = _blocked_read(stream)
    ender_call = reader.close if ender == "reader close" else passes.close
    closer, closed = _run(ender_call)
    _joined(closer)
    assert closed == [None]
    assert _closes() == []
    _hooks().go.set()
    _joined(thread)
    if ender == "reader close":
        # The reader's closed error, naming the pass's call.
        assert isinstance(out[0], ArchiveyUsageError), out
        assert _closes() == ["stream close docs/a.txt", "cleanup", "plugin close"]
    else:
        assert out == [b"a"]
        assert _closes() == ["stream close docs/a.txt", "cleanup"]
        reader.close()
        assert _closes()[-1] == "plugin close"
    assert _closes().count("cleanup") == 1


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize(
    "order",
    [
        "close then break",
        "close then reader close",
        "close on B during reader close on C",
        "close handed to a read, then reader close",
    ],
)
def test_a_stream_closed_before_its_pass_ends_cleans_up_once(
    gated: Path, cleanup_seen: None, concurrent: bool, order: str
) -> None:
    """K19: a pass's stream closed by the caller, then the pass ended by an early
    ``break`` or ``reader.close()``, in each order: the cleanup runs once, after the
    stream's inner close, and teardown runs."""
    _hooks().is_solid = True
    reader = open_archive(gated, concurrent_operations=concurrent)
    passes = reader.stream_members()
    stream = _first_stream(passes)
    if order != "close handed to a read, then reader close":
        assert stream.read(1) == b"a"  # type: ignore[attr-defined]
    if order == "close then break":
        stream.close()  # type: ignore[attr-defined]
        passes.close()
        reader.close()
    elif order == "close then reader close":
        stream.close()  # type: ignore[attr-defined]
        reader.close()
    elif order == "close on B during reader close on C":
        _hooks().block_close = True
        closer, _closed = _run(stream.close)  # type: ignore[attr-defined]
        assert _hooks().close_entered.wait(TIMEOUT)
        ender, ended = _run(reader.close)
        _joined(ender)
        assert ended == [None]
        _hooks().close_go.set()
        _joined(closer)
    else:
        thread, out = _blocked_read(stream)
        stream.close()  # type: ignore[attr-defined]
        reader.close()
        assert _closes() == []
        _hooks().go.set()
        _joined(thread)
        # The reader's closed error, naming the pass's call.
        assert isinstance(out[0], ArchiveyUsageError), out
    passes.close()
    assert _closes() == ["stream close docs/a.txt", "cleanup", "plugin close"]


# --- 2.4b the shared handle -----------------------------------------------------------


def test_a_refused_call_between_a_queued_close_and_the_drain_takes_nothing(
    gated: Path,
) -> None:
    """C10: B's close is queued on the handle A's read holds. A call on B meanwhile
    raises the closed error and takes no obligation: B's inner close runs once,
    after A's release, and every lease drops once."""
    reader = open_archive(gated, concurrent_operations=True)
    a = reader.open("b.bin")
    b = reader.open("docs/a.txt")
    assert b.read(1) == b"a"
    thread, out = _blocked_read(a)
    closer, closed = _run(reader.close)
    _joined(closer)
    assert closed == [None]
    leases = _leases(reader)
    for _ in range(3):
        with pytest.raises(ValueError, match="closed file"):
            b.read(1)
    assert _leases(reader) == leases
    assert _closes() == []
    _hooks().go.set()
    _joined(thread)
    assert isinstance(out[0], ValueError), out
    closes = _closes()
    assert sorted(closes[:2]) == ["stream close b.bin", "stream close docs/a.txt"]
    assert closes[2:] == ["plugin close"]
    assert _leases(reader) == 0


def test_a_queued_close_and_teardown_failing_come_out_together(
    gated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C8: the queued close of B fails and so does teardown. Both come out of the
    call that runs teardown (A's read) as one ``ExceptionGroup``."""
    real_close = deferred._GatedStream.close

    def failing_close(self: deferred._GatedStream) -> None:
        real_close(self)
        if self._name == "docs/a.txt":
            raise OSError("queued close failed")

    def failing_teardown(self: deferred._GatedReader) -> None:
        _hooks().events.append("plugin close")
        raise OSError("teardown failed")

    monkeypatch.setattr(deferred._GatedStream, "close", failing_close)
    monkeypatch.setattr(deferred._GatedReader, "close", failing_teardown)
    reader = open_archive(gated, concurrent_operations=True)
    a = reader.open("b.bin")
    b = reader.open("docs/a.txt")
    thread, out = _blocked_read(a)
    closer, closed = _run(reader.close)
    _joined(closer)
    assert closed == [None]
    assert b.closed
    _hooks().go.set()
    _joined(thread)
    failure = out[0]
    assert isinstance(failure, BaseException), out
    found: list[str] = []
    seen: set[int] = set()
    stack: list[BaseException | None] = [failure]
    while stack:
        exc = stack.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        found.append(str(exc))
        stack.append(exc.__cause__)
        stack.append(exc.__context__)
        stack.extend(getattr(exc, "exceptions", ()))
    assert "queued close failed" in found, found
    assert "teardown failed" in found, found
    assert _closes().count("stream close docs/a.txt") == 1
    assert _closes()[-1] == "plugin close"


class _FakeStream:
    """A ``ClosingStream`` for the handle lock alone: counts its pokes."""

    def __init__(self) -> None:
        self._close_state = 0
        self._finalizing = False
        self._calls = None
        self.pokes = 0

    def _poke(self) -> None:
        self.pokes += 1


class _PausingDeque:
    """The handle lock's queue, with an ``append`` that waits on an event once."""

    def __init__(self, real: object) -> None:
        self._real = real
        self.paused = threading.Event()
        self.go = threading.Event()
        self.pause_next = False

    def append(self, entry: object) -> None:
        if self.pause_next:
            self.pause_next = False
            self.paused.set()
            assert self.go.wait(TIMEOUT)
        self._real.append(entry)  # type: ignore[attr-defined]

    def popleft(self) -> object:
        return self._real.popleft()  # type: ignore[attr-defined]

    def __bool__(self) -> bool:
        return bool(self._real)


def test_a_closer_paused_after_picking_the_queue_still_closes_once() -> None:
    """C6: closer C finds the lock held and picks the queue, then pauses before its
    append. Meanwhile D queues, and the holder's release drains D. C's append then
    lands on the same queue, and C's own retry runs it: each close runs once, and
    only D (not C's own entry) is poked."""
    from collections import deque

    lock = HandleLock()
    queue = _PausingDeque(deque())
    lock._queue = queue  # type: ignore[assignment]
    runs: list[str] = []
    c_stream, d_stream = _FakeStream(), _FakeStream()
    lock.acquire()
    queue.pause_next = True
    c_thread, c_out = _run(
        lambda: lock.close_or_queue(c_stream, lambda: runs.append("c"))  # type: ignore[arg-type]
    )
    assert queue.paused.wait(TIMEOUT)
    lock.close_or_queue(d_stream, lambda: runs.append("d"))  # type: ignore[arg-type]
    lock.release()
    assert runs == ["d"]
    queue.go.set()
    _joined(c_thread)
    assert c_out == [None]
    assert runs == ["d", "c"]
    assert (c_stream.pokes, d_stream.pokes) == (0, 1)
    assert not lock.locked()


def test_a_lone_layer_entry_runs_once() -> None:
    """C11: a layer the collector finalized alone queues ``(None, close)``; the
    holder's release runs it once, and nothing is poked."""
    lock = HandleLock()
    runs: list[str] = []
    lock.acquire()
    lock.close_or_queue(None, lambda: runs.append("layer"))
    assert runs == []
    lock.release()
    assert runs == ["layer"]
    lock.acquire()
    lock.release()
    assert runs == ["layer"]
