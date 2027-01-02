"""Salvage step 6, stream segments over xz (``archivey.internal.streams.codecs.segments``):
past a damaged xz block, the next block whose header and check pass starts a new
segment; the stream's index, when intact, says where it is and what decoded offset it
starts at.

OpenSpec change ``salvage-stream-segments``, design §2 to §4 and tasks 1.4a and 4.
"""

from __future__ import annotations

import contextlib
import functools
import io
import lzma
import random
import shutil
import struct
import subprocess
import tarfile
import zlib
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any, cast

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    FormatPolicy,
    open_archive,
)
from archivey.config import ProcessIsolation, SalvageLimits
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.config import DecoderLimits, StreamConfig
from archivey.internal.diagnostic_contexts import RegionSkippedContext
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.salvage import SalvageState
from archivey.internal.streams.codecs import (
    Codec,
    open_codec_stream,
    segments as segments_module,
    xz_decoder,
)
from archivey.internal.streams.codecs.segments import (
    XZ_SEGMENTS,
    StreamSegment,
    find_next_segment,
    open_segment,
)
from archivey.internal.streams.codecs.xz_decoder import _read_xz_index_backwards
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.types import CompressionAlgorithm
from tests.salvage_util import SALVAGE
from tests.test_format_policy_methods import _one_stream

_MAGIC = b"\xfd7zXZ\x00"
_CHECK_SIZE = {
    lzma.CHECK_NONE: 0,
    lzma.CHECK_CRC32: 4,
    lzma.CHECK_CRC64: 8,
    lzma.CHECK_SHA256: 32,
}


def _text(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    words = [
        bytes(rng.choice(b"abcdefghijklmnop") for _ in range(rng.randint(2, 9)))
        for _ in range(3000)
    ]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) + b" "
    return bytes(out[:size])


DATA = _text(600_000, 5)
_BLOCK = 60_000


def _mbi(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _block(piece: bytes, check: int, sizes: bool) -> tuple[bytes, int]:
    """One xz block holding ``piece``, and its unpadded size. Python's encoder stores
    no sizes in a block header; ``sizes`` rebuilds the header with both, as
    ``xz -T`` writes it."""
    stream = lzma.compress(
        piece,
        format=lzma.FORMAT_XZ,
        check=check,
        filters=[{"id": lzma.FILTER_LZMA2, "dict_size": 1 << 20}],
    )
    index_size = (struct.unpack("<I", stream[-8:-4])[0] + 1) * 4
    block = stream[12 : len(stream) - 12 - index_size]
    head_size = (block[0] + 1) * 4
    head = block[:head_size]
    check_size = _CHECK_SIZE[check]
    lz = block[head_size : head_size + _lzma2_length(block[head_size:])]
    check_bytes = block[len(block) - check_size :] if check_size else b""
    if sizes:
        # The one LZMA2 filter's flags: ID 0x21, one property byte, the dictionary.
        fields = bytes([0xC0]) + _mbi(len(lz)) + _mbi(len(piece)) + head[2:5]
        size = -(-(1 + len(fields) + 4) // 4) * 4
        body = bytes([size // 4 - 1]) + fields
        body += bytes(size - 4 - len(body))
        head = body + struct.pack("<I", zlib.crc32(body))
    pad = bytes(-(len(head) + len(lz)) % 4)
    return head + lz + pad + check_bytes, len(head) + len(lz) + check_size


def _lzma2_length(data: bytes) -> int:
    """Where the LZMA2 chunks of ``data`` end (after their 0x00 end marker)."""
    pos = 0
    while True:
        control = data[pos]
        if control == 0:
            return pos + 1
        if control in (1, 2):
            pos += 3 + int.from_bytes(data[pos + 1 : pos + 3], "big") + 1
        else:
            header = 6 if control >= 0xC0 else 5
            pos += header + int.from_bytes(data[pos + 3 : pos + 5], "big") + 1


def _stream(
    data: bytes, check: int = lzma.CHECK_CRC64, sizes: bool = True, block: int = _BLOCK
) -> tuple[bytes, list[tuple[int, int]]]:
    """A multi-block xz stream of ``data``, and each block's compressed start and
    decoded start."""
    flags = bytes([0, check])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    records = []
    starts = []
    for at in range(0, len(data), block):
        piece = data[at : at + block]
        raw, unpadded = _block(piece, check, sizes)
        starts.append((len(out), at))
        out += raw
        records.append((unpadded, len(piece)))
    index = bytearray(b"\x00" + _mbi(len(records)))
    for unpadded, size in records:
        index += _mbi(unpadded) + _mbi(size)
    index += bytes(-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    out += index
    backward = struct.pack("<I", len(index) // 4 - 1)
    out += struct.pack("<I", zlib.crc32(backward + flags)) + backward + flags + b"YZ"
    return bytes(out), starts


@functools.cache
def _xz(
    check: int = lzma.CHECK_CRC64, sizes: bool = True
) -> tuple[bytes, list[tuple[int, int]]]:
    blob, starts = _stream(DATA, check, sizes)
    assert lzma.decompress(blob) == DATA
    return blob, starts


def _config(**kwargs: Any) -> StreamConfig:
    return StreamConfig(**kwargs)


def _state() -> tuple[SalvageState, DiagnosticCollector]:
    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(),
        collector=collector,
        archive_name="data.xz",
        format_name="xz",
    )
    return state, collector


def _reader(blob: bytes) -> Any:
    def read_at(offset: int, size: int) -> bytes:
        return blob[offset : offset + size]

    return read_at


def _engine(stream: Any) -> DecompressorStream:
    inner = stream
    while not isinstance(inner, DecompressorStream):
        inner = inner._inner
    return inner


def _read_to_error(stream: Any, size: int = 1 << 16) -> tuple[bytes, Exception | None]:
    got = bytearray()
    try:
        while piece := stream.read(size):
            got += piece
    except ArchiveyError as exc:
        return bytes(got), exc
    return bytes(got), None


def _salvage(
    blob: bytes,
    state: SalvageState | None = None,
    *,
    first: bool = True,
) -> list[tuple[StreamSegment | None, bytes]]:
    """Every segment of ``blob``: segment 1 through the default open, each later one
    through :func:`find_next_segment` and :func:`open_segment`, with its bytes. Each
    search is given where the failed block's output starts, when known."""
    if state is None:
        state, _ = _state()
    config = _config()
    out: list[tuple[StreamSegment | None, bytes]] = []
    failed: int | None
    if first:
        with open_codec_stream(Codec.XZ, io.BytesIO(blob), config=config) as stream:
            data, error = _read_to_error(stream)
            engine = _engine(stream)
            failed = engine.damaged_unit_bit() if error else None
            decoded = engine.damaged_unit_offset() if error else None
        out.append((None, data))
    else:
        error, failed, decoded = CorruptionError("lost start"), -1, None
    number = 1
    while error is not None:
        assert failed is not None, error
        segment = find_next_segment(
            state,
            XZ_SEGMENTS,
            _reader(blob),
            after_bit=failed,
            number=number + 1,
            failed_decoded=decoded,
        )
        if segment is None:
            break
        number = segment.number
        with open_segment(XZ_SEGMENTS, io.BytesIO(blob), segment, config) as seg:
            data, error = _read_to_error(seg)
            engine = _engine(seg)
            failed = engine.damaged_unit_bit() if error else None
            local = engine.damaged_unit_offset() if error else None
        if failed is not None:
            failed += 8 * segment.compressed_start
        decoded = (
            None
            if local is None or segment.decoded_start is None
            else segment.decoded_start + local
        )
        out.append((segment, data))
    return out


def _regions(collector: DiagnosticCollector) -> list[RegionSkippedContext]:
    return [
        cast(RegionSkippedContext, d.context)
        for d in collector.snapshot().retained
        if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
    ]


def _block_of(starts: list[tuple[int, int]], byte: int) -> int:
    return max(i for i, (start, _d) in enumerate(starts) if start <= byte)


def _expect(
    starts: list[tuple[int, int]], lost: set[int], data: bytes = DATA
) -> list[bytes]:
    """The output of each run of intact blocks, the blocks in ``lost`` left out."""
    bounds = [d for _s, d in starts] + [len(data)]
    runs: list[bytes] = []
    run: list[int] = []
    for i in range(len(starts)):
        if i in lost:
            if run or not runs:
                runs.append(data[bounds[run[0]] : bounds[run[-1] + 1]] if run else b"")
            run = []
        else:
            run.append(i)
    if run:
        runs.append(data[bounds[run[0]] : bounds[run[-1] + 1]])
    return runs


def _assert_runs(
    segments: list[tuple[StreamSegment | None, bytes]],
    starts: list[tuple[int, int]],
    lost: set[int],
    data: bytes = DATA,
) -> None:
    """Each segment starts with its run of intact blocks. A segment that ends at a
    failed block may go on with bytes of that block, which liblzma hands out before
    its check runs (design §1); the last segment is exactly its run."""
    want = _expect(starts, lost, data)
    assert len(segments) == len(want)
    for (_segment, piece), run in zip(segments[:-1], want[:-1], strict=True):
        assert piece.startswith(run)
    assert segments[-1][1] == want[-1]


def _flipped(blob: bytes, *offsets: int) -> bytes:
    out = bytearray(blob)
    for at in offsets:
        out[at] ^= 0x55
    return bytes(out)


def _zeroed(blob: bytes, at: int, count: int) -> bytes:
    out = bytearray(blob)
    out[at : at + count] = bytes(count)
    return bytes(out)


def _no_index(blob: bytes) -> bytes:
    """``blob`` with its index's CRC32 broken: no structure step, as on a cut file."""
    out = bytearray(blob)
    out[-13] ^= 0xFF
    return bytes(out)


# -- the failed unit ------------------------------------------------------------------


@pytest.mark.parametrize("index", [True, False])
@pytest.mark.parametrize("where", [100, 5000])
def test_the_damaged_unit_is_the_block_that_failed(index: bool, where: int) -> None:
    """The stream names the bit where the failed block starts and the decoded offset
    of its first byte: where the search starts (design §2), with or without the seek
    points the index gives."""
    blob, starts = _xz()
    start, decoded = starts[3]
    damaged = _flipped(blob, start + where)
    if not index:
        damaged = _no_index(damaged)
    with open_codec_stream(Codec.XZ, io.BytesIO(damaged), config=_config()) as s:
        data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        # liblzma hands out the failed block's bytes as it decodes them, before its
        # check runs: only the blocks before it are known to match.
        assert data[:decoded] == DATA[:decoded]
        assert _engine(s).damaged_unit_bit() == 8 * start
        assert _engine(s).damaged_unit_offset() == decoded


def test_a_failed_check_names_its_own_block() -> None:
    """A block whose check fails has handed out all its bytes: it is still the block
    that failed, not the one after it."""
    blob, starts = _xz(lzma.CHECK_CRC32)
    start, _decoded = starts[4]
    next_start = starts[5][0]
    damaged = _flipped(blob, next_start - 1)  # the last byte of block 4's check
    with open_codec_stream(Codec.XZ, io.BytesIO(damaged), config=_config()) as s:
        data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert data[: starts[4][1]] == DATA[: starts[4][1]]
        assert _engine(s).damaged_unit_bit() == 8 * start


def test_a_damaged_header_names_its_own_block_not_the_one_before() -> None:
    blob, starts = _xz()
    start, decoded = starts[4]
    damaged = _flipped(blob, start + 2)
    with open_codec_stream(Codec.XZ, io.BytesIO(damaged), config=_config()) as s:
        data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert data == DATA[:decoded]
        assert _engine(s).damaged_unit_bit() == 8 * start


def test_each_segment_before_a_damaged_header_gives_its_blocks_whole() -> None:
    """Neither the first segment nor a later one loses its last block's last byte to
    the damaged header behind it."""
    blob, starts = _xz()
    damaged = _no_index(_flipped(blob, starts[2][0] + 2, starts[5][0] + 2))
    segments = _salvage(damaged)
    assert [data for _segment, data in segments] == _expect(starts, {2, 5})


def test_an_intact_stream_names_no_damaged_unit() -> None:
    blob, _starts = _xz()
    with open_codec_stream(Codec.XZ, io.BytesIO(blob), config=_config()) as s:
        assert s.read() == DATA
        assert _engine(s).damaged_unit_bit() is None
        assert _engine(s).damaged_unit_offset() is None


# -- the damage matrix ----------------------------------------------------------------


@pytest.mark.parametrize("index", [True, False])
@pytest.mark.parametrize("sizes", [True, False])
def test_a_zeroed_range_splits_the_stream(index: bool, sizes: bool) -> None:
    blob, starts = _xz(sizes=sizes)
    at = int(len(blob) * 0.3)
    damaged = _zeroed(blob, at, 4096)
    if not index:
        damaged = _no_index(damaged)
    lost = {_block_of(starts, at), _block_of(starts, at + 4095)}
    state, collector = _state()
    segments = _salvage(damaged, state)
    _assert_runs(segments, starts, lost)
    second = segments[1][0]
    assert second is not None
    assert second.number == 2
    assert second.compressed_start == starts[max(lost) + 1][0]
    assert second.every_unit_checked and second.sizes_stored == sizes
    # The index, or the failed block's sizes landing on the next block, says where
    # the segment's output starts; with neither, it is not known.
    if index or (sizes and len(lost) == 1):
        assert second.decoded_start == starts[max(lost) + 1][1]
    else:
        assert second.decoded_start is None
    region, *rest = _regions(collector)
    # With the index damaged, the segment's stream ends in it: one more region.
    assert len(rest) == (0 if index else 1)
    assert region.reason == "undecodable"
    assert region.format == "xz"
    assert region.offset == starts[min(lost)][0]
    assert region.length == starts[max(lost) + 1][0] - region.offset


@pytest.mark.parametrize("gap", [65_539, 7, 1, 3])
def test_an_odd_length_gap_still_finds_the_next_block(gap: int) -> None:
    """Deleted bytes move every later block off its 4-byte step: the finder looks at
    every byte (design §3)."""
    blob, starts = _xz()
    at = int(len(blob) * 0.5)
    damaged = blob[:at] + blob[at + gap :]
    lost = set(range(_block_of(starts, at), _block_of(starts, at + gap - 1) + 1))
    segments = _salvage(damaged)
    _assert_runs(segments, starts, lost)
    second = segments[1][0]
    assert second is not None
    # The index's offsets no longer fit the file, and the bytes lost have no size.
    assert second.decoded_start is None


def test_a_region_deleted_just_before_a_block_header() -> None:
    blob, starts = _xz()
    header = starts[6][0]
    damaged = blob[: header - 50] + blob[header - 3 :]
    segments = _salvage(damaged)
    _assert_runs(segments, starts, {5})


def test_two_flips_make_three_segments() -> None:
    blob, starts = _xz()
    first, second = starts[2][0] + 3000, starts[6][0] + 3000
    state, collector = _state()
    segments = _salvage(_flipped(blob, first, second), state)
    _assert_runs(segments, starts, {2, 6})
    assert [s.number for s, _d in segments[1:] if s is not None] == [2, 3]
    assert [s.decoded_start for s, _d in segments[1:] if s is not None] == [
        starts[3][1],
        starts[7][1],
    ]
    assert len(_regions(collector)) == 2


def test_a_cut_stream_has_no_later_segment() -> None:
    blob, starts = _xz()
    cut = starts[7][0] + 2000
    state, collector = _state()
    segments = _salvage(blob[:cut], state)
    assert len(segments) == 1
    assert segments[0][1].startswith(DATA[: starts[6][1]])
    [region] = _regions(collector)
    assert region.offset == starts[7][0]
    assert region.length == cut - region.offset


def test_a_damaged_last_block_ends_with_a_region_to_the_index() -> None:
    """No block after the last one: the search finds nothing (the index and footer
    start no segment), and the region runs to the end."""
    blob, starts = _xz()
    state, collector = _state()
    segments = _salvage(_flipped(blob, starts[-1][0] + 1000), state)
    assert len(segments) == 1
    assert segments[0][1].startswith(DATA[: starts[-1][1]])
    [region] = _regions(collector)
    assert region.offset == starts[-1][0]
    assert region.length == len(blob) - region.offset


def test_a_damaged_index_after_intact_blocks_names_the_index() -> None:
    """Every block passed; the index is what failed. No data is lost and no region
    covers a block that decoded."""
    blob, starts = _xz()
    damaged = _flipped(blob, len(blob) - 20)
    with open_codec_stream(Codec.XZ, io.BytesIO(damaged), config=_config()) as s:
        data, error = _read_to_error(s)
    assert DATA.startswith(data)
    assert len(data) >= starts[-1][1]
    if error is not None:
        failed = _engine(s).damaged_unit_bit()
        assert failed is None or failed // 8 > starts[-1][0]


def test_a_lost_start_is_searched_from_the_first_byte() -> None:
    """The stream header and the first block are gone: the check type comes from the
    distance to the next block header, and every later block reads."""
    blob, starts = _xz()
    cut = starts[1][0] - 40
    segments = _salvage(blob[cut:], first=False)
    assert [data for _s, data in segments] == [DATA[starts[1][1] :]]
    second = segments[0][0]
    assert second is not None
    assert second.compressed_start == starts[1][0] - cut


@pytest.mark.parametrize(
    "check", [lzma.CHECK_NONE, lzma.CHECK_CRC32, lzma.CHECK_SHA256]
)
def test_each_check_type_resumes(check: int) -> None:
    blob, starts = _xz(check)
    damaged = _flipped(blob, starts[3][0] + 3000)
    segments = _salvage(damaged)
    _assert_runs(segments, starts, {3})
    second = segments[1][0]
    assert second is not None
    assert second.every_unit_checked == (check != lzma.CHECK_NONE)


def test_a_single_block_xz_gains_nothing() -> None:
    blob = lzma.compress(DATA[:100_000])
    damaged = _flipped(blob, 3000)
    state, collector = _state()
    segments = _salvage(damaged, state)
    assert len(segments) == 1
    [region] = _regions(collector)
    assert region.offset == 12


def test_a_false_block_header_in_the_gap_is_passed_over() -> None:
    """A planted block header whose CRC-32 passes but whose block does not decode
    starts nothing: the search goes on to the real block after it."""
    blob, starts = _xz()
    start = starts[4][0]
    fake_body = bytes([2, 0x00]) + b"\x21\x01\x10" + bytes(3)
    fake = fake_body + struct.pack("<I", zlib.crc32(fake_body)) + b"\xc0\x01\x02"
    damaged = bytearray(blob)
    damaged[start + 4000 : start + 4000 + len(fake)] = fake
    segments = _salvage(bytes(damaged))
    _assert_runs(segments, starts, {4})


# -- concatenated streams ---------------------------------------------------------------


def test_a_segment_runs_on_into_the_next_stream() -> None:
    first, starts = _xz()
    second, _ = _stream(DATA[:100_000], lzma.CHECK_CRC32)
    blob = first + second
    damaged = _flipped(blob, starts[3][0] + 3000)
    segments = _salvage(damaged)
    assert segments[0][1].startswith(DATA[: starts[3][1]])
    assert [data for _s, data in segments[1:]] == [
        DATA[starts[4][1] :] + DATA[:100_000]
    ]


def test_a_segment_at_a_stream_header_starts_there() -> None:
    """A damaged last block of stream 1: the next segment is stream 2, from its
    header, with its own check type."""
    first, starts = _xz()
    second, _ = _stream(DATA[:100_000], lzma.CHECK_SHA256)
    blob = first + second
    damaged = _flipped(blob, starts[-1][0] + 3000)
    segments = _salvage(damaged)
    assert segments[0][1].startswith(DATA[: starts[-1][1]])
    assert [data for _s, data in segments[1:]] == [DATA[:100_000]]
    segment = segments[1][0]
    assert segment is not None
    assert segment.compressed_start == len(first)
    # Stream 1's index is intact, so stream 2 starts at a known offset.
    assert segment.decoded_start == len(DATA)


@pytest.mark.parametrize(
    "isolation", [ProcessIsolation.NONE, ProcessIsolation.NATIVE_DECODERS]
)
def test_a_segment_counts_from_its_first_byte_and_seeks_inside_itself(
    isolation: ProcessIsolation,
) -> None:
    blob, starts = _xz()
    damaged = _no_index(_flipped(blob, starts[2][0] + 3000))
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[2][0], number=2
    )
    assert segment is not None
    want = DATA[starts[3][1] :]
    config = _config(process_isolation=isolation, restart_points=True)
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, config) as seg:
        data, error = _read_to_error(seg)
        # The damaged index ends the segment's stream after its last block.
        assert data == want
        assert isinstance(error, CorruptionError)
        assert seg.seek(150_000) == 150_000
        assert seg.read(1000) == want[150_000:151_000]
        assert seg.seek(10) == 10
        assert seg.read(1000) == want[10:1010]
        # Every byte handed out passed a block check.
        assert _engine(seg).checked_spans.covers(0, len(want))


@pytest.mark.parametrize("index", [True, False])
def test_the_index_says_where_the_next_block_is(index: bool) -> None:
    """With the index intact, the block after the failed one is found from it: no
    byte is searched, and its decoded offset is known (design §2, step 1)."""
    blob, starts = _xz(sizes=False)
    damaged = _flipped(blob, starts[3][0] + 3000)
    if not index:
        damaged = _no_index(damaged)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is not None
    assert segment.compressed_start == starts[4][0]
    if index:
        assert state.segment_scanned == 0
        assert segment.decoded_start == starts[4][1]
    else:
        assert state.segment_scanned > 0
        assert segment.decoded_start is None


def test_the_search_stops_at_max_search_bytes() -> None:
    blob, starts = _xz()
    damaged = _no_index(_zeroed(blob, starts[3][0] + 10, 30_000))
    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=5_000),
        collector=collector,
        archive_name="data.xz",
        format_name="xz",
    )
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is None
    assert state.limit_reached
    assert [r.reason for r in _regions(collector)] == ["search_limit"]


def test_trial_output_is_drawn_from_the_decode_budget() -> None:
    blob, starts = _xz()
    damaged = _no_index(_flipped(blob, starts[3][0] + 3000))
    drawn: list[int] = []
    state, _ = _state()
    segment = find_next_segment(
        state,
        XZ_SEGMENTS,
        _reader(damaged),
        after_bit=8 * starts[3][0],
        number=2,
        draw=drawn.append,
    )
    assert segment is not None
    assert drawn == [_BLOCK]

    def refuse(_size: int) -> None:
        raise ResourceLimitError("max_decoded_bytes")

    state, _ = _state()
    with pytest.raises(ResourceLimitError):
        find_next_segment(
            state,
            XZ_SEGMENTS,
            _reader(damaged),
            after_bit=8 * starts[3][0],
            number=2,
            draw=refuse,
        )


# -- xz-utils fixtures ------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("xz") is None, reason="needs the xz command")
@pytest.mark.parametrize("damage", ["zeroed", "gap", "flips"])
def test_xz_utils_multi_threaded_blocks(damage: str) -> None:
    """``xz -T2 --block-size=128KiB``, as the design measured: its block headers store
    both sizes, and every block after the damage reads."""
    data = _text(1_500_000, 9)
    blob = subprocess.run(
        ["xz", "-T2", "--block-size=128KiB", "-c"],
        input=data,
        capture_output=True,
        check=True,
    ).stdout
    blocks = _read_xz_index_backwards(io.BytesIO(blob), len(blob))
    starts = [(b.compressed_start, b.decompressed_start) for b in blocks]
    at = len(blob) // 2
    if damage == "zeroed":
        damaged = _zeroed(blob, at, 4096)
        lost = {_block_of(starts, at), _block_of(starts, at + 4095)}
    elif damage == "gap":
        damaged = blob[:at] + blob[at + 65_539 :]
        lost = set(range(_block_of(starts, at), _block_of(starts, at + 65_538) + 1))
    else:
        flips = (len(blob) // 5, (len(blob) * 3) // 5)
        damaged = _flipped(blob, *flips)
        lost = {_block_of(starts, f) for f in flips}
    segments = _salvage(damaged)
    _assert_runs(segments, starts, lost, data)
    for segment, _piece in segments[1:]:
        assert segment is not None
        assert segment.sizes_stored
        known = damage != "gap"
        assert (segment.decoded_start is not None) == known


# -- bounds (review round 1: K1 to K3) -------------------------------------------------


def _empty_block(check: int = lzma.CHECK_CRC64) -> bytes:
    """A block that decodes to nothing: a header, the LZMA2 end marker, padding and
    the check of no bytes."""
    head = _block(b"x", check, False)[0]
    header = head[: (head[0] + 1) * 4]
    size = _CHECK_SIZE[check]
    check_bytes = {
        lzma.CHECK_NONE: b"",
        lzma.CHECK_CRC32: struct.pack("<I", zlib.crc32(b"")),
        lzma.CHECK_CRC64: bytes(8),
    }[check]
    assert len(check_bytes) == size
    lz = b"\x00"
    return header + lz + bytes(-(len(header) + 1) % 4) + check_bytes


def _with_empty_blocks(count: int) -> tuple[bytes, list[tuple[int, int]]]:
    """A stream: two data blocks, ``count`` empty blocks, two data blocks. Returns
    it and the data blocks' starts."""
    check = lzma.CHECK_CRC64
    flags = bytes([0, check])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    records = []
    starts = []
    empty = _empty_block(check)
    for piece in [
        DATA[:_BLOCK],
        DATA[_BLOCK : 2 * _BLOCK],
        None,
        DATA[2 * _BLOCK : 3 * _BLOCK],
        DATA[3 * _BLOCK : 4 * _BLOCK],
    ]:
        if piece is None:
            header_size = (empty[0] + 1) * 4
            for _ in range(count):
                out += empty
                records.append((header_size + 1 + 8, 0))
            continue
        raw, unpadded = _block(piece, check, False)
        starts.append((len(out), sum(r[1] for r in records)))
        out += raw
        records.append((unpadded, len(piece)))
    index = bytearray(b"\x00" + _mbi(len(records)))
    for unpadded, size in records:
        index += _mbi(unpadded) + _mbi(size)
    index += bytes(-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    out += index
    backward = struct.pack("<I", len(index) // 4 - 1)
    out += struct.pack("<I", zlib.crc32(backward + flags)) + backward + flags + b"YZ"
    blob = bytes(out)
    assert lzma.decompress(blob) == DATA[: 4 * _BLOCK]
    return blob, starts


def test_empty_blocks_keep_the_walk_bounded() -> None:
    """K1: blocks that decode to nothing all end at the same decoded offset, so the
    walk keeps at most a fixed number of them, however many there are."""
    blob, _starts = _with_empty_blocks(5000)
    walker = xz_decoder._XzBlockWalker(lzma.CHECK_CRC64)
    walker.feed(blob[12:])
    assert walker._count == 5004
    # The four data blocks keep their own entries; the empty run, at most 64.
    assert len(walker.block_ends) <= 4 + 64


def test_a_damaged_block_after_empty_blocks_is_still_named() -> None:
    blob, starts = _with_empty_blocks(5000)
    damaged = _no_index(_flipped(blob, starts[2][0] + 3000))
    with open_codec_stream(
        Codec.XZ, io.BytesIO(damaged), config=_config(restart_points=True)
    ) as s:
        _data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert _engine(s).damaged_unit_bit() == 8 * starts[2][0]


def test_a_segment_over_empty_blocks_keeps_its_walk_bounded() -> None:
    """K1: the segment reader's walk keeps no per-block list that nothing reads."""
    blob, starts = _with_empty_blocks(5000)
    damaged = _no_index(_flipped(blob, starts[0][0] + 3000))
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[0][0], number=2
    )
    assert segment is not None
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, _config()) as seg:
        _read_to_error(seg)
        walker = _engine(seg)._decoder._engine._walker
        assert not walker.ended
        assert len(walker.block_ends) <= 64


def test_a_failing_trial_draws_its_output_as_it_decodes() -> None:
    """K2: a candidate that decodes to much output and then fails its check is
    charged to the decode budget as it decodes, so the budget stops it."""
    check = lzma.CHECK_CRC64
    zeros = bytes(8 << 20)
    flags = bytes([0, check])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    first, _ = _block(DATA[:_BLOCK], check, False)
    big, _ = _block(zeros, check, False)
    last, _ = _block(DATA[_BLOCK : 2 * _BLOCK], check, False)
    out += first
    out += big[:-1] + bytes([big[-1] ^ 0xFF])  # its check fails
    out += last
    blob = bytes(out) + b"\x00" * 8  # no index: the end of the input
    damaged = _flipped(blob, 12 + 3000)
    drawn = [0]

    def draw(size: int) -> None:
        drawn[0] += size
        if drawn[0] > 1 << 20:
            raise ResourceLimitError("max_decoded_bytes")

    state, _ = _state()
    with pytest.raises(ResourceLimitError):
        find_next_segment(
            state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * 12, number=2, draw=draw
        )


def test_a_failing_trial_is_decoded_once_when_the_distance_names_its_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K2: the next block header right after the check names the check type; the
    other types are not tried, so a block that fails is decoded once."""
    blob, starts = _xz()
    # Block 4's data decodes; the last byte of its check is wrong.
    damaged = _no_index(_flipped(blob, starts[3][0] + 3000, starts[5][0] - 1))
    calls: list[int] = []
    real = segments_module.decode_one_block

    def counted(*args: Any, **kwargs: Any) -> tuple[str, int, int]:
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(segments_module, "decode_one_block", counted)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is not None and segment.compressed_start == starts[5][0]
    assert calls.count(starts[4][0]) == 1


def test_the_index_is_read_once_per_search_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K3: the searches of one layer read its index once, not once per search."""
    blob, starts = _xz()
    damaged = _flipped(blob, starts[2][0] + 3000, starts[6][0] + 3000)
    calls: list[int] = []
    real = segments_module._read_xz_index_backwards

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(segments_module, "_read_xz_index_backwards", counted)
    state, _ = _state()
    for failed, number in ((starts[2][0], 2), (starts[6][0], 3)):
        segment = find_next_segment(
            state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * failed, number=number
        )
        assert segment is not None and segment.decoded_start is not None
    assert len(calls) == 1


# -- proof pass (P1 to P3) -------------------------------------------------------------


def test_a_huge_index_after_a_candidate_is_read_within_the_search_budget() -> None:
    """P1: an index that declares about 2**62 records right after a candidate block:
    reading it to decide the check type stays within ``max_search_bytes``, and what
    it reads is counted as searched."""
    check = lzma.CHECK_CRC64
    flags = bytes([0, check])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    first, _ = _block(DATA[:_BLOCK], check, False)
    second, _ = _block(DATA[_BLOCK : 2 * _BLOCK], check, False)
    out += first
    at = len(out)
    out += second
    out += b"\x00" + _mbi(1 << 62) + b"\x01" * (16 << 20)
    damaged = _flipped(bytes(out), 12 + 3000)
    read = [0]

    def read_at(offset: int, size: int) -> bytes:
        data = damaged[offset : offset + size]
        read[0] += len(data)
        return data

    # Room for the jump's index walk, which reads the last MiB looking for a footer.
    budget = 2 << 20
    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=budget),
        collector=collector,
        archive_name="data.xz",
        format_name="xz",
    )
    find_next_segment(state, XZ_SEGMENTS, read_at, after_bit=8 * 12, number=2)
    assert at > 12
    # The search's own reads, and one read past the budget at most for each of the
    # jump and the trial.
    assert read[0] < 2 * budget
    assert state.searched_bytes <= budget


def test_an_unbounded_search_stops_an_index_at_its_largest_size() -> None:
    """P1: with no search budget, an index is still read no further than the
    largest an xz footer can declare."""
    data = b"\x00" + _mbi(1 << 62)
    reads = [0]

    def read_at(offset: int, size: int) -> bytes:
        reads[0] += 1
        if offset >= 8 << 20:
            return b""  # the test's end: an unbounded walk reads all of it
        if offset >= len(data):
            return b"\x01" * size
        return data[offset : offset + size]

    original = xz_decoder._MAX_INDEX_SIZE
    xz_decoder._MAX_INDEX_SIZE = 1 << 20
    try:
        assert xz_decoder._index_end(read_at, 0, lzma.CHECK_CRC64) is None
    finally:
        xz_decoder._MAX_INDEX_SIZE = original
    assert reads[0] <= (1 << 20) // (64 << 10) + 2


def test_reading_the_index_counts_as_searched() -> None:
    """P1: the backward index walk the jump reads is counted as searched."""
    blob, starts = _xz()
    damaged = _flipped(blob, starts[3][0] + 3000)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is not None
    index_size = (
        len(blob)
        - xz_decoder._read_xz_index_backwards(io.BytesIO(blob), len(blob))[
            -1
        ].blocks_end
    )
    block_size = starts[5][0] - starts[4][0]
    assert state.searched_bytes >= block_size + index_size


def test_segment_flags_describe_the_stream_it_starts_in() -> None:
    """P2: a segment that runs on into a later stream with no check keeps the flags
    of the stream it starts in; the later stream's bytes are not in its checked
    spans."""
    first, starts = _xz()
    second, _ = _stream(DATA[:100_000], lzma.CHECK_NONE)
    blob = first + second
    damaged = _flipped(blob, starts[3][0] + 3000)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is not None
    assert segment.every_unit_checked
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, _config()) as seg:
        data, error = _read_to_error(seg)
        assert error is None
        first_part = len(DATA) - starts[4][1]
        assert data == DATA[starts[4][1] :] + DATA[:100_000]
        spans = _engine(seg).checked_spans
        assert spans.covers(0, first_part)
        assert not spans.covers(first_part, len(data))


@pytest.mark.parametrize("index", [True, False])
def test_empty_blocks_before_a_damaged_block_are_not_named(index: bool) -> None:
    """P3: liblzma holds back a block's last byte, so blocks that decode to nothing
    after it begin past what it handed out. They are settled like the block before
    them, and the block that failed is the one named."""
    blob, starts = _with_empty_blocks(20)
    damaged = _flipped(blob, starts[2][0] + 4)
    if not index:
        damaged = _no_index(damaged)
    state, collector = _state()
    segments = _salvage(damaged, state)
    regions = [(r.offset, r.reason) for r in _regions(collector)]
    assert regions[0] == (starts[2][0], "undecodable")
    assert all(offset >= starts[2][0] for offset, _r in regions)
    assert all(data for _s, data in segments[1:])


# -- review round 3 (K5) --------------------------------------------------------------


def _plain_block(data: bytes) -> bytes:
    """A CRC-32 block whose data is one uncompressed LZMA2 chunk: with ``data`` 7-bit
    clean, an index walk reads through it as one-byte MBIs."""
    head = b"\x02\x00\x21\x01\x00\x00\x00\x00"
    header = head + struct.pack("<I", zlib.crc32(head))
    lz = b"\x01" + (len(data) - 1).to_bytes(2, "big") + data if data else b""
    lz += b"\x00"
    body = header + lz
    return body + bytes(-len(body) % 4) + struct.pack("<I", zlib.crc32(data))


def test_fake_indexes_after_many_blocks_are_walked_within_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K5: each block is followed by ``00`` and a huge record count, so every walk
    of an index from there would run to the input's end. Over all segments of the
    layer, the search's and the readers' walks read a bounded multiple of the input."""
    flags = bytes([0, lzma.CHECK_CRC32])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    fake_index = b"\x00" + _mbi(1 << 62)
    damaged_at = len(out)
    for i in range(8):
        out += _plain_block(bytes([0x61 + i]) * 2000)
        out += fake_index + b"\x01" * (-len(fake_index) % 4)
    out += b"\x01" * (256 << 10)
    blob = _flipped(bytes(out), damaged_at + 100)
    walked = [0]
    real = xz_decoder._index_end

    def counting(read_at: Any, at: int, check: int, *args: Any, **kw: Any) -> Any:
        def counted(offset: int, size: int) -> bytes:
            data = read_at(offset, size)
            walked[0] += len(data)
            return data

        return real(counted, at, check, *args, **kw)

    monkeypatch.setattr(xz_decoder, "_index_end", counting)
    monkeypatch.setattr(segments_module, "_index_end", counting)
    segments = _salvage(blob)
    assert [data[:1] for _s, data in segments[1:]][:2] == [b"b", b"c"]
    assert walked[0] <= 4 * len(blob)


def test_a_reader_past_the_walk_bound_says_so() -> None:
    """K5: a segment reader whose layer's index-walk bound has run out ends at the
    index with an error that names the bound, not damage."""
    blob, starts = _xz()
    damaged = _no_index(_flipped(blob, starts[3][0] + 3000))
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[3][0], number=2
    )
    assert segment is not None
    cast(xz_decoder.XzBlockStart, segment.start).walks.left = 0
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, _config()) as seg:
        data, error = _read_to_error(seg)
    assert data == DATA[starts[4][1] :]
    assert isinstance(error, CorruptionError)
    assert "bound on index walks" in str(error)


def test_seeks_inside_a_segment_share_the_walk_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """K6: a seek inside a segment, and the re-decode that repeats its error, resume
    from a block's seek point; the engine they build charges the same bound."""
    flags = bytes([0, lzma.CHECK_CRC32])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    damaged_at = len(out)
    for i in range(3):
        out += _plain_block(bytes([0x61 + i]) * 2000)
    fake_index = b"\x00" + _mbi(1 << 62)
    out += fake_index + b"\x01" * (-len(fake_index) % 4) + b"\x01" * (256 << 10)
    blob = _flipped(bytes(out), damaged_at + 100)
    walked = [0]
    real = xz_decoder._index_end

    def counting(read_at: Any, at: int, check: int, *args: Any, **kw: Any) -> Any:
        def counted(offset: int, size: int) -> bytes:
            data = read_at(offset, size)
            walked[0] += len(data)
            return data

        return real(counted, at, check, *args, **kw)

    monkeypatch.setattr(xz_decoder, "_index_end", counting)
    monkeypatch.setattr(segments_module, "_index_end", counting)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(blob), after_bit=8 * damaged_at, number=2
    )
    assert segment is not None
    with open_segment(XZ_SEGMENTS, io.BytesIO(blob), segment, _config()) as seg:
        data, error = _read_to_error(seg)
        assert data == b"b" * 2000 + b"c" * 2000
        assert error is not None
        for _ in range(3):
            seg.seek(3000)
            _read_to_error(seg)
    assert walked[0] <= 4 * len(blob)


# -- Antigravity round 1 (A1) ----------------------------------------------------------


def _plain_stream(pieces: list[bytes]) -> tuple[bytes, list[int]]:
    """A CRC-32 stream of one :func:`_plain_block` per piece, with its index, and
    each block's start."""
    flags = bytes([0, lzma.CHECK_CRC32])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    records = []
    starts = []
    for piece in pieces:
        starts.append(len(out))
        block = _plain_block(piece)
        out += block
        unpadded = 12 + (3 + len(piece) if piece else 0) + 1 + 4
        records.append((unpadded, len(piece)))
    index = bytearray(b"\x00" + _mbi(len(records)))
    for unpadded, size in records:
        index += _mbi(unpadded) + _mbi(size)
    index += bytes(-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    out += index
    backward = struct.pack("<I", len(index) // 4 - 1)
    out += struct.pack("<I", zlib.crc32(backward + flags)) + backward + flags + b"YZ"
    blob = bytes(out)
    assert lzma.decompress(blob) == b"".join(pieces)
    return blob, starts


_SMALL = [bytes([0x41 + i % 26]) * 100 for i in range(80)]


def test_a_seek_inside_a_segment_of_many_small_blocks_reads_its_own_block() -> None:
    """A1: more blocks than the walk keeps arrive in one read; each seek point
    still pairs a block's start with that block's own decoded offset."""
    blob, starts = _plain_stream(_SMALL)
    damaged = _flipped(blob, starts[0] + 20)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[0], number=2
    )
    assert segment is not None
    want = b"".join(_SMALL[1:])
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, _config()) as seg:
        assert seg.read() == want
        for at in (0, 100, 1550, 7000):
            seg.seek(at)
            assert seg.read(100) == want[at : at + 100]


def test_a_damaged_header_after_many_small_blocks_is_named() -> None:
    """A1: the walk runs ahead of liblzma over a whole read of small blocks; the
    block that failed is still named."""
    blob, starts = _plain_stream(_SMALL)
    damaged = _flipped(blob, starts[5] + 1)
    with open_codec_stream(
        Codec.XZ, io.BytesIO(damaged), config=_config(restart_points=True)
    ) as s:
        _data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert _engine(s).damaged_unit_bit() == 8 * starts[5]


def test_a_long_run_of_empty_blocks_before_damage_names_no_unit() -> None:
    """A1: past 64 empty blocks in a row the run shares one entry, which cannot be
    settled block by block: no unit is named, rather than an intact one."""
    blob, starts = _with_empty_blocks(70)
    damaged = _flipped(blob, starts[2][0] + 4)
    with open_codec_stream(
        Codec.XZ, io.BytesIO(damaged), config=_config(restart_points=True)
    ) as s:
        _data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert _engine(s).damaged_unit_bit() in (None, 8 * starts[2][0])


def test_a_false_header_declaring_a_size_past_the_input_is_passed_over() -> None:
    """A2: a false block header whose stored compressed size ends past the input
    cannot pass; it is a failed candidate, not the end of the search budget."""
    blob, starts = _xz()
    head = b"\x03\x40" + _mbi(1 << 40) + b"\x21\x01\x00"
    head += bytes(12 - len(head))
    fake = head + struct.pack("<I", zlib.crc32(head))
    planted = bytearray(_no_index(_flipped(blob, starts[3][0] + 3000)))
    at = starts[3][0] + 5000
    planted[at : at + len(fake)] = fake
    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=4 * len(planted)),
        collector=collector,
        archive_name="data.xz",
        format_name="xz",
    )
    segment = find_next_segment(
        state,
        XZ_SEGMENTS,
        _reader(bytes(planted)),
        after_bit=8 * starts[3][0],
        number=2,
    )
    assert not state.limit_reached
    assert segment is not None
    assert segment.compressed_start == starts[4][0]


def test_the_fallback_check_order_skips_a_check_liblzma_cannot_run() -> None:
    """A3: a first stream header naming a check type liblzma does not run (it
    verifies nothing) is not tried first."""
    flags = bytes([0, 0x02])
    head = _MAGIC + flags + struct.pack("<I", zlib.crc32(flags))
    assert not lzma.is_check_supported(0x02)
    blob = head + bytes(range(1, 200))
    walks = xz_decoder.IndexWalks(len(blob))
    order = segments_module._xz_check_order(_reader(blob), 40, walks)
    assert 0x02 not in order
    assert order == [lzma.CHECK_CRC64, lzma.CHECK_CRC32, lzma.CHECK_SHA256]


def test_a_segment_with_an_empty_block_reads_again_after_a_seek_back() -> None:
    """K7: an empty block between two blocks with output gives no seek point of
    its own, so a second pass emits the same points as the first."""
    pieces = [bytes([0x41 + i]) * 50 for i in range(5)]
    pieces.insert(3, b"")
    blob, starts = _plain_stream(pieces)
    damaged = _flipped(blob, starts[0] + 20)
    state, _ = _state()
    segment = find_next_segment(
        state, XZ_SEGMENTS, _reader(damaged), after_bit=8 * starts[0], number=2
    )
    assert segment is not None
    want = b"".join(pieces[1:])
    with open_segment(XZ_SEGMENTS, io.BytesIO(damaged), segment, _config()) as seg:
        assert seg.read() == want
        seg.seek(0)
        assert seg.read() == want


@pytest.mark.parametrize("index", [True, False])
def test_a_trial_does_not_run_a_filter_the_policy_excludes(
    index: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The block after a damaged one declares x86 BCJ, which the format policy
    excludes: the search raises the policy's refusal, as a read of the block does, and
    no liblzma decoder is given its header."""
    x86 = [{"id": lzma.FILTER_X86}, {"id": lzma.FILTER_LZMA2}]
    # The check is named: PyPy raises "Internal error" for a chain with the default one.
    crc64 = lzma.CHECK_CRC64
    parts = [
        lzma.compress(DATA[:_BLOCK]),
        lzma.compress(DATA[:_BLOCK], check=crc64, filters=x86),
    ]
    blob = _one_stream(parts[0], parts[0], parts[1])
    index_size = (int.from_bytes(parts[0][-8:-4], "little") + 1) * 4
    second = len(parts[0]) - 12 - index_size  # where the first block ends
    damaged = _flipped(blob, second + 3000)
    if not index:
        damaged = _no_index(damaged)
    header = parts[1][12 : 12 + (parts[1][12] + 1) * 4]
    assert header in damaged

    fed: list[bytes] = []
    real = xz_decoder.new_capped_decompressor

    class Recorder:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._inner = real(*args, **kwargs)

        def decompress(self, data: bytes, max_length: int = -1) -> bytes:
            fed.append(data)
            return self._inner.decompress(data, max_length)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    monkeypatch.setattr(xz_decoder, "new_capped_decompressor", Recorder)
    state, _collector = _state()
    config = _config(excluded_methods=frozenset({CompressionAlgorithm.BCJ}))
    with pytest.raises(UnsupportedFeatureError, match="BCJ"):
        find_next_segment(
            state,
            XZ_SEGMENTS,
            _reader(damaged),
            after_bit=8 * second,
            number=2,
            config=config,
        )
    assert not any(header in data for data in fed)
    segment = find_next_segment(
        _state()[0], XZ_SEGMENTS, _reader(damaged), after_bit=8 * second, number=2
    )
    assert segment is not None
    assert header in b"".join(fed)


def test_a_filter_the_policy_excludes_is_no_damage_in_a_later_segment() -> None:
    """The refusal is about the caller's policy, so the walk raises it instead of
    going on after the block, as it does where no block before is damaged."""
    noise = random.Random(4)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for index in range(10):
            info = tarfile.TarInfo(f"f{index}")
            info.size = 10_000
            tar.addfile(info, io.BytesIO(noise.randbytes(info.size)))
    raw = buf.getvalue()
    lzma2: list[dict[str, Any]] = [{"id": lzma.FILTER_LZMA2}]
    x86: list[dict[str, Any]] = [{"id": lzma.FILTER_X86}, *lzma2]
    streams = [
        # The check is named: PyPy's lzma raises "Internal error" for a filter chain with
        # the default -1.
        bytearray(
            lzma.compress(raw[at : at + 20_000], check=lzma.CHECK_CRC64, filters=chain)
        )
        for at, chain in zip(
            range(0, len(raw), 20_000), [lzma2, lzma2, lzma2, x86, *[lzma2] * 9]
        )
    ]
    streams[1][500] ^= 0xFF
    policy = FormatPolicy(exclude={CompressionAlgorithm.BCJ})
    with (
        open_archive(
            io.BytesIO(b"".join(streams)),
            format=ArchiveFormat.TAR_XZ,
            config=replace(SALVAGE, formats=policy),
        ) as archive,
        pytest.raises(UnsupportedFeatureError, match="BCJ"),
    ):
        archive.members_report()


# ---------------------------------------------------------------------------
# The listing and the pass name the same block
# ---------------------------------------------------------------------------


def _outcome(
    blob: bytes, *, listing_first: bool, threads: int = 1
) -> tuple[list[Any], list[int]]:
    """Each member's name with its decoded length or its error's type, and where
    each lost range starts. ``listing_first`` lists every member before any read;
    otherwise each is read as a pass yields it."""
    found: list[Any] = []
    members: list[Any] = []

    def read(name: str, take: Any) -> None:
        try:
            members.append((name, len(take())))
        except ArchiveyError as exc:
            members.append((name, type(exc).__name__))

    with open_archive(
        io.BytesIO(blob),
        format="xz",
        config=ArchiveyConfig(salvage=SalvageLimits(), decode_threads=threads),
        on_diagnostic=found.append,
    ) as archive:
        if listing_first:
            for member in archive.members_report().members:
                read(member.name, lambda member=member: archive.read(member))
        else:
            pass_ = archive.stream_members()
            while True:
                try:
                    member, stream = next(pass_)
                except (StopIteration, ArchiveyError):
                    # The pass ends in the first lost range's error.
                    break
                assert stream is not None
                read(member.name, stream.read)
    lost = [
        d.context.offset
        for d in found
        if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
    ]
    return members, lost


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("change", ["deleted", "inserted", "flipped"])
@pytest.mark.parametrize(
    ("size", "blocks"),
    [
        (8000, [2]),
        (8000, [1, 3]),
        (8000, [2, 7]),
        (8000, [0, 4]),
        (1000, [3]),
        (1000, [40]),
        (1000, [3, 30, 60]),
        (2000, [3, 20]),
    ],
)
def test_the_listing_names_the_same_lost_blocks_as_a_pass(
    change: str, size: int, blocks: list[int], threads: int
) -> None:
    """salvage-segments.md Guarantees: each lost range is one
    ``ARCHIVE_REGION_SKIPPED`` that tells where; DR-5: the same whatever reads first.

    The listing decodes in large calls, and liblzma hands out nothing of a call that
    raises, so the intact blocks before the damaged one in that call's input are in
    no output. The damaged block is still the one named. These rows pin the first
    engine (``_XzState``); the two that resume have their own test below, because
    here the second decode names their block again, a block at a time.

    The rows of 1000 and 2000 bytes put many blocks of under 1 KiB in one call. The
    walk that names the block must not give up on them as a walk kept for block
    checks does (``_walk_failed_call``): nothing after the damage was recovered
    when it did."""
    blob, starts = _stream(_text(80_000, 5), block=size)
    damaged = bytearray(blob)
    for block in reversed(blocks):
        at = starts[block][0] + 40
        if change == "deleted":
            del damaged[at : at + 7]
        elif change == "inserted":
            damaged[at:at] = b"\x5a" * 7
        else:
            damaged[at] ^= 0x10

    shift = {"deleted": -7, "inserted": 7, "flipped": 0}[change]
    want = [starts[block][0] + shift * i for i, block in enumerate(blocks)]
    listed = _outcome(bytes(damaged), listing_first=True, threads=threads)
    passed = _outcome(bytes(damaged), listing_first=False, threads=threads)
    assert passed[1] == want
    assert listed == passed


@pytest.mark.parametrize("block", [8000, 1000])
@pytest.mark.parametrize("engine", ["index", "salvage"])
def test_a_resume_that_fails_inside_one_call_names_every_block_of_the_call(
    engine: str, block: int
) -> None:
    """salvage-segments.md Guarantees: each lost range tells where.

    Both engines that resume inside a stream, the one from the index
    (``_XzBlockResume``) and the one from a block salvage found
    (``_XzSegmentResume``), are given the rest of the stream in one call. liblzma
    raises at the damaged block and the call's output is dropped, so the blocks
    before it in the call are in no output. Each is named as one that may have
    passed (``FailedUnit.pending``), up to the damaged one, and ``XzDecoder._settle``
    then finds the first that fails. With 1000-byte blocks the call holds more tiny
    chunks than a walk kept for block checks follows; the walk still names them."""
    blob, starts = _stream(_text(80_000, 5), block=block)
    first, damaged = 1, len(starts) * 3 // 4
    broken = _flipped(blob, starts[damaged][0] + 40)
    source = io.BytesIO(broken)
    resume: Any
    if engine == "index":
        bounds = _read_xz_index_backwards(io.BytesIO(blob), len(blob))
        resume = xz_decoder._XzBlockResume(
            bounds[first], source, DecoderLimits(), lambda _check: None
        )
    else:
        resume = xz_decoder._XzSegmentResume(
            starts[first][0],
            xz_decoder.XzBlockStart(lzma.CHECK_CRC64, xz_decoder.IndexWalks(len(blob))),
            source,
            DecoderLimits(),
            lambda _check: None,
        )
    with pytest.raises(CorruptionError):
        resume.feed(source.read())
    failed = resume.failed
    assert failed is not None
    assert (failed.offset, failed.decoded) == (starts[first][0], 0)
    # The walk goes on past the damaged block when the damage leaves it walkable;
    # the settle step stops at the first block that fails.
    wanted = [start for start, _ in starts[first : damaged + 1]]
    assert [start for start, *_ in failed.pending][: len(wanted)] == wanted


# -- Many small damaged blocks: the walk stays just ahead of liblzma ------------------


def _tiny_blocks(count: int, size: int = 32) -> tuple[bytes, list[tuple[int, int]]]:
    return _stream(_text(count * size, 7), block=size)


def _check_flipped(
    blob: bytes, starts: list[tuple[int, int]], blocks: Iterable[int]
) -> bytes:
    """``blob`` with the last byte of each of ``blocks`` flipped: the block's check
    fails, and the walk still follows the block."""
    return _flipped(blob, *(starts[i + 1][0] - 1 for i in blocks))


def _segment_engine(
    blob: bytes, start: int, check: int = lzma.CHECK_CRC64
) -> xz_decoder._XzSegmentResume:
    return xz_decoder._XzSegmentResume(
        start,
        xz_decoder.XzBlockStart(check, xz_decoder.IndexWalks(len(blob))),
        io.BytesIO(blob),
        DecoderLimits(),
        lambda _check: None,
    )


@pytest.mark.parametrize("blockwise", [False, True])
def test_a_resume_walks_only_the_blocks_it_gives_liblzma(blockwise: bool) -> None:
    """threat-model.md, salvage over many small damaged blocks: a resume that fails
    at its second block has walked a few blocks, not the 1100 of the call it was
    given. Before, each of a damaged file's many resumes walked its whole call (64
    KiB), so the file cost the segment count times the call size."""
    blob, starts = _tiny_blocks(1200)
    damaged = _check_flipped(blob, starts, [11])
    engine = _segment_engine(damaged, starts[10][0])
    if blockwise:
        engine.stop_at_units()
    data = damaged[starts[10][0] :][: 64 << 10]
    with pytest.raises(CorruptionError):
        # The block-wise decoder hands out the first block before it raises.
        for _ in range(3):
            engine.feed(data, 65536)
            data = b""
    # Two LZMA2 chunk headers a block: the first walk is 256 bytes, about 4 blocks.
    assert engine._walker.chunks <= 16
    failed = engine.failed
    assert failed is not None
    # The blocks that may have failed are named from the short walk (the last
    # passed block is one, as liblzma can hold back a block's last byte).
    assert (failed.offset, failed.decoded) == (starts[10][0], 0)
    assert [start for start, *_ in failed.pending][:2] == [
        starts[10][0],
        starts[11][0],
    ]


@pytest.mark.parametrize("threads", [1, 4])
@pytest.mark.parametrize("mode", ["list", "pass"])
def test_salvage_over_many_small_damaged_blocks_walks_each_block_a_few_times(
    mode: str, threads: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """threat-model.md: the walk's steps grow with the damaged blocks, not with
    their count times the read size. 1000 blocks of 32 bytes with every other one
    damaged took a million steps, 1000 a block, where a block is two; now 15."""
    steps = [0]
    real = xz_decoder._XzBlockWalker._chunk

    def counted(self: Any, field: bytes) -> None:
        steps[0] += 1
        real(self, field)

    monkeypatch.setattr(xz_decoder._XzBlockWalker, "_chunk", counted)
    blob, starts = _tiny_blocks(1000)
    damaged = _check_flipped(blob, starts, range(1, 999, 2))
    with open_archive(
        io.BytesIO(damaged),
        format="xz",
        config=ArchiveyConfig(salvage=SalvageLimits(), decode_threads=threads),
        on_diagnostic=lambda _d: None,
    ) as archive:
        if mode == "list":
            names = [m.name for m in archive.members_report().members]
            assert len(names) == 500
            with archive.open(names[7]) as stream:
                assert stream.read(32) == _text(32000, 7)[14 * 32 :][:32]
        else:
            seen = 0
            members = archive.stream_members()
            while True:
                try:
                    _member, stream = next(members)
                except (StopIteration, ArchiveyError):
                    # The pass ends in the first lost range's error.
                    break
                assert stream is not None
                seen += 1
                with contextlib.suppress(ArchiveyError):
                    stream.read()
            assert seen == 500
    assert steps[0] <= 40 * len(starts)


def _calls(
    decode: Callable[[bytes, int], bytes],
    needs_input: Callable[[], bool],
    data: bytes,
    call: int | None,
    asks: list[int],
    errors: tuple[type[Exception], ...],
) -> list[bytes | None]:
    """What each of ``asks`` (output sizes) gives from ``decode``, fed as
    ``DecompressorStream`` feeds a decoder: the next ``call`` bytes of ``data``
    (all of it for ``None``) when it needs input, nothing otherwise, up to the end
    of ``data``. A negative ``call`` gives that many bytes in every call, also while
    the decoder holds input, which a decoder accepts. ``None`` is a call that
    raises one of ``errors``."""
    out: list[bytes | None] = []
    pos = 0
    step = len(data) if call is None else abs(call)
    eager = call is not None and call < 0
    for ask in asks:
        chunk = b""
        if needs_input() or (eager and pos < len(data)):
            if pos >= len(data):
                break
            chunk = data[pos : pos + step]
            pos += len(chunk)
        try:
            out.append(decode(chunk, ask))
        except errors:
            out.append(None)
            break
    return out


def _whole_call_reference(
    data: bytes, check: int, blockwise: bool, call: int | None, asks: list[int]
) -> list[bytes | None]:
    """The calls of liblzma, or of the block-wise decoder over it, given each call's
    input whole: the engine before it fed pieces."""
    dec: Any = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    dec.decompress(xz_decoder.synthetic_stream_header(check))
    if blockwise:
        dec = xz_decoder._BlockwiseDecompressor(dec, check)
    return _calls(
        dec.decompress, lambda: dec.needs_input, data, call, asks, (lzma.LZMAError,)
    )


def _engine_calls(
    blob: bytes,
    start: int,
    end: int,
    check: int,
    blockwise: bool,
    call: int | None,
    asks: list[int],
    filters_off: frozenset[int] = frozenset(),
    errors: tuple[type[Exception], ...] = (CorruptionError,),
) -> tuple[list[bytes | None], xz_decoder._XzSegmentResume]:
    engine = xz_decoder._XzSegmentResume(
        start,
        xz_decoder.XzBlockStart(check, xz_decoder.IndexWalks(len(blob))),
        io.BytesIO(blob),
        DecoderLimits(),
        lambda _check: None,
        filters_off=filters_off,
    )
    if blockwise:
        engine.stop_at_units()
    got = _calls(
        lambda chunk, ask: engine.feed(chunk, ask)[0],
        lambda: engine.needs_input,
        blob[start:end],
        call,
        asks,
        errors,
    )
    return got, engine


@pytest.mark.parametrize("blockwise", [False, True])
@pytest.mark.parametrize("size", [32, 100, 1000, 9000])
@pytest.mark.parametrize("check", [lzma.CHECK_CRC64, lzma.CHECK_SHA256])
def test_a_resume_fed_in_pieces_gives_what_one_liblzma_call_gives(
    check: int, size: int, blockwise: bool
) -> None:
    """salvage-segments.md Guarantees: the bytes before damage are the ones a
    decode that asks for one byte per call gives. The segment engine hands liblzma
    its input in pieces; every call still returns the bytes, or raises, as when
    liblzma has that call's input whole: also where a read ends with a block's last
    byte and the block's check or the next header is damaged, which liblzma only
    reports in that same call when it has those bytes. The input comes in one call
    or in calls of a few sizes, so that calls end inside blocks, inside a block's
    check, and with input held over from the call before."""
    data = _text(40 * size, 3)
    blob, starts = _stream(data, check, block=size)
    index_at = len(blob) - 12 - (struct.unpack("<I", blob[-8:-4])[0] + 1) * 4
    rng = random.Random(size + check)
    cases = [
        ("check", 7),
        ("header", 7),
        ("data", 7),
        ("check", 1),
        ("header", 39),
        ("none", 0),
    ]
    for kind, block in cases:
        at = {
            "check": starts[block + 1][0] - 1 if block < 39 else index_at - 1,
            "header": starts[block][0] + 1,
            "data": starts[block][0] + 14,
            "none": 0,
        }[kind]
        damaged = blob if kind == "none" else _flipped(blob, at)
        for first in (0, 3):
            start = starts[first][0]
            for ask in (-1, 1, size, size - 1, size + 1, 3 * size, 65536, 0):
                # One call, or calls of sizes that cut blocks in different places,
                # or 40 bytes with every call, which leaves input held between
                # calls. The large blocks keep one call for the reads that make
                # many calls, which the per-test time limit has no room for.
                calls: tuple[int | None, ...] = (None,)
                if ask in (-1, size, 65536):
                    calls += (100, 1000)
                elif size <= 1000:
                    calls += (777,)
                if ask in (1, size) and size <= 1000:
                    calls += (-40,)
                for call in calls:
                    asks = [ask] * (41 * size + 50)
                    if ask == 0:
                        asks = [rng.choice([1, size, 2 * size, 7]) for _ in range(4000)]
                    got, _engine = _engine_calls(
                        damaged, start, index_at, check, blockwise, call, asks
                    )
                    want = _whole_call_reference(
                        damaged[start:index_at], check, blockwise, call, asks
                    )
                    assert got == want, (kind, block, first, ask, call)


def test_a_resumes_walk_step_stops_growing_once_it_covers_the_calls() -> None:
    """The walk goes a step ahead that doubles while input is left past it. A
    step that already reaches the end of every call stays as it is: one that
    doubled with each call would be a number of as many bits as there were calls,
    and the work on it would grow with the square of the input."""
    data = _text(600 * 32, 3)
    blob, starts = _stream(data, block=32)
    engine = xz_decoder._XzSegmentResume(
        starts[0][0],
        xz_decoder.XzBlockStart(lzma.CHECK_CRC64, xz_decoder.IndexWalks(len(blob))),
        io.BytesIO(blob),
        DecoderLimits(),
        lambda _check: None,
    )
    got = b""
    for index in range(599):
        got += engine.feed(blob[starts[index][0] : starts[index + 1][0]], -1)[0]
    assert got == data[: len(got)] and len(got) >= 598 * 32
    assert engine._stride <= 2 * xz_decoder._SEGMENT_FIRST_WALK


@pytest.mark.parametrize("blockwise", [False, True])
def test_a_resume_given_the_index_ends_its_blocks_there(blockwise: bool) -> None:
    """The engine is given the index after its blocks, in the same call or a later
    one, and stops ahead of it itself: every block's bytes come out first, also
    past the 32 small blocks the block-wise decoder cuts."""
    data = _text(40 * 32, 3)
    blob, starts = _stream(data, block=32)
    for call in (None, 100, 1000):
        got, engine = _engine_calls(
            blob, starts[2][0], len(blob), lzma.CHECK_CRC64, blockwise, call, [50] * 400
        )
        assert b"".join(piece or b"" for piece in got) == data[64:]
        assert engine.is_finished()
        assert engine.handoff == len(blob)
    # The index behind a damaged last block: a read that ends with that block's
    # last byte is given the index in the piece that shows the damage.
    index_at = len(blob) - 12 - (struct.unpack("<I", blob[-8:-4])[0] + 1) * 4
    damaged = _flipped(blob, index_at - 1)
    for call in (None, 100, 1000, -40):
        for ask in (32, 1, 50, -1):
            asks = [ask] * 1400
            got, _engine = _engine_calls(
                damaged,
                starts[2][0],
                len(blob),
                lzma.CHECK_CRC64,
                blockwise,
                call,
                asks,
            )
            want = _whole_call_reference(
                damaged[starts[2][0] : index_at],
                lzma.CHECK_CRC64,
                blockwise,
                call,
                asks,
            )
            assert want[-1] is None
            assert got[: len(want)] == want, (call, ask)
            assert not any(got[len(want) :]), (call, ask)


@pytest.mark.parametrize("blockwise", [False, True])
@pytest.mark.parametrize("call", [None, 100])
def test_a_resume_fed_in_pieces_stops_at_an_excluded_filter_as_one_call_does(
    call: int | None, blockwise: bool
) -> None:
    """A block whose filter the policy excludes ends the input for liblzma where
    the guard says, whichever piece it is in: the calls before it match liblzma's
    over the input up to that block, and the next one raises the refusal."""
    blocks = [_text(2000, i) for i in range(6)]
    lzma2: list[dict[str, Any]] = [{"id": lzma.FILTER_LZMA2}]
    flags = bytes([0, lzma.CHECK_CRC64])
    out = bytearray(_MAGIC + flags + struct.pack("<I", zlib.crc32(flags)))
    starts = []
    for index, piece in enumerate(blocks):
        chain = [{"id": lzma.FILTER_X86}, *lzma2] if index == 4 else lzma2
        one = lzma.compress(piece, check=lzma.CHECK_CRC64, filters=chain)
        index_size = (struct.unpack("<I", one[-8:-4])[0] + 1) * 4
        starts.append(len(out))
        out += one[12 : len(one) - 12 - index_size]
    blob = bytes(out)
    asks = [700] * 40
    got, engine = _engine_calls(
        blob,
        starts[1],
        len(blob),
        lzma.CHECK_CRC64,
        blockwise,
        call,
        asks,
        filters_off=frozenset({lzma.FILTER_X86}),
        errors=(UnsupportedFeatureError,),
    )
    want = _whole_call_reference(
        blob[starts[1] : starts[4]], lzma.CHECK_CRC64, blockwise, call, asks
    )
    assert b"".join(p or b"" for p in got) == b"".join(blocks[1:4])
    # When the guard finds the refused block in input held from an earlier call,
    # the refusal comes in the next call that has nothing to give, not after an
    # empty one. A call that brings the refused block itself still returns b""
    # first, as before the engine gave pieces.
    assert b"" not in got
    assert got[: len(want)] == want
    assert engine._stopped is not None
    with pytest.raises(UnsupportedFeatureError):
        engine.feed(b"", 700)


@pytest.mark.parametrize("damage", ["check", "next header"])
def test_a_read_that_ends_with_a_blocks_last_byte_meets_the_damage_behind_it(
    damage: str,
) -> None:
    """The case the pieces must not change: a call that asks for exactly the bytes
    up to a block's end. liblzma, with the whole call, reads on to the block's check
    and the next header before it returns, and raises when one is damaged, so the
    call gives no bytes. An engine that gave liblzma only the piece that ends with
    the block would return them and raise one call later, and the second decode
    would then hand out a different last byte than a decode of the whole call."""
    blob, starts = _tiny_blocks(40)
    at = starts[4][0] - 1 if damage == "check" else starts[4][0] + 1
    damaged = _flipped(blob, at)
    engine = _segment_engine(damaged, starts[0][0])
    # Blocks 0 to 3 are the first piece (256 bytes of 56-byte blocks).
    with pytest.raises(CorruptionError):
        engine.feed(damaged[starts[0][0] :], 4 * 32)
    assert engine.output == 0
