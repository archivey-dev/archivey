"""The threads and the memory that everything decoded ahead shares
(``streams.decode_pool``, ``dev-docs/topics/decode-ahead.md`` §4)."""

from __future__ import annotations

import bz2
import gc
import io
import os
import random
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Iterator
from typing import Any

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.internal.streams import block_ahead, decode_ahead, decompressor_stream
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead
from archivey.internal.streams.codecs import bzip2_ahead, lzip_ahead
from archivey.internal.streams.decode_ahead import DecodeAhead, InflateAhead
from archivey.internal.streams.decode_pool import POOL, DecodePool, Share
from tests.streams_util import make_multi_member_lzip
from tests.test_block_ahead import _wait_until, _wait_until_begun

_MIB = 1 << 20


def _data(seed: int, size: int) -> bytes:
    rng = random.Random(seed)
    return b"".join(
        rng.randbytes(700) + bytes([65 + i % 20]) * 1300 for i in range(size // 2000)
    )


DATA = _data(1, 1_200_000)
BZ2 = bz2.compress(DATA, 1)
LZIP = make_multi_member_lzip(
    [DATA[i : i + 100_000] for i in range(0, len(DATA), 100_000)], 16
)
FILES = {f"m{i}": _data(i, 1_100_000) for i in range(6)}


@pytest.fixture(scope="module")
def mixed_zip() -> bytes:
    """Deflated members, which a pass decodes ahead, around a bzip2 one, whose blocks
    decode on threads."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for i, (name, data) in enumerate(FILES.items()):
            z.writestr(name, data, zipfile.ZIP_BZIP2 if i % 3 == 1 else None)
    return out.getvalue()


@pytest.fixture(autouse=True)
def from_the_start(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Blocks go to threads whatever their size and place. Nothing is left in the pool
    by a test, nor taken over from one before."""
    monkeypatch.setattr(decompressor_stream, "START_AFTER", 0)
    monkeypatch.setattr(bzip2_ahead, "_MIN_PACKED", 0)
    monkeypatch.setattr(lzip_ahead, "_MIN_PACKED", 0)
    _wait_until_empty()
    yield
    _wait_until_empty()


def _wait_until_empty() -> None:
    deadline = time.monotonic() + 10
    while POOL._running or POOL._held:
        gc.collect()
        assert time.monotonic() < deadline, (POOL._running, POOL._held)
        time.sleep(0.005)


def _config(threads: int, **kwargs: Any) -> ArchiveyConfig:
    return ArchiveyConfig(use_rapidgzip="off", decode_threads=threads, **kwargs)


def _read_zip(blob: bytes, threads: int) -> dict[str, bytes]:
    out = {}
    with (
        archivey.open_archive(io.BytesIO(blob), config=_config(threads)) as reader,
        reader.stream_members() as members,
    ):
        for member, stream in members:
            assert stream is not None
            data = b""
            while piece := stream.read(50_000):
                data += piece
            out[member.name] = data
    return out


def _read_stream(blob: bytes, threads: int) -> bytes:
    out = b""
    with archivey.open_stream(io.BytesIO(blob), config=_config(threads)) as stream:
        while piece := stream.read(50_000):
            out += piece
    return out


def test_all_readers_share_the_threads(
    mixed_zip: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two passes over a ZIP and two streams at once, with ``decode_threads=3``."""
    lock = threading.Lock()
    at_work: set[int] = set()
    kinds: set[str] = set()
    peak = 0

    def counted(call: Any, kind: str) -> Any:
        def run(*args: Any, **kwargs: Any) -> Any:
            nonlocal peak
            if threading.current_thread().name != "archivey-decode":
                return call(*args, **kwargs)
            with lock:
                at_work.add(threading.get_ident())
                kinds.add(kind)
                peak = max(peak, len(at_work))
            try:
                time.sleep(0.001)  # so that they overlap
                return call(*args, **kwargs)
            finally:
                with lock:
                    at_work.discard(threading.get_ident())

        return run

    monkeypatch.setattr(
        InflateAhead, "decompress", counted(InflateAhead.decompress, "member")
    )
    monkeypatch.setattr(
        bzip2_ahead, "_decode_block", counted(bzip2_ahead._decode_block, "block")
    )
    bad: list[object] = []

    def reader(blob: bytes, want: object) -> None:
        try:
            read = _read_zip if blob is mixed_zip else _read_stream
            for _ in range(3):
                assert read(blob, 3) == want
        except BaseException as exc:  # noqa: BLE001 - reported below
            bad.append(exc)

    jobs = [(mixed_zip, FILES), (BZ2, DATA), (mixed_zip, FILES), (BZ2, DATA)]
    readers = [threading.Thread(target=reader, args=job) for job in jobs]
    for thread in readers:
        thread.start()
    for thread in readers:
        thread.join()
    assert bad == []
    assert kinds == {"member", "block"}
    # And one for each pass, while it waits for the unit it reads.
    assert 3 <= peak <= 3 + 2


def test_all_readers_share_the_memory(
    mixed_zip: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many archives and streams, each left part-way."""
    limit = 2 * _MIB
    monkeypatch.setattr(POOL, "max_bytes", limit)
    monkeypatch.setattr(decode_ahead, "_STEP", 100_000)
    seen: list[Any] = []
    for cls in (BlockJobs, InputAhead, DecodeAhead):
        init = cls.__init__

        def noted(self: Any, *args: Any, _init: Any = init, **kwargs: Any) -> None:
            _init(self, *args, **kwargs)
            seen.append(self)

        monkeypatch.setattr(cls, "__init__", noted)

    def held() -> int:
        total = 0
        for one in seen:
            if isinstance(one, BlockJobs):
                with one._changed:
                    total += one._held
            else:
                total += one.held if isinstance(one, InputAhead) else one._held
        return total

    opened: list[Any] = []
    most = 0
    try:
        for n in range(16):
            if n % 4:
                stream: Any = archivey.open_stream(io.BytesIO(LZIP), config=_config(4))
            else:
                reader = archivey.open_archive(io.BytesIO(mixed_zip), config=_config(4))
                opened.append(reader)
                pass_ = iter(reader.stream_members())
                opened.append(pass_)
                stream = next(pass_)[1]
            opened.append(stream)
            for _ in range(3):
                assert stream.read(1000)
                time.sleep(0.002)
                most = max(most, held())
    finally:
        for one in reversed(opened):
            one.close()
    # Each of the four passes may have two steps of the unit it reads past the bound,
    # and each stream the piece of its source that it feeds next.
    assert limit // 2 < most <= limit + 4 * 2 * 100_000 + 12 * 65_536
    assert held() == 0


@pytest.mark.parametrize("taken", ["threads", "memory"])
def test_a_reader_goes_on_when_others_have_all_there_is(
    mixed_zip: bytes, taken: str
) -> None:
    share = Share(POOL)
    turns = []
    if taken == "threads":
        turns = [object() for _ in range(3)]
        assert all(POOL.enter(turn, None) for turn in turns)
    else:
        share.hold(POOL.max_bytes)
    try:
        assert _read_zip(mixed_zip, 3) == FILES
        assert _read_stream(BZ2, 3) == DATA
        assert _read_stream(LZIP, 3) == DATA
    finally:
        share.hold(0)
        for turn in turns:
            POOL.leave(turn)


def test_a_dropped_reader_gives_back_what_it_held() -> None:
    stream = archivey.open_stream(io.BytesIO(LZIP), config=_config(3))
    assert stream.read(1000) == DATA[:1000]
    assert POOL._held
    del stream
    _wait_until_empty()


def test_the_pool_adds_up() -> None:
    pool = DecodePool(100)
    one, two = Share(pool), Share(pool)
    assert one.try_hold(60)
    assert not two.try_hold(41)
    assert two.try_hold(40)
    assert one.fits(60) and not one.fits(61)
    two.hold(500)  # what its reader needs next
    assert not one.try_hold(1)
    del two
    gc.collect()
    assert one.try_hold(100)
    assert pool.enter("a", 2) and pool.enter("b", 2)
    assert not pool.enter("c", 2)
    assert pool.enter("c", 3)  # A reader that allows more.
    assert pool.enter("d", None)
    pool.leave("a")
    pool.leave("a")  # An interrupted start gives it back twice.
    pool.leave("e")
    assert len(pool._running) == 3


@pytest.mark.parametrize("kind", ["members", "blocks"])
def test_a_thread_counts_its_step_before_it_looks_whether_it_fits(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise the threads of two readers could look at once, and both go on."""
    counted: list[bool] = []
    fits = Share.fits

    def watch(self: Share, size: int) -> bool:
        if threading.current_thread() is not threading.main_thread():
            counted.append(POOL._held.get(self._key, 0) >= size)
        return fits(self, size)

    monkeypatch.setattr(Share, "fits", watch)
    if kind == "members":
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in FILES.items():
                z.writestr(name, data)
        assert _read_zip(out.getvalue(), 4) == FILES
    else:
        assert _read_stream(BZ2, 4) == DATA
    assert counted and all(counted)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_has_the_threads_to_itself() -> None:
    script = """
import os, warnings
warnings.simplefilter("ignore")
from archivey.internal.streams.decode_pool import POOL, Share
POOL.enter("turn", 1)
share = Share(POOL)
share.hold(POOL.max_bytes)
pid = os.fork()
if not pid:
    os._exit(0 if POOL.enter("child", 1) and Share(POOL).try_hold(1) else 1)
print(os.waitpid(pid, 0)[1])
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert run.stdout.strip() == "0", run.stderr


class _Never:
    """A finder that finds nothing. It holds the input from ``needs_from`` on."""

    input: InputAhead
    full = False

    def __init__(self) -> None:
        self.jobs = BlockJobs[bytes](2)
        self.needs_from: int | None = None

    def restart(self, offset: int) -> None: ...
    def feed(self, data: bytes) -> None: ...
    def end(self) -> None: ...
    def give_up(self) -> None:
        self.needs_from = None


def test_the_input_held_counts_in_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(POOL, "max_bytes", 1000)
    _wait_until_empty()
    finder, others = _Never(), Share(POOL)
    ahead = InputAhead(finder)
    ahead.start(0)
    for _ in range(2):
        assert ahead.wants(100)
        ahead.add(bytes(100))
    assert sum(POOL._held.values()) == ahead.held == 200
    assert ahead.wants(100)  # counted before the read
    assert sum(POOL._held.values()) == 300
    ahead.stop()  # the read failed
    assert sum(POOL._held.values()) == 200
    ahead.stopped = False
    others.hold(750)
    assert not ahead.wants(100)
    assert ahead.take() and ahead.take()
    assert sum(POOL._held.values()) == 750
    # The decoder's own read comes in all the same, and the open block goes.
    finder.needs_from = 200
    ahead.add(bytes(300))
    assert finder.needs_from is None
    assert ahead.take()
    assert sum(POOL._held.values()) == 750
    others.hold(0)


def test_the_output_of_the_blocks_counts_in_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No block may go past the pool's limit, not even the one the reader needs next."""
    monkeypatch.setattr(POOL, "max_bytes", 1000)
    _wait_until_empty()
    others = Share(POOL)
    others.hold(700)
    jobs: BlockJobs[bytes] = BlockJobs(2, 10_000)
    both = threading.Barrier(2)
    allowed: dict[int, list[bool]] = {}

    def job(n: int, *sizes: int) -> Any:
        def decode(reserve: Any) -> bytes:
            for other in range(2):  # one after the other
                both.wait(10)
                if other == n:
                    allowed[n] = [reserve(size) for size in sizes]
            both.wait(10)
            return bytes(100)

        return decode

    jobs.add(0, 0, 1, job(0, 400, 200))
    jobs.add(1, 1, 2, job(1, 101, 100))
    _wait_until_begun(jobs, 0)
    assert jobs.take(0) == bytes(100)
    assert allowed == {0: [False, True], 1: [False, True]}
    assert sum(POOL._held.values()) == 900  # also the block that was taken
    assert not jobs.full  # the next one may take 100 more
    others.hold(701)
    assert jobs.full
    assert jobs.end_of(1) == 2
    assert sum(POOL._held.values()) == 801
    jobs.clear()
    assert sum(POOL._held.values()) == 701
    others.hold(0)


def test_a_dropped_block_counts_in_the_pool_until_its_thread_lets_go() -> None:
    _wait_until_empty()
    jobs: BlockJobs[bytes] = BlockJobs(2, 10_000)
    begun, go_on = threading.Event(), threading.Event()

    def decode(reserve: Any) -> bytes:
        assert reserve(300)
        begun.set()
        assert go_on.wait(10)
        return bytes(300)

    jobs.add(0, 0, 1, decode)
    assert begun.wait(10)
    jobs.add(1, 1, 2, lambda reserve: None, size=200)
    _wait_until(lambda: jobs._jobs[1].done)
    jobs.clear()
    assert sum(POOL._held.values()) == 300
    go_on.set()
    _wait_until(lambda: not POOL._held)


def test_the_input_of_a_dropped_block_leaves_the_pool_with_its_thread() -> None:
    """Also when the stream is closed by then, and counts nothing again."""
    _wait_until_empty()
    finder = _Never()
    jobs = finder.jobs
    ahead = InputAhead(finder)
    ahead.start(0)
    ahead.add(bytes(300))
    begun, go_on = threading.Event(), threading.Event()

    def decode(reserve: Any) -> None:
        begun.set()
        assert go_on.wait(10)

    jobs.add(0, 0, 300, decode)
    assert begun.wait(10)
    ahead.reset()
    assert sum(POOL._held.values()) == ahead.held == 300  # and not twice
    go_on.set()
    _wait_until(lambda: not POOL._held)
    assert ahead.held == 0


def test_a_read_for_the_decoder_past_the_pool_starts_no_thread() -> None:
    """Its thread would keep the input after a seek, so each seek could add more."""
    _wait_until_empty()
    go_on, others = threading.Event(), Share(POOL)

    def decode(reserve: Any) -> None:
        assert go_on.wait(10)

    class Finder(_Never):
        def feed(self, data: bytes) -> None:
            """Each read is one block, of an unknown size."""
            key = len(self.jobs._jobs)
            self.jobs.add(key, 0, len(data), decode)

    finder = Finder()
    jobs = finder.jobs
    ahead = InputAhead(finder)
    ahead.start(0)
    ahead.add(bytes(300))
    _wait_until(lambda: jobs._jobs[0].started)
    others.hold(POOL.max_bytes - 400)
    for _ in range(3):
        ahead.reset()
        ahead.start(0)
        assert not ahead.wants(300)
        ahead.add(bytes(300))  # the decoder needs it
        assert not jobs._jobs
    ahead.reset()
    go_on.set()
    _wait_until(lambda: not jobs._leaving)
    ahead.start(0)
    ahead.add(bytes(300))  # It fits now.
    assert jobs._jobs
    ahead.reset()
    others.hold(0)
    _wait_until_empty()


def test_the_input_ahead_grows_with_what_was_read() -> None:
    """A read that stops early has fetched at most about twice what it needed."""

    piece = bytes(1 << 16)
    finder = _Never()
    ahead = InputAhead(finder)
    ahead.start(1000)
    fed = 0
    for _ in range(600):
        while ahead.wants(len(piece)):
            ahead.add(piece)
        limit = finder.jobs.max_input
        assert ahead.held == min(max(block_ahead._FIRST_AHEAD, fed), limit)
        fed += len(ahead.take())
    assert fed > 4 * block_ahead._FIRST_AHEAD
