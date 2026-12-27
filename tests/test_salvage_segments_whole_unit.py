"""The segments of the codecs whose unit is a whole member or frame that starts a fresh
decoder (salvage step 6, PRs 6 to 8 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``): what lzip shares with
those after it. gzip, which also stores its members' sizes, has
``test_salvage_segments_gzip.py``.
"""

from __future__ import annotations

import gzip
import io
import random
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveFormat, ArchiveyConfig, DiagnosticCode, open_archive
from archivey.config import DecoderLimits, ListingLimits, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import (
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.config import StreamConfig
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.salvage import SalvageState
from archivey.internal.streams.codecs import Codec, open_codec_stream
from archivey.internal.streams.codecs.segmented import engine_of
from archivey.internal.streams.codecs.segments import (
    SegmentCodec,
    find_next_segment,
    open_segment,
    segment_codec,
)
from archivey.types import ContainerFormat, StreamFormat, Verification
from tests.conftest import requires, requires_zstd, zstd_backend
from tests.cpio_samples import cpio
from tests.salvage_util import SALVAGE
from tests.streams_util import make_lzip_member, seekable_zstd_table
from tests.test_salvage_segments_xz import _text
from tests.test_tar_salvage_segments import _tar

PART = 40_000
DATA = _text(12 * PART, 29)
PARTS = [DATA[at : at + PART] for at in range(0, len(DATA), PART)]


@dataclass(frozen=True)
class Kind:
    """One codec: ``make`` writes a part as one unit, and ``false`` is a header that
    passes with no unit after it."""

    codec: Codec
    stream_format: StreamFormat
    suffix: str
    make: Callable[[bytes], bytes]
    false: bytes
    verifiable: Verification = Verification.CHECKSUM
    # Each unit stores its size, so a segment that ends in damage has one.
    sizes: bool = True

    @property
    def segments(self) -> SegmentCodec:
        found = segment_codec(self.codec)
        assert found is not None
        return found


LZIP = Kind(Codec.LZIP, StreamFormat.LZIP, "lz", make_lzip_member, b"LZIP\x01\x0c")


def _zstd(part: bytes, *, checksum: bool = True, size: bool = True) -> bytes:
    zstd = zstd_backend()
    flag = zstd.CompressionParameter
    options = {flag.checksum_flag: checksum, flag.content_size_flag: size}
    return zstd.compress(part, options=options)


ZSTD = Kind(
    Codec.ZSTD,
    StreamFormat.ZSTD,
    "zst",
    _zstd,
    # A 1 KiB window, then a compressed block whose three bytes do not decode.
    b"\x28\xb5\x2f\xfd\x00\x00\x1d\x00\x00\xff\xff\xff",
    sizes=False,
)


def _lz4(part: bytes, **options: Any) -> bytes:
    """``part`` as one frame of linked 64 KiB blocks, with a content checksum."""
    lz4_frame = pytest.importorskip("lz4.frame")
    options = {
        "block_size": lz4_frame.BLOCKSIZE_MAX64KB,
        "content_checksum": True,
        "store_size": False,
        **options,
    }
    return lz4_frame.compress(part, **options)


LZ4 = Kind(
    Codec.LZ4,
    StreamFormat("lz4"),
    "lz4",
    _lz4,
    # A block of two bytes that asks for more literals than it holds.
    b"\x04\x22\x4d\x18\x60\x40\x82\x02\x00\x00\x00\xf0\x00",
    sizes=False,
)

KINDS = pytest.mark.parametrize(
    "kind",
    [
        LZIP,
        pytest.param(ZSTD, marks=requires_zstd()),
        pytest.param(LZ4, marks=requires("lz4")),
    ],
    ids=lambda k: k.suffix,
)


def _units(kind: Kind, parts: list[bytes] = PARTS) -> tuple[bytes, list[int]]:
    """``parts`` as one unit each, and where each unit starts and the last ends."""
    out = bytearray()
    starts = []
    for part in parts:
        starts.append(len(out))
        out += kind.make(part)
    starts.append(len(out))
    return bytes(out), starts


def _damaged(kind: Kind, *units: int, parts: list[bytes] = PARTS) -> bytes:
    """64 bytes zeroed in the middle of each unit named."""
    blob, starts = _units(kind, parts)
    out = bytearray(blob)
    for unit in units:
        middle = (starts[unit] + starts[unit + 1]) // 2
        out[middle : middle + 64] = bytes(64)
    return bytes(out)


def _codes(seen: list[Diagnostic], code: DiagnosticCode) -> list[Any]:
    return [d.context for d in seen if d.code is code]


# -- the decoder names the unit that failed ----------------------------------------------


def _fail(kind: Kind, blob: bytes, read: int, seek: int = 0) -> tuple[Any, Any]:
    config = StreamConfig(seekable=bool(seek))
    with open_codec_stream(kind.codec, io.BytesIO(blob), config=config) as stream:
        engine = engine_of(stream)
        assert engine is not None
        engine.keep_failed_units()
        if seek:
            stream.seek(seek)
        with pytest.raises(CorruptionError):
            while stream.read(read):
                pass
        return engine.damaged_unit_bit(), engine.damaged_unit_offset()


@KINDS
@pytest.mark.parametrize("read", [777, 1 << 16, 1 << 22])
def test_the_failed_unit_is_named(kind: Kind, read: int) -> None:
    _, starts = _units(kind)
    assert _fail(kind, _damaged(kind, 3), read) == (8 * starts[3], 3 * PART)


@KINDS
def test_the_failed_unit_is_named_after_a_seek(kind: Kind) -> None:
    _, starts = _units(kind)
    found = _fail(kind, _damaged(kind, 5), 999, seek=2 * PART + 7)
    assert found == (8 * starts[5], 5 * PART)


@KINDS
def test_a_cut_unit_is_named(kind: Kind) -> None:
    blob, starts = _units(kind)
    bit, _ = _fail(kind, blob[: starts[5] - 100], 1 << 16)
    assert bit == 8 * starts[4]


@KINDS
def test_a_unit_whose_magic_is_damaged_is_named(kind: Kind) -> None:
    blob, starts = _units(kind)
    out = bytearray(blob)
    out[starts[4] + 1] ^= 0x10
    bit, _ = _fail(kind, bytes(out), 1 << 16)
    assert bit == 8 * starts[4]


# -- the search --------------------------------------------------------------------------


def _search(
    kind: Kind,
    blob: bytes,
    after: int,
    limit: int | None = None,
    config: StreamConfig | None = None,
    draw: Callable[[int], None] | None = None,
    failed_decoded: int | None = None,
    failed_output: int = 0,
    draw_again: Callable[[int], None] | None = None,
    read_at: Callable[[int, int], bytes] | None = None,
) -> tuple[Any, SalvageState]:
    from archivey.internal.diagnostics_collector import DiagnosticCollector

    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=limit),
        collector=DiagnosticCollector(),
        archive_name="x",
        format_name="X",
    )
    segment = find_next_segment(
        state,
        kind.segments,
        read_at or (lambda at, n: blob[at : at + n]),
        after_bit=8 * after,
        number=2,
        config=config,
        draw=draw,
        failed_decoded=failed_decoded,
        failed_output=failed_output,
        draw_again=draw_again,
    )
    return segment, state


@KINDS
@pytest.mark.parametrize("gone", [(3,), (3, 4), (3, 4, 5)])
def test_the_next_unit_is_found(kind: Kind, gone: tuple[int, ...]) -> None:
    _, starts = _units(kind)
    segment, _ = _search(kind, _damaged(kind, *gone), starts[3])
    assert segment.compressed_start == starts[gone[-1] + 1]
    assert segment.decoded_start is None


@KINDS
def test_a_trial_draws_the_unit(kind: Kind) -> None:
    _, starts = _units(kind)
    drawn: list[int] = []
    _search(kind, _damaged(kind, 3), starts[3], draw=drawn.append)
    assert sum(drawn) == PART


@KINDS
def test_a_flood_of_false_units_is_bounded(kind: Kind) -> None:
    segment, state = _search(kind, b"\0" + kind.false * 40_000, 0)
    assert segment is None and state.limit_reached
    assert state.trial_work < 4 * state.segment_scanned + (1 << 20) + (1 << 17)


@KINDS
def test_the_search_limit_counts_what_trials_read(kind: Kind) -> None:
    _, starts = _units(kind)
    limit = starts[4] - starts[3] + 100
    segment, state = _search(kind, _damaged(kind, 3), starts[3], limit)
    assert segment is None and state.limit_reached
    assert state.searched_bytes <= limit


# -- single files ------------------------------------------------------------------------


def _write(tmp_path: Path, kind: Kind, blob: bytes, stem: str = "data.txt") -> Path:
    path = tmp_path / f"{stem}.{kind.suffix}"
    path.write_bytes(blob)
    return path


@KINDS
@pytest.mark.parametrize("units", [(3,), (0,), (2, 5), (2, 3), (1, 4, 6)])
def test_single_file_segments(
    kind: Kind, units: tuple[int, ...], tmp_path: Path
) -> None:
    path = _write(tmp_path, kind, _damaged(kind, *units))
    starts = [u + 1 for u in units if u + 1 not in units]
    seen: list[Diagnostic] = []
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        first, *later = report.members
        assert first.name == "data.txt"
        assert [m.name for m in later] == [
            f"data.txt.segment-{n:04d}" for n in range(2, len(starts) + 2)
        ]
        for member, start in zip(later, starts, strict=True):
            assert member.verifiable is kind.verifiable
            after = [u for u in units if u > start]
            end = after[0] if after else len(PARTS)
            whole = DATA[start * PART : end * PART]
            assert member.size == (
                None if after and member.size is None else len(whole)
            )
            with reader.open(member) as stream:
                if after:
                    got = stream.read(len(whole))
                    with pytest.raises(CorruptionError):
                        while stream.read(5000):
                            pass
                else:
                    got = stream.read()
            assert got == whole
    assert not _codes(seen, DiagnosticCode.SALVAGE_UNAVAILABLE)
    for context in _codes(seen, DiagnosticCode.MEMBER_NAME_UNKNOWN):
        assert isinstance(context, SalvageScanContext)
        assert context.unchecked == ("name", "position")


@KINDS
def test_a_file_of_one_unit_gains_nothing(kind: Kind, tmp_path: Path) -> None:
    path = _write(tmp_path, kind, _damaged(kind, 0, parts=[DATA]))
    with open_archive(path, config=SALVAGE) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["data.txt"]
    assert isinstance(report.error, CorruptionError)


@KINDS
def test_an_intact_file_lists_as_without_salvage(kind: Kind, tmp_path: Path) -> None:
    path = _write(tmp_path, kind, _units(kind)[0])
    with open_archive(path, config=SALVAGE) as reader:
        [member] = reader.members()
        assert reader.read(member) == DATA


@KINDS
def test_a_lost_start(kind: Kind, tmp_path: Path) -> None:
    path = _write(tmp_path, kind, _units(kind)[0][100:])
    with open_archive(path, config=SALVAGE) as reader:
        [member] = reader.members_report().members
        assert member.name == "data.txt.segment-0002"
        assert reader.read(member) == DATA[PART:]


@KINDS
def test_a_bomb_in_a_later_unit_is_refused(kind: Kind, tmp_path: Path) -> None:
    blob = _damaged(kind, 0, parts=PARTS[:1]) + kind.make(bytes(64 << 20))
    path = _write(tmp_path, kind, blob)
    # LZ4 packs at most 255 to 1.
    config = replace(SALVAGE, decoder_limits=DecoderLimits(max_ratio=100))
    with (
        open_archive(path, config=config) as reader,
        pytest.raises(ResourceLimitError),
    ):
        reader.members()


# -- containers --------------------------------------------------------------------------


@KINDS
@pytest.mark.parametrize("units", [(4,), (2, 7)])
def test_a_tar_walk_goes_on_past_a_damaged_unit(
    kind: Kind, units: tuple[int, ...], tmp_path: Path
) -> None:
    tar = _tar()
    parts = [tar.raw[at : at + 60_000] for at in range(0, len(tar.raw), 60_000)]
    path = _write(tmp_path, kind, _damaged(kind, *units, parts=parts), "x.tar")
    found: dict[str, bytes | None] = {}
    with open_archive(path, config=SALVAGE) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        for member in report.members:
            try:
                found[member.name] = reader.read(member)
            except CorruptionError:
                found[member.name] = None
    lost = [(u * 60_000, (u + 1) * 60_000) for u in units]
    for name in tar.names:
        start = tar.offsets[name]
        end = start + 512 + len(tar.contents[name])
        if all(end <= lo or start >= hi for lo, hi in lost):
            assert found[name] == tar.contents[name], name


@requires("archivey_package_formats")
@KINDS
def test_a_cpio_walk_goes_on_past_a_damaged_unit(kind: Kind, tmp_path: Path) -> None:
    files = [(f"f{i:03d}.txt", _text(3000 + 7 * i, i)) for i in range(150)]
    raw, starts = cpio("newc", files)
    offsets = {name: at for (name, _), at in zip(files, starts, strict=True)}
    parts = [raw[at : at + 60_000] for at in range(0, len(raw), 60_000)]
    path = _write(tmp_path, kind, _damaged(kind, 3, parts=parts), "x.cpio")
    fmt = ArchiveFormat(ContainerFormat("cpio"), kind.stream_format)
    with open_archive(path, format=fmt, config=SALVAGE) as reader:
        names = {m.name for m in reader.members_report().members}
    assert {n for n, at in offsets.items() if at >= 4 * 60_000} <= names


# -- lzip --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "head",
    [b"LZIP\x00\x0c", b"LZIP\x02\x0c", b"LZIP\x01\x0b", b"LZIP\x01\x1e", b"LZIP\x01"],
)
def test_an_lzip_header_that_does_not_pass(head: bytes) -> None:
    assert LZIP.segments.candidates(head, 0, 8 * len(head)) == []


@pytest.mark.parametrize("at", [-20, -16, -8], ids=["crc", "data-size", "member-size"])
def test_an_lzip_trailer_that_does_not_pass(at: int) -> None:
    """Each of the trailer's three fields is a check."""
    _, starts = _units(LZIP)
    blob = bytearray(_damaged(LZIP, 3))
    blob[starts[5] + at] ^= 1
    segment, _ = _search(LZIP, bytes(blob), starts[3])
    assert segment.compressed_start == starts[5]
    blob = bytearray(_units(LZIP)[0])
    blob[starts[5] + at] ^= 1
    assert _fail(LZIP, bytes(blob), 1 << 16)[0] == 8 * starts[4]


def test_an_lzip_dictionary_over_the_cap_ends_the_search() -> None:
    """The member is intact, and the caller's limit is what stops it."""
    parts = [make_lzip_member(p, bits) for p, bits in zip(PARTS, (20, 24, 20))]
    config = StreamConfig(decoder_limits=DecoderLimits(max_decoder_memory=4 << 20))
    with pytest.raises(ResourceLimitError, match="max_decoder_memory"):
        _search(LZIP, b"\0" + b"".join(parts[1:]), 0, config=config)


def test_an_lzip_version_0_member_ends_the_listing_as_without_salvage(
    tmp_path: Path,
) -> None:
    blob, starts = _units(LZIP)
    out = bytearray(blob)
    out[starts[3] + 4] = 0
    path = _write(tmp_path, LZIP, bytes(out))
    for config in (ArchiveyConfig(), SALVAGE):
        with open_archive(path, config=config) as reader:
            [member] = reader.members()
            with pytest.raises(UnsupportedFeatureError):
                reader.read(member)


# -- the ratio counts a segment's first unit once ----------------------------------------


@pytest.mark.parametrize("container", ["file", "tar"])
@pytest.mark.parametrize(
    "suffix",
    [
        "gz",
        "lz",
        pytest.param("zst", marks=requires_zstd()),
        pytest.param("lz4", marks=requires("lz4")),
    ],
)
def test_a_first_unit_the_trial_decoded_counts_once(
    suffix: str, container: str, tmp_path: Path
) -> None:
    make = {"gz": gzip.compress, "lz": make_lzip_member, "zst": _zstd, "lz4": _lz4}[
        suffix
    ]
    big = bytes(4 << 20)
    if container == "tar":
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for name, data in (("first", DATA[:PART]), ("big", big), ("last", b"end")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        cut = 512 + PART + -PART % 512
        units = [raw.getvalue()[:cut], raw.getvalue()[cut:]]
        path = tmp_path / f"x.tar.{suffix}"
        last = "last"
    else:
        units = [DATA[:PART], big]
        path = tmp_path / f"x.{suffix}"
        last = "x.segment-0002"
    blobs = [bytearray(make(unit)) for unit in units]
    blobs[0][len(blobs[0]) // 2] ^= 0xFF
    path.write_bytes(b"".join(blobs))
    ratio = sum(map(len, units)) / path.stat().st_size

    def listed(max_ratio: float | None) -> Any:
        limits = DecoderLimits(
            max_ratio=max_ratio,
            ratio_activation_threshold=1 << 20,
            live_ratio_activation_threshold=1 << 20,
        )
        config = ArchiveyConfig(salvage=SalvageLimits(), decoder_limits=limits)
        with open_archive(path, config=config) as reader:
            return reader.members_report()

    for allowed in (ratio * 1.2, None):
        report = listed(allowed)
        assert isinstance(report.error, CorruptionError)
        assert report.members[-1].name == last
    # Past the ratio when counted once is still past it.
    with pytest.raises(ResourceLimitError, match="Archive-wide"):
        listed(ratio * 0.8)


# -- zstd --------------------------------------------------------------------------------


@requires_zstd()
class TestZstd:
    def test_a_header_with_the_reserved_bit_is_no_frame(self) -> None:
        frame = bytearray(_zstd(PARTS[0]))
        assert ZSTD.segments.candidates(bytes(frame), 0, 8 * len(frame)) == [0]
        frame[4] |= 0x08
        assert ZSTD.segments.candidates(bytes(frame), 0, 8 * len(frame)) == []

    def test_a_window_over_the_cap_ends_the_search(self) -> None:
        zstd = zstd_backend()
        flag = zstd.CompressionParameter
        wide = zstd.ZstdCompressor(options={flag.window_log: 24, flag.checksum_flag: 1})
        big = wide.compress(PARTS[0]) + wide.flush()
        blob = b"\0" + big + _zstd(PARTS[1])
        config = StreamConfig(decoder_limits=DecoderLimits(max_decoder_memory=4 << 20))
        with pytest.raises(ResourceLimitError, match="max_decoder_memory"):
            _search(ZSTD, blob, 0, config=config)

    def test_a_frame_that_needs_a_dictionary_starts_no_segment(self) -> None:
        frame = bytearray(_zstd(PARTS[0], size=False))
        # Dictionary_ID_flag 1, and the one-byte ID after the window descriptor.
        frame[4] |= 1
        frame[6:6] = b"\x07"
        blob = b"\0" + bytes(frame) + _zstd(PARTS[1])
        segment, _ = _search(ZSTD, blob, 0)
        assert segment.compressed_start == 1 + len(frame)

    @pytest.mark.parametrize("checksum", [False, True])
    @pytest.mark.parametrize("size", [False, True])
    def test_what_a_segment_member_proves(
        self, checksum: bool, size: bool, tmp_path: Path
    ) -> None:
        frames = [_zstd(p, checksum=checksum, size=size) for p in PARTS]
        path = _write(tmp_path, ZSTD, b"".join(frames)[1:])
        with open_archive(path, config=SALVAGE) as reader:
            [member] = reader.members_report().members
            assert member.verifiable is (
                Verification.CHECKSUM
                if checksum
                else Verification.LENGTH
                if size
                else Verification.UNLOCKED
            )
            assert reader.read(member) == DATA[PART:]

    def test_skippable_frames_are_passed_over(self, tmp_path: Path) -> None:
        skip = b"\x50\x2a\x4d\x18" + (1000).to_bytes(4, "little") + bytes(1000)
        frames = [_zstd(p) + skip for p in PARTS]
        blob = bytearray(b"".join(frames))
        at = len(frames[0]) + len(frames[1]) // 2 - 500
        blob[at : at + 64] = bytes(64)
        path = _write(tmp_path, ZSTD, bytes(blob))
        with open_archive(path, config=SALVAGE) as reader:
            _, member = reader.members_report().members
            assert reader.read(member) == DATA[2 * PART :]

    def _seekable(
        self, gone: tuple[int, ...], *, size: bool = True, lie: int = 0
    ) -> tuple[bytes, list[int]]:
        frames = [_zstd(p, size=size) for p in PARTS]
        rows = [(len(f), PART) for f in frames]
        rows[3] = (rows[3][0], PART + lie)
        starts = [sum(len(f) for f in frames[:n]) for n in range(len(frames) + 1)]
        blob = bytearray(b"".join(frames))
        for n in gone:
            middle = (starts[n] + starts[n + 1]) // 2
            blob[middle : middle + 64] = bytes(64)
        return bytes(blob) + seekable_zstd_table(rows), starts

    @pytest.mark.parametrize("gone", [(3,), (3, 4)])
    def test_the_seek_table_gives_the_next_frame(self, gone: tuple[int, ...]) -> None:
        blob, starts = self._seekable(gone)
        segment, state = _search(ZSTD, blob, starts[3], failed_decoded=3 * PART)
        after = gone[-1] + 1
        assert segment.compressed_start == starts[after]
        # The table and the lost frames' own headers agree on their sizes.
        assert segment.decoded_start == after * PART
        if gone == (3,):
            assert state.position("archive") == 0

    @pytest.mark.parametrize("why", ["no-size", "disagree"])
    def test_a_size_only_the_table_gives_is_not_known(self, why: str) -> None:
        blob, starts = self._seekable(
            (3,), size=why != "no-size", lie=512 if why == "disagree" else 0
        )
        segment, _ = _search(ZSTD, blob, starts[3], failed_decoded=3 * PART)
        assert segment.compressed_start == starts[4]
        assert segment.decoded_start is None

    def test_a_table_cut_off_falls_back_to_the_search(self) -> None:
        blob, starts = self._seekable((3,))
        segment, _ = _search(ZSTD, blob[:-5], starts[3], failed_decoded=3 * PART)
        assert segment.compressed_start == starts[4]
        assert segment.decoded_start is None

    def test_the_search_limit_counts_the_table(self) -> None:
        blob, starts = self._seekable((3,))
        segment, state = _search(ZSTD, blob, starts[3], limit=10)
        assert segment is None and state.limit_reached

    def test_a_seekable_file_has_known_offsets_and_sizes(self, tmp_path: Path) -> None:
        path = _write(tmp_path, ZSTD, self._seekable((3, 8))[0])
        seen: list[Diagnostic] = []
        with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
            _, second, third = reader.members_report().members
        assert (second.size, third.size) == (4 * PART, 3 * PART)
        contexts = _codes(seen, DiagnosticCode.MEMBER_NAME_UNKNOWN)
        assert [c.offset for c in contexts] == [4 * PART, 9 * PART]
        assert all(c.unchecked == ("name",) for c in contexts)


# -- LZ4 ---------------------------------------------------------------------------------

BLOCK = 1 << 16
BLOCKS_DATA = _text(12 * BLOCK - 999, 31)


@dataclass(frozen=True)
class _Lz4File:
    """One frame of independent blocks: where each block's size field is, and where
    the end mark is."""

    blob: bytes
    blocks: list[int]
    end: int

    def damaged(self, *blocks: int, sizes: tuple[int, ...] = ()) -> bytes:
        """The middle of each of ``blocks`` made undecodable, and the size field of
        each of ``sizes`` made larger than a block can be."""
        out = bytearray(self.blob)
        for block in blocks:
            start = self.blocks[block] + 4
            # The first token asks for more literals than the block holds.
            out[start : start + 400] = b"\xff" * 400
        for block in sizes:
            out[self.blocks[block] + 2] = 0x55
        return bytes(out)


def _lz4_file(data: bytes = BLOCKS_DATA, **options: Any) -> _Lz4File:
    blob = _lz4(data, block_linked=False, **options)
    at = 15 if blob[4] & 0x08 else 7
    checksum = 4 if blob[4] & 0x10 else 0
    blocks = []
    while size := int.from_bytes(blob[at : at + 4], "little") & 0x7FFFFFFF:
        blocks.append(at)
        at += 4 + size + checksum
    return _Lz4File(blob, blocks, at)


def _short_blocks(parts: list[bytes]) -> tuple[bytes, list[int]]:
    """One frame of independent blocks, one per part, whose largest block may be 4 MiB;
    and where each block starts."""
    import lz4.frame

    with lz4.frame.LZ4FrameCompressor(
        block_size=lz4.frame.BLOCKSIZE_MAX4MB, block_linked=False, auto_flush=True
    ) as writer:
        blob = writer.begin()
        starts = []
        for part in parts:
            starts.append(len(blob))
            blob += writer.compress(part)
        return blob + writer.flush(), starts


def _blocks(first: int, end: int | None = None) -> bytes:
    return BLOCKS_DATA[first * BLOCK : None if end is None else end * BLOCK]


LZ4_CHECKS = pytest.mark.parametrize(
    "options",
    [
        {},
        {"content_checksum": False},
        {"block_checksum": True},
        {"block_checksum": True, "content_checksum": False, "store_size": True},
    ],
    ids=["content", "none", "both", "block"],
)


@requires("lz4")
class TestLz4:
    @pytest.mark.parametrize("size", [False, True])
    @LZ4_CHECKS
    def test_the_header_checksum(self, options: dict[str, Any], size: bool) -> None:
        for code in (4, 5, 6, 7):
            blob = _lz4(b"x" * 99, **{**options, "store_size": size}, block_size=code)
            assert LZ4.segments.candidates(blob, 0, 8 * len(blob)) == [0]
            for at in range(4, 15 if size else 7):
                bad = bytearray(blob)
                bad[at] ^= 0x20
                assert LZ4.segments.candidates(bytes(bad), 0, 8 * len(bad)) == []

    @pytest.mark.parametrize("flags", [0x62, 0xA0, 0x20])
    def test_flags_no_frame_has(self, flags: int) -> None:
        from archivey.internal.streams.codecs.lz4_segments import _header_checksum

        for flags_now, found in ((flags, []), (0x60, [0])):
            head = bytes([flags_now, 0x40])
            blob = b"\x04\x22\x4d\x18" + head + bytes([_header_checksum(head)])
            assert LZ4.segments.candidates(blob, 0, 8 * len(blob)) == found

    @LZ4_CHECKS
    @pytest.mark.parametrize("bad", [(3,), (0,), (2, 5), (2, 3), (1, 4, 6), (10,)])
    def test_the_blocks_after_a_damaged_one(
        self, options: dict[str, Any], bad: tuple[int, ...], tmp_path: Path
    ) -> None:
        file = _lz4_file(**options)
        path = _write(tmp_path, LZ4, file.damaged(*bad))
        starts = [b + 1 for b in bad if b + 1 not in bad]
        seen: list[Diagnostic] = []
        with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
            first, *later = reader.members_report().members
            assert first.name == "data.txt"
            assert len(later) == len(starts)
            for member, start in zip(later, starts, strict=True):
                assert member.verifiable is (
                    Verification.CHECKSUM
                    if options.get("block_checksum")
                    else Verification.UNLOCKED
                )
                end = min((b for b in bad if b > start), default=None)
                with reader.open(member) as stream:
                    got = bytearray()
                    if end is None:
                        got += stream.read()
                    else:
                        with pytest.raises(CorruptionError):
                            while chunk := stream.read(5000):
                                got += chunk
                assert got == _blocks(start, end)
        regions = _codes(seen, DiagnosticCode.ARCHIVE_REGION_SKIPPED)
        runs = [b for b in bad if b - 1 not in bad]
        assert [(r.offset, r.offset + r.length) for r in regions] == [
            (file.blocks[a], file.blocks[b]) for a, b in zip(runs, starts, strict=True)
        ]

    @pytest.mark.parametrize("before", [0, 20_000])
    def test_a_flood_of_tiny_blocks_is_bounded(
        self, before: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each block that fails after the damaged one costs a decoder, and so may not
        be tried without end. The blocks before it cost three at most."""
        file = _lz4_file()
        good, bad = b"\x01\0\0\x80x", b"\x01\0\0\0\xf0"
        head = file.blob[: file.blocks[0]]
        blob = head + good * before + bad * 20_000 + bytes(4)
        built = 0
        decode_unit = type(LZ4.segments).decode_unit

        def counting(self: Any, config: StreamConfig) -> Any:
            nonlocal built
            built += 1
            return decode_unit(self, config)

        monkeypatch.setattr(type(LZ4.segments), "decode_unit", counting)
        segment, state = _search(LZ4, blob, 0)
        assert segment is None and state.limit_reached
        assert state.trial_work < 4 * state.segment_scanned + (1 << 20) + (1 << 17)
        assert built <= 3 + state.trial_work // 4096 < 400
        # The bound stops the search, not a flood of blocks that decode.
        blob = head + good * 20_000 + bad + good * 3 + bytes(4)
        built = 0
        segment, state = _search(LZ4, blob, 0)
        assert segment.compressed_start == len(head) + 5 * 20_001
        assert not state.limit_reached and built <= 5

    def test_the_failed_block_is_found_in_few_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each call is a round trip to the child under process isolation."""
        from archivey.internal.streams.codecs.frame_segments import _FrameDecode

        file = _lz4_file()
        good = b"\x01\0\0\x80x"
        blob = file.blob[: file.blocks[0]] + good * 13_000
        blob += b"\x01\0\0\0\xf0" + good * 2 + bytes(4)
        calls = 0
        decompress = _FrameDecode.decompress

        def counting(self: Any, data: bytes, max_length: int) -> bytes:
            nonlocal calls
            calls += 1
            return decompress(self, data, max_length)

        monkeypatch.setattr(_FrameDecode, "decompress", counting)
        segment, _ = _search(LZ4, blob, 0)
        assert segment.compressed_start == file.blocks[0] + 5 * 13_001
        assert calls < 700

    @pytest.mark.parametrize("before", [1, 200, 13_000])
    def test_the_walk_reads_little_past_the_failed_block(self, before: int) -> None:
        """A frame may fail every few bytes: what each failure reads must not reach
        far past it."""
        file = _lz4_file()
        good = b"\x01\0\0\x80x"
        at = file.blocks[0]
        blob = file.blob[:at] + good * before + b"\x01\0\0\0\xf0" + good * 30_000
        failed = at + 5 * before
        read = furthest = 0

        def read_at(offset: int, size: int) -> bytes:
            nonlocal read, furthest
            data = blob[offset : offset + size]
            read += len(data)
            furthest = max(furthest, offset + len(data))
            return data

        segment, _ = _search(LZ4, blob, 0, read_at=read_at)
        assert segment.compressed_start == failed + 5
        assert furthest <= failed + 5 * before + 4096
        assert read <= 8 * 5 * before + 8192

    @pytest.mark.parametrize("container", ["file", "tar"])
    @pytest.mark.parametrize("more_damage", [(), (3,)])
    def test_a_failed_block_that_was_handed_out_is_not_passed_over(
        self, more_damage: tuple[int, ...], container: str, tmp_path: Path
    ) -> None:
        """liblz4 hands a stored block out before it checks it. Where the input it was
        fed ends between the two, the reader has all of the failed block."""
        size, failed, count = 64 << 10, 64, 70
        noise = random.Random(1).randbytes(count * size)
        after = (failed + 1) * size
        first = late = b""
        if container == "tar":
            for_first = tarfile.TarInfo("first")
            for_first.size = after - 512
            first = for_first.tobuf(tarfile.USTAR_FORMAT)
            for_late = tarfile.TarInfo("late")
            for_late.size = count * size - after - 512
            late = for_late.tobuf(tarfile.USTAR_FORMAT)

        def compressed(data: bytes) -> _Lz4File:
            return _lz4_file(
                data, block_size=4, block_checksum=True, content_checksum=False
            )

        # The blocks after block 0 are stored: 8 bytes more than their data. Block 0's
        # size must put the end of the failed block's data 3 bytes before a multiple of
        # 64 KiB, or on it, so that the checksum is in the reader's next read.
        ends = range((failed + 1) * size - 3, (failed + 1) * size + 1)
        for kept in range(size - 1000, size):
            start = (first + noise)[:kept] + bytes(size - kept)
            block_1 = compressed(start).end
            if block_1 + (failed - 1) * (size + 8) + 4 + size in ends:
                break
        else:
            pytest.fail("no block 0 of the size wanted")
        data = start + noise[size:after] + late + noise[after + len(late) :]
        file = compressed(data + (bytes(1024) if container == "tar" else b""))
        assert file.blocks[failed] + 4 + size in ends
        bad = [failed, *(failed + more for more in more_damage)]
        blob = bytearray(file.blob)
        for block in bad:
            blob[file.blocks[block + 1] - 1] ^= 0xFF
        name = "x.tar" if container == "tar" else "data.txt"
        path = _write(tmp_path, LZ4, bytes(blob), name)

        seen: list[Diagnostic] = []
        with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
            members = reader.members_report().members
            if container == "tar":
                assert [member.name for member in members] == ["first", "late"]
            else:
                with reader.open(members[1]) as second:
                    assert second.read(size) == data[after : after + size]
        regions = [
            (record.offset, record.length)
            for record in _codes(seen, DiagnosticCode.ARCHIVE_REGION_SKIPPED)
        ]
        if container == "file":
            assert regions == [(file.blocks[block], size + 8) for block in bad]

    def test_blocks_passed_over_count_as_examined_once(self) -> None:
        file = _lz4_file()
        bad = (1500).to_bytes(4, "little") + b"\xff" * 1500
        blob = file.blob[: file.blocks[0]] + b"\x01\0\0\0\xf0" + bad * 100 + bytes(4)
        segment, state = _search(LZ4, blob, 0)
        assert segment is None and not state.limit_reached
        assert len(blob) - 50 < state.segment_scanned <= len(blob)

    @pytest.mark.parametrize("back", [0, 7, 2 * BLOCK + 5])
    def test_a_segment_inside_a_frame_seeks_back(self, back: int) -> None:
        file = _lz4_file()
        blob = file.damaged(3) + _lz4(DATA)
        segment, _ = _search(LZ4, blob, 0)
        config = StreamConfig(seekable=True)
        with open_segment(LZ4.segments, io.BytesIO(blob), segment, config) as stream:
            whole = _blocks(4) + DATA
            assert stream.read() == whole
            stream.seek(back)
            assert stream.read() == whole[back:]

    def test_a_short_block_does_not_hide_the_failed_one(self) -> None:
        """A writer that flushes stores blocks shorter than the most a block holds."""
        lz4_frame = pytest.importorskip("lz4.frame")
        out = bytearray()
        starts = []
        with lz4_frame.LZ4FrameCompressor(block_linked=False, auto_flush=True) as new:
            out += new.begin()
            for part in PARTS:
                starts.append(len(out))
                out += new.compress(part[:1000])
            out += new.flush()
        out[starts[8] + 4 : starts[8] + 100] = b"\xff" * 96
        segment, _ = _search(LZ4, bytes(out), 0, failed_output=8000)
        assert segment.compressed_start == starts[9]

    @pytest.mark.parametrize("last", [False, True], ids=["middle", "last"])
    def test_a_broken_size_goes_on_at_the_next_frame(
        self, last: bool, tmp_path: Path
    ) -> None:
        file = _lz4_file()
        blob = file.damaged(sizes=(len(file.blocks) - 1 if last else 4,))
        seen: list[Diagnostic] = []
        path = _write(tmp_path, LZ4, blob + _lz4(DATA))
        with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
            _, second = reader.members_report().members
            assert reader.read(second) == DATA
        [region] = _codes(seen, DiagnosticCode.ARCHIVE_REGION_SKIPPED)
        assert region.offset == file.blocks[-1 if last else 4]
        assert region.offset + region.length == len(blob)

    def test_a_segment_inside_a_frame_goes_on_into_the_next(
        self, tmp_path: Path
    ) -> None:
        file = _lz4_file()
        path = _write(tmp_path, LZ4, file.damaged(3) + _lz4(DATA) + _lz4_file().blob)
        with open_archive(path, config=SALVAGE) as reader:
            _, second = reader.members_report().members
            assert reader.read(second) == _blocks(4) + DATA + BLOCKS_DATA

    def test_linked_blocks_go_on_at_the_next_frame(self, tmp_path: Path) -> None:
        frame = bytearray(_lz4(BLOCKS_DATA))
        frame[5000:5400] = b"\xff" * 400
        path = _write(tmp_path, LZ4, bytes(frame) + _lz4(DATA))
        with open_archive(path, config=SALVAGE) as reader:
            _, second = reader.members_report().members
            assert reader.read(second) == DATA

    def test_damage_only_the_content_checksum_finds(self, tmp_path: Path) -> None:
        """No block fails, so the file does not split inside the frame."""
        data = bytes(range(256)) * 1000
        file = _lz4_file(data)
        blob = bytearray(file.blob)
        blob[file.blocks[1] + 20] ^= 1
        path = _write(tmp_path, LZ4, bytes(blob))
        with open_archive(path, config=SALVAGE) as reader:
            report = reader.members_report()
        assert [m.name for m in report.members] == ["data.txt"]
        assert isinstance(report.error, CorruptionError)

    def test_a_cut_file_gives_the_blocks_before_the_cut(self, tmp_path: Path) -> None:
        file = _lz4_file()
        path = _write(tmp_path, LZ4, file.damaged(3)[: file.blocks[8] + 50])
        with open_archive(path, config=SALVAGE) as reader:
            _, second = reader.members_report().members
            with reader.open(second) as stream:
                assert stream.read(4 * BLOCK) == _blocks(4, 8)
                with pytest.raises(CorruptionError):
                    stream.read(1)

    def test_blocks_decoded_again_count_toward_the_listing(
        self, tmp_path: Path
    ) -> None:
        """A frame may hold blocks far smaller than its largest, so its good blocks
        cannot be passed over by their count: they are decoded again, which counts
        toward ``max_decoded_bytes`` and not a second time toward the ratio."""
        small = 100 << 10
        blob, starts = _short_blocks([bytes(small)] * 15 + [_text(small, 5)] * 2)
        out = bytearray(blob)
        out[starts[15] + 4 : starts[15] + 404] = b"\xff" * 400
        drawn: list[int] = []
        again: list[int] = []
        segment, _ = _search(
            LZ4,
            bytes(out),
            0,
            failed_output=15 * small,
            draw=drawn.append,
            draw_again=again.append,
        )
        assert segment.compressed_start == starts[16]
        assert sum(drawn) == small
        assert sum(again) >= 10 * small

        path = _write(tmp_path, LZ4, bytes(out))
        for limit in (2 << 20, 8 << 20):
            config = replace(
                SALVAGE, listing_limits=ListingLimits(max_decoded_bytes=limit)
            )
            with open_archive(path, config=config) as reader:
                if limit == 2 << 20:
                    with pytest.raises(ResourceLimitError, match="max_decoded_bytes"):
                        reader.members_report()
                else:
                    assert len(reader.members_report().members) == 2

    def test_the_search_limit_counts_the_blocks(self) -> None:
        file = _lz4_file()
        blob = file.damaged(3)
        limit = file.blocks[4] - file.blocks[2]
        segment, state = _search(LZ4, blob, 0, limit, failed_output=3 * BLOCK)
        assert segment is None and state.limit_reached
        segment, _ = _search(LZ4, blob, 0, 10 * limit, failed_output=3 * BLOCK)
        assert segment.compressed_start == file.blocks[4]
        # Without the count, from the frame's first block.
        assert _search(LZ4, blob, 0)[0].compressed_start == file.blocks[4]


@requires("lz4")
def test_the_next_lz4_frame_is_found_after_bytes_lost_in_a_block(
    tmp_path: Path,
) -> None:
    """A stored block that lost its last 8 bytes takes 8 from the end of its frame, so
    the block whose size does not read is the next frame's magic. That frame is
    intact."""
    parts = [random.Random(seed).randbytes(PART) for seed in range(3)]
    frames = [_lz4(part) for part in parts]
    blob = frames[0] + frames[1][:-40] + frames[1][-32:] + frames[2]
    path = _write(tmp_path, LZ4, blob)
    with open_archive(path, config=SALVAGE) as reader:
        members = reader.members_report().members
        assert len(members) == 2
        assert reader.read(members[-1]) == parts[2]
