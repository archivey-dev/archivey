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
from typing import TYPE_CHECKING, Any, Protocol

from archivey.config import ProcessIsolation
from archivey.internal.streams.decode_ahead import MAX_AHEAD_BYTES

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig

# Output one decoder gives before its stream is read ahead. A read of a header or of a
# small file starts no thread, and neither does a seek for a few bytes.
START_AFTER = 1 << 20

# A running job calls this with the output it is about to hold. ``False``: stop.
Reserve = Callable[[int], bool]
# Decodes one block to what its codec's decoder takes: the output, alone or with what
# the decoder checks it by. ``None`` when it does not decode to exactly one good block.
BlockDecode = Callable[[Reserve], Any]


@dataclass(eq=False)
class _Job:
    decode: BlockDecode
    end: int
    packed: int  # Its input, held until it is taken or dropped.
    size: int | None  # Its output, where the format says so ahead of the data.
    memory: int  # What its decoder holds beside both, such as a dictionary.
    held: int = 0  # Its output so far.
    started: bool = False
    done: bool = False
    dropped: bool = False
    out: Any = None

    def expected(self, guess: int) -> int:
        """The output it will hold, ``guess`` when nothing says."""
        if self.done:
            return self.held
        return max(self.held, guess if self.size is None else self.size)


class BlockJobs:
    """The blocks decoding now, in source order, on up to ``threads`` threads.

    Only the thread that reads the stream calls the public methods. A thread is started
    for a job and ends when none waits, so nothing has to stop it: a stream that is
    dropped leaves no thread behind.

    ``max_bytes`` bounds what the jobs hold, input and output. Where the format does not
    say how large a block's output is, each is taken to be as large as the largest of
    the last ones, and a job that would pass the bound all the same gives up, unless it
    is the first. Where it does say (``size``), :meth:`fits` keeps the large ones out.

    ``max_memory``, when given, bounds that together with the ``memory`` of the decoders
    at work and of the ordinary one.
    """

    def __init__(
        self,
        threads: int,
        max_bytes: int = MAX_AHEAD_BYTES,
        max_memory: int | None = None,
    ) -> None:
        self._threads = threads
        self.max_bytes = max_bytes
        self._max_memory = max_memory
        # What the decoders at work declared.
        self._memory = 0
        self._changed = threading.Condition()
        self._jobs: OrderedDict[Hashable, _Job] = OrderedDict()
        self._waiting: deque[_Job] = deque()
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
            count = len(self._jobs)
            if count < 2:
                return False
            expected = max(self._recent, default=0)
            held = sum(
                job.packed + job.expected(expected) for job in self._jobs.values()
            )
        return count >= self._window or held + expected > self.max_bytes

    def fits(self, packed: int, size: int, memory: int) -> bool:
        """Whether a block that says it holds this much may be a job: two of them have
        to fit at once, or a thread gains nothing over the ordinary decoder."""
        return 2 * (packed + size) <= self.max_bytes and self._memory_fits(memory, 0)

    def _memory_fits(self, memory: int, others: int) -> bool:
        # Beside the ordinary decoder, which can hold as much.
        limit = self._max_memory
        return (
            not memory or limit is None or self.max_bytes + others + 2 * memory <= limit
        )

    def add(
        self,
        key: Hashable,
        end: int,
        packed: int,
        decode: BlockDecode,
        *,
        size: int | None = None,
        memory: int = 0,
    ) -> None:
        """Decode the block ``key``, whose input ends at ``end`` (in the codec's own
        unit) and is ``packed`` bytes. ``size`` and ``memory`` are as for ``fits``."""
        job = _Job(decode, end, packed, size, memory)
        with self._changed:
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

    def take(self, key: Hashable) -> Any:
        """What the block's job gave once it is decoded, or ``None`` when its job gave none.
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

    def _drop(self, key: Hashable) -> None:
        with self._changed:
            job = self._jobs.pop(key)
            job.dropped = True
            job.out = None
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
                allowed = self._memory_fits(job.memory, self._memory)
                self._memory += job.memory
            out = None
            try:
                if allowed:
                    out = job.decode(lambda size, job=job: self._reserve(job, size))
            except Exception:  # noqa: BLE001, S110 - the ordinary decoder raises it
                pass
            finally:
                # Also for an error that ends this thread: the reader must not wait.
                with self._changed:
                    self._memory -= job.memory
                    if not job.dropped:
                        job.out = out
                        if out is None:
                            self._held -= job.held
                            job.held = 0
                    job.done = True
                    self._changed.notify_all()
            # Not held while this thread waits for the lock.
            del job, out

    def _reserve(self, job: _Job, size: int) -> bool:
        with self._changed:
            if job.dropped:
                return False
            first = next(iter(self._jobs.values()), None)
            if job is not first and self._held + size > self.max_bytes:
                return False
            job.held += size
            self._held += size
            return True


def block_jobs(config: StreamConfig) -> BlockJobs | None:
    """The jobs for one stream opened with ``config``, or ``None`` when it is decoded
    without threads: they are not asked for, the decoders run in a child process, or the
    source cannot seek or has no known size. A pipe's bytes may not have come yet, and
    the bytes read of a source of unknown size are the ratio guard's denominator.

    The jobs together, their input, output and dictionaries, stay within
    ``max_decoder_memory``, and their input and output within half of it.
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

    jobs: BlockJobs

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
        """Whether to read no further ahead now: enough blocks wait, or none was found
        in more input than is worth holding."""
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
        self.held = 0
        self.finder.jobs.clear()

    @property
    def wants_more(self) -> bool:
        return not (self.stopped or self.ended or self.finder.full)

    def add(self, piece: bytes) -> None:
        if not piece:
            self.ended = True
            self.finder.end()
            return
        self._pieces.append(piece)
        self.held += len(piece)
        self.finder.feed(piece)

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
        self.held -= len(piece)
        return piece
