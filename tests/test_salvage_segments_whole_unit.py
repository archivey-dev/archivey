"""The segments of the codecs whose unit is a whole member or frame that starts a fresh
decoder (salvage step 6, PRs 6 to 8 of ``openspec/changes/salvage-stream-segments``):
what lzip shares with those after it. gzip, which also stores its members' sizes, has
``test_salvage_segments_gzip.py``.
"""

from __future__ import annotations

import gzip
import io
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveFormat, ArchiveyConfig, DiagnosticCode, open_archive
from archivey.config import DecoderLimits, SalvageLimits
from archivey.diagnostics import Diagnostic, SalvageScanContext
from archivey.exceptions import (
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.config import StreamConfig
from archivey.internal.salvage import SalvageState
from archivey.internal.streams.codecs import Codec, open_codec_stream
from archivey.internal.streams.codecs.segmented import engine_of
from archivey.internal.streams.codecs.segments import (
    SegmentCodec,
    find_next_segment,
    segment_codec,
)
from archivey.types import ContainerFormat, StreamFormat, Verification
from tests.conftest import requires
from tests.cpio_samples import cpio
from tests.salvage_util import SALVAGE
from tests.streams_util import make_lzip_member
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

KINDS = pytest.mark.parametrize("kind", [LZIP], ids=lambda k: k.suffix)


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
        lambda at, n: blob[at : at + n],
        after_bit=8 * after,
        number=2,
        config=config,
        draw=draw,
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
    with (
        open_archive(path, config=SALVAGE) as reader,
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
@pytest.mark.parametrize("suffix", ["gz", "lz"])
def test_a_first_unit_the_trial_decoded_counts_once(
    suffix: str, container: str, tmp_path: Path
) -> None:
    make = make_lzip_member if suffix == "lz" else gzip.compress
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
