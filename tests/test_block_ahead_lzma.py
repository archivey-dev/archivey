"""lzip members and xz blocks decoded on threads (``codecs.lzip_ahead``,
``codecs.xz_ahead``): what a caller sees is what a decode without threads gives.

``dev-docs/topics/decode-ahead.md`` §3.
"""

from __future__ import annotations

import functools
import io
import lzma
import os
import random
import struct
import threading
import time
import tracemalloc
import zlib
from collections.abc import Callable
from typing import Any, cast

import pytest

from archivey.config import DecoderLimits, FormatPolicy
from archivey.exceptions import CorruptionError
from archivey.internal.streams import block_ahead
from archivey.internal.streams.block_ahead import BlockJobs, InputAhead
from archivey.internal.streams.codecs import (
    lzip_ahead,
    lzip_decoder,
    xz_ahead,
    xz_decoder,
)
from archivey.types import CompressionAlgorithm
from tests.streams_util import make_lzip_member, make_multi_member_lzip
from tests.test_block_ahead import (
    _decoding,
    _engine,
    _Fails,
    _open,
    _outcome,
    _wait_until,
    _wait_until_begun,
    check_a_forked_child,
    check_interrupts_beside_the_lock,
    check_interrupts_on_any_line,
    no_thread_from_before,
    taken,
)
from tests.test_read_after_failure import _in_its_own_thread

# Both are fixtures.
from tests.test_salvage_segments_xz import _stream as xz_stream, _text

__all__ = ["no_thread_from_before", "taken"]

DATA = _text(900_000, 5)


def _parts(size: int) -> list[bytes]:
    return [DATA[i : i + size] for i in range(0, len(DATA), size)]


@functools.cache
def _blob(kind: str) -> bytes:
    if kind == "lzip":
        return make_multi_member_lzip(_parts(90_000))
    if kind == "lzip, one empty":
        parts = _parts(90_000)
        return make_multi_member_lzip([*parts[:4], b"", *parts[4:]])
    if kind == "lzip, one member":
        return make_multi_member_lzip([DATA])
    if kind == "xz":
        return xz_stream(DATA, block=90_000)[0]
    if kind == "xz, sha256":
        return xz_stream(DATA, lzma.CHECK_SHA256, block=90_001)[0]
    if kind == "xz, no check":
        return xz_stream(DATA, lzma.CHECK_NONE, block=90_000)[0]
    if kind == "xz, no sizes":
        return xz_stream(DATA, sizes=False, block=90_000)[0]
    if kind == "xz streams":
        return (
            xz_stream(DATA[:400_000], block=80_000)[0]
            + bytes(8)
            + lzma.compress(DATA[400_000:500_000])
            + xz_stream(DATA[500_000:], lzma.CHECK_CRC32, block=80_000)[0]
        )
    assert kind == "xz, mixed"
    return _mixed()


def _mixed() -> bytes:
    """Blocks with sizes in their headers, then some without, then some with."""
    sized = xz_stream(DATA, block=90_000)
    plain = xz_stream(DATA, sizes=False, block=90_000)
    out = bytearray(sized[0][:12])
    records = b""
    for n, (with_sizes, without) in enumerate(zip(sized[1], plain[1], strict=True)):
        blob, starts, at = (
            (plain[0], plain[1], without[0])
            if n in (3, 4)
            else (sized[0], sized[1], with_sizes[0])
        )
        index_at = len(blob) - 12 - (struct.unpack("<I", blob[-8:-4])[0] + 1) * 4
        end = starts[n + 1][0] if n + 1 < len(starts) else index_at
        block = blob[at:end]
        out += block
        data_size = len(DATA[n * 90_000 : (n + 1) * 90_000])
        records += _mbi(_unpadded(block)) + _mbi(data_size)
    index = b"\x00" + _mbi(len(sized[1])) + records
    index += bytes(-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    backward = struct.pack("<I", len(index) // 4 - 1)
    flags = bytes([0, lzma.CHECK_CRC64])
    out += index + struct.pack("<I", zlib.crc32(backward + flags)) + backward + flags
    return bytes(out) + b"YZ"


def _mbi(value: int) -> bytes:
    from tests.streams_util import encode_xz_mbi

    return encode_xz_mbi(value)


def _unpadded(block: bytes) -> int:
    from tests.test_salvage_segments_xz import _lzma2_length

    head = (block[0] + 1) * 4
    return head + _lzma2_length(block[head:]) + 8


WITH_JOBS = [
    "lzip",
    "lzip, one empty",
    "xz",
    "xz, sha256",
    "xz, no check",
    "xz streams",
    "xz, mixed",
]
KINDS = [*WITH_JOBS, "lzip, one member", "xz, no sizes"]


@pytest.fixture(autouse=True)
def small_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lzip_ahead, "_MIN_PACKED", 0)
    monkeypatch.setattr(xz_ahead, "_MIN_PACKED", 0)


@pytest.mark.parametrize("size", [777, 50_000, -1])
@pytest.mark.parametrize("kind", KINDS)
def test_the_threads_change_nothing_a_caller_sees(
    kind: str, size: int, taken: list[bool]
) -> None:
    want = _outcome(_blob(kind), 1, size)
    assert want[:2] == (DATA, None)
    assert taken == []
    assert _outcome(_blob(kind), 3, size) == want
    if kind in WITH_JOBS:
        assert taken.count(True) >= 5
        assert False not in taken


@pytest.mark.parametrize("size", [777, 20_000, -1])
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_last_block_decoded_without_a_thread(
    kind: str, size: int, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small last block goes to a decoder of its own, and the index comes right behind
    it: its output has to be out before the stream ends."""
    data = DATA[:850_000]
    monkeypatch.setattr(lzip_ahead, "_MIN_PACKED", 25_000)
    monkeypatch.setattr(xz_ahead, "_MIN_PACKED", 25_000)
    parts = [data[i : i + 90_000] for i in range(0, len(data), 90_000)]
    blob = (
        make_multi_member_lzip(parts)
        if kind == "lzip"
        else xz_stream(data, block=90_000)[0]
    )
    want = _outcome(blob, 1, size)
    assert want[0] == data
    assert _outcome(blob, 3, size) == want
    # Ten blocks: the last has no job, and the first read can hold the first two whole.
    assert taken.count(True) in (7, 8, 9)


def _index_at(blob: bytes) -> int:
    return len(blob) - 12 - (struct.unpack("<I", blob[-8:-4])[0] + 1) * 4


def _flip(at: Callable[[bytes], int]) -> Callable[[bytes], bytes]:
    def damage(blob: bytes) -> bytes:
        out = bytearray(blob)
        out[at(blob)] ^= 0x15
        return bytes(out)

    return damage


DAMAGE: dict[str, Callable[[bytes], bytes]] = {
    "middle": _flip(lambda b: len(b) // 2),
    "late": _flip(lambda b: len(b) * 4 // 5),
    "cut": lambda b: b[: len(b) * 3 // 5],
    "cut in the last bytes": lambda b: b[:-5],
    "last byte": _flip(lambda b: len(b) - 1),
    "bytes after": lambda b: b + b"something else" * 5000,
    "zeros after": lambda b: b + bytes(4096),
    "odd zeros after": lambda b: b + bytes(4097),
}


def _footer(at: int, bits: int) -> Callable[[bytes], bytes]:
    """The last footer with ``bits`` flipped at ``at``, and its CRC made to match."""

    def damage(blob: bytes) -> bytes:
        body = bytearray(blob[-8:-2])
        body[at] ^= bits
        return blob[:-12] + struct.pack("<I", zlib.crc32(body)) + body + b"YZ"

    return damage


XZ_DAMAGE: dict[str, Callable[[bytes], bytes]] = {
    "index": _flip(lambda b: _index_at(b) + 4),
    "index count": _flip(lambda b: _index_at(b) + 1),
    "index crc": _flip(lambda b: len(b) - 13),
    "footer crc": _flip(lambda b: len(b) - 12),
    "backward size": _flip(lambda b: len(b) - 8),
    "backward size, crc right": _footer(0, 1),
    "footer flags, first byte": _footer(4, 1),
    "footer flags, reserved bits": _footer(5, 0x10),
    "footer flags, another check": _footer(5, 1),
    "footer flags, both": _footer(5, 0x11),
    "index crc and footer flags": lambda b: _footer(5, 0x10)(
        _flip(lambda b: len(b) - 13)(b)
    ),
    "cut in the index": lambda b: b[: _index_at(b) + 5],
    "cut before the index": lambda b: b[: _index_at(b)],
    "cut before the footer": lambda b: b[:-12],
}
LZIP_DAMAGE: dict[str, Callable[[bytes], bytes]] = {
    "last crc": _flip(lambda b: len(b) - 20),
    "last data size": _flip(lambda b: len(b) - 16),
    "a member size": _flip(lambda b: b.index(b"LZIP", len(b) // 2) - 8),
    "a crc": _flip(lambda b: b.index(b"LZIP", len(b) // 2) - 20),
    "a data size": _flip(lambda b: b.index(b"LZIP", len(b) // 2) - 16),
    "a magic": _flip(lambda b: b.index(b"LZIP", len(b) // 2)),
    "a version": _flip(lambda b: b.index(b"LZIP", len(b) // 2) + 4),
    "a dictionary": _flip(lambda b: b.index(b"LZIP", len(b) // 2) + 5),
}


def _cases() -> list[tuple[str, str]]:
    return [
        (kind, what)
        for kind in KINDS
        if kind != "lzip, one member"
        for what in [*DAMAGE, *(LZIP_DAMAGE if kind.startswith("lzip") else XZ_DAMAGE)]
    ]


def _same(got: Any, want: Any) -> None:
    """A decoder call that raises gives up the seek points of what it passed, and the
    calls start at other places with threads. So one run can keep more of them."""
    assert got[:3] == want[:3]
    if want[1] is None:
        assert got[3] == want[3]
    else:
        fewer, more = sorted([got[3], want[3]], key=len)
        assert more[: len(fewer)] == fewer


@pytest.mark.parametrize("level", ["off", "before_damage", "all"])
@pytest.mark.parametrize(("kind", "what"), _cases())
def test_damage_reads_the_same_with_threads(
    kind: str, what: str, level: Any, taken: list[bool]
) -> None:
    damage = {**DAMAGE, **XZ_DAMAGE, **LZIP_DAMAGE}[what]
    blob = damage(_blob(kind))
    want = _outcome(blob, 1, recover_partial_data=level)
    got = _outcome(blob, 3, recover_partial_data=level)
    if level == "off":
        # That level gives up what the failing call decoded, and the calls start at
        # other places (decode-ahead.md §1 rule 1).
        assert got[1:3] == want[1:3]
        assert DATA.startswith(got[0])
    else:
        _same(got, want)
    if kind in WITH_JOBS:
        assert True in taken


def test_the_blocks_taken_leave_nothing_behind(
    taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the walk of a stream keeps for each block goes as the block is taken."""
    most = 0
    use = xz_ahead.XzBlocksDecompressor._use

    def watch(self: Any, size: int) -> None:
        nonlocal most
        use(self, size)
        most = max(most, len(self._walker.block_ends))

    monkeypatch.setattr(xz_ahead.XzBlocksDecompressor, "_use", watch)
    # Data that does not compress: hardly a block waits for the ordinary decoder.
    data = random.Random(1).randbytes(2_000_000)
    assert _outcome(xz_stream(data, block=16_384)[0], 3)[:2] == (data, None)
    assert taken.count(True) >= 60
    assert most <= 16


@pytest.mark.parametrize("kind", ["lzip", "xz"])
@pytest.mark.parametrize("before", [0, 1])
def test_small_blocks_are_not_read_far_ahead(
    kind: str, before: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blocks too small for a job, alone or behind some that have one. A bounded read
    takes a bounded part of the source."""
    monkeypatch.setattr(lzip_ahead, "_MIN_PACKED", 8 << 10)
    monkeypatch.setattr(xz_ahead, "_MIN_PACKED", 8 << 10)
    large = [DATA[:300_000]] * 6 * before
    small = random.Random(2).randbytes(10_000_000)
    if kind == "lzip":
        pieces = [small[i : i + 4096] for i in range(0, len(small), 4096)]
        blob = make_multi_member_lzip([*large, *pieces])
    else:
        blob = xz_stream(small, block=4096)[0]
        if before:
            blob = xz_stream(b"".join(large), block=300_000)[0] + blob

    def fetched(threads: int) -> int:
        source = io.BytesIO(blob)
        with _open(source, threads) as s:
            left = (before * 1_800_000) + (1 << 20) + 65_536
            while left:
                left -= len(s.read(left))
            return source.tell()

    one = fetched(1)
    assert one <= fetched(4) <= one + (2 << 20) + 500_000


@pytest.mark.parametrize("kind", KINDS)
def test_random_damage_reads_the_same_with_threads(
    kind: str, taken: list[bool]
) -> None:
    rng = random.Random(kind)
    for _ in range(40):
        blob = bytearray(_blob(kind))
        for _ in range(rng.choice([1, 1, 3])):
            blob[rng.randrange(len(blob))] ^= 1 << rng.randrange(8)
        if rng.random() < 0.2:
            del blob[rng.randrange(len(blob)) :]
        want = _outcome(bytes(blob), 1)
        _same(_outcome(bytes(blob), 3), want)


@pytest.mark.parametrize("kind", KINDS)
def test_seeks_read_what_they_read_without_threads(
    kind: str, taken: list[bool]
) -> None:
    rng = random.Random(8)
    with _open(_blob(kind), 3, seekable=True) as stream:
        for _ in range(60):
            at, size = rng.randrange(len(DATA)), rng.choice([1, 5_000, 250_000])
            stream.seek(at)
            assert stream.read(size) == DATA[at : at + size]
        stream.seek(0)
        assert stream.read() == DATA


@pytest.mark.parametrize("kind", ["lzip", "xz", "xz streams"])
def test_read_errors_that_do_not_come_back(kind: str, taken: list[bool]) -> None:
    for n in range(1, 12):
        source = _Fails(_blob(kind))
        out = b""
        with _open(source, 3) as stream:
            source.on = {source.reads + n}
            while True:
                try:
                    piece = stream.read(20_000)
                except OSError:
                    continue
                if not piece:
                    break
                out += piece
        assert out == DATA, n
    assert True in taken


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_magic_inside_a_member_is_not_a_member(kind: str, taken: list[bool]) -> None:
    """Stored bytes that look like a whole file of the same kind."""
    inner = _blob(kind)[:30_000]
    parts = [inner + DATA[:20_000], DATA[:80_000], inner * 2, DATA[:70_000]]
    whole = b"".join(parts)
    if kind == "lzip":
        blob = make_multi_member_lzip(parts)
    else:
        blob = xz_stream(whole, block=70_000)[0]
    want = _outcome(blob, 1)
    assert want[:2] == (whole, None)
    assert _outcome(blob, 3) == want
    assert True in taken


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_large_dictionaries_together_stay_within_the_limit(
    kind: str, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dictionaries are 1 MiB. One thread's and the ordinary decoder's fit beside
    the output that may be held, and a second thread's does not."""
    peak = 0
    fits = BlockJobs._memory_fits

    def watch(self: BlockJobs, memory: int, others: int, own: int) -> bool:
        nonlocal peak
        allowed = fits(self, memory, others, own)
        if allowed:
            peak = max(peak, others + memory)
        return allowed

    monkeypatch.setattr(BlockJobs, "_memory_fits", watch)
    limits = DecoderLimits(max_decoder_memory=5 << 20)
    want = _outcome(_blob(kind), 1, decoder_limits=limits)
    assert want[:2] == (DATA, None)
    assert _outcome(_blob(kind), 4, decoder_limits=limits) == want
    assert True in taken
    assert 0 < peak <= (5 << 20) - (5 << 19) - (1 << 20)


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_block_too_large_to_hold_twice_is_decoded_without_threads(
    kind: str, taken: list[bool]
) -> None:
    data = (DATA * 3)[:2_600_000]
    parts = [data[:1_300_000], data[1_300_000:]]
    blob = (
        make_multi_member_lzip(parts, 16)
        if kind == "lzip"
        else xz_stream(data, block=1_300_000)[0]
    )
    # A quarter of this may be one block.
    limits = DecoderLimits(max_decoder_memory=5 << 20)
    assert _outcome(blob, 3, decoder_limits=limits)[:2] == (data, None)
    assert taken == []


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_the_ordinary_decoders_dictionary_leaves_less_for_the_threads(
    kind: str, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two of the blocks have a dictionary that takes nearly all of the limit. While the
    ordinary decoder has one, no thread may hold even a small one."""
    cap = 17 << 20
    blob = _with_large_dictionaries(kind, (0, 5))
    lock = threading.Lock()
    threads = 0
    own: Callable[[], int | None] = int
    over = []

    def check(more: int) -> None:
        nonlocal threads
        with lock:
            threads += more
            held = own() or 0
            if threads and cap // 2 + threads + held > cap:
                over.append((threads, held))

    add = BlockJobs.add

    def counted(
        self: BlockJobs, key: Any, start: int, end: int, decode: Any, **kw: Any
    ) -> None:
        def work(reserve: Any) -> Any:
            check(kw["memory"])
            try:
                time.sleep(0.002)
                return decode(reserve)
            finally:
                check(-kw["memory"])

        add(self, key, start, end, work, **kw)

    monkeypatch.setattr(BlockJobs, "add", counted)
    if kind == "lzip":
        start = lzip_decoder._LzipState._start_member

        def start_member(self: Any, dictionary: int) -> None:
            nonlocal own
            own = int  # The decoder before this one is gone.
            start(self, dictionary)
            own = lambda: 0 if self._dec is None else dictionary  # noqa: E731
            check(0)

        monkeypatch.setattr(lzip_decoder._LzipState, "_start_member", start_member)
    else:
        at_boundary = xz_ahead.XzBlocksDecompressor._at_boundary

        def boundary(self: Any) -> bool:
            nonlocal own
            header = bytes(self._held[: (self._held[0] + 1) * 4 if self._held else 0])
            ready = at_boundary(self)
            if ready and self._boundary is None and header[0]:
                dictionary = xz_decoder._block_dictionary(header)
                assert dictionary
                own = lambda: 0 if self._inner is None else dictionary  # noqa: E731
                check(0)
            return ready

        monkeypatch.setattr(xz_ahead.XzBlocksDecompressor, "_at_boundary", boundary)
    limits = DecoderLimits(max_decoder_memory=cap)
    assert _outcome(blob, 4, 10_000, decoder_limits=limits)[:2] == (DATA, None)
    assert over == []


def test_the_threads_are_of_use_again_once_the_large_dictionary_is_gone() -> None:
    jobs: BlockJobs[bytes] = BlockJobs(2, max_bytes=100, max_memory=200)

    def out(key: int) -> bytes | None:
        jobs.add(key, key, 10, lambda reserve: b"x", size=1, memory=20)
        _wait_until_begun(jobs, key)
        return jobs.take(key)

    jobs.decoder_takes(90)
    assert out(0) is None
    jobs.decoder_takes(0)
    assert out(1) == b"x"


def test_a_large_dictionary_leaves_no_block_beside_it() -> None:
    """Of 200 bytes, 100 are for the blocks. The ordinary decoder takes 101."""
    jobs: BlockJobs[bytes] = BlockJobs(2, max_bytes=100, max_memory=200)
    jobs.add(0, 0, 10, lambda reserve: b"x", size=1)
    _wait_until(lambda: jobs._jobs[0].done)
    jobs.decoder_takes(100)
    assert jobs._held == 1 and not jobs.full
    jobs.decoder_takes(101)
    assert jobs._held == 0 and jobs.full
    jobs.add(1, 10, 20, lambda reserve: b"x", size=1)
    assert not jobs._jobs
    jobs.decoder_takes(0)
    assert not jobs.full


@pytest.mark.parametrize("cap", [1 << 30, None])
def test_a_block_whose_dictionary_is_not_known_gets_no_job(
    cap: int | None, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As with an ARM64 filter, which liblzma 5.4 decodes and archivey does not read.
    Without a limit nothing counts it."""
    monkeypatch.setattr(xz_ahead, "_block_dictionary", lambda header: None)
    limits = DecoderLimits(max_decoder_memory=cap)
    assert _outcome(_blob("xz"), 4, decoder_limits=limits)[:2] == (DATA, None)
    assert (True in taken) is (cap is None)
    # Also before the ordinary decoder says that it does not know it either.
    jobs: BlockJobs[bytearray] = BlockJobs(2, max_memory=cap)
    _ahead("xz", jobs).add(_blob("xz"))
    assert bool(jobs._jobs) is (cap is None)
    jobs.clear()


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_stream_that_failed_holds_nothing(kind: str, taken: list[bool]) -> None:
    blob = bytearray(_blob(kind))
    blob[len(blob) // 3] ^= 0x55
    with _open(bytes(blob), 3) as stream:
        ahead = _engine(stream)._ahead
        assert ahead is not None
        with pytest.raises(CorruptionError):
            while stream.read(1000):
                pass
        assert True in taken
        assert not ahead._pieces
        assert ahead.finder.jobs._held == 0 or ahead.finder.jobs._leaving
    _wait_until(lambda: not _decoding())


def _with_large_dictionaries(kind: str, which: tuple[int, ...]) -> bytes:
    """Blocks with a 1 MiB dictionary, but 16 MiB for ``which``."""
    if kind == "lzip":
        return b"".join(
            make_lzip_member(part, 24 if n in which else 20)
            for n, part in enumerate(_parts(90_000))
        )
    blob, starts = xz_stream(DATA, block=90_000)
    out = bytearray(blob)
    for at, _ in (starts[n] for n in which):
        end = at + out[at] * 4  # of the header without its CRC
        out[out.index(b"\x21\x01", at, end) + 2] = 24
        out[end : end + 4] = struct.pack("<I", zlib.crc32(out[at:end]))
    return bytes(out)


@pytest.mark.parametrize("ratio", [1, 3])
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_what_is_allocated_stays_within_the_limit(
    kind: str, ratio: int, taken: list[bool]
) -> None:
    """threat-model.md §Decoder memory: the blocks, with every copy of their input, and
    the threads' decoders stay within the limit, beside the one block that the ordinary
    decoder holds. Counting each input once passed 19 MB here at ratio 1."""
    size, cap = 900_000, 16 << 20
    rng = random.Random(4)
    parts = [
        rng.randbytes(size // ratio) + bytes(size - size // ratio) for _ in range(24)
    ]
    blob = (
        make_multi_member_lzip(parts, 16)
        if kind == "lzip"
        else xz_stream(b"".join(parts), block=size)[0]
    )
    limits = DecoderLimits(max_decoder_memory=cap)
    read = 0
    with _open(blob, 4, decoder_limits=limits) as stream:
        tracemalloc.start()
        try:
            while piece := stream.read(50_000):
                read += len(piece)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert read == size * len(parts)
    # How many fit depends on how fast the threads are.
    assert taken.count(True) >= 4
    assert peak <= cap + size


def test_a_policy_that_refuses_a_filter_decodes_no_block_ahead(
    taken: list[bool],
) -> None:
    policy = FormatPolicy(exclude={CompressionAlgorithm.BCJ})
    assert _outcome(_blob("xz"), 3, formats=policy)[:2] == (DATA, None)
    assert taken == []


def test_a_long_way_without_a_member_is_not_held() -> None:
    finder = lzip_ahead.LzipMemberFinder(BlockJobs(2, 8 << 20))
    piece = bytes(1 << 16)
    for head in (b"", _blob("lzip")[:50_000], _blob("lzip")):
        ahead = InputAhead(finder)
        ahead.start(0)
        ahead.add(head)
        for _ in range(100):
            ahead.add(piece)
            ahead.take()
        assert finder.full
        assert finder.needs_from is None
        assert len(finder._tail) < 30


def test_a_block_whose_output_does_not_fit_gets_no_job() -> None:
    """Under a bound of 800, 500 is for the output, and a third job with 200 does not
    fit. Its size is counted before it starts, and until its output is taken."""
    jobs = BlockJobs[bytes](1, 800)
    begun, wait = threading.Event(), threading.Event()

    def decode(reserve: Any) -> bytes | None:
        begun.set()
        return bytes(200) if wait.wait(10) else None

    for n in range(3):
        jobs.add(n, n, n, decode, size=200)
    assert begun.wait(10)
    assert [jobs.end_of(n) for n in range(3)] == [0, 1, None]
    assert jobs._held == 400
    wait.set()
    assert jobs.take(0) == bytes(200)
    assert jobs._held == 400  # until the decoder comes to the next block
    assert jobs.end_of(1) == 1
    assert jobs._held == 200
    jobs.add(3, 3, 3, lambda reserve: None, size=300)
    assert jobs.take(3) is None
    # A thread can still be in block 1, which counts until then.
    _wait_until(lambda: not jobs._held)


def test_a_block_that_no_thread_began_counts_no_output_once_it_is_taken() -> None:
    """The decoder decodes it then, and what it holds for that is its own."""
    jobs = BlockJobs[bytes](1, 1000)
    begun, go_on = threading.Event(), threading.Event()

    def decode(reserve: Any) -> None:
        begun.set()
        assert go_on.wait(10)

    jobs.add(0, 0, 0, decode, size=100)
    assert begun.wait(10)
    jobs.add(1, 1, 1, lambda reserve: bytes(300), size=300)
    assert jobs._held == 400
    assert jobs.take(1) is None
    assert jobs._held == 100  # the one that the thread is in
    go_on.set()
    _wait_until(lambda: not jobs._held)


def test_no_thread_begins_a_block_that_the_decoder_takes() -> None:
    """The one thread ends the block before it while the decoder takes it."""
    begun, go_on, decoded = threading.Event(), threading.Event(), threading.Event()

    class Jobs(BlockJobs[bytes]):
        def _drop(self, key: Any) -> None:
            if key == 1:
                go_on.set()
                decoded.wait(0.3)
            super()._drop(key)

    def first(reserve: Any) -> None:
        begun.set()
        assert go_on.wait(10)

    def second(reserve: Any) -> None:
        decoded.set()

    jobs = Jobs(1, 1000)
    jobs.add(0, 0, 0, first, size=100)
    assert begun.wait(10)
    jobs.add(1, 1, 1, second, size=300)
    assert jobs.take(1) is None
    _wait_until(lambda: not jobs._running)
    assert not decoded.is_set()


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_read_for_the_decoder_past_the_limit_starts_no_thread(kind: str) -> None:
    """The threads of dropped blocks have the input still. A thread that began a block
    of such a read would keep that input too, and so on with each seek."""
    blob = _blob(kind)
    go_on = threading.Event()
    admitted: list[bool] = []

    class Jobs(BlockJobs[Any]):
        def add(self, key: Any, start: int, end: int, decode: Any, **kw: Any) -> None:
            def paused(reserve: Any) -> Any:
                assert go_on.wait(10)
                return decode(reserve)

            super().add(key, start, end, paused, **kw)
            admitted.append(key in self._jobs)

    jobs = Jobs(4, 6 * len(blob))  # the input of one and a half
    ahead = _ahead(kind, jobs)

    def again() -> list[bool]:
        ahead.reset()
        ahead.start(0)
        if kind == "xz":  # as after the stream's header
            ahead.finder._after, ahead.finder._check = 12, lzma.CHECK_CRC64
        admitted.clear()
        ahead.add(blob)
        return admitted

    assert True in again()
    _wait_until(lambda: any(job.started for job in jobs._jobs.values()))
    for _ in range(3):
        assert True not in again()
        assert admitted  # It found the blocks.
    go_on.set()
    ahead.reset()
    _wait_until(lambda: not _decoding())
    assert True in again()
    ahead.reset()
    _wait_until(lambda: not _decoding())


def _ahead(kind: str, jobs: BlockJobs[Any]) -> InputAhead:
    """The input of ``_blob(kind)`` read ahead from the first block on."""
    if kind == "lzip":
        finder: Any = lzip_ahead.LzipMemberFinder(jobs)
    else:
        finder = xz_ahead.XzBlockFinder(jobs, DecoderLimits())
        finder._after, finder._check = 12, lzma.CHECK_CRC64
    ahead = InputAhead(finder)
    ahead.start(0)
    return ahead


@pytest.mark.parametrize("size", [1, 7, 1000, 65_536])
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_block_decodes_from_the_pieces_it_was_read_in(kind: str, size: int) -> None:
    """Headers, trailers and magics over pieces of any size."""
    blob = _blob(kind)
    jobs: BlockJobs[Any] = BlockJobs(3)
    ahead = _ahead(kind, jobs)
    if size == 1:
        # The first two blocks are enough.
        blob = blob[: len(blob) * 4 // 10]
    for at in range(0, len(blob), size):
        ahead.add(blob[at : at + size])
    if size > 1:
        ahead.add(b"")
    out = b""
    at = 0 if kind == "lzip" else 12
    while (end := jobs.end_of(at)) is not None:
        _wait_until_begun(jobs, at)
        taken = jobs.take(at)
        assert taken is not None
        out += taken[0] if kind == "lzip" else taken
        at = end
    if size == 1:
        assert len(out) >= 180_000
        assert DATA.startswith(out)
    else:
        assert out == DATA


@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_job_holds_no_copy_of_its_input(kind: str) -> None:
    jobs: BlockJobs[Any] = BlockJobs(2)
    jobs._running = {block_ahead._Turn(), block_ahead._Turn()}  # so none starts
    ahead = _ahead(kind, jobs)
    blob = _blob(kind)
    for at in range(0, len(blob), 65_536):
        ahead.add(blob[at : at + 65_536])
    assert len(jobs._jobs) >= 5
    pieces = [id(piece) for piece in ahead._pieces]
    for job in jobs._jobs.values():
        views = cast("Any", job.decode).args[0]
        assert views
        assert all(id(view.obj) in pieces for view in views)


@pytest.mark.parametrize("cap", [1 << 16, 400_000, 1_600_000, 1 << 22])
@pytest.mark.parametrize("kind", KINDS)
def test_the_input_held_stays_within_its_limit(
    monkeypatch: pytest.MonkeyPatch, taken: list[bool], cap: int, kind: str
) -> None:
    """Counted after each piece. One piece goes over where none is held, since the
    decoder needs it. Only the largest limit leaves room for a dictionary on a
    thread."""
    held: list[int] = []
    add = InputAhead.add

    def watch(self: InputAhead, piece: bytes) -> None:
        alone = not self.waiting
        add(self, piece)
        assert self.held == sum(map(len, self._pieces))
        limit = self.finder.jobs.max_input
        assert self.held <= limit or (alone and self.held <= len(piece))
        held.append(self.held)

    monkeypatch.setattr(InputAhead, "add", watch)
    limits = DecoderLimits(max_decoder_memory=cap)
    blob = _blob(kind)
    want = _outcome(blob, 1, decoder_limits=limits)
    _same(_outcome(blob, 4, decoder_limits=limits), want)
    assert held or cap < 1 << 20
    assert any(taken) == (kind in WITH_JOBS and cap == 1 << 22)


@_in_its_own_thread
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_an_interrupt_on_any_line_costs_no_bytes_and_no_thread(
    kind: str, taken: list[bool]
) -> None:
    check_interrupts_on_any_line(_blob(kind), DATA)
    assert any(taken)


@pytest.mark.parametrize("after", ["enter", "exit"])
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_an_interrupt_beside_the_lock_leaves_no_thread_waiting(
    kind: str, after: str, taken: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    check_interrupts_beside_the_lock(_blob(kind), DATA, after, monkeypatch)
    assert any(taken)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.parametrize("kind", ["lzip", "xz"])
def test_a_forked_child_reads_on(kind: str, taken: list[bool]) -> None:
    check_a_forked_child(_blob(kind), DATA)
    assert any(taken)
