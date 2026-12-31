"""A member read through ``open()``, ``read()`` or ``stream_members()`` is held to
``max_ratio`` as extraction holds what it writes (``MemberRatioCheck``)."""

from __future__ import annotations

import bz2
import functools
import gzip
import io
import os
import struct
import tarfile
import zipfile
import zlib
from pathlib import Path
from random import Random
from typing import BinaryIO, cast

import pytest

from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    open_archive,
    open_pipe,
)
from archivey.config import AcceleratorMode, DecoderLimits, ExtractionLimits
from archivey.internal import bomb_tracker
from archivey.internal.bomb_tracker import (
    AlwaysStopResourceLimitError,
    MemberRatioCheck,
    ReadRatioTally,
)
from archivey.internal.streams.codecs import rapidgzip_child
from archivey.internal.streams.codecs.rapidgzip_child import (
    rapidgzip_child_unavailable_reason,
)
from archivey.internal.streams.decompressor_stream import DataAfterEndError
from archivey.internal.streams.streamtools.binaryio import decode_to
from archivey.types import MemberType, Verification
from tests import tar_build
from tests.conftest import requires
from tests.streams_util import (
    FailsOnce,
    NonSeekableBytesIO,
    ShortReadBytesIO,
)
from tests.test_audit_tar_streams import _TRAILER, _gnu_sparse
from tests.zipcrypto import build_zipcrypto_zip

_MIB = 2**20


def _zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return path


@functools.cache
def _noise() -> bytes:
    # Incompressible, so the archive is large enough that one refused member's
    # output does not break the archive-wide ratio on its own.
    return os.urandom(64 * 1024)


def _drain(stream: io.RawIOBase | io.BufferedIOBase) -> int:
    n = 0
    while chunk := stream.read(_MIB):
        n += len(chunk)
    return n


def test_open_refuses_a_member_past_the_ratio(tmp_path: Path) -> None:
    path = _zip(tmp_path / "bomb.zip", [("zeros", bytes(24 * _MIB))])
    with (
        open_archive(path) as reader,
        reader.open("zeros") as stream,
        pytest.raises(ResourceLimitError, match="max_ratio=800:1") as err,
    ):
        _drain(stream)
    assert not isinstance(err.value, AlwaysStopResourceLimitError)
    assert err.value.member_name == "zeros"


def test_a_member_read_again_after_a_refusal_is_refused_again(tmp_path: Path) -> None:
    # The refused offset is not recorded as judged: reading back up to it does not
    # return the refused step.
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zeros", bytes(24 * _MIB))
    with open_archive(path, seekable_members=True) as reader:
        (info,) = reader.members()
        allowed = 800 * (info.compressed_size or 0)
        with reader.open("zeros") as stream:
            with pytest.raises(ResourceLimitError):
                _drain(stream)
            stream.seek(0)
            got = 0
            with pytest.raises(ResourceLimitError):
                while chunk := stream.read(_MIB):
                    got += len(chunk)
            assert got <= allowed


def test_read_refuses_a_bare_compressed_file_past_the_ratio(tmp_path: Path) -> None:
    path = tmp_path / "zeros.bz2"
    path.write_bytes(bz2.compress(bytes(24 * _MIB), 9))
    with (
        open_archive(path) as reader,
        pytest.raises(ResourceLimitError, match="max_ratio=800:1"),
    ):
        reader.read(reader.members()[0])


def test_a_forward_seek_past_the_ratio_is_refused(tmp_path: Path) -> None:
    # The seek or the read after it (a verifier hashes the skipped bytes on the next
    # read) raises; the bytes past the limit are never returned.
    path = _zip(tmp_path / "bomb.zip", [("zeros", bytes(24 * _MIB))])
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("zeros") as stream,
        pytest.raises(ResourceLimitError, match="max_ratio=800:1"),
    ):
        stream.seek(20 * _MIB)
        stream.read(1)


def test_a_pass_goes_on_after_a_member_past_the_ratio(tmp_path: Path) -> None:
    path = _zip(
        tmp_path / "mixed.zip",
        [("a", b"first"), ("zeros", bytes(24 * _MIB)), ("c", _noise())],
    )
    read: dict[str, int] = {}
    refused: list[str] = []
    with open_archive(path) as reader:
        for member, stream in reader.stream_members():
            assert stream is not None
            try:
                read[member.name] = _drain(stream)
            except ResourceLimitError as exc:
                assert not isinstance(exc, AlwaysStopResourceLimitError)
                refused.append(member.name)
    assert refused == ["zeros"]
    assert read == {"a": 5, "c": len(_noise())}


def test_small_members_together_past_the_ratio_stop_the_reader(tmp_path: Path) -> None:
    # Each member stays under the 5 MiB activation floor; their total does not.
    path = _zip(tmp_path / "many.zip", [(f"z{i}", bytes(4 * _MIB)) for i in range(3)])
    with (
        open_archive(path) as reader,
        pytest.raises(AlwaysStopResourceLimitError, match="Archive-wide"),
    ):
        for _member, stream in reader.stream_members():
            assert stream is not None
            _drain(stream)


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_a_member_the_archive_ends_inside_counts_the_bytes_it_has(
    compressed: bool,
) -> None:
    """A tar cut inside a member that declares 8 MiB holds 4 KiB of it. Opening that
    member must not count 8 MiB as read: the next read of a hard link to a small file
    would be refused as the archive expanding 1365:1."""
    small = b"hello world\n"
    data = (
        tar_build.block(b"a.txt", size=len(small))
        + tar_build.data(small)
        + tar_build.block(b"link", typeflag=b"1", linkname=b"a.txt")
        + tar_build.block(b"big.bin", size=8 * _MIB)
        + bytes(4096)
    )
    if compressed:
        data = gzip.compress(data)
    with open_archive(
        io.BytesIO(data), format="tar.gz" if compressed else "tar"
    ) as reader:
        report = reader.members_report()
        assert isinstance(report.error, TruncatedError)
        assert [m.name for m in report.members] == ["a.txt", "link", "big.bin"]
        reader.open("big.bin").close()
        assert reader.read("link") == small
        with reader.open("big.bin") as stream, pytest.raises(TruncatedError):
            _drain(stream)
        # 4 KiB were read, so the links still read.
        assert reader.read("link") == small


def _cut_inside_big(small: bytes) -> bytes:
    return (
        tar_build.block(b"a.txt", size=len(small))
        + tar_build.data(small)
        + tar_build.block(b"link", typeflag=b"1", linkname=b"a.txt")
        + tar_build.block(b"big.bin", size=8 * _MIB)
        + bytes(4096)
    )


def test_a_pass_over_a_cut_member_leaves_its_missing_bytes_uncounted() -> None:
    """The pass yields the cut member before the walk learns that the archive ends
    inside it. Its recorded size must not stay counted once the walk has ended there."""
    small = b"hello world\n"
    with open_archive(io.BytesIO(_cut_inside_big(small)), format="tar") as reader:
        with pytest.raises(TruncatedError):
            for _member, stream in reader.stream_members():
                if stream is not None:
                    _drain(stream)
        assert reader.read("link") == small


def test_a_member_the_stream_fails_inside_counts_the_bytes_it_has() -> None:
    """A ``.tar.gz`` holds all 8 MiB of its last member, with a damaged byte in that
    member's compressed data: the listing ends in ``CorruptionError``, and the member
    decodes short of its recorded size, as a cut one does."""
    small = b"hello world\n"
    tar = _cut_inside_big(small)[:-4096] + bytes(8 * _MIB) + bytes(1024)
    # A full flush halfway through the member byte-aligns the next deflate block, whose
    # type is then set to the reserved value: every zlib refuses it at that byte.
    half = len(tar) // 2
    deflater = zlib.compressobj(6, wbits=31)
    head = deflater.compress(tar[:half]) + deflater.flush(zlib.Z_FULL_FLUSH)
    tail = deflater.compress(tar[half:]) + deflater.flush()
    raw = head + bytes([tail[0] | 0x06]) + tail[1:]
    with open_archive(io.BytesIO(bytes(raw)), format="tar.gz") as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        assert not isinstance(report.error, TruncatedError)
        assert [m.name for m in report.members] == ["a.txt", "link", "big.bin"]
        # By member: by name, the first lookup reports the unreached stream check.
        reader.open(report.members[2]).close()
        assert reader.read(report.members[1]) == small


# A TAR read straight from a pipe has no size to divide by and no codec
# input counter: the bytes its source takes from the pipe are the live denominator.
# The live floor is lowered so the test decodes megabytes, not the default 256 MiB.
_LOW_LIVE_FLOOR = ArchiveyConfig(
    decoder_limits=DecoderLimits(live_ratio_activation_threshold=8 * _MIB)
)


def _small_bzip2_members(tmp_path: Path) -> bytes:
    # Each member stays under the 5 MiB per-member floor; together they are 24 MiB.
    path = _zip(tmp_path / "many.zip", [(f"z{i}", bytes(4 * _MIB)) for i in range(6)])
    return path.read_bytes()


def test_a_piped_sparse_tar_is_held_to_the_live_ratio() -> None:
    # 30 MiB of holes in a member that stores no data: the archive is 2.5 KiB.
    member = _gnu_sparse("holes", [(30 * _MIB, 0)], 30 * _MIB, b"")
    data = member + _TRAILER
    with (
        open_archive(
            NonSeekableBytesIO(data), pipe=True, config=_LOW_LIVE_FLOOR
        ) as reader,
        pytest.raises(AlwaysStopResourceLimitError, match="Live decompression ratio"),
    ):
        for _member, stream in reader.stream_members():
            if stream is not None:
                _drain(stream)


def test_measurement_reports_the_piped_count() -> None:
    from archivey.internal.measurement import enable_measurement

    data = _gnu_sparse("holes", [(_MIB, 0)], _MIB, b"") + _TRAILER
    with (
        enable_measurement(),
        open_archive(NonSeekableBytesIO(data), pipe=True) as reader,
    ):
        for _member, stream in reader.stream_members():
            assert stream is not None
            _drain(stream)
        stats = reader.io_stats()
        assert stats is not None
        assert stats.compressed_bytes_consumed == reader.compressed_bytes_consumed
        assert stats.compressed_bytes_consumed is not None


def test_a_directory_counts_nothing(tmp_path: Path) -> None:
    # A directory source cannot seek, but it has no stream to count.
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_bytes(b"x")
    with open_archive(tmp_path / "d") as reader:
        assert reader.compressed_bytes_consumed is None


def test_a_seekable_zip_keeps_the_static_ratio(tmp_path: Path) -> None:
    data = _small_bzip2_members(tmp_path)
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.compressed_bytes_consumed is None


def _unsized(data: bytes) -> ShortReadBytesIO:
    """Seekable, of a type whose size archivey does not know."""
    return ShortReadBytesIO(data, max_chunk=_MIB)


def test_a_seekable_zip_of_unknown_size_is_held_to_the_live_ratio(
    tmp_path: Path,
) -> None:
    # No size to divide by: the furthest offset the source has reached stands in, as
    # the bytes taken from a pipe do.
    data = _small_bzip2_members(tmp_path)
    with (
        open_archive(_unsized(data), config=_LOW_LIVE_FLOOR) as reader,
        pytest.raises(AlwaysStopResourceLimitError, match="Live decompression ratio"),
    ):
        for _member, stream in reader.stream_members():
            assert stream is not None
            _drain(stream)


def test_a_seekable_source_counts_the_furthest_offset_once(tmp_path: Path) -> None:
    data = _small_bzip2_members(tmp_path)
    with open_archive(_unsized(data)) as reader:
        names = [m.name for m in reader.members()]
        for name in names * 2:
            with reader.open(name) as stream:
                _drain(stream)
        consumed = reader.compressed_bytes_consumed
    # The central directory is at the end, so the whole archive is reached, and
    # reading the members again adds nothing.
    assert consumed == len(data)


def _ar_header(name: str, size: int) -> bytes:
    fields = (name.ljust(16), "0".ljust(12), "0".ljust(6), "0".ljust(6))
    return ("".join(fields) + "100644".ljust(8) + str(size).ljust(10)).encode() + b"`\n"


@requires("archivey_package_formats")
def test_a_seek_past_the_end_does_not_count_as_reached() -> None:
    # The second member claims ~10 GB, so the walk seeks far past the end to skip it.
    # Only bytes a read returned count: the target of that seek is not reached.
    data = (
        b"!<arch>\n"
        + _ar_header("a.txt/", 4)
        + b"abcd"
        + _ar_header("b.bin/", 9_999_999_999)
        + b"x" * 100
    )
    with open_archive(_unsized(data)) as reader:
        with pytest.raises(TruncatedError):
            reader.members()
        consumed = reader.compressed_bytes_consumed
    assert consumed is not None
    assert consumed <= len(data)


def test_a_member_read_again_counts_once(tmp_path: Path) -> None:
    path = _zip(tmp_path / "one.zip", [("z", bytes(4 * _MIB))])
    with open_archive(path) as reader:
        for _ in range(3):
            assert len(reader.read("z")) == 4 * _MIB


def test_no_ratio_in_the_config_reads_and_extracts_unchanged(tmp_path: Path) -> None:
    path = _zip(tmp_path / "bomb.zip", [("zeros", bytes(24 * _MIB))])
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(path, config=config) as reader:
        assert len(reader.read("zeros")) == 24 * _MIB
        for _member, stream in reader.stream_members():
            assert stream is not None
            assert _drain(stream) == 24 * _MIB
        reader.extract_all(tmp_path / "out")
    assert (tmp_path / "out" / "zeros").stat().st_size == 24 * _MIB


def test_the_decoder_ratio_holds_extraction(tmp_path: Path) -> None:
    path = _zip(tmp_path / "small.zip", [("text", b"abc" * (4 * _MIB))])
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=10.0, ratio_activation_threshold=1024)
    )
    with (
        open_archive(path, config=config) as reader,
        pytest.raises(ResourceLimitError, match="max_ratio=10:1"),
    ):
        reader.extract_all(tmp_path / "out")


def test_the_default_ratio_is_below_deflates_ceiling() -> None:
    # Deflate tops out near 1032:1, and zeros land between about 1003 and 1032:1:
    # under a limit of 800, gzip of zeros is refused every time, not by chance.
    assert DecoderLimits().max_ratio == 800.0


def test_extraction_limits_unlimited_keeps_the_readers_ratio(tmp_path: Path) -> None:
    # The ratio fields left ExtractionLimits in 0.4.0, so UNLIMITED lifts only the
    # byte and entry caps: the reader's DecoderLimits still holds the extraction.
    path = _zip(tmp_path / "bomb.zip", [("zeros", bytes(24 * _MIB))])
    with open_archive(path) as reader, pytest.raises(ResourceLimitError):
        reader.extract_all(tmp_path / "out", limits=ExtractionLimits.UNLIMITED)
    off = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(path, config=off) as reader:
        reader.extract_all(tmp_path / "out2")
        assert len(reader.read("zeros")) == 24 * _MIB
    assert (tmp_path / "out2" / "zeros").stat().st_size == 24 * _MIB


class _Decoder(io.RawIOBase):
    """Stands in for a member's decoder: records the furthest offset any call reached.
    Not a ``BytesIO``, so its size is never cheap."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)
        self.furthest = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, b: memoryview) -> int:  # type: ignore[override]
        n = self._data.readinto(b)
        self.furthest = max(self.furthest, self._data.tell())
        return n

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        pos = self._data.seek(offset, whence)
        self.furthest = max(self.furthest, pos)
        return pos

    def tell(self) -> int:
        return self._data.tell()


def _guard(
    decoder: _Decoder,
    *,
    size: int | None,
    compressed_size: int,
    limits: DecoderLimits | None = None,
    tally: ReadRatioTally | None = None,
    consumed: int | None = None,
) -> MemberRatioCheck:
    member = ArchiveMember(
        type=MemberType.FILE,
        name="m",
        size=size,
        compressed_size=compressed_size,
        _member_id=1,
    )
    check = MemberRatioCheck(
        limits=limits or DecoderLimits(),
        member=member,
        tally_key=1,
        member_name="m",
        tally=tally or ReadRatioTally(),
        static_size=None,
        consumed=None if consumed is None else lambda: consumed,
    )
    check.attach(cast("BinaryIO", decoder))
    return check


def test_a_seek_to_the_end_of_an_unsized_member_stops_within_a_step() -> None:
    # A bz2 or gzip member records no size: the end is read to a step at a time.
    decoder = _Decoder(bytes(64 * _MIB))
    guard = _guard(decoder, size=None, compressed_size=100)
    with pytest.raises(ResourceLimitError, match="max_ratio=800:1"):
        guard.seek(0, io.SEEK_END)
    floor = DecoderLimits().ratio_activation_threshold
    assert decoder.furthest <= floor + bomb_tracker._GUARD_STEP


def test_a_seek_to_the_end_past_a_small_recorded_size_stops_within_a_step() -> None:
    # The recorded size is under the ratio line, but the body decodes far past it. The
    # decoder serves SEEK_END by decoding to its real end, so the check reads to it a
    # step at a time and judges what was decoded, not the recorded size.
    decoder = _Decoder(bytes(64 * _MIB))
    guard = _guard(decoder, size=1000, compressed_size=100)
    with pytest.raises(ResourceLimitError, match="max_ratio=800:1"):
        guard.seek(0, io.SEEK_END)
    floor = DecoderLimits().ratio_activation_threshold
    assert decoder.furthest <= floor + bomb_tracker._GUARD_STEP


def _accelerated(mode: AcceleratorMode) -> ArchiveyConfig:
    """A config with ``mode``; ``ON`` skips where the rapidgzip child cannot run."""
    if mode is AcceleratorMode.ON:
        pytest.importorskip("rapidgzip")
        reason = rapidgzip_child_unavailable_reason()
        if reason is not None:
            pytest.skip(reason)
    return ArchiveyConfig(use_rapidgzip=mode)


def _lying_zip(tmp_path: Path) -> Path:
    """A ZIP of one member, 24 MiB of zeros, that records a size of 1000 bytes."""
    path = tmp_path / "lying.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("z.bin", bytes(24 * _MIB))
    data = bytearray(path.read_bytes())
    # The uncompressed size, in the local header and in the central directory.
    struct.pack_into("<I", data, 22, 1000)
    central = data.find(b"PK\x01\x02")
    struct.pack_into("<I", data, central + 24, 1000)
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("mode", [AcceleratorMode.OFF, AcceleratorMode.ON])
def test_a_zip_member_that_lies_about_its_size_is_refused_on_seek_to_end(
    tmp_path: Path, mode: AcceleratorMode
) -> None:
    path = _lying_zip(tmp_path)
    with (
        open_archive(path, seekable_members=True, config=_accelerated(mode)) as reader,
        reader.open("z.bin") as stream,
        pytest.raises(ResourceLimitError, match="max_ratio=800:1"),
    ):
        stream.seek(0, io.SEEK_END)


def test_an_accelerated_seek_to_the_end_moves_the_child_no_further_than_a_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal comes from where the child stopped, a step past the ratio line, not
    from the member's real end: the child's decode is bounded by the check, not
    judged after it."""
    config = _accelerated(AcceleratorMode.ON)
    path = _lying_zip(tmp_path)
    reached: list[int] = []
    seek = rapidgzip_child.RapidgzipChildStream.seek

    def recording(
        self: rapidgzip_child.RapidgzipChildStream, offset: int, whence: int = 0
    ) -> int:
        position = seek(self, offset, whence)
        reached.append(position)
        return position

    monkeypatch.setattr(rapidgzip_child.RapidgzipChildStream, "seek", recording)
    with open_archive(path, seekable_members=True, config=config) as reader:
        (member,) = reader.members()
        assert member.compressed_size
        limits = DecoderLimits()
        assert limits.max_ratio is not None
        line = max(
            limits.ratio_activation_threshold,
            limits.max_ratio * member.compressed_size,
        )
        with (
            reader.open("z.bin") as stream,
            pytest.raises(ResourceLimitError, match="max_ratio=800:1"),
        ):
            stream.seek(0, io.SEEK_END)
    assert reached
    assert line < 24 * _MIB  # the member's real end is past the line
    assert max(reached) <= line + bomb_tracker._GUARD_STEP


@pytest.mark.parametrize("mode", [AcceleratorMode.OFF, AcceleratorMode.ON])
def test_a_zip_member_with_input_after_its_end_is_refused_on_seek_to_end(
    tmp_path: Path, mode: AcceleratorMode
) -> None:
    """The ratio check's way to the end meets rapidgzip's error on the bytes after the
    DEFLATE stream; the switch to the standard library gives the error the
    accelerator off gives."""
    payload = os.urandom(2 * _MIB) + bytes(2 * _MIB)
    compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
    body = compressor.compress(payload) + compressor.flush() + b"\x00junkjunk"
    path = tmp_path / "junk.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("j.bin", body)
    data = bytearray(path.read_bytes())
    # Make the stored member a deflated one of the payload, its junk included in the
    # compressed size: the method, the CRC and the uncompressed size, in both headers.
    crc = zlib.crc32(payload)
    # The last match: the random payload can hold the directory's signature too.
    for at in (0, data.rfind(b"PK\x01\x02") + 2):
        struct.pack_into("<H", data, at + 8, zipfile.ZIP_DEFLATED)
        struct.pack_into("<I", data, at + 14, crc)
        struct.pack_into("<I", data, at + 22, len(payload))
    path.write_bytes(data)
    with (
        open_archive(path, seekable_members=True, config=_accelerated(mode)) as reader,
        reader.open("j.bin") as stream,
        pytest.raises(DataAfterEndError),
    ):
        stream.seek(0, io.SEEK_END)


def test_an_accelerated_seek_to_the_end_brings_back_no_member_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ratio check finds the end through the rapidgzip child's own seek, which
    decodes in the child and sends back only the position: not the member's bytes,
    which the verifier inside would read on a probe at the recorded size."""
    config = _accelerated(AcceleratorMode.ON)
    path = tmp_path / "honest.zip"
    size = 8 * _MIB
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("m.bin", os.urandom(size // 2) + bytes(size // 2))
    fetched: list[int] = []
    fetch = rapidgzip_child.RapidgzipChildStream._fetch

    def counting(self: rapidgzip_child.RapidgzipChildStream, n: int) -> bytes:
        data = fetch(self, n)
        fetched.append(len(data))
        return data

    monkeypatch.setattr(rapidgzip_child.RapidgzipChildStream, "_fetch", counting)
    with (
        open_archive(path, seekable_members=True, config=config) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.seek(0, io.SEEK_END) == size
        # The raw DEFLATE end check reads the window before its resume point back.
        assert sum(fetched) <= _MIB
        # A read from there gives the verdicts; it reads the member back to check it.
        assert stream.read() == b""


def test_decode_to_reports_where_the_data_ends() -> None:
    # A stream without the method: a seek and a one-byte read.
    stream = io.BytesIO(b"abcdef")
    assert decode_to(stream, 2) == 3
    assert decode_to(stream, 6) == 6
    assert decode_to(stream, 100) == 6
    assert stream.tell() == 6

    class _Answers(io.BytesIO):
        def decode_to(self, target: int) -> int:
            return min(target, 4)

    answering = _Answers(b"abcdef")
    assert decode_to(answering, 10) == 4
    assert answering.tell() == 0  # the method answered; nothing was read


def test_a_seek_to_the_end_under_the_ratio_lands_there() -> None:
    data = b"abc" * _MIB
    guard = _guard(_Decoder(data), size=None, compressed_size=len(data))
    assert guard.seek(-3, io.SEEK_END) == len(data) - 3
    assert guard.read() == b"abc"


def test_a_read_to_an_unknown_end_asks_the_decoder_for_bounded_pieces() -> None:
    """The room for an unsized member can reach gigabytes. A read to its end asks the
    decoder for at most ``_READ_TO_END_STEP`` per call: a decoder may allocate what a
    read asks for, and under PyPy that is real memory."""
    asked: list[int] = []

    class _Recording(_Decoder):
        def readinto(self, b: memoryview) -> int:  # type: ignore[override]
            asked.append(len(b))
            return super().readinto(b)

    data = b"abc" * _MIB
    guard = _guard(_Recording(data), size=None, compressed_size=len(data))
    assert guard.read() == data
    assert guard.read(1 << 40) == b""
    assert asked
    assert max(asked) <= bomb_tracker._READ_TO_END_STEP


def test_the_read_to_end_step_is_at_most_one_decoder_call_s_output() -> None:
    """A step larger than one decoder call makes ``DecompressorStream`` join its calls
    into each step before the guard joins the steps: a second copy of the whole output,
    even where one decoder call fills a step (highly compressible data)."""
    from archivey.internal.streams import decompressor_stream

    assert bomb_tracker._READ_TO_END_STEP <= decompressor_stream._SEEKABLE_FEED_OUTPUT


def test_a_relative_seek_in_steps_lands_where_it_was_asked() -> None:
    # The archive-wide room is one step, so the seek goes to the decoder in steps;
    # the offset left after them is applied once.
    data = bytearray(40 * _MIB)
    data[6 * _MIB : 6 * _MIB + 4] = b"MARK"
    limits = DecoderLimits(max_ratio=10.0, live_ratio_activation_threshold=_MIB)
    guard = _guard(
        _Decoder(bytes(data)),
        size=len(data),
        compressed_size=len(data),
        limits=limits,
        consumed=100 * _MIB,
    )
    assert guard.seek(6 * _MIB, io.SEEK_CUR) == 6 * _MIB
    assert guard.read(4) == b"MARK"
    assert guard.seek(-4, io.SEEK_CUR) == 6 * _MIB
    assert guard.read(4) == b"MARK"


def _tar_member(name: str, data: bytes) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info.tobuf(format=tarfile.GNU_FORMAT) + data + bytes(-len(data) % 512)


def _count_guards(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    built: list[str] = []
    init = MemberRatioCheck.__init__

    def counting(self: MemberRatioCheck, *args: object, **kwargs: object) -> None:
        built.append(kwargs["member"].name)  # type: ignore[union-attr]
        init(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(MemberRatioCheck, "__init__", counting)
    return built


# 1 MiB of members stored as they are, then 1.5 MiB of holes; at 2:1 the archive (about
# 1 MiB) allows 2 MiB of output in all. The holes alone pass, the two together do not.
_TAR_RATIO = ArchiveyConfig(
    decoder_limits=DecoderLimits(max_ratio=2, ratio_activation_threshold=0)
)


def _stored_then_holes() -> bytes:
    stored = b"".join(_tar_member(f"s{i}", _noise() * 4) for i in range(4))
    holes = _gnu_sparse("holes", [(3 * _MIB // 2, 0)], 3 * _MIB // 2, b"")
    return stored + holes + _TRAILER


def test_tar_members_without_holes_are_not_guarded_but_still_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TAR member's data is its own bytes of the archive stream (the archive is
    compressed whole, if at all), so it can never pass 1:1 and gets no guard. A sparse
    member's holes are not stored, so it does, and the archive-wide total it is judged
    by still counts the members read before it."""
    path = tmp_path / "mixed.tar"
    path.write_bytes(_stored_then_holes())
    built = _count_guards(monkeypatch)
    read: list[str] = []
    with (
        open_archive(path, config=_TAR_RATIO) as reader,
        pytest.raises(AlwaysStopResourceLimitError, match="Archive-wide"),
    ):
        for member, stream in reader.stream_members():
            if stream is not None:
                read.append(member.name)
                _drain(stream)
    assert read == ["s0", "s1", "s2", "s3", "holes"]
    assert built == ["holes"]


def _newc(members: list[tuple[str, bytes]]) -> bytes:
    """A newc CPIO archive of regular files, then its trailer."""
    out = bytearray()
    for i, (name, data) in enumerate([*members, ("TRAILER!!!", b"")]):
        stored = name.encode() + b"\0"
        mode = 0o100644 if data or name != "TRAILER!!!" else 0
        fields = (i + 1, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(stored), 0)
        header = b"070701" + b"".join(b"%08X" % value for value in fields)
        out += header + stored + bytes(-(len(header) + len(stored)) % 4)
        out += data + bytes(-len(data) % 4)
    return bytes(out)


def _ar(members: list[tuple[str, bytes]]) -> bytes:
    return b"!<arch>\n" + b"".join(
        _ar_header(name + "/", len(data)) + data + bytes(len(data) % 2)
        for name, data in members
    )


_STORED_PLUGIN_FORMATS = {"a": _ar, "cpio": _newc}


@requires("archivey_package_formats")
@pytest.mark.parametrize("suffix", list(_STORED_PLUGIN_FORMATS))
def test_stored_plugin_members_are_not_guarded_but_still_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """An ar or CPIO member's data is stored as it is (a sequential plugin's
    ``data_length`` span), so like a TAR member it gets no per-member guard, and it
    counts at its size in the archive-wide total, once however often it is read."""
    members = [(f"m{i}", _noise()) for i in range(3)]
    path = tmp_path / f"plain.{suffix}"
    path.write_bytes(_STORED_PLUGIN_FORMATS[suffix](members))
    built = _count_guards(monkeypatch)
    with open_archive(path, config=_TAR_RATIO) as reader:
        for _member, stream in reader.stream_members():
            assert stream is not None
            _drain(stream)
        assert [reader.read(name) for name, _ in members] == [d for _, d in members]
        total = reader._read_ratio_tally.advance(-1, 0)  # type: ignore[attr-defined]
    assert built == []
    assert total == sum(len(data) for _, data in members)


@requires("archivey_package_formats")
@pytest.mark.parametrize("suffix", list(_STORED_PLUGIN_FORMATS))
def test_a_compressed_stored_plugin_bomb_read_whole_in_a_pass_is_refused(
    tmp_path: Path, suffix: str
) -> None:
    """With no member guard, a whole read of a stored member reads the outer guard's
    stream directly; its refusal, held for the read after the bytes before it, still
    comes out as the refusal, not as a cut archive."""
    archive = _STORED_PLUGIN_FORMATS[suffix]([("f", bytes(64 * _MIB))])
    path = tmp_path / f"bomb.{suffix}.gz"
    path.write_bytes(gzip.compress(archive))
    with (
        open_archive(path) as reader,
        pytest.raises(AlwaysStopResourceLimitError),
    ):
        for _member, stream in reader.stream_members():
            assert stream is not None
            stream.read()


def test_tar_holes_alone_pass_the_same_limit(tmp_path: Path) -> None:
    """The control for the test above: without the stored members, the same holes
    read in full, so it is their count in the total that refuses them there."""
    path = tmp_path / "holes.tar"
    stored = _tar_member("pad", _noise() * 16)  # keeps the archive at about 1 MiB
    holes = _gnu_sparse("holes", [(3 * _MIB // 2, 0)], 3 * _MIB // 2, b"")
    path.write_bytes(stored + holes + _TRAILER)
    with open_archive(path, config=_TAR_RATIO) as reader:
        assert reader.read("holes") == bytes(3 * _MIB // 2)


def test_tar_members_count_at_their_size_whether_read_or_not(tmp_path: Path) -> None:
    """An unguarded TAR member counts at its recorded size when its stream is handed
    out, not at what was read of it: the holes are refused here with the stored
    members open and nothing read from them yet. Counting bytes read instead (or
    counting them only when they close) would let the holes pass, as in the control
    above."""
    path = tmp_path / "unread.tar"
    path.write_bytes(_stored_then_holes())
    with open_archive(path, config=_TAR_RATIO, concurrent_operations=True) as reader:
        unread = [reader.open(f"s{i}") for i in range(4)]
        try:
            with pytest.raises(AlwaysStopResourceLimitError, match="Archive-wide"):
                reader.read("holes")
        finally:
            for stream in unread:
                stream.close()


def _tar_gz_of_zeros(path: Path, size: int) -> Path:
    raw = _tar_member("zeros", bytes(size)) + _TRAILER
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf, tarfile.open(path, "w:gz") as out:
        for info in tf:
            out.addfile(info, tf.extractfile(info))
    return path


@pytest.mark.parametrize("streaming", [False, True])
def test_the_readers_ratio_holds_a_compressed_tars_extraction(
    tmp_path: Path, streaming: bool
) -> None:
    # The ratio guard on a .tar.gz's decoded stream is built at open, from the
    # reader's config, and it holds extract_all's decodes as it holds reads.
    path = _tar_gz_of_zeros(tmp_path / "zeros.tar.gz", 4 * _MIB)
    tight = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=10.0, ratio_activation_threshold=1024)
    )
    with (
        open_archive(path, streaming=streaming, config=tight) as reader,
        pytest.raises(ResourceLimitError, match="max_ratio=10:1"),
    ):
        reader.extract_all(tmp_path / "out")
    off = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(path, streaming=streaming, config=off) as reader:
        reader.extract_all(tmp_path / "out2")
    assert (tmp_path / "out2" / "zeros").stat().st_size == 4 * _MIB


def test_a_members_list_still_reports_an_unmatched_entry_under_unlimited(
    tmp_path: Path,
) -> None:
    # A members= list is archivey's own selector and keeps what it reports.
    from archivey import DiagnosticCode

    path = _tar_gz_of_zeros(tmp_path / "bomb.tar.gz", 1024)
    with open_archive(path) as reader:
        report = reader.extract_all(
            tmp_path / "out",
            members=["zeros", "missing"],
            limits=ExtractionLimits.UNLIMITED,
        )
    assert report.diagnostics.counts[DiagnosticCode.MEMBER_SELECTOR_UNMATCHED] == 1
    assert (tmp_path / "out" / "zeros").stat().st_size == 1024


def test_a_seek_that_raised_part_way_leaves_tell_where_the_next_read_starts() -> None:
    """A seek to the end of a stored ZipCrypto member decrypts what it skips, so a
    source error can stop it with the decryptor already moved. ``tell()`` follows it."""
    data = Random(3).randbytes(600_000)
    source = FailsOnce(
        build_zipcrypto_zip(b"pw", b"member.bin", data, compression=zipfile.ZIP_STORED)
    )
    with (
        open_archive(source, password=b"pw", seekable_members=True) as reader,
        reader.open("member.bin") as stream,
    ):
        assert stream.read(100) == data[:100]
        source.arm(at=400_000)
        with pytest.raises(OSError, match="failed once"):
            stream.seek(0, io.SEEK_END)
        at = stream.tell()
        assert stream.read(50) == data[at : at + 50]


_LOW_FLOORS = ArchiveyConfig(
    decoder_limits=DecoderLimits(
        max_ratio=50,
        ratio_activation_threshold=64 * 1024,
        live_ratio_activation_threshold=_MIB,
    )
)


def _read_on_after_errors(stream: BinaryIO) -> tuple[bytes, list[str], bool]:
    """Read in steps and go on after each error, as a caller that retries does: the
    bytes received, the errors, and whether the stream came to a clean end."""
    received: list[bytes] = []
    errors: list[str] = []
    while len(errors) < 400:
        at = stream.tell()
        assert at == sum(map(len, received))
        try:
            chunk = stream.read(65536)
        except ArchiveyError as e:
            errors.append(type(e).__name__)
            continue
        if not chunk:
            return b"".join(received), errors, True
        received.append(chunk)
    return b"".join(received), errors, False


def test_a_piped_member_refused_by_the_ratio_never_ends_as_complete() -> None:
    """The bytes read so far are what the ratio is judged by, so data that compresses
    badly after the zeros brings a later read under the limit again. That read must not
    skip the bytes refused before it."""

    class Sink(io.RawIOBase):
        """Cannot seek, so ``zipfile`` writes the sizes after the data."""

        data = b""

        def writable(self) -> bool:
            return True

        def write(self, b: bytes) -> int:  # type: ignore[override]
            self.data += bytes(b)
            return len(b)

    plain = bytes(20 * _MIB) + Random(90).randbytes(900_000)
    sink = Sink()
    with zipfile.ZipFile(cast("BinaryIO", sink), "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.bin", plain)
    with open_pipe(NonSeekableBytesIO(sink.data), config=_LOW_FLOORS) as reader:
        passed = reader.stream_members()
        member, stream = next(passed)
        assert stream is not None
        received, errors, ended = _read_on_after_errors(stream)
        assert not ended
        assert plain.startswith(received)
        assert set(errors) == {"ResourceLimitError"}
        assert member.verified is not Verification.CHECKSUM
        passed.close()


def test_every_read_after_a_ratio_refusal_raises_the_limit(tmp_path: Path) -> None:
    plain = bytes(8 * _MIB) + Random(90).randbytes(20_000)
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.bin", plain)
    with (
        open_archive(path, config=_LOW_FLOORS) as reader,
        reader.open("bomb.bin") as stream,
    ):
        received, errors, ended = _read_on_after_errors(stream)
    assert not ended
    assert plain.startswith(received)
    assert set(errors) == {"ResourceLimitError"}


@pytest.mark.parametrize("kept", [False, True], ids=["sized", "with-kept-bytes"])
def test_a_refused_read_leaves_the_position_where_the_caller_is(kept: bool) -> None:
    """``tell()``, ``SEEK_CUR`` and a failed seek count from the last byte the caller
    got, not from the decoder, which is past the refused bytes."""

    class Decoder(_Decoder):
        fail = 0

        def readinto(self, b: memoryview) -> int:  # type: ignore[override]
            if self.fail and self._data.tell() >= self.fail:
                self.fail = 0
                raise OSError("once")
            return super().readinto(b)

        def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
            if offset == 7:
                raise OSError("bad seek")
            return super().seek(offset, whence)

    decoder = Decoder(Random(1).randbytes(8 * _MIB))
    limits = DecoderLimits(max_ratio=50, ratio_activation_threshold=2 * _MIB)
    guard = _guard(decoder, size=None, compressed_size=100, limits=limits)
    start = guard.read(100_000)
    if kept:
        # The read to the end keeps the bytes it had when the source failed.
        decoder.fail = _MIB
        with pytest.raises(OSError, match="once"):
            guard.read()
    for _ in range(2):
        with pytest.raises(ResourceLimitError):
            guard.read(6 * _MIB)
        assert guard.tell() == len(start)
    with pytest.raises(OSError, match="bad seek"):
        guard.seek(7)
    assert guard.tell() == len(start)
    with pytest.raises(ResourceLimitError):
        guard.read(1)
    assert guard.seek(10, io.SEEK_CUR) == len(start) + 10
    assert guard.read(10) == decoder._data.getvalue()[100_010:100_020]
