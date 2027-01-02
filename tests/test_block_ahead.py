"""One compressed stream whose blocks are decoded on threads (``streams.block_ahead``).

The threads only save time: the bytes, errors, warnings, seek points and limits are
those of a decode without them. ``dev-docs/topics/decode-ahead.md``.
"""

from __future__ import annotations

import ast
import bz2
import contextlib
import dataclasses
import functools
import io
import itertools
import os
import random
import signal
import tarfile
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.config import DecoderLimits, ProcessIsolation
from archivey.exceptions import ArchiveyError, CorruptionError, TruncatedError
from archivey.internal.caller_stop import release_left_held
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams import block_ahead, decompressor_stream
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead, block_jobs
from archivey.internal.streams.codecs import bzip2_ahead
from archivey.internal.streams.codecs.bzip2_blocks import (
    BLOCK_MAGIC,
    EOS_MAGIC,
    Bzip2BlockDecompressor,
    find_markers,
)
from archivey.internal.streams.decode_pool import POOL
from archivey.internal.streams.decompressor_stream import DecompressorStream
from tests.memory_util import traced_peak
from tests.streams_util import NonSeekableBytesIO, insert_bits
from tests.test_read_after_failure import _in_its_own_thread, _Interrupt, _interrupt_in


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


@pytest.fixture(autouse=True)
def no_thread_from_before() -> None:
    """One that still ends the last test's block would count against this one."""
    _wait_until(lambda: not POOL._running)


@pytest.fixture
def taken(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bool]]:
    """Read ahead from the first byte, whatever the size and the memory limit. One entry
    for each block the decoder asked for: whether a thread had decoded it."""
    monkeypatch.setattr(decompressor_stream, "START_AFTER", 0)
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    monkeypatch.setattr(block_ahead, "MIN_MEMORY", 0)
    asked: list[bool] = []
    take = BlockJobs.take

    def record(self: BlockJobs, key: Any) -> Any:
        _wait_until_begun(self, key)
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


def test_a_cut_file_is_judged_within_the_memory_limit(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last block decodes to exactly the limit, and is judged again for the cut."""
    monkeypatch.setattr(bzip2_ahead, "_CALL", 1 << 13)
    rng = random.Random(3)
    # The first block packs to a quarter of its size, so a thread takes it within the
    # limit.
    data = bytes(rng.choices(range(4), k=100_000)) + b"a" * 400_000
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
        options["decoder_limits"] = DecoderLimits(
            max_decoder_memory=block_ahead.MIN_MEMORY - 1
        )
    with _open(source, 1 if why == "one thread" else 4, **options) as stream:
        out = b""
        while piece := stream.read(1 << 20):
            out += piece
    assert out == DATA * 5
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


def test_the_output_of_the_jobs_stays_within_its_own_limit() -> None:
    """800 bytes: 200 for the input, half of that once more for the decoder's copy of a
    block, and 500 for the output. No job may pass that, the first one neither."""
    jobs = BlockJobs(2, 800)
    assert jobs.max_input == 200
    both = threading.Barrier(2)
    asked, first_may_end = threading.Event(), threading.Event()
    allowed: dict[str, list[bool]] = {}

    def first(reserve: Any) -> bytes:
        both.wait(10)
        allowed["first"] = [reserve(300)]
        both.wait(10)
        assert asked.wait(10)
        _wait_until(lambda: jobs._held == 301)  # The second gave one byte.
        allowed["first"] += [reserve(500), reserve(499)]
        assert first_may_end.wait(10)
        return b"1"

    def second(reserve: Any) -> bytes:
        both.wait(10)
        both.wait(10)
        # What a job asks for replaces what it asked for before.
        allowed["second"] = [reserve(201), reserve(200), reserve(200), reserve(201)]
        asked.set()
        return b"2"

    jobs.add("first", 0, 1, first)
    jobs.add("second", 1, 2, second)
    assert asked.wait(10)
    first_may_end.set()
    assert (jobs.take("first"), jobs.take("second")) == (b"1", b"2")
    assert allowed == {
        "first": [True, False, True],
        "second": [False, True, True, False],
    }
    assert jobs.end_of("third") is None
    assert jobs._held == 0


def test_a_block_taken_counts_until_the_decoder_comes_to_the_next() -> None:
    """Of 800 bytes, 500 are for the output. The decoder has 300 of a block that it
    took, so a job that is not the first may have 200 more, and 500 after that."""
    jobs = BlockJobs(2, 800)
    ask, asked = threading.Event(), threading.Event()
    again = threading.Event()
    allowed: list[bool] = []

    def second(reserve: Any) -> bytes:
        assert ask.wait(10)
        allowed.extend([reserve(200), reserve(201)])
        asked.set()
        assert again.wait(10)
        allowed.extend([reserve(500), reserve(501)])
        return b""

    jobs.add(0, 0, 1, lambda reserve: bytes(300) if reserve(300) else None)
    assert jobs.end_of(0) == 1
    _wait_until_begun(jobs, 0)
    assert jobs.take(0) == bytes(300)
    # It waits for its turn behind a block that is not taken.
    jobs.add(1, 1, 2, lambda reserve: None)
    jobs.add(2, 2, 3, second)
    ask.set()
    assert asked.wait(10)
    assert jobs.end_of(1) == 2
    again.set()
    _wait_until(lambda: len(allowed) == 4)
    assert allowed == [True, False, True, False]
    jobs.clear()


def test_a_dropped_block_counts_until_its_thread_lets_go() -> None:
    """Of 800 bytes, 500 are for the output. A thread still has 400 of a block that the
    decoder did not want."""
    jobs = BlockJobs(2, 800)
    began, go_on, asked = threading.Event(), threading.Event(), threading.Event()
    allowed: list[bool] = []

    def dropped(reserve: Any) -> bytes:
        assert reserve(400)
        began.set()
        assert go_on.wait(10)
        allowed.append(reserve(401))
        return bytes(400)

    def after(reserve: Any) -> bytes:
        allowed.append(reserve(101))
        asked.set()
        return b""

    jobs.add(0, 0, 1, dropped)
    assert began.wait(10)
    jobs.clear()
    jobs.add(1, 1, 2, after)
    assert asked.wait(10)
    assert jobs._held == 400
    go_on.set()
    _wait_until(lambda: not _decoding())
    assert allowed == [False, False]
    assert jobs._held == 0


def test_a_decoder_with_a_large_block_of_its_own_leaves_the_limit_whole() -> None:
    """Blocks of 46 MB. A thread that finds no room for one leaves it to the ordinary
    decoder, which holds it whole beside what the threads have."""
    cap = block_ahead.MIN_MEMORY
    rng = random.Random(1)
    comp = bz2.BZ2Compressor()
    parts = [comp.compress(rng.randbytes(1) * 255) for _ in range(4 * 180_000)]
    blob = b"".join([*parts, comp.flush()])
    limits = DecoderLimits(max_decoder_memory=cap)
    sizes = []

    def read() -> None:
        with _open(blob, 4, decoder_limits=limits) as stream:
            while piece := stream.read(1 << 16):
                sizes.append(len(piece))

    assert traced_peak(read) <= cap
    assert sum(sizes) == 4 * 180_000 * 255


def test_a_stream_that_failed_holds_nothing(taken: list[bool]) -> None:
    """The caller may keep it, and only a seek makes it read on."""
    blob = bytearray(_blob("one"))
    blob[len(blob) // 3] ^= 0x55
    with _open(bytes(blob), 3, seekable=True) as stream:
        ahead = _engine(stream)._ahead
        assert ahead is not None
        with pytest.raises(CorruptionError) as first:
            while stream.read(1000):
                pass
        assert True in taken
        assert not ahead._pieces
        assert not ahead.finder.jobs._jobs
        with pytest.raises(CorruptionError) as second:
            stream.read(1000)
        assert str(second.value) == str(first.value)
        stream.seek(0)
        assert stream.read(50_000) == DATA[:50_000]
    _wait_until(lambda: not _decoding())


@pytest.mark.parametrize("size", [7, 1000, 65_536])
def test_a_block_decodes_from_the_pieces_it_was_read_in(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """Blocks at every bit of a byte, over pieces of any size."""
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    data = random.Random(6).randbytes(1_200_000)
    blob = bz2.compress(data, 1)
    starts = [bit for bit, _, _ in find_markers(blob, 0, len(blob) * 8)]
    assert len({bit % 8 for bit in starts[:-1]}) >= 5
    jobs = BlockJobs(3)
    ahead = InputAhead(bzip2_ahead.Bzip2BlockFinder(jobs))
    ahead.start(0)
    for at in range(0, len(blob), size):
        ahead.add(blob[at : at + size])
    out = b""
    for bit, end in itertools.pairwise(starts):
        assert jobs.end_of((bit, 1)) == end
        _wait_until_begun(jobs, (bit, 1))
        piece = jobs.take((bit, 1))
        assert piece is not None
        out += piece
    assert out == data


def test_a_job_holds_no_copy_of_its_input() -> None:
    data = random.Random(4).randbytes(250_000)
    jobs = BlockJobs(2)
    jobs._running = {block_ahead._Turn(), block_ahead._Turn()}  # so none starts
    ahead = InputAhead(bzip2_ahead.Bzip2BlockFinder(jobs))
    ahead.start(0)
    blob = bz2.compress(data, 1)
    for at in range(0, len(blob), 65_536):
        ahead.add(blob[at : at + 65_536])
    assert len(jobs._jobs) >= 2
    pieces = [id(piece) for piece in ahead._pieces]
    for job in jobs._jobs.values():
        views = cast("Any", job.decode).args[0]
        assert views
        assert all(id(view.obj) in pieces for view in views)


@pytest.mark.parametrize("what", ["false", "large", "false and large"])
def test_input_that_no_job_will_take_is_let_go(
    monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """A match of the magic inside a block can make a job that the decoder never comes
    to, and a block can be larger than the input held. Neither may keep the input."""
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    jobs = BlockJobs(2, 4 * 200_000)
    finder = bzip2_ahead.Bzip2BlockFinder(jobs)
    finder.level = 1
    ahead = InputAhead(finder)
    ahead.start(0)
    magic = BLOCK_MAGIC.to_bytes(6, "big")
    end = EOS_MAGIC.to_bytes(6, "big")
    head = magic + bytes(50) + end if "false" in what else b""
    head += b"BZh1" + magic if "large" in what else b""
    ahead.add(head + bytes(1000))
    _wait_until(lambda: not _decoding())  # It would keep the input a little longer.
    assert ahead.take()
    assert (jobs.needs_from is not None) is ("false" in what)
    assert (finder.needs_from is not None) is ("large" in what)
    for _ in range(100):
        ahead.add(bytes(10_000))
        assert ahead.held <= 200_000
        ahead.take()
    assert jobs.needs_from is None
    assert finder.needs_from is None
    assert ahead.held == 0


@pytest.mark.parametrize("cap", [1 << 15, 400_000, 2_000_000, 8_000_000])
@pytest.mark.parametrize("small", [True, False])
def test_the_input_held_stays_within_its_limit(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch, cap: int, small: bool
) -> None:
    """Whether or not it is for a job. One piece goes over where none is held, since the
    decoder needs it."""
    # Four threads in small blocks find room together within a cap of 400 kB. With less
    # room, each can take what another needs, and then no thread decodes a block.
    monkeypatch.setattr(bzip2_ahead, "_CALL", 1 << 14 if small else 1 << 16)
    data = random.Random(4).randbytes(2_000_000)
    size = 4096 if small else 500_000
    blob = b"".join(
        bz2.compress(data[at : at + size], 1) for at in range(0, len(data), size)
    )
    held: list[int] = []
    add = InputAhead.add

    def watch(self: InputAhead, piece: bytes) -> None:
        alone = not self.waiting
        add(self, piece)
        # Without what threads still have of dropped blocks.
        own = self.read_to - self._start
        assert own == sum(map(len, self._pieces))
        limit = self.finder.jobs.max_input
        assert own <= limit or (alone and own <= len(piece))
        held.append(own)

    monkeypatch.setattr(InputAhead, "add", watch)
    limits = DecoderLimits(max_decoder_memory=cap)
    want = _outcome(blob, 1, decoder_limits=limits)
    assert _outcome(blob, 4, decoder_limits=limits) == want
    assert held
    # A block of 500 kB packs to about 100 kB in each of its parts.
    assert (True in taken) is (cap >= (400_000 if small else 2_000_000))


def test_a_block_given_out_is_let_go(taken: list[bool]) -> None:
    """Not only once the decoder has the next one."""
    with _open(_blob("one"), 2) as stream:
        decoder = _engine(stream)._decoder
        blocks = 0
        while stream.read(1000):
            ready = decoder._decomp._ready
            blocks += bool(ready)
            assert ready or ready.obj == b""
    assert blocks and True in taken


def test_all_that_is_held_stays_within_the_bound(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Input, the decoder's own copy of it, and output, for each step of a job."""
    cap = 4_000_000
    inputs: list[InputAhead] = []
    copies: list[int] = []
    peak = 0
    reserve, start = BlockJobs._reserve, InputAhead.start
    step = Bzip2BlockDecompressor._step

    def watch(self: BlockJobs, job: Any, size: int) -> bool:
        nonlocal peak
        with self._changed:
            allowed = reserve(self, job, size)
            if allowed:
                peak = max(peak, inputs[-1].held + self._held)
        return allowed

    def note(self: InputAhead, offset: int) -> None:
        inputs.append(self)
        start(self, offset)

    def count(self: Bzip2BlockDecompressor) -> bool:
        copies.append(len(self._input))
        return step(self)

    monkeypatch.setattr(BlockJobs, "_reserve", watch)
    monkeypatch.setattr(InputAhead, "start", note)
    monkeypatch.setattr(Bzip2BlockDecompressor, "_step", count)
    limits = DecoderLimits(max_decoder_memory=cap)
    assert _outcome(_blob("one"), 4, decoder_limits=limits)[:2] == (DATA, None)
    assert True in taken
    copy = inputs[-1].finder.jobs.max_input // 2
    assert max(copies) <= copy
    assert 0 < peak <= cap // 2 - copy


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


@pytest.mark.parametrize("over", [0, 1])
def test_a_job_has_no_more_input_than_a_block_can_have(over: int) -> None:
    jobs = BlockJobs(2)
    ahead = InputAhead(bzip2_ahead.Bzip2BlockFinder(jobs))
    ahead.start(0)
    magic = bytes.fromhex("314159265359")
    # Markers that lie ``_MAX_PACKED`` bytes apart, and one more.
    gap = bzip2_ahead._MAX_PACKED - len(magic) + over
    ahead.add(b"BZh9" + magic + bytes(gap) + magic + bytes(4))
    assert (jobs.needs_from is None) == bool(over)
    jobs.clear()


def test_a_long_way_without_a_marker_is_not_held() -> None:
    finder = bzip2_ahead.Bzip2BlockFinder(BlockJobs(2))
    piece = bytes(1 << 16)
    for head in (b"", _blob("one")[:60_000], _blob("one")):
        ahead = InputAhead(finder)
        ahead.start(0)
        ahead.add(head)
        for _ in range(100):
            ahead.add(piece)
        assert finder.full
        assert finder.needs_from is None
        assert len(finder._tail) < 20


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


@_in_its_own_thread
def test_an_interrupt_on_any_line_costs_no_bytes_and_no_thread(
    taken: list[bool],
) -> None:
    check_interrupts_on_any_line(_blob("one"), DATA)
    assert any(taken)


def check_interrupts_on_any_line(raw: bytes, data: bytes) -> None:
    """Lines of ``block_ahead`` on the reader's thread. The next read goes on from
    ``tell()``, and every thread ends."""
    for line in range(1, 100_000, 9):
        with _open(raw, 3) as stream:
            with (
                _interrupt_in(block_ahead, line) as ran,
                contextlib.suppress(_Interrupt),
            ):
                stream.read(90_000)
                stream.read(170_000)
            if ran[0] < line:
                break
            at = stream.tell()
            assert stream.read() == data[at:], line
    assert line > 100
    _wait_until(lambda: not POOL._running)


def test_the_reader_leaves_the_lock_in_one_place() -> None:
    """PyPy 7.3 crashes when an interrupt comes in the exit of a ``with`` at its second
    ``return``. The tests on PyPy run only before a merge, so this looks at the source."""
    tree = ast.parse(Path(block_ahead.__file__).read_text(encoding="utf-8"))
    checked = 0
    for method in ast.walk(tree):
        # Only threads call this one, and no interrupt comes in them.
        if isinstance(method, ast.FunctionDef) and method.name != "_reserve":
            for block in ast.walk(method):
                if isinstance(block, ast.With):
                    checked += 1
                    returns = [n for n in ast.walk(block) if isinstance(n, ast.Return)]
                    assert len(returns) < 2, method.name
    assert checked > 5


@pytest.mark.parametrize("after", ["enter", "exit"])
def test_an_interrupt_beside_the_lock_leaves_no_thread_waiting(
    after: str, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    check_interrupts_beside_the_lock(_blob("one"), DATA, after, monkeypatch)
    assert any(taken)


def check_interrupts_beside_the_lock(
    raw: bytes, data: bytes, after: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal can stop ``Condition`` with its lock taken: before ``with`` knows of it,
    or before the release. The reader takes it again without a wait, so only the threads
    show it: they never end."""
    reader = threading.current_thread()
    uses = stop_at = interrupted = 0
    locks: list[threading.Condition] = []

    class Interrupted(threading.Condition):
        def _use(self) -> None:
            nonlocal uses
            if threading.current_thread() is reader:
                uses += 1
                if uses == stop_at:
                    raise KeyboardInterrupt

        def __enter__(self) -> bool:
            entered = super().__enter__()
            if after == "enter":
                self._use()
            return entered

        def __exit__(self, *args: object) -> None:
            if after == "exit":
                self._use()
            super().__exit__(*args)

    make = BlockJobs.__init__

    def init(self: BlockJobs, *args: Any, **kwargs: Any) -> None:
        make(self, *args, **kwargs)
        self._changed = Interrupted()
        locks.append(self._changed)

    monkeypatch.setattr(BlockJobs, "__init__", init)
    try:
        for nth in range(1, 1000):
            with _open(raw, 3) as stream:
                uses, stop_at = 0, nth
                try:
                    while stream.read(20_000):
                        pass
                    stop_at = 0  # The close takes the lock too.
                    break
                except KeyboardInterrupt:
                    at = stream.tell()
                stop_at = 0
                assert stream.read() == data[at:], nth
            interrupted += 1
            _wait_until(lambda: not POOL._running)
    finally:
        for lock in locks:  # A failure here must not fail the tests after it.
            release_left_held(lock)
    assert interrupted > 5


@pytest.mark.parametrize("at_work", [True, False])
def test_an_interrupted_start_allows_no_thread_too_many(
    at_work: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal can come once the new thread runs, before or after it took its job. It
    then counts until it ends, or decodes nothing."""
    threads: list[threading.Thread] = []
    active: set[int] = set()
    late, finish = threading.Event(), threading.Event()

    class Interrupted(threading.Thread):
        def start(self) -> None:
            threads.append(self)
            super().start()
            if self is threads[0]:
                if at_work:
                    _wait_until(lambda: len(active) == 1)
                raise KeyboardInterrupt

        def run(self) -> None:
            if self is threads[0] and not at_work:
                late.wait(30)
            super().run()

    def decode(reserve: Any) -> bytes:
        active.add(threading.get_ident())
        finish.wait(30)
        active.discard(threading.get_ident())
        return b"block"

    monkeypatch.setattr(threading, "Thread", Interrupted)
    jobs = BlockJobs(2)
    try:
        with pytest.raises(KeyboardInterrupt):
            jobs.add(0, 0, 1, decode)
        jobs.clear()
        for key in (1, 2, 3):
            jobs.add(key, key, key + 1, decode)
        assert len(threads) == (2 if at_work else 3)
        _wait_until(lambda: len(active) == 2)
        if not at_work:
            late.set()
            _wait_until(lambda: not threads[0].is_alive() or len(active) > 2)
        assert len(active) == 2
    finally:
        late.set()
        finish.set()
    assert [jobs.take(key) for key in (1, 2, 3)] == [b"block"] * 3
    _wait_until(lambda: not _decoding())
    assert not jobs._running
    assert not POOL._running


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_reads_on(taken: list[bool]) -> None:
    check_a_forked_child(_blob("one"), DATA)
    assert any(taken)


def check_a_forked_child(raw: bytes, data: bytes) -> None:
    with _open(raw, 3) as stream:
        head = stream.read(100_000)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # A fork with threads.
            pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the forked process
            code = 1
            try:
                signal.alarm(20)  # Ends a child that hangs.
                code = 0 if head + stream.read() == data else 2
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        assert status == 0
        assert head + stream.read() == data


def _wait_until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.005)


def _wait_until_begun(jobs: BlockJobs[Any], key: Any) -> None:
    """Call it before ``take`` where a thread has to have decoded the block: the decoder
    decodes one itself when no thread has begun it, and a thread can start late."""
    job = jobs._jobs.get(key)
    if job is not None:
        _wait_until(lambda: job.started or not jobs._running)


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
    """decode-ahead.md §3 rules 1 and 4: a thread gives the block up at the bound of the
    output, and the ordinary decoder raises what it raises without threads. Each block
    here decodes to 23 MB."""
    cap = 4 << 20
    held = 0
    reserve = BlockJobs._reserve

    def watch(self: BlockJobs, job: Any, size: int) -> bool:
        nonlocal held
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
    assert 0 < held <= cap // 2


def test_the_memory_of_the_jobs_is_half_of_the_decoder_limit_when_lower() -> None:
    def bound(limit: int | None) -> int:
        jobs = block_jobs(
            StreamConfig(
                use_indexed_bzip2=AcceleratorMode.OFF,
                decode_threads=4,
                source_seekable=True,
                compressed_input_size=1000,
                decoder_limits=DecoderLimits(max_decoder_memory=limit),
            ),
            dictionaries=True,
        )
        assert jobs is not None
        return jobs.max_input * 3 // 2 + jobs._max_output

    assert bound(None) == bound(1 << 40) == block_ahead.MAX_AHEAD_BYTES
    assert bound(block_ahead.MIN_MEMORY) == block_ahead.MIN_MEMORY // 2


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
    assert block_jobs(config, dictionaries=True) is not None
    assert block_jobs(dataclasses.replace(config, **change), dictionaries=True) is None


@pytest.mark.parametrize("how", ["reset", "fed"])
def test_the_input_of_a_dropped_block_counts_until_its_thread_lets_go(
    how: str,
) -> None:
    """The threads still have all of it, so the next input has to fit beside it."""
    jobs = BlockJobs(2, 4 * 1000)
    finder = bzip2_ahead.Bzip2BlockFinder(jobs)
    ahead = InputAhead(finder)
    ahead.start(0)
    for _ in range(3):
        ahead.add(bytes(300))
    began, go_on = threading.Semaphore(0), threading.Event()

    def decode(views: list[memoryview], reserve: Any) -> None:
        began.release()
        assert go_on.wait(10)
        assert sum(map(len, views)) == 300

    for n in range(2):  # both point into the second piece
        views = ahead.between(300 * n + 150, 300 * n + 450)
        jobs.add(n, 300 * n + 150, 300 * n + 450, functools.partial(decode, views))
    for _ in range(2):
        assert began.acquire(timeout=10)
    if how == "reset":
        ahead.reset()
        ahead.start(0)
    else:
        jobs.drop_all()
        for _ in range(3):
            assert ahead.take()
    assert ahead.held == 900
    assert ahead.wants(100)
    assert not ahead.wants(101)
    ahead.add(bytes(300))  # the decoder itself needs it
    assert ahead.held == 1200
    go_on.set()
    _wait_until(lambda: not _decoding())
    assert ahead.held == 300
    assert ahead.wants(700)
    # The next block dropped does not bring the old count back.
    go_on.clear()
    jobs.add(2, 0, 300, functools.partial(decode, [memoryview(bytes(300))]))
    assert began.acquire(timeout=10)
    jobs.drop_all()
    assert ahead.held == 300
    assert ahead.wants(700)
    go_on.set()
    _wait_until(lambda: not _decoding())


def test_input_ahead_gives_the_pieces_back_in_order() -> None:
    class Finder:
        jobs = BlockJobs(2)
        input: InputAhead
        full = False
        needs_from: int | None = None

        def restart(self, offset: int) -> None: ...
        def feed(self, data: bytes) -> None: ...
        def give_up(self) -> None: ...
        def end(self) -> None: ...

    finder = Finder()
    ahead = InputAhead(finder)
    ahead.start(10)
    assert not ahead.waiting
    for piece in (b"abc", b"de", b"fgh"):
        ahead.add(piece)
    assert (ahead.held, ahead.read_to) == (8, 18)
    assert ahead.take() == b"abc"
    assert ahead.held == 5
    finder.needs_from = 14
    assert ahead.take() == b"de"
    assert ahead.held == 5  # the finder is in a block that starts in it
    assert b"".join(ahead.between(14, 17)) == b"efg"
    assert b"".join(ahead.between(14, 99)) == b"efgh"
    finder.needs_from = None
    assert ahead.take() == b"fgh"
    assert ahead.held == 0
    assert not ahead.waiting
    ahead.add(b"")
    assert ahead.waiting
    assert not ahead.wants(1)
    assert ahead.take() == b""
