"""Keep what a seekable member stream decodes, so a seek back reads it and decodes nothing.

A member stream opened with ``open_archive(seekable_members=True)`` serves a backward
seek by decoding again from the nearest resume point, often the start of the member.
An inner ZIP read through a bzip2 member decodes that member once for each of its
own seeks back (the ``public-open-nested`` change, design D2: 25 s for reverse-order
reads of a 6 MB inner ZIP against 0.5 s through a copy).

:class:`KeptRangesStream` sits between the member's public handle and its decoder. It
keeps the ranges the decoder produces, the first 8 MiB in memory and the rest in one
temporary file, and serves a read from them where it can. Where it cannot, it
positions the decoder: on from where it stands when nothing closer is known, else at
the decoder's nearest resume point. Bytes decoded on the way to the target are kept
too, since they were decoded anyway; bytes already kept are not written again.

It starts in one of two modes (maintainer ruling 12-14, Q1b):

- ``keep_from_start=False``, for ``reader.open()``: nothing is kept, and every call
  goes straight to the decoder, until the caller's first seek to before the furthest
  offset decoded (a seek archivey makes itself, such as ``verify()``'s return to
  where the caller stood, runs under :func:`quiet_seeks` and does not count). That
  seek decodes again, as before; from then on the stream keeps. A stream read
  forward only writes nothing (the fsspec filesystem opens every archive with
  ``seekable_members=True``).
- ``keep_from_start=True``: keeps from the first byte, for a stream whose reader is
  known to seek: ``ArchiveReader.open_nested`` (:meth:`KeptRangesStream.for_nested`)
  puts one above the member's public stream, which may not seek at all. With a
  ``reopen`` callable it can still serve every seek: kept bytes serve one back, and
  where none are kept it opens the member again and decodes from its start.

Every kept byte is charged before it is written, to the nest's allowance
(``SpoolLimits.max_seek_bytes``, :meth:`NestDraws.reserve_seek_bytes`). A charge
that gets less than it asked keeps less, and the stream stops growing until room
comes back; nothing raises for lack of room. A temporary file that cannot be
created or written stops the keeping for good, and that write's charge is given
back: keeping only saves decoding. :meth:`close` gives every charge back and removes
the file.

Charges toward the decode limits stay where they are: the decoder below this layer
draws what it decodes, once per decode, and a read served from kept bytes draws
nothing.
"""

from __future__ import annotations

import bisect
import contextlib
import io
import tempfile
from collections.abc import Callable, Generator
from contextvars import ContextVar
from typing import TYPE_CHECKING, BinaryIO, cast

from archivey.internal.overrides import override
from archivey.internal.streams.resume import ask_seek_resume_offset
from archivey.internal.streams.streamtools import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    hold_output,
    read_blocking,
    resolve_seek,
    source_byte_size,
)

if TYPE_CHECKING:
    from archivey.internal.nesting import NestDraws

__all__ = ["KeptRangesStream", "quiet_seeks", "seek_room_ran_out"]

_QUIET: ContextVar[bool] = ContextVar("archivey_kept_ranges_quiet", default=False)


@contextlib.contextmanager
def quiet_seeks() -> Generator[None]:
    """Seeks made inside are archivey's own, not the caller's (``verify()``'s return
    to where the caller stood): they move the decoder and never start the keeping.
    Only a caller's seek back says the stream will seek again."""
    token = _QUIET.set(True)
    try:
        yield
    finally:
        _QUIET.reset(token)


# The owner (``owner=``) of the nearest keeping layer up this thread's call chain when
# that layer's allowance ran out; ``None`` when it did not.
_ROOM_SHORT: ContextVar[object | None] = ContextVar(
    "archivey_kept_ranges_room_short", default=None
)


def seek_room_ran_out(owner: object | None) -> bool:
    """Whether the read or seek running now on this thread comes from a keeping layer
    of ``owner`` whose allowance granted less than it asked: a stream under it (the
    member stream, or a 7z folder stream under that) that must decode again names the
    allowance in its rewind report. A layer under the stream that reports is asked
    directly (``room_short``).

    Only the nearest keeping layer counts, and only for its own reader: a reader that
    caller code runs from there (a callback, a source's ``read()``) reports its own
    allowance."""
    return owner is not None and _ROOM_SHORT.get() is owner


@contextlib.contextmanager
def _marked_room_short(owner: object | None) -> Generator[None]:
    token = _ROOM_SHORT.set(owner)
    try:
        yield
    finally:
        _ROOM_SHORT.reset(token)


_COUNT_KEPT: ContextVar[bool] = ContextVar(
    "archivey_kept_ranges_count_kept", default=False
)


@contextlib.contextmanager
def counting_kept() -> Generator[None]:
    """Resume queries made inside count kept bytes
    (:meth:`KeptRangesStream.nearest_resume_offset`): whether a member stream one
    level up needs its own keeping is asked this way, since bytes this layer keeps
    cost it no decoding."""
    token = _COUNT_KEPT.set(True)
    try:
        yield
    finally:
        _COUNT_KEPT.reset(token)


# Kept bytes held in memory per stream before the rest goes to the temporary file:
# the value RAR file-copy sources use (``backends/rar/copy_sources.py``). A tuning
# value that never changes what a read returns; memory bytes count toward the
# allowance as the file's do.
_MEMORY_FIRST = 8 << 20
# Bytes asked of the decoder per step when this layer reads on its own account: a
# read to the end, or the bytes between where the decoder stands and a seek target.
_STEP = 1 << 20


class KeptRangesStream(DelegatingStream):
    """A seekable member's decoded stream, keeping the ranges it decodes.

    ``reserve(n)`` charges up to ``n`` bytes and returns how many it charged;
    ``release(n)`` gives charged bytes back. :meth:`for_nest` builds one over a
    reader's nest allowance.
    """

    # Every read goes through ``read``, which picks kept bytes or the decoder.
    readinto_passthrough = False
    # A seek here may decode (``archivey.internal.source.seek_is_expensive``): asked
    # when an archive is opened from this stream (``open_nested``).
    seek_is_expensive = True
    # Changes no byte and no position: the decoder's proofs are the member's.
    forwards_verification = True

    def __init__(
        self,
        inner: BinaryIO,
        *,
        reserve: Callable[[int], int],
        release: Callable[[int], None],
        keep_from_start: bool,
        reopen: Callable[[], BinaryIO] | None = None,
        needs_keeping: Callable[[], bool] | None = None,
        owner: object | None = None,
    ) -> None:
        # Every field ``close()`` reads is set before ``DelegatingStream.__init__``,
        # whose ``is_seekable(inner)`` can raise.
        # A fresh stream of the same member, at its start: how a decoder that cannot
        # seek gets back to a range not kept. ``None``: the inner seeks.
        self._reopen = reopen
        # Whose layer this is: the reader's diagnostics collector, which the streams
        # under it report through (``seek_room_ran_out``).
        self._owner = owner
        # Asked once, at the first byte to keep: whether the member needs decoding.
        # One stored as-is seeks for free and keeps nothing.
        self._needs_keeping = needs_keeping
        self._reserve = reserve
        self._release = release
        self._keeping = keep_from_start
        # The caller's position, while keeping. Before that, the decoder's position
        # is the caller's and this layer only watches.
        self._pos = 0
        # Where the decoder stands, or ``None`` when a failed call may have moved it:
        # the next use asks it with a seek.
        self._inner_pos: int | None = 0
        # The furthest offset the decoder has decoded to, from bytes it handed over
        # (or a size it reported): never from a seek result, which may lie past the
        # end. Finding the end starts here.
        self._high = 0
        # ``_high`` when the reads that ``hold_output`` announced started.
        self._high_before_hold = 0
        # The furthest offset a seek has sent the decoder to, past the end included.
        # Before keeping, a seek back before it or ``_high`` starts keeping.
        self._reached = 0
        # Kept ranges, sorted and disjoint: member offsets ``[start, end)`` and where
        # each starts in the store (memory first, then the file, as one address space).
        self._starts: list[int] = []
        self._ends: list[int] = []
        self._where: list[int] = []
        self._memory = bytearray()
        self._file: BinaryIO | None = None
        self._stored = 0  # bytes written to the store, all charged
        # Set by a seek that let the decoder go back itself and then started keeping:
        # (where it landed, where the decoder restarted). Cleared by the next call.
        self._flipped_resume: tuple[int, int] | None = None
        # Keeping turned off for a member read in place (``_keeping_off``).
        self._in_place = False
        # A charge came back short: seeks into what was not kept decode again.
        self._room_short = False
        # The store failed (no temporary file, a full disk): nothing more is kept.
        self._store_failed = False
        # An error a sized read met after bytes it returned: the next read raises it.
        self._held_error: Exception | None = None
        super().__init__(inner)

    @classmethod
    def for_nest(
        cls,
        inner: BinaryIO,
        nest: NestDraws,
        *,
        keep_from_start: bool,
        owner: object | None = None,
    ) -> BinaryIO:
        """``inner``, keeping its decoded ranges within ``nest``'s allowance; ``inner``
        itself when the allowance is ``0``."""
        if nest.max_seek_bytes == 0:
            return inner
        return cls(
            inner,
            reserve=nest.reserve_seek_bytes,
            release=nest.release_seek_bytes,
            keep_from_start=keep_from_start,
            owner=owner,
        )

    @classmethod
    def for_nested(
        cls,
        inner: BinaryIO,
        nest: NestDraws,
        reopen: Callable[[], BinaryIO],
        needs_keeping: Callable[[], bool],
        *,
        owner: object | None = None,
    ) -> KeptRangesStream:
        """The stream an archive inside a member is read from (``open_nested``):
        keeps from the first byte, seeks whether or not ``inner`` can, and goes back
        to a range not kept with ``inner``'s own seek or, when it has none, with a
        fresh stream from ``reopen()``. The member is opened as under
        ``seekable_members=True``, so the built-in formats give a decoder that seeks;
        the reopen covers one that does not (a backend's decoder built for forward
        reads only). With ``max_seek_bytes=0`` it keeps nothing and every seek back
        decodes again."""
        return cls(
            inner,
            reserve=nest.reserve_seek_bytes,
            release=nest.release_seek_bytes,
            keep_from_start=True,
            reopen=reopen,
            needs_keeping=needs_keeping,
            owner=owner,
        )

    @override
    def seekable(self) -> bool:
        return self._reopen is not None or super().seekable()

    @override
    def _checkClosed(self) -> None:
        super()._checkClosed()
        if self._reopen is not None and self._inner.closed:
            # The member stream was closed under this one: its reader closed. Kept
            # bytes are not served past that, as a file's are not after close.
            raise ValueError("I/O operation on closed file.")

    # --- What the public handle asks --------------------------------------------

    @property
    def keeping(self) -> bool:
        """Whether the stream keeps what it decodes now."""
        return self._keeping

    @property
    def kept_bytes(self) -> int:
        """Bytes held now, in memory and in the file."""
        return self._stored

    @property
    def room_short(self) -> bool:
        """Whether the allowance has refused a byte this stream wanted to keep."""
        return self._room_short

    def redecode_resume(self, target: int, before: int) -> int | None:
        """Where decoding would restart to read from ``target`` back up to ``before``,
        or ``None`` when every byte in between is kept (a seek back that decodes
        nothing). For the backward-seek report (``STREAM_REWIND_REDECOMPRESSES``)."""
        if not self._keeping:
            return ask_resume_offset(self._inner, target) or 0
        flipped = self._flipped_resume
        if flipped is not None and flipped[0] == target:
            # The seek that started keeping let the decoder go back itself: its
            # restart is the one this layer no longer sees.
            return flipped[1]
        gap = self._first_unkept(target)
        if gap >= before:
            return None
        return self._restart_offset(gap)[0] or 0

    @override
    def nearest_resume_offset(self, target: int) -> int | None:
        """The decoder's own resume point for ``target``; kept bytes do not count.

        What is kept depends on what was read before (detection's reads included), so
        a probe that asks whether a seek is cheap (``seeks_to_end_are_cheap``) would
        fill metadata, such as ``gzip.isize``, on one open and not on another. The
        backward-seek report asks :meth:`redecode_resume`, which does count them.

        Inside :func:`counting_kept`, a ``target`` this layer serves without decoding
        answers ``target``: kept, or not read yet while keeping, so kept when read.
        A member stream of an archive read from this stream (a stored member one
        level up a chain of nested archives) then keeps nothing of its own."""
        if _COUNT_KEPT.get() and self._serves_without_decoding(target):
            return target
        return ask_resume_offset(self._inner, target)

    def _serves_without_decoding(self, target: int) -> bool:
        if not self._keeping or self._in_place or self._store_failed:
            return False
        if self._kept_index(target) is not None:
            return True
        furthest = max(self._high, self._ends[-1] if self._ends else 0)
        return target >= furthest and not self._room_short

    def try_get_size(self) -> int | None:
        return source_byte_size(self._inner)

    def decode_to(self, target: int) -> int:
        """Decode forward to ``target`` (``binaryio.decode_to``); the position reached.

        Before keeping, the decoder answers, with its own ``decode_to`` when it has
        one (a decoder in another process sends back only the position). While
        keeping, the bytes on the way are kept.
        """
        self._checkClosed()
        if not self._keeping:
            own = getattr(self._inner, "decode_to", None)
            if own is not None:
                try:
                    reached = cast("int", own(target))
                except BaseException:
                    self._inner_pos = None
                    raise
                self._inner_pos = reached
                self._high = max(self._high, reached)
                return reached
        self.seek(target)
        if self.read(1):
            return target + 1
        return self.seek(0, io.SEEK_END)

    # --- Reads ------------------------------------------------------------------

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        self._checkClosed()
        self._flipped_resume = None
        if not self._keeping:
            if self._inner_pos is None:
                self._inner_pos = self._inner.tell()
            return self._inner_read(-1 if n is None else n)
        held = self._held_error
        if held is not None:
            self._held_error = None
            try:
                raise held
            finally:
                del held
        if n is None or n < 0:
            return self._read_to_end()
        return self._read_sized(n)

    def read_ahead(self, need: int, n: int, /) -> bytes:
        """At least ``need`` bytes unless the member ends first: ``read(n)`` here."""
        del need
        return self.read(n)

    def hold_output(self, held: bool) -> bool:
        """The decoder's, until this layer keeps bytes: a kept byte could not be taken
        back at an earlier end."""
        if self._keeping:
            return False
        told = hold_output(self._inner, held)
        if told and held:
            self._high_before_hold = self._high
        elif told:
            # The end may lie before what the reads returned: forget the rest.
            with contextlib.suppress(Exception):
                end = self._inner.tell()
                self._high = max(self._high_before_hold, end)
                if self._inner_pos is not None:
                    self._inner_pos = end
        return told

    def _read_to_end(self) -> bytes:
        start = self._pos
        parts: list[bytes] = []
        try:
            while True:
                part = self._read_sized(_STEP)
                if self._held_error is not None:
                    # A step met an error after the bytes it returned: the read to
                    # the end returns nothing, and its retry starts where it did.
                    error, self._held_error = self._held_error, None
                    try:
                        raise error
                    finally:
                        del error
                if not part:
                    return b"".join(parts)
                parts.append(part)
        except BaseException:
            parts.clear()
            self._pos = start
            raise

    def _read_sized(self, n: int) -> bytes:
        """Up to ``n`` bytes from the caller's position, short only at the end.

        A call that raises after it has some bytes returns them, and the next read
        raises the error, as a decoder's sized read does
        (``DecompressorStream._deferring_raises``).
        """
        parts: list[bytes] = []
        pos = self._pos
        want = n
        try:
            while want > 0:
                index = self._kept_index(pos)
                if index is not None:
                    chunk = self._read_store(index, pos, want)
                else:
                    nxt = bisect.bisect_right(self._starts, pos)
                    limit = want
                    if nxt < len(self._starts):
                        limit = min(limit, self._starts[nxt] - pos)
                    chunk = self._decode_at(pos, limit)
                    if not chunk:
                        break
                parts.append(chunk)
                pos += len(chunk)
                want -= len(chunk)
        except Exception as exc:
            if not parts:
                raise
            self._held_error = exc
        self._pos = pos
        return b"".join(parts)

    def _decode_at(self, pos: int, n: int) -> bytes:
        """Up to ``n`` decoded bytes at ``pos``, none of them kept yet; kept now."""
        self._position_inner(pos)
        data = self._inner_read(n)
        if data:
            self._keep(pos, data)
        return data

    def _inner_read(self, n: int) -> bytes:
        try:
            with _marked_room_short(self._owner if self._room_short else None):
                data = read_blocking(self._inner, n)
            # Counted inside the ``try``: an interrupt between the read and this
            # line would leave the count behind the decoder.
            assert self._inner_pos is not None
            self._inner_pos += len(data)
        except BaseException:
            self._inner_pos = None
            raise
        if data:
            # A read after a seek past the end returns nothing and decodes nothing.
            self._high = max(self._high, self._inner_pos)
        return data

    def _position_inner(self, target: int) -> None:
        """Put the decoder at ``target``, keeping what it decodes on the way.

        It goes on from where it stands when that is at or before ``target`` and no
        resume point lies between; else it restarts at the nearest resume point
        before ``target``. A decoder that cannot name one is sent to ``target`` by a
        seek, and decodes the way there itself.
        """
        if self._inner_pos == target:
            return
        if self._inner_seeks():
            try:
                # Planned, so a decoder that builds its index on a forward seek (an
                # xz or lzip trailer read) builds it now and names the block holding
                # ``target``, as its own seek would jump there; never further back.
                start, planned = self._restart_offset(target, planning=True)
                if start is None:
                    self._inner_seek(target)
                    return
                if start != self._inner_pos:
                    self._inner_seek(start)
            except io.UnsupportedOperation:
                # A member stream that said it seeks, whose decoder turned out not to
                # (one built for forward reads): open it again instead, from now on.
                if self._reopen is None:
                    raise
                self._seekable = False
            else:
                if planned is not None:
                    # A report the index build escalated belongs to this seek: it
                    # raises once the decoder has moved, as its own seek raises it.
                    raise planned
        if not self._inner_seeks():
            here = self._inner_pos
            if here is None or here > target:
                self._start_again()
        while (at := self._inner_pos) is not None and at < target:
            data = self._inner_read(min(_STEP, target - at))
            if not data:
                return  # the member ends before ``target``: reads there find the end
            self._keep(at, data)

    def _keeping_off(self) -> None:
        """Keep nothing from now on: a member stored as-is is read in place."""
        self._needs_keeping = lambda: False
        self._in_place = True

    def _inner_seeks(self) -> bool:
        """Whether the decoder seeks; one that does not is opened again instead."""
        return self._reopen is None or self._seekable

    def _start_again(self) -> None:
        """Replace a decoder that cannot seek with a fresh one at the member's start."""
        reopen = self._reopen
        assert reopen is not None
        self._inner_pos = None
        # The old stream closes first: the reader may allow one member stream at a
        # time, and this one counts.
        self._inner.close()
        self._replace_inner(reopen())
        self._inner_pos = 0

    def _restart_offset(
        self, target: int, *, planning: bool = False
    ) -> tuple[int | None, BaseException | None]:
        """Where the decoder would start to reach ``target``: where it stands, when
        that is at or before ``target`` with no resume point between; else the
        nearest resume point it names; ``None`` when it names none. With
        ``planning``, the decoder answers for a seek about to run
        (``ask_seek_resume_offset``), and the report its index build escalated, if
        any, comes back second; without, the plain query, which changes nothing."""
        here = self._inner_pos
        planned: BaseException | None = None
        if not self._inner_seeks():
            return (here if here is not None and here <= target else 0), None
        if planning:
            resume, planned = ask_seek_resume_offset(self._inner, target)
        else:
            resume = ask_resume_offset(self._inner, target)
        if here is not None and here <= target and (resume is None or resume <= here):
            return here, planned
        return resume, planned

    def _inner_seek(self, target: int) -> None:
        try:
            with _marked_room_short(self._owner if self._room_short else None):
                self._inner_pos = self._inner.seek(target)
        except BaseException:
            self._inner_pos = None
            raise

    # --- Seeks ------------------------------------------------------------------

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if not self.seekable():
            raise io.UnsupportedOperation("seek")
        self._held_error = None
        self._flipped_resume = None
        if not self._keeping:
            here = self._inner_pos
            target = (
                offset
                if whence == io.SEEK_SET
                else None
                if here is None or whence != io.SEEK_CUR
                else max(here + offset, 0)
            )
            furthest = max(self._high, self._reached)
            quiet = _QUIET.get()
            if target is not None and target < furthest and not quiet:
                # A seek back to bytes decoded before: from here on, keep.
                self._keeping = True
                self._pos = here if here is not None else 0
                return self._seek_keeping(target, io.SEEK_SET)
            self._inner_seek_any(offset, whence)
            landed = self._tell_inner()
            if target is None and landed < furthest and not quiet:
                # A seek from the end (or from an unknown position) that came back
                # over decoded bytes: the decoder went back as it would have, and
                # from here on the stream keeps.
                self._keeping = True
                self._pos = landed
                self._flipped_resume = (
                    landed,
                    ask_resume_offset(self._inner, landed) or 0,
                )
            return landed
        return self._seek_keeping(offset, whence)

    def _inner_seek_any(self, offset: int, whence: int) -> None:
        try:
            with _marked_room_short(self._owner if self._room_short else None):
                result = self._inner.seek(offset, whence)
            self._inner_pos = result
        except BaseException:
            self._inner_pos = None
            raise
        self._reached = max(self._reached, result)
        if whence == io.SEEK_END:
            # The decoder found its end to get there. A decoder clamps a seek before
            # the start to 0 and may put one past the end where asked, so the end is
            # what it reports, or ``result - offset`` from a seek it did not clamp.
            size = source_byte_size(self._inner)
            if size is None and offset <= 0 and (result > 0 or offset == 0):
                size = result - offset
            if size is not None:
                self._high = max(self._high, size)

    def _tell_inner(self) -> int:
        here = self._inner_pos
        if here is None:
            here = self._inner_pos = self._inner.tell()
        return here

    def _seek_keeping(self, offset: int, whence: int) -> int:
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=self._size)
        return self._pos

    def _size(self) -> int:
        size = source_byte_size(self._inner)
        # Found by reading to the end, keeping what is decoded on the way: a seek to
        # the end decodes the whole member either way.
        return self._reach_end() if size is None else size

    def _reach_end(self) -> int:
        """Decode from the furthest kept or decoded point to the end; the size."""
        at = max(self._high, self._ends[-1] if self._ends else 0)
        while True:
            # Positioned at ``at`` and read on: every byte is new or skipped by a seek.
            index = self._kept_index(at)
            if index is not None:
                at = self._ends[index]
                continue
            data = self._decode_at(at, _STEP)
            if not data:
                return at
            at += len(data)

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        if self._keeping:
            return self._pos
        return self._tell_inner()

    # --- The store ----------------------------------------------------------------

    def _kept_index(self, pos: int) -> int | None:
        index = bisect.bisect_right(self._starts, pos) - 1
        if index >= 0 and pos < self._ends[index]:
            return index
        return None

    def _first_unkept(self, pos: int) -> int:
        """The first offset at or after ``pos`` that is not kept."""
        index = self._kept_index(pos)
        while index is not None:
            pos = self._ends[index]
            index = self._kept_index(pos)
        return pos

    def _keep(self, at: int, data: bytes) -> None:
        """Keep the bytes of ``data`` (decoded at ``at``) that are not kept yet."""
        needs = self._needs_keeping
        if needs is not None:
            if self._inner_seeks() and not needs():
                # Stored as-is: the member stream seeks for free.
                self._keeping_off()
                return
            self._needs_keeping = None
        end = at + len(data)
        pos = at
        while pos < end:
            index = self._kept_index(pos)
            if index is not None:
                pos = self._ends[index]
                continue
            nxt = bisect.bisect_right(self._starts, pos)
            stop = end if nxt >= len(self._starts) else min(end, self._starts[nxt])
            if not self._store(pos, data[pos - at : stop - at]):
                return
            pos = stop

    def _store(self, at: int, data: bytes) -> bool:
        """Write ``data`` (member offset ``at``) to the store, as much as the
        allowance grants; ``False`` when it granted less than all of it."""
        if self._store_failed:
            return False
        granted = self._reserve(len(data))
        if granted < len(data):
            self._room_short = True
            data = data[:granted]
        if not data:
            return False
        where = self._stored
        in_memory = len(self._memory)
        try:
            room = _MEMORY_FIRST - in_memory
            if room > 0:
                self._memory += data[:room]
            if len(data) > room:
                rest = data[max(room, 0) :]
                file = self._file
                if file is None:
                    # Unbuffered: a full disk fails this write here, not a later
                    # flush or the close, after the range was published.
                    file = self._file = tempfile.TemporaryFile(  # noqa: SIM115 - closed in close()
                        buffering=0, prefix="archivey-seek-"
                    )
                file.seek(where + len(data) - len(rest) - _MEMORY_FIRST)
                # A raw file may take fewer bytes than given (one call writes at
                # most about 2 GiB on Linux): write on; only a write of nothing
                # (a full disk) fails.
                view = memoryview(rest)
                while view:
                    written = file.write(view)
                    if not written:
                        raise OSError(
                            "short write to the seek store: "
                            f"{len(rest) - len(view)} of {len(rest)}"
                        )
                    view = view[written:]
            # Published inside the ``try``: an interrupt between the write and these
            # lines would leave bytes in the store that no range names, and the
            # next range would point at them.
            self._add_range(at, at + len(data), where)
            self._stored = where + len(data)
        except BaseException as exc:
            if self._kept_index(at) is not None:
                # The range was published: the bytes and the charge are its own.
                self._stored = where + len(data)
            else:
                # Undo this write and its charge: the store and the charge stay in
                # step.
                del self._memory[in_memory:]
                self._release(granted)
            # Keep nothing more: the read goes on, and a seek into what was not kept
            # decodes again. An interrupt or a cancel still propagates.
            self._store_failed = True
            if not isinstance(exc, Exception):
                raise
            return False
        return granted == len(data)

    def _add_range(self, start: int, end: int, where: int) -> None:
        index = bisect.bisect_left(self._starts, start)
        before = index - 1
        if (
            before >= 0
            and self._ends[before] == start
            and self._where[before] + (start - self._starts[before]) == where
        ):
            # Continues the range before it, in the store too: one range.
            self._ends[before] = end
            return
        count = len(self._starts)
        try:
            self._starts.insert(index, start)
            self._ends.insert(index, end)
            self._where.insert(index, where)
        except BaseException:
            # An interrupt between the inserts: take out the ones that ran, so the
            # three lists stay one index.
            for column in (self._starts, self._ends, self._where):
                if len(column) > count:
                    del column[index]
            raise

    def _read_store(self, index: int, pos: int, want: int) -> bytes:
        count = min(want, self._ends[index] - pos)
        at = self._where[index] + (pos - self._starts[index])
        parts: list[bytes] = []
        if at < _MEMORY_FIRST:
            take = min(count, _MEMORY_FIRST - at)
            parts.append(bytes(self._memory[at : at + take]))
            at += take
            count -= take
        if count:
            file = self._file
            assert file is not None
            file.seek(at - _MEMORY_FIRST)
            # A raw read may return fewer bytes than asked: read on to ``count``.
            data = bytearray()
            while len(data) < count:
                chunk = file.read(count - len(data))
                if not chunk:
                    raise OSError(
                        "the temporary file of kept member bytes is shorter than "
                        "what was written to it"
                    )
                data += chunk
            parts.append(bytes(data))
        return parts[0] if len(parts) == 1 else b"".join(parts)

    # --- Close --------------------------------------------------------------------

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            self._drop_store()

    def _drop_store(self) -> None:
        stored, self._stored = self._stored, 0
        self._memory = bytearray()
        self._starts, self._ends, self._where = [], [], []
        file, self._file = self._file, None
        try:
            if file is not None:
                file.close()
        finally:
            self._release(stored)
