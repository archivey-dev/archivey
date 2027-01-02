"""Decode the next independent units of a pass on worker threads, ahead of the pass.

A *unit* is a run of compressed bytes that decodes on its own to a known size: a ZIP
member, or an LZMA2 segment of a 7z folder. :class:`DecodeAhead` decodes the next few
into a bounded buffer, and the pass reads each one when it gets there.

The threads only turn bytes into bytes. Everything else stays on the thread that reads
the pass:

- **The source.** Only :meth:`DecodeAhead.read` reads it, for every unit in the window,
  so no lock is needed, ``on_source_read`` fires where it does without threads, and a
  worker never holds a file that ``close()`` wants to close.
- **Limits, checksums, diagnostics, passwords.** They act on the bytes a pass reads.
- **Errors.** A unit whose source raises, or that does not decode to exactly its
  declared size, using exactly its input, gives no error of its own:
  :class:`AheadStream` decodes from there without threads. That reads the same bytes
  again and raises what it always did, if they fail again and the pass needs them.
"""

from __future__ import annotations

import threading
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol

from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal.caller_stop import (
    CallerStop,
    lost_bytes_on_interrupt,
    release_left_held,
)
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.decode_pool import (
    MAX_AHEAD_BYTES,
    POOL,
    Share,
    restart_after_fork,
)
from archivey.internal.streams.kept_errors import KeptError, is_failed_check
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream

# Units smaller than this gain nothing: the threads then compete for the GIL.
MIN_UNIT_SIZE = 1 << 20
_STEP = 1 << 20  # One decoder call's output, at most.
_FEED = 1 << 18  # One read of the source.
_FEED_AHEAD = 1 << 21  # The compressed bytes held for one unit, about.


class AheadFailed(Exception):
    """This unit cannot be read ahead: decode it without threads. Never reaches a
    caller of archivey."""


class AheadKey(Protocol):
    """What names a unit, such as a tuple of ints: keys have an order."""

    def __lt__(self, other: Any, /) -> bool: ...


class AheadDecompressor(Protocol):
    """What ``lzma.LZMADecompressor`` offers."""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes: ...

    @property
    def needs_input(self) -> bool: ...

    @property
    def eof(self) -> bool: ...

    @property
    def unused_data(self) -> bytes: ...


class InflateAhead:
    """A raw DEFLATE stream as an :class:`AheadDecompressor`."""

    def __init__(self) -> None:
        self._inflate = zlib.decompressobj(-zlib.MAX_WBITS)
        self.needs_input = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        tail = self._inflate.unconsumed_tail
        out = self._inflate.decompress(tail + data if tail else data, max_length)
        # zlib can hold output with all its input taken: a full call may have more.
        self.needs_input = len(out) < max_length
        return out

    @property
    def eof(self) -> bool:
        return self._inflate.eof

    @property
    def unused_data(self) -> bytes:
        return self._inflate.unused_data


@dataclass(frozen=True)
class AheadUnit:
    """One unit: ``packed_size`` bytes of ``open_packed()``, then ``tail``, decode to
    exactly ``size`` bytes. ``key`` names it to :meth:`DecodeAhead.read`, and keys
    compare in the order the pass meets their bytes. ``read_whole`` is false for one
    that the pass is known to leave part-way."""

    key: AheadKey
    open_packed: Callable[[], BinaryIO]
    packed_size: int
    size: int
    new_decompressor: Callable[[], AheadDecompressor]
    tail: bytes = b""
    read_whole: bool = True


@dataclass(eq=False)
class _Active:
    """A unit in the window. ``source`` and ``left`` belong to the pass's thread, and
    ``decompressor`` to the worker that set ``busy``; the lock covers the rest."""

    unit: AheadUnit
    source: BinaryIO | None = None
    left: int = 0
    packed: deque[bytes] = field(default_factory=deque)
    packed_held: int = 0
    fed: bool = False
    decompressor: AheadDecompressor | None = None
    busy: bool = False
    out: deque[bytes] = field(default_factory=deque)
    out_taken: int = 0  # Of ``out[0]``.
    out_held: int = 0
    produced: int = 0
    done: bool = False
    failed: bool = False
    dropped: bool = False
    read: bool = False


class DecodeAhead:
    """Decodes ``units``, given in the order the pass meets them, on ``threads`` threads.

    Nothing starts before the first :meth:`read`. A pass can skip units. When it skips
    one that was started, only the unit being read is decoded until units are read to
    their end again: the window then doubles with each, so a pass that reads few members
    wastes little work.

    ``units`` can give ``None``: no more units until the pass has moved on, and then it
    is asked again.

    The decoded bytes held, at most ``max_bytes`` here, and the threads in a step count
    in ``decode_pool`` with everything else that decodes ahead. The unit being read can
    go past both: by two steps held, and by one thread while the pass waits for it.
    """

    def __init__(
        self,
        units: Iterable[AheadUnit | None],
        threads: int,
        max_bytes: int = MAX_AHEAD_BYTES,
    ) -> None:
        self._units: Iterator[AheadUnit | None] = iter(units)
        self._threads = threads
        self._max_bytes = max_bytes
        # Its lock covers every change to the window, which the workers walk.
        self._ready = threading.Condition()
        self._window: deque[_Active] = deque()
        self._full_window = self._size = threads + 1
        self._leaving = 0  # Workers in a step of a unit that was dropped.
        self._held = 0  # Decoded bytes held, and the steps under way.
        self._share = Share(POOL)
        self._awaited = False  # The pass waits for the first unit of the window.
        self._closed = False
        # The threads are gone: a worker died, of a bug or of no memory, or ``stop()``.
        self._broken = False
        self._started = 0
        restart_after_fork(self)

    def after_fork(self) -> None:
        """A forked child has none of the threads, and one of them may have held the
        lock: go on as when a worker died."""
        self._ready = threading.Condition()
        self._broken = True

    # The pass's thread ------------------------------------------------------------

    def read(self, key: AheadKey, n: int) -> bytes:
        """At most ``n`` bytes of the unit ``key``, or ``b""`` at its end.

        Units before it are dropped. Raises :class:`AheadFailed` once every byte decoded
        before the failure has been returned, and for a ``key`` that is not ahead, which
        leaves the units after it as they are.
        """
        try:
            head = self._reach(key)
            head.read = True
            self._open_more()
            while True:
                self._feed()
                data = None
                # No ``return`` in the ``with``. After a second way out of one, PyPy
                # 7.3.23 crashes when an interrupt lands in the lock's ``__exit__``.
                with self._ready:
                    if head.out:
                        data = self._take(head, n)
                    elif head.done:
                        data = b""
                    elif head.failed or self._broken:
                        raise AheadFailed
                    elif not any(self._hungry(active) for active in self._window):
                        if not head.busy:
                            self._awaited = True
                            self._ready.notify_all()
                        self._ready.wait()
                        self._awaited = False
                if data is not None:
                    return data
        except BaseException:
            self._awaited = False
            release_left_held(self._ready)
            raise

    def drain(self) -> None:
        """Drop every unit, and return once no decoder of one is left. That waits for
        the step each worker is in, at most."""
        try:
            while self._window:
                self._pass_first()
            with self._ready:
                while self._leaving and not self._broken and not self._closed:
                    self._ready.wait()
        except BaseException:
            release_left_held(self._ready)
            raise

    def stop(self) -> None:
        """End the threads, without waiting. Callable from any thread, also while a read
        runs or waits: reads go on without threads, as when a worker died."""
        try:
            with self._ready:
                self._broken = True
                self._ready.notify_all()
        except BaseException:
            release_left_held(self._ready)
            with self._ready:
                self._broken = True  # Nothing else may end the threads.
                self._ready.notify_all()
            raise

    def close(self) -> None:
        """Stop the threads, without waiting: each ends after its current step, which
        touches no file."""
        try:
            with self._ready:
                self._closed = True
                for active in self._window:
                    self._drop(active)
                self._ready.notify_all()
            while self._window:
                with self._ready:
                    active = self._window.popleft()
                self._release(active)
        except BaseException:
            release_left_held(self._ready)
            with self._ready:
                self._closed = True  # The threads end, whatever else was cut short.
                self._ready.notify_all()
            raise

    def _reach(self, key: AheadKey) -> _Active:
        window = self._window
        while window and window[0].unit.key < key:
            self._pass_first()
        while not window:
            unit = next(self._units, None)
            if unit is None:
                raise AheadFailed
            if not unit.key < key:
                self._activate(unit)
        if window[0].unit.key != key:
            raise AheadFailed
        return window[0]

    def _pass_first(self) -> None:
        """The pass is done with the first unit of the window, read or not."""
        with self._ready:
            passed = self._window.popleft()
            finished = (passed.done and not passed.out) or (
                passed.read and not passed.unit.read_whole
            )
            self._drop(passed)
        self._release(passed)
        self._size = min(self._full_window, self._size * 2) if finished else 1

    def _activate(self, unit: AheadUnit) -> _Active:
        active = _Active(unit, left=unit.packed_size)
        with self._ready:
            self._window.append(active)
        # A pass with one unit needs one.
        while self._started < min(self._threads, len(self._window)):
            thread = threading.Thread(
                target=self._work, name="archivey-decode", daemon=True
            )
            try:
                thread.start()
            except RuntimeError:  # No more threads, or a platform without them.
                if not self._started:
                    raise AheadFailed from None
                self._threads = self._started
                break
            self._started += 1
        return active

    def _open_more(self) -> None:
        while len(self._window) < self._size:
            unit = next(self._units, None)
            if unit is None:
                return
            self._activate(unit)

    def _hungry(self, active: _Active) -> bool:
        return (
            not active.fed
            and not active.failed
            and not self._broken
            and active.packed_held < _FEED_AHEAD
        )

    def _feed(self) -> None:
        """Give each unit in the window compressed bytes, the one being read first."""
        for active in tuple(self._window):
            while self._hungry(active):
                try:
                    self._feed_once(active)
                except BaseException:
                    # A stop of the caller's, or an interrupt, which can land after the
                    # source gave bytes and before they are counted here.
                    with self._ready:
                        active.failed = True
                    raise
                if active is self._window[0] and (active.out or active.failed):
                    return  # The caller has bytes to take first.

    def _feed_once(self, active: _Active) -> None:
        try:
            if active.source is None:
                active.source = active.unit.open_packed()
            data = active.source.read(min(_FEED, active.left))
        except Exception as exc:
            if from_source_callback(exc):
                raise
            # The decode without threads meets it again, and raises it.
            data = b""
        active.left -= len(data)
        with self._ready:
            if data or not active.left:
                if not active.left:
                    active.fed = True
                    data += active.unit.tail
                active.packed.append(data)
                active.packed_held += len(data)
            else:
                active.failed = True
            self._ready.notify_all()

    def _take(self, active: _Active, n: int) -> bytes:
        data = active.out[0]
        start = active.out_taken
        if start + n < len(data):
            active.out_taken += n
        else:
            active.out.popleft()
            active.out_taken = 0
        if start or n < len(data):
            data = data[start : start + n]
        active.out_held -= len(data)
        self._hold(-len(data))
        self._ready.notify_all()
        return data

    def _drop(self, active: _Active) -> None:
        active.dropped = True
        active.decompressor = None  # A worker in a step of it has it still.
        self._leaving += active.busy
        self._hold(-active.out_held)
        active.out_held = 0
        active.out.clear()
        active.packed.clear()
        self._ready.notify_all()

    def _hold(self, more: int) -> None:
        self._held += more
        self._share.hold(self._held)

    @staticmethod
    def _release(active: _Active) -> None:
        if active.source is not None:
            active.source.close()

    # The workers ------------------------------------------------------------------

    def _next_step(self, turn: object) -> _Active | None:
        """The first unit in pass order that can take a step now, if the pool lets
        ``turn`` in for it. The step's output is then counted as held."""
        # One decoder for each thread, and one for the unit being read if they are all
        # started: it cannot wait for the others, which may wait for it.
        started = self._leaving + sum(
            active.busy or active.decompressor is not None for active in self._window
        )
        for index, active in enumerate(self._window):
            if active.busy or active.done or active.failed:
                continue
            if index and active.decompressor is None and started >= self._threads:
                continue
            if not active.packed and not active.fed:
                decompressor = active.decompressor
                if decompressor is None or decompressor.needs_input:
                    continue
            after = self._held + _STEP
            if not (
                (after <= self._max_bytes and self._share.try_hold(after))
                or (index == 0 and active.out_held < 2 * _STEP)
            ):
                continue
            # The next read looks again, and so does each step that ends.
            limit = None if index == 0 and self._awaited else self._threads
            if not POOL.enter(turn, limit):
                self._hold(0)
                return None
            self._hold(_STEP)
            return active
        return None

    def _work(self) -> None:
        turn = object()
        try:
            self._take_steps(turn)
        except BaseException:
            # The pass must not wait for this thread: it goes on without any. The unit
            # it had stays ``busy``, so no other worker goes on past a lost step.
            with self._ready:
                self._broken = True
                self._ready.notify_all()
            raise
        finally:
            POOL.leave(turn)

    def _take_steps(self, turn: object) -> None:
        ready = self._ready
        while True:
            with ready:
                while True:
                    if self._closed or self._broken:
                        return
                    if (active := self._next_step(turn)) is not None:
                        break
                    ready.wait()
                active.busy = True
                data = b""
                decompressor = active.decompressor
                if (decompressor is None or decompressor.needs_input) and active.packed:
                    data = active.packed.popleft()
                    active.packed_held -= len(data)
            failed = False
            out = b""
            try:
                if decompressor is None:
                    decompressor = active.unit.new_decompressor()
                if data or not decompressor.needs_input:
                    out = decompressor.decompress(data, _STEP)
                else:
                    failed = True  # All its input is used, and it wants more.
            except Exception:  # noqa: BLE001 - raised by the decode without threads
                failed = True
            finally:
                POOL.leave(turn)
            with ready:
                self._hold(-_STEP)
                if active.dropped:
                    decompressor = None
                    self._leaving -= 1
                else:
                    active.decompressor = decompressor
                    self._account(active, out, failed)
                active.busy = False
                ready.notify_all()
            # Not held while this thread waits: a unit's bytes, its decoder's window.
            del active, decompressor, data, out

    def _account(self, active: _Active, out: bytes, failed: bool) -> None:
        """Record one step's result."""
        size = active.unit.size
        done = False
        active.produced += len(out)
        assert active.decompressor is not None or failed
        if active.produced > size:
            # Bytes past the declared size are the caller's error to raise, at the size.
            out = out[: len(out) - (active.produced - size)]
            failed = True
        elif active.decompressor is not None and active.decompressor.eof:
            done = (
                active.produced == size
                and active.fed
                and not active.packed
                and not active.decompressor.unused_data
            )
            failed = failed or not done
        if out:
            active.out.append(out)
            active.out_held += len(out)
            self._hold(len(out))
        # The feed can have failed during the step, and what comes next has a hole then.
        failed = failed or active.failed
        done = done and not failed
        # Last, since either ends the reads of the unit: its bytes are all there.
        active.done, active.failed = done, failed
        if failed or done:
            active.decompressor = None


class AheadStream(ReadOnlyIOStream):
    """The bytes of consecutive units, named by ``keys``, as one forward stream.

    ``serial`` decodes the same bytes without threads. It is opened with the stream, so
    that everything an open checks or raises is done there, and it is read only once a
    unit fails or an interrupt stopped a read: from the position reached, to the end.
    Owned, and closed here.

    ``read(n)`` is full-count, as ``ArchiveStream`` requires of its inner stream. A
    sized read that meets damage returns the bytes before it, and the next one raises,
    as it does without threads. At ``recover_partial_data=OFF`` the number of those
    bytes can differ, by less than one decoder call's output
    (``dev-docs/topics/decode-ahead.md``, rule 1). Any other read that raises keeps the
    bytes it had, for a retry, except for a stop of the caller's ``on_source_read``,
    which every later read raises again.
    """

    def __init__(
        self,
        ahead: DecodeAhead,
        keys: Iterable[AheadKey],
        serial: BinaryIO,
    ) -> None:
        super().__init__()
        self._serial = serial
        self._ahead = ahead
        self._keys = deque(keys)
        self._on_serial = False
        self._position = 0  # Of the next byte that ``read`` returns.
        self._reached = 0  # Of the next byte not read from a unit or ``serial``.
        self._skipped = 0  # Bytes read from ``serial`` to reach ``_reached``.
        self._kept = b""
        self._stop: KeptError | None = None
        # An interrupt stopped a read, so only ``_position`` is sure.
        self._interrupted = False

    @override
    def tell(self) -> int:
        """Also right after an interrupt, so that a layer above can ask what the read
        that it stopped had returned."""
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._position

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if self._stop is not None:
            self._stop.raise_again()
        before = self._position
        try:
            if self._interrupted:
                self._resume()
            data = self._read(n)
            self._position += len(data)
            return data
        except BaseException as exc:
            # An interrupt can land after the count and before the return.
            self._position = before
            if lost_bytes_on_interrupt(exc):
                self._interrupted = True
            raise

    def _resume(self) -> None:
        """Go on at ``_position`` without threads, after an interrupt."""
        if not self._serial.seekable() and (self._on_serial or self._skipped):
            raise ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped a read part way, "
                "and the bytes that read took cannot be read again. Open it again."
            )
        self._kept = b""
        self._reached = self._position
        self._go_serial()
        self._interrupted = False

    def _read(self, n: int) -> bytes:
        parts: list[bytes] = []
        left = n
        if self._kept:
            data = self._kept if n < 0 else self._kept[:n]
            self._kept = self._kept[len(data) :]
            parts.append(data)
            left -= len(data) if n > 0 else 0
        try:
            while left:
                data = self._read_some(left)
                if not data:
                    break
                parts.append(data)
                self._reached += len(data)
                left -= len(data) if n > 0 else 0
        except BaseException as exc:
            if not (
                n > 0
                and parts
                and isinstance(exc, CorruptionError)
                # No unit's codec has a checksum of its own today.
                and not is_failed_check(exc)
                # The caller's own source or callback raised it: not damage.
                and not from_source_read(exc)
                and not from_callers_source(exc)
            ):
                self._kept = b"".join(parts) + self._kept
                if isinstance(exc, CallerStop) or from_source_callback(exc):
                    self._stop = KeptError.of(exc)
                raise
            # ``serial`` raises it again on the next read.
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def _read_some(self, n: int) -> bytes:
        """At most ``n`` bytes, all there are for -1 on the serial stream; ``b""`` at
        the end."""
        while not self._on_serial and self._keys:
            try:
                data = self._ahead.read(self._keys[0], n if n > 0 else _STEP)
            except AheadFailed:
                self._go_serial()
                break
            if data:
                return data
            self._keys.popleft()
        return self._serial.read(n) if self._on_serial else b""

    def _go_serial(self) -> None:
        serial = self._serial
        if serial.seekable():
            serial.seek(self._reached)
        else:
            left = self._reached - self._skipped
            while left:
                # Counted before the read, which an interrupt can stop.
                step = min(left, _STEP)
                self._skipped += step
                try:
                    skipped = len(serial.read(step))
                except BaseException as exc:
                    if not lost_bytes_on_interrupt(exc):
                        self._skipped -= step  # A read that raises took nothing.
                    raise
                self._skipped -= step - skipped
                if not skipped:
                    break
                left -= skipped
        self._on_serial = True

    def decoder_layers_below(self) -> tuple[BinaryIO]:
        """``serial``, for ``retire_decoder_children``."""
        return (self._serial,)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._serial.close()
        finally:
            super().close()
