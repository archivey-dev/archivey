"""A ZIP member read whose source fails once, at each of its reads in turn.

The caller catches the source's own error and reads again. Whatever the layers had
taken when it came (a decrypt stage, a codec, the pass's end checks, the descriptor
search), the reads together give every byte once, the member's checks still run, and the
pass goes on to the next member (``streams/streamtools/kept.py``, DR-5a).
"""

from __future__ import annotations

import functools
import io
import random
import zipfile
import zlib
from collections.abc import Callable
from typing import Any

import pytest

from archivey import open_archive
from archivey.exceptions import ArchiveyError, CorruptionError, EncryptionError
from archivey.types import Verification
from tests.conftest import requires
from tests.zip_aes_fixture import build_aes_zip
from tests.zip_descriptors import with_data_descriptor, with_plain_member
from tests.zipcrypto import build_zipcrypto_zip

_PASSWORD = b"pw"
# Past the first 64 KiB, where a ZipCrypto password counts as confirmed. A small file
# would be read whole at open.
_CONTENT = random.Random(82).randbytes(70_000)
# How much one source read gives at most.
_STEP = 16_000


class _FailsOnce(io.RawIOBase):
    """A source that hands out at most ``step`` bytes a read, and whose read number
    ``fail_at`` (from 0) fails, taking nothing."""

    def __init__(self, data: bytes, fail_at: int | None, *, step: int) -> None:
        super().__init__()
        self._inner = io.BytesIO(data)
        self.fail_at = fail_at
        self._step = step
        self.reads = 0
        self.failed = False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._inner.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._inner.seek(offset, whence)

    def readinto(self, b: bytearray | memoryview) -> int | None:  # type: ignore[override]
        number = self.reads
        self.reads += 1
        if number == self.fail_at:
            self.failed = True
            raise OSError("transient")
        # Released here: PyPy frees a view later, and ``b`` cannot be resized until then.
        with memoryview(b) as view, view[: self._step] as head:
            return self._inner.readinto(head)


@functools.cache
def _plain(content: bytes, method: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        archive.writestr("a.bin", content)
    return out.getvalue()


@functools.cache
def _zipcrypto(content: bytes, method: int) -> bytes:
    # The check byte a reader takes from the zero DOS time under bit 3.
    return build_zipcrypto_zip(
        _PASSWORD, b"a.bin", content, compression=method, check_byte=0
    )


@functools.cache
def _sized_zipcrypto(content: bytes, method: int) -> bytes:
    return build_zipcrypto_zip(_PASSWORD, b"a.bin", content, compression=method)


def _aes(content: bytes, method: int) -> bytes:
    return build_aes_zip([(b"a.bin", content)], password=_PASSWORD, method=method)


_LAYOUTS: dict[str, tuple[Callable[[bytes, int], bytes], Any]] = {
    "plain": (_plain, None),
    "plain-bit3": (lambda c, m: with_data_descriptor(_plain(c, m)), None),
    "zipcrypto": (_sized_zipcrypto, _PASSWORD),
    "zipcrypto-list": (_sized_zipcrypto, [b"bad", _PASSWORD]),
    "zipcrypto-bit3": (lambda c, m: with_data_descriptor(_zipcrypto(c, m)), _PASSWORD),
    "zipcrypto-bit3-list": (
        lambda c, m: with_data_descriptor(_zipcrypto(c, m)),
        [b"bad", _PASSWORD],
    ),
    "aes": (_aes, _PASSWORD),
    "aes-list": (_aes, [b"bad", _PASSWORD]),
    "aes-bit3": (lambda c, m: with_data_descriptor(_aes(c, m)), _PASSWORD),
    "aes-bit3-list": (
        lambda c, m: with_data_descriptor(_aes(c, m)),
        [b"bad", _PASSWORD],
    ),
}


class _RaisedAgainError(Exception):
    """The retried read raised the source's error again, as a failed open does."""


def _from_source(exc: OSError) -> bool:
    return not isinstance(exc, ArchiveyError) and "transient" in str(exc)


def _retry(read: Callable[[], bytes]) -> bytes:
    """``read()``, and again when the source's own error comes out of it."""
    try:
        return read()
    except OSError as exc:
        if not _from_source(exc):
            raise
    try:
        return read()
    except OSError as exc:
        if not _from_source(exc):
            raise
        raise _RaisedAgainError from exc


def _all_of(stream: Any, size: int) -> bytes:
    if size < 0:
        return _retry(stream.read)
    out = b""
    try:
        while chunk := _retry(lambda: stream.read(size)):
            out += chunk
    except _RaisedAgainError:
        assert not out, "only a failed open may fail again"
        raise
    return out


def _outcome(
    data: bytes, fail_at: int | None, *, password: object, size: int
) -> tuple[_FailsOnce, list[object]]:
    """The source, and what reading each member's data gave. A failure outside a
    member's read (at open, or between members) ends the pass: nothing to read again."""
    source = _FailsOnce(data, fail_at, step=_STEP)
    got: list[object] = []
    in_read = False
    try:
        with open_archive(
            source,  # type: ignore[arg-type]
            streaming=True,
            password=password,  # type: ignore[arg-type]
        ) as reader:
            for _member, stream in reader.stream_members():
                assert stream is not None
                in_read = True
                try:
                    got.append(_all_of(stream, size))
                except _RaisedAgainError:
                    # An open that failed fails the same way again.
                    got.append("raised again")
                in_read = False
    except OSError as exc:
        if in_read or not _from_source(exc):
            raise
        got.append("outside a read")
    return source, got


_CASES = [
    pytest.param(
        layout,
        method,
        id=f"{layout}-{name}",
        marks=requires("cryptography") if layout.startswith("aes") else (),
    )
    for layout in _LAYOUTS
    for method, name in ((0, "stored"), (8, "deflated"), (14, "lzma"))
    if not (method == 14 and layout.startswith("aes"))  # the builder writes none
]


@pytest.mark.parametrize("size", [-1, 30_000])
@pytest.mark.parametrize(("layout", "method"), _CASES)
def test_a_read_retried_after_a_source_error_gives_every_byte(
    layout: str, method: int, size: int
) -> None:
    build, password = _LAYOUTS[layout]
    data = with_plain_member(build(_CONTENT, method))
    whole = [_CONTENT, b"plain"]
    source, got = _outcome(data, None, password=password, size=size)
    assert got == whole
    inside = 0
    for fail_at in range(source.reads):
        failing, got = _outcome(data, fail_at, password=password, size=size)
        assert failing.failed
        if got[-1:] == ["outside a read"]:
            assert got[:-1] == whole[: len(got) - 1], fail_at
            continue
        inside += 1
        got = [w if g == "raised again" else g for g, w in zip(got, whole, strict=True)]
        assert got == whole, fail_at
    # The file is read through a buffer that Python 3.15 makes larger: 5 reads there.
    assert inside > 3


@pytest.mark.parametrize("size", [-1, 30_000])
@pytest.mark.parametrize(
    ("layout", "method"),
    # A password list matters to the open only.
    [case for case in _CASES if "-list" not in str(case.id)],
)
def test_a_read_of_an_open_member_of_a_file_recovers_from_a_source_error(
    layout: str, method: int, size: int
) -> None:
    """Once the member has given a byte its open is over, so the retry must give the
    rest: the test above lets a file's member raise again, as a failed open does."""
    build, password = _LAYOUTS[layout]
    # Large enough that most of it is unread after the first bytes, on any buffer.
    content = random.Random(82).randbytes(300_000)
    data = with_plain_member(build(content, method))
    failures = 0
    while True:
        source = _FailsOnce(data, None, step=20_000)
        with open_archive(source, password=password) as reader:  # type: ignore[arg-type]
            member = reader.members()[0]
            with reader.open(member) as stream:
                out = stream.read(100)
                assert out == content[:100]
                source.fail_at = source.reads + failures
                if size < 0:
                    out += _retry(stream.read)
                    assert _retry(stream.read) == b""
                else:
                    while chunk := _retry(lambda: stream.read(size)):
                        out += chunk
                source.fail_at = None
        assert out == content, failures
        if not source.failed:
            break
        assert member.verified is Verification.CHECKSUM, failures
        failures += 1
    assert failures > 5


@pytest.mark.parametrize("size", [-1, 1 << 20])
@pytest.mark.parametrize("layout", _LAYOUTS)
@pytest.mark.parametrize("method", [0, 8], ids=["stored", "deflated"])
def test_a_retried_read_still_checks_the_member(
    layout: str, method: int, size: int
) -> None:
    """A member whose check fails never reads clean, whichever source read fails, and
    ends in the error it ends in when none does."""
    if layout.startswith("aes"):
        pytest.importorskip("cryptography")
    build, password = _LAYOUTS[layout]
    content = _CONTENT
    built = bytearray(build(content, method))
    if layout.startswith("aes"):
        # The last byte of the authentication code.
        code = build_aes_zip([(b"a.bin", content)], password=_PASSWORD, method=method)
        end = code.index(b"PK\x01\x02") - 1
        built[end] ^= 1
    else:
        crc = zlib.crc32(content).to_bytes(4, "little")
        built = built.replace(crc, bytes([crc[0] ^ 1]) + crc[1:])
    data = with_plain_member(bytes(built))
    source, unfailing = _source_and_error(data, None, password, size)
    assert unfailing in (CorruptionError, EncryptionError)
    for fail_at in range(source.reads):
        failing, error = _source_and_error(data, fail_at, password, size)
        assert failing.failed
        assert error in (unfailing, "raised again", "outside a read"), fail_at


def _source_and_error(
    data: bytes, fail_at: int | None, password: object, size: int
) -> tuple[_FailsOnce, object]:
    """The source, and the type of the error the first member's read ends in."""
    source = _FailsOnce(data, fail_at, step=_STEP)
    in_read = False
    try:
        with open_archive(
            source,  # type: ignore[arg-type]
            streaming=True,
            password=password,  # type: ignore[arg-type]
        ) as reader:
            for _member, stream in reader.stream_members():
                assert stream is not None
                in_read = True
                _all_of(stream, size)
                return source, None
    except ArchiveyError as exc:
        assert in_read
        return source, type(exc)
    except _RaisedAgainError:
        return source, "raised again"
    except OSError as exc:
        if in_read or not _from_source(exc):
            raise
        return source, "outside a read"
    raise AssertionError("no member")
