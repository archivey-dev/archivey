"""Pass-through stream wrappers that count bytes or seeks.

Used for:

- *Compressed input pressure* (:class:`CountingReader`) — how many compressed bytes a
  decompressor has pulled from a source whose total size is not knowable (live
  decompression-ratio guard in ``dev-docs/topics/extraction.md``).
- *Decompressed output volume* (:class:`OutputCountingStream`) — bytes leaving a
  decode stage, for the benchmark solid-block invariant.
- *Source seek storms* (:class:`SeekCountingStream`) — ``seek`` calls on the
  archive-facing handle, for the benchmark seek axis.
- *A nest's account* (:class:`BudgetDrawStream`) — bytes leaving a decode stage, drawn
  from the account every reader of a nest shares
  (:class:`~archivey.internal.nesting.NestDraws`).

Measurement wrappers share a :class:`~archivey.internal.measurement.ByteCounter` /
:class:`~archivey.internal.measurement.SeekCounter` so multiple layers can feed one
archive-level total. They are installed only when measurement is enabled.
"""

from __future__ import annotations

import contextlib
import io
from typing import TYPE_CHECKING, BinaryIO, cast

from archivey.exceptions import ResourceLimitError
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.resume import ask_resume_offset, tell_expected_seek
from archivey.internal.streams.streamtools import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_cheap_size,
    ask_seek_is_expensive,
    read_blocking,
    readinto_or_read,
    readinto_via_read,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.listing_limits import StageDraws
    from archivey.internal.measurement import ByteCounter, SeekCounter
    from archivey.internal.nesting import NestDraws
    from archivey.internal.streams.readahead import _ReadsAhead


class CountingReader(DelegatingStream):
    """Wrap ``inner`` and count the total number of bytes returned by reads.

    Both read paths keep the count current: ``read`` counts what it returns and ``readinto``
    counts what it fills, so the zero-copy ``readinto`` fast path stays fast (no intermediate
    ``bytes`` object) instead of being routed through ``read``. The count reflects bytes
    *pulled from the source*; with a decompressor reading fixed-size chunks it overshoots the
    strictly-decoded amount by at most one read, which is negligible against the output of a
    real decompression bomb.

    It sets no ``forwards_verification``: it wraps a compressed archive input, and a raw
    source has no check of its own to forward.
    """

    def __init__(self, inner: BinaryIO) -> None:
        super().__init__(inner)
        self._bytes_read = 0

    @property
    def bytes_read(self) -> int:
        return self._bytes_read

    @property
    def seek_is_expensive(self) -> bool:
        """The inner's answer. Without it a probe takes a seek to the end of a
        decompressing source for a pointer move, and decodes all of the source."""
        return ask_seek_is_expensive(self._inner)

    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        data = read_blocking(self._inner, n)
        self._bytes_read += len(data)
        return data

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        self._checkClosed()
        n = readinto_or_read(self._inner, b)
        self._bytes_read += n
        return n


class OutputCountingStream(DelegatingStream):
    """Wrap a decoded (or stored) stream and add every delivered byte to ``counter``.

    Used for the benchmark ``bytes_decompressed`` axis. Unlike :class:`CountingReader`,
    this feeds a shared :class:`~archivey.internal.measurement.ByteCounter` so folder-level
    and member-level wrappers can share one archive total when needed.
    """

    # Counts bytes and changes none of them: the verification level looks through.
    forwards_verification = True

    def __init__(self, inner: BinaryIO, counter: ByteCounter) -> None:
        super().__init__(inner)
        self._counter = counter

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        data = read_blocking(self._inner, n)
        self._counter.add(len(data))
        return data

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        self._checkClosed()
        n = readinto_or_read(self._inner, b)
        self._counter.add(n)
        return n

    def nearest_resume_offset(self, target: int) -> int | None:
        # Measurement wrapper around decoded output; preserve the inner's offset space.
        return ask_resume_offset(self._inner, target)


class SeekCountingStream(DelegatingStream):
    """Wrap a source stream and count every ``seek`` call on ``counter``.

    ``read`` / ``readinto`` are pass-through (no byte counting). Installed only when
    measurement is on so the non-measure path pays nothing.

    ``peel_for_source_size`` is True: this wrapper sits on archive-facing handles
    and does not change their cheap size, so ``source_byte_size`` looks through it
    the same way with measurement on or off. Do not copy this onto
    :class:`OutputCountingStream` — that one sits on decompressors.
    """

    peel_for_source_size = True

    def __init__(self, inner: BinaryIO, counter: SeekCounter) -> None:
        super().__init__(inner)
        self._counter = counter

    @override
    def seek(self, offset: int, whence: int = 0, /) -> int:
        self._checkClosed()
        self._counter.record()
        return self._inner.seek(offset, whence)

    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)


class BudgetDrawStream(DelegatingStream):
    """Wrap a decoded (or stored) stream and draw every delivered byte from a shared
    nest's account (:class:`~archivey.internal.nesting.NestDraws`), as
    :class:`OutputCountingStream` counts them.

    A read that could cross the limit asks the decoder for at most one byte past
    what is left, not the rest of the member, and under a limit a read is served in
    steps (``budget._step()``), each sized and drawn on its own; ``read_ahead`` is
    capped the same way. How far a nest can pass the cap is on
    :class:`~archivey.internal.nesting.NestDraws`.

    A forward seek past the furthest offset the stream has reached draws the gap: a
    decoder serves it by decoding the bytes it skips, up to the stream's end. When the
    size is known, the seek draws it, or is refused before the decoder moves, drawing
    nothing, if it does not fit. When it is not (a compressed member not yet read to
    its end), a seek under a limit reads through the gap in drawn steps
    (:meth:`_read_toward`), since it cannot tell a gap that is data from one past the
    end, and some decoders decode the gap in the seek itself. With no limit the read
    after the seek draws what it finds: the gap is ``_pos`` past ``_reach`` until then.
    """

    # Changes no bytes and no positions: verification and resume offsets are the
    # inner's, as for ``OutputCountingStream``.
    forwards_verification = True

    def __init__(self, inner: BinaryIO, budget: NestDraws | StageDraws) -> None:
        super().__init__(inner)
        self._budget = budget
        self._pos = 0
        # The furthest offset drawn, by a read or a seek.
        self._reach = 0
        self._end: int | None = None  # the end, once a seek here met it
        # Bytes a read to the end took and drew in its earlier steps, when a later
        # step raised: the next read returns them first. ``_pos`` is past them, the
        # caller is not.
        self._unread = b""
        # What a later step of a sized read raised, after earlier ones returned bytes:
        # that read returned them short, and the next one raises this, as the decoder
        # does when it is asked for the whole count at once (ADR 0014).
        self._failure: Exception | None = None

    def _known_end(self) -> int | None:
        size = self.try_get_size()
        return self._end if size is None else size

    def _read_toward(self, target: int | None) -> None:
        """Read from the furthest offset reached, where the caller has put the inner
        stream, to ``target`` (``None``: the end), in drawn steps, so it stops at the
        stream's end or one byte past the budget."""
        self._pos = self._reach
        most = self._budget._step()
        while target is None or self._pos < target:
            want = most if target is None else min(target - self._pos, most)
            data = read_blocking(self._inner, self._budget._read_cap(want))
            if not data:
                self._end = self._pos
                return
            self._draw(len(data))

    def _cross_gap(self, target: int) -> None:
        """Put ``_pos`` at ``target``, past ``_reach`` in a stream whose end is not known,
        after reading the gap (:meth:`_read_toward`). The inner stream stays where the
        reads stopped: at ``target``, at an end before it, or at a failure. Its own seek
        could decode the rest uncounted, so after a failure the next read tries the gap
        again."""
        try:
            self._read_toward(target)
        finally:
            self._pos = target

    def _seek_past_end(self, target: int, before: int) -> None:
        """The inner stream's own answer to a seek past the end just met. If it raises,
        the position is ``before`` again, or the end when that cannot be reached."""
        assert self._end is not None
        try:
            self._pos = self._inner.seek(target)
        except BaseException:
            self._pos = self._end
            with contextlib.suppress(Exception):
                self._pos = self._inner.seek(before)
            raise

    def _draw(self, n: int) -> None:
        """Move past the ``n`` bytes a read returned, and draw those past ``_reach``
        with the gap before them. A read that found no bytes past a seek's gap draws
        the gap only up to an end that is known."""
        start = self._pos if n else min(self._pos, self._known_end() or 0)
        gap = max(0, start - self._reach)
        self._pos += n
        self._reach = max(self._reach, start + n)
        self._budget._draw_bytes(gap + n)

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._pos - len(self._unread)

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        self._checkClosed()
        if self._unread:
            # Drawn already: served even when the room has run out since.
            return self._read_unread(-1 if n is None else n)
        failure, self._failure = self._failure, None
        if failure is not None:
            raise failure
        budget = self._budget
        budget._check_bytes_left()
        if n is None:
            n = -1
        room = budget._bytes_room()
        unread_gap = n and room is not None and self._pos > self._reach
        if unread_gap and self._known_end() is None:
            # The decoder failed in the gap of the last seek.
            self._inner.seek(self._reach)
            self._cross_gap(self._pos)
            room = budget._bytes_room()
        most = budget._step()
        if room is None or 0 <= n <= min(room, most):
            data = read_blocking(self._inner, n)
            self._draw(len(data))
            return data
        if n >= 0:
            return self._read_in_steps(n, most)
        parts: list[bytes] = []
        while True:
            step = budget._read_cap(most)
            try:
                data = read_blocking(self._inner, step)
            except BaseException as exc:
                # The steps before it are kept for the next read: a read that raises
                # returns nothing, and its retry must not start past them. A stop
                # from ``on_source_read`` is the caller's and raises again from every
                # later read, so nothing is kept for it.
                if not from_source_callback(exc):
                    self._unread = b"".join(parts)
                # The frame's own list goes first: the raise's traceback keeps it.
                parts.clear()
                raise
            # A refusal here drops the step it drew: every later read raises it again.
            self._draw(len(data))
            if not data:
                return b"".join(parts)
            parts.append(data)

    def _read_in_steps(self, n: int, most: int) -> bytes:
        """``read(n)`` for a count over one step (``most``), or over what is left."""
        parts: list[bytes] = []
        while n > 0:
            step = self._budget._read_cap(min(n, most))
            try:
                data = read_blocking(self._inner, step)
            except Exception as exc:
                # A limit stops the read at once, and so does a caller's own stop.
                if (
                    not parts
                    or isinstance(exc, ResourceLimitError)
                    or from_source_callback(exc)
                ):
                    raise
                self._failure = exc.with_traceback(None)
                break
            except BaseException:
                self._unread = b"".join(parts)
                raise
            self._draw(len(data))  # raises if it took the last byte and one
            parts.append(data)
            n -= len(data)
            if len(data) < step:
                # Full count: a short return is the end, as from the decoder itself.
                break
        return b"".join(parts)

    def _read_unread(self, n: int) -> bytes:
        """``read(n)`` that returns the bytes a failed read kept first (``_unread``),
        and keeps them, with any it reads after, if that read raises."""
        unread = self._unread
        if 0 <= n <= len(unread):
            self._unread = unread[n:]
            return unread[:n]
        self._unread = b""
        before = self._pos
        try:
            more = self.read(-1 if n < 0 else n - len(unread))
        except BaseException:
            if self._pos - len(self._unread) == before:
                # The failed read kept every byte it took: the old ones go first.
                self._unread = unread + self._unread
            else:
                # It dropped bytes past them (a refused draw, a caller's stop), and
                # every later read raises again: they no longer sit right before the
                # position, so they go too.
                self._unread = b""
            raise
        return unread + more

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        self._checkClosed()
        return readinto_via_read(self, b)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if self._failure is not None:
            before = self._pos
            position = self._seek(offset, whence)
            if self._pos != before:
                self._failure = None
            return position
        unread = self._unread
        if unread:
            if whence == io.SEEK_CUR:
                # The decoder is past the kept bytes, the caller is not.
                offset, whence = self._pos - len(unread) + offset, io.SEEK_SET
            before = self._pos
            self._unread = b""
            try:
                return self._seek(offset, whence)
            except BaseException:
                # A seek refused before the decoder moved leaves them for the next
                # read; one that moved it leaves them behind.
                if self._pos == before:
                    self._unread = unread
                raise
        return self._seek(offset, whence)

    def _seek_inner(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """The inner stream's seek. One that raises may have moved it part of the way,
        which only that stream knows, so ``_pos`` follows it."""
        try:
            return self._inner.seek(offset, whence)
        except BaseException:
            with contextlib.suppress(Exception):
                self._pos = self._inner.tell()
            raise

    def _seek(self, offset: int, whence: int) -> int:
        budget = self._budget
        room = budget._bytes_room()
        end = self._known_end()
        if whence == io.SEEK_END and end is None and room is not None:
            self._seek_inner(self._reach)
            self._read_toward(None)
            end = self._end
        if room is not None:
            target = offset
            if whence == io.SEEK_CUR:
                target += self._pos
                if target >= 0:
                    offset, whence = target, io.SEEK_SET
            elif whence == io.SEEK_END:
                target += end or 0
            if end is not None:
                # Past the end there is nothing to decode.
                gap = min(target, end) - self._reach
                if gap > room:
                    # Refused before the decoder decodes the gap. Nothing was decoded,
                    # so nothing is drawn: the room stays for other reads.
                    budget._refuse_bytes(gap, "a seek")
            elif target > self._reach:
                if not self.seekable():
                    raise io.UnsupportedOperation("seek")
                before = self._pos
                # Outside the ``try``: a stream that cannot be positioned fails the
                # seek, as with no limit.
                self._seek_inner(self._reach)
                try:
                    self._cross_gap(target)
                except Exception as exc:
                    # Damage in the gap is for the next read to raise, as with no limit.
                    if isinstance(exc, ResourceLimitError) or from_source_callback(exc):
                        raise
                    return self._pos
                if self._end is not None and self._end < target:
                    self._seek_past_end(target, before)
                return self._pos
        self._pos = self._seek_inner(offset, whence)
        if end is None:
            if whence != io.SEEK_END:
                return self._pos  # with no limit the next read draws the gap
            # The decoder went to the end to answer.
            end = self._end = self._pos - offset
            gap = end - self._reach
        else:
            gap = min(self._pos, end) - self._reach
        if gap > 0:
            self._reach += gap
            budget._draw_bytes(gap)
        return self._pos

    def read_ahead(self, need: int, n: int, /) -> bytes:
        """The decoder's ``read_ahead``, drawn and capped like a read: at most one
        byte past the room, even when ``need`` is more, so that byte's draw raises
        rather than the decoder filling the whole ``need``. A ``need`` over one step is
        a plain read, which goes in steps."""
        if self._failure is not None:
            return self.read(need)  # raises it
        if self._unread:
            # The kept bytes first; ``read(need)`` waits for no more than ``need``.
            return self._read_unread(min(max(need, len(self._unread)), n))
        most = self._budget._step()
        if need > most or self._pos > self._reach:
            return self.read(need)
        cap = self._budget._read_cap(min(n, most))
        data = cast("_ReadsAhead", self._inner).read_ahead(min(need, cap), cap)
        self._draw(len(data))
        return data

    def try_get_size(self) -> int | None:
        """The inner stream's cheap size, as ``ArchiveStreamImpl.size`` asks it."""
        return ask_cheap_size(self._inner)

    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)

    def expect_seek_to(self, offset: int) -> None:
        tell_expected_seek(self._inner, offset)
