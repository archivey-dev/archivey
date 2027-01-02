"""The stream a TAR walk reads through when it has to look ahead or go back.

:class:`Window` keeps bytes around where the walk reads, over a codec stream or a
forward-only one; :class:`FileWindow` does the same over a plain file and reads only what
it is asked for. :class:`ReplayStream` serves bytes a walk had read past.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import BinaryIO, Protocol, Self

from archivey.internal.backends.tar.fields import BLOCKSIZE
from archivey.internal.overrides import override
from archivey.internal.salvage import WINDOW_SIZE

# How far one step of the second pass's checked look decodes (_scan_toward).
SCAN_STEP = 1 << 20
# The longest slice a plain file's window keeps (_FileSpan): a search's window or a
# look's step, with the rest of a header that starts in its last block.
_FILE_SLICE_MAX = max(WINDOW_SIZE, SCAN_STEP) + BLOCKSIZE
# How many slices a plain file's window keeps (_FileSpan).
_FILE_SLICES = 4


class ReplayStream:
    """``zeros`` zero bytes, then ``head``, then the rest of ``stream``: a walk's
    view of bytes it had read past, as stream_after_end serves them. The zeros are
    made as they are read, so a long span costs no memory."""

    def __init__(
        self,
        zeros: int,
        head: bytes,
        stream: BinaryIO,
        position: Callable[[], None],
    ) -> None:
        self._zeros = zeros
        self._head = head
        # Where the unread part of ``head`` starts: slicing it on every read would
        # copy a held span of megabytes once per block.
        self._at = 0
        self._stream = stream
        # Puts the stream where the replayed bytes end, once, before its first read.
        self._position: Callable[[], None] | None = position

    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a replayed TAR tail is read in sized steps")
        # Filled across the parts, so a short read means the end, as on the stream.
        n = min(size, self._zeros)
        self._zeros -= n
        out = bytes(n)
        if len(out) < size and self._at < len(self._head):
            end = self._at + size - len(out)
            out += self._head[self._at : end]
            self._at = min(end, len(self._head))
        if len(out) < size:
            if self._position is not None:
                self._position()
                self._position = None
            out += self._stream.read(size - len(out))
        return out


class RestartPoints(Protocol):
    """A codec stream's restart points, as a codec walk's window asks about them
    (``TarReader``'s ``_DecodeThroughSkips``)."""

    def jumps(self, target: int) -> bool:
        """Whether a seek forward to ``target`` would jump a restart point past
        where the stream stands, and so skip decoding the bytes in between."""
        ...

    def remembers(self, target: int) -> bool:
        """Whether the bytes at ``target`` were read ahead of the walk and kept, so
        that everything before them has been decoded once already
        (``SegmentedStream.remember``)."""
        ...


class Window:
    """A walk's stream that keeps bytes around where it reads: those a look ahead
    fetched before the walk reads them, and up to ``keep_behind`` of those it has
    read (:meth:`WalkStream.window`).

    The bytes it holds run from :attr:`start` to :attr:`end`, where the inner stream
    stands. A seek inside them moves only the read position, and :meth:`peek`
    copies out only what it returns, so a look ahead or a search that reads the
    same bytes again reads none of the inner stream again.

    A forward-only inner is only read forward. A seekable inner (a codec stream)
    is seeked back to an offset before the held bytes. Past them, it is seeked only
    when a restart point lies between the held bytes and the offset
    (:class:`RestartPoints`: bgzip, Seekable Zstandard): the seek then skips decoding
    the bytes in between, and keeps none of them. Otherwise the codec would decode those
    bytes on a seek anyway, so the window reads through to the offset and keeps the hold
    it is asked for. Every move stops at the stream's end, where a seek past it would
    count bytes no decoder produced (a size that lies past the end, which the ratio
    guard then refuses); a read through also learns where the stream ends.
    """

    def __init__(
        self,
        inner: BinaryIO,
        offset: int,
        *,
        head: bytes,
        seekable: bool,
        restarts: RestartPoints | None = None,
    ) -> None:
        self._inner = inner
        self._seekable = seekable
        self._restarts = restarts if seekable else None
        self._buf: bytearray | _FileSpan = bytearray(head)
        self._start = offset
        self._pos = offset
        # Bytes before the read position kept for a seek back: enough to give back
        # a held block, until salvage asks for more.
        self._keep = BLOCKSIZE
        # Where the inner stream ended, once a read of it came back empty.
        self.eof_at: int | None = None
        # The stream ends at or before this offset: a read right after a seek past
        # its end came back empty (_note_end).
        self.ended_by: int | None = None
        self._blind = False
        # The furthest end the held bytes had before a seek moved them.
        self._max_end = offset

    def _jumps(self, offset: int) -> bool:
        """Whether a seek of the inner to ``offset`` skips decoding to it."""
        return self._restarts is not None and self._restarts.jumps(offset)

    def remembers(self, offset: int) -> bool:
        """Whether a seek of the inner to ``offset`` finds bytes read ahead there
        (:meth:`RestartPoints.remembers`)."""
        return self._restarts is not None and self._restarts.remembers(offset)

    @property
    def furthest(self) -> int:
        """The furthest offset of the inner stream this window has read to."""
        return max(self._max_end, self.end)

    @property
    def start(self) -> int:
        return self._start

    @property
    def end(self) -> int:
        return self._start + len(self._buf)

    def keep_behind(self, count: int) -> None:
        self._keep = max(self._keep, count)

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if whence != 0:
            raise ValueError("a TAR walk's window seeks to offsets only")
        if self._start <= offset <= self.end:
            self._pos = offset
            return offset
        if offset > self.end and not self._jumps(offset):
            # Forward: the next read reads the inner on to it (_reach).
            self._pos = offset
            return offset
        assert self._seekable, "a forward-only window never goes back"
        self._inner.seek(offset)
        self._restart(offset)
        return offset

    def _restart(self, offset: int) -> None:
        self._max_end = max(self._max_end, self.end)
        self._buf = bytearray()
        self._start = self._pos = offset
        self.eof_at = None
        # A seek put the held bytes here, and nothing is read yet: when the stream
        # gives none, it ends at or before ``offset``, not exactly there.
        self._blind = True
        self.ended_by = None

    def _reach(self, offset: int) -> None:
        """Make the held bytes reach ``offset``, keeping none of what is passed."""
        self.skip_to(offset)
        self._pos = offset

    def skip_to(self, offset: int, keep: int = 0) -> None:
        """Move the held bytes forward to end at ``offset``, or at the stream's end
        if that comes first, keeping the last ``keep`` bytes before it, held ones
        included, and put the read position at their start. A codec with a restart
        point ahead is seeked there, keeping nothing; any other inner is read
        through (see the class docstring). On an error, the read position stays
        where it was, or moves up to the first held byte if that is later."""
        if offset <= self.end:
            return
        if self._jumps(offset):
            self._inner.seek(offset)
            self._restart(offset)
            return
        self._max_end = max(self._max_end, self.end)
        # Nothing is kept past what ``keep`` asks for, held bytes included: those
        # it covers stay, so a skip just past them, or past the stream's end, gives
        # none back that the window already had.
        self._drop_before(keep)
        try:
            while self.end < offset:
                data = self._inner.read(min(offset - self.end, 1 << 20))
                if not data:
                    self.eof_at = self.end
                    break
                self._buf += data
                self._drop_before(keep)
        except BaseException:
            # Codec damage, or any other error of the inner's read: the read position
            # may be before the held bytes now, where a read would take the bytes held
            # for the ones asked for.
            self._pos = max(self._pos, self._start)
            raise
        self._pos = self._start

    def _drop_before(self, keep: int) -> None:
        """Keep only the last ``keep`` held bytes."""
        drop = len(self._buf) - keep
        if drop > 0:
            del self._buf[:drop]
            self._start += drop

    def peek(self, offset: int, count: int) -> bytes:
        """Up to ``count`` bytes from ``offset`` (at or after :attr:`start`), fewer
        only where the stream ends, without moving the read position."""
        if offset < self._start:
            assert self._seekable, "a forward-only window never goes back"
            pos = self._pos
            self._inner.seek(offset)
            self._restart(offset)
            # The read position stays; a read past the held bytes seeks to it.
            self._pos = pos
        self._fill(offset + count)
        return _take(self._buf, offset - self._start, count)

    def _note_end(self) -> None:
        """A read of the inner came back empty at :attr:`end`: that is the stream's
        end, unless a seek put the held bytes there and nothing was read since, when
        the end is only known to be at or before it."""
        if self._blind and not self._buf:
            self.ended_by = self.end
        else:
            self.eof_at = self.end

    def _fill(self, offset: int) -> None:
        """Read the inner stream on until the held bytes reach ``offset`` or the
        stream ends."""
        while self.end < offset:
            data = self._inner.read(offset - self.end)
            if not data:
                self._note_end()
                return
            self._blind = False
            self._buf += data

    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a TAR walk's window is read in sized steps")
        if self._pos > self.end:
            self._reach(self._pos)
            if self._pos > self.end:
                # The stream ended before the read position.
                return b""
        out = _take(self._buf, self._pos - self._start, size)
        if len(out) < size:
            # One read of the inner for the rest, as a full-count stream does.
            data = self._inner.read(size - len(out))
            if not data:
                self._note_end()
            else:
                self._blind = False
            self._buf += data
            out += data
        self._pos += len(out)
        self._trim()
        return out

    def _trim(self) -> None:
        """Drop held bytes more than ``keep_behind`` before the read position, once
        they are a quarter of what is held (so each byte is moved a bounded number
        of times)."""
        drop = self._pos - self._keep - self._start
        if drop > 0 and drop >= max(len(self._buf) // 4, 1 << 16):
            del self._buf[:drop]
            self._start += drop


def _take(buf: bytearray | _FileSpan, at: int, count: int) -> bytes:
    """``count`` bytes of ``buf`` from index ``at``, fewer where it ends, copied
    once: a ``bytearray`` slice then ``bytes`` would copy them twice, and a
    search's window is 1 MiB."""
    if isinstance(buf, _FileSpan):
        return buf[at : at + count]
    # Both views are released here, the slice too: a view still open when the
    # window grows or trims ``buf`` makes that resize fail, and PyPy frees an
    # unreleased one only at a later collection.
    with memoryview(buf) as view, view[at : at + count] as part:
        return bytes(part)


class _FileSpan:
    """The bytes a :class:`FileWindow` holds, as the offsets they span in a plain
    file: nothing is read until a slice of them is asked for.

    The last :data:`_FILE_SLICES` slices read stay in memory, and a slice that starts
    inside one reads only what lies past it: a search that starts again just after a
    found header reads again the window the search before read, and a codec window
    serves that from its buffer, so a flood of found headers does not read the file once
    per header. More than one, because the look at the block after each found member's
    data reads elsewhere between two searches. Each slice is one asked for: a search's
    window, a look's step or a header. A slice longer than :data:`_FILE_SLICE_MAX`, such
    as a long PAX header's, is not kept, and one the window has moved past is dropped,
    so the window keeps at most :data:`_FILE_SLICES` times that."""

    def __init__(self, inner: BinaryIO, start: int, length: int = 0) -> None:
        self._inner = inner
        self.start = start
        self.length = length
        self._slices: list[tuple[int, bytes]] = []

    def __len__(self) -> int:
        return self.length

    def __getitem__(self, span: slice) -> bytes:
        lo, hi, _ = span.indices(self.length)
        if hi <= lo:
            return b""
        first, stop = self.start + lo, self.start + hi
        slices = self._slices
        for i, (at, held) in enumerate(slices):
            if at <= first < at + len(held):
                if stop <= at + len(held):
                    if i:
                        slices.insert(0, slices.pop(i))
                    if first == at and stop == at + len(held):
                        return held
                    return held[first - at : stop - at]
                del slices[i]
                # One copy: the held tail through a view, then what lies past it.
                with memoryview(held) as view:
                    out = b"".join(
                        (view[first - at :], self._read(at + len(held), stop))
                    )
                break
        else:
            out = self._read(first, stop)
        if len(out) <= _FILE_SLICE_MAX:
            slices.insert(0, (first, out))
            del slices[_FILE_SLICES:]
        return out

    def _read(self, first: int, stop: int) -> bytes:
        """The file's bytes from ``first`` to ``stop``, fewer only where it ends: a
        read that comes back short is read on."""
        inner = self._inner
        inner.seek(first)
        out = bytearray()
        while len(out) < stop - first:
            data = inner.read(stop - first - len(out))
            if not data:
                break
            out += data
        return bytes(out)

    def __iadd__(self, data: bytes) -> Self:
        # The codec window's read-through appends what it read; a file window
        # overrides every move that reads (FileWindow), so none appends here.
        raise AssertionError("a file window never holds bytes it read")

    def __delitem__(self, span: slice) -> None:
        assert span.start is None and span.step is None, "only a prefix is dropped"
        drop = min(span.stop, self.length)
        self.start += drop
        self.length -= drop
        start = self.start
        self._slices = [
            (at, held) for at, held in self._slices if at + len(held) > start
        ]


class FileWindow(Window):
    """A plain file's window: it holds the same offsets a codec stream's window
    would (:class:`Window`), so a salvage walk of a plain tar makes the same
    moves and the same two passes as one of the same tar compressed, but it reads
    only the bytes it is asked for, with a seek (:class:`_FileSpan`). A move
    forward reads nothing it passes, and the held bytes are read again from the
    file when asked for. ``size`` is the file's length: the held bytes stop there,
    and reaching it is the stream's end."""

    def __init__(self, inner: BinaryIO, offset: int, *, head: bytes, size: int) -> None:
        super().__init__(inner, offset, head=b"", seekable=True)
        self._size = size
        self._buf = _FileSpan(inner, offset, min(len(head), max(0, size - offset)))
        self._note_size()

    @override
    def _jumps(self, offset: int) -> bool:
        return offset > self.end

    @override
    def _restart(self, offset: int) -> None:
        super()._restart(offset)
        self._buf = _FileSpan(self._inner, offset)

    @override
    def skip_to(self, offset: int, keep: int = 0) -> None:
        if offset <= self.end:
            return
        stop = min(offset, self._size)
        if stop - keep > self.end:
            self._restart(stop - keep)
        self._fill(stop)
        self._drop_before(keep)
        self._pos = self._start

    @override
    def _fill(self, offset: int) -> None:
        stop = min(offset, self._size)
        if stop > self.end:
            buf = self._buf
            assert isinstance(buf, _FileSpan)
            buf.length += stop - self.end
            self._blind = False
        self._note_size()

    def _note_size(self) -> None:
        """Held bytes that reach the file's length reach its end, as a codec read
        that came back empty there would say."""
        if self.end >= self._size:
            self.eof_at = self._size

    @override
    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a TAR walk's window is read in sized steps")
        if self._pos > self.end:
            self._reach(self._pos)
            if self._pos > self.end:
                return b""
        self._fill(self._pos + size)
        out = _take(self._buf, self._pos - self._start, size)
        self._pos += len(out)
        self._trim()
        return out
