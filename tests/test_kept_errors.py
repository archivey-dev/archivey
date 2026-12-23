"""A stream that keeps an error and raises it again frees itself without the garbage
collector: no raise ties the stream to a traceback that holds the stream."""

from __future__ import annotations

import contextlib
import gc
import gzip
import io
import os
import tarfile
import traceback
import weakref
import zipfile
import zlib
from collections.abc import Callable, Iterator

import pytest

from archivey import open_archive
from archivey.exceptions import CorruptionError, TruncatedError
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.kept_errors import (
    EarlierRaise,
    KeptError,
    copy_to_raise,
    without_frames,
)
from archivey.reader import ArchiveReader
from tests.conftest import CPYTHON
from tests.test_decompressor_stream_read import _FailsOnFeed


@pytest.fixture
def no_gc() -> Iterator[None]:
    if not CPYTHON:
        # PyPy has no reference counting: nothing is freed until its collector runs.
        pytest.skip("only reference counting frees an object without the collector")
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        gc.enable()


def test_a_raise_again_shows_both_raises_and_keeps_the_type() -> None:
    def first() -> None:
        raise OSError(5, "boom")

    with pytest.raises(OSError) as caught:
        first()
    kept = KeptError.of(caught.value)
    with pytest.raises(OSError) as again:
        kept.raise_again()
    assert again.value is not caught.value
    assert again.value.args == caught.value.args
    assert isinstance(again.value.__cause__, EarlierRaise)
    text = "".join(traceback.format_exception(again.value))
    assert "in first" in text  # the first raise, as text
    assert "in raise_again" in text  # and the raise the caller caught


def test_a_spent_decompressor_stream_is_freed_without_the_collector(
    no_gc: None,
) -> None:
    stream = DecompressorStream(
        io.BytesIO(os.urandom(1000)), make_decoder=lambda point, inner: _FailsOnFeed(2)
    )
    for _ in range(3):
        try:  # not pytest.raises, whose ExceptionInfo keeps the traceback
            while stream.read(100):
                pass
        except OSError:
            pass
        else:
            pytest.fail("the failing decoder read clean")
    alive = weakref.ref(stream)
    del stream
    assert alive() is None


def test_a_member_stream_with_a_verdict_is_freed_without_the_collector(
    no_gc: None,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", os.urandom(10_000))
    blob = bytearray(buf.getvalue())
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        blob[blob.index(sig) + off] ^= 0x01
    with open_archive(io.BytesIO(bytes(blob)), seekable_members=True) as ar:
        stream = ar.open("a.bin")
        for _ in range(3):
            try:  # not pytest.raises, whose ExceptionInfo keeps the traceback
                stream.read()
            except CorruptionError:
                pass
            else:
                pytest.fail("the damaged member read clean")
        stream.close()
        alive = weakref.ref(stream)
        del stream
        assert alive() is None


def test_a_truncated_member_stream_is_freed_without_the_collector(
    no_gc: None,
) -> None:
    """The deferred end error (a stream cut short) takes another route than a decoder
    failure: no frame on it may keep the error it raises."""
    cut = gzip.compress(os.urandom(10_000))[:-6]
    with open_archive(io.BytesIO(cut)) as ar:
        stream = ar.open(ar.members()[0])
        for _ in range(3):
            try:  # not pytest.raises, whose ExceptionInfo keeps the traceback
                stream.read()
            except TruncatedError:
                pass
            else:
                pytest.fail("the cut member read clean")
        stream.close()
        alive = weakref.ref(stream)
        del stream
        assert alive() is None


def test_a_member_stream_whose_close_fails_is_freed_without_the_collector(
    no_gc: None,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", os.urandom(10_000))

    def fail() -> None:
        raise OSError("teardown failed")

    with open_archive(io.BytesIO(buf.getvalue()), seekable_members=True) as ar:
        stream = ar.open("a.bin")
        stream.read()
        stream._on_close = fail
        try:  # not pytest.raises, whose ExceptionInfo keeps the traceback
            stream.close()
        except OSError:
            pass
        else:
            pytest.fail("the failing teardown closed clean")
        alive = weakref.ref(stream)
        del stream
        assert alive() is None


class _NotCopyable(Exception):
    def __init__(self, message: str, *, code: int) -> None:
        super().__init__(message)
        self.code = code


def test_an_error_copy_cannot_rebuild_is_raised_with_a_bounded_traceback() -> None:
    try:
        raise _NotCopyable("boom", code=1)
    except _NotCopyable as exc:
        kept = KeptError.of(exc)
    depths = []
    for _ in range(4):
        try:
            kept.raise_again()
        except _NotCopyable as again:
            depths.append(len(traceback.extract_tb(again.__traceback__)))
            assert isinstance(again.__cause__, EarlierRaise)
    assert len(set(depths)) == 1


def test_keeping_an_error_copy_cannot_rebuild_leaves_its_first_raise_whole() -> None:
    """The first raise is the one the caller reads: keeping the error must not strip
    its traceback or cause, nor the first-raise text it keeps."""

    def boundary() -> None:
        try:
            try:
                raise ValueError("the real cause")
            except ValueError as cause:
                raise _NotCopyable("boom", code=1) from cause
        except _NotCopyable as exc:
            kept.append(KeptError.of(exc))
            raise

    kept: list[KeptError] = []
    try:
        boundary()
    except _NotCopyable as out:
        assert isinstance(out.__cause__, ValueError)
        assert traceback.extract_tb(out.__traceback__)
    assert "Traceback" in kept[0].first_raise
    assert "the real cause" in kept[0].first_raise


def test_a_member_stream_whose_forward_verify_failed_is_freed_without_the_collector(
    no_gc: None,
) -> None:
    """A forward-only verify() keeps what it raised for the next verify(); an error
    the copy cannot rebuild keeps its traceback, which holds the stream. Closing the
    stream lets that go, as it does the open error and the verdict."""
    from tests.zipcrypto import build_zipcrypto_zip

    def provider(_request: object) -> str:
        raise _NotCopyable("no password here", code=1)

    data = build_zipcrypto_zip(b"right", b"x", b"data")
    with open_archive(io.BytesIO(data), password=provider) as reader:
        streams = reader.stream_members()
        try:
            _, stream = next(streams)
            try:  # not pytest.raises, whose ExceptionInfo keeps the traceback
                stream.verify()
            except _NotCopyable:
                pass
            else:
                pytest.fail("verify() with a failing provider passed")
            stream.close()
            alive = weakref.ref(stream)
            del stream
        finally:
            streams.close()
        assert alive() is None


def _tar_cut_in_its_second_member() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 900
            tar.addfile(info, io.BytesIO(name.encode() * 900))
    return out.getvalue()[: 3 * 512 + 512 + 100]


def _peeks(reader: ArchiveReader) -> None:
    assert reader.members_report_if_available() is None
    assert reader.members_report().error is not None


def _raises_the_report_error(reader: ArchiveReader) -> None:
    error = reader.members_report().error
    assert error is not None
    with contextlib.suppress(TruncatedError):
        raise error


def _lists(reader: ArchiveReader) -> None:
    with contextlib.suppress(TruncatedError):
        reader.members()


def _iterates(reader: ArchiveReader) -> None:
    with contextlib.suppress(TruncatedError):
        for _ in reader:
            pass


def _passes(reader: ArchiveReader) -> None:
    with contextlib.suppress(TruncatedError):
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read(1)


def _looks_up(reader: ArchiveReader) -> None:
    with contextlib.suppress(TruncatedError):
        reader.get("lost")


def _verifies(reader: ArchiveReader) -> None:
    assert reader.verify_all().structure_error is not None


@pytest.mark.parametrize(
    "ask",
    [
        _peeks,
        _raises_the_report_error,
        _lists,
        _iterates,
        _passes,
        _looks_up,
        _verifies,
    ],
)
def test_a_stream_dropped_beside_a_damaged_listing_blocks_no_later_open(
    ask: Callable[[ArchiveReader], None],
) -> None:
    """The reader keeps the error its listing ended on for as long as it lives. An
    error with a traceback would keep the function that listed the archive alive too,
    and with it the member stream that function never closed."""

    def first_look(reader: ArchiveReader) -> None:
        ask(reader)
        stream = reader.open("a")
        assert stream.read(1) == b"a"

    data = _tar_cut_in_its_second_member()
    with open_archive(io.BytesIO(data), format="tar") as reader:
        first_look(reader)
        assert reader.read("a") == b"a" * 900


@pytest.mark.parametrize("ask", [_lists, _iterates, _passes, _looks_up, _verifies])
@pytest.mark.parametrize("hold", ["report", "verified", "caught"])
def test_a_held_listing_error_pins_no_later_call(
    ask: Callable[[ArchiveReader], None], hold: str
) -> None:
    """The error the caller holds is not the one a later call raises, so it keeps the
    frames of no later call, nor a member stream one of them dropped."""

    def later_call(reader: ArchiveReader) -> None:
        stream = reader.open("a")
        assert stream.read(1) == b"a"
        if ask in (_passes, _verifies):
            stream.close()  # a pass refuses to start beside it
        ask(reader)

    data = _tar_cut_in_its_second_member()
    with open_archive(io.BytesIO(data), format="tar") as reader:
        held: BaseException | None = None
        if hold == "report":
            held = reader.members_report().error
        elif hold == "verified":
            held = reader.verify_all().structure_error
        else:
            try:
                reader.members()
            except TruncatedError as exc:
                held = exc
        assert held is not None
        frames = len(traceback.extract_tb(held.__traceback__))
        for _ in range(3):
            later_call(reader)
        assert len(traceback.extract_tb(held.__traceback__)) == frames
        assert reader.read("a") == b"a" * 900


def test_a_listing_error_is_dropped_with_the_caller_s_last_reference() -> None:
    """The reader keeps none of the errors it gives out, and a new one prints where the
    damage was first met."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name in ("a", "b"):
            info = tarfile.TarInfo(name)
            info.size = 200_000
            tar.addfile(info, io.BytesIO(bytes(info.size)))
    data = bytearray(gzip.compress(out.getvalue(), 0))  # stored blocks
    second_block = 10 + 5 + int.from_bytes(data[11:13], "little")
    data[second_block + 1] ^= 0xFF  # its length no longer matches the complement
    with open_archive(io.BytesIO(data)) as reader:
        report = reader.members_report()
        assert reader.members_report() is report
        with pytest.raises(CorruptionError) as caught:
            reader.members()
        message = str(report.error)
        assert type(caught.value) is type(report.error)
        assert str(caught.value) == message
        dropped = [weakref.ref(report.error), weakref.ref(caught.value)]
        del report, caught
        gc.collect()  # pytest's own references
        assert [error() for error in dropped] == [None, None]
        error = reader.members_report().error
    assert isinstance(error, CorruptionError)
    assert str(error) == message
    assert isinstance(error.__cause__, EarlierRaise)
    assert "zlib" in str(error.__cause__)


def test_a_copy_without_frames_keeps_the_causes() -> None:
    """The copy's cause is a copy of the decoder's exception, and the original keeps
    its own traceback."""
    try:
        try:
            raise zlib.error("bad block")
        except zlib.error as exc:
            raise CorruptionError("damaged") from exc
    except CorruptionError as exc:
        raised = exc
    copied = without_frames(raised)
    assert type(copied) is CorruptionError
    assert copied is not raised
    assert copied.__traceback__ is None
    assert raised.__traceback__ is not None
    cause = copied.__cause__
    assert isinstance(cause, zlib.error)
    assert cause is not raised.__cause__
    assert cause.__traceback__ is None
    assert isinstance(cause.__cause__, EarlierRaise)
    assert "bad block" in str(cause.__cause__)
    again = copy_to_raise(copied)
    assert again is not copied
    assert again.__cause__ is cause
