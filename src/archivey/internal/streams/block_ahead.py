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

import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, Protocol, TypeVar

from archivey.config import ProcessIsolation
from archivey.internal.streams.decode_ahead import MAX_AHEAD_BYTES

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig

# Output one decoder gives before its stream is read ahead. A read of a header or of a
# small file starts no thread, and neither does a seek for a few bytes.
START_AFTER = 1 << 20

# A running job calls this with the output it is about to hold. ``False``: stop.
Reserve = Callable[[int], bool]
# What a codec's jobs give its decoder: the output, alone or with what the decoder
# checks it by.
T = TypeVar("T")
# Decodes one block. ``None`` when it does not decode to exactly one good block.
BlockDecode = Callable[[Reserve], "T | None"]


@dataclass(eq=False)
class _Job(Generic[T]):
    # Holds the input. ``None`` once a thread started it, which then holds the input
    # until the job is done, or once it was dropped.
    decode: BlockDecode[T] | None
    end: int
    packed: int
    size: int | None  # Its output, where the format says so ahead of the data.
    memory: int  # What its decoder holds beside both, such as a dictionary.
    held: int = 0  # Its output so far.
    started: bool = False
    done: bool = False
    dropped: bool = False
    out: T | None = None

    def expected(self, guess: int) -> int:
        """The output it will hold, ``guess`` when nothing says."""
        if self.done:
            return self.held
        return max(self.held, guess if self.size is None else self.size)


class BlockJobs(Generic[T]):
    """The blocks decoding now, in source order, on up to ``threads`` threads.

    Only the thread that reads the stream calls the public methods. A thread is started
    for a job and ends when none waits, so nothing has to stop it: a stream that is
    dropped leaves no thread behind.

    ``max_bytes`` bounds what is held for them: their output, their own copy of their
    input, and the input that others hold (``ahead``, ``found``, ``decoding``,
    ``coming``). :meth:`add` leaves out a block that would pass the bound, with its
    output where the format says how large that is (``size``). Where it does not say,
    each is taken to be as large as the largest of the last ones, and a job that would
    pass the bound all the same gives up, unless it is the first. The reader needs that
    one next, so it may go on up to ``max_memory``: the ordinary decoder refuses a block
    that holds more.

    ``max_memory``, when given, also bounds all of that together with the ``memory`` of
    the decoders at work and of the ordinary one, which its owner tells
    :meth:`decoder_takes`.
    """

    # Input held for the jobs outside them: read and not fed yet, in the finder, and in
    # the ordinary decoder while it waits for the whole of a block. The holders set
    # these.
    ahead = 0
    found = 0
    decoding = 0
    # Input about to be read ahead, counted before it is (:meth:`expect_input`).
    coming = 0

    def __init__(
        self,
        threads: int,
        max_bytes: int = MAX_AHEAD_BYTES,
        max_memory: int | None = None,
    ) -> None:
        self._threads = threads
        self.max_bytes = max_bytes
        self._max_memory = max_memory
        # What the decoders at work declared, and what the ordinary one did.
        self._memory = 0
        self._own_memory = 0
        self._changed = threading.Condition()
        self._jobs: OrderedDict[Hashable, _Job[T]] = OrderedDict()
        self._waiting: deque[_Job[T]] = deque()
        self._running = 0
        self._held = 0
        self._recent: deque[int] = deque(maxlen=4)
        # One block for each thread, and two once a block was taken: a read that stops
        # early wastes less.
        self._window = max(2, threads)

    @property
    def full(self) -> bool:
        """Whether no further block should be read now."""
        with self._changed:
            expected = max(self._recent, default=0)
            return (
                len(self._jobs) >= self._window
                or self._input_held() + self._expected(expected) + expected
                > self.max_bytes
            )

    def _input_held(self) -> int:
        copies = sum(job.packed for job in self._jobs.values() if not job.done)
        return self.ahead + self.found + self.decoding + self.coming + copies

    def expect_input(self, size: int) -> bool:
        """Whether ``size`` more bytes may be read ahead, which the finder copies too.
        Both are then counted, until ``coming`` is set back, so that no thread takes the
        room meanwhile."""
        with self._changed:
            self.coming = 0
            if self._input_held() + self._expected(0) + 2 * size > self.max_bytes:
                return False
            self.coming = 2 * size
            return True

    @property
    def input_fits(self) -> bool:
        """Whether the input held, without what is coming, is within the bound."""
        with self._changed:
            return self._input_held() - self.coming <= self.max_bytes

    def _expected(self, guess: int) -> int:
        return sum(job.expected(guess) for job in self._jobs.values())

    def fits(self, packed: int, size: int, memory: int) -> bool:
        """Whether a block that says it holds this much may be a job: two of them have
        to fit at once, or a thread gains nothing over the ordinary decoder. The input
        counts twice, for the job's copy and the one the stream feeds."""
        return 2 * (2 * packed + size) <= self.max_bytes and self._memory_fits(
            memory, 0, 0
        )

    def _memory_fits(self, memory: int, others: int, own: int) -> bool:
        # The ordinary decoder may have to decode this same block.
        limit = self._max_memory
        return (
            not memory
            or limit is None
            or self.max_bytes + others + memory + max(own, memory) <= limit
        )

    def decoder_takes(self, memory: int | None) -> None:
        """The ordinary decoder is about to hold ``memory``, such as a dictionary, in
        place of what it held; ``None`` when that is not known. The last of the blocks
        decoding now are dropped until it fits beside the rest, and this returns once
        their decoders are gone. That waits for the step each is in, at most."""
        limit = self._max_memory
        if limit is None:
            return
        if memory is None:
            memory = limit
        with self._changed:
            self._own_memory = memory
            room = limit - self.max_bytes - memory
            at_work = [
                (key, job.memory)
                for key, job in self._jobs.items()
                if job.started and not job.done and job.memory
            ]
            used = sum(memory for _, memory in at_work)
            while at_work and used > room:
                key, freed = at_work.pop()
                self._drop(key)
                used -= freed
            while self._memory and self._memory > room:
                self._changed.wait()

    def add(
        self,
        key: Hashable,
        end: int,
        packed: int,
        decode: BlockDecode[T],
        *,
        size: int | None = None,
        memory: int = 0,
    ) -> None:
        """Decode the block ``key``, whose input ends at ``end`` (in the codec's own
        unit) and is ``packed`` bytes. ``size`` and ``memory`` are as for ``fits``. A
        block that does not fit beside the others gets no job. The finder gives up its
        own copy of the input after this call."""
        job = _Job(decode, end, packed, size, memory)
        with self._changed:
            # What was coming is in the other counts once its blocks get here.
            held = self._input_held() - self.coming + self._expected(0)
            if held + packed + (size or 0) > self.max_bytes:
                return
            self._jobs[key] = job
            self._waiting.append(job)
            if self._running >= self._threads:
                return
            self._running += 1
        try:
            threading.Thread(
                target=self._work, name="archivey-decode", daemon=True
            ).start()
        except RuntimeError:  # No more threads, or a platform without them.
            with self._changed:
                self._running -= 1

    def end_of(self, key: Hashable) -> int | None:
        """Where the block ``key`` ends, or ``None`` when it has no job."""
        job = self._jobs.get(key)
        return None if job is None else job.end

    def take(self, key: Hashable) -> T | None:
        """What the block's job gave once it is decoded, or ``None`` when it gave none.
        The blocks before it are dropped."""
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
            out, held = job.out, job.held
        self._drop(key)
        if out is not None:
            self._recent.append(held)
            self._window = 2 * self._threads
        return out

    def clear(self) -> None:
        """Drop every block. A thread in one ends at its next step."""
        for key in list(self._jobs):
            self._drop(key)
        self._window = max(2, self._threads)
        self.found = self.decoding = self.coming = 0

    def _drop(self, key: Hashable) -> None:
        with self._changed:
            job = self._jobs.pop(key)
            job.dropped = True
            job.out = job.decode = None
            self._held -= job.held
            job.held = 0
            if not job.started:
                self._waiting.remove(job)

    # The threads --------------------------------------------------------------------

    def _work(self) -> None:
        while True:
            with self._changed:
                if not self._waiting:
                    self._running -= 1
                    return
                job = self._waiting.popleft()
                job.started = True
                allowed = self._memory_fits(job.memory, self._memory, self._own_memory)
                memory = job.memory if allowed else 0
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
                    if not job.dropped:
                        job.out = out
                        if out is None:
                            self._held -= job.held
                            job.held = 0
                    job.done = True
                    self._changed.notify_all()
            # Not held while this thread waits for the lock.
            del job, out

    def _reserve(self, job: _Job[T], size: int) -> bool:
        with self._changed:
            if job.dropped:
                return False
            if job.size is not None:
                pass  # counted when it was added
            elif job is not next(iter(self._jobs.values())):
                if self._input_held() + self._held + size > self.max_bytes:
                    return False
            elif self._max_memory is not None and job.held + size > self._max_memory:
                return False
            job.held += size
            self._held += size
            return True


def block_jobs(config: StreamConfig) -> BlockJobs[Any] | None:
    """The jobs for one stream opened with ``config``, or ``None`` when it is decoded
    without threads: they are not asked for, the decoders run in a child process, or the
    source cannot seek or has no known size. A pipe's bytes may not have come yet, and
    the bytes read of a source of unknown size are the ratio guard's denominator.

    The jobs together, their input, output and dictionaries, stay within
    ``max_decoder_memory``, and their input and output within half of it. The output of
    the next bzip2 block may pass that half, up to all of it.
    """
    if (
        config.decode_threads < 2
        or config.process_isolation is ProcessIsolation.NATIVE_DECODERS
        or config.probe_read_bound is not None
        or not config.source_seekable
        or config.compressed_input_size is None
    ):
        return None
    cap = config.decoder_limits.max_decoder_memory
    return BlockJobs(
        config.decode_threads,
        MAX_AHEAD_BYTES if cap is None else min(cap // 2, MAX_AHEAD_BYTES),
        cap,
    )


class BlockFinder(Protocol):
    """Finds a codec's blocks in the bytes read ahead, and gives each to ``jobs``."""

    jobs: BlockJobs[Any]

    def restart(self, offset: int) -> None:
        """The next byte fed is at ``offset`` in the source. Drops what is held."""
        ...

    def feed(self, data: bytes) -> None:
        """The source's next bytes. It gets every one, also while it is ``full``."""
        ...

    def end(self) -> None:
        """The source ends after what was fed."""
        ...

    @property
    def full(self) -> bool:
        """Whether to read no further ahead now: enough blocks wait, or more input than
        is worth holding came with no block for a job in it."""
        ...


class InputAhead:
    """What a :class:`DecompressorStream` has read of its source and not fed yet.

    The stream feeds the same pieces in the same order as without it. This only holds
    them, and shows each to ``finder`` first.
    """

    def __init__(self, finder: BlockFinder) -> None:
        self.finder = finder
        self.active = False
        # The source raised on a read ahead: the feed that needs those bytes reads them
        # again, and raises if that fails too.
        self.stopped = False
        self.ended = False
        self._pieces: deque[bytes] = deque()
        self.held = 0

    def start(self, offset: int) -> None:
        self.finder.restart(offset)
        self.active = True

    def reset(self) -> None:
        self.active = self.stopped = self.ended = False
        self._pieces.clear()
        self._hold(-self.held)
        self.finder.jobs.clear()

    @property
    def wants_more(self) -> bool:
        return not (self.stopped or self.ended or self.finder.full)

    def may_read(self, size: int) -> bool:
        """Whether the next ``size`` bytes fit, to ask just before they are read. They
        may not, where ``max_decoder_memory`` is small: then the stream reads what it
        feeds, and a finder may give up the block it is in (:meth:`pass_by`)."""
        return self.finder.jobs.expect_input(size)

    def stop(self) -> None:
        """The read after :meth:`may_read` failed."""
        self.stopped = True
        self.finder.jobs.coming = 0

    def add(self, piece: bytes) -> None:
        if piece:
            self._pieces.append(piece)
            self._hold(len(piece))
            self.finder.jobs.coming = len(piece)  # the finder's copy
            self.finder.feed(piece)
        else:
            self.ended = True
            self.finder.end()
        self.finder.jobs.coming = 0

    def pass_by(self, piece: bytes) -> None:
        """``piece`` was read for the decoder itself, with none held. The finder sees it
        all the same: it counts its offsets from the bytes it is given."""
        if piece:
            self.finder.feed(piece)

    def take(self) -> bytes | None:
        """The next piece; ``None`` when none is held and the source has to be read."""
        if not self._pieces:
            self.stopped = False
            return b"" if self.ended else None
        piece = self._pieces.popleft()
        self._hold(-len(piece))
        return piece

    def _hold(self, more: int) -> None:
        self.held += more
        self.finder.jobs.ahead = self.held
