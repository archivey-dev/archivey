"""The stream a TAR walk reads, and where it stands in it.

:class:`WalkStream` owns the stream of one ``TarWalker``: the position, the block read
ahead, the window a look ahead or a salvage search reads through (``tar/window.py``),
and what the walk has learned of the stream's end. :class:`ForwardSlice` reads one
member's data through it.
"""

from __future__ import annotations

import errno
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO, cast

from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    TruncatedError,
)
from archivey.internal.backends.tar.fields import BLOCKSIZE, MAX_OFFSET
from archivey.internal.backends.tar.window import (
    FileWindow,
    ReplayStream,
    RestartPoints,
    Window,
)
from archivey.internal.caller_stop import is_interrupt, lost_bytes_on_interrupt
from archivey.internal.overrides import override
from archivey.internal.salvage import SearchPlace
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.decompressor_stream import _LARGE_READ_STEP
from archivey.internal.streams.streamtools import read_within_reach
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.kept import KeptBytes

# The read step for what the walk reads and a header sizes: an extended header, the
# data area a forward-only walk skips (``_discard``), and a link's declared data span
# it scans for zeros (``_read_zeros``). A declared size is attacker-chosen, so it is
# never one read. The skip stays at this step: on a compressed source it is bound by
# the decoder (1 MiB measured no faster listing a compressed tar of 1 MiB members), on
# an uncompressed one buffered reads are cheap, and a smaller step over-reads less at
# the end of a short archive.
READ_STEP = 64 * 1024

# The read step for member data a consumer reads through the walk (``ForwardSlice``)
# from a stream of unknown length: still a bound on the allocation a declared size can
# cause, at 1 MiB. It matches the piece the member verifier's sized drain reads
# (``verify._SIZED_DRAIN_CHUNK``, which is this constant too), so one such piece is one
# read here, not sixteen reads and a join as at 64 KiB. A caller's larger read is still
# split.
DATA_READ_STEP = _LARGE_READ_STEP

# What a filesystem answers to a seek past the offsets it supports (ext4 for a
# base-256 size of 2**62): the archive is shorter than that offset, as GNU tar reports.
_SEEK_RANGE_ERRNOS = frozenset((errno.EINVAL, errno.EOVERFLOW))

# How far a walk reads to tell that a damaged header's size lands on the archive's
# trailer: the end-of-archive marker and only zeros after it, to the end. GNU tar pads
# to its 10240-byte record; 1 MiB is the trailing scan RAR uses for the same question.
CLEAN_END_SCAN = 1 << 20

# The bytes before the block it checks that a forward-only walk holds to confirm a
# damaged header: the maintainer's ruling for a pipe (2026-11-21).
FORWARD_HOLD = 4 << 20


class HoldExceeded:
    """The span a forward-only look ahead would hold is past :data:`FORWARD_HOLD`."""


HOLD_EXCEEDED = HoldExceeded()


@dataclass(frozen=True)
class SearchSpace:
    """Where a salvage search at some offset of the walk's stream runs: the offset
    space of the stream segment that offset is in (salvage step 6, design §5).

    A compressed TAR whose stream a damaged unit split into segments is walked in one
    offset space (``codecs.segmented.SegmentedStream``): segment 1 at the decoded
    stream's own offsets, each later one from an ``origin`` of its own. A search's
    records and its search position count from that origin, in ``segment``;
    ``known`` says whether that is the decoded stream's own offset
    (``RegionSkippedContext.decoded_offset_known``). ``phase`` is where the 512-byte
    blocks fall, as an offset from the origin modulo 512, or ``None`` while it is not
    proven: the bytes lost before a later segment have no known size, so its first
    search runs at every byte offset (:func:`tar_unaligned_header_search`) and the
    walk realigns to a header that makes a member, for the chain it starts. ``end``
    is where the segment's offsets end: a size that points past it points past the
    segment's bytes, whatever segment is mounted there (:meth:`WalkStream.seek`). A
    stream that is not segmented (``WalkStream.spaces`` is ``None``) has the default
    space: origin 0, phase 0, no end. Segment 1 of a segmented stream has origin 0 and
    phase 0, and its ``end``."""

    origin: int = 0
    segment: int | None = None
    phase: int | None = 0
    known: bool = True
    end: int | None = None

    def place(self, layer: str) -> SearchPlace:
        """This space of ``layer``, as the search driver names it."""
        return SearchPlace(layer, segment=self.segment, decoded_offset_known=self.known)


_ONE_SPACE = SearchSpace()


class WalkStream:
    """The stream a :class:`TarWalker` reads, and where it stands.

    A seekable stream is seeked to what the walk asks for; a forward-only one is read
    through, in steps, and never goes back. ``stream_pos`` is where the walk counts
    the stream to be. A caller that reads member data on a seekable stream may move it
    (each step of the walk seeks back); on a forward-only stream it reads through
    :class:`ForwardSlice`, whose reads are counted here.
    """

    __slots__ = (
        "_chain_from",
        "_eof_at",
        "_held_block",
        "_hold_from",
        "_position_lost",
        "_restarts",
        "_search_damage",
        "_zero_tail",
        "hold",
        "seekable",
        "size",
        "spaces",
        "stream",
        "stream_pos",
        "win",
    )

    def __init__(
        self,
        stream: BinaryIO,
        *,
        seekable: bool,
        size: int | None = None,
        restarts: RestartPoints | None = None,
    ) -> None:
        self.stream = stream
        self.seekable = seekable
        # The codec stream's restart points (bgzip, Seekable Zstandard): a move past
        # the window that one lets skip decoding seeks, and keeps nothing behind.
        self._restarts = restarts
        # Byte length of the archive when it is a fact (a plain file). A read is then
        # clamped to what the file holds, so one member is one read. Unknown (a
        # compressed stream, a test buffer) keeps the stepped read.
        self.size = size
        self.stream_pos = 0  # forward-only: bytes consumed from the stream so far
        # Set when an interrupt stopped a read and the walk cannot read those bytes
        # again (a forward-only walk, or a stream that cannot say where it stands):
        # every later read raises (``raise_lost_position``).
        self._position_lost = False
        # How many bytes past where the walk stands a look ahead may hold.
        self.hold = FORWARD_HOLD
        # While :meth:`clean_tail` runs for a far look (TarWalker.salvage_confirms):
        # where the hold counts from.
        self._hold_from: int | None = None
        # Forward-only: a block read ahead and not yet used, with its offset: the block
        # after a link header with a size, which such a walk cannot read twice. A
        # seekable walk reads it again: a caller may move that stream between calls,
        # and the header loop reads an extended header's records from where the
        # stream stands after its block.
        self._held_block: tuple[int, bytes] | None = None
        # The stream as a window (Window, or FileWindow on a plain file), once a
        # look ahead on a forward-only walk or any salvage search needs one.
        self.win: Window | None = None
        # Where the stream ends, once a read short of a limit has shown it.
        self._eof_at: int | None = None
        # What the clean-end checks know of the zeros before the stream's end, as
        # (end, start, exact): the bytes from start to end are all zero, and with
        # exact the byte before start is not (:meth:`_zeros_before`).
        self._zero_tail: tuple[int, int, bool] | None = None
        # The search space of an offset (:class:`SearchSpace`), when the stream is a
        # damaged compressed stream walked segment after segment; ``None``: one space.
        self.spaces: Callable[[int], SearchSpace] | None = None
        # On such a stream: the codec damage that ended the bytes the last search
        # read, short of what it asked for (:meth:`salvage_read`).
        self._search_damage: CorruptionError | None = None
        # On such a stream: an offset in the segment the walk is in, where the last
        # search started or found its header. A size never moves the walk to
        # another segment (:meth:`seek`).
        self._chain_from = 0

    def seek(self, offset: int) -> None:
        if offset > MAX_OFFSET:
            raise CorruptionError(
                f"TAR archive asks for offset {offset}, past any file's size"
            )
        if self.seekable:
            target = offset
            if self.spaces is not None:
                # A size that points past the end of the segment the walk is in
                # points past that segment's bytes, not into the next segment: the
                # read there reads the segment's own stream past what it holds, so
                # the walk ends where the segment ends whatever is mounted after it.
                # Only a search moves the walk to another segment (_chain_from).
                end = self.space(self._chain_from).end
                if end is not None and offset >= end:
                    target = end - 1
            try:
                self.stream.seek(target)
            except (OverflowError, ValueError) as exc:
                raise CorruptionError(
                    f"TAR archive asks for offset {offset}, which the source cannot "
                    "seek to"
                ) from exc
            except OSError as exc:
                if exc.errno in _SEEK_RANGE_ERRNOS:
                    raise TruncatedError(
                        f"TAR archive is truncated: it ends before offset {offset}"
                    ) from exc
                raise
            self.stream_pos = offset
            return
        self._discard(offset - self.stream_pos)

    def _discard(self, count: int) -> None:
        assert count >= 0, "a forward-only walk never goes back"
        while count:
            want = min(count, READ_STEP)
            self.raise_lost_position()
            before = self.stream_pos
            got = -1
            try:
                got = len(self.stream.read(want))
                self.stream_pos = before + got
            except BaseException as exc:
                if is_interrupt(exc):
                    self._recount_after_interrupt(before, got, exc)
                raise
            count -= got
            # Only an empty read is the cut: after a short one the loop reads again,
            # so that an error the stream holds for its next read (a codec's verdict
            # on the bytes after those it handed back) comes out as itself.
            if not got:
                raise TruncatedError(
                    f"TAR archive is truncated: a member's or header's data "
                    f"runs to offset {self.stream_pos + count}, but the archive ends at "
                    f"{self.stream_pos}"
                )

    def read(
        self,
        size: int,
        step: int = READ_STEP,
        give_back: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """Read ``size`` bytes, in ``step`` pieces when the end is not known.

        When a later piece raises, the pieces before it have left the stream: they
        go to ``give_back``, which must count them as read (``stream_pos``).
        """
        end = self.size
        # ``end`` is a fact, so clamping cannot hide bytes the file really holds.
        # Without it a declared size is read in steps: one joined copy per member
        # larger than the step.
        remaining = None if end is None else max(0, end - self.stream_pos)
        if self._position_lost:
            self.raise_lost_position()
        before = self.stream_pos
        got = -1
        try:
            data = read_within_reach(
                self.stream, size, remaining=remaining, step=step, give_back=give_back
            )
            got = len(data)
            self.stream_pos = before + got
            return data
        except BaseException as exc:
            if is_interrupt(exc):
                self._recount_after_interrupt(before, got, exc)
                if got > 0 and not self.seekable and lost_bytes_on_interrupt(exc):
                    # Counted, and stopped before the caller had them: a
                    # forward-only walk cannot read them again.
                    self._position_lost = True
            raise

    def _recount_after_interrupt(
        self, before: int, got: int, exc: BaseException
    ) -> None:
        """Keep ``stream_pos`` true after an interrupt (Ctrl-C) stopped a read.

        It can land after the stream gave bytes and before the line that counts
        them, here (``got`` is then known) or in any layer below: a decoder, a
        read-ahead buffer, a count, a limit.

        A walk that seeks asks the stream where it stands, and its next step seeks
        from there. A forward-only walk cannot ask for bytes again, and no answer
        from below makes up for that: a layer that lost bytes between its own read
        and its count answers with a position that looks right. So such a walk
        refuses to read on after any interrupt whose count it does not have.
        """
        if got >= 0:
            self.stream_pos = before + got
            return
        if not self.seekable:
            # A stop of the caller's own is kept below and raised again by every
            # later read: the walk must not answer for it with its own refusal.
            if lost_bytes_on_interrupt(exc):
                self._position_lost = True
            return
        try:
            self.stream_pos = self.stream.tell()
        except (OSError, AttributeError, ValueError):
            # ``io.UnsupportedOperation`` is both an OSError and a ValueError.
            self._position_lost = True

    def raise_lost_position(self) -> None:
        if self._position_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this TAR archive: an interrupt stopped a read "
                "part way, and this walk cannot read those bytes again. "
                "Open the archive again."
            )

    def read_block(self, offset: int) -> bytes:
        held = self._held_block
        if held is not None:
            self._held_block = None
            # Held only at _pos, the next header's offset, which is what the header
            # loop asks for next; any other offset would be a read back on a
            # forward-only stream.
            assert held[0] == offset, (held[0], offset)
            return held[1]
        self.seek(offset)
        return self.read_header_bytes(BLOCKSIZE)

    def peek_block(self, offset: int) -> bytes:
        """The block at ``offset``, where the next header starts, for the next
        :meth:`read_block` to read too: a forward-only stream holds it."""
        held = self._held_block
        if held is not None:
            assert held[0] == offset, (held[0], offset)
            return held[1]
        block = self.read_block(offset)
        if not self.seekable:
            self.hold_block(offset, block)
        return block

    def hold_block(self, offset: int, block: bytes) -> None:
        """Keep ``block``, just read at ``offset``, for the next :meth:`read_block`."""
        self._held_block = (offset, block)

    def drop_held_block(self) -> None:
        """No later read asks for the held block: the walk ended, or starts again
        somewhere else."""
        self._held_block = None

    def read_header_bytes(self, size: int) -> bytes:
        """Read ``size`` bytes of a header: a header block, an extended header or a
        block of a sparse map.

        A short read is the end (ADR 0014), but a codec stream hands back the bytes
        before damage and raises on the next read. So after a short read this reads
        once more: a held codec error raises as itself, where a corrupt compressed
        TAR would otherwise read as cut inside a header (a warning or
        ``TruncatedError`` on a seekable source, where a pipe raises the codec's
        error). The bytes that read would drop do not matter: a short header ends
        the walk either way.
        """
        data = self.read(size)
        if data and len(data) < size:
            data += self.read(size - len(data))
        return data

    def read_zeros(self, count: int) -> tuple[bool, int]:
        """Read up to ``count`` bytes from the current position, stopping after the
        first chunk with a non-zero byte or at the end of the stream. Return whether
        every byte read is zero, and how many bytes were read."""
        read = 0
        while read < count:
            chunk = self.read(min(count - read, READ_STEP))
            read += len(chunk)
            if chunk.count(0) != len(chunk):
                return False, read
            if not chunk:
                break
        return True, read

    def check_data_present(self, end: int) -> None:
        """On a seekable stream, raise unless the byte before ``end`` exists.

        A seek past the end succeeds, so a data area (a member's, or a global
        header's) that the archive cuts short would otherwise read as a clean end.
        ``tarfile`` makes the same check.
        """
        if not self.seekable:
            return
        self.seek(end - 1)
        if not self.read(1):
            raise TruncatedError(
                f"TAR archive is truncated: a member's or header's data runs to "
                f"offset {end}, past the end of the archive"
            )

    def replay_from(self, zeros: int, head: bytes, resume: int) -> ReplayStream:
        """``zeros`` zero bytes and ``head``, the bytes the walk read up to
        ``resume``, then the stream from ``resume``. The stream is moved there only
        when the replay reaches it, with a forward seek: a seekable stream may have
        been moved since."""
        return ReplayStream(zeros, head, self.stream, lambda: self.seek(resume))

    # Where the stream stands, when something other than a read or a seek of this
    # class moved it. Nothing outside this class assigns these fields
    # (tests/test_tar_walk_stream.py).

    def count_read(self, count: int) -> None:
        """``count`` bytes left the stream in a read that then raised, and the caller
        has them (``read``'s ``give_back``)."""
        self.stream_pos += count

    def lose_position(self) -> None:
        """Bytes were counted that reached nobody: every later read raises
        (:meth:`raise_lost_position`)."""
        self._position_lost = True

    @contextmanager
    def moving_window(self) -> Generator[Window, None, None]:
        """The window, for a look that moves it itself (``Window.skip_to``). On the
        way out, also when codec damage ended the look, the stream stands where its
        window does. A member's stream then reads on only when that is still the start
        of its data (:meth:`ForwardSlice.in_place`)."""
        window = self.window()
        try:
            yield window
        finally:
            self.stream_pos = window.tell()

    def go_back_to(self, offset: int) -> bool:
        """Stand at ``offset``, when the window still keeps it; ``False``, with the
        stream where it was, when that would go back before what it keeps."""
        window = self.window()
        if offset < window.start:
            return False
        window.seek(offset)
        self.stream_pos = offset
        return True

    def restart_at(self, offset: int) -> None:
        """The walk starts again at ``offset``, where a search found a header: a block
        held for the walk before it is not read, and sizes now keep to the segment
        ``offset`` is in (:meth:`seek`). The next read moves the stream."""
        self._chain_from = offset
        self.drop_held_block()

    def start_search(self, start: int) -> None:
        """A salvage search starts at ``start``: it reads through the window, which
        keeps the hold behind it, and in the segment ``start`` is in."""
        self.window().keep_behind(self.hold)
        self._search_damage = None
        self._chain_from = start

    # Looking ahead ------------------------------------------------------------

    def window(self) -> Window:
        """The stream as a :class:`Window`, wrapped the first time it is needed,
        with the held block given back to it: the next read reads that block
        again."""
        window = self.win
        held = self._held_block
        self._held_block = None
        if window is None:
            offset, head = held if held is not None else (self.stream_pos, b"")
            if self.seekable and self.size is not None:
                # A plain file: the window reads only what it is asked for.
                window = FileWindow(self.stream, offset, head=head, size=self.size)
            else:
                window = Window(
                    self.stream,
                    offset,
                    head=head,
                    seekable=self.seekable,
                    restarts=self._restarts,
                )
            self.stream = cast(BinaryIO, window)
            self.win = window
        elif held is not None:
            window.seek(held[0])
        if held is not None:
            self.stream_pos = held[0]
        return window

    def look_ahead(self, pos: int, count: int) -> bytes | HoldExceeded:
        """Up to ``count`` bytes from ``pos`` on, without moving the walk.

        A seekable walk with no window seeks; the next read seeks back anyway. A
        forward-only walk, and a random-access salvage walk once it has a window, read
        through their window (:class:`Window`), which keeps the bytes for the walk's
        later reads, so the member's data stays readable through :meth:`open_data`, and
        copies out only the ``count`` bytes asked for. Such a walk looks no further than
        :data:`FORWARD_HOLD` bytes past where it stands, the maintainer's ruling for
        a pipe (2026-11-21); past that it returns
        :data:`HOLD_EXCEEDED`.
        """
        if self.seekable and self.win is None:
            self.seek(pos)
            return self.read_header_bytes(count)
        if self._beyond_hold(pos):
            return HOLD_EXCEEDED
        return self.peek(pos, count)

    def far_look(self, pos: int) -> bool:
        """Whether a random-access salvage walk moves its window forward to ``pos``
        (a plain file seeks, a codec stream decodes): past the hold, or where the
        block there was read ahead, since filling the window up to it would decode
        the bytes before it again."""
        win = self.win
        return (
            self.seekable
            and win is not None
            and (self._beyond_hold(pos) or win.remembers(pos))
        )

    def _beyond_hold(self, pos: int) -> bool:
        held = self._held_block
        start = held[0] if held is not None else self.stream_pos
        if self._hold_from is not None:
            start = max(start, self._hold_from)
        return pos - start > self.hold

    def peek(self, pos: int, count: int) -> bytes:
        if self.size is not None:
            count = max(0, min(count, self.size - pos))
        return self.window().peek(pos, count)

    # The stream's end ---------------------------------------------------------

    def clean_tail(
        self, pos: int, least: int, hold_from: int | None = None
    ) -> bool | HoldExceeded:
        """Whether the stream from ``pos`` to its end holds at least ``least`` bytes,
        no more than :data:`CLEAN_END_SCAN`, and only zeros.

        The answer reads what no earlier answer read, so a walk that asks at every
        member reads each byte once. An end the walk knows (a file's size, or a read
        that came back short) more than the scan away answers at once. Otherwise one
        byte past the scan's span says whether the stream ends within it. The zeros
        before the end are scanned once (:meth:`_zeros_before`). Only the stream's
        end counts as its end: a look ahead cut short by the walk's hold is
        :data:`HOLD_EXCEEDED`. That hold counts from ``hold_from`` when it is given and
        lies past where the walk stands.
        """
        self._hold_from = hold_from
        try:
            return self._clean_tail(pos, least)
        finally:
            self._hold_from = None

    def _clean_tail(self, pos: int, least: int) -> bool | HoldExceeded:
        end = self._end_within(pos)
        if isinstance(end, HoldExceeded):
            return end
        if end is None or not least <= end - pos <= CLEAN_END_SCAN:
            return False
        return self._zeros_before(pos, end)

    def _end_within(self, pos: int) -> int | None | HoldExceeded:
        """Where the stream ends when that is at most :data:`CLEAN_END_SCAN` bytes
        past ``pos``; ``None`` when it ends later."""
        limit = pos + CLEAN_END_SCAN
        end = self.size if self.size is not None else self._eof_at
        if end is None:
            if self.seekable and self.win is None:
                self.seek(limit)
                if self.read(1):
                    return None
                self.seek(pos)
                end = pos + len(self.read_header_bytes(CLEAN_END_SCAN))
            else:
                if self._beyond_hold(pos):
                    return HOLD_EXCEEDED
                if self.peek(limit, 1):
                    return None
                window = self.window()
                if window.eof_at is None:
                    # The stream ends at or before where a seek put the window.
                    assert window.ended_by is not None, (
                        "a window read short only at its end"
                    )
                    return window.ended_by if window.ended_by <= limit else None
                end = window.eof_at
            self._eof_at = end
        return end if end <= limit else None

    def _zeros_before(self, pos: int, end: int) -> bool | HoldExceeded:
        """Whether every byte from ``pos`` to ``end``, the stream's end, is zero.
        Reads only the bytes before those an earlier call scanned (``_zero_tail``)."""
        tail = self._zero_tail
        start, exact = (end, False) if tail is None or tail[0] != end else tail[1:]
        if pos >= start:
            return True
        if exact:
            return False
        look = self.look_ahead(pos, start - pos)
        if isinstance(look, HoldExceeded):
            return look
        if len(look) < start - pos:
            return False
        data = look.rstrip(b"\0")
        self._zero_tail = (end, pos + len(data), bool(data))
        return not data

    def ends_before(self, end: int) -> bool:
        """Whether the stream is known to end before ``end``: its length is a fact,
        or a seekable stream read without a window has no byte at ``end - 1``.
        A forward-only walk answers ``False``: it would have to read up to there."""
        if self.size is not None:
            return self.size < end
        if self._eof_at is not None:
            return self._eof_at < end
        if not self.seekable or self.win is not None:
            return False
        self.seek(end - 1)
        return not self.read(1)

    def past_end(self, pos: int) -> bool:
        """Whether ``pos`` is past the archive's end, as far as the
        walk knows it: a file's size, or where a read of the stream came back
        short. Called after :meth:`TarWalker.salvage_confirms`, whose look reads there."""
        end = self.size
        if end is None:
            end = self._eof_at
        if end is None and self.win is not None:
            end = self._eof_at = self.win.eof_at
            if end is None:
                end = self.win.ended_by
        if end is None and self.seekable and self.win is None and pos > 0:
            # A seekable stream of unknown length: the byte before ``pos`` says.
            self.seek(pos - 1)
            return not self.read(1)
        return end is not None and pos > end

    # Salvage (ArchiveyConfig(salvage=...)) --------------------------------------

    def space(self, offset: int) -> SearchSpace:
        """The search space ``offset`` is in (:class:`SearchSpace`)."""
        spaces = self.spaces
        return _ONE_SPACE if spaces is None else spaces(offset)

    def salvage_read(self, offset: int, size: int) -> bytes:
        """``size`` bytes from ``offset``, fewer only where the stream ends.

        On a stream with segments (:attr:`spaces`), codec damage ends the read where
        it is, as the layer's end would, and is kept for the reader
        (:meth:`take_search_damage`): a segment's search examines the bytes before
        the damage that ends the segment, those the window holds included, then the
        walk moves to the next one."""
        self.seek(offset)
        if self.spaces is None:
            return self.read_header_bytes(size)
        # The bytes the window holds first: a read that asks for more reads
        # the codec for the rest, and its damage would drop them with it.
        window = self.win
        held = 0 if window is None else max(0, min(size, window.end - offset))
        data = self.read(held) if held else b""
        try:
            # One step a read: a read of several steps that meets the damage in
            # its last drops the full steps before it.
            while len(data) < size:
                more = self.read(min(size - len(data), READ_STEP))
                if not more:
                    break
                data += more
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            self._search_damage = exc
        return data

    def take_search_damage(self) -> CorruptionError | None:
        """The codec damage that ended the bytes the last search read, once
        (:meth:`salvage_read`); ``None`` when the bytes ended with the stream or
        the search found a header."""
        damage, self._search_damage = self._search_damage, None
        return damage


class ForwardSlice(ReadOnlyIOStream):
    """Forward-only reads of one member's data area, counted by its walker.

    A read that fails after earlier read steps took bytes from the stream keeps
    them (:class:`KeptBytes`), and the next read returns them first, so a retry
    returns every byte or raises again.
    """

    def __init__(
        self,
        io: WalkStream,
        start: int,
        length: int,
        on_cut: Callable[[TruncatedError], None],
    ) -> None:
        super().__init__()
        self._io = io
        # Told of the error when the archive ends inside the data.
        self._on_cut = on_cut
        self._start = start
        self._length = length
        # Bytes taken from the walk's stream, kept bytes included.
        self._done = 0
        self._kept = KeptBytes()

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._done - len(self._kept.data)

    def in_place(self) -> bool:
        """Whether the walk is still where this stream reads next."""
        return self._io.stream_pos == self._start + self._done

    def _give_back(self, data: bytes) -> None:
        # The bytes left the walk's stream: count them there and here, and keep
        # them for the next read.
        self._io.count_read(len(data))
        self._done += len(data)
        self._kept.data += data

    @override
    def read(self, size: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed TAR member stream")
        kept = self._kept
        whole = size is None or size < 0
        error = kept.error
        if error is not None and (whole or not kept.data):
            kept.error = None
            try:
                raise error
            finally:
                # Else the raise's traceback holds this frame and the frame the error.
                del error
        io = self._io
        # Before the place check: a walk that lost its position is not in place, and
        # the caller did not move it.
        io.raise_lost_position()
        if not self.in_place():
            raise ValueError(
                "TAR member data is no longer readable: the walk has moved on"
            )
        held = kept.data
        if held and not whole and (size <= len(held) or error is not None):
            return kept.take(size)
        left = self._length - self._done
        want = left if whole else min(size - len(held), left)
        # The kept bytes stay kept until this read has its data: ``_give_back`` adds
        # the bytes of a read that failed part-way behind them. ``done`` and ``data``
        # let the interrupt arm set the same state whichever line it stopped.
        done = self._done
        data: bytes | None = None
        try:
            data = io.read(want, DATA_READ_STEP, self._give_back)
            self._done = done + len(data)
            kept.data = b""
        except Exception as exc:
            if whole or not held:
                raise
            # A sized read returns the kept bytes and the next read raises, as a
            # sized read returns the bytes before an error (full count), so a reader
            # in sized steps reaches every byte before the error.
            kept.error = exc
            # The error's traceback keeps this frame: it must not hold the bytes
            # returned, which the caller may drop before the next read.
            del held
            return kept.take()
        except BaseException as exc:
            if data is not None:
                # An interrupt after the read returned: its bytes are kept behind
                # those already kept, and the next read returns them all.
                self._done = done + len(data)
                kept.data = held + data
            elif lost_bytes_on_interrupt(exc) and not self.in_place():
                # The walk counted bytes that never reached this stream: they are
                # gone, and the walk says so from its next read on.
                io.lose_position()
            raise
        if held:
            data = held + data
            want += len(held)
            del held
        if whole and data and len(data) < want:
            # A read with no size asks for the whole member, so the error at the cut
            # belongs in this call and the bytes before it are not returned. The next
            # read raises a decoder's deferred error, or gets no bytes.
            # When that read raises, they are kept for the retry.
            try:
                rest = io.read(want - len(data), DATA_READ_STEP, self._give_back)
            except BaseException as exc:
                kept.data = data + kept.data
                if lost_bytes_on_interrupt(exc) and not self.in_place():
                    io.lose_position()
                raise
            self._done += len(rest)
            data = b""
        if data and len(data) < want:
            # A short read is the end (ADR 0014). The bytes go to the caller now, and
            # the next read, which gets none, raises.
            return data
        if len(data) < want:
            error = TruncatedError(
                "TAR archive is truncated inside a member's data at offset "
                f"{io.stream_pos}"
            )
            self._on_cut(error)
            raise error
        return data
