"""One compressed stream whose blocks are decoded on threads (``streams.block_ahead``).

The threads only save time: the bytes, errors, warnings, seek points and limits are
those of a decode without them. ``dev-docs/topics/decode-ahead.md``.
"""

from __future__ import annotations

import bz2
import dataclasses
import functools
import io
import random
import tarfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.config import DecoderLimits, ProcessIsolation
from archivey.exceptions import ArchiveyError, CorruptionError, TruncatedError
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams import block_ahead, decompressor_stream
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead, block_jobs
from archivey.internal.streams.codecs import bzip2_ahead
from archivey.internal.streams.codecs.bzip2_blocks import BLOCK_MAGIC, find_markers
from archivey.internal.streams.decode_pool import POOL
from archivey.internal.streams.decompressor_stream import DecompressorStream
from tests.streams_util import NonSeekableBytesIO, insert_bits


def _text(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    words = [rng.randbytes(rng.randint(1, 5)).hex().encode() for _ in range(3000)]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) + b" "
    return bytes(out[:size])


DATA = _text(900_000, 5)


@functools.cache
def _blob(kind: str) -> bytes:
    if kind == "one":
        return bz2.compress(DATA, 1)
    if kind == "streams":  # as pbzip2 writes, with an empty stream among them
        parts = [
            bz2.compress(DATA[i : i + 90_000]) for i in range(0, len(DATA), 90_000)
        ]
        return b"".join([*parts[:3], bz2.compress(b""), *parts[3:]])
    assert kind == "levels"
    return b"".join(
        bz2.compress(DATA[i * 300_000 : (i + 1) * 300_000], level)
        for i, level in enumerate((1, 3, 2))
    )


KINDS = ["one", "streams", "levels"]


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bool]]:
    """Read ahead from the first byte, whatever the size. One entry for each block the
    decoder asked for: whether a thread had decoded it."""
    monkeypatch.setattr(decompressor_stream, "START_AFTER", 0)
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    # The threads of the test before can be in their last step.
    _wait_until(lambda: not POOL._running)
    asked: list[bool] = []
    take = BlockJobs.take

    def record(self: BlockJobs, key: Any) -> Any:
        out = take(self, key)
        asked.append(out is not None)
        return out

    monkeypatch.setattr(BlockJobs, "take", record)
    yield asked


def _engine(stream: Any) -> DecompressorStream:
    while not isinstance(stream, DecompressorStream):
        stream = stream._inner
    return stream


def _open(blob: bytes | Any, threads: int, **kwargs: Any) -> Any:
    source = io.BytesIO(blob) if isinstance(blob, bytes) else blob
    options = {
        name: kwargs.pop(name)
        for name in ("on_diagnostic", "on_source_read", "source_read_step", "seekable")
        if name in kwargs
    }
    config = ArchiveyConfig(use_rapidgzip="off", decode_threads=threads, **kwargs)
    return archivey.open_stream(source, config=config, **options)


def _outcome(blob: bytes, threads: int, size: int = 50_000, **kwargs: Any) -> Any:
    """Everything a caller can see of a whole read, and the seek points it left."""
    warnings: list[tuple[Any, str]] = []
    out, error = b"", None
    with _open(
        blob,
        threads,
        seekable=True,
        on_diagnostic=lambda d: warnings.append((d.code, d.message)),
        **kwargs,
    ) as stream:
        try:
            while piece := stream.read(size):
                out += piece
        except ArchiveyError as exc:
            error = (type(exc), str(exc))
        points = [
            (p.decompressed_offset, p.compressed_offset)
            for p in _engine(stream)._seek_points
        ]
    return out, error, warnings, points


@pytest.mark.parametrize("damaged", [False, True])
def test_a_cut_near_a_marker_is_told_as_without_threads(
    damaged: bool, taken: list[bool]
) -> None:
    """A decoder that starts at a block gets the last bits filled up with zeros. They are
    not in the source, so what it makes of them is no damage: the file is cut short."""
    blob = _blob("one")
    markers = [bit for bit, _, _ in find_markers(blob, 0, len(blob) * 8)]
    assert {bit % 8 for bit in markers[1:-1]} >= {1, 7}
    errors = set()
    for bit in markers[-6:]:
        # From just before the marker to the end of the next block's first fields.
        for cut in range(bit // 8 - 1, min(bit // 8 + 16, len(blob))):
            data = bytearray(blob[:cut])
            if damaged:
                data[-1] ^= 1 << cut % 8
            want = _outcome(bytes(data), 1)
            assert _outcome(bytes(data), 4) == want, (bit, cut)
            errors.add(want[1][0])
    assert True in taken
    assert errors == {TruncatedError} | ({CorruptionError} if damaged else set())


def test_a_cut_file_is_judged_within_the_memory_limit(taken: list[bool]) -> None:
    """The last block decodes to exactly the limit, and is judged again for the cut."""
    rng = random.Random(2)
    # The first block packs to half its size, so a thread takes it within the limit.
    data = bytes(rng.choices(range(16), k=100_000)) + b"a" * 400_000
    data += rng.randbytes(500)
    blob = bz2.compress(data, 1)
    _, second, end = (bit for bit, _, _ in find_markers(blob, 0, len(blob) * 8))
    assert second % 8
    first_size = len(bz2.BZ2Decompressor().decompress(blob[: second // 8 + 7]))
    limits = DecoderLimits(max_decoder_memory=len(data) - first_size)
    cut = blob[: end // 8 + 1]
    want = _outcome(cut, 1, decoder_limits=limits)
    assert len(want[0]) == len(data)
    assert want[1][0] is TruncatedError
    assert _outcome(cut, 4, decoder_limits=limits) == want
    assert True in taken


@pytest.mark.parametrize("size", [777, 50_000, -1])
@pytest.mark.parametrize("kind", KINDS)
def test_the_threads_change_nothing_a_caller_sees(
    kind: str, size: int, taken: list[bool]
) -> None:
    want = _outcome(_blob(kind), 1, size)
    assert want[:2] == (DATA, None)
    assert taken == []
    assert _outcome(_blob(kind), 3, size) == want
    assert taken.count(True) >= 8 if kind != "levels" else taken.count(True) >= 5


def _damaged(kind: str, what: str) -> bytes:
    blob = bytearray(_blob(kind))
    markers = find_markers(blob, 0, len(blob) * 8)
    blocks = [bit for bit, magic, _ in markers if magic == BLOCK_MAGIC]
    ends = [bit for bit, magic, _ in markers if magic != BLOCK_MAGIC]
    middle = blocks[len(blocks) // 2]
    if what == "data":
        blob[middle // 8 + 5_000] ^= 0x10
    elif what == "block marker":
        blob[middle // 8 + 2] ^= 0x10
    elif what == "block crc":
        blob[middle // 8 + 8] ^= 0x10
    elif what == "end marker":
        blob[ends[len(ends) // 2] // 8 + 2] ^= 0x10
    elif what == "end crc":
        blob[ends[len(ends) // 2] // 8 + 8] ^= 0x10
    elif what.endswith("before a block"):
        return insert_bits(blob, middle, int(what[0]))
    elif what.endswith("before an end"):
        return insert_bits(blob, ends[len(ends) // 2], int(what[0]))
    elif what == "cut":
        del blob[middle // 8 + 5_000 :]
    elif what == "cut at a block":
        del blob[middle // 8 + 11 :]
    elif what == "trailing data":
        blob += b"not bzip2 at all" * 10_000
    else:
        assert what == "zeros after"
        blob += bytes(100_000)
    return bytes(blob)


@pytest.mark.parametrize("level", ["off", "before_damage", "all"])
@pytest.mark.parametrize(
    "what",
    [
        "data",
        "block marker",
        "block crc",
        "end marker",
        "end crc",
        "1 bit before a block",
        "4 bits before a block",
        "7 bits before a block",
        "1 bit before an end",
        "4 bits before an end",
        "7 bits before an end",
        "cut",
        "cut at a block",
        "trailing data",
        "zeros after",
    ],
)
@pytest.mark.parametrize("kind", KINDS)
def test_damage_reads_the_same_with_threads(
    kind: str, what: str, level: Any, taken: list[bool]
) -> None:
    blob = _damaged(kind, what)
    want = _outcome(blob, 1, recover_partial_data=level)
    clean = _outcome(_blob(kind), 1, recover_partial_data=level)
    assert (want == clean) is (what == "zeros after")
    assert _outcome(blob, 3, recover_partial_data=level) == want
    assert True in taken


def test_a_marker_inside_a_block_is_not_a_block(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finder believes a match in the middle of a block. The two jobs that gives
    fail, and the block is decoded without them."""
    blob = _blob("one")
    markers = find_markers(blob, 0, len(blob) * 8)
    fake = (markers[3][0] + markers[4][0]) // 2

    def with_fake(data: Any, first: int, last: int) -> Any:
        found = find_markers(data, first, last)
        at = fake - finder[0]._bit
        if first <= at < last:
            found = sorted([*found, (at, BLOCK_MAGIC, 0)])
        return found

    finder: list[Any] = []
    feed = bzip2_ahead.Bzip2BlockFinder.feed

    def note(self: Any, data: bytes) -> None:
        finder[:] = [self]
        feed(self, data)

    monkeypatch.setattr(bzip2_ahead, "find_markers", with_fake)
    monkeypatch.setattr(bzip2_ahead.Bzip2BlockFinder, "feed", note)
    want = _outcome(blob, 1)
    assert _outcome(blob, 3) == want
    assert taken.count(False) == 1
    assert taken.count(True) >= 7


def test_seeks_read_what_they_read_without_threads(taken: list[bool]) -> None:
    rng = random.Random(8)
    with _open(_blob("one"), 3, seekable=True) as stream:
        for _ in range(60):
            at, size = rng.randrange(len(DATA)), rng.choice([1, 5_000, 250_000])
            stream.seek(at)
            assert stream.read(size) == DATA[at : at + size]
    assert True in taken


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []
    start = threading.Thread.start

    def record(self: threading.Thread) -> None:
        names.append(self.name)
        start(self)

    monkeypatch.setattr(threading.Thread, "start", record)
    return names


@functools.cache
def _large() -> bytes:
    return bz2.compress(DATA * 5, 1)


def test_a_small_read_or_seek_starts_no_thread(started: list[str]) -> None:
    with _open(_large(), 4, seekable=True) as stream:
        assert stream.read(100_000) == DATA[:100_000]
        assert started == []
        while stream.read(1 << 20):
            pass
        assert started
        del started[:]
        for at in (3_000_000, 1_000_000, 4_000_000):
            stream.seek(at)
            assert stream.read(1000) == (DATA * 5)[at : at + 1000]
        assert started == []


@pytest.mark.parametrize(
    "why", ["one thread", "a pipe", "decoders in a child process", "a decoder limit"]
)
def test_who_reads_without_threads(why: str, started: list[str]) -> None:
    source: Any = io.BytesIO(_large())
    options: dict[str, Any] = {}
    if why == "a pipe":
        source = NonSeekableBytesIO(_large())
    elif why == "decoders in a child process":
        options["process_isolation"] = ProcessIsolation.NATIVE_DECODERS
    elif why == "a decoder limit":
        # Every block but the first passes what is left of it.
        options["decoder_limits"] = DecoderLimits(max_decoder_memory=1 << 20)
    with _open(source, 1 if why == "one thread" else 4, **options) as stream:
        out = b""
        while piece := stream.read(1 << 20):
            out += piece
    assert out == DATA * 5
    if why != "a decoder limit":
        assert "archivey-decode" not in started


def test_the_blocks_held_stay_within_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """A block of one repeated byte decodes to 46 MB from 46 bytes at most. A thread
    gives up at the bound, and the decoder decodes that block when it gets there."""
    monkeypatch.setattr(decompressor_stream, "START_AFTER", 0)
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    monkeypatch.setattr(block_ahead, "MAX_AHEAD_BYTES", 60 << 20)
    peak = 0
    reserve = BlockJobs._reserve

    def watch(self: BlockJobs, job: Any, size: int) -> bool:
        nonlocal peak
        allowed = reserve(self, job, size)
        peak = max(peak, self._held)
        return allowed

    monkeypatch.setattr(BlockJobs, "_reserve", watch)
    size = 200 << 20
    blob = bz2.compress(bytes(size), 9)
    total = 0
    limits = DecoderLimits(max_decoder_memory=None, max_ratio=None)
    with _open(blob, 4, decoder_limits=limits) as s:
        while piece := s.read(1 << 20):
            assert not any(piece)
            total += len(piece)
    assert total == size
    # The first job may pass it alone, by one block.
    assert 0 < peak <= (60 << 20) + 47_000_000


@pytest.mark.parametrize("before", [0, 1])
def test_small_blocks_are_not_read_far_ahead(before: int) -> None:
    """Blocks too small for a job, alone or behind a stream that has jobs. A bounded
    read takes a bounded part of the source."""
    rng = random.Random(3)
    large = before * bz2.compress(DATA[:900_000] * 2, 1)
    small = b"".join(bz2.compress(rng.randbytes(4096)) for _ in range(50)) * 50
    blob = large + small
    assert len(small) > 10_000_000

    def fetched(threads: int) -> int:
        source = io.BytesIO(blob)
        with _open(source, threads) as s:
            left = (before * 1_800_000) + (1 << 20) + 65_536
            while left:
                left -= len(s.read(left))
            return source.tell()

    one = fetched(1)
    assert one < fetched(4) <= one + bzip2_ahead._MAX_PACKED + 500_000


def test_the_input_of_the_jobs_counts_against_the_bound() -> None:
    """Two jobs of 40 bytes of input under a bound of 100. The second may hold 20 bytes
    of output while the first is at work, and a third block gets no job."""
    jobs = BlockJobs(2, 100)
    both = threading.Barrier(2)
    asked, first_may_end = threading.Event(), threading.Event()
    allowed: list[bool] = []

    def first(reserve: Any) -> bytes:
        both.wait(10)
        assert first_may_end.wait(10)
        return b"1"

    def second(reserve: Any) -> bytes:
        both.wait(10)
        allowed.extend([reserve(90), reserve(20), reserve(1)])
        asked.set()
        return b"2"

    jobs.add("first", 1, 40, first)
    jobs.add("second", 2, 40, second)
    assert asked.wait(10)
    assert allowed == [False, True, False]
    jobs.add("third", 3, 41, second)  # its own input counts too
    assert jobs.end_of("third") is None
    jobs.found = 41
    assert jobs.full
    first_may_end.set()
    assert (jobs.take("first"), jobs.take("second")) == (b"1", b"2")


def test_a_job_counts_the_input_it_keeps() -> None:
    """It keeps the marker after its block too."""
    data = random.Random(4).randbytes(250_000)
    jobs = BlockJobs(2)
    kept: list[tuple[int, int]] = []

    def add(key: Any, end: int, packed: int, decode: Any) -> None:
        kept.append((packed, len(decode.args[0])))

    setattr(jobs, "add", add)  # noqa: B010
    finder = bzip2_ahead.Bzip2BlockFinder(jobs)
    finder.feed(bz2.compress(data, 1))
    assert len(kept) > 1
    assert all(counted == held for counted, held in kept)


def test_a_block_is_not_refused_for_the_room_its_own_input_took() -> None:
    """The input that was coming is in the other counts when the finder gives the block
    in it to a thread."""
    jobs = BlockJobs(2, 200)
    assert jobs.expect_input(60)
    jobs.ahead = jobs.found = 60
    jobs.add("block", 1, 60, lambda reserve: b"1")
    assert jobs.end_of("block") == 1
    assert jobs.take("block") == b"1"


@pytest.mark.parametrize("cap", [1 << 15, 100_000, 200_000, 400_000])
@pytest.mark.parametrize("small", [True, False])
def test_the_input_read_ahead_stays_within_a_small_bound(
    monkeypatch: pytest.MonkeyPatch, cap: int, small: bool
) -> None:
    """Counted after each piece and each block of input, whether or not it is for a
    job, and with what a thread could still take."""
    monkeypatch.setattr(decompressor_stream, "START_AFTER", 0)
    data = random.Random(4).randbytes(2_000_000)
    size = 4096 if small else 500_000
    blob = b"".join(
        bz2.compress(data[at : at + size], 1) for at in range(0, len(data), size)
    )
    held: list[int] = []
    feed = bzip2_ahead.Bzip2BlockFinder.feed

    def watch(self: Any, piece: bytes) -> None:
        feed(self, piece)
        copies = sum(job.packed for job in self.jobs._jobs.values() if not job.done)
        held.append(self.jobs.ahead + len(self._data) + copies)

    monkeypatch.setattr(bzip2_ahead.Bzip2BlockFinder, "feed", watch)
    limits = DecoderLimits(max_decoder_memory=cap)
    want = _outcome(blob, 1, decoder_limits=limits)
    assert _outcome(blob, 4, decoder_limits=limits) == want
    assert held and max(held) <= cap


def test_all_that_is_held_stays_within_the_bound(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Input and output, for every byte a job asks for."""
    peak = 0
    reserve = BlockJobs._reserve

    def watch(self: BlockJobs, job: Any, size: int) -> bool:
        nonlocal peak
        with self._changed:
            first = job is next(iter(self._jobs.values()), None)
        if first:  # so that the others get far enough to be counted
            time.sleep(0.01)
        with self._changed:
            first = job is next(iter(self._jobs.values()), None)
            allowed = reserve(self, job, size)
            if allowed and not first:
                # What is coming is counted, and not held yet.
                held = self._input_held() - self.coming + self._held
                peak = max(peak, held)
        return allowed

    monkeypatch.setattr(BlockJobs, "_reserve", watch)
    cap = 1_000_000
    limits = DecoderLimits(max_decoder_memory=cap)
    assert _outcome(_blob("one"), 4, decoder_limits=limits)[:2] == (DATA, None)
    assert True in taken
    assert 0 < peak <= cap // 2


class _Fails(io.BytesIO):
    """Raises ``error`` on the reads numbered in ``on``, or on every one that touches a
    byte from ``bad`` on."""

    def __init__(self, data: bytes, on: Any = (), bad: int | None = None) -> None:
        super().__init__(data)
        self.on, self.bad, self.reads = on, bad, 0
        self.error = OSError("the source failed")

    def _check(self) -> None:
        self.reads += 1
        if self.reads in self.on or (self.bad is not None and self.tell() >= self.bad):
            self.seek(3, 1)  # a failed read may move the source
            raise self.error

    def read(self, n: int | None = -1, /) -> bytes:
        self._check()
        return super().read(n)

    def readinto(self, buffer: Any, /) -> int:
        self._check()
        return super().readinto(buffer)


def test_a_read_error_that_does_not_come_back_is_not_reported(
    taken: list[bool],
) -> None:
    blob = _blob("one")
    for n in range(4, 20):
        source = _Fails(blob, on={n})
        out = b""
        failed = 0
        with _open(source, 3) as stream:
            while True:
                try:
                    piece = stream.read(20_000)
                except OSError:
                    failed += 1
                    continue
                if not piece:
                    break
                out += piece
        assert out == DATA, n
        assert failed <= 1
    assert True in taken


def test_the_threads_go_on_after_a_read_error(taken: list[bool]) -> None:
    """The bytes read again are shown to the finder too, or its offsets would be short
    by them from there on."""
    clean = _outcome(_blob("one"), 3)
    whole = len(taken)
    source = _Fails(_blob("one"))
    with _open(source, 3) as stream:
        source.on = {source.reads + 2}
        del taken[:]
        assert stream.read() == clean[0]
        assert source.reads >= min(source.on)
    assert taken == [True] * whole


def test_a_read_error_past_the_end_moves_no_trailing_data_report(
    taken: list[bool],
) -> None:
    blob = _blob("one") + b"not bzip2" * 100_000
    want = _outcome(blob, 1)
    assert want[2]
    warnings = []
    source = _Fails(blob)
    with _open(source, 3, on_diagnostic=lambda d: warnings.append(d.message)) as stream:
        out = stream.read(1000)
        source.bad = len(_blob("one")) + 70_000
        while piece := stream.read(50_000):
            out += piece
    assert out == want[0]
    assert warnings == [message for _code, message in want[2]]
    assert True in taken


def test_a_long_way_without_a_marker_is_not_held() -> None:
    finder = bzip2_ahead.Bzip2BlockFinder(BlockJobs(2))
    piece = bytes(1 << 16)
    for head in (b"", _blob("one")[:60_000], _blob("one")):
        finder.restart(0)
        finder.feed(head)
        for _ in range(100):
            finder.feed(piece)
        assert finder.full
        assert len(finder._data) <= bzip2_ahead._MAX_PACKED + (1 << 17)


def test_a_read_error_that_stays_is_raised_after_the_bytes_before_it(
    taken: list[bool],
) -> None:
    blob = _blob("one")
    got = []
    for threads in (1, 3):
        source = _Fails(blob)
        out = b""
        with _open(source, threads) as stream:
            source.bad = 200_000
            with pytest.raises(OSError, match="the source failed"):
                while True:
                    out += stream.read(20_000)
        got.append(out)
    assert got[0] == got[1]
    assert got[0] and DATA.startswith(got[0])
    assert True in taken


def test_a_stop_by_the_caller_while_reading_ahead_is_kept(taken: list[bool]) -> None:
    class Stop(Exception):
        pass

    stopped = 0
    for n in range(1, 40):
        calls = 0

        def callback(_progress: object, n: int = n) -> None:
            nonlocal calls
            calls += 1
            if calls == n:
                raise Stop

        try:
            stream = _open(_blob("one"), 3, on_source_read=callback, source_read_step=0)
        except Stop:
            continue
        with stream:
            try:
                while stream.read(20_000):
                    pass
            except Stop:
                stopped += 1
                for _ in range(2):
                    with pytest.raises(Stop):
                        stream.read(20_000)
    assert stopped


def test_an_interrupt_while_reading_ahead_leaves_the_right_bytes(
    taken: list[bool],
) -> None:
    class Interrupts(_Fails):
        pass

    for n in range(4, 16):
        source = Interrupts(_blob("one"), on={n})
        source.error = KeyboardInterrupt()  # type: ignore[assignment]
        out = b""
        with _open(source, 3) as stream:
            for _ in range(200):
                try:
                    piece = stream.read(20_000)
                except KeyboardInterrupt:
                    continue
                except ArchiveyError:
                    break  # refused after the interrupt: no wrong bytes
                if not piece:
                    assert out == DATA
                    break
                out += piece
        assert DATA.startswith(out)


def _wait_until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _decoding() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "archivey-decode"]


def test_closing_waits_for_no_thread_and_leaves_none(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    decode = bzip2_ahead._decode_block
    calls = []

    def slow(*args: Any) -> Any:
        calls.append(args)
        if len(calls) > 2:
            release.wait(30)
        return decode(*args)

    monkeypatch.setattr(bzip2_ahead, "_decode_block", slow)
    try:
        with _open(_blob("one"), 3) as stream:
            assert stream.read(1000) == DATA[:1000]
            _wait_until(lambda: len(calls) > 2 or len(calls) == 2)
        assert stream.closed
    finally:
        release.set()
    _wait_until(lambda: not _decoding())


def test_a_dropped_stream_leaves_no_thread(taken: list[bool]) -> None:
    stream = _open(_blob("one"), 3)
    assert stream.read(1000) == DATA[:1000]
    del stream
    _wait_until(lambda: not _decoding())


def test_no_thread_can_be_started(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    assert _outcome(_blob("one"), 3)[:2] == (DATA, None)
    assert taken and True not in taken


def test_a_tar_pass_reads_the_same_with_threads(taken: list[bool]) -> None:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:bz2", compresslevel=1) as tar:
        for i in range(12):
            info = tarfile.TarInfo(f"{i}.txt")
            info.size = 60_000 + i
            tar.addfile(info, io.BytesIO(DATA[i * 1000 :]))
    seen = []
    for threads in (1, 3):
        config = ArchiveyConfig(use_rapidgzip="off", decode_threads=threads)
        with archivey.open_archive(io.BytesIO(raw.getvalue()), config=config) as reader:
            seen.append(
                [
                    (m.name, s.read() if s is not None else None)
                    for m, s in reader.stream_members()
                ]
            )
    assert seen[0] == seen[1]
    assert len(seen[0]) == 12
    assert True in taken


def test_a_block_over_the_decoder_limit_is_refused_as_without_threads(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """decode-ahead.md §3 rules 1 and 4: a thread holds no more of the next block than
    the ordinary decoder would, which then raises what it raises without threads. Each
    block here decodes to 23 MB."""
    cap = 4 << 20
    held = 0
    reserve = BlockJobs._reserve

    def watch(self: BlockJobs, job: Any, size: int) -> bool:
        nonlocal held
        # Only the first of the jobs may pass half the limit, and it is not the first
        # until the reader has taken the ones before it.
        _wait_until(lambda: next(iter(self._jobs.values()), job) is job or job.dropped)
        allowed = reserve(self, job, size)
        held = max(held, job.held)
        return allowed

    monkeypatch.setattr(BlockJobs, "_reserve", watch)
    monkeypatch.setattr(bzip2_ahead, "_CALL", 1 << 16)
    runs = random.Random(3).randbytes(180_000).replace(b"\0", b"\1")
    runs = b"".join(bytes([value]) * 130 for value in runs)
    blob = bz2.compress(DATA, 1) + bz2.compress(runs * 2)
    limits = DecoderLimits(max_decoder_memory=cap, max_ratio=None)
    want = _outcome(blob, 1, decoder_limits=limits)
    assert "max_decoder_memory" in want[1][1]
    assert _outcome(blob, 4, decoder_limits=limits) == want
    assert True in taken
    assert cap // 2 < held <= cap


def test_the_jobs_hold_half_the_decoder_limit_when_that_is_lower() -> None:
    def bound(limit: int | None) -> int:
        jobs = block_jobs(
            StreamConfig(
                use_indexed_bzip2=AcceleratorMode.OFF,
                decode_threads=4,
                source_seekable=True,
                compressed_input_size=1000,
                decoder_limits=DecoderLimits(max_decoder_memory=limit),
            )
        )
        assert jobs is not None
        return jobs.max_bytes

    assert bound(None) == bound(1 << 40) == block_ahead.MAX_AHEAD_BYTES
    assert bound(10 << 20) == 5 << 20


@pytest.mark.parametrize(
    "change",
    [
        {"decode_threads": 1},
        {"source_seekable": False},
        {"compressed_input_size": None},
        {"probe_read_bound": 100},
        {"process_isolation": ProcessIsolation.NATIVE_DECODERS},
    ],
)
def test_which_configs_give_no_jobs(change: dict[str, Any]) -> None:
    config = StreamConfig(
        use_indexed_bzip2=AcceleratorMode.OFF,
        decode_threads=4,
        source_seekable=True,
        compressed_input_size=1000,
    )
    assert block_jobs(config) is not None
    assert block_jobs(dataclasses.replace(config, **change)) is None


def test_input_ahead_gives_the_pieces_back_in_order() -> None:
    class Finder:
        jobs = BlockJobs(2)
        full = False

        def restart(self, offset: int) -> None: ...
        def feed(self, data: bytes) -> None: ...
        def end(self) -> None: ...

    ahead = InputAhead(Finder())
    ahead.start(0)
    ahead.add(b"abc")
    ahead.add(b"de")
    assert ahead.held == 5
    assert (ahead.take(), ahead.take(), ahead.take()) == (b"abc", b"de", None)
    ahead.add(b"")
    assert not ahead.wants_more
    assert ahead.take() == b""
