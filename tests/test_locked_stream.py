"""LockedStream unit tests for the TAR/ISO shared-handle wrapper."""

from __future__ import annotations

import io
import threading

import pytest

from archivey.internal.streams.streamtools import LockedStream

pytestmark = pytest.mark.concurrent_reader


class _SeekBeforeRead:
    """Fake library stream: each read seeks then reads from a shared cursor."""

    def __init__(self, shared: io.BytesIO, start: int, length: int) -> None:
        self._shared = shared
        self._start = start
        self._length = length
        self._pos = 0
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        self._shared.seek(self._start + self._pos)
        if n < 0:
            n = self._length - self._pos
        n = min(n, self._length - self._pos)
        data = self._shared.read(n)
        self._pos += len(data)
        return data

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        else:
            self._pos = self._length + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def seekable(self) -> bool:
        return True

    def close(self) -> None:
        self.closed = True


def test_locked_stream_interleaved_reads() -> None:
    shared = io.BytesIO(b"AAAABBBBCCCC")
    lock = threading.Lock()
    a = LockedStream(_SeekBeforeRead(shared, 0, 4), lock)
    b = LockedStream(_SeekBeforeRead(shared, 4, 4), lock)
    assert a.read(2) == b"AA"
    assert b.read(2) == b"BB"
    assert a.read() == b"AA"
    assert b.read() == b"BB"
    a.close()
    b.close()


def test_tar_iso_concurrent_open_uses_lock(tmp_path) -> None:
    import tarfile

    from archivey import open_archive

    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as t:
        for name, data in (("a.txt", b"aaaa"), ("b.txt", b"bbbb")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))

    with open_archive(path, concurrent_operations=True, seekable_members=True) as ar:
        s1 = ar.open("a.txt")
        s2 = ar.open("b.txt")
        assert s1.read(2) == b"aa"
        assert s2.read(2) == b"bb"
        assert s1.read() == b"aa"
        assert s2.read() == b"bb"
        s1.close()
        s2.close()


class _CloseCounter(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.close_calls = 0

    def close(self) -> None:
        self.close_calls += 1
        super().close()


class _RawIOWithoutReadinto(io.RawIOBase):
    """``io.RawIOBase`` advertises ``readinto`` but the default raises ``NotImplementedError``."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._b = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1, /) -> bytes:
        return self._b.read(n)


def test_locked_stream_readinto_falls_back_when_inner_readinto_unimplemented() -> None:
    s = LockedStream(_RawIOWithoutReadinto(b"xyz"), threading.Lock())
    buf = bytearray(2)
    assert s.readinto(buf) == 2
    assert bytes(buf) == b"xy"


def test_locked_stream_readinto_none_raises_blocking() -> None:
    class _NonBlockingReadinto(io.BytesIO):
        def readinto(self, b):  # type: ignore[no-untyped-def]
            return None

    with pytest.raises(BlockingIOError):
        LockedStream(_NonBlockingReadinto(b"x"), threading.Lock()).readinto(
            bytearray(4)
        )


def test_locked_stream_close_closes_inner_once() -> None:
    inner = _CloseCounter(b"data")
    s = LockedStream(inner, threading.Lock())
    s.close()
    assert inner.close_calls == 1
    assert s.closed
    s.close()
    assert inner.close_calls == 1


def test_a_close_under_its_own_handle_lock_waits_for_the_release() -> None:
    """A close on the thread that holds the shared-handle lock (the collector
    finalizing a dropped stream's layer inside a read through that handle) cannot
    wait for the lock: it runs when that thread lets the lock go."""
    from archivey.internal.streams.streamtools import HandleLock

    lock = HandleLock()
    stream = LockedStream(io.BytesIO(b"abc"), lock)
    with lock:
        stream.close()
        assert not stream.closed
    assert stream.closed
    assert not lock.locked()


def test_a_close_queued_beside_a_holder_runs_once_after_its_release() -> None:
    """A close that may not wait (the reader's shutdown) queues while another thread
    holds the handle lock, returns at once, and runs once, on the holder's release."""
    from archivey.internal.streams.streamtools import HandleLock

    lock = HandleLock()
    ran: list[int] = []
    holding = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with lock:
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert holding.wait(5)
    lock.close_or_queue(None, lambda: ran.append(threading.get_ident()))
    assert ran == []
    release.set()
    thread.join(5)
    assert ran == [thread.ident]
    assert not lock.locked()


def test_a_close_queued_during_a_drain_runs_in_the_same_drain() -> None:
    """The queue is one deque for the lock's life (C6): an entry appended while a
    drain runs is popped by the same drain, and nothing runs twice."""
    from archivey.internal.streams.streamtools import HandleLock

    lock = HandleLock()
    ran: list[str] = []

    def first() -> None:
        ran.append("first")
        # A closer on another thread that picked the queue during the drain.
        thread = threading.Thread(
            target=lock.close_or_queue, args=(None, lambda: ran.append("late"))
        )
        thread.start()
        thread.join(5)

    with lock:
        lock.close_or_queue(None, first)
        lock.close_or_queue(None, lambda: ran.append("second"))
        assert ran == []
    assert sorted(ran) == ["first", "late", "second"]
    assert not lock.locked()


def test_a_close_that_finds_the_lock_free_runs_and_raises_itself() -> None:
    from archivey.internal.streams.streamtools import HandleLock

    lock = HandleLock()

    def boom() -> None:
        raise OSError("close failed")

    with pytest.raises(OSError, match="close failed"):
        lock.close_or_queue(None, boom)
    assert not lock.locked()


def test_a_thread_that_waits_for_its_own_handle_lock_is_refused() -> None:
    from archivey.internal.streams.streamtools import HandleLock

    lock = HandleLock()
    stream = LockedStream(io.BytesIO(b"abc"), lock)
    with lock:
        with pytest.raises(RuntimeError, match="already holds"):
            stream.read()
        with pytest.raises(RuntimeError, match="already holds"):
            lock.acquire()
        assert not lock.acquire(False)
        assert lock.held_by_current_thread()
    assert stream.read() == b"abc"


def test_a_half_built_locked_stream_closes_cleanly() -> None:
    """``close`` on a LockedStream whose constructor raised needs its lock."""
    from archivey.internal.streams.streamtools import HandleLock

    class _SeekableRaises(io.BytesIO):
        def seekable(self) -> bool:
            raise RuntimeError("boom in seekable")

    stream = LockedStream.__new__(LockedStream)
    with pytest.raises(RuntimeError, match="boom"):
        stream.__init__(_SeekableRaises(b"hi"), HandleLock())
    stream.close()
    assert stream.closed


def test_read_refuses_a_non_blocking_none_as_readinto_does() -> None:
    from archivey.internal.streams.streamtools import HandleLock

    class _NonBlocking(io.RawIOBase):
        def readable(self) -> bool:
            return True

        def read(self, n: int = -1) -> bytes | None:  # type: ignore[override]
            return None

    stream = LockedStream(_NonBlocking(), HandleLock())  # type: ignore[arg-type]
    try:
        with pytest.raises(BlockingIOError):
            stream.read(4)
    finally:
        stream.close()
