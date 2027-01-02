"""A compressed TAR walked over stream segments in salvage mode (salvage step 6, PR 2 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``, design §5,
§5.1, §9 and §12).

Where a damaged bzip2 block ends the default walk of a ``.tar.bz2``, the walk moves to
the next segment: the next block that passes its CRC (PR 1's segment search). The
decoded bytes lost before it have no known size, so the TAR search in a later segment
runs at every byte offset for a header with ``ustar`` magic, and the walk realigns to
512 from a header that makes a member, for the chain it starts. Each member found there
is flagged ``MEMBER_FOUND_BY_SCAN`` with the segment it is in and an offset that counts
from the segment's first byte, and reads from that segment.

The same walk runs over a multi-block ``.tar.xz``, from the next xz block that passes its
check (PR 4's segment search), with a later segment's offset still treated as unknown.
"""

from __future__ import annotations

import bz2
import functools
import gzip
import io
import lzma
import random
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    detect_format,
    open_archive,
)
from archivey.config import AcceleratorMode, ListingLimits, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.internal.backends.tar import (
    parser as tar_parser,
    walk_stream as tar_walk_stream,
)
from archivey.internal.backends.tar.fields import BLOCKSIZE
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.internal.streams.codecs.bzip2_blocks import BLOCK_MAGIC, find_markers
from archivey.types import ContainerFormat
from tests.conftest import requires
from tests.salvage_util import SALVAGE, salvage_kwargs
from tests.tar_build import END, block as _block, data as tar_data, pax as _pax


def _text(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    words = [
        bytes(rng.choice(b"abcdefghijklmnop") for _ in range(rng.randint(2, 9)))
        for _ in range(2000)
    ]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) + b" "
    return bytes(out[:size])


@dataclass(frozen=True)
class _Tar:
    raw: bytes
    names: list[str]
    contents: dict[str, bytes]
    # Where each member's header starts in ``raw``.
    offsets: dict[str, int]


@functools.cache
def _tar(count: int = 60, seed: int = 7) -> _Tar:
    rng = random.Random(seed)
    buf = io.BytesIO()
    contents: dict[str, bytes] = {}
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for index in range(count):
            name = f"dir/file{index:03d}.txt"
            data = _text(rng.randrange(2_000, 30_000), seed * 1000 + index)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            tar.addfile(info, io.BytesIO(data))
            contents[name] = data
    raw = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        offsets = {m.name: m.offset for m in tar.getmembers()}
    return _Tar(raw, list(contents), contents, offsets)


@functools.cache
def _clean() -> bytes:
    # Level 1: 100 kB blocks, so the tar is about ten blocks.
    return bz2.compress(_tar().raw, 1)


def _block_starts(blob: bytes) -> list[int]:
    """The byte each block marker of ``blob`` starts in."""
    return [
        bit // 8
        for bit, magic, _crc in find_markers(blob, 0, 8 * len(blob))
        if magic == BLOCK_MAGIC
    ]


def _damaged(*blocks: int) -> bytes:
    """The clean ``.tar.bz2`` with 64 bytes zeroed in the middle of each block named."""
    blob = bytearray(_clean())
    starts = _block_starts(bytes(blob))
    for block in blocks:
        middle = (starts[block] + starts[block + 1]) // 2
        blob[middle : middle + 64] = bytes(64)
    return bytes(blob)


def _lost(*blocks: int) -> list[tuple[int, int]]:
    """The decoded ranges of ``_tar().raw`` the damaged blocks held: from where each
    segment's bytes end to where the next one's start, as PR 1's segment search finds
    them."""
    from tests.test_salvage_segments import _salvage

    raw = _tar().raw
    out = []
    end = 0
    for segment, data in _salvage(_damaged(*blocks)):
        start = 0 if segment is None else raw.find(data[:4096], end)
        assert start >= 0 and raw[start : start + len(data)] == data
        if segment is not None:
            out.append((end, start))
        end = start + len(data)
    assert len(out) == len(blocks)
    return out


def _readable(name: str, lost: list[tuple[int, int]]) -> bool:
    """Whether ``name``'s header and data lie outside every lost range."""
    tar = _tar()
    start = tar.offsets[name]
    end = start + BLOCKSIZE + len(tar.contents[name])
    return all(end <= lo or start >= hi for lo, hi in lost)


def _open(data: bytes, seen: list[Diagnostic] | None = None, **kwargs: Any) -> Any:
    if seen is not None:
        kwargs["on_diagnostic"] = seen.append
    return open_archive(io.BytesIO(data), **salvage_kwargs(kwargs))


def _found(seen: list[Diagnostic]) -> list[SalvageScanContext]:
    return [
        d.context
        for d in seen
        if d.code is DiagnosticCode.MEMBER_FOUND_BY_SCAN
        and isinstance(d.context, SalvageScanContext)
    ]


def _regions(seen: list[Diagnostic]) -> list[RegionSkippedContext]:
    return [
        d.context
        for d in seen
        if d.code is DiagnosticCode.ARCHIVE_REGION_SKIPPED
        and isinstance(d.context, RegionSkippedContext)
    ]


def _diagnostics(data: bytes, config: ArchiveyConfig) -> list[Diagnostic]:
    seen: list[Diagnostic] = []
    with _open(data, seen, config=config, salvage=True) as reader:
        reader.members_report()
    return seen


def _listing(data: bytes, **kwargs: Any) -> tuple[list[str], ArchiveyError | None]:
    with _open(data, **kwargs) as reader:
        report = reader.members_report()
        return [m.name for m in report.members], report.error


# ---------------------------------------------------------------------------
# The walk moves to the next segment
# ---------------------------------------------------------------------------


def test_members_past_a_damaged_block_are_listed() -> None:
    data = _damaged(3)
    lost = _lost(3)
    names, error = _listing(data, salvage=True)
    default, _ = _listing(data)
    past = [
        name
        for name in _tar().names
        if _tar().offsets[name] >= lost[0][1] and _readable(name, lost)
    ]
    assert past, "the fixture puts members after the damaged block"
    assert len(names) > len(default)
    assert set(past) <= set(names)
    assert isinstance(error, CorruptionError)


def test_a_walk_that_starts_on_the_accelerator_goes_on_in_the_next_segment(
    tmp_path: Path,
) -> None:
    """rapidgzip reads segment 1 until the damage, then the standard library takes
    over. The walk's handle kept taking its restart points for ones that skip no
    decoding, so it read segment 1 on to reach segment 2, met the damage again, and
    looped without an end."""
    pytest.importorskip("rapidgzip")
    path = tmp_path / "damaged.tar.bz2"
    path.write_bytes(_damaged(3))
    config = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON, salvage=SalvageLimits())
    with open_archive(path, config=config) as reader:
        report = reader.members_report()
        names = [m.name for m in report.members]
    expected, _ = _listing(_damaged(3), salvage=True)
    assert names == expected
    assert isinstance(report.error, CorruptionError)


def test_the_default_listing_is_a_prefix_of_the_salvage_listing() -> None:
    """Add-only (Q2): the default's members, in order, with their data, then the
    error the default ends in."""
    data = _damaged(3)
    with _open(data) as reader:
        default = reader.members_report()
        default_data = []
        for member in default.members:
            try:
                with reader.open(member) as stream:
                    default_data.append(stream.read())
            except CorruptionError:
                default_data.append(None)
    with _open(data, salvage=True) as reader:
        report = reader.members_report()
        head = report.members[: len(default.members)]
        assert [(m.name, m.size) for m in head] == [
            (m.name, m.size) for m in default.members
        ]
        for member, expected in zip(head, default_data, strict=True):
            if expected is None:
                with pytest.raises(CorruptionError), reader.open(member) as stream:
                    stream.read()
            else:
                with reader.open(member) as stream:
                    assert stream.read() == expected
    assert type(report.error) is type(default.error)
    assert str(report.error) == str(default.error)


def test_a_later_segment_member_reads_from_its_segment() -> None:
    data = _damaged(3)
    lost = _lost(3)
    tar = _tar()
    with _open(data, salvage=True, seekable_members=True) as reader:
        members = {m.name: m for m in reader.members_report().members}
        past = [
            n for n in tar.names if tar.offsets[n] >= lost[0][1] and _readable(n, lost)
        ]
        for name in past:
            with reader.open(members[name]) as stream:
                assert stream.read() == tar.contents[name], name
        # A seek inside a later segment's member reads from that segment too.
        name = past[len(past) // 2]
        with reader.open(members[name]) as stream:
            stream.seek(1000)
            assert stream.read(500) == tar.contents[name][1000:1500]


def test_found_members_name_their_segment() -> None:
    data = _damaged(3)
    lost = _lost(3)
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True) as reader:
        report = reader.members_report()
    found = _found(seen)
    assert found
    by_name = {c.member_name: c for c in found}
    first = report.members[len(_listing(data)[0])].name
    for context in found:
        assert context.segment == 2
        assert context.decoded_offset_known is False
        assert context.method == "header_search"
        assert "position" in context.unchecked
    # The offset counts from the segment's first byte, the decoded byte after the
    # last block that was lost.
    segment_start = lost[0][1]
    for name, context in by_name.items():
        assert context.offset == _tar().offsets[name] - segment_start, name
    assert first in by_name


def test_the_undecodable_bytes_are_one_region_and_the_search_one_more() -> None:
    data = _damaged(3)
    starts = _block_starts(_clean())
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True) as reader:
        reader.members_report()
    regions = _regions(seen)
    undecodable = [r for r in regions if r.reason == "undecodable"]
    assert len(undecodable) == 1
    (gap,) = undecodable
    assert gap.layer == "archive"
    assert gap.offset <= starts[4] - 1 < gap.offset + (gap.length or 0) + 1
    # The TAR search from the segment's first byte to the first header found there.
    searched = [r for r in regions if r.reason == "no_header" and r.segment == 2]
    for region in searched:
        assert region.layer == "bzip2"
        assert region.decoded_offset_known is False


def test_members_raises_the_default_error() -> None:
    data = _damaged(3)
    with _open(data) as reader, pytest.raises(CorruptionError) as default:
        reader.members()
    with _open(data, salvage=True) as reader, pytest.raises(CorruptionError) as got:
        reader.members()
    assert str(got.value) == str(default.value)


def test_two_damaged_blocks_make_three_segments() -> None:
    data = _damaged(2, 6)
    lost = _lost(2, 6)
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True) as reader:
        names = [m.name for m in reader.members_report().members]
    tar = _tar()
    third = [
        n for n in tar.names if tar.offsets[n] >= lost[1][1] and _readable(n, lost)
    ]
    assert third and set(third) <= set(names)
    segments = {c.segment for c in _found(seen)}
    assert segments == {2, 3}
    assert len([r for r in _regions(seen) if r.reason == "undecodable"]) == 2


def test_a_member_across_a_later_gap_reads_to_the_hole_and_raises() -> None:
    """Q5: a member of segment 2 whose data runs into the bytes lost before segment 3
    reads to the hole, then raises."""
    data = _damaged(2, 6)
    lost = _lost(2, 6)
    tar = _tar()
    lo, _hi = lost[1]
    across = [
        n
        for n in tar.names
        if tar.offsets[n] + BLOCKSIZE
        < lo
        < tar.offsets[n] + BLOCKSIZE + len(tar.contents[n])
        and tar.offsets[n] >= lost[0][1]
    ]
    assert across, "the fixture puts a member across the second damaged block"
    (name,) = across
    with _open(data, salvage=True) as reader:
        member = {m.name: m for m in reader.members_report().members}[name]
        got = bytearray()
        with pytest.raises(CorruptionError), reader.open(member) as stream:
            while chunk := stream.read(4096):
                got += chunk
    data_start = tar.offsets[name] + BLOCKSIZE
    assert bytes(got) == tar.contents[name][: lo - data_start]


def test_keep_partial_extracts_every_segment(tmp_path: Path) -> None:
    data = _damaged(2, 6)
    lost = _lost(2, 6)
    tar = _tar()
    dest = tmp_path / "out"
    with _open(data, salvage=True) as reader, pytest.raises(CorruptionError) as raised:
        reader.extract_all(dest, on_problem="keep_partial")
    for name in tar.names:
        if _readable(name, lost) and tar.offsets[name] >= lost[1][1]:
            assert (dest / name).read_bytes() == tar.contents[name], name
    assert any("dir/file" in note for note in raised.value.__notes__)


def test_later_segment_members_are_not_verify_failures_for_the_stream_check() -> None:
    """§9: a later segment cannot reach bzip2's combined CRC. Its members are failures
    of ``verify_all()`` only when their own read fails."""
    data = _damaged(3)
    lost = _lost(3)
    tar = _tar()
    with _open(data, salvage=True) as reader:
        report = reader.verify_all()
    failed = {member.name for member, _error in report.failures}
    later = {
        n for n in tar.names if tar.offsets[n] >= lost[0][1] and _readable(n, lost)
    }
    assert later
    assert not failed & later


def test_the_segment_search_stops_at_max_search_bytes() -> None:
    data = _damaged(3)
    seen: list[Diagnostic] = []
    config = ArchiveyConfig(salvage=SalvageLimits(max_search_bytes=1000))
    with _open(data, seen, config=config, salvage=True) as reader:
        report = reader.members_report()
    default, _ = _listing(data)
    assert [m.name for m in report.members] == default
    assert any(r.reason == "search_limit" for r in _regions(seen))


def test_the_walk_stops_where_segment_offsets_run_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Segment n starts at (n - 1) * SEGMENT_SPAN, and no offset passes 2**63 - 1: the
    # walk mounts no segment past that, and says so, not a silent end. With a span
    # of 2**62 only two segments fit.
    from archivey.internal.streams.codecs import segmented

    monkeypatch.setattr(segmented, "SEGMENT_SPAN", 1 << 62)
    data = _damaged(2, 6)
    lost = _lost(2, 6)
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True) as reader:
        names = [m.name for m in reader.members_report().members]
    tar = _tar()
    assert not [n for n in names if tar.offsets[n] >= lost[1][1]]
    assert {c.segment for c in _found(seen)} == {2}
    limits = [
        d
        for d in seen
        if isinstance(d.context, RegionSkippedContext)
        and d.context.reason == "search_limit"
    ]
    assert len(limits) == 1
    assert "segments" in limits[0].message


def test_later_segments_count_toward_max_decoded_bytes() -> None:
    """The walk's decode of later segments counts toward the listing's decoded bytes,
    as segment 1's does: a cap just past the clean stream's size stops it."""
    data = _damaged(3)
    cap = len(_tar().raw) // 2
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=cap))
    with (
        _open(data, config=config, salvage=True) as reader,
        pytest.raises(ResourceLimitError, match="max_decoded_bytes"),
    ):
        reader.members_report()
    # The default listing stops at the damage, before the cap.
    with _open(data, config=config) as reader:
        assert isinstance(reader.members_report().error, CorruptionError)


def test_a_segment_read_again_resumes_at_its_nearest_block() -> None:
    """A later segment that ended on damage keeps its seek points: the second pass's
    revisit of the gap before its damage, and a member read that comes back to it,
    resume at the nearest block, not at the segment's first byte. The listing
    decodes little more than the tar once, so a cap just past its size holds."""
    data = _damaged(1, 7)
    cap = len(_tar().raw) * 21 // 20
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=cap))
    with _open(data, config=config, salvage=True) as reader:
        report = reader.members_report()
    assert report.error is None or not isinstance(report.error, ResourceLimitError)
    assert {c.segment for c in _found(_diagnostics(data, config))} == {2, 3}


def test_an_intact_stream_lists_the_same_in_salvage_mode() -> None:
    names, error = _listing(_clean(), salvage=True)
    assert names == _tar().names
    assert error is None


@requires("archivey_package_formats")
def test_a_deb_data_tar_bz2_on_a_file_runs_segments() -> None:
    """A deb on a seekable source reads its ``data.tar.bz2`` through a seekable view
    of the member, so segments run there too (design §7, nested readers)."""
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    deb = _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar.bz2", _damaged(3)),
    )
    lost = _lost(3)
    tar = _tar()
    later = [
        n for n in tar.names if tar.offsets[n] >= lost[0][1] and _readable(n, lost)
    ]
    with open_archive(io.BytesIO(deb), config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
    assert set(later) <= set(names)


def test_a_damaged_first_block_opens_in_salvage_mode() -> None:
    """Design §10: damage in the stream's first block, the format named by
    ``format=`` (detection cannot read the tar's first header). The default open
    raises; in salvage mode segment 1 holds no header, and the walk lists the
    members of the next segment, then ends in the default's error."""
    data = _damaged(0)
    lost = _lost(0)
    tar = _tar()
    with pytest.raises(CorruptionError) as default:
        _listing(data, format=ArchiveFormat.TAR_BZ2)
    names, error = _listing(data, salvage=True, format=ArchiveFormat.TAR_BZ2)
    later = [
        n for n in tar.names if tar.offsets[n] >= lost[0][1] and _readable(n, lost)
    ]
    assert later and set(later) <= set(names)
    assert isinstance(error, CorruptionError)
    assert str(error) == str(default.value)


@pytest.mark.parametrize(
    ("name", "found"),
    [
        ("z.tar.bz2", ArchiveFormat.TAR_BZ2),
        ("z.tbz2", ArchiveFormat.TAR_BZ2),
        ("z.tar.xz", ArchiveFormat.TAR_XZ),
        # Nothing says what these hold.
        ("z.bz2", ArchiveFormat.BZ2),
        ("z.bin", ArchiveFormat.BZ2),
    ],
)
def test_a_name_gives_the_container_of_a_damaged_first_block(
    name: str, found: ArchiveFormat, tmp_path: Path
) -> None:
    """Detection cannot see the tar in a first block that does not decode. Salvage
    mode takes it from the name, as for a stream whose start is gone, so the walk
    lists the members after the damage and not one blob of tar bytes (proof P1)."""
    data = _damaged(0)
    if name.endswith(".xz"):
        # Damage deeper in the block leaves the tar's first header readable.
        blob, starts = _xz_damaged()
        at = starts[0] + 50
        data = blob[:at] + bytes(64) + blob[at + 64 :]
    path = tmp_path / name
    path.write_bytes(data)
    bare = ArchiveFormat(ContainerFormat.RAW_STREAM, found.stream)
    assert detect_format(path).format == bare
    with pytest.raises(CorruptionError), open_archive(path) as reader:
        # An xz block gives the bytes before the damage, so its open passes.
        reader.read(reader.members()[0])
    assert detect_format(path, config=SALVAGE).format == found
    with open_archive(path, config=SALVAGE) as reader:
        assert reader.format == found
        names = [m.name for m in reader.members_report().members]
    if found == bare:
        assert [n.rpartition(".")[2] for n in names[1:]] == ["segment-0002"]
    else:
        assert names == _listing(data, salvage=True, format=found)[0]
        assert len(names) > 40


def test_a_name_does_not_make_a_container_of_a_whole_first_block(
    tmp_path: Path,
) -> None:
    """The first block decodes and holds no tar header, or the file is cut inside it:
    the name is not taken for it."""
    text = bz2.compress(_text(300_000, 3), 1)
    path = tmp_path / "z.tar.bz2"
    for data in (text, text[:20_000]):
        path.write_bytes(data)
        assert detect_format(path, config=SALVAGE).format == ArchiveFormat.BZ2


def test_a_damaged_head_that_decodes_keeps_the_bare_codec(tmp_path: Path) -> None:
    """A known limit (review K4): the first block hands out wrong bytes and fails its
    check only at its end, past the bytes detection decodes. ``format=`` names the
    container."""
    from tests.test_salvage_segments_xz import _stream

    tar = _tar()
    raw = bytearray(tar.raw)
    raw[257:262] = b"wrong"
    blob, starts = _stream(bytes(raw), block=100_000)
    data = bytearray(blob)
    data[starts[1][0] - 1] ^= 0xFF
    path = tmp_path / "z.tar.xz"
    path.write_bytes(data)
    assert detect_format(path, config=SALVAGE).format == ArchiveFormat.XZ
    names, _error = _listing(bytes(data), salvage=True, format=ArchiveFormat.TAR_XZ)
    assert tar.names[-1] in names


def _header_damaged_tar() -> tuple[bytes, str]:
    """The fixture's tar with one member header in what becomes segment 2 damaged
    (its checksum fails), compressed, then block 3 damaged: the member's name."""
    tar = _tar()
    lost = _lost(3)
    name = next(n for n in tar.names if tar.offsets[n] >= lost[0][1] + 100_000)
    raw = bytearray(tar.raw)
    raw[tar.offsets[name] + 10] ^= 0x41
    blob = bytearray(bz2.compress(bytes(raw), 1))
    starts = _block_starts(bytes(blob))
    middle = (starts[3] + starts[4]) // 2
    blob[middle : middle + 64] = bytes(64)
    return bytes(blob), name


def test_a_damaged_header_in_a_later_segment_is_searched_past() -> None:
    """Inside a later segment the walk meets TAR damage as on main: the search from
    there finds the next member."""
    data, damaged = _header_damaged_tar()
    tar = _tar()
    names, _error = _listing(data, salvage=True)
    after = tar.names[tar.names.index(damaged) + 1 :]
    assert damaged not in names
    assert set(after) <= set(names)


def _pax_tar() -> tuple[bytes, dict[str, bytes]]:
    """A PAX tar whose members have names longer than the 100-byte field, so each
    has an ``x`` header before it, compressed with block 3 damaged."""
    rng = random.Random(3)
    buf = io.BytesIO()
    contents: dict[str, bytes] = {}
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for index in range(60):
            name = f"{'deep/' * 25}file{index:03d}.txt"
            data = _text(rng.randrange(2_000, 30_000), index)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            tar.addfile(info, io.BytesIO(data))
            contents[name] = data
    blob = bytearray(bz2.compress(buf.getvalue(), 1))
    starts = _block_starts(bytes(blob))
    middle = (starts[3] + starts[4]) // 2
    blob[middle : middle + 64] = bytes(64)
    return bytes(blob), contents


def test_extended_headers_after_a_gap_apply_to_their_member_only() -> None:
    """Design §5, extended headers across a gap: an ``x`` header found in a later
    segment applies to the member after it, which gets its full name; a member whose
    ``x`` header was lost is listed by its own header, with ``"name"`` unchecked."""
    data, contents = _pax_tar()
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True) as reader:
        members = reader.members_report().members
    found = {c.member_name: c for c in _found(seen)}
    assert found
    full = [name for name in found if name in contents]
    assert full, "members after the first found one keep their PAX names"
    for name, context in found.items():
        if name not in contents:
            assert "name" in context.unchecked, name
    by_name = {m.name: m for m in members}
    with _open(data, salvage=True) as reader:
        listed = {m.name: m for m in reader.members_report().members}
        for name in full:
            with reader.open(listed[name]) as stream:
                assert stream.read() == contents[name]
    assert set(full) <= set(by_name)


def _tar_with_inner_tar() -> tuple[bytes, list[str]]:
    """A ``.tar.bz2`` whose first member holds an uncompressed tar at an offset that
    is not a multiple of 512, followed by 20 more members, with its first bzip2
    block damaged: segment 2 starts inside the first member, before the inner tar.
    Returns the blob and the names of the members after the first."""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for index in range(3):
            data = _text(3000, 50 + index)
            info = tarfile.TarInfo(f"inner{index}.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    head = _text(130_037, 60)
    payload = head + inner.getvalue() + _text(180_000 - 130_037, 61)
    outer = io.BytesIO()
    after = [f"after{index:02d}.txt" for index in range(20)]
    with tarfile.open(fileobj=outer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo("A")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
        for index, name in enumerate(after):
            data = _text(4000, 70 + index)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    blob = bytearray(bz2.compress(outer.getvalue(), 1))
    starts = _block_starts(bytes(blob))
    middle = (starts[0] + starts[1]) // 2
    blob[middle : middle + 64] = bytes(64)
    return bytes(blob), after


def test_a_tar_inside_a_member_does_not_hide_the_members_after_it() -> None:
    # The inner tar's headers are found first and make members, at a phase that is
    # not the outer tar's. That phase holds only for their chain: the search after
    # it runs at every byte again and finds the outer members.
    data, after = _tar_with_inner_tar()
    names, _error = _listing(data, salvage=True, format=ArchiveFormat.TAR_BZ2)
    assert set(after) <= set(names)


def test_the_unaligned_search_finds_a_header_with_magic_at_any_byte() -> None:
    from archivey.internal.backends.tar.search import (
        tar_header_search,
        tar_unaligned_header_search,
    )

    info = tarfile.TarInfo("a.txt")
    info.size = 3
    ustar = info.tobuf(format=tarfile.USTAR_FORMAT)
    # The same header with no magic and its checksum made again: a valid v7 header.
    v7 = bytearray(ustar[:257] + bytes(8) + ustar[265:])
    v7[148:156] = b" " * 8
    v7[148:156] = b"%06o\0 " % sum(v7)
    v7 = bytes(v7)
    assert tar_header_search().find_header(v7 + bytes(512), 0, 1024) == 0
    find = tar_unaligned_header_search().find_header
    window = b"x" * 37 + ustar + b"y" * 600
    assert find(window, 0, len(window)) == 37
    assert find(window, 38, len(window)) is None
    # No magic, nothing to anchor on: a v7 header is not taken.
    window = b"x" * 37 + v7 + b"y" * 600
    assert find(window, 0, len(window)) is None


# -- what each segment costs (review K1) ---------------------------------------------


def _many_segments(count: int) -> bytes:
    """A ``.tar.bz2`` of ``count`` + 1 segments: one member in the first bzip2 stream,
    then ``count`` times a tiny good stream after a damaged one. Each segment is a few
    hundred bytes of input, and its own damage ends it."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo("a.txt")
        info.size = 100
        tar.addfile(info, io.BytesIO(b"x" * 100))
    first = bz2.compress(buf.getvalue()[:1024], 1)
    good = bz2.compress(b"hello world " * 3, 1)
    bad = bytearray(bz2.compress(random.Random(1).randbytes(48), 1))
    bad[len(bad) // 2] ^= 0xFF
    return first + bytes(bad) + (good + bytes(bad)) * count


def _segment_walk_cost(
    count: int, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int, int]:
    """The segments the walk mounted, the input bytes its marker scans covered, and
    the traced memory the open reader holds after the walk, over
    ``_many_segments(count)``."""
    import gc
    import tracemalloc

    from archivey.internal.streams.codecs import bzip2_blocks, segments

    scanned = 0
    real = bzip2_blocks.find_markers

    def counting(data: Any, first_bit: int, end_bit: int) -> Any:
        nonlocal scanned
        scanned += max(0, min(len(data), -(-end_bit // 8)) - first_bit // 8)
        return real(data, first_bit, end_bit)

    monkeypatch.setattr(bzip2_blocks, "find_markers", counting)
    monkeypatch.setattr(segments, "find_markers", counting)
    seen: list[Diagnostic] = []
    blob = _many_segments(count)
    tracemalloc.start()
    try:
        with _open(blob, seen, salvage=True, format=ArchiveFormat.TAR_BZ2) as archive:
            archive.members_report()
            gc.collect()
            held = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    mounted = max(
        (
            d.context.segment
            for d in seen
            if isinstance(d.context, RegionSkippedContext)
            and d.context.segment is not None
        ),
        default=1,
    )
    assert mounted == count + 1
    return mounted, scanned, held


def test_segment_scans_grow_with_the_input(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each segment's decode and each search for the next segment scan for markers in
    # about as much input as they get through, not in all the input after them: three
    # times the segments, about three times the scanning.
    _, small, _ = _segment_walk_cost(60, monkeypatch)
    _, large, _ = _segment_walk_cost(180, monkeypatch)
    assert large < 4 * small


def test_a_failed_segment_keeps_little_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    # A segment that ended on damage gives back its decoder and buffers: what the
    # reader holds grows by what its open stream keeps (about 23 kB on 3.11, about
    # twice that on free-threaded 3.13), not by a live decoder's 100 kB and more.
    _, _, small = _segment_walk_cost(60, monkeypatch)
    _, _, large = _segment_walk_cost(180, monkeypatch)
    assert large - small < 120 * 64 * 1024


def test_the_clean_end_span_takes_a_member_at_any_phase() -> None:
    """``clean_end_span`` holds every offset from the first zero byte, at whatever
    phase: a member ending where the zeros start, in a later segment whose phase a
    search has forgotten, is confirmed by the clean end."""
    from archivey.internal.backends.tar.parser import TarWalker
    from archivey.internal.backends.tar.walk_stream import SearchSpace
    from archivey.internal.backends.tar.window import Window

    data = b"x" * 1000 + bytes(3000)
    walker = TarWalker(io.BytesIO(data), seekable=True)
    walker.io.spaces = lambda offset: SearchSpace(0, 2, None, known=False)
    window = Window(io.BytesIO(data), 0, head=b"", seekable=True)
    window.peek(0, len(data) + 1)
    walker.io.win = window
    span = walker.clean_end_span()
    assert span is not None
    assert span[0] <= 1000 <= span[1]


def test_mounted_segments_count_toward_max_metadata_bytes() -> None:
    # What each later segment's open stream keeps is charged to max_metadata_bytes,
    # so a file of many tiny segments stops at the cap, not at memory.
    data = _many_segments(100)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=1 << 20))
    with (
        _open(
            data, config=config, salvage=True, format=ArchiveFormat.TAR_BZ2
        ) as reader,
        pytest.raises(ResourceLimitError, match="stream segments"),
    ):
        reader.members_report()


# -- a chain stays in its segment (proof pass P1) -------------------------------------


def _header(name: str, size: int, fmt: int = tarfile.GNU_FORMAT) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 1_700_000_000
    return info.tobuf(format=fmt)


def _padded(data: bytes) -> bytes:
    return data + bytes(-len(data) % BLOCKSIZE)


@functools.cache
def _offset_jump_tar() -> bytes:
    """A ``.tar.bz2`` whose second bzip2 block is damaged. Segment 1 holds ``a.txt``
    and ``m.bin``, whose base-256 size puts its data end at segment 2's offset space
    (``2**48 + 8192``). Segment 2 holds ``h.txt`` (at its offset 3001, so the
    unaligned search finds it) and ``after.txt``. The data of ``h.txt`` holds an
    ``evil.txt`` header at segment 2's offset 8192, then two zero blocks."""
    from archivey.internal.streams.codecs.segmented import SEGMENT_SPAN
    from tests.test_salvage_segments import _salvage

    jump = 8192
    a = _text(1000, 1)
    prefix = bytearray(_header("a.txt", len(a)) + _padded(a))
    data_at = len(prefix) + BLOCKSIZE
    prefix += _header("m.bin", SEGMENT_SPAN + jump - data_at)
    filler = _text(400_000, 2)
    assert b"ustar" not in filler

    def compressed(raw: bytes) -> bytes:
        blob = bytearray(bz2.compress(raw, 1))
        starts = _block_starts(bytes(blob))
        middle = (starts[1] + starts[2]) // 2
        blob[middle : middle + 64] = bytes(64)
        return bytes(blob)

    # Where segment 2 starts in the decoded bytes: blocks fill from the front, so
    # the bytes before it decide it.
    raw = bytes(prefix) + filler
    segment2 = _salvage(compressed(raw))[1][1]
    start = raw.find(segment2[:4096])
    assert start > len(prefix)
    h_at = start + 3001
    evil = _text(100, 3)
    inner = _header("evil.txt", len(evil)) + _padded(evil) + bytes(2 * BLOCKSIZE)
    h_data = _text(start + jump - (h_at + BLOCKSIZE), 4) + inner + _text(3000, 5)
    after = _text(2000, 6)
    raw = (
        raw[:h_at]
        + _header("h.txt", len(h_data))
        + _padded(h_data)
        + _header("after.txt", len(after))
        + _padded(after)
        + bytes(2 * BLOCKSIZE)
        + _text(150_000, 7)
    )
    assert raw[start + jump : start + jump + 8] == b"evil.txt"
    return compressed(raw)


def test_a_walk_started_over_lists_what_the_first_walk_listed() -> None:
    # A walk started over after an interrupt finds segment 2 mounted already.
    # m.bin's data end is in segment 2's offsets: the chain must still end where
    # segment 1 ends, as it did when segment 2 was not mounted yet.
    data = _offset_jump_tar()
    first = _listing(data, salvage=True, format=ArchiveFormat.TAR_BZ2)
    assert first[0] == ["a.txt", "m.bin", "h.txt", "after.txt"]
    assert isinstance(first[1], CorruptionError)
    raised: list[Diagnostic] = []

    def stop_once(diagnostic: Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_FOUND_BY_SCAN and not raised:
            raised.append(diagnostic)
            raise KeyboardInterrupt

    with _open(
        data, on_diagnostic=stop_once, salvage=True, format=ArchiveFormat.TAR_BZ2
    ) as reader:
        with pytest.raises(KeyboardInterrupt):
            reader.members_report()
        report = reader.members_report()
    assert [m.name for m in report.members] == first[0]
    assert type(report.error) is type(first[1])


# -- cold review round 1 (C1, C2, C3) ------------------------------------------------


def test_closing_the_reader_closes_every_segment_stream() -> None:
    reader = _open(_damaged(3), salvage=True, format=ArchiveFormat.TAR_BZ2)
    with reader:
        reader.members_report()
        segments = reader._segments
        assert segments is not None and segments.count >= 2
        later = list(segments._streams[1:])
    assert segments.closed
    assert all(stream.closed for stream in later)


def _listing_started_over(
    data: bytes, times: int = 1, **kwargs: Any
) -> tuple[list[str], ArchiveyError | None]:
    """The listing of a walk started over ``times`` times: each time an interrupt
    (``KeyboardInterrupt`` from a callback) came at the first ``MEMBER_FOUND_BY_SCAN``
    and discarded the walk. A caller's stop would hold instead (``caller_stop``)."""
    raised: list[Diagnostic] = []

    def stop(diagnostic: Diagnostic) -> None:
        if (
            diagnostic.code is DiagnosticCode.MEMBER_FOUND_BY_SCAN
            and len(raised) < times
        ):
            raised.append(diagnostic)
            raise KeyboardInterrupt

    with _open(data, on_diagnostic=stop, **kwargs) as reader:
        for _ in range(times):
            with pytest.raises(KeyboardInterrupt):
                reader.members_report()
        report = reader.members_report()
    return [m.name for m in report.members], report.error


def test_a_walk_started_over_pays_for_its_segments_again() -> None:
    # The first walk found and mounted later segments. A walk started over searches
    # and charges from zero, so it must find them again, under the same limits, and
    # stop where a fresh walk stops.
    config = ArchiveyConfig(salvage=SalvageLimits(max_search_bytes=140_000))
    kwargs: dict[str, Any] = {
        "config": config,
        "salvage": True,
        "format": ArchiveFormat.TAR_BZ2,
    }
    data = _damaged(2, 6)
    fresh = _listing(data, **kwargs)
    again = _listing_started_over(data, **kwargs)
    assert again[0] == fresh[0]
    assert type(again[1]) is type(fresh[1])


def test_walks_started_over_keep_one_charge_per_segment() -> None:
    # Each walk started over mounts the later segments again, in place of the
    # streams it closed: what they keep is charged once, not once per walk.
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=140_000))
    kwargs: dict[str, Any] = {
        "config": config,
        "salvage": True,
        "format": ArchiveFormat.TAR_BZ2,
    }
    data = _damaged(2, 6)
    fresh = _listing(data, **kwargs)
    again = _listing_started_over(data, times=3, **kwargs)
    assert again[0] == fresh[0]
    assert type(again[1]) is type(fresh[1])


def _oversized_header_tar() -> bytes:
    """The fixture tar with ``dir/file025.txt``'s header declaring 500,000 bytes, more
    than the segment holds after it, compressed at level 1 with blocks 2 and 6
    damaged."""
    tar = _tar()
    raw = bytearray(tar.raw)
    at = tar.offsets["dir/file025.txt"]
    header = bytearray(raw[at : at + BLOCKSIZE])
    header[124:136] = b"%011o\0" % 500_000
    header[148:156] = b" " * 8
    header[148:156] = b"%06o\0 " % sum(header)
    raw[at : at + BLOCKSIZE] = header
    blob = bytearray(bz2.compress(bytes(raw), 1))
    starts = _block_starts(bytes(blob))
    for block in (2, 6):
        middle = (starts[block] + starts[block + 1]) // 2
        blob[middle : middle + 64] = bytes(64)
    return bytes(blob)


def test_a_search_that_meets_codec_damage_searches_the_bytes_before_it() -> None:
    # file025's size points past the bytes its segment holds, so the walk reads
    # into the next damage and falls back to a search from the block after its
    # header. The window holds the intact members after it already: the search
    # must examine them, though the read that asks for more meets the damage.
    names, _error = _listing(
        _oversized_header_tar(), salvage=True, format=ArchiveFormat.TAR_BZ2
    )
    lost = _lost(2, 6)
    expected = [
        f"dir/file{index:03d}.txt"
        for index in range(26, 46)
        if _readable(f"dir/file{index:03d}.txt", lost)
    ]
    assert expected
    assert set(expected) <= set(names)


# -- cold review round 2 (C1 again, C4) -----------------------------------------------


class _DamagedAfter(io.RawIOBase):
    """``data``, then codec damage. A read fills its whole count, as the walk's
    buffered view over a codec stream does, so one that reaches the damage
    raises and returns nothing."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        assert whence == 0
        self._pos = offset
        return offset

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if self._pos + size > len(self._data):
            raise CorruptionError("damaged block")
        out = self._data[self._pos : self._pos + size]
        self._pos += len(out)
        return out


def test_a_segment_read_keeps_the_steps_before_codec_damage() -> None:
    # The walker reads a long request in steps: a step that meets the damage must
    # not drop the full steps read before it.
    from archivey.internal.backends.tar.parser import TarWalker
    from archivey.internal.backends.tar.walk_stream import READ_STEP, SearchSpace

    data = _text(READ_STEP + 1000, 93)
    walker = TarWalker(_DamagedAfter(data), seekable=True)  # type: ignore[arg-type]
    walker.io.spaces = lambda offset: SearchSpace(end=1 << 48)
    walker.io.window()
    out = walker.io.salvage_read(0, 3 * READ_STEP)
    assert len(out) >= READ_STEP and data.startswith(out)
    assert isinstance(walker.io.take_search_damage(), CorruptionError)


@functools.cache
def _large_pax_header_tar() -> bytes:
    """The fixture's members after one with two PAX headers in a row: the first
    holds a 50,000-byte comment, which the second replaces, so the walk keeps it
    only while it reads the member's headers. Compressed at level 1 with blocks 2
    and 6 damaged."""
    tar = _tar()
    buf = io.BytesIO()
    record = b" comment=" + b"c" * 50_000 + b"\n"
    length = len(record) + 5
    record = b"%d" % (length + len(str(length)) - 5) + record
    assert len(record) == int(record.split(b" ")[0])
    extended = tarfile.TarInfo("PaxHeader/first.txt")
    extended.type = tarfile.XHDTYPE
    extended.size = len(record)
    buf.write(extended.tobuf(format=tarfile.USTAR_FORMAT))
    buf.write(record + bytes(-len(record) % BLOCKSIZE))
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as out:
        info = tarfile.TarInfo("first.txt")
        info.pax_headers = {"comment": "short"}
        info.size = 10
        out.addfile(info, io.BytesIO(b"0123456789"))
        for name in tar.names:
            info = tarfile.TarInfo(name)
            info.size = len(tar.contents[name])
            info.mtime = 1_700_000_000
            out.addfile(info, io.BytesIO(tar.contents[name]))
    blob = bytearray(bz2.compress(buf.getvalue(), 1))
    starts = _block_starts(bytes(blob))
    for block in (2, 6):
        middle = (starts[block] + starts[block + 1]) // 2
        blob[middle : middle + 64] = bytes(64)
    return bytes(blob)


def test_a_walk_started_over_does_not_count_the_streams_it_closed() -> None:
    # Before the first gap, a walk started over reads a large header while no
    # later segment is mounted: the closed streams must not count against it.
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=70_000))
    kwargs: dict[str, Any] = {
        "config": config,
        "salvage": True,
        "format": ArchiveFormat.TAR_BZ2,
    }
    data = _large_pax_header_tar()
    fresh = _listing(data, **kwargs)
    assert "first.txt" in fresh[0]
    again = _listing_started_over(data, **kwargs)
    assert again[0] == fresh[0]
    assert type(again[1]) is type(fresh[1])


# -- the walk over xz segments ---------------------------------------------------------


def _xz_damaged(*blocks: int, block: int = 100_000) -> tuple[bytes, list[int]]:
    """The fixture tar as a multi-block xz stream (blocks of ``block`` decoded bytes),
    with 64 bytes zeroed in the middle of each block named; and each block's decoded
    start."""
    from tests.test_salvage_segments_xz import _stream

    blob, starts = _stream(_tar().raw, block=block)
    out = bytearray(blob)
    for index in blocks:
        middle = (starts[index][0] + starts[index + 1][0]) // 2
        out[middle : middle + 64] = bytes(64)
    return bytes(out), [decoded for _, decoded in starts]


def test_members_past_a_damaged_xz_block_are_listed() -> None:
    data, starts = _xz_damaged(3)
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        report = reader.members_report()
    names = [m.name for m in report.members]
    assert isinstance(report.error, CorruptionError)
    tar = _tar()
    lost = [(starts[3], starts[4])]
    expected = [n for n in tar.names if _readable(n, lost)]
    assert set(expected) <= set(names)
    later = [n for n in names if tar.offsets[n] > starts[4]]
    assert later
    # Each member past the damage is flagged as found by the search, in segment 2,
    # at its decoded offset: the stream's index gives the segment's start
    # (tests/test_tar_salvage_known_offsets.py).
    found = {c.member_name: c for c in _found(seen)}
    for name in later:
        assert found[name].segment == 2
        assert found[name].decoded_offset_known is True
        assert found[name].offset == tar.offsets[name]


def test_a_default_tar_xz_listing_does_not_locate_the_failed_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the salvage walk asks where the failed xz block starts: the default
    # listing's redecode must not decode the candidate blocks alone to find it.
    from archivey.internal.streams.codecs.xz_decoder import FailedUnit, XzDecoder

    settled: list[FailedUnit] = []
    original = XzDecoder._settle

    def counting(self: XzDecoder, unit: FailedUnit) -> FailedUnit:
        settled.append(unit)
        return original(self, unit)

    monkeypatch.setattr(XzDecoder, "_settle", counting)
    data, _ = _xz_damaged(3)
    with _open(data, format=ArchiveFormat.TAR_XZ) as reader:
        report = reader.members_report()
    assert isinstance(report.error, CorruptionError)
    names = [m.name for m in report.members]
    assert names == _tar().names[: len(names)]
    assert names
    assert settled == []


def test_a_later_xz_segment_member_reads_from_its_segment() -> None:
    data, starts = _xz_damaged(3)
    tar = _tar()
    later = next(
        n
        for n in tar.names
        if tar.offsets[n] > starts[4] and _readable(n, [(starts[3], starts[4])])
    )
    with _open(data, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        reader.members_report()
        assert reader.read(later) == tar.contents[later]


def test_an_intact_tar_xz_lists_the_same_in_salvage_mode() -> None:
    data, _starts = _xz_damaged()
    plain = _listing(data, format=ArchiveFormat.TAR_XZ)
    salvaged = _listing(data, salvage=True, format=ArchiveFormat.TAR_XZ)
    assert plain == salvaged == (_tar().names, None)


def test_the_walk_crosses_every_damaged_xz_block() -> None:
    # Small blocks, every other one damaged: where the stream decodes the damaged
    # block again to hand back the bytes before the error, the decoder it ends with
    # is not the one that raised. The failed block must still be known, or the walk
    # stops there with no record of why.
    from tests.test_salvage_segments_xz import _stream

    rng = random.Random(11)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for index in range(800):
            data = bytes(rng.getrandbits(8) for _ in range(3000))
            info = tarfile.TarInfo(f"m{index:03d}.bin")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    blob, starts = _stream(buf.getvalue(), block=7000)
    out = bytearray(blob)
    for index in range(1, len(starts) - 1, 2):
        middle = (starts[index][0] + starts[index + 1][0]) // 2
        out[middle : middle + 16] = bytes(16)
    seen: list[Diagnostic] = []
    with _open(bytes(out), seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        names = [m.name for m in reader.members_report().members]
    assert names[-1] == "m799.bin"
    assert not any(r.reason == "search_limit" for r in _regions(seen))
    assert len(names) == 577


# -- members stored in a found member at another phase ---------------------------------


def _small_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # In the module that reads each name while it runs, not the one that defines it.
    monkeypatch.setattr(tar_walk_stream, "FORWARD_HOLD", 4096)
    monkeypatch.setattr(tar_parser, "WINDOW_SIZE", 2048)
    monkeypatch.setattr(tar_parser, "SCAN_STEP", 2048)


def _last_stream(last: bytes) -> bytes:
    """A ``.tar.bz2`` whose second stream is damaged, and ``last`` in its third, where
    no header's phase is known."""
    noise = random.Random(1)
    first = bz2.compress(_block(b"a", size=100_000) + noise.randbytes(3000))
    damaged = bytearray(bz2.compress(noise.randbytes(200)))
    for at in range(30, 40):
        damaged[at] ^= 0x55
    return first + bytes(damaged) + bz2.compress(last)


def _salvaged(raw: bytes) -> list[str]:
    names, _error = _listing(raw, salvage=True, format=ArchiveFormat.TAR_BZ2)
    return names


@pytest.mark.parametrize("shift", [0, 1, 7, 511])
def test_the_look_over_a_claim_checks_every_byte_offset(
    shift: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``liar`` claims more than there is, so the second pass searches its data and
    finds ``vbig``. The look over ``vbig``'s claim passes the headers of a tar stored
    in it, at any offset from ``vbig``'s own header: they are listed."""
    _small_window(monkeypatch)
    noise = random.Random(1)
    body = bytearray(noise.randbytes(200_192))
    body[3072 + shift : 4096 + shift] = _block(b"inner") + _block(b"inner2")
    last = noise.randbytes(77) + _block(b"liar", size=2_000_000)
    last += _block(b"vbig", size=200_000) + bytes(body) + noise.randbytes(400_000)
    assert sorted(_salvaged(_last_stream(last))) == [
        "a",
        "inner",
        "inner2",
        "liar",
        "vbig",
    ]


@pytest.mark.parametrize("shift", [0, 1, 7, 511])
def test_the_look_over_a_claim_in_a_gzip_tar_checks_every_byte_offset(
    shift: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As above in a gzip stream's first segment: DEFLATE damage may shift the bytes
    after it, so the searches there run at every byte offset too."""
    _small_window(monkeypatch)
    noise = random.Random(1)
    body = bytearray(noise.randbytes(200_192))
    body[3072 + shift : 4096 + shift] = _block(b"inner") + _block(b"inner2")
    raw = _block(b"a") + noise.randbytes(BLOCKSIZE) + _block(b"liar", size=2_000_000)
    raw += _block(b"vbig", size=200_000) + bytes(body) + noise.randbytes(400_000)
    names, _error = _listing(
        gzip.compress(raw, 1), salvage=True, format=ArchiveFormat.TAR_GZ
    )
    assert sorted(names) == ["a", "inner", "inner2", "liar", "vbig"]


def test_a_header_across_the_edge_of_a_gap_is_found_at_every_byte_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Around the edge between what the two passes search in ``liar``'s data, a stored
    header is found at any byte offset."""
    _small_window(monkeypatch)
    noise = random.Random(1)
    prefix = noise.randbytes(77) + _block(b"liar", size=2_000_000)
    body = noise.randbytes(20_000)
    # The first pass keeps the last 4096 bytes.
    edge = len(body) - 4096
    for at in range(edge - 600, edge + 100, 23):
        stored = bytearray(body)
        stored[at : at + BLOCKSIZE] = _block(b"inner")
        names = _salvaged(_last_stream(prefix + bytes(stored)))
        assert names == ["a", "liar", "inner"], at - edge


# -- codec damage inside a sparse map --------------------------------------------------


def _damaged_sparse_map() -> bytes:
    """A TAR with a PAX 1.0 sparse map over several bzip2 blocks, and members after
    it, with one block that lies wholly inside the map damaged."""
    rng = random.Random(82)
    count = 30_000
    offsets = sorted(rng.sample(range(10**9), count))
    sparse_map = _padded(b"%d\n" % count + b"".join(b"%d\n1\n" % at for at in offsets))
    assert len(sparse_map) > 250_000
    records = {
        "GNU.sparse.major": "1",
        "GNU.sparse.minor": "0",
        "GNU.sparse.name": "sparse",
        "GNU.sparse.realsize": str(10**9),
    }
    raw = (
        _block(b"first")
        + _pax(records)
        + _block(b"m", size=len(sparse_map) + count)
        + sparse_map
        + _padded(b"x" * count)
        + _block(b"after", size=150_000)
        + _padded(rng.randbytes(150_000))
        + _block(b"last")
        + END
    )
    packed = bytearray(bz2.compress(raw, 1))  # 100 kB blocks
    packed[len(bz2.compress(raw[:150_000], 1))] ^= 0xFF
    return bytes(packed)


@pytest.mark.parametrize("streaming", [False, True])
def test_codec_damage_in_a_sparse_map_is_the_codecs_error(streaming: bool) -> None:
    """The bytes before the damage are a short block, which read as a cut archive."""
    with (
        open_archive(io.BytesIO(_damaged_sparse_map()), streaming=streaming) as archive,
        pytest.raises(CorruptionError) as caught,
    ):
        for _member in archive.stream_members():
            pass
    assert not isinstance(caught.value, TruncatedError)


def test_the_walk_goes_on_past_codec_damage_in_a_sparse_map() -> None:
    names = _salvaged(_damaged_sparse_map())
    assert (names[0], names[-1]) == ("first", "last")


class _FailsAt(io.BytesIO):
    """A source whose read number ``fail_at`` raises ``error``; later reads work."""

    def __init__(self, raw: bytes, fail_at: int, error: BaseException) -> None:
        super().__init__(raw)
        self.reads = 0
        self._fail_at = fail_at
        self._error = error

    def _count(self) -> None:
        self.reads += 1
        if self.reads == self._fail_at:
            raise self._error

    def read(self, size: int | None = -1, /) -> bytes:
        self._count()
        return super().read(size)

    def readinto(self, buffer: bytearray | memoryview, /) -> int:  # type: ignore[override]
        self._count()
        return super().readinto(buffer)


@pytest.mark.parametrize("error", [OSError("once"), KeyboardInterrupt()], ids=repr)
def test_a_retried_tar_xz_listing_gives_the_members_past_the_damage(
    error: BaseException,
) -> None:
    """A source read that fails, or Ctrl-C, while the listing works out which block is
    damaged does not settle the answer: the listing made again finds the members after
    the damage, with the same records as an undisturbed one."""
    noise = random.Random(1)
    parts = [
        bytearray(
            lzma.compress(
                _block(b"q%d" % i, size=1000)
                + tar_data(noise.randbytes(1000))
                + (END if i == 3 else b"")
            )
        )
        for i in range(4)
    ]
    parts[1][len(parts[1]) // 2] ^= 0xFF
    raw = b"".join(parts)

    def listing(fail_at: int) -> tuple[bool, list[str], list[str], int]:
        source = _FailsAt(raw, fail_at, error)
        interrupted = False
        with open_archive(
            source, config=SALVAGE, format=ArchiveFormat.TAR_XZ
        ) as reader:
            opened = source.reads
            try:
                report = reader.members_report()
            except type(error):
                interrupted = True
                report = reader.members_report()
            names = [member.name for member in report.members]
            codes = [d.code.name for d in reader.diagnostics.retained]
        return interrupted, names, codes, opened

    _, names, codes, opened = listing(0)
    if names != [f"q{i}" for i in range(4)]:
        pytest.fail(f"an undisturbed salvage listing should give all four: {names}")
    # Each read of the listing in turn, until the listing makes no such read.
    fail_at = opened + 1
    wrong = {}
    while (result := listing(fail_at))[0]:
        if result[1:3] != (names, codes):
            wrong[fail_at] = result[1:3]
        fail_at += 1
    assert fail_at > opened + 1
    assert not wrong
