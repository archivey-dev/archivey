"""``open_pipe()``: the one mode that reads a source that cannot seek.

Pipe mode is a single forward read whatever the source can do, so a seekable source
read with ``open_pipe()`` gives what a pipe carrying the same bytes gives, and
``open_archive()`` refuses a source that cannot seek. Its deprecated ``pipe=True`` does
what ``open_pipe()`` does.
"""

from __future__ import annotations

import inspect
import io
import os
import random
import stat
import tarfile
import warnings
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

import archivey
from archivey import ArchiveyUsageError
from archivey.cost import StreamCapability
from archivey.diagnostics import DiagnosticPolicy
from archivey.exceptions import DiagnosticRaisedError, StreamNotSeekableError
from archivey.types import SourceProgress
from tests.conftest import requires, requires_for, unrar_reads_from_pipes
from tests.iso_minimal import minimal_iso
from tests.streams_util import NonSeekableBytesIO

FIXTURE_7Z = (
    Path(__file__).parent / "fixtures" / "damaged_member" / "7z_copy_nonsolid.7z"
)
SPANNED_ZIP = Path(__file__).parent / "fixtures" / "external" / "zip_spanned_infozip"
RAR_FIXTURES = Path(__file__).parent / "fixtures" / "rar"


def _zip_with_symlink() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", "hello")
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(link, "a.txt")
        mode = zipfile.ZipInfo("run.sh")
        mode.create_system = 3
        mode.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(mode, "#!/bin/sh\n")
    return buf.getvalue()


def _tar_gz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (("one.txt", b"1" * 100), ("two.txt", b"2" * 200)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _first_pass(reader: archivey.ForwardArchiveReader) -> list[tuple]:
    """What a pass yields, as each member looks when it is yielded."""
    seen = []
    for member, stream in reader.stream_members():
        seen.append(
            (
                member.name,
                member.type,
                member.mode,
                member.member_state_final,
                stream.read() if stream is not None else None,
            )
        )
    return seen


def _final(reader: archivey.ForwardArchiveReader) -> list[tuple]:
    return [(m.name, m.type, m.mode) for m in reader.members_report().members]


# --- open_archive() refuses a pipe ---------------------------------------------------


@pytest.mark.parametrize("streaming", [False, True])
def test_a_source_that_cannot_seek_needs_pipe_in_every_mode(streaming: bool) -> None:
    with pytest.raises(StreamNotSeekableError) as info:
        archivey.open_archive(NonSeekableBytesIO(_tar_gz()), streaming=streaming)
    message = str(info.value)
    assert "archivey.open_pipe()" in message
    assert "streaming=True" not in message
    # Detection read from the source first, so the retry needs a new one.
    assert "open a new one" in message


def test_the_refusal_is_the_same_in_both_modes() -> None:
    messages = set()
    for streaming in (False, True):
        with pytest.raises(StreamNotSeekableError) as info:
            archivey.open_archive(NonSeekableBytesIO(_tar_gz()), streaming=streaming)
        messages.add(str(info.value))
    assert len(messages) == 1


def test_a_raw_stream_that_does_not_override_seekable_needs_pipe() -> None:
    # ``io.RawIOBase.seekable()`` answers False unless a subclass says otherwise.
    class ReadOnly(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            super().__init__()
            self._inner = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def readinto(self, b) -> int:  # type: ignore[override]  # test double; broad buffer type
            return self._inner.readinto(b)

    with pytest.raises(StreamNotSeekableError):
        archivey.open_archive(ReadOnly(_tar_gz()), streaming=True)
    with archivey.open_pipe(ReadOnly(_tar_gz())) as reader:
        assert [m.name for m, _ in reader.stream_members()] == ["one.txt", "two.txt"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_a_fifo_path_needs_pipe(tmp_path: Path) -> None:
    import threading

    fifo = tmp_path / "in.fifo"
    os.mkfifo(fifo)
    data = _tar_gz()

    def feed() -> None:
        with open(fifo, "wb") as out:
            out.write(data)

    for kwargs, ok in (({"streaming": True}, False), ({"pipe": True}, True)):
        writer = threading.Thread(target=feed)
        writer.start()
        try:
            if ok:
                with archivey.open_archive(fifo, **kwargs) as reader:
                    names = [m.name for m, _ in reader.stream_members()]
                assert names == ["one.txt", "two.txt"]
            else:
                # The archive is smaller than a pipe's buffer, so the writer finishes
                # whatever the refused open read.
                with pytest.raises(StreamNotSeekableError):
                    archivey.open_archive(fifo, **kwargs)
        finally:
            writer.join(timeout=10)


def test_a_stream_members_stream_needs_pipe_for_a_nested_archive() -> None:
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("inner.tar.gz", _tar_gz())
    with archivey.open_archive(io.BytesIO(outer.getvalue()), streaming=True) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            with pytest.raises(StreamNotSeekableError):
                archivey.open_archive(stream, streaming=True, parent=reader)
    with archivey.open_archive(io.BytesIO(outer.getvalue()), streaming=True) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            with archivey.open_pipe(stream, parent=reader) as inner:
                assert [m.name for m, _ in inner.stream_members()] == [
                    "one.txt",
                    "two.txt",
                ]


# --- open_pipe() reads every source as a pipe ------------------------------------------


@pytest.mark.parametrize("kind", ["bytesio", "path", "file"])
def test_pipe_on_a_seekable_source_gives_what_a_pipe_gives(
    kind: str, tmp_path: Path
) -> None:
    data = _zip_with_symlink()
    with archivey.open_pipe(NonSeekableBytesIO(data)) as reader:
        expected_pass = _first_pass(reader)
        expected_final = _final(reader)
        assert reader.cost.stream_capability is StreamCapability.FORWARD_ONLY

    path = tmp_path / "a.zip"
    path.write_bytes(data)
    if kind == "bytesio":
        source: object = io.BytesIO(data)
    elif kind == "path":
        source = path
    else:
        source = open(path, "rb")  # noqa: SIM115  # closed below
    try:
        with archivey.open_pipe(source) as reader:  # type: ignore[arg-type]  # source kinds vary
            assert reader.cost.stream_capability is StreamCapability.FORWARD_ONLY
            assert _first_pass(reader) == expected_pass
            assert _final(reader) == expected_final
    finally:
        if kind == "file":
            source.close()  # type: ignore[attr-defined]  # an open file here


def test_pipe_mode_zip_members_are_not_final_when_yielded() -> None:
    # The difference open_pipe() opts into: a ZIP's symlink and modes come from its
    # index.
    data = _zip_with_symlink()
    with archivey.open_pipe(io.BytesIO(data)) as reader:
        first = _first_pass(reader)
        final = _final(reader)
    assert [entry[3] for entry in first] == [False, False, False]
    assert ("link", archivey.MemberType.SYMLINK, 0o777) in [
        (n, t, m & 0o777 if m is not None else None) for n, t, m in final
    ]
    # From the index: the mode is known when the member is yielded, and the pipe's
    # local header does not carry it.
    modes = {name: mode for name, _t, mode, _f, _d in first}
    assert modes["run.sh"] is None
    with archivey.open_archive(io.BytesIO(data), streaming=True) as reader:
        modes = {name: mode for name, _t, mode, _f, _d in _first_pass(reader)}
    assert modes["run.sh"] is not None
    assert modes["run.sh"] & 0o777 == 0o755


def test_pipe_starts_at_the_stream_position() -> None:
    data = _tar_gz()
    source = io.BytesIO(b"x" * 37 + data)
    source.seek(37)
    with archivey.open_pipe(source) as reader:
        assert [m.name for m, _ in reader.stream_members()] == ["one.txt", "two.txt"]


def test_pipe_does_not_close_a_caller_stream() -> None:
    source = io.BytesIO(_tar_gz())
    with archivey.open_pipe(source) as reader:
        list(reader.stream_members())
    assert not source.closed


def test_pipe_extracts(tmp_path: Path) -> None:
    with archivey.open_pipe(io.BytesIO(_zip_with_symlink())) as reader:
        reader.extract_all(tmp_path / "out")
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"hello"


def test_open_pipe_reads_one_pass_only() -> None:
    with archivey.open_pipe(io.BytesIO(_tar_gz())) as reader:
        with pytest.raises(ArchiveyUsageError):
            reader.members()  # type: ignore[attr-defined]  # a forward reader at type level
        assert [m.name for m, _ in reader.stream_members()] == ["one.txt", "two.txt"]


def test_open_pipe_passes_every_argument_on() -> None:
    seen: list[object] = []
    with (
        archivey.open_archive(io.BytesIO(_zip_with_symlink())) as parent,
        archivey.open_pipe(
            io.BytesIO(_tar_gz()),
            password="unused",
            on_diagnostic=lambda d: seen.append(d.code),
            on_source_read=seen.append,
            parent=parent,
        ) as reader,
    ):
        assert [m.name for m in reader] == ["one.txt", "two.txt"]
    # TAR has no encryption, so the password it was given is reported.
    assert archivey.DiagnosticCode.PASSWORD_ARGUMENT_UNUSED in seen
    reads = [s for s in seen if isinstance(s, SourceProgress)]
    assert {r.nest_level for r in reads} == {1}
    # A step of 0 reports every read, where the default adds small ones up.
    # The data is 300 KB of noise, so that it takes several reads.
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        info = tarfile.TarInfo("noise")
        info.size = 300_000
        tar.addfile(info, io.BytesIO(random.Random(0).randbytes(info.size)))
    reports: dict[int | None, list[object]] = {None: [], 0: []}
    for step, seen_here in reports.items():
        with archivey.open_pipe(
            io.BytesIO(packed.getvalue()),
            on_source_read=seen_here.append,
            source_read_step=step,
        ) as reader:
            list(reader)
    assert len(reports[0]) > len(reports[None])

    # Read as the format given, not as the compressed TAR detection finds.
    with archivey.open_pipe(
        io.BytesIO(_tar_gz()), format=archivey.ArchiveFormat.GZ
    ) as reader:
        assert len(list(reader)) == 1

    strict = archivey.ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={archivey.DiagnosticCode.PASSWORD_ARGUMENT_UNUSED}
        )
    )
    with pytest.raises(DiagnosticRaisedError):
        archivey.open_pipe(io.BytesIO(_tar_gz()), password="unused", config=strict)


def test_the_deprecated_flag_on_a_directory_says_to_leave_it_out(
    tmp_path: Path,
) -> None:
    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(ValueError, match=r"open_archive\(\), without pipe="),
    ):
        archivey.open_archive(tmp_path, pipe=True)


# --- the deprecated open_archive(pipe=) ----------------------------------------------


def test_help_shows_a_readable_default_for_the_deprecated_flag() -> None:
    default = inspect.signature(archivey.open_archive).parameters["pipe"].default
    assert repr(default) == "<left out>"


@pytest.mark.parametrize("streaming", [False, True])
def test_the_deprecated_flag_reads_as_open_pipe_does(streaming: bool) -> None:
    data = _zip_with_symlink()
    with archivey.open_pipe(io.BytesIO(data)) as reader:
        expected = _first_pass(reader), _final(reader)
    with pytest.warns(DeprecationWarning, match=r"archivey\.open_pipe") as caught:
        old = archivey.open_archive(io.BytesIO(data), streaming=streaming, pipe=True)
    with old as reader:
        assert (_first_pass(reader), _final(reader)) == expected
    # A file an earlier test left open can add its ResourceWarning here.
    ours = [w for w in caught if w.category is DeprecationWarning]
    assert [w.filename for w in ours] == [__file__]


def test_passing_pipe_false_warns_and_changes_nothing() -> None:
    with pytest.warns(DeprecationWarning, match="leave pipe= out"):
        reader = archivey.open_archive(io.BytesIO(_tar_gz()), pipe=False)
    with reader:
        assert [m.name for m in reader.members()] == ["one.txt", "two.txt"]


def test_pipe_none_is_a_wrong_type_and_not_a_left_out_argument() -> None:
    with pytest.raises(
        archivey.ArchiveyUsageError, match=r"open_archive\(pipe="
    ) as info:
        archivey.open_archive(io.BytesIO(_tar_gz()), pipe=None)  # type: ignore[call-overload]
    assert isinstance(info.value, TypeError)


@pytest.mark.parametrize("opener", [archivey.open_archive, archivey.open_pipe])
def test_a_wrong_parent_names_the_opener_that_was_called(
    opener: Callable[..., object],
) -> None:
    with pytest.raises(archivey.ArchiveyUsageError) as info:
        opener(io.BytesIO(_tar_gz()), parent=object())
    assert str(info.value).startswith(f"{opener.__name__}(parent=")


def test_neither_opener_warns_by_itself() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        archivey.open_pipe(io.BytesIO(_tar_gz())).close()
        archivey.open_archive(io.BytesIO(_tar_gz()), streaming=True).close()


# --- what open_pipe() refuses ---------------------------------------------------------


def test_pipe_with_concurrent_operations_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="pipe=True"):
        archivey.open_archive(
            io.BytesIO(_tar_gz()), pipe=True, concurrent_operations=True
        )


def test_pipe_on_a_directory_is_refused(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("x")
    with pytest.raises(ArchiveyUsageError, match="directory"):
        archivey.open_pipe(tmp_path)


def test_pipe_must_be_a_bool() -> None:
    with pytest.raises(ArchiveyUsageError):
        archivey.open_archive(io.BytesIO(_tar_gz()), pipe=1)  # type: ignore[call-overload]  # wrong type on purpose


@requires_for("archivey_disk_images", "iso")
@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: FIXTURE_7Z.read_bytes(), id="7z"),
        pytest.param(minimal_iso, id="iso"),
    ],
)
def test_a_format_that_needs_seek_is_refused_under_pipe(make) -> None:
    data = make()
    with pytest.raises(
        StreamNotSeekableError, match="cannot be read as a pipe"
    ) as info:
        archivey.open_pipe(io.BytesIO(data))
    assert "Open it again with open_archive(), without pipe=" in str(info.value)
    assert "where the stream was when this call began" in str(info.value)
    # The same bytes from a source that cannot seek: one message for every mode, and
    # it proposes only a seekable copy. Only whether detection read from the source
    # (format= skips it) changes the advice.
    for fmt in (None, archivey.detect_format(io.BytesIO(data)).format):
        messages = set()
        for kwargs in ({}, {"streaming": True}, {"pipe": True}):
            with pytest.raises(StreamNotSeekableError) as info:
                archivey.open_archive(NonSeekableBytesIO(data), format=fmt, **kwargs)  # type: ignore[call-overload]  # kwargs vary
            messages.add(str(info.value))
        assert len(messages) == 1
        (message,) = messages
        assert "open_pipe" not in message
        assert "a file or a BytesIO" in message
        assert ("Detection has already read" in message) is (fmt is None)
    # Without the flag, the seekable source reads as usual.
    with archivey.open_archive(io.BytesIO(data)) as reader:
        assert reader.members()


def _split_zip(tmp_path: Path) -> Path:
    """A stdlib ZIP cut in two numbered parts, ``s.zip.001`` and ``s.zip.002``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", "a" * 1000)
        zf.writestr("b.txt", "b" * 1000)
    data = buf.getvalue()
    half = len(data) // 2
    (tmp_path / "s.zip.001").write_bytes(data[:half])
    (tmp_path / "s.zip.002").write_bytes(data[half:])
    return tmp_path / "s.zip.001"


@pytest.mark.parametrize("kind", ["spanned-path", "spanned-list", "split-path"])
def test_a_volume_set_is_refused_under_pipe(kind: str, tmp_path: Path) -> None:
    # One stream cannot join a set's parts; the refusal says so instead of asking for
    # the parts the caller already gave.
    if kind == "spanned-path":
        source: object = SPANNED_ZIP / "set.zip"
    elif kind == "spanned-list":
        source = [SPANNED_ZIP / name for name in ("set.z01", "set.z02", "set.zip")]
    else:
        source = _split_zip(tmp_path)
    with pytest.raises(ArchiveyUsageError, match="volume set of") as info:
        archivey.open_pipe(source)  # type: ignore[arg-type]  # source kinds vary
    assert "open the set with open_archive(), without pipe=" in str(info.value)
    with archivey.open_archive(source, streaming=True) as reader:  # type: ignore[call-overload]  # source kinds vary
        assert [m for m, _ in reader.stream_members()]


@pytest.mark.parametrize("kind", ["streams", "mixed"])
def test_a_list_of_parts_is_refused_under_pipe_before_it_is_read(
    kind: str, tmp_path: Path
) -> None:
    first = _split_zip(tmp_path)
    second = tmp_path / "s.zip.002"
    streams = [_SeekCounting(first.read_bytes()), _SeekCounting(second.read_bytes())]
    parts: list[object] = list(streams) if kind == "streams" else [first, streams[1]]
    with pytest.raises(ArchiveyUsageError, match="volume set of 2 parts"):
        archivey.open_pipe(parts)  # type: ignore[arg-type]  # source kinds vary
    assert all(s.seeks == 0 and s.tell() == 0 for s in streams)


def test_a_rar_set_beside_its_path_is_refused_under_pipe() -> None:
    with pytest.raises(ArchiveyUsageError, match="volume set of"):
        archivey.open_pipe(RAR_FIXTURES / "stdin_vol.part1.rar")


@pytest.mark.skipif(
    not unrar_reads_from_pipes(), reason="requires RARLAB unrar 7.00 or later"
)
def test_a_rar_volume_from_a_pipe_says_to_open_the_files() -> None:
    data = (RAR_FIXTURES / "stdin_vol.part1.rar").read_bytes()
    with pytest.raises(
        StreamNotSeekableError, match="cannot be read as a pipe"
    ) as info:
        archivey.open_pipe(NonSeekableBytesIO(data))
    message = str(info.value)
    assert "first volume by its path, with open_archive()" in message
    assert "Open the volumes as files" not in message


# --- open_pipe() reads without seeking, and keeps what a pipe can carry --------------


class _SeekCounting(io.BytesIO):
    """A ``BytesIO`` that counts the calls that could move it."""

    seeks = 0

    def seek(self, offset: int, whence: int = 0) -> int:
        self.seeks += 1
        return super().seek(offset, whence)


def test_pipe_never_seeks_a_caller_file(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_with_symlink())
    calls: list[tuple[int, int]] = []

    class Recording(io.BufferedRandom):
        def seek(self, offset: int, whence: int = 0) -> int:
            calls.append((offset, whence))
            return super().seek(offset, whence)

    with (
        Recording(io.FileIO(path, "r+")) as source,
        archivey.open_pipe(source) as reader,
    ):
        list(reader.stream_members())
    assert calls == []


def test_pipe_keeps_the_name_hint(tmp_path: Path) -> None:
    # LZMA Alone has no magic: only the name says what it is. A path, an open file and
    # a pipe carrying that name give one result under open_pipe().
    import lzma

    path = tmp_path / "hello.lzma"
    path.write_bytes(lzma.compress(b"hello", format=lzma.FORMAT_ALONE))

    class NamedPipe(NonSeekableBytesIO):
        name = str(path)

    results = []
    with open(path, "rb") as opened:
        for source in (path, opened, NamedPipe(path.read_bytes())):
            with archivey.open_pipe(source) as reader:  # type: ignore[arg-type]  # source kinds vary
                results.append(
                    [
                        (m.name, s.read() if s else None)
                        for m, s in reader.stream_members()
                    ]
                )
    assert results == [[("hello", b"hello")]] * 3


def test_pipe_keeps_remote_change_checks_and_request_progress() -> None:
    fsspec = pytest.importorskip("fsspec")
    fs = fsspec.filesystem("memory")
    fs.pipe("/pipe-mode/a.zip", _zip_with_symlink())

    def observe(**kwargs: bool) -> tuple[dict, list]:
        events: list = []
        source = fsspec.open("memory://pipe-mode/a.zip")
        with archivey.open_archive(
            source, on_source_read=events.append, **kwargs
        ) as reader:  # type: ignore[call-overload]  # kwargs vary
            list(reader.stream_members())
            counts = dict(reader.diagnostics.counts)
        return counts, [(e.name, e.size, e.requests, e.request_done) for e in events]

    try:
        assert observe(pipe=True) == observe(streaming=True)
    finally:
        fs.rm("/pipe-mode", recursive=True)


def test_pipe_reports_a_remote_object_that_changes_mid_pass() -> None:
    fsspec = pytest.importorskip("fsspec")
    from archivey.exceptions import SourceChangedError

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for i in range(20):
            payload = os.urandom(50_000)
            info = tarfile.TarInfo(f"m{i}")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    data = buf.getvalue()
    fs = fsspec.filesystem("memory")

    def read_while_truncating(**kwargs: bool) -> None:
        fs.pipe("/pipe-change/a.tar.gz", data)
        config = archivey.ArchiveyConfig(max_read_through=0)
        source = fsspec.open("memory://pipe-change/a.tar.gz")
        with archivey.open_archive(source, config=config, **kwargs) as reader:  # type: ignore[call-overload]  # kwargs vary
            for n, (_member, stream) in enumerate(reader.stream_members()):
                if n == 2:
                    fs.pipe("/pipe-change/a.tar.gz", data[: len(data) // 2])
                if stream is not None:
                    stream.read()

    try:
        for kwargs in ({"streaming": True}, {"pipe": True}):
            with pytest.raises(SourceChangedError):
                read_while_truncating(**kwargs)
    finally:
        fs.rm("/pipe-change", recursive=True)


@pytest.mark.parametrize(
    "format",
    [
        None,
        archivey.ArchiveFormat.DIRECTORY,
        archivey.ArchiveFormat.SEVEN_Z,
        archivey.ArchiveFormat.ZIP,
        pytest.param(
            archivey.ArchiveFormat("iso"), marks=requires("archivey_disk_images")
        ),
    ],
)
def test_pipe_on_a_missing_path_raises_file_not_found(
    format: archivey.ArchiveFormat | None, tmp_path: Path
) -> None:
    missing = tmp_path / "missing.zip"
    with pytest.raises(FileNotFoundError):
        archivey.open_archive(missing, format=format)
    with pytest.raises(FileNotFoundError):
        archivey.open_pipe(missing, format=format)


def test_cli_opens_seekable_stdin_in_streaming_mode_and_a_pipe_in_pipe_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from archivey.cli import common

    calls: list[tuple[str, object]] = []

    def spy_on(name: str) -> None:
        real = getattr(common, name)

        def spy(source: object, **kwargs: object) -> archivey.ForwardArchiveReader:
            calls.append((name, kwargs.get("streaming")))
            return real(source, **kwargs)  # type: ignore[no-any-return]  # by name

        monkeypatch.setattr(common, name, spy)

    spy_on("open_archive")
    spy_on("open_pipe")
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_with_symlink())
    with (
        open(path, "rb") as redirect,
        common.open_for_cli("-", stdin=redirect) as reader,
    ):
        list(reader.stream_members())
    read_fd, write_fd = os.pipe()
    with os.fdopen(write_fd, "wb") as w:
        w.write(path.read_bytes())
    with (
        os.fdopen(read_fd, "rb") as pipe,
        common.open_for_cli("-", stdin=pipe) as reader,
    ):
        list(reader.stream_members())
    with common.open_for_cli(path) as reader:
        list(reader.stream_members())
    assert calls == [
        ("open_archive", True),
        ("open_pipe", None),
        ("open_archive", False),
    ]


class _ReadOnlyRaw(io.RawIOBase):
    """A raw stream with ``read()`` alone: ``readinto`` is ``RawIOBase``'s abstract
    one, which raises ``NotImplementedError``."""

    def __init__(self, data: bytes, *, seekable: bool) -> None:
        super().__init__()
        self._data = data
        self._pos = 0
        self._seekable = seekable

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return self._seekable

    def read(self, size: int = -1) -> bytes:
        end = len(self._data) if size is None or size < 0 else self._pos + size
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        return chunk

    def readinto(self, b):  # type: ignore[no-untyped-def,override]  # RawIOBase's own
        raise NotImplementedError

    def seek(self, offset: int, whence: int = 0) -> int:
        if not self._seekable:
            raise io.UnsupportedOperation("seek")
        base = {0: 0, 1: self._pos, 2: len(self._data)}[whence]
        self._pos = base + offset
        return self._pos

    def tell(self) -> int:
        return self._pos


class _NoReadinto(io.BytesIO):
    """A buffered stream whose optional ``readinto`` is refused."""

    def readinto(self, b):  # type: ignore[no-untyped-def,override]  # refused
        raise io.UnsupportedOperation("readinto")


def test_pipe_reads_a_stream_whose_readinto_is_missing() -> None:
    data = _zip_with_symlink()
    with archivey.open_pipe(NonSeekableBytesIO(data)) as reader:
        expected = _final(reader)
    for source in (
        _ReadOnlyRaw(data, seekable=False),
        _ReadOnlyRaw(data, seekable=True),
        _NoReadinto(data),
    ):
        with archivey.open_pipe(source) as reader:  # type: ignore[arg-type]  # source kinds vary
            assert _final(reader) == expected


def test_pipe_yields_a_zip_directory_s_data_when_bit_3_is_clear() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(zipfile.ZipInfo("d/"), b"x" * 12)
    for source in (io.BytesIO(buf.getvalue()), NonSeekableBytesIO(buf.getvalue())):
        with archivey.open_pipe(source) as reader:
            streams = [
                (m.name, s.read() if s is not None else None)
                for m, s in reader.stream_members()
            ]
        assert streams == [("d/", b"x" * 12)]


@requires("archivey_disk_images")
def test_the_seekable_refusal_retry_works_from_the_archive_start() -> None:
    # The archive starts at byte 33 of the stream: the retry the message names, from
    # where the stream was when the call began, opens it.
    data = b"\0" * 33 + minimal_iso()
    stream = io.BytesIO(data)
    stream.seek(33)
    with pytest.raises(StreamNotSeekableError) as info:
        archivey.open_pipe(stream, format=archivey.ArchiveFormat("iso"))
    assert "where the stream was when this call began" in str(info.value)
    stream.seek(33)
    with archivey.open_archive(stream, format=archivey.ArchiveFormat("iso")) as reader:
        assert reader.members()
