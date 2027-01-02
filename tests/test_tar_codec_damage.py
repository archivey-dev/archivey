"""A damaged codec stream under a TAR raises the codec's error, not a cut.

A codec stream hands back the bytes before damage and raises on the next read (ADR
0014). Four TAR reads took that short read as the end of the archive and never read
again: the header read, the extended-header read, a member read with no size, and the
forward walk's skip over member data. So a corrupt ``.tar.gz`` or ``.tar.xz`` listed
with only a warning about a missing end-of-archive marker, a full read of a member
raised ``TruncatedError``, and on a pipe the skip raised ``TruncatedError``. Each now
raises the codec's ``CorruptionError``. Found by fuzzing seekable against pipe reads.
"""

from __future__ import annotations

import bz2
import gzip
import io
import itertools
import lzma
import random
import tarfile
import zlib
from collections.abc import Callable
from pathlib import Path

import pytest

import archivey
from archivey import ArchiveFormat, ArchiveReader, CorruptionError, DiagnosticCode
from archivey.types import ContainerFormat, StreamFormat
from tests.conftest import requires, requires_zstd, zstd_backend
from tests.streams_util import (
    NonSeekableBytesIO,
    make_lzip_member,
    open_archive_or_pipe,
)

# A second gzip member whose first deflate block has the reserved type: zlib fails
# on it at once, so the damage sits right after the first member's bytes.
_BAD_GZIP_MEMBER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff\x07"


def _tar(members: int, size: int) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for i in range(members):
            info = tarfile.TarInfo(f"f{i}")
            info.size = size
            tar.addfile(info, io.BytesIO(random.Random(i).randbytes(size)))
    return buf.getvalue()


def _gzip_damaged_at(raw: bytes, offset: int) -> bytes:
    """``raw`` gzipped, with the stream failing after ``offset`` decoded bytes."""
    return gzip.compress(raw[:offset]) + _BAD_GZIP_MEMBER


def _xz_flipped(raw: bytes) -> bytes:
    # Random data goes into LZMA2's plain chunks, so the flipped byte decodes to a
    # wrong byte and the block's check fails after the last of the data.
    packed = bytearray(lzma.compress(raw))
    packed[len(packed) // 2] ^= 0xFF
    return bytes(packed)


def _raises_corruption(exc_info: pytest.ExceptionInfo[CorruptionError]) -> None:
    # TruncatedError is a CorruptionError too, and it is the wrong verdict here.
    assert type(exc_info.value) is CorruptionError, exc_info.value


def test_damage_after_the_last_member_raises_when_listing() -> None:
    # The codec fails in the blocks after the only member. The header read there got
    # the bytes before the damage, which read as a cut end marker: a warning.
    data = _gzip_damaged_at(_tar(1, 80), 1024 + 100)
    with (
        archivey.open_archive(io.BytesIO(data)) as reader,
        pytest.raises(CorruptionError) as exc_info,
    ):
        list(reader)
    _raises_corruption(exc_info)


@pytest.mark.parametrize(
    "data",
    [_gzip_damaged_at(_tar(1, 3000), 2000), _xz_flipped(_tar(1, 3000))],
    ids=["gz", "xz"],
)
def test_a_full_read_of_a_damaged_member_raises_the_codec_error(data: bytes) -> None:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        members = []
        with pytest.raises(CorruptionError):
            members.extend(reader)
        assert [m.name for m in members] == ["f0"]
        with pytest.raises(CorruptionError) as exc_info:
            reader.open(members[0]).read()
    _raises_corruption(exc_info)


def test_skipping_a_damaged_member_on_a_pipe_raises_the_codec_error() -> None:
    data = _xz_flipped(_tar(3, 3000))
    with (
        pytest.raises(CorruptionError) as exc_info,
        archivey.open_pipe(NonSeekableBytesIO(data)) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass
    _raises_corruption(exc_info)


@pytest.mark.parametrize("cut", [700, 2000])
def test_damage_inside_an_extended_header_raises_the_codec_error(cut: int) -> None:
    # Two members with 2001-character names, so each has a pax header; the damage
    # falls inside the first member's pax data.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for i in range(2):
            info = tarfile.TarInfo(f"{i}" + "n" * 2000)
            info.size = 3000
            tar.addfile(info, io.BytesIO(random.Random(i).randbytes(3000)))
    data = _gzip_damaged_at(buf.getvalue(), cut)
    with (
        pytest.raises(CorruptionError) as exc_info,
        archivey.open_archive(io.BytesIO(data)) as reader,
    ):
        list(reader)
    _raises_corruption(exc_info)


def _zstd(raw: bytes) -> bytes:
    zstd = zstd_backend()
    return zstd.compress(raw, options={zstd.CompressionParameter.checksum_flag: 1})


def _lz4(raw: bytes) -> bytes:
    import lz4.frame

    return lz4.frame.compress(raw, content_checksum=True)


# Each codec with a check over the whole stream or its one block, and where from the
# end a flipped byte makes only that check fail.
_CHECKED_CODECS = [
    pytest.param(StreamFormat.GZIP, gzip.compress, -8, id="gz"),
    pytest.param(StreamFormat.ZLIB, zlib.compress, -1, id="zlib"),
    pytest.param(StreamFormat.BZIP2, bz2.compress, -6, id="bz2"),
    pytest.param(StreamFormat.XZ, lzma.compress, -29, id="xz"),
    pytest.param(StreamFormat.LZIP, make_lzip_member, -20, id="lz"),
    pytest.param(StreamFormat.ZSTD, _zstd, -1, id="zst", marks=requires_zstd()),
    pytest.param(StreamFormat("lz4"), _lz4, -1, id="lz4", marks=requires("lz4")),
]


def _members(reader: ArchiveReader, dest: Path) -> None:
    reader.members()


def _pass(reader: ArchiveReader, dest: Path) -> None:
    for _member, stream in reader.stream_members():
        if stream is not None:
            stream.read()


def _extract(reader: ArchiveReader, dest: Path) -> None:
    reader.extract_all(dest)


def _verify(reader: ArchiveReader, dest: Path) -> None:
    report = reader.verify_all()
    assert [m.name for m, _ in report.failures] == ["f0"]
    report.raise_for_failure()


# Where the TAR ends after its last member: at the two zero blocks with no record
# padding (``tar -b1``, Go's ``archive/tar``), inside the second one, after the first
# one, and with no end marker.
@pytest.mark.parametrize("zeros", [1024, 700, 512, 0])
@pytest.mark.parametrize(
    ("mode", "call"),
    [
        ("random", _members),
        *itertools.product(["random", "streaming", "pipe"], [_pass, _extract, _verify]),
    ],
)
@pytest.mark.parametrize(("codec", "compress", "flip"), _CHECKED_CODECS)
def test_a_failed_checksum_raises_where_the_tar_has_no_padding(
    codec: StreamFormat,
    compress: Callable[[bytes], bytes],
    flip: int,
    mode: str,
    call: Callable[[ArchiveReader, Path], None],
    zeros: int,
    tmp_path: Path,
) -> None:
    if codec is StreamFormat.BZIP2 and zeros == 1024 and call is not _verify:
        # bzip2 hands over the whole second block, so the scan past it meets the
        # failure, which cannot be told from junk there: a diagnostic, by rule.
        pytest.skip("a bzip2 check that fails past the marker is a diagnostic")
    data = bytearray(compress(_tar(1, 600)[: 3 * 512] + bytes(zeros)))
    data[flip] ^= 0xFF
    source = NonSeekableBytesIO(data) if mode == "pipe" else io.BytesIO(data)
    with (
        pytest.raises(CorruptionError) as exc_info,
        open_archive_or_pipe(
            source,
            format=ArchiveFormat(ContainerFormat.TAR, codec),
            streaming=mode != "random",
            pipe=mode == "pipe",
        ) as reader,
    ):
        call(reader, tmp_path / "out")
    assert not isinstance(exc_info.value, archivey.TruncatedError)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(("codec", "compress", "flip"), _CHECKED_CODECS)
def test_an_intact_stream_that_ends_inside_the_end_marker_is_a_short_marker(
    codec: StreamFormat,
    compress: Callable[[bytes], bytes],
    flip: int,
    streaming: bool,
) -> None:
    data = compress(_tar(1, 600)[: 3 * 512] + bytes(700))
    with archivey.open_archive(
        io.BytesIO(data),
        format=ArchiveFormat(ContainerFormat.TAR, codec),
        streaming=streaming,
    ) as reader:
        report = reader.verify_all()
        assert (report.failures, report.structure_error) == ((), None)
        assert not report.ok
        assert set(reader.diagnostics.counts) == {
            DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
        }
