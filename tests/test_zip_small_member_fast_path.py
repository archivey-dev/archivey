"""A small ZIP member read whole at open gives what the codec layer gives.

``ZipReader._unverified_small_member`` (a read or an open of a member of a file) and the
pipe reader's ``_decode`` (a source that cannot seek, deflate members) read and check a
small member in one go, through ``methods.inflate_whole``, and hand every doubt to the
general path. These tests hold the outcome to the general path's: the same bytes, the
same error type and message, the same verification level and the same diagnostics, on
intact archives and on damaged copies of them.
"""

from __future__ import annotations

import hashlib
import io
import random
import struct
import zipfile
import zlib
from collections.abc import Callable

import pytest

from archivey import ArchiveMember, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode
from archivey.exceptions import PackageNotInstalledError, SourceChangedError
from archivey.internal.backends.zip import (
    forward_reader as zip_forward_reader,
    reader as zip_reader,
)
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.streams.codecs import deflate_family_codec


def _zip_bytes() -> bytes:
    rng = random.Random(3)
    text = b"the quick brown fox jumps over the lazy dog\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("empty-stored", b"", compress_type=zipfile.ZIP_STORED)
        zf.writestr("empty-deflate", b"", compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("stored", rng.randbytes(300), compress_type=zipfile.ZIP_STORED)
        zf.writestr("deflate", text * 20, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("random", rng.randbytes(500), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("dir/", b"")
        zf.writestr("large", text * 2000 + rng.randbytes(70_000), compress_type=8)
    return buf.getvalue()


def _outcome(data: bytes) -> list[object]:
    """Everything a caller can see: each member's bytes, or its error
    with the bytes read before it, by a pass and by
    name, each member's verification level, and the reader's diagnostics."""
    seen: list[object] = []

    def attempt(label: str, fn: Callable[[], bytes]) -> None:
        try:
            got = fn()
        except Exception as exc:  # noqa: BLE001 - the error is what is compared
            seen.append((label, type(exc).__name__, str(exc)))
        else:
            seen.append((label, hashlib.sha256(got).hexdigest()))

    try:
        with open_archive(io.BytesIO(data)) as ar, ar.stream_members() as members:
            for member, stream in members:
                if stream is not None:
                    attempt(f"pass {member.name}", stream.read)
                seen.append((member.name, member.verified, member.verifiable))
        with open_archive(io.BytesIO(data)) as ar:
            for member in ar.members():
                if member.is_file:
                    attempt(f"read {member.name}", lambda m=member: ar.read(m))
                    attempt(
                        f"chunks {member.name}",
                        lambda m=member: _read_in_chunks(ar, m),
                    )
            diagnostics = ar.diagnostics
            seen.append(sorted((c.value, n) for c, n in diagnostics.counts.items()))
    except Exception as exc:  # noqa: BLE001 - an open that fails is an outcome too
        seen.append(("open", type(exc).__name__, str(exc)))
    return seen


def _read_in_chunks(ar: object, member: object) -> bytes:
    out = bytearray()
    with ar.open(member) as stream:  # type: ignore[attr-defined]
        while chunk := stream.read(37):
            out += chunk
    return bytes(out)


class _Pipe(io.RawIOBase):
    """A source that cannot seek."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        return self._data.readinto(buffer)


def _pipe_outcome(data: bytes) -> list[object]:
    """What a caller sees reading ``data`` from a pipe: each member's bytes, or its
    error with the bytes read before it, whole and in small reads, each member's
    verification level, and the diagnostics."""
    seen: list[object] = []
    for label, size in (("pass", -1), ("chunks", 37)):
        try:
            with (
                open_archive(io.BufferedReader(_Pipe(data)), pipe=True) as ar,
                ar.stream_members() as members,
            ):
                for member, stream in members:
                    if stream is not None:
                        try:
                            out = bytearray()
                            while chunk := stream.read(size):
                                out += chunk
                                if size < 0:
                                    break
                        except Exception as exc:  # noqa: BLE001 - compared
                            seen.append(
                                (
                                    label,
                                    member.name,
                                    hashlib.sha256(out).hexdigest(),
                                    type(exc).__name__,
                                    str(exc),
                                )
                            )
                        else:
                            seen.append(
                                (label, member.name, hashlib.sha256(out).hexdigest())
                            )
                    seen.append((member.name, member.verified, member.verifiable))
                seen.append(
                    sorted((c.value, n) for c, n in ar.diagnostics.counts.items())
                )
        except Exception as exc:  # noqa: BLE001 - an open or pass that fails is one too
            seen.append((label, "pass", type(exc).__name__, str(exc)))
    return seen


def _general_path(m: pytest.MonkeyPatch) -> None:
    m.setattr(BaseArchiveReader, "_SMALL_MEMBER_SIZE", -1)
    m.setattr(zip_reader, "SMALL_MEMBER_MAX", -1)
    m.setattr(zip_forward_reader, "SMALL_MEMBER_MAX", -1)


def _general(monkeypatch: pytest.MonkeyPatch, data: bytes) -> list[object]:
    with monkeypatch.context() as m:
        _general_path(m)
        return _outcome(data)


def _pipe_general(monkeypatch: pytest.MonkeyPatch, data: bytes) -> list[object]:
    with monkeypatch.context() as m:
        _general_path(m)
        return _pipe_outcome(data)


def test_the_fast_path_runs_on_small_members(monkeypatch: pytest.MonkeyPatch) -> None:
    taken: list[bool] = []
    real = zip_reader.ZipReader._unverified_small_member

    def spy(self: zip_reader.ZipReader, member: ArchiveMember) -> bytes | None:
        data = real(self, member)
        taken.append(data is not None)
        return data

    monkeypatch.setattr(zip_reader.ZipReader, "_unverified_small_member", spy)
    with open_archive(io.BytesIO(_zip_bytes())) as ar:
        for member in ar.members():
            taken.clear()
            if member.is_file:
                with ar.open(member) as stream:
                    stream.read()
                assert taken == ([True] if (member.size or 0) <= 65536 else [])


def test_an_intact_archive_reads_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _zip_bytes()
    assert _outcome(data) == _general(monkeypatch, data)


def test_the_fast_path_runs_on_small_members_from_a_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[bool] = []
    real = zip_forward_reader.inflate_whole

    def spy(raw: bytes, method: int, file_size: int) -> bytes | None:
        data = real(raw, method, file_size)
        taken.append(data is not None)
        return data

    monkeypatch.setattr(zip_forward_reader, "inflate_whole", spy)
    _pipe_outcome(_zip_bytes())
    assert any(taken)


def test_an_intact_archive_reads_the_same_from_a_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _zip_bytes()
    assert _pipe_outcome(data) == _pipe_general(monkeypatch, data)


def _damaged_copies() -> list[tuple[str, bytes]]:
    data = _zip_bytes()
    rng = random.Random(9)
    # Every byte of the small members' local headers and payloads, sampled, and a
    # spread over the rest; each flipped, and the file cut at a spread of lengths.
    cut_points = sorted(rng.sample(range(1, len(data)), 25))
    small_end = data.index(b"PK\x03\x04", data.index(b"random") + 6)
    flips = sorted(set(range(0, small_end, 3)) | set(rng.sample(range(len(data)), 60)))
    copies = []
    for offset in flips:
        damaged = bytearray(data)
        damaged[offset] ^= 0x5A
        copies.append((f"flip@{offset}", bytes(damaged)))
    copies.extend((f"cut@{n}", data[:n]) for n in cut_points)
    return copies


@pytest.mark.parametrize(
    ("label", "data"), _damaged_copies(), ids=lambda v: v if isinstance(v, str) else ""
)
def test_a_damaged_archive_fails_the_same(
    monkeypatch: pytest.MonkeyPatch, label: str, data: bytes
) -> None:
    assert _outcome(data) == _general(monkeypatch, data), label


@pytest.mark.parametrize(
    ("label", "data"), _damaged_copies(), ids=lambda v: v if isinstance(v, str) else ""
)
def test_a_damaged_archive_fails_the_same_from_a_pipe(
    monkeypatch: pytest.MonkeyPatch, label: str, data: bytes
) -> None:
    assert _pipe_outcome(data) == _pipe_general(monkeypatch, data), label


def _deflate_member_zip(body: bytes, decoded: bytes) -> bytes:
    """A one-member ZIP whose deflated payload is ``body``, declared to decode to
    ``decoded`` (its CRC and size): ``body`` can hold more, or less, than one
    deflate stream."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("m", body, compress_type=zipfile.ZIP_STORED)
    data = bytearray(buf.getvalue())
    crc = zlib.crc32(decoded)
    local = data.index(b"PK\x03\x04")
    central = data.index(b"PK\x01\x02")
    struct.pack_into("<H", data, local + 8, 8)
    struct.pack_into("<I", data, local + 14, crc)
    struct.pack_into("<I", data, local + 22, len(decoded))
    struct.pack_into("<H", data, central + 10, 8)
    struct.pack_into("<I", data, central + 16, crc)
    struct.pack_into("<I", data, central + 24, len(decoded))
    return bytes(data)


def _raw_deflate(data: bytes) -> bytes:
    encoder = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    return encoder.compress(data) + encoder.flush()


_TEXT = b"a payload that compresses well, " * 30


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_raw_deflate(_TEXT) + b"junk", id="bytes-after-the-deflate-end"),
        pytest.param(_raw_deflate(_TEXT) + _raw_deflate(b"x"), id="a-second-stream"),
        pytest.param(_raw_deflate(_TEXT)[:-2], id="cut-before-the-end"),
        pytest.param(
            _raw_deflate(_TEXT)[:-1] + bytes([_raw_deflate(_TEXT)[-1] ^ 1]),
            id="last-byte-flipped",
        ),
        pytest.param(b"\xff" * 40, id="not-deflate"),
    ],
)
def test_a_payload_that_is_not_one_deflate_stream_reads_the_same(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    data = _deflate_member_zip(body, _TEXT)
    assert _outcome(data) == _general(monkeypatch, data)
    assert _pipe_outcome(data) == _pipe_general(monkeypatch, data)


def test_a_declared_size_one_short_reads_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _deflate_member_zip(_raw_deflate(_TEXT), _TEXT[:-1])
    assert _outcome(data) == _general(monkeypatch, data)
    assert _pipe_outcome(data) == _pipe_general(monkeypatch, data)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: ValueError("boom"), id="value-error"),
        pytest.param(lambda: OSError(5, "boom"), id="os-error"),
        pytest.param(
            lambda: SourceChangedError("the object changed"), id="source-changed"
        ),
    ],
)
@pytest.mark.parametrize("how", ["open", "read", "pass"])
def test_an_error_from_the_source_reads_the_same(
    monkeypatch: pytest.MonkeyPatch, error: Callable[[], Exception], how: str
) -> None:
    """The source raises once a read reaches the payload: the error comes out as the
    general path gives it: archivey's own stamped with the member, any other as is."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("x.txt", _TEXT, compress_type=zipfile.ZIP_DEFLATED)
    data = buf.getvalue()
    payload = data.index(b"x.txt") + len("x.txt")

    class _Raises(io.BytesIO):
        armed = False

        def read(self, size: int | None = -1, /) -> bytes:
            if self.armed and self.tell() + (size or 0) > payload:
                raise error()
            return super().read(size)

    def outcome() -> tuple[object, ...]:
        source = _Raises(data)
        with open_archive(source) as ar:
            member = ar.get("x.txt")
            source.armed = True
            try:
                if how == "read":
                    ar.read(member)
                elif how == "pass":
                    for _, stream in ar.stream_members():
                        assert stream is not None
                        stream.read()
                else:
                    with ar.open(member) as stream:
                        stream.read()
            except Exception as exc:  # noqa: BLE001 - the error is what is compared
                return (
                    type(exc).__name__,
                    str(exc),
                    getattr(exc, "member_name", None),
                    getattr(exc, "__notes__", None),
                )
            return ("read",)

    fast = outcome()
    with monkeypatch.context() as m:
        _general_path(m)
        general = outcome()
    assert fast == general
    if isinstance(error(), SourceChangedError):
        assert general[2] == "x.txt"
    else:
        assert general == (type(error()).__name__, str(error()), None, None)


def test_a_small_deflate_member_honours_rapidgzip_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``use_rapidgzip=ON`` is honoured or raises (DR-11), for a member small enough
    for the fast path too: it takes the general path, which selects rapidgzip."""
    monkeypatch.setattr(deflate_family_codec, "_rapidgzip_present", lambda _: False)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("tiny", b"data")
    config = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON)
    with (
        open_archive(io.BytesIO(buf.getvalue()), config=config) as ar,
        pytest.raises(PackageNotInstalledError),
    ):
        ar.read("tiny")
    with (
        open_archive(
            io.BufferedReader(_Pipe(buf.getvalue())), config=config, pipe=True
        ) as ar,
        ar.stream_members() as members,
        pytest.raises(PackageNotInstalledError),
    ):
        for _, stream in members:
            assert stream is not None
            stream.read()


def test_the_fast_path_checks_the_crc_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The member's verifier checks the CRC as the caller reads; the fast path does
    not compute it a second time over the same bytes."""
    payload = b"small stored member"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("entry.txt", payload)
    checked: list[int] = []
    real_crc32 = zlib.crc32

    def counting_crc32(data: bytes, value: int = 0) -> int:
        if bytes(data) in (payload, payload[:1], payload[1:]):
            checked.append(len(data))
        return real_crc32(data, value)

    monkeypatch.setattr(zlib, "crc32", counting_crc32)
    with (
        open_archive(io.BytesIO(buf.getvalue())) as ar,
        ar.open("entry.txt") as stream,
    ):
        assert stream.read(1) == payload[:1]
        assert stream.read() == payload[1:]
    assert sum(checked) == len(payload), checked


def test_a_source_that_fails_once_at_the_payload_is_not_read_again() -> None:
    """The one read of the payload fails: ``open()`` raises that, and does not read again
    and hide it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("x.txt", _TEXT, compress_type=zipfile.ZIP_DEFLATED)
    data = buf.getvalue()
    payload = data.index(b"x.txt") + len("x.txt")

    class _FailsOnce(io.BytesIO):
        armed = False

        def read(self, size: int | None = -1, /) -> bytes:
            if self.armed and self.tell() + (size or 0) > payload:
                self.armed = False
                raise ValueError("boom")
            return super().read(size)

    source = _FailsOnce(data)
    with open_archive(source) as ar:
        member = ar.get("x.txt")
        assert member is not None
        source.armed = True
        with pytest.raises(ValueError, match="boom"):
            ar.open(member)
        assert ar.read(member) == _TEXT
