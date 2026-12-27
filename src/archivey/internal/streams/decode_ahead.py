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
- **Errors of the source.** A read that raises one keeps it, and the pass raises it once
  it has read the bytes before it. Then the pass goes on without threads from there, so
  a caller that reads again gets what it would have had. An error kept for bytes
  that the pass then reads without threads is raised by that read
  (:class:`SerialSource`).
- **Errors of the data.** A unit that does not decode to exactly its declared size,
  using exactly its input, gives no error of its own: :class:`AheadStream` decodes from
  there without threads, which raises what it always did.
"""

from __future__ import annotations

import threading
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Protocol

from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import (
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.streamtools.base import (
    DelegatingStream,
    ReadOnlyIOStream,
)

# The most decoded bytes held for units the pass has not read. The unit it reads now can
# go past it by two steps, so a full buffer never stops the pass. Not in the config: it
# sets how far an opt-in pass runs ahead, and refuses no archive. An archive cannot
# raise it, and a caller with less memory leaves ``decode_threads`` at 1.
MAX_AHEAD_BYTES = 128 << 20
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
    compare in the order the pass meets their bytes. One that the
    pass is known to leave part-way is not a unit.
    ``packed_start`` is where its packed bytes start in what the decoder without threads
    reads (:class:`SerialSource`)."""

    key: AheadKey
    open_packed: Callable[[], BinaryIO]
    packed_size: int
    size: int
    new_decompressor: Callable[[], AheadDecompressor]
    tail: bytes = b""
    packed_start: int = 0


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
    source_error: Exception | None = None  # What the read after ``packed`` raised.
    dropped: bool = False


class DecodeAhead:
    """Decodes ``units``, given in the order the pass meets them, on ``threads`` threads.

    Nothing starts before the first :meth:`read`. A pass can skip units. When it skips
    one that was started, only the unit being read is decoded until units are read to
    their end again: the window then doubles with each, so a pass that reads few members
    wastes little work.

    ``units`` can give ``None``: no more units until the pass has moved on, and then it
    is asked again.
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
        self._closed = False
        self._broken = False  # A worker died, of a bug or of no memory.
        self._started = 0

    # The pass's thread ------------------------------------------------------------

    def read(self, key: AheadKey, n: int) -> bytes:
        """At most ``n`` bytes of the unit ``key``, or ``b""`` at its end.

        Units before it are dropped. Raises :class:`AheadFailed` once every byte decoded
        before the failure has been returned, and for a ``key`` that is not ahead, which
        leaves the units after it as they are. An
        error of the source is raised as itself, once, and is that failure.
        """
        head = self._reach(key)
        self._open_more()
        while True:
            self._feed()
            with self._ready:
                if head.out:
                    return self._take(head, n)
                if head.done:
                    return b""
                if head.failed:
                    raise AheadFailed
                if head.source_error is not None and (
                    self._broken or self._starved(head)
                ):
                    error, head.source_error = head.source_error, None
                    head.failed = True
                    raise error
                if self._broken:
                    raise AheadFailed
                # With an error to raise, ``_feed`` feeds nobody.
                if head.source_error is not None or not any(
                    self._hungry(active) for active in self._window
                ):
                    self._ready.wait()

    def take_source_errors(
        self, keys: Iterable[AheadKey]
    ) -> list[tuple[int, Exception]]:
        """The errors of the source kept for the units ``keys``, the first of which is
        the one being read, for a caller that decodes them itself from here. Each comes
        with the start of the read that raised it, in that caller's packed bytes."""
        errors = []
        for active, key in zip(self._window, keys, strict=False):
            if active.unit.key != key:
                break
            error, active.source_error = active.source_error, None
            if error is not None:
                unit = active.unit
                errors.append(
                    (unit.packed_start + unit.packed_size - active.left, error)
                )
        return errors

    def drain(self) -> None:
        """Drop every unit, and return once no decoder of one is left. That waits for
        the step each worker is in, at most."""
        while self._window:
            self._pass_first()
        with self._ready:
            while self._leaving and not self._broken and not self._closed:
                self._ready.wait()

    def close(self) -> None:
        """Stop the threads, without waiting: each ends after its current step, which
        touches no file."""
        with self._ready:
            self._closed = True
            for active in self._window:
                self._drop(active)
            self._ready.notify_all()
        while self._window:
            with self._ready:
                active = self._window.popleft()
            self._release(active)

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
            finished = passed.done and not passed.out
            self._drop(passed)
        self._release(passed)
        self._size = min(self._full_window, self._size * 2) if finished else 1

    def _activate(self, unit: AheadUnit) -> _Active:
        active = _Active(unit, left=unit.packed_size)
        with self._ready:
            self._window.append(active)
        while self._started < self._threads:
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
            and active.source_error is None
            and not self._broken
            and active.packed_held < _FEED_AHEAD
        )

    @staticmethod
    def _starved(active: _Active) -> bool:
        """Whether every step that the unit's input so far allows was taken."""
        decompressor = active.decompressor
        return (
            not active.busy
            and not active.packed
            and (decompressor is None or decompressor.needs_input)
        )

    def _feed(self) -> None:
        """Give each unit in the window compressed bytes, the one being read first."""
        for active in tuple(self._window):
            while self._hungry(active):
                try:
                    if active.source is None:
                        active.source = active.unit.open_packed()
                    data = active.source.read(min(_FEED, active.left))
                except BaseException as exc:
                    if isinstance(exc, Exception) and not from_source_callback(exc):
                        if from_source_read(exc):
                            # Not left to the decode without threads: its read of the
                            # same bytes may succeed, and nobody would learn of this.
                            active.source_error = exc
                            break
                        # The decode without threads meets it again, and raises it.
                        data = b""
                    else:
                        # The caller's own stop. The source may have moved.
                        with self._ready:
                            active.failed = True
                        raise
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
                if active is self._window[0] and (active.out or active.failed):
                    return  # The caller has bytes to take first.
            if active is self._window[0] and active.source_error is not None:
                return  # The caller hears of it before the source is read again.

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
        self._held -= len(data)
        self._ready.notify_all()
        return data

    def _drop(self, active: _Active) -> None:
        active.dropped = True
        active.decompressor = None  # A worker in a step of it has it still.
        self._leaving += active.busy
        self._held -= active.out_held
        active.out_held = 0
        active.out.clear()
        active.packed.clear()
        self._ready.notify_all()

    @staticmethod
    def _release(active: _Active) -> None:
        if active.source is not None:
            active.source.close()

    # The workers ------------------------------------------------------------------

    def _next_step(self) -> _Active | None:
        """The first unit in pass order that can take a step now."""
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
            if self._held + _STEP <= self._max_bytes or (
                index == 0 and active.out_held < 2 * _STEP
            ):
                return active
        return None

    def _work(self) -> None:
        try:
            self._take_steps()
        except BaseException:
            # The pass must not wait for this thread: it goes on without any. The unit
            # it had stays ``busy``, so no other worker goes on past a lost step.
            with self._ready:
                self._broken = True
                self._ready.notify_all()
            raise

    def _take_steps(self) -> None:
        ready = self._ready
        while True:
            with ready:
                while True:
                    if self._closed or self._broken:
                        return
                    if (active := self._next_step()) is not None:
                        break
                    ready.wait()
                active.busy = True
                self._held += _STEP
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
            with ready:
                self._held -= _STEP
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
            self._held += len(out)
        # Last, since either ends the reads of the unit: its bytes are all there.
        active.done, active.failed = done, failed
        if failed or done:
            active.decompressor = None


class SerialSource(DelegatingStream):
    """The packed bytes that the decoder without threads reads. A read of bytes that
    already raised an error of the source, for a unit, raises that error, once."""

    readinto_passthrough = False
    peel_for_source_size = True

    def __init__(self, inner: BinaryIO) -> None:
        self._errors: deque[tuple[int, Exception]] = deque()
        super().__init__(inner)

    def replay(self, errors: Iterable[tuple[int, Exception]]) -> None:
        self._errors.extend(errors)

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self._errors and n and not self.closed:
            start, error = self._errors[0]
            if n < 0 or self._inner.tell() + n > start:
                self._errors.popleft()
                raise error
        return super().read(n)


class AheadStream(ReadOnlyIOStream):
    """The bytes of consecutive units, named by ``keys``, as one forward stream. With
    ``all_ahead`` false, the bytes after the units follow.

    ``serial`` decodes all these bytes without threads. It is opened with the stream, so
    that everything an open checks or raises is done there. It is read from the position
    reached to the end, once a unit fails or the units are used up with more bytes to
    come. Owned, and closed here. ``source`` is what it reads, where the errors kept for
    units go then.

    ``read(n)`` is full-count, as ``ArchiveStream`` requires of its inner stream. A read
    that raises keeps the bytes it had, for a retry with a smaller ``n``.
    """

    def __init__(
        self,
        ahead: DecodeAhead,
        keys: Iterable[AheadKey],
        serial: BinaryIO,
        source: SerialSource | None = None,
        *,
        all_ahead: bool = True,
    ) -> None:
        super().__init__()
        self._serial = serial
        self._source = source
        self._ahead = ahead
        self._keys = deque(keys)
        self._all_ahead = all_ahead
        self._on_serial = False
        self._position = 0  # Of the next byte not read from a unit or ``serial``.
        self._skipped = 0  # Bytes read from ``serial`` to reach ``_position``.
        self._kept = b""

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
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
                self._position += len(data)
                left -= len(data) if n > 0 else 0
        except BaseException:
            self._kept = b"".join(parts) + self._kept
            raise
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
        if not self._on_serial and not self._all_ahead:
            self._go_serial()
        return self._serial.read(n) if self._on_serial else b""

    def _go_serial(self) -> None:
        serial = self._serial
        if self._source is not None:
            # First, since getting to the position can read the bytes of one.
            self._source.replay(self._ahead.take_source_errors(self._keys))
        if serial.seekable():
            serial.seek(self._position)
        else:
            left = self._position - self._skipped
            while left:
                skipped = len(serial.read(min(left, _STEP)))
                if not skipped:
                    break
                self._skipped += skipped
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
