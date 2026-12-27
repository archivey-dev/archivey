"""Hinted decoded offsets (design §4 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``):
the sizes BGZF, mgzip, lzip, zstd and LZ4 units store say where the next stream segment
starts in the decoded stream, but no check covers them. The offset is known only once
the headers of the archive inside bear it out.
"""

from __future__ import annotations

import io
import random
import struct
import tarfile
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from archivey import ArchiveFormat, open_archive
from archivey.config import ListingLimits, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import CorruptionError, ResourceLimitError
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.streams.codecs.segmented import SegmentedStream
from archivey.internal.streams.codecs.segments import SegmentCodec
from archivey.types import ContainerFormat, StreamFormat
from tests.ar_samples import archive_with_offsets as _ar
from tests.conftest import requires, requires_for, requires_zstd
from tests.cpio_samples import archive_with_offsets as _cpio
from tests.salvage_util import SALVAGE, salvage_kwargs
from tests.streams_util import (
    make_bgzf_block,
    make_lzip_member,
    make_mgzip_member,
    seekable_zstd_table,
)
from tests.test_salvage_segments_whole_unit import (
    LZ4,
    LZIP,
    ZSTD,
    _lz4,
    _search,
    _zstd,
)
from tests.test_tar_salvage_known_offsets import _spanning
from tests.test_tar_salvage_segments import _found

PART = 60_000
SKIPPABLE = b"\x50\x2a\x4d\x18\x05\x00\x00\x00hello"

_LZ4_FORMAT = StreamFormat("lz4")
_CPIO = ContainerFormat("cpio")
_AR = ContainerFormat("ar")

_BGZF = (StreamFormat.GZIP, make_bgzf_block)
_MGZIP = (StreamFormat.GZIP, lambda part: make_mgzip_member(part, name=b"x"))
_LZIP = (StreamFormat.LZIP, make_lzip_member)
_ZSTD = (StreamFormat.ZSTD, _zstd)
_ZSTD_SKIP = (StreamFormat.ZSTD, lambda part: _zstd(part) + SKIPPABLE)
_LZ4 = (_LZ4_FORMAT, lambda part: _lz4(part, store_size=True))
_LZ4_BLOCKS = (
    _LZ4_FORMAT,
    lambda part: (
        _lz4(part, store_size=True, block_checksum=True, content_checksum=False)
        + SKIPPABLE
    ),
)

KINDS = pytest.mark.parametrize(
    ("stream", "make"),
    [
        pytest.param(*_BGZF, id="bgzf"),
        pytest.param(*_MGZIP, id="mgzip"),
        pytest.param(*_LZIP, id="lzip"),
        pytest.param(*_ZSTD, id="zstd", marks=requires_zstd()),
        pytest.param(*_ZSTD_SKIP, id="zstd-skippable", marks=requires_zstd()),
        pytest.param(*_LZ4, id="lz4", marks=requires("lz4")),
        pytest.param(*_LZ4_BLOCKS, id="lz4-checksums", marks=requires("lz4")),
    ],
)
Make = Callable[[bytes], bytes]


def _units(raw: bytes, make: Make) -> list[bytearray]:
    return [bytearray(make(raw[at : at + PART])) for at in range(0, len(raw), PART)]


def _damage(unit: bytearray) -> None:
    """Break the data in the middle, and none of the sizes at either end."""
    middle = len(unit) // 2
    unit[middle : middle + 64] = bytes(b ^ 0x5A for b in unit[middle : middle + 64])


def _list(
    blob: bytes, container: ContainerFormat, stream: StreamFormat, *, read: bool = True
) -> tuple[list[str], dict[str, SalvageScanContext]]:
    seen: list[Diagnostic] = []
    with open_archive(
        io.BytesIO(blob),
        format=ArchiveFormat(container, stream),
        on_diagnostic=seen.append,
        **salvage_kwargs({"salvage": True}),
    ) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        for member in report.members:
            if member.name.startswith("tail") and read:
                reader.read(member)
    return [m.name for m in report.members], {c.member_name: c for c in _found(seen)}


@KINDS
@pytest.mark.parametrize("gone", [(2,), (2, 3)])
def test_the_header_past_the_gap_confirms_the_hint(
    stream: StreamFormat, make: Make, gone: tuple[int, ...]
) -> None:
    """Units 2 and 3 lie inside ``big.bin``'s data. The walk goes on at the header
    after it, at its offset in the decoded stream, and searches nothing."""
    raw, offsets, _ = _spanning()
    units = _units(raw, make)
    for index in gone:
        _damage(units[index])
    names, scan = _list(b"".join(units), ContainerFormat.TAR, stream)
    tail = [f"tail{i:02d}.bin" for i in range(30)]
    assert [n for n in names if n.startswith("tail")] == tail
    for name in tail:
        context = scan[name]
        assert context.method == "stream_segment"
        assert context.decoded_offset_known is True
        assert context.offset == offsets[name]
        assert context.unchecked == ()


def _isize(unit: bytearray, by: int) -> None:
    unit[-4:] = struct.pack("<I", struct.unpack("<I", unit[-4:])[0] + by)


@pytest.mark.parametrize("by", [512, 1, -512])
def test_a_wrong_hint_leaves_the_offset_unknown(by: int) -> None:
    """No header, or another one, is where the hint puts the next one."""
    raw, _, _ = _spanning()
    units = _units(raw, make_bgzf_block)
    _damage(units[2])
    _isize(units[2], by)
    names, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP)
    assert "tail00.bin" in names and "tail29.bin" in names
    for name in ("tail00.bin", "tail29.bin"):
        assert scan[name].method == "header_search"
        assert scan[name].decoded_offset_known is False
        assert "position" in scan[name].unchecked


def test_a_hinted_header_that_nothing_confirms() -> None:
    """The header is where the hint puts it, and the block after its data is damaged:
    the member is listed as the search lists it."""
    raw, offsets, _ = _spanning()
    damaged = bytearray(raw)
    at = offsets["tail01.bin"]
    damaged[at : at + 512] = b"\x01" * 512
    units = _units(bytes(damaged), make_bgzf_block)
    _damage(units[2])
    names, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP)
    assert "tail00.bin" in names and "tail02.bin" in names
    assert scan["tail00.bin"].method == "header_search"
    assert scan["tail00.bin"].decoded_offset_known is False
    assert "position" in scan["tail00.bin"].unchecked


def test_a_tar_that_ends_after_the_expected_header() -> None:
    raw, offsets, _ = _spanning()
    first = raw[: offsets["tail01.bin"]] + bytes(1024)
    units = _units(first, make_bgzf_block)
    _damage(units[2])
    _, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP)
    assert scan["tail00.bin"].decoded_offset_known is True


def test_a_header_in_the_lost_bytes_confirms_nothing() -> None:
    raw, offsets, _ = _spanning()
    units = _units(raw, make_bgzf_block)
    unit = offsets["tail00.bin"] // PART
    # The first DEFLATE block's type becomes the reserved one: nothing is handed out.
    units[unit][18] = 0xFF

    _, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP, read=False)
    assert scan["tail29.bin"].decoded_offset_known is False


@KINDS
@pytest.mark.parametrize("container", [_CPIO, _AR])
@requires("archivey_package_formats")
def test_cpio_and_ar_confirm_a_hint(
    stream: StreamFormat, make: Make, container: ContainerFormat
) -> None:
    rng = random.Random(8)
    files = [("head.bin", rng.randbytes(5001)), ("big.bin", rng.randbytes(230_401))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2001 + i)) for i in range(20)]
    raw, offsets = (_cpio if container is _CPIO else _ar)(files)
    units = _units(raw, make)
    _damage(units[2])
    _, scan = _list(b"".join(units), container, stream)
    assert scan["tail00.bin"].method == "stream_segment"
    for index in range(20):
        name = f"tail{index:02d}.bin"
        assert scan[name].offset == offsets[name]
        assert scan[name].decoded_offset_known is True


def test_the_confirming_reads_count_toward_the_listings_decoded_bytes() -> None:
    """A size can point far: what is decoded to look there is charged, and a refusal
    there ends the listing in the limit, as the walk's own reads do."""
    raw, offsets, _ = _spanning()
    units = _units(raw, make_bgzf_block)
    _damage(units[2])
    # Past the trial of the unit after the gap, and short of the expected header.
    limit = ListingLimits(max_decoded_bytes=4 * PART + 2_000)
    assert offsets["tail00.bin"] > 4 * PART
    with (
        open_archive(
            io.BytesIO(b"".join(units)),
            format=ArchiveFormat.TAR_GZ,
            config=replace(SALVAGE, listing_limits=limit),
        ) as reader,
        pytest.raises(ResourceLimitError),
    ):
        reader.members_report()


def _tar(files: list[tuple[str, bytes]]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


_CONTAINERS: dict[ContainerFormat, Callable[[list[tuple[str, bytes]]], bytes]] = {
    ContainerFormat.TAR: _tar,
    _CPIO: lambda files: _cpio(files)[0],
    _AR: lambda files: _ar(files)[0],
}


@pytest.mark.parametrize(
    ("container", "long_name", "size"),
    [
        (ContainerFormat.TAR, False, 3_000_000),
        # Past the bytes the TAR walk holds while it looks ahead.
        (ContainerFormat.TAR, False, 6_000_000),
        (ContainerFormat.TAR, True, 3_000_000),
        pytest.param(
            *(_CPIO, False, 3_000_000), marks=requires("archivey_package_formats")
        ),
        pytest.param(
            *(_CPIO, True, 3_000_000), marks=requires("archivey_package_formats")
        ),
        pytest.param(
            *(_AR, False, 3_000_000), marks=requires("archivey_package_formats")
        ),
    ],
)
def test_a_confirmed_hint_decodes_nothing_twice(
    container: ContainerFormat, long_name: bool, size: int
) -> None:
    """The look at the header after the first member decodes that member's data, and
    the walk goes on from there."""
    rng = random.Random(9)
    first = "tail00" + "x" * (140 if long_name else 0) + ".bin"
    files = [("head.bin", rng.randbytes(5001)), ("big.bin", rng.randbytes(230_401))]
    files += [(first, rng.randbytes(size)), ("tail01.bin", rng.randbytes(3001))]
    raw = _CONTAINERS[container](files)
    units = _units(raw, make_bgzf_block)
    _damage(units[2])
    limits = ListingLimits(max_decoded_bytes=len(raw) + 3 * PART)
    seen: list[Diagnostic] = []
    with open_archive(
        io.BytesIO(b"".join(units)),
        format=ArchiveFormat(container, StreamFormat.GZIP),
        config=replace(SALVAGE, listing_limits=limits),
        on_diagnostic=seen.append,
    ) as reader:
        report = reader.members_report()
    assert isinstance(report.error, CorruptionError)
    assert [m.name for m in report.members][-2:] == [first, "tail01.bin"]
    assert _found(seen)[0].method == "stream_segment"


def _hostile_hint(size: int) -> bytes:
    """A BGZF tar whose one member declares ``size`` bytes, then a damaged block, then
    blocks of text without a header, up to past where the hint puts the next one."""
    info = tarfile.TarInfo("big.bin")
    info.size = size
    filler = b"no header here. " * (PART // 16)
    parts = [info.tobuf() + b"d" * 1000, filler] + [filler] * (size // PART + 5)
    units = [bytearray(make_bgzf_block(part)) for part in parts]
    units[1][30] ^= 0xFF
    units[1][-8] ^= 0xFF
    return b"".join(units)


@pytest.mark.parametrize("cap", [1 << 20, 3 << 20])
def test_the_look_at_a_hint_stays_within_the_search_cap(cap: int) -> None:
    """An offset the archive chooses makes the walk decode no more than
    ``max_search_bytes`` lets a search do: the listing ends in the damage and names the
    cap, not in the listing's own limit."""
    config = replace(
        SALVAGE,
        salvage=SalvageLimits(max_search_bytes=cap),
        listing_limits=ListingLimits(max_decoded_bytes=cap + (2 << 20)),
    )
    blob = _hostile_hint(8 << 20)
    with open_archive(
        io.BytesIO(blob), format=ArchiveFormat.TAR_GZ, config=config
    ) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["big.bin"]
    assert isinstance(report.error, CorruptionError)
    assert "max_search_bytes" in str(report.error)


@requires_for("archivey_package_formats", "cpio", "ar")
@pytest.mark.parametrize("container", list(_CONTAINERS))
def test_the_look_at_a_hint_counts_toward_the_search_cap(
    container: ContainerFormat,
) -> None:
    """What the look decodes counts, up to the header after the first member; with less
    than that left the hint stays a hint, and the search finds the member."""
    rng = random.Random(5)
    files = [("head.bin", rng.randbytes(5001)), ("big.bin", rng.randbytes(230_401))]
    files += [("tail00.bin", rng.randbytes(400_000)), ("tail01.bin", b"t" * 3001)]
    units = _units(_CONTAINERS[container](files), make_bgzf_block)
    _damage(units[2])
    for cap, known in ((None, True), (2 << 20, True), (300_000, False)):
        seen: list[Diagnostic] = []
        config = replace(SALVAGE, salvage=SalvageLimits(max_search_bytes=cap))
        with open_archive(
            io.BytesIO(b"".join(units)),
            format=ArchiveFormat(container, StreamFormat.GZIP),
            config=config,
            on_diagnostic=seen.append,
        ) as reader:
            names = [m.name for m in reader.members_report().members]
        assert "tail00.bin" in names
        assert _found(seen)[0].decoded_offset_known is known


@requires_for("archivey_package_formats", "cpio", "ar")
@pytest.mark.parametrize("container", list(_CONTAINERS))
@pytest.mark.parametrize("ahead", [1, 3])
def test_a_wrong_hint_at_a_later_member_skips_none(
    container: ContainerFormat, ahead: int
) -> None:
    """A size too small by whole members puts the hint at a later member, where two
    headers in a row pass: the members before it are intact, and listed."""
    rng = random.Random(8)
    files = [("head.bin", rng.randbytes(5001)), ("big.bin", rng.randbytes(230_401))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2048)) for i in range(20)]
    raw = _CONTAINERS[container](files)
    units = _units(raw, make_bgzf_block)
    _damage(units[2])
    distance = raw.index(b"tail01.bin") - raw.index(b"tail00.bin")
    _isize(units[2], -ahead * distance)
    names, scan = _list(b"".join(units), container, StreamFormat.GZIP)
    tail = [f"tail{i:02d}.bin" for i in range(20)]
    assert [n for n in names if n.startswith("tail")] == tail
    assert not any(scan[name].decoded_offset_known for name in tail)


def test_a_wrong_hint_at_a_later_v7_header_stays_a_hint() -> None:
    """A v7 header has no magic, so the search finds it only at its block's phase."""
    rng = random.Random(8)
    files = [("big.bin", rng.randbytes(230_401))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2048)) for i in range(4)]
    raw = bytearray()
    for name, data in files:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        block = bytearray(info.tobuf(format=tarfile.USTAR_FORMAT))
        block[257:512] = bytes(255)
        block[148:156] = b" " * 8
        block[148:156] = b"%06o\0 " % sum(block)
        raw += block + data + bytes(-len(data) % 512)
    units = _units(bytes(raw) + bytes(1024), make_bgzf_block)
    _damage(units[2])
    _isize(units[2], -2560)
    _, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP)
    assert not any(context.decoded_offset_known for context in scan.values())


def test_an_archive_in_the_lost_members_data_leaves_a_right_hint_unused() -> None:
    """The stored archive's headers cannot be told from the outer one's, so the search
    runs: it lists the outer members after the gap, as without a hint."""
    rng = random.Random(8)
    inner = _tar([(f"in{i}.bin", rng.randbytes(30_000)) for i in range(8)])
    outer = [("inner.tar", inner)]
    outer += [(f"tail{i:02d}.bin", rng.randbytes(3001)) for i in range(4)]
    units = _units(_tar(outer), make_bgzf_block)
    _damage(units[2])
    names, scan = _list(b"".join(units), ContainerFormat.TAR, StreamFormat.GZIP)
    assert [n for n in names if n.startswith("tail")] == [n for n, _ in outer[1:]]
    assert not any(context.decoded_offset_known for context in scan.values())


def test_remembered_bytes_come_before_the_damage_after_them() -> None:
    """A read that starts in what the look kept and runs into damage gives the kept
    bytes; the next read raises."""

    class Damaged(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            raise CorruptionError("damage")

    stream = SegmentedStream(Damaged())
    stream.remember([(0, b"header")])
    assert stream.read(4) == b"head"
    assert stream.read(512) == b"er"
    with pytest.raises(CorruptionError):
        stream.read(512)


@requires_zstd()
@pytest.mark.parametrize("table", ["right", "short"])
def test_the_seek_table_alone_is_a_hint(table: str) -> None:
    """Frames that declare no size: the table's sizes, which nothing checks."""
    raw, _, _ = _spanning()
    units = _units(raw, lambda part: _zstd(part, size=False))
    sizes = [len(raw[at : at + PART]) for at in range(0, len(raw), PART)]
    if table == "short":
        sizes[2] -= 512
    listed = [(len(u), s) for u, s in zip(units, sizes, strict=True)]
    _damage(units[2])
    blob = b"".join(units) + seekable_zstd_table(listed)
    _, scan = _list(blob, ContainerFormat.TAR, StreamFormat.ZSTD)
    assert scan["tail00.bin"].decoded_offset_known is (table == "right")


@pytest.mark.parametrize(
    ("kind", "make"),
    [
        (LZIP, make_lzip_member),
        pytest.param(ZSTD, _zstd, marks=requires_zstd()),
        pytest.param(LZ4, _LZ4[1], marks=requires("lz4")),
    ],
    ids=["lzip", "zstd", "lz4"],
)
def test_units_that_do_not_run_up_to_the_segment_give_no_hint(
    kind: Any, make: Make
) -> None:
    raw, _, _ = _spanning()
    units = [bytes(u) for u in _units(raw, make)]
    start = len(units[0])
    for gap in (b"", b"\x01\x02\x03"):
        broken = bytearray(units[1])
        _damage(broken)
        blob = units[0] + bytes(broken) + gap + b"".join(units[2:])
        segment, _ = _search(kind, blob, start, failed_decoded=PART)
        assert segment.compressed_start == start + len(broken) + len(gap)
        assert segment.decoded_start is None
        assert segment.decoded_hint == (None if gap else 2 * PART)
        # And none when the failed unit's own start is not known.
        segment, _ = _search(kind, blob, start)
        assert segment.decoded_hint is None


@pytest.mark.parametrize("member_size", [0, 1, 1 << 63])
def test_an_lzip_member_size_that_points_nowhere(member_size: int) -> None:
    codec: SegmentCodec = LZIP.segments
    blob = bytes(100) + struct.pack("<QQ", 7, member_size)
    hint = codec.decoded_hint(  # type: ignore[attr-defined]
        lambda at, n: blob[at : at + n], 0, 0, len(blob), {}
    )
    assert hint is None
