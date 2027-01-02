"""Decode the next independent blocks of one compressed stream on worker threads.

bzip2 blocks, and the members or blocks other codecs write, decode on their own. With
``ArchiveyConfig.decode_threads`` a :class:`DecompressorStream` reads its source a
little ahead of its decoder (:class:`InputAhead`). A :class:`BlockFinder` finds the
blocks in what was read, and :class:`BlockJobs` decodes them on threads. The codec's
ordinary decoder still runs over every byte in order. When it comes to a block, it takes
that block's output from :meth:`BlockJobs.take` in place of decoding it.

So the threads only save time. Every rule of the format, seek point, checksum of a
whole stream and error stays with the ordinary decoder. A block whose job gave nothing
(damage, a start that was not one, memory) is decoded there as it is without threads,
and raises what it always raised.

``decode_ahead`` is the other use of ``decode_threads``: it runs whole ZIP members and
7z segments ahead of a pass. ``dev-docs/topics/decode-ahead.md`` covers both.
"""

from __future__ import annotations

import functools
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Hashable, Sized
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Concatenate,
    Generic,
    ParamSpec,
    Protocol,
    TypeVar,
)

from archivey.config import ProcessIsolation
from archivey.internal.caller_stop import release_left_held
from archivey.internal.streams.decode_pool import (
    MAX_AHEAD_BYTES,
    POOL,
    Share,
    restart_after_fork,
)

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig

# Output one decoder gives before its stream is read ahead. A read of a header or of a
# small file starts no thread, and neither does a seek for a few bytes.
START_AFTER = 1 << 20
# Input read ahead of the decoder before it has read as much itself. From there it can
# grow with that. So a read that stops early has fetched at most about twice what it
# needed, or this much more.
_FIRST_AHEAD = 8 << 20

# A running job calls this before each step of its decoder, with all the output it may
# hold after that. ``False``: stop.
Reserve = Callable[[int], bool]
# The least ``max_decoder_memory`` with threads. Half of it is for the jobs, and half is
# left for the ordinary decoder, which holds one bzip2 block whole: up to 46.6 MB.
MIN_MEMORY = 96 << 20
# What a codec's jobs give its decoder: the output, alone or with what the decoder
# checks it by.
T = TypeVar("T", bound=Sized)
# Decodes one block; ``None`` when it does not decode to exactly one good block.
BlockDecode = Callable[[Reserve], "T | None"]


@dataclass(eq=False)
class _Job(Generic[T]):
    # Holds the input. ``None`` once a thread started it, which then holds the input
    # until the job is done, or once it was dropped.
    decode: BlockDecode[T] | None
    start: int
    end: int
    size: int | None  # Its output, where the format says so ahead of the data.
    # What its decoder holds beside both, such as a dictionary; ``None``: not known.
    memory: int | None
    held: int = 0  # Its output, with the room it asked for.
    started: bool = False
    done: bool = False
    dropped: bool = False
    out: T | None = None


class _Turn:
    """A thread's place among those at work. The reader makes it. Once the thread has
    ``begun``, only the thread gives it back: an interrupt can stop the start of a
    thread that runs all the same."""

    begun = False


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _on_the_reader(
    call: Callable[Concatenate[BlockJobs[Any], _P], _R],
) -> Callable[Concatenate[BlockJobs[Any], _P], _R]:
    """Around each method of :class:`BlockJobs` that the reader calls and that takes the
    lock: an interrupt in it must not leave the lock held, or the threads wait for
    good.

    None of them has two ``return`` in one ``with``: PyPy 7.3 crashes when the lock's exit
    raises at the second."""

    @functools.wraps(call)
    def whole(self: BlockJobs[Any], *args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return call(self, *args, **kwargs)
        except BaseException:
            release_left_held(self._changed)
            raise

    return whole


class BlockJobs(Generic[T]):
    """The blocks decoding now, in source order, on up to ``threads`` threads.

    Only the thread that reads the stream calls the public methods. A thread is started
    for a job and ends when none waits, so nothing has to stop it: a stream that is
    dropped leaves no thread behind.

    ``max_bytes`` bounds what is held for them, in two parts that never borrow from each
    other. ``max_input`` is for the input, which :class:`InputAhead` holds and counts: a
    job only points into it. ``input_left`` is part of that count: what the stream let
    go of while a thread is in a dropped block. The rest is for the output, which is
    counted here alone.

    Where the format says how large a block's output is (``size``), :meth:`add` counts
    that, and leaves out a block that does not fit. Where it does not say, each is taken
    to be as large as the largest of the last ones, and a job asks for room before each
    step of its decoder. No job may pass the bound: one that would gives up. The
    ordinary decoder then decodes that block, and what it holds for that is its own,
    beside the bound.

    The output, and the threads, count in ``decode_pool`` with everything else that
    decodes ahead. When others leave no room there, no block gets a job, and when they
    have the threads, a job waits until the reader needs its block, and is dropped.

    ``max_memory``, when given, also bounds ``max_bytes`` together with the ``memory``
    of the decoders at work and of the ordinary one, which its owner tells
    :meth:`decoder_takes`.
    """

    def __init__(
        self,
        threads: int,
        max_bytes: int = MAX_AHEAD_BYTES,
        max_memory: int | None = None,
    ) -> None:
        self._threads = threads
        self._max_bytes = max_bytes
        self.max_input = max_bytes // 4
        # The ordinary decoder can hold the first block's input once more until it has
        # all of it. Half of the largest input is kept free for that.
        self._max_output = max_bytes - self.max_input * 3 // 2
        self._max_memory = max_memory
        # What the decoders at work declared, and what the ordinary one did.
        self._memory = 0
        self._own_memory = 0
        self._changed = threading.Condition()
        self._jobs: OrderedDict[Hashable, _Job[T]] = OrderedDict()
        self._waiting: deque[_Job[T]] = deque()
        # Dropped while a thread was in it. It counts until the thread lets go of it.
        self._leaving: set[_Job[T]] = set()
        # Bytes of input let go of meanwhile, which those threads may still have.
        self.input_left = 0
        # Set while the stream adds input past a limit, for the decoder alone.
        self.no_input_room = False
        # The turn of each thread at work, here and in the pool.
        self._running: set[_Turn] = set()
        # The output of the block taken last, which the decoder gives out bit by bit.
        self._taken = 0
        self._share = Share(POOL)
        self._recent: deque[int] = deque(maxlen=4)
        # One block for each thread, and two once a block was taken: a read that stops
        # early wastes less.
        self._window = max(2, threads)
        restart_after_fork(self)

    def after_fork(self) -> None:
        """A forked child has none of the threads, and one of them may have held the
        lock. The reader decodes the blocks that they had, and threads take new ones."""
        self._changed = threading.Condition()
        self._running.clear()
        self._memory = 0
        self.drop_all()
        self._leaving.clear()
        self.input_left = 0
        self._count()

    @property
    def _held(self) -> int:
        """The output held. Added up each time: an interrupt could stop a count that is
        kept between two of its steps."""
        jobs = (*self._jobs.values(), *self._leaving)
        return self._taken + sum(job.held for job in jobs)

    def _count(self) -> None:
        self._share.hold(self._held + self.input_left)

    @property
    @_on_the_reader
    def full(self) -> bool:
        """Whether no further block should be read now."""
        with self._changed:
            expected = max(self._recent, default=0)
            held = (
                self._taken
                + expected
                + sum(job.held for job in self._leaving)
                + sum(
                    job.held
                    if job.done or job.size is not None
                    else max(job.held, expected)
                    for job in self._jobs.values()
                )
            )
            return (
                self._crowded
                or len(self._jobs) >= self._window
                or held > self._max_output
                or not self._share.fits(held + self.input_left)
            )

    @_on_the_reader
    def leave_input(self, size: int) -> None:
        """Count ``size`` bytes of input that the stream lets go of in ``input_left``
        until no thread is in a block that was dropped."""
        with self._changed:
            if self._leaving:
                self.input_left += size
                self._count()

    @property
    def needs_from(self) -> int | None:
        """Where the input starts that the jobs and the decoder of the first of them may
        still need; ``None`` without jobs."""
        job = next(iter(self._jobs.values()), None)
        return None if job is None else job.start

    def fits(self, packed: int, size: int, memory: int | None) -> bool:
        """Whether a block that says it holds this much may be a job: two of them have
        to fit at once, or a thread gains nothing over the ordinary decoder. ``memory``
        is ``None`` when it is not known, which fits under no limit."""
        return (
            2 * packed <= self.max_input
            and 2 * size <= self._max_output
            and self._memory_fits(memory, 0, 0)
        )

    def _memory_fits(self, memory: int | None, others: int, own: int) -> bool:
        # The ordinary decoder may have to decode this same block.
        limit = self._max_memory
        if limit is None:
            return True
        if memory is None:
            return False
        return self._max_bytes + others + memory + max(own, memory) <= limit

    @property
    def _crowded(self) -> bool:
        """Whether the ordinary decoder's memory leaves no room for ``max_bytes``."""
        limit = self._max_memory
        return limit is not None and self._max_bytes + self._own_memory > limit

    @_on_the_reader
    def decoder_takes(self, memory: int | None) -> None:
        """The ordinary decoder is about to hold ``memory``, such as a dictionary, in
        place of what it held; ``None`` when that is not known. The last of the blocks
        decoding now are dropped until it fits beside the rest, and every block when it
        does not fit beside ``max_bytes``. This returns once their decoders are gone.
        That waits for the step each is in, at most."""
        limit = self._max_memory
        if limit is None:
            return
        if memory is None:
            memory = limit
        with self._changed:
            self._own_memory = memory
            if self._crowded:
                self._let_go_all()
            room = limit - self._max_bytes - memory
            at_work = []
            # No comprehension with an ``if`` under a lock: on CPython 3.12 and 3.13 an
            # interrupt at one point of it leaves the ``with`` without its exit.
            for key, job in self._jobs.items():
                if job.started and not job.done and job.memory:
                    at_work.append((key, job.memory))
            used = sum(memory for _, memory in at_work)
            while at_work and used > room:
                key, freed = at_work.pop()
                self._drop(key)
                used -= freed
            while self._memory and self._memory > room:
                self._changed.wait()

    @_on_the_reader
    def add(
        self,
        key: Hashable,
        start: int,
        end: int,
        decode: BlockDecode[T],
        *,
        size: int | None = None,
        memory: int | None = 0,
    ) -> None:
        """Decode the block ``key``, whose input starts at the source offset ``start``
        and ends at ``end`` (in the codec's own unit). ``size`` and ``memory`` are as
        for ``fits``. A block whose ``size`` does not fit beside the others gets no
        job, and neither does any while the ordinary decoder leaves no room, or with
        ``no_input_room``."""
        job = _Job(decode, start, end, size, memory)
        with self._changed:
            fits = not (self._crowded or self.no_input_room)
            if fits and size is not None:
                held = self._held + size
                fits = held <= self._max_output and self._share.try_hold(
                    held + self.input_left
                )
            if fits:
                job.held = size or 0
                self._jobs[key] = job
                self._waiting.append(job)
        if fits:
            self._start_threads()

    def _start_threads(self) -> None:
        """Start one for each job that waits, as far as ``threads`` allows."""
        for _ in range(self._threads):
            turn = _Turn()
            try:
                with self._changed:
                    wanted = self._waiting and len(self._running) < self._threads
                    if wanted:
                        self._running.add(turn)
                        wanted = POOL.enter(turn, self._threads)
                        if not wanted:
                            self._running.discard(turn)
                if not wanted:
                    return
                # Not under the lock: the thread then has its job when this returns, and
                # the reader waits for that in place of decoding the block too.
                threading.Thread(
                    target=self._work, args=(turn,), name="archivey-decode", daemon=True
                ).start()
            except BaseException as exc:
                # An interrupt can come anywhere here, also once the thread runs. One
                # that has not begun finds its turn gone, and ends.
                with self._changed:
                    if not turn.begun:
                        self._leave(turn)
                # No more threads, or a platform without them.
                if isinstance(exc, RuntimeError):
                    return
                raise

    @_on_the_reader
    def end_of(self, key: Hashable) -> int | None:
        """Where the block ``key`` ends, or ``None`` when it has no job. The decoder
        asks at the start of a block, so it has given out the one it took before."""
        with self._changed:
            self._taken = 0
            self._count()
        job = self._jobs.get(key)
        return None if job is None else job.end

    @_on_the_reader
    def take(self, key: Hashable) -> T | None:
        """What the block's job gave once it is decoded, or ``None`` when it gave none.
        The blocks before it are dropped. What it gave is still counted, until
        :meth:`end_of` is asked about the next block."""
        self._start_threads()
        while self._jobs:
            first, job = next(iter(self._jobs.items()))
            if first == key:
                break
            self._drop(first)
        else:
            return None
        with self._changed:
            while job.started and not job.done:
                self._changed.wait()
            # One that no thread began counts by its size still, and gave nothing.
            out, held = job.out, 0 if job.out is None else job.held
            self._taken = held
            job.held = 0
            # Under the same lock, or a thread could begin it now.
            self._drop(key)
        if out is not None:
            self._recent.append(held)
            self._window = 2 * self._threads
        return out

    @_on_the_reader
    def clear(self) -> None:
        """Drop every block, for a decoder that starts again elsewhere."""
        self._taken = 0
        self.drop_all()
        self._window = max(2, self._threads)

    @_on_the_reader
    def drop_all(self) -> None:
        """Drop every block. A thread in one ends at its next step."""
        # Not one by one: an interrupt can have stopped ``add`` or ``_drop`` part way,
        # with a job in only one of the two lists.
        with self._changed:
            self._let_go_all()

    def _let_go_all(self) -> None:
        for job in (*self._jobs.values(), *self._waiting):
            self._let_go(job)
        self._jobs.clear()
        self._waiting.clear()
        self._count()

    def _drop(self, key: Hashable) -> None:
        with self._changed:
            job = self._jobs[key]
            self._let_go(job)
            del self._jobs[key]
            if not job.started:
                self._waiting.remove(job)
            self._count()

    def _let_go(self, job: _Job[T]) -> None:
        job.dropped = True
        job.out = job.decode = None
        if job.started and not job.done:
            self._leaving.add(job)
        else:
            job.held = 0

    # The threads --------------------------------------------------------------------

    def _work(self, turn: _Turn) -> None:
        with self._changed:
            if turn not in self._running:
                return
            turn.begun = True
        try:
            self._decode_waiting(turn)
        finally:
            self._leave(turn)

    def _leave(self, turn: object) -> None:
        with self._changed:
            self._running.discard(turn)
            POOL.leave(turn)

    def _decode_waiting(self, turn: _Turn) -> None:
        while True:
            with self._changed:
                if not self._waiting:
                    # Under the lock, so that a block added next finds the place free.
                    self._leave(turn)
                    return
                job = self._waiting.popleft()
                job.started = True
                allowed = self._memory_fits(job.memory, self._memory, self._own_memory)
                memory = (job.memory or 0) if allowed else 0
                self._memory += memory
                decode, job.decode = job.decode, None
            out = None
            try:
                if allowed and decode is not None:
                    out = decode(lambda size, job=job: self._reserve(job, size))
            except Exception:  # noqa: BLE001, S110 - the ordinary decoder raises it
                pass
            finally:
                decode = None  # and the input with it
                # Also for an error that ends this thread: the reader must not wait.
                with self._changed:
                    self._memory -= memory
                    if job.dropped:
                        out = None
                    job.out = out
                    job.held = 0 if out is None else job.size or len(out)
                    job.done = True
                    self._leaving.discard(job)
                    if not self._leaving:
                        self.input_left = 0
                    self._count()
                    self._changed.notify_all()
            # Not held while this thread waits for the lock.
            del job, out

    def _reserve(self, job: _Job[T], size: int) -> bool:
        with self._changed:
            if job.dropped:
                return False
            if job.size is not None:
                return True  # counted when it was added
            held = self._held - job.held + size
            if held > self._max_output or not self._share.try_hold(
                held + self.input_left
            ):
                return False
            job.held = size
            return True


def block_jobs(config: StreamConfig, *, dictionaries: bool) -> BlockJobs[Any] | None:
    """The jobs for one stream opened with ``config``, or ``None`` when it is decoded
    without threads: they are not asked for, the decoders run in a child process, or the
    source cannot seek or has no known size. A pipe's bytes may not have come yet, and
    the bytes read of a source of unknown size are the ratio guard's denominator. Nor
    with a ``max_decoder_memory`` under ``MIN_MEMORY``.

    The jobs together, their input and output, stay within half of
    ``max_decoder_memory``, and with the dictionaries of all decoders within the whole.
    bzip2 has no ``dictionaries``. The other half is then for the block that the
    ordinary decoder holds.
    """
    cap = config.decoder_limits.max_decoder_memory
    if (
        config.decode_threads < 2
        or config.process_isolation is ProcessIsolation.NATIVE_DECODERS
        or config.probe_read_bound is not None
        or not config.source_seekable
        or config.compressed_input_size is None
        or (cap is not None and cap < MIN_MEMORY)
    ):
        return None
    return BlockJobs(
        config.decode_threads, max_jobs_bytes(cap), cap if dictionaries else None
    )


def max_jobs_bytes(max_decoder_memory: int | None) -> int:
    """What the jobs of one stream may hold."""
    if max_decoder_memory is None:
        return MAX_AHEAD_BYTES
    return min(max_decoder_memory // 2, MAX_AHEAD_BYTES)


class BlockFinder(Protocol):
    """Finds a codec's blocks in the bytes read ahead, and gives each to ``jobs``.

    It keeps none of the input but the last few bytes: a block's comes from ``input``
    once its end is found."""

    jobs: BlockJobs[Any]
    input: InputAhead  # set by the :class:`InputAhead` that holds the finder

    def restart(self, offset: int) -> None:
        """The next byte fed is at ``offset`` in the source. Forgets what it found."""
        ...

    def feed(self, data: bytes) -> None:
        """The source's next bytes, which ``input`` has by now."""
        ...

    def end(self) -> None:
        """The source ends after what was fed."""
        ...

    @property
    def needs_from(self) -> int | None:
        """Where the block starts whose end is still to come, for ``input`` to keep;
        ``None`` when it is in none that could be a job."""
        ...

    def give_up(self) -> None:
        """The block at ``needs_from`` is larger than ``input`` may hold."""
        ...

    @property
    def full(self) -> bool:
        """Whether to read no further ahead now: enough blocks wait, or more input than
        is worth holding came with no block for a job in it."""
        ...


class InputAhead:
    """The input that a :class:`DecompressorStream` read and that is still needed.

    Every byte of it is held here once, in the pieces it was read in: what the stream
    has not fed yet, the blocks the jobs decode, and the block the ``finder`` is in. All
    of them point into the same pieces. :attr:`held` is that whole, and the stream reads
    no further ahead once it is ``jobs.max_input``. It still reads what it feeds next,
    so it is never stuck, and ``held`` is over the limit by one piece at most. It counts
    in ``decode_pool`` too. When others leave no room there, the stream reads no further
    ahead, and the block the ``finder`` is in is given up.

    A thread can still be in a block that was dropped, with its input. So what is let go
    of here then counts in ``held`` until no thread is in such a block.

    The stream feeds the same pieces in the same order as without this.
    """

    def __init__(self, finder: BlockFinder) -> None:
        self.finder = finder
        finder.input = self
        self._share = Share(POOL)
        self.active = False
        # The source raised on a read ahead: the feed that needs those bytes reads them
        # again, and raises if that fails too.
        self.stopped = False
        self.ended = False
        self._pieces: deque[bytes] = deque()
        # Source offsets: of the first piece held, of the next one to feed, and of the
        # next byte to read. ``_next`` is where in ``_pieces`` the one to feed is.
        self._start = self._fed = self.read_to = 0
        self._next = 0
        # Where the decoder started or went on, for how far to read ahead of it.
        self._from = 0

    def start(self, offset: int) -> None:
        self._start = self._fed = self._from = self.read_to = offset
        self.finder.restart(offset)
        self.active = True

    def reset(self) -> None:
        self.active = self.stopped = self.ended = False
        # In this order, since an interrupt can stop it between any two lines.
        self.finder.jobs.clear()
        self.finder.jobs.leave_input(self.read_to - self._start)
        self._pieces.clear()
        self._start = self._fed = self.read_to
        self._next = 0
        self._count()

    @property
    def held(self) -> int:
        return self._here + self.finder.jobs.input_left

    @property
    def _here(self) -> int:
        """:attr:`held` without what was let go of, which ``jobs`` counts in the
        pool."""
        return self.read_to - self._start

    @property
    def waiting(self) -> bool:
        """Whether there is something to feed, or the end of the source."""
        return self._next < len(self._pieces) or self.ended

    def wants(self, size: int) -> bool:
        """Whether to read up to ``size`` bytes further ahead now. They are then counted
        in the pool, until :meth:`add` has them or :meth:`stop` is called."""
        unfed = self.read_to - self._fed
        return (
            not (self.stopped or self.ended)
            and unfed < max(_FIRST_AHEAD, self._fed - self._from)
            and not self.finder.full
            and self.held + size <= self.finder.jobs.max_input
            and self._share.try_hold(self._here + size)
        )

    def stop(self) -> None:
        """The read ahead after :meth:`wants` failed."""
        self.stopped = True
        self._count()

    def _count(self) -> None:
        self._share.hold(self._here)

    def add(self, piece: bytes) -> None:
        """The source's next bytes, or ``b""`` at its end."""
        self.stopped = False
        if not piece:
            self.ended = True
            self.finder.end()
            self._drop_unneeded()
            self._count()
            return
        self._pieces.append(piece)
        self.read_to += len(piece)
        jobs = self.finder.jobs
        try:
            # Only a read for the decoder itself passes the limit, or the pool's. A thread
            # that began a block of it would keep the piece when the decoder is done with
            # it.
            in_pool = self._share.try_hold(self._here)
            jobs.no_input_room = self.held > jobs.max_input or not in_pool
            self.finder.feed(piece)
        finally:
            jobs.no_input_room = False
        self._drop_unneeded()
        if self.held > jobs.max_input:
            # The decoder has every byte before this piece. So the block that is open
            # does not fit beside what threads still have of dropped ones. Any job left
            # starts where no block does: the decoder would have taken it by now.
            self.finder.give_up()
            jobs.drop_all()
            self._drop_unneeded()
        elif not self._share.fits(self._here):
            self.finder.give_up()
            self._drop_unneeded()
        self._count()

    def take(self) -> bytes:
        """The next piece to feed; ``b""`` at the source's end."""
        if self._next == len(self._pieces):
            return b""
        piece = self._pieces[self._next]
        self._next += 1
        self._fed += len(piece)
        self._drop_unneeded()
        self._count()
        return piece

    def _drop_unneeded(self) -> None:
        keep = self._fed
        for needed in (self.finder.jobs.needs_from, self.finder.needs_from):
            if needed is not None:
                keep = min(keep, needed)
        pieces = self._pieces
        while self._next and self._start + len(pieces[0]) <= keep:
            size = len(pieces[0])
            self.finder.jobs.leave_input(size)
            pieces.popleft()
            self._start += size
            self._next -= 1

    def between(self, start: int, end: int) -> list[memoryview]:
        """The bytes from ``start`` to ``end``, which are held, or to the last one read:
        views of the pieces, which stay as long as these do."""
        # From the last one back: what is asked for is most often near the end, and many
        # small blocks can follow one that takes up the whole limit.
        views = []
        at = self.read_to
        for piece in reversed(self._pieces):
            if at <= start:
                break
            at -= len(piece)
            if at < end:
                views.append(memoryview(piece)[max(start - at, 0) : end - at])
        views.reverse()
        return views
