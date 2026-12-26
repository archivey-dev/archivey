"""``ArchiveyConfig(decode_threads=…)``: a pass that decodes ahead of itself on threads
gives what the pass without threads gives, its errors included."""

from __future__ import annotations

import contextlib
import functools
import io
import itertools
import lzma
import random
import threading
import time
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

import pytest

from archivey import ArchiveMember, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode, DecoderLimits, ProcessIsolation
from archivey.exceptions import ArchiveyError, ArchiveyUsageError
from archivey.internal import base_reader
from archivey.internal.backends.zip import reader as zip_reader
from archivey.internal.streams import decode_ahead
from archivey.internal.streams.codecs import rapidgzip_select
from archivey.internal.streams.decode_ahead import (
    AheadFailed,
    AheadStream,
    AheadUnit,
    DecodeAhead,
    InflateAhead,
)
from tests.conftest import requires
from tests.sevenzip_salvage_util import _DICT, write_7z

_MIB = 1 << 20
_THREADED = ArchiveyConfig(decode_threads=3)


def _content(name: str, size: int) -> bytes:
    """Half random, half one letter, in alternating runs."""
    rng = random.Random(name)
    run = 5000
    out = bytearray()
    while len(out) < size:
        out += rng.randbytes(run) + name[-1:].encode() * run
    return bytes(out[:size])


# Large and small members, so that a pass goes in and out of the threads' units.
_SIZES = [
    3 * _MIB,
    100,
    2 * _MIB + 1,
    1_500_000,
    0,
    40_000,
    4 * _MIB,
    _MIB,
    7,
    3_000_000,
]
_FILES = {f"m{i}": _content(f"m{i}", size) for i, size in enumerate(_SIZES)}


def _zip() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in _FILES.items():
            z.writestr(name, data)
    return out.getvalue()


def _solid_7z() -> bytes:
    files = {name: data for name, data in _FILES.items() if data}
    return write_7z(files, solid=True, block_size=2_500_000, empty=["m4"])


def _folders_7z() -> bytes:
    files = {name: data for name, data in _FILES.items() if data}
    return write_7z(files, empty=["m4"])


@pytest.fixture(scope="module", params=[_zip, _solid_7z, _folders_7z])
def archive(request: pytest.FixtureRequest) -> bytes:
    build: Callable[[], bytes] = request.param
    return build()


@pytest.fixture
def ahead_reads(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The keys of the units read, one for each read that returned bytes."""
    keys: list[object] = []
    read = DecodeAhead.read

    def spy(self: DecodeAhead, key: object, n: int) -> bytes:
        data = read(self, key, n)
        if data:
            keys.append(key)
        return data

    monkeypatch.setattr(DecodeAhead, "read", spy)
    return keys


def _threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "archivey-decode"]


@pytest.fixture(autouse=True)
def _no_thread_left() -> Iterator[None]:
    yield
    deadline = time.monotonic() + 10
    while _threads() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _threads()


Outcome = list[tuple[str, bytes, str | None]]


def _pass(
    data: bytes,
    config: ArchiveyConfig,
    *,
    streaming: bool = False,
    read_size: int = 300_000,
    members: Callable[[str], bool] = lambda name: True,
) -> Outcome:
    """What a pass gives: each member's bytes, and the error its read ended in."""
    result: Outcome = []
    with open_archive(io.BytesIO(data), streaming=streaming, config=config) as reader:
        for member, stream in reader.stream_members():
            if stream is None or not members(member.name):
                continue
            got, error = b"", None
            try:
                while chunk := stream.read(read_size):
                    got += chunk
            except ArchiveyError as exc:
                error = f"{type(exc).__name__}: {exc}"
            result.append((member.name, got, error))
    return result


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("read_size", [-1, 65_536, 3 * _MIB])
def test_a_pass_gives_the_same_bytes(
    archive: bytes, ahead_reads: list[object], streaming: bool, read_size: int
) -> None:
    got = _pass(archive, _THREADED, streaming=streaming, read_size=read_size)
    assert {name: data for name, data, _ in got} == _FILES
    assert not any(error for _, _, error in got)
    assert len(set(ahead_reads)) > 3


@pytest.mark.parametrize("seed", range(6))
def test_a_pass_that_skips_members_gives_the_same_bytes(
    archive: bytes, seed: int
) -> None:
    names = set(random.Random(seed).sample(sorted(_FILES), 4))
    got = _pass(archive, _THREADED, members=names.__contains__)
    assert {name: data for name, data, _ in got} == {n: _FILES[n] for n in names}


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The key of each unit that a pass starts to decode ahead."""
    keys: list[object] = []
    activate = DecodeAhead._activate

    def spy(self: DecodeAhead, unit: AheadUnit) -> object:
        keys.append(unit.key)
        return activate(self, unit)

    monkeypatch.setattr(DecodeAhead, "_activate", spy)
    return keys


def _first_keys(keys: list[object]) -> set[int]:
    """The ZIP members or the 7z folders that the units belong to."""
    return {key[0] for key in keys if isinstance(key, tuple)}


@pytest.mark.parametrize("form", ["names", "function"])
@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_a_selector_keeps_the_threads_off_other_members(
    started: list[object], build: Callable[[], bytes], form: str
) -> None:
    names = ["m0", "m3", "m9"]
    data = build()
    # A 7z folder here is one member, and the empty m4 has none.
    expected = {0, 3, 9} if build is _zip else {0, 3, 8}
    with open_archive(io.BytesIO(data), config=_THREADED) as reader:
        members = names if form == "names" else (lambda m: m.name in names)
        for member, stream in reader.stream_members(members):
            assert stream is not None
            assert stream.read() == _FILES[member.name]
    assert _first_keys(started) == expected


def test_nothing_past_the_last_selected_member_of_a_block_is_decoded(
    started: list[object],
) -> None:
    with open_archive(io.BytesIO(_solid_7z()), config=_THREADED) as reader:
        for member, stream in reader.stream_members(["m0"]):
            assert stream is not None
            assert stream.read() == _FILES[member.name]
    # Segments of 2.5 MB, and m0 is 3 MiB.
    assert started == [(0, 0), (0, 1)]


@pytest.mark.parametrize(
    ("threads", "streaming", "ahead"),
    [(3, False, True), (1, False, False), (3, True, False)],
)
def test_a_function_selector_is_asked_once_for_each_member_in_order(
    archive: bytes, threads: int, streaming: bool, ahead: bool
) -> None:
    asked: list[str] = []

    def wanted(member: ArchiveMember) -> bool:
        asked.append(member.name)
        return member.name != "m2"

    config = ArchiveyConfig(decode_threads=threads)
    with open_archive(
        io.BytesIO(archive), streaming=streaming, config=config
    ) as reader:
        names = [member.name for member in reader.members()] if not streaming else None
        passing = reader.stream_members(wanted)
        next(passing)
        assert len(asked) == (len(_FILES) if ahead else 1)
        got = [member.name for member, _ in passing]
    assert sorted(asked) == sorted(_FILES)
    assert names is None or asked == names
    assert "m2" not in got


@pytest.mark.parametrize("build", [_zip, _solid_7z])
def test_a_function_selector_that_raises_ends_the_pass(
    build: Callable[[], bytes],
) -> None:
    def wanted(member: ArchiveMember) -> bool:
        raise RuntimeError("no")

    with open_archive(io.BytesIO(build()), config=_THREADED) as reader:
        with pytest.raises(RuntimeError, match="no"):
            next(reader.stream_members(wanted))
        assert len(list(reader.stream_members(["m0"]))) == 1


@pytest.mark.parametrize("seed", range(12))
def test_damage_gives_the_same_errors(archive: bytes, seed: int) -> None:
    """The bytes given before an error may differ, by less than a decoder call's."""
    rng = random.Random(seed)
    damaged = bytearray(archive)
    for _ in range(3):
        damaged[rng.randrange(100, len(archive) - 2000)] ^= 1 << rng.randrange(8)
    data = bytes(damaged)

    serial = _pass(data, ArchiveyConfig(), read_size=10_000)
    ahead = _pass(data, _THREADED, read_size=10_000)

    assert [(name, error) for name, _, error in ahead] == [
        (name, error) for name, _, error in serial
    ]
    for (_, a, error), (_, b, _) in zip(ahead, serial, strict=True):
        if error is None:
            assert a == b
        else:
            assert a.startswith(b) or b.startswith(a)


def test_extract_all_and_verify_all_use_it(
    archive: bytes, ahead_reads: list[object], tmp_path: Path
) -> None:
    with open_archive(io.BytesIO(archive), config=_THREADED) as reader:
        reader.extract_all(tmp_path)
    extracted = len(ahead_reads)
    assert extracted
    # A new reader, since members read once are not read again.
    with open_archive(io.BytesIO(archive), config=_THREADED) as reader:
        assert reader.verify_all().ok
    assert len(ahead_reads) > extracted
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == _FILES


def test_the_source_is_read_on_the_callers_thread(archive: bytes) -> None:
    readers: set[int] = set()

    class Source(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            readers.add(threading.get_ident())
            return super().read(n)

        def readinto(self, b: bytearray, /) -> int:  # type: ignore[override]
            readers.add(threading.get_ident())
            return super().readinto(b)

    with open_archive(Source(archive), config=_THREADED) as reader:
        assert sum(s is not None and len(s.read()) for _, s in reader.stream_members())
    assert readers == {threading.get_ident()}


def test_a_callback_that_raises_stops_the_read(archive: bytes) -> None:
    class Stop(Exception):
        pass

    reads = 0
    armed = False

    def on_source_read(*args: object) -> None:
        nonlocal reads
        reads += armed
        if reads > 3:  # One report for each MiB or so.
            raise Stop

    with (
        pytest.raises(Stop),
        open_archive(
            io.BytesIO(archive), config=_THREADED, on_source_read=on_source_read
        ) as reader,
    ):
        armed = True
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()


def test_leaving_a_pass_early_stops_the_threads(archive: bytes) -> None:
    with open_archive(io.BytesIO(archive), config=_THREADED) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            assert stream.read(1000)
            assert _threads()
            break
    # ``_no_thread_left`` checks the rest.


@pytest.mark.parametrize(
    "config",
    [
        ArchiveyConfig(),
        ArchiveyConfig(decode_threads=1),
        ArchiveyConfig(
            decode_threads=4, process_isolation=ProcessIsolation.NATIVE_DECODERS
        ),
    ],
)
def test_no_threads_when_not_asked_for_or_decoders_run_in_a_child(
    archive: bytes, ahead_reads: list[object], config: ArchiveyConfig
) -> None:
    assert {name: data for name, data, _ in _pass(archive, config)} == _FILES
    assert not ahead_reads


@requires("rapidgzip")
@pytest.mark.parametrize("mode", [AcceleratorMode.AUTO, AcceleratorMode.OFF])
def test_a_member_rapidgzip_takes_is_left_to_it(
    ahead_reads: list[object], monkeypatch: pytest.MonkeyPatch, mode: AcceleratorMode
) -> None:
    for module in (rapidgzip_select, zip_reader):
        monkeypatch.setattr(module, "RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE", 1_400_000)
    monkeypatch.setattr(rapidgzip_select, "_SEQUENTIAL_PLATFORM", True)
    config = ArchiveyConfig(decode_threads=3, use_rapidgzip=mode)
    assert {name: data for name, data, _ in _pass(_zip(), config)} == _FILES
    ahead = {key[0] for key in ahead_reads if isinstance(key, tuple)}
    large = set() if mode is AcceleratorMode.AUTO else {0, 6, 9}
    assert ahead == {2, 3, 7} | large


def test_dictionaries_past_the_memory_limit_together_use_no_threads(
    ahead_reads: list[object],
) -> None:
    config = ArchiveyConfig(
        decode_threads=3, decoder_limits=DecoderLimits(max_decoder_memory=2 * _MIB)
    )
    assert {n: d for n, d, _ in _pass(_solid_7z(), config)} == _FILES
    assert not ahead_reads


@pytest.fixture
def thread_counts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The thread count of each pass that decodes ahead."""
    counts: list[int] = []
    init = DecodeAhead.__init__

    def spy(self: DecodeAhead, units: Iterable[AheadUnit], threads: int) -> None:
        counts.append(threads)
        init(self, units, threads)

    monkeypatch.setattr(DecodeAhead, "__init__", spy)
    return counts


@pytest.mark.parametrize(("limit", "threads"), [(4, 2), (5, 3), (100, 8), (None, 8)])
def test_the_memory_limit_lowers_the_thread_count(
    ahead_reads: list[object],
    thread_counts: list[int],
    limit: int | None,
    threads: int,
) -> None:
    # A dictionary for each thread, for the read, and for the decoder that stands by.
    cap = None if limit is None else limit * _DICT
    config = ArchiveyConfig(
        decode_threads=8, decoder_limits=DecoderLimits(max_decoder_memory=cap)
    )
    assert {n: d for n, d, _ in _pass(_folders_7z(), config)} == _FILES
    assert ahead_reads
    assert thread_counts == [threads]


@pytest.mark.parametrize("cpus", [1, 2, 5])
def test_auto_is_one_thread_for_each_cpu(
    archive: bytes,
    ahead_reads: list[object],
    thread_counts: list[int],
    monkeypatch: pytest.MonkeyPatch,
    cpus: int,
) -> None:
    monkeypatch.setattr(base_reader, "usable_cpus", lambda: cpus)
    got = _pass(archive, ArchiveyConfig(decode_threads="auto"))
    assert {name: data for name, data, _ in got} == _FILES
    assert thread_counts == ([cpus] if cpus > 1 else [])
    assert bool(ahead_reads) == (cpus > 1)


@pytest.mark.parametrize("value", [0, -1, None, True, 2.0, "4", "AUTO", ""])
def test_decode_threads_takes_a_positive_int_or_auto(value: object) -> None:
    with pytest.raises(ArchiveyUsageError):
        ArchiveyConfig(decode_threads=value)  # type: ignore[arg-type]


# DecodeAhead itself ----------------------------------------------------------------


def _deflate(data: bytes) -> bytes:
    c = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


def _unit(
    key: object, data: bytes, *, packed: bytes | None = None, size: int | None = None
) -> AheadUnit:
    raw = _deflate(data) if packed is None else packed
    return AheadUnit(
        key=key,
        open_packed=functools.partial(io.BytesIO, raw),
        packed_size=len(raw),
        size=len(data) if size is None else size,
        new_decompressor=InflateAhead,
    )


def _drain(ahead: DecodeAhead, key: object, n: int = 100_000) -> bytes:
    return b"".join(iter(lambda: ahead.read(key, n), b""))


def test_decoded_bytes_held_stay_within_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(decode_ahead, "_STEP", 10_000)
    data = _content("x", 1_000_000)
    ahead = DecodeAhead([_unit(i, data) for i in range(6)], 3, max_bytes=100_000)
    most = 0
    for key in range(6):
        while chunk := ahead.read(key, 7000):
            assert len(chunk) <= 7000
            # Two steps more for the unit being read, and one under way.
            most = max(most, ahead._held)
    assert 50_000 < most <= 130_000
    ahead.close()


def test_a_small_limit_still_reads_every_unit() -> None:
    data = _content("x", 3_000_000)
    ahead = DecodeAhead([_unit(i, data) for i in range(5)], 2, max_bytes=0)
    for key in range(5):
        assert _drain(ahead, key) == data
    ahead.close()


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda d: {"packed": _deflate(d)[:-20]}, id="cut"),
        pytest.param(lambda d: {"packed": _deflate(d) + b"x"}, id="bytes after"),
        pytest.param(lambda d: {"size": len(d) - 1}, id="longer than declared"),
        pytest.param(lambda d: {"size": len(d) + 1}, id="shorter than declared"),
        pytest.param(lambda d: {"packed": b"\xff" * 50}, id="no stream"),
    ],
)
def test_a_unit_that_is_not_exact_goes_serial(
    bad: Callable[[bytes], dict[str, object]],
) -> None:
    data = _content("x", 300_000)
    unit = _unit(1, data, **bad(data))  # type: ignore[arg-type]
    ahead = DecodeAhead([_unit(0, data), unit, _unit(2, data)], 2)
    marked = bytes(data) + bytes(data)
    stream = AheadStream(ahead, [0, 1], _Forward(marked))
    assert stream.read() == marked
    with pytest.raises(AheadFailed):
        _drain(ahead, 1)
    assert _drain(ahead, 2) == data
    stream.close()
    ahead.close()


class _Forward(io.BytesIO):
    def seekable(self) -> bool:
        return False


def test_a_read_that_raises_keeps_the_bytes_before_it() -> None:
    data = _content("x", 300_000)

    class Raises(_Forward):
        def read(self, n: int | None = -1, /) -> bytes:
            if n is None or n < 0 or self.tell() + n > 350_000:
                raise OSError("damaged")
            return super().read(n)

    ahead = DecodeAhead([_unit(0, data)], 2)
    stream = AheadStream(ahead, [0, 1], Raises(data * 2))
    for _ in range(2):
        with pytest.raises(OSError, match="damaged"):
            stream.read(400_000)
    assert stream.read(340_000) == (data * 2)[:340_000]
    stream.close()
    ahead.close()


def test_a_skipped_unit_narrows_the_window_and_reading_widens_it() -> None:
    opened: list[int] = []
    data = _content("x", 200_000)

    def unit(key: int) -> AheadUnit:
        base = _unit(key, data)

        def open_packed() -> BinaryIO:
            opened.append(key)
            return base.open_packed()

        return AheadUnit(key, open_packed, base.packed_size, base.size, InflateAhead)

    def start(key: int) -> None:
        # A read can return the first bytes before it has opened the units beside its
        # own, when a worker is quick. The next read opens them.
        for _ in range(2):
            ahead.read(key, 10)

    with contextlib.closing(DecodeAhead(map(unit, range(40)), 3)) as ahead:
        start(0)
        assert opened == [0, 1, 2, 3]
        start(10)  # Nothing beside it.
        assert opened == [0, 1, 2, 3, 10]
        _drain(ahead, 10)
        start(11)
        assert opened[5:] == [11, 12]
        _drain(ahead, 11)
        start(12)
        assert opened[7:] == [13, 14, 15]


class _LockedDeque(deque):
    """A window that only the holder of ``ahead``'s lock may change."""

    ahead: DecodeAhead

    def append(self, item: object, /) -> None:
        assert self.ahead._ready._is_owned()  # type: ignore[attr-defined]
        super().append(item)

    def popleft(self) -> object:
        assert self.ahead._ready._is_owned()  # type: ignore[attr-defined]
        return super().popleft()


def test_the_window_changes_only_under_the_lock() -> None:
    # The workers walk it under the lock: a change without it kills one of them.
    data = _content("x", 50_000)
    ahead = DecodeAhead([_unit(i, data) for i in range(12)], 3)
    window = _LockedDeque()
    window.ahead = ahead
    ahead._window = window
    with contextlib.closing(ahead):
        for key in (0, 1, 2, 5, 6, 9):
            assert _drain(ahead, key) == data


@pytest.mark.parametrize("where", ["_next_step", "_account"])
@pytest.mark.parametrize("after", [0, 1, 4])
@pytest.mark.parametrize("threads", [1, 2])
def test_a_worker_that_dies_makes_the_pass_go_serial(
    monkeypatch: pytest.MonkeyPatch, where: str, after: int, threads: int
) -> None:
    deaths: list[object] = []
    monkeypatch.setattr(
        threading, "excepthook", lambda args: deaths.append(args.exc_type)
    )
    method = getattr(DecodeAhead, where)
    calls = itertools.count()

    def dies(self: DecodeAhead, *args: object) -> object:
        if next(calls) == after:
            raise RuntimeError("a bug in the worker")
        return method(self, *args)

    monkeypatch.setattr(DecodeAhead, where, dies)
    data = _content("x", 5 * _MIB)
    ahead = DecodeAhead([_unit(i, data) for i in range(3)], threads)
    got: list[bytes] = []

    def read_all() -> None:
        for key in range(3):
            got.append(AheadStream(ahead, [key], io.BytesIO(data)).read())

    # On a thread of its own, so that a read that never ends fails the test.
    reader = threading.Thread(target=read_all, daemon=True)
    reader.start()
    reader.join(30)
    hung = reader.is_alive()
    ahead.close()
    assert not hung
    assert got == [data] * 3
    assert deaths == [RuntimeError]


def test_a_platform_without_threads_goes_serial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", start)
    assert {n: d for n, d, _ in _pass(_zip(), _THREADED)} == _FILES


def test_lzma_segments_need_their_end_byte() -> None:
    data = _content("x", 200_000)
    filters = [{"id": lzma.FILTER_LZMA2, "dict_size": _MIB}]
    raw = lzma.compress(data, lzma.FORMAT_RAW, filters=filters)
    new = functools.partial(lzma.LZMADecompressor, lzma.FORMAT_RAW, filters=filters)
    for tail, fails in ((b"\x00", False), (b"", True)):
        unit = AheadUnit(
            0,
            functools.partial(io.BytesIO, raw[:-1]),
            len(raw) - 1,
            len(data),
            new,
            tail,
        )
        ahead = DecodeAhead([unit], 1)
        if fails:
            with pytest.raises(AheadFailed):
                _drain(ahead, 0)
        else:
            assert _drain(ahead, 0) == data
        ahead.close()
