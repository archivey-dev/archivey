"""Members of an archive read inside another (``ReaderContext.open_nested``) opened out
of order: a jump back into the inner archive a walk is inside starts no new walk. The
outer archive is the BOXES format of ``test_format_api_nested.py``. The packages whose
formats hold other archives test the same rules for theirs."""

from __future__ import annotations

import io
import random
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from archivey import open_archive
from archivey.exceptions import PluginError, TruncatedError
from archivey.formats import ForwardStream, MemberSpan, WatchedTake
from tests.nested_samples import FILES, jump_reads, shuffled
from tests.streams_util import NonSeekableBytesIO
from tests.test_format_api_nested import (
    BoxesHandler,
    BoxesReader,
    _boxes,
    _tar as _box_tar,
    boxes,  # noqa: F401 -- a fixture
)

_FORMAT = BoxesHandler.format


def _two_boxes() -> bytes:
    """The files in two boxes, a plain tar and a tar.xz, as ``0/`` and ``1/``."""
    files = list(FILES.items())
    return _boxes((b"T", _box_tar(files)), (b"X", _box_tar(files, xz=True)))


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One entry per walk a BOXES reader starts."""
    started: list[str] = []
    original = BoxesReader.walk

    def walk(self: Any, stream: ForwardStream) -> Iterator[MemberSpan]:
        started.append(type(self).__name__)
        return original(self, stream)

    monkeypatch.setattr(BoxesReader, "walk", walk)
    return started


@pytest.mark.usefixtures("boxes")
def test_members_read_out_of_order_share_a_walk_per_inner_archive(
    walks: list[str],
) -> None:
    names = [f"{box}/{name}" for box in (0, 1) for name in FILES]
    with open_archive(io.BytesIO(_two_boxes()), format=_FORMAT) as reader:
        reader.members()
        for name in shuffled(names, 1):
            assert reader.read(name) == FILES[name[2:]], name
    # The listing's, and at most one kept in each box after the one that crossed them.
    assert len(walks) <= 4


@pytest.mark.usefixtures("boxes")
@pytest.mark.parametrize("xz", [False, True], ids=["tar", "tar.xz"])
@pytest.mark.usefixtures("tar_keeps_nothing")
def test_a_jump_back_reads_no_more_than_in_the_tar_alone(xz: bool) -> None:
    tar = _box_tar(list(FILES.items()), xz=xz)
    inside = jump_reads(_boxes((b"X" if xz else b"T", tar)), "0/", format=_FORMAT)
    assert inside == jump_reads(tar)


@pytest.mark.usefixtures("boxes")
def test_streams_open_at_once_each_have_a_walk() -> None:
    names = [f"{box}/{name}" for box in (0, 1) for name in FILES]
    with open_archive(
        io.BytesIO(_two_boxes()), format=_FORMAT, concurrent_operations=True
    ) as reader:
        reader.members()
        wrong: list[str] = []

        def read(seed: int) -> None:
            for name in shuffled(names, seed)[:25]:
                with reader.open(name) as stream:
                    got = stream.read(1000) + stream.read()
                if got != FILES[name[2:]]:
                    wrong.append(name)

        threads = [threading.Thread(target=read, args=(seed,)) for seed in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert wrong == []


@pytest.mark.usefixtures("boxes")
def test_a_reader_that_leaves_an_inner_archive_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk closed the inner reader after two members: an open behind it walks
    again, and never reads through the closed one."""
    monkeypatch.setattr(BoxesReader, "first_two_only", True)
    data = _boxes(
        (b"T", _box_tar([("a", b"a"), ("b", b"b"), ("c", b"c")])),
        (b"X", _box_tar([("x", b"x"), ("y", b"y"), ("z", b"z")], xz=True)),
    )
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        assert [m.name for m in reader.members()] == ["0/a", "0/b", "1/x", "1/y"]
        for name in ("1/y", "0/b", "0/a", "1/x", "0/a", "1/y", "1/x", "0/b"):
            assert reader.read(name) == name[-1:].encode()


@pytest.mark.usefixtures("boxes")
def test_a_walk_that_lists_other_members_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member the second walk passed under another name is not handed out as the
    listed one: the open walks again and refuses it, as a walk forward does."""
    names: list[str] = []

    def rename(box: int, place: int, name: str) -> str:
        names.append(name)
        return f"{len(names)}" if place == 0 else name

    monkeypatch.setattr(BoxesReader, "rename", staticmethod(rename))
    data = _boxes((b"T", _box_tar([("a", b"a"), ("b", b"b"), ("c", b"c")])))
    with open_archive(io.BytesIO(data), format=BoxesHandler.format) as reader:
        members = reader.members()
        assert reader.read(members[2]) == b"c"
        assert reader.read(members[1]) == b"b"
        with pytest.raises(PluginError, match="when walked again"):
            reader.read(members[0])


# A range the reader follows as the inner reader reads it ---------------------------


def _forward(data: bytes) -> ForwardStream:
    """A walk's stream over ``data``, as the adapter builds it for a file."""
    source = io.BytesIO(data)

    def skip(offset: int, n: int) -> None:
        source.seek(offset + n)

    def view(offset: int, n: int) -> tuple[io.BytesIO, int] | None:
        held = data[offset : offset + n]
        return (io.BytesIO(held), len(held)) if held or not n else None

    forward = ForwardStream(source.read, skip)
    forward._view_fn = view
    forward._seek_fn = source.seek
    return forward


def test_a_watched_take_shows_each_byte_once_and_in_order() -> None:
    data = bytes(range(256)) * 40
    rng = random.Random(6)
    for _ in range(200):
        forward = _forward(data)
        header = rng.randrange(1, 3000)
        forward.read(header)
        unread = rng.randrange(header)
        start = header - unread
        size = rng.randrange(0, len(data) - start)
        seen: list[bytes] = []
        watched = forward.take_watched(size, seen.append, unread=unread)
        assert watched is not None
        view = watched.stream
        for _ in range(rng.randrange(6)):
            if rng.random() < 0.5:
                view.seek(rng.randrange(size + 1))
            view.read(rng.randrange(size + 1))
        view.close()
        watched.finish()
        assert b"".join(seen) == data[start : start + size]
        assert forward.read(5) == data[start + size : start + size + 5]


def test_a_watched_take_needs_bytes_it_can_read_again() -> None:
    forward = _forward(b"x" * 100)
    forward.read(100)
    assert forward.take_watched(1, lambda _: None) is None
    assert forward.offset == 100
    pipe = ForwardStream(io.BytesIO(b"x" * 100).read, lambda offset, n: None)
    assert pipe.take_watched(10, lambda _: None) is None


def test_a_watched_take_the_archive_ends_inside_holds_the_bytes_there_are() -> None:
    forward = _forward(b"head" + b"x" * 96)
    forward.read(4)
    seen: list[bytes] = []
    watched = forward.take_watched(100, seen.append)
    assert watched is not None
    assert watched.stream.read() == b"x" * 96
    with pytest.raises(TruncatedError, match="ends 4 bytes before offset 104"):
        watched.finish()
    assert b"".join(seen) == b"x" * 96


def test_a_stream_over_a_watched_take_reads_while_the_take_is_there() -> None:
    forward = _forward(b"HELLO, WORLD" + b"next")
    watched = forward.take_watched(12, lambda _: None)
    assert watched is not None
    decoded = io.BytesIO(b"hello, world")
    over = watched.over(decoded, lambda: None)
    assert over.seekable()
    assert over.read(5) == b"hello"
    over.seek(7)
    assert over.read() == b"world"
    # The reader that built it reads it to its end after the inner reader closed its.
    over.close()
    assert not decoded.closed and not watched.stream.closed

    over = watched.over(decoded, lambda: None)
    forward.read(1)
    with pytest.raises(PluginError, match="moved past its bytes"):
        over.read(1)


def test_a_stream_over_a_watched_take_has_to_seek() -> None:
    watched = _forward(b"x" * 10).take_watched(10, lambda _: None)
    assert watched is not None
    with pytest.raises(PluginError, match="can seek"):
        watched.over(NonSeekableBytesIO(b"x" * 10), lambda: None)


def test_only_a_watched_take_archivey_made_has_a_stream_over_it() -> None:
    made = WatchedTake(io.BytesIO(b"abc"), lambda: None)
    with pytest.raises(PluginError, match="take_watched"):
        made.over(io.BytesIO(b"abc"), lambda: None)
