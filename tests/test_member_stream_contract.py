"""Cross-format contract for an opened member stream (``reader.open(member)``).

The per-format test files each check their backend's metadata mapping; this suite instead
asserts the *uniform* behaviour every backend's member stream must share, exercised against
a small **real** archive of each implemented format. It is the v2 stand-in for the kind of
all-formats consistency the frozen DEV oracle used to provide, scoped to the member-read
contract.

The payload is deliberately small (well under a 2 KiB ISO sector and not block-aligned), so
a backend that over-reads — e.g. a ``readinto`` that walks past the logical end into a
container's padding — is caught rather than masked by alignment.
"""

from __future__ import annotations

import gzip
import io
import os
import tarfile
import traceback
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveStream,
    ArchiveyConfig,
    ArchiveyUsageError,
    open_archive,
    open_pipe,
)
from archivey.config import AcceleratorMode
from archivey.core import list_known_formats
from archivey.cost import StreamCapability
from archivey.exceptions import CorruptionError, StreamNotSeekableError, TruncatedError
from archivey.internal.open_names import core_names
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    MemberType,
    StreamFormat,
    Verification,
)
from tests import moved_formats
from tests.conftest import (
    assert_raised_again,
    requires,
    requires_for,
    requires_zstd,
)
from tests.corruption_util import raises_corruption_not_truncation
from tests.sample_archives import (
    CORPUS,
    FORMAT_KEYS,
    CorpusEntry,
    corpus_archive_path,
    skip_unless_runnable,
)
from tests.streams_util import (
    DOT_Z,
    NonSeekableBytesIO,
    assert_non_integer_read_is_type_error,
    assert_non_integer_seek_is_type_error,
    assert_oversized_read_is_overflow_error,
    assert_seek_underflow_matches_bytesio,
    assert_unknown_whence_is_value_error,
)

CONTENT = b"The quick brown fox jumps over.\n"  # 32 bytes; < one ISO sector
MEMBER = "data.txt"

# Seek tests declare SEEKABLE; other contract tests use the default forward-only streams.

# A builder makes a small archive holding one ``MEMBER`` with ``CONTENT`` and returns the
# (source, member-name) pair to open. Source may be a path or directory.
Builder = Callable[[Path], tuple[Path, str]]


def _directory(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "dir"
    root.mkdir()
    (root / MEMBER).write_bytes(CONTENT)
    return root, MEMBER


def _zip_deflated(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(MEMBER, CONTENT)
    return path, MEMBER


def _zip_stored(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "stored.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        z.writestr(MEMBER, CONTENT)
    return path, MEMBER


def _tar(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as t:
        info = tarfile.TarInfo(MEMBER)
        info.size = len(CONTENT)
        t.addfile(info, io.BytesIO(CONTENT))
    return path, MEMBER


def _tar_gz(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as t:
        info = tarfile.TarInfo(MEMBER)
        info.size = len(CONTENT)
        t.addfile(info, io.BytesIO(CONTENT))
    return path, MEMBER


def _gzip(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "data.txt.gz"
    with gzip.open(path, "wb") as f:
        f.write(CONTENT)
    return path, MEMBER  # single-file member name inferred from the source filename


def _sevenzip(tmp_path: Path) -> tuple[Path, str]:
    import py7zr

    path = tmp_path / "a.7z"
    with py7zr.SevenZipFile(path, "w") as z:
        z.writestr(CONTENT, MEMBER)
    return path, MEMBER


def _iso(tmp_path: Path) -> tuple[Path, str]:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    iso.add_fp(io.BytesIO(CONTENT), len(CONTENT), "/DATA.TXT;1", rr_name=MEMBER)
    path = tmp_path / "a.iso"
    iso.write(str(path))
    iso.close()
    return path, MEMBER


@pytest.fixture(
    params=[
        pytest.param(_directory, id="directory"),
        pytest.param(_zip_deflated, id="zip_deflated"),
        pytest.param(_zip_stored, id="zip_stored"),
        pytest.param(_tar, id="tar"),
        pytest.param(_tar_gz, id="tar_gz"),
        pytest.param(_gzip, id="gzip"),
        pytest.param(_sevenzip, id="sevenzip", marks=requires("py7zr")),
        pytest.param(_iso, id="iso", marks=requires("pycdlib")),
    ]
)
def member(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Path, str]:
    builder: Builder = request.param
    return builder(tmp_path)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@requires_for("archivey_disk_images", "iso")
def test_read_more_than_available_returns_all(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        # A read size far beyond the member length returns exactly the member's bytes.
        assert f.read(10_000) == CONTENT


@requires_for("archivey_disk_images", "iso")
def test_read_at_eof_returns_empty(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        assert f.read() == CONTENT
        assert f.read() == b""
        assert f.read(64) == b""


@requires_for("archivey_disk_images", "iso")
def test_read_none_reads_to_eof(member: tuple[Path, str]) -> None:
    # ``None`` means "to EOF" on every ``io`` stream (S28-K3); it used to raise TypeError.
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        assert f.read(None) == CONTENT
        assert f.read(None) == b""


@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED],
    ids=["stored", "deflated"],
)
def test_content_verdict_keeps_raising_after_a_seek_back(compression: int) -> None:
    """A stream that raised a content verdict raises it again until the caller seeks,
    and after a seek the read that reaches the end raises it again.

    It used to raise once: a caller who caught the CRC mismatch and seeked back read
    the whole damaged member with no error (S28-K1). A seek still restarts the decode,
    so the prefix reads again, as for a truncated stream.
    """
    payload = os.urandom(3000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    # Flip the stored CRC (central directory and local header), so the data decodes
    # cleanly and only the digest at the end objects.
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        at = blob.index(sig) + off
        blob[at] ^= 0x01
    with open_archive(io.BytesIO(bytes(blob)), seekable_members=True) as ar:
        stream = ar.open("a.bin")
        with raises_corruption_not_truncation() as first:
            stream.read()
        with raises_corruption_not_truncation() as again:
            stream.read(10)
        assert_raised_again(again.value, first.value)
        stream.seek(0)
        assert stream.read(10) == payload[:10]
        with raises_corruption_not_truncation() as after:
            stream.read()
        assert_raised_again(after.value, first.value)
        stream.seek(0)
        with raises_corruption_not_truncation():
            while stream.read(1000):
                pass
        # A read that asks for exactly what is left returns in full, and still reaches
        # the damage: the seek gave up the digest check, so this gate is all there is.
        stream.seek(0)
        with raises_corruption_not_truncation() as whole:
            stream.read(len(payload))
        assert_raised_again(whole.value, first.value)
        stream.seek(0)
        with raises_corruption_not_truncation():
            stream.readinto(bytearray(len(payload)))
        # Each raise resets the traceback to where the damage was found, so a retry
        # loop does not grow it (and the frames it keeps alive) without bound.
        depths = []
        for _ in range(20):
            with raises_corruption_not_truncation() as retry:
                stream.read()
            depths.append(len(traceback.extract_tb(retry.value.__traceback__)))
        assert len(set(depths)) == 1
        stream.close()


@pytest.mark.parametrize("streaming", [False, True], ids=["open", "stream_members"])
def test_read_zero_is_a_no_op_that_never_raises_a_verdict(streaming: bool) -> None:
    """``read(0)`` returns ``b""`` and ``readinto`` of an empty buffer ``0``, as on any
    ``io`` stream, before the first read and after a content verdict. The verdict
    waits for the next read that asks for bytes, which raises it again with the same
    arguments. On a lazy ``stream_members()`` stream, ``read(0)`` does not open the
    member (no password prompt); ``read(1)`` does."""
    payload = os.urandom(3000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    blob[blob.index(b"PK\x03\x04") + 30 + len("a.bin")] ^= 0xFF  # first data byte
    with open_archive(io.BytesIO(bytes(blob)), streaming=streaming) as ar:
        members = iter(ar.stream_members()) if streaming else None
        stream = next(members)[1] if members is not None else ar.open("a.bin")
        assert stream.read(0) == b""
        assert stream.readinto(bytearray()) == 0
        if streaming:
            # A stream primitive's state: the lazy open has not run.
            assert stream._inner is None
        with raises_corruption_not_truncation() as first:
            stream.read(1)
        assert stream.read(0) == b""
        assert stream.readinto(bytearray()) == 0
        with raises_corruption_not_truncation() as again:
            stream.read(1)
        assert again.value.args == first.value.args
        assert stream._inner is not None
        stream.close()
        with pytest.raises(ValueError):
            stream.read(0)


@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED],
    ids=["stored", "deflated"],
)
@pytest.mark.parametrize("chunk", [-1, 1000], ids=["read-all", "chunked"])
def test_tell_after_a_withheld_read_counts_only_delivered_bytes(
    compression: int, chunk: int
) -> None:
    """After a read that raises a content verdict and withholds its bytes, ``tell()``
    is the count of bytes the caller received, on every stream: the rule the
    accelerated decoder already follows. It used to be the declared size, past bytes
    the caller never got. ``seek(0, SEEK_CUR)`` agrees with it, and a seek moves on
    from the new position as usual."""
    payload = os.urandom(3000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        at = blob.index(sig) + off
        blob[at] ^= 0x01
    with open_archive(io.BytesIO(bytes(blob)), seekable_members=True) as ar:
        stream = ar.open("a.bin")
        got = 0
        with raises_corruption_not_truncation():
            while data := stream.read(chunk):
                got += len(data)
                if chunk < 0:
                    break
        assert got < len(payload)
        assert stream.tell() == got
        with raises_corruption_not_truncation():
            stream.read(10)
        assert stream.tell() == got
        assert stream.seek(0, io.SEEK_CUR) == got
        assert stream.seek(5) == 5
        assert stream.tell() == 5
        assert stream.read(10) == payload[5:15]
        assert stream.tell() == 15
        with raises_corruption_not_truncation():
            stream.read()
        assert stream.tell() == 15
        stream.close()


@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED],
    ids=["stored", "deflated"],
)
def test_tell_counts_the_bytes_a_keeping_read_returned(compression: int) -> None:
    """At ``recover_partial_data="all"``, ``read()`` over a bad CRC returns every byte
    and the next read raises. ``tell()`` counts the returned bytes after both calls,
    and ``seek(0, SEEK_CUR)`` agrees (review K1 on the tell() fix: it reported 0)."""
    payload = os.urandom(3000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        at = blob.index(sig) + off
        blob[at] ^= 0x01
    config = ArchiveyConfig(recover_partial_data="all")
    with open_archive(
        io.BytesIO(bytes(blob)), seekable_members=True, config=config
    ) as ar:
        stream = ar.open("a.bin")
        data = stream.read()
        assert data == payload
        assert stream.tell() == len(data)
        with raises_corruption_not_truncation():
            stream.read(10)
        assert stream.tell() == len(data)
        assert stream.seek(0, io.SEEK_CUR) == len(data)
        assert stream.seek(-10, io.SEEK_CUR) == len(data) - 10
        assert stream.read(10) == payload[-10:]
        stream.close()


def test_a_seek_to_the_reported_position_after_a_verdict_is_no_rewind() -> None:
    """After a chunked read raises the CRC verdict and withholds its chunk, the inner
    sits past the position ``tell()`` reports. ``seek(0, SEEK_CUR)`` there is a seek
    to where the caller stands: no ``STREAM_REWIND_REDECOMPRESSES`` report, which
    describes the caller's access pattern (proof pass P1 on the tell() fix). A real
    backward seek from there is still reported, from the caller's position."""
    from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
    from archivey.exceptions import DiagnosticRaisedError

    payload = os.urandom(1 << 16) * 48  # 3 MiB, over the rewind report's threshold
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        at = blob.index(sig) + off
        blob[at] ^= 0x01
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.STREAM_REWIND_REDECOMPRESSES}
        )
    )
    with open_archive(
        io.BytesIO(bytes(blob)), seekable_members=True, config=config
    ) as ar:
        stream = ar.open("a.bin")
        got = 0
        with raises_corruption_not_truncation():
            while data := stream.read(1 << 20):
                got += len(data)
        assert stream.tell() == got
        assert stream.seek(0, io.SEEK_CUR) == got
        assert stream.seek(got) == got
        with pytest.raises(DiagnosticRaisedError) as info:
            stream.seek(0)
        assert info.value.diagnostic.context.from_offset == got
        stream.close()


def test_tell_after_a_verdict_follows_a_seek_that_moved_and_raised() -> None:
    """A seek that moves the inner and then raises a source error (not a verdict)
    leaves the caller where the inner stopped. A later verdict keeps ``tell()`` there
    plus the bytes read since, not where the last successful seek put it (cold review
    A1 on the tell() fix: it jumped back to 110)."""
    from archivey import open_stream

    payload = os.urandom(1 << 21)
    blob = bytearray(gzip.compress(payload, compresslevel=1))
    blob[-8] ^= 0x01  # the CRC-32 in the gzip trailer

    class Flaky(io.BytesIO):
        fail_at: int | None = None

        def read(self, n: int | None = -1, /) -> bytes:
            if self.fail_at is not None and self.tell() >= self.fail_at:
                self.fail_at = None
                raise OSError("transient")
            return super().read(n)

        def readinto(self, b: Any, /) -> int:
            data = self.read(len(b))
            b[: len(data)] = data
            return len(data)

    source = Flaky(bytes(blob))
    stream = open_stream(source, format="gz", seekable=True)
    assert len(stream.read(100)) == 100
    source.fail_at = len(blob) // 2
    with pytest.raises(OSError, match="transient"):
        stream.seek(0, io.SEEK_END)
    moved_to = stream.tell()
    assert moved_to > 100
    assert stream.read(10) == payload[moved_to : moved_to + 10]
    assert stream.tell() == moved_to + 10
    with pytest.raises(CorruptionError):
        stream.read()
    assert stream.tell() == moved_to + 10
    assert stream.seek(0, io.SEEK_CUR) == moved_to + 10
    stream.close()


def test_a_cut_tar_gz_member_keeps_raising_after_a_seek_back(tmp_path: Path) -> None:
    """The rule above holds for a cut .tar.gz member, whose archive-level codec stream
    does not repeat its own verdict: the member stream does."""
    payload = os.urandom(200_000)
    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as t:
        info = tarfile.TarInfo("a")
        info.size = len(payload)
        t.addfile(info, io.BytesIO(payload))
    path.write_bytes(path.read_bytes()[:10_000])
    with (
        open_archive(path, seekable_members=True) as ar,
        ar.open("a") as stream,
    ):
        got = bytearray()
        with pytest.raises(TruncatedError) as first:
            while block := stream.read(1024):
                got += block
        assert got and bytes(got) == payload[: len(got)]
        with pytest.raises(TruncatedError) as again:
            stream.read(10)
        assert_raised_again(again.value, first.value)
        stream.seek(0)
        assert stream.read(10) == payload[:10]
        with pytest.raises(TruncatedError) as after:
            while stream.read(1024):
                pass
        assert_raised_again(after.value, first.value)


@pytest.mark.parametrize("first_read", ["read", "read-size", "readinto-size"])
def test_a_kept_verdict_does_not_keep_the_withheld_member_alive(
    first_read: str,
) -> None:
    """The verdict keeps its first traceback, and that must not pin the member's bytes.

    Every read shape that reaches the end holds the member in a local when the digest
    check raises; the frame it raised from stays reachable from the kept traceback
    (S28-K17, S28-K21).
    """
    payload = os.urandom(1 << 20)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("a.bin", payload)
    blob = bytearray(buf.getvalue())
    for sig, off in ((b"PK\x01\x02", 16), (b"PK\x03\x04", 14)):
        blob[blob.index(sig) + off] ^= 0x01
    with open_archive(io.BytesIO(bytes(blob)), seekable_members=True) as ar:
        stream = ar.open("a.bin")
        # The caller's own readinto buffer is in the frames as an argument, as in any
        # traceback; it is theirs, not the withheld member.
        buffer = bytearray(len(payload))
        with raises_corruption_not_truncation() as caught:
            if first_read == "read":
                stream.read()
            elif first_read == "read-size":
                stream.read(len(payload))
            else:
                stream.readinto(buffer)
        tb = caught.value.__traceback__
        biggest = 0
        while tb is not None:
            if "tests" in Path(tb.tb_frame.f_code.co_filename).parts:
                tb = tb.tb_next  # this test's own frame holds the payload, rightly
                continue
            for value in tb.tb_frame.f_locals.values():
                if value is buffer:
                    continue
                if isinstance(value, (bytes, bytearray)):
                    biggest = max(biggest, len(value))
                elif isinstance(value, list):
                    biggest = max(
                        biggest,
                        sum(len(v) for v in value if isinstance(v, (bytes, bytearray))),
                    )
            tb = tb.tb_next
        assert biggest < len(payload) // 2
        stream.close()


@requires_for("archivey_disk_images", "iso")
def test_readinto_oversized_buffer_truncates_at_eof(member: tuple[Path, str]) -> None:
    # readinto into a buffer larger than the remaining data must return the actual byte
    # count (not the buffer size) and fill only those bytes — never reading into a
    # container's sector/block padding past the member's logical end.
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        buf = bytearray(10_000)
        n = f.readinto(buf)
        assert n == len(CONTENT)
        assert bytes(buf[:n]) == CONTENT
        # A second readinto at EOF fills nothing.
        assert f.readinto(bytearray(64)) == 0


@requires_for("archivey_disk_images", "iso")
def test_piecewise_read_then_eof(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        first = f.read(5)
        assert first == CONTENT[:5]
        assert first + f.read() == CONTENT
        assert f.read(1) == b""


# ---------------------------------------------------------------------------
# Seekability capability: off by default, on (and working) with MemberStreams.SEEKABLE
# ---------------------------------------------------------------------------


@requires_for("archivey_disk_images", "iso")
def test_default_open_is_not_seekable(member: tuple[Path, str]) -> None:
    # Without the SEEKABLE capability every backend hands out a forward-only stream.
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        assert f.seekable() is False
        with pytest.raises((io.UnsupportedOperation, ValueError)):
            f.seek(0)


@requires_for("archivey_disk_images", "iso")
def test_seekable_flag_enables_forward_and_backward_seek(
    member: tuple[Path, str],
) -> None:
    # With the capability the stream reports seekable and seeking actually works both
    # ways (backward seeks may re-decode from the start; the caller accepted that cost).
    source, name = member
    with open_archive(source, seekable_members=True) as ar, ar.open(name) as f:
        assert f.seekable() is True
        assert f.read() == CONTENT
        f.seek(0)  # backward to the start
        assert f.read() == CONTENT
        f.seek(10)  # forward into the middle
        assert f.read() == CONTENT[10:]
        assert f.tell() == len(CONTENT)


@requires_for("archivey_disk_images", "iso")
def test_seek_past_end_then_read_returns_empty(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source, seekable_members=True) as ar, ar.open(name) as f:
        if not f.seekable():
            pytest.skip("member stream is not seekable")
        f.seek(len(CONTENT) + 100)
        assert f.read() == b""
        assert f.read(64) == b""


@requires_for("archivey_disk_images", "iso")
def test_seek_to_start_rereads(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source, seekable_members=True) as ar, ar.open(name) as f:
        if not f.seekable():
            pytest.skip("member stream is not seekable")
        assert f.read(5) == CONTENT[:5]
        f.seek(0)
        assert f.read() == CONTENT


@requires_for("archivey_disk_images", "iso")
def test_seek_underflow_matches_bytesio(member: tuple[Path, str]) -> None:
    source, name = member
    with open_archive(source, seekable_members=True) as ar, ar.open(name) as f:
        if not f.seekable():
            pytest.skip("member stream is not seekable")
        if source.is_dir():
            # A directory member is the file itself, opened with open(): a relative seek
            # before its start raises OSError(EINVAL) as it does on any file.
            with pytest.raises(OSError):
                f.seek(-1, io.SEEK_CUR)
            # A negative SEEK_SET is refused before the file handle, as on every
            # other format.
            with pytest.raises(ValueError) as excinfo:
                f.seek(-1)
            assert type(excinfo.value) is ValueError
            assert_unknown_whence_is_value_error(f)
            return
        assert_seek_underflow_matches_bytesio(f)


_FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("archive", "member_name"),
    [
        pytest.param(
            "zipcrypto/check_byte_collision.zip", "deflated.txt", id="zipcrypto"
        ),
        pytest.param(
            "zipcrypto/check_byte_collision.zip", "stored.txt", id="zipcrypto_stored"
        ),
        pytest.param(
            "external/aes_ae1_pyzipper036.zip",
            "secret.txt",
            id="aes",
            marks=requires("cryptography"),
        ),
    ],
)
def test_encrypted_zip_seek_underflow_matches_bytesio(
    archive: str, member_name: str
) -> None:
    with (
        open_archive(
            _FIXTURES / archive, password="secret", seekable_members=True
        ) as ar,
        ar.open(member_name) as f,
    ):
        assert_seek_underflow_matches_bytesio(f)


# ---------------------------------------------------------------------------
# Corpus enrollment: MemberStreams.SEEKABLE is a guarantee, not a request mask
# ---------------------------------------------------------------------------
#
# The small `member` fixture above never included RAR, AES ZIP, or encrypted 7z,
# which is how the original holes survived. These rows come from CORPUS.

_BY_ID: dict[str, CorpusEntry] = {e.id: e for e in CORPUS}


@dataclass(frozen=True)
class _SeekSpec:
    """One corpus archive enrolled in the seekability matrix.

    ``packing``:
      stored — fail if the member is not only STORED (RAR urandom trap).
      compressed — fail if the member is only STORED (or packed size >= size).
      None — no packing assertion.
    """

    entry_id: str
    key: str
    packing: str | None = None


_SEEK_ARCHIVES: tuple[_SeekSpec, ...] = (
    # ZIP store / deflate / bzip2 / lzma
    _SeekSpec("zip-compression-methods", "zip"),
    # ZipCrypto (the decrypt stage rewinds, or decrypts what it skips)
    _SeekSpec("encrypted", "zip"),
    _SeekSpec("encrypted-mixed", "zip"),
    # WinZip AES (CTR restarts at the target block; the mixed archive's
    # plaintext member is per-file and seeks as an unencrypted one)
    _SeekSpec("encrypted", "zip-aes"),
    _SeekSpec("encrypted-mixed", "zip-aes"),
    # 7z solid LZMA2 (`basic`), stored COPY, solid PPMd, encrypted (now seeks).
    # Mixed 7z is archive-wide encryption: the corpus-plain file is encrypted too.
    _SeekSpec("basic", "7z"),
    _SeekSpec("sevenzip-stored", "7z", packing="stored"),
    _SeekSpec("sevenzip-ppmd", "7z"),
    _SeekSpec("encrypted", "7z"),
    _SeekSpec("encrypted-mixed", "7z"),
    _SeekSpec("encrypted-header", "7z"),
    # RAR stored (existing corpus is urandom/`basic` tiny files — both store)
    _SeekSpec("basic", "rar", packing="stored"),
    _SeekSpec("large", "rar", packing="stored"),
    # RAR genuinely compressed (new corpus row; not the stored slice path)
    _SeekSpec("compressed", "rar", packing="compressed"),
    # RAR encrypted goes through unrar, not an archivey decrypt wrapper.
    # Mixed RAR keeps a real plaintext member (per-member passwords).
    _SeekSpec("encrypted", "rar"),
    _SeekSpec("encrypted-mixed", "rar"),
    # TAR + compressed TAR + the original contract formats the hand list covered
    _SeekSpec("basic", "tar"),
    _SeekSpec("basic", "tar.gz"),
    _SeekSpec("basic", "tar.bz2"),
    _SeekSpec("basic", "tar.xz"),
    _SeekSpec("basic", "tar.zst"),
    _SeekSpec("basic", "tar.lz4"),
    _SeekSpec("basic", "tar.lz"),
    _SeekSpec("basic", "tar.zz"),
    _SeekSpec("basic", "tar.br"),
    _SeekSpec("basic-lzo", "tar.lzo"),
    _SeekSpec("basic", "dir"),
    _SeekSpec("basic", "iso"),
    _SeekSpec("basic", "iso-joliet"),
    _SeekSpec("single-file", "gz"),
    _SeekSpec("single-file", "bz2"),
    _SeekSpec("single-file", "xz"),
    _SeekSpec("single-file", "zst"),
    _SeekSpec("single-file", "lz4"),
    _SeekSpec("single-file", "lz"),
    _SeekSpec("single-file", "zz"),
    _SeekSpec("single-file", "br"),
    _SeekSpec("single-file", "lzo"),
    _SeekSpec("single-file-meta", "gz-meta"),
)


def _is_only_stored(member) -> bool:
    chain = member.compression
    return bool(chain) and all(c.algo is CompressionAlgorithm.STORED for c in chain)


def _seek_member_params() -> list:
    params = []
    for spec in _SEEK_ARCHIVES:
        entry = _BY_ID[spec.entry_id]
        if spec.key not in entry.formats:
            raise AssertionError(
                f"seek matrix names {spec.entry_id}/{spec.key} but that entry "
                f"is built as {entry.formats}"
            )
        for member in entry.members:
            if member.type is not MemberType.FILE:
                continue
            params.append(
                pytest.param(
                    spec,
                    member.name,
                    id=f"{spec.entry_id}/{spec.key}/{member.name}",
                )
            )
    return params


def _open_enrolled(
    spec: _SeekSpec, tmp_path: Path, *, seekable_members: bool, streaming: bool = False
):
    entry = _BY_ID[spec.entry_id]
    skip_unless_runnable(entry, spec.key)
    source = corpus_archive_path(entry, spec.key, tmp_path)
    return open_archive(
        source,
        seekable_members=seekable_members,
        streaming=streaming,
        password=list(entry.passwords) or None,
    )


def _resolve_file_member(ar, name: str):
    files = [m for m in ar.members() if m.is_file]
    matches = [m for m in files if m.name == name]
    if len(matches) == 1:
        return matches[0]
    # Single-file compressors infer the member name from the archive filename.
    if len(files) == 1:
        return files[0]
    pytest.fail(
        f"could not resolve file member {name!r}; have {[m.name for m in files]}"
    )


def _assert_packing(spec: _SeekSpec, member, *, name: str) -> None:
    if spec.packing is None:
        return
    algos = "+".join(c.algo.value for c in member.compression) or "(none)"
    if spec.packing == "stored":
        assert _is_only_stored(member), (
            f"{spec.entry_id}/{spec.key} {name!r} must be STORED for this row "
            f"(codec={algos}, packed={member.compressed_size}, size={member.size})"
        )
        return
    if spec.packing != "compressed":
        raise AssertionError(f"unknown packing {spec.packing!r}")
    packed_not_smaller = (
        member.compressed_size is not None
        and member.size is not None
        and member.size > 0
        and member.compressed_size >= member.size
    )
    if _is_only_stored(member) or packed_not_smaller:
        pytest.fail(
            f"{spec.entry_id}/{spec.key} {name!r} was stored; the compressed-RAR "
            f"row must not silently take the direct-slice path "
            f"(codec={algos}, packed={member.compressed_size}, size={member.size})"
        )


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_default_member_stream_is_not_seekable(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    with _open_enrolled(spec, tmp_path, seekable_members=False) as ar:
        member = _resolve_file_member(ar, member_name)
        _assert_packing(spec, member, name=member_name)
        with ar.open(member) as f:
            assert f.seekable() is False
            with pytest.raises((io.UnsupportedOperation, ValueError)):
                f.seek(0)


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_seekable_members_seek_and_reread(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    with _open_enrolled(spec, tmp_path, seekable_members=True) as ar:
        member = _resolve_file_member(ar, member_name)
        _assert_packing(spec, member, name=member_name)
        with ar.open(member) as f:
            assert f.seekable() is True
            data = f.read()
            f.seek(0)
            assert f.read() == data
            if not data:
                return
            mid = min(10, len(data) - 1)
            f.seek(mid)
            assert f.read() == data[mid:]
            assert f.tell() == len(data)


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_seek_underflow_matches_bytesio(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    # The same seek-before-start contract as the hand-built fixture above, over every
    # enrolled backend and codec path (RAR through unrar, 7z, encrypted ZIP, ...).
    with _open_enrolled(spec, tmp_path, seekable_members=True) as ar:
        member = _resolve_file_member(ar, member_name)
        with ar.open(member) as f:
            if spec.key == "dir":
                # A directory member is a real file: relative underflow is its OSError.
                # A negative SEEK_SET or unknown whence is refused before the file.
                with pytest.raises(OSError):
                    f.seek(-1, io.SEEK_CUR)
                with pytest.raises(ValueError) as excinfo:
                    f.seek(-1)
                assert type(excinfo.value) is ValueError
                assert_unknown_whence_is_value_error(f)
                return
            assert_seek_underflow_matches_bytesio(f)


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_non_integer_seek_is_type_error(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    """``seek(1.5)`` is the caller's ``TypeError`` on every enrolled backend and codec,
    raised before the stream moves, and the stream reads correctly afterwards."""
    with _open_enrolled(spec, tmp_path, seekable_members=True) as ar:
        member = _resolve_file_member(ar, member_name)
        with ar.open(member) as f:
            content = f.read()
        with ar.open(member) as f:
            assert_non_integer_seek_is_type_error(f, content)


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_non_integer_read_is_type_error(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    """``read(1.5)`` is the caller's ``TypeError`` on every enrolled backend and codec,
    raised before anything is read, and the stream reads correctly afterwards."""
    with _open_enrolled(spec, tmp_path, seekable_members=True) as ar:
        member = _resolve_file_member(ar, member_name)
        with ar.open(member) as f:
            content = f.read()
        with ar.open(member) as f:
            assert_non_integer_read_is_type_error(f, content)


@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_oversized_read_is_overflow_error(
    spec: _SeekSpec, member_name: str, tmp_path: Path
) -> None:
    """``read(2**70)`` is the caller's ``OverflowError`` on every enrolled backend and
    codec, raised before anything is read, and the stream reads correctly afterwards."""
    with _open_enrolled(spec, tmp_path, seekable_members=True) as ar:
        member = _resolve_file_member(ar, member_name)
        with ar.open(member) as f:
            content = f.read()
        with ar.open(member) as f:
            assert_oversized_read_is_overflow_error(f, content)


@pytest.mark.parametrize("kind", ["gz", "zip-deflate"])
def test_stream_members_non_integer_read_is_type_error(
    kind: str, tmp_path: Path
) -> None:
    """A forward-only ``stream_members()`` handle refuses ``read(1.5)`` and
    ``read(2**70)`` the same way, and the next read still returns the member: no seek
    can recover it there."""
    content = os.urandom(60) + b"text " * 40
    if kind == "gz":
        path = tmp_path / "data.bin.gz"
        path.write_bytes(gzip.compress(content))
    else:
        path = tmp_path / "data.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.bin", content)
    # Untyped handle: the argument is wrong on purpose.
    with open_archive(path, streaming=True) as ar:
        for member, f in ar.stream_members():
            assert member.is_file and f is not None
            read: Callable[..., bytes] = f.read
            with pytest.raises(TypeError):
                read(1.5)
            with pytest.raises(OverflowError):
                f.read(2**70)
            assert f.read() == content


def test_rapidgzip_non_integer_seek_is_type_error(tmp_path: Path) -> None:
    """The accelerated gzip path: a float offset reached the child and raised a raw
    ``struct.error``, losing the child."""
    pytest.importorskip("rapidgzip", reason="needs the [seekable] extra")
    content = os.urandom(200_000) + b"text " * 200_000
    path = tmp_path / "data.bin.gz"
    path.write_bytes(gzip.compress(content))
    config = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON)
    with open_archive(path, seekable_members=True, config=config) as ar:
        (member,) = [m for m in ar.members() if m.is_file]
        with ar.open(member) as f:
            assert_non_integer_seek_is_type_error(f, content)


def _assert_forward_only(f) -> None:
    assert f.seekable() is False
    head = f.read(1)
    assert f.tell() == len(head)
    with pytest.raises(io.UnsupportedOperation):
        f.seek(0)
    # The refused seek did not move the stream.
    assert f.tell() == len(head)


# (seekable_members, streaming, API) -> does the handle seek. Only random open() under
# seekable_members=True seeks: a stream_members() pass is single-pass on every format,
# whatever the source or the declaration.
_SEEKABILITY_CASES = (
    pytest.param(False, False, "open", False, id="default-open"),
    pytest.param(False, False, "stream_members", False, id="default-pass"),
    pytest.param(True, False, "open", True, id="seekable-open"),
    pytest.param(True, False, "stream_members", False, id="seekable-pass"),
    pytest.param(True, True, "stream_members", False, id="seekable-streaming-pass"),
)


@pytest.mark.parametrize(
    "spec",
    [pytest.param(s, id=f"{s.entry_id}/{s.key}") for s in _SEEK_ARCHIVES],
)
@pytest.mark.parametrize(
    ("seekable_members", "streaming", "api", "expect_seekable"), _SEEKABILITY_CASES
)
def test_member_stream_seekability_matrix(
    spec: _SeekSpec,
    seekable_members: bool,
    streaming: bool,
    api: str,
    expect_seekable: bool,
    tmp_path: Path,
) -> None:
    with _open_enrolled(
        spec, tmp_path, seekable_members=seekable_members, streaming=streaming
    ) as ar:
        if api == "open":
            for member in ar.members():
                if not member.is_file:
                    continue
                _assert_packing(spec, member, name=member.name)
                with ar.open(member) as f:
                    if expect_seekable:
                        assert f.seekable() is True
                        f.read(1)
                        assert f.seek(0) == 0
                    else:
                        _assert_forward_only(f)
            return
        seen = 0
        for member, stream in ar.stream_members():
            if stream is None:
                continue
            assert member.is_file
            # Streaming readers cannot list before the pass; the member is known here.
            _assert_packing(spec, member, name=member.name)
            seen += 1
            _assert_forward_only(stream)
        assert seen, "archive yielded no file member streams"


def _nested_params() -> list:
    params = []
    for entry_id in ("basic", "single-file"):
        for key in _BY_ID[entry_id].formats:
            if key == "dir":
                continue
            params.append(pytest.param(entry_id, key, id=f"{entry_id}/{key}"))
    return params


# Formats open_archive() reads from a non-seekable source (streaming=True only).
_STREAMS_FROM_PIPE = frozenset(k for k in FORMAT_KEYS if k.startswith("tar")) | set(
    _BY_ID["single-file"].formats
)


@pytest.mark.parametrize(("entry_id", "key"), _nested_params())
def test_nested_archive_from_a_pass_handle_is_a_non_seekable_source(
    entry_id: str, key: str, tmp_path: Path
) -> None:
    """A ``stream_members()`` handle handed to ``open_archive()`` is a pipe to it.

    The pass handle never seeks, even under ``seekable_members=True``, so a nested
    archive read from it gets no random access: the default open raises
    ``StreamNotSeekableError``, ``streaming=True`` works only for formats that stream
    from a non-seekable source, and the formats that need their index (7z, ISO)
    refuse in either mode. ``open()`` on the same member still gives a seekable
    source, which is the documented way to read a nested archive at random.
    """
    entry = _BY_ID[entry_id]
    skip_unless_runnable(entry, key)
    inner_path = corpus_archive_path(entry, key, tmp_path / "inner")
    outer_path = tmp_path / "outer.tar"
    inner_name = f"inner.{key}"
    with tarfile.open(outer_path, "w") as tf:
        tf.add(inner_path, inner_name)
    file_count = sum(1 for m in entry.members if m.type is MemberType.FILE)

    def pass_handle() -> Iterator[ArchiveStream]:
        # A fresh outer pass per attempt: a refused open has already read the head.
        with open_archive(outer_path, seekable_members=True) as outer:
            handles = 0
            for member, stream in outer.stream_members():
                if stream is not None:
                    handles += 1
                    assert member.name == inner_name
                    assert stream.seekable() is False
                    yield stream
            assert handles == 1

    for stream in pass_handle():
        with pytest.raises(StreamNotSeekableError):
            open_archive(stream)
    for stream in pass_handle():
        if key in _STREAMS_FROM_PIPE:
            with open_pipe(stream) as inner:
                assert inner.cost.stream_capability is StreamCapability.FORWARD_ONLY
                streams = [s for _, s in inner.stream_members() if s is not None]
                assert len(streams) == file_count
        else:
            with pytest.raises(StreamNotSeekableError):
                open_archive(stream, streaming=True)

    with (
        open_archive(outer_path, seekable_members=True) as outer,
        outer.open(inner_name) as f,
    ):
        assert f.seekable() is True
        with open_archive(f) as inner:
            assert inner.cost.stream_capability is StreamCapability.SEEKABLE
            assert sum(1 for m in inner.members() if m.is_file) == file_count


# Formats / mechanisms this contract should cover but cannot construct here.
# Skip (not pass): a missing row would look like the format was certified.
_UNTESTED: tuple[tuple[str, str], ...] = (
    ("unix-compress", "no corpus builder for unix compress (.Z)"),
    ("lzma-alone", "no corpus builder for LZMA Alone"),
    ("zip-deflate64", "no corpus builder for ZIP Deflate64"),
    ("zip-ppmd", "no corpus builder for ZIP PPMd"),
    ("zip-zstd", "no corpus builder for ZIP Zstd"),
    ("7z-deflate64", "no corpus builder for 7z Deflate64"),
    ("7z-bcj2", "no corpus builder for 7z BCJ2 (py7zr cannot write it)"),
    (
        "7z-compressed-nonsolid",
        (
            "py7zr multi-file writes are solid (LZMA2, or PPMd in sevenzip-ppmd); "
            "sevenzip-stored is a single COPY file (non-solid stored)"
        ),
    ),
    (
        "rar4",
        "corpus RAR fixtures are RAR5; RAR4 lives in targeted reader fixtures",
    ),
    ("multi-volume", "no corpus builder for split/multi-volume archives"),
    ("tar-lzma-alone", "no corpus builder for tar + LZMA Alone"),
    ("tar-unix-compress", "no corpus builder for tar + unix compress (.tar.Z)"),
    (
        "udif",
        "no corpus builder for DMG; the package's tests read the hdiutil fixtures",
    ),
    (
        "mozlz4",
        (
            "no corpus builder for Firefox mozlz4; "
            "packages/archivey-compressors/tests/test_mozlz4.py seeks in a file"
        ),
    ),
    (
        "bzip3",
        (
            "no corpus builder (the bzip3 package is an opt-in extra); "
            "packages/archivey-compressors/tests/test_bzip3.py seeks in a file"
        ),
    ),
    (
        "snappy",
        (
            "no corpus builder for Snappy; "
            "packages/archivey-compressors/tests/test_snappy_framed.py seeks in a file"
        ),
    ),
    (
        "pbzx",
        "no corpus builder for pbzx; the package's own tests seek in a file",
    ),
    (
        "uu",
        "no corpus builder for uuencode; tests/test_text_codecs.py seeks in a file",
    ),
    (
        "base64",
        "no corpus builder for base64; tests/test_text_codecs.py seeks in a file",
    ),
    (
        "ar",
        (
            "no corpus builder: the corpus trees hold directories, which ar cannot; "
            "tests/test_ar.py seeks inside members, plain and gzip-compressed"
        ),
    ),
    (
        "squashfs",
        "no corpus builder (needs mksquashfs); the package's tests seek in a file",
    ),
    (
        "cpio",
        "no corpus builder; tests/test_cpio.py seeks inside members, plain and gzip",
    ),
    (
        "deb",
        "no corpus builder (needs dpkg-deb); tests/test_deb.py seeks inside members",
    ),
    (
        "xar",
        (
            "no corpus builder (needs bsdtar); the package's own tests seek inside "
            "members"
        ),
    ),
    (
        "pkg",
        (
            "no corpus builder (needs pkgbuild); the package's own tests seek inside "
            "members"
        ),
    ),
    (
        "cab",
        (
            "no corpus builder: a cabinet holds no directories; the package's test_cab.py "
            "seeks inside members of a solid LZX folder"
        ),
    ),
    (
        "lha",
        "no corpus builder (needs an LHA writer); tests/test_lha.py seeks inside members",
    ),
    (
        "arj",
        "no corpus builder (needs an ARJ writer); tests/test_arj.py reads in small pieces",
    ),
    (
        "zoo",
        (
            "no corpus builder (needs a Zoo writer that compresses); the package's "
            "test_zoo.py seeks inside members"
        ),
    ),
    (
        "rpm",
        (
            "no corpus builder (needs rpmbuild); the package's own tests seek inside "
            "members"
        ),
    ),
    (
        "makeself",
        (
            "no corpus builder (needs makeself); its members are TAR members read "
            "through ReaderContext.open_nested, which the TAR rows cover"
        ),
    ),
)

# archivey's own compressed forms, and its packages'.
_STREAMS = (
    *core_names(StreamFormat),
    *map(StreamFormat, ("pbzx", "Z", "lz4", "mozlz4", "br", "lzo", "bz3", "sz")),
)
_UNTESTED_FORMATS = {
    DOT_Z: "unix-compress",
    ArchiveFormat.LZMA_ALONE: "lzma-alone",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat.LZMA_ALONE): "tar-lzma-alone",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("Z")): "tar-unix-compress",
    ArchiveFormat("dmg"): "udif",
    moved_formats.MOZLZ4: "mozlz4",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("mozlz4")): "mozlz4",
    **{ArchiveFormat(ContainerFormat("ar"), stream): "ar" for stream in _STREAMS},
    **{ArchiveFormat(ContainerFormat("cpio"), s): "cpio" for s in _STREAMS},
    **{ArchiveFormat(ContainerFormat("deb"), s): "deb" for s in _STREAMS},
    ArchiveFormat("squashfs"): "squashfs",
    moved_formats.BZIP3: "bzip3",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("bz3")): "bzip3",
    moved_formats.SNAPPY: "snappy",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("sz")): "snappy",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("pbzx")): "pbzx",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("pbzx")): "pbzx",
    ArchiveFormat.UU: "uu",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat.UU): "uu",
    ArchiveFormat.BASE64: "base64",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat.BASE64): "base64",
    ArchiveFormat("xar"): "xar",
    ArchiveFormat("pkg"): "pkg",
    ArchiveFormat("cab"): "cab",
    ArchiveFormat("lha"): "lha",
    ArchiveFormat("arj"): "arj",
    ArchiveFormat("zoo"): "zoo",
    **{ArchiveFormat("rpm", s): "rpm" for s in _STREAMS},
    **{ArchiveFormat("makeself", s): "makeself" for s in _STREAMS},
}


@pytest.mark.parametrize(
    ("label", "reason"),
    [pytest.param(label, reason, id=label) for label, reason in _UNTESTED],
)
def test_seekability_untested_mechanism(label: str, reason: str) -> None:
    pytest.skip(f"untested: {reason}")


def test_seekability_enrollment_covers_corpus_format_keys() -> None:
    enrolled = {spec.key for spec in _SEEK_ARCHIVES}
    missing = set(FORMAT_KEYS) - enrolled
    assert not missing, f"FORMAT_KEYS not enrolled in seek matrix: {sorted(missing)}"


def test_seekability_enrollment_covers_known_formats() -> None:
    enrolled = {FORMAT_KEYS[spec.key] for spec in _SEEK_ARCHIVES}
    untested = set(_UNTESTED_FORMATS)
    missing = set(list_known_formats()) - enrolled - untested - {ArchiveFormat.UNKNOWN}
    assert not missing, (
        f"known formats absent from seek matrix: {sorted(missing, key=str)}"
    )


# ---------------------------------------------------------------------------
# Reader close and the streams it handed out
# ---------------------------------------------------------------------------
#
# The pass-stream half of this rule lives in tests/test_concurrent_cooperative.py,
# over RAR, solid 7z and the streaming readers (_SUSPENDED_SOURCES).


@pytest.mark.parametrize("seekable", [False, True], ids=["forward", "seekable"])
@pytest.mark.parametrize(("spec", "member_name"), _seek_member_params())
def test_corpus_reader_close_mid_read_closes_the_member_stream(
    spec: _SeekSpec, member_name: str, seekable: bool, tmp_path: Path
) -> None:
    """``reader.close()`` after a member's first byte is read closes that stream, on
    every enrolled backend and codec path.

    The lifecycle rule of ``dev-docs/topics/concurrency.md``: a member stream does not
    outlive its reader, and a read after the close raises as for any closed stream
    (``ValueError``, as ``zipfile`` and ``tarfile`` give). With ``zipfile`` underneath,
    a stored ZIP member had kept serving bytes from its own handle while a deflated one
    refused. The matrix keeps the corpus's zero-byte members: those are at EOF after the
    read, not part-read, and still show the close reaching the stream.
    """
    with _open_enrolled(spec, tmp_path, seekable_members=seekable) as ar:
        member = _resolve_file_member(ar, member_name)
        f = ar.open(member)
        f.read(1)
        ar.close()
        assert f.closed
        with pytest.raises(ValueError, match="closed file"):
            f.read(1)
        with pytest.raises(ArchiveyUsageError, match="closed"):
            ar.open(member)
        f.close()  # idempotent


# ---------------------------------------------------------------------------
# Uniform handle type
# ---------------------------------------------------------------------------


@requires_for("archivey_disk_images", "iso")
def test_member_streams_are_archive_streams(member: tuple[Path, str]) -> None:
    # Every member handle the library hands out — from open() and from
    # stream_members() alike — is an ArchiveStream, regardless of backend (even the
    # directory backend, which has nothing to decompress): uniform error
    # translation/stamping, the `size` advertisement, and one place to grow shared
    # handle features.
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    source, name = member
    with open_archive(source) as ar:
        with ar.open(name) as f:
            assert isinstance(f, ArchiveStreamImpl)
        for m, stream in ar.stream_members():
            if m.is_file:
                assert isinstance(stream, ArchiveStreamImpl)
            if stream is not None:
                stream.close()


def test_stream_members_do_not_nest_archive_streams(tmp_path: Path) -> None:
    """``stream_members`` must hand out a single ArchiveStream, not wrap-over-wrap.

    Regression for the lazy-open double wrap (``_lazy_member_stream`` over
    ``_open_member``): after first read, the public handle's inner must not
    itself be an ``ArchiveStream``.
    """
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a.txt", b"payload")
    with open_archive(path) as ar:
        for member, stream in ar.stream_members():
            if not member.is_file or stream is None:
                continue
            assert isinstance(stream, ArchiveStreamImpl)
            # In two reads: a first read of the whole small member opens nothing
            # (``SmallMemberStream``).
            assert stream.read(3) + stream.read() == b"payload"
            inner = stream._inner
            assert inner is not None
            assert not isinstance(inner, ArchiveStreamImpl)
            break
        else:
            pytest.fail("expected a file member")


def _three_file_archives(tmp_path: Path) -> list[Path]:
    """A deflated ZIP and a TAR, each holding three small files."""
    files = {f"d/f{i}.txt": f"payload {i}".encode() for i in range(3)}
    zip_path = tmp_path / "three.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    tar_path = tmp_path / "three.tar"
    with tarfile.open(tar_path, "w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return [zip_path, tar_path]


@pytest.mark.parametrize(
    ("operation", "streams"), [("in pieces", 3), ("whole", 0), ("extract_all", 0)]
)
def test_each_member_read_builds_at_most_one_archive_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, streams: int
) -> None:
    """A member is served by one ``ArchiveStreamImpl``, built once, or by none when a
    first read asks for all of a small member (``SmallMemberStream``).

    The lazy handle a pass hands out takes over what ``_open_member`` opened
    (``MemberStreamParts``), rather than building a second handle around it and
    collapsing that on the first read.
    """
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    built: list[ArchiveStreamImpl] = []
    original_init = ArchiveStreamImpl.__init__

    def counting_init(self: ArchiveStreamImpl, *args: object, **kwargs: object) -> None:
        built.append(self)
        original_init(self, *args, **kwargs)  # type: ignore[arg-type]

    for path in _three_file_archives(tmp_path):
        with open_archive(path) as ar:
            ar.members()
            monkeypatch.setattr(ArchiveStreamImpl, "__init__", counting_init)
            if operation != "extract_all":
                size = -1 if operation == "whole" else 1
                read = [
                    stream.read(size)
                    for member, stream in ar.stream_members()
                    if member.is_file and stream is not None
                ]
                assert len(read) == 3
            else:
                ar.extract_all(tmp_path / f"out-{path.suffix[1:]}")
            monkeypatch.undo()
        assert len(built) == streams, path.name
        built.clear()


@pytest.mark.usefixtures("zip_general_path")
def test_zip_member_fuses_verify_no_verifying_stream_layer(tmp_path: Path) -> None:
    """STORED ZIP: public ArchiveStream verifies directly over SlicingStream.

    After verify-fusion, the codec ArchiveStream collapses through and there is
    no VerifyingStream in the chain (review/archive/2026-07-19-stream-layering/collapse-design.md).
    """
    from archivey.internal.bomb_tracker import MemberRatioCheck
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl
    from archivey.internal.streams.streamtools.slice import SlicingStream
    from archivey.internal.streams.verify import VerifyingStream

    path = tmp_path / "stored.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("a.bin", b"hello-verify-fuse")
    with open_archive(path) as ar, ar.open("a.bin") as f:
        assert isinstance(f, ArchiveStreamImpl)
        assert f._verifier is not None
        inner = f._inner
        # The ratio check the stream drives is no layer of the chain.
        assert isinstance(f._ratio, MemberRatioCheck)
        assert f._ratio._inner is inner
        assert not isinstance(inner, ArchiveStreamImpl)
        assert not isinstance(inner, VerifyingStream)
        assert isinstance(inner, SlicingStream)
        assert f.read() == b"hello-verify-fuse"


@requires_for("archivey_disk_images", "iso")
def test_member_stream_advertises_size(member: tuple[Path, str]) -> None:
    # The fsspec-style `size` attribute carries the decompressed length when the
    # archive metadata knows it (feeds nested-archive sizing and the bomb tracker).
    source, name = member
    with open_archive(source) as ar, ar.open(name) as f:
        size = getattr(f, "size", None)
        assert size is None or size == len(CONTENT)


def test_a_stream_built_open_settles_its_seekability_on_first_use() -> None:
    """``_Opened``: an eager handle over a stream already open is not asked whether it
    can seek until a caller asks, and then answers as the stream does."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened

    def no_translation(exc: Exception) -> None:
        return None

    plain = ArchiveStreamImpl(
        _Opened(io.BytesIO(b"abc"), settle_seekable=True), translate=no_translation
    )
    assert plain._seekable_hint is None
    assert plain.read(1) == b"a"
    assert plain.seekable()
    assert plain.seek(0) == 0
    assert plain.read() == b"abc"

    forward = ArchiveStreamImpl(
        _Opened(NonSeekableBytesIO(b"abc"), settle_seekable=True),
        translate=no_translation,
    )
    assert not forward.seekable()
    with pytest.raises(io.UnsupportedOperation):
        forward.seek(0)

    # A handle closed before anything asked answers a seek as one asked when built:
    # a stream that cannot seek refuses, one that can raises the closed-file error.
    for inner, error in (
        (NonSeekableBytesIO(b"abc"), io.UnsupportedOperation),
        (io.BytesIO(b"abc"), ValueError),
    ):
        unasked = ArchiveStreamImpl(
            _Opened(inner, settle_seekable=True), translate=no_translation
        )
        unasked.close()
        with pytest.raises(error):
            unasked.seek(0)


def test_a_reader_does_not_ask_a_member_whether_it_can_seek_until_a_caller_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With ``seekable_members=True``, opening and reading a member does not ask the
    backend's stream whether it can seek (``_member_parts`` leaves it to settle on first
    use); ``seekable()`` and ``seek()`` then answer as before."""
    from archivey.internal import base_reader

    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as tf:
        info = tarfile.TarInfo("f")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    asked: list[object] = []
    real = base_reader.is_seekable

    def counting(stream: object) -> bool:
        asked.append(stream)
        return real(stream)  # type: ignore[arg-type]

    monkeypatch.setattr(base_reader, "is_seekable", counting)
    with open_archive(path, seekable_members=True) as reader, reader.open("f") as s:
        assert s.read(1) == b"a"
        assert asked == []
        assert s.seekable()
        assert s.seek(0) == 0
        assert s.read() == b"abc"


def test_a_lazy_handle_refuses_an_opened_opener() -> None:
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened

    with pytest.raises(AssertionError):
        ArchiveStreamImpl(
            _Opened(io.BytesIO(b"abc")), translate=lambda _e: None, lazy=True
        )


def test_a_stream_built_open_over_an_archive_stream_collapses_it() -> None:
    """``_Opened`` over an ``ArchiveStream`` opens it the usual way, which collapses
    it, so the handle never wraps another handle."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened

    def no_translation(exc: Exception) -> None:
        return None

    nested = ArchiveStreamImpl(lambda: io.BytesIO(b"abc"), translate=no_translation)
    outer = ArchiveStreamImpl(_Opened(nested), translate=no_translation)
    assert not isinstance(outer._inner, ArchiveStreamImpl)
    assert nested.closed
    assert outer.read() == b"abc"


# --- S79 sweep: size, a raced lazy open, and the end of an exact-size read ---------------


def test_size_reports_its_scan_s_diagnostic_on_the_stream() -> None:
    """``size`` may scan an index; what that scan emits belongs to this stream."""
    import lzma

    from archivey import DiagnosticCode, open_stream

    damaged = bytearray(lzma.compress(b"hello world"))
    damaged[-1] ^= 0xFF  # the footer: the backward index scan gives up
    with open_stream(io.BytesIO(bytes(damaged)), seekable=True) as stream:
        assert stream.size is None
        assert DiagnosticCode.SEEK_INDEX_DEGRADED in stream.diagnostics.counts


def test_size_after_the_caller_closed_the_source_raises_the_usage_error() -> None:
    import lzma

    from archivey import open_stream

    source = io.BytesIO(lzma.compress(b"hello world"))
    stream = open_stream(source, seekable=True)
    try:
        source.close()
        with pytest.raises(ArchiveyUsageError):
            _ = stream.size
    finally:
        stream.close()


def test_a_lazy_open_overtaken_by_close_closes_the_new_inner_outside_the_lock() -> None:
    """The stream-state lock is released before an inner's close, which may take a
    backend lock or emit a diagnostic (``topics/concurrency.md``)."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    lock_held_during_close: list[bool] = []
    holder: list[ArchiveStreamImpl] = []

    class _Probe(io.BytesIO):
        def close(self) -> None:
            lock_held_during_close.append(holder[0]._open_lock.locked())
            super().close()

    def open_fn() -> io.BytesIO:
        holder[0].close()
        return _Probe(b"data")

    stream = ArchiveStreamImpl(open_fn, translate=lambda _e: None, lazy=True)
    holder.append(stream)
    with pytest.raises(ValueError, match="closed"):
        stream.read(1)
    assert lock_held_during_close == [False]


def test_an_exact_size_read_over_a_checking_codec_proves_its_checksum() -> None:
    """The verifier's probe past the expected size ends the codec stream and runs its
    checksum, so ``verified`` rises without one more empty read."""
    import bz2

    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened
    from archivey.internal.streams.codecs.base import Codec
    from archivey.internal.streams.codecs.registry import open_codec_stream

    data = b"hello world" * 10
    codec = open_codec_stream(
        Codec.BZIP2, io.BytesIO(bz2.compress(data)), seekable=False
    )
    with ArchiveStreamImpl(
        _Opened(codec),
        translate=lambda _e: None,
        seekable=False,
        expected_size=len(data),
        size=len(data),
    ) as stream:
        assert stream.read(len(data)) == data
        assert stream.verified is Verification.CHECKSUM


def _bz2_member_stream(data: bytes, *, seekable: bool, bounded: bool = False):
    import bz2

    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened
    from archivey.internal.streams.codecs.base import Codec
    from archivey.internal.streams.codecs.registry import open_codec_stream

    codec = open_codec_stream(
        Codec.BZIP2, io.BytesIO(bz2.compress(data)), seekable=seekable
    )
    return ArchiveStreamImpl(
        _Opened(codec),
        translate=lambda _e: None,
        seekable=seekable,
        expected_size=len(data),
        size=len(data),
        bounded=bounded,
    )


def test_an_exact_size_read_after_a_rewind_needs_its_own_end() -> None:
    """Review K1: the probe's end proof from a tail read does not survive ``seek(0)``.

    Mutation it fails against: ``inner_ended`` kept across ``_rearm``."""
    data = b"hello world" * 10
    with _bz2_member_stream(data, seekable=True) as stream:
        stream.seek(len(data) - 5)
        assert stream.read(5) == data[-5:]
        stream.seek(0)
        assert stream.read(1) == data[:1]
        assert stream.verified is Verification.LENGTH


def test_an_exact_size_read_after_a_seek_is_not_a_checksum_proof() -> None:
    """Review K2: a seek before the exact read leaves ``verified`` at ``LENGTH``.

    Mutation it fails against: dropping ``level.uninterrupted`` from the end clause
    in ``ArchiveStreamImpl._read``."""
    data = b"hello world" * 10
    with _bz2_member_stream(data, seekable=True) as stream:
        stream.seek(3)
        assert stream.read(len(data) - 3) == data[3:]
        assert stream.verified is Verification.LENGTH


def test_an_exact_size_read_over_a_bounded_inner_is_not_a_checksum_proof() -> None:
    """Review K2: a bounded inner skips the probe, so nothing proves its end.

    Mutation it fails against: dropping ``not self._bounded`` from ``inner_ended``."""
    data = b"hello world" * 10
    with _bz2_member_stream(data, seekable=False, bounded=True) as stream:
        assert stream.read(len(data)) == data
        assert stream.verified is Verification.LENGTH


@pytest.mark.parametrize("query_while_open", [True, False])
@pytest.mark.parametrize("codec", ["xz", "bz2"])
def test_a_closed_stream_still_reports_a_size_it_knows(
    codec: str, query_while_open: bool
) -> None:
    """Proof pass P1: ``size`` after ``close()`` gives the size learned while open
    (a read to the end, or an earlier query), as before, without I/O."""
    import bz2
    import lzma

    from archivey import open_stream

    data = b"hello world" * 1000
    packed = lzma.compress(data) if codec == "xz" else bz2.compress(data)
    stream = open_stream(io.BytesIO(packed), seekable=True)
    assert stream.read() == data
    if query_while_open:
        assert stream.size == len(data)
    stream.close()
    assert stream.size == len(data)


def test_a_lazy_open_publishing_after_close_read_the_inner_is_closed() -> None:
    """Proof pass P2: ``close()`` reads the inner and marks itself closing under the
    open lock, so an open that publishes after that point (here inside close's
    ``flush``, before ``closed`` is set) closes what it opened instead of reading."""
    import threading

    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    entered, go = threading.Event(), threading.Event()
    opened: list[io.BytesIO] = []
    outcome: list[object] = []

    def open_fn() -> io.BytesIO:
        entered.set()
        assert go.wait(5)
        opened.append(io.BytesIO(b"data"))
        return opened[0]

    stream = ArchiveStreamImpl(open_fn, translate=lambda _e: None, lazy=True)

    def reader() -> None:
        try:
            outcome.append(stream.read(1))
        except ValueError as e:
            outcome.append(e)

    thread = threading.Thread(target=reader)
    thread.start()
    assert entered.wait(5)

    def flush() -> None:
        go.set()
        thread.join(5)

    stream.flush = flush  # type: ignore[method-assign]
    stream.close()
    thread.join(5)
    assert isinstance(outcome[0], ValueError)
    assert opened[0].closed


@requires_zstd()
@pytest.mark.parametrize("query_after_read", [True, False])
def test_size_follows_a_decode_that_corrects_a_lying_seek_table(
    query_after_read: bool,
) -> None:
    """Review K4 (1953): a size the inner corrected after a decode is what ``size``
    reports, open and closed; a kept answer never outlives the correction."""
    from archivey import open_stream
    from tests.conftest import zstd_backend
    from tests.streams_util import seekable_zstd_table

    zstd = zstd_backend()
    parts = [bytes([65 + i]) * 50_000 for i in range(4)]
    frames = [zstd.compress(p) for p in parts]
    sizes = [(len(f), len(p)) for f, p in zip(frames, parts, strict=True)]
    sizes[-1] = (sizes[-1][0], sizes[-1][1] + 10)  # the table overstates the last frame
    blob = b"".join(frames) + seekable_zstd_table(sizes)
    data = b"".join(parts)

    stream = open_stream(io.BytesIO(blob), seekable=True)
    assert stream.size == len(data) + 10  # the table's figure, before any decode
    assert stream.read() == data
    if query_after_read:
        assert stream.size == len(data)
    stream.close()
    assert stream.size == len(data)


@requires_zstd()
def test_a_closed_stream_does_not_report_a_size_its_inner_withdrew() -> None:
    """Review K4 round 4 (1953): a decode that contradicts the seek table partway
    through withdraws the table's size; after ``close()`` it stays withdrawn."""
    from archivey import open_stream
    from tests.conftest import zstd_backend
    from tests.streams_util import seekable_zstd_table

    zstd = zstd_backend()
    parts = [bytes([65 + i]) * 50_000 for i in range(4)]
    frames = [zstd.compress(p) for p in parts]
    sizes = [(len(f), len(p)) for f, p in zip(frames, parts, strict=True)]
    sizes[0] = (sizes[0][0], sizes[0][1] + 10)  # the table overstates frame 0
    blob = b"".join(frames) + seekable_zstd_table(sizes)

    stream = open_stream(io.BytesIO(blob), seekable=True)
    assert stream.size == 200_010
    stream.read(120_000)
    stream.close()
    assert stream.size is None


@requires_zstd()
def test_size_after_close_reads_nothing_from_a_shared_source() -> None:
    """Cold review A1 (1953): a member stream closed before its size was known
    answers ``None``. It must not run the index scan on the archive's source, which
    stays open for the reader and its other streams."""
    from archivey import open_archive
    from tests.conftest import zstd_backend
    from tests.streams_util import CountingBytesIO, seekable_zstd_table

    zstd = zstd_backend()
    parts = [bytes([65 + i]) * 30_000 for i in range(4)]
    frames = [zstd.compress(p) for p in parts]
    sizes = [(len(f), len(p)) for f, p in zip(frames, parts, strict=True)]
    source = CountingBytesIO(b"".join(frames) + seekable_zstd_table(sizes))

    with open_archive(source, seekable_members=True) as reader:
        member = reader.members()[0]
        stream = reader.open(member)
        stream.close()
        position = source.tell()
        reads = source.read_calls
        assert stream.size is None
        assert source.tell() == position
        assert source.read_calls == reads


def test_a_read_after_close_began_does_not_run_the_lazy_open() -> None:
    """Cold review A2 (1953): once ``close()`` has marked the stream closing, a read
    that races it refuses before claiming the open, so the backend open never runs."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl

    calls: list[int] = []

    def open_fn() -> io.BytesIO:
        calls.append(1)
        return io.BytesIO(b"data")

    stream = ArchiveStreamImpl(open_fn, translate=lambda _e: None, lazy=True)
    outcome: list[object] = []

    def flush() -> None:
        # Inside close(): ``_closing`` is set, ``closed`` is not yet.
        try:
            outcome.append(stream.read(1))
        except ValueError as e:
            outcome.append(e)

    stream.flush = flush  # type: ignore[method-assign]
    stream.close()
    assert isinstance(outcome[0], ValueError)
    assert calls == []


def test_close_syncs_member_level_when_stream_did_not_reach_eof() -> None:
    """``close()`` still syncs the member's level when the stream did not finish an
    uninterrupted read to EOF (kills the ``synced_final = True`` mutant)."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened
    from archivey.internal.streams.verification import VerificationProofs, proofs_of
    from archivey.types import ArchiveMember, MemberType, Verification

    class _PerFrameInner(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(b"abcdef")
            self.unchecked = False

        def _verification_proofs(self) -> VerificationProofs:
            return proofs_of(
                False,
                False,
                False,
                False,
                True,
                not self.unchecked,
                self.unchecked,
            )

    inner = _PerFrameInner()
    member = ArchiveMember(type=MemberType.FILE, name="a.bin", size=6)
    stream = ArchiveStreamImpl(_Opened(inner), translate=lambda _e: None)
    stream._level.member = member
    assert stream.read(1) == b"a"
    stream._sync_member_level()
    assert member.verifiable is Verification.CHECKSUM
    # A later frame lacks a check before close() without another EOF read.
    inner.unchecked = True
    stream.close()
    assert member.verifiable is Verification.LENGTH


def test_close_syncs_member_level_when_key_doubt_clears_after_eof() -> None:
    """``close()`` still syncs when an EOF read finished while ``key_in_doubt`` was
    still set and the doubt cleared before close (kills the ``set_on_any_end``
    mutant that drops ``not proofs.key_in_doubt``)."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened
    from archivey.internal.streams.verification import VerificationProofs, proofs_of
    from archivey.types import ArchiveMember, MemberType, Verification

    class _KeyDoubtInner(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(b"secret")
            self.doubt = True

        def _verification_proofs(self) -> VerificationProofs:
            return proofs_of(
                self.doubt,
                True,
                False,
                False,
                False,
                False,
                False,
            )

    inner = _KeyDoubtInner()
    member = ArchiveMember(type=MemberType.FILE, name="s.bin", size=6)
    stream = ArchiveStreamImpl(_Opened(inner), translate=lambda _e: None)
    stream._level.member = member
    assert stream.read() == b"secret"
    assert member.verified is Verification.UNLOCKED
    inner.doubt = False
    stream.close()
    assert member.verified is Verification.LENGTH


def test_close_runs_level_refresh_even_after_clean_eof_sync() -> None:
    """``close()`` still calls the level refresh even after a clean EOF sync set
    ``StreamLevel.synced_final``."""
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl, _Opened
    from archivey.types import ArchiveMember, MemberType

    refreshes = 0

    def refresh() -> None:
        nonlocal refreshes
        refreshes += 1

    member = ArchiveMember(type=MemberType.FILE, name="r.bin", size=4)
    stream = ArchiveStreamImpl(_Opened(io.BytesIO(b"data")), translate=lambda _e: None)
    stream._level.member = member
    stream._level.refresh = refresh
    assert stream.read() == b"data"
    assert stream._level.synced_final
    before_close = refreshes
    stream.close()
    assert refreshes == before_close + 1


def _lazy_proving_stream(
    payload: bytes, *, fail_read: str | None = None
) -> tuple[Any, Any]:
    """A lazy member stream whose open proves the key (no doubt) and whose layers can
    check no content: its first sync raises ``verified`` to ``UNLOCKED`` and settles
    ``verifiable``. ``fail_read``: the inner's reads raise ``OSError`` (``"error"``)
    or a caller's stop (``"stop"``) or ``KeyboardInterrupt`` (``"interrupt"``)."""
    from archivey.exceptions import CorruptionError
    from archivey.internal.caller_stop import CallerStop
    from archivey.internal.streams.archive_stream import ArchiveStreamImpl
    from archivey.internal.streams.verification import NO_PROOFS, VerificationProofs
    from archivey.types import ArchiveMember, MemberType, Verification

    class _Inner(io.BytesIO):
        def _verification_proofs(self) -> VerificationProofs:
            return NO_PROOFS

        def read(self, n: int | None = -1, /) -> bytes:
            if fail_read == "error":
                raise OSError("damaged")
            if fail_read == "stop":
                raise CallerStop(RuntimeError("caller stopped"))
            if fail_read == "interrupt":
                raise KeyboardInterrupt
            return super().read(n)

    member = ArchiveMember(
        type=MemberType.FILE, name="k.bin", size=len(payload), is_encrypted=True
    )
    member._verified = Verification.NONE  # encrypted, password not confirmed yet
    assert member.verified is Verification.NONE
    stream = ArchiveStreamImpl(
        lambda: _Inner(payload),
        translate=lambda e: CorruptionError(str(e)) if isinstance(e, OSError) else None,
        lazy=True,
    )
    stream._level.member = member
    return stream, member


def test_a_lazy_open_inside_a_short_read_tells_the_member_before_it_returns() -> None:
    """The first read opens the stream and stops short of the end: what the open
    proved (the key, the member's settled ``verifiable``) is on the member when that
    read returns, before any later read or close. Later short reads owe no sync."""
    from archivey.types import Verification

    stream, member = _lazy_proving_stream(b"x" * 100)
    asked: list[int] = []
    real = stream._sync_member_level

    def counting() -> None:
        asked.append(1)
        real()

    stream._sync_member_level = counting  # type: ignore[method-assign]
    assert member._verifiable is None
    assert stream.read(10) == b"x" * 10
    assert member.verified is Verification.UNLOCKED
    assert member._verifiable is not None
    assert len(asked) == 1
    assert stream.read(10) == b"x" * 10
    assert len(asked) == 1
    stream.close()


def test_a_lazy_open_whose_read_fails_still_tells_the_member() -> None:
    """The first read opens the stream, which proves the key, and then fails: the
    member keeps what the open proved, before the stream is closed."""
    from archivey.exceptions import CorruptionError
    from archivey.types import Verification

    stream, member = _lazy_proving_stream(b"x" * 100, fail_read="error")
    with pytest.raises(CorruptionError):
        stream.read(10)
    assert member.verified is Verification.UNLOCKED
    assert member._verifiable is not None
    stream.close()


def test_a_lazy_open_whose_read_a_caller_stops_still_tells_the_member() -> None:
    """The first read opens the stream, which proves the key, and then a caller's
    stop ends it (the stream raises the caller's own error): the member keeps what
    the open proved."""
    from archivey.types import Verification

    stream, member = _lazy_proving_stream(b"x" * 100, fail_read="stop")
    with pytest.raises(RuntimeError, match="caller stopped"):
        stream.read(10)
    assert member.verified is Verification.UNLOCKED
    assert member._verifiable is not None
    stream.close()


def test_a_lazy_open_whose_read_is_interrupted_still_tells_the_member() -> None:
    """The first read opens the stream, which proves the key, and then an interrupt
    (Ctrl-C) ends it: the interrupt goes on unchanged, and the member keeps what the
    open proved before the stream is closed."""
    from archivey.types import Verification

    stream, member = _lazy_proving_stream(b"x" * 100, fail_read="interrupt")
    with pytest.raises(KeyboardInterrupt):
        stream.read(10)
    assert member.verified is Verification.UNLOCKED
    assert member._verifiable is not None
    stream.close()


def test_a_short_member_read_whole_syncs_its_level_once() -> None:
    """A lazy open inside a read that reaches the end asks the layers once, not once
    for the open and again for the end."""
    from archivey.types import Verification

    stream, member = _lazy_proving_stream(b"x" * 100)
    asked: list[int] = []
    real = stream._sync_member_level

    def counting() -> None:
        asked.append(1)
        real()

    stream._sync_member_level = counting  # type: ignore[method-assign]
    assert stream.read() == b"x" * 100
    assert len(asked) == 1
    assert member.verified is Verification.LENGTH
    stream.close()
