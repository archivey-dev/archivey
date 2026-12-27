"""A reader tells the stream it seeks in where it will seek (``expect_seek_to``), and a
zlib-family decoder keeps its snapshot there instead of wherever its spacing falls.

The TAR walk reports each member's start, so a member opened after the listing decodes
from its own header. The hint only moves snapshots: the bytes a seek returns are the
same with and without it.
"""

from __future__ import annotations

import bz2
import functools
import gzip
import io
import itertools
import random
import tarfile
import zlib
from typing import Any

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams.codecs import Codec, open_codec_stream
from archivey.internal.streams.codecs.deflate_decoder import (
    EXPECTED_SPACING,
    SNAPSHOT_SPACING,
    ZlibSnapshot,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.native_memory import ZLIB_COPY_LEAKS
from archivey.internal.streams.resume import tell_expected_seek

pytestmark = pytest.mark.skipif(
    ZLIB_COPY_LEAKS, reason="no zlib snapshots where copy() leaks (PyPy)"
)

_OFF = ArchiveyConfig(use_rapidgzip="off")


@functools.cache
def _payload() -> bytes:
    """About 6 MiB of text-like data: compressible, so it spans many feeds."""
    rng = random.Random(5)
    words = [rng.randbytes(rng.randrange(2, 9)).hex().encode() for _ in range(4000)]
    return b" ".join(rng.choice(words) for _ in range(500_000))[: 6 << 20]


def _open(codec: Codec, data: bytes, *, seekable: bool = True) -> Any:
    config = StreamConfig(seekable=seekable, use_rapidgzip=AcceleratorMode.OFF)
    return open_codec_stream(codec, io.BytesIO(data), config=config)


def _engine(stream: Any) -> DecompressorStream:
    inner = stream
    while not isinstance(inner, DecompressorStream):
        inner = inner._inner
    return inner


def _snapshots(stream: Any) -> list[int]:
    return [
        p.decompressed_offset
        for p in _engine(stream)._seek_points
        if isinstance(p.state, ZlibSnapshot)
    ]


def _read_in_steps(stream: Any, step: int = 300_000) -> bytes:
    return b"".join(iter(lambda: stream.read(step), b""))


@pytest.mark.parametrize(
    ("codec", "pack"),
    [
        (Codec.GZIP, lambda data: gzip.compress(data, 6)),
        (Codec.ZLIB, lambda data: zlib.compress(data, 6)),
    ],
    ids=["gzip", "zlib"],
)
def test_a_snapshot_is_kept_at_an_expected_offset(codec: Codec, pack: Any) -> None:
    payload = _payload()
    # Odd offsets, so no feed would end there by chance.
    expected = [1_234_567, 2_000_001, 4_100_003]
    with _open(codec, pack(payload)) as stream:
        for offset in expected:
            tell_expected_seek(stream, offset)
        assert _read_in_steps(stream) == payload
        offsets = _snapshots(stream)
        assert set(expected) <= set(offsets)
        for offset in expected:
            stream.seek(offset)
            assert stream.read(70_000) == payload[offset : offset + 70_000]
            assert _engine(stream).nearest_resume_offset(offset) == offset


def test_the_hint_reaches_the_decoder_whatever_order_it_comes_in() -> None:
    payload = _payload()
    with _open(Codec.GZIP, gzip.compress(payload, 6)) as stream:
        for offset in (3_000_001, 1_500_001, 3_000_001):
            tell_expected_seek(stream, offset)
        assert _read_in_steps(stream) == payload
        assert {1_500_001, 3_000_001} <= set(_snapshots(stream))


def test_expected_offsets_too_close_together_do_not_each_get_a_snapshot() -> None:
    """A snapshot holds about 40 KiB, so one for every small member would cost more
    than the members. Expected offsets closer than ``EXPECTED_SPACING`` share one."""
    payload = _payload()
    with _open(Codec.GZIP, gzip.compress(payload, 6)) as stream:
        for offset in range(1_000_001, 5_000_000, 10_000):
            tell_expected_seek(stream, offset)
        assert _read_in_steps(stream, 50_000) == payload
        offsets = _snapshots(stream)
        gaps = [b - a for a, b in itertools.pairwise(offsets)]
        assert min(gaps) >= EXPECTED_SPACING
        # Denser than the spacing a stream keeps when nobody says where it will seek.
        inside = [o for o in offsets if 1_000_000 <= o <= 5_000_000]
        assert len(inside) >= 2 * (4_000_000 // SNAPSHOT_SPACING)


def test_an_offset_the_decoder_already_passed_changes_nothing() -> None:
    """A small member's start is reported after the decoder read past it. No feed
    starts there any more, and a snapshot anywhere else would help no seek."""
    payload = _payload()
    compressed = gzip.compress(payload, 6)
    kept = []
    for told in (False, True):
        with _open(Codec.GZIP, compressed) as stream:
            assert stream.read(2_000_000) == payload[:2_000_000]
            if told:
                tell_expected_seek(stream, 1_999_000)
            stream.read(1_500_000)
            kept.append(_snapshots(stream))
    assert kept[0] == kept[1]
    assert kept[0]


def test_without_restart_points_the_hint_keeps_nothing() -> None:
    payload = _payload()
    with _open(Codec.GZIP, gzip.compress(payload, 6), seekable=False) as stream:
        tell_expected_seek(stream, 1_234_567)
        assert _read_in_steps(stream) == payload
        assert _snapshots(stream) == []


def test_a_decoder_that_cannot_place_points_ignores_the_hint() -> None:
    payload = _payload()[: 2 << 20]
    with _open(Codec.BZIP2, bz2.compress(payload)) as stream:
        tell_expected_seek(stream, 1_234_567)
        assert _read_in_steps(stream) == payload
        stream.seek(1_234_567)
        assert stream.read(1000) == payload[1_234_567:1_235_567]


def test_an_unbounded_read_passes_expected_offsets_without_stopping() -> None:
    payload = _payload()
    with _open(Codec.GZIP, gzip.compress(payload, 6)) as stream:
        tell_expected_seek(stream, 1_234_567)
        assert stream.read() == payload
        stream.seek(1_234_567)
        assert stream.read(1000) == payload[1_234_567:1_235_567]


# --- the TAR walk ---------------------------------------------------------------------


def _tar_gz(sizes: list[int]) -> tuple[bytes, list[tuple[int, int, bytes]]]:
    """A tar.gz of text members, and each member's header offset, data offset and
    data."""
    rng = random.Random(9)
    words = [rng.randbytes(rng.randrange(2, 9)).hex().encode() for _ in range(2000)]
    raw = io.BytesIO()
    datas = []
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for i, size in enumerate(sizes):
            data = b" ".join(rng.choice(words) for _ in range(size // 6))[:size]
            data = data.ljust(size, b".")
            info = tarfile.TarInfo(f"m{i:04d}")
            info.size = size
            tar.addfile(info, io.BytesIO(data))
            datas.append(data)
    raw.seek(0)
    with tarfile.open(fileobj=raw) as tar:
        places = [(m.offset, m.offset_data) for m in tar]
    return gzip.compress(raw.getvalue(), 6), [
        (header, start, data)
        for (header, start), data in zip(places, datas, strict=True)
    ]


def test_tar_keeps_a_snapshot_at_each_large_members_header() -> None:
    sizes = [700_001, 1_300_003, 400_007, 2_500_001, 900_011]
    data, members = _tar_gz(sizes)
    with archivey.open_archive(io.BytesIO(data), config=_OFF) as reader:
        listed = [m for m in reader.members() if m.is_file]
        engine = _engine(reader._stream)  # type: ignore[attr-defined]
        # The first member's header is the start of the stream, which needs no point.
        for header, start, _ in members[1:]:
            assert engine.nearest_resume_offset(start) == header
        for member, (_, _, content) in reversed(
            list(zip(listed, members, strict=True))
        ):
            with reader.open(member) as stream:
                assert stream.read() == content


def _mixed_sizes() -> list[int]:
    rng = random.Random(7)
    return [rng.choice([1_000, 200_000]) for _ in range(200)]


@pytest.mark.parametrize(
    "sizes",
    [
        *(
            [size] * (6_000_000 // size)
            for size in (3_000, 7_680, 8_000, 100_000, 150_000, 300_000)
        ),
        # One read of the walk covers several of these, so most headers are named
        # after the decode passed them.
        [1_000] * 6_000,
        _mixed_sizes(),
    ],
    ids=["3000", "7680", "8000", "100000", "150000", "300000", "1000", "mixed"],
)
def test_tar_snapshots_sit_at_member_headers(sizes: list[int]) -> None:
    """A snapshot inside a member does not help opening it. Sizes that are not a
    multiple of the walk's reads, so no feed starts at a header by chance, and 7,680
    bytes, where each read of the walk ends exactly at the header it names next."""
    data, members = _tar_gz(sizes)
    headers = {header for header, _, _ in members}
    # Where the last member's data ends, the walk expects one more header.
    end = members[-1][1] + -(-sizes[-1] // 512) * 512
    headers.add(end)
    with archivey.open_archive(io.BytesIO(data), config=_OFF) as reader:
        list(reader.members())
        offsets = _snapshots(reader._stream)  # type: ignore[attr-defined]
    assert len(offsets) >= end // (EXPECTED_SPACING + max(sizes)) - 1
    assert set(offsets) <= headers


def test_tar_of_small_members_keeps_snapshots_closer_than_the_default() -> None:
    data, members = _tar_gz([20_000] * 300)
    with archivey.open_archive(io.BytesIO(data), config=_OFF) as reader:
        listed = [m for m in reader.members() if m.is_file]
        engine = _engine(reader._stream)  # type: ignore[attr-defined]
        furthest = max(
            start - engine.nearest_resume_offset(start) for _, start, _ in members
        )
        assert furthest < SNAPSHOT_SPACING * 3 // 4
        gaps = [b - a for a, b in itertools.pairwise(_snapshots(reader._stream))]  # type: ignore[attr-defined]
        assert min(gaps) >= EXPECTED_SPACING
        for member, (_, _, content) in list(zip(listed, members, strict=True))[::37]:
            with reader.open(member) as stream:
                assert stream.read() == content


def test_a_streaming_tar_keeps_no_snapshot() -> None:
    data, _ = _tar_gz([700_001, 1_300_003])
    with archivey.open_archive(io.BytesIO(data), config=_OFF, streaming=True) as reader:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        assert _snapshots(reader._stream) == []  # type: ignore[attr-defined]
