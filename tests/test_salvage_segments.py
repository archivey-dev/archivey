"""Salvage step 6, stream segments (``archivey.internal.streams.codecs.segments``): past a
damaged bzip2 block, the next block that passes its CRC starts a new segment, read
through its own stream, and the compressed bytes between are one
``ARCHIVE_REGION_SKIPPED`` with ``reason="undecodable"``.

OpenSpec change ``salvage-stream-segments``, design §1 to §4, §7, §8 and §11.
"""

from __future__ import annotations

import bz2
import functools
import io
import random
from typing import Any, cast

import pytest

from archivey import DiagnosticCode
from archivey.config import ProcessIsolation, SalvageLimits
from archivey.diagnostics import _validate_code_context
from archivey.exceptions import CorruptionError, ResourceLimitError
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.salvage import SalvageState, SearchPlace
from archivey.internal.streams.codecs import (
    Codec,
    open_codec_stream,
    segments as segments_module,
)
from archivey.internal.streams.codecs.bzip2_blocks import (
    BLOCK_MAGIC,
    Bzip2BlockDecompressor,
    Bzip2BlockStart,
    find_markers,
)
from archivey.internal.streams.codecs.segments import (
    BZIP2_SEGMENTS,
    StreamSegment,
    find_next_segment,
    open_segment,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.types import BlockStart
from tests.streams_util import insert_bits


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


# Level 1: 100 kB blocks, so 700 kB of text is seven blocks at several bit offsets.
DATA = _text(700_000, 3)


@functools.cache
def _bz2(level: int = 1) -> bytes:
    return bz2.compress(DATA, level)


@functools.cache
def _blocks(blob: bytes = b"") -> list[tuple[int, int]]:
    """Each block of the clean stream: its start bit and where its output starts."""
    blob = blob or _bz2()
    markers = [bit for bit, magic, _crc in find_markers(blob, 0, 8 * len(blob))]
    decomp = Bzip2BlockDecompressor()
    decomp.decompress(blob)
    while not decomp.eof:
        decomp.decompress(b"")
    outputs = [b.output_offset for b in decomp.block_starts()]
    return list(zip(markers[: len(outputs)], outputs, strict=True))


def _config(**kwargs: Any) -> StreamConfig:
    return StreamConfig(use_indexed_bzip2=AcceleratorMode.OFF, **kwargs)


def _state(
    max_search_bytes: int | None = None,
) -> tuple[SalvageState, DiagnosticCollector]:
    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=max_search_bytes),
        collector=collector,
        archive_name="data.bz2",
        format_name="bzip2",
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
    except CorruptionError as exc:
        return bytes(got), exc
    return bytes(got), None


def _salvage(
    blob: bytes, state: SalvageState | None = None, config: StreamConfig | None = None
) -> list[tuple[StreamSegment | None, bytes]]:
    """Every segment of ``blob``: segment 1 through the default open, each later one
    through :func:`find_next_segment` and :func:`open_segment`, with its bytes."""
    if state is None:
        state, _ = _state()
    config = config or _config()
    out: list[tuple[StreamSegment | None, bytes]] = []
    with open_codec_stream(Codec.BZIP2, io.BytesIO(blob), config=config) as stream:
        data, error = _read_to_error(stream)
        failed = _engine(stream).damaged_unit_bit() if error else None
    out.append((None, data))
    number = 1
    while error is not None:
        assert failed is not None
        segment = find_next_segment(
            state, BZIP2_SEGMENTS, _reader(blob), after_bit=failed, number=number + 1
        )
        if segment is None:
            break
        number = segment.number
        with open_segment(BZIP2_SEGMENTS, io.BytesIO(blob), segment, config) as seg:
            data, error = _read_to_error(seg)
            failed = _engine(seg).damaged_unit_bit() if error else None
        if failed is not None:
            failed += 8 * segment.compressed_start
        out.append((segment, data))
    return out


def _regions(collector: DiagnosticCollector) -> list[RegionSkippedContext]:
    return [
        cast(RegionSkippedContext, d.context)
        for d in collector.snapshot().retained
        if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
    ]


# -- bzip2: a segment's start and end --------------------------------------------------


@pytest.mark.parametrize("block", [1, 3, 6])
def test_a_segment_start_decodes_to_the_end_without_the_combined_crc(
    block: int,
) -> None:
    """A block decoded as a segment's start ends the stream at its end-of-stream marker
    without the combined CRC, which folds in blocks it never saw (design §3)."""
    blob = _bz2()
    bit, decoded = _blocks()[block]
    decomp = Bzip2BlockDecompressor(
        restart=BlockStart(0, 0, Bzip2BlockStart(bit % 8, 9, None, unchecked_end=True))
    )
    got = bytearray(decomp.decompress(blob[bit // 8 :]))
    decomp.end_input()
    while not decomp.eof:
        got += decomp.decompress(b"")
    assert bytes(got) == DATA[decoded:]
    # The points it reports keep the rule, so a seek inside the segment ends the same.
    states = [cast(Bzip2BlockStart, b.state) for b in decomp.block_starts()]
    assert states and all(s.unchecked_end and s.combined is None for s in states)


def test_the_damaged_unit_is_the_block_that_failed() -> None:
    """The stream names the bit where the block that failed starts, counted from its
    source's first byte: where the search for the next segment starts (design §2)."""
    blob = bytearray(_bz2())
    bit, good = _blocks()[3]
    blob[bit // 8 + 5000] ^= 0x55
    with open_codec_stream(Codec.BZIP2, io.BytesIO(bytes(blob)), config=_config()) as s:
        data, error = _read_to_error(s)
        assert isinstance(error, CorruptionError)
        assert data == DATA[:good]
        assert _engine(s).damaged_unit_bit() == bit


def test_an_intact_stream_names_no_damaged_unit() -> None:
    with open_codec_stream(Codec.BZIP2, io.BytesIO(_bz2()), config=_config()) as s:
        assert s.read() == DATA
        assert _engine(s).damaged_unit_bit() is None


# -- the driver: the damage matrix -------------------------------------------------------


def _zeroed(blob: bytes, at: int, count: int) -> bytes:
    out = bytearray(blob)
    out[at : at + count] = bytes(count)
    return bytes(out)


def _flipped(blob: bytes, *offsets: int) -> bytes:
    out = bytearray(blob)
    for at in offsets:
        out[at] ^= 0x55
    return bytes(out)


def _block_of(byte: int) -> int:
    """The block whose compressed bytes hold ``byte``."""
    return max(i for i, (bit, _d) in enumerate(_blocks()) if bit // 8 <= byte)


def _expect(lost: set[int]) -> list[bytes]:
    """The output of each run of intact blocks, the blocks in ``lost`` left out."""
    starts = [d for _b, d in _blocks()] + [len(DATA)]
    runs: list[bytes] = []
    run: list[int] = []
    for i in range(len(_blocks())):
        if i in lost:
            if run or not runs:
                runs.append(DATA[starts[run[0]] : starts[run[-1] + 1]] if run else b"")
            run = []
        else:
            run.append(i)
    if run:
        runs.append(DATA[starts[run[0]] : starts[run[-1] + 1]])
    return runs


def test_a_zeroed_range_splits_the_stream_into_two_segments() -> None:
    blob = _bz2()
    at = int(len(blob) * 0.3)
    damaged = _zeroed(blob, at, 4096)
    lost = {_block_of(at), _block_of(at + 4095)}
    state, collector = _state()
    segments = _salvage(damaged, state)
    assert [data for _s, data in segments] == _expect(lost)
    second = segments[1][0]
    assert second is not None
    assert second.number == 2
    assert second.decoded_start is None
    assert second.every_unit_checked and not second.sizes_stored
    next_bit = _blocks()[max(lost) + 1][0]
    assert second.compressed_start == next_bit // 8
    [region] = _regions(collector)
    assert region.reason == "undecodable"
    assert region.layer == "archive"
    assert region.format == "bzip2"
    assert region.segment is None and region.decoded_offset_known
    assert region.offset == _blocks()[min(lost)][0] // 8
    assert region.length == next_bit // 8 - region.offset


@pytest.mark.parametrize("gap", [65_539, 7, 1])
def test_an_odd_length_gap_still_finds_the_next_block(gap: int) -> None:
    """Deleted bytes move every later block to another bit offset: the finder looks at
    every bit (design §3)."""
    blob = _bz2()
    at = int(len(blob) * 0.5)
    damaged = blob[:at] + blob[at + gap :]
    lost = set(range(_block_of(at), _block_of(at + gap - 1) + 1))
    segments = _salvage(damaged)
    assert [data for _s, data in segments] == _expect(lost)


@pytest.mark.parametrize("count", [1, 4, 7])
def test_bits_between_two_blocks_cost_no_block(count: int) -> None:
    blob = _bz2()
    bit, output = _blocks()[3]
    segments = _salvage(insert_bits(blob, bit, count))
    assert [data for _s, data in segments] == [DATA[:output], DATA[output:]]


def test_two_flips_make_three_segments() -> None:
    blob = _bz2()
    first, second = int(len(blob) * 0.2), int(len(blob) * 0.6)
    lost = {_block_of(first), _block_of(second)}
    assert len(lost) == 2
    state, collector = _state()
    segments = _salvage(_flipped(blob, first, second), state)
    assert [data for _s, data in segments] == _expect(lost)
    assert [s.number for s, _d in segments[1:] if s is not None] == [2, 3]
    assert [r.reason for r in _regions(collector)] == ["undecodable", "undecodable"]


def test_a_cut_stream_has_no_later_segment() -> None:
    """Cut inside its last whole block: no block after the cut, so one region from the
    failed block to the end and no segment 2."""
    blob = _bz2()
    cut = int(len(blob) * 0.75)
    state, collector = _state()
    segments = _salvage(blob[:cut], state)
    assert [data for _s, data in segments] == _expect(
        set(range(_block_of(cut), len(_blocks())))
    )
    [region] = _regions(collector)
    assert region.reason == "undecodable"
    assert region.offset == _blocks()[_block_of(cut)][0] // 8
    assert region.length == cut - region.offset


def test_a_damaged_last_block_ends_with_a_region() -> None:
    blob = _bz2()
    last_bit = _blocks()[-1][0]
    state, collector = _state()
    segments = _salvage(_flipped(blob, last_bit // 8 + 100), state)
    assert [data for _s, data in segments] == [DATA[: _blocks()[-1][1]]]
    [region] = _regions(collector)
    assert region.offset == last_bit // 8
    assert region.length == len(blob) - region.offset


def test_a_lost_start_is_searched_from_the_first_bit() -> None:
    """The stream header and the first block are gone: the search starts at bit 0 and
    segment 1 holds nothing (design §10)."""
    blob = _bz2()
    damaged = blob[4096:]
    state, collector = _state()
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=-1, number=2
    )
    assert segment is not None
    with open_segment(BZIP2_SEGMENTS, io.BytesIO(damaged), segment, _config()) as s:
        data, error = _read_to_error(s)
    assert error is None
    assert data == DATA[_blocks()[1][1] :]
    [region] = _regions(collector)
    assert (region.offset, region.length) == (0, segment.compressed_start)


def test_a_false_block_magic_in_the_gap_is_passed_over() -> None:
    """A block magic and CRC planted where a block was lost pass the finder, fail their
    trial decode, and claim nothing: the search goes on to the real next block (design
    §2)."""
    blob = _bz2()
    lost = 2
    start, nxt = _blocks()[lost][0] // 8, _blocks()[lost + 1][0]
    fake = BLOCK_MAGIC.to_bytes(6, "big") + b"\x12\x34\x56\x78" + bytes(range(256)) * 8
    damaged = blob[: start + 10] + fake + blob[start + 10 + len(fake) :]
    assert damaged[nxt // 8 :] == blob[nxt // 8 :]
    state, collector = _state()
    segments = _salvage(damaged, state)
    assert [data for _s, data in segments] == _expect({lost})
    [region] = _regions(collector)
    assert region.offset == start
    assert region.offset + cast(int, region.length) == nxt // 8


# -- concatenated streams ----------------------------------------------------------------


def test_a_segment_runs_on_into_the_next_stream_and_checks_its_crc() -> None:
    """A pbzip2-style file: a segment that starts in stream 1 decodes on into stream 2,
    whose combined CRC is checked as usual (design §3)."""
    first = bz2.compress(DATA[:350_000], 1)
    second = bz2.compress(DATA[350_000:], 1)
    bits = [
        bit for bit, m, _c in find_markers(first, 0, 8 * len(first)) if m == BLOCK_MAGIC
    ]
    damaged = _flipped(first, bits[1] // 8 + 200) + second
    segments = _salvage(damaged)
    assert len(segments) == 2
    assert segments[1][1].endswith(DATA[350_000:])
    # The same file with stream 2's combined CRC damaged raises at its end.
    bad = bytearray(damaged)
    bad[-2] ^= 0x01
    segments = _salvage(bytes(bad))
    assert segments[1][1].endswith(DATA[350_000:])
    [*_, (last, _)] = segments
    assert last is not None


def test_a_segment_at_a_stream_header_starts_there() -> None:
    """Damage in stream 1's last block, then stream 2: segment 2 starts at stream 2's
    ``BZh`` header and decodes as a stream from its start."""
    first = bz2.compress(DATA[:350_000], 1)
    second = bz2.compress(DATA[350_000:], 1)
    bits = [
        bit for bit, m, _c in find_markers(first, 0, 8 * len(first)) if m == BLOCK_MAGIC
    ]
    damaged = _flipped(first, bits[-1] // 8 + 200) + second
    segments = _salvage(damaged)
    segment = segments[1][0]
    assert segment is not None
    assert segment.compressed_start == len(first)
    assert segment.start is None
    assert segments[1][1] == DATA[350_000:]


# -- reading a segment -------------------------------------------------------------------


@pytest.mark.parametrize(
    "isolation", [ProcessIsolation.NONE, ProcessIsolation.NATIVE_DECODERS]
)
def test_a_segment_counts_from_its_first_byte_and_seeks_inside_itself(
    isolation: ProcessIsolation,
) -> None:
    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300)
    state, _ = _state()
    segment = find_next_segment(
        state,
        BZIP2_SEGMENTS,
        _reader(damaged),
        after_bit=_blocks()[lost][0],
        number=2,
    )
    assert segment is not None
    rest = DATA[_blocks()[lost + 1][1] :]
    config = _config(process_isolation=isolation, restart_points=True)
    with open_segment(BZIP2_SEGMENTS, io.BytesIO(damaged), segment, config) as s:
        assert s.read() == rest
        assert s.seek(150_000) == 150_000
        assert s.read(1000) == rest[150_000:151_000]
        assert s.seek(10) == 10
        assert s.read(100) == rest[10:110]
        # Every byte handed out passed a block CRC.
        spans = _engine(s).checked_spans
        assert spans.covers(0, len(rest))


# -- accounting ---------------------------------------------------------------------------


def test_the_search_stops_at_max_search_bytes() -> None:
    blob = _bz2()
    lost = 2
    damaged = _zeroed(blob, _blocks()[lost][0] // 8 + 10, 2000)
    state, collector = _state(max_search_bytes=100)
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert segment is None
    assert state.limit_reached
    assert state.searched_bytes <= 100
    [record] = _regions(collector)
    assert record.reason == "search_limit"
    assert record.length is None
    assert record.offset == _blocks()[lost][0] // 8


def test_trial_input_counts_against_the_search_budget() -> None:
    """A trial decode's input counts once against ``max_search_bytes`` (Open question
    2): a budget that pays for the scan to the next block but not for its trial
    stops there."""
    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300)
    scan = _blocks()[lost + 1][0] // 8 - _blocks()[lost][0] // 8
    state, _ = _state(max_search_bytes=scan + 100)
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert segment is None and state.limit_reached
    assert state.searched_bytes <= scan + 100
    state, _ = _state()
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert segment is not None
    assert state.searched_bytes > scan + 100


def test_the_codec_layer_is_searched_once() -> None:
    """A second search of the same gap examines nothing again (Q7)."""
    blob = _bz2()
    lost = 2
    damaged = _zeroed(blob, _blocks()[lost][0] // 8 + 10, 2000)
    state, _ = _state()
    first = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert first is not None
    spent = state.searched_bytes
    assert state.position() == first.compressed_start
    again = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert again == first
    # Only the trial of the block found is paid again.
    assert state.searched_bytes - spent < len(blob) // 7 + (1 << 16)


def test_trial_output_is_drawn_from_the_decode_budget() -> None:
    """A trial decode's output counts toward the listing's decoded bytes; a limit there
    ends the search with that error (design §7, §11)."""
    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300)
    drawn: list[int] = []
    state, _ = _state()
    find_next_segment(
        state,
        BZIP2_SEGMENTS,
        _reader(damaged),
        after_bit=_blocks()[lost][0],
        number=2,
        draw=drawn.append,
    )
    assert sum(drawn) == _blocks()[lost + 2][1] - _blocks()[lost + 1][1]

    def refuse(n: int) -> None:
        raise ResourceLimitError("Listing limit reached: max_decoded_bytes=1")

    state, _ = _state()
    with pytest.raises(ResourceLimitError, match="max_decoded_bytes"):
        find_next_segment(
            state,
            BZIP2_SEGMENTS,
            _reader(damaged),
            after_bit=_blocks()[lost][0],
            number=2,
            draw=refuse,
        )


def test_segment_cursors_are_their_own() -> None:
    """Each segment of a decoded layer is its own offset space (design §7)."""
    state, _ = _state()
    two = SearchPlace("bzip2", segment=2)
    state._examined(two, 0, 500)
    assert state.position(two) == 500
    # What is known of the segment's offsets does not make it another space.
    unknown = SearchPlace("bzip2", segment=2, decoded_offset_known=False)
    assert state.position(unknown) == 500
    assert state.position(SearchPlace("bzip2", segment=3)) == 0
    assert state.position(SearchPlace("bzip2")) == 0
    with state.revisiting(two, 100, 400):
        assert state.position(two) == 100
        state._examined(two, 100, 400)
    assert state.position(two) == 500
    assert state.position(SearchPlace("bzip2", segment=3)) == 0


# -- the diagnostics -----------------------------------------------------------------------


def test_the_contexts_take_the_segment_fields() -> None:
    found = SalvageScanContext(
        member_name="a",
        format="TAR",
        method="stream_segment",
        segment=2,
        decoded_offset_known=False,
        unchecked=("position",),
    )
    _validate_code_context(DiagnosticCode.MEMBER_FOUND_BY_SCAN, found)
    content = SalvageScanContext(
        member_name="data.segment-0002",
        method="content",
        segment=2,
        unchecked=("name",),
    )
    _validate_code_context(DiagnosticCode.MEMBER_NAME_UNKNOWN, content)
    with pytest.raises(ValueError, match="method"):
        _validate_code_context(DiagnosticCode.MEMBER_NAME_UNKNOWN, found)
    region = RegionSkippedContext(reason="undecodable", segment=None)
    _validate_code_context(DiagnosticCode.ARCHIVE_REGION_SKIPPED, region)
    assert SalvageScanContext().segment is None
    assert SalvageScanContext().decoded_offset_known
    assert RegionSkippedContext().segment is None
    assert RegionSkippedContext().decoded_offset_known


# -- damaged markers and stream headers ------------------------------------------------


@pytest.mark.parametrize("at, value", [(0, ord("X")), (3, 0)])
def test_a_damaged_later_stream_header_is_searched_past(at: int, value: int) -> None:
    """Review K1: a damaged ``BZh`` header of a concatenated file's second stream
    fails between streams; the search starts at the bytes after stream 1, so the
    second stream's blocks are a segment."""
    blob = _bz2()
    damaged = bytearray(blob + blob)
    damaged[len(blob) + at] = value
    state, collector = _state()
    segments = _salvage(bytes(damaged), state)
    assert [data for _s, data in segments] == [DATA, DATA]
    [region] = _regions(collector)
    assert region.offset == len(blob)
    assert region.offset + cast(int, region.length) == len(blob) + 4


def test_a_damaged_block_marker_after_a_whole_block_names_the_byte_it_ends_in() -> None:
    """Review K2: block 3's magic damaged. Block 2 still comes out (it is whole), and
    the failed unit starts at most 8 bits before the damaged marker: the region runs
    from there to block 4."""
    blob = _bz2()
    marker = _blocks()[3][0]
    state, collector = _state()
    segments = _salvage(_flipped(blob, marker // 8 + 2), state)
    assert [data for _s, data in segments] == _expect({3})
    [region] = _regions(collector)
    assert (marker - 8) // 8 <= region.offset <= marker // 8
    assert region.offset + cast(int, region.length) == _blocks()[4][0] // 8


def test_a_false_candidate_charges_little_input() -> None:
    """Review K3: a trial feeds a small first chunk and grows it, so a candidate that
    ``bz2`` refuses in its first bytes charges little of the search budget."""
    fake = (
        BLOCK_MAGIC.to_bytes(6, "big") + b"\x12\x34\x56\x78" + bytes(range(256)) * 512
    )
    trial = BZIP2_SEGMENTS.trial(
        _reader(fake), 0, max_input=None, draw=None, config=_config()
    )
    assert trial.start is None
    assert trial.fed <= 4096


# -- proof pass P1 to P3 ----------------------------------------------------------------


def test_dense_false_block_magics_cost_linear_work() -> None:
    """Proof pass P1: a block magic every 10 bytes. A pure check of each candidate's
    block header refuses them before any decoder is built, so the search examines
    each byte about once (DR-9: linear in the input)."""
    dense = (BLOCK_MAGIC.to_bytes(6, "big") + b"\xff" * 4) * 4000
    state, _ = _state()
    built: list[int] = []
    real = Bzip2BlockDecompressor.__init__

    def counting(self: Any, *args: Any, **kwargs: Any) -> None:
        built.append(1)
        real(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Bzip2BlockDecompressor, "__init__", counting)
        segment = find_next_segment(
            state, BZIP2_SEGMENTS, _reader(dense), after_bit=-1, number=2
        )
    assert segment is None
    assert not built
    assert state.searched_bytes <= 2 * len(dense)


def test_trial_work_is_bounded_when_every_header_looks_plausible() -> None:
    """Proof pass P1: should false candidates pass the header check, the work their
    trials do stays within a bound linear in the bytes searched, and the search ends
    with a ``search_limit`` record when it is reached."""
    dense = (BLOCK_MAGIC.to_bytes(6, "big") + b"\xff" * 4) * 4000
    state, collector = _state()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(segments_module, "_plausible_block", lambda *_a: True)
        segment = find_next_segment(
            state, BZIP2_SEGMENTS, _reader(dense), after_bit=-1, number=2
        )
    assert segment is None
    assert state.limit_reached
    assert state.searched_bytes <= 8 * len(dense) + (2 << 20)
    [record] = _regions(collector)
    assert record.reason == "search_limit"


def test_an_unexpected_error_in_a_trial_is_not_taken_for_damage() -> None:
    """Proof pass P2: only the decoder's refusal of the data fails a candidate;
    ``MemoryError`` and other errors propagate, as from the default decode."""
    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300)
    state, _ = _state()
    with pytest.MonkeyPatch.context() as mp:

        def boom(self: Any, data: bytes, max_length: int = -1) -> bytes:
            raise MemoryError

        mp.setattr(Bzip2BlockDecompressor, "decompress", boom)
        with pytest.raises(MemoryError):
            find_next_segment(
                state,
                BZIP2_SEGMENTS,
                _reader(damaged),
                after_bit=_blocks()[lost][0],
                number=2,
            )


def test_a_damaged_level_digit_still_finds_the_block_after_it() -> None:
    """Proof pass P3: a further stream's level digit damaged downward (``9`` to
    ``1``) refuses its level-9 block as a stream; the block is tried again as a
    level-9 segment start."""
    first = bz2.compress(DATA[:350_000], 9)
    second = bz2.compress(DATA[350_000:], 9)
    damaged = bytearray(_zeroed(first, len(first) // 2, 2048) + second)
    damaged[len(first) + 3] = ord("1")
    segments = _salvage(bytes(damaged))
    segment = segments[1][0]
    assert segment is not None
    assert segment.compressed_start == len(first) + 4
    assert segments[1][1] == DATA[350_000:]


@pytest.mark.parametrize(
    ("isolation", "weight"),
    [
        (ProcessIsolation.NONE, 4 << 10),
        (ProcessIsolation.NATIVE_DECODERS, 64 << 10),
    ],
)
def test_a_decoder_is_charged_where_it_runs(
    isolation: ProcessIsolation, weight: int
) -> None:
    """Review K6: a decoder in a child process costs far more than one in process,
    so the bound on failed trials' work charges it more, and fewer are built."""
    dense = (BLOCK_MAGIC.to_bytes(6, "big") + b"\xff" * 4) * 4000
    state, _ = _state()
    built: list[int] = []

    def fails(*_a: Any, **_k: Any) -> tuple[bool, int, bool]:
        built.append(1)
        return False, 0, False

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(segments_module, "_plausible_block", lambda *_a: True)
        mp.setattr(segments_module, "_decode_first_block", fails)
        segment = find_next_segment(
            state,
            BZIP2_SEGMENTS,
            _reader(dense),
            after_bit=-1,
            number=2,
            config=_config(process_isolation=isolation),
        )
    assert segment is None
    assert state.limit_reached
    assert len(built) <= (4 * len(dense) + (1 << 20)) // weight + 1


# -- second-model review C1 to C6 ----------------------------------------------------------


def test_a_trial_that_fails_its_crc_still_draws_its_output() -> None:
    """Review C1: a block whose stored CRC is wrong decodes all its output before
    ``bz2`` refuses it; that work counts toward the listing's decoded bytes too."""
    blob = bytearray(_bz2())
    lost = 2
    blob[_blocks()[lost][0] // 8 + 300] ^= 0x55
    crc_bit = _blocks()[lost + 1][0] + 48 + 5
    blob[crc_bit // 8] ^= 0x80 >> (crc_bit % 8)
    drawn: list[int] = []
    state, _ = _state()
    segment = find_next_segment(
        state,
        BZIP2_SEGMENTS,
        _reader(bytes(blob)),
        after_bit=_blocks()[lost][0],
        number=2,
        draw=drawn.append,
    )
    assert segment is not None
    assert segment.compressed_start == _blocks()[lost + 2][0] // 8
    refused = _blocks()[lost + 2][1] - _blocks()[lost + 1][1]
    passed = _blocks()[lost + 3][1] - _blocks()[lost + 2][1]
    assert sum(drawn) >= refused + passed


def test_a_segment_keeps_its_block_seek_points_by_default() -> None:
    """Review C2: a segment's stream is seekable, so its blocks are seek points with
    the default config, not only when restart points are asked for."""
    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300)
    state, _ = _state()
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert segment is not None
    with open_segment(BZIP2_SEGMENTS, io.BytesIO(damaged), segment, _config()) as s:
        s.read()
        assert _engine(s).nearest_resume_offset(150_000) > 0


def test_records_past_the_cap_keep_the_segment_and_its_offset_basis() -> None:
    """Review C3: the ``report_limit`` record and a search's own records name the
    segment and whether its offsets count from the decoded stream's start."""
    from archivey.internal.salvage import HeaderSearch, search_forward

    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_reported_regions=0),
        collector=collector,
        archive_name="data.bz2",
        format_name="bzip2",
    )
    state.record_region(
        offset=20,
        length=5,
        place=SearchPlace("bzip2", segment=2, decoded_offset_known=False),
    )
    state.finish()
    [capped] = _regions(collector)
    assert capped.reason == "report_limit"
    assert (capped.offset, capped.segment, capped.decoded_offset_known) == (
        20,
        2,
        False,
    )

    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(),
        collector=collector,
        archive_name="data.bz2",
        format_name="bzip2",
    )
    nothing = HeaderSearch(find_header=lambda w, s, e: None, step=1, max_header_size=1)
    search_forward(
        state,
        _reader(b"\x00" * 64),
        nothing,
        start=0,
        place=SearchPlace("bzip2", segment=2, decoded_offset_known=False),
    )
    [skipped] = _regions(collector)
    assert skipped.reason == "no_header"
    assert (skipped.segment, skipped.decoded_offset_known) == (2, False)


def test_a_segment_keeps_the_trailing_data_rules() -> None:
    """Review C4: a segment's stream reports bytes after its end, or refuses them, as
    the codec's own stream does with the same config."""
    from archivey.internal.streams.decompressor_stream import DataAfterEndError

    blob = _bz2()
    lost = 2
    damaged = _flipped(blob, _blocks()[lost][0] // 8 + 300) + b"a trailing note\n"
    state, _ = _state()
    segment = find_next_segment(
        state, BZIP2_SEGMENTS, _reader(damaged), after_bit=_blocks()[lost][0], number=2
    )
    assert segment is not None
    collector = DiagnosticCollector()
    config = _config(report_trailing_data=True, collector=collector)
    with open_segment(BZIP2_SEGMENTS, io.BytesIO(damaged), segment, config) as s:
        s.read()
    codes = {d.code for d in collector.snapshot().retained}
    assert DiagnosticCode.ARCHIVE_TRAILING_DATA in codes
    config = _config(refuse_input_after_end=True)
    with (
        open_segment(BZIP2_SEGMENTS, io.BytesIO(damaged), segment, config) as s,
        pytest.raises(DataAfterEndError),
    ):
        s.read()


def test_a_cut_end_marker_does_not_skip_the_whole_last_block() -> None:
    """Review C5: a stream cut inside its end-of-stream marker hands out its whole
    last block; the unit that failed is the cut marker, not that block."""
    data = DATA[:140]
    blob = bz2.compress(data, 9)[:-3]
    with open_codec_stream(Codec.BZIP2, io.BytesIO(blob), config=_config()) as s:
        got, error = _read_to_error(s)
        failed = _engine(s).damaged_unit_bit()
    assert got == data
    assert error is not None
    assert failed is not None
    assert failed >= 8 * len(blob) - 80
    state, collector = _state()
    assert (
        find_next_segment(
            state, BZIP2_SEGMENTS, _reader(blob), after_bit=failed, number=2
        )
        is None
    )
    [region] = _regions(collector)
    assert region.offset >= len(blob) - 10


def test_an_exact_search_budget_finds_a_final_block_with_a_cut_end_marker() -> None:
    """Review C6: a final block whose end-of-stream marker is cut short is released
    at the input's end, which the trial knows without a read the budget pays for."""
    blob = bz2.compress(DATA[:200], 9)[:-3]

    def search(budget: int | None) -> tuple[StreamSegment | None, SalvageState]:
        state, _ = _state(max_search_bytes=budget)
        found = find_next_segment(
            state, BZIP2_SEGMENTS, _reader(blob), after_bit=-1, number=2
        )
        return found, state

    found, state = search(None)
    assert found is not None
    spent = state.searched_bytes
    found, state = search(spent)
    assert found is not None
    assert state.searched_bytes == spent
    found, state = search(spent - 1)
    assert found is None
    assert state.limit_reached


def test_an_exact_budget_finds_a_final_block_past_the_finder_window() -> None:
    """Review K9: the final block starts more than a finder window before the end, so
    the trial, not the finder, reaches the input's end; an exact budget still finds
    it."""
    noise = random.Random(7).randbytes(1_300_000)
    blob = bytearray(bz2.compress(noise, 9)[:-3])
    blob[4 + 300] ^= 0x55

    def search(budget: int | None) -> tuple[StreamSegment | None, SalvageState]:
        state, _ = _state(max_search_bytes=budget)
        found = find_next_segment(
            state, BZIP2_SEGMENTS, _reader(bytes(blob)), after_bit=32, number=2
        )
        return found, state

    found, state = search(None)
    assert found is not None
    assert len(blob) - found.compressed_start > 64 << 10
    spent = state.searched_bytes
    found, state = search(spent)
    assert found is not None
    assert state.searched_bytes == spent
    found, state = search(spent - 1)
    assert found is None and state.limit_reached


@pytest.mark.parametrize("kind", [OSError, RuntimeError, ResourceLimitError])
def test_an_error_from_the_output_callback_propagates_as_raised(
    kind: type[Exception],
) -> None:
    """Review C7: an error ``draw`` raises on a block's output is the caller's, not a
    decoder refusal: the search raises that same exception object, whatever its
    type, and does not take the block for damage."""
    blob = bz2.compress(b"review check" * 100, 9)
    error = kind("the caller's tally failed")
    root = ValueError("root cause")
    error.__cause__ = root

    def draw(_count: int) -> None:
        raise error

    state, _ = _state()
    with pytest.raises(kind) as raised:
        find_next_segment(
            state, BZIP2_SEGMENTS, _reader(blob), after_bit=-1, number=2, draw=draw
        )
    assert raised.value is error
    # Its own cause stays (review K11).
    assert raised.value.__cause__ is root


def test_an_error_from_the_output_callback_keeps_its_implicit_context() -> None:
    """Review C8: an error ``draw`` raises while it handles another keeps that one as
    its implicit context, not suppressed."""
    blob = bz2.compress(b"review check" * 100, 9)
    error = OSError("the caller's tally failed")

    def draw(_count: int) -> None:
        try:
            raise KeyError("inner")
        except KeyError:
            raise error

    state, _ = _state()
    with pytest.raises(OSError) as raised:
        find_next_segment(
            state, BZIP2_SEGMENTS, _reader(blob), after_bit=-1, number=2, draw=draw
        )
    assert raised.value is error
    assert isinstance(raised.value.__context__, KeyError)
    assert not raised.value.__suppress_context__
