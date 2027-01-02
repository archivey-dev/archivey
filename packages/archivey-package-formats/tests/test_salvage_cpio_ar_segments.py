"""Salvage step 6, PR 2b: CPIO and ar walks over the segments of a damaged
compressed stream (``openspec/changes/archive/2026-12-23-salvage-stream-segments``,
task 2.5).

Where a damaged bzip2 or xz block ends the decoded stream, the format API's walk
goes on in the next block that passes, as the TAR walk does: a later segment whose
decoded offset is not known is searched at every byte (a CPIO or ar header found
there realigns the walk for its chain); one whose offset the xz index gives counts in
decoded offsets at the archive's own step, and the walk goes on at the header it
expected when that header lies past the lost bytes.
"""

from __future__ import annotations

import bz2
import gzip
import io
import random
from pathlib import Path

import pytest
from archivey_package_formats import AR, CPIO

from archivey import ArchiveFormat, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode, SalvageLimits
from archivey.exceptions import CorruptionError
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.internal.streams.codecs.bzip2_blocks import BLOCK_MAGIC, find_markers
from archivey.types import StreamFormat, Verification
from tests.ar_samples import archive_with_offsets as _ar
from tests.cpio_samples import archive_with_offsets as _cpio, cpio
from tests.salvage_util import salvage_kwargs

CPIO_GZ = ArchiveFormat(CPIO.container, StreamFormat.GZIP)
CPIO_BZ2 = ArchiveFormat(CPIO.container, StreamFormat.BZIP2)
CPIO_XZ = ArchiveFormat(CPIO.container, StreamFormat.XZ)
AR_BZ2 = ArchiveFormat(AR.container, StreamFormat.BZIP2)
AR_XZ = ArchiveFormat(AR.container, StreamFormat.XZ)


def _text(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    words = [bytes(rng.choice(b"abcdefghij") for _ in range(6)) for _ in range(500)]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words) + b" "
    return bytes(out[:size])


def _files(count: int = 150) -> list[tuple[str, bytes]]:
    return [(f"dir/f{i:03d}.txt", _text(3000 + 7 * i, i)) for i in range(count)]


def _bz2_damaged(raw: bytes, *blocks: int) -> bytes:
    """``raw`` in 100 kB bzip2 blocks, 64 bytes zeroed in the middle of each block
    named."""
    blob = bytearray(bz2.compress(raw, 1))
    starts = [
        bit // 8
        for bit, magic, _crc in find_markers(bytes(blob), 0, 8 * len(blob))
        if magic == BLOCK_MAGIC
    ]
    assert len(starts) > max(blocks) + 1
    for block in blocks:
        middle = (starts[block] + starts[block + 1]) // 2
        blob[middle : middle + 64] = bytes(64)
    return bytes(blob)


def _xz_damaged(raw: bytes, *blocks: int, block: int) -> tuple[bytes, list[int]]:
    from tests.test_salvage_segments_xz import _stream

    blob, starts = _stream(raw, block=block)
    out = bytearray(blob)
    for index in blocks:
        middle = (starts[index][0] + starts[index + 1][0]) // 2
        out[middle : middle + 16] = bytes(16)
    return bytes(out), [decoded for _, decoded in starts]


def _listing(
    data: bytes, fmt: ArchiveFormat, **kwargs: object
) -> tuple[list[str], list[object], BaseException | None, dict[str, bytes]]:
    """Names, diagnostics' contexts, the listing's error, and each file's data."""
    salvage_kwargs(kwargs)
    with open_archive(io.BytesIO(data), format=fmt, **kwargs) as reader:  # type: ignore[call-overload]
        report = reader.members_report()
        names = [m.name for m in report.members]
        contents: dict[str, bytes] = {}
        for member in report.members:
            if not member.is_file:
                continue
            try:
                contents[member.name] = reader.read(member)
            except CorruptionError:
                # Its data runs into the lost bytes.
                pass
        contexts = [d.context for d in reader.diagnostics.retained]
        return names, contexts, report.error, contents


def _found(contexts: list[object]) -> dict[str, SalvageScanContext]:
    return {c.member_name: c for c in contexts if isinstance(c, SalvageScanContext)}


def _regions(contexts: list[object]) -> list[RegionSkippedContext]:
    return [c for c in contexts if isinstance(c, RegionSkippedContext)]


def test_a_cpio_bz2_walk_on_the_accelerator_goes_on_past_a_damaged_block(
    tmp_path: Path,
) -> None:
    pytest.importorskip("rapidgzip")
    raw, _ = _cpio(_files())
    path = tmp_path / "damaged.cpio.bz2"
    path.write_bytes(_bz2_damaged(raw, 1))
    config = ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON, salvage=SalvageLimits())
    with open_archive(path, format=CPIO_BZ2, config=config) as reader:
        names = [m.name for m in reader.members_report().members]
    expected = _listing(path.read_bytes(), CPIO_BZ2, salvage=True)[0]
    assert names == expected


def test_a_cpio_bz2_walk_goes_on_past_a_damaged_block() -> None:
    files = _files()
    raw, _ = _cpio(files)
    data = _bz2_damaged(raw, 1)
    names, _, error, _ = _listing(data, CPIO_BZ2)
    s_names, contexts, s_error, contents = _listing(data, CPIO_BZ2, salvage=True)
    assert isinstance(error, CorruptionError) and isinstance(s_error, CorruptionError)
    # Add-only: the default listing is a prefix of the salvage listing.
    assert s_names[: len(names)] == names
    later = s_names[len(names) :]
    assert later and later[-1] == files[-1][0]
    found = _found(contexts)
    by_name = dict(files)
    for name in later:
        assert found[name].segment == 2
        assert found[name].decoded_offset_known is False
        assert contents[name] == by_name[name]


def test_an_ar_bz2_walk_goes_on_past_a_damaged_block() -> None:
    files = _files()
    raw, _ = _ar(files)
    data = _bz2_damaged(raw, 1)
    names, _, _, _ = _listing(data, AR_BZ2)
    s_names, contexts, s_error, contents = _listing(data, AR_BZ2, salvage=True)
    assert isinstance(s_error, CorruptionError)
    assert s_names[: len(names)] == names
    later = s_names[len(names) :]
    assert later and later[-1] == "f149.txt"
    found = _found(contexts)
    by_name = {n.rsplit("/", 1)[-1]: d for n, d in files}
    for name in later:
        assert found[name].segment == 2
        assert contents[name] == by_name[name]


def test_a_cpio_xz_walk_past_a_damaged_block_keeps_decoded_offsets() -> None:
    files = _files()
    raw, offsets = _cpio(files)
    data, starts = _xz_damaged(raw, 2, block=100_000)
    names, contexts, error, _ = _listing(data, CPIO_XZ, salvage=True)
    assert isinstance(error, CorruptionError)
    later = [n for n in names if offsets[n] > starts[3]]
    assert later and later[-1] == files[-1][0]
    found = _found(contexts)
    for name in later:
        assert found[name].segment == 2
        assert found[name].decoded_offset_known is True
        assert found[name].offset == offsets[name]
    for region in _regions(contexts):
        if region.segment == 2:
            assert region.decoded_offset_known is True


def test_a_cpio_xz_walk_goes_on_at_the_expected_header() -> None:
    # One big member covers the damaged block: the header after it lies past the
    # lost bytes, and the walk reads it there without a search.
    rng = random.Random(3)
    files = [("head.bin", rng.randbytes(30_000)), ("big.bin", rng.randbytes(250_000))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2_000 + i)) for i in range(20)]
    raw, offsets = _cpio(files)
    data, starts = _xz_damaged(raw, 2, block=80_000)
    assert offsets["big.bin"] < starts[2] and offsets["tail00.bin"] > starts[3]
    names, contexts, _, contents = _listing(data, CPIO_XZ, salvage=True)
    assert names[-1] == "tail19.bin"
    found = _found(contexts)
    first = found["tail00.bin"]
    assert first.method == "stream_segment"
    assert first.unchecked == ()
    assert first.decoded_offset_known is True
    assert first.offset == offsets["tail00.bin"]
    # The walk goes on from it, with no search: each later member's position is
    # as checked as the first one's.
    for index in range(1, 20):
        context = found[f"tail{index:02d}.bin"]
        assert context.offset == offsets[context.member_name]
        assert context.method == "stream_segment", context
        assert "position" not in context.unchecked, context
    assert contents["tail05.bin"] == dict(files)["tail05.bin"]
    assert not [r for r in _regions(contexts) if r.segment == 2]


@pytest.mark.parametrize("pad", [0, 1], ids=["even", "odd"])
def test_an_ar_xz_walk_goes_on_at_the_expected_header(pad: int) -> None:
    # As for CPIO: the header after the big member lies past the lost bytes. An
    # odd-sized member's pad byte is the read that meets the damage, and the
    # header the walk expects is the byte after it.
    rng = random.Random(4)
    files = [
        ("head.bin", rng.randbytes(30_000 + pad)),
        ("big.bin", rng.randbytes(250_000 + pad)),
    ]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2_000 + i)) for i in range(20)]
    raw, offsets = _ar(files)
    data, starts = _xz_damaged(raw, 2, block=80_000)
    assert offsets["big.bin"] < starts[2] and offsets["tail00.bin"] > starts[3]
    names, contexts, _, _ = _listing(data, AR_XZ, salvage=True)
    assert names[-1] == "tail19.bin"
    found = _found(contexts)
    for index in range(20):
        context = found[f"tail{index:02d}.bin"]
        assert context.offset == offsets[context.member_name]
        assert context.method == "stream_segment", context
        assert "position" not in context.unchecked, context
    assert not [r for r in _regions(contexts) if r.segment == 2]


def test_an_intact_cpio_bz2_lists_the_same_in_salvage_mode() -> None:
    raw, _ = _cpio(_files(40))
    data = bz2.compress(raw, 1)
    names, _, error, _ = _listing(data, CPIO_BZ2)
    s_names, contexts, s_error, _ = _listing(data, CPIO_BZ2, salvage=True)
    assert error is None and s_error is None
    assert s_names == names
    assert not _found(contexts)


def test_a_cpio_walk_started_over_lists_what_the_first_walk_listed() -> None:
    # A callback interrupts at the first found member and discards the walk: the walk
    # started over unmounts the later segments and finds them again.
    from archivey import DiagnosticCode
    from archivey.diagnostics import Diagnostic

    files = _files()
    raw, _ = _cpio(files)
    data = _bz2_damaged(raw, 1)
    first, _, first_error, _ = _listing(data, CPIO_BZ2, salvage=True)
    with open_archive(
        io.BytesIO(data), format=CPIO_BZ2, **salvage_kwargs({"salvage": True})
    ) as fresh:  # type: ignore[call-overload]
        fresh.members_report()
        fresh_spent = fresh._salvage_mode.searched_bytes
    raised: list[Diagnostic] = []

    def stop_once(diagnostic: Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.MEMBER_FOUND_BY_SCAN and not raised:
            raised.append(diagnostic)
            # An interrupt discards the walk; a caller's own error stops the
            # listing for good.
            raise KeyboardInterrupt

    kwargs = salvage_kwargs({"salvage": True, "on_diagnostic": stop_once})
    with open_archive(io.BytesIO(data), format=CPIO_BZ2, **kwargs) as reader:  # type: ignore[call-overload]
        with pytest.raises(KeyboardInterrupt):
            reader.members_report()
        report = reader.members_report()
        segments = reader._salvage_segments
        assert segments is not None
        # One later segment's stream charged, not one per walk.
        assert segments._kept == 1
        searched = segments.stream.count
        spent = reader._salvage_mode.searched_bytes
        regions = [
            (r.reason, r.offset, r.segment)
            for r in _regions([d.context for d in reader.diagnostics.retained])
        ]
    assert raised
    assert [m.name for m in report.members] == first
    assert type(report.error) is type(first_error)
    assert searched == 2
    assert any(r[0] == "undecodable" for r in regions)
    # The walk started over searched for segment 2 again and paid for it: its
    # search budget spent what a fresh walk's does.
    assert spent == fresh_spent


def test_closing_a_cpio_reader_closes_every_segment_stream() -> None:
    raw, _ = _cpio(_files())
    data = _bz2_damaged(raw, 1)
    kwargs = salvage_kwargs({"salvage": True})
    reader = open_archive(io.BytesIO(data), format=CPIO_BZ2, **kwargs)  # type: ignore[call-overload]
    with reader:
        reader.members_report()
        segments = reader._salvage_segments.stream
        assert segments.count >= 2
        later = list(segments._streams[1:])
    assert segments.closed
    assert all(stream.closed for stream in later)


def test_without_salvage_a_cpio_bz2_reads_as_before() -> None:
    raw, _ = _cpio(_files())
    data = _bz2_damaged(raw, 1)
    with open_archive(io.BytesIO(data), format=CPIO_BZ2) as reader:
        assert reader._salvage_segments is None


def test_later_segment_cpio_members_are_not_verify_failures_for_the_stream_check() -> (
    None
):
    # A later segment cannot reach bzip2's combined CRC (design §9): its members are
    # failures of verify_all() only when their own read fails.
    files = _files()
    raw, _ = _cpio(files)
    data = _bz2_damaged(raw, 1)
    names, _, _, _ = _listing(data, CPIO_BZ2)
    s_names, _, _, s_contents = _listing(data, CPIO_BZ2, salvage=True)
    later = {n for n in s_names[len(names) :] if n in s_contents}
    assert later
    kwargs = salvage_kwargs({"salvage": True})
    with open_archive(io.BytesIO(data), format=CPIO_BZ2, **kwargs) as reader:  # type: ignore[call-overload]
        report = reader.verify_all()
    failed = {member.name for member, _error in report.failures}
    assert not failed & later


def test_every_cpio_member_past_any_damaged_xz_block_is_listed() -> None:
    # The sweep: one damaged block at each position. Every member whose header and
    # data the damage left whole is listed, at its own decoded offset, and reads
    # back whole.
    files = _files()
    raw, offsets = _cpio(files)
    by_name = dict(files)
    _, starts = _xz_damaged(raw, block=100_000)
    for index in range(len(starts) - 1):
        data, _ = _xz_damaged(raw, index, block=100_000)
        lo, hi = starts[index], starts[index + 1]
        whole = {
            n
            for n, d in files
            if offsets[n] + 110 + len(n) + 1 + len(d) + 8 <= lo or offsets[n] >= hi
        }
        names, contexts, _, contents = _listing(data, CPIO_XZ, salvage=True)
        assert whole <= set(names), index
        for name in whole:
            assert contents[name] == by_name[name], (index, name)
        for context in _found(contexts).values():
            assert context.offset == offsets[context.member_name], (index, context)


@pytest.mark.parametrize(
    ("container", "codec", "blocks", "block"),
    [
        ("cpio", "xz", (1,), 60_000),
        ("ar", "xz", (3,), 60_000),
        ("cpio", "bz2", (1, 3), None),
        ("ar", "bz2", (1, 3), None),
        ("cpio", "xz", (1, 4), 100_000),
    ],
)
def test_a_short_read_before_the_damage_still_ends_the_segment(
    container: str, codec: str, blocks: tuple[int, ...], block: int | None
) -> None:
    # A segment's decoder can hand back the good bytes before its damage as a short
    # read and raise only on the next one. The search takes a short read as the
    # layer's end only where the layer ends: past each damaged block the walk goes
    # on to the archive's last member.
    files = _files(400)
    raw, _ = (_cpio if container == "cpio" else _ar)(files)
    if codec == "xz":
        assert block is not None
        data, _ = _xz_damaged(raw, *blocks, block=block)
        fmt = CPIO_XZ if container == "cpio" else AR_XZ
    else:
        data = _bz2_damaged(raw, *blocks)
        fmt = CPIO_BZ2 if container == "cpio" else AR_BZ2
    names, _, error, _ = _listing(data, fmt, salvage=True)
    assert isinstance(error, CorruptionError)
    assert names[-1].rsplit("/", 1)[-1] == "f399.txt", names[-3:]


@pytest.mark.parametrize("codec", ["xz", "bz2"])
@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_a_size_past_the_damage_ends_in_a_report_not_a_ratio_refusal(
    container: str, codec: str
) -> None:
    # ``big.bin`` claims about 4 GB and its data runs into the damage. The skip past
    # its data stops at the damage and leaves the stream at the claimed end; the
    # walk's next read there meets the damage again, not a seek that counts the
    # bytes it passes against the ratio limit. Salvage stays add-only: a report
    # with the damage error, at least the default listing.
    rng = random.Random(3)
    files = [("head.bin", rng.randbytes(30_000)), ("big.bin", rng.randbytes(250_000))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2_000 + i)) for i in range(20)]
    raw, offsets = (_cpio if container == "cpio" else _ar)(files)
    out = bytearray(raw)
    at = offsets["big.bin"]
    if container == "cpio":
        out[at + 54 : at + 62] = b"F0000000"
        fmt = CPIO_XZ if codec == "xz" else CPIO_BZ2
    else:
        out[at + 48 : at + 58] = b"4026531840"
        fmt = AR_XZ if codec == "xz" else AR_BZ2
    if codec == "xz":
        data, _ = _xz_damaged(bytes(out), 2, block=80_000)
    else:
        data = _bz2_damaged(bytes(out), 1)
    names, _, error, _ = _listing(data, fmt)
    s_names, _, s_error, _ = _listing(data, fmt, salvage=True)
    assert isinstance(error, CorruptionError)
    assert isinstance(s_error, CorruptionError), s_error
    assert s_names[: len(names)] == names
    # The damage error raised again still says where it was first raised.
    assert s_error.__cause__ is not None


def test_headers_before_the_damage_in_a_short_search_window_are_found() -> None:
    # Segment 2 starts inside ``big1.bin``; the search's window there runs into the
    # next damage after the ``s`` members' headers. The search sees the bytes before
    # the damage and finds them, and still meets the damage and goes on past it.
    rng = random.Random(8)
    files = [("head.bin", rng.randbytes(3_000)), ("big1.bin", rng.randbytes(292_000))]
    files += [(f"s{i:02d}.bin", _text(1_500, i)) for i in range(8)]
    files += [(f"t{i:03d}.bin", _text(3_000, 100 + i)) for i in range(80)]
    raw, _ = _cpio(files)
    data = _bz2_damaged(raw, 1, 3)
    names, _, error, _ = _listing(data, CPIO_BZ2, salvage=True)
    assert isinstance(error, CorruptionError)
    assert "s00.bin" in names
    assert names[-1] == "t079.bin"


@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_a_damaged_first_block_still_lists_the_later_blocks_members(
    container: str,
) -> None:
    # The first bzip2 block holds the archive's start (ar's magic): its damage
    # raises before any header is read, and the walk still searches the later
    # blocks.
    files = _files()
    raw, _ = (_cpio if container == "cpio" else _ar)(files)
    data = _bz2_damaged(raw, 0)
    fmt = CPIO_BZ2 if container == "cpio" else AR_BZ2
    names, _, error, _ = _listing(data, fmt, salvage=True)
    assert isinstance(error, CorruptionError)
    assert names and names[-1].rsplit("/", 1)[-1] == "f149.txt", names[-3:]


def test_an_expected_header_the_parser_rejects_sends_the_search_to_the_segment_start() -> (
    None
):
    # ``big.bin``'s size points at ``tail05.bin``'s header past the lost bytes. That
    # header passes the search's light check but names a 999 999-byte BSD name, so
    # the walk's parse rejects it: the search then runs from the segment's first
    # byte, and the intact members before it are listed.
    rng = random.Random(3)
    files = [("head.bin", rng.randbytes(30_000)), ("big.bin", rng.randbytes(250_000))]
    files += [(f"tail{i:02d}.bin", rng.randbytes(2_000 + 2 * i)) for i in range(20)]
    raw, offsets = _ar(files)
    out = bytearray(raw)
    big, target = offsets["big.bin"], offsets["tail05.bin"]
    out[big + 48 : big + 58] = b"%-10d" % (target - big - 60)
    out[target : target + 16] = b"#1/999999".ljust(16)
    data, starts = _xz_damaged(bytes(out), 2, block=80_000)
    assert big < starts[2] and offsets["tail00.bin"] > starts[3]
    names, _, error, _ = _listing(data, AR_XZ, salvage=True)
    assert isinstance(error, CorruptionError)
    expected = [f"tail{i:02d}.bin" for i in range(20) if i != 5]
    assert [n for n in names if n.startswith("tail")] == expected


@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_a_later_segments_block_checks_raise_its_members_to_checksum(
    container: str,
) -> None:
    # A later segment cannot reach the stream's whole-stream check, but its own
    # blocks' checks cover its members' data: those members are CHECKSUM, as a
    # TAR walk's are.

    files = _files()
    raw, offsets = (_cpio if container == "cpio" else _ar)(files)
    data, starts = _xz_damaged(raw, 2, block=100_000)
    fmt = CPIO_XZ if container == "cpio" else AR_XZ
    kwargs = salvage_kwargs({"salvage": True})
    with open_archive(io.BytesIO(data), format=fmt, **kwargs) as reader:  # type: ignore[call-overload]
        members = reader.members_report().members
        later = [
            m
            for m in members
            if m.is_file
            and offsets[m.name.rsplit("/", 1)[-1] if container == "ar" else m.name]
            > starts[3]
        ]
        assert later
        for member in later:
            assert member.verifiable is Verification.CHECKSUM, member.name


def test_raising_later_segment_members_costs_linear_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Many small members in one checked block of a later segment: each listed
    # member tests only the ranges checked since the last one, not every member
    # still waiting, so the level checks grow with the member count, not its
    # square.
    from archivey.internal.streams.checked_spans import CheckedSpans

    count = 3000
    # Block 0 (damaged) holds the large files; every small one is in block 1.
    head = [(f"h{i:02d}", _text(20_000, i)) for i in range(21)]
    raw, _offsets = _cpio(head + [(f"s{i:04d}", b"x") for i in range(count)])
    data, _starts = _xz_damaged(raw, 0, block=400_000)
    calls = 0
    covers = CheckedSpans.covers

    def counting(self: CheckedSpans, start: int, end: int) -> bool:
        nonlocal calls
        calls += 1
        return covers(self, start, end)

    monkeypatch.setattr(CheckedSpans, "covers", counting)
    kwargs = salvage_kwargs({"salvage": True})
    with open_archive(io.BytesIO(data), format=CPIO_XZ, **kwargs) as reader:  # type: ignore[call-overload]
        members = reader.members_report().members
    small = [m for m in members if m.name.startswith("s")]
    assert len(small) > count // 2
    assert any(m.verifiable is Verification.CHECKSUM for m in small)
    assert calls < 6 * count, calls


@pytest.mark.parametrize(
    ("container", "block"),
    [("cpio", 80_001), ("cpio", 80_002), ("ar", 80_001), ("ar", 80_003)],
)
def test_searches_in_a_known_segment_keep_the_decoded_streams_alignment(
    container: str, block: int
) -> None:
    # Blocks whose decoded starts are not a multiple of the format's step: a header
    # found in a later segment names the alignment in the decoded stream's offsets,
    # so a later known segment's aligned search still finds its headers. Block 0
    # is lost from its start, so the first header any search finds is in block 1.
    from tests.test_salvage_segments_xz import _stream

    raw, offsets = (_cpio if container == "cpio" else _ar)(_files(200))
    blob, starts = _stream(raw, block=block)
    out = bytearray(blob)
    out[starts[0][0] + 20 : starts[0][0] + 36] = bytes(16)
    middle = (starts[2][0] + starts[3][0]) // 2
    out[middle : middle + 16] = bytes(16)
    fmt = CPIO_XZ if container == "cpio" else AR_XZ
    names, _contexts, error, _contents = _listing(bytes(out), fmt, salvage=True)
    assert isinstance(error, CorruptionError)
    short = {n.rsplit("/", 1)[-1] if container == "ar" else n: n for n in names}
    after = [n for n, at in offsets.items() if at > starts[3][1] + 3200]
    assert after
    assert [n for n in after if n not in short] == []


def test_a_size_past_the_segment_span_does_not_go_on_in_the_next_segment() -> None:
    # afio's large header has 64-bit sizes: one that points past the first
    # segment's span lands in the next segment's offsets. The walk does not go on
    # at the header there, which would skip the headers before it; the search
    # runs from that segment's first byte.
    from tests.cpio_samples import (
        afio_large_member as _afio_large_member,
        odc_member as _odc,
    )

    block = 80_000
    first = bytearray(_afio_large_member(b"big", b"x" * 10, ino=999, uid=0))
    out = bytearray(first)
    offsets = {}
    for ino, (name, data) in enumerate(_files(120), 1):
        offsets[name] = len(out)
        out += _odc(name, data, ino)
    out += _odc("TRAILER!!!", b"", 0)
    target = next(at for at in offsets.values() if at > block + 30_000)
    # Its data ends at ``target``'s place in segment 2, counted from 2**48.
    size = (1 << 48) + target - block - (len(first) - 10)
    out[99:115] = b"%016X" % size
    data, starts = _xz_damaged(bytes(out), 0, block=block)
    names, _contexts, error, _contents = _listing(data, CPIO_XZ, salvage=True)
    assert isinstance(error, CorruptionError)
    second = [n for n, at in offsets.items() if starts[1] <= at < starts[2] - 3200]
    assert len(second) > 10
    assert [n for n in second if n not in names] == []


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_a_file_is_checksum_verified_once_its_blocks_pass(
    container: str, streaming: bool
) -> None:
    # As a compressed TAR's files are: without waiting for the archive's end.
    raw, _offsets = (_cpio if container == "cpio" else _ar)(_files())
    fmt = CPIO_BZ2 if container == "cpio" else AR_BZ2
    data = bz2.compress(raw, 1)
    with open_archive(io.BytesIO(data), format=fmt, streaming=streaming) as reader:
        seen = []
        for member, stream in reader.stream_members():
            if stream is not None:
                assert member.verifiable is Verification.CHECKSUM
                stream.read()
                seen.append(member)
            if len(seen) == 120:
                break
        levels = [m.verified for m in seen]
    # The last few are in the block the walk is in, whose check has not run.
    assert set(levels[:60]) == {Verification.CHECKSUM}


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("container", ["cpio", "ar"])
def test_files_the_blocks_before_damage_raised_are_still_failures(
    container: str, streaming: bool
) -> None:
    # Only the check at the stream's end shows that no block is missing, and the
    # damage keeps it from running: as in a compressed TAR, the files keep CHECKSUM
    # and verify_all() returns them.
    raw, _offsets = (_cpio if container == "cpio" else _ar)(_files())
    fmt = CPIO_BZ2 if container == "cpio" else AR_BZ2
    data = _bz2_damaged(raw, 3)
    with open_archive(io.BytesIO(data), format=fmt, streaming=streaming) as reader:
        report = reader.verify_all()
        files = [m for m in reader.members_report().members if m.is_file]
    raised = [m for m in files if m.verified is Verification.CHECKSUM]
    assert len(raised) > 50
    failed = {id(m) for m, _error in report.failures}
    assert {id(m) for m in files} <= failed


@pytest.mark.parametrize(
    ("streaming", "list_first"), [(False, False), (False, True), (True, False)]
)
@pytest.mark.parametrize("codec", ["gz", "bz2"])
def test_a_files_own_sum_is_checked_though_the_codecs_checks_pass(
    codec: str, streaming: bool, list_first: bool
) -> None:
    # The codec's checks cover the bytes that were compressed. A CRC CPIO's own sum
    # shows that those were wrong already, so passing the first must not leave the
    # second unread.
    raw, _offsets = cpio("crc", [("a", b"first data"), ("b", b"second data")])
    at = raw.index(b"first data")
    raw = raw[:at] + b"F" + raw[at + 1 :]
    if codec == "gz":
        data, fmt = gzip.compress(raw), CPIO_GZ
    else:
        data, fmt = bz2.compress(raw), CPIO_BZ2
    with open_archive(io.BytesIO(data), format=fmt, streaming=streaming) as reader:
        if list_first:
            reader.members_report()
        report = reader.verify_all()
        by_name = {m.name: m for m in reader.members_report().members}
    assert [m.name for m, _error in report.failures] == ["a"]
    assert "cpio-crc" in str(report.failures[0][1])
    assert by_name["a"].verified is not Verification.CHECKSUM
    assert by_name["b"].verified is Verification.CHECKSUM
