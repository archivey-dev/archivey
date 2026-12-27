"""Salvage step 6, PR 2b: a TAR walk over a later xz segment whose decoded offset
the stream's index gives (design §4, §5).

A segment whose decoded start is known keeps the decoded stream's own offsets: the
walk's phase there is proven, so it goes on at the header it expected after the gap
when that header lies past the lost bytes, and otherwise searches the segment at the
archive's 512-byte step. Every member and record there counts in decoded offsets
(``decoded_offset_known=True``).
"""

from __future__ import annotations

import io
import random
import tarfile
from tarfile import BLOCKSIZE

from archivey import ArchiveFormat
from archivey.config import ArchiveyConfig, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import CorruptionError
from archivey.internal.diagnostic_contexts import SalvageScanContext
from tests.test_tar_salvage_segments import _found, _open, _regions, _tar


def _xz(raw: bytes, *blocks: int, block: int) -> tuple[bytes, list[int]]:
    """``raw`` as a multi-block xz stream with an intact index, 16 bytes zeroed in
    the middle of each block named, and each block's decoded start."""
    from tests.test_salvage_segments_xz import _stream

    blob, starts = _stream(raw, block=block)
    out = bytearray(blob)
    for index in blocks:
        middle = (starts[index][0] + starts[index + 1][0]) // 2
        out[middle : middle + 16] = bytes(16)
    return bytes(out), [decoded for _, decoded in starts]


def _spanning() -> tuple[bytes, dict[str, int], int]:
    """A tar whose member ``big.bin`` covers decoded bytes 40 000 to past 250 000,
    then small members; its offsets, and the block size that puts block 2 inside
    ``big.bin``'s data."""
    rng = random.Random(5)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for index, size in enumerate([20_000, 20_000]):
            info = tarfile.TarInfo(f"head{index}.bin")
            info.size = size
            tar.addfile(info, io.BytesIO(rng.randbytes(size)))
        info = tarfile.TarInfo("big.bin")
        info.size = 220_000
        tar.addfile(info, io.BytesIO(rng.randbytes(info.size)))
        for index in range(30):
            info = tarfile.TarInfo(f"tail{index:02d}.bin")
            info.size = 3_000 + 17 * index
            tar.addfile(info, io.BytesIO(rng.randbytes(info.size)))
    raw = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        offsets = {m.name: m.offset for m in tar.getmembers()}
    return raw, offsets, 80_000


def _scan(seen: list[Diagnostic]) -> dict[str, SalvageScanContext]:
    return {c.member_name: c for c in _found(seen)}


def test_the_walk_goes_on_at_the_expected_header_past_a_known_gap() -> None:
    # Block 2 (decoded 160 000 to 240 000) lies inside big.bin's data, so the header
    # after big.bin is past the lost bytes: the walk reads it where it expected it,
    # without a search.
    raw, offsets, block = _spanning()
    data, starts = _xz(raw, 2, block=block)
    assert offsets["big.bin"] < starts[2] and offsets["tail00.bin"] > starts[3]
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        report = reader.members_report()
    names = [m.name for m in report.members]
    assert isinstance(report.error, CorruptionError)
    assert names[-1] == "tail29.bin"
    assert [n for n in names if n.startswith("tail")] == [
        f"tail{i:02d}.bin" for i in range(30)
    ]
    scan = _scan(seen)
    first = scan["tail00.bin"]
    assert first.method == "stream_segment"
    assert first.segment == 2
    assert first.decoded_offset_known is True
    assert first.offset == offsets["tail00.bin"]
    assert first.unchecked == ()
    # The walk goes on from it, with no search: every later member is at its
    # decoded offset, and its position is as checked as the first one's.
    for index in range(1, 30):
        name = f"tail{index:02d}.bin"
        assert scan[name].offset == offsets[name]
        assert scan[name].decoded_offset_known is True
        assert scan[name].method == "stream_segment", name
        assert scan[name].unchecked == (), name
    # Nothing was searched in segment 2.
    assert not [r for r in _regions(seen) if r.segment == 2]


def test_a_member_past_a_known_gap_reads_from_its_segment() -> None:
    raw, _, block = _spanning()
    data, _ = _xz(raw, 2, block=block)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        member = tar.getmember("tail07.bin")
        handle = tar.extractfile(member)
        assert handle is not None
        expected = handle.read()
    with _open(data, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        reader.members_report()
        assert reader.read("tail07.bin") == expected


def test_a_header_in_the_lost_bytes_starts_an_aligned_search_at_known_offsets() -> None:
    # Damage in block 3 of the fixture tar loses headers: the walk expected one
    # before the segment starts, so it searches from the segment's first byte, at
    # the archive's own 512-byte phase, and every member it finds sits at its
    # decoded offset.
    tar = _tar()
    data, starts = _xz(tar.raw, 3, block=100_000)
    seen: list[Diagnostic] = []
    with _open(data, seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        report = reader.members_report()
    names = [m.name for m in report.members]
    assert isinstance(report.error, CorruptionError)
    later = [n for n in names if tar.offsets[n] > starts[4]]
    assert later
    scan = _scan(seen)
    for name in later:
        assert scan[name].segment == 2
        assert scan[name].decoded_offset_known is True
        assert scan[name].offset == tar.offsets[name]
    # The records of the bytes searched count in decoded offsets too.
    searched = [r for r in _regions(seen) if r.segment == 2]
    assert searched
    for region in searched:
        assert region.decoded_offset_known is True
        assert region.offset >= starts[4]


def test_without_the_index_the_failed_blocks_sizes_give_the_offset() -> None:
    # The index is lost too: the failed block's header stores both its sizes, and
    # its compressed size lands on the next block, so the segment's decoded start
    # is still known (design §4, "xz, index lost").
    raw, offsets, block = _spanning()
    data, _ = _xz(raw, 2, block=block)
    out = bytearray(data)
    # The index and footer follow the last block: zero the index's records.
    footer = 12
    out[-footer - 16 : -footer] = bytes(16)
    seen: list[Diagnostic] = []
    with _open(bytes(out), seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
        reader.members_report()
    scan = _scan(seen)
    first = scan["tail00.bin"]
    assert first.method == "stream_segment"
    assert first.decoded_offset_known is True
    assert first.offset == offsets["tail00.bin"]


def test_every_member_past_any_damaged_block_keeps_its_decoded_offset() -> None:
    # The sweep: one damaged block at each position of the fixture tar. Every
    # member listed past it sits at its own offset, and every member whose bytes
    # the damage left whole is listed.
    from tests.test_tar_salvage_segments import _readable

    tar = _tar()
    _, starts = _xz(tar.raw, block=100_000)
    for index in range(len(starts) - 1):
        data, _ = _xz(tar.raw, index, block=100_000)
        seen: list[Diagnostic] = []
        with _open(data, seen, salvage=True, format=ArchiveFormat.TAR_XZ) as reader:
            names = [m.name for m in reader.members_report().members]
        lost = [(starts[index], starts[index + 1])]
        assert {n for n in tar.names if _readable(n, lost)} <= set(names), index
        for context in _found(seen):
            assert context.decoded_offset_known is True, (index, context)
            assert context.offset == tar.offsets[context.member_name], (index, context)


def _gap_in_a_known_segment() -> bytes:
    """A ``.tar.xz`` of 1 MiB blocks with block 2 damaged. Segment 2 starts at decoded
    offset 3 MiB, inside ``lost``'s data, and its first header is ``liar``'s, which
    claims 8 MiB: about 3.5 MB of bytes that make no header, then fourteen 600 kB
    members. The claim ends inside those members, past what the walk's window holds,
    so the first pass searches from where the window starts, holds the members it
    finds there, and leaves the bytes before for the second pass."""
    rng = random.Random(3)

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    def fill(size: int) -> bytes:
        return (rng.randbytes(4096) * (size // 4096 + 1))[:size]

    def member(name: str, size: int) -> bytes:
        return header(name, size) + fill(size) + bytes(-size % BLOCKSIZE)

    block = 1 << 20
    raw = member("head", 3_000_000)
    raw += member("lost", 4 * block + 2048 - len(raw) - BLOCKSIZE)
    raw += header("liar", 8 << 20) + fill(6836 * BLOCKSIZE)
    for index in range(14):
        raw += member(f"s{index}", 600_000)
    raw += bytes(2 * BLOCKSIZE)
    from tests.test_salvage_segments_xz import _stream

    blob, starts = _stream(raw, block=block)
    out = bytearray(blob)
    middle = (starts[2][0] + starts[3][0]) // 2
    out[middle : middle + 16] = bytes(16)
    return bytes(out)


def test_members_held_past_where_the_search_limit_stopped_in_a_known_segment() -> None:
    # The budget runs out in the second pass, inside the bytes before the held
    # members: nothing at or past where it stopped is listed. The search counts
    # that place from the known segment's decoded start, which lies 3 MiB before
    # the segment's own origin in the walk's offsets.
    config = ArchiveyConfig(salvage=SalvageLimits(max_search_bytes=3_800_000))
    seen: list[Diagnostic] = []
    with _open(
        _gap_in_a_known_segment(),
        seen,
        config=config,
        salvage=True,
        format=ArchiveFormat.TAR_XZ,
    ) as reader:
        names = [m.name for m in reader.members_report().members]
    limits = [r for r in _regions(seen) if r.reason == "search_limit"]
    assert len(limits) == 1
    assert limits[0].segment == 2
    assert names == ["head", "liar"]
