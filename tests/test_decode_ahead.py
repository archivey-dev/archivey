"""``ArchiveyConfig(decode_threads=…)``: a pass that decodes ahead of itself on threads
gives what the pass without threads gives, its errors included."""

from __future__ import annotations

import contextlib
import functools
import io
import itertools
import lzma
import random
import stat
import sys
import threading
import time
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO

import pytest

from archivey import ArchiveMember, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode, DecoderLimits, ProcessIsolation
from archivey.exceptions import ArchiveyError, ArchiveyUsageError, CorruptionError
from archivey.internal import base_reader
from archivey.internal.backends.sevenzip import reader as sevenzip_reader
from archivey.internal.backends.zip import reader as zip_reader
from archivey.internal.streams import decode_ahead
from archivey.internal.streams.callers_source import mark_source_read
from archivey.internal.streams.codecs import lzma2_restarts, rapidgzip_select
from archivey.internal.streams.decode_ahead import (
    AheadFailed,
    AheadKey,
    AheadStream,
    AheadUnit,
    DecodeAhead,
    InflateAhead,
    SerialSource,
)
from tests import sevenzip_salvage_util
from tests.conftest import requires
from tests.sevenzip_salvage_util import _DICT, write_7z
from tests.test_windows_reparse import (
    FILE_ATTRIBUTE_REPARSE_POINT,
    _sevenzip_with_members,
)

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


def _wait_until(true: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not true():
        assert time.monotonic() < deadline
        time.sleep(0.001)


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
    # Segments of 2.5 MB, and m0 is 3 MiB: the rest of it is decoded without threads.
    assert started == [(0, 0)]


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


@pytest.mark.parametrize("threads", [1, 3])
def test_a_function_selector_sees_a_link_as_the_pass_yields_it(
    tmp_path: Path, threads: int
) -> None:
    # Listed as links: the data of the first shows that it is a file, and that of the
    # second is the target.
    reparse = 0x20 | FILE_ATTRIBUTE_REPARSE_POINT
    unix_link = 0x8000 | (stat.S_IFLNK | 0o777) << 16
    entries = [
        ("weird", reparse, b"no reparse point" * 100),
        ("link", unix_link, b"after"),
        ("after", 0x20, b"next"),
    ]
    path = tmp_path / "links.7z"
    _sevenzip_with_members(path, entries)
    config = ArchiveyConfig(decode_threads=threads)
    for listed in (False, True):
        for wanted, names in (
            (lambda m: m.is_file, ["weird", "after"]),
            (lambda m: m.is_link, ["link"]),
            (lambda m: m.link_target is not None, ["link"] if listed else []),
        ):
            with open_archive(path, config=config) as reader:
                if listed:  # That reads the links, so all is known before the pass.
                    reader.members()
                got = [m.name for m, _ in reader.stream_members(wanted)]
                assert got == names


@pytest.mark.parametrize("threads", [1, 3])
def test_a_folder_the_pass_leaves_out_can_be_damaged(
    monkeypatch: pytest.MonkeyPatch, threads: int
) -> None:
    props = sevenzip_salvage_util._lzma2_props
    monkeypatch.setattr(
        sevenzip_salvage_util,
        "_lzma2_props",
        lambda size: b"\xff" if size == 1 else props(size),
    )
    files = {name: _FILES[name] for name in ("m0", "m2", "m9")}
    data = write_7z(files, dict_sizes=[_DICT, 1, _DICT])
    config = ArchiveyConfig(decode_threads=threads)
    with open_archive(io.BytesIO(data), config=config) as reader:
        got = {m.name: s.read() for m, s in reader.stream_members(["m0", "m9"]) if s}
    assert got == {name: files[name] for name in ("m0", "m9")}
    # The pass that reads it gets the error there, after the member before it.
    with open_archive(io.BytesIO(data), config=config) as reader:
        passing = reader.stream_members()
        _, stream = next(passing)
        assert stream is not None
        assert stream.read() == files["m0"]
        _, stream = next(passing)
        assert stream is not None
        with pytest.raises(CorruptionError):
            stream.read()


def _pass_with_retries(
    source: BinaryIO, threads: int, members: list[str] | None = None
) -> tuple[dict[str, bytes], list[Exception]]:
    """What a caller that reads again after each error gets, and the errors."""
    raised: list[Exception] = []
    got: dict[str, bytes] = {}
    with open_archive(source, config=ArchiveyConfig(decode_threads=threads)) as reader:
        for member, stream in reader.stream_members(members):
            assert stream is not None
            data = b""
            while True:
                try:
                    chunk = stream.read(300_000)
                except OSError as exc:
                    raised.append(exc)
                    continue
                if not chunk:
                    break
                data += chunk
            got[member.name] = data
    return got, raised


@pytest.mark.parametrize("threads", [1, 3])
def test_two_errors_of_the_source_in_one_folder_both_reach_the_caller(
    threads: int,
) -> None:
    content = _content("x", 8 * _MIB)
    data = write_7z({"x": content}, block_size=4 * _MIB)
    # One in each of the two segments. The threads meet the second one early.
    errors = [OSError("first"), OSError("second")]
    second = _StallsOnce(data, int(len(data) * 0.7), errors[1])
    source = _StallsOnce(data, int(len(data) * 0.45), errors[0], then=second)
    got, raised = _pass_with_retries(source, threads)
    assert raised == errors
    assert got == {"x": content}


@pytest.mark.parametrize("past", [128 << 10, 512 << 10])
@pytest.mark.parametrize("retried", [False, True])
@pytest.mark.parametrize("threads", [1, 3])
def test_an_error_past_the_selected_members_does_not_reach_the_caller(
    threads: int, retried: bool, past: int
) -> None:
    files = {
        "a": _content("a", 4 * _MIB),
        "b": _content("b", 100),
        "c": _content("c", 4 * _MIB - 100),
    }
    data = write_7z(files, solid=True, block_size=4 * _MIB)
    errors = [OSError("first"), OSError("second")]
    # In the second segment, whose first 100 bytes are all that the pass needs.
    source = second = _StallsOnce(data, len(data) // 2 + past, errors[1])
    if retried:  # After which the pass goes on without threads.
        source = _StallsOnce(data, int(len(data) * 0.45), errors[0], then=second)
    got, raised = _pass_with_retries(source, threads, ["a", "b"])
    assert second.error is errors[1]
    assert raised == errors[: int(retried)]
    assert got == {name: files[name] for name in ("a", "b")}


def _zip_with_a_member_not_ahead() -> tuple[bytes, dict[str, bytes], int]:
    """A ZIP listed in the reverse order of its directory, and where its third member
    starts. The directory calls the second stored, so its open finds that it is
    deflated, and nothing decoded it ahead."""
    files = {name: _content(name, 2 * _MIB) for name in "abcdefg"}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        start = z.getinfo("c").header_offset
        z.filelist.reverse()
    archive = bytearray(out.getvalue())
    entry = archive.rindex(b"PK\x01\x02", 0, archive.rindex(b"PK\x01\x02"))
    archive[entry + 10 : entry + 12] = bytes(2)
    return bytes(archive), files, start


def test_a_member_that_is_not_ahead_leaves_the_ones_after_it(
    started: list[object],
) -> None:
    data, files, _ = _zip_with_a_member_not_ahead()
    assert {n: d for n, d, _ in _pass(data, _THREADED)} == files
    assert _first_keys(started) == {0, 2, 3, 4, 5, 6}


@pytest.mark.parametrize("threads", [1, 3])
def test_an_error_after_a_member_that_is_not_ahead_reaches_the_caller(
    threads: int,
) -> None:
    data, files, start = _zip_with_a_member_not_ahead()
    error = OSError("stalled")
    got, raised = _pass_with_retries(_StallsOnce(data, start + 100_000, error), threads)
    assert raised == [error]
    assert got == files


def test_a_folder_that_is_not_ahead_opens_as_without_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seekable: list[bool] = []
    open_pipeline = sevenzip_reader.open_folder_pipeline

    def spy(*args: Any, **kwargs: Any) -> BinaryIO:
        seekable.append(kwargs["seekable"])
        return open_pipeline(*args, **kwargs)

    monkeypatch.setattr(sevenzip_reader, "open_folder_pipeline", spy)
    files = {"large": _content("large", 2 * _MIB), "small": b"x" * 4096}
    assert {n: d for n, d, _ in _pass(write_7z(files), _THREADED)} == files
    assert seekable == [True, False]


class _StallsOnce(io.BytesIO):
    """Raises once, at a read of compressed data that holds the byte ``at``. ``then``
    is another one, whose error it raises too."""

    def __init__(
        self,
        data: bytes,
        at: int,
        error: Exception,
        then: _StallsOnce | None = None,
    ) -> None:
        super().__init__(data)
        self._at = at
        self.error: Exception | None = error
        self._then = then

    def read(self, n: int | None = -1, /) -> bytes:
        start = self.tell()
        # Not the few bytes of a header.
        if self.error is not None and n and n > 1000 and start <= self._at < start + n:
            error, self.error = self.error, None
            raise error
        if self._then is not None:
            self._then.seek(start)
            self._then.read(n)
        return super().read(n)


@pytest.mark.parametrize("error", [OSError("stalled"), ValueError("stalled")])
@pytest.mark.parametrize("part", [0.05, 0.5, 0.95])
@pytest.mark.parametrize("threads", [1, 3])
def test_an_error_of_the_source_reaches_the_caller_who_can_retry(
    archive: bytes, threads: int, part: float, error: Exception
) -> None:
    source = _StallsOnce(archive, int(len(archive) * part), error)
    got: dict[str, bytes] = {}
    raised: list[Exception] = []
    with open_archive(source, config=ArchiveyConfig(decode_threads=threads)) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            data = b""
            while True:
                try:
                    chunk = stream.read(300_000)
                except (OSError, ValueError) as exc:
                    raised.append(exc)
                    continue
                if not chunk:
                    break
                data += chunk
            got[member.name] = data
    assert source.error is None
    assert raised == [error]
    assert got == _FILES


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


class _Decoders:
    """The dictionaries of the decoders that the threads have alive."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.alive: dict[int, int] = {}
        self.made = 0
        lock = threading.Lock()
        outer = self

        class Counted:
            def __init__(self, format: int, filters: list[dict]) -> None:
                self._inner = lzma.LZMADecompressor(format, filters=filters)
                with lock:
                    outer.made += 1
                    self._key = outer.made
                    outer.alive[self._key] = filters[0]["dict_size"]

            def __del__(self) -> None:
                outer.alive.pop(self._key, None)

            def __getattr__(self, name: str) -> object:
                return getattr(self._inner, name)

            def decompress(self, data: bytes, max_length: int) -> bytes:
                time.sleep(0.0005)  # So that steps overlap what the pass does.
                return self._inner.decompress(data, max_length)

        names = {**vars(lzma), "LZMADecompressor": Counted}
        monkeypatch.setattr(sevenzip_reader, "lzma", SimpleNamespace(**names))

    def total(self) -> int:
        return sum(list(self.alive.values()))


@pytest.mark.skipif(
    not getattr(sys, "_is_gil_enabled", lambda: True)(),
    reason="without the GIL an object can go some time after its last use",
)
@pytest.mark.parametrize("seed", range(16))
def test_dictionaries_of_different_folders_stay_within_the_limit_together(
    monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    decoders = _Decoders(monkeypatch)
    monkeypatch.setattr(sevenzip_reader, "MIN_UNIT_SIZE", 100_000)
    monkeypatch.setattr(lzma2_restarts, "MIN_RESTART_DISTANCE", 1)
    monkeypatch.setattr(decode_ahead, "_FEED", 20_000)
    monkeypatch.setattr(decode_ahead, "_FEED_AHEAD", 40_000)
    monkeypatch.setattr(decode_ahead, "_STEP", 50_000)
    rng = random.Random(seed)
    cap = 32 * _MIB
    # Large blocks between large dictionaries, and some too small for the threads.
    sizes = [rng.choice([50_000, 900_000]) for _ in range(6)]
    dict_sizes = [rng.choice([1, 5, 6, 7, 20, 24]) * _MIB for _ in sizes]
    files = {f"m{i}": _content(f"m{i}", size) for i, size in enumerate(sizes)}
    data = write_7z(files, block_size=150_000, dict_sizes=dict_sizes)
    config = ArchiveyConfig(
        decode_threads=rng.choice([2, 4, 8]),
        decoder_limits=DecoderLimits(max_decoder_memory=cap),
    )
    wanted = [name for name in files if rng.random() < 0.8] if seed % 2 else None
    most = 0
    with (
        open_archive(io.BytesIO(data), config=config) as reader,
        reader.stream_members(wanted) as members,
    ):
        for member, stream in members:
            assert stream is not None
            index = int(member.name[1:])
            stop = rng.choice([0, 60_000, None, None])
            got = b""
            while stop is None or len(got) < stop:
                chunk = stream.read(30_000)
                # With the folder's own decoder, which is open beside the threads'.
                most = max(most, decoders.total() + dict_sizes[index])
                if not chunk:
                    break
                got += chunk
            assert files[member.name].startswith(got)
            assert stop is not None or got == files[member.name]
    assert most <= cap


@pytest.mark.skipif(
    not getattr(sys, "_is_gil_enabled", lambda: True)(),
    reason="without the GIL an object can go some time after its last use",
)
@pytest.mark.parametrize("ahead_is", ["before", "after"])
def test_a_large_dictionary_is_not_held_beside_the_threads_decoders(
    monkeypatch: pytest.MonkeyPatch, ahead_is: str
) -> None:
    # The folder decoded without threads comes after one that the pass leaves part-way,
    # or before one that the threads could start on.
    decoders = _Decoders(monkeypatch)
    monkeypatch.setattr(sevenzip_reader, "MIN_UNIT_SIZE", 100_000)
    monkeypatch.setattr(lzma2_restarts, "MIN_RESTART_DISTANCE", 1)
    # Units get part of their input, so that their decoders wait between two steps.
    monkeypatch.setattr(decode_ahead, "_FEED", 20_000)
    monkeypatch.setattr(decode_ahead, "_FEED_AHEAD", 40_000)
    ahead, small, alone = (
        _content(str(size), size) for size in (900_000, 100_000, 899_999)
    )
    if ahead_is == "before":
        files, dict_sizes = {"ahead": ahead, "alone": alone}, [6, 16]
    else:
        files = {"small": small, "alone": alone, "ahead": ahead}
        dict_sizes = [1, 16, 6]
    data = write_7z(
        files, block_size=100_000, dict_sizes=[size * _MIB for size in dict_sizes]
    )
    config = ArchiveyConfig(
        decode_threads=4, decoder_limits=DecoderLimits(max_decoder_memory=32 * _MIB)
    )
    with (
        open_archive(io.BytesIO(data), config=config) as reader,
        reader.stream_members() as members,
    ):
        for member, stream in members:
            assert stream is not None
            if member.name == "ahead" and ahead_is == "before":
                # Each read gives the units ahead a little input.
                while decoders.total() <= 16 * _MIB:
                    assert stream.read(1000)
            elif member.name == "alone":
                got = stream.read(10)
                for _ in range(20):
                    assert decoders.total() + 16 * _MIB <= 32 * _MIB
                    time.sleep(0.005)
                assert got + stream.read() == alone
            else:
                assert stream.read() == files[member.name]


def test_a_step_of_a_skipped_unit_counts_as_a_decoder() -> None:
    lock = threading.Lock()
    inside = 0
    go = threading.Event()

    class Slow(InflateAhead):
        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            nonlocal inside
            with lock:
                inside += 1
            go.wait(10)
            return super().decompress(data, max_length)

    data = _content("x", 50_000)
    units = [replace(_unit(i, data), new_decompressor=Slow) for i in range(20)]
    ahead = DecodeAhead(units, 3)
    with contextlib.closing(ahead):
        head = ahead._reach(0)
        ahead._open_more()
        ahead._feed()
        _wait_until(lambda: inside == 3)
        assert head.busy
        # Units 0 to 2 are each in a step when the pass skips to unit 4.
        ahead._reach(4)
        assert ahead._leaving == 3
        ahead._size = 4
        ahead._open_more()
        ahead._feed()
        with ahead._ready:
            # The read's own unit may start, and no other.
            step = ahead._next_step()
            assert step is ahead._window[0]
            step.busy = True
            assert ahead._next_step() is None
            step.busy = False
        go.set()
        assert _drain(ahead, 4) == data
        _wait_until(lambda: ahead._leaving == 0)


def test_a_large_folder_between_two_does_not_stop_the_threads_for_good(
    monkeypatch: pytest.MonkeyPatch, ahead_reads: list[object]
) -> None:
    files = {f"m{i}": _content(f"m{i}", 2 * _MIB) for i in range(3)}
    data = write_7z(files, dict_sizes=[_MIB, 16 * _MIB, _MIB])
    config = ArchiveyConfig(
        decode_threads=2, decoder_limits=DecoderLimits(max_decoder_memory=17 * _MIB)
    )
    assert {n: d for n, d, _ in _pass(data, config)} == files
    assert _first_keys(ahead_reads) == {0, 2}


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
    key: AheadKey, data: bytes, *, packed: bytes | None = None, size: int | None = None
) -> AheadUnit:
    raw = _deflate(data) if packed is None else packed
    return AheadUnit(
        key=key,
        open_packed=functools.partial(io.BytesIO, raw),
        packed_size=len(raw),
        size=len(data) if size is None else size,
        new_decompressor=InflateAhead,
    )


def _drain(ahead: DecodeAhead, key: AheadKey, n: int = 100_000) -> bytes:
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


@pytest.mark.parametrize("key", [0, 1])
def test_a_source_error_comes_after_the_bytes_before_it(key: int) -> None:
    data = _content("x", 3_000_000)
    raw = _deflate(data)
    at = 2 * decode_ahead._FEED + 1
    error = OSError("stalled")
    mark_source_read(error)
    bad = replace(_unit(key, data), open_packed=lambda: _StallsOnce(raw, at, error))
    units = [bad] if key == 0 else [_unit(0, data), bad]
    ahead = DecodeAhead(units, 2)
    if key:
        assert _drain(ahead, 0) == data
    got = b""
    with pytest.raises(OSError) as raised:
        while True:
            got += ahead.read(key, 100_000)
    assert raised.value is error
    # All that two whole reads of the source decode to.
    assert got == zlib.decompressobj(-15).decompress(raw[: 2 * decode_ahead._FEED])
    with pytest.raises(AheadFailed):
        ahead.read(key, 1)
    ahead.close()


def test_a_source_error_is_kept_for_the_decoder_without_threads() -> None:
    data = _content("x", 1_000_000)
    error = OSError("stalled")
    mark_source_read(error)

    def stalled() -> BinaryIO:
        raise error

    # The first unit fails on its data, so the stream reads ``source``, which here holds
    # the decoded bytes: the second unit starts at the same place in both.
    cut = _unit(0, data, packed=_deflate(data)[:-20])
    bad = replace(_unit(1, data), open_packed=stalled, packed_start=len(data))
    ahead = DecodeAhead([cut, bad, _unit(2, data)], 2)
    source = SerialSource(_Forward(data * 3))
    stream = AheadStream(ahead, [0, 1, 2], source, source)
    ahead._reach(0)
    ahead._open_more()
    _wait_until(lambda: ahead._feed() or ahead._window[1].source_error is error)
    got = b""
    with pytest.raises(OSError) as raised:
        while chunk := stream.read(70_000):
            got += chunk
    assert raised.value is error
    assert len(data) - 70_000 < len(got) <= len(data)
    got += stream.read()
    assert got == data * 3
    stream.close()
    ahead.close()


def test_a_source_error_is_waited_for_without_a_busy_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Falsy(OSError):
        def __bool__(self) -> bool:
            return False

    feeds = 0
    feed = DecodeAhead._feed

    def count(self: DecodeAhead) -> None:
        nonlocal feeds
        feeds += 1
        assert feeds < 500, "read() goes round without waiting"
        feed(self)

    monkeypatch.setattr(DecodeAhead, "_feed", count)
    data = _content("x", 3_000_000)
    raw = _deflate(data)
    error = Falsy("stalled")
    mark_source_read(error)
    source = _StallsOnce(raw, 2 * decode_ahead._FEED + 1, error)
    bad = replace(_unit(0, data), open_packed=lambda: source)
    # The units after it still want input when the source raises.
    ahead = DecodeAhead([bad, *(_unit(i, data) for i in (1, 2, 3))], 3)
    try:
        with pytest.raises(Falsy):
            _drain(ahead, 0)
    finally:
        ahead.close()


def test_a_source_error_of_a_unit_the_pass_skips_is_not_raised() -> None:
    data = _content("x", 1_000_000)

    def stalled() -> BinaryIO:
        error = OSError("stalled")
        mark_source_read(error)
        raise error

    bad = replace(_unit(1, data), open_packed=stalled)
    ahead = DecodeAhead([_unit(0, data), bad, _unit(2, data)], 2)
    assert _drain(ahead, 0) == data
    assert _drain(ahead, 2) == data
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
