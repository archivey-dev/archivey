"""Lock-wrapping stream for library-owned shared handles.

:class:`LockedStream` holds ``lock`` across **every** read/seek/tell on ``inner``
(a reader whose members share one handle under ``MemberStreams.CONCURRENT``:
seek-then-read must be atomic). Archivey
buffering/error wrappers sit *outside* this layer.

For independent logical positions over one file, prefer
:class:`~archivey.internal.streams.streamtools.shared.SharedSource` instead of
``LockedStream`` (ZIP-style re-seek-under-lock views).
"""

from __future__ import annotations

import io
import threading
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO, NoReturn, Protocol

from archivey.internal.overrides import override
from archivey.internal.streams.streamtools.base import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import (
    read_blocking,
    readinto_or_read,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

_get_ident = threading.get_ident


def _never() -> bool:
    return False


def _refuse_reentry() -> NoReturn:
    raise RuntimeError("this thread already holds the handle lock")


# A member stream's inner close (``ArchiveStreamImpl._close_state``): not started,
# queued on a handle lock (its shared-handle part waits for the lock's release), done.
CLOSE_NOT_STARTED = 0
CLOSE_DEFERRED = 1
CLOSE_DONE = 2

# The member stream whose inner close runs on this thread now
# (``ArchiveStreamImpl._close_locked``): a ``LockedStream`` layer under it queues its
# close on the handle lock instead of waiting, when the stream's reader is closing.
closing_on_this_thread = threading.local()


class _Calls(Protocol):
    def closing(self) -> bool: ...

    def record_close_failure(self, exc: BaseException) -> None: ...


class ClosingStream(Protocol):
    """What the handle lock needs of a member stream whose close it queues
    (``archivey.internal.streams.archive_stream.ArchiveStreamImpl``): streamtools
    imports nothing above it."""

    _close_state: int
    _finalizing: bool

    @property
    def _calls(self) -> _Calls | None: ...

    def _poke(self) -> None: ...


# A queued handle-level close: the member stream it belongs to (``None`` for a layer
# the collector finalized alone), and the close.
_Entry = tuple[ClosingStream | None, Callable[[], None]]


class HandleLock:
    """A reader's shared-handle lock: a non-reentrant lock that knows its holder.

    A thread that holds it and waits for it again gets the error ``refuse_reentry``
    raises, not a deadlock. That is a caller's callback: a source may run one inside a
    read, which is under this lock.

    A close that must not wait for the lock (the reader's stream shutdown, which
    never waits, and the collector freeing a dropped stream inside a call that holds
    the lock) queues its handle-level part instead (:meth:`close_or_queue`). Whoever
    holds the lock next runs the queue after its own operation, and releases before
    it finishes the queued streams' closes (``ArchiveStreamImpl._poke``). Release then
    check: every release reads the queue after it lets the lock go, so a close
    queued at any moment runs.

    Teardown cannot overtake a queued close, though the queuing closer returns at
    once: the holder that drains the queue holds teardown back until after its
    release. A reader call holds it as a running call (``_running_locked``); a
    member-stream call holds it with the hand-off lease the shutdown takes for a busy
    stream (``take_hand_off_lease``). A holder of this lock outside both would break
    that.
    """

    def __init__(
        self,
        closing: Callable[[], bool] | None = None,
        refuse_reentry: Callable[[], NoReturn] = _refuse_reentry,
    ) -> None:
        self._lock = threading.Lock()
        self._owner: int | None = None
        self._refuse_reentry = refuse_reentry
        # Whether the reader whose handle this is has started its close: its stream
        # shutdown must not wait for a sibling's operation (``LockedStream.close``).
        self.reader_closing: Callable[[], bool] = closing or _never
        # One queue for the lock's life: a closer that picked it and has not yet
        # appended can never append to a detached one. ``append`` and ``popleft``
        # are atomic.
        self._queue: deque[_Entry] = deque()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if blocking and self._owner == _get_ident():
            self._refuse_reentry()
        acquired = self._lock.acquire(blocking, timeout)
        if acquired:
            self._owner = _get_ident()
        return acquired

    def release(self) -> None:
        self._owner = None
        self._lock.release()
        if self._queue:
            self._drain()

    # ``with`` is the hot path (every read through the shared handle): its own
    # copies of acquire() and release(), one call each instead of two.
    def __enter__(self) -> bool:
        thread = _get_ident()
        if self._owner == thread:
            self._refuse_reentry()
        self._lock.acquire()
        self._owner = thread
        return True

    def __exit__(self, *_exc: object) -> None:
        self._owner = None
        self._lock.release()
        if self._queue:
            self._drain()

    def locked(self) -> bool:
        return self._lock.locked()

    def held_by_current_thread(self) -> bool:
        return self._owner == _get_ident()

    def close_or_queue(
        self, stream: ClosingStream | None, close: Callable[[], None]
    ) -> None:
        """Run ``close`` under the lock if it is free now, else queue it for the
        holder's release and return. ``stream``'s inner close is then
        ``CLOSE_DEFERRED`` until a drain has run ``close``. A failure of ``close``
        reaches this caller only when this caller runs it."""
        if self._lock.acquire(False):
            self._owner = _get_ident()
            try:
                close()
            finally:
                self.release()
            return
        entry: _Entry = (stream, close)
        if stream is not None:
            stream._close_state = CLOSE_DEFERRED
        self._queue.append(entry)
        if self._lock.acquire(False):
            self._owner = _get_ident()
            self._drain_held(entry)

    def _drain(self) -> None:
        while self._queue and self._lock.acquire(False):
            self._owner = _get_ident()
            self._drain_held(None)

    def _drain_held(self, own: _Entry | None) -> None:
        """Run the queued closes, holding the lock; release; then finish each queued
        stream. ``own``: the entry of the closer draining, whose failure it raises."""
        done: list[tuple[_Entry, BaseException | None]] = []
        try:
            queue = self._queue
            while queue:
                try:
                    entry = queue.popleft()
                except IndexError:
                    break
                try:
                    entry[1]()
                except Exception as exc:  # noqa: BLE001 - recorded below, per entry
                    done.append((entry, exc))
                else:
                    done.append((entry, None))
        finally:
            self._owner = None
            self._lock.release()
        own_exc: BaseException | None = None
        for entry, exc in done:
            stream = entry[0]
            if entry is own:
                own_exc = exc
            elif exc is not None and stream is not None and not stream._finalizing:
                calls = stream._calls
                if calls is not None:
                    calls.record_close_failure(exc)
            if stream is not None:
                stream._close_state = CLOSE_DONE
                if entry is not own:
                    stream._poke()
        if self._queue:
            self._drain()
        if own_exc is not None:
            raise own_exc


class LockedStream(DelegatingStream):
    """Hold ``lock`` across each shared-handle operation on ``inner``.

    Used by TAR/ISO under ``MemberStreams.CONCURRENT`` so a library call that seeks
    and reads inside it cannot interleave with another on the shared fileobj. The
    lock is per call: a caller's ``seek`` and the ``read`` after it are two calls, and
    another consumer can move the handle between them (``SharedView`` keeps its own
    position instead). Archivey buffering/error wrappers sit *outside* this layer.
    """

    def __init__(
        self, inner: BinaryIO, lock: HandleLock | threading.Lock | threading.RLock
    ) -> None:
        # Set before ``super().__init__``, which can raise: ``close`` on a half-built
        # stream needs the lock.
        self._lock = lock
        super().__init__(inner)

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        with self._lock:
            return read_blocking(self._inner, n)

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # Stay under the lock for both the native and fallback path.
        # super().readinto() would call self.read() on fallback, and
        # LockedStream.read re-acquires this (non-reentrant) lock.
        self._checkClosed()
        with self._lock:
            return readinto_or_read(self._inner, b)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if not self.seekable():
            raise io.UnsupportedOperation("seek")
        with self._lock:
            return self._inner.seek(offset, whence)

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        with self._lock:
            return self._inner.tell()

    @override
    def close(self) -> None:
        if self.closed:
            return
        lock = self._lock
        if isinstance(lock, HandleLock) and (
            # Only the collector closes a stream here (a caller's close inside a call
            # of the reader is refused before it reaches this layer): it runs once
            # this thread lets the lock go.
            lock.held_by_current_thread()
            # The reader's shutdown, or a close after it: it never waits for a
            # sibling's operation on the handle (``reader.close()`` never waits).
            or lock.reader_closing()
        ):
            stream: ClosingStream | None = getattr(
                closing_on_this_thread, "stream", None
            )
            lock.close_or_queue(stream, self._close_layer)
            return
        with lock:
            super().close()

    def _close_layer(self) -> None:
        """This layer's close, for a holder of the handle lock to run."""
        DelegatingStream.close(self)
