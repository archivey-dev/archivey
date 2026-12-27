"""``readline()`` and iteration on a member stream: lines read in steps, not bytes.

The stream reads ahead of the line it returns, so most tests hold every other call to
what an ``io.BytesIO`` of the same bytes gives, whatever ``readline`` read before it.
"""

from __future__ import annotations

import gzip
import io
import itertools
import random
import tarfile
import zipfile
from collections.abc import Callable

import pytest

from archivey import ArchiveyConfig, ArchiveyUsageError, open_archive, open_stream
from archivey.config import PartialDataRecovery
from archivey.exceptions import CorruptionError
from archivey.internal.streams import archive_stream
from archivey.types import Verification

_STEP = archive_stream._LINE_STEP
_TEXT = b"".join(
    b"%d %s\n" % (i, b"x" * n)
    for i, n in enumerate([0, 5, 70, _STEP - 90, _STEP, 1, 3 * _STEP, 0, 40] * 3)
)
_CONTENTS = {
    "lines": _TEXT,
    "no last newline": _TEXT + b"the end",
    "blank lines": b"\n" * (_STEP + 3),
    "no newline": b"z" * (2 * _STEP + 1),
    "one step": b"a" * (_STEP - 1) + b"\n",
    "empty": b"",
}


def _verify(stream: io.IOBase) -> object:
    """``verify()``, which a plain file does not have."""
    return getattr(stream, "verify", bool)()


def _archive(kind: str, data: bytes) -> io.BytesIO:
    buf = io.BytesIO()
    if kind == "tar":
        with tarfile.open(fileobj=buf, mode="w") as tf:
            info = tarfile.TarInfo("a.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    else:
        method = zipfile.ZIP_STORED if kind == "stored" else zipfile.ZIP_DEFLATED
        with zipfile.ZipFile(buf, "w", method) as zf:
            zf.writestr("a.txt", data)
    buf.seek(0)
    return buf


@pytest.mark.parametrize("content", list(_CONTENTS))
@pytest.mark.parametrize("kind", ["deflated", "stored", "tar"])
def test_lines_are_those_of_the_file(kind: str, content: str) -> None:
    data = _CONTENTS[content]
    lines = io.BytesIO(data).readlines()
    with open_archive(_archive(kind, data)) as ar:
        with ar.open("a.txt") as stream:
            assert list(stream) == lines
            assert stream.readline() == b""
            assert stream.tell() == len(data)
        with ar.open("a.txt") as stream:
            assert stream.readlines() == lines
        for _, stream in ar.stream_members():
            assert stream is not None
            assert list(stream) == lines
            if kind != "tar":
                assert stream.verified == Verification.CHECKSUM


@pytest.mark.parametrize("seekable", [False, True])
@pytest.mark.parametrize("kind", ["deflated", "stored", "tar"])
def test_any_mix_of_calls_reads_as_a_file_does(kind: str, seekable: bool) -> None:
    source = _archive(kind, _TEXT)
    with open_archive(source, seekable_members=seekable) as ar:
        for seed in range(40):
            draw = random.Random(seed)
            plain = io.BytesIO(_TEXT)
            with ar.open("a.txt") as stream:
                for _ in range(60):
                    n = draw.choice([0, 1, 7, 200, _STEP, 2 * _STEP])
                    calls: list[Callable[[io.IOBase], object]] = [
                        lambda s: s.readline(),
                        lambda s: s.readline(),
                        lambda s, n=n: s.readline(n),
                        lambda s, n=n: s.read(n),  # type: ignore[attr-defined]
                        lambda s, n=n: s.readinto(bytearray(n)),  # type: ignore[attr-defined]
                    ]
                    if seekable:
                        to = draw.randrange(len(_TEXT) + 10)
                        by = draw.randrange(-300, 300)
                        by = max(by, -plain.tell())
                        calls += [
                            lambda s, to=to: s.seek(to),
                            lambda s, by=by: s.seek(by, io.SEEK_CUR),
                            lambda s, n=n: s.seek(-min(n, 9), io.SEEK_END),
                            _verify,
                        ]
                    call = draw.choice(calls)
                    got = call(stream)
                    if call is not _verify:
                        assert got == call(plain)
                    assert stream.tell() == plain.tell()
                assert stream.read() == plain.read()


def test_a_size_is_checked_before_anything_is_read() -> None:
    with (
        open_archive(_archive("stored", b"one\ntwo\n")) as ar,
        ar.open("a.txt") as stream,
    ):
        with pytest.raises(TypeError):
            stream.readline(1.5)  # type: ignore[arg-type]
        with pytest.raises(OverflowError):
            stream.readline(2**70)
        assert stream.readline(None) == b"one\n"
        assert stream.readline(-5) == b"two\n"


def test_a_closed_stream_returns_no_line_it_read_ahead() -> None:
    with open_archive(_archive("stored", b"one\ntwo\n")) as ar:
        stream = ar.open("a.txt")
        assert stream.readline() == b"one\n"
        stream.close()
        for call in (stream.readline, stream.read, stream.tell):
            with pytest.raises(ValueError, match="closed"):
                call()
    plain = open_stream(io.BytesIO(gzip.compress(b"one\ntwo\n")))
    assert plain.readline() == b"one\n"
    plain.close()
    with pytest.raises(ValueError, match="closed"):
        plain.readline()


def _damaged(data: bytes) -> io.BytesIO:
    """A stored member with one byte changed near its end: only the CRC-32 fails."""
    raw = bytearray(_archive("stored", data).getvalue())
    at = raw.index(data) + len(data) - 3
    raw[at] ^= 1
    return io.BytesIO(bytes(raw))


def test_a_failed_checksum_withholds_the_last_step() -> None:
    line = b"y" * 99 + b"\n"
    data = line * 200
    with open_archive(_damaged(data)) as ar, ar.open("a.txt") as stream:
        got = []
        with pytest.raises(CorruptionError):
            while True:
                got.append(stream.readline())
        whole_steps = len(data) // _STEP * _STEP
        assert got == [line] * (whole_steps // 100)
        assert stream.tell() == len(b"".join(got))
        for call in (stream.readline, stream.read):
            with pytest.raises(CorruptionError):
                call()


def test_all_the_lines_of_a_damaged_file_come_before_the_error() -> None:
    config = ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)
    line = b"y" * 99 + b"\n"
    data = line * 200
    with open_archive(_damaged(data), config=config) as ar:
        for calls in (["readline"], ["readline", "read"]):
            with ar.open("a.txt") as stream:
                got: list[bytes] = []
                with pytest.raises(CorruptionError):
                    for call in itertools.cycle(calls):
                        got.append(getattr(stream, call)())
                        assert got[-1]
                assert len(b"".join(got)) == len(data)
                assert b"".join(got)[:-10] == data[:-10]
                assert stream.tell() == len(data)


def test_the_position_counts_a_last_line_returned_before_the_error() -> None:
    """The last step takes the unfinished line before it meets the failed checksum."""
    config = ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)
    data = (b"y" * 99 + b"\n") * 200 + b"no newline here" * 40
    with (
        open_archive(_damaged(data), config=config) as ar,
        ar.open("a.txt") as stream,
    ):
        got = b""
        with pytest.raises(CorruptionError):
            while True:
                got += stream.readline()
        assert len(got) == len(data)
        assert stream.tell() == len(data)


def test_read_ahead_gives_the_bytes_readline_read_ahead_first() -> None:
    lines = b"".join(b"line %d\n" % i for i in range(5000))
    with open_stream(io.BytesIO(gzip.compress(lines))) as stream:
        assert stream.readline() == b"line 0\n"
        out = stream.read_ahead(1, 20)
        assert out and lines[7:].startswith(out)
        assert stream.read() == lines[7 + len(out) :]


def test_a_seek_in_place_after_an_error_reaches_the_decoder() -> None:
    """A decoder that an error left spent starts again on a seek, so bytes kept from
    before the error must not answer the seek alone."""

    class Inner(io.BytesIO):
        spent = False

        def read(self, size: int | None = -1, /) -> bytes:
            if self.tell() >= 2 * _STEP and not seeks:
                self.spent = True
            if self.spent:
                raise OSError("spent")
            return super().read(size)

        def seek(self, offset: int, whence: int = 0, /) -> int:
            seeks.append(offset)
            self.spent = False
            return super().seek(offset, whence)

    seeks: list[int] = []
    data = b"first\n" + b"z" * (4 * _STEP)
    stream = archive_stream.ArchiveStreamImpl(
        lambda: Inner(data), translate=lambda _: None, seekable=True
    )
    assert stream.readline() == b"first\n"
    with pytest.raises(OSError, match="spent"):
        stream.readline()
    assert stream.seek(0, io.SEEK_CUR) == 6
    assert seeks
    assert stream.read() == data[6:]


def test_a_source_error_loses_no_line_already_read() -> None:
    """The start of a line, read before the source failed once, is still there when the
    caller asks again."""
    fail: list[bool] = []

    class Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if fail and self.tell() > 2 * _STEP:
                fail.clear()
                raise OSError("once")
            return super().read(size)

    data = random.Random(4).randbytes(200_000).replace(b"\n", b" ")
    data = b"first\n" + data + b"\nlast"
    with open_archive(Source(_archive("tar", data).getvalue())) as ar:
        ar.members()
        with ar.open("a.txt") as stream:
            assert stream.readline() == b"first\n"
            fail.append(True)
            with pytest.raises(OSError, match="once"):
                stream.readline()
            assert stream.tell() == 6
            assert b"first\n" + stream.readline() + stream.readline() == data


def test_no_byte_waits_in_a_stream_that_verify_consumed() -> None:
    """``verify()`` that a source error cuts short consumes a forward-only stream too,
    so the bytes it had taken answer no later read."""
    fail: list[bool] = []

    class Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if fail and self.tell() > _STEP:
                fail.clear()
                raise OSError("once")
            return super().read(size)

    data = b"first\n" + random.Random(4).randbytes(200_000)
    with open_archive(Source(_archive("tar", data).getvalue())) as ar:
        ar.members()
        with ar.open("a.txt") as stream:
            assert stream.readline() == b"first\n"
            fail.append(True)
            with pytest.raises(OSError, match="once"):
                stream.verify()
            for call in (
                lambda: stream.read(10),
                stream.readline,
                lambda: stream.read(0),
                stream.read,
            ):
                with pytest.raises(ArchiveyUsageError, match="verify"):
                    call()


def test_a_line_costs_a_read_a_step(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int | None] = []
    real = archive_stream.ArchiveStreamImpl._read

    def spy(self: archive_stream.ArchiveStreamImpl, n: int | None) -> bytes:
        reads.append(n)
        return real(self, n)

    monkeypatch.setattr(archive_stream.ArchiveStreamImpl, "_read", spy)
    data = b"a line of text\n" * 10_000
    with open_archive(_archive("deflated", data)) as ar, ar.open("a.txt") as stream:
        assert len(list(stream)) == 10_000
    assert len(reads) <= len(data) // _STEP + 3
