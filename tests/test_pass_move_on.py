"""A ``stream_members()`` pass moving on from its current stream, in every format and
mode (design: openspec stream-close-rules §3.2, §3.5a).

The pass closes the stream it handed out under that stream's call claim, before its
walk moves. A read of that stream afterwards raises ``ArchiveyUsageError``; a read on
another thread at the moment the pass moves on makes ``next()`` raise
``ArchiveyUsageError`` instead, before the walk moves; a close of the stream already
under way is waited for.
"""

from __future__ import annotations

import io
import tarfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveyConfig, open_archive
from archivey.config import PartialDataRecovery
from archivey.exceptions import ArchiveyUsageError
from archivey.formats import register_format
from archivey.internal.format_adapter import registration_scope
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from tests.test_format_api import _ENTRIES, ToyHandler, build_toya

TIMEOUT = 10.0
_DATA = [("a.bin", b"A" * 3000), ("b.bin", b"B" * 3000), ("c.bin", b"C" * 3000)]


def _tar(tmp_path: Path) -> Path:
    path = tmp_path / "t.tar"
    with tarfile.open(path, "w") as tf:
        for name, data in _DATA:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def _zip(tmp_path: Path) -> Path:
    path = tmp_path / "z.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in _DATA:
            zf.writestr(name, data)
    return path


def _toy(tmp_path: Path) -> Path:
    path = tmp_path / "t.toya"
    path.write_bytes(build_toya(_ENTRIES))
    return path


# A pass whose streams are ordinary ones from the start.
_ORDINARY = {"config": ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)}

# (archive maker, open_archive keywords): every format family and pass kind.
_CASES: dict[str, tuple[Callable[[Path], Path], dict[str, Any]]] = {
    "tar": (_tar, {}),
    "tar-ordinary": (_tar, _ORDINARY),
    "tar-streaming": (_tar, {"streaming": True}),
    "tar-concurrent": (_tar, {"concurrent_operations": True}),
    "zip": (_zip, {}),
    "zip-ordinary": (_zip, _ORDINARY),
    "zip-streaming": (_zip, {"streaming": True}),
    "zip-concurrent": (_zip, {"concurrent_operations": True}),
    "plugin": (_toy, {}),
    "plugin-streaming": (_toy, {"streaming": True}),
}


@pytest.fixture(params=list(_CASES))
def case(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Callable[[], object]]:
    make, keywords = _CASES[request.param]
    path = make(tmp_path)
    with registration_scope():
        register_format(ToyHandler)
        yield lambda: open_archive(path, **keywords)


def _first_stream(passes: Iterator[tuple[object, object]]) -> object:
    for _member, stream in passes:
        if stream is not None:
            return stream
    raise AssertionError("no member with data")


def test_a_read_after_the_pass_moved_on_raises_a_usage_error(
    case: Callable[[], object],
) -> None:
    """Ruled 2026-12-09: ``ArchiveyUsageError`` in every format (was ``ValueError``
    in TAR and ZIP); a reader close afterwards keeps it."""
    reader = case()
    passes = reader.stream_members()  # type: ignore[attr-defined]
    stream = _first_stream(passes)
    next(passes)
    assert stream.closed  # type: ignore[attr-defined]
    with pytest.raises(ArchiveyUsageError, match="moved on"):
        stream.read(1)  # type: ignore[attr-defined]
    reader.close()  # type: ignore[attr-defined]
    with pytest.raises(ArchiveyUsageError, match="moved on"):
        stream.read(1)  # type: ignore[attr-defined]


def test_a_read_after_its_own_close_keeps_the_closed_error(
    case: Callable[[], object],
) -> None:
    """C5: the first close's reason wins. An explicit ``close()`` before the move
    keeps the closed-file error."""
    with case() as reader:  # type: ignore[attr-defined]
        passes = reader.stream_members()
        stream = _first_stream(passes)
        stream.close()  # type: ignore[attr-defined]
        next(passes)
        with pytest.raises(ValueError, match="closed file"):
            stream.read(1)  # type: ignore[attr-defined]


def _hold_read(stream: object) -> tuple[threading.Event, threading.Event]:
    """Make ``stream``'s next read wait, inside its call, until released."""
    entered, release = threading.Event(), threading.Event()
    assert isinstance(stream, ArchiveStreamImpl)
    if stream._unread is not None:
        reader, _, _ = stream._unread
        load = reader._whole_small_member

        def held_load(*args: Any, **kwargs: Any) -> bytes | None:
            entered.set()
            assert release.wait(TIMEOUT)
            return load(*args, **kwargs)

        reader._whole_small_member = held_load  # type: ignore[method-assign]
        return entered, release
    real = stream._read  # type: ignore[attr-defined]

    def held(n: int | None) -> bytes:
        entered.set()
        assert release.wait(TIMEOUT)
        return real(n)

    stream._read = held  # type: ignore[attr-defined]
    return entered, release


def test_next_beside_a_read_on_another_thread_raises_before_the_walk_moves(
    case: Callable[[], object],
) -> None:
    """Q2: ``next()`` refuses to move on while another thread reads the current
    stream; that read then returns its bytes, and the stream and the pass close on
    its way out."""
    with case() as reader:  # type: ignore[attr-defined]
        passes = reader.stream_members()
        stream = _first_stream(passes)
        entered, release = _hold_read(stream)
        out: list[object] = []
        thread = threading.Thread(target=lambda: out.append(stream.read(4)))  # type: ignore[attr-defined]
        thread.start()
        assert entered.wait(TIMEOUT)
        try:
            with pytest.raises(ArchiveyUsageError, match="another thread"):
                next(passes)
        finally:
            release.set()
            thread.join(TIMEOUT)
        assert not thread.is_alive()
        assert len(out) == 1 and isinstance(out[0], bytes) and len(out[0]) == 4
        assert stream.closed  # type: ignore[attr-defined]
        with pytest.raises(StopIteration):
            # The refusal ended the pass.
            next(passes)


def test_next_waits_for_a_close_of_its_stream_under_way(
    case: Callable[[], object],
) -> None:
    """A ``close()`` of the current stream on another thread is not misuse:
    ``next()`` waits for it and goes on. The explicit close came first, so a later
    read raises the closed-file error, also when ``next()`` gets the claim before the
    read's way out runs the close (C5; review K1 on #2012)."""
    with case() as reader:  # type: ignore[attr-defined]
        passes = reader.stream_members()
        stream = _first_stream(passes)
        entered, release = _hold_read(stream)
        moved = threading.Event()
        real_after_release = stream._after_release  # type: ignore[attr-defined]

        readers: list[threading.Thread] = []

        def after_the_mover(*args: object, **kwargs: object) -> object:
            # The read's way out waits: the mover takes the claim first and closes
            # the stream itself.
            if threading.current_thread() in readers:
                assert moved.wait(TIMEOUT)
            return real_after_release(*args, **kwargs)

        stream._after_release = after_the_mover  # type: ignore[attr-defined]
        thread = threading.Thread(target=lambda: stream.read(4))  # type: ignore[attr-defined]
        readers.append(thread)
        thread.start()
        assert entered.wait(TIMEOUT)
        stream.close()  # type: ignore[attr-defined]  # handed to the read
        assert stream.closed  # type: ignore[attr-defined]
        mover_out: list[object] = []

        def move() -> None:
            try:
                mover_out.append(next(passes))
            finally:
                moved.set()

        mover = threading.Thread(target=move)
        mover.start()
        mover.join(0.2)
        assert mover.is_alive(), "next() did not wait for the close under way"
        release.set()
        thread.join(TIMEOUT)
        mover.join(TIMEOUT)
        assert not mover.is_alive()
        assert len(mover_out) == 1 and isinstance(mover_out[0], tuple)
        with pytest.raises(ValueError, match="closed file"):
            stream.read(1)  # type: ignore[attr-defined]
