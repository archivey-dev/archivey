"""TAR in salvage mode (``ArchiveyConfig(salvage=...)``,
``openspec/changes/archive/2026-12-06-salvage-mode`` design decisions 4, 5, 6 and 9).

Where the default walk ends on damage, the walk searches forward one 512-byte block at
a time for a header whose checksum passes and whose magic is ``ustar``. It lists each
member it finds, flagged with ``MEMBER_FOUND_BY_SCAN``, and the pass still ends in the
default's error. The damaged copies are made here from archives ``tarfile`` writes;
the GNU tar comparison runs where GNU tar is installed.
"""

from __future__ import annotations

import base64
import bz2
import gzip
import io
import logging
import lzma
import random
import re
import shutil
import subprocess
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    open_archive,
)
from archivey.config import DecoderLimits, ListingLimits, SalvageLimits
from archivey.diagnostics import Diagnostic
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    FormatDetectionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.formats import ForwardStream
from archivey.internal.backends.tar import parser as tar_parser
from archivey.internal.backends.tar.parser import (
    BLOCKSIZE,
    TarEnd,
    TarEndKind,
    TarEntry,
    TarWalker,
    passes_header_search,
    tar_header_search,
)
from archivey.internal.callback_scope import own_refusal
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
)
from archivey.internal.diagnostics_collector import collector_from_config
from archivey.internal.salvage import WINDOW_SIZE, SalvageState
from tests.conftest import requires, requires_for, requires_zstd
from tests.salvage_util import SALVAGE, salvage_kwargs, with_salvage

# ---------------------------------------------------------------------------
# Building and damaging archives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tar:
    data: bytes
    names: list[str]
    # Where each member's chain (its first header) starts.
    offsets: list[int]
    contents: dict[str, bytes]


def _build(
    count: int = 30,
    *,
    seed: int = 1,
    fmt: int = tarfile.GNU_FORMAT,
    max_size: int = 12_000,
    names: list[str] | None = None,
) -> _Tar:
    rng = random.Random(seed)
    buf = io.BytesIO()
    contents: dict[str, bytes] = {}
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as tar:
        for index in range(count):
            name = names[index] if names else f"dir/file{index:02d}.bin"
            content = rng.randbytes(rng.randrange(0, max_size))
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mtime = 1_700_000_000
            tar.addfile(info, io.BytesIO(content))
            contents[name] = content
    data = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = tar.getmembers()
    return _Tar(data, [m.name for m in members], [m.offset for m in members], contents)


# Zeroed regions start this far into the block they hit, so a header there fails its
# checksum. Zeros from a block's start read as the end-of-archive marker, and what
# follows the marker is hidden content, a later step
# (test_zeros_from_a_header_start_read_as_the_end).
_INTO_BLOCK = 100


def _zeroed(data: bytes, offset: int, length: int = 4096) -> bytes:
    offset += _INTO_BLOCK
    return data[:offset] + bytes(length) + data[offset + length :]


def _flipped(data: bytes, *offsets: int) -> bytes:
    out = bytearray(data)
    for offset in offsets:
        out[offset] ^= 0x41
    return bytes(out)


def _with_size(data: bytes, header: int, size: int) -> bytes:
    """``data`` with the header at ``header`` given ``size``, its checksum fixed."""
    block = bytearray(data[header : header + BLOCKSIZE])
    block[124:136] = b"%011o\x00" % size
    block[148:156] = b" " * 8
    block[148:156] = b"%06o\x00 " % sum(block)
    return data[:header] + bytes(block) + data[header + BLOCKSIZE :]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass
class _Listing:
    members: list[tuple[str, int | None, bytes | None]]
    diagnostics: list[Diagnostic]
    error: BaseException | None

    @property
    def names(self) -> list[str]:
        return [name for name, _, _ in self.members]

    def of(self, code: DiagnosticCode) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.code is code]

    def found(self) -> dict[str, SalvageScanContext]:
        out: dict[str, SalvageScanContext] = {}
        for d in self.of(DiagnosticCode.MEMBER_FOUND_BY_SCAN):
            assert isinstance(d.context, SalvageScanContext)
            out[d.context.member_name] = d.context
        return out

    def regions(self) -> list[RegionSkippedContext]:
        out = []
        for d in self.of(DiagnosticCode.ARCHIVE_REGION_SKIPPED):
            assert isinstance(d.context, RegionSkippedContext)
            out.append(d.context)
        return out


def _list(source: object, **kwargs: object) -> _Listing:
    """The members the reader lists (name, size, bytes read back), its diagnostics,
    and the error that ended the listing."""
    if isinstance(source, bytes):
        source = io.BytesIO(source)
    salvage_kwargs(kwargs)
    with open_archive(source, **kwargs) as reader:  # type: ignore[call-overload]
        report = reader.members_report()
        members = []
        for member in report.members:
            content = None
            if member.is_file:
                try:
                    content = reader.read(member)
                except ArchiveyError:
                    content = None
            members.append((member.name, member.size, content))
        return _Listing(members, list(reader.diagnostics.retained), report.error)


def _list_forward(source: bytes) -> _Listing:
    """``_list`` in salvage mode of a makeself archive whose TAR reader gets a stream
    that reads forward only, as a format's reader gives ``open_nested`` for data it
    decodes itself. The makeself reader gives one when ``take_watched`` has no view."""
    with mock.patch.object(ForwardStream, "take_watched", _no_view):
        return _list(source, salvage=True)


def _no_view(*args: object, **kwargs: object) -> None:
    return None


def _pass(
    source: object, **kwargs: object
) -> tuple[list[tuple[str, bytes | None]], BaseException | None]:
    """The members ``stream_members()`` gives on a random-access reader, with bytes."""
    if isinstance(source, bytes):
        source = io.BytesIO(source)
    seen: list[tuple[str, bytes | None]] = []
    error: BaseException | None = None
    salvage_kwargs(kwargs)
    with open_archive(source, **kwargs) as reader:  # type: ignore[call-overload]
        try:
            for member, stream in reader.stream_members():
                seen.append((member.name, None if stream is None else stream.read()))
        except CorruptionError as exc:
            error = exc
    return seen, error


def _key(d: Diagnostic) -> tuple[object, ...]:
    return (d.code, d.context)


def _assert_add_only(default: _Listing, salvage: _Listing) -> None:
    """Q2 / design decision 5: the default listing is a prefix of the salvage one,
    member by member, and the default's diagnostics are among the salvage ones
    (the damage error's message adds a salvage note, so messages are not compared)."""
    assert salvage.members[: len(default.members)] == default.members
    salvage_keys = [_key(d) for d in salvage.diagnostics]
    for d in default.diagnostics:
        assert _key(d) in salvage_keys, d
    assert type(salvage.error) is type(default.error)


def _assert_found_are_real(tar: _Tar, listing: _Listing, start: int = 0) -> None:
    """Every member listed from ``start`` on is one of the archive's own, with its
    own bytes when it is confirmed."""
    found = listing.found()
    for name, size, content in listing.members[start:]:
        assert name in tar.contents, name
        if found.get(name, None) is None or found[name].confirmed:
            assert size == len(tar.contents[name])
            assert content == tar.contents[name]


# ---------------------------------------------------------------------------
# find_header
# ---------------------------------------------------------------------------


def _as_v7(header: bytes, checksum: bytes = b"%06o\x00 ") -> bytes:
    """``header`` (one block) with no magic, its checksum field ``checksum`` % sum."""
    block = bytearray(header[:BLOCKSIZE])
    block[257:265] = bytes(8)
    block[148:156] = b" " * 8
    block[148:156] = (checksum % sum(block)).ljust(8, b"\x00")
    return bytes(block)


def test_find_header_takes_ustar_gnu_and_v7_headers_on_block_boundaries() -> None:
    gnu = _build(2, fmt=tarfile.GNU_FORMAT).data
    ustar = _build(2, fmt=tarfile.USTAR_FORMAT).data
    v7_block = _as_v7(ustar)
    assert passes_header_search(gnu[:BLOCKSIZE])
    assert passes_header_search(ustar[:BLOCKSIZE])
    assert passes_header_search(v7_block)
    assert not passes_header_search(bytes(BLOCKSIZE))
    # A bad checksum fails, whatever the magic.
    assert not passes_header_search(_flipped(gnu[:BLOCKSIZE], 10))
    assert not passes_header_search(_flipped(v7_block, 10))

    find = tar_header_search().find_header
    for header in (gnu[:BLOCKSIZE], v7_block):
        window = bytes(3 * BLOCKSIZE) + header
        assert find(window, 0, len(window)) == 3 * BLOCKSIZE
        assert find(window, 4 * BLOCKSIZE, len(window)) is None
        # Off a block boundary, a header is not seen.
        off = bytes(100) + header + bytes(BLOCKSIZE)
        assert find(off, 0, len(off)) is None
        # A header at ``stop`` or past it is not examined, though the window holds
        # it.
        assert find(window, 0, 3 * BLOCKSIZE) is None
        assert find(window, 0, 3 * BLOCKSIZE + 1) == 3 * BLOCKSIZE
    # "ustar" in data before the header does not hide it.
    junk = bytearray(2 * BLOCKSIZE)
    junk[300:305] = b"ustar"
    junk[257:262] = b"ustar"
    assert find(bytes(junk) + gnu[:BLOCKSIZE], 0, 3 * BLOCKSIZE) == 2 * BLOCKSIZE
    # The first header of either kind, whichever comes first.
    both = bytes(BLOCKSIZE) + v7_block + gnu[:BLOCKSIZE]
    assert find(both, 0, len(both)) == BLOCKSIZE
    both = bytes(BLOCKSIZE) + gnu[:BLOCKSIZE] + v7_block
    assert find(both, 0, len(both)) == BLOCKSIZE
    assert find(both, 2 * BLOCKSIZE, len(both)) == 2 * BLOCKSIZE


@pytest.mark.parametrize(
    "checksum",
    [b"%06o\x00 ", b"%6o\x00 ", b"%07o\x00", b"%07o ", b"\x00%06o ", b"%o\x00"],
)
def test_a_v7_header_passes_in_each_spelling_writers_give_its_checksum(
    checksum: bytes,
) -> None:
    # GNU tar and tarfile write "%06o\0 ", v7 and others leading spaces, a
    # seventh digit, or the digits alone; the walk reads each the same way.
    block = _as_v7(_build(1, fmt=tarfile.USTAR_FORMAT).data, checksum)
    assert passes_header_search(block)
    window = bytes(BLOCKSIZE) + block
    assert tar_header_search().find_header(window, 0, len(window)) == BLOCKSIZE


def _with_field(block: bytes, lo: int, hi: int, value: bytes) -> bytes:
    """The v7 ``block`` with bytes ``lo``..``hi`` set to ``value``, checksum fixed."""
    out = bytearray(block)
    out[lo:hi] = value.ljust(hi - lo, b"\x00")
    return _as_v7(bytes(out))


@pytest.mark.parametrize(
    ("lo", "hi", "value"),
    [
        (124, 136, b"\x80" + (5).to_bytes(11, "big")),  # base-256 size
        (100, 108, b"\xff" * 8),  # base-256 mode
        (108, 116, b""),  # an empty uid: no digits
        (136, 148, b"12x45670123"),  # not octal
        (116, 124, b" 9"),  # 9 is not octal
    ],
)
def test_a_block_with_no_magic_needs_octal_number_fields(
    lo: int, hi: int, value: bytes
) -> None:
    # Its checksum matches, but a field a v7 writer always fills with octal text
    # holds something else: the search does not take it (davi, 2026-11-26).
    block = _with_field(_as_v7(_build(1, fmt=tarfile.USTAR_FORMAT).data), lo, hi, value)
    assert not passes_header_search(block)
    window = bytes(BLOCKSIZE) + block
    assert tar_header_search().find_header(window, 0, len(window)) is None


def test_a_v7_checksum_field_must_be_octal_text() -> None:
    # A base-256 checksum, as a block that sums to it might hold, is not text.
    plain = _as_v7(_build(1, fmt=tarfile.USTAR_FORMAT).data)
    out = bytearray(plain)
    out[148:156] = b"\x80" + int(plain[148:154], 8).to_bytes(7, "big")
    assert not passes_header_search(bytes(out))


# ---------------------------------------------------------------------------
# The damage corpus
# ---------------------------------------------------------------------------


def _corpus() -> list[tuple[str, bytes, _Tar]]:
    tar = _build(30)
    data, offsets = tar.data, tar.offsets
    big = _build(40, seed=2, max_size=20_000)
    cases = [
        ("cut_mid_data", data[: offsets[12] + 700], tar),
        ("cut_mid_header", data[: offsets[12] + 200], tar),
    ]
    for index in (3, 11, 20):
        cases.append((f"zeroed_at_header_{index}", _zeroed(data, offsets[index]), tar))
    for offset in (5000, 70_000):
        cases.append((f"zeroed_at_{offset}", _zeroed(data, offset), tar))
    cases.append(
        ("magic_flipped_7", _flipped(data, offsets[7] + 257, offsets[7] + 258), tar)
    )
    cases.append(("size_too_small_9", _with_size(data, offsets[9], 1), tar))
    gap = offsets[15] + 1000
    cases.append(("deleted_64k", big.data[:gap] + big.data[gap + 65536 :], big))
    # A found member that nothing confirms: the header after it is damaged too.
    small = _build(20, max_size=3000)
    unconfirmed = _zeroed(small.data, small.offsets[4], BLOCKSIZE)
    unconfirmed = _flipped(unconfirmed, small.offsets[6] + 257, small.offsets[6] + 258)
    cases.append(("unconfirmed", unconfirmed, small))
    return cases


_CORPUS = _corpus()


@pytest.mark.parametrize(("name", "data", "tar"), _CORPUS, ids=[c[0] for c in _CORPUS])
def test_salvage_is_add_only_on_the_damage_corpus(
    name: str, data: bytes, tar: _Tar
) -> None:
    default = _list(data)
    salvage = _list(data, salvage=True)
    _assert_add_only(default, salvage)
    _assert_found_are_real(tar, salvage, start=len(default.members))
    # Listed in archive order, each name once.
    order = [tar.names.index(n) for n in salvage.names]
    assert order == sorted(order)
    assert len(set(salvage.names)) == len(salvage.names)
    # Every added member is flagged; no default member is.
    found = salvage.found()
    assert list(found) == salvage.names[len(default.members) :]


def test_a_cut_adds_nothing() -> None:
    tar = _build(10)
    data = tar.data[: tar.offsets[6] + 700]
    default = _list(data)
    salvage = _list(data, salvage=True)
    assert salvage.members == default.members
    assert not salvage.found() and not salvage.regions()


def test_4k_zeroed_lists_every_member_after_it_flagged_and_confirmed() -> None:
    tar = _build(30)
    start = tar.offsets[10]
    data = _zeroed(tar.data, start)
    salvage = _list(data, salvage=True)
    first_after = next(
        i for i, o in enumerate(tar.offsets) if o >= start + _INTO_BLOCK + 4096
    )
    # The member whose header was zeroed is lost; every one after the zeroed
    # region is listed.
    expected = tar.names[:10] + tar.names[first_after:]
    assert salvage.names == expected
    found = salvage.found()
    # Every added member is flagged: the one the search found, and those the walk
    # reached after it.
    assert list(found) == tar.names[first_after:]
    assert all(c.confirmed for c in found.values())
    assert found[tar.names[first_after]].offset == tar.offsets[first_after]
    assert found[tar.names[first_after]].unchecked == ("position",)
    [region] = salvage.regions()
    assert region.offset == start
    assert region.length == tar.offsets[first_after] - start
    assert region.reason == "no_header" and region.layer == "archive"
    assert isinstance(salvage.error, CorruptionError)
    assert "salvage mode searched past it" in str(salvage.error)
    _assert_found_are_real(tar, salvage)


def test_zeros_from_a_header_start_read_as_the_end() -> None:
    """An intact end marker and a zeroed header look the same; the default's zero
    block is its clean end, so salvage adds nothing after it in this step."""
    tar = _build(20)
    data = tar.data[: tar.offsets[8]] + bytes(4096) + tar.data[tar.offsets[8] + 4096 :]
    default = _list(data)
    salvage = _list(data, salvage=True)
    assert salvage.members == default.members
    assert not salvage.found() and not salvage.regions()


def test_later_damage_starts_a_new_search() -> None:
    tar = _build(30)
    data = _zeroed(_zeroed(tar.data, tar.offsets[5], 1024), tar.offsets[20], 1024)
    salvage = _list(data, salvage=True)
    assert len(salvage.regions()) == 2
    assert list(salvage.found()) == salvage.names[5:]
    _assert_found_are_real(tar, salvage)
    assert tar.names[20] not in salvage.names and tar.names[5] not in salvage.names


def test_size_field_damage_without_salvage_reads_as_today() -> None:
    tar = _build(20)
    data = _with_size(tar.data, tar.offsets[9], 1)
    default = _list(data)
    assert default.names == tar.names[:10]
    assert isinstance(default.error, CorruptionError)
    salvage = _list(data, salvage=True)
    _assert_add_only(default, salvage)
    assert salvage.names[10:] == tar.names[10:]


def test_unconfirmed_member_searches_inside_its_data() -> None:
    tar = _build(20, max_size=3000)
    data = _zeroed(tar.data, tar.offsets[4], BLOCKSIZE)
    # The header after the found member fails too: nothing confirms it.
    data = _flipped(data, tar.offsets[6] + 257, tar.offsets[6] + 258)
    salvage = _list(data, salvage=True)
    found = salvage.found()
    assert found[tar.names[5]].confirmed is False
    assert found[tar.names[7]].confirmed is True
    assert salvage.names == tar.names[:4] + tar.names[5:6] + tar.names[7:]
    _assert_found_are_real(tar, salvage)


def test_a_full_name_field_with_no_long_name_record_is_unchecked() -> None:
    names = [f"n{i}-" + "x" * (100 - 2 - len(str(i))) for i in range(6)]
    assert all(len(n) == 100 for n in names)
    tar = _build(6, names=names, max_size=2000)
    data = _zeroed(tar.data, tar.offsets[2], BLOCKSIZE)
    found = _list(data, salvage=True).found()
    assert found[names[3]].unchecked == ("position", "name")


def test_a_found_long_name_chain_names_its_member() -> None:
    names = [f"dir/{'long' * 40}{i}.bin" for i in range(8)]
    tar = _build(8, names=names, max_size=2000)
    # The damage hits the third member's L header and the start of its name: the
    # search finds the member header after them, which holds the name cut to 100
    # bytes, and flags the name as unchecked.
    data = _zeroed(tar.data, tar.offsets[3], BLOCKSIZE)
    salvage = _list(data, salvage=True)
    found = salvage.found()
    cut = names[3][:100]
    assert salvage.names == [*names[:3], cut, *names[4:]]
    assert found[cut].unchecked == ("position", "name")
    assert found[cut].offset == tar.offsets[3] + 2 * BLOCKSIZE
    assert found[names[4]].unchecked == ("position",)
    assert found[names[4]].offset == tar.offsets[4]


def test_a_found_l_header_names_its_member() -> None:
    names = [f"dir/{'long' * 40}{i}.bin" for i in range(8)]
    tar = _build(8, names=names, max_size=2000)
    # The second member's own header (after its L chain) is hit: the search from
    # there finds the next member's L header.
    member_header = tar.offsets[2] + 2 * BLOCKSIZE
    data = _flipped(tar.data, member_header + 257, member_header + 258)
    salvage = _list(data, salvage=True)
    found = salvage.found()
    assert salvage.names == names[:2] + names[3:]
    assert found[names[3]].offset == tar.offsets[3]
    assert found[names[3]].unchecked == ("position",)


def test_pax_members_are_found_through_their_extended_headers() -> None:
    names = [f"dir/{'p' * 150}{i}.bin" for i in range(8)]
    tar = _build(8, names=names, fmt=tarfile.PAX_FORMAT, max_size=2000)
    # The x header before the second member is hit; the search finds its next
    # chain's x header, which names its member in full.
    data = _flipped(tar.data, tar.offsets[2] + 257, tar.offsets[2] + 258)
    salvage = _list(data, salvage=True)
    assert salvage.names[:2] == names[:2]
    assert salvage.names[-5:] == names[3:]
    found = salvage.found()
    assert found[names[3]].offset == tar.offsets[3]
    assert found[names[3]].unchecked == ("position",)


def test_64k_deleted_finds_every_member_whose_header_follows_the_gap() -> None:
    tar = _build(40, seed=2, max_size=20_000)
    gap = tar.offsets[15] + 1000
    data = tar.data[:gap] + tar.data[gap + 65536 :]
    default = _list(data)
    salvage = _list(data, salvage=True)
    # The walk past the gap reads the last header before it by its size and stops
    # inside a later member's data; the search starts there, and every member whose
    # header follows that point is listed, as GNU tar lists them.
    added = salvage.names[len(default.names) :]
    assert added == tar.names[tar.names.index(added[0]) :]
    assert tar.offsets[tar.names.index(added[0])] >= gap + 65536
    _assert_found_are_real(tar, salvage, start=len(default.names))


def test_an_intact_archive_with_data_after_the_end_adds_nothing() -> None:
    tar = _build(5)
    inner = _build(3, seed=9).data
    data = tar.data + inner
    assert _list(data, salvage=True).names == _list(data).names == tar.names


def test_search_limit_zero_lists_nothing_past_the_damage() -> None:
    tar = _build(20)
    data = _zeroed(tar.data, tar.offsets[8])
    config = ArchiveyConfig(salvage=SalvageLimits(max_search_bytes=0))
    salvage = _list(data, salvage=True, config=config)
    assert salvage.names == tar.names[:8]
    [region] = salvage.regions()
    assert region.reason == "search_limit" and region.length is None
    assert isinstance(salvage.error, CorruptionError)
    assert "max_search_bytes" in str(salvage.error)


def test_strict_does_not_stop_the_salvage_listing() -> None:
    tar = _build(20)
    data = _zeroed(tar.data, tar.offsets[8])
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    salvage = _list(data, salvage=True, config=config)
    default = _list(data)
    assert len(salvage.names) > len(default.names)
    assert isinstance(salvage.error, CorruptionError)


def test_reading_found_members_after_the_listing_searches_and_records_nothing(
    tmp_path: Path,
) -> None:
    """A member read after the listing is read from its data area, not by a walk:
    the reader's search budget and its salvage records stay as the listing left
    them, for open(), a second pass and extract_all alike."""
    tar = _build(20)
    path = tmp_path / "d.tar"
    path.write_bytes(_zeroed(tar.data, tar.offsets[8]))
    salvage_codes = {
        DiagnosticCode.ARCHIVE_REGION_SKIPPED,
        DiagnosticCode.MEMBER_FOUND_BY_SCAN,
    }

    def counts(reader: object) -> dict[object, int]:
        all_counts = reader.diagnostics.counts  # type: ignore[attr-defined]
        return {code: all_counts.get(code, 0) for code in salvage_codes}

    with open_archive(path, config=SALVAGE) as reader:
        report = reader.members_report()
        assert isinstance(report.error, CorruptionError)
        state = reader._salvage_mode  # type: ignore[attr-defined]
        searched = state.searched_bytes
        before = counts(reader)
        assert before[DiagnosticCode.ARCHIVE_REGION_SKIPPED] == 1
        assert before[DiagnosticCode.MEMBER_FOUND_BY_SCAN] == len(report.members) - 8
        for member in report.members[8:]:
            assert reader.read(member) == tar.contents[member.name]
        with pytest.raises(CorruptionError):
            list(reader.stream_members())
        with pytest.raises(CorruptionError):
            reader.extract_all(tmp_path / "out")
        assert counts(reader) == before
        assert state.searched_bytes == searched


def test_stream_members_and_extract_all_see_the_salvage_listing(tmp_path: Path) -> None:
    tar = _build(20)
    data = _zeroed(tar.data, tar.offsets[8])
    listing = _list(data, salvage=True)
    seen, error = _pass(data, salvage=True)
    assert [n for n, _ in seen] == listing.names
    assert all(content == tar.contents[n] for n, content in seen)
    assert isinstance(error, CorruptionError)
    path = tmp_path / "d.tar"
    path.write_bytes(data)
    with open_archive(path, config=SALVAGE) as reader, pytest.raises(CorruptionError):
        reader.extract_all(tmp_path / "out")
    extracted = sorted(
        p.relative_to(tmp_path / "out").as_posix()
        for p in (tmp_path / "out").rglob("*.bin")
    )
    assert extracted == sorted(listing.names)


def test_a_nested_tar_lists_the_inner_members_then_the_outer_one() -> None:
    inner = _build(4, seed=5, max_size=3000)
    rng = random.Random(3)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, content in (
            ("before.bin", rng.randbytes(1500)),
            ("inner.tar", inner.data),
            ("after.bin", rng.randbytes(2500)),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    data = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        offset = tar.getmember("inner.tar").offset
    # The outer header fails its checksum and its magic: the default stops there.
    data = _flipped(data, offset + 257, offset + 258)
    default = _list(data)
    assert default.names == ["before.bin"]
    salvage = _list(data, salvage=True)
    assert salvage.names == ["before.bin", *inner.names, "after.bin"]
    found = salvage.found()
    assert set(found) == {*inner.names, "after.bin"}
    assert all(c.unchecked[0] == "position" for c in found.values())
    # The inner archive's last member is followed by its end marker and then more
    # bytes: no clean end, so nothing confirms it.
    assert found[inner.names[-1]].confirmed is False
    assert found["after.bin"].confirmed is True


def test_compressed_tar_searches_the_decoded_stream() -> None:
    tar = _build(20)
    data = gzip.compress(_zeroed(tar.data, tar.offsets[8]), mtime=0)
    default = _list(data)
    salvage = _list(data, salvage=True)
    _assert_add_only(default, salvage)
    assert len(salvage.names) > len(default.names)
    assert {r.layer for r in salvage.regions()} == {"gzip"}
    _assert_found_are_real(tar, salvage)


def test_codec_damage_ends_the_walk_as_today() -> None:
    tar = _build(20)
    raw = bytearray(gzip.compress(_zeroed(tar.data, tar.offsets[8]), mtime=0))
    cut = len(raw) * 3 // 4
    data = (
        bytes(raw[:cut])
        + bytes(b ^ 0x55 for b in raw[cut : cut + 64])
        + bytes(raw[cut + 64 :])
    )
    default = _list(data)
    salvage = _list(data, salvage=True)
    _assert_add_only(default, salvage)
    assert salvage.error is not None


# ---------------------------------------------------------------------------
# Lost start (design decision 9)
# ---------------------------------------------------------------------------


def test_lost_start_through_the_tar_extension(tmp_path: Path) -> None:
    tar = _build(20)
    path = tmp_path / "lost.tar"
    path.write_bytes(tar.data[4096:])
    with pytest.raises(CorruptionError):
        open_archive(path)
    salvage = _list(path, salvage=True)
    first = next(i for i, o in enumerate(tar.offsets) if o >= 4096)
    assert salvage.names == tar.names[first:]
    assert salvage.regions()[0].offset == 0
    assert salvage.regions()[0].length == tar.offsets[first] - 4096
    assert salvage.found()[tar.names[first]].confirmed
    assert isinstance(salvage.error, CorruptionError)
    _assert_found_are_real(tar, salvage)


def test_lost_start_through_format_and_not_without(tmp_path: Path) -> None:
    tar = _build(20)
    path = tmp_path / "lost.bin"
    path.write_bytes(tar.data[4096:])
    with pytest.raises(FormatDetectionError):
        open_archive(path, config=SALVAGE)
    with_format = _list(path, salvage=True, format="tar")
    via_name = tmp_path / "lost.tar"
    via_name.write_bytes(tar.data[4096:])
    assert with_format.names == _list(via_name, salvage=True).names
    assert with_format.names


def test_lost_start_with_no_header_raises_at_open(tmp_path: Path) -> None:
    path = tmp_path / "junk.tar"
    path.write_bytes(random.Random(4).randbytes(20_000))
    with pytest.raises(CorruptionError, match="Not a TAR archive"):
        open_archive(path, config=SALVAGE)


def test_the_reader_knows_its_start_may_be_lost(tmp_path: Path) -> None:
    tar = _build(4)
    path = tmp_path / "lost.tar"
    path.write_bytes(tar.data[1024:])
    with open_archive(path, config=SALVAGE) as reader:
        assert reader._salvage_mode.lost_start  # type: ignore[attr-defined]
    good = tmp_path / "good.tar"
    good.write_bytes(tar.data)
    with open_archive(good, config=SALVAGE) as reader:
        assert not reader._salvage_mode.lost_start  # type: ignore[attr-defined]
    with open_archive(good, config=SALVAGE, format="tar") as reader:
        assert reader._salvage_mode.lost_start  # type: ignore[attr-defined]
    with open_archive(good, format="tar") as reader:
        assert not reader._salvage_mode.lost_start  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# A forward-only walk (a nested reader's) finds what a seekable one finds
# ---------------------------------------------------------------------------


class _Forward(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray | memoryview) -> int:  # type: ignore[override]
        data = self._data.read(min(len(buffer), 3001))
        memoryview(buffer).cast("B")[: len(data)] = data
        return len(data)


def _walk(data: bytes, *, seekable: bool) -> list[tuple[str, int, bool]]:
    """A salvage walk straight over the walker: each member's name, header offset
    and whether a search found it."""
    collector = collector_from_config(ArchiveyConfig())
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(),
        collector=collector,
        archive_name=None,
        format_name="TAR",
    )
    stream = io.BytesIO(data) if seekable else io.BufferedReader(_Forward(data))
    walker = TarWalker(stream, seekable=seekable)  # type: ignore[arg-type]
    out: list[tuple[str, int, bool]] = []
    found = False
    entry: TarEntry | TarEnd = walker.next_entry()
    while True:
        if isinstance(entry, TarEntry):
            out.append((entry.name.decode(), entry.header_offset, found))
            if found and not walker.salvage_confirms():
                result = walker.salvage_search(
                    state, entry.header_offset + BLOCKSIZE, layer="archive"
                )
                if result.found is None:
                    break
                entry = walker.next_entry()
                continue
            found = False
            entry = walker.next_entry()
            continue
        if entry.kind is not TarEndKind.REJECTED:
            break
        result = walker.salvage_search(state, entry.offset, layer="archive")
        if result.found is None:
            break
        found = True
        entry = walker.next_entry()
    return out


@pytest.mark.parametrize(("name", "data", "tar"), _CORPUS, ids=[c[0] for c in _CORPUS])
def test_a_forward_only_walk_finds_what_a_seekable_one_finds(
    name: str, data: bytes, tar: _Tar
) -> None:
    try:
        seekable = _walk(data, seekable=True)
    except ArchiveyError:
        pytest.skip("the walk ends in an error before any search")
    assert _walk(data, seekable=False) == seekable


def _as_deb(data_tar: bytes) -> bytes:
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    return _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar", data_tar),
    )


# What each dense header claims: more than the clean-end scan, less than the hold.
_DENSE_SIZE = 2_048_000


def _dense(count: int, *, zeros: int = 4_000_000) -> bytes:
    """One member, a damaged block, then ``count`` headers 1024 bytes apart, each
    claiming :data:`_DENSE_SIZE` bytes, with a block of junk after each, then
    ``zeros`` zero bytes: no header the search finds is confirmed, and each one sends
    the confirmation that far ahead."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    out = bytearray(header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE
    for index in range(count):
        out += header(f"h{index}", _DENSE_SIZE) + b"\xaa" * BLOCKSIZE
    return bytes(out + bytes(zeros))


def _confirmed_big() -> bytes:
    """A damaged header, then a member bigger than the clean-end scan that the
    header after its data confirms."""
    tar = _build(6, max_size=2000)
    big = _build(1, seed=9, max_size=10, names=["big.bin"])
    with tarfile.open(fileobj=io.BytesIO(big.data)) as t:
        info = t.getmembers()[0]
    info.size = 3 << 20
    head = info.tobuf(format=tarfile.GNU_FORMAT)
    body = random.Random(4).randbytes(info.size)
    data = tar.data[: tar.offsets[3]] + head + body + tar.data[tar.offsets[3] :]
    return _zeroed(data, tar.offsets[2], BLOCKSIZE)


def _lying_size(claimed: int = 3 << 20) -> bytes:
    """A damaged block, then a header claiming ``claimed`` bytes (3 MiB) with no data
    after it, then 20 real members and the end marker."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    out = bytearray(header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE + header("liar", claimed)
    for index in range(20):
        out += header(f"m{index}", 100) + b"x" * 100 + bytes(BLOCKSIZE - 100)
    return bytes(out + bytes(2 * BLOCKSIZE))


def _tar_inside_a_big_member() -> bytes:
    """A damaged block, then ``big.bin``: 6 MiB that starts with a 5-member tar, then
    5 members after it."""
    inner = _build(5, seed=7, max_size=100, names=[f"inner{i}" for i in range(5)])
    body = inner.data + random.Random(1).randbytes((6 << 20) - len(inner.data))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in [
            ("a", b"abc"),
            ("pad", b"p" * 10),
            ("big.bin", body),
            *((f"after{i}", b"z" * 50) for i in range(5)),
        ]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    data = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        offsets = [m.offset for m in tar.getmembers()]
    return _zeroed(data, offsets[1], BLOCKSIZE)


@pytest.mark.parametrize("wrap", ["tar.gz", "tar.bz2", "makeself", "deb"])
def test_a_far_look_that_meets_codec_damage_does_not_move_the_members_data(
    wrap: str,
) -> None:
    """The look at the block after a found member's data decodes past its 4 MiB hold
    and meets the damage of the compressed stream. The member's bytes read in the same
    walk are then still its own, from its first byte (they started 4 MiB into the
    member: the walk's window had moved, and the walk did not know)."""
    if not wrap.startswith("tar."):
        pytest.importorskip("archivey_package_formats")
    tar = _tar_inside_a_big_member()
    start = tar.index(b"big.bin") + BLOCKSIZE
    body = tar[start : start + (6 << 20)]
    if wrap == "tar.bz2":
        data = _flipped(bz2.compress(tar), 5 << 20)
    else:
        data = gzip.compress(tar, compresslevel=1)[: 5 << 20]
    if wrap == "makeself":
        data = _as_plain_makeself(data)
    elif wrap == "deb":
        data = _as_deb_gz_of(data)
    got = b""
    with (
        open_archive(io.BytesIO(data), config=SALVAGE) as reader,
        pytest.raises(CorruptionError),
    ):
        for member, stream in reader.stream_members():
            if member.name == "big.bin":
                assert stream is not None
                while chunk := stream.read(BLOCKSIZE):
                    got += chunk
    # Up to where the decoder's last steps before the damage end.
    assert len(got) > 4 << 20
    assert got == body[: len(got)]


@pytest.mark.parametrize("wrap", ["tar.gz", "tar.bz2"])
def test_a_second_look_that_meets_codec_damage_does_not_move_the_members_data(
    wrap: str,
) -> None:
    """The second pass decides ``late`` again, because a global header in the gap
    before it changed the records, and its scan of ``late``'s data meets the damage of
    the compressed stream. The member's bytes read in the same pass are then still its
    own, from its first byte (the scan had moved the walk's window, and the walk did
    not know)."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    rng = random.Random(5)
    body = rng.randbytes(12 << 20)
    record = b"13 comment=x\n"
    out = bytearray(header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE + header("liar", 7 << 20)
    pax = tarfile.TarInfo("g")
    pax.type, pax.size = tarfile.XGLTYPE, len(record)
    out += pax.tobuf(format=tarfile.USTAR_FORMAT) + record.ljust(BLOCKSIZE, b"\0")
    out += header("early", 7 << 19) + rng.randbytes(7 << 19)
    out += header("late", len(body)) + body + bytes(2 * BLOCKSIZE)
    if wrap == "tar.gz":
        data = gzip.compress(bytes(out), compresslevel=1)[: 13 << 19]
    else:
        data = _flipped(bz2.compress(bytes(out)), 13 << 19)
    got = b""
    with (
        open_archive(io.BytesIO(data), config=SALVAGE) as reader,
        pytest.raises(CorruptionError),
    ):
        for member, stream in reader.stream_members():
            if member.name == "late":
                assert stream is not None
                while chunk := stream.read(1 << 16):
                    got += chunk
    assert got == body[: len(got)]
    assert len(got) > 1 << 20


def _headers_after_a_liar() -> bytes:
    """A damaged block, then a header that claims 7 MiB it does not hold, then
    ``early`` (1.5 MiB), ``mid`` (2 MiB), ``late`` (5 MiB, its header about 3.5 MiB
    after the liar's) and 5 small members: the claimed end lands inside ``late``'s
    data."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    rng = random.Random(5)
    out = bytearray(header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE + header("liar", 7 << 20)
    for name, size in (("early", 3 << 19), ("mid", 2 << 20), ("late", 5 << 20)):
        out += header(name, size) + rng.randbytes(size)
    for index in range(5):
        out += header(f"tail{index}", 50) + b"t" * 50 + bytes(BLOCKSIZE - 50)
    return bytes(out + bytes(2 * BLOCKSIZE))


def _as_makeself(data_tar: bytes) -> bytes:
    """``data_tar`` as the gzip payload of a makeself archive, in base64."""
    data = _as_plain_makeself(base64.encodebytes(gzip.compress(data_tar, 1)))
    marked = data.replace(
        b'\ndecrypt_cmd=""\n', b'\ndecrypt_cmd="base64 --decode"\n', 1
    )
    assert marked != data
    return marked


def _as_plain_makeself(payload: bytes) -> bytes:
    """``payload`` in a makeself archive as it is: its TAR reader reads the file with
    random access, as in a deb."""
    from tests.makeself_samples import with_payloads

    return with_payloads([payload])


def _flags(listing: _Listing) -> dict[str, tuple[int, bool]]:
    return {n: (c.offset, c.confirmed) for n, c in listing.found().items()}


def _reached_liar(claimed: int) -> bytes:
    """A damaged block, then ``m0``, which the search finds and the next header
    confirms, then ``liar``, which the walk reaches and which claims ``claimed``
    bytes, past the archive's end, then 3 small members and the end marker."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.GNU_FORMAT)

    def padded(data: bytes) -> bytes:
        return data + bytes(-len(data) % BLOCKSIZE)

    out = header("a", 3) + padded(b"abc") + b"\x01" * BLOCKSIZE
    out += header("m0", 100) + padded(b"x" * 100)
    out += header("liar", claimed) + padded(b"y" * 3000)
    for index in range(3):
        out += header(f"t{index}", 10) + padded(b"z" * 10)
    return out + bytes(2 * BLOCKSIZE)


def _reached_liar_inside() -> bytes:
    """A damaged block, then ``m0``, which the search finds and the next header
    confirms, then ``liar``, which the walk reaches and which claims 1 KiB: its
    claimed end falls inside the data of ``t0``, the member after it, not on a
    header. Then ``t1``, ``t2`` and the end marker."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.GNU_FORMAT)

    out = header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0") + b"\x01" * BLOCKSIZE
    out += header("m0", 100) + (b"x" * 100).ljust(BLOCKSIZE, b"\0")
    out += header("liar", 2 * BLOCKSIZE)
    for index in range(3):
        out += header(f"t{index}", 4 * BLOCKSIZE) + b"z" * (4 * BLOCKSIZE)
    return out + bytes(2 * BLOCKSIZE)


_PARITY_CASES = [
    pytest.param(_dense(60), id="dense"),
    pytest.param(_confirmed_big(), id="big"),
    pytest.param(_lying_size(), id="lying-size"),
    pytest.param(_tar_inside_a_big_member(), id="tar-inside-a-big-member"),
    pytest.param(_lying_size(8 << 20), id="lying-size-past-the-end"),
    pytest.param(_headers_after_a_liar(), id="headers-after-a-liar"),
    pytest.param(_reached_liar(8 << 20), id="reached-liar-8MiB"),
    pytest.param(_reached_liar(1 << 30), id="reached-liar-1GiB"),
    pytest.param(_reached_liar_inside(), id="reached-liar-inside"),
]


@pytest.mark.parametrize("salvage", [False, True])
def test_a_gzip_tar_whose_last_size_points_past_the_end_ends_truncated(
    salvage: bool,
) -> None:
    """The default walk on a ``.tar.gz`` whose last member claims 8 MiB past the
    stream's end ends as the plain tar does, in ``TruncatedError`` with the member
    listed. Before, the walk's codec handle seeked past the end, which counted
    8 MiB as decoded, and the ratio guard refused the archive."""
    info = tarfile.TarInfo("liar")
    info.size = 8 << 20
    data = info.tobuf(format=tarfile.GNU_FORMAT) + b"y" * 3072
    plain = _list(data, salvage=salvage)
    gzipped = _list(gzip.compress(data, compresslevel=1), salvage=salvage)
    assert gzipped.names == plain.names == ["liar"]
    assert type(gzipped.error) is type(plain.error) is TruncatedError


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("wrap", ["plain", "gzip", "deb"])
def test_a_reached_member_whose_end_is_no_header_is_searched_inside(
    wrap: str,
) -> None:
    """A member the walk reaches past damage whose claimed end holds a block that
    is not a header is searched inside, as a found member that nothing confirms
    (recall-first): ``t0``, whose header is inside the claim, is listed. Before,
    the walk went on to the claimed end, met damage there, and searched from it,
    which lost ``t0``."""
    data = _reached_liar_inside()
    if wrap == "gzip":
        data = gzip.compress(data, compresslevel=1)
    elif wrap == "deb":
        data = _as_deb(data)
    listing = _list(data, salvage=True)
    names = [n for n in listing.names if n != "DEBIAN/control"]
    assert names == ["a", "m0", "liar", "t0", "t1", "t2"]
    flags = _flags(listing)
    assert flags["liar"][1] is False
    assert flags["t0"] == (flags["t0"][0], True)


@requires("archivey_package_formats")
@pytest.mark.parametrize("data", _PARITY_CASES)
def test_a_deb_data_tar_lists_what_the_same_tar_lists(data: bytes) -> None:
    """A deb on a plain file hands its data.tar to the TAR reader as a seekable view
    of the file (``open_nested`` over a ``take()`` stream, ``_view_of_taken``), and
    the TAR reader reads it with random access: it lists the members, sizes, bytes
    and confirmations the plain tar lists, exactly (maintainer ruling, 2026-11-22).

    Before, the data.tar was read forward-only: ``tar-inside-a-big-member`` listed
    ``big.bin`` unconfirmed with its size trusted, and ``headers-after-a-liar`` lost
    ``early`` and ``mid``, whose headers were more than 4 MiB before where the read
    of the liar's claimed size ended (fails when ``_view_of_taken`` returns its
    argument)."""
    direct = _list(data, salvage=True)
    nested = _list(_as_deb(data), salvage=True)
    assert nested.names[0] == "DEBIAN/control"
    assert nested.members[1:] == direct.members
    assert _flags(nested) == _flags(direct)
    assert len(direct.found()) >= 4
    assert type(nested.error) is type(direct.error)


@pytest.mark.parametrize("data", _PARITY_CASES)
def test_a_gzip_tar_lists_what_the_same_tar_lists(data: bytes) -> None:
    """A codec stream follows the two-pass rule: the members and flags of the plain
    tar on every parity case (before the rule, ``lying-size-past-the-end`` raised
    ``ResourceLimitError``: the look past the hold seeked 8 MiB past the stream's
    end, which counted as decoded, and the ratio guard stopped the listing)."""
    direct = _list(data, salvage=True)
    gzipped = _list(gzip.compress(data, compresslevel=1), salvage=True)
    assert gzipped.members == direct.members
    assert _flags(gzipped) == _flags(direct)


@requires("archivey_package_formats")
def test_a_forward_only_tar_inside_another_archive_stays_on_the_hold() -> None:
    """A TAR read forward-only inside another archive (a makeself payload, ``_list_forward``)
    keeps the rule of the 4 MiB hold: a found member bigger than
    the hold is listed unconfirmed with its size trusted, its data reads whole, and
    the tar stored in it is not listed. A forward-only walk cannot see the block
    after the data, so this fallback stays for it."""
    data = _tar_inside_a_big_member()
    direct = _list(data, salvage=True)
    nested = _list_forward(_as_makeself(data))
    assert nested.members == direct.members
    flags = _flags(direct)
    flags["big.bin"] = (flags["big.bin"][0], False)
    assert _flags(nested) == flags
    assert "size is trusted" in next(
        d.message
        for d in nested.of(DiagnosticCode.MEMBER_FOUND_BY_SCAN)
        if isinstance(d.context, SalvageScanContext)
        and d.context.member_name == "big.bin"
    )
    # Without that, the payload is read with random access, as the tar alone is.
    for makeself in (_as_makeself(data), _as_plain_makeself(gzip.compress(data))):
        seekable = _list(makeself, salvage=True)
        assert seekable.members == direct.members
        assert _flags(seekable) == _flags(direct)


@requires("archivey_package_formats")
def test_a_deb_extracts_a_member_bigger_than_the_hold(tmp_path: Path) -> None:
    """``extract_all`` on the deb writes ``big.bin`` whole and every member after
    it, and still ends in the damage error: extraction must not stop at
    ``big.bin``."""
    data = _tar_inside_a_big_member()
    direct = _list(data, salvage=True)
    with (
        open_archive(io.BytesIO(_as_deb(data)), config=SALVAGE) as reader,
        pytest.raises(CorruptionError),
    ):
        reader.extract_all(tmp_path)
    written = {
        p.relative_to(tmp_path).as_posix(): p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }
    assert written.pop("DEBIAN/control")
    assert written == {name: content for name, _, content in direct.members}


@requires("archivey_package_formats")
def test_a_forward_only_walk_searches_back_inside_a_size_that_lies() -> None:
    """A trusted size that lies by more than the hold, on a forward-only walk (a
    makeself payload, ``_list_forward``): the block where it ends is no header, so the
    search goes back inside the last 4 MiB the walk's window kept, from where the read
    ended. ``late``, whose header is in that span, and the members after it are listed;
    ``early``, before the span, is lost. The plain tar, a deb on a file, a
    gzip tar and a makeself payload read with random access list every member."""
    data = _headers_after_a_liar()
    direct = _list(data, salvage=True)
    assert direct.names == [
        "a",
        "liar",
        "early",
        "mid",
        "late",
        *(f"tail{i}" for i in range(5)),
    ]
    nested = _list_forward(_as_makeself(data))
    names = nested.names
    assert names[:2] == ["a", "liar"]
    assert "early" not in names
    assert names[-6:] == ["late", *(f"tail{i}" for i in range(5))]
    found = nested.found()
    assert found["liar"].confirmed is False
    assert found["late"].offset == direct.found()["late"].offset
    assert isinstance(nested.error, CorruptionError)
    assert _list(_as_deb(data), salvage=True).names[1:] == direct.names
    assert _list(gzip.compress(data), salvage=True).names == direct.names
    for makeself in (_as_makeself(data), _as_plain_makeself(gzip.compress(data))):
        assert _list(makeself, salvage=True).names == direct.names


def _big_after_damage() -> bytes:
    """``a``, a damaged block, then four 6 MiB members of random bytes, each bigger
    than the 4 MiB hold, and ``tail``."""
    rng = random.Random(1)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        members = [("a", b"abc"), ("pad", b"p" * 10)]
        members += [(f"big{i}", rng.randbytes(6 << 20)) for i in range(4)]
        for name, body in [*members, ("tail", b"t")]:
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    data = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        pad = next(m.offset for m in tar.getmembers() if m.name == "pad")
    return _zeroed(data, pad, BLOCKSIZE)


def _indexed(kind: str, data: bytes) -> bytes:
    from tests.streams_util import make_bgzf, make_seekable_zstd

    if kind == "bgzf":
        return make_bgzf([data[i : i + 60_000] for i in range(0, len(data), 60_000)])
    step = 1 << 20
    return make_seekable_zstd([data[i : i + step] for i in range(0, len(data), step)])


@pytest.mark.parametrize(
    "kind",
    ["bgzf", pytest.param("seekable-zstd", marks=requires_zstd())],
)
def test_an_indexed_codec_tar_lists_what_the_tar_lists_and_decodes_it_once(
    kind: str,
) -> None:
    """A bgzip or Seekable Zstandard tar damaged before four members bigger than
    the hold: the salvage listing lists what the plain tar lists and decodes the
    stream about once. Every found member is confirmed and no gap is recorded, so
    there is no pass 2 and the window never jumps a restart point here (the
    two-gap test below makes it jump)."""
    data = _big_after_damage()
    plain = _list(data, salvage=True)
    with open_archive(io.BytesIO(_indexed(kind, data)), config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
        assert reader._listing_decode is not None  # type: ignore[attr-defined]
        decoded = reader._listing_decode.drawn  # type: ignore[attr-defined]
    assert names == plain.names
    assert decoded <= len(data) + (1 << 20)


def _two_gaps(global_records: dict[str, str] | None = None) -> bytes:
    """``a``, a damaged block, ``liar1`` claiming 8 MiB, eight 600 kB members,
    twelve 1 MB members, another damaged block, ``liar2`` claiming 8 MiB, eight
    600 kB members and the end marker: pass 1 records a gap inside each liar's
    claim, and pass 2 searches both. ``global_records`` puts a PAX global header
    after ``s1``, inside the first gap."""
    rng = random.Random(7)

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    def member(name: str, size: int) -> bytes:
        return header(name, size) + rng.randbytes(size) + bytes(-size % BLOCKSIZE)

    damaged = b"\x01" * BLOCKSIZE
    out = member("a", 3) + damaged + header("liar1", 8 << 20)
    for i in range(8):
        out += member(f"s{i}", 600_000)
        if i == 1 and global_records is not None:
            out += _global_header(global_records)
    out += b"".join(member(f"m{i}", 1_000_000) for i in range(12))
    out += damaged + header("liar2", 8 << 20)
    out += b"".join(member(f"u{i}", 600_000) for i in range(8))
    return out + bytes(2 * BLOCKSIZE)


@pytest.mark.parametrize(
    "kind",
    ["bgzf", pytest.param("seekable-zstd", marks=requires_zstd())],
)
def test_an_indexed_codec_tar_with_two_gaps_seeks_its_second_pass(kind: str) -> None:
    """A bgzip or Seekable Zstandard tar with two gaps: pass 2 goes back to the
    first gap and moves forward to the second by a seek to a restart point that
    pass 1's decode found, so it decodes much less than a second whole pass. The
    listing is the plain tar's (about 1.25 times the tar size; reading through
    instead, as a5be70b3 did, decodes about twice it)."""
    data = _two_gaps()
    plain = _list(data, salvage=True)
    with open_archive(io.BytesIO(_indexed(kind, data)), config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
        assert reader._listing_decode is not None  # type: ignore[attr-defined]
        decoded = reader._listing_decode.drawn  # type: ignore[attr-defined]
    assert names == plain.names
    assert decoded < 1.4 * len(data), decoded / len(data)


class _SeekCounting(io.BytesIO):
    """A stream that counts the bytes read from it."""

    read_bytes = 0

    def read(self, size: int | None = -1, /) -> bytes:
        out = super().read(size)
        self.read_bytes += len(out)
        return out


@dataclass
class _Restarts:
    """Restart points as a codec walk's window asks about them: a seek forward
    jumps one, or none."""

    ahead: bool

    def jumps(self, target: int) -> bool:
        return self.ahead

    def remembers(self, target: int) -> bool:
        return False


@pytest.mark.parametrize("indexed", [True, False])
def test_the_window_seeks_to_a_restart_point_and_otherwise_reads_through(
    indexed: bool,
) -> None:
    """``_Window.skip_to``: when a restart point lies ahead, the window seeks the
    codec forward and reads nothing it passes; otherwise it reads through, keeps
    the hold asked for, and learns where the stream ends when that comes first, so
    a size past the end counts nothing past it."""
    inner = _SeekCounting(bytes(range(256)) * 4096)  # 1 MiB
    window = tar_parser._Window(
        inner,  # type: ignore[arg-type]
        0,
        head=b"",
        seekable=True,
        restarts=_Restarts(ahead=indexed),
    )
    window.skip_to(600_000, keep=1000)
    if indexed:
        assert inner.read_bytes == 0
        assert (window.start, window.end) == (600_000, 600_000)
    else:
        assert inner.read_bytes == 600_000
        assert (window.start, window.end) == (599_000, 600_000)
    window.skip_to(8 << 20, keep=1000)
    if indexed:
        assert window.peek(8 << 20, BLOCKSIZE) == b""
        assert window.eof_at is None
        assert window.ended_by == 8 << 20
    else:
        assert inner.read_bytes == 1 << 20
        assert window.eof_at == 1 << 20
        assert (window.start, window.end) == ((1 << 20) - 1000, 1 << 20)


@pytest.mark.parametrize(
    "compress",
    [
        pytest.param(lambda d: gzip.compress(d, compresslevel=1), id="gzip"),
        pytest.param(bz2.compress, id="bzip2"),
    ],
)
def test_a_compressed_tar_searches_inside_a_size_past_the_end(
    compress: Callable[[bytes], bytes],
) -> None:
    """A found header on a codec stream whose size points 8 MiB past the end of the
    decoded data: the look for the block after its data meets the stream's end,
    sees a short block, and the search goes on inside the data, so the listing is
    the plain tar's. This guards against the look seeking past the end, which
    counts bytes no decoder produced, so the ratio guard refused the archive and
    the listing was lost."""
    data = _lying_size(8 << 20)
    plain = _list(data, salvage=True)
    packed = _list(compress(data), salvage=True)
    assert len(plain.names) == 22
    assert packed.names == plain.names
    assert packed.members == plain.members
    assert type(packed.error) is type(plain.error) is CorruptionError


def test_dense_headers_cost_the_decoded_length_on_a_gzip_tar() -> None:
    """A codec stream: each found member's confirmation used to decode up to its
    claimed size and then seek back, which decodes again from the stream's start, so
    the cost grew with members times offset. The walk now reads the codec stream
    once: listing decodes no more than twice the tar's length.

    Fails with ``rewind_costly=False`` in ``TarReader._new_walker`` (no window)."""
    data = _dense(300)
    limits = ListingLimits(max_decoded_bytes=2 * len(data))
    with open_archive(
        io.BytesIO(gzip.compress(data)),
        config=with_salvage(ArchiveyConfig(listing_limits=limits)),
    ) as reader:
        report = reader.members_report()
    assert len(report.members) == 301
    assert isinstance(report.error, CorruptionError)


def test_dense_headers_copy_little_on_a_forward_only_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward-only walk: each look ahead used to copy the whole span from
    where the walk stands, and each replay copied the held bytes again. The bytes
    the walk's window hands out are now the tar once, plus per found member one
    search window and a few blocks.

    Fails when ``TarWalker._peek`` copies from the walk's position:
    ``self._window().peek(self._stream_pos, pos + count - self._stream_pos)``
    sliced at ``pos - self._stream_pos``."""
    copied = 0
    peek, read = tar_parser._Window.peek, tar_parser._Window.read

    def counted_peek(self: tar_parser._Window, offset: int, count: int) -> bytes:
        nonlocal copied
        out = peek(self, offset, count)
        copied += len(out)
        return out

    def counted_read(self: tar_parser._Window, size: int = -1) -> bytes:
        nonlocal copied
        out = read(self, size)
        copied += len(out)
        return out

    monkeypatch.setattr(tar_parser._Window, "peek", counted_peek)
    monkeypatch.setattr(tar_parser._Window, "read", counted_read)
    count = 100
    data = _dense(count)
    assert len(_walk(data, seekable=False)) == count + 1
    assert copied <= len(data) + count * (WINDOW_SIZE + 16 * BLOCKSIZE)


@requires("archivey_package_formats")
def test_dense_headers_cost_little_through_a_deb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same through the reader, in a deb, whose pass drains each member's data:
    the data of a member nothing confirms reads from the window, so the walk hands
    out at most the tar, one search window and the hold-bounded data per member,
    and draws each byte of it once from ``max_decoded_bytes``. Before, the drain
    drew every found member's whole claimed size, and the decode limit stopped a
    6.4 MB data.tar (fails with ``_member_draws`` returning ``not
    self._compressed``)."""
    copied = 0
    peek, read = tar_parser._Window.peek, tar_parser._Window.read

    def counted_peek(self: tar_parser._Window, offset: int, count: int) -> bytes:
        nonlocal copied
        out = peek(self, offset, count)
        copied += len(out)
        return out

    def counted_read(self: tar_parser._Window, size: int = -1) -> bytes:
        nonlocal copied
        out = read(self, size)
        copied += len(out)
        return out

    monkeypatch.setattr(tar_parser._Window, "peek", counted_peek)
    monkeypatch.setattr(tar_parser._Window, "read", counted_read)
    count = 100
    data = _dense(count)
    limits = ListingLimits(max_decoded_bytes=2 * len(data))
    with open_archive(
        io.BytesIO(_as_deb(data)),
        config=with_salvage(ArchiveyConfig(listing_limits=limits)),
    ) as reader:
        report = reader.members_report()
    assert len(report.members) == count + 2
    assert isinstance(report.error, CorruptionError)
    per_member = WINDOW_SIZE + _DENSE_SIZE + 16 * BLOCKSIZE
    assert copied <= len(data) + count * per_member


def test_a_gzip_tar_confirms_a_member_bigger_than_the_hold() -> None:
    """A found member with more than 4 MiB of data, on a codec stream, is confirmed
    by decoding forward to the header after it, so the tar stored in its data is not
    listed: the same 7 members as the plain tar (and GNU tar). With the 4 MiB cap on
    codec streams the search went inside its data: 12 members (fails when
    ``TarWalker._far_look`` returns False)."""
    data = _tar_inside_a_big_member()
    plain = _list(data, salvage=True)
    assert plain.names == ["a", "big.bin", *(f"after{i}" for i in range(5))]
    gzipped = _list(gzip.compress(data), salvage=True)
    assert gzipped.members == plain.members
    assert {n: c.confirmed for n, c in gzipped.found().items()} == {
        n: c.confirmed for n, c in plain.found().items()
    }


def _big_groups(groups: int, *, damaged: bool) -> bytes:
    """``a``, then ``groups`` groups of ``pad_i`` (its header zeroed when
    ``damaged``, else only the first group's), ``big_i`` (4 MiB and 4 KiB of random
    bytes, more than the hold) and ``ok_i``, then ``tail``."""
    rng = random.Random(8)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        members = [("a", b"abc")]
        for index in range(groups):
            members += [
                (f"pad{index}", b"p" * 10),
                (f"big{index}", rng.randbytes((4 << 20) + 4096)),
                (f"ok{index}", b"o" * 10),
            ]
        for name, content in [*members, ("tail", b"t" * 10)]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    data = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        offsets = {m.name: m.offset for m in tar.getmembers()}
    for index in range(groups if damaged else 1):
        data = _zeroed(data, offsets[f"pad{index}"], BLOCKSIZE)
    return data


@pytest.mark.parametrize(
    ("groups", "damaged"),
    [
        pytest.param(6, True, id="six-found"),
        pytest.param(3, False, id="walk-reached"),
    ],
)
def test_a_gzip_tar_confirms_big_members_as_the_tar_does(
    groups: int, damaged: bool
) -> None:
    """Several members bigger than the hold past damage, on a codec stream, get the
    confirmations the plain tar gives them.

    ``six-found``: each ``big_i`` is found by a search after its own damage, and
    ``ok_i`` confirms it: the first pass looks past the hold for every one.
    ``walk-reached``: one damage, then ``big1`` and ``big2``, which the walk reaches
    and the look past the hold confirms."""
    data = _big_groups(groups, damaged=damaged)
    plain = _list(data, salvage=True)
    gzipped = _list(gzip.compress(data, compresslevel=1), salvage=True)
    assert gzipped.names == plain.names
    flags = {n: c.confirmed for n, c in plain.found().items()}
    assert {n: c.confirmed for n, c in gzipped.found().items()} == flags
    assert all(flags[f"big{i}"] for i in range(groups))


class _CountingSource(io.BytesIO):
    """A file that counts the bytes read from it."""

    read_bytes = 0

    def read(self, size: int | None = -1, /) -> bytes:
        out = super().read(size)
        self.read_bytes += len(out)
        return out

    def readinto(self, buffer: bytearray | memoryview, /) -> int:  # type: ignore[override]
        count = super().readinto(buffer)
        self.read_bytes += count
        return count


def _liars(count: int, claimed: int, apart: int) -> bytes:
    """A damaged block, then ``count`` headers ``apart`` bytes of random data from
    each other, each claiming ``claimed`` bytes, more than the hold: no found
    member is confirmed, and each one's claimed end is past the next headers."""

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    rng = random.Random(3)
    out = bytearray(header("a", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE
    for index in range(count):
        out += header(f"liar{index}", claimed) + rng.randbytes(apart)
    return bytes(out + bytes(2 * BLOCKSIZE))


@pytest.mark.parametrize(
    ("count", "claimed", "apart"),
    [
        pytest.param(40, 6 << 20, 1 << 20, id="40-claiming-6MiB"),
        pytest.param(20, 12 << 20, 2 << 20, id="20-claiming-12MiB"),
        pytest.param(300, 16 << 20, 8 << 10, id="300-dense-claiming-16MiB"),
    ],
)
def test_a_gzip_tar_with_many_big_found_members_decodes_twice_at_most(
    count: int, claimed: int, apart: int
) -> None:
    """The two-pass rule: the first pass reads the codec stream forward once, and
    the second goes back once to search the gaps the first one read past. So
    listing reads the compressed file about twice, whatever the member count, and
    lists what the plain tar lists. The data is random, so the compressed file is
    about as long as the tar.

    Before, each look past the hold that failed sent the search back into the
    data, which decodes again from the start, under a budget of the offsets
    decoded (``_far_spent``): up to the plain tar's listing, but with no bound of
    two decodes."""
    data = _liars(count, claimed, apart)
    plain = _list(data, salvage=True)
    source = _CountingSource(gzip.compress(data, compresslevel=1))
    with open_archive(source, config=SALVAGE) as reader:
        report = reader.members_report()
    assert [m.name for m in report.members] == plain.names
    assert len(report.members) == count + 1
    # Two passes, plus the format probes and the read-ahead: up to about 300 KiB
    # (Python 3.14 with every extra installed reads 64 KiB more than 3.13). The slack
    # must stay below one more decode of the file, or a third pass would go unseen:
    # every case's compressed file is over 2 MiB (the dense one's 300 headers still
    # sit inside one 4 MiB hold).
    slack = 1 << 20
    assert len(source.getvalue()) > 2 * slack
    assert source.read_bytes <= 2 * len(source.getvalue()) + slack


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize(
    "claimed", [pytest.param(3 << 20, id="3MiB"), pytest.param(8 << 20, id="8MiB")]
)
@pytest.mark.parametrize(
    "wrap",
    [
        "gzip",
        "deb",
        "deb-gzip",
        pytest.param("makeself", marks=requires("archivey_package_formats")),
    ],
)
def test_a_lying_size_still_lists_the_members_after_it(claimed: int, wrap: str) -> None:
    """A found header that claims more than the archive holds (3 MiB, inside the
    hold, or 8 MiB, past it and past the end): every member after it is listed,
    on a codec stream, in a deb's data.tar (plain or gzip) on a file, and on a
    forward-only walk (a makeself payload, ``_list_forward``)."""
    data = _lying_size(claimed)
    raw = {
        "gzip": lambda: gzip.compress(data),
        "deb": lambda: _as_deb(data),
        "deb-gzip": lambda: _as_deb_gz(data),
        "makeself": lambda: _as_makeself(data),
    }[wrap]()
    listing = _list(raw, salvage=True) if wrap != "makeself" else _list_forward(raw)
    names = [n for n in listing.names if n != "DEBIAN/control"]
    assert names == ["a", "liar", *(f"m{i}" for i in range(20))]
    assert listing.found()["liar"].confirmed is False
    assert isinstance(listing.error, CorruptionError)


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize(
    "claimed", [pytest.param(8 << 20, id="8MiB"), pytest.param(1 << 30, id="1GiB")]
)
@pytest.mark.parametrize(
    "wrap",
    [
        "plain",
        "gzip",
        "deb",
        "deb-gzip",
        pytest.param("makeself", marks=requires("archivey_package_formats")),
    ],
)
def test_a_reached_size_past_the_end_lists_the_members_after_it(
    claimed: int, wrap: str
) -> None:
    """A member the walk reaches after a confirmed found member, whose size points
    past the archive's end: the search goes inside its data, as for a found member
    nothing confirms, and lists the members after it. Before, the plain tar raised
    a bare ``AssertionError`` (a search from past the end), the gzip tar raised
    ``ResourceLimitError`` (the walk seeked the codec past its end, which counted
    as decoded), and the deb and the makeself payload
    (read forward-only here) lost ``t0``..``t2``."""
    data = _reached_liar(claimed)
    raw = {
        "plain": lambda: data,
        "gzip": lambda: gzip.compress(data),
        "deb": lambda: _as_deb(data),
        "deb-gzip": lambda: _as_deb_gz(data),
        "makeself": lambda: _as_makeself(data),
    }[wrap]()
    listing = _list(raw, salvage=True) if wrap != "makeself" else _list_forward(raw)
    names = [n for n in listing.names if n != "DEBIAN/control"]
    assert names == ["a", "m0", "liar", "t0", "t1", "t2"]
    assert listing.found()["liar"].confirmed is False
    assert isinstance(listing.error, CorruptionError)


def _random_damaged_tar(seed: int) -> bytes:
    """A member and a damaged block, then real members, liars (1 to 12 MiB, or
    about 8 GiB) and more damaged blocks in a random order, then the end marker.
    The liars are past the default walk's end: a liar the default walk reaches on
    a codec stream stops it with the ratio guard, with or without salvage."""
    rng = random.Random(seed)

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.GNU_FORMAT)

    out = bytearray(header("first", 3) + b"abc".ljust(BLOCKSIZE, b"\0"))
    out += b"\x01" * BLOCKSIZE
    for index in range(rng.randint(4, 14)):
        kind = rng.random()
        if kind < 0.4:
            body = rng.randbytes(rng.randint(0, 5000))
            out += header(f"r{index}", len(body)) + body
            out += bytes(-len(body) % BLOCKSIZE)
        elif kind < 0.7:
            claimed = rng.choice([rng.randint(1, 12) << 20, (8 << 30) - 1])
            body = rng.randbytes(rng.randint(0, 3) * BLOCKSIZE)
            out += header(f"l{index}", claimed) + body
        else:
            out += b"\x01" * BLOCKSIZE
    return bytes(out + bytes(2 * BLOCKSIZE))


@requires("archivey_package_formats")
@pytest.mark.parametrize("seed", range(24))
def test_random_liars_never_break_the_salvage_listing(seed: int) -> None:
    """Random damaged tars with liars the search finds or the walk reaches: the
    listing ends in an archivey error or none, never another exception, and the
    gzip tar and the deb's data.tar list what the plain tar lists."""
    data = _random_damaged_tar(seed)
    plain = _list(data, salvage=True)
    assert plain.error is None or isinstance(plain.error, ArchiveyError)
    gzipped = _list(gzip.compress(data, compresslevel=1), salvage=True)
    assert gzipped.names == plain.names
    nested = _list(_as_deb(data), salvage=True)
    assert nested.names[1:] == plain.names


def _truncated_deb(which: str) -> bytes:
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    files = [(f"./f{i}", b"q" * 3000) for i in range(5)]
    control = _deb_tar([("./control", CONTROL), *(files if which == "control" else [])])
    data = _deb_tar(files if which == "data" else [("./x", b"1")])
    deb = _ar(
        (b"debian-binary", b"2.0\n"), (b"control.tar", control), (b"data.tar", data)
    )
    # Cut inside the tar, after the third (data) or second (control) member.
    tar, kept = (data, 3) if which == "data" else (control, 2)
    return deb[: deb.index(tar) + kept * 3584]


@requires("archivey_package_formats")
@pytest.mark.parametrize("which", ["data", "control"])
def test_a_deb_whose_tar_is_cut_short_is_truncated(which: str, tmp_path: Path) -> None:
    """The ar header says how long the tar is, so a deb on a file whose data.tar or
    control.tar ends early is truncated, from the listing and from extraction:
    the seekable view ends with no error where the file does, so ``open_nested``
    checks after the tar's members that it was whole. Without that, the deb listed
    and extracted the first members with no error (fails without
    ``_TakenView.check_whole``)."""
    raw = _truncated_deb(which)
    # A cut control.tar raises at open, where the deb reads its control file.
    with pytest.raises(TruncatedError), open_archive(io.BytesIO(raw)) as reader:
        report = reader.members_report()
        if report.error is not None:
            raise report.error
    with pytest.raises(TruncatedError), open_archive(io.BytesIO(raw)) as reader:
        reader.extract_all(tmp_path)


# ``stored-no-digests``: makeself writes zeros where it computes no CRC and MD5, so
# no digest tells that it is cut.
_CUT_WRAPS = ["stored", "stored-no-digests", "gzip", "base64", "deb", "deb-gzip"]


# The wraps that hold the tar's own bytes.
_TAR_AS_IT_IS = ("stored", "stored-no-digests", "deb")


def _cut_nested(wrap: str, tar: bytes, part: float) -> tuple[bytes, bytes | None]:
    """An archive that holds ``tar``, cut at ``part`` of its length, and the plain
    (compressed) tar's bytes it holds, ``None`` where they are encoded once more."""
    from tests.makeself_samples import with_payload

    packed = tar if wrap in _TAR_AS_IT_IS else gzip.compress(tar, compresslevel=1)
    if wrap in ("stored", "stored-no-digests"):
        whole = with_payload("nocomp-2.7.1.run", tar)
        if wrap == "stored-no-digests":
            for digest, zeros in ((rb"CRCsum", b"0" * 10), (rb"MD5", b"0" * 32)):
                line = rb'^%s="[0-9a-f]+"$' % digest
                zeroed = b'%s="%s"' % (digest, zeros)
                whole, n = re.subn(line, zeroed, whole, count=1, flags=re.MULTILINE)
                assert n == 1
    elif wrap == "gzip":
        whole = _as_plain_makeself(packed)
    elif wrap == "base64":
        whole = _as_makeself(tar)
    elif wrap == "deb":
        whole = _as_deb(tar)
    else:
        whole = _as_deb_gz_of(packed)
    cut = whole[: int(len(whole) * part)]
    return cut, None if wrap == "base64" else cut[whole.index(packed) :]


@requires("archivey_package_formats")
@pytest.mark.parametrize("wrap", _CUT_WRAPS)
@pytest.mark.parametrize("salvage", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
def test_a_tar_in_a_cut_archive_gives_what_the_same_tar_cut_there_gives(
    wrap: str, salvage: bool, damaged: bool
) -> None:
    """A makeself archive or a deb on a file that ends inside its tar: the tar's reader
    reads the bytes there are with random access. It read them forward only, and
    salvage then found nothing past the damage in a tar this small, since its search
    met the cut while it read ahead."""
    tar = _build(30, seed=3, max_size=60_000)
    data = _zeroed(tar.data, tar.offsets[10], BLOCKSIZE) if damaged else tar.data
    source, inner = _cut_nested(wrap, data, 0.9)
    listing = _list(source, salvage=salvage)
    names = [name for name in listing.names if not name.startswith("DEBIAN")]
    assert isinstance(listing.error, CorruptionError)
    if damaged:
        assert len(names) == (26 if salvage else 10)
    else:
        assert len(names) == 27
        assert isinstance(listing.error, TruncatedError)
    if inner is not None:
        plain = _list(inner, salvage=salvage)
        assert names == plain.names
        assert _flags(listing) == _flags(plain)


@requires("archivey_package_formats")
@pytest.mark.parametrize("wrap", _CUT_WRAPS)
def test_a_big_read_in_a_cut_archive_gives_every_byte_before_the_cut(wrap: str) -> None:
    """The last sized read before the cut returns what there is of it: a stream read
    forward only raised there and dropped up to a whole read's bytes."""
    content = random.Random(4).randbytes(3 << 20)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("big.bin")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    source, _ = _cut_nested(wrap, buf.getvalue(), 0.8)
    got = b""
    with open_archive(io.BytesIO(source)) as reader:
        members = reader.members_report().members
        (member,) = (m for m in members if m.name == "big.bin")
        with reader.open(member) as stream, pytest.raises(TruncatedError):
            while chunk := stream.read(1 << 20):
                got += chunk
    assert got == content[: len(got)]
    assert len(got) > 0.78 * len(content)


@requires("archivey_package_formats")
@pytest.mark.parametrize("wrap", _CUT_WRAPS)
def test_an_archive_cut_between_two_members_of_its_tar_is_truncated(wrap: str) -> None:
    """Every cut raises, also one the tar's reader alone sees no error at: between two
    members, or after the end-of-archive marker. The ``deb`` cases fail when
    ``_nested_spans`` does not call ``_TakenView.check_whole``. The makeself ones raise
    without it too: its walk reads on after the last payload."""
    tar = _build(6, seed=3, max_size=3000)
    source, _ = _cut_nested(wrap, tar.data, 1)
    last = len(source)
    if wrap.startswith("deb") and source.endswith(b"\n"):
        # The pad byte ar puts after odd-sized data, which some writers leave off: a
        # gzip's size, and so its parity, depends on the zlib build.
        last -= 1
    ends = [last - 1, last - 1024]
    if wrap in _TAR_AS_IT_IS:
        start = source.index(tar.data)
        ends += [start + offset for offset in tar.offsets[1:]]
        ends.append(start + len(tar.data.rstrip(b"\0")) + 1536)
    for end in ends:
        with open_archive(io.BytesIO(source[:end])) as reader:
            assert isinstance(reader.members_report().error, TruncatedError), end


def _as_deb_gz(data_tar: bytes) -> bytes:
    return _as_deb_gz_of(gzip.compress(data_tar, compresslevel=1))


def _as_deb_gz_of(packed: bytes) -> bytes:
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    return _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar.gz", packed),
    )


@requires("archivey_package_formats")
def test_a_deb_with_a_gzip_data_tar_follows_the_two_pass_rule() -> None:
    """A deb on a file with a data.tar.gz: the TAR reader reads the view of the
    file with random access, so its codec walk follows the two-pass rule as a
    .tar.gz does, and lists what the plain tar lists."""
    data = _headers_after_a_liar()
    direct = _list(data, salvage=True)
    nested = _list(_as_deb_gz(data), salvage=True)
    assert nested.members[1:] == direct.members
    assert _flags(nested) == _flags(direct)


@requires("archivey_package_formats")
@pytest.mark.parametrize(
    "wrap", [pytest.param(_as_deb, id="tar"), pytest.param(_as_deb_gz, id="tar.gz")]
)
def test_the_seekable_view_charges_the_outer_listing_limits(
    wrap: Callable[[bytes], bytes],
) -> None:
    """The data.tar read through a seekable view counts against the deb's
    listing limits as a forward stream did: its members against ``max_members``,
    its headers against ``max_metadata_bytes``, what its codec decodes against
    ``max_decoded_bytes``, and its decoders against the deb's
    ``max_decoder_memory``."""
    tar = _build(40, max_size=2000)
    deb = wrap(_zeroed(tar.data, tar.offsets[10], BLOCKSIZE))
    full = _list(deb, salvage=True)
    assert len(full.names) > 30

    def listed(limits: ListingLimits) -> None:
        with open_archive(
            io.BytesIO(deb),
            config=with_salvage(ArchiveyConfig(listing_limits=limits)),
        ) as reader:
            reader.members_report()

    with pytest.raises(ResourceLimitError, match="max_members"):
        listed(ListingLimits(max_members=20))
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        listed(ListingLimits(max_metadata_bytes=1000))
    if wrap is _as_deb_gz:
        with pytest.raises(ResourceLimitError, match="max_decoded_bytes"):
            listed(ListingLimits(max_decoded_bytes=len(tar.data) // 2))
        listed(ListingLimits(max_decoded_bytes=3 * len(tar.data)))


@requires("archivey_package_formats")
def test_a_view_data_tar_xz_shares_the_decoder_memory_cap() -> None:
    """An xz data.tar read through the view declares its working set against the
    deb's ``max_decoder_memory``, as over a forward stream: a cap below the xz
    dictionary refuses it."""
    from tests.deb_samples import deb as _deb

    deb = _deb(data_kind="xz")
    with open_archive(io.BytesIO(deb)) as reader:
        assert reader.members()
    with (
        open_archive(
            io.BytesIO(deb),
            config=ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1)),
        ) as reader,
        pytest.raises(ResourceLimitError, match="max_decoder_memory"),
    ):
        reader.members()


@requires("archivey_package_formats")
def test_the_deb_walk_resumes_after_a_view_where_its_ar_header_is() -> None:
    """The outer walk skips the bytes a view covered, whatever the inner reader
    read through it: the control.tar is a view too, and the data.tar's ar header
    after it reads at its offset. Extra ar members before the control.tar and the
    odd-size padding move the offsets."""
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    control = _deb_tar([("./control", CONTROL), ("./odd", b"x" * 1001)])
    data = _deb_tar([("./usr/a", b"a" * 333), ("./usr/b", b"b" * 70_001)])
    deb = _ar(
        (b"debian-binary", b"2.0\n"),
        (b"_extra", b"y" * 7),
        (b"control.tar", control + b"\0"),
        (b"data.tar", data),
    )
    with open_archive(io.BytesIO(deb)) as reader:
        assert {m.name: reader.read(m) for m in reader.members() if m.is_file} == {
            "DEBIAN/control": CONTROL,
            "DEBIAN/odd": b"x" * 1001,
            "usr/a": b"a" * 333,
            "usr/b": b"b" * 70_001,
        }
        seen = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert seen["usr/b"] == b"b" * 70_001


@requires("archivey_package_formats")
def test_a_deb_with_a_damaged_data_tar_lists_past_the_damage() -> None:
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    tar = _build(12, max_size=2000)
    damaged = _zeroed(tar.data, tar.offsets[4], BLOCKSIZE)
    raw = _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar", damaged),
    )
    default = _list(raw)
    salvage = _list(raw, salvage=True)
    assert salvage.members[: len(default.members)] == default.members
    assert len(salvage.names) == len(default.names) + 7
    assert salvage.found()


@requires("archivey_package_formats")
def test_a_deb_s_damaged_data_tar_records_its_salvage_once() -> None:
    """Reading the members of a ``.deb`` builds its data tar's reader again, as a
    repeat reader: it salvages as the listing's did and records no
    ``ARCHIVE_REGION_SKIPPED``, ``MEMBER_FOUND_BY_SCAN`` or ``SALVAGE_UNAVAILABLE``
    again."""
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    tar = _build(12, max_size=2000)
    raw = _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar", _zeroed(tar.data, tar.offsets[4], BLOCKSIZE)),
    )
    seen: list[DiagnosticCode] = []
    with open_archive(
        io.BytesIO(raw),
        config=with_salvage(ArchiveyConfig()),
        on_diagnostic=lambda d: seen.append(d.code),
    ) as reader:
        files = [m for m in reader.members_report().members if m.is_file]
        listed = list(seen)
        assert listed.count(DiagnosticCode.ARCHIVE_REGION_SKIPPED) == 1
        # The package's ar level has a search of its own, so nothing is unavailable.
        assert listed.count(DiagnosticCode.SALVAGE_UNAVAILABLE) == 0
        for member in files:
            reader.read(member)
    assert seen == listed


# ---------------------------------------------------------------------------
# GNU tar comparison (DR-24)
# ---------------------------------------------------------------------------


# A GNU tar run that takes longer than this is a hang.
_GNU_TAR_TIMEOUT = 60


def _has_gnu_tar() -> bool:
    if shutil.which("tar") is None:
        return False
    try:
        version = subprocess.run(
            ["tar", "--version"],
            capture_output=True,
            check=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_GNU_TAR_TIMEOUT,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "GNU tar" in version


_GNU_TAR = _has_gnu_tar()


@pytest.mark.skipif(not _GNU_TAR, reason="needs GNU tar")
@pytest.mark.parametrize(("name", "data", "tar"), _CORPUS, ids=[c[0] for c in _CORPUS])
def test_salvage_extracts_the_member_set_gnu_tar_extracts(
    name: str, data: bytes, tar: _Tar, tmp_path: Path
) -> None:
    path = tmp_path / "d.tar"
    path.write_bytes(data)
    assert set(_list(path, salvage=True).names) == _gnu_extracts(path, tmp_path)


def _gnu_extracts(path: Path, tmp_path: Path) -> set[str]:
    """The files GNU tar extracts from ``path``.

    GNU tar's scan past a bad header stops at a zero block, which salvage reads as a
    block with no header and searches past: ``--ignore-zeros`` reads on. Salvage
    starts no search where the default walk itself ends on a zero block, as the
    default reads that end without an error, so there GNU tar runs without it.
    """
    ignore_zeros = _list(path).error is not None
    out = tmp_path / "gnu"
    out.mkdir()
    subprocess.run(
        [
            "tar",
            *(["--ignore-zeros"] if ignore_zeros else []),
            "-xf",
            str(path),
            "-C",
            str(out),
        ],
        capture_output=True,
        check=False,
        stdin=subprocess.DEVNULL,
        timeout=_GNU_TAR_TIMEOUT,
    )
    return {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}


def test_an_on_source_read_error_during_the_search_escapes_unchanged(
    tmp_path: Path,
) -> None:
    """An exception ``on_source_read`` raises is the caller's own, even a
    ``CorruptionError``: the search does not take it for damage and go on, and the
    listing raises that same exception, not the error that ended the default walk."""
    tar = _build(80, seed=5, max_size=100_000)
    damage = tar.offsets[10] + _INTO_BLOCK
    path = tmp_path / "damaged.tar"
    path.write_bytes(_zeroed(tar.data, damage, BLOCKSIZE))
    assert len(tar.data) > 3 * (1 << 20)
    mine = CorruptionError("raised by the caller's callback")

    def on_read(progress: object) -> None:
        if getattr(progress, "position", 0) > 2 * (1 << 20):
            raise mine

    with (
        open_archive(path, config=SALVAGE, on_source_read=on_read) as reader,
        pytest.raises(CorruptionError) as raised,
    ):
        reader.members()
    assert raised.value is mine


def test_a_global_header_after_a_gap_does_not_apply_to_what_pass_two_finds() -> None:
    """A gzip tar whose first pass reads past a gap and then a PAX global header:
    the second pass lists the gap's members with the global records in force at the
    gap, as the plain tar's one pass does, not with the later header's."""
    rng = random.Random(11)

    def member(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        head = info.tobuf(format=tarfile.USTAR_FORMAT)
        return head + rng.randbytes(size) + bytes(-size % BLOCKSIZE)

    liar = tarfile.TarInfo("liar")
    liar.size = 8 << 20
    late = tarfile.TarInfo._create_pax_generic_header(  # type: ignore[attr-defined]
        {"uname": "late"}, tarfile.XGLTYPE, "utf-8"
    )
    data = member("a", 3) + b"\x01" * BLOCKSIZE
    data += liar.tobuf(format=tarfile.USTAR_FORMAT)
    data += b"".join(member(f"s{i}", 600_000) for i in range(8))
    data += b"".join(member(f"m{i}", 1_000_000) for i in range(6))
    data += late
    data += member("t", 10) + bytes(2 * BLOCKSIZE)

    def owners(source: bytes) -> list[tuple[str, str | None]]:
        with open_archive(io.BytesIO(source), config=SALVAGE) as reader:
            return [(m.name, m.uname) for m in reader.members_report().members]

    plain = owners(data)
    assert ("s0", None) in plain
    assert ("t", "late") in plain
    assert owners(gzip.compress(data, compresslevel=1)) == plain


def _gap_then_members(
    global_records: dict[str, str] | None = None, *, compress: bool = True
) -> bytes:
    """A gzip tar: ``a``, a damaged block, ``liar`` claiming 8 MiB, eight 600 kB
    members and six 1 MB members. The first pass lists ``a`` and ``liar``, records
    a gap inside the claim, and holds the members after it for the second pass.
    ``global_records`` puts a PAX global header after ``s1``, inside the gap."""
    rng = random.Random(13)

    def member(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        head = info.tobuf(format=tarfile.USTAR_FORMAT)
        return head + rng.randbytes(size) + bytes(-size % BLOCKSIZE)

    liar = tarfile.TarInfo("liar")
    liar.size = 8 << 20
    data = member("a", 3) + b"\x01" * BLOCKSIZE
    data += liar.tobuf(format=tarfile.USTAR_FORMAT)
    for i in range(8):
        data += member(f"s{i}", 600_000)
        if i == 1 and global_records is not None:
            data += _global_header(global_records)
    data += b"".join(member(f"m{i}", 1_000_000) for i in range(6))
    data += bytes(2 * BLOCKSIZE)
    return gzip.compress(data, compresslevel=1) if compress else data


def _global_header(records: dict[str, str]) -> bytes:
    return tarfile.TarInfo._create_pax_generic_header(  # type: ignore[attr-defined]
        records, tarfile.XGLTYPE, "utf-8"
    )


@pytest.mark.parametrize(
    "build",
    [lambda r: _gap_then_members(r, compress=False), _two_gaps],
    ids=["one-gap", "two-gaps"],
)
@pytest.mark.parametrize(
    "records",
    [
        {"uname": "mid"},
        {"uname": "mid", "path": "renamed"},
        {"uname": "mid", "size": "2000000"},
        {"uname": "mid", "size": "300000"},
        {"uname": "mid", "size": "1601024"},
    ],
    ids=["uname", "path", "size-up", "size-down", "size-skips"],
)
def test_a_global_header_inside_a_gap_applies_to_the_held_members(
    records: dict[str, str], build: Callable[[dict[str, str]], bytes]
) -> None:
    """A PAX global header inside the gap the first pass reads past: only the
    second pass reads it, and the members the first pass held after the gap are
    read again with it (the re-walk), so the gzip tar lists what the plain tar
    lists, with the same MEMBER_FOUND_BY_SCAN records. With two gaps, the second
    one's search starts from the records the re-walk ended with. A ``size`` record
    moves the held members' ends. The re-walk reads forward from where the second
    pass stands, so the layer still decodes at most twice."""

    def listed(source: bytes) -> tuple[list[object], list[object], int | None]:
        with open_archive(io.BytesIO(source), config=SALVAGE) as reader:
            members = reader.members_report().members
            decode = reader._listing_decode  # type: ignore[attr-defined]
            drawn = None if decode is None else decode.drawn
            found = [
                (d.context.member_id, d.context.offset, d.context.confirmed)
                for d in reader.diagnostics.retained
                if isinstance(d.context, SalvageScanContext)
            ]
            return [(m.name, m.uname, m.size) for m in members], found, drawn

    data = build(records)
    plain, plain_found, _ = listed(data)
    assert plain[-1][1] == "mid"
    gz, gz_found, drawn = listed(gzip.compress(data, compresslevel=1))
    assert gz == plain
    assert gz_found == plain_found
    assert drawn is not None
    assert drawn <= 2 * len(data)


@pytest.mark.parametrize(
    "limits",
    # 120 bytes: room for the found header's offset the first pass keeps
    # (``_FOUND_OFFSET_BYTES``), so a held member is the one that crosses it.
    [ListingLimits(max_members=5), ListingLimits(max_metadata_bytes=120)],
    ids=["members", "metadata"],
)
def test_members_held_for_the_second_pass_count_against_the_listing_limits(
    limits: ListingLimits,
) -> None:
    """The members the first pass holds back count as they are held, so the
    listing stops at the one that crosses a limit, not after both passes."""
    config = ArchiveyConfig(listing_limits=limits)
    with (
        open_archive(
            io.BytesIO(_gap_then_members()), config=with_salvage(config)
        ) as reader,
        pytest.raises(ResourceLimitError, match="held for the second salvage pass"),
    ):
        reader.members()


@pytest.mark.parametrize("codec", [None, "gzip"])
@pytest.mark.parametrize(
    "limits",
    [ListingLimits(max_members=5), ListingLimits(max_metadata_bytes=300)],
    ids=["members", "metadata"],
)
def test_the_listing_limit_keeps_the_members_before_the_later_ones(
    codec: str | None, limits: ListingLimits
) -> None:
    """The listing limit stops the listing after the first members in archive
    order, whichever pass found them: ``s0`` to ``s2``, which the second pass
    finds in the first gap, come before the members the first pass held after it
    (review C4 on #1889). Holding those first refused the listing after
    ``liar1``."""
    data = _two_gaps()
    if codec == "gzip":
        data = gzip.compress(data, 1)
    config = ArchiveyConfig(
        listing_limits=limits, decoder_limits=DecoderLimits(max_ratio=None)
    )
    names: list[str] = []
    with (
        open_archive(io.BytesIO(data), config=with_salvage(config)) as reader,
        pytest.raises(ResourceLimitError),
    ):
        names.extend(member.name for member, _ in reader.stream_members())
    with open_archive(io.BytesIO(data), config=SALVAGE) as reader:
        everything = [member.name for member in reader.members_report().members]
    assert names == everything[: len(names)]
    assert names[:3] == ["a", "liar1", "s0"]


@pytest.mark.parametrize(
    ("seed", "kind", "max_members"),
    [(155, "ustar", 14), (107, "v7", 12), (271, "ustar", 17)],
)
def test_a_listing_limit_hit_in_the_first_pass_still_rewalks_the_gaps(
    seed: int, kind: str, max_members: int
) -> None:
    """When the listing limit stops the first pass, the second pass still decides
    the held members again after each gap (``_rewalk``): a PAX global header a
    member there confirms names the members after it as in the listing without a
    limit, which this one is the start of. Found by a parity sweep of the C4 fix
    on #1889, which skipped the re-walk once the limit had refused a member."""
    data = _generated_tar(seed, kind=kind)
    lifted = DecoderLimits(max_ratio=None)

    def names(limits: ListingLimits) -> list[str]:
        config = ArchiveyConfig(listing_limits=limits, decoder_limits=lifted)
        out: list[str] = []
        with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
            try:
                out.extend(member.name for member, _ in reader.stream_members())
            except ArchiveyError:
                pass
        return out

    limited = names(ListingLimits(max_members=max_members))
    assert len(limited) == max_members
    assert limited == names(ListingLimits())[:max_members]


@pytest.mark.parametrize("codec", [None, "gzip"])
@pytest.mark.parametrize("cap", [2046, 2054])
def test_a_metadata_limit_on_found_headers_keeps_the_members_before_them(
    codec: str | None, cap: int
) -> None:
    """The first pass charges each header a search finds past its first gap to
    ``max_metadata_bytes``. When that charge, not a held member, crosses the cap,
    the members held before it are still listed in archive order, as a one-pass
    walk lists them (review K5 on #1889: the walk ended there and listed only
    ``a`` and ``liar``, so a larger cap listed fewer members)."""
    rng = random.Random(13)
    data = _member("a", b"a") + b"\x01" * BLOCKSIZE + _header("liar", 50 << 20)
    data += rng.randbytes(6 << 20)
    for i in range(30):
        data += _member(f"m{i}", b"x" * 100) + rng.randbytes(BLOCKSIZE)
    data += bytes(2 * BLOCKSIZE)
    if codec == "gzip":
        data = gzip.compress(data, 1)
    lifted = DecoderLimits(max_ratio=None)

    def names(limits: ListingLimits) -> tuple[list[str], ArchiveyError | None]:
        config = ArchiveyConfig(listing_limits=limits, decoder_limits=lifted)
        out: list[str] = []
        with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
            try:
                out.extend(member.name for member, _ in reader.stream_members())
            except ArchiveyError as exc:
                return out, exc
        return out, None

    limited, error = names(ListingLimits(max_metadata_bytes=cap))
    assert limited == names(ListingLimits())[0][: len(limited)]
    assert "m20" in limited
    # The listing ends in the limit's refusal, after the prefix (review K8).
    assert isinstance(error, ResourceLimitError)


def test_a_decoder_ratio_refusal_in_the_first_pass_keeps_the_held_members() -> None:
    """The archive-wide decompression ratio refuses a gzip tar's decode inside 64
    MiB of zeros, after the first pass holds 30 members past its gap. As for a
    listing limit, the members before the refusal are listed in archive order and
    the listing then ends in the ratio's error: the second pass decodes only
    offsets the guard already judged (review K7 on #1889)."""
    rng = random.Random(17)
    data = _member("a", b"a") + b"\x01" * BLOCKSIZE + _header("liar", 6300 << 10)
    data += rng.randbytes(6 << 20)
    for i in range(30):
        data += _member(f"m{i}", b"x" * 100) + rng.randbytes(BLOCKSIZE)
    data += bytes(64 << 20)
    source = gzip.compress(data, 1)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=3, ratio_activation_threshold=1 << 20)
    )
    names: list[str] = []
    with (
        open_archive(io.BytesIO(source), config=with_salvage(config)) as reader,
        pytest.raises(ResourceLimitError, match="ratio"),
    ):
        names.extend(member.name for member, _ in reader.stream_members())
    unlimited = _list(
        source,
        salvage=True,
        config=ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None)),
    ).names
    assert names == unlimited[: len(names)]
    assert "m29" in names


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_the_second_pass_parses_a_pax_header_in_the_room_later_members_hold(
    codec: str | None,
) -> None:
    """A PAX global header in the first gap is parsed in the room the members the
    first pass held after the gap make by being dropped: they give way to the
    earlier members, so the listing is the start of the one
    without a limit, then the limit's error (review C9 on #1889: the header's
    parse failed first, and only ``a`` and ``liar1`` were listed)."""
    data = _two_gaps({"uname": "local-owner"})
    if codec == "gzip":
        data = gzip.compress(data, 1)
    lifted = DecoderLimits(max_ratio=None)

    def names(limits: ListingLimits) -> tuple[list[str], ArchiveyError | None]:
        config = ArchiveyConfig(listing_limits=limits, decoder_limits=lifted)
        out: list[str] = []
        with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
            try:
                out.extend(member.name for member, _ in reader.stream_members())
            except ArchiveyError as exc:
                return out, exc
        return out, None

    limited, error = names(ListingLimits(max_metadata_bytes=512))
    assert isinstance(error, ResourceLimitError)
    assert limited == names(ListingLimits())[0][: len(limited)]
    assert limited[:5] == ["a", "liar1", "s0", "s1", "s2"]


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_pax_header_too_big_for_the_cap_in_a_gap_ends_the_listing_there(
    codec: str | None,
) -> None:
    """A 4 KB PAX global header in the first gap is bigger than the whole 2 KiB
    ``max_metadata_bytes``: no held member can make room for it. The listing ends
    where the second pass stood, as a start of the listing without a limit, then
    raises (review K9 on #1889: the cutoff was where the first pass ended, so the
    members held after the header were listed and the gaps after it skipped)."""
    data = _two_gaps({"comment": "x" * 4000})
    if codec == "gzip":
        data = gzip.compress(data, 1)
    lifted = DecoderLimits(max_ratio=None)

    def names(limits: ListingLimits) -> tuple[list[str], ArchiveyError | None]:
        config = ArchiveyConfig(listing_limits=limits, decoder_limits=lifted)
        out: list[str] = []
        with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
            try:
                out.extend(member.name for member, _ in reader.stream_members())
            except ArchiveyError as exc:
                return out, exc
        return out, None

    limited, error = names(ListingLimits(max_metadata_bytes=2048))
    assert isinstance(error, ResourceLimitError)
    assert limited == names(ListingLimits())[0][: len(limited)]


@pytest.mark.parametrize("codec", [None, "gzip"])
@pytest.mark.parametrize("refused_at", [1, 3, 8])
def test_a_limit_refusal_in_a_rewalk_ends_the_listing_before_the_refused_member(
    codec: str | None, refused_at: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing limit that refuses a member the re-walk after a gap decides ends
    the listing just before that member, as a start of the listing without a limit,
    then raises (review K9, K11 on #1889). No archive built for the review reaches
    this refusal before pass 1 or the gap search refuses, so the test injects it."""
    from archivey.internal.backends.tar.reader import TarReader

    data = _two_gaps({"uname": "zz"})
    if codec == "gzip":
        data = gzip.compress(data, 1)
    lifted = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))

    def names() -> tuple[list[str], ArchiveyError | None]:
        out: list[str] = []
        with open_archive(io.BytesIO(data), config=with_salvage(lifted)) as reader:
            try:
                out.extend(member.name for member, _ in reader.stream_members())
            except ArchiveyError as exc:
                return out, exc
        return out, None

    unlimited = names()[0]

    original_rewalk = TarReader._rewalk
    original_check = TarReader._check_found
    state = {"depth": 0, "decided": 0, "refused": None}

    def rewalk(self: Any, *args: Any, **kwargs: Any) -> Any:
        state["depth"] += 1
        try:
            return original_rewalk(self, *args, **kwargs)
        finally:
            state["depth"] -= 1

    def check_found(self: Any, walker: Any, entry: Any, salvage: Any) -> Any:
        if state["depth"]:
            state["decided"] += 1
            if state["decided"] == refused_at:
                state["refused"] = entry.name.decode()
                raise own_refusal(
                    ResourceLimitError("injected listing limit"),
                    self._nest.refusal_stamp,
                )
        return original_check(self, walker, entry, salvage)

    monkeypatch.setattr(TarReader, "_rewalk", rewalk)
    monkeypatch.setattr(TarReader, "_check_found", check_found)
    limited, error = names()
    assert isinstance(error, ResourceLimitError)
    assert state["refused"] is not None
    assert limited == unlimited[: len(limited)]
    assert unlimited[len(limited)] == state["refused"]


def _gap_member_past_the_gap() -> bytes:
    """``a``, a damaged block, ``liar1`` claiming 8 MiB, ``s0`` of 5 MiB and five
    600 kB members: pass 1 leaves a gap inside the liar's claim, and ``s0``, which
    pass 2 finds in it, ends past the gap more than the walk's hold away, where
    only the offset pass 1's search found (``t0``) confirms it."""
    rng = random.Random(11)

    def header(name: str, size: int) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        return info.tobuf(format=tarfile.USTAR_FORMAT)

    def member(name: str, size: int) -> bytes:
        return header(name, size) + rng.randbytes(size) + bytes(-size % BLOCKSIZE)

    out = member("a", 3) + b"\x01" * BLOCKSIZE + header("liar1", 8 << 20)
    out += member("s0", 5 << 20)
    out += b"".join(member(f"t{i}", 600_000) for i in range(5))
    return out + bytes(2 * BLOCKSIZE)


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_dropped_found_offset_ends_the_listing_before_the_member_it_confirmed(
    codec: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where making room drops the offset of a header the first pass's search found
    (``_drop_furthest``), a gap member whose data ends there is not confirmed as it
    is without the limit, so the listing ends before it, in the limit's error, a
    start of the listing without a limit (review K12 on #1889). No archive built
    for the review drops such an offset before a member's check, so the test
    injects the drop just before the second pass checks that member."""
    from archivey.internal.backends.tar.parser import TarWalker
    from archivey.internal.backends.tar.reader import TarReader

    data = _gap_member_past_the_gap()
    if codec == "gzip":
        data = gzip.compress(data, 1)
    limits = ListingLimits(max_metadata_bytes=64 * 2**20)
    unlimited = _limited_listing(data, limits)[0]

    original_second = TarReader._second_pass
    original_check = TarReader._check_found
    original_confirms = TarWalker.salvage_confirms
    state: dict[str, Any] = {"walk": None, "checking": None, "dropped_for": None}

    def second_pass(self: Any, walker: Any, salvage: Any, held: Any) -> Any:
        state["walk"] = (self, salvage, held)
        try:
            return original_second(self, walker, salvage, held)
        finally:
            state["walk"] = None

    def check_found(self: Any, walker: Any, entry: Any, salvage: Any) -> Any:
        state["checking"] = entry.name.decode()
        return original_check(self, walker, entry, salvage)

    def salvage_confirms(walker: Any, *args: Any, **kwargs: Any) -> Any:
        looked = original_confirms(walker, *args, **kwargs)
        walk = state["walk"]
        if looked is None and walk is not None and state["dropped_for"] is None:
            reader, salvage, held = walk
            pos = walker.position
            if pos in salvage.noted:
                # Past its gap, the member's data ends at an offset the first
                # pass's search found: drop it as making room would.
                state["dropped_for"] = state["checking"]
                while pos in salvage.known:
                    assert reader._drop_furthest(salvage, held, pos - 1) is not None
        return looked

    monkeypatch.setattr(TarReader, "_second_pass", second_pass)
    monkeypatch.setattr(TarReader, "_check_found", check_found)
    monkeypatch.setattr(TarWalker, "salvage_confirms", salvage_confirms)
    limited, error = _limited_listing(data, limits)
    assert state["dropped_for"] is not None
    assert isinstance(error, ResourceLimitError)
    assert limited == unlimited[: len(limited)]
    assert unlimited[len(limited)] == state["dropped_for"]


def _limited_listing(
    data: bytes, limits: ListingLimits
) -> tuple[list[str], ArchiveyError | None]:
    """The names a salvage listing of ``data`` under ``limits`` yields, the decoder
    ratio lifted, and the error that ends it, if any."""
    config = ArchiveyConfig(
        listing_limits=limits, decoder_limits=DecoderLimits(max_ratio=None)
    )
    out: list[str] = []
    with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
        try:
            out.extend(member.name for member, _ in reader.stream_members())
        except ArchiveyError as exc:
            return out, exc
    return out, None


@pytest.mark.parametrize("codec", [None, "gzip"])
@pytest.mark.parametrize("cap", [4100, 4300, 4600, 6000])
def test_the_second_pass_reads_no_extended_header_past_the_metadata_cap(
    codec: str | None, cap: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An extended header the second pass parses is refused before its data is
    read when it does not fit in what is left of ``max_metadata_bytes``, the
    members held after it included; they give way only by being dropped first
    (review C12 on #1889: the held members were left out of the budget, so a
    4,014-byte header was read with 3,974 bytes left)."""
    from archivey.internal.backends.tar.parser import _Charger
    from archivey.internal.backends.tar.reader import TarReader

    data = _two_gaps({"comment": "x" * 4000})
    if codec == "gzip":
        data = gzip.compress(data, 1)
    readers: list[Any] = []
    original_step = TarReader._step
    original_claim = _Charger.claim
    over: list[tuple[int, int]] = []

    def step(self: Any, walker: Any) -> Any:
        if not readers:
            readers.append(self)
        return original_step(self, walker)

    def claim(self: Any, nbytes: int, what: str, **kwargs: Any) -> None:
        # The claim passes only before the bytes are read: what the listing
        # retains then, and the claimed bytes, must fit in the cap.
        original_claim(self, nbytes, what, **kwargs)
        counted = readers[0]._listing_tracker.metadata_bytes
        if counted + nbytes > cap:
            over.append((nbytes, cap - counted))

    monkeypatch.setattr(TarReader, "_step", step)
    monkeypatch.setattr(_Charger, "claim", claim)
    limited, error = _limited_listing(data, ListingLimits(max_metadata_bytes=cap))
    monkeypatch.undo()
    assert over == []
    unlimited = _limited_listing(data, ListingLimits())[0]
    assert limited == unlimited[: len(limited)]
    if limited != unlimited:
        assert isinstance(error, ResourceLimitError)


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_found_offsets_held_after_a_gap_give_way_to_a_header_in_it(
    codec: str | None,
) -> None:
    """The offsets of headers the first pass's search found after a gap, charged to
    ``max_metadata_bytes``, give way to a PAX header the second pass parses in the
    gap, as the members held after it do: the members first in archive order win
    (review C15 on #1889: three later offsets refused the header, and only ``s0``
    and ``s1`` were listed from the gap, fewer than before two passes)."""
    data = _two_gaps({"uname": "local-owner"})
    if codec == "gzip":
        data = gzip.compress(data, 1)
    limited, error = _limited_listing(data, ListingLimits(max_metadata_bytes=450))
    assert isinstance(error, ResourceLimitError)
    assert limited == _limited_listing(data, ListingLimits())[0][: len(limited)]
    assert limited[:7] == ["a", "liar1", "s0", "s1", "s2", "s3", "s4"]


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_rewalk_whose_reached_chain_drops_the_held_tail_lists_a_prefix(
    codec: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chain the re-walk reaches can make room for its headers by dropping the
    held entries past it, and then make no member: the re-walk goes on from the
    held entries left, and the listing is a start of the one without a limit, then
    the limit's error (review C16 on #1889: the re-walk kept its old count of held
    entries and indexed past the list, an ``IndexError``). The drop is made here as
    ``_make_room`` makes it, since no archive built for the review reaches it."""
    from archivey.internal.backends.tar.reader import TarReader

    data = _generated_tar(35, kind="mixed")
    if codec == "gzip":
        data = gzip.compress(data, 1)
    unlimited = _limited_listing(data, ListingLimits())[0]

    original_rewalk = TarReader._rewalk
    original_reread = TarReader._reread_reached_chain
    walks: list[tuple[Any, Any]] = []
    dropped: list[int] = []

    def rewalk(self: Any, walker: Any, salvage: Any, held: Any, *args: Any) -> Any:
        walks.append((salvage, held))
        try:
            return original_rewalk(self, walker, salvage, held, *args)
        finally:
            walks.pop()

    def reread(self: Any, walker: Any, offset: int) -> bool:
        salvage, held = walks[-1]
        while self._drop_furthest(salvage, held, offset) is not None:
            dropped.append(offset)
        return original_reread(self, walker, offset)

    monkeypatch.setattr(TarReader, "_rewalk", rewalk)
    monkeypatch.setattr(TarReader, "_reread_reached_chain", reread)
    config = ArchiveyConfig(
        listing_limits=ListingLimits(max_metadata_bytes=1 << 20),
        decoder_limits=DecoderLimits(max_ratio=None),
    )
    limited: list[str] = []
    with (
        open_archive(io.BytesIO(data), config=with_salvage(config)) as reader,
        pytest.raises(ResourceLimitError),
    ):
        limited.extend(member.name for member, _ in reader.stream_members())
    assert dropped
    assert limited == unlimited[: len(limited)]


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_refusal_at_a_reached_chain_past_the_held_entries_keeps_the_confirmed(
    codec: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing limit that refuses while the re-walk reads the chain where its last
    confirmed member's data ends, past every held entry, keeps that member and the
    ones before it: the listing stops at the chain, not at the gap's start (review
    A1 on #1889: the cutoff fell back to the gap's start and dropped every member
    the re-walk had confirmed). The refusal is made here at that read, since no
    archive built for the review reaches it."""
    from archivey.internal.backends.tar.reader import TarReader
    from archivey.internal.callback_scope import own_refusal

    # The global header in the gap changes every member after it, so the re-walk
    # goes on to the end, where no held entry is left past the last member.
    data = _gap_then_members({"uname": "mid"}, compress=codec == "gzip")
    unlimited = _limited_listing(data, ListingLimits())[0]

    original_rewalk = TarReader._rewalk
    original_reread = TarReader._reread_reached_chain
    held_lists: list[Any] = []
    confirmed: list[str] = []

    def rewalk(self: Any, walker: Any, salvage: Any, held: Any, *args: Any) -> Any:
        held_lists.append(held)
        try:
            return original_rewalk(self, walker, salvage, held, *args)
        finally:
            held_lists.pop()

    def reread(self: Any, walker: Any, offset: int) -> bool:
        held = held_lists[-1]
        if not confirmed and held and held[-1].found.offset < offset:
            confirmed.extend(
                item.entry.name.decode()
                for item in held
                if item.entry.data_end <= offset
            )
            raise own_refusal(
                ResourceLimitError("the test's refusal"), self._nest.refusal_stamp
            )
        return original_reread(self, walker, offset)

    monkeypatch.setattr(TarReader, "_rewalk", rewalk)
    monkeypatch.setattr(TarReader, "_reread_reached_chain", reread)
    config = ArchiveyConfig(
        listing_limits=ListingLimits(max_metadata_bytes=1 << 20),
        decoder_limits=DecoderLimits(max_ratio=None),
    )
    limited: list[str] = []
    with (
        open_archive(io.BytesIO(data), config=with_salvage(config)) as reader,
        pytest.raises(ResourceLimitError),
    ):
        limited.extend(member.name for member, _ in reader.stream_members())
    assert confirmed
    assert limited == unlimited[: len(limited)]
    assert set(confirmed) <= set(limited)


@pytest.mark.parametrize("codec", [None, "gzip"])
@pytest.mark.parametrize("cap", [40, 64, 100, 200])
def test_a_first_pass_refusal_before_any_held_member_still_searches_the_gap(
    codec: str | None, cap: int
) -> None:
    """A listing limit that refuses in the first pass after its first gap, before
    any member is held (the charge for the first found offset past the gap), still
    lets the second pass search that gap: the members first in archive order win,
    and the listing ends in the limit's error (review C20 on #1889: only ``a`` and
    ``liar1`` were listed at a 40-byte cap, where a one-pass walk lists ``s0`` to
    ``s4``)."""
    data = _two_gaps()
    if codec == "gzip":
        data = gzip.compress(data, 1)
    unlimited = _limited_listing(data, ListingLimits())[0]
    limited, error = _limited_listing(data, ListingLimits(max_metadata_bytes=cap))
    assert isinstance(error, ResourceLimitError)
    assert limited == unlimited[: len(limited)]
    assert "s0" in limited


def _nested_listing(
    data: bytes, limits: ListingLimits
) -> tuple[list[str], ArchiveyError | None]:
    """The names a salvage listing of ``data``, read as the one member of an outer
    tar opened under ``limits`` (``open_archive(parent=)``), yields, and the error
    that ends it, if any."""
    outer_tar = io.BytesIO()
    with tarfile.open(fileobj=outer_tar, mode="w", format=tarfile.USTAR_FORMAT) as t:
        info = tarfile.TarInfo("inner.tar")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    outer_tar.seek(0)
    config = ArchiveyConfig(
        listing_limits=limits, decoder_limits=DecoderLimits(max_ratio=None)
    )
    out: list[str] = []
    with (
        open_archive(outer_tar, seekable_members=True, config=config) as outer,
        outer.open("inner.tar") as member,
        open_archive(member, parent=outer, config=SALVAGE) as nested,
    ):
        try:
            out.extend(m.name for m, _ in nested.stream_members())
        except ArchiveyError as exc:
            return out, exc
    return out, None


@pytest.mark.parametrize("count", [3, 6, 12, 20])
def test_a_nest_member_limit_in_salvage_lists_what_the_archive_alone_lists(
    count: int,
) -> None:
    """A nest's ``max_members`` refusing a salvage listing is one of archivey's
    shared limits: the first pass keeps its prefix and the second pass searches its
    gaps, so the nested listing is the one the archive alone lists under the same
    count (review K14 on #1889: the nest limits were not marked as archivey's own)."""
    data = _two_gaps()
    alone, alone_error = _limited_listing(data, ListingLimits(max_members=count))
    nested, nested_error = _nested_listing(data, ListingLimits(max_members=count + 1))
    assert isinstance(alone_error, ResourceLimitError)
    assert isinstance(nested_error, ResourceLimitError)
    assert nested == alone


def _salvage_listing(
    data: bytes, config: ArchiveyConfig
) -> tuple[list[str], ArchiveyError | None]:
    """The names a salvage listing of ``data`` under ``config`` yields, and the
    error that ends it, if any."""
    out: list[str] = []
    with open_archive(io.BytesIO(data), config=with_salvage(config)) as reader:
        try:
            out.extend(member.name for member, _ in reader.stream_members())
        except ArchiveyError as exc:
            return out, exc
    return out, None


@requires("archivey_package_formats")
@pytest.mark.parametrize("cap", ["max_decoded_bytes", "max_nest_decoded_bytes"])
@pytest.mark.parametrize("factor", [1.2, 1.5])
def test_a_decode_cap_in_salvage_of_an_inner_archive_lists_what_it_alone_lists(
    cap: str, factor: float
) -> None:
    """A decode cap refusing the salvage listing of a ``.deb``'s damaged
    ``data.tar.gz``, which archivey opens inside the package, is the TAR's own
    refusal although the package's level may make it on the TAR's behalf: the
    nested listing is the one the ``.tar.gz`` alone lists under the same cap,
    members the second pass finds in a gap included (review K19 on #1889: the
    package's ``max_decoded_bytes`` count stamped it as the package's, and the
    TAR's walk stopped at its first refusal)."""
    from tests.deb_samples import CONTROL, ar as _ar, tar_of as _deb_tar

    data = _two_gaps()
    compressed = gzip.compress(data, 1)
    bound = int(len(data) * factor)
    config = (
        ArchiveyConfig(
            listing_limits=ListingLimits(max_decoded_bytes=bound),
            decoder_limits=DecoderLimits(max_ratio=None),
        )
        if cap == "max_decoded_bytes"
        else ArchiveyConfig(
            decoder_limits=DecoderLimits(max_ratio=None, max_nest_decoded_bytes=bound)
        )
    )
    alone, alone_error = _salvage_listing(compressed, config)
    raw = _ar(
        (b"debian-binary", b"2.0\n"),
        (b"control.tar", _deb_tar([("./control", CONTROL)])),
        (b"data.tar.gz", compressed),
    )
    nested, nested_error = _salvage_listing(raw, config)
    assert "s0" in alone  # inside liar1's claim: found by the second pass
    assert [name for name in nested if name != "DEBIAN/control"] == alone
    assert type(nested_error) is type(alone_error)


def test_a_stamped_refusal_pickles_and_copies() -> None:
    """A refusal of a nest's limits is the caller's once it leaves: it pickles and
    deep-copies like any exception, and such a copy is no longer the reader's own
    (review K16 on #1889: the stamp held the nest's account, with its lock and
    closure). A shallow copy keeps the stamp and stays the reader's own (review C26)."""
    import copy
    import pickle

    from archivey.internal.callback_scope import is_own_refusal

    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in ("x", "y"):
            t.addfile(tarfile.TarInfo(name), io.BytesIO())
    out.seek(0)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    with (
        open_archive(out, config=config) as reader,
        pytest.raises(ResourceLimitError) as info,
    ):
        reader.members_report()
    refusal = info.value
    stamp = reader._nest.refusal_stamp  # type: ignore[attr-defined]
    assert is_own_refusal(refusal, stamp)
    for copied in (pickle.loads(pickle.dumps(refusal)), copy.deepcopy(refusal)):
        assert type(copied) is type(refusal)
        assert str(copied) == str(refusal)
        assert not is_own_refusal(copied, stamp)
    # A shallow copy holds the same token, so it stays the reader's own (review C26).
    shallow = copy.copy(refusal)
    assert shallow is not refusal
    assert is_own_refusal(shallow, stamp)


def test_a_nest_limit_is_one_of_archiveys_own_refusals() -> None:
    """Every nest total refuses with an error stamped with the stamp of the reader
    whose draw refused, which a salvage walk of that reader recovers from like the
    listing limits (review K14 on #1889), and no other reader's walk does, even one
    of the same nest (review C27)."""
    from archivey.internal.callback_scope import is_own_refusal
    from archivey.internal.nesting import NestAccount, NestDraws

    account = NestAccount(lambda: None)
    tight = ArchiveyConfig(decoder_limits=DecoderLimits(max_nest_decoded_bytes=1))
    ours, theirs = (
        NestDraws(account, root=tight, own=tight, judges_ratio=False) for _ in "ab"
    )
    with pytest.raises(ResourceLimitError) as info:
        ours._draw_bytes(2)
    assert is_own_refusal(info.value, ours.refusal_stamp)
    assert not is_own_refusal(info.value, theirs.refusal_stamp)
    assert not is_own_refusal(ResourceLimitError("a caller's"), ours.refusal_stamp)


def _genuine_refusal() -> ResourceLimitError:
    """A real refusal of another reader's listing limits, stamped as that reader's
    own where it was raised: what an application may hold and pass on
    (review C21 on #1889)."""
    from archivey.internal.callback_scope import is_own_refusal

    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in ("x", "y"):
            t.addfile(tarfile.TarInfo(name), io.BytesIO())
    out.seek(0)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    with (
        open_archive(out, config=config) as other,
        pytest.raises(ResourceLimitError) as info,
    ):
        other.members_report()
    assert is_own_refusal(info.value, other._nest.refusal_stamp)  # type: ignore[attr-defined]
    return info.value


def _stop(kind: str) -> ResourceLimitError:
    """The ``ResourceLimitError`` a caller's code raises: one it made itself, or
    another reader's real refusal it passes on."""

    class Stop(ResourceLimitError):
        pass

    return Stop("the caller stops here") if kind == "own" else _genuine_refusal()


@pytest.mark.parametrize("kind", ["own", "relayed"])
def test_a_callbacks_limit_error_in_the_first_pass_leaves_the_read_at_once(
    kind: str,
) -> None:
    """A ``ResourceLimitError`` out of the caller's ``on_diagnostic`` callback is
    the caller's, not a listing limit: it leaves the read where it is raised,
    while the first pass holds members, without a second pass or more callbacks
    (review C11 on #1889). So is another reader's real refusal the callback passes
    on (review C21)."""
    stop = _stop(kind)
    calls_after: list[object] = []
    raised = False

    def callback(diagnostic: object) -> None:
        nonlocal raised
        if raised:
            calls_after.append(diagnostic)
            return
        offset = getattr(getattr(diagnostic, "context", None), "offset", None)
        if isinstance(offset, int) and offset > 15_000_000:
            raised = True
            raise stop

    with (
        open_archive(
            io.BytesIO(_two_gaps()), config=SALVAGE, on_diagnostic=callback
        ) as reader,
        pytest.raises(ResourceLimitError) as info,
    ):
        reader.members_report()
    assert raised
    assert info.value is stop
    assert calls_after == []


def test_a_callbacks_refusal_of_the_same_nest_leaves_the_read_at_once() -> None:
    """A real refusal of this reader's own nest that the caller's ``on_diagnostic``
    passes on (a reader it opens with ``parent=`` hits its own tighter limit) still
    leaves the read at once: an exception out of the callback stops the operation,
    as the errors page promises (review C25 on #1889: 20 more members came
    first)."""
    from archivey.internal.callback_scope import is_own_refusal

    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in ("x", "y"):
            t.addfile(tarfile.TarInfo(name), io.BytesIO())
    tight = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    outer_box: list[Any] = []
    raised: list[BaseException] = []
    calls_after: list[object] = []

    def callback(diagnostic: object) -> None:
        if raised:
            calls_after.append(diagnostic)
            return
        offset = getattr(getattr(diagnostic, "context", None), "offset", None)
        if isinstance(offset, int) and offset > 15_000_000:
            inner.seek(0)
            try:
                with open_archive(inner, config=tight, parent=outer_box[0]) as child:
                    child.members_report()
            except ResourceLimitError as exc:
                raised.append(exc)
                raise

    yielded_after: list[str] = []
    with (
        open_archive(
            io.BytesIO(_two_gaps()), config=SALVAGE, on_diagnostic=callback
        ) as reader,
        pytest.raises(ResourceLimitError) as info,
    ):
        outer_box.append(reader)
        for member, _ in reader.stream_members():
            if raised:
                yielded_after.append(member.name)
    assert raised
    assert info.value is raised[0]
    assert yielded_after == []
    assert calls_after == []
    # The child's refusal, of the same nest, is not the outer reader's own.
    assert not is_own_refusal(raised[0], reader._nest.refusal_stamp)  # type: ignore[attr-defined]


def _same_nest_refusal(outer: Any) -> ResourceLimitError:
    """A real refusal of ``outer``'s own nest: a two-member TAR that a reader opened
    with ``parent=outer`` and ``max_members=1`` refuses."""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w", format=tarfile.USTAR_FORMAT) as t:
        for name in ("x", "y"):
            t.addfile(tarfile.TarInfo(name), io.BytesIO())
    inner.seek(0)
    tight = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    try:
        with open_archive(inner, config=tight, parent=outer) as child:
            child.members_report()
    except ResourceLimitError as exc:
        return exc
    raise AssertionError("the child reader did not refuse")


@pytest.mark.parametrize("door", ["handler", "source"])
def test_a_same_nest_refusal_the_callers_code_relays_leaves_the_read_at_once(
    door: str,
) -> None:
    """A real refusal of another reader of this same nest (one opened with
    ``parent=``) that an application's logging handler or the caller's own stream
    passes on leaves the read at once, as one out of a callback does: salvage
    recovers only a refusal of its own reader's limits (review C27 on #1889: 20
    and 18 more members came first)."""
    from archivey.internal.callback_scope import is_own_refusal

    outer_box: list[Any] = []
    raised: list[BaseException] = []

    def relay() -> None:
        raised.append(_same_nest_refusal(outer_box[0]))
        raise raised[0]

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if not raised and "15817728" in record.getMessage():
                relay()

    class Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if door == "source" and not raised and self.tell() > 15_000_000:
                relay()
            return super().read(size)

        def readinto(self, buffer: Any, /) -> int:
            data = self.read(len(buffer))
            buffer[: len(data)] = data
            return len(data)

    handler = Handler(logging.INFO)
    logger = logging.getLogger("archivey")
    if door == "handler":
        logger.addHandler(handler)
    yielded_after: list[str] = []
    try:
        with (
            open_archive(Source(_two_gaps()), config=SALVAGE) as reader,
            pytest.raises(ResourceLimitError) as info,
        ):
            outer_box.append(reader)
            for member, _ in reader.stream_members():
                if raised:
                    yielded_after.append(member.name)
    finally:
        logger.removeHandler(handler)
    assert raised
    assert info.value is raised[0]
    assert yielded_after == []
    # The child's own refusal, of the same nest: not the outer reader's own.
    assert not is_own_refusal(raised[0], reader._nest.refusal_stamp)  # type: ignore[attr-defined]


@pytest.mark.parametrize("kind", ["own", "relayed"])
def test_a_logging_handlers_limit_error_leaves_the_read_at_once(kind: str) -> None:
    """A ``ResourceLimitError`` out of an application's logging handler is the
    caller's, as one out of a callback is: it leaves the read where it is raised,
    with no more members or log records (review C13 on #1889: 20 more members and
    20 more records came first). So is another reader's real refusal the handler
    passes on (review C21: 20 more members came first)."""
    stop = _stop(kind)
    records_after: list[logging.LogRecord] = []
    raised = False

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            nonlocal raised
            if raised:
                records_after.append(record)
                return
            if "15817728" in record.getMessage():
                raised = True
                raise stop

    handler = Handler(logging.INFO)
    logger = logging.getLogger("archivey")
    logger.addHandler(handler)
    yielded_after: list[str] = []
    try:
        with (
            open_archive(io.BytesIO(_two_gaps()), config=SALVAGE) as reader,
            pytest.raises(ResourceLimitError) as info,
        ):
            for member, _ in reader.stream_members():
                if raised:
                    yielded_after.append(member.name)
    finally:
        logger.removeHandler(handler)
    assert raised
    assert info.value is stop
    assert records_after == []
    assert yielded_after == []


@pytest.mark.parametrize("kind", ["own", "relayed"])
def test_a_log_record_factorys_limit_error_leaves_the_read_at_once(kind: str) -> None:
    """A ``ResourceLimitError`` out of an application's log record factory, which
    runs before any handler, leaves the read at once: one the factory made carries
    no stamp, and another reader's real refusal carries that reader's nest's stamp,
    not this one's (review C24 on #1889: 20 more members and 20 more factory calls
    came first)."""
    stop = _stop(kind)
    made = logging.getLogRecordFactory()
    calls_after: list[str] = []
    raised = False

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        nonlocal raised
        record = made(*args, **kwargs)
        if not record.name.startswith("archivey"):
            return record
        if raised:
            calls_after.append(record.getMessage())
        elif "15817728" in record.getMessage():
            raised = True
            raise stop
        return record

    logging.setLogRecordFactory(factory)
    yielded_after: list[str] = []
    try:
        with (
            open_archive(io.BytesIO(_two_gaps()), config=SALVAGE) as reader,
            pytest.raises(ResourceLimitError) as info,
        ):
            for member, _ in reader.stream_members():
                if raised:
                    yielded_after.append(member.name)
    finally:
        logging.setLogRecordFactory(made)
    assert raised
    assert info.value is stop
    assert calls_after == []
    assert yielded_after == []


@pytest.mark.parametrize("kind", ["own", "relayed"])
def test_a_callers_sources_limit_error_leaves_the_read_at_once(kind: str) -> None:
    """A ``ResourceLimitError`` raised by the caller's own seekable stream, outside
    any callback, is the caller's: it leaves the read where it is raised, while the
    first pass holds members, with no more members after it (review C18 on #1889:
    eight more members came first). So is another reader's real refusal the stream
    passes on (review C21: 18 more members came first). Only a refusal of this
    reader's own listing or decoder limits is recovered from."""
    stop = _stop(kind)
    data = _two_gaps()
    raised = False

    class Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            nonlocal raised
            if not raised and self.tell() > 15_000_000:
                raised = True
                raise stop
            return super().read(size)

        def readinto(self, buffer: Any, /) -> int:
            data = self.read(len(buffer))
            buffer[: len(data)] = data
            return len(data)

    yielded_after: list[str] = []
    with (
        open_archive(Source(data), config=SALVAGE) as reader,
        pytest.raises(ResourceLimitError) as info,
    ):
        for member, _ in reader.stream_members():
            if raised:
                yielded_after.append(member.name)
    assert raised
    assert info.value is stop
    assert yielded_after == []


def test_an_fsspec_file_systems_relayed_refusal_leaves_the_read_at_once() -> None:
    """Another reader's real refusal that an fsspec file system's range read
    passes on carries that reader's nest's stamp, not this one's: it leaves the
    salvage read at once, with no more members after it (review C23 on #1889: 24
    more members came first)."""
    fsspec = pytest.importorskip("fsspec")
    from fsspec.implementations.memory import MemoryFileSystem

    stop = _genuine_refusal()
    raised = False

    class Relaying(MemoryFileSystem):
        def cat_file(
            self, path: str, start: Any = None, end: Any = None, **kw: Any
        ) -> Any:
            nonlocal raised
            if not raised and start is not None and start > 15_000_000:
                raised = True
                raise stop
            return super().cat_file(path, start=start, end=end, **kw)

    fs = Relaying(skip_instance_cache=True)
    fs.store = {}
    fs.pipe("/c23/a.tar", _two_gaps())
    of = fsspec.core.OpenFile(fs, "/c23/a.tar")
    yielded_after: list[str] = []
    with (
        open_archive(of, config=SALVAGE) as reader,
        pytest.raises(ResourceLimitError) as info,
    ):
        for member, _ in reader.stream_members():
            if raised:
                yielded_after.append(member.name)
    assert raised
    assert info.value is stop
    assert yielded_after == []


class _Unwritable(RuntimeError):
    """A caller's exception that refuses new attributes with a ``TypeError``,
    raises on reading one it lacks, and hides its ``__dict__`` behind a property
    that raises (review C17 on #1889)."""

    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("no new attributes")

    def __getattribute__(self, name: str) -> object:
        if name.startswith("_archivey"):
            raise TypeError("no such attribute")
        return super().__getattribute__(name)

    @property
    def __dict__(self) -> dict[str, object]:  # type: ignore[override]
        raise TypeError("no __dict__")


def test_a_callbacks_exception_that_refuses_attributes_propagates_as_itself() -> None:
    """An exception out of a caller's callback whose type refuses attribute writes,
    or reads, propagates as itself: archivey marks where it came from without the
    type's attribute hooks (review C14 on #1889: a ``TypeError`` from the
    exception's ``__setattr__`` propagated in its place)."""
    raised: list[BaseException] = []

    def callback(diagnostic: object) -> None:
        exc = _Unwritable("the caller stops here")
        raised.append(exc)
        raise exc

    with (
        open_archive(
            io.BytesIO(_two_gaps()), config=SALVAGE, on_diagnostic=callback
        ) as reader,
        pytest.raises(_Unwritable) as caught,
    ):
        reader.members_report()
    assert caught.value is raised[0]


def test_reading_and_setting_archiveys_marks_calls_no_attribute_hook() -> None:
    """Every mark archivey keeps on an exception, which may be a caller's, is read
    and set without the exception type's attribute hooks (review C14 on #1889)."""
    from archivey.internal.reader_state import is_closed_reader_error
    from archivey.internal.streams.callers_source import (
        from_callers_source,
        from_source_callback,
        mark_source_callback,
    )

    exc = _Unwritable("the caller's")
    for read in (
        is_closed_reader_error,
        from_callers_source,
        from_source_callback,
    ):
        assert read(exc) is False
    mark_source_callback(exc)
    assert from_source_callback(exc) is True
    assert from_callers_source(exc) is True


class _HookedDict(dict):
    """A ``__dict__`` whose own methods raise: archivey's marks must not call them."""

    def get(self, *args: object) -> object:
        raise TypeError("the dict's get hook ran")

    def __getitem__(self, key: object) -> object:
        raise TypeError("the dict's getitem hook ran")

    def __setitem__(self, key: object, value: object) -> None:
        raise TypeError("the dict's setitem hook ran")


def test_marks_call_no_hook_of_an_exceptions_dict_subclass() -> None:
    """An exception whose ``__dict__`` is a ``dict`` subclass still propagates as
    itself out of a callback, and its marks and stamps are read and set without
    that subclass's methods (review K15 on #1889)."""
    from archivey.internal.callback_scope import (
        has_mark,
        is_own_refusal,
        own_refusal,
        set_mark,
        user_callback,
    )

    exc = ValueError("the caller's")
    exc.__dict__ = _HookedDict()
    assert has_mark(exc, "_some_mark") is False
    set_mark(exc, "_some_mark")
    assert has_mark(exc, "_some_mark") is True
    # No ``match=``: pytest reads ``__notes__`` off the exception to match, and on
    # PyPy every attribute read goes through the ``__dict__``'s own ``__getitem__``.
    with pytest.raises(ValueError) as info, user_callback():
        raise exc
    assert info.value is exc
    owner = object()
    assert is_own_refusal(exc, owner) is False
    assert own_refusal(exc, owner) is exc
    # It left a callback, so it is not the reader's own even with the stamp (C25).
    assert is_own_refusal(exc, owner) is False
    fresh = ValueError("archivey's")
    fresh.__dict__ = _HookedDict()
    assert own_refusal(fresh, owner) is fresh
    assert is_own_refusal(fresh, owner) is True


def _member(name: str, content: bytes) -> bytes:
    info = tarfile.TarInfo(name)
    info.size = len(content)
    pad = -len(content) % BLOCKSIZE
    return info.tobuf(tarfile.USTAR_FORMAT) + content + b"\0" * pad


def _extended_header(typeflag: bytes, size: int) -> bytes:
    info = tarfile.TarInfo("././@PaxHeader")
    info.type = typeflag
    info.size = size
    return info.tobuf(tarfile.USTAR_FORMAT)


@pytest.mark.parametrize("compress", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize(
    "typeflag", [tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME]
)
def test_a_found_extended_header_too_big_for_the_archive_is_passed_over(
    typeflag: bytes, compress: bool
) -> None:
    # The search finds an extended header whose size names more bytes than the
    # archive holds, and more than max_metadata_bytes. It is not a member: the
    # search goes on past it, as past any header whose chain does not parse.
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(typeflag, 70_000_000)
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    if compress:
        data = gzip.compress(data)
        # A codec walk cannot tell whether it holds the data without reading it:
        # the limit stays a limit, as in the default walk.
        with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
            _list(data, salvage=True)
        return
    salvage = _list(data, salvage=True)
    assert salvage.names == ["before.txt", "after.txt"]
    assert isinstance(salvage.error, CorruptionError)


def test_a_found_extended_header_within_the_cap_the_file_lacks_is_passed_over() -> None:
    # The size fits max_metadata_bytes but not what before.txt left of it, and the
    # file does not hold the data: the header is noise, not a limit hit.
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XHDTYPE, 99_999)
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    limits = ListingLimits(max_metadata_bytes=100_000)
    salvage = _list(data, salvage=True, config=ArchiveyConfig(listing_limits=limits))
    assert salvage.names == ["before.txt", "after.txt"]


@pytest.mark.parametrize("compress", [False, True], ids=["plain", "gzip"])
def test_a_found_extended_header_over_the_cap_the_archive_holds_hits_the_limit(
    compress: bool,
) -> None:
    # The archive holds the found PAX member, whose x header alone weighs more
    # than max_metadata_bytes: the default walk refuses it, and so does salvage,
    # rather than list the member under its cut ustar name.
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("dir/" + "L" * 150)
        info.size = 1
        info.pax_headers = {"comment": "c" * 1000}
        tar.addfile(info, io.BytesIO(b"m"))
    data = _member("before.txt", b"before") + b"X" * BLOCKSIZE + out.getvalue()
    if compress:
        data = gzip.compress(data)
    limits = ListingLimits(max_metadata_bytes=1000)
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        _list(data, salvage=True, config=ArchiveyConfig(listing_limits=limits))


@pytest.mark.parametrize(
    "typeflag", [tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME]
)
def test_an_unconfirmed_found_member_after_extended_headers_is_listed_once(
    typeflag: bytes,
) -> None:
    # The search finds m.txt's chain at its extended header, and nothing confirms
    # m.txt (junk follows its data). The next search starts after m.txt's own
    # header, not inside its chain, so the member header is not found again.
    record = (
        b"21 path=hijacked.txt\n"
        if typeflag != tarfile.GNUTYPE_LONGNAME
        else b"longname.txt\0"
    )
    payload = record + b"\0" * (-len(record) % BLOCKSIZE)
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(typeflag, len(record))
        + payload
        + _member("m.txt", b"m")
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + b"\0" * (2 * BLOCKSIZE)
    )
    salvage = _list(data, salvage=True)
    # A found g header applies to its own member; nothing confirms m.txt, so it
    # does not reach the members after it.
    expected = {
        tarfile.XHDTYPE: ["before.txt", "hijacked.txt", "real.txt"],
        tarfile.XGLTYPE: ["before.txt", "hijacked.txt", "real.txt"],
        tarfile.GNUTYPE_LONGNAME: ["before.txt", "longname.txt", "real.txt"],
    }[typeflag]
    assert salvage.names == expected
    assert [content for _, _, content in salvage.members] == [b"before", b"m", b"real"]


def test_a_found_extended_header_the_archive_holds_still_hits_the_limit() -> None:
    # The archive holds the found x header's data, which fits max_metadata_bytes
    # but not what the members before it left: a limit hit, as in the default walk.
    record = b"509 comment=" + b"c" * 496 + b"\n"
    assert len(record) == 509
    pax = record + b"\0" * (-len(record) % BLOCKSIZE)
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XHDTYPE, len(record))
        + pax
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    limits = ListingLimits(max_metadata_bytes=len(record) + 1)
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes"):
        _list(data, salvage=True, config=ArchiveyConfig(listing_limits=limits))


def test_a_found_global_header_whose_chain_makes_no_member_changes_nothing() -> None:
    # The search finds a g header, but the block after its records is not a
    # header: the chain makes no member, and its records must not apply to the
    # member the search finds next.
    record = b"21 path=hijacked.txt\n"
    pax = record + b"\0" * (-len(record) % BLOCKSIZE)
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XGLTYPE, len(record))
        + pax
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + b"\0" * (2 * BLOCKSIZE)
    )
    salvage = _list(data, salvage=True)
    assert salvage.names == ["before.txt", "real.txt"]
    assert salvage.members[1][2] == b"real"


@pytest.mark.parametrize(
    "raw",
    ["日本語のファイル名.txt".encode(), "café".encode(), b"plain", b"bad\xff\xfe"],
    ids=["cjk", "accent", "ascii", "not-utf8"],
)
def test_held_text_weighs_what_its_member_keeps(raw: bytes) -> None:
    """A held entry's text is charged what the decoded text weighs in the listing
    limits, not four bytes per byte; bytes that are not UTF-8 keep the upper bound."""
    from archivey.internal.backends.tar.reader import _text_weight
    from archivey.internal.listing_limits import str_retained_bytes

    weight = _text_weight(raw)
    try:
        assert weight == str_retained_bytes(raw.decode("utf-8"))
    except UnicodeDecodeError:
        assert weight == 4 * len(raw)


@requires("archivey_package_formats")
@pytest.mark.parametrize(
    "typeflag", [tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME]
)
def test_a_trusted_found_member_after_extended_headers_is_listed_once_in_a_deb(
    typeflag: bytes,
) -> None:
    # A forward-only walk (a deb's data.tar) trusts m.txt's lying size; when
    # nothing confirms it, the search goes back from after m.txt's own header,
    # not from inside its chain, as the plain .tar's search does.
    # A g header counts for later members only once its member is confirmed: a
    # trusted member nothing confirms leaves real.txt and real2.txt their names.
    record = (
        b"longname.txt\0"
        if typeflag == tarfile.GNUTYPE_LONGNAME
        else b"21 path=hijacked.txt\n"
    )
    payload = record + b"\0" * (-len(record) % BLOCKSIZE)
    info = tarfile.TarInfo("m.txt")
    info.size = 8 << 20
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(typeflag, len(record))
        + payload
        + info.tobuf(tarfile.USTAR_FORMAT)
        + b"m" * BLOCKSIZE
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + _member("real2.txt", b"r2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    plain = _list(data, salvage=True).names
    deb = [
        n
        for n in _list(_as_deb(data), salvage=True).names
        if not n.startswith("DEBIAN")
    ]
    assert deb == plain
    assert (
        plain.count("m.txt") + plain.count("hijacked.txt") + plain.count("longname.txt")
        == 1
    )


def test_a_found_global_header_before_an_unconfirmed_member_renames_nothing_after() -> (
    None
):
    # A found g header, then a bare member header nothing confirms: the g header
    # applies to that member alone, and the confirmed members after it keep
    # their own names.
    record = b"21 path=hijacked.txt\n"
    pax = record + b"\0" * (-len(record) % BLOCKSIZE)
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XGLTYPE, len(record))
        + pax
        + _member("bogus", b"")
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + _member("real2.txt", b"r2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    salvage = _list(data, salvage=True)
    assert salvage.names == ["before.txt", "hijacked.txt", "real.txt", "real2.txt"]
    # The diagnostic says what the listing shows: the g header renamed only its
    # own member.
    (found,) = [
        d
        for d in salvage.of(DiagnosticCode.MEMBER_FOUND_BY_SCAN)
        if d.context.member_name == "hijacked.txt"  # type: ignore[union-attr]
    ]
    assert "global PAX header in its chain applies to it alone" in found.message


# ---------------------------------------------------------------------------
# A found member nothing confirms changes nothing that outlives it
# ---------------------------------------------------------------------------

# The paths a salvage walk runs on: a seekable walk over a file, a walk over a codec
# stream (through a window), the forward-only walk of a deb's data.tar, and a
# stream_members() pass.
_PATHS = ["plain", "gzip", "deb", "stream_members"]


def _names_on(path: str, data: bytes) -> list[str]:
    """The names salvage lists for the tar ``data`` on ``path`` (see :data:`_PATHS`),
    without the deb's control member."""
    if path == "stream_members":
        # Names only: a member whose size lies past the end fails its read.
        names: list[str] = []
        with open_archive(io.BytesIO(data), config=SALVAGE) as reader:
            try:
                for member, _ in reader.stream_members():
                    names.append(member.name)
            except CorruptionError:
                pass
        return names
    source = {"plain": data, "gzip": gzip.compress(data, 1), "deb": _as_deb(data)}[path]
    listed = _list(source, salvage=True).names
    return [name for name in listed if not name.startswith("DEBIAN")]


def _v7_member(name: str, content: bytes) -> bytes:
    """A member whose header has no magic (a v7 header), its checksum fixed."""
    out = bytearray(_member(name, content))
    out[257:265] = bytes(8)
    out[148:156] = b" " * 8
    out[148:156] = b"%06o\x00 " % sum(out[:BLOCKSIZE])
    return bytes(out)


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("first", ["ustar", "v7"])
def test_salvage_finds_v7_and_ustar_headers_after_either_kind(
    first: str, path: str
) -> None:
    # A mixed archive: a member of either kind, then damage before each of a v7
    # and a ustar member. The search takes both kinds wherever it runs, whatever
    # the walk listed before (davi, 2026-11-26).
    make = _member if first == "ustar" else _v7_member
    data = (
        make("first.txt", b"first")
        + b"X" * BLOCKSIZE
        + _v7_member("v7.txt", b"v7")
        + _member("ustar.txt", b"u")
        + b"Y" * BLOCKSIZE
        + _v7_member("v7b.txt", b"v7b")
        + _member("ustar2.txt", b"u2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    assert _names_on(path, data) == [
        "first.txt",
        "v7.txt",
        "ustar.txt",
        "v7b.txt",
        "ustar2.txt",
    ]


@pytest.mark.parametrize("path", ["plain", "gzip"])
@pytest.mark.parametrize("lost", [BLOCKSIZE, 4096])
def test_salvage_finds_a_v7_member_past_a_lost_start(path: str, lost: int) -> None:
    # A v7 archive whose first bytes are lost: nothing was listed before the
    # damage, and the search still takes the v7 headers after it.
    data = b"".join(
        _v7_member(f"m{i}.txt", bytes([65 + i]) * (300 + 700 * i)) for i in range(6)
    )
    damaged = b"Q" * lost + data[lost:] + b"\0" * (2 * BLOCKSIZE)
    fmt = ArchiveFormat.TAR if path == "plain" else ArchiveFormat.TAR_GZ
    source = damaged if path == "plain" else gzip.compress(damaged, 1)
    listing = _list(source, salvage=True, format=fmt)
    names = [name for name, _, _ in listing.members]
    assert names and names == [f"m{i}.txt" for i in range(6 - len(names), 6)]
    for name, _, content in listing.members:
        i = int(name[1])
        assert content == bytes([65 + i]) * (300 + 700 * i)


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("claim", ["no-member", "unconfirmed", "trusted"])
def test_a_found_global_header_nothing_confirms_renames_nothing_after(
    claim: str, path: str
) -> None:
    # A found g header, then a chain that makes no member, a member nothing
    # confirms, or a member whose size lies past the hold (trusted on a
    # forward-only walk, then not confirmed). On every walk the members after it
    # keep their own names.
    record = b"21 path=hijacked.txt\n"
    info = tarfile.TarInfo("m.txt")
    info.size = 8 << 20 if claim == "trusted" else 0
    member = b"" if claim == "no-member" else info.tobuf(tarfile.USTAR_FORMAT)
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XGLTYPE, len(record))
        + record.ljust(BLOCKSIZE, b"\0")
        + member
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + _member("real2.txt", b"r2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    names = _names_on(path, data)
    assert names[-2:] == ["real.txt", "real2.txt"]


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("after", ["v7", "ustar", "junk"])
def test_a_trusted_member_is_confirmed_only_by_a_header_that_passes_the_checks(
    path: str, after: str
) -> None:
    # big.bin is larger than the hold, so a forward-only walk trusts its size. A v7
    # or ustar header after its data confirms it on every walk. A block that is
    # neither confirms nothing, so the search goes back inside big.bin's data and
    # finds after.txt, as a seekable walk does.
    big = random.Random(3).randbytes(5 << 20)
    next_member = {
        "v7": _v7_member("next.txt", b"v"),
        "ustar": _member("next.txt", b"v"),
        "junk": b"J" * BLOCKSIZE,
    }[after]
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _member("big.bin", big)
        + next_member
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    expected = ["before.txt", "big.bin"] + (["next.txt"] if after != "junk" else [])
    assert _names_on(path, data) == [*expected, "after.txt"]


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("kind", ["ustar", "v7"])
def test_a_member_cut_short_after_a_found_one_ends_the_pass_in_its_error(
    path: str, kind: str
) -> None:
    # second.txt's header is damaged, the search finds third.txt, and the walk
    # reaches big.bin from it, whose data the file cuts 20000 bytes in, as a
    # truncated download does. The walk past big.bin ends where its size points,
    # past the archive's end: no search starts there, and the pass ends in the
    # default walk's error, after what GNU tar --ignore-zeros lists.
    make = _member if kind == "ustar" else _v7_member
    data = (
        make("first.txt", b"1" * 100)
        + b"\xff" * BLOCKSIZE
        + b"2" * 100
        + bytes(BLOCKSIZE - 100)
        + make("third.txt", b"3" * 100)
        + make("big.bin", b"B" * 100_000)
    )
    data = data[: 4 * BLOCKSIZE + 20_000]
    expected = ["first.txt", "third.txt", "big.bin"]
    if path == "stream_members":
        names: list[str] = []
        with (
            open_archive(io.BytesIO(data), config=SALVAGE) as reader,
            pytest.raises(CorruptionError),
        ):
            for member, _ in reader.stream_members():
                names.append(member.name)
        assert names == expected
        return
    source = {"plain": data, "gzip": gzip.compress(data, 1), "deb": _as_deb(data)}[path]
    listing = _list(source, salvage=True)
    assert [n for n in listing.names if not n.startswith("DEBIAN")] == expected
    assert isinstance(listing.error, CorruptionError)


def test_a_search_from_past_the_archive_end_searches_nothing() -> None:
    # The invariant behind the test above, at the walker's one search entry: a
    # start built from a size the archive gives may lie past the known end, and
    # the search there is empty rather than an assertion in the shared search.
    data = _member("a.txt", b"a") + b"X" * BLOCKSIZE
    state = SalvageState(
        requested=True,
        enabled=True,
        limits=SalvageLimits(),
        collector=collector_from_config(ArchiveyConfig()),
        archive_name=None,
        format_name="TAR",
    )
    walker = TarWalker(io.BytesIO(data), seekable=True, end=len(data))
    result = walker.salvage_search(state, len(data) + 80 * BLOCKSIZE, layer="archive")
    assert result.found is None
    assert not result.limit_reached


def _pax_record(key: str, value: str) -> bytes:
    body = f" {key}={value}\n"
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length += 1
    return f"{length}{body}".encode()


@requires_for("archivey_package_formats", "deb")
@pytest.mark.parametrize("path", _PATHS)
def test_a_found_sparse_map_too_big_for_its_data_is_passed_over(path: str) -> None:
    # A found PAX 1.0 sparse member whose map count claims more entries than its
    # 512-byte data area can hold: the charge is for bytes no walk can find there,
    # so the chain makes no member, as a found extended header too big for the
    # archive makes none. The search goes on and the pass ends in the damage.
    records = b"".join(
        _pax_record(key, value)
        for key, value in [
            ("GNU.sparse.major", "1"),
            ("GNU.sparse.minor", "0"),
            ("GNU.sparse.name", "s.bin"),
            ("GNU.sparse.realsize", "1000"),
        ]
    )
    member = tarfile.TarInfo("GNUSparseFile.0/s.bin")
    member.size = BLOCKSIZE
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XHDTYPE, len(records))
        + records.ljust(BLOCKSIZE, b"\0")
        + member.tobuf(tarfile.USTAR_FORMAT)
        + b"100000000\n".ljust(BLOCKSIZE, b"\0")
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    names = _names_on(path, data)
    assert names[0] == "before.txt"
    assert names[-1] == "after.txt"
    assert "s.bin" not in names


def test_a_found_sparse_map_the_file_lacks_is_passed_over() -> None:
    # The map count fits the member's claimed data area, but the file ends long
    # before the bytes the count needs: on a file the walk knows that, as for a
    # found extended header.
    records = b"".join(
        _pax_record(key, value)
        for key, value in [
            ("GNU.sparse.major", "1"),
            ("GNU.sparse.minor", "0"),
            ("GNU.sparse.name", "s.bin"),
            ("GNU.sparse.realsize", "1000"),
        ]
    )
    member = tarfile.TarInfo("GNUSparseFile.0/s.bin")
    member.size = 8 << 30
    data = (
        _member("before.txt", b"before")
        + b"X" * BLOCKSIZE
        + _extended_header(tarfile.XHDTYPE, len(records))
        + records.ljust(BLOCKSIZE, b"\0")
        + member.tobuf(tarfile.GNU_FORMAT)
        + b"100000000\n".ljust(BLOCKSIZE, b"\0")
        + _member("after.txt", b"after")
        + b"\0" * (2 * BLOCKSIZE)
    )
    listing = _list(data, salvage=True)
    assert listing.names[0] == "before.txt"
    assert listing.names[-1] == "after.txt"
    assert "s.bin" not in listing.names
    # The default walk over the same member, intact, still hits the limit.
    with pytest.raises(ResourceLimitError, match="sparse map"):
        _list(data[3 * BLOCKSIZE :])


# ---------------------------------------------------------------------------
# The two-pass walk keeps a found chain provisional too
# ---------------------------------------------------------------------------


def _gap_maker() -> bytes:
    """A found header claiming 8 MiB past the end: on a codec stream the first pass
    reads to the end and searches only the last 4 MiB, so the bytes after this
    header and before the :func:`_gap_filler` are a gap the second pass searches,
    and the members after the filler are held."""
    info = tarfile.TarInfo("liar")
    info.size = 8 << 20
    return info.tobuf(tarfile.USTAR_FORMAT) + b"Z" * BLOCKSIZE


def _gap_filler() -> bytes:
    return random.Random(5).randbytes(4_300_000 // BLOCKSIZE * BLOCKSIZE)


def _pax_listing(data: bytes) -> list[tuple[str, object]]:
    with open_archive(io.BytesIO(data), config=SALVAGE) as reader:
        members = reader.members_report().members
        return [(m.name, m.extra.get("tar.pax_headers")) for m in members]


def test_the_second_pass_finds_v7_members_in_a_gap_before_ustar_ones() -> None:
    # A v7 archive with ustar members after a gap: the second pass finds the v7
    # members in the gap, as the one pass over the plain tar does.
    data = (
        _v7_member("a.txt", b"a")
        + b"X" * BLOCKSIZE
        + _gap_maker()
        + _v7_member("v1.txt", b"1")
        + _v7_member("v2.txt", b"2")
        + _gap_filler()
        + b"W" * BLOCKSIZE
        + _member("late.txt", b"late")
        + _member("late2.txt", b"l2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    plain = _list(data, salvage=True).names
    assert plain == ["a.txt", "liar", "v1.txt", "v2.txt", "late.txt", "late2.txt"]
    assert _list(gzip.compress(data, 1), salvage=True).names == plain


def test_the_rewalk_after_a_gap_does_not_carry_an_unconfirmed_global_header() -> None:
    # The gap holds a global header with a confirmed member (pass 2 only); the
    # first pass held u.txt, found with a g header and confirmed by nothing, then
    # real.txt. The re-walk applies the gap's records to real.txt, and u.txt's g
    # header to u.txt alone, as the one-pass walk of the plain tar does.
    data = (
        _member("before.txt", b"b")
        + b"X" * BLOCKSIZE
        + _gap_maker()
        + _global_header({"uname": "gone1"})
        + _member("in.txt", b"in")
        + _member("in2.txt", b"i2")
        + _gap_filler()
        + b"W" * BLOCKSIZE
        + _global_header({"path": "hijacked.txt"})
        + _member("u.txt", b"")
        + b"Y" * BLOCKSIZE
        + _member("real.txt", b"real")
        + _member("real2.txt", b"r2")
        + b"\0" * (2 * BLOCKSIZE)
    )
    plain = _pax_listing(data)
    assert plain[-2:] == [
        ("real.txt", {"uname": "gone1"}),
        ("real2.txt", {"uname": "gone1"}),
    ]
    assert _pax_listing(gzip.compress(data, 1)) == plain


# ---------------------------------------------------------------------------
# Two passes list what one pass lists: plain against gzip on generated tars
# ---------------------------------------------------------------------------


def _salvage_snapshot(source: bytes) -> tuple[list[tuple[object, ...]], str]:
    """Each listed member's name, uname, size, and its ``MEMBER_FOUND_BY_SCAN``
    record (confirmed, and whether the walk reached it rather than a search), and
    the type of the error the listing ends in.

    The generated tars' data is runs of one byte, which some zlib builds (Fedora's
    zlib-ng) compress past the default ``max_ratio``: the ratio guard is lifted, the
    same for the plain tar and the gzip one, so the two compare like for like."""
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(io.BytesIO(source), config=with_salvage(config)) as reader:
        report = reader.members_report()
        scans = {
            d.context.member_id: (d.context.confirmed, "walk reached it" in d.message)
            for d in reader.diagnostics.retained
            if isinstance(d.context, SalvageScanContext)
        }
        members = [
            (m.name, m.uname, m.size, scans.get(i))
            for i, m in enumerate(report.members)
        ]
        return members, type(report.error).__name__


def _generated_tar(seed: int, *, kind: str = "ustar") -> bytes:
    """A damaged tar of 10 to 25 random items after ``a`` and a damaged block:
    members up to 1.3 MB, headers that claim 5 to 12 MiB they do not hold, damaged
    blocks, and PAX global headers (``uname``, ``size`` or ``path``) before a
    member or a liar. With ``kind`` ``"v7"`` every header has no magic; with
    ``"mixed"``, ``a`` has none, and each later one has none by chance (one liar in
    two, four members in five)."""
    rng = random.Random(seed)

    def header(name: str, size: int, share: float | None = None) -> bytes:
        no_magic = kind == "v7" or (
            kind == "mixed" and (share is None or rng.random() < share)
        )
        info = tarfile.TarInfo(name)
        info.size = size
        block = bytearray(info.tobuf(tarfile.USTAR_FORMAT))
        if no_magic:
            block[257:265] = bytes(8)
            block[148:156] = b" " * 8
            block[148:156] = b"%06o\x00 " % sum(block)
        return bytes(block)

    def body(size: int) -> bytes:
        return bytes([rng.randrange(1, 255)]) * size + bytes(-size % BLOCKSIZE)

    out = header("a", 3) + body(3) + b"\x01" * BLOCKSIZE
    for i in range(rng.randrange(10, 26)):
        draw = rng.random()
        if draw < 0.15:
            key = rng.choice(["uname", "size", "path"])
            value = {
                "uname": f"u{i}",
                "size": str(rng.randrange(1, 1_000_000)),
                "path": f"p{i}",
            }[key]
            out += _global_header({key: value})
            draw = rng.random() * 0.75
        if draw < 0.15:
            out += header(f"l{i}", rng.randrange(5 << 20, 12 << 20), 0.5)
            out += body(rng.randrange(0, 4) * BLOCKSIZE)
        elif draw < 0.25:
            out += b"\x01" * BLOCKSIZE
        else:
            size = rng.randrange(0, 1_300_000)
            out += header(f"r{i}", size, 0.8) + body(size)
    return out + bytes(2 * BLOCKSIZE)


# Seeds whose gzip listing differed from the plain one (names, owners, sizes, or
# the MEMBER_FOUND_BY_SCAN record), and a few that never did. A wider sweep of
# 2000 USTAR seeds, 500 pure-v7 seeds and 500 mixed ones lists the same on both.
_PARITY_SEEDS = [0, 1, 11, 15, 32, 35, 36, 38, 44, 156, 158, 179, 205, 244, 248]
# Mixed seeds that differed under the v7 rule (a v7 header found only after v7
# ones) at some point of the two-pass work; four still did at c413ef59.
_MIXED_SEEDS = [11, 28, 45, 79, 83, 85, 102, 125, 151, 180]


@pytest.mark.parametrize(
    ("seed", "kind"),
    [(seed, kind) for kind in ("ustar", "v7") for seed in _PARITY_SEEDS]
    + [(seed, "mixed") for seed in _MIXED_SEEDS],
)
def test_a_gzip_tar_salvages_what_the_same_tar_salvages(seed: int, kind: str) -> None:
    """The two-pass walk of a codec stream lists what the one pass over the plain
    tar lists: whether a chain is found by a search or reached from a confirmed
    member is decided as the one pass decides it, also when the second pass
    confirms a member whose data ends at a chain the first pass found."""
    data = _generated_tar(seed, kind=kind)
    assert _salvage_snapshot(gzip.compress(data, 1)) == _salvage_snapshot(data)


def test_a_chain_where_a_second_pass_member_ends_is_reached() -> None:
    """The first pass finds ``g uname=u2`` + ``l3`` by a search inside ``r1``'s
    data and holds them provisional. The second pass confirms ``r1``, in the gap,
    and ``r1``'s data ends at that chain: the one pass reaches it from ``r1``, so
    its global header applies to ``r4`` and ``r5``."""
    rng = random.Random(16)

    def member(name: str, size: int) -> bytes:
        return _member(name, rng.randbytes(size))

    liar = tarfile.TarInfo("liar")
    liar.size = 8 << 20
    l3 = tarfile.TarInfo("l3")
    l3.size = 6 << 20
    data = (
        _member("a", b"a")
        + b"\x01" * BLOCKSIZE
        + liar.tobuf(tarfile.USTAR_FORMAT)
        + member("r1", 3_500_000)
        + _global_header({"uname": "u2"})
        + l3.tobuf(tarfile.USTAR_FORMAT)
        + member("r4", 1_800_000)
        + member("r5", 1_800_000)
        + b"\0" * (2 * BLOCKSIZE)
    )
    plain = _salvage_snapshot(data)
    assert [(name, uname) for name, uname, _, _ in plain[0]][-2:] == [
        ("r4", "u2"),
        ("r5", "u2"),
    ]
    assert plain[0][3] == ("l3", "u2", 6 << 20, (False, True))
    assert _salvage_snapshot(gzip.compress(data, 1)) == plain


@pytest.mark.parametrize("compress", [gzip.compress, lzma.compress])
def test_a_found_member_past_the_hold_is_confirmed_by_the_clean_end(
    compress: Callable[[bytes], bytes],
) -> None:
    """A member found after the damage whose data runs more than 4 MiB, with the
    archive's end-of-archive marker after it: the plain walk confirms it by the
    clean end, and so does the codec walk, whose look at the block decodes
    forward to it (review K13 on #1774, site 1: the clean-tail check measured
    the hold from the window's start, 4 MiB back, and answered "not clean")."""
    rng = random.Random(1)
    data = (
        _member("a", b"abc")
        + b"\x01" * BLOCKSIZE
        + _member("big", rng.randbytes(6_000_000))
        + bytes(2 * BLOCKSIZE)
    )
    plain = _salvage_snapshot(data)
    assert plain[0][-1] == ("big", None, 6_000_000, (True, False))
    assert _salvage_snapshot(compress(data)) == plain


def _dense_generated_tar(seed: int) -> bytes:
    """A damaged tar like :func:`_generated_tar`, with shapes that one leaves out
    (review round 6 on #1774): members of 3.9 to 4.4 MB, just past the 4 MiB hold,
    liars of 3 to 10 MiB back to back, PAX ``x`` headers, and global headers that
    set ``uname``, ``gname`` or ``path`` before any item."""
    rng = random.Random(seed)

    def header(name: str, size: int, *, v7: bool = False) -> bytes:
        info = tarfile.TarInfo(name)
        info.size = size
        block = bytearray(info.tobuf(tarfile.USTAR_FORMAT))
        if v7:
            block[257:265] = bytes(8)
            block[148:156] = b" " * 8
            block[148:156] = b"%06o\x00 " % sum(block)
        return bytes(block)

    def body(size: int) -> bytes:
        return rng.randbytes(size) + bytes(-size % BLOCKSIZE)

    out = header("a", 3) + body(3) + b"\x01" * BLOCKSIZE
    for i in range(rng.randrange(8, 22)):
        if rng.random() < 0.2:
            out += _global_header({rng.choice(["uname", "gname", "path"]): f"g{i}"})
        draw = rng.random()
        if draw < 0.18:
            out += header(
                f"l{i}", rng.randrange(3 << 20, 10 << 20), v7=rng.random() < 0.3
            )
            out += body(rng.randrange(0, 6) * BLOCKSIZE)
        elif draw < 0.26:
            out += b"\x01" * BLOCKSIZE
        elif draw < 0.32:
            info = tarfile.TarInfo(f"x{i}")
            info.size = rng.randrange(0, 5000)
            info.pax_headers = {"uname": "loc"}
            out += info.tobuf(tarfile.PAX_FORMAT) + body(rng.randrange(0, 5000))
        else:
            size = rng.choice(
                [
                    rng.randrange(0, 200_000),
                    rng.randrange(3_900_000, 4_400_000),
                    rng.randrange(0, 2_000_000),
                ]
            )
            out += header(f"r{i}", size, v7=rng.random() < 0.2) + body(size)
    return out + bytes(2 * BLOCKSIZE)


# Seeds of _dense_generated_tar whose codec listing differed from the plain one at
# round 6 of #1774. K13: gzip 3 (site 2, a pass-2 member ending at a global header
# that pass 1 found in a chain that made no member), gzip 7, 14 and 73 (site 3,
# the clean end that pass 1 reached inside a search). K14: xz 7 and 51 (a liar
# inside a gap: the second pass's look decoded past members and lost them), gzip
# 102, 158 and 171 (the look moved the window past held members, which kept
# stale PAX records). A sweep of 600 gzip seeds and 60 xz seeds lists the same.
_DENSE_SEEDS = [
    ("gz", 3),
    ("gz", 7),
    ("gz", 14),
    ("gz", 73),
    ("gz", 102),
    ("gz", 158),
    ("gz", 171),
    ("xz", 7),
    ("xz", 51),
]


@pytest.mark.parametrize(("codec", "seed"), _DENSE_SEEDS)
def test_a_dense_codec_tar_salvages_what_the_same_tar_salvages(
    codec: str, seed: int
) -> None:
    """The codec walk confirms, finds and names what the plain walk does, also
    where the second pass answers from what the first pass read, and where it
    looks past a liar's claimed end inside the gap it searches."""
    data = _dense_generated_tar(seed)
    packed = gzip.compress(data, 1) if codec == "gz" else lzma.compress(data, preset=0)
    assert _salvage_snapshot(packed) == _salvage_snapshot(data)


def _header(name: str, size: int) -> bytes:
    """A ustar header that claims ``size`` bytes of data."""
    info = tarfile.TarInfo(name)
    info.size = size
    return info.tobuf(tarfile.USTAR_FORMAT)


def _rejected_chains(count: int) -> bytes:
    """``count`` chains the search finds and that make no member: a PAX ``x``
    header followed by a records block that does not parse."""
    info = tarfile.TarInfo("h")
    info.pax_headers = {"comment": "c"}
    chain = info.tobuf(tarfile.PAX_FORMAT)[:BLOCKSIZE] + b"\xff" * BLOCKSIZE
    return chain * count


@pytest.mark.parametrize("codec", ["plain", "gz"])
def test_the_headers_a_search_finds_are_charged_to_the_listing(codec: str) -> None:
    """The offsets of the headers the searches find, kept for the second pass to
    confirm from, count against ``max_metadata_bytes``, and only a walk past its
    first gap keeps them (review K16 on #1774): a flood of chains that make no
    member cannot grow memory the listing limits do not see. A plain tar keeps
    them as a gzip one does: both follow the two-pass rule."""
    data = (
        _member("a", b"abc")
        + b"\x01" * BLOCKSIZE
        # A liar whose claim ends on a records block, which does not confirm it:
        # the first pass leaves a gap before the flood.
        + _header("liar", (12 << 20) + BLOCKSIZE)
        + _rejected_chains((16 << 20) // (2 * BLOCKSIZE))
        + bytes(2 * BLOCKSIZE)
    )
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=64 << 10))
    source = data if codec == "plain" else gzip.compress(data, 1)
    with (
        open_archive(io.BytesIO(source), config=with_salvage(config)) as reader,
        pytest.raises(ResourceLimitError, match="headers the salvage search found"),
    ):
        reader.members_report()


def test_the_rewalk_confirms_a_member_holding_a_tar_as_the_one_pass_does() -> None:
    """After a gap that held a PAX global header, the re-walk decides the held
    members again. A member of more than 4 MiB whose data holds a tar is confirmed
    by the header after its data, as the one pass confirms it: the header inside
    its data is outside every gap, so it does not stop the look (review K15 on
    #1774)."""
    rng = random.Random(5)
    out = _member("a", b"abc") + b"\x01" * BLOCKSIZE
    start = len(out)
    out += (
        _header("liar", 12 << 20)
        + _global_header({"uname": "G"})
        + _member("m1", b"x" * 100)
        + _member("m2", b"y" * 100)
    )
    out += rng.randbytes(start + (9 << 20) - len(out))
    inner = _member("in1", rng.randbytes((6 << 20) - 2 * BLOCKSIZE)) + bytes(
        2 * BLOCKSIZE
    )
    out += _member("B.tar", inner) + _member("z", b"zz") + bytes(2 * BLOCKSIZE)
    plain = _salvage_snapshot(out)
    assert ("B.tar", "G", len(inner), (True, False)) in plain[0]
    assert _salvage_snapshot(gzip.compress(out, 1)) == plain


# ---------------------------------------------------------------------------
# Two passes on every random-access walk: a plain tar walks as a codec stream does
# ---------------------------------------------------------------------------


def _header_inside_a_member(*, inner: bool = True, tail: bool = False) -> bytes:
    """``a``, a damaged block, ``liar`` claiming 20 MiB, then ``m1`` (10 MB) whose
    data holds a tar header 1 MB in, ``m2``, ``m3`` (12 MB), with ``tail`` a
    one-byte ``tail``, and the end marker. ``liar``'s claim ends inside ``m3``'s
    data, so the first pass leaves the range before the last 4 MiB of that claim
    to the second pass: ``m1`` lies wholly inside it, and the header inside
    ``m1``'s data lies more than 4 MiB before ``m1``'s end. Without ``inner``,
    ``m1``'s data holds no header: the second pass checks all of it to confirm
    ``m1``."""
    rng = random.Random(3)
    liar = tarfile.TarInfo("liar")
    liar.size = 20 << 20
    body = rng.randbytes(1_000_448)
    if inner:
        body += _member("inside", b"inner data")
    body += rng.randbytes(10_000_000 - len(body))
    return (
        _member("a", b"a")
        + b"\x01" * BLOCKSIZE
        + liar.tobuf(tarfile.USTAR_FORMAT)
        + _member("m1", body)
        + _member("m2", rng.randbytes(1_000))
        + _member("m3", rng.randbytes(12_000_000))
        + (_member("tail", b"t") if tail else b"")
        + bytes(2 * BLOCKSIZE)
    )


def _capped_snapshot(source: bytes, cap: int) -> tuple[list[str], list[str]]:
    """The names a salvage listing under ``max_search_bytes=cap`` lists, and the
    reasons of its ``ARCHIVE_REGION_SKIPPED`` records."""
    config = ArchiveyConfig(
        salvage=SalvageLimits(max_search_bytes=cap),
        decoder_limits=DecoderLimits(max_ratio=None),
    )
    with open_archive(io.BytesIO(source), config=with_salvage(config)) as reader:
        names = [m.name for m in reader.members_report().members]
        reasons = [
            d.context.reason
            for d in reader.diagnostics.retained
            if isinstance(d.context, RegionSkippedContext)
        ]
    return names, reasons


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_the_second_pass_counts_the_bytes_its_look_checks(codec: str | None) -> None:
    """The second pass's look through ``m1``'s 10 MB of data, to the block after
    it, checks each block as the search would: those bytes count against
    ``max_search_bytes``, on a plain file, which seeks past them otherwise, and on
    a codec stream alike (review C2 on #1889). Under an 8 MiB cap, about 5 MiB of
    which the first pass spends, the look runs out inside ``m1``'s data: ``m1``
    is listed, and nothing after it."""
    data = _header_inside_a_member(inner=False)
    if codec == "gzip":
        data = gzip.compress(data, 1)
    names, reasons = _capped_snapshot(data, 8 << 20)
    assert reasons[-1] == "search_limit"
    assert names == ["a", "liar", "m1"]


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_header_the_look_found_is_listed_at_the_exact_cap(codec: str | None) -> None:
    """The second pass's look through ``m1``'s data finds ``inside`` and counts the
    bytes it checked, through that header. The search that goes on from there
    does not count them again: under a cap of exactly what the walk examined to
    reach ``inside`` (5,228,032 bytes for the first pass and the gap's first
    search, 1,000,960 for the look), ``inside`` is listed (review C8 on #1889:
    the search counted the look's bytes again and stopped before them)."""
    data = _header_inside_a_member(tail=True)
    if codec == "gzip":
        data = gzip.compress(data, 1)
    names, reasons = _capped_snapshot(data, 5_228_032 + 1_000_960)
    assert reasons[-1] == "search_limit"
    assert names == ["a", "liar", "m1", "inside"]


@pytest.mark.parametrize("codec", [None, "gzip"])
def test_a_second_pass_stopped_by_the_cap_lists_nothing_after_it(
    codec: str | None,
) -> None:
    """The cap stops the second pass's search inside ``m1``'s data, after
    ``inside``: ``tail``, which the first pass found past the gap, lies after that
    point and is not listed, as the search-limit record says (review C1 on
    #1889)."""
    data = _header_inside_a_member(tail=True)
    if codec == "gzip":
        data = gzip.compress(data, 1)
    names, reasons = _capped_snapshot(data, 15 << 19)
    assert reasons[-1] == "search_limit"
    assert names == ["a", "liar", "m1", "inside"]


def test_a_plain_tar_lists_a_header_inside_a_member_as_the_gzip_tar_does() -> None:
    """Every random-access salvage walk follows the two-pass rule, a plain file's
    too (davi, 2026-11-26): a header inside a member's data, in the range the
    second pass searches and more than 4 MiB before that member's end, is listed
    from the plain tar as from the gzip one (recall first). Before, the plain
    walk sought back to the member, confirmed it and skipped the header."""
    data = _header_inside_a_member()
    plain = _salvage_snapshot(data)
    assert "inside" in [name for name, *_ in plain[0]]
    assert _salvage_snapshot(gzip.compress(data, 1)) == plain


@pytest.mark.parametrize("deb", [False, True], ids=["tar", "deb"])
@requires_for("archivey_package_formats", "deb")
def test_a_plain_tar_walk_seeks_past_a_found_members_data(deb: bool) -> None:
    """A plain file's first pass looks at the block after a found member's data
    with a seek, keeping only the hold before it: it does not read the data it
    passes. ``liar`` claims 200 MiB of a file that holds 64 MiB of members, so a
    read through would read the whole file twice. A deb's plain data tar, read
    through a view of the file, seeks the same (review C3 on #1889)."""
    rng = random.Random(5)
    liar = tarfile.TarInfo("liar")
    liar.size = 200 << 20
    data = (
        _member("a", b"a")
        + b"\x01" * BLOCKSIZE
        + liar.tobuf(tarfile.USTAR_FORMAT)
        + b"".join(_member(f"m{i}", rng.randbytes(1 << 20)) for i in range(64))
        + bytes(2 * BLOCKSIZE)
    )
    if deb:
        data = _as_deb(data)
    source = _ReadCounting(data)
    with open_archive(source, config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
    if deb:
        names = [name.removeprefix("data.tar/") for name in names]
        names = names[names.index("a") :]
    assert names[:2] == ["a", "liar"] and names[-1] == "m63"
    assert source.read_bytes < 0.2 * len(data), source.read_bytes / len(data)


class _ReadCounting(io.BytesIO):
    """A stream that counts the bytes read from it, by every read method."""

    read_bytes = 0

    def read(self, size: int | None = -1, /) -> bytes:
        out = super().read(size)
        self.read_bytes += len(out)
        return out

    def read1(self, size: int | None = -1, /) -> bytes:
        out = super().read1(size)
        self.read_bytes += len(out)
        return out

    def readinto(self, buffer: Any, /) -> int:
        got = super().readinto(buffer)
        self.read_bytes += got
        return got


@pytest.mark.parametrize(("held", "ahead"), [(4096, 500), (1 << 20, 8 << 20)])
def test_a_window_skip_keeps_the_held_bytes_its_hold_covers(
    held: int, ahead: int
) -> None:
    """``_Window.skip_to`` keeps the last ``keep`` bytes before where it stops,
    held ones included: a skip a little past the held bytes, or past the stream's
    end, gives back none of what it already held (review A1 on #1774: it dropped
    them, so the second pass lost members inside the hold and the first pass
    searched again over bytes it had)."""
    data = bytes(range(256)) * 4096  # 1 MiB
    inner = _SeekCounting(data)
    window = tar_parser._Window(
        inner,  # type: ignore[arg-type]
        0,
        head=b"",
        seekable=False,
    )
    window.peek(0, held)
    end = window.end
    window.skip_to(end + ahead, keep=4096)
    stop = min(end + ahead, len(data))
    assert (window.start, window.end) == (stop - 4096, stop)
    assert window.peek(stop - 4096, 4096) == data[stop - 4096 : stop]


@requires("archivey_package_formats")
def test_a_deb_closes_the_views_of_its_tars(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deb on a plain file reads its control and data tars through seekable
    views of the file (``_TakenView``); closing the reader closes them, rather
    than leaving them to the garbage collector (review A2 on #1774)."""
    from archivey import formats

    views: list[io.RawIOBase] = []
    original = formats._TakenView.__init__

    def record(self: io.RawIOBase, *args: object) -> None:
        original(self, *args)  # type: ignore[arg-type]
        views.append(self)

    monkeypatch.setattr(formats._TakenView, "__init__", record)
    data = _as_deb(_member("a", b"a") + bytes(2 * BLOCKSIZE))
    with open_archive(io.BytesIO(data), config=SALVAGE) as reader:
        reader.members()
    assert len(views) == 2
    assert all(view.closed for view in views)


def test_a_plain_files_window_keeps_only_bounded_slices_it_still_holds() -> None:
    """The slices a plain file's window keeps (``_FileSpan``) are the search
    windows and look steps it reads again: a larger read, such as a long PAX
    header's, is not kept, and a slice the window has moved past is dropped (review
    C5 on #1889). Each kept slice holds only what it read."""
    data = random.Random(1).randbytes(16 << 20)
    span = tar_parser._FileSpan(io.BytesIO(data), 0, len(data))
    assert span[0 : 8 << 20] == data[: 8 << 20]
    assert span[100 : WINDOW_SIZE + 100] == data[100 : WINDOW_SIZE + 100]
    assert span[3 << 20 : (3 << 20) + 4096] == data[3 << 20 : (3 << 20) + 4096]

    def kept() -> int:
        return sum(len(held) for _, held in span._slices)

    assert kept() <= WINDOW_SIZE + 4096
    del span[: 2 << 20]
    assert kept() == 4096
    assert span[(1 << 20) : (1 << 20) + 10] == data[(3 << 20) : (3 << 20) + 10]


def test_the_rewalks_after_many_gaps_look_at_each_held_member_a_bounded_number_of_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The re-walk after each gap finds where its held members start without
    looking at every held member before them: over many gaps the walk looks at
    each held member a bounded number of times, not once per gap (review C6 on
    #1889)."""
    from archivey.internal.backends.tar import reader as tar_reader

    rng = random.Random(11)
    gaps, per_gap = 24, 40
    data = _member("a", b"a")
    for unit in range(gaps):
        start = len(data) + BLOCKSIZE
        data += b"\x01" * BLOCKSIZE + _header(f"liar{unit}", (9 << 19) - BLOCKSIZE)
        data += rng.randbytes(1 << 20)
        data += b"".join(_member(f"u{unit}m{i}", b"x" * 100) for i in range(per_gap))
        data += rng.randbytes(start + (9 << 19) + 4096 - len(data))
    data += bytes(2 * BLOCKSIZE)

    looks = 0
    original = tar_reader._Held

    class Counting(original):  # type: ignore[valid-type,misc]
        def __getattribute__(self, name: str) -> object:
            nonlocal looks
            if name == "found":
                looks += 1
            return super().__getattribute__(name)

    monkeypatch.setattr(tar_reader, "_Held", Counting)
    with open_archive(io.BytesIO(data), config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
    held = sum(name.startswith("u") for name in names)
    assert held >= (gaps - 1) * per_gap
    assert looks < 8 * held, looks / held


@requires("archivey_package_formats")
def test_a_deb_closes_the_view_of_a_tar_whose_first_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A view of a deb's tar (``_TakenView``) whose first read fails, before its
    reader is built, is closed all the same (review C7 on #1889)."""
    from archivey import formats

    views: list[io.RawIOBase] = []
    original = formats._TakenView.__init__

    def record(self: io.RawIOBase, *args: object) -> None:
        original(self, *args)  # type: ignore[arg-type]
        views.append(self)

    def fail(self: io.RawIOBase, size: int | None = -1, /) -> bytes:
        raise OSError("the disk went away")

    monkeypatch.setattr(formats._TakenView, "__init__", record)
    monkeypatch.setattr(formats._TakenView, "read", fail)
    data = _as_deb(_member("a", b"a") + bytes(2 * BLOCKSIZE))
    with (
        pytest.raises((ArchiveyError, OSError)),
        open_archive(io.BytesIO(data), config=SALVAGE) as reader,
    ):
        reader.members()
    assert views
    assert all(view.closed for view in views)


class _ShortReads(_ReadCounting):
    """A seekable stream whose reads return at most 777 bytes, as
    ``RawIOBase.read`` allows before the end."""

    def read(self, size: int | None = -1, /) -> bytes:
        if size is None or size < 0 or size > 777:
            size = 777
        return super().read(size)

    def read1(self, size: int | None = -1, /) -> bytes:
        return self.read(size)

    def readinto(self, buffer: Any, /) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def test_a_plain_tar_from_a_short_reading_source_lists_the_same() -> None:
    """A plain file's window reads a slice again until it has the bytes or the
    file ends: a source whose reads come back short lists what a full-count one
    lists (review K2 on #1889: one short read lost ``inside``)."""
    data = _header_inside_a_member()
    with open_archive(_ShortReads(data), config=SALVAGE) as reader:
        names = [m.name for m in reader.members_report().members]
    assert names == [name for name, *_ in _salvage_snapshot(data)[0]]
    assert "inside" in names


@pytest.mark.parametrize("seed", range(40))
def test_the_header_search_finds_the_first_header_either_scan_finds(seed: int) -> None:
    """The TAR header search returns the first block from ``start`` and before
    ``stop`` that has the ``ustar`` magic or a text checksum field and passes the
    search's checks, whatever stretch of the window it lies in: the scans go a
    stretch at a time and stop at the first hit (C5 follow-up to #1889). Checked
    against a block-by-block scan over windows of headers (ustar, v7, and ustar
    with a base-256 checksum, which only the ustar scan finds), text and random
    blocks. Fails with the ustar scan disabled (``_ustar_at`` returning ``None``;
    review K2 on #1893)."""
    from archivey.internal.backends.tar.parser import (
        passes_header_search,
        tar_header_search,
    )

    rng = random.Random(seed)
    blocks = []
    dense = rng.choice([0.002, 0.02, 0.1])
    for i in range(rng.randrange(1, 400)):
        roll = rng.random()
        if roll < dense:
            blocks.append(_header(f"u{i}", rng.randrange(0, 1 << 20)))
        elif roll < 2 * dense:
            blocks.append(_as_v7(_header(f"v{i}", rng.randrange(0, 1 << 20))))
        elif roll < 3 * dense:
            # Only the ustar scan finds it: a base-256 checksum is no text.
            block = bytearray(_header(f"b{i}", 7)[:BLOCKSIZE])
            block[148:156] = b" " * 8
            block[148:156] = b"\x80" + sum(block).to_bytes(7, "big")
            blocks.append(bytes(block))
        elif roll < 0.5:
            blocks.append(bytes(rng.choice(b" 01234567\0") for _ in range(BLOCKSIZE)))
        else:
            blocks.append(rng.randbytes(BLOCKSIZE))
    window = b"".join(blocks) + rng.randbytes(rng.randrange(0, BLOCKSIZE))
    find = tar_header_search().find_header

    def reference(start: int, stop: int) -> int | None:
        for at in range(start, min(stop, len(window) - BLOCKSIZE + 1), BLOCKSIZE):
            if passes_header_search(window[at : at + BLOCKSIZE]):
                return at
        return None

    for _ in range(20):
        start = rng.randrange(0, len(blocks)) * BLOCKSIZE
        stop = rng.randrange(start, len(window) + 2 * BLOCKSIZE)
        assert find(window, start, stop) == reference(start, stop), (start, stop)


@pytest.mark.parametrize("kind", ["ustar", "v7"])
def test_a_header_near_the_search_start_scans_one_stretch(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A header a few blocks past where a search starts, in a full 1 MiB window, is
    found by scanning one stretch of the window, not all of it: the two scans are
    given at most 64 blocks of candidates each (review C1 on #1893: the result
    and read-count tests passed with a whole-window stretch)."""
    scanned: list[int] = []
    for name in ("_ustar_at", "_checksum_text_at"):
        scan = getattr(tar_parser, name)

        def counted(window: bytes, start: int, last: int, scan: Any = scan) -> Any:
            scanned.append(last - start + BLOCKSIZE)
            return scan(window, start, last)

        monkeypatch.setattr(tar_parser, name, counted)
    header = _header("near", 7)[:BLOCKSIZE]
    if kind == "v7":
        header = _as_v7(header)
    rng = random.Random(5)
    window = rng.randbytes(3 * BLOCKSIZE) + header + rng.randbytes(WINDOW_SIZE)
    find = tar_parser.tar_header_search().find_header
    assert find(window, 0, len(window)) == 3 * BLOCKSIZE
    # Both scans over one 64-block stretch at most, whatever the window holds past it.
    assert scanned
    assert sum(scanned) <= 2 * 64 * BLOCKSIZE


def test_a_flood_of_found_headers_reads_a_plain_file_about_once() -> None:
    """2000 back-to-back headers after a damaged block, each claiming a size that
    ends in random data: each starts a search just after itself. A plain file's
    window serves what the search before read again from memory, as a codec
    window does, so the walk reads the file a few times, not once per header
    (review K1 on #1889: 227 times the file)."""
    rng = random.Random(9)
    data = _member("a", b"a") + b"\x01" * BLOCKSIZE
    for i in range(2000):
        # Past the last header, into the random data.
        data += _header(f"h{i}", (2000 - i + rng.randrange(1, 50)) * BLOCKSIZE)
    data += rng.randbytes(8 << 20)
    source = _ReadCounting(data)
    with open_archive(source, config=SALVAGE) as reader:
        reader.members_report()
    assert source.read_bytes < 6 * len(data), source.read_bytes / len(data)


@pytest.mark.parametrize("cut", [0, 1, 100, 511])
def test_a_header_across_the_edge_of_a_gap_is_found(
    cut: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pass searches the last bytes its window holds of an unconfirmed
    member, and the second pass the gap before them. In an archive cut inside a
    block, that edge falls inside a block too, and the header there is found
    wherever it sits around the edge."""
    monkeypatch.setattr(tar_parser, "_FORWARD_HOLD", 4096)
    bad = bytearray(_header("bad", 3)[:BLOCKSIZE])
    bad[100:300] = b"\x99" * 200
    head = _member("a.txt", b"abc") + bytes(bad) + b"xyz".ljust(BLOCKSIZE, b"\0")
    head += _header("big.bin", 1 << 20)[:BLOCKSIZE]
    total = len(head) + 40 * BLOCKSIZE + cut
    edge = (total - 4096) // BLOCKSIZE * BLOCKSIZE
    for block_at in range(edge - 2 * BLOCKSIZE, edge + 3 * BLOCKSIZE, BLOCKSIZE):
        raw = bytearray(head + b"\x99" * (total - len(head)))
        inner = _member("inner.txt", b"hello")
        raw[block_at : block_at + len(inner)] = inner
        for source in (bytes(raw), gzip.compress(bytes(raw), 1)):
            names = _list(source, salvage=True).names
            assert names == ["a.txt", "big.bin", "inner.txt"], block_at - edge
