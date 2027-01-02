"""The per-stream call claim and the close hand-off (design: openspec
stream-close-rules §3.1, §3.2).

A member stream's call takes the stream's claim with ``acquire(False)``. A second
call meanwhile raises ``ArchiveyUsageError``; a close meanwhile returns at once and
leaves the inner close to the call's way out, holding teardown back with one
hand-off lease. Each order is forced with events, and every thread is joined with a
timeout, so a deadlock fails the test instead of hanging the suite.
"""

from __future__ import annotations

import io
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

import tests.test_close_deferred as deferred
from archivey import open_archive
from archivey.diagnostics import DiagnosticSummary
from archivey.exceptions import ArchiveyUsageError
from archivey.formats import register_format
from archivey.internal.plugin_registration import registration_scope
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.reader import ArchiveStream
from archivey.types import Verification
from tests.test_close_deferred import TIMEOUT, _run
from tests.test_format_api import _ENTRIES, build_toya


@pytest.fixture
def gated(tmp_path: Path) -> Iterator[Path]:
    """The gated plugin of ``test_close_deferred``, with fresh hooks (read through
    that module: ``deferred._HOOKS``)."""
    deferred._HOOKS = deferred._Hooks()
    path = tmp_path / "t.toya"
    path.write_bytes(build_toya(_ENTRIES))
    with registration_scope():
        register_format(deferred._GatedHandler)
        yield path


def _leases(reader: object) -> int:
    return reader._state._lease_count  # type: ignore[attr-defined]


def _blocked_read(stream: object) -> tuple[threading.Thread, list[object]]:
    deferred._HOOKS.block_read = True
    thread, out = _run(lambda: stream.read(1))  # type: ignore[attr-defined]
    assert deferred._HOOKS.entered.wait(TIMEOUT)
    return thread, out


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_second_call_on_a_busy_stream_raises(gated: Path, concurrent: bool) -> None:
    """Q1: a call on a stream already in a call on another thread raises
    ``ArchiveyUsageError`` at once; the running call is untouched."""
    with open_archive(gated, concurrent_operations=concurrent) as reader:
        stream = reader.open("b.bin")
        thread, out = _blocked_read(stream)
        for call in (
            lambda: stream.read(1),
            stream.tell,
            stream.seekable,
            lambda: stream.verified,
        ):
            with pytest.raises(ArchiveyUsageError, match="already in a call"):
                call()
        deferred._HOOKS.go.set()
        thread.join(TIMEOUT)
        assert out == [b"\x00"]
        assert stream.read(1)


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_callback_reading_the_stream_whose_read_runs_it_raises(
    gated: Path, concurrent: bool
) -> None:
    """Q1 on this thread: a callback inside a read that reads the same stream."""
    seen: list[BaseException] = []
    targets: list[object] = []

    def on_read(_progress: object) -> None:
        if targets:
            try:
                targets.pop().read(1)  # type: ignore[attr-defined]
            except BaseException as exc:  # noqa: BLE001 - the test inspects it
                seen.append(exc)

    with open_archive(
        gated,
        on_source_read=on_read,
        source_read_step=0,
        concurrent_operations=concurrent,
    ) as reader:
        stream = reader.open("b.bin")
        targets.append(stream)
        deferred._HOOKS.read_in_read = True
        assert stream.read(1) == b"\x00"
        assert len(seen) == 1
        assert isinstance(seen[0], ArchiveyUsageError), seen
        assert stream.read(1)


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_close_beside_a_running_read_is_handed_to_it(
    gated: Path, concurrent: bool
) -> None:
    """One closer against a running call: ``close()`` returns at once with
    ``closed`` True, the inner close runs on the read's way out, once, and the
    hand-off lease and the stream's own lease drop once each."""
    with open_archive(gated, concurrent_operations=concurrent) as reader:
        stream = reader.open("b.bin")
        assert _leases(reader) == 1
        thread, out = _blocked_read(stream)
        closer, closed = _run(stream.close)
        closer.join(TIMEOUT)
        assert not closer.is_alive(), "close() waited for the read"
        assert closed == [None]
        assert stream.closed
        assert _leases(reader) == 2
        assert not [e for e in deferred._HOOKS.events if "close" in e]
        # A third call during the close: the closed error, not the busy one.
        with pytest.raises(ValueError, match="closed file"):
            stream.read(1)
        deferred._HOOKS.go.set()
        thread.join(TIMEOUT)
        assert out == [b"\x00"]
        assert [e for e in deferred._HOOKS.events if "close" in e] == [
            "stream close b.bin"
        ]
        assert _leases(reader) == 0


@pytest.mark.parametrize("concurrent", [False, True])
def test_two_closers_beside_a_running_read_take_one_lease(
    gated: Path, concurrent: bool
) -> None:
    with open_archive(gated, concurrent_operations=concurrent) as reader:
        stream = reader.open("b.bin")
        thread, _out = _blocked_read(stream)
        closers = [_run(stream.close) for _ in range(2)]
        for closer, closed in closers:
            closer.join(TIMEOUT)
            assert closed == [None]
        assert _leases(reader) == 2
        deferred._HOOKS.go.set()
        thread.join(TIMEOUT)
        assert _leases(reader) == 0
        assert [e for e in deferred._HOOKS.events if "close" in e] == [
            "stream close b.bin"
        ]


def test_a_closed_stream_read_three_times_drops_its_lease_once(gated: Path) -> None:
    """A refused call on a closed stream goes through the release path and takes no
    obligation again (K24)."""
    with open_archive(gated) as reader:
        stream = reader.open("b.bin")
        stream.close()
        assert _leases(reader) == 0
        for _ in range(3):
            with pytest.raises(ValueError, match="closed file"):
                stream.read(1)
        assert _leases(reader) == 0
        # The reader's own count did not go negative: a new stream takes one.
        other = reader.open("docs/a.txt")
        assert _leases(reader) == 1
        other.close()


@pytest.mark.parametrize("concurrent", [False, True])
def test_a_reader_close_beside_a_running_read_tears_down_after_it(
    gated: Path, concurrent: bool
) -> None:
    """``reader.close()`` returns at once; the read raises the closed error on its
    way out, which closes the stream and then runs teardown."""
    reader = open_archive(gated, concurrent_operations=concurrent)
    stream = reader.open("b.bin")
    thread, out = _blocked_read(stream)
    closer, closed = _run(reader.close)
    closer.join(TIMEOUT)
    assert not closer.is_alive()
    assert closed == [None]
    assert "plugin close" not in deferred._HOOKS.events
    deferred._HOOKS.go.set()
    thread.join(TIMEOUT)
    assert isinstance(out[0], ValueError), out
    assert [e for e in deferred._HOOKS.events if "close" in e] == [
        "stream close b.bin",
        "plugin close",
    ]


def _zip(tmp_path: Path, method: int) -> Path:
    path = tmp_path / "v.zip"
    with zipfile.ZipFile(path, "w", compression=method) as zf:
        zf.writestr("a.txt", b"hello world " * 400)
    return path


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("seekable", [False, True])
def test_verify_takes_the_claim_once(
    tmp_path: Path, method: int, seekable: bool
) -> None:
    """``verify()`` runs its reads, seeks and level queries under its own call
    (C2): it reaches its level on a fresh member, in both modes."""
    with open_archive(_zip(tmp_path, method), seekable_members=seekable) as reader:
        stream = reader.open("a.txt")
        assert stream.verify() == Verification.CHECKSUM
        assert stream.verified == Verification.CHECKSUM
        if seekable:
            assert stream.tell() == 0
            assert stream.read() == b"hello world " * 400


def test_verify_of_a_pass_stream_takes_the_claim_once(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path, zipfile.ZIP_DEFLATED)) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            assert stream.verify() == Verification.CHECKSUM


def test_every_public_method_runs_once_on_a_fresh_stream(tmp_path: Path) -> None:
    """No public method of a member stream calls another one that takes the claim
    again (task 3.1a): each runs on a fresh stream without the busy error."""
    calls = {
        "read": lambda s: s.read(3),
        "readinto": lambda s: s.readinto(bytearray(3)),
        "readall": lambda s: s.readall(),
        "readline": lambda s: s.readline(),
        "readlines": lambda s: s.readlines(),
        "iter": lambda s: next(iter(s)),
        "seek": lambda s: s.seek(1),
        "tell": lambda s: s.tell(),
        "seekable": lambda s: s.seekable(),
        "readable": lambda s: s.readable(),
        "verify": lambda s: s.verify(),
        "verified": lambda s: s.verified,
        "verifiable": lambda s: s.verifiable,
        "size": lambda s: s.size,
        "nearest_resume_offset": lambda s: s.nearest_resume_offset(0),
        "diagnostics": lambda s: s.diagnostics,
        "close": lambda s: s.close(),
    }
    path = _zip(tmp_path, zipfile.ZIP_DEFLATED)
    with open_archive(path, seekable_members=True) as reader:
        for name, call in calls.items():
            stream = reader.open("a.txt")
            try:
                call(stream)
            except ArchiveyUsageError as exc:  # pragma: no cover - the failure
                pytest.fail(f"{name}: {exc}")
            finally:
                stream.close()


class _Plain(ArchiveStream):
    """A complete subclass of the public base class: only the abstract API."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._b = io.BytesIO(data)
        self._ended = False

    def read(self, n: int | None = -1, /) -> bytes:
        data = self._b.read(n)
        self._ended = self._ended or self._b.tell() == 5
        return data

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._b.seek(offset, whence)

    def tell(self, /) -> int:
        return self._b.tell()

    def seekable(self) -> bool:
        return True

    @property
    def verified(self) -> Verification:
        return Verification.LENGTH if self._ended else Verification.NONE

    @property
    def verifiable(self) -> Verification:
        return Verification.LENGTH

    @property
    def name(self) -> str:
        return "plain"

    @property
    def diagnostics(self) -> DiagnosticSummary:
        return DiagnosticSummary.empty()

    @property
    def size(self) -> int | None:
        return 5

    def nearest_resume_offset(self, target: int) -> int | None:
        return 0

    def read_ahead(self, need: int, n: int, /) -> bytes:
        return self.read(n)


def test_a_public_subclass_still_verifies() -> None:
    """The ``verify()`` hooks default to the public methods (C7): a subclass that
    defines only the abstract API reads to its level and is put back."""
    stream = _Plain(b"hello")
    assert stream.verify() == Verification.LENGTH
    assert stream.tell() == 0
    assert issubclass(ArchiveStreamImpl, ArchiveStream)


def test_a_member_close_waits_for_one_sibling_operation_on_the_handle(
    gated: Path,
) -> None:
    """Under the flag the plugin's streams share a handle lock. A member's own
    ``close()`` on an open reader keeps today's synchronous close: it waits for the
    sibling read holding the handle, then closes before it returns (spec
    "Member-stream closes")."""
    with open_archive(gated, concurrent_operations=True) as reader:
        a = reader.open("b.bin")
        b = reader.open("docs/a.txt")
        thread, out = _blocked_read(a)
        closer, closed = _run(b.close)
        closer.join(0.2)
        assert closer.is_alive(), "the close did not wait for the handle"
        deferred._HOOKS.go.set()
        thread.join(TIMEOUT)
        closer.join(TIMEOUT)
        assert out == [b"\x00"]
        assert closed == [None]
        assert "stream close docs/a.txt" in deferred._HOOKS.events


def test_a_queued_close_failure_comes_out_with_the_read_that_ran_it(
    gated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's shutdown queues an idle stream's close on the handle a read
    holds (C4); the queued close fails. ``reader.close()`` returns at once, and the
    failure comes out of the call that runs teardown: the read, whose closed error
    it causes (C8)."""
    real_close = deferred._GatedStream.close

    def failing_close(self: deferred._GatedStream) -> None:
        real_close(self)
        if self._name == "docs/a.txt":
            raise OSError("queued close failed")

    monkeypatch.setattr(deferred._GatedStream, "close", failing_close)
    reader = open_archive(gated, concurrent_operations=True)
    a = reader.open("b.bin")
    b = reader.open("docs/a.txt")
    thread, out = _blocked_read(a)
    closer, closed = _run(reader.close)
    closer.join(TIMEOUT)
    assert not closer.is_alive()
    assert closed == [None]
    assert b.closed
    deferred._HOOKS.go.set()
    thread.join(TIMEOUT)
    assert isinstance(out[0], ValueError), out
    assert isinstance(out[0].__cause__, OSError), out[0].__cause__
    assert str(out[0].__cause__) == "queued close failed"
    assert deferred._HOOKS.events[-1] == "plugin close"


def test_an_early_break_raises_the_pass_cleanup_failure_from_the_generator(
    gated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """K30: an early ``break`` on an open reader whose pass cleanup raises, with the
    stream idle: the error comes out of the generator's ``close()``, and a later
    ``reader.close()`` raises nothing."""
    from archivey.internal import base_reader

    real_closer_of = base_reader._closer_of

    def failing_closer_of(it: object) -> object:
        real = real_closer_of(it)

        def close_then_fail() -> None:
            if real is not None:
                real()
            raise RuntimeError("cleanup failed")

        return close_then_fail

    monkeypatch.setattr(base_reader, "_closer_of", failing_closer_of)
    reader = open_archive(gated)
    passes = reader.stream_members()
    _member, stream = next(passes)
    while stream is None:
        _member, stream = next(passes)
    assert stream.read(1)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        passes.close()
    assert stream.closed
    reader.close()


@pytest.mark.parametrize("seekable", [False, True])
def test_a_reader_close_stops_verify_within_one_chunk(
    tmp_path: Path, seekable: bool
) -> None:
    """Cold review A1: ``verify()`` runs its reads under one claim, through private
    hooks; ``reader.close()`` during it still stops it at the next chunk, without
    reading the rest of the member or seeking back."""
    path = tmp_path / "big.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("big.bin", bytes(4 << 20))
    holder: list[object] = []
    reads: list[int] = []

    def on_read(_progress: object) -> None:
        reads.append(1)
        if holder:
            holder.pop().close()  # type: ignore[attr-defined]

    reader = open_archive(
        path, on_source_read=on_read, source_read_step=0, seekable_members=seekable
    )
    stream = reader.open("big.bin")
    reads.clear()
    holder.append(reader)
    with pytest.raises(ValueError, match="closed file"):
        stream.verify()
    assert len(reads) <= 2, f"verify() kept reading after the close: {len(reads)}"
