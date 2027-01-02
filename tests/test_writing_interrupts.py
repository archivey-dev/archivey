"""Ctrl-C while ``archivey.writing`` writes. At a path the file there stays or is
replaced whole, no hidden file is left, and the caller gets the interrupt itself. What
went to a stream is whole, or no reader takes it for a whole archive.

CPython raises an interrupt where a Python function starts, where a call into C returns
and where a loop goes round. A profile function is called at the first two, so raising
from the n-th of its calls, for every n, tries every place around a call.
"""

from __future__ import annotations

import gc
import gzip
import io
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

import archivey.internal.writing
import archivey.writing
from archivey import open_archive, open_pipe
from archivey.exceptions import ArchiveyError
from archivey.internal.streams.codecs import deps
from archivey.writing import create_archive, create_stream

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType

_CODE = (
    archivey.writing.__file__,
    os.path.dirname(archivey.internal.writing.__file__) + os.sep,
)
#: Python drops what is raised in these, an interrupt too.
_SWALLOWED = ("<genexpr>", "__del__")


class _Interrupt(BaseException):
    pass


class _InterruptAt:
    """Raises at the ``n``-th place in the writing code, and tells which one it was."""

    def __init__(self, n: int) -> None:
        self._left = n
        self.place: tuple[str, str, str] | None = None

    def __call__(self, frame: FrameType, event: str, arg: Any) -> None:
        code = frame.f_code
        if (
            event not in ("call", "c_return")
            or not code.co_filename.startswith(_CODE)
            or code.co_name in _SWALLOWED
        ):
            return
        self._left -= 1
        if self._left == 0:
            sys.setprofile(None)
            self.place = (event, code.co_name, getattr(arg, "__name__", ""))
            raise _Interrupt


def _archive(path: Path) -> None:
    with create_archive(path, overwrite="replace") as archive:
        archive.add_bytes("a.txt", b"hello")
        archive.add_bytes("b.bin", bytes(512))


def _new_archive(path: Path) -> None:
    """Not in a ``with`` block, and with no file to replace."""
    archive = create_archive(path)
    try:
        archive.add_stream("a.txt", io.BytesIO(b"hello"), size=5)
        archive.close()
    except BaseException:
        archive.abort()
        raise


def _stream(path: Path) -> None:
    with create_stream(path, overwrite="replace") as out:
        out.write(b"hello" * 100)


@pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="interrupts come at other places"
)
@pytest.mark.parametrize(
    ("write", "name", "old"),
    [
        (_archive, "out.tar", b"old"),
        (_archive, "out.zip", b"old"),
        (_archive, "out.tar.gz", b"old"),
        (_archive, "out.7z", b"old"),
        (_new_archive, "out.tar", None),
        (_stream, "out.gz", b"old"),
    ],
)
def test_an_interrupt_anywhere_leaves_the_old_file_or_the_new_one(
    write: Callable[[Path], None], name: str, old: bytes | None, tmp_path: Path
) -> None:
    write(tmp_path / name)
    new = (tmp_path / name).read_bytes()
    outcomes = set()
    before = sys.getprofile()
    gc.collect()
    gc.disable()  # Else what an earlier round left is freed in a later one.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            for n in range(1, 10_000):
                folder = tmp_path / str(n)
                folder.mkdir()
                path = folder / name
                if old is not None:
                    path.write_bytes(old)
                interrupt = _InterruptAt(n)
                caught: BaseException | None = None
                sys.setprofile(interrupt)
                try:
                    write(path)
                except BaseException as exc:  # noqa: BLE001 - checked below
                    caught = exc.with_traceback(None)
                finally:
                    sys.setprofile(before)
                if interrupt.place is None:
                    assert caught is None
                    assert path.read_bytes() == new
                    break
                assert type(caught) is _Interrupt, (interrupt.place, caught)
                caught = None
                if os.listdir(folder) not in ([], [name]):
                    # The interrupt came before the ``with`` block or the ``try`` had
                    # the writer, or as the block ended. Dropping the writer cleans up.
                    gc.collect()
                if os.name == "nt" and interrupt.place == ("c_return", "open", "open"):
                    continue  # Nobody can close that file, so Windows keeps it.
                assert os.listdir(folder) in ([], [name]), interrupt.place
                content = path.read_bytes() if path.exists() else None
                assert content in (old, new), interrupt.place
                outcomes.add(content)
    finally:
        gc.enable()
    assert outcomes == {old, new}


def _members(archive: Any) -> None:
    archive.add_bytes("empty", b"")
    archive.add_bytes("one block", b"o" * 512)
    archive.add_bytes("n" * 150, b"a long name")
    archive.add_stream("big", io.BytesIO(b"b" * 200_000), size=200_000)
    archive.add_bytes("last", b"l")


class _Pipe(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int:
        return self._data.readinto(buffer)


def _tarfile_refuses(data: bytes) -> bool:
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            archive.getmembers()
    except tarfile.ReadError:
        return True
    return False


def _tar_refuses(data: bytes) -> bool:
    done = subprocess.run(
        ["tar", "-tf", "-"], input=data, capture_output=True, check=False
    )
    return done.returncode != 0


def _open_refuses(data: bytes) -> bool:
    try:
        with open_archive(io.BytesIO(data), format="7z") as reader:
            return not reader.verify_all().ok
    except ArchiveyError:
        return True


def _open_pipe_refuses(data: bytes) -> bool:
    try:
        with open_pipe(io.BufferedReader(_Pipe(data))) as reader:
            for _member, stream in reader.stream_members():
                if stream is not None:
                    stream.read()
    except ArchiveyError:
        return True
    return False


@pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="interrupts come at other places"
)
@pytest.mark.parametrize(
    ("fmt", "options"),
    [
        ("tar", {}),
        ("zip", {}),
        ("zip", {"compression": "stored"}),
        ("7z", {}),
        ("7z", {"compression": "stored"}),
    ],
    ids=["tar", "zip", "zip-stored", "7z", "7z-stored"],
)
def test_an_interrupt_anywhere_leaves_a_stream_that_readers_refuse(
    fmt: str, options: dict[str, Any]
) -> None:
    def write(out: io.BytesIO) -> None:
        with create_archive(out, fmt, **options) as archive:
            _members(archive)

    # A 7z can't be read from a pipe, whole or not.
    refuses = _open_refuses if fmt == "7z" else _open_pipe_refuses
    write(whole := io.BytesIO())
    assert not refuses(whole.getvalue())
    cuts: dict[bytes, tuple[str, str, str]] = {}
    outs: list[tuple[io.BytesIO, tuple[str, str, str]]] = []
    before = sys.getprofile()
    gc.collect()
    gc.disable()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            for n in range(1, 10_000):
                interrupt = _InterruptAt(n)
                out = io.BytesIO()
                sys.setprofile(interrupt)
                try:
                    write(out)
                except _Interrupt:
                    pass
                finally:
                    sys.setprofile(before)
                if interrupt.place is not None:
                    outs.append((out, interrupt.place))
                if interrupt.place is None or len(outs) == 100:
                    # Drops the writers that no ``with`` block had. Not once per round:
                    # a free-threaded build looks at every object each time.
                    gc.collect()
                    for written, place in outs:
                        cuts.setdefault(written.getvalue(), place)
                    outs.clear()
                if interrupt.place is None:
                    break
    finally:
        gc.enable()
    cut = {
        data: at for data, at in cuts.items() if not data.startswith(whole.getvalue())
    }
    assert len(cut) > 4
    for data, place in cut.items():
        assert refuses(data), (len(data), place)
        if fmt == "tar":
            assert _tarfile_refuses(data), (len(data), place)
    if fmt == "tar" and shutil.which("tar") and sys.platform == "linux":
        for data, place in cut.items():
            # GNU tar takes no input at all for an empty archive.
            assert not data or _tar_refuses(data), (len(data), place)


class _FailsAtItsEnd(io.RawIOBase):
    """A pipe whose reader went away before the ``last`` write, for that write alone."""

    def __init__(self, last: int | None = None) -> None:
        super().__init__()
        self.data = b""
        self.writes = 0
        self._last = last

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        self.writes += 1
        if self.writes == self._last:
            raise KeyboardInterrupt
        self.data += bytes(data)
        return len(data)


def _unzstd(data: bytes) -> bytes:
    module = deps.zstd.load()
    assert module is not None
    return module.decompress(data)


@pytest.mark.parametrize(
    ("fmt", "decompress"),
    [
        ("gz", gzip.decompress),
        ("xz", lzma.decompress),
        pytest.param(
            "zst",
            _unzstd,
            marks=pytest.mark.skipif(
                not deps.zstd.available(), reason="zstd is not installed"
            ),
        ),
    ],
)
def test_an_interrupt_in_the_last_write_of_whole_blocks_leaves_no_whole_stream(
    fmt: str, decompress: Callable[[bytes], bytes]
) -> None:
    """The blocks before the last one are a complete stream by themselves."""
    data = os.urandom(300_000)

    def write(out: _FailsAtItsEnd) -> None:
        with create_stream(out, fmt, block_size=100_000) as stream:  # ty: ignore[invalid-argument-type]
            for at in range(0, len(data), 100_000):
                stream.write(data[at : at + 100_000])

    whole = _FailsAtItsEnd()
    write(whole)
    assert decompress(whole.data) == data
    cut = _FailsAtItsEnd(whole.writes)
    with pytest.raises(KeyboardInterrupt):
        write(cut)
    with pytest.raises((EOFError, OSError, lzma.LZMAError, *_zstd_errors())):
        decompress(cut.data)


def _zstd_errors() -> tuple[type[Exception], ...]:
    module = deps.zstd.load()
    return () if module is None else (module.ZstdError,)
