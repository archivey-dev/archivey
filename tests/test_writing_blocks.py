"""``block_size=``: compressed output that a reader can enter in the middle."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import random
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import ArchiveyError, ArchiveyUsageError
from archivey.internal.streams.codecs import deps
from archivey.writing import create_archive, create_stream

FORMATS = [
    "gz",
    "bz2",
    "xz",
    pytest.param(
        "zst",
        marks=pytest.mark.skipif(
            not deps.zstd.available(), reason="zstd is not installed"
        ),
    ),
]
_RANDOM = random.Random(0)
#: Half of it does not compress, so blocks differ in size and some grow.
DATA = b"".join(
    _RANDOM.randbytes(50_000) + bytes([i % 256]) * 50_000 for i in range(20)
)


def _pack(data: bytes, fmt: str, block_size: int, step: int = 70_001) -> bytes:
    out = io.BytesIO()
    with create_stream(out, fmt, block_size=block_size) as stream:
        for at in range(0, len(data), step):
            stream.write(data[at : at + step])
    return out.getvalue()


def _whole(packed: bytes, fmt: str) -> bytes:
    if fmt == "gz":
        return gzip.decompress(packed)
    if fmt == "bz2":
        return bz2.decompress(packed)
    if fmt == "xz":
        return lzma.decompress(packed)
    return deps.zstd.load().decompress(packed)


@pytest.mark.parametrize("block_size", [4096, 65_280, 65_281, 300_000, 5_000_000])
@pytest.mark.parametrize("fmt", FORMATS)
def test_any_tool_reads_the_whole(fmt: str, block_size: int) -> None:
    for data in (b"", b"x", DATA[: block_size * 2], DATA):
        packed = _pack(data, fmt, block_size)
        assert _whole(packed, fmt) == data
        with archivey.open_stream(io.BytesIO(packed), format=fmt) as stream:
            assert stream.read() == data
    if fmt != "gz" or block_size <= 65_280:
        # The bytes do not depend on how the data was handed over. zlib-ng's do, so for
        # gzip only the blocks that are compressed in one go promise it.
        assert _pack(DATA, fmt, block_size, 1_000_000) == _pack(DATA, fmt, block_size)


class _Counting(io.BytesIO):
    taken = 0

    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        self.taken += len(data)
        return data

    def readinto(self, buffer: Any, /) -> int:
        count = super().readinto(buffer)
        self.taken += count
        return count


@pytest.mark.parametrize("fmt", ["xz", FORMATS[3]])
def test_a_jump_reads_little(fmt: str) -> None:
    data = _RANDOM.randbytes(8_000_000)
    source = _Counting(_pack(data, fmt, 1_000_000))
    with archivey.open_stream(source, format=fmt, seekable=True) as stream:
        stream.seek(7_000_000)
        assert stream.read(10) == data[7_000_000:7_000_010]
    # xz has no table of its streams: the reader goes from one's end to the next, and
    # each stop fills a buffer, which holds 128 KiB from Python 3.15 on.
    assert source.taken < (6_000_000 if fmt == "xz" else 2_500_000)


@pytest.mark.parametrize("block_size", [4096, 65_280])
@pytest.mark.skipif(not shutil.which("bgzip"), reason="needs bgzip")
def test_bgzip_reads_small_gzip_blocks(block_size: int, tmp_path: Path) -> None:
    path = tmp_path / "x.gz"
    path.write_bytes(_pack(DATA, "gz", block_size))
    subprocess.run(["bgzip", "--reindex", path], check=True, capture_output=True)
    piece = subprocess.run(
        ["bgzip", "-b", "1234567", "-s", "100", path], check=True, capture_output=True
    ).stdout
    assert piece == DATA[1_234_567:1_234_667]


@pytest.mark.parametrize("size", [0, 10, 100_000, 200_000, 250_000])
@pytest.mark.parametrize("block_size", [50_000, 100_000])
@pytest.mark.parametrize("fmt", FORMATS)
def test_given_up_output_is_refused(fmt: str, block_size: int, size: int) -> None:
    out = io.BytesIO()
    with (
        pytest.raises(OSError, match="stop"),
        create_stream(out, fmt, block_size=block_size) as stream,
    ):
        stream.write(DATA[:size])
        raise OSError("stop")
    with pytest.raises(Exception):  # noqa: B017 - each library has its own
        _whole(out.getvalue(), fmt)
    with (
        pytest.raises(ArchiveyError),
        archivey.open_stream(io.BytesIO(out.getvalue()), format=fmt) as read,
    ):
        read.read()


def test_tar(tmp_path: Path) -> None:
    path = tmp_path / "x.tar.xz"
    with create_archive(path, block_size=100_000) as archive:
        for i in range(20):
            archive.add_bytes(str(i), DATA[i * 1000 : i * 1000 + 50_000])
    with archivey.open_archive(path) as reader:
        assert reader.read("17") == DATA[17_000:67_000]
        assert reader.verify_all().ok


def test_usage(tmp_path: Path) -> None:
    for wrong in (0, 100, 1 << 31, "64k", True):
        with pytest.raises(ArchiveyUsageError, match="block_size="):
            create_stream(tmp_path / "x.gz", block_size=wrong)  # ty: ignore[invalid-argument-type]
    for name in ("x.zip", "x.tar"):
        with pytest.raises(ArchiveyUsageError, match="block_size="):
            create_archive(tmp_path / name, block_size=100_000)
