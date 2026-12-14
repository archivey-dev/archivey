"""Random access in bzip3: every block is a seek point, and the block headers are an index.

``seekable-decompressor-streams`` §"bzip3 uses its blocks". Each block decodes on its own
and its header gives its compressed and decoded size, so a forward read records each
block's start, and on a source that can seek the headers are walked without decoding.
The walk is trusted like the xz and lzip indexes (threat-model O17).
"""

from __future__ import annotations

import functools
import io
import random
import struct
from typing import Any

import pytest

from archivey.config import ProcessIsolation
from archivey.exceptions import CorruptionError, TruncatedError
from archivey.internal.config import StreamConfig
from archivey.internal.streams.codecs import Codec, bzip3_codec, open_codec_stream
from archivey.internal.streams.codecs.framed_decoder import BlockState
from archivey.internal.streams.decompressor_stream import DecompressorStream, SeekPoint
from tests.conftest import requires

pytestmark = requires("bz3")

BLOCK = 65 << 10
# Six blocks of hard-to-compress bytes, so each block is about its own size.
DATA = random.Random(3).randbytes(BLOCK * 5 + 1000)
STARTS = list(range(0, len(DATA), BLOCK))


def _bz3(data: bytes = DATA, block_size: int = BLOCK) -> bytes:
    from bz3.backends import BZ3Compressor

    compressor = BZ3Compressor(block_size)
    return compressor.compress(data) + compressor.flush()


@functools.cache
def _raw() -> bytes:
    """The six-block file, built on first use: the core-only legs lack ``bz3``."""
    return _bz3()


def _block_offsets(raw: bytes) -> list[int]:
    out, pos = [], 9
    while pos < len(raw):
        out.append(pos)
        pos += 8 + struct.unpack_from("<i", raw, pos)[0]
    return out


def _open(
    source: Any,
    *,
    seekable: bool = True,
    isolation: ProcessIsolation = ProcessIsolation.NONE,
    collector: Any = None,
) -> Any:
    config = StreamConfig(
        seekable=seekable, process_isolation=isolation, collector=collector
    )
    return open_codec_stream(Codec.BZIP3, source, config=config)


def _engine(stream: Any) -> DecompressorStream:
    inner = stream
    while not isinstance(inner, DecompressorStream):
        inner = inner._inner
    return inner


def _points(stream: Any) -> list[int]:
    return [p.decompressed_offset for p in _engine(stream)._seek_points]


@pytest.fixture
def decoded_blocks(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many bytes each block decode produced, in order."""
    seen: list[int] = []
    original = bzip3_codec.Bzip3Decompressor._decode_block

    def counting(self: Any, compressed: int, decoded: int) -> None:
        seen.append(decoded)
        original(self, compressed, decoded)

    monkeypatch.setattr(bzip3_codec.Bzip3Decompressor, "_decode_block", counting)
    return seen


def test_the_file_has_several_blocks() -> None:
    assert len(_block_offsets(_raw())) == len(STARTS)


def test_the_walk_gives_the_size_and_every_block_without_decoding(
    decoded_blocks: list[int],
) -> None:
    with _open(io.BytesIO(_raw())) as stream:
        assert stream.seek(0, io.SEEK_END) == len(DATA)
        assert decoded_blocks == []
        assert _points(stream) == STARTS


@pytest.mark.parametrize("isolation", list(ProcessIsolation), ids=lambda i: i.name)
def test_a_seek_decodes_only_the_block_it_lands_in(
    isolation: ProcessIsolation, decoded_blocks: list[int]
) -> None:
    with _open(io.BytesIO(_raw()), isolation=isolation) as stream:
        for pos in (STARTS[4] + 7, STARTS[1] + 3, len(DATA) - 5, STARTS[2]):
            del decoded_blocks[:]
            assert stream.seek(pos) == pos
            assert stream.read(5) == DATA[pos : pos + 5]
            assert len(decoded_blocks) == 1


def test_a_forward_read_records_each_block() -> None:
    with _open(io.BytesIO(_raw())) as stream:
        assert stream.read() == DATA
        assert _points(stream) == STARTS


def test_a_backward_seek_after_a_read_resumes_at_its_block(
    decoded_blocks: list[int],
) -> None:
    with _open(io.BytesIO(_raw())) as stream:
        assert stream.read() == DATA
        del decoded_blocks[:]
        assert _engine(stream).nearest_resume_offset(STARTS[2] + 9) == STARTS[2]
        stream.seek(STARTS[2] + 9)
        assert stream.read(100) == DATA[STARTS[2] + 9 : STARTS[2] + 109]
        assert len(decoded_blocks) == 1


def test_undeclared_seek_demand_keeps_no_points() -> None:
    with _open(io.BytesIO(_raw()), seekable=False) as stream:
        assert stream.read() == DATA
        assert _points(stream) == [0]


def test_a_file_of_one_block_has_no_point_but_the_start() -> None:
    raw = _bz3(b"abc" * 100)
    with _open(io.BytesIO(raw)) as stream:
        assert stream.seek(0, io.SEEK_END) == 300
        assert _points(stream) == [0]
        stream.seek(150)
        assert stream.read() == (b"abc" * 100)[150:]


def test_an_empty_file_has_size_zero() -> None:
    raw = _bz3(b"")
    with _open(io.BytesIO(raw)) as stream:
        assert stream.seek(0, io.SEEK_END) == 0
        assert stream.read() == b""


def test_a_file_cut_inside_a_block_has_no_size_and_raises_at_the_cut() -> None:
    last = _block_offsets(_raw())[-1]
    raw = _raw()[: last + 20]
    with _open(io.BytesIO(raw)) as stream:
        assert _engine(stream).try_get_size() is None
        # The blocks before the cut are still points.
        stream.seek(STARTS[3] + 1)
        assert stream.read(10) == DATA[STARTS[3] + 1 : STARTS[3] + 11]
        with pytest.raises(TruncatedError):
            stream.seek(STARTS[5] + 1)
            stream.read(10)


def test_bytes_after_the_last_block_end_the_walk_and_fail_the_decode() -> None:
    with _open(io.BytesIO(_raw() + b"junk!!!!!!")) as stream:
        assert _engine(stream).try_get_size() is None
        stream.seek(STARTS[4])
        assert stream.read(BLOCK) == DATA[STARTS[4] : STARTS[5]]
        with pytest.raises(CorruptionError):
            stream.read()


def _read_until_error(stream: Any, chunk: int) -> bytes:
    """Bounded reads until the stream raises ``CorruptionError``."""
    got = bytearray()
    with pytest.raises(CorruptionError, match="decoded bytes"):
        while piece := stream.read(chunk):
            got += piece
    return bytes(got)


@pytest.mark.parametrize("isolation", list(ProcessIsolation), ids=lambda i: i.name)
@pytest.mark.parametrize("chunk", [4 << 10, 1 << 20], ids=["4KiB", "1MiB"])
@pytest.mark.parametrize("point", ["walked", "recorded"])
def test_a_seek_before_a_bad_block_header_gets_the_good_blocks_first(
    isolation: ProcessIsolation,
    chunk: int,
    point: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read resumed at a block returns every byte up to a bad block header before it
    raises, as a read from the start does (``compressed-streams`` §"In-house decoders
    hand back their bytes before an error"). The point comes from the header walk, or
    from a forward read that recorded it and stopped before the bad header: a stream
    that already raised withholds a rewound read's last bytes (``ArchiveStreamImpl``),
    which is not what this pins."""
    raw = bytearray(_raw())
    struct.pack_into("<i", raw, _block_offsets(_raw())[3] + 4, BLOCK + 1)
    pos = STARTS[1] + 3
    with _open(io.BytesIO(bytes(raw)), isolation=isolation) as stream:
        if point == "recorded":
            assert stream.read(STARTS[2] + 10) == DATA[: STARTS[2] + 10]
        else:
            # The walk stops at the bad header: no size, the points before it.
            assert _engine(stream).try_get_size() is None
        assert _points(stream) == STARTS[:3]
        # Which block each decode gave, by its first bytes.
        firsts: list[bytes] = []
        original = bzip3_codec.Bzip3Decompressor._decode_block

        def noting(self: Any, compressed: int, decoded: int) -> None:
            original(self, compressed, decoded)
            firsts.append(bytes(self._output[:16]))

        monkeypatch.setattr(bzip3_codec.Bzip3Decompressor, "_decode_block", noting)
        stream.seek(pos)
        assert _read_until_error(stream, chunk) == DATA[pos : STARTS[3]]
        # The seek resumed at block 1: block 0 is not decoded again.
        assert DATA[:16] not in firsts
        assert firsts[:2] == [DATA[start : start + 16] for start in STARTS[1:3]]


@pytest.mark.parametrize(
    ("compressed", "decoded"),
    [(None, BLOCK + 1), (0, BLOCK), (7, 1), (8, 1)],
    ids=["decoded-over-block", "empty", "under-8", "empty-literal-with-output"],
)
def test_the_walk_stops_at_a_header_the_decoder_would_refuse(
    compressed: int | None, decoded: int
) -> None:
    offsets = _block_offsets(_raw())
    raw = bytearray(_raw())
    if compressed is not None:
        struct.pack_into("<i", raw, offsets[3], compressed)
    struct.pack_into("<i", raw, offsets[3] + 4, decoded)
    points, size = _walk(io.BytesIO(raw), SeekPoint(0, 0))
    assert [p.decompressed_offset for p in points] == STARTS[1:3]
    assert size is None


def test_the_walk_lists_only_points_after_the_last_known_one() -> None:
    points, size = _walk(io.BytesIO(_raw()), SeekPoint(STARTS[3], 0))
    assert [p.decompressed_offset for p in points] == STARTS[4:]
    assert [p.compressed_offset for p in points] == _block_offsets(_raw())[4:]
    assert all(p.state == BlockState(BLOCK) for p in points)
    assert size == len(DATA)


@pytest.mark.parametrize(
    "raw", [b"", b"BZ3v", b"BZ2v1\x00\x00\x01\x00", b"BZ3v1\x00\x00\x00\x00"]
)
def test_the_walk_finds_nothing_without_a_valid_header(raw: bytes) -> None:
    assert _walk(io.BytesIO(raw), SeekPoint(0, 0)) == (
        [],
        None,
    )


def test_headers_that_claim_whole_blocks_for_nothing_add_no_size() -> None:
    raw = _raw()[:9] + struct.pack("<ii", 0, BLOCK) * 1000
    assert _walk(io.BytesIO(raw), SeekPoint(0, 0)) == (
        [],
        None,
    )


def test_a_walk_over_the_cap_is_thinned_and_keeps_the_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from archivey.diagnostics import DiagnosticCode
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.streams import decompressor_stream

    monkeypatch.setattr(decompressor_stream, "MAX_SEEK_POINTS", 4)
    data = random.Random(5).randbytes(BLOCK * 20 + 500)
    seen: list[Any] = []
    collector = DiagnosticCollector(on_diagnostic=seen.append)
    with _open(io.BytesIO(_bz3(data)), collector=collector) as stream:
        assert stream.seek(0, io.SEEK_END) == len(data)
        degraded = [d for d in seen if d.code is DiagnosticCode.SEEK_INDEX_DEGRADED]
        assert degraded[-1].context.scan == "bzip3_blocks"
        assert degraded[-1].context.error_type == "SeekTableThinned"
        assert len(_points(stream)) <= 5
        for pos in (BLOCK * 13 + 11, BLOCK * 3 + 5, len(data) - 7):
            stream.seek(pos)
            assert stream.read(7) == data[pos : pos + 7]


def _walk(
    source: io.BytesIO, last_known: SeekPoint
) -> tuple[list[SeekPoint], int | None]:
    """The handler's header walk (``seek_index``) as core turns it into seek points
    after ``last_known``."""
    from archivey.internal.codec_adapter import handler_seek_points

    return handler_seek_points(
        bzip3_codec.Bzip3Handler(), source, last_known, None, "bzip3"
    )


def _headers(block_size: int, *blocks: tuple[int, int]) -> bytes:
    """A file of block headers and filler, for the walk, which never decodes."""
    out = bytearray(bzip3_codec.BZIP3_MAGIC + struct.pack("<i", block_size))
    for compressed, decoded in blocks:
        out += struct.pack("<ii", compressed, decoded) + bytes(compressed)
    return bytes(out)


def test_the_walk_steps_over_blocks_the_decoder_accepts_at_their_bounds() -> None:
    """An empty literal (8 bytes, no output), a block of exactly ``bz3_bound``, and a
    block with no output: none ends the walk. The blocks with output are the seek
    points, and the first, at output 0, is the known start."""
    bound = bzip3_codec.bz3_bound(BLOCK)
    raw = _headers(BLOCK, (8, 0), (bound, BLOCK), (20, 0), (30, 5))
    points, size = _walk(io.BytesIO(raw), SeekPoint(0, 0))
    assert [(p.compressed_offset, p.decompressed_offset) for p in points] == [
        (9 + 16 + 8 + bound + 28, BLOCK)
    ]
    assert size == BLOCK + 5


def test_the_walk_reads_the_largest_block_size() -> None:
    raw = _headers(bzip3_codec.MAX_BLOCK_SIZE, (30, 5), (30, 5))
    points, size = _walk(io.BytesIO(raw), SeekPoint(0, 0))
    assert [p.state for p in points] == [BlockState(bzip3_codec.MAX_BLOCK_SIZE)]
    assert size == 10


def test_the_walk_needs_the_magic_even_with_a_valid_block_size() -> None:
    raw = b"BZ2v1" + _headers(BLOCK, (30, 5))[5:]
    assert _walk(io.BytesIO(raw), SeekPoint(0, 0)) == (
        [],
        None,
    )


def _tiny_blocks(count: int) -> bytes:
    """A ``.bz3`` header, then ``count`` blocks of 17 bytes that each declare 1 byte
    of output: the headers' walk sees them, though they need not decode."""
    header = bzip3_codec.BZIP3_MAGIC + struct.pack("<i", bzip3_codec.MIN_BLOCK_SIZE)
    return header + b"".join([struct.pack("<ii", 9, 1) + bytes(9)] * count)


def test_the_index_walk_memory_stays_at_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk yields each block, and core thins as it takes them, so memory stays
    at the seek-table cap whatever the block count. The walk built a tuple of every
    block first: about ten times the file for a file of tiny blocks."""
    from archivey.internal.codec_adapter import handler_seek_points
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.streams import decompressor_stream
    from tests.memory_util import traced_peak

    monkeypatch.setattr(decompressor_stream, "MAX_SEEK_POINTS", 1000)
    handler = bzip3_codec.Bzip3Handler()

    def walk(count: int) -> int:
        data = io.BytesIO(_tiny_blocks(count))
        peak = traced_peak(
            lambda: handler_seek_points(
                handler, data, SeekPoint(0, 0), DiagnosticCollector(), "bzip3"
            )
        )
        points, size = handler_seek_points(
            handler, io.BytesIO(_tiny_blocks(count)), SeekPoint(0, 0), None, "bzip3"
        )
        assert size == count
        assert len(points) <= 1000
        return peak

    small, large = walk(10_000), walk(100_000)
    # The data itself is outside the window (made before it).
    assert large < small * 1.5 + 50_000
