"""``ReadAheadStream`` — a read buffer that keeps a full-count inner's short-is-terminal rule.

``io.BufferedReader`` is the wrong buffer over a full-count stream that defers its
error. When a fill returns fewer bytes than the caller still wants, it fills again in
the same call. A decoder with deferred truncation returns the recoverable prefix on
one read and raises on the next, so that second fill moves the error into the call
and the prefix is lost.

This buffer reads its inner at most once per caller ``read``, and asks for at least
``buffer_size`` bytes each time. The inner is full-count: a short return is its end,
so the caller gets a short return too, and the error comes on the next call. When the
one fill raises and bytes from an earlier fill are still held, those bytes go to the
caller first and the error is raised on the next ``read``.

With ``fill_arrived``, each fill is the inner's ``read_ahead`` instead, for a codec
stream over a source that cannot seek. It asks for the bytes the caller still wants
and takes what the decoder's last feed gave past them, up to ``buffer_size``. So it
does not wait for bytes nobody asked for yet. Errors are as above.

With ``holds_errors=False``, for a buffer over the archive's own bytes, no error waits:
the read that meets it raises, and the bytes held stay buffered for the retry. Nothing
there is a decoder's recoverable prefix, and a short read of a header would pass for the
end of the archive.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import BinaryIO, Protocol, cast

from archivey.internal.caller_stop import is_interrupt
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_callers_source
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.streamtools.base import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    check_read_size,
    check_seek_args,
    read_blocking,
)

# Over an archive's own bytes, a read larger than the buffer also fills the buffer
# behind it, so the next header comes with the member before it: one read of the source,
# or one range request, for both. Past this size the copy that splits the two costs
# more.
_FILL_PAST = 64 << 10


class _ReadsAhead(Protocol):
    def read_ahead(self, need: int, n: int, /) -> bytes: ...


def _seek_to(stream: BinaryIO, target: int) -> bool:
    """Seek ``stream`` to ``target``. False when it cannot, without raising."""
    try:
        stream.seek(target)
    except (OSError, AttributeError, ValueError, io.UnsupportedOperation):
        return False
    return True


def _position_or_none(stream: BinaryIO) -> int | None:
    """Where ``stream`` is, or ``None`` when it cannot say, without raising."""
    try:
        return stream.tell()
    except (OSError, AttributeError, ValueError, io.UnsupportedOperation):
        return None


class ReadAheadStream(DelegatingStream):
    """Buffer reads of a full-count ``inner``, reading it at most once per ``read``.

    Owns ``inner``, as every :class:`DelegatingStream` does. Seekable when ``inner``
    is: a seek drops the buffer and any held error, then seeks ``inner``. A seek to
    a target the buffer still holds only moves within the buffer. When ``inner``
    cannot seek, ``seekable()`` returns False and every seek is refused, also one
    the buffer could serve: what a seek may do follows ``seekable()``, not how far
    the buffer happens to reach. A :meth:`read_arrived` fill is not kept in the
    buffer, so a seek back past it seeks ``inner``.

    ``rewind_oversize`` is for an inner whose seek is a pointer move. A read larger
    than the buffer then rewinds any prefetched tail and returns that one inner read.
    Joining the tail to a second read would copy the whole request. Leave it off for
    a codec: rewinding it re-decodes. If that read raises, the inner is moved just
    past the tail before the tail is returned, so the next read raises the error
    and does not return the tail again. A restore that fails raises now and
    returns nothing.

    ``ahead_limit`` gives the inner offset past which a fill reads only what the caller
    asked for: the ratio check under a TAR walk refuses what was decoded, and bytes
    nobody asked for must not bring the refusal.

    A fill that raises behind buffered bytes returns them and holds the error for
    the next read, except on a read to the end, an interrupt, or with
    ``holds_errors=False``: those raise at once and keep the bytes buffered for the
    retry (``_hold_behind``). Such a buffer is over the archive's own bytes, so a
    read that needs between one buffer and ``_FILL_PAST`` also asks for one buffer
    more and keeps it: one read of the source then brings a member and the header
    after it.
    """

    readinto_passthrough = False

    def __init__(
        self,
        inner: BinaryIO,
        buffer_size: int,
        *,
        rewind_oversize: bool = False,
        fill_arrived: bool = False,
        ahead_limit: Callable[[], float] | None = None,
        holds_errors: bool = True,
    ) -> None:
        # The buffered bytes are ``_buffer[_offset:]``: a read moves the offset and
        # copies only what it returns.
        self._buffer = b""
        self._offset = 0
        # The error of a fill that raised while bytes from an earlier fill were still
        # buffered: those bytes went to the caller first, and the next read raises it.
        # A seek drops it, as it drops the buffer.
        self._held: Exception | None = None
        # An exception from the caller's source or ``on_source_read`` (a stop) that a
        # fill raised. It is raised at once, never held behind buffered bytes, and
        # every later read raises it again, also one the buffer could answer. Only a
        # stop from ``on_source_read`` survives a seek: it holds for the whole file.
        # The caller's source failing clears there, and the next fill tries again.
        self._stop: KeptError | None = None
        self._buffer_size = buffer_size
        self._rewind_oversize = rewind_oversize
        self._ahead_limit = ahead_limit
        self._holds_errors = holds_errors
        # The inner's ``read_ahead`` (an ArchiveStream's, or an arrived view's) when
        # ``fill_arrived``.
        self._read_ahead: Callable[[int, int], bytes] | None = (
            cast("_ReadsAhead", inner).read_ahead if fill_arrived else None
        )
        super().__init__(inner)

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        n = check_read_size(n)
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if self._stop is not None:
            self._stop.raise_again()
        if self._held is not None:
            err, self._held = self._held, None
            raise err
        start = self._offset
        buffered = len(self._buffer) - start
        if 0 <= n <= buffered:
            self._offset = start + n
            return self._buffer[start : start + n]
        held = self._buffer[start:]
        # What the handler below needs to put the buffer right: the fill, once it
        # returned; the inner's position before a rewind; and whether an arm already
        # left the buffer true to the inner.
        data: bytes | None = None
        end: int | None = None
        settled = False
        try:
            self._buffer = b""
            self._offset = 0
            # The tail is shorter than this read. Rewinding it and reading once
            # returns the inner's own buffer; joining the two copies the request.
            if self._rewind_oversize and held and (n < 0 or n > self._buffer_size):
                # The rewind puts ``held`` back on the inner. ``end`` is where the
                # inner stands just past those bytes: a failed read must leave it
                # there before they are returned, or the next read delivers them
                # again. An inner that cannot say where it is does not rewind.
                end = _position_or_none(self._inner)
            if end is not None:
                try:
                    self._inner.seek(-len(held), io.SEEK_CUR)
                except (OSError, ValueError, io.UnsupportedOperation):
                    pass
                else:
                    try:
                        return read_blocking(self._inner, n)
                    except BaseException as err:
                        settled = True
                        if from_callers_source(err):
                            self._stop = KeptError.of(err)
                            raise
                        if _seek_to(self._inner, end):
                            self._hold_behind(held, err, n)
                            return held
                        raise
            need = n - buffered
            if n < 0:
                want = -1
            elif not self._holds_errors and self._buffer_size < need <= _FILL_PAST:
                want = need + self._buffer_size
            else:
                want = max(need, self._buffer_size)
            if self._ahead_limit is not None and want > need >= 0:
                room = self._ahead_limit() - self._inner.tell()
                if room < want:
                    want = max(need, int(room))
            # Where the inner stands just past ``held``. An interrupt (Ctrl-C) inside
            # the fill can land after a layer below took bytes and before it returned
            # them: ``held`` is then no longer the bytes just before the inner.
            before = _position_or_none(self._inner) if held else None
            try:
                if self._read_ahead is not None and n > buffered:
                    data = self._read_ahead(n - buffered, want)
                else:
                    data = read_blocking(self._inner, want)
            except BaseException as err:
                if from_callers_source(err):
                    self._stop = KeptError.of(err)
                    raise
                if not held:
                    raise
                settled = True
                if (
                    is_interrupt(err)
                    and before is not None
                    and _position_or_none(self._inner) != before
                    and not _seek_to(self._inner, before)
                ):
                    # The inner moved and cannot go back: with ``held`` buffered,
                    # ``tell()`` and the next read would name two places. Nothing is
                    # buffered, so the next read returns the inner's bytes from
                    # where it stands, which ``tell()`` then says too.
                    raise
                self._hold_behind(held, err, n)
                return held
            if n < 0 or len(data) <= n - buffered:
                return held + data
            take = n - buffered
            self._buffer = data
            self._offset = take
            return held + data[:take]
        except BaseException as err:
            if not settled and is_interrupt(err):
                self._after_interrupt(held, data, end)
            raise

    def _after_interrupt(
        self, held: bytes, data: bytes | None, end: int | None
    ) -> None:
        """Put the buffer right after an interrupt (Ctrl-C) stopped ``read`` between
        two of its steps: the caller received nothing, so the bytes the read had taken
        out of the buffer (``held``) and the fill that returned (``data``) are
        buffered again, and the next read returns them first.

        ``end`` is the inner's position before a rewind was tried. The inner then
        stands there, plus the fill, when ``held`` is not on it again. Anywhere else
        (rewound, or a read that was itself stopped part way), nothing is buffered:
        the next read returns the inner's bytes from where it stands.
        """
        kept = held if data is None else held + data
        if end is not None and _position_or_none(self._inner) != end + (
            0 if data is None else len(data)
        ):
            kept = b""
        self._buffer = kept
        self._offset = 0

    def _hold_behind(self, held: bytes, err: BaseException, n: int) -> None:
        """Hold ``err`` for the next read behind the buffered bytes ``held``, which
        this read returns, or raise it now with ``held`` still buffered.

        It raises now for a read to the end (``n < 0``): its caller expects every
        byte from that one call, and ``readall()`` drops the bytes of a read the
        next one raises after. It raises now for an interrupt too, which is not an
        error about the data. The bytes stay buffered, so the retry returns them
        first; the inner is already just past them. With ``holds_errors=False`` it
        always raises now.
        """
        if n < 0 or not self._holds_errors or not isinstance(err, Exception):
            self._buffer = held
            self._offset = 0
            raise err
        self._held = err

    def unread(self, data: bytes) -> None:
        """Put back ``data``, the bytes the last reads returned: the next read returns
        them first. For a caller that joins several reads and meets an error in a later
        one, so that its own retry starts with them."""
        self._buffer = data + self._buffer[self._offset :]
        self._offset = 0

    def read_arrived(self, n: int, /) -> bytes:
        """Between 1 and ``n`` bytes, or ``b""`` only at the end: the buffered bytes
        when there are any, else one fill. With ``fill_arrived`` that fill is what the
        decoder's next feed gives, so a consumer that reads until ``b""`` (a decoder
        fed from this buffer) never waits for bytes a held-open pipe has not sent."""
        if n <= 0:
            raise ValueError("n must be positive")
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        buffered = len(self._buffer) - self._offset
        if (
            buffered
            or self._held is not None
            or self._stop is not None
            or self._read_ahead is None
        ):
            return self.read(min(n, buffered) if buffered else n)
        # The buffer must hold the bytes just before the inner's position, which
        # this fill moves past: a seek back into it would land in older bytes.
        self._buffer = b""
        self._offset = 0
        try:
            return self._read_ahead(1, n)
        except BaseException as err:
            # As in ``read``: a stop from the caller's source holds for later reads.
            if from_callers_source(err):
                self._stop = KeptError.of(err)
            raise

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        offset, whence = check_seek_args(offset, whence)
        if not self.seekable():
            # Follows seekable(), even for a target the buffer still holds: what a
            # seek may do does not depend on how far the buffer happens to reach.
            raise io.UnsupportedOperation("seek on a stream that cannot seek")
        end = self._inner.tell() if self._buffer else 0
        if self._buffer and whence != io.SEEK_END:
            # A target inside the buffer moves the offset and leaves the inner where
            # it is, saving a seek on the inner.
            begin = end - len(self._buffer)
            target = offset if whence == io.SEEK_SET else begin + self._offset + offset
            if begin <= target <= end:
                self._offset = target - begin
                return target
        if whence == io.SEEK_CUR:
            # The inner is ahead of the caller by the bytes still in the buffer.
            offset -= len(self._buffer) - self._offset
        try:
            position = self._inner.seek(offset, whence)
        except BaseException:
            # The buffer holds the bytes just before the inner's position. A seek that
            # moved the inner before it raised breaks that: ``tell()`` then answers
            # where the inner is.
            if self._buffer and _position_or_none(self._inner) != end:
                self._buffer = b""
                self._offset = 0
            raise
        self._buffer = b""
        self._offset = 0
        self._held = None
        if self._stop is not None and not self._stop.source_callback:
            self._stop = None
        return position

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        return self._inner.tell() - (len(self._buffer) - self._offset)

    def nearest_resume_offset(self, target: int) -> int | None:
        # The buffer keeps the inner's offsets.
        return ask_resume_offset(self._inner, target)
