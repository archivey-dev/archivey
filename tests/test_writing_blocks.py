"""``block_size=``: compressed output that a reader can enter in the middle."""

from __future__ import annotations

import gzip
import io
import lzma
import random
import shutil
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import (
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    UnsupportedFeatureError,
)
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.bgzf_index import walk_bgzf
from archivey.internal.writing import blocks
from archivey.writing import create_archive, create_stream

FORMATS = [
    "gz",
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


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_jump_reads_little(fmt: str) -> None:
    data = _RANDOM.randbytes(8_000_000)
    source = _Counting(_pack(data, fmt, 1_000_000))
    # rapidgzip would index the whole gzip file instead of reading the stored sizes.
    config = ArchiveyConfig(use_rapidgzip="off")
    with archivey.open_stream(
        source, format=fmt, seekable=True, config=config
    ) as stream:
        stream.seek(7_000_000)
        assert stream.read(10) == data[7_000_000:7_000_010]
    # xz has no table of its streams: the reader goes from one's end to the next, and
    # each stop fills a buffer, which holds 128 KiB from Python 3.15 on.
    assert source.taken < (6_000_000 if fmt == "xz" else 2_500_000)


@pytest.mark.parametrize("block_size", [4096, 65_280, 65_281])
def test_gzip_blocks_name_their_sizes(block_size: int) -> None:
    packed = _pack(DATA, "gz", block_size)
    found, size, thinned = walk_bgzf(io.BytesIO(packed), len(packed))
    assert size == len(DATA)
    assert not thinned
    # BGZF has an empty block at its end.
    count = -(-len(DATA) // block_size) + (block_size <= 65_280)
    assert len(found) == count


def test_a_gzip_block_that_grows_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    """As zlib-ng's level 1 does with random data: too large for BGZF's 64 KiB."""

    class Growing(blocks.DeflateEncoder):
        def __init__(self, level: int) -> None:
            super().__init__(level)
            self._grows = level > 0

        def compress(self, data: bytes, /) -> bytes:
            if not self._grows:
                return super().compress(data)
            return b"".join(
                self._z.compress(data[i : i + 50]) + self._z.flush(zlib.Z_FULL_FLUSH)
                for i in range(0, len(data), 50)
            )

    monkeypatch.setattr(blocks, "DeflateEncoder", Growing)
    data = _RANDOM.randbytes(65_280)
    packed = _pack(data, "gz", 65_280)
    assert len(packed) < 0x10000
    assert gzip.decompress(packed) == data
    found, size, _ = walk_bgzf(io.BytesIO(packed), len(packed))
    assert (len(found), size) == (2, len(data))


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


@pytest.mark.parametrize("last", ["compress", "finish"])
@pytest.mark.parametrize("fail_at", [1, 2, 4])
@pytest.mark.parametrize("step", [50_000, 250_000])
@pytest.mark.parametrize("fmt", [*FORMATS, "gz-large"])
def test_a_compressor_that_fails_leaves_output_that_is_refused(
    fmt: str, step: int, fail_at: int, last: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Memory runs out when a block starts or ends, with whole blocks already out."""
    block_size = 100_000 if fmt == "gz-large" else 50_000
    fmt = fmt.removesuffix("-large")
    out = io.BytesIO()
    stream = create_stream(out, fmt, block_size=block_size)
    encoder: Any = stream._output._encoder  # ty: ignore[unresolved-attribute]
    make = encoder._make
    calls = 0

    def failing() -> Any:
        nonlocal calls
        calls += 1
        if calls == fail_at and last == "compress":
            raise MemoryError("stop")
        inner = make()
        if calls == fail_at:
            monkeypatch.setattr(inner, "finish", raise_memory_error, raising=False)
        return inner

    def raise_memory_error() -> bytes:
        raise MemoryError("stop")

    monkeypatch.setattr(encoder, "_make", failing)
    data = DATA[: block_size * (fail_at + 1)]
    with pytest.raises(MemoryError, match="stop"), stream:
        for at in range(0, len(data), step):
            stream.write(data[at : at + step])
    assert out.getvalue()
    with pytest.raises(Exception):  # noqa: B017 - each library has its own
        _whole(out.getvalue(), fmt)
    with (
        pytest.raises(ArchiveyError),
        archivey.open_stream(io.BytesIO(out.getvalue()), format=fmt) as read,
    ):
        read.read()


@pytest.mark.parametrize("fmt", [*FORMATS, "gz-large"])
def test_a_last_block_that_fails_leaves_output_that_is_refused(
    fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole blocks before it would read as a complete file."""
    block_size = 100_000 if fmt == "gz-large" else 50_000
    fmt = fmt.removesuffix("-large")
    out = io.BytesIO()
    stream = create_stream(out, fmt, block_size=block_size)
    stream.write(DATA[: 4 * block_size + 10])

    def fail() -> bytes:
        raise MemoryError("stop")

    encoder: Any = stream._output._encoder  # ty: ignore[unresolved-attribute]
    monkeypatch.setattr(encoder._inner, "finish", fail)
    with pytest.raises(MemoryError, match="stop"):
        stream.close()
    assert out.getvalue()
    with pytest.raises(Exception):  # noqa: B017 - each library has its own
        _whole(out.getvalue(), fmt)
    with (
        pytest.raises(ArchiveyError),
        archivey.open_stream(io.BytesIO(out.getvalue()), format=fmt) as read,
    ):
        read.read()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux"
)
def test_one_compressor_at_a_time() -> None:
    """Each of xz's at level 9 takes 674 MB, so two don't fit under this limit."""
    code = """
import io, resource
from archivey.writing import create_stream
with open("/proc/self/statm") as f:
    now = int(f.read().split()[0]) * resource.getpagesize()
limit = now + (900 << 20)
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
out = io.BytesIO()
with create_stream(out, "xz", level=9, block_size=4096) as stream:
    for _ in range(3):
        stream.write(bytes(4096))
"""
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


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
    for name in ("x.zip", "x.tar", "x.tar.bz2"):
        with pytest.raises(ArchiveyUsageError, match="block_size="):
            create_archive(tmp_path / name, block_size=100_000)
    # As without block_size=.
    with pytest.raises(UnsupportedFeatureError, match="cannot write lz4"):
        create_stream(io.BytesIO(), "lz4", block_size=100_000)
    with pytest.raises(UnsupportedFeatureError, match="cannot write lz4"):
        create_archive(io.BytesIO(), "tar.lz4", block_size=100_000)
