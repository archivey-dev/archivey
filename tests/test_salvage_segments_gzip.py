"""gzip, BGZF and mgzip segments (salvage step 6, PR 5 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``, tasks 2.2 and
5.1 to 5.4).

A gzip member after a damaged one decodes on its own. The segment codec finds it by its
header, or by the size a BGZF or mgzip member stores, and checks it by its CRC-32 and
ISIZE. A damaged DEFLATE stream can give a wrong count of bytes before zlib sees it, so
a container walk over one searches every byte offset after damage.
"""

from __future__ import annotations

import gzip
import io
import itertools
import random
import struct
import tarfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveFormat, ArchiveyConfig, DiagnosticCode, open_archive
from archivey.config import AcceleratorMode, ProcessIsolation, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import (
    CorruptionError,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.internal.salvage import SalvageState
from archivey.internal.streams.codecs import Codec
from archivey.internal.streams.codecs.deflate_decoder import GzipDecompressorStream
from archivey.internal.streams.codecs.gzip_segments import GZIP_SEGMENTS, _stored_size
from archivey.internal.streams.codecs.segments import (
    StructuredCodec,
    find_next_segment,
    segment_codec,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.types import ContainerFormat, StreamFormat, Verification
from tests.ar_samples import gnu_ar
from tests.conftest import requires
from tests.cpio_samples import cpio
from tests.salvage_util import SALVAGE
from tests.streams_util import (
    BGZF_EOF,
    make_bgzf_block,
    make_mgzip_member,
)
from tests.test_salvage_segments_xz import _text
from tests.test_tar_salvage_segments import _tar

PART = 40_000
DATA = _text(12 * PART, 23)
PARTS = [DATA[at : at + PART] for at in range(0, len(DATA), PART)]


def _plain(part: bytes) -> bytes:
    return gzip.compress(part, mtime=0)


def _mgzip(part: bytes) -> bytes:
    return make_mgzip_member(part, name=b"data")


_WRITERS: dict[str, Callable[[bytes], bytes]] = {
    "gzip": _plain,
    "bgzf": make_bgzf_block,
    "mgzip": _mgzip,
}
KINDS = pytest.mark.parametrize("kind", list(_WRITERS))


def _members(kind: str, parts: list[bytes] = PARTS) -> tuple[bytes, list[int]]:
    """``parts`` as one member each, and where each member starts."""
    out = bytearray()
    starts = []
    for part in parts:
        starts.append(len(out))
        out += _WRITERS[kind](part)
    starts.append(len(out))
    if kind == "bgzf":
        out += BGZF_EOF
    return bytes(out), starts


def _damaged(kind: str, *members: int, parts: list[bytes] = PARTS) -> bytes:
    """64 bytes zeroed in the middle of each member named."""
    blob, starts = _members(kind, parts)
    out = bytearray(blob)
    for member in members:
        middle = (starts[member] + starts[member + 1]) // 2
        out[middle : middle + 64] = bytes(64)
    return bytes(out)


def _codes(seen: list[Diagnostic], code: DiagnosticCode) -> list[Any]:
    return [d.context for d in seen if d.code is code]


# -- the decoder names the member that failed --------------------------------------------


def _fail(blob: bytes, read: int = 1 << 16, **kwargs: Any) -> DecompressorStream:
    stream = GzipDecompressorStream(io.BytesIO(blob), **kwargs)
    stream.keep_failed_units()
    with pytest.raises(CorruptionError):
        while stream.read(read):
            pass
    return stream


@KINDS
@pytest.mark.parametrize("read", [777, 1 << 16, 1 << 22])
def test_the_failed_member_is_named(kind: str, read: int) -> None:
    _, starts = _members(kind)
    stream = _fail(_damaged(kind, 3), read)
    assert stream.damaged_unit_bit() == 8 * starts[3]
    assert stream.damaged_unit_offset() == 3 * PART


def test_a_member_that_fails_only_its_crc_is_named() -> None:
    blob, starts = _members("gzip")
    out = bytearray(blob)
    out[starts[4] - 8] ^= 0xFF
    stream = _fail(bytes(out))
    assert stream.damaged_unit_bit() == 8 * starts[3]


def test_a_cut_member_is_named() -> None:
    blob, starts = _members("gzip")
    stream = _fail(blob[: starts[5] - 100])
    assert stream.damaged_unit_bit() == 8 * starts[4]


def test_a_decode_resumed_inside_the_failed_member_names_its_start() -> None:
    """A snapshot seek point in a long member keeps where the member starts."""
    head, long = _plain(b"head"), _text(12 << 20, 5)
    body = bytearray(_plain(long))
    body[-3000:-2900] = bytes(100)
    stream = GzipDecompressorStream(io.BytesIO(head + bytes(body)), index=True)
    stream.keep_failed_units()
    stream.seek(9 << 20)
    assert stream.read(10) == (b"head" + long)[9 << 20 :][:10]
    stream.seek(8 << 20)
    with pytest.raises(CorruptionError):
        while stream.read(1 << 20):
            pass
    assert stream.damaged_unit_bit() == 8 * len(head)
    assert stream.damaged_unit_offset() == 4


def test_an_intact_stream_names_no_member() -> None:
    blob, _ = _members("gzip")
    stream = GzipDecompressorStream(io.BytesIO(blob))
    assert stream.read() == DATA
    assert stream.damaged_unit_bit() is None


# -- the search --------------------------------------------------------------------------


def _search(
    blob: bytes, after: int, limit: int | None = None, **kwargs: Any
) -> tuple[Any, SalvageState, list[Diagnostic]]:
    from archivey.internal.diagnostics_collector import DiagnosticCollector

    collector = DiagnosticCollector()
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(max_search_bytes=limit),
        collector=collector,
        archive_name="x.gz",
        format_name="GZ",
    )
    segment = find_next_segment(
        state,
        GZIP_SEGMENTS,
        lambda at, n: blob[at : at + n],
        after_bit=after if after < 0 else 8 * after,
        number=2,
        **kwargs,
    )
    return segment, state, list(collector.snapshot().retained)


def test_the_codec_is_registered_and_structured() -> None:
    assert segment_codec(Codec.GZIP) is GZIP_SEGMENTS
    assert isinstance(GZIP_SEGMENTS, StructuredCodec)


@KINDS
def test_the_next_member_is_found(kind: str) -> None:
    _, starts = _members(kind)
    segment, state, _ = _search(_damaged(kind, 3), starts[3])
    assert segment.compressed_start == starts[4]
    assert segment.decoded_start is None
    assert segment.every_unit_checked
    # A stored size is followed without examining the bytes it steps over.
    lost = starts[4] - starts[3]
    assert (state.position("archive") < starts[4]) == (kind != "gzip")
    assert state.searched_bytes > 0 and lost > 0


@pytest.mark.parametrize("kind", ["bgzf", "mgzip"])
def test_a_wrong_stored_size_falls_back_to_the_search(kind: str) -> None:
    _, starts = _members(kind)
    out = bytearray(_damaged(kind, 3))
    out[starts[3] + 16] ^= 0x15  # the stored size's low byte
    segment, _, _ = _search(bytes(out), starts[3])
    assert segment.compressed_start == starts[4]


@pytest.mark.parametrize("extra", [None, 600], ids=["no-extra", "other-extra"])
def test_a_member_that_stores_no_size_costs_only_its_header(extra: int | None) -> None:
    """The structure step reads no further than the extra field, and takes no length
    from the bytes after the header of a member that has none."""
    flags, field = (0, b"\xff\xff") if extra is None else (4, struct.pack("<H", extra))
    head = b"\x1f\x8b\x08" + bytes([flags]) + bytes(6) + field
    if extra is not None:
        head += b"XX" + struct.pack("<H", extra - 4) + bytes(extra - 4)
    # 0xff starts no DEFLATE block, so this member fails.
    failed = head + b"\xff" * 40
    blob = failed + _plain(PARTS[0]) + bytes(200_000)
    read = 0

    def read_at(at: int, count: int) -> bytes:
        nonlocal read
        data = blob[at : at + count]
        read += len(data)
        return data

    assert _stored_size(read_at, 0) is None
    assert read <= max(512, len(head))
    limit = len(failed) + len(_plain(PARTS[0])) + 2000
    segment, _, _ = _search(blob, 0, limit=limit)
    assert segment is not None and segment.compressed_start == len(failed)


def test_an_mgzip_size_is_read_past_a_long_name() -> None:
    first = make_mgzip_member(PARTS[0], name=b"n" * 2000)
    blob = first + _mgzip(PARTS[1])
    assert _stored_size(lambda at, n: blob[at : at + n], 0) == len(first)


@pytest.mark.parametrize("kind", ["bgzf", "mgzip"])
def test_a_jump_to_a_damaged_member_falls_back_to_the_search(kind: str) -> None:
    _, starts = _members(kind)
    segment, _, _ = _search(_damaged(kind, 3, 4), starts[3])
    assert segment.compressed_start == starts[5]


def test_an_empty_member_starts_no_segment() -> None:
    """The end marker of a BGZF file whose last data member is damaged."""
    last = len(PARTS) - 1
    _, starts = _members("bgzf")
    segment, _, _ = _search(_damaged("bgzf", last), starts[last])
    assert segment is None


def test_a_header_with_a_damaged_crc_starts_no_segment() -> None:
    first = make_mgzip_member(PARTS[0])
    bad = bytearray(make_mgzip_member(PARTS[1], name=b"n", hcrc=True))
    bad[4] ^= 1  # MTIME, which only the header's CRC-16 covers
    good = make_mgzip_member(PARTS[2], hcrc=True)
    segment, _, _ = _search(first + bytes(bad) + good, 0)
    assert segment is not None
    assert segment.compressed_start == len(first) + len(bad)


@pytest.mark.parametrize("flags", [0x20, 0x40, 0x80])
def test_reserved_flags_are_no_member(flags: int) -> None:
    member = bytearray(_plain(PARTS[0]))
    member[3] |= flags
    assert GZIP_SEGMENTS.candidates(bytes(member), 0, 8 * len(member)) == []
    member[3] = 0
    assert GZIP_SEGMENTS.candidates(b"\x1f" + member, 0, 8 * len(member)) == [8]


def test_a_flood_of_false_members_is_bounded() -> None:
    """Each false header builds a decoder: the failed trials' work stops the search."""
    flood = b"\x1f\x8b\x08\x00" * 40_000
    segment, state, _ = _search(b"\0" + flood, 0)
    assert segment is None
    assert state.limit_reached
    assert state.trial_work < 4 * state.segment_scanned + (1 << 20) + (1 << 17)


def test_the_search_limit_counts_what_trials_read() -> None:
    _, starts = _members("gzip")
    blob = _damaged("gzip", 3)
    lost = starts[4] - starts[3]
    segment, state, _ = _search(blob, starts[3], limit=lost + 100)
    assert segment is None and state.limit_reached
    assert state.searched_bytes <= lost + 100


def test_a_trial_draws_its_output() -> None:
    _, starts = _members("gzip")
    drawn: list[int] = []
    segment, _, _ = _search(_damaged("gzip", 3), starts[3], draw=drawn.append)
    assert segment is not None and sum(drawn) == PART

    class Stop(Exception):
        pass

    def stop(count: int) -> None:
        raise Stop

    with pytest.raises(Stop):
        _search(_damaged("gzip", 3), starts[3], draw=stop)


# -- single files ------------------------------------------------------------------------


def _write(tmp_path: Path, blob: bytes, name: str = "data.txt.gz") -> Path:
    path = tmp_path / name
    path.write_bytes(blob)
    return path


def _contents(path: Path, config: ArchiveyConfig) -> list[tuple[str, bytes, bool]]:
    rows = []
    with open_archive(path, config=config) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        for member in report.members:
            data = bytearray()
            damaged = False
            with reader.open(member) as stream:
                try:
                    while chunk := stream.read(5000):
                        data += chunk
                except CorruptionError:
                    damaged = True
            rows.append((member.name, bytes(data), damaged))
    return rows


@KINDS
@pytest.mark.parametrize("members", [(3,), (0,), (2, 5), (2, 3), (1, 4, 6)])
def test_single_file_segments(
    kind: str, members: tuple[int, ...], tmp_path: Path
) -> None:
    rows = _contents(_write(tmp_path, _damaged(kind, *members)), SALVAGE)
    starts = [m + 1 for m in members if m + 1 not in members]
    assert [name for name, _, _ in rows] == [
        "data.txt",
        *(f"data.txt.segment-{n:04d}" for n in range(2, len(starts) + 2)),
    ]
    assert DATA.startswith(rows[0][1][: members[0] * PART])
    for (_, data, damaged), start in zip(rows[1:], starts, strict=True):
        after = [m for m in members if m > start]
        whole = DATA[start * PART : (after[0] if after else len(PARTS)) * PART]
        assert data[: len(whole)] == whole
        assert damaged == bool(after)
        if not after:
            assert data == whole


def test_a_single_member_file_gains_nothing(tmp_path: Path) -> None:
    blob = bytearray(gzip.compress(DATA, mtime=0))
    blob[len(blob) // 2 : len(blob) // 2 + 64] = bytes(64)
    seen: list[Diagnostic] = []
    path = _write(tmp_path, bytes(blob))
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == ["data.txt"]
    assert isinstance(report.error, CorruptionError)
    [region] = _codes(seen, DiagnosticCode.ARCHIVE_REGION_SKIPPED)
    assert isinstance(region, RegionSkippedContext)
    assert (region.offset, region.reason) == (0, "undecodable")
    assert not _codes(seen, DiagnosticCode.SALVAGE_UNAVAILABLE)


def test_a_segment_member_is_checked_and_sized(tmp_path: Path) -> None:
    seen: list[Diagnostic] = []
    path = _write(tmp_path, _damaged("bgzf", 2, 5))
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        _, second, third = reader.members_report().members
        assert second.verifiable is third.verifiable is Verification.CHECKSUM
        assert (second.size, third.size) == (2 * PART, 6 * PART)
    for context in _codes(seen, DiagnosticCode.MEMBER_NAME_UNKNOWN):
        assert isinstance(context, SalvageScanContext)
        assert context.unchecked == ("name", "position")


def test_a_lost_start(tmp_path: Path) -> None:
    blob, _ = _members("gzip")
    path = _write(tmp_path, blob[100:])
    with open_archive(path, config=SALVAGE) as reader:
        [member] = reader.members_report().members
        assert member.name == "data.txt.segment-0002"
        assert reader.read(member) == DATA[PART:]


@pytest.mark.parametrize("process", [False, True], ids=["in-process", "isolated"])
def test_a_bomb_in_a_later_member_is_refused(process: bool, tmp_path: Path) -> None:
    bomb = gzip.compress(bytes(64 << 20), mtime=0)
    blob = bytearray(_plain(PARTS[0]))
    blob[len(blob) // 2] ^= 0xFF
    path = _write(tmp_path, bytes(blob) + bomb)
    config = ArchiveyConfig(
        salvage=SalvageLimits(),
        process_isolation=ProcessIsolation.NATIVE_DECODERS
        if process
        else ProcessIsolation.NONE,
    )
    with open_archive(path, config=config) as reader, pytest.raises(ResourceLimitError):
        reader.members()


# -- rapidgzip reads segment 1 -----------------------------------------------------------


@KINDS
@pytest.mark.parametrize("members", [(3,), (2, 5)])
def test_the_accelerator_gives_the_same_segments(
    kind: str, members: tuple[int, ...], tmp_path: Path
) -> None:
    pytest.importorskip("rapidgzip")
    path = _write(tmp_path, _damaged(kind, *members))
    on = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON, salvage=SalvageLimits())
    off = ArchiveyConfig(use_rapidgzip=AcceleratorMode.OFF, salvage=SalvageLimits())
    assert _contents(path, on) == _contents(path, off)


# -- containers --------------------------------------------------------------------------


def _tar_gz(kind: str, *members: int) -> tuple[bytes, list[bytes]]:
    raw = _tar().raw
    parts = [raw[at : at + 60_000] for at in range(0, len(raw), 60_000)]
    return _damaged(kind, *members, parts=parts), parts


def _tar_listing(source: Any, config: ArchiveyConfig) -> dict[str, bytes | None]:
    found: dict[str, bytes | None] = {}
    with open_archive(source, config=config) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        for member in report.members:
            try:
                found[member.name] = reader.read(member)
            except CorruptionError:
                found[member.name] = None
    return found


@pytest.mark.parametrize("accelerator", [False, True], ids=["stdlib", "rapidgzip"])
@KINDS
@pytest.mark.parametrize("members", [(4,), (2, 7)])
def test_a_tar_walk_goes_on_past_a_damaged_member(
    kind: str, members: tuple[int, ...], accelerator: bool, tmp_path: Path
) -> None:
    if accelerator:
        pytest.importorskip("rapidgzip")
    blob, _ = _tar_gz(kind, *members)
    path = _write(tmp_path, blob, "x.tar.gz")
    mode = AcceleratorMode.ON if accelerator else AcceleratorMode.OFF
    config = ArchiveyConfig(use_rapidgzip=mode, salvage=SalvageLimits())
    found = _tar_listing(path, config)
    tar = _tar()
    lost = [(m * 60_000, (m + 1) * 60_000) for m in members]
    for name in tar.names:
        start = tar.offsets[name]
        end = start + 512 + len(tar.contents[name])
        if all(end <= lo or start >= hi for lo, hi in lost):
            assert found[name] == tar.contents[name], name


def test_a_tar_member_of_a_later_segment_is_flagged(tmp_path: Path) -> None:
    """The damage is the member's first DEFLATE byte, so nothing of the member decodes.
    With damage in the middle, whether the walk still reaches the member's last TAR
    header, which makes the offset after it known, depends on the zlib that wrote it."""
    raw = _tar().raw
    parts = [raw[at : at + 60_000] for at in range(0, len(raw), 60_000)]
    blob, starts = _members("bgzf", parts)
    out = bytearray(blob)
    # The BGZF header is 18 bytes. The low three bits set: a block of the reserved type.
    out[starts[4] + 18] = 0b111
    seen: list[Diagnostic] = []
    path = _write(tmp_path, bytes(out), "x.tar.gz")
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        reader.members_report()
    found = _codes(seen, DiagnosticCode.MEMBER_FOUND_BY_SCAN)
    assert {c.segment for c in found} >= {2}
    for context in found:
        if context.segment == 2:
            assert not context.decoded_offset_known
            assert "position" in context.unchecked


@requires("archivey_package_formats")
@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_a_cpio_or_ar_walk_goes_on_past_a_damaged_member(
    container: str, tmp_path: Path
) -> None:
    files = [(f"f{i:03d}.txt", _text(3000 + 7 * i, i)) for i in range(150)]
    if container == "cpio":
        raw, starts = cpio("newc", files)
        offsets = {name: at for (name, _), at in zip(files, starts, strict=True)}
    else:
        raw, offsets = gnu_ar(files)
    parts = [raw[at : at + 60_000] for at in range(0, len(raw), 60_000)]
    path = _write(tmp_path, _damaged("bgzf", 3, parts=parts), "x.gz")
    fmt = ArchiveFormat(ContainerFormat(container), StreamFormat.GZIP)
    with open_archive(path, format=fmt, config=SALVAGE) as reader:
        names = {m.name for m in reader.members_report().members}
    assert {n for n, at in offsets.items() if at >= 4 * 60_000} <= names


# -- a wrong byte count (task 2.2) -------------------------------------------------------


def _shifted(raw: bytes) -> bytes:
    """``raw`` as one gzip member with one bit flipped, chosen so that the decode goes on
    to the end at another length: only the CRC-32 at the end fails. Written without
    matches, which would copy the damage on into later headers."""
    engine = zlib.compressobj(6, zlib.DEFLATED, 31, 9, zlib.Z_HUFFMAN_ONLY)
    clean = engine.compress(raw) + engine.flush()
    for at in range(len(clean) // 8, len(clean) // 2, 101):
        blob = bytearray(clean)
        blob[at] ^= 1
        try:
            out = zlib.decompressobj(-15).decompress(bytes(blob[10:-8]))
        except zlib.error:
            continue
        if 0.95 * len(raw) < len(out) and (len(out) - len(raw)) % 4:
            return bytes(blob)
    raise AssertionError("no flip shifts the output")


def _binary_files(count: int = 60) -> list[tuple[str, bytes]]:
    rng = random.Random(3)
    return [(f"dir/f{i:03d}", rng.randbytes(9000 + 77 * i)) for i in range(count)]


def test_a_shifted_gzip_tar_is_searched_at_every_byte(tmp_path: Path) -> None:
    files = _binary_files()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    blob = _shifted(buf.getvalue())
    found = _tar_listing(_write(tmp_path, blob, "x.tar.gz"), SALVAGE)
    default = _tar_listing(io.BytesIO(blob), ArchiveyConfig())
    assert len(found) > len(default)
    # Two members at most hold the flipped bit and the bytes it shifts.
    assert len([name for name, data in files if found.get(name) == data]) >= 58


@requires("archivey_package_formats")
def test_a_shifted_cpio_is_searched_at_every_byte(tmp_path: Path) -> None:
    files = _binary_files()
    raw, _ = cpio("newc", files)
    path = _write(tmp_path, _shifted(raw), "x.cpio.gz")
    fmt = ArchiveFormat(ContainerFormat("cpio"), StreamFormat.GZIP)
    with open_archive(path, format=fmt, config=SALVAGE) as reader:
        names = {m.name for m in reader.members_report().members}
    assert len(names & {name for name, _ in files}) >= 58


def test_a_v7_header_after_damage_in_an_intact_gzip_is_still_found() -> None:
    from tests.test_tar_salvage import _as_v7

    tar = _tar()
    raw = bytearray(tar.raw)
    names = tar.names
    for name in names[5:]:
        at = tar.offsets[name]
        raw[at : at + 512] = _as_v7(bytes(raw[at : at + 512]))
    lost = tar.offsets[names[8]]
    raw[lost : lost + 512] = b"x" * 512
    found = _tar_listing(io.BytesIO(gzip.compress(bytes(raw))), SALVAGE)
    assert set(names[9:]) <= set(found)


# -- damage to a member's first bytes ----------------------------------------------------


def test_a_member_with_no_magic_is_trailing_data(tmp_path: Path) -> None:
    """The stream ends cleanly before it, as without salvage: nothing is damaged, so
    nothing is searched."""
    blob, starts = _members("gzip")
    out = bytearray(blob)
    out[starts[3]] = 0
    seen: list[Diagnostic] = []
    path = _write(tmp_path, bytes(out))
    with open_archive(path, config=SALVAGE, on_diagnostic=seen.append) as reader:
        [member] = reader.members()
        assert reader.read(member) == DATA[: 3 * PART]
    assert _codes(seen, DiagnosticCode.ARCHIVE_TRAILING_DATA)


def test_a_member_with_a_damaged_method_is_unsupported(tmp_path: Path) -> None:
    """The listing is the default's; the read raises, as without salvage."""
    blob, starts = _members("gzip")
    out = bytearray(blob)
    out[starts[3] + 2] = 7
    path = _write(tmp_path, bytes(out))
    for config in (ArchiveyConfig(), SALVAGE):
        with open_archive(path, config=config) as reader:
            [member] = reader.members()
            with pytest.raises(UnsupportedFeatureError):
                reader.read(member)


def test_a_segment_that_ends_in_an_unsupported_member_is_listed(tmp_path: Path) -> None:
    _, starts = _members("gzip")
    out = bytearray(_damaged("gzip", 2))
    out[starts[6] + 2] = 7
    path = _write(tmp_path, bytes(out))
    with open_archive(path, config=SALVAGE) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        _, second, third = report.members
        assert second.size == 3 * PART
        assert reader.read(third) == DATA[7 * PART :]
        with reader.open(second) as stream:
            assert stream.read(3 * PART) == DATA[3 * PART : 6 * PART]
            with pytest.raises(UnsupportedFeatureError):
                stream.read()


def test_a_walk_goes_on_past_an_unsupported_member_after_damage(tmp_path: Path) -> None:
    """After damage, a member header archivey cannot decode is most likely damaged too:
    it ends its segment, and the walk goes on at the next member."""
    blob, parts = _tar_gz("gzip", 2)
    starts = list(itertools.accumulate((len(_plain(p)) for p in parts), initial=0))
    out = bytearray(blob)
    out[starts[5] + 2] = 7
    path = _write(tmp_path, bytes(out), "x.tar.gz")
    found = _tar_listing(path, SALVAGE)
    tar = _tar()
    for name in tar.names:
        start = tar.offsets[name]
        end = start + 512 + len(tar.contents[name])
        if all(end <= m * 60_000 or start >= (m + 1) * 60_000 for m in (2, 5)):
            assert found[name] == tar.contents[name], name
    with open_archive(path, format=ArchiveFormat.GZ, config=SALVAGE) as reader:
        report = reader.members_report()
        assert len(report.members) == 3
        assert reader.read(report.members[2]) == b"".join(parts[6:])
