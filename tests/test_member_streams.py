"""Declared member-stream capabilities: gate, seekability, usage errors."""

from __future__ import annotations

import gc
import io
import weakref
from pathlib import Path

import pytest

from archivey import (
    ArchiveyError,
    ArchiveyUsageError,
    open_archive,
)
from tests.conftest import CPYTHON
from tests.extract_util import open_and_extract

pytestmark = pytest.mark.concurrent_reader


def _two_file_dir(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_bytes(b"aaa")
    (tmp_path / "b.txt").write_bytes(b"bbb")
    return tmp_path


def test_second_overlapping_open_raises_usage_error(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with open_archive(root) as reader:
        s1 = reader.open("a.txt")
        with pytest.raises(
            ArchiveyUsageError, match="concurrent_operations=True"
        ) as ei:
            reader.open("b.txt")
        # Breadcrumb points at this test file.
        assert "test_member_streams.py" in str(ei.value)
        assert s1.read() == b"aaa"
        s1.close()
        # After close, another open is fine.
        with reader.open("b.txt") as s2:
            assert s2.read() == b"bbb"


def test_refused_open_does_not_call_open_member(tmp_path: Path) -> None:
    """The single-live-stream gate must fire before ``_open_member``, not after.

    A spawn-then-close (or spawn-then-GC) implementation still raises
    ``ArchiveyUsageError`` but has already built the second stream. Counting
    ``_open_member`` is the format-agnostic discriminator.
    """
    root = _two_file_dir(tmp_path)
    with open_archive(root) as reader:
        opens = 0
        original = reader._open_member

        def counting_open_member(member):
            nonlocal opens
            opens += 1
            return original(member)

        reader._open_member = counting_open_member  # type: ignore[method-assign]
        s1 = reader.open("a.txt")
        assert opens == 1
        with pytest.raises(ArchiveyUsageError):
            reader.open("b.txt")
        assert opens == 1
        s1.close()
        with reader.open("b.txt") as s2:
            assert s2.read() == b"bbb"
        assert opens == 2


def test_failed_open_releases_reservation_and_still_tears_down(tmp_path: Path) -> None:
    """A failing ``_open_member`` must not permanently consume the single-stream slot.

    The reservation taken before open is released on failure so the next ``open()``
    succeeds, and ``close()`` still runs archive teardown (a leaked reservation
    would pin the source lease forever).
    """
    root = _two_file_dir(tmp_path)
    reader = open_archive(root)
    teardown = False
    original_close_archive = reader._close_archive

    def tracking_close_archive() -> None:
        nonlocal teardown
        teardown = True
        original_close_archive()

    reader._close_archive = tracking_close_archive  # type: ignore[method-assign]
    original_open_member = reader._open_member

    def boom(_member: object) -> object:
        raise RuntimeError("synthetic open failure")

    reader._open_member = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="synthetic open failure"):
        reader.open("a.txt")
    reader._open_member = original_open_member  # type: ignore[method-assign]
    with reader.open("a.txt") as stream:
        assert stream.read() == b"aaa"
    reader.close()
    assert teardown is True


def test_usage_error_is_not_archivey_error(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with open_archive(root) as reader:
        s1 = reader.open("a.txt")
        try:
            try:
                reader.open("b.txt")
            except ArchiveyError:
                pytest.fail("ArchiveyUsageError must not be an ArchiveyError")
            except ArchiveyUsageError:
                pass
        finally:
            s1.close()
    assert not issubclass(ArchiveyUsageError, ArchiveyError)


def test_concurrent_flag_allows_overlapping_opens(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with open_archive(root, concurrent_operations=True) as reader:
        s1 = reader.open("a.txt")
        s2 = reader.open("b.txt")
        assert s1.read() == b"aaa"
        assert s2.read() == b"bbb"
        s1.close()
        s2.close()


def test_default_streams_are_not_seekable(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with open_archive(root) as reader, reader.open("a.txt") as s:
        assert s.seekable() is False
        with pytest.raises(io.UnsupportedOperation):
            s.seek(0)
        assert s.tell() == 0
        assert s.read() == b"aaa"


def test_seekable_flag_restores_positioning(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with open_archive(root, seekable_members=True) as reader, reader.open("a.txt") as s:
        assert s.seekable() is True
        assert s.read(1) == b"a"
        s.seek(0)
        assert s.read() == b"aaa"


def test_member_streams_kwarg_is_gone(tmp_path: Path) -> None:
    """The flag-enum parameter was removed, not deprecated — passing it must fail.

    Python rejects unknown kwargs on its own; this locks the removal so a well-meant
    "accept both spellings" patch has to delete a test rather than slip through.
    """
    root = _two_file_dir(tmp_path)
    with pytest.raises(TypeError, match="member_streams"):
        open_archive(root, member_streams="anything")  # type: ignore[call-arg]


def test_concurrent_members_kwarg_is_gone(tmp_path: Path) -> None:
    """``concurrent_members`` became ``concurrent_operations`` with no alias.

    Same lock as above: accepting the old spelling again has to delete this test.
    """
    root = _two_file_dir(tmp_path)
    with pytest.raises(TypeError, match="concurrent_members"):
        open_archive(root, concurrent_members=True)  # type: ignore[call-arg]


def test_streaming_plus_concurrent_rejected(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    with pytest.raises(ArchiveyUsageError, match="streaming=True"):
        open_archive(root, streaming=True, concurrent_operations=True)


def test_extract_needs_no_capability(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    root = _two_file_dir(tmp_path / "src")
    dest = tmp_path / "out"
    dest.mkdir()
    report = open_and_extract(root, dest)
    assert (dest / "a.txt").read_bytes() == b"aaa"
    assert report.results


def test_wrong_reader_member_is_usage_error(tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "f.txt").write_bytes(b"a")
    (b / "f.txt").write_bytes(b"b")
    with open_archive(a) as ra, open_archive(b) as rb:
        member_a = ra.get("f.txt")
        assert member_a is not None
        with pytest.raises(ArchiveyUsageError, match="does not belong"):
            rb.open(member_a)


def test_post_close_reader_ops_are_usage_errors(tmp_path: Path) -> None:
    root = _two_file_dir(tmp_path)
    reader = open_archive(root)
    stream = reader.open("a.txt")
    reader.close()
    with pytest.raises(ArchiveyUsageError, match="closed"):
        reader.open("b.txt")
    # The reader's close took the stream with it.
    assert stream.closed
    stream.close()  # idempotent


def test_dropped_stream_is_garbage_collected(tmp_path: Path) -> None:
    """A stream the caller never closed is collectable once the reader closes it."""
    root = _two_file_dir(tmp_path)
    reader = open_archive(root)
    stream = reader.open("a.txt")
    ref = weakref.ref(stream)

    reader.close()
    del stream
    for _ in range(3):
        gc.collect()

    assert ref() is None, "an unclosed member stream is still reachable after gc"


def test_dropped_stream_is_collected_without_reader_close(tmp_path: Path) -> None:
    """An abandoned reader's unclosed stream must still become collectable.

    Nothing the reader keeps for an open stream may hold it strongly: not the record
    that ``close()`` closes forgotten streams from, and not the stream's own close
    hook. Either would keep the stream and its file descriptor alive. Closing the
    reader closes the stream and hides such a reference, so the reader here is dropped
    rather than closed.
    """
    root = _two_file_dir(tmp_path)
    reader = open_archive(root)
    stream = reader.open("a.txt")
    ref = weakref.ref(stream)

    del stream, reader
    for _ in range(3):
        gc.collect()

    assert ref() is None


@pytest.mark.parametrize(
    "cycle",
    [
        pytest.param(
            False,
            id="refcount",
            marks=pytest.mark.skipif(
                not CPYTHON,
                reason="PyPy frees an unreferenced object only at its next collection",
            ),
        ),
        pytest.param(True, id="cycle"),
    ],
)
@pytest.mark.parametrize("fmt", ["dir", "zip"])
def test_dropped_stream_releases_its_lease(
    tmp_path: Path, fmt: str, cycle: bool
) -> None:
    """A stream dropped without ``close()`` gives its slot back when it is collected.

    The interpreter closes a collected stream (``IOBase.__del__``), and that close
    releases the lease: a reader without ``concurrent_operations`` then opens the
    next member, and its own close tears the archive down. ``cycle`` drops the stream
    in a reference cycle, so only the cyclic collector reclaims it.
    """
    from archivey.internal.reader_state import LifecycleState

    if fmt == "dir":
        root = _two_file_dir(tmp_path)
    else:
        import zipfile

        root = tmp_path / "a.zip"
        with zipfile.ZipFile(root, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("a.txt", b"aaa")
            zf.writestr("b.txt", b"bbb")
    reader = open_archive(root)
    stream = reader.open("a.txt")
    assert stream.read() == b"aaa"
    ref = weakref.ref(stream)
    if cycle:
        stream.self_reference = stream  # type: ignore[attr-defined]
    del stream
    if cycle:
        assert ref() is not None
        gc.collect()
    assert ref() is None

    with reader.open("b.txt") as second:
        assert second.read() == b"bbb"
    reader.close()
    assert reader._state.lifecycle is LifecycleState.TEARDOWN_COMPLETE


def test_reader_close_closes_streams_in_open_order(tmp_path: Path) -> None:
    """Close order is part of the contract, so the registry has to preserve it.

    A ``WeakSet`` would not: its iteration order is unrelated to insertion. The
    registry is a counter-keyed weak mapping instead, so dict insertion order carries
    the promise the spec makes.
    """
    root = tmp_path
    names = [f"m{i}.txt" for i in range(6)]
    for name in names:
        (root / name).write_bytes(name.encode())

    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    closed_order: list[int] = []
    # The reader's shutdown closes each stream through the owned path.
    real_close = ArchiveStreamImpl._close_owned

    def recording_close(self: ArchiveStreamImpl) -> None:
        closed_order.append(id(self))
        real_close(self)

    reader = open_archive(root, concurrent_operations=True)
    try:
        streams = [reader.open(name) for name in names]
        opened_order = [id(s) for s in streams]
        ArchiveStreamImpl._close_owned = recording_close  # type: ignore[method-assign]
        reader.close()
    finally:
        ArchiveStreamImpl._close_owned = real_close  # type: ignore[method-assign]

    ours = [sid for sid in closed_order if sid in set(opened_order)]
    assert ours == opened_order


# --- S79 Codex sweep (hub #1967): member stream edges ---------------------------


def _zip_with_bad_crc(payload: bytes = b"unique payload", flip: int = 1) -> io.BytesIO:
    import zipfile

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as writer:
        writer.writestr("x", payload)
    with data.getbuffer() as buffer:
        buffer[data.getvalue().index(payload)] ^= flip
    data.seek(0)
    return data


def test_a_second_forward_verify_raises_the_missing_password_again() -> None:
    """S79-C1: a forward-only verify that failed on a missing password fails the same
    way when asked again, instead of answering NONE."""
    from archivey import EncryptionError, open_archive
    from tests.zipcrypto import build_zipcrypto_zip

    data = build_zipcrypto_zip(b"right", b"x", b"data")
    with open_archive(io.BytesIO(data)) as reader:
        streams = reader.stream_members()
        try:
            _, stream = next(streams)
            with pytest.raises(EncryptionError) as first:
                stream.verify()
            with pytest.raises(EncryptionError) as second:
                stream.verify()
            assert second.value is not first.value
            assert second.value.args == first.value.args
        finally:
            streams.close()


def test_a_second_forward_verify_names_an_interrupted_first_verify() -> None:
    """S79-C1 (review K1): a forward-only verify interrupted by a BaseException (Ctrl-C
    at the password prompt) does not answer NONE when asked again: it raises
    ArchiveyUsageError naming the interruption, as read() on the same stream does."""
    from archivey import ArchiveyUsageError, open_archive
    from tests.zipcrypto import build_zipcrypto_zip

    def interrupted(_request: object) -> str:
        raise KeyboardInterrupt

    data = build_zipcrypto_zip(b"right", b"x", b"data")
    with open_archive(io.BytesIO(data), password=interrupted) as reader:
        streams = reader.stream_members()
        try:
            _, stream = next(streams)
            with pytest.raises(KeyboardInterrupt):
                stream.verify()
            with pytest.raises(ArchiveyUsageError, match="KeyboardInterrupt") as first:
                stream.verify()
            with pytest.raises(ArchiveyUsageError, match="KeyboardInterrupt") as second:
                stream.verify()
            assert second.value is not first.value
        finally:
            streams.close()


def test_read_zero_after_a_consuming_verify_still_refuses() -> None:
    """S79-C2 (review K3): the read(0) no-op does not skip the refusal of a stream
    that a forward-only verify() consumed."""
    from archivey import ArchiveyUsageError, open_archive

    data = io.BytesIO()
    import tarfile

    with tarfile.open(fileobj=data, mode="w") as writer:
        info = tarfile.TarInfo("x")
        info.size = len(b"payload")
        writer.addfile(info, io.BytesIO(b"payload"))
    data.seek(0)
    with open_archive(data, pipe=True) as reader:
        streams = reader.stream_members()
        try:
            _, stream = next(streams)
            stream.verify()
            with pytest.raises(ArchiveyUsageError):
                stream.read(0)
            with pytest.raises(ArchiveyUsageError):
                stream.readinto(bytearray())
        finally:
            streams.close()


def test_read_zero_does_not_open_an_encrypted_member() -> None:
    """S79-C2: read(0) and an empty readinto are no-ops: no lazy open, no password."""
    from archivey import EncryptionError, open_archive
    from tests.zipcrypto import build_zipcrypto_zip

    data = build_zipcrypto_zip(b"right", b"x", b"data")
    with open_archive(io.BytesIO(data)) as reader:
        streams = reader.stream_members()
        try:
            _, stream = next(streams)
            assert stream.read(0) == b""
            assert stream.readinto(bytearray()) == 0
            with pytest.raises(EncryptionError):
                stream.read(1)
        finally:
            streams.close()


def test_read_zero_leaves_a_kept_crc_for_the_next_read_that_asks_for_bytes() -> None:
    """S79-C2: after a CRC verdict, read(0) is still a no-op; the next read that
    asks for bytes raises the verdict again."""
    from archivey import CorruptionError, open_archive

    with open_archive(_zip_with_bad_crc()) as reader, reader.open("x") as stream:
        with pytest.raises(CorruptionError) as first:
            stream.read()
        assert stream.read(0) == b""
        assert stream.readinto(bytearray()) == 0
        with pytest.raises(CorruptionError) as second:
            stream.read(1)
        assert second.value is not first.value


def test_readall_returns_the_failed_chunk_like_read_at_partial_data_all() -> None:
    """S79-C3: at PartialDataRecovery.ALL, readall() returns the bytes read() would,
    and the CRC verdict comes from the next read."""
    from archivey import ArchiveyConfig, CorruptionError, open_archive
    from archivey.config import PartialDataRecovery

    data = _zip_with_bad_crc(flip=ord("u") ^ ord("U"))
    config = ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)
    with open_archive(data, config=config) as reader, reader.open("x") as stream:
        assert stream.readall() == b"Unique payload"
        with pytest.raises(CorruptionError):
            stream.read(1)


def test_a_source_callback_error_keeps_no_member_context() -> None:
    """S79-C10: an error ``on_source_read`` raises is the caller's own: the member
    stream raises it as itself, without stamping the member name or format."""
    import zipfile

    from archivey import CorruptionError, open_archive

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as writer:
        writer.writestr("x", b"sample text")
    data.seek(0)
    armed = False
    fault = CorruptionError("callback stopped")

    def on_source_read(_event: object) -> None:
        if armed:
            raise fault

    with (
        open_archive(
            data,
            seekable_members=True,
            on_source_read=on_source_read,
            source_read_step=0,
        ) as reader,
        reader.open("x") as stream,
    ):
        armed = True
        with pytest.raises(CorruptionError) as caught:
            stream.read(1)
        assert caught.value is fault
        assert fault.member_name is None
        assert fault.source_format is None
