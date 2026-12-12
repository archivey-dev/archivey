"""``ArchiveStream.verify()``: read the rest of a stream to run its checks.

It is a convenience over a read to the end, so each case checks what such a read
proves and that ``verify()`` returns the same level (``verification-level`` change).
"""

from __future__ import annotations

import gzip
import io
import os
import struct
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import (
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    open_archive,
    open_stream,
)
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    TruncatedError,
)
from archivey.internal.streams.verify import _Owed
from archivey.types import Verification

_DATA = b"verify me\n" * 20000


def _zip(tmp_path: Path) -> Path:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", _DATA)
    return path


def test_verify_reads_a_fresh_member_to_checksum(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader, reader.open("a.txt") as stream:
        assert stream.verify() is Verification.CHECKSUM


def test_verify_on_a_seekable_stream_is_a_probe(tmp_path: Path) -> None:
    # verify() goes back to where the stream was, so read() returns the same bytes.
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("a.txt") as stream,
    ):
        assert stream.read(100) == _DATA[:100]
        assert stream.verify() is Verification.CHECKSUM
        assert stream.tell() == 100
        assert stream.read() == _DATA[100:]


@pytest.mark.parametrize(
    ("password_only", "reached"),
    [(False, Verification.CHECKSUM), (True, Verification.UNLOCKED)],
    ids=["full", "password_only"],
)
def test_verify_on_a_forward_only_stream_consumes_it(
    tmp_path: Path, password_only: bool, reached: Verification
) -> None:
    # Later reads are a usage error, even when the target was already reached and
    # verify() read nothing (an unencrypted member is at UNLOCKED from the start).
    with open_archive(_zip(tmp_path), streaming=True) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            assert not stream.seekable()
            assert stream.verify(password_only=password_only) is reached
            with pytest.raises(ArchiveyUsageError, match="verify"):
                stream.read(1)
            with pytest.raises(ArchiveyUsageError, match="verify"):
                stream.readinto(bytearray(1))
            # A second verify() answers without reading.
            assert stream.verify() is reached
            # Once closed, a read is the closed-file ValueError, as verify() is.
            stream.close()
            with pytest.raises(ValueError, match="closed"):
                stream.read(1)


def test_verify_consumes_a_forward_only_stream_even_when_it_fails(
    tmp_path: Path,
) -> None:
    path = _corrupt_crc(_zip(tmp_path))
    with open_archive(path, streaming=True) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            with pytest.raises(CorruptionError):
                stream.verify()
            with pytest.raises(ArchiveyUsageError, match="verify"):
                stream.read(1)
            # A later verify() repeats the failure, whatever its target.
            with pytest.raises(CorruptionError):
                stream.verify(password_only=True)


def test_verify_finishes_a_partly_read_member(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader, reader.open("a.txt") as stream:
        stream.read(100)
        assert stream.verify() is Verification.CHECKSUM


def test_verify_on_a_checked_stream_reads_nothing(tmp_path: Path) -> None:
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("a.txt") as stream,
    ):
        stream.read()
        stream.seek(5)
        assert stream.verify() is Verification.CHECKSUM
        assert stream.tell() == 5


def _corrupt_crc(path: Path) -> Path:
    raw = bytearray(path.read_bytes())
    for at in (raw.index(b"PK\x03\x04") + 14, raw.index(b"PK\x01\x02") + 16):
        (crc,) = struct.unpack_from("<I", raw, at)
        struct.pack_into("<I", raw, at, crc ^ 0xFFFFFFFF)
    path.write_bytes(bytes(raw))
    return path


def test_verify_raises_what_the_read_raises(tmp_path: Path) -> None:
    path = _corrupt_crc(_zip(tmp_path))
    with open_archive(path) as reader, reader.open("a.txt") as stream:
        with pytest.raises(CorruptionError):
            stream.verify()
        assert stream.verified is Verification.UNLOCKED


def test_verify_puts_a_seekable_stream_back_when_it_fails(tmp_path: Path) -> None:
    path = _corrupt_crc(_zip(tmp_path))
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("a.txt") as stream,
    ):
        assert stream.read(100) == _DATA[:100]
        with pytest.raises(CorruptionError):
            stream.verify()
        assert stream.tell() == 100


def test_verify_stops_at_length_for_a_tar_member(tmp_path: Path) -> None:
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = len(_DATA)
        tf.addfile(info, io.BytesIO(_DATA))
    with open_archive(path) as reader, reader.open("a.txt") as stream:
        assert stream.verify() is Verification.LENGTH
        assert stream.verifiable is Verification.LENGTH


def test_verify_rereads_from_the_start_after_a_seek(tmp_path: Path) -> None:
    # A forward seek skips the gzip CRC; verify() reads the member again from 0.
    path = tmp_path / "a.txt.gz"
    path.write_bytes(gzip.compress(_DATA))
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open(next(m for m in reader.members() if m.is_file)) as stream,
    ):
        stream.seek(1000)
        assert stream.verify() is Verification.CHECKSUM
        assert stream.tell() == 1000
        assert stream.read() == _DATA[1000:]


def test_verify_on_a_forward_only_stream_returns_what_it_reached() -> None:
    with open_stream(io.BytesIO(gzip.compress(_DATA))) as stream:
        assert stream.verify() is Verification.CHECKSUM


def test_verify_opens_a_lazy_stream_members_stream(tmp_path: Path) -> None:
    # Unopened, it mirrors its member: an unencrypted member starts at UNLOCKED.
    with open_archive(_zip(tmp_path), streaming=True) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            assert stream.verified is Verification.UNLOCKED
            assert stream.verify() is Verification.CHECKSUM


@pytest.mark.parametrize("read_first", [True, False], ids=["checked", "unchecked"])
def test_verify_on_a_closed_stream_raises_whatever_its_level(
    tmp_path: Path, read_first: bool
) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        stream = reader.open("a.txt")
        if read_first:
            stream.read()
        stream.close()
        with pytest.raises(ValueError, match="closed"):
            stream.verify()


# --- password_only -----------------------------------------------------------------

_COLLISION = (
    Path(__file__).parent / "fixtures" / "zipcrypto" / "check_byte_collision.zip"
)


def test_verify_password_on_an_open_plain_member_reads_nothing(tmp_path: Path) -> None:
    # An unencrypted member is at UNLOCKED as soon as open() returns it.
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("a.txt") as stream,
    ):
        assert stream.verify(password_only=True) is Verification.UNLOCKED
        assert stream.tell() == 0
        assert stream.read() == _DATA


def test_verify_password_on_a_weak_password_reads_to_the_checksum() -> None:
    # ZipCrypto's one-byte check confirms nothing; only the CRC at the end does.
    with open_archive(_COLLISION, password="secret") as reader:
        member = next(m for m in reader.members() if m.name == "stored.txt")
        with reader.open(member) as stream:
            assert stream.verified is Verification.NONE
            assert stream.verify(password_only=True) is Verification.CHECKSUM


def test_verify_password_on_a_colliding_wrong_password_raises() -> None:
    with open_archive(_COLLISION, password="wrong896") as reader:
        member = next(m for m in reader.members() if m.name == "stored.txt")
        with reader.open(member) as stream, pytest.raises(EncryptionError):
            stream.verify(password_only=True)


def test_verify_above_the_ceiling_stops_at_the_ceiling(tmp_path: Path) -> None:
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = len(_DATA)
        tf.addfile(info, io.BytesIO(_DATA))
    with open_archive(path) as reader, reader.open("a.txt") as stream:
        assert stream.verify() is Verification.LENGTH


def test_verify_seeks_report_no_rewind(tmp_path: Path) -> None:
    # verify()'s own seeks are not the caller's: no STREAM_REWIND_REDECOMPRESSES.
    data = os.urandom(1 << 16) * 96  # 6 MiB, over the rewind report's threshold
    path = tmp_path / "big.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a", data)
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.STREAM_REWIND_REDECOMPRESSES}
        )
    )
    for start in (0, 100):
        with (
            open_archive(path, seekable_members=True, config=config) as reader,
            reader.open("a") as stream,
        ):
            stream.read(start)
            assert stream.verify() is Verification.CHECKSUM
            assert stream.tell() == start
            assert stream.diagnostics.total_count == 0


def test_verify_on_an_open_stream_blocks_read_ahead() -> None:
    # No member verifier sits in front here, so read_ahead's own guard is the one hit.
    with open_stream(io.BytesIO(gzip.compress(_DATA))) as stream:
        assert stream.verify() is Verification.CHECKSUM
        with pytest.raises(ArchiveyUsageError, match="verify"):
            stream.read_ahead(1, 1)
        with pytest.raises(ArchiveyUsageError, match="verify"):
            stream.read(1)


@pytest.mark.parametrize("second_password_only", [False, True])
def test_verify_twice_on_a_forward_only_stream(second_password_only: bool) -> None:
    # The first call reads to the end; the second reads nothing, whatever its target.
    with open_stream(io.BytesIO(gzip.compress(_DATA))) as stream:
        assert stream.verify() is Verification.CHECKSUM
        assert (
            stream.verify(password_only=second_password_only) is Verification.CHECKSUM
        )


@pytest.mark.parametrize("bad", ["false", 0, None])
def test_verify_refuses_a_password_only_that_is_not_a_bool(
    tmp_path: Path, bad: object
) -> None:
    with open_archive(_zip(tmp_path)) as reader, reader.open("a.txt") as stream:
        with pytest.raises(TypeError, match="password_only"):
            stream.verify(password_only=bad)  # type: ignore[arg-type]
        assert stream.read() == _DATA


class _FailsOnceWhenArmed(io.BytesIO):
    """A source whose next read raises once, before moving, when armed."""

    armed = False

    def _maybe_fail(self) -> None:
        if self.armed:
            self.armed = False
            raise OSError("transient source failure")

    def read(self, size: int | None = -1, /) -> bytes:
        self._maybe_fail()
        return super().read(size)

    def readinto(self, buffer, /) -> int:  # type: ignore[no-untyped-def, override]
        self._maybe_fail()
        return super().readinto(buffer)


def test_a_retry_after_a_source_error_still_checks_the_crc() -> None:
    """S79-C7: an I/O error from the caller's source says nothing about the member's
    bytes, so it must not turn the CRC off for the retry that reads them."""
    data = io.BytesIO()
    payload = b"unique payload"
    with zipfile.ZipFile(data, "w") as writer:
        writer.writestr("first", payload + b"a" * 100_000)
        writer.writestr("second", b"b" * 100_000)
    src = _FailsOnceWhenArmed(data.getvalue().replace(payload, b"Unique payload", 1))
    with open_archive(src) as reader, reader.open("first") as stream:
        src.armed = True
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        assert stream.tell() == 0
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read()


@pytest.mark.parametrize("rewind", [None, 1])
def test_a_standalone_verifier_raises_its_failed_crc_again(rewind: int | None) -> None:
    """S79-C8: a second read to the end, or one after a seek that keeps the hash
    frontier, raises the digest verdict again, as a fresh copy."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    with VerifyingStream(
        io.BytesIO(b"abc"), {HashAlgorithm.CRC32: b"\0" * 4}, expected_size=3
    ) as stream:
        with pytest.raises(CorruptionError) as first:
            stream.read()
        if rewind is not None:
            assert stream.seek(rewind) == rewind
        with pytest.raises(CorruptionError) as second:
            stream.read()
        assert second.value is not first.value
        assert second.value.args == first.value.args


def test_a_standalone_verifier_refuses_a_seek_its_inner_cannot_make() -> None:
    """S79-C9: a seek on a verifier over a forward-only inner is refused, also when
    the inner offers a resume point the seek could have been planned from."""
    from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    class ForwardOnly(ReadOnlyIOStream):
        def __init__(self) -> None:
            super().__init__()
            self.source = io.BytesIO(b"abc")

        def read(self, n: int = -1, /) -> bytes:
            return self.source.read(n)

        def nearest_resume_offset(self, target: int) -> int:
            return 0

    with VerifyingStream(
        ForwardOnly(), {HashAlgorithm.CRC32: b"\0" * 4}, expected_size=3
    ) as stream:
        assert not stream.seekable()
        with pytest.raises(io.UnsupportedOperation):
            stream.seek(1)


def test_raised_from_corruption_follows_the_cause_chain() -> None:
    from archivey.exceptions import CorruptionError, EncryptionError
    from archivey.internal.streams.verify import raised_from_corruption

    assert raised_from_corruption(CorruptionError("bad"))
    wrapped = EncryptionError("password or damage")
    wrapped.__cause__ = CorruptionError("bad")
    assert raised_from_corruption(wrapped)
    assert not raised_from_corruption(ValueError("x"))
    looped = ValueError("a")
    other = ValueError("b")
    looped.__cause__ = other
    other.__cause__ = looped
    assert not raised_from_corruption(looped)


class _NthReadFails(io.BytesIO):
    """A source whose ``fail_at``-th read (counted from 1) raises once, before moving."""

    def __init__(self, data: bytes, fail_at: int) -> None:
        super().__init__(data)
        self.fail_at = fail_at
        self.reads = 0

    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        if self.reads == self.fail_at:
            raise OSError("transient source failure")
        return super().read(size)


def _crc(data: bytes) -> bytes:
    import zlib

    return zlib.crc32(data).to_bytes(4, "big")


@pytest.mark.parametrize("sized", [False, True])
def test_a_retry_after_a_source_error_in_the_overrun_probe_still_refuses_the_extra_byte(
    sized: bool,
) -> None:
    """S79-C7 (review K1): an I/O error in the conclusion's over-run probe leaves the
    check owed, so the retry probes again and refuses the byte past the declared size."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    # Read 1 takes the body, read 2 is the probe.
    src = _NthReadFails(b"abcX", fail_at=2)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abc")}, expected_size=3
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(3) if sized else stream.read()
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read(1) if sized else stream.read()


def test_a_retry_after_a_source_error_in_the_gap_read_still_finds_the_short_body() -> (
    None
):
    """S79-C7 (review K1): an I/O error while the conclusion reads the gap a seek to the
    declared size skipped leaves the length check owed: the retry still raises
    TruncatedError instead of handing over byte 0 at position 6."""
    from archivey.internal.streams.verify import VerifyingStream

    src = _NthReadFails(b"abc", fail_at=1)
    with VerifyingStream(src, {}, expected_size=6) as stream:
        assert stream.seek(6) == 6
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        with pytest.raises(TruncatedError, match="3 of 6"):
            stream.read(1)


@pytest.mark.parametrize("sized", [False, True])
def test_a_digest_error_built_by_the_caller_is_raised_again(sized: bool) -> None:
    """S79-C8 (review K2): a digest verdict that ``digest_error`` turns into an
    EncryptionError (raised from the mismatch) is kept like any other digest verdict."""
    from archivey.internal.streams.verify import MemberVerifier
    from archivey.types import HashAlgorithm

    verifier = MemberVerifier(
        {HashAlgorithm.CRC32: b"\0" * 4},
        expected_size=3,
        digest_error=lambda mismatch: EncryptionError("wrong password or damage"),
    )
    inner = io.BytesIO(b"abc")
    with pytest.raises(EncryptionError) as first:
        verifier.read(inner, 3 if sized else -1)
    with pytest.raises(EncryptionError) as second:
        verifier.read(inner, 1 if sized else -1)
    assert second.value is not first.value


class _NthSeekFails(io.BytesIO):
    """A source whose ``fail_at``-th seek (counted once armed) raises once."""

    def __init__(self, data: bytes, fail_at: int) -> None:
        super().__init__(data)
        self.fail_at = fail_at
        self.seeks: int | None = None

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if self.seeks is not None:
            self.seeks += 1
            if self.seeks == self.fail_at:
                raise OSError("transient seek failure")
        return super().seek(offset, whence)


def test_a_retry_after_the_conclusion_restore_seek_fails_still_checks_the_crc() -> None:
    """S79-C7 (review K4): the conclusion gives every verdict before it puts the inner
    back at the caller's position, so a failing restore seek cannot skip the CRC."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthSeekFails(b"abXdef", fail_at=3)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.read(2) == b"ab"
        src.seeks = 0  # 1: the caller's seek(6), 2: to the gap, 3: the restore
        assert stream.seek(6) == 6
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read(1)
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read(1)


def test_a_seek_after_a_failed_conclusion_replaces_its_restore_target() -> None:
    """S79-C7 (review K6): the conclusion keeps the caller's position across a retry,
    but a seek by the caller in between replaces it."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthReadFails(b"abcdef", fail_at=1)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.seek(6) == 6
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        assert stream.seek(8) == 8
        assert stream.read(1) == b""
        assert stream.tell() == 8


def test_a_retry_after_a_source_error_mid_drain_returns_the_whole_member() -> None:
    """S79-C7 (proof P1): bytes a read(-1) took through the hashers and then withheld
    because the source failed are returned first by the retry, so the caller gets the
    whole member and the CRC verdict covers what it received."""
    from archivey.internal.streams.verify import _SIZED_DRAIN_CHUNK, VerifyingStream
    from archivey.types import HashAlgorithm

    payload = os.urandom(2 * _SIZED_DRAIN_CHUNK + 1000)
    src = _NthReadFails(payload, fail_at=2)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(payload)}, expected_size=len(payload)
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read()
        assert stream.tell() == 0
        assert stream.read() == payload
        assert stream.tell() == len(payload)


@pytest.mark.parametrize("sized", [False, True])
def test_a_retry_after_a_source_error_in_the_probe_returns_the_withheld_body(
    sized: bool,
) -> None:
    """S79-C7 (proof P1): a reaching read whose over-run probe fails on the source
    withholds its body; the retry returns it, then the end."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthReadFails(b"abc", fail_at=2)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abc")}, expected_size=3
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(3) if sized else stream.read()
        assert stream.tell() == 0
        if sized:
            assert stream.read(2) == b"ab"
            assert stream.read(2) == b"c"
        else:
            assert stream.read() == b"abc"
        assert stream.read() == b""


def test_tell_after_a_failed_read_through_is_the_seek_target() -> None:
    """S79-C7 (proof P2): while a read-through stays due after a source error, tell()
    is the caller's seek target, and the next read returns the bytes there."""
    data = io.BytesIO()
    payload = os.urandom(3_000_000)
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as writer:
        writer.writestr("m", payload)
    src = _FailsOnceWhenArmed(data.getvalue())
    with (
        open_archive(src, seekable_members=True) as reader,
        reader.open("m") as stream,
    ):
        assert stream.read(10) == payload[:10]
        assert stream.seek(2_500_000) == 2_500_000
        src.armed = True
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        assert stream.tell() == 2_500_000
        assert stream.read(4) == payload[2_500_000:2_500_004]


def test_tell_after_a_failed_conclusion_restore_is_the_callers_position() -> None:
    """S79-C7 (proof P3): when the conclusion's restore seek fails, tell() still
    reports where the caller seeked."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthSeekFails(b"abcdef", fail_at=3)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.read(2) == b"ab"
        src.seeks = 0  # 1: the caller's seek(8), 2: to the gap, 3: the restore
        assert stream.seek(8) == 8
        with pytest.raises(OSError, match="transient seek failure"):
            stream.read(1)
        assert stream.tell() == 8
        assert stream.read(1) == b""
        assert stream.tell() == 8


class _ReadAndSeekFail(io.BytesIO):
    """A source whose ``read_fails``-th read and ``seek_fails``-th seek each raise once,
    before moving. Seeks are counted once ``seeks`` is set."""

    def __init__(self, data: bytes, read_fails: int, seek_fails: int) -> None:
        super().__init__(data)
        self.read_fails = read_fails
        self.seek_fails = seek_fails
        self.reads = 0
        self.seeks: int | None = None

    def read(self, size: int | None = -1, /) -> bytes:
        self.reads += 1
        if self.reads == self.read_fails:
            raise OSError("transient source failure")
        return super().read(size)

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if self.seeks is not None:
            self.seeks += 1
            if self.seeks == self.seek_fails:
                raise OSError("transient seek failure")
        return super().seek(offset, whence)


@pytest.mark.parametrize(("offset", "whence"), [(0, 1), (0, 0)])
def test_a_failed_seek_that_did_not_move_keeps_the_held_bytes(
    offset: int, whence: int
) -> None:
    """S79-C7 (review K7): a seek that raised without moving the source leaves the
    caller where it was: the bytes held for a retry stay, and are read next."""
    from archivey.internal.streams.verify import _SIZED_DRAIN_CHUNK, VerifyingStream
    from archivey.types import HashAlgorithm

    payload = os.urandom(2 * _SIZED_DRAIN_CHUNK + 1000)
    src = _ReadAndSeekFail(payload, read_fails=2, seek_fails=1)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(payload)}, expected_size=len(payload)
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read()
        src.seeks = 0
        with pytest.raises(OSError, match="transient seek failure"):
            stream.seek(offset, whence)
        assert stream.tell() == 0
        assert stream.read() == payload


def test_a_failed_seek_that_did_not_move_keeps_the_conclusion_target() -> None:
    """S79-C7 (review K7): after a failed gap read, a seek that raised without moving
    the source leaves tell() at the caller's position."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _ReadAndSeekFail(b"abcdef", read_fails=2, seek_fails=3)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.read(2) == b"ab"
        src.seeks = 0  # 1: the caller's seek(6), 2: to the gap, 3: seek(0, SEEK_CUR)
        assert stream.seek(6) == 6
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        assert stream.tell() == 6
        with pytest.raises(OSError, match="transient seek failure"):
            stream.seek(0, 1)
        assert stream.tell() == 6
        assert stream.read(1) == b""


@pytest.mark.parametrize(("offset", "whence"), [(14, 0), (0, 2)])
def test_a_seek_past_the_end_after_a_failed_probe_still_refuses_the_overrun(
    offset: int, whence: int
) -> None:
    """S79-C7 (proof P5): the owed over-run probe runs at the declared size, also after
    a seek past it: the bytes past the size are refused, not handed over."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = b"0123456789ab"
    src = _NthReadFails(body + b"XX", fail_at=2)  # 1: the body, 2: the probe
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(body)}, expected_size=len(body)
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(12)
        stream.seek(offset, whence)
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read()


def test_a_seek_after_a_crc_verdict_reads_the_prefix_again() -> None:
    """S79-C8 (proof P4): after a CRC verdict, a seek restarts reading (the prefix
    reads again), and the verdict comes back at the read that reaches the end."""
    payload = b"hello world, unique payload"
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as writer:
        writer.writestr("m", payload)
    damaged = data.getvalue().replace(payload, b"hello world, Unique payload", 1)
    with (
        open_archive(io.BytesIO(damaged), seekable_members=True) as reader,
        reader.open("m") as stream,
    ):
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read()
        assert stream.seek(3) == 3
        assert stream.read(4) == b"lo w"
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read()


def test_a_standalone_verifier_reads_the_prefix_again_after_a_seek() -> None:
    """S79-C8 (proof P4): the standalone verifier follows the same rule as the member
    stream: a seek ends the immediate replay, and the read that reaches the end
    raises the verdict again."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    with VerifyingStream(
        io.BytesIO(b"abcdef"), {HashAlgorithm.CRC32: b"\0" * 4}, expected_size=6
    ) as stream:
        with pytest.raises(CorruptionError):
            stream.read()
        with pytest.raises(CorruptionError):
            stream.read(1)
        assert stream.seek(2) == 2
        assert stream.read(2) == b"cd"
        with pytest.raises(CorruptionError):
            stream.read(2)
        with pytest.raises(CorruptionError):
            stream.read(2)


def test_a_seek_after_an_overrun_verdict_raises_that_verdict_again() -> None:
    """S79-C8 (review K8): after a seek, the read that reaches the end raises the kept
    verdict itself, not a digest mismatch made up from the bytes past the size."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = b"0123456789ab"
    with VerifyingStream(
        io.BytesIO(body + b"XXXX"),
        {HashAlgorithm.CRC32: _crc(body)},
        expected_size=len(body),
    ) as stream:
        for _ in range(2):
            with pytest.raises(CorruptionError, match="exceeds its declared size"):
                stream.read()
        assert stream.seek(3) == 3
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read(100)
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read(1)


def test_a_raised_seek_that_did_not_move_warns_of_no_rewind() -> None:
    """S79-C7 (review K9): the rewind check compares the inner's positions, not the
    caller's position (behind the inner by the held bytes) with the inner's."""
    payload = os.urandom(200_000)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as writer:
        writer.writestr("m", payload)
    data.seek(0)
    with (
        open_archive(data, seekable_members=True) as reader,
        reader.open("m") as stream,
    ):
        assert stream.read(150_000) == payload[:150_000]
        impl = stream
        inner = impl._data(impl._inner)  # type: ignore[attr-defined]
        verifier = impl._verifier  # type: ignore[attr-defined]
        here = inner.tell()
        # As a read that failed after taking 100,000 bytes leaves it: held for the
        # retry.
        verifier._owed = _Owed(held=payload[50_000:150_000])
        warned: list[tuple[int, int]] = []
        impl._maybe_warn_rewind = lambda before, after: warned.append((before, after))  # type: ignore[attr-defined]
        impl._rewind_quiet = False  # type: ignore[attr-defined]
        impl._note_raised_seek(inner, here)  # type: ignore[attr-defined]
        assert warned == [(here, here)]


def test_tell_after_a_failed_final_seek_of_a_read_through_is_the_target() -> None:
    """S79-C7 (proof P6): the read-through's last step, the seek to the caller's
    target, keeps the read-through due when it fails, so tell() stays the target."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    class Resumable(_NthSeekFails):
        def nearest_resume_offset(self, target: int) -> int:
            return 0

    src = Resumable(b"abcdefghi", fail_at=1)
    with VerifyingStream(src, {HashAlgorithm.CRC32: _crc(b"abcdefghi")}) as stream:
        assert stream.read(4) == b"abcd"
        assert stream.seek(12) == 12
        src.seeks = 0  # 1: the read-through's seek to the target
        with pytest.raises(OSError, match="transient seek failure"):
            stream.read(1)
        assert stream.tell() == 12
        assert stream.read(1) == b""


@pytest.mark.parametrize("keep_chunks", [False, True])
def test_a_read_after_a_seek_past_an_overrun_verdict_stops_at_the_declared_size(
    keep_chunks: bool,
) -> None:
    """S79-C8 (proof P7): after an over-run verdict and a seek, no read hands over a
    byte past the declared size, also under returns_failed_chunk."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = b"abcdefg"
    with VerifyingStream(
        io.BytesIO(body + b"XXX"),
        {HashAlgorithm.CRC32: _crc(body)},
        expected_size=len(body),
    ) as stream:
        stream._verifier.returns_failed_chunk = keep_chunks
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read()
        assert stream.seek(5) == 5
        if keep_chunks:
            assert stream.read(5) == b"fg"
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read(5)


def test_a_read_to_the_end_after_the_length_verdict_drains_in_bounded_steps() -> None:
    """S79-C7 (Antigravity A1): after the length verdict, a read to the end reads the
    declared remainder in bounded steps, not as one read of a header's size: it
    raises the kept TruncatedError again, not a MemoryError."""
    from archivey.internal.streams.verify import VerifyingStream

    inner = io.BufferedReader(io.BytesIO(b"hello"))  # type: ignore[arg-type]
    with VerifyingStream(inner, {}, expected_size=10**12) as stream:
        with pytest.raises(TruncatedError):
            stream.read()
        assert stream.seek(1) == 1
        with pytest.raises(TruncatedError, match="5 of 1000000000000"):
            stream.read()


def test_held_bytes_of_a_failed_chunk_come_before_its_verdict() -> None:
    """S79-C7 (Antigravity A2): under returns_failed_chunk, a retry that asks for fewer
    bytes than were held gets the rest of them before the verdict."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthReadFails(b"abcdef", fail_at=2)  # 1: the body, 2: the probe
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: b"\0" * 4}, expected_size=6
    ) as stream:
        stream._verifier.returns_failed_chunk = True
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(6)
        assert stream.read(2) == b"ab"
        assert stream.read(2) == b"cd"
        assert stream.read(2) == b"ef"
        with pytest.raises(CorruptionError, match="Digest mismatch"):
            stream.read(2)


def test_a_conclusion_retried_at_the_declared_size_forgets_its_restore_target() -> None:
    """S79-C7 (Antigravity A3): a conclusion that finishes on a retry leaves no restore
    target behind, also when the retry no longer needed the gap read."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    src = _NthReadFails(b"abcdef", fail_at=2)  # 1: the gap, 2: the probe
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.seek(6) == 6
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(1)
        assert stream.read(1) == b""
        assert stream._verifier._owed is None
        assert stream.seek(2) == 2
        assert stream.tell() == 2


def test_a_retry_after_a_source_error_in_a_concluded_drain_returns_the_rest() -> None:
    """S79-C7 (review K10): a read(-1) after the conclusion drains in bounded steps;
    when a later step fails on the source, the steps already read are the retry's, so
    the retry returns the whole rest and the position stays where the read began."""
    from archivey.internal.streams.verify import _SIZED_DRAIN_CHUNK, VerifyingStream
    from archivey.types import HashAlgorithm

    payload = os.urandom(3 * _SIZED_DRAIN_CHUNK)
    src = _NthReadFails(payload, fail_at=0)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(payload)}, expected_size=len(payload)
    ) as stream:
        assert stream.read() == payload
        assert stream.seek(1) == 1
        src.fail_at = src.reads + 2  # the second step of the next drain
        with pytest.raises(OSError, match="transient source failure"):
            stream.read()
        assert stream.tell() == 1
        assert stream.read() == payload[1:]
        assert stream.tell() == len(payload)
        assert stream.read() == b""


def test_a_seek_that_fails_without_moving_keeps_a_deferred_seek() -> None:
    """A failed call changes nothing: a seek that raises before the inner moved leaves
    a deferred forward seek due, so tell() stays its target and the next read hashes
    the skipped bytes and checks the CRC."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    class Resumable(_NthSeekFails):
        def nearest_resume_offset(self, target: int) -> int:
            return 0

    body = b"abcdefghi"
    src = Resumable(body, fail_at=1)
    with VerifyingStream(src, {HashAlgorithm.CRC32: _crc(body)}) as stream:
        assert stream.read(4) == b"abcd"
        assert stream.seek(6) == 6  # deferred: the inner stays at 4
        src.seeks = 0  # 1: the inner seek of the backward seek below
        with pytest.raises(OSError, match="transient seek failure"):
            stream.seek(2)
        assert stream.tell() == 6
        assert stream.read() == b"ghi"
        assert stream._verifier._digest_matched


def test_a_decode_to_that_fails_without_moving_keeps_a_deferred_seek() -> None:
    """As for a seek: a decode_to that raises before the inner moved leaves a deferred
    forward seek due."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    class Resumable(_NthSeekFails):
        def nearest_resume_offset(self, target: int) -> int:
            return 0

    body = b"abcdefghi"
    src = Resumable(body, fail_at=1)
    with VerifyingStream(src, {HashAlgorithm.CRC32: _crc(body)}) as stream:
        assert stream.read(4) == b"abcd"
        assert stream.seek(6) == 6  # deferred: the inner stays at 4
        src.seeks = 0  # 1: the inner seek of decode_to below
        with pytest.raises(OSError, match="transient seek failure"):
            stream.decode_to(8)
        assert stream.tell() == 6
        assert stream.read() == b"ghi"
        assert stream._verifier._digest_matched


class _TellFailsWhenArmed(io.BytesIO):
    """A resumable source whose tell() raises while armed."""

    armed = False

    def tell(self) -> int:
        if self.armed:
            raise OSError("tell not available")
        return super().tell()

    def nearest_resume_offset(self, target: int) -> int:
        return 0


def test_tell_while_a_read_through_is_due_does_not_ask_the_source() -> None:
    """While a deferred forward seek is due, tell() is its target: the verifier knows
    it, so it does not ask the source where it is."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = b"abcdefghi"
    src = _TellFailsWhenArmed(body)
    with VerifyingStream(src, {HashAlgorithm.CRC32: _crc(body)}) as stream:
        assert stream.read(4) == b"abcd"
        assert stream.seek(6) == 6  # deferred: the inner stays at 4
        src.armed = True
        assert stream.tell() == 6
        src.armed = False
        assert stream.read() == b"ghi"
        assert stream._verifier._digest_matched


def test_tell_while_a_restore_seek_is_owed_does_not_ask_the_source() -> None:
    """While a failed conclusion still owes its restore seek, tell() is the caller's
    position without asking the source."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    class Source(_NthSeekFails):
        armed = False

        def tell(self) -> int:
            if self.armed:
                raise OSError("tell not available")
            return super().tell()

    src = Source(b"abcdef", fail_at=3)
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: _crc(b"abcdef")}, expected_size=6
    ) as stream:
        assert stream.read(2) == b"ab"
        src.seeks = 0  # 1: the caller's seek(8), 2: to the gap, 3: the restore
        assert stream.seek(8) == 8
        with pytest.raises(OSError, match="transient seek failure"):
            stream.read(1)
        src.armed = True
        assert stream.tell() == 8


def test_a_verdict_traceback_does_not_pin_the_withheld_bytes() -> None:
    """A read that reaches the declared size and whose over-run probe meets a source
    error holds the read for the retry; the retry's digest verdict withholds them.
    No frame on that verdict's traceback keeps the withheld bytes alive."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = os.urandom(1 << 20)
    src = _NthReadFails(body, fail_at=2)  # 1: the body, 2: the probe
    with VerifyingStream(
        src, {HashAlgorithm.CRC32: b"\0" * 4}, expected_size=len(body)
    ) as stream:
        with pytest.raises(OSError, match="transient source failure"):
            stream.read(len(body))
        with pytest.raises(CorruptionError) as caught:
            stream.read(10)
        pinned = []
        tb = caught.value.__traceback__
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == __file__:
                tb = tb.tb_next  # this test's own frame holds the body
                continue
            for name, value in tb.tb_frame.f_locals.items():
                if (isinstance(value, bytes) and len(value) >= len(body) // 2) or (
                    isinstance(value, _Owed) and len(value.held) >= len(body) // 2
                ):
                    pinned.append((tb.tb_frame.f_code.co_name, name))
            tb = tb.tb_next
        assert pinned == []


def test_an_interrupted_seek_that_moved_the_inner_is_followed() -> None:
    """A Ctrl-C from an inner seek that already moved: the verifier follows the inner
    as for any other raise, so a deferred seek is dropped, tell() is where the inner
    stopped, and the next read hashes the bytes it returns (no false CRC verdict)."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = bytes(range(97, 117))

    class Interrupting(io.BytesIO):
        armed = False

        def nearest_resume_offset(self, target: int) -> int:
            return 0

        def seek(self, offset: int, whence: int = 0, /) -> int:
            if self.armed:
                self.armed = False
                super().seek(1)  # restarted and decoded one byte, then Ctrl-C
                raise KeyboardInterrupt
            return super().seek(offset, whence)

    src = Interrupting(body)
    with VerifyingStream(src, {HashAlgorithm.CRC32: _crc(body)}) as stream:
        assert stream.read(4) == body[:4]
        assert stream.seek(10) == 10  # deferred: the inner stays at 4
        src.armed = True
        with pytest.raises(KeyboardInterrupt):
            stream.seek(2)
        assert stream.tell() == 1
        assert stream.read() == body[1:]


def test_a_paused_digest_verdict_does_not_pin_the_withheld_read() -> None:
    """The read after the length verdict that completes a paused hash and finds a
    mismatch withholds its bytes: no frame on the verdict's traceback keeps them."""
    from archivey.internal.streams.verify import VerifyingStream
    from archivey.types import HashAlgorithm

    body = os.urandom(1 << 20)
    with VerifyingStream(io.BytesIO(body), {HashAlgorithm.CRC32: b"\0" * 4}) as stream:
        assert stream.read(10) == body[:10]
        stream.seek(20)  # a jump: the CRC pauses
        assert stream.read() == body[20:]  # the length concludes
        stream.seek(10)
        with pytest.raises(CorruptionError) as caught:
            stream.read()
        pinned = []
        tb = caught.value.__traceback__
        while tb is not None:
            if tb.tb_frame.f_code.co_filename != __file__:
                for name, value in tb.tb_frame.f_locals.items():
                    if isinstance(value, bytes) and len(value) >= len(body) // 2:
                        pinned.append((tb.tb_frame.f_code.co_name, name))
            tb = tb.tb_next
        assert pinned == []
