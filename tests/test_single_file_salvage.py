"""The later segments of a damaged single-file stream as members, in salvage mode
(salvage step 6, PR 3 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``, design §6, §9 and §10).

The default member comes first, unchanged; each later segment is a
``<name>.segment-<n>`` member flagged ``MEMBER_NAME_UNKNOWN``; the listing ends in the
error the default member's read raises.
"""

from __future__ import annotations

import bz2
import contextlib
import functools
import io
import lzma
import random
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    open_archive,
)
from archivey.config import ListingLimits, SalvageLimits
from archivey.cost import AccessCost, ListingCost
from archivey.diagnostics import Diagnostic
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    FormatDetectionError,
    ResourceLimitError,
)
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
    SalvageUnavailableContext,
)
from archivey.internal.streams.codecs.bzip2_blocks import BLOCK_MAGIC, find_markers
from archivey.types import MemberType, Verification
from tests.salvage_util import SALVAGE, salvage_kwargs
from tests.test_member_read_ratio import _LOW_LIVE_FLOOR, _unsized
from tests.test_salvage_segments_xz import _stream, _text

DATA = _text(900_000, 11)
_CODES = {
    DiagnosticCode.MEMBER_FOUND_BY_SCAN,
    DiagnosticCode.MEMBER_NAME_UNKNOWN,
    DiagnosticCode.ARCHIVE_REGION_SKIPPED,
    DiagnosticCode.SALVAGE_UNAVAILABLE,
}


@functools.cache
def _clean() -> bytes:
    # Level 1: 100 kB blocks, so ten or so.
    return bz2.compress(DATA, 1)


@functools.cache
def _starts() -> list[int]:
    blob = _clean()
    return [
        bit // 8
        for bit, magic, _crc in find_markers(blob, 0, 8 * len(blob))
        if magic == BLOCK_MAGIC
    ]


def _bz2_damaged(*blocks: int) -> bytes:
    """The clean ``.bz2`` with 64 bytes zeroed in the middle of each block named."""
    blob = bytearray(_clean())
    starts = [*_starts(), len(blob)]
    for block in blocks:
        middle = (starts[block] + starts[block + 1]) // 2
        blob[middle : middle + 64] = bytes(64)
    return bytes(blob)


def _xz_damaged(*blocks: int) -> bytes:
    blob, starts = _stream(DATA, block=100_000)
    out = bytearray(blob)
    for block in blocks:
        at = starts[block][0] + 2000
        out[at : at + 64] = bytes(64)
    return bytes(out)


def _write(tmp_path: Path, data: bytes, name: str = "data.txt.bz2") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _read(reader: Any, member: Any) -> tuple[bytes, ArchiveyError | None]:
    """The bytes ``member``'s read hands out, and the error it ends in."""
    out = bytearray()
    with reader.open(member) as stream:
        try:
            while chunk := stream.read(7000):
                out += chunk
        except ArchiveyError as exc:
            return bytes(out), exc
    return bytes(out), None


def _salvaged(
    path: Any, seen: list[Diagnostic] | None = None, **kwargs: Any
) -> tuple[list[tuple[str, bytes, bool]], ArchiveyError | None]:
    """Each member's name, bytes and whether its read raised, and the listing's error."""
    if seen is not None:
        kwargs["on_diagnostic"] = seen.append
    kwargs.setdefault("salvage", True)
    with open_archive(path, **salvage_kwargs(kwargs)) as reader:
        report = reader.members_report()
        rows = []
        for member in report.members:
            data, error = _read(reader, member)
            rows.append((member.name, data, error is not None))
        return rows, report.error


def _unknown(seen: list[Diagnostic]) -> list[SalvageScanContext]:
    return [
        d.context
        for d in seen
        if d.code is DiagnosticCode.MEMBER_NAME_UNKNOWN
        and isinstance(d.context, SalvageScanContext)
    ]


# -- the damage matrix ------------------------------------------------------------------


@pytest.mark.parametrize("as_stream", [False, True], ids=["path", "stream"])
@pytest.mark.parametrize(
    "blocks",
    [(3,), (0,), (2, 5), (2, 3), (1, 4, 6)],
    ids=lambda b: "-".join(map(str, b)),
)
def test_segments_after_damaged_bzip2_blocks(
    blocks: tuple[int, ...], as_stream: bool, tmp_path: Path
) -> None:
    data = _bz2_damaged(*blocks)
    path = _write(tmp_path, data)
    source: Any = io.BytesIO(data) if as_stream else path
    seen: list[Diagnostic] = []
    rows, error = _salvaged(source, seen)

    # A run of damaged blocks is one gap.
    gaps = [b for b in blocks if b - 1 not in blocks]
    stem = "data" if as_stream else "data.txt"
    assert [name for name, _, _ in rows] == [
        stem,
        *(f"{stem}.segment-{n:04d}" for n in range(2, len(gaps) + 2)),
    ]
    # Only the segment before each gap raises; the last one ends with the stream.
    assert [raised for _, _, raised in rows] == [True] * len(gaps) + [False]
    assert isinstance(error, CorruptionError)

    at = 0
    for index, (_, content, _) in enumerate(rows):
        if index == 0:
            assert DATA.startswith(content)
        else:
            at = DATA.index(content[:4096], at)
            assert DATA[at : at + len(content)] == content
        at += len(content)
    assert at == len(DATA)

    contexts = _unknown(seen)
    assert [c.segment for c in contexts] == list(range(2, len(gaps) + 2))
    for context in contexts:
        assert context.method == "content"
        assert context.offset == 0
        assert not context.decoded_offset_known
        assert context.unchecked == ("name", "position")
    assert not [d for d in seen if d.code is DiagnosticCode.MEMBER_FOUND_BY_SCAN]
    regions = [
        d.context for d in seen if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
    ]
    assert len(regions) == len(gaps)
    for region in regions:
        assert isinstance(region, RegionSkippedContext)
        assert region.reason == "undecodable"


def test_the_default_member_and_the_final_error_are_the_defaults(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    with open_archive(path) as default, open_archive(path, config=SALVAGE) as reader:
        [plain] = default.members()
        report = reader.members_report()
        first = report.members[0]
        assert (first.name, first.size, first.compressed_size, first.compression) == (
            plain.name,
            plain.size,
            plain.compressed_size,
            plain.compression,
        )
        plain_data, plain_error = _read(default, plain)
        data, error = _read(reader, first)
        assert data == plain_data
        assert str(error) == str(plain_error)
        assert type(report.error) is type(plain_error)
        assert str(report.error) == str(plain_error)


def test_the_fields_of_a_segment_member(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    with open_archive(path, config=SALVAGE) as reader:
        assert reader.info.cost.listing_cost is ListingCost.REQUIRES_DECOMPRESSION
        assert reader.info.cost.access_cost is AccessCost.DIRECT
        assert reader.info.member_count is None
        assert reader.members_report_if_available() is None
        first, second = reader.members_report().members
        assert second.type is MemberType.FILE
        assert second.modified is None
        assert second.compression == first.compression
        assert second.verifiable is Verification.CHECKSUM
        assert [d.code for d in second.diagnostics] == [
            DiagnosticCode.MEMBER_NAME_UNKNOWN
        ]
        data = reader.read(second)
        # The last segment ended cleanly, so the listing knows its size.
        assert second.size == len(data)
        assert second.verified is Verification.CHECKSUM
        with pytest.raises(CorruptionError):
            reader.members()


# -- xz: known offsets and sizes --------------------------------------------------------


def test_xz_segments_have_known_offsets_and_sizes(tmp_path: Path) -> None:
    path = _write(tmp_path, _xz_damaged(2, 5), "data.txt.xz")
    seen: list[Diagnostic] = []
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        report = reader.members_report()
        names = [m.name for m in report.members]
        assert names == ["data.txt", "data.txt.segment-0002", "data.txt.segment-0003"]
        _, second, third = report.members
        assert (second.size, third.size) == (200_000, 300_000)
        data, error = _read(reader, second)
        assert data[:200_000] == DATA[300_000:500_000]
        assert isinstance(error, CorruptionError)
        assert reader.read(third) == DATA[600_000:]
    assert [
        (c.offset, c.decoded_offset_known, c.unchecked) for c in _unknown(seen)
    ] == [
        (300_000, True, ("name",)),
        (600_000, True, ("name",)),
    ]


def test_a_segment_that_ends_in_damage_has_no_size_without_the_index(
    tmp_path: Path,
) -> None:
    """The units before the failed one have a known decoded size, but the read hands
    out some of the failed one's bytes too: that size is not the member's."""
    blob = bytearray(_xz_damaged(1, 4))
    blob[-40:-12] = bytes(28)  # the end of the index, and the footer
    path = _write(tmp_path, bytes(blob), "data.txt.xz")
    with open_archive(path, config=SALVAGE) as reader:
        second = reader.members_report().members[1]
        data, error = _read(reader, second)
        assert isinstance(error, CorruptionError)
        assert len(data) > 200_000
        assert second.size is None


def test_an_xz_segment_without_checks_can_only_be_unlocked_or_length(
    tmp_path: Path,
) -> None:
    blob, starts = _stream(DATA, check=lzma.CHECK_NONE, block=100_000)
    out = bytearray(blob)
    # The second block's header: with no check, only a header or LZMA2 error shows.
    out[starts[1][0] + 1] ^= 0xFF
    path = _write(tmp_path, bytes(out), "data.xz")
    with open_archive(path, config=SALVAGE) as reader:
        _, second = reader.members_report().members
        assert second.verifiable < Verification.CHECKSUM
        assert reader.read(second) == DATA[200_000:]


# -- intact streams ---------------------------------------------------------------------


@pytest.mark.parametrize("name", ["data.txt.bz2", "data.txt.xz", "empty.bz2"])
def test_an_intact_stream_lists_as_the_default(name: str, tmp_path: Path) -> None:
    blob = {
        "data.txt.bz2": _clean(),
        "data.txt.xz": _stream(DATA)[0],
        "empty.bz2": bz2.compress(b""),
    }[name]
    path = _write(tmp_path, blob, name)
    seen: list[Diagnostic] = []
    assert _salvaged(path, seen) == _salvaged(path, salvage=False)
    assert not {d.code for d in seen} & _CODES


def test_trailing_data_is_reported_once_per_read(tmp_path: Path) -> None:
    path = _write(tmp_path, bz2.compress(b"abc" * 1000) + b"trailing junk")
    for config in (ArchiveyConfig(), SALVAGE):
        with open_archive(path, config=config) as reader:
            for _, stream in reader.stream_members():
                assert stream is not None
                assert stream.read() == b"abc" * 1000
            assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


# -- one decode per pass ----------------------------------------------------------------


def _count_segment_opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each decode the salvage listing starts for itself."""
    from archivey.internal.backends import single_file_salvage as module

    opens: list[str] = []
    original = module.SegmentMembers._end_of

    def end_of(self: Any, segment: Any, member: Any) -> Any:
        number = 1 if segment is None else segment.number
        watch = self._watches.get(number)
        if watch is None or watch.end() is None:
            opens.append(member.name)
        return original(self, segment, member)

    monkeypatch.setattr(module.SegmentMembers, "_end_of", end_of)
    return opens


@pytest.mark.parametrize("damaged", [True, False], ids=["damaged", "intact"])
@pytest.mark.parametrize("suffix", ["bz2", "xz"])
def test_a_pass_decodes_each_segment_once(
    suffix: str, damaged: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = (3,) if damaged else ()
    blob = _bz2_damaged(*blocks) if suffix == "bz2" else _xz_damaged(*blocks)
    path = _write(tmp_path, blob, f"data.txt.{suffix}")
    opens = _count_segment_opens(monkeypatch)
    names = []
    with open_archive(path, config=SALVAGE) as reader:

        def drain() -> None:
            for member, stream in reader.stream_members():
                names.append(member.name)
                assert stream is not None
                try:
                    while stream.read(50_000):
                        pass
                except CorruptionError:
                    pass

        if damaged:
            with pytest.raises(CorruptionError):
                drain()
        else:
            drain()
    assert len(names) == (2 if damaged else 1)
    assert opens == []


def test_a_pass_that_skips_a_member_still_finds_the_next(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(2, 5))
    names = []
    with open_archive(path, config=SALVAGE) as reader, pytest.raises(CorruptionError):
        for member, stream in reader.stream_members():
            names.append(member.name)
            assert stream is not None
            if len(names) == 1:
                # Part-way is no end either.
                stream.read(10)
    assert names == ["data.txt", "data.txt.segment-0002", "data.txt.segment-0003"]


def test_listing_twice_gives_the_same_members(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    with open_archive(path, config=SALVAGE) as reader:
        first = next(iter(reader))
        report = reader.members_report()
        assert report.members[0] is first
        assert reader.members_report().members == report.members
        assert reader.diagnostics.counts[DiagnosticCode.MEMBER_NAME_UNKNOWN] == 1


@pytest.mark.parametrize("start", ["lost", "damaged"])
def test_the_decoder_of_an_unreadable_start_is_let_go(
    start: str, tmp_path: Path
) -> None:
    """No watch outlives the walk: each holds the decoder it watched."""
    blob = _bz2_damaged(0) if start == "damaged" else _clean()[_starts()[1] // 8 - 20 :]
    with open_archive(_write(tmp_path, blob), config=SALVAGE) as reader:
        segments: Any = reader._segments  # ty: ignore[unresolved-attribute]
        if start == "lost":
            assert segments._watches == {}
        with pytest.raises(CorruptionError):
            for _member, stream in reader.stream_members():
                assert stream is not None
                with contextlib.suppress(CorruptionError):
                    stream.read()
        assert segments._watches == {}


# -- lost start -------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", ["bz2", "xz"])
@pytest.mark.parametrize("how", ["extension", "format"])
def test_a_lost_start_lists_from_the_first_unit_found(
    suffix: str, how: str, tmp_path: Path
) -> None:
    blob = (_clean() if suffix == "bz2" else _stream(DATA, block=100_000)[0])[4096:]
    name = f"data.txt.{suffix}" if how == "extension" else "data.bin"
    path = _write(tmp_path, blob, name)
    fmt = ArchiveFormat.BZ2 if suffix == "bz2" else ArchiveFormat.XZ
    kwargs: dict[str, Any] = {} if how == "extension" else {"format": fmt}
    with pytest.raises(ArchiveyError) as default, open_archive(path, **kwargs):
        pass
    seen: list[Diagnostic] = []
    rows, error = _salvaged(path, seen, **kwargs)
    [(found, data, raised)] = rows
    assert found.endswith(".segment-0002")
    assert not raised
    assert data and DATA.endswith(data)
    assert type(error) is type(default.value)
    [context] = _unknown(seen)
    assert not context.decoded_offset_known
    [region] = [
        d.context for d in seen if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
    ]
    assert isinstance(region, RegionSkippedContext)
    assert region.offset == 0


def test_a_lost_start_under_another_name_raises_as_today(tmp_path: Path) -> None:
    path = _write(tmp_path, _clean()[4096:], "data.bin")
    with pytest.raises(FormatDetectionError), open_archive(path, config=SALVAGE):
        pass


def test_nothing_found_from_a_lost_start_raises_the_default_error(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, b"not a bzip2 stream " * 500)
    with pytest.raises(ArchiveyError) as default, open_archive(path):
        pass
    with pytest.raises(ArchiveyError) as salvaged, open_archive(path, config=SALVAGE):
        pass
    assert type(salvaged.value) is type(default.value)
    assert str(salvaged.value) == str(default.value)


@pytest.mark.parametrize("suffix", ["bz2", "xz"])
def test_a_compressed_tar_whose_start_is_lost(suffix: str, tmp_path: Path) -> None:
    from tests.test_tar_salvage_segments import _clean as tar_bz2, _tar

    tar = _tar()
    blob = tar_bz2() if suffix == "bz2" else _stream(tar.raw, block=100_000)[0]
    path = _write(tmp_path, blob[4096:], f"a.tar.{suffix}")
    with open_archive(path, config=SALVAGE) as reader:
        report = reader.members_report()
        names = [m.name for m in report.members]
        assert len(names) > 40
        assert names == tar.names[-len(names) :]
        for member in report.members:
            assert reader.read(member) == tar.contents[member.name]


# -- limits -----------------------------------------------------------------------------


def test_the_search_limit_stops_the_listing_and_names_itself(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    config = ArchiveyConfig(salvage=SalvageLimits(max_search_bytes=0))
    with open_archive(path, config=config) as reader:
        report = reader.members_report()
        assert [m.name for m in report.members] == ["data.txt"]
        assert "max_search_bytes" in str(report.error)


def test_the_listing_decode_counts_toward_max_decoded_bytes(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    config = ArchiveyConfig(
        salvage=SalvageLimits(), listing_limits=ListingLimits(max_decoded_bytes=100_000)
    )
    with open_archive(path, config=config) as reader:
        # The first member needs no decode by the listing.
        for member, stream in reader.stream_members():
            assert member.name == "data.txt" and stream is not None
            assert stream.read(1000) == DATA[:1000]
            break
        with pytest.raises(ResourceLimitError):
            reader.members_report()


# -- callers ----------------------------------------------------------------------------


def test_extract_all_keeps_what_each_segment_holds(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    out = tmp_path / "out"
    with open_archive(path, config=SALVAGE) as reader, pytest.raises(CorruptionError):
        reader.extract_all(out, on_problem="keep_partial")
    written = {p.name: p.read_bytes() for p in out.iterdir()}
    assert set(written) == {"data.txt", "data.txt.segment-0002"}
    assert DATA.startswith(written["data.txt"]) and written["data.txt"]
    assert DATA.endswith(written["data.txt.segment-0002"])


def test_verify_all_reports_the_damaged_member_alone(tmp_path: Path) -> None:
    path = _write(tmp_path, _bz2_damaged(3))
    with open_archive(path, config=SALVAGE) as reader:
        report = reader.verify_all()
    assert [member.name for member, _ in report.failures] == ["data.txt"]


@pytest.mark.parametrize("suffix", ["zz", "lzma"])
def test_a_codec_without_a_segment_search_says_so(suffix: str, tmp_path: Path) -> None:
    blob = (
        zlib.compress(DATA)
        if suffix == "zz"
        else lzma.compress(DATA, format=lzma.FORMAT_ALONE)
    )
    path = _write(tmp_path, blob, f"data.txt.{suffix}")
    seen: list[Diagnostic] = []
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        assert reader.info.cost.listing_cost is ListingCost.INDEXED
        assert len(reader.members()) == 1
    [record] = [d for d in seen if d.code is DiagnosticCode.SALVAGE_UNAVAILABLE]
    assert isinstance(record.context, SalvageUnavailableContext)
    assert record.context.reason == "no_salvage_search"


def test_the_live_ratio_counts_what_every_segment_read() -> None:
    """On a source of unknown size, the listing's decoded bytes are held to what all
    its decodes read, not to what the last one did."""
    rng = random.Random(3)
    dense = bytearray(bz2.compress(rng.randbytes(300_000), 1))
    # In the last block, so segment 2 is the 49 bytes that hold 12 MiB.
    dense[250_000:250_064] = bytes(64)
    blob = bytes(dense) + bz2.compress(bytes(12 << 20))
    config = replace(_LOW_LIVE_FLOOR, salvage=SalvageLimits())
    with open_archive(
        _unsized(blob), format=ArchiveFormat.BZ2, config=config
    ) as reader:
        report = reader.members_report()
        assert len(report.members) == 2
        with reader.open(report.members[1]) as stream:
            assert len(stream.read(1 << 20)) == 1 << 20
