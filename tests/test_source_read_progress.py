"""``ArchiveyConfig.on_source_read``: progress through the archive's own file."""

from __future__ import annotations

import contextlib
import gzip
import io
import lzma
import os
import tarfile
import threading
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

from archivey import ArchiveyConfig, CorruptionError, open_archive, open_stream
from archivey.config import RarOptions, SpoolLimits
from archivey.internal.read_progress import LOCAL_REPORT_STEP, SourceReadReporter
from archivey.types import SourceProgress
from tests.caller_stop_util import raises_carried
from tests.conftest import requires, requires_unrar_cli

_RAR_FIXTURES = Path(__file__).parent / "fixtures" / "rar"


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[SourceProgress] = []
        self.threads: set[int] = set()

    def __call__(self, progress: SourceProgress) -> None:
        self.calls.append(progress)
        self.threads.add(threading.get_ident())


def _xz_file(tmp_path: Path, size: int) -> Path:
    path = tmp_path / "data.xz"
    # Random bytes do not compress, so the file is about ``size`` bytes long.
    path.write_bytes(lzma.compress(os.urandom(size), preset=0))
    return path


def test_local_stream_reports_about_once_per_mib(tmp_path: Path) -> None:
    path = _xz_file(tmp_path, 5 * LOCAL_REPORT_STEP)
    seen = _Recorder()
    with open_stream(path, on_source_read=seen) as stream:
        while stream.read(1 << 16):
            pass
    size = path.stat().st_size
    assert 5 <= len(seen.calls) <= 8
    assert all(c.requests is None and c.request_done is None for c in seen.calls)
    assert all(c.size == size and c.name == str(path) for c in seen.calls)
    totals = [c.bytes_read for c in seen.calls]
    assert totals == sorted(totals)
    assert seen.calls[-1].position == size
    assert seen.calls[-1].bytes_read >= size
    assert seen.threads == {threading.get_ident()}


def test_local_archive_reports_its_reads(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("big.bin", os.urandom(3 * LOCAL_REPORT_STEP))
    seen = _Recorder()
    with open_archive(path, on_source_read=seen) as reader:
        reader.read("big.bin")
    assert len(seen.calls) >= 3
    assert seen.calls[-1].bytes_read >= 3 * LOCAL_REPORT_STEP


def test_a_nested_reader_reports_at_its_nest_level(tmp_path: Path) -> None:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("x.bin", os.urandom(2 * LOCAL_REPORT_STEP))
    path = tmp_path / "outer.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("inner.zip", inner.getvalue())
    seen = _Recorder()
    with (
        open_archive(path, on_source_read=seen) as outer,
        outer.open("inner.zip") as member,
    ):
        before = len(seen.calls)
        with (
            open_archive(member, parent=outer, pipe=True) as nested,
            nested.stream_members() as members,
        ):
            for _, stream in members:
                if stream is not None:
                    stream.read()
    # The child shares the parent's config, so its reads come to the same callback,
    # one level down; the outer file's reads stay at level 0.
    after = seen.calls[before:]
    assert {c.nest_level for c in after} == {0, 1}
    assert all(c.name == str(path) for c in after if c.nest_level == 0)
    assert all(c.name != str(path) for c in after if c.nest_level == 1)
    assert all(c.nest_level == 0 for c in seen.calls[:before])


def test_a_nested_reader_reports_the_member_size(tmp_path: Path) -> None:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("x.bin", os.urandom(2 * LOCAL_REPORT_STEP))
    path = tmp_path / "outer.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("inner.zip", inner.getvalue())
    seen = _Recorder()
    with (
        open_archive(path, on_source_read=seen, seekable_members=True) as outer,
        outer.open("inner.zip") as member,
        open_archive(member, parent=outer) as nested,
    ):
        nested.read("x.bin")
    # The member's size is known, so a caller can draw a bar for the nested archive.
    nested_calls = [c for c in seen.calls if c.nest_level == 1]
    assert nested_calls
    assert all(c.size == len(inner.getvalue()) for c in nested_calls)


class _HintedPipe(io.RawIOBase):
    """A non-seekable stream with an fsspec-style ``size`` claim."""

    def __init__(self, data: bytes, size: int | None) -> None:
        self._data = io.BytesIO(data)
        if size is not None:
            self.size = size

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        chunk = self._data.read(len(b))
        b[: len(chunk)] = chunk
        return len(chunk)


@pytest.mark.parametrize("ratio", [1, 8])
def test_a_size_hint_is_reported_but_does_not_set_the_report_step(
    tmp_path: Path, ratio: int
) -> None:
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        payload = os.urandom(8 * LOCAL_REPORT_STEP)
        info = tarfile.TarInfo("big.bin")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    data = buf.getvalue()

    def reports(size: int | None) -> list[SourceProgress]:
        seen = _Recorder()
        with (
            open_archive(
                _HintedPipe(data, size), on_source_read=seen, pipe=True
            ) as reader,
            reader.stream_members() as members,
        ):
            for _, stream in members:
                if stream is not None:
                    stream.read()
        return seen.calls

    unhinted = reports(None)
    hint = len(data) // ratio
    hinted = reports(hint)
    # The hint fills in ``size``; a hint that understates does not make every read
    # past it report.
    assert all(c.size == hint for c in hinted)
    assert len(hinted) == len(unhinted)


def test_a_nested_reader_with_its_own_callback_reports_there(tmp_path: Path) -> None:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("x.bin", os.urandom(2 * LOCAL_REPORT_STEP))
    path = tmp_path / "outer.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("inner.zip", inner.getvalue())
    outer_seen, inner_seen = _Recorder(), _Recorder()
    with (
        open_archive(path, on_source_read=outer_seen) as outer,
        outer.open("inner.zip") as member,
        open_archive(
            member, parent=outer, on_source_read=inner_seen, pipe=True
        ) as nested,
        nested.stream_members() as members,
    ):
        for _, stream in members:
            if stream is not None:
                stream.read()
    assert inner_seen.calls
    assert all(c.nest_level == 1 for c in inner_seen.calls)
    assert all(c.nest_level == 0 for c in outer_seen.calls)


class _StopValue(ValueError):
    pass


class _StopOS(OSError):
    pass


def _zip_deflated(tmp_path: Path, size: int) -> Path:
    path = tmp_path / "d.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.bin", os.urandom(size))
    return path


def _bz2_file(tmp_path: Path, size: int) -> Path:
    import bz2

    path = tmp_path / "data.bz2"
    path.write_bytes(bz2.compress(os.urandom(size), 1))
    return path


def _read_zip(path: Path, **options: Any) -> None:
    with open_archive(path, **options) as reader:
        reader.read("big.bin")


def _read_stream(path: Path, **options: Any) -> None:
    with open_stream(path, **options) as stream:
        stream.read()


@pytest.mark.parametrize("stop_type", [_StopValue, _StopOS, KeyboardInterrupt])
@pytest.mark.parametrize("shape", ["zip", "bz2", "xz"])
def test_the_callback_s_exception_propagates_unchanged(
    tmp_path: Path, stop_type: type[BaseException], shape: str
) -> None:
    calls = 0

    def stop(progress: SourceProgress) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise stop_type("stop from callback")

    size = 3 * LOCAL_REPORT_STEP
    if shape == "zip":
        path = _zip_deflated(tmp_path, size)
        with pytest.raises(stop_type) as caught:
            _read_zip(path, on_source_read=stop)
    else:
        path = _bz2_file(tmp_path, size) if shape == "bz2" else _xz_file(tmp_path, size)
        with pytest.raises(stop_type) as caught:
            _read_stream(path, on_source_read=stop)
    assert type(caught.value) is stop_type


def test_a_stop_iteration_from_the_callback_does_not_end_the_loop(
    tmp_path: Path,
) -> None:
    """Raised out of the iterator, it would be the loop's own end: the caller would take
    the members so far for all of them. It arrives as ``RuntimeError``, as from a
    generator (PEP 479)."""
    path = tmp_path / "many.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        for index in range(4):
            info = tarfile.TarInfo(str(index))
            info.size = 2 * LOCAL_REPORT_STEP
            tf.addfile(info, io.BytesIO(os.urandom(info.size)))
    seen: list[str] = []

    def callback(progress: SourceProgress) -> None:
        if seen:
            raise StopIteration

    with open_archive(path, streaming=True, on_source_read=callback) as ar:
        with pytest.raises(RuntimeError, match="StopIteration") as caught:
            # No member is read, so the reads are the loop's own steps.
            for member, _ in ar.stream_members():
                seen.append(member.name)
        assert isinstance(caught.value.__cause__, StopIteration)


@pytest.mark.parametrize("hook", ["on_diagnostic", "password"])
def test_a_stop_iteration_from_another_callback_does_not_end_the_loop(
    hook: str,
) -> None:
    """The same for the two callbacks a pass calls between members."""

    def callback(_: object) -> Any:
        raise StopIteration

    if hook == "password":
        source = Path(__file__).parent / "fixtures/rar/symlinks_encrypted__rar4.rar"
        with (
            open_archive(source, password=callback) as ar,
            pytest.raises(RuntimeError, match="StopIteration"),
        ):
            for _, stream in ar.stream_members():
                if stream is not None:
                    stream.read()
        return
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name in ("a", "b\u202e", "c"):
            tf.addfile(tarfile.TarInfo(name))
    seen: list[str] = []
    raw.seek(0)
    with (
        open_archive(raw, streaming=True, on_diagnostic=callback) as ar,
        pytest.raises(RuntimeError, match="StopIteration"),
    ):
        for member, _ in ar.stream_members():
            seen.append(member.name)
    assert "c" not in seen


@pytest.mark.parametrize("shape", ["zip", "bz2"])
def test_accelerated_members_still_report_every_mib(tmp_path: Path, shape: str) -> None:
    # A deflate or bzip2 member of a ZIP is handed to an accelerator as a file region,
    # and while reporting the accelerator notes its reads of it.
    seen = _Recorder()
    size = 6 * LOCAL_REPORT_STEP
    if shape == "zip":
        path = _zip_deflated(tmp_path, size)
        _read_zip(path, on_source_read=seen)
    else:
        path = _bz2_file(tmp_path, size)
        _read_stream(path, on_source_read=seen)
    assert seen.calls[-1].bytes_read >= path.stat().st_size - LOCAL_REPORT_STEP
    assert len(seen.calls) >= 5


def test_detection_reads_are_reported(tmp_path: Path) -> None:
    path = _xz_file(tmp_path, 1000)
    seen = _Recorder()
    with open_archive(path, on_source_read=seen):
        pass
    # Detection read the start of the file (and the xz index at its end) through
    # the source: a file this small reports at its end.
    assert seen.calls
    assert seen.calls[-1].bytes_read >= 12


def test_unset_installs_no_reporter(tmp_path: Path) -> None:
    path = _xz_file(tmp_path, 1000)
    with open_archive(path) as reader:
        source: Any = reader._source  # type: ignore[attr-defined]
        assert source._progress is None
        assert source.codec_path == path
    with open_archive(path, on_source_read=print) as reader:
        source = reader._source  # type: ignore[attr-defined]
        assert source._progress is not None
        assert source.codec_path is None


def test_a_non_callable_is_refused() -> None:
    with pytest.raises(TypeError, match="on_source_read"):
        open_stream(io.BytesIO(), on_source_read=1)  # type: ignore[arg-type]


def test_url_source_reports_each_request() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(30):
            zf.writestr(f"m{i:02d}.bin", bytes([i]) * 50_000)
    fs.pipe("/progress/a.zip", buf.getvalue())
    try:
        seen = _Recorder()
        with open_archive(
            fsspec.open("memory://progress/a.zip"), on_source_read=seen
        ) as r:
            for m in r.members():
                r.read(m)
        calls = seen.calls
        assert calls
        starts = calls[0::2]
        ends = calls[1::2]
        assert len(starts) == len(ends)
        for n, (start, end) in enumerate(zip(starts, ends, strict=True), 1):
            assert start.request_done is False and start.request_received == 0
            assert end.request_done is True
            assert start.requests == end.requests == n
            assert (start.request_start, start.request_end) == (
                end.request_start,
                end.request_end,
            )
            assert end.request_received == end.request_end - end.request_start
        assert calls[-1].bytes_read == sum(c.request_received or 0 for c in ends)
        assert calls[-1].size == len(buf.getvalue())
    finally:
        fs.rm("/progress", recursive=True)


def test_compressed_tar_reports_to_the_end(tmp_path: Path) -> None:
    import tarfile

    path = tmp_path / "a.tar.gz"
    data = os.urandom(3 * LOCAL_REPORT_STEP)
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo("x.bin")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    seen = _Recorder()
    with (
        open_archive(path, on_source_read=seen, streaming=True) as reader,
        reader.stream_members() as members,
    ):
        for _, stream in members:
            if stream is not None:
                assert stream.read() == data
    assert len(seen.calls) >= 3
    assert seen.calls[-1].position == path.stat().st_size


def test_url_volume_list_reports_offsets_in_the_set() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(10):
            zf.writestr(f"m{i}.bin", bytes([i]) * 100_000)
    data = buf.getvalue()
    half = len(data) // 2
    # Two raw parts of one stored ZIP: offsets in part 2 start at ``half``.
    fs.pipe("/vol/a.zip.001", data[:half])
    fs.pipe("/vol/a.zip.002", data[half:])
    try:
        seen = _Recorder()
        parts = [
            fsspec.open("memory://vol/a.zip.001"),
            fsspec.open("memory://vol/a.zip.002"),
        ]
        with open_archive(parts, on_source_read=seen) as r:
            for m in r.members():
                r.read(m)
        assert seen.calls[0].size == len(data)
        ends = [c.request_end for c in seen.calls if c.request_end is not None]
        assert max(ends) == len(data)
        assert any(
            c.request_start is not None and c.request_start >= half for c in seen.calls
        )
    finally:
        fs.rm("/vol", recursive=True)


class _Pipe(io.RawIOBase):
    """A non-seekable stream of unknown size, as a pipe is."""

    def __init__(self, data: bytes) -> None:
        self._inner = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        return self._inner.readinto(b)


@pytest.mark.parametrize("size", [100, 2 * LOCAL_REPORT_STEP + 1000])
def test_a_pipe_reports_its_last_bytes(size: int) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("x.bin", os.urandom(size))
    data = buf.getvalue()
    seen = _Recorder()
    with (
        open_archive(_Pipe(data), on_source_read=seen, pipe=True) as reader,
        reader.stream_members() as members,
    ):
        for _, stream in members:
            if stream is not None:
                stream.read()
    assert seen.calls
    assert seen.calls[-1].size is None
    # Every byte taken from the pipe reaches the callback by the end.
    assert seen.calls[-1].bytes_read == len(data)


def _gz_file(tmp_path: Path, size: int) -> Path:
    import gzip

    path = tmp_path / "data.gz"
    path.write_bytes(gzip.compress(os.urandom(size), 1))
    return path


def _tar_gz(tmp_path: Path, members: int, size: int) -> Path:
    import tarfile

    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        for i in range(members):
            data = os.urandom(size)
            info = tarfile.TarInfo(f"m{i}.bin")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def _stop_on(n: int, stop_type: type[BaseException]) -> Any:
    calls = 0

    def stop(progress: SourceProgress) -> None:
        nonlocal calls
        calls += 1
        if calls == n:
            raise stop_type("stop from callback")

    return stop


@pytest.mark.parametrize("stop_type", [_StopValue, _StopOS])
@pytest.mark.parametrize("shape", ["gz", "tar.gz"])
def test_a_stop_on_the_first_call_is_not_lost(
    tmp_path: Path, stop_type: type[BaseException], shape: str
) -> None:
    # The first report on a .gz comes from a probe that catches broad types.
    stop = _stop_on(1, stop_type)
    with pytest.raises(stop_type) as caught:
        if shape == "gz":
            _read_stream(_gz_file(tmp_path, 3 * LOCAL_REPORT_STEP), on_source_read=stop)
        else:
            path = _tar_gz(tmp_path, 2, 2 * LOCAL_REPORT_STEP)
            with open_archive(path, on_source_read=stop) as reader:
                reader.extract_all(tmp_path / "out")
    assert type(caught.value) is stop_type


@pytest.mark.parametrize("shape", ["zip", "tar.gz"])
def test_a_stop_ends_an_extraction_that_continues_on_errors(
    tmp_path: Path, shape: str
) -> None:
    if shape == "zip":
        path = tmp_path / "m.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for i in range(3):
                zf.writestr(f"m{i}.bin", os.urandom(2 * LOCAL_REPORT_STEP))
    else:
        path = _tar_gz(tmp_path, 3, 2 * LOCAL_REPORT_STEP)
    with (
        pytest.raises(_StopOS),
        open_archive(path, on_source_read=_stop_on(2, _StopOS)) as reader,
    ):
        reader.extract_all(tmp_path / "out", on_problem="continue")


def _bad_crc_gz(tmp_path: Path, seed: int, random_size: int, run: int) -> Path:
    # A wrong CRC in the trailer: the decoder decodes again up to the error to keep
    # the bytes before it (the re-decode).
    import gzip
    import random

    payload = random.Random(seed).randbytes(random_size) + b"a" * run
    data = gzip.compress(payload)
    path = tmp_path / f"badcrc{seed}.gz"
    path.write_bytes(data[:-8] + b"\0\0\0\0" + data[-4:])
    return path


@pytest.mark.parametrize(
    ("seed", "random_size", "run"), [(0, 1 << 16, 1 << 18), (1, 1 << 18, 1 << 20)]
)
@pytest.mark.parametrize(
    "call", ["extract_all", "read", "read_twice", "read_bounded_twice"]
)
@pytest.mark.parametrize("stop_type", [_StopValue, KeyboardInterrupt])
def test_a_stop_during_the_re_decode_of_a_damaged_member_is_not_lost(
    tmp_path: Path,
    seed: int,
    random_size: int,
    run: int,
    call: str,
    stop_type: type[BaseException],
) -> None:
    # A stop raised during the re-decode must reach the caller, not the data error,
    # also when the read already holds output; and the next read raises it again,
    # before the bytes the stopped read had buffered.
    path = _bad_crc_gz(tmp_path, seed, random_size, run)

    def go(callback: Any) -> None:
        config = ArchiveyConfig(use_rapidgzip="off")
        reads: dict[str, Any] = {"on_source_read": callback, "source_read_step": 0}
        if call == "extract_all":
            with open_archive(path, config=config, **reads) as reader:
                reader.extract_all(tmp_path / "out", on_problem="continue")
            return
        size = 1 << 20 if call == "read_bounded_twice" else -1
        with open_stream(path, config=config, **reads) as stream:
            if call == "read":
                stream.read()
                return
            try:
                while stream.read(size):
                    pass
            except stop_type:
                pass
            stream.read(size)

    recorder = _Recorder()
    if call == "extract_all":
        go(recorder)
    else:
        with pytest.raises(CorruptionError):
            go(recorder)
    calls = len(recorder.calls)
    assert calls > 0
    for n in range(1, calls + 1):
        with pytest.raises(stop_type) as caught:
            go(_stop_on(n, stop_type))
        assert type(caught.value) is stop_type


class _StopDropsMarks(ValueError):
    """A stop whose copy is a fresh instance, without the attributes on the first."""

    def __copy__(self) -> _StopDropsMarks:
        return type(self)(*self.args)


class _StopEOFDropsMarks(EOFError):
    """An ``EOFError`` stop whose copy drops its attributes, as above."""

    def __copy__(self) -> _StopEOFDropsMarks:
        return type(self)(*self.args)


class _StopWithSlots(ValueError):
    """A stop with a caller-defined field in a slot, which a copy does not carry."""

    __slots__ = ("code",)


def test_a_retry_raises_the_caller_s_own_stop_instance(tmp_path: Path) -> None:
    # The stream keeps the stop to raise it again. For the callback's stop that is
    # the caller's own instance, with its own fields, not a copy.
    path = _bad_crc_gz(tmp_path, 0, 1 << 16, 1 << 18)
    config = ArchiveyConfig(use_rapidgzip="off")
    recorder = _Recorder()
    with pytest.raises(CorruptionError):
        _read_stream(path, config=config, on_source_read=recorder, source_read_step=0)
    stopped = 0
    for n in range(1, len(recorder.calls) + 1):
        raised: list[_StopWithSlots] = []
        calls = 0

        def stop(
            progress: SourceProgress,
            n: int = n,
            raised: list[_StopWithSlots] = raised,
        ) -> None:
            nonlocal calls
            calls += 1
            if calls == n:
                exc = _StopWithSlots("stop")
                exc.code = 42
                raised.append(exc)
                raise exc

        try:
            stream = open_stream(
                path, config=config, on_source_read=stop, source_read_step=0
            )
        except _StopWithSlots:
            continue
        with stream:
            for size in (1 << 20, 1 << 20, 1, -1):
                try:
                    stream.read(size)
                except _StopWithSlots as caught:
                    assert caught is raised[0]
                    assert caught.code == 42
                    stopped += 1
                except CorruptionError:
                    assert not raised
    assert stopped


@pytest.mark.parametrize("shape", ["gz", "stored_zip"])
def test_retries_after_a_stop_do_not_grow_its_traceback(
    tmp_path: Path, shape: str
) -> None:
    # The stop is the caller's own instance, raised again on every retry. A raise
    # adds its frames to the traceback on the instance, so each retry must start
    # from the traceback the stop had when it was kept.
    import traceback

    if shape == "gz":
        path = _gz_file(tmp_path, 2 << 20)
    else:
        path = tmp_path / "stored.zip"
        path.write_bytes(_small_zip({"a.bin": os.urandom(2 << 20)}))

    @contextlib.contextmanager
    def stream(**options: Any) -> Any:
        if shape == "gz":
            with open_stream(path, **options) as s:
                yield s
        else:
            with open_archive(path, **options) as reader, reader.open("a.bin") as s:
                yield s

    # Stop on the third report after the stream is open, so the stop comes from a
    # read of the data, not from opening.
    armed = 0

    def stop(progress: SourceProgress) -> None:
        nonlocal armed
        if armed:
            armed += 1
            if armed == 4:
                raise _StopValue("stop")

    config = ArchiveyConfig(use_rapidgzip="off")
    lengths = []
    with stream(config=config, on_source_read=stop, source_read_step=0) as s:
        armed = 1
        with pytest.raises(_StopValue) as caught:
            while s.read(1 << 16):
                pass
        first = caught.value
        for _ in range(100):
            with pytest.raises(_StopValue) as caught:
                s.read(1)
            assert caught.value is first
            lengths.append(len(traceback.extract_tb(caught.value.__traceback__)))
    assert max(lengths) < 80
    assert lengths[-1] == lengths[1]


def _check_stop_holds(
    open_reads: Any, sizes: list[int], stop_type: type[BaseException]
) -> int:
    """Stop at each report in turn and run ``sizes`` as reads. The read during
    which the callback raised must raise the stop, and so must every read after it.
    Returns how many runs stopped inside a read."""
    recorder = _Recorder()
    # A damaged file ends in its own error.
    with contextlib.suppress(Exception), open_reads(recorder) as read:
        for size in sizes:
            read(size)
    stopped = 0
    for n in range(1, len(recorder.calls) + 1):
        raised = False
        inner = _stop_on(n, stop_type)

        def callback(progress: SourceProgress, inner: Any = inner) -> None:
            nonlocal raised
            try:
                inner(progress)
            except BaseException:
                raised = True
                raise

        try:
            context = open_reads(callback)
            read = context.__enter__()
        except stop_type:
            continue
        try:
            for size in sizes:
                if raised:
                    with pytest.raises(stop_type):
                        read(size)
                    continue
                try:
                    read(size)
                except stop_type:
                    assert raised
                    stopped += 1
                except Exception:  # noqa: BLE001 - the data error, before any stop
                    assert not raised, f"report {n}: the stop became a data error"
                else:
                    assert not raised, f"report {n}: the read that stopped returned"
        finally:
            context.__exit__(None, None, None)
    return stopped


def _stream_reads(path: Path, **config: Any) -> Any:
    @contextlib.contextmanager
    def open_reads(callback: Any) -> Any:
        cfg = ArchiveyConfig(**config)
        with open_stream(
            path, config=cfg, on_source_read=callback, source_read_step=0
        ) as stream:
            yield stream.read

    return open_reads


@pytest.mark.parametrize("stop_type", [_StopValue, KeyboardInterrupt])
def test_a_stop_on_a_feed_read_holds_for_a_smaller_read(
    tmp_path: Path, stop_type: type[BaseException]
) -> None:
    # A stop on the compressed read outside a decoder call: the output decoded
    # before it stays buffered, and a smaller read must not get it.
    path = _gz_file(tmp_path, 2 << 20)
    sizes = [1 << 20, 1, 4096, 1 << 20, -1]
    reads = _stream_reads(path, use_rapidgzip="off")
    assert _check_stop_holds(reads, sizes, stop_type)


@pytest.mark.parametrize("stop_type", [_StopDropsMarks, _StopEOFDropsMarks])
def test_a_stop_whose_copy_drops_its_attributes_still_holds(
    tmp_path: Path, stop_type: type[BaseException]
) -> None:
    # A stop whose copy would drop the caller's marks: the stream raises the caller's
    # own instance, so the marks hold, buffered bytes stay in, and an ``EOFError`` is
    # not turned into a truncation error.
    path = _bad_crc_gz(tmp_path, 0, 1 << 16, 1 << 18)
    sizes = [1 << 20, 1 << 20, 1, -1]
    reads = _stream_reads(path, use_rapidgzip="off")
    assert _check_stop_holds(reads, sizes, stop_type)


def test_a_read_after_a_stop_does_not_touch_the_caller_s_source() -> None:
    import gzip

    data = gzip.compress(os.urandom(2 << 20), 1)

    class Recording(io.BytesIO):
        stopped = False
        after = 0
        seeks_after = 0

        def read(self, n: int | None = -1, /) -> bytes:
            self.after += self.stopped
            return super().read(n)

        def readinto(self, b: Any, /) -> int:
            self.after += self.stopped
            return super().readinto(b)

        def seek(self, offset: int, whence: int = 0, /) -> int:
            self.seeks_after += self.stopped
            return super().seek(offset, whence)

    source = Recording(data)
    calls = 0

    def stop(progress: SourceProgress) -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            source.stopped = True
            raise _StopValue("stop")

    config = ArchiveyConfig(use_rapidgzip="off")
    with open_stream(
        source, seekable=True, config=config, on_source_read=stop, source_read_step=0
    ) as stream:
        with pytest.raises(_StopValue):
            while stream.read(1 << 20):
                pass
        for size in (1 << 20, 1, -1):
            with pytest.raises(_StopValue):
                stream.read(size)
        # A seek restarts the decoder, which then reads the source again; a retry
        # raises before that restart, so the source is not even sought.
        for target in (0, 3 << 20):
            stream.seek(target)
            for size in (1 << 20, 1, 1, -1):
                with pytest.raises(_StopValue):
                    stream.read(size)
        assert source.stopped
        assert source.after == 0
        assert source.seeks_after == 0


def test_a_read_ahead_buffer_keeps_only_a_callback_stop_across_a_seek() -> None:
    from archivey.internal.caller_stop import CallerStop
    from archivey.internal.streams.callers_source import mark_callers_source
    from archivey.internal.streams.readahead import ReadAheadStream

    class Failing(io.BytesIO):
        fail_with: BaseException | None = None

        def read(self, n: int | None = -1, /) -> bytes:
            exc, self.fail_with = self.fail_with, None
            if exc is not None:
                raise exc
            return super().read(n)

    # The caller's source failing clears on a seek; the next fill tries again.
    inner = Failing(b"abcdefgh" * 1024)
    failure = OSError("transient")
    mark_callers_source(failure)
    inner.fail_with = failure
    stream = ReadAheadStream(cast("BinaryIO", inner), 64)
    with pytest.raises(OSError, match="transient"):
        stream.read(8)
    stream.seek(0)
    assert stream.read(8) == b"abcdefgh"

    # A stop from ``on_source_read`` holds across the seek.
    inner = Failing(b"abcdefgh" * 1024)
    # ``on_source_read`` raises its stop carried, as ``read_progress`` does.
    inner.fail_with = CallerStop(_StopValue("stop"))
    stream = ReadAheadStream(cast("BinaryIO", inner), 64)
    with raises_carried(_StopValue):
        stream.read(8)
    stream.seek(0)
    with raises_carried(_StopValue):
        stream.read(8)


def test_every_source_read_and_peek_raises_a_recorded_stop() -> None:
    from archivey.internal.source import ArchiveSource

    source = ArchiveSource.for_stream(cast("BinaryIO", _Pipe(b"abcdefghij" * 100)))
    calls = 0

    def stop(progress: SourceProgress) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise _StopValue("stop")

    source.report_reads(stop, step=0)
    assert source.peek(10) == b"abcdefghij"
    with raises_carried(_StopValue):
        source.peek(20)
    # The prefix already holds these bytes, and an empty read asks for none: each
    # still raises the stop.
    for call in (
        lambda: source.peek(5),
        lambda: source.peek_arrived(5),
        lambda: source.read(0),
        lambda: source.read_arrived(0),
        lambda: source.read(5),
    ):
        with raises_carried(_StopValue):
            call()


@requires("brotli")
def test_an_interrupt_on_a_read_the_decoder_makes_is_kept(tmp_path: Path) -> None:
    # Brotli reads the source itself, inside a decoder call, to tell bytes after its
    # stream from damage. A ``KeyboardInterrupt`` stop there must be kept, not leave
    # a broken decoder for the next read.
    import random

    import brotli

    payload = random.Random(0).randbytes(1 << 18) + b"a" * (1 << 20)
    path = tmp_path / "trailing.br"
    path.write_bytes(brotli.compress(payload, quality=1) + b"not brotli" * 20)

    @contextlib.contextmanager
    def seekable_reads(callback: Any) -> Any:
        with open_stream(
            path, seekable=True, on_source_read=callback, source_read_step=0
        ) as stream:
            yield stream.read

    sizes = [1 << 16] * 40 + [1, 1]
    assert _check_stop_holds(seekable_reads, sizes, KeyboardInterrupt)


def test_a_stop_holds_after_a_seek_to_a_seek_point(tmp_path: Path) -> None:
    # A seek restarts the decoder at a seek point, fed from below this stream; the
    # stop must survive the restart.
    import gzip
    import random

    block = random.Random(0).randbytes(1 << 20) + b"a" * (1 << 20)
    path = tmp_path / "points.gz"
    path.write_bytes(gzip.compress(block * 2, 1))
    config = ArchiveyConfig(use_rapidgzip="off")
    recorder = _Recorder()
    _read_stream(path, config=config, on_source_read=recorder, source_read_step=0)
    stopped = 0
    for n in range(1, len(recorder.calls) + 1):
        try:
            stream = open_stream(
                path,
                seekable=True,
                config=config,
                on_source_read=_stop_on(n, _StopValue),
                source_read_step=0,
            )
        except _StopValue:
            continue
        with stream:
            try:
                while stream.read(1 << 20):
                    pass
            except _StopValue:
                stopped += 1
            else:
                continue
            for target in (stream.tell(), 0, 3 << 20):
                stream.seek(target)
                with pytest.raises(_StopValue):
                    stream.read(1)
    assert stopped


@pytest.mark.parametrize("stop_type", [_StopValue, KeyboardInterrupt])
def test_a_stop_holds_through_a_streaming_tar_gz_buffer(
    tmp_path: Path, stop_type: type[BaseException]
) -> None:
    # Streaming TAR.GZ reads members through a read-ahead buffer above the decoder.
    path = _tar_gz(tmp_path, 1, 2 << 20)

    @contextlib.contextmanager
    def open_reads(callback: Any) -> Any:
        with (
            open_archive(
                path, on_source_read=callback, source_read_step=0, streaming=True
            ) as reader,
            reader.stream_members() as members,
        ):
            for _, stream in members:
                if stream is not None:
                    yield stream.read
                    return

    sizes = [2048, 1 << 20, 1, 1 << 20, -1]
    assert _check_stop_holds(open_reads, sizes, stop_type)


def test_a_stop_on_the_read_of_the_last_bytes_holds_on_the_next_read(
    tmp_path: Path,
) -> None:
    # The stop drops the bytes that read took. The next read finds the source at its
    # end, and must raise the stop again, not a truncation error.
    import gzip

    path = tmp_path / "a.gz"
    path.write_bytes(gzip.compress(os.urandom(1 << 16) + b"a" * (1 << 18)))
    config = ArchiveyConfig(use_rapidgzip="off")
    recorder = _Recorder()
    with open_stream(
        path, config=config, on_source_read=recorder, source_read_step=0
    ) as stream:
        stream.read()
    calls = len(recorder.calls)
    stopped = 0
    for n in range(1, calls + 1):
        stop = _stop_on(n, _StopValue)
        try:
            stream = open_stream(
                path, config=config, on_source_read=stop, source_read_step=0
            )
        except _StopValue:
            continue
        with stream:
            for _ in range(2):
                with pytest.raises(_StopValue):
                    stream.read()
        stopped += 1
    assert stopped


@requires_unrar_cli()
def test_a_rar_from_a_pipe_reports_what_the_feeder_thread_read() -> None:
    # The forward pass: a RAR from a pipe, under a spool limit smaller than the
    # archive, goes to unrar as rolling volumes that archivey's own thread writes
    # from the pipe. Its reports reach the caller on reads of unrar's output.
    from archivey.internal.backends.rar.unrar import unrar_reads_rolling_volumes

    if not unrar_reads_rolling_volumes():
        pytest.skip("this unrar is older than the one rolling volumes were measured on")
    data = (_RAR_FIXTURES / "encryption_large__rar4.rar").read_bytes()
    seen = _Recorder()
    config = ArchiveyConfig(
        spool_limits=SpoolLimits(max_bytes=40_000),
        format_options=[RarOptions(decompressor="unrar")],
    )
    with (
        open_archive(
            _Pipe(data),
            config=config,
            on_source_read=seen,
            pipe=True,
            password="password",
        ) as reader,
        reader.stream_members() as members,
    ):
        for _, stream in members:
            if stream is not None:
                while stream.read(1 << 12):
                    pass
    assert seen.calls
    assert seen.threads == {threading.get_ident()}
    assert seen.calls[-1].bytes_read == len(data)


def test_step_zero_reports_every_read_as_a_range(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        for i in range(5):
            zf.writestr(f"m{i}.bin", os.urandom(50_000))
    size = path.stat().st_size
    seen = _Recorder()
    with open_archive(path, on_source_read=seen, source_read_step=0) as reader:
        for member in reader.members():
            reader.read(member)
    ranges = [(c.read_start, c.position) for c in seen.calls]
    assert all(s is not None and 0 <= s < e <= size for s, e in ranges)
    # One call per read, each with its own range: the ranges add up to the total.
    assert sum(e - s for s, e in ranges) == seen.calls[-1].bytes_read  # type: ignore[operator]
    # The directory at the end and every member's header and data were read.
    read = set()
    for start, end in ranges:
        read.update(range(start, end))  # type: ignore[arg-type]
    assert size - 1 in read
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            data_end = info.header_offset + 30 + len(info.filename) + info.compress_size
            assert read.issuperset(range(info.header_offset, data_end))


def test_the_default_step_reports_once_per_mib_with_the_latest_range(
    tmp_path: Path,
) -> None:
    path = _xz_file(tmp_path, 3 * LOCAL_REPORT_STEP)
    seen = _Recorder()
    _read_stream(path, on_source_read=seen)
    assert all(
        c.read_start is not None and c.read_start < c.position for c in seen.calls
    )
    assert len(seen.calls) <= 6


def test_a_url_source_leaves_read_start_unset() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.bin", b"x" * 1000)
    fs.pipe("/rs/a.zip", buf.getvalue())
    try:
        seen = _Recorder()
        with open_archive(
            fsspec.open("memory://rs/a.zip"), on_source_read=seen, source_read_step=0
        ) as r:
            r.read("a.bin")
        assert seen.calls
        assert all(c.read_start is None for c in seen.calls)
    finally:
        fs.rm("/rs", recursive=True)


@requires("rapidgzip")
def test_an_accelerated_gzip_trailer_check_does_not_swallow_a_stop(
    tmp_path: Path,
) -> None:
    # rapidgzip's trailer and member probes read the source's tail and treat an
    # OSError as "cannot look". A stop from the callback there must still reach
    # the caller, whichever read it comes on.
    path = _gz_file(tmp_path, LOCAL_REPORT_STEP)

    def read(callback: Any) -> None:
        config = ArchiveyConfig(use_rapidgzip="on")
        with open_stream(
            path,
            seekable=True,
            config=config,
            on_source_read=callback,
            source_read_step=0,
        ) as stream:
            stream.read()

    recorder = _Recorder()
    read(recorder)
    calls = len(recorder.calls)
    assert calls > 0
    for n in range(1, calls + 1):
        with pytest.raises(_StopOS) as caught:
            read(_stop_on(n, _StopOS))
        assert type(caught.value) is _StopOS


def _small_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_a_stop_of_an_archivey_error_type_reaches_the_caller_as_itself(
    tmp_path: Path,
) -> None:
    from archivey import CorruptionError

    path = tmp_path / "a.zip"
    path.write_bytes(_small_zip({"sample.txt": b"hello"}))
    stop = CorruptionError("stop from callback")
    calls = 0

    def callback(progress: SourceProgress) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise stop

    with (
        pytest.raises(CorruptionError) as caught,
        open_archive(path, on_source_read=callback, source_read_step=0) as reader,
    ):
        for member in reader.members():
            reader.read(member)
    # Not rewritten into "Could not open ZIP archive: ...".
    assert caught.value is stop


def test_a_stop_holds_for_cached_url_reads() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    fs.pipe(
        "/cached/a.zip",
        _small_zip(
            {"a.txt": b"a" * 100, "b.txt": b"b" * 100, "big": os.urandom(2 << 20)}
        ),
    )
    try:
        stopping = False

        def callback(progress: SourceProgress) -> None:
            if stopping and progress.request_done is False:
                raise _StopValue("stop from callback")

        with open_archive(
            fsspec.open("memory://cached/a.zip"), on_source_read=callback
        ) as r:
            assert r.read("a.txt") == b"a" * 100
            stopping = True
            with pytest.raises(_StopValue):
                r.read("big")
            stopping = False
            # The small member's bytes are cached; the stop holds for them too.
            with pytest.raises(_StopValue):
                r.read("a.txt")
    finally:
        fs.rm("/cached", recursive=True)


def test_a_split_set_beside_a_stub_reports(tmp_path: Path) -> None:
    data = _small_zip({"x.bin": os.urandom(300_000)})
    half = len(data) // 2
    (tmp_path / "vol.exe").write_bytes(b"\0" * 64)
    (tmp_path / "vol.zip.001").write_bytes(data[:half])
    (tmp_path / "vol.zip.002").write_bytes(data[half:])
    seen = _Recorder()
    with open_archive(
        tmp_path / "vol.exe", on_source_read=seen, source_read_step=0
    ) as reader:
        assert reader.read("x.bin")
    set_calls = [c for c in seen.calls if c.size == len(data)]
    assert set_calls
    assert max(c.position for c in set_calls) == len(data)


@requires("archivey_disk_images")
@requires("pycdlib")
def test_a_cue_sheet_reports_its_track_reads(tmp_path: Path) -> None:
    from tests.iso_util import CUE_PAYLOAD as _PAYLOAD, cue_iso as _plain_iso, to_raw

    data = to_raw(_plain_iso())
    (tmp_path / "disc.bin").write_bytes(data)
    cue = tmp_path / "disc.cue"
    cue.write_text(
        'FILE "disc.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n'
    )
    seen = _Recorder()
    with open_archive(cue, on_source_read=seen, source_read_step=0) as reader:
        assert reader.read("big.dat") == _PAYLOAD
    track = [c for c in seen.calls if c.name == "disc.bin"]
    assert track
    assert all(c.size == len(data) for c in track)
    assert sum(c.position - (c.read_start or 0) for c in track) >= len(_PAYLOAD)


def test_a_mid_stream_open_reports_file_offsets() -> None:
    prefix = 5_000
    archive = _small_zip({"sample.txt": b"hello"})
    stream = io.BytesIO(b"\0" * prefix + archive)
    stream.seek(prefix)
    seen = _Recorder()
    with open_archive(stream, on_source_read=seen, source_read_step=0) as reader:
        assert reader.read("sample.txt") == b"hello"
    assert seen.calls
    for c in seen.calls:
        assert c.read_start is not None
        assert prefix <= c.read_start <= c.position <= prefix + len(archive)
        assert c.size == prefix + len(archive)


def test_a_mid_stream_open_stream_reports_file_offsets() -> None:
    prefix = 5_000
    data = gzip.compress(os.urandom(700))
    stream = io.BytesIO(b"\0" * prefix + data)
    stream.seek(prefix)
    seen = _Recorder()
    with open_stream(stream, on_source_read=seen, source_read_step=0) as opened:
        assert len(opened.read()) == 700
    assert min(c.read_start for c in seen.calls if c.read_start is not None) == prefix
    assert max(c.position for c in seen.calls) == prefix + len(data)
    assert {c.size for c in seen.calls} == {prefix + len(data)}


def _parts_of_a_tar(count: int) -> list[bytes]:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo("a")
        info.size = 300_000
        tar.addfile(info, io.BytesIO(b"a" * info.size))
    whole = out.getvalue()
    size = len(whole) // count + 1
    return [whole[i : i + size] for i in range(0, len(whole), size)]


@contextlib.contextmanager
def _counted_urls(parts: list[bytes]) -> Generator[tuple[list[Any], list[int]]]:
    """An ``OpenFile`` for each part, and the size of each answer the store gives."""
    fsspec = pytest.importorskip("fsspec")
    memory = fsspec.filesystem("memory")
    fetched: list[int] = []

    class Counting(type(memory)):  # type: ignore[misc]  # base chosen at run time
        cachable = False

        def cat_file(self, *args: Any, **kwargs: Any) -> bytes:
            data = super().cat_file(*args, **kwargs)
            fetched.append(len(data))
            return data

    urls = [f"/joined/x.tar.part{n}" for n in range(1, len(parts) + 1)]
    for url, part in zip(urls, parts, strict=True):
        memory.pipe_file(url, part)
    try:
        yield [fsspec.core.OpenFile(Counting(), url, "rb") for url in urls], fetched
    finally:
        memory.rm("/joined", recursive=True)


def test_the_requests_that_join_a_volume_list_are_reported() -> None:
    # Joining parts reads the start of each, to see whether they are GNU ``tar -M``
    # volumes: these requests come before there is one source to report them.
    with _counted_urls(_parts_of_a_tar(3)) as (files, fetched):
        seen = _Recorder()
        with open_archive(files, on_source_read=seen) as reader:
            assert reader.read("a") == b"a" * 300_000
        assert len(fetched) > 3
        last = seen.calls[-1]
        assert (last.requests, last.bytes_read) == (len(fetched), sum(fetched))
        # One call before each request and one after it.
        started = [c.requests for c in seen.calls if not c.request_done]
        ended = [c.requests for c in seen.calls if c.request_done]
        assert started == ended == list(range(1, len(fetched) + 1))


def test_a_stop_on_the_first_request_of_a_volume_list_reaches_the_caller() -> None:
    stop = CorruptionError("mine")

    def callback(progress: SourceProgress) -> None:
        raise stop

    with _counted_urls(_parts_of_a_tar(3)) as (files, fetched):
        with pytest.raises(CorruptionError) as caught:
            open_archive(files, on_source_read=callback)
        assert caught.value is stop
        assert fetched == []


@pytest.mark.parametrize("found", [False, True], ids=["listed", "found-by-name"])
def test_the_reads_that_join_local_volumes_are_reported(
    tmp_path: Path, found: bool
) -> None:
    parts = _parts_of_a_tar(3)
    paths = [tmp_path / f"x.tar.part{n}" for n in (1, 2, 3)]
    for path, part in zip(paths, parts, strict=True):
        path.write_bytes(part)
    seen = _Recorder()
    source = paths[0] if found else paths
    with open_archive(source, on_source_read=seen, source_read_step=0) as reader:
        assert reader.read("a") == b"a" * 300_000
    ranges = [(c.read_start, c.position) for c in seen.calls]
    # The look at the start of each part, for a ``tar -M`` header.
    for start in (0, len(parts[0]), 2 * len(parts[0])):
        assert any(
            begin is not None and begin == start and end - begin >= 512
            for begin, end in ranges
        )
    total = sum(end - (start or 0) for start, end in ranges)
    assert seen.calls[-1].bytes_read == total


def test_a_mixed_volume_list_reports_local_and_remote_parts() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    data = _small_zip({f"m{i}.bin": bytes([i]) * 100_000 for i in range(4)})
    half = len(data) // 2
    fs.pipe("/mixed/a.zip.002", data[half:])
    try:
        seen = _Recorder()
        parts = [io.BytesIO(data[:half]), fsspec.open("memory://mixed/a.zip.002")]
        with open_archive(parts, on_source_read=seen, source_read_step=0) as r:
            for m in r.members():
                r.read(m)
        local = [c for c in seen.calls if c.request_start is None]
        remote_ends = [c for c in seen.calls if c.request_done]
        assert local and remote_ends
        assert all(c.read_start is not None and c.position <= half for c in local)
        assert min(c.read_start or 0 for c in local) == 0
        assert all((c.request_start or 0) >= half for c in remote_ends)
        local_bytes = sum(c.position - (c.read_start or 0) for c in local)
        remote_bytes = sum(c.request_received or 0 for c in remote_ends)
        assert seen.calls[-1].bytes_read == local_bytes + remote_bytes
    finally:
        fs.rm("/mixed", recursive=True)


def test_a_mixed_volume_list_reports_local_parts_after_a_url(
    tmp_path: Path,
) -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    data = _small_zip({f"m{i}.bin": os.urandom(100_000) for i in range(5)})
    step = len(data) // 5 + 1
    chunks = [data[i : i + step] for i in range(0, len(data), step)]
    assert len(chunks) == 5
    parts: list[Any] = []
    local_size = 0
    for i, chunk in enumerate(chunks):
        if i % 2:
            fs.pipe(f"/mixed3/a.zip.{i + 1:03d}", chunk)
            parts.append(fsspec.open(f"memory://mixed3/a.zip.{i + 1:03d}"))
        else:
            part = tmp_path / f"a.zip.{i + 1:03d}"
            part.write_bytes(chunk)
            parts.append(part)
            local_size += len(chunk)
    try:
        seen = _Recorder()
        with open_archive(parts, on_source_read=seen, source_read_step=0) as r:
            for m in r.members():
                r.read(m)
        local = [c for c in seen.calls if c.request_start is None]
        local_bytes = sum(c.position - (c.read_start or 0) for c in local)
        # Parts 2 and 4 start after a URL part; their bytes count too.
        assert local_bytes >= local_size
        assert max(c.position for c in local) == len(data)
    finally:
        fs.rm("/mixed3", recursive=True)


def test_a_caller_thread_named_like_archivey_s_still_reports(tmp_path: Path) -> None:
    path = _gz_file(tmp_path, 3 * LOCAL_REPORT_STEP)
    seen = _Recorder()
    errors: list[BaseException] = []

    def work() -> None:
        try:
            _read_stream(path, on_source_read=seen)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    thread = threading.Thread(target=work, name="archivey-user-worker")
    thread.start()
    thread.join()
    assert not errors
    assert len(seen.calls) >= 3
    assert seen.threads == {thread.ident}


def test_a_compressed_url_reports_its_url_as_the_name() -> None:
    import gzip

    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    fs.pipe("/named/example.zip.gz", gzip.compress(_small_zip({"a.txt": b"a"})))
    try:
        seen = _Recorder()
        opened = fsspec.open("memory://named/example.zip.gz", compression="gzip")
        with open_archive(opened, on_source_read=seen) as r:
            assert r.read("a.txt") == b"a"
        assert seen.calls
        assert all(c.name and "example.zip.gz" in c.name for c in seen.calls)
    finally:
        fs.rm("/named", recursive=True)


def test_bytes_a_failed_request_reported_stay_counted() -> None:
    """A request that reported bytes inside its answer and then failed (it never
    ends) took those bytes: the next request's report still counts them, so the
    totals never go down. Fails if ``request_started`` drops the in-flight count."""
    seen: list[int] = []
    reporter = SourceReadReporter(lambda p: seen.append(p.bytes_read), "x", 1 << 30)
    reporter.request_started(0, 3 << 20)
    reporter.request_received(0, 3 << 20, 1 << 20)
    reporter.request_received(0, 3 << 20, 2 << 20)
    # The answer broke here: no request_ended. The reader retries.
    reporter.request_started(2 << 20, 3 << 20)
    reporter.request_ended(2 << 20, 3 << 20, 1 << 20)
    assert seen == [0, 1 << 20, 2 << 20, 2 << 20, 3 << 20]


def test_bytes_of_a_finished_request_count_once() -> None:
    """Bytes reported inside an answer count once its request ends: the in-flight
    count is cleared, not added again by the next request."""
    seen: list[int] = []
    reporter = SourceReadReporter(lambda p: seen.append(p.bytes_read), "x", 1 << 30)
    reporter.request_started(0, 2 << 20)
    reporter.request_received(0, 2 << 20, 1 << 20)
    reporter.request_ended(0, 2 << 20, 2 << 20)
    reporter.request_started(2 << 20, 3 << 20)
    assert seen == [0, 1 << 20, 2 << 20, 2 << 20]


class _StopsOnRead(io.RawIOBase):
    """A seekable inner stream whose ``fail_at``-th read raises a callback stop."""

    def __init__(self, data: bytes, fail_at: int) -> None:
        self._data = io.BytesIO(data)
        self._fail_at = fail_at
        self._reads = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._data.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._data.seek(offset, whence)

    def read(self, n: int | None = -1) -> bytes:
        from archivey.internal.streams.callers_source import mark_source_callback

        self._reads += 1
        if self._reads == self._fail_at:
            stop = _StopValue("stop")
            mark_source_callback(stop)
            raise stop
        return self._data.read(n)

    def readinto(self, b: Any) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)


def test_a_ratio_guard_raises_a_stop_on_the_read_that_met_it() -> None:
    # A large read goes to the decoder in steps. A stop on a later step raises from
    # that read; it is not held behind the steps already gathered, as a decoder
    # error is.
    from archivey.config import DecoderLimits
    from archivey.internal.bomb_tracker import DecodeRatioGuard

    guard = DecodeRatioGuard(
        cast("BinaryIO", _StopsOnRead(b"x" * (16 << 20), 3)),
        limits=DecoderLimits(),
        static_size=1 << 20,
        consumed=None,
    )
    with pytest.raises(_StopValue):
        guard.read(8 << 20)


def test_a_sparse_stream_raises_a_stop_on_the_read_that_met_it() -> None:
    # A read across chunks gathers each chunk's bytes. A stop on a later chunk raises
    # from that read; it is not held behind the bytes already gathered, as a cut is.
    from archivey.internal.streams.callers_source import from_callers_source
    from archivey.internal.streams.streamtools.sparse import SparseStream

    sparse = SparseStream(
        cast("BinaryIO", _StopsOnRead(b"y" * (4 << 20), 2)),
        [0, 2 << 20],
        [1 << 20, 1 << 20],
        4 << 20,
        raise_now=from_callers_source,
    )
    with pytest.raises(_StopValue):
        sparse.read(4 << 20)


def test_a_stop_holds_for_every_later_read_of_a_url_source() -> None:
    """A URL source keeps raising the stop at the end, on an empty read and on
    ``readinto``, not only when a range request is made."""
    fsspec = pytest.importorskip("fsspec")
    from archivey.internal.volumes import resolve_source

    fs = fsspec.filesystem("memory")
    fs.pipe_file("/stop/at-end.bin", b"A" * 200_000)
    src = resolve_source(fsspec.open("memory:///stop/at-end.bin")).source
    try:

        def stop_at_end(progress: SourceProgress) -> None:
            if progress.request_done:
                raise RuntimeError("user stop")

        src.report_reads(stop_at_end)
        with raises_carried(RuntimeError, match="user stop"):
            src.read(200_000)
        src.seek(200_000)
        with raises_carried(RuntimeError, match="user stop"):
            src.read(10)
        with raises_carried(RuntimeError, match="user stop"):
            src.read(0)
        with raises_carried(RuntimeError, match="user stop"):
            src.readinto(bytearray(10))
    finally:
        src.close()


def test_a_stop_holds_for_replayed_bytes_of_a_piped_url_source() -> None:
    """Bytes a piped URL source serves from its replay prefix raise the stop too."""
    fsspec = pytest.importorskip("fsspec")
    from archivey.internal.source import ArchiveSource
    from archivey.internal.volumes import resolve_source

    fs = fsspec.filesystem("memory")
    fs.pipe_file("/stop/piped.bin", b"A" * 200_000)
    piped = ArchiveSource.read_as_pipe(
        resolve_source(fsspec.open("memory:///stop/piped.bin")).source
    )
    try:
        requests = 0

        def stop_on_second_request(progress: SourceProgress) -> None:
            nonlocal requests
            if not progress.request_done:
                requests += 1
                if requests == 2:
                    raise RuntimeError("user stop")

        piped.report_reads(stop_on_second_request)
        # The first request fills the replay prefix; a longer peek makes the
        # second request, which stops, and leaves the prefix in place.
        assert len(piped.peek(10)) == 10
        with raises_carried(RuntimeError, match="user stop"):
            piped.peek(100_000)
        # The prefix still holds these bytes: each of these must raise, not serve
        # them. ``read(10)`` goes last because it drains the prefix.
        with raises_carried(RuntimeError, match="user stop"):
            piped.peek(10)
        with raises_carried(RuntimeError, match="user stop"):
            piped.read(0)
        with raises_carried(RuntimeError, match="user stop"):
            piped.read_arrived(5)
        with raises_carried(RuntimeError, match="user stop"):
            piped.read(10)
    finally:
        piped.close()


def test_a_read_left_for_later_takes_no_lock() -> None:
    """Garbage collection can close a stream inside any allocation, the reporter's own
    under its lock included. The close leaves its reads there and must not wait."""
    seen: list[int] = []
    reporter = SourceReadReporter(lambda p: seen.append(p.bytes_read), None, None, 1)

    def close_in_a_collection() -> None:
        reporter.read_later(5, 5)
        reporter.read_later(9, 4)

    with reporter._lock:
        thread = threading.Thread(target=close_in_a_collection, daemon=True)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
    assert seen == []
    reporter.read(10, 1)
    assert seen == [5, 9, 10]
