"""``ArchiveyConfig(decode_threads=…)``: a pass that decodes ahead of itself on threads
gives what the pass without threads gives, its errors included."""

from __future__ import annotations

import contextlib
import functools
import gc
import io
import itertools
import lzma
import os
import random
import signal
import stat
import sys
import threading
import time
import warnings
import weakref
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast

import pytest

from archivey import ArchiveMember, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode, DecoderLimits, ProcessIsolation
from archivey.exceptions import ArchiveyError, ArchiveyUsageError, CorruptionError
from archivey.internal import base_reader, cpus as cpus_module
from archivey.internal.backends.sevenzip import reader as sevenzip_reader
from archivey.internal.backends.zip import reader as zip_reader
from archivey.internal.caller_stop import CallerStop
from archivey.internal.streams import decode_ahead
from archivey.internal.streams.callers_source import (
    mark_source_callback,
    mark_source_read,
)
from archivey.internal.streams.codecs import lzma2_restarts, rapidgzip_select
from archivey.internal.streams.decode_ahead import (
    AheadFailed,
    AheadKey,
    AheadStream,
    AheadUnit,
    DecodeAhead,
    InflateAhead,
)
from archivey.internal.streams.decode_pool import POOL
from tests import sevenzip_salvage_util
from tests.conftest import requires
from tests.memory_util import wait_for_finalizer
from tests.sevenzip_salvage_util import _DICT, write_7z
from tests.test_read_after_failure import (
    _in_its_own_thread,
    _Interrupt,
    _interrupt_in,
    _landed_on,
)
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
# The same at a sixteenth, for a test that runs many passes: use ``small_units`` too.
_SMALL_FILES = {name: data[: len(data) // 16] for name, data in _FILES.items()}


def _zip(contents: dict[str, bytes] = _FILES) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in contents.items():
            z.writestr(name, data)
    return out.getvalue()


def _solid_7z() -> bytes:
    files = {name: data for name, data in _FILES.items() if data}
    return write_7z(files, solid=True, block_size=2_500_000, empty=["m4"])


def _folders_7z(contents: dict[str, bytes] = _FILES) -> bytes:
    files = {name: data for name, data in contents.items() if data}
    return write_7z(files, empty=["m4"])


@pytest.fixture(scope="module", params=[_zip, _solid_7z, _folders_7z])
def archive(request: pytest.FixtureRequest) -> bytes:
    build: Callable[[], bytes] = request.param
    return build()


@pytest.fixture
def small_units(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the threads take the members of ``_SMALL_FILES``.

    PyPy frees what a closed reader held only some collections later. Two tests that
    open the full archive once for each line of a module took a test process to 2.7 GB
    there, and the merge queue's PyPy job ran out of memory (2027-01-02)."""
    for module in (zip_reader, sevenzip_reader):
        monkeypatch.setattr(module, "MIN_UNIT_SIZE", 1 << 16)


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


@pytest.mark.parametrize("after", ["enter", "exit"])
@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_an_interrupt_beside_the_lock_leaves_no_thread_waiting(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], bytes], after: str
) -> None:
    """A signal can stop ``Condition`` with its lock taken: before ``with`` knows of it,
    or before the release. The pass's own thread takes the lock again without a wait,
    so only the threads show it: they never end (``_no_thread_left``)."""
    reader_thread = threading.current_thread()
    data = build()
    uses = 0
    stop_at = 0

    class Interrupted(threading.Condition):
        def _use(self) -> None:
            nonlocal uses
            if threading.current_thread() is reader_thread:
                uses += 1
                if uses == stop_at:
                    raise KeyboardInterrupt

        def __enter__(self) -> bool:
            taken = super().__enter__()
            if after == "enter":
                self._use()
            return taken

        def __exit__(self, *args: object) -> None:
            if after == "exit":
                self._use()
            super().__exit__(*args)

    make = DecodeAhead.__init__

    def init(self: DecodeAhead, *args: Any, **kwargs: Any) -> None:
        make(self, *args, **kwargs)
        self._ready = Interrupted()

    close = DecodeAhead.close

    def closed(self: DecodeAhead) -> None:
        nonlocal stop_at
        if stop_at == -1:
            stop_at = uses + 1
        close(self)

    monkeypatch.setattr(DecodeAhead, "__init__", init)
    monkeypatch.setattr(DecodeAhead, "close", closed)
    interrupted = 0
    # -1 is the first use in the close.
    for stop_at in [1, 2, 3, 5, 8, 13, 21, 34, 55, -1]:
        uses = 0
        try:
            with open_archive(io.BytesIO(data), config=_THREADED) as reader:
                for member, stream in reader.stream_members():
                    if stream is None:
                        continue
                    got = b""
                    while len(got) < _SIZES[int(member.name[1:])]:
                        try:
                            got += stream.read(300_000)
                        except KeyboardInterrupt:
                            interrupted += 1
                        except ArchiveyUsageError:  # Its bytes cannot be read again.
                            break
                    assert _FILES[member.name].startswith(got), stop_at
        except KeyboardInterrupt:
            interrupted += 1  # Between two members, or in the close.
        _wait_until(lambda: not _threads())
    assert interrupted > 5
    assert uses >= stop_at > 0  # The one in the close came.


@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_an_interrupted_pass_leaves_the_next_ones_threads_alone(
    build: Callable[[], bytes],
) -> None:
    """The cleanup of a pass whose stream kept its call claim runs once that stream is
    collected, which can be during the next pass."""
    with open_archive(io.BytesIO(build()), config=_THREADED) as reader:
        for _ in range(2):  # The second pass is interrupted the same way.
            members = reader.stream_members()
            _, stream = next(members)
            assert stream is not None
            assert stream.read(1000)
            assert cast("Any", stream)._call_lock.acquire(False)
            cast("Any", members).close()
            _wait_until(lambda: not _threads())
            following = reader.stream_members()
            _, next_stream = next(following)
            own = cast("Any", reader)._ahead
            assert own is not None
            closed = weakref.ref(stream)
            del stream, members
            gc.collect()
            wait_for_finalizer(lambda closed=closed: closed() is None)
            assert closed() is None
            assert cast("Any", reader)._ahead is own
            del next_stream
            cast("Any", following).close()
            assert cast("Any", reader)._ahead is None


@_in_its_own_thread
@pytest.mark.usefixtures("small_units")
@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_an_open_after_an_interrupted_close_of_a_pass_starts_at_the_first_byte(
    build: Callable[[dict[str, bytes]], bytes],
) -> None:
    """The caller keeps the exception, whose traceback keeps the pass's own iterator
    alive. So nothing has cleaned up what the pass decoded ahead."""
    data = build(_SMALL_FILES)
    opens = 0
    for line in itertools.count(1):
        with open_archive(io.BytesIO(data), config=_THREADED) as reader:
            members = cast("Any", reader.stream_members())
            member, stream = next(members)
            assert stream is not None
            assert stream.read(1000)
            own, kept = cast("Any", reader)._ahead, None
            with _interrupt_in(base_reader, line) as ran:
                try:
                    members.close()
                except _Interrupt as e:
                    kept = e
            if ran[0] < line:
                break
            # Refused when the interrupt came before the pass gave its token back.
            with (
                contextlib.suppress(ArchiveyUsageError),
                reader.open(member.name) as opened,
            ):
                assert opened.read(1000) == _SMALL_FILES[member.name][:1000], line
                opens += 1
            del kept
            own.stop()
    assert opens > 10


@_in_its_own_thread
@pytest.mark.usefixtures("small_units")
@pytest.mark.parametrize("module", ["base", "format", "threads"])
@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_an_interrupt_on_any_line_as_a_pass_closes_leaves_no_thread(
    build: Callable[[dict[str, bytes]], bytes], module: str
) -> None:
    """One interrupt, anywhere in the close of a pass whose threads run. They are gone
    once the next pass begins, or once the reader is closed."""
    data = build(_SMALL_FILES)
    backend = zip_reader if build is _zip else sevenzip_reader
    where = {"base": base_reader, "format": backend, "threads": decode_ahead}[module]
    for line in itertools.count(1):
        with open_archive(io.BytesIO(data), config=_THREADED) as reader:
            members = cast("Any", reader.stream_members())
            _, stream = next(members)
            assert stream is not None
            assert stream.read(1000)
            assert _threads()
            own, landed = cast("Any", reader)._ahead, ""
            with _interrupt_in(where, line) as ran:
                try:
                    members.close()
                except _Interrupt as e:
                    landed = _landed_on(e, where)
            if ran[0] < line:
                break
            if landed == "try:":  # Nothing runs there that could raise.
                own.stop()
            elif line % 2:
                # Starts no thread: nothing is read. An interrupt as the pass gives its
                # token back leaves the next one refused.
                following = reader.stream_members()
                with contextlib.suppress(ArchiveyUsageError):
                    next(following)
                _wait_until(lambda: not _threads())
        _wait_until(lambda: not _threads())
    assert line > 3


@pytest.mark.parametrize("build", [_zip, _solid_7z, _folders_7z])
def test_a_call_claim_that_an_interrupt_kept_leaves_no_thread(
    build: Callable[[], bytes],
) -> None:
    """An interrupt can end a read without giving back the stream's call claim, so the
    pass's cleanup waits for a call that is over. The threads end all the same, and the
    reader can then be collected."""
    reader = open_archive(io.BytesIO(build()), config=_THREADED)
    members = reader.stream_members()
    _, stream = next(members)
    assert stream is not None
    assert stream.read(1000)
    assert _threads()
    assert cast("Any", stream)._call_lock.acquire(False)
    cast("Any", members).close()
    reader.close()
    _wait_until(lambda: not _threads())
    ref = weakref.ref(reader)
    del reader, members, stream

    def collected() -> bool:
        # PyPy lets go of one object with a finalizer at each collection, and the reader
        # is at the end of a chain of them.
        gc.collect()
        return ref() is None

    wait_for_finalizer(collected)
    assert ref() is None


@pytest.mark.parametrize("at", ["taken", "held"])
@pytest.mark.parametrize("build", [_zip, _folders_7z])
def test_a_second_interrupt_as_the_threads_are_stopped_ends_them_too(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], bytes], at: str
) -> None:
    reader_thread = threading.current_thread()
    armed = False

    class Interrupted(threading.Condition):
        def _use(self, where: str) -> None:
            nonlocal armed
            here = threading.current_thread() is reader_thread
            if here and armed and where == at:
                armed = False
                raise KeyboardInterrupt

        def __enter__(self) -> bool:
            taken = super().__enter__()
            self._use("taken")
            return taken

        def __exit__(self, *args: object) -> None:
            self._use("held")
            super().__exit__(*args)

    make, stop = DecodeAhead.__init__, DecodeAhead.stop

    def init(self: DecodeAhead, *args: Any, **kwargs: Any) -> None:
        make(self, *args, **kwargs)
        self._ready = Interrupted()

    def stopped(self: DecodeAhead) -> None:
        nonlocal armed
        armed = True
        stop(self)

    monkeypatch.setattr(DecodeAhead, "__init__", init)
    monkeypatch.setattr(DecodeAhead, "stop", stopped)
    with open_archive(io.BytesIO(build()), config=_THREADED) as reader:
        members = reader.stream_members()
        _, stream = next(members)
        assert stream is not None
        assert stream.read(1000)
        assert cast("Any", stream)._call_lock.acquire(False)
        with pytest.raises(KeyboardInterrupt):
            cast("Any", members).close()
        _wait_until(lambda: not _threads())
        assert not _threads()


def test_an_open_after_an_interrupted_pass_reads_by_itself() -> None:
    """The pass's cleanup waits for its stream, and until then no ``open()`` may take a
    member from what the pass decoded ahead: only the pass's thread may."""
    with open_archive(io.BytesIO(_zip()), config=_THREADED) as reader:
        members = reader.stream_members()
        _, stream = next(members)
        assert stream is not None
        assert stream.read(1000)
        own = cast("Any", reader)._ahead
        assert cast("Any", stream)._call_lock.acquire(False)
        cast("Any", members).close()
        reached: list[object] = []
        own._reach = lambda key: reached.append(key)
        for name, data in _FILES.items():
            assert reader.read(name) == data
            with reader.open(name) as opened:
                assert opened.read() == data
        assert not reached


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


def _read_members(
    source: BinaryIO, threads: int, members: list[str] | None = None
) -> dict[str, bytes]:
    """Each member's bytes. An error that reaches the caller ends the test."""
    got: dict[str, bytes] = {}
    with open_archive(source, config=ArchiveyConfig(decode_threads=threads)) as reader:
        for member, stream in reader.stream_members(members):
            assert stream is not None
            got[member.name] = b"".join(
                iter(functools.partial(stream.read, 300_000), b"")
            )
    return got


@pytest.mark.parametrize("past", [128 << 10, 512 << 10])
@pytest.mark.parametrize("threads", [1, 3])
def test_an_error_past_the_selected_members_does_not_reach_the_caller(
    threads: int, past: int
) -> None:
    files = {
        "a": _content("a", 4 * _MIB),
        "b": _content("b", 100),
        "c": _content("c", 4 * _MIB - 100),
    }
    data = write_7z(files, solid=True, block_size=4 * _MIB)
    # In the second segment, whose first 100 bytes are all that the pass needs.
    source = _Fails(data, len(data) // 2 + past, OSError("damaged"))
    got = _read_members(source, threads, ["a", "b"])
    assert bool(source.raised) == (threads > 1)
    assert got == {name: files[name] for name in ("a", "b")}


def _zip_with_a_member_not_ahead() -> tuple[bytes, dict[str, bytes]]:
    """A ZIP listed in the reverse order of its directory, which calls the second
    member stored: its open finds that it is deflated, and nothing decoded it ahead."""
    files = {name: _content(name, 2 * _MIB) for name in "abcdefg"}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.filelist.reverse()
    archive = bytearray(out.getvalue())
    entry = archive.rindex(b"PK\x01\x02", 0, archive.rindex(b"PK\x01\x02"))
    archive[entry + 10 : entry + 12] = bytes(2)
    return bytes(archive), files


def test_a_member_that_is_not_ahead_leaves_the_ones_after_it(
    started: list[object],
) -> None:
    data, files = _zip_with_a_member_not_ahead()
    assert {n: d for n, d, _ in _pass(data, _THREADED)} == files
    assert _first_keys(started) == {0, 2, 3, 4, 5, 6}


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
    # Without a checksum, or the small one is read in one step.
    data = write_7z(files, crcs=False)
    assert {n: d for n, d, _ in _pass(data, _THREADED)} == files
    assert seekable == [True, False]


class _Fails(io.BytesIO):
    """Raises at a read of compressed data that holds the byte ``at``: each time, or
    only ``times`` times."""

    def __init__(
        self, data: bytes, at: int, error: Exception, times: int | None = None
    ) -> None:
        super().__init__(data)
        self._at = at
        self._error = error
        self._times = times
        self.raised = 0

    def read(self, n: int | None = -1, /) -> bytes:
        start = self.tell()
        # Not the few bytes of a header.
        meets = n is not None and n > 1000 and start <= self._at < start + n
        if meets and (self._times is None or self.raised < self._times):
            self.raised += 1
            raise self._error
        return super().read(n)


@pytest.mark.parametrize("error", [OSError("damaged"), ValueError("damaged")])
@pytest.mark.parametrize("part", [0.05, 0.5, 0.95])
def test_an_error_of_the_source_that_lasts_is_raised_as_without_threads(
    archive: bytes, part: float, error: Exception
) -> None:
    def outcome(threads: int) -> list[tuple[str, bytes | Exception]]:
        source = _Fails(archive, int(len(archive) * part), error)
        config = ArchiveyConfig(decode_threads=threads)
        got: list[tuple[str, bytes | Exception]] = []
        with open_archive(source, config=config) as reader:
            for member, stream in reader.stream_members():
                assert stream is not None
                try:
                    got.append((member.name, stream.read()))
                except (OSError, ValueError) as exc:
                    got.append((member.name, exc))
        return got

    alone = outcome(1)
    assert any(result is error for _, result in alone)
    assert outcome(3) == alone


class _LibraryError(Exception):
    """A caller's file object can raise its library's own class, not an ``OSError``."""


class _FailsFrom(io.BytesIO):
    """Every read that starts at ``at`` raises."""

    def __init__(self, data: bytes, at: int) -> None:
        super().__init__(data)
        self._at = at

    def read(self, n: int | None = -1, /) -> bytes:
        if self.tell() == self._at:
            raise _LibraryError
        return super().read(n)


@pytest.mark.parametrize("skipped", [set(), {"c"}], ids=["read", "skipped"])
@pytest.mark.parametrize("kind", ["zip", "7z"])
def test_an_error_where_a_later_member_starts_leaves_the_ones_before_it(
    kind: str, skipped: set[str]
) -> None:
    """The threads look for the data of the members ahead while an earlier one is read.
    What the source raises there is the later member's, and nobody's when the caller
    skips it."""
    files = {name: _content(name, 2 * _MIB) for name in "abcd"}
    if kind == "zip":
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for name, content in files.items():
                z.writestr(name, content)
        data, at = out.getvalue(), z.getinfo("c").header_offset
    else:
        data = write_7z(files)
        at = sevenzip_salvage_util.packed_stream_spans(data)[2][0]

    def outcome(threads: int) -> dict[str, bytes | type[Exception]]:
        got: dict[str, bytes | type[Exception]] = {}
        config = ArchiveyConfig(decode_threads=threads)
        with open_archive(_FailsFrom(data, at), config=config) as reader:
            for member, stream in reader.stream_members():
                if member.name in skipped:
                    continue
                assert stream is not None
                try:
                    got[member.name] = stream.read()
                except _LibraryError as exc:
                    got[member.name] = type(exc)
        return got

    expected = {**files, "c": _LibraryError}
    for name in skipped:
        del expected[name]
    assert outcome(1) == expected
    assert outcome(3) == expected


@pytest.mark.parametrize("part", [0.05, 0.5, 0.95])
def test_an_error_of_the_source_that_passes_costs_no_bytes(
    archive: bytes, part: float
) -> None:
    source = _Fails(archive, int(len(archive) * part), OSError("stalled"), times=1)
    got = _read_members(source, threads=3)
    # The threads met it, and the decode without them read those bytes.
    assert source.raised == 1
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
@pytest.mark.parametrize("level", ["before_damage", "all"])
@pytest.mark.parametrize("read_size", [10_000, 3 * _MIB])
def test_damage_gives_the_same_bytes_and_errors(
    archive: bytes, seed: int, read_size: int, level: Any
) -> None:
    rng = random.Random(seed)
    damaged = bytearray(archive)
    for _ in range(3):
        damaged[rng.randrange(100, len(archive) - 2000)] ^= 1 << rng.randrange(8)
    data = bytes(damaged)

    threaded = ArchiveyConfig(decode_threads=3, recover_partial_data=level)
    ahead = _pass(data, threaded, read_size=read_size)
    alone = ArchiveyConfig(recover_partial_data=level)
    assert ahead == _pass(data, alone, read_size=read_size)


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


def test_a_callback_s_damage_error_stops_the_read_at_once(archive: bytes) -> None:
    """It is the caller's stop whatever its type, not damage in the data: no read
    returns the bytes before it."""
    fails = False

    def on_source_read(*args: object) -> None:
        if fails:
            raise CorruptionError("the caller's own")

    with (
        open_archive(
            io.BytesIO(archive), config=_THREADED, on_source_read=on_source_read
        ) as reader,
        pytest.raises(CorruptionError, match="the caller's own"),
    ):
        for member, stream in reader.stream_members():
            if stream is not None:
                assert len(stream.read(1 << 30)) == member.size
                fails = True


class _Interrupts:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def read(self, n: int = -1) -> bytes:
        self._inner.read(n)
        raise KeyboardInterrupt


def test_an_interrupt_in_a_read_costs_no_bytes(
    archive: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt after a read took bytes from its unit, before it returned them. The
    caller reads on from ``tell()``, or the walk over a 7z folder says that it cannot.
    """
    take = DecodeAhead._take
    armed = False

    def interrupted(self: DecodeAhead, *args: Any) -> bytes:
        nonlocal armed
        data = take(self, *args)
        if armed:
            armed = False
            raise KeyboardInterrupt
        return data

    monkeypatch.setattr(DecodeAhead, "_take", interrupted)
    config = ArchiveyConfig(decode_threads=3, use_rapidgzip="off")
    with open_archive(io.BytesIO(archive), config=config) as reader:
        for member, stream in reader.stream_members():
            if member.name != "m2":
                continue
            assert stream is not None
            data = _FILES["m2"]
            assert stream.read(1000) == data[:1000]
            armed = True
            with pytest.raises(KeyboardInterrupt):
                stream.read(300_000)
            assert not armed
            if archive[:2] != b"PK":
                with pytest.raises(ArchiveyUsageError):
                    stream.read()
                break
            at = stream.tell()
            assert stream.read(1000) == data[at : at + 1000]
            # A second one, now in the ordinary decoder.
            engine = stream
            while not isinstance(engine, AheadStream):
                engine = engine._inner
            serial = engine._serial
            with monkeypatch.context() as patch:
                patch.setattr(engine, "_serial", _Interrupts(serial))
                with pytest.raises(KeyboardInterrupt):
                    stream.read(1000)
            at = stream.tell()
            assert stream.read() == data[at:]
            break


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_reads_on_without_threads(archive: bytes) -> None:
    config = ArchiveyConfig(decode_threads=3, use_rapidgzip="off")
    with open_archive(io.BytesIO(archive), config=config) as reader:
        walk = reader.stream_members()
        member, stream = next(walk)
        assert stream is not None
        head = stream.read(100_000)

        def rest() -> dict[str, bytes]:
            left = {member.name: head + stream.read()}
            return left | {m.name: s.read() for m, s in walk if s is not None}

        expected = {name: data for name, data in _FILES.items() if data}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # A fork with threads.
            pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the forked process
            code = 1
            try:
                signal.alarm(20)  # Ends a child that hangs.
                got = rest()
                code = 0 if {n: d for n, d in got.items() if d} == expected else 2
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        assert status == 0
        assert {n: d for n, d in rest().items() if d} == expected


def test_leaving_a_pass_early_stops_the_threads(archive: bytes) -> None:
    with open_archive(io.BytesIO(archive), config=_THREADED) as reader:
        for _, stream in reader.stream_members():
            assert stream is not None
            assert stream.read(1000)
            assert _threads()
            break
    # ``_no_thread_left`` checks the rest.


def test_threads_are_used_by_default(
    archive: bytes, ahead_reads: list[object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cpus_module, "usable_cpus", lambda: 4)
    assert {name: data for name, data, _ in _pass(archive, ArchiveyConfig())} == _FILES
    assert ahead_reads


@pytest.mark.parametrize(
    "config",
    [
        ArchiveyConfig(decode_threads=1),
        ArchiveyConfig(
            decode_threads=4, process_isolation=ProcessIsolation.NATIVE_DECODERS
        ),
    ],
)
def test_no_threads_when_turned_off_or_decoders_run_in_a_child(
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

    def within(self, limit: int) -> bool:
        """Whether they add up to ``limit`` at most, not counting one that nothing
        refers to any more: PyPy finalizes it at a later collection.

        One count decides. The threads go on meanwhile, so a second count can include a
        decoder made since, beside one that waits for its collection."""
        if self.total() <= limit:
            return True
        if sys.implementation.name == "pypy":
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                # Again each time: the threads drop more decoders after a collection.
                gc.collect()
                if self.total() <= limit:
                    return True
                time.sleep(0.001)  # Another thread may be running the finalizers.
        return False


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
                assert decoders.within(cap - dict_sizes[index])
                if not chunk:
                    break
                got += chunk
            assert files[member.name].startswith(got)
            assert stop is not None or got == files[member.name]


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
                    assert decoders.within(16 * _MIB)
                    time.sleep(0.005)
                assert got + stream.read() == alone
            else:
                assert stream.read() == files[member.name]


@pytest.mark.skipif(
    not getattr(sys, "_is_gil_enabled", lambda: True)(),
    reason="without the GIL an object can go some time after its last use",
)
def test_a_large_dictionary_of_a_small_file_is_not_held_beside_the_threads_decoders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decoders = _Decoders(monkeypatch)
    monkeypatch.setattr(sevenzip_reader, "MIN_UNIT_SIZE", 100_000)
    monkeypatch.setattr(lzma2_restarts, "MIN_RESTART_DISTANCE", 1)
    # Units get part of their input, so that their decoders wait between two steps.
    monkeypatch.setattr(decode_ahead, "_FEED", 20_000)
    monkeypatch.setattr(decode_ahead, "_FEED_AHEAD", 40_000)
    beside: list[bool] = []

    def spy(name: str) -> None:
        call = getattr(sevenzip_reader, name)

        def checked(*args: object, **kwargs: object) -> object:
            if entered == "small":
                beside.append(not decoders.within(16 * _MIB))
            return call(*args, **kwargs)

        monkeypatch.setattr(sevenzip_reader, name, checked)

    # Whichever way the small file is decoded: in one step, or by a pipeline.
    spy("decode_whole")
    spy("open_folder_pipeline")
    entered = ""
    files = {"ahead": _content("a", 900_000), "small": _content("s", 50_000)}
    data = write_7z(files, block_size=100_000, dict_sizes=[6 * _MIB, 16 * _MIB])
    config = ArchiveyConfig(
        decode_threads=4, decoder_limits=DecoderLimits(max_decoder_memory=32 * _MIB)
    )
    with (
        open_archive(io.BytesIO(data), config=config) as reader,
        reader.stream_members() as members,
    ):
        for member, stream in members:
            assert stream is not None
            entered = member.name
            if entered == "ahead":
                while decoders.total() <= 16 * _MIB:
                    assert stream.read(1000)
            else:
                assert stream.read() == files["small"]
    assert beside == [False]


@pytest.mark.parametrize("limit", [32, 96])
def test_the_blocks_of_a_bzip2_folder_count_against_the_dictionaries(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    # Under 32 MiB the threads' decoders leave 12, and the blocks ahead may take 16.
    # Under 96 they leave 76: enough for the blocks ahead (48), or for the one that the
    # reader holds (45), and not for both.
    decoders = _Decoders(monkeypatch)
    # Units get part of their input, so that their decoders wait between two steps.
    monkeypatch.setattr(decode_ahead, "_FEED", 20_000)
    monkeypatch.setattr(decode_ahead, "_FEED_AHEAD", 40_000)
    sizes = [_MIB, 2 * _MIB, 6 * _MIB, 6 * _MIB]  # The last two are not done early.
    files = {f"m{i}": _content(f"m{i}", size) for i, size in enumerate(sizes)}
    data = write_7z(files, bzip2=["m1"], dict_sizes=[4 * _MIB] * 4)
    config = ArchiveyConfig(
        use_rapidgzip="off",
        decode_threads=4,
        decoder_limits=DecoderLimits(max_decoder_memory=limit * _MIB),
    )
    with (
        open_archive(io.BytesIO(data), config=config) as reader,
        reader.stream_members() as members,
    ):
        for member, stream in members:
            assert stream is not None
            got = stream.read(1000)
            if member.name == "m1":
                time.sleep(0.02)
                assert decoders.within(0)
            assert got + stream.read() == files[member.name]
    assert decoders.made >= 3


def test_a_small_file_the_threads_decode_is_read_from_them(
    ahead_reads: list[object],
) -> None:
    # As large as a file read in one step may be, and as small as a unit may be.
    files = {f"m{i}": _content(f"m{i}", _MIB) for i in range(3)}
    config = ArchiveyConfig(decode_threads=2)
    assert {n: d for n, d, _ in _pass(write_7z(files), config, read_size=-1)} == files
    assert _first_keys(ahead_reads) == {0, 1, 2}


def test_small_files_read_in_one_step_do_not_stop_the_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The folder after "alone" waits for the pass to be past it, which the small file
    # after it tells.
    files = {
        "first": _content("f", 2 * _MIB),
        "alone": _content("a", 2 * _MIB),
        "small": _content("s", 1000),
        "last": _content("l", 2 * _MIB),
    }
    data = write_7z(files, dict_sizes=[_MIB, 16 * _MIB, _MIB, _MIB])
    config = ArchiveyConfig(
        decode_threads=2, decoder_limits=DecoderLimits(max_decoder_memory=17 * _MIB)
    )
    entered: list[int] = []
    enter = sevenzip_reader._FoldersAhead.enter

    def spy(self: sevenzip_reader._FoldersAhead, index: int) -> None:
        entered.append(index)
        enter(self, index)

    monkeypatch.setattr(sevenzip_reader._FoldersAhead, "enter", spy)
    assert {n: d for n, d, _ in _pass(data, config)} == files
    assert entered == [0, 1, 2, 3]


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
            turn = object()
            assert ahead._next_step(turn) is None  # Every thread decodes.
            ahead._awaited = True
            step = ahead._next_step(turn)
            assert step is ahead._window[0]
            step.busy = True
            assert ahead._next_step(object()) is None
            step.busy = ahead._awaited = False
            ahead._hold(-decode_ahead._STEP)
            POOL.leave(turn)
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
    monkeypatch.setattr(cpus_module, "usable_cpus", lambda: cpus)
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
def test_a_unit_whose_source_raises_goes_serial(key: int) -> None:
    data = _content("x", 3_000_000)
    raw = _deflate(data)
    source = _Fails(raw, 2 * decode_ahead._FEED + 1, OSError("damaged"))
    bad = replace(_unit(key, data), open_packed=lambda: source)
    units = [bad, _unit(1, data)] if key == 0 else [_unit(0, data), bad]
    ahead = DecodeAhead([*units, _unit(2, data)], 2)
    stream = AheadStream(ahead, [0, 1], _Forward(data * 2))
    assert stream.read() == data * 2
    with pytest.raises(AheadFailed):
        _drain(ahead, key)
    assert _drain(ahead, 2) == data
    stream.close()
    ahead.close()


def test_an_interrupt_in_the_feed_of_a_unit_at_work_leaves_no_hole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unit after the one read loses a piece of its input while a thread is in a
    step on it. The step's result must not make it whole again."""
    first, data = _content("a", 300_000), _content("x", 4_000_000)
    stored = zlib.compressobj(0, zlib.DEFLATED, -15)  # Decodes past a hole in it.
    packed = stored.compress(data) + stored.flush()
    entered, release = threading.Event(), threading.Event()

    class Waits(InflateAhead):
        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            entered.set()
            assert release.wait(10)
            return super().decompress(data, max_length)

    second = replace(_unit(1, data, packed=packed), new_decompressor=Waits)

    class Stops(io.BytesIO):
        """The interrupt comes once the bytes left the source."""

        def read(self, n: int | None = -1, /) -> bytes:
            piece = super().read(n)
            if self.tell() > decode_ahead._FEED and not release.is_set():
                assert entered.wait(10)
                raise KeyboardInterrupt
            return piece

    second = replace(second, open_packed=lambda: Stops(packed))
    ahead = DecodeAhead([_unit(0, first), second], 2)
    with pytest.raises(KeyboardInterrupt):
        AheadStream(ahead, [0], _Forward(first)).read()
    unit = ahead._window[-1]
    assert unit.unit is second
    release.set()
    _wait_until(lambda: not unit.busy)
    assert unit.failed
    assert AheadStream(ahead, [1], _Forward(data)).read() == data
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


@pytest.mark.parametrize("passed", [0, 1])
def test_an_error_on_the_way_to_the_position_costs_no_bytes(
    passed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary decoder cannot seek, so it reads up to where the unit failed. A read
    there that raises, the first or the second, took nothing."""
    monkeypatch.setattr(decode_ahead, "_STEP", 100_000)
    data = _content("x", 300_000)
    left = [passed]

    class RaisesOnce(_Forward):
        def read(self, n: int | None = -1, /) -> bytes:
            left[0] -= 1
            if left[0] == -1:
                raise OSError("stalled")
            return super().read(n)

    ahead = DecodeAhead([_unit(0, data), _unit(1, data, packed=b"\xff" * 50)], 2)
    stream = AheadStream(ahead, [0, 1], RaisesOnce(data * 2))
    assert stream.read(len(data)) == data
    with pytest.raises(OSError, match="stalled"):
        stream.read(10)
    assert stream.tell() == len(data)
    assert stream.read() == data
    stream.close()
    ahead.close()


@_in_its_own_thread
@pytest.mark.parametrize("serial", [io.BytesIO, _Forward])
def test_an_interrupt_on_any_line_of_a_read_leaves_the_position(
    serial: type[io.BytesIO],
) -> None:
    """``tell()`` counts what the reads returned, and the next read goes on from there,
    wherever the interrupt lands: also between the count and the return."""
    data = _content("x", 20_000)
    for line in range(1, 10_000):
        ahead = DecodeAhead([_unit(0, data)], 2)
        stream = AheadStream(ahead, [0], serial(data))
        got = [stream.read(1000)]
        with (
            _interrupt_in(decode_ahead, line) as ran,
            contextlib.suppress(_Interrupt),
        ):
            got.append(stream.read(2000))
            got.append(stream.read(3000))
        at = stream.tell()
        assert at == sum(map(len, got)), line
        assert b"".join(got) + stream.read() == data, line
        stream.close()
        ahead.close()
        if ran[0] < line:
            break
    assert line > 40


@pytest.mark.parametrize("mark", [mark_source_callback, mark_source_read])
def test_a_marked_error_of_the_caller_is_not_taken_for_damage(
    mark: Callable[[BaseException], None],
) -> None:
    data = _content("x", 300_000)
    error = CorruptionError("the caller's own")
    mark(error)

    class Raises(_Forward):
        def read(self, n: int | None = -1, /) -> bytes:
            if self.tell() >= len(data):
                raise error
            return super().read(n)

    ahead = DecodeAhead([_unit(0, data)], 2)
    stream = AheadStream(ahead, [0, 1], Raises(data))
    with pytest.raises(CorruptionError) as raised:
        stream.read(400_000)
    assert raised.value is error
    # A stop holds for good. After any other error the bytes before it are still there.
    stops = mark is mark_source_callback
    with pytest.raises(CallerStop if stops else CorruptionError) as again:
        stream.read(400_000)
    assert getattr(again.value, "error", again.value) is error
    if stops:
        with pytest.raises(CallerStop):
            stream.read(1)
    else:
        assert stream.read(len(data)) == data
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
    # The read and the close wait for no worker, so its hook may still have to run.
    _wait_until(lambda: not _threads())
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
