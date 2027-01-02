"""Demultiplex one forward-only decoded stream into consecutive member sub-streams.

A *solid block* — a 7z folder, or a RAR ``unrar p`` pipe — decodes to a single
forward-only (often non-seekable) byte stream whose members occupy consecutive,
known-size ranges. :class:`SolidBlockReader` owns that stream and hands out one member
sub-stream at a time, skipping forward **lazily**: the gap before a member is consumed
only when the *next* member is opened, so closing a never-advanced member costs nothing.
Closing the reader closes the block without draining.

Not the same as :class:`~archivey.internal.streams.streamtools.shared.SharedSource`
(independent seekable views) or :class:`~archivey.internal.streams.streamtools.locked.LockedStream`
(lock around seek+read on one handle). This class is deliberately forward-only.

``open_member(..., lazy=True)`` defers open/skip until the first read — so an
iterator that yields then closes an unselected member pays nothing.

A block that ends early is reported in two ways. A block that ends before a member's
start makes the skip to that member (:func:`skip_forward`, on ``open_member`` or a lazy
slice's first read) raise a plain :class:`EOFError` for the caller to translate. A block
that ends inside a member raises nothing: the member's ``read`` returns the bytes that
are there and then ``b""``. The caller must compare the bytes read with the member's
size (the ``ArchiveStream`` verifier does this when it has an ``expected_size``).

The closed / superseded / same-offset guards on :class:`_MemberSlice` are
defence-in-depth for this primitive's own contract. A data pass closes each member
stream before it moves on (``_iter_stream_members`` and ``_drive_pass_streams``), so no
public ``open_archive`` path holds two live slices at once.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import BinaryIO, Self

from archivey.internal.overrides import override
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.binaryio import OverReadError, read_blocking

_SKIP_CHUNK = 1 << 20  # 1 MiB


def skip_forward(
    stream: BinaryIO,
    count: int,
    *,
    on_chunk: Callable[[int], None] | None = None,
) -> None:
    """Read and discard exactly ``count`` bytes from a forward-only ``stream``.

    ``on_chunk`` is called with the length of each chunk as soon as it is read, so a
    caller tracking the stream position stays correct when a later ``read`` raises
    partway through the skip (a 7z folder decode error, a dying ``unrar`` pipe).

    Raises :class:`EOFError` if the stream ends before ``count`` bytes are consumed,
    :class:`BlockingIOError` if a non-blocking ``stream`` has nothing ready (a stall
    is not the end), and :class:`OverReadError` (a ``ValueError``) if a read returns
    more than it was asked for, since the skip would then pass its target.
    """
    remaining = count
    while remaining > 0:
        ask = min(remaining, _SKIP_CHUNK)
        chunk = read_blocking(stream, ask)
        if not chunk:
            raise EOFError("stream ended before the requested position")
        # Credited before the over-read check: a refused chunk has still left the
        # stream, and the caller's position must count it.
        if on_chunk is not None:
            on_chunk(len(chunk))
        if len(chunk) > ask:
            raise OverReadError(f"read({ask}) returned {len(chunk)} bytes: {stream!r}")
        remaining -= len(chunk)


class _MemberSlice(ReadOnlyIOStream):
    """One member's forward-only view over its owning reader's block stream.

    Non-owning: closing a member slice never closes the shared block — the
    :class:`SolidBlockReader` owns that. Reads are bounded to the member's declared size
    and flow through the reader so it always knows the block's position.

    When constructed with ``pending=True`` (``open_member(..., lazy=True)``), the
    skip-to-``offset`` runs on first read rather than at construction. Closing a
    slice never advances or drains the block — pending *and* already-positioned
    unread closes are free. The gap before the next member is consumed by the
    next ``open_member`` (or a pending slice's first read).
    """

    # close() reads it, even after a failed __init__.
    _on_close: Callable[[], object] | None = None

    def __init__(
        self,
        reader: SolidBlockReader,
        offset: int,
        size: int,
        *,
        pending: bool = False,
        on_close: Callable[[], object] | None = None,
    ) -> None:
        super().__init__()
        self._reader = reader
        self._offset = offset
        self._size = size
        self._remaining = size
        self._pending = pending
        self._on_close = on_close
        self._seq = reader._stamp()

    def _ensure_positioned(self) -> None:
        # Only read() calls this, after its own closed check.
        if not self._pending:
            return
        self._reader._advance_to(self)
        self._pending = False

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        try:
            return self._read(n)
        except BaseException as exc:
            self._reader._stopped_by(exc)
            raise

    def _read(self, n: int) -> bytes:
        self._ensure_positioned()
        # close() clears _current without marking slices closed. Check that
        # before the superseded test, or eager read() claims a later open_member()
        # that never happened. Lazy already raises here via _ensure_positioned.
        if self._reader._closed:
            raise ValueError("SolidBlockReader is closed")
        if self._reader._current is not self:
            raise ValueError("solid member superseded by a later open_member()")
        self._reader._check_count()
        if n == 0 or self._remaining <= 0:
            return b""
        if n < 0 or n > self._remaining:
            n = self._remaining
        data = self._reader._consume(n)
        self._remaining -= len(data)
        return data

    @property
    def _stream(self) -> BinaryIO:
        """The decoded block this member is a range of (shared with its other
        members), under the name a slice gives its source: how a check over the whole
        7z folder is found from a member's stream (``_folder_checks_under``)."""
        return self._reader._block

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if self._reader._closed:
            raise ValueError("SolidBlockReader is closed")
        if self._pending:
            return 0
        if self._reader._current is not self:
            raise ValueError("solid member superseded by a later open_member()")
        return self._size - self._remaining

    @override
    def close(self) -> None:
        if self.closed:
            return
        # Taken first: closing again after it raised does not call it twice.
        on_close, self._on_close = self._on_close, None
        try:
            if on_close is not None:
                on_close()
        finally:
            super().close()


class SolidBlockReader:
    """Hand out consecutive member sub-streams over one forward-only decoded block.

    ``open_member(offset, size)`` returns a forward-only stream for the member occupying
    ``[offset, offset + size)`` of the decoded block. Members must be opened in
    non-decreasing ``offset`` order; the reader skips forward from its current position to
    ``offset`` lazily, at open time, so a partially-read (or unread) member costs nothing
    until the next one is requested. Only one member is active at a time.

    Pass ``lazy=True`` to defer that open until the first read on the returned handle.
    ``open_member`` still rejects an ``offset`` behind the current position immediately,
    before any read. Closing a lazy
    handle without reading never skip-decodes. Eager and lazy both return the same
    :class:`_MemberSlice` type — no extra wrapper layer.

    Closed / superseded / same-offset guards on the returned handle are
    defence-in-depth for this primitive. A data pass closes each member stream before
    it moves on (``_iter_stream_members`` and ``_drive_pass_streams``), so no public
    path holds two live slices at once.

    ``refusal`` is asked about each exception that stops a read or a skip. An interrupt
    (Ctrl-C) can land after the block gave bytes and before they are counted, and then
    ``_pos`` is wrong for good. The error it returns is raised by every later read and
    open; ``None`` means that the count still holds.

    ``position`` is where ``block`` stands, for a decode that starts part way: every
    offset stays one in the whole block. A reader that outlives a member's stream, to
    serve a later one, is told when that stream closes (``open_member``'s ``on_close``),
    and asks :attr:`position` and :attr:`spent` then.
    """

    def __init__(
        self,
        block: BinaryIO,
        *,
        position: int = 0,
        close_block: bool = True,
        refusal: Callable[[BaseException], Exception | None] | None = None,
    ) -> None:
        self._block = block
        self._close_block = close_block
        self._refusal = refusal
        self._refused: Exception | None = None
        self._pos = position  # where the block stands
        self._spent = False
        self._current: _MemberSlice | None = None
        self._closed = False
        self._seq = 0

    @property
    def position(self) -> int:
        """Where the block stands: the offset of the next byte read from it."""
        return self._pos

    @property
    def spent(self) -> bool:
        """Whether a read of the block raised or met its end, or an interrupt stopped one
        (``refusal``), so that the block has nothing more to give, or cannot be trusted
        to. Every later read and open is refused after an interrupt, even one that
        landed once the bytes were counted."""
        return self._spent or self._refused is not None

    def _stamp(self) -> int:
        self._seq += 1
        return self._seq

    def _stopped_by(self, exc: BaseException) -> None:
        """Note that ``exc`` stopped a read or a skip of the block."""
        if self._refusal is not None and self._refused is None:
            self._refused = self._refusal(exc)

    def _check_count(self) -> None:
        """Raise the ``refusal`` of an earlier read, if there was one."""
        if self._refused is not None:
            raise self._refused.with_traceback(None)

    def _check_can_open_at(self, offset: int) -> None:
        """Raise ``ValueError`` unless a member at ``offset`` can still be opened.

        That needs the reader to be open and ``offset`` not to be behind the bytes
        already consumed: the block is forward-only, so earlier data is gone.
        """
        if self._closed:
            raise ValueError("SolidBlockReader is closed")
        self._check_count()
        if offset < self._pos:
            raise ValueError(
                f"solid members must be opened in order: offset {offset} < "
                f"position {self._pos}"
            )

    def _advance_to(self, member: _MemberSlice) -> None:
        """Position the block at ``member`` and make it current.

        Shared by eager ``open_member`` and a pending slice's first read.
        ``_pos`` is credited per skipped chunk, so a ``read`` that raises mid-skip
        leaves it matching the bytes already pulled from the block.
        """
        self._check_can_open_at(member._offset)
        current = self._current
        # Offsets alone cannot order two slices at the same offset (a zero-size
        # member sharing its successor's start). A strictly newer claim wins.
        if current is not None and current is not member and current._seq > member._seq:
            raise ValueError("solid member superseded by a later open_member()")
        self._current = None
        self._skip_ahead(member._offset)
        self._current = member

    def _skip_ahead(self, offset: int) -> None:
        # Until the skip returns: whatever it raises leaves the block spent.
        spent, self._spent = self._spent, True
        skip_forward(self._block, offset - self._pos, on_chunk=self._credit)
        self._spent = spent

    def open_member(
        self,
        offset: int,
        size: int,
        *,
        lazy: bool = False,
        on_close: Callable[[], object] | None = None,
    ) -> BinaryIO:
        """The member at ``offset``, ``size`` bytes long. ``on_close`` is called once,
        when the returned stream closes; not when this call raises."""
        if lazy:
            self._check_can_open_at(offset)
            return _MemberSlice(self, offset, size, pending=True, on_close=on_close)
        slice_ = _MemberSlice(self, offset, size, pending=False)
        try:
            self._advance_to(slice_)
        except BaseException as exc:
            self._stopped_by(exc)
            raise
        slice_._on_close = on_close
        return slice_

    def skip_to(self, offset: int) -> int:
        """Read and discard the block up to ``offset``, or to its end when it ends
        first, and return the position reached. The member opened last, if any, can no
        longer be read. Nothing happens when ``offset`` is not ahead of the position."""
        if self._closed:
            raise ValueError("SolidBlockReader is closed")
        self._check_count()
        if offset > self._pos:
            self._current = None
            try:
                self._skip_ahead(offset)
            except EOFError:
                pass
            except BaseException as exc:
                self._stopped_by(exc)
                raise
        return self._pos

    def _credit(self, n: int) -> None:
        self._pos += n

    def _consume(self, n: int) -> bytes:
        # As in ``_skip_ahead``. ``n`` is never 0, so no bytes is the block's end.
        spent, self._spent = self._spent, True
        data = self._block.read(n)
        self._pos += len(data)
        self._spent = spent or not data
        return data

    def close(self) -> None:
        # No draining: whatever is left in the block is discarded with it.
        if self._closed:
            return
        self._closed = True
        self._current = None
        if self._close_block:
            self._block.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
