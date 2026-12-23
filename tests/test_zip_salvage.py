"""Salvage mode for ZIP (``internal.backends.zip.salvage``): the members the central
directory leaves out, and the ones past damage the default's walk stops at."""

from __future__ import annotations

import gzip
import io
import random
import struct
import warnings
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import replace

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    StreamFormat,
    open_archive,
)
from archivey.config import ListingLimits, SalvageLimits
from archivey.diagnostics import (
    Diagnostic,
    DiagnosticCode,
    RegionSkippedContext,
    SalvageScanContext,
    SalvageUnavailableContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.formats import (
    ForwardStream,
    Magic,
    MemberSpan,
    ReaderContext,
    SequentialFormatHandler,
    SequentialReader,
    register_format,
)
from archivey.internal.backends.zip.local_walk import LocalEntry
from archivey.internal.backends.zip.reader import ZipReader
from archivey.internal.backends.zip.salvage import (
    _Descriptors,
    _PaidRanges,
    unclaimed,
)
from archivey.internal.format_adapter import registration_scope
from archivey.internal.salvage import QuietSalvageState, requesting_salvage
from archivey.internal.source import ArchiveSource
from archivey.types import PluginContainer
from tests.salvage_util import SALVAGE
from tests.test_format_api_nested import BoxesHandler, _boxes

HIDDEN = DiagnosticCode.MEMBER_HIDDEN
SCAN = DiagnosticCode.MEMBER_FOUND_BY_SCAN
SKIPPED = DiagnosticCode.ARCHIVE_REGION_SKIPPED


class _NoSeek(io.RawIOBase):
    """A sink that cannot seek, so ``zipfile`` writes data descriptors."""

    def __init__(self) -> None:
        self.out = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data: object) -> int:
        self.out += bytes(data)  # type: ignore[call-overload]
        return len(bytes(data))  # type: ignore[call-overload]


def _make(
    members: dict[str, bytes] | Iterable[tuple[str, bytes]],
    *,
    method: int = zipfile.ZIP_DEFLATED,
    descriptors: bool = False,
) -> bytes:
    sink = _NoSeek() if descriptors else io.BytesIO()
    pairs = members.items() if isinstance(members, dict) else members
    with warnings.catch_warnings(), zipfile.ZipFile(sink, "w", method) as z:  # type: ignore[arg-type]
        warnings.filterwarnings("ignore", "Duplicate name")
        for name, data in pairs:
            z.writestr(name, data)
    return bytes(sink.out if isinstance(sink, _NoSeek) else sink.getvalue())


def _header_at(data: bytes, name: str) -> int:
    """The offset of ``name``'s (first) local header."""
    at = data.index(b"PK\x03\x04")
    while True:
        length = struct.unpack_from("<H", data, at + 26)[0]
        if data[at + 30 : at + 30 + length] == name.encode():
            return at
        at = data.index(b"PK\x03\x04", at + 1)


def _directory_at(data: bytes) -> int:
    return data.index(b"PK\x01\x02")


def _zero(data: bytearray, start: int, end: int) -> None:
    data[start:end] = bytes(end - start)


def _without_entry(data: bytes, name: str) -> bytes:
    """``data`` with ``name``'s directory entry gone and the end record corrected: what
    a tool that deletes from the directory alone leaves."""
    end_at = data.rindex(b"PK\x05\x06")
    start = at = struct.unpack_from("<I", data, end_at + 16)[0]
    kept, count = b"", 0
    while data[at : at + 4] == b"PK\x01\x02":
        n, e, c = struct.unpack_from("<HHH", data, at + 28)
        size = 46 + n + e + c
        if data[at + 46 : at + 46 + n] != name.encode():
            kept += data[at : at + size]
            count += 1
        at += size
    end = bytearray(data[end_at:])
    struct.pack_into("<HHI", end, 8, count, count, len(kept))
    return data[:start] + kept + bytes(end)


class _Read:
    """What a listing gives: its members, their data or error, its end and records."""

    def __init__(
        self, data: bytes, config: ArchiveyConfig = SALVAGE, name: str = "a.zip"
    ) -> None:
        self.members: list[ArchiveMember] = []
        self.data: list[bytes | ArchiveyError] = []
        self.error: ArchiveyError | None = None
        self.records: list[Diagnostic] = []
        source = io.BytesIO(data)
        source.name = name  # type: ignore[attr-defined]
        with open_archive(
            source,
            format=ArchiveFormat.ZIP,
            config=config,
            on_diagnostic=self.records.append,
        ) as reader:
            self.member_count = reader.info.member_count
            try:
                for member in reader:
                    self.members.append(member)
            except ArchiveyError as exc:
                self.error = exc
            for member in self.members:
                if member.is_dir:
                    self.data.append(b"")
                    continue
                try:
                    self.data.append(reader.read(member))
                except ArchiveyError as exc:
                    self.data.append(exc)

    @property
    def names(self) -> list[str]:
        return [m.name for m in self.members]

    def found(self, code: DiagnosticCode) -> dict[str, SalvageScanContext]:
        contexts: dict[str, SalvageScanContext] = {}
        for record in self.records:
            if record.code is code:
                context = record.context
                assert isinstance(context, SalvageScanContext)
                assert context.member_id is not None
                assert self.members[context.member_id].name == context.member_name
                contexts[context.member_name] = context
        return contexts

    @property
    def skipped(self) -> list[tuple[str, int, int | None]]:
        contexts = [r.context for r in self.records if r.code is SKIPPED]
        assert all(isinstance(c, RegionSkippedContext) for c in contexts)
        return [(c.reason, c.offset, c.length) for c in contexts]  # type: ignore[union-attr]


_FILES = {f"{c}.txt": (f"{c}-content " * 40).encode() for c in "abcde"}


@pytest.mark.parametrize("descriptors", [False, True])
@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_an_intact_zip_reads_the_same(method: int, descriptors: bool) -> None:
    data = _make({**_FILES, "empty": b"", "dir/": b""}, method=method)
    if descriptors:
        data = _make({**_FILES, "empty": b""}, method=method, descriptors=True)
    plain, salvaged = _Read(data, ArchiveyConfig()), _Read(data)
    assert salvaged.members == plain.members
    assert salvaged.data == plain.data
    assert salvaged.error is None
    assert salvaged.records == []


@pytest.mark.parametrize("descriptors", [False, True])
@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_an_entry_deleted_from_the_directory_is_listed_hidden(
    method: int, descriptors: bool
) -> None:
    data = _without_entry(
        _make(_FILES, method=method, descriptors=descriptors), "c.txt"
    )
    read = _Read(data)
    # In data order, between the members the directory lists; nothing raised.
    assert read.names == list(_FILES)
    assert read.data == list(_FILES.values())
    assert read.error is None
    assert read.members[2].is_current
    found = read.found(HIDDEN)
    assert list(found) == ["c.txt"]
    context = found["c.txt"]
    assert context.method == "unlisted_header"
    assert context.offset == _header_at(data, "c.txt")
    assert context.confirmed
    assert [r.code for r in read.records] == [HIDDEN]


def test_a_zip_with_another_appended_lists_both() -> None:
    first = _make({"a.txt": b"old", "only-first.txt": b"first"})
    second = _make({"a.txt": b"new", "b.txt": b"second"})
    read = _Read(first + second)
    assert read.names == ["a.txt", "only-first.txt", "a.txt", "b.txt"]
    assert read.data == [b"old", b"first", b"new", b"second"]
    # The copy the directory lists stays the current one.
    assert [m.is_current for m in read.members] == [False, True, True, True]
    assert read.error is None
    assert set(read.found(HIDDEN)) == {"a.txt", "only-first.txt"}
    # The first archive's own directory holds no local header.
    at = _directory_at(first)
    assert read.skipped == [("no_header", at, len(first) - at)]


def test_a_zip_with_another_in_front_of_its_trailing_data() -> None:
    """A ZIP after the end record's comment is trailing data to the default."""
    first = _make({"a.txt": b"alpha"})
    # A second archive cut before its end record, so the first one's is found.
    second = _make({"hidden.txt": b"payload"})
    cut = second[: _directory_at(second)]
    read = _Read(first + cut)
    assert read.names == ["a.txt", "hidden.txt"]
    assert read.data == [b"alpha", b"payload"]
    assert list(read.found(HIDDEN)) == ["hidden.txt"]


def test_a_stored_inner_zip_is_not_listed_beside_its_member() -> None:
    inner = _make({"inner.txt": b"inside"})
    outer = _make({"inner.zip": inner, "z.txt": b"z"}, method=zipfile.ZIP_STORED)
    read = _Read(outer)
    assert read.names == ["inner.zip", "z.txt"]
    assert read.records == []
    # Nor when the search finds the member that stores it.
    read = _Read(_without_entry(outer, "inner.zip"))
    assert read.names == ["inner.zip", "z.txt"]
    assert read.data == [inner, b"z"]


def test_a_stored_member_before_damage_is_confirmed_by_its_crc() -> None:
    inner = _make({"inner.txt": b"inside"})
    outer = bytearray(
        _make({"inner.zip": inner, "z.txt": b"z"}, method=zipfile.ZIP_STORED)
    )
    broken = _header_at(bytes(outer), "z.txt")
    _zero(outer, broken, broken + 30)
    data = _without_entry(bytes(outer), "inner.zip")
    read = _Read(data)
    assert read.names == ["inner.zip", "z.txt"]
    assert read.found(SCAN)["inner.zip"].confirmed
    assert read.data[0] == inner


@pytest.mark.parametrize("descriptors", [False, True])
def test_members_past_damage_with_no_directory(descriptors: bool) -> None:
    whole = _make(_FILES, descriptors=descriptors)
    data = bytearray(whole[: _directory_at(whole)])
    broken = _header_at(whole, "b.txt")
    _zero(data, broken, broken + 30)
    default = _Read(bytes(data), ArchiveyConfig())
    assert default.names == ["a.txt"]
    read = _Read(bytes(data))
    assert read.names == ["a.txt", "c.txt", "d.txt", "e.txt"]
    if descriptors:
        # No ZIP record follows a's descriptor, so the default cannot end a's data.
        assert type(read.data[0]) is type(default.data[0]) is TruncatedError
    else:
        assert read.data[0] == default.data[0] == _FILES["a.txt"]
    assert read.data[1:] == [_FILES[n] for n in ("c.txt", "d.txt", "e.txt")]
    # The damage still ends the listing, with the default's error.
    assert read.error is not None and default.error is not None
    assert type(read.error) is type(default.error)
    assert str(read.error) == str(default.error)
    found = read.found(SCAN)
    assert list(found) == ["c.txt", "d.txt", "e.txt"]
    assert all(c.confirmed and c.method == "header_search" for c in found.values())
    # Nothing confirms where a's data ends, so it accounts for its header alone.
    start = _header_at(whole, "a.txt") + 35
    assert read.skipped == [("no_header", start, _header_at(whole, "c.txt") - start)]
    assert read.member_count is None


def test_a_bit_3_member_whose_descriptor_is_lost_hides_nothing_after_it() -> None:
    whole = _make(_FILES, descriptors=True)
    after = _header_at(whole, "c.txt")
    data = bytearray(whole[: _directory_at(whole)])
    data[after - 16 : after] = bytes(16)
    read = _Read(bytes(data))
    assert read.names == list(_FILES)
    assert isinstance(read.data[1], CorruptionError)
    assert [read.data[i] for i in (0, 2, 3, 4)] == [
        v for k, v in _FILES.items() if k != "b.txt"
    ]


def test_a_found_bit_3_member_without_a_descriptor_is_listed_and_not_read() -> None:
    whole = _make(_FILES, descriptors=True)
    data = bytearray(whole[: _directory_at(whole)])
    broken, after = _header_at(whole, "b.txt"), _header_at(whole, "d.txt")
    _zero(data, broken, broken + 30)
    _zero(data, after - 16, after)
    read = _Read(bytes(data))
    assert read.names == ["a.txt", "c.txt", "d.txt", "e.txt"]
    assert read.members[1].size is None
    assert not read.found(SCAN)["c.txt"].confirmed
    assert isinstance(read.data[1], CorruptionError)
    assert "data descriptor" in str(read.data[1])
    assert read.data[2:] == [_FILES["d.txt"], _FILES["e.txt"]]


def test_a_lost_start_and_directory() -> None:
    """More bytes in front than the default scans for a first header."""
    whole = _make(_FILES)
    data = bytes(3 << 20) + whole[20 : _directory_at(whole)]
    with pytest.raises(CorruptionError):
        _Read(data, ArchiveyConfig())
    read = _Read(data)
    assert read.names == ["b.txt", "c.txt", "d.txt", "e.txt"]
    assert read.data == [_FILES[n] for n in read.names]
    assert isinstance(read.error, CorruptionError)


def test_a_file_with_no_local_header_is_refused_at_open_as_without_salvage() -> None:
    data = b"\x01not a ZIP at all" * 100
    with pytest.raises(CorruptionError) as plain:
        _Read(data, ArchiveyConfig())
    with pytest.raises(CorruptionError) as salvaged:
        _Read(data)
    assert str(salvaged.value) == str(plain.value)


def test_a_lost_start_after_a_stub() -> None:
    """The search at open starts where the archive does, not where the file does.

    Built from the backend: detection starts a self-extracting ZIP at a header it can
    read, so ``open_archive`` was not seen to give this start."""
    data = bytearray(_make(_FILES))
    del data[_directory_at(bytes(data)) :]
    struct.pack_into("<H", data, 26, 0xFFFF)  # a name longer than the file
    with (
        requesting_salvage(True, supported=True),
        ZipReader(
            ArchiveSource.for_stream(io.BytesIO(b"MZ" + bytes(510) + bytes(data))),
            False,
            None,
            None,
            "a.exe",
            SALVAGE,
            start_offset=512,
        ) as reader,
    ):
        names = []
        with pytest.raises(ArchiveyError):
            for member in reader:
                names.append(member.name)
                assert reader.read(member) == _FILES[member.name]
    assert names == list(_FILES)[1:]


def test_a_descriptor_found_in_the_last_bytes_the_budget_pays_for() -> None:
    first = _make({"first": b"listed"})
    found = _make(_FILES, method=zipfile.ZIP_STORED, descriptors=True)
    first, found = (data[: _directory_at(data)] for data in (first, found))
    # The budget ends past the header of c.txt, long before the gap does.
    limits = SalvageLimits(max_search_bytes=100 + _header_at(found, "c.txt") + 20)
    read = _Read(
        first + bytes(100) + found + bytes(5000), ArchiveyConfig(salvage=limits)
    )
    assert read.names == ["first", "a.txt", "b.txt", "c.txt"]
    assert read.data[1:3] == [_FILES["a.txt"], _FILES["b.txt"]]
    assert [m.size for m in read.members[1:]] == [400, 400, None]


@pytest.mark.parametrize("directory", [False, True])
def test_a_found_copy_is_current_over_one_with_a_damaged_signature(
    directory: bool,
) -> None:
    """The walk lists the member whose local signature is damaged, and its read always
    fails. ``directory``: the walk goes on past a directory damaged part way."""
    old = _make({"b.txt": b"readable copy"})
    old = old[: _directory_at(old)]
    data = bytearray(_make(_FILES))
    at = _directory_at(bytes(data))
    if directory:
        second = data.index(b"PK\x01\x02", at + 4)
        data[second] ^= 0xFF
        data[at:at] = bytes(16) + old
        end = data.rindex(b"PK\x05\x06")
        struct.pack_into("<I", data, end + 16, at + 16 + len(old))
    else:
        data[at:] = bytes(16) + old + bytes(16)
    data[_header_at(bytes(data), "b.txt")] ^= 0xFF
    read = _Read(bytes(data))
    copies = [i for i, name in enumerate(read.names) if name == "b.txt"]
    assert len(copies) == 2
    listed, found = copies
    assert isinstance(read.data[listed], CorruptionError)
    assert read.data[found] == b"readable copy"
    assert [read.members[i].is_current for i in copies] == [False, True]


def test_a_cut_found_member_reads_as_truncated() -> None:
    rng = random.Random(1)
    files = {n: rng.randbytes(600) for n in ("a", "b", "c")}
    whole = _make(files, method=zipfile.ZIP_STORED)
    cut = _header_at(whole, "c") + 300
    data = bytearray(whole[:cut])
    _zero(data, _header_at(whole, "b"), _header_at(whole, "b") + 30)
    read = _Read(bytes(data))
    assert read.names == ["a", "c"]
    assert not read.found(SCAN)["c"].confirmed
    assert isinstance(read.data[1], TruncatedError)


def test_a_damaged_directory_entry_offset_makes_the_found_copy_current() -> None:
    """An entry whose offset points at no header cannot be read; the header the search
    finds under its name can, so that copy is the current one."""
    data = bytearray(_make(_FILES))
    entry = data.index(b"c.txt", _directory_at(bytes(data))) - 46
    struct.pack_into("<I", data, entry + 42, 7)
    read = _Read(bytes(data))
    copies = [i for i, n in enumerate(read.names) if n == "c.txt"]
    assert len(copies) == 2
    by_current = {read.members[i].is_current: read.data[i] for i in copies}
    assert by_current[True] == _FILES["c.txt"]
    assert isinstance(by_current[False], CorruptionError)
    assert list(read.found(SCAN)) == ["c.txt"]


_TWICE = [("a.txt", b"version one"), ("a.txt", b"version two"), ("b.txt", b"bee")]


@pytest.mark.parametrize("found", [None, "b.txt"])
def test_salvage_never_changes_which_listed_copy_is_current(found: str | None) -> None:
    """The last listed ``a.txt`` cannot be read. No copy of it is found, so it stays
    current, also when another member is found."""
    data = _make(_TWICE)
    if found is not None:
        data = _without_entry(data, found)
    damaged = bytearray(data)
    second = data.index(b"PK\x03\x04", 1)
    _zero(damaged, second, second + 4)
    read = _Read(bytes(damaged))
    assert read.names == ["a.txt", "a.txt", "b.txt"]
    assert [m.is_current for m in read.members] == [False, True, True]
    assert read.data[0] == b"version one"
    assert isinstance(read.data[1], CorruptionError)


def test_a_found_copy_is_current_when_the_listed_one_overlaps_the_next() -> None:
    """The overlap guard refuses every read of the listed copy, as it does one with no
    local header, so a found copy is the one extraction writes: the last one, what the
    listed copy's own local header says."""
    end = bytearray(_make({"a.txt": b"new copy", "b.txt": b"bee"}, method=0))
    entry = _directory_at(bytes(end))
    struct.pack_into("<I", end, entry + 20, 40)
    read = _Read(_make({"a.txt": b"old but intact"}, method=0) + bytes(end))
    assert read.names == ["a.txt", "a.txt", "a.txt", "b.txt"]
    assert [m.is_current for m in read.members] == [False, False, True, True]
    assert read.data[0] == b"old but intact"
    assert isinstance(read.data[1], CorruptionError)
    assert read.data[2] == b"new copy"


def test_a_member_whose_last_size_is_damaged_does_not_hide_the_ones_after() -> None:
    whole = _make(_FILES, method=zipfile.ZIP_STORED)
    data = bytearray(whole[: _directory_at(whole)])
    # b's sizes now reach into the middle of d.
    size = _header_at(whole, "d.txt") + 60 - (_header_at(whole, "b.txt") + 35)
    struct.pack_into("<II", data, _header_at(whole, "b.txt") + 18, size, size)
    default = _Read(bytes(data), ArchiveyConfig())
    assert default.names == ["a.txt", "b.txt"]
    read = _Read(bytes(data))
    assert read.names == list(_FILES)
    assert read.data[2:] == [_FILES[n] for n in ("c.txt", "d.txt", "e.txt")]


def test_the_search_budget_stops_the_search() -> None:
    whole = _make(_FILES)
    data = bytearray(whole[: _directory_at(whole)])
    broken = _header_at(whole, "b.txt")
    _zero(data, broken, broken + 30)
    c, d = _header_at(whole, "c.txt"), _header_at(whole, "d.txt")
    _zero(data, d, d + 30)
    # Enough to reach c, not e: d's bytes are searched too.
    limits = SalvageLimits(max_search_bytes=c - broken + 1 + (d - c) // 2)
    read = _Read(bytes(data), ArchiveyConfig(salvage=limits))
    assert read.names == ["a.txt", "c.txt"]
    assert read.skipped[-1][0] == "search_limit"
    assert read.error is not None
    assert "max_search_bytes" in str(read.error)


def test_max_members_counts_the_members_found() -> None:
    first, second = _make({"a": b"1", "b": b"2"}), _make({"c": b"3"})
    config = replace(SALVAGE, listing_limits=ListingLimits(max_members=2))
    read = _Read(first + second, config)
    assert isinstance(read.error, ResourceLimitError)
    config = replace(SALVAGE, listing_limits=ListingLimits(max_members=3))
    read = _Read(first + second, config)
    assert read.error is None
    assert len(read.names) == 3


def test_found_names_count_against_max_metadata_bytes() -> None:
    """Headers a few bytes apart, each claiming a long name over the next ones, would
    hold the file's size times the name length."""
    header = struct.pack("<4s5H3I2H", b"PK\x03\x04", 20, 0, 0, 0, 0, 0, 9, 9, 60000, 0)
    data = _make({"a.txt": b"alpha"}) + header * 20000
    config = replace(SALVAGE, listing_limits=ListingLimits(max_metadata_bytes=1 << 20))
    read = _Read(data, config)
    assert isinstance(read.error, ResourceLimitError)


def test_planted_descriptor_signatures_do_not_cost_their_product() -> None:
    """Bit-3 headers with no descriptor, each followed by signatures to compare."""
    header = struct.pack("<4s5H3I2H", b"PK\x03\x04", 20, 8, 8, 0, 0, 0, 0, 0, 1, 0)
    data = _make({"a.txt": b"alpha"}) + (header + b"x" + b"PK\x01\x02" * 8) * 8000
    reads = 0

    class Counting(io.BytesIO):
        def read(self, n: int | None = -1, /) -> bytes:
            nonlocal reads
            reads += 1
            return super().read(n)

        def readinto(self, b: object, /) -> int:
            nonlocal reads
            reads += 1
            return super().readinto(b)  # type: ignore[arg-type]

    with open_archive(Counting(data), config=SALVAGE) as reader:
        assert len(reader.members()) == 8001
    assert reads < 3_000_000


@pytest.mark.parametrize("descriptors", [False, True])
@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_damage_anywhere_only_adds_members(method: int, descriptors: bool) -> None:
    """Salvage is add-only: whatever the damage, the default's members come in the same
    order with the same data, and every byte read is right or an error. Which copy of a
    name is current changes only from one that cannot be read to an added one."""
    rng = random.Random(f"{method} {descriptors}")
    files = [(f"m{i % 5}", rng.randbytes(rng.randrange(0, 300))) for i in range(8)]
    names = {name for name, _ in files}
    contents = [content for _, content in files]
    whole = _make(files, method=method, descriptors=descriptors)
    more = 0
    for _ in range(150):
        data = bytearray(whole)
        for _ in range(rng.randrange(1, 3)):
            at = rng.randrange(len(data))
            kind = rng.randrange(4)
            if kind == 0:
                data[at] ^= 1 << rng.randrange(8)
            elif kind == 1:
                data[at : at + 64] = bytes(len(data[at : at + 64]))
            elif kind == 2:
                del data[at : at + rng.randrange(1, 200)]
            else:
                del data[max(at, 40) :]
        try:
            default = _Read(bytes(data), ArchiveyConfig())
        except ArchiveyError as exc:
            default = None
            refused = exc
        try:
            read = _Read(bytes(data))
        except ArchiveyError as exc:
            assert default is None, exc
            assert type(exc) is type(refused)
            continue
        added = {
            r.context.member_id  # type: ignore[union-attr]
            for r in read.records
            if r.code in (HIDDEN, SCAN)
        }
        kept = [i for i in range(len(read.members)) if i not in added]
        if default is None:
            assert not kept
            assert isinstance(read.error, CorruptionError)
        else:
            assert [read.names[i] for i in kept] == default.names
            for i, expected in zip(kept, default.data, strict=True):
                if isinstance(expected, bytes):
                    assert read.data[i] == expected
                else:
                    assert type(read.data[i]) is type(expected)
            assert type(read.error) is type(default.error)
            added_names = {read.names[i] for i in added}
            for i, member in zip(kept, default.members, strict=True):
                if read.members[i].is_current != member.is_current:
                    assert member.is_current
                    assert member.name in added_names
                    assert isinstance(read.data[i], ArchiveyError)
        for i in added:
            got = read.data[i]
            if isinstance(got, bytes) and read.names[i] in names:
                assert got in contents
                more += 1
    assert more


def test_a_zip_archivey_opens_inside_another_archive_salvages() -> None:
    inner = _without_entry(_make(_FILES), "c.txt")
    seen: list[Diagnostic] = []
    with registration_scope():
        register_format(BoxesHandler)
        with open_archive(
            io.BytesIO(_boxes((b"Z", inner))),
            config=SALVAGE,
            on_diagnostic=seen.append,
        ) as reader:
            members = reader.members()
            assert [m.name for m in members] == [f"0/{name}" for name in _FILES]
            assert [reader.read(m) for m in members] == list(_FILES.values())
    assert [d.code for d in seen if d.code.group.name == "SALVAGE"].count(HIDDEN) == 1


class _GzBoxReader(SequentialReader):
    """``GZBOX``, then a gzip stream that holds an 8-digit length and a ZIP."""

    def __init__(self, context: ReaderContext) -> None:
        self._context = context

    def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
        stream.skip(5)
        decoded = stream.decompress(StreamFormat.GZIP)
        inner = decoded.take(int(decoded.read_exact(8)))
        yield from self._context.open_nested(inner, ArchiveFormat.ZIP)


class _GzBoxContainer(PluginContainer):
    GZBOX = "gzbox"


class _GzBoxHandler(SequentialFormatHandler):
    format = ArchiveFormat(_GzBoxContainer.GZBOX, StreamFormat.UNCOMPRESSED)
    extensions = (".gzbox",)
    magic = (Magic(0, b"GZBOX"),)

    def open_sequential(self, context: ReaderContext) -> _GzBoxReader:
        return _GzBoxReader(context)


def test_a_zip_read_forward_only_records_that_salvage_cannot_run() -> None:
    """An inner ZIP in a decoded stream is read forward only (``ZipForwardReader``),
    where the search cannot run: ``SALVAGE_UNAVAILABLE``, recorded once however often
    the inner archive is built again to reach a member's data."""
    inner = _without_entry(_make(_FILES), "c.txt")
    data = b"GZBOX" + gzip.compress(b"%08d" % len(inner) + inner)
    seen: list[Diagnostic] = []
    with registration_scope():
        register_format(_GzBoxHandler)
        with open_archive(
            io.BytesIO(data), config=SALVAGE, on_diagnostic=seen.append
        ) as reader:
            [member] = [m for m in reader.members() if m.name == "a.txt"]
            assert reader.read(member) == _FILES["a.txt"]
    reasons = [
        d.context.reason
        for d in seen
        if isinstance(d.context, SalvageUnavailableContext)
        and d.context.format == "ZIP"
    ]
    assert reasons == ["forward_only_reader"]


def test_unclaimed() -> None:
    assert unclaimed([], 10) == [(0, 10)]
    assert unclaimed([(0, 10)], 10) == []
    assert unclaimed([(5, 7), (2, 6), (7, 8)], 10) == [(0, 2), (8, 10)]
    assert unclaimed([(8, 20)], 10) == [(0, 8)]
    assert unclaimed([(4, 4), (0, 2)], 10) == [(2, 10)]


def test_paid_ranges_match_a_set_of_bytes() -> None:
    rng = random.Random(3)
    for _ in range(200):
        state = QuietSalvageState(
            requested=True,
            enabled=True,
            limits=SalvageLimits(),
            collector=None,  # type: ignore[arg-type]
            archive_name=None,
            format_name="ZIP",
        )
        paid, model = _PaidRanges(state), set[int]()
        for _ in range(12):
            low = rng.randrange(60)
            high = low + rng.randrange(1, 20)
            assert paid.pay(low, high) == high
            model |= set(range(low, high))
            assert state.searched_bytes == len(model)
            low = rng.randrange(80)
            high = low + rng.randrange(20)
            assert paid.unpaid(low, high) == len(set(range(low, high)) - model)
            budget = rng.randrange(20)
            reach = paid.reach(low, budget)
            assert len(set(range(low, reach)) - model) == budget


def test_a_directory_damaged_part_way() -> None:
    """The default lists the entries before the damage and what its walk over the local
    headers reaches; salvage adds the members past a destroyed local header."""
    data = bytearray(_make(_FILES))
    entry = data.index(b"b.txt", _directory_at(bytes(data))) - 46
    _zero(data, entry, entry + 46)
    broken = _header_at(bytes(data), "c.txt")
    _zero(data, broken, broken + 30)
    default = _Read(bytes(data), ArchiveyConfig())
    assert default.names == ["a.txt", "b.txt"]
    read = _Read(bytes(data))
    assert read.names == ["a.txt", "b.txt", "d.txt", "e.txt"]
    assert read.data == [_FILES[n] for n in read.names]
    assert set(read.found(SCAN)) == {"d.txt", "e.txt"}
    assert type(read.error) is type(default.error) is CorruptionError


def test_a_small_file_of_failing_descriptor_lookups_is_cheap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each bit-3 header asks for a descriptor, and each planted signature is one more
    place to compare, so 32 KB of them would make a million comparisons."""
    header = struct.pack(
        "<4sHHHHHIIIHH", b"PK\x03\x04", 20, 8, 8, 0, 0x21, 0, 0, 0, 1, 0
    )
    crafted = (header + b"a") * 530 + b"PK\x01\x02" * 4096
    calls = 0
    ending_at = _Descriptors._ending_at

    def counted(self: _Descriptors, end: int, entry: LocalEntry) -> object:
        nonlocal calls
        calls += 1
        return ending_at(self, end, entry)

    monkeypatch.setattr(_Descriptors, "_ending_at", counted)
    read = _Read(crafted + _make({"z.txt": b"z"}))
    assert read.members[-1].name == "z.txt"
    assert calls < 100_000


# Second copies: a local header that disagrees with its directory entry ------------------


def _rename_local(data: bytes, name: str, new: str) -> bytes:
    """``data`` with ``name``'s local header naming it ``new``, of the same length."""
    assert len(new.encode()) == len(name.encode())
    at = _header_at(data, name) + 30
    return data[:at] + new.encode() + data[at + len(name.encode()) :]


def _patch_central(data: bytes, name: str, offset: int, value: int) -> bytes:
    """``data`` with the 32-bit field at ``offset`` of ``name``'s directory entry set."""
    out = bytearray(data)
    at = data.index(name.encode(), _directory_at(data)) - 46
    struct.pack_into("<I", out, at + offset, value)
    return bytes(out)


def _copies(read: _Read) -> list[SalvageScanContext]:
    return [
        d.context
        for d in read.records
        if isinstance(d.context, SalvageScanContext)
        and d.context.method == "second_copy"
    ]


@pytest.mark.parametrize("descriptors", [False, True], ids=["sizes", "bit 3"])
def test_a_local_header_with_another_name_is_listed_too(descriptors: bool) -> None:
    members = {"a.txt": b"a" * 50, "b.txt": b"b" * 60, "c.txt": b"c" * 70}
    data = _rename_local(_make(members, descriptors=descriptors), "b.txt", "x.exe")
    default = _Read(data, ArchiveyConfig())
    assert [m.name for m in default.members] == list(members)
    read = _Read(data)
    assert read.error is None
    assert [m.name for m in read.members] == ["a.txt", "b.txt", "x.exe", "c.txt"]
    assert read.data == [b"a" * 50, b"b" * 60, b"b" * 60, b"c" * 70]
    assert all(m.is_current for m in read.members)
    [context] = _copies(read)
    assert context.member_name == "x.exe"
    assert context.confirmed
    assert context.offset == _header_at(data, "x.exe")
    [record] = [d for d in read.records if d.code is HIDDEN]
    assert "(name)" in record.message


@pytest.mark.parametrize(
    ("offset", "value", "field", "overlaps"),
    [
        (16, 0x12345678, "CRC-32", False),
        (24, 7, "sizes", False),
        (20, 7, "sizes", True),
    ],
    ids=["crc", "size", "compressed size"],
)
def test_a_damaged_directory_entry_still_gives_its_data(
    offset: int, value: int, field: str, overlaps: bool
) -> None:
    """The directory's CRC or a size is wrong, so the default's member fails; the
    local header's copy reads whole. It is current only when the overlap guard
    refuses every read of the listed one."""
    data = _patch_central(
        _make({"a.txt": b"a" * 50, "b.txt": b"b" * 60, "c.txt": b"c"}),
        "b.txt",
        offset,
        value,
    )
    default = _Read(data, ArchiveyConfig())
    assert isinstance(default.data[1], ArchiveyError)
    read = _Read(data)
    assert [m.name for m in read.members] == ["a.txt", "b.txt", "b.txt", "c.txt"]
    assert isinstance(read.data[1], ArchiveyError)
    assert read.data[2] == b"b" * 60
    assert [m.is_current for m in read.members] == [True, not overlaps, overlaps, True]
    assert any(field in d.message for d in read.records if d.code in (HIDDEN, SCAN))


def test_headers_that_say_the_same_differently_are_one_member() -> None:
    """A separator, or fields one copy leaves zero."""
    plain = _make({"d/a.txt": b"a" * 50, "b.txt": b"b" * 60})
    zeroed = bytearray(plain)
    at = _header_at(plain, "b.txt")
    _zero(zeroed, at + 14, at + 26)
    for data in (
        _rename_local(plain, "d/a.txt", "d\\a.txt"),
        bytes(zeroed),
        _patch_central(plain, "b.txt", 16, 0),
    ):
        read = _Read(data)
        assert [m.name for m in read.members] == ["d/a.txt", "b.txt"]
        assert _copies(read) == []


def test_two_entries_over_one_local_header_give_no_third_member() -> None:
    """One of the entries agrees with the local header: it is listed already."""
    data = _make({"a.txt": b"a" * 50, "b.txt": b"b" * 60})
    end_at = data.rindex(b"PK\x05\x06")
    start = _directory_at(data)
    entry = data[start : data.index(b"PK\x01\x02", start + 1)]
    alias = entry.replace(b"a.txt", b"z.txt")
    directory = alias + data[start:end_at]
    end = bytearray(data[end_at:])
    struct.pack_into("<HHI", end, 8, 3, 3, len(directory))
    read = _Read(data[:start] + directory + bytes(end))
    assert sorted(m.name for m in read.members) == ["a.txt", "b.txt", "z.txt"]
    assert _copies(read) == []


def test_second_copies_count_against_the_listing_limits() -> None:
    names = {f"m{i}.txt": b"x" * 40 for i in range(6)}
    data = _make(names)
    for i in range(6):
        data = _rename_local(data, f"m{i}.txt", f"n{i}.txt")
    config = replace(SALVAGE, listing_limits=ListingLimits(max_members=8))
    with (
        pytest.raises(ResourceLimitError, match="max_members"),
        open_archive(io.BytesIO(data), config=config) as reader,
    ):
        reader.members()
    assert len(_Read(data).members) == 12


def test_a_bit_3_member_with_a_damaged_directory_crc_has_no_second_copy() -> None:
    """Its local header holds no CRC-32 or sizes, so nothing in it disagrees."""
    data = _make({"a.txt": b"a", "b.txt": b"b" * 60}, descriptors=True)
    read = _Read(_patch_central(data, "b.txt", 16, 0x12345678))
    assert read.names == ["a.txt", "b.txt"]
    assert isinstance(read.data[1], CorruptionError)
    assert _copies(read) == []


_UTF8, _ENCRYPTED, _STRONG = 0x800, 0x1, 0x41


def _two_headers(
    local: bytes,
    central: bytes,
    *,
    local_flags: int = _UTF8,
    central_flags: int = _UTF8,
    local_extra: bytes = b"",
    central_extra: bytes = b"",
    local_method: int = 0,
    central_method: int = 0,
) -> bytes:
    """A ZIP of one stored member, named ``local`` in its local header and ``central``
    in the directory."""
    content = b"content of the member"
    crc, size = zlib.crc32(content), len(content)
    head = struct.pack(
        "<4sHHHHHIIIHH",
        *(b"PK\x03\x04", 20, local_flags, local_method, 0, 0x21, crc),
        *(size, size, len(local), len(local_extra)),
    )
    body = head + local + local_extra + content
    entry = struct.pack(
        "<4sHHHHHHIIIHHHHHII",
        *(b"PK\x01\x02", 20, 20, central_flags, central_method, 0, 0x21, crc),
        *(size, size, len(central), len(central_extra), 0, 0, 0, 0, 0),
    )
    directory = entry + central + central_extra
    end = struct.pack(
        "<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(directory), len(body), 0
    )
    return body + directory + end


@pytest.mark.parametrize(
    ("local", "local_flags"),
    [("e\u0301.txt".encode(), _UTF8), (b"\x82.txt", 0)],
    ids=["another Unicode form", "another encoding"],
)
def test_a_name_that_decodes_to_the_same_text_is_one_member(
    local: bytes, local_flags: int
) -> None:
    data = _two_headers(local, "\u00e9.txt".encode(), local_flags=local_flags)
    read = _Read(data)
    assert read.names == ["\u00e9.txt"]
    assert _copies(read) == []


def test_a_header_that_differs_only_in_encryption_is_listed_too() -> None:
    read = _Read(_two_headers(b"a", b"a", local_flags=_UTF8 | _ENCRYPTED))
    assert read.names == ["a", "a"]
    assert len(_copies(read)) == 1
    assert any("(encryption)" in d.message for d in read.records)


@pytest.mark.parametrize("bits", [0x40, _STRONG])
def test_strong_encryption_in_the_local_header_alone_hides_nothing(bits: int) -> None:
    """The directory says the member is not encrypted, and it reads. One planted bit in
    the local header must not keep that header's own name out of the listing."""
    read = _Read(_two_headers(b"x.exe", b"b.txt", local_flags=_UTF8 | bits))
    assert read.names == ["b.txt", "x.exe"]
    assert len(_copies(read)) == 1
    # Bit 6 marks strong encryption only with bit 0 set.
    fields = "(name, encryption)" if bits & 1 else "(name)"
    assert any(fields in d.message for d in read.records)


def test_strong_encryption_in_the_directory_alone_is_a_disagreement() -> None:
    data = _two_headers(b"a", b"a", central_flags=_UTF8 | _STRONG)
    read = _Read(data)
    assert read.names == ["a", "a"]
    assert isinstance(read.data[0], ArchiveyError)
    assert read.data[1] == b"content of the member"


@pytest.mark.parametrize(
    ("local_flags", "central_flags", "local_extra"),
    [
        (_ENCRYPTED, _STRONG, b""),
        (_STRONG, _ENCRYPTED, b""),
        (_ENCRYPTED, _ENCRYPTED, struct.pack("<HH", 0x0017, 8) + bytes(8)),
    ],
    ids=["directory bit 6", "local bit 6", "local extra field"],
)
def test_strong_encryption_against_another_kind_is_a_disagreement(
    local_flags: int, central_flags: int, local_extra: bytes
) -> None:
    """Both headers say the member is encrypted, and one of them says it is strongly."""
    data = _two_headers(
        b"a",
        b"a",
        local_flags=_UTF8 | local_flags,
        central_flags=_UTF8 | central_flags,
        local_extra=local_extra,
    )
    read = _Read(data)
    assert read.names == ["a", "a"]
    assert any("(encryption)" in d.message for d in read.records)


def _aes_record(version: int = 2, strength: int = 3, method: int = 0) -> bytes:
    return struct.pack("<HHH2sBH", 0x9901, 7, version, b"AE", strength, method)


@pytest.mark.parametrize(
    ("local", "central"),
    [
        ((99, _aes_record()), (0, b"")),
        ((0, b""), (99, _aes_record())),
        ((99, _aes_record()), (99, b"")),
        ((99, b""), (99, _aes_record())),
        ((99, _aes_record(version=1)), (99, _aes_record())),
        ((99, _aes_record(strength=1)), (99, _aes_record())),
        ((99, _aes_record(method=8)), (99, _aes_record())),
        ((99, _aes_record()), (99, _aes_record())),
    ],
    ids=[
        *("AES against ZipCrypto", "ZipCrypto against AES", "no central record"),
        *("no local record", "version", "strength", "method", "the same"),
    ],
)
def test_winzip_aes_against_another_encryption_is_a_disagreement(
    local: tuple[int, bytes], central: tuple[int, bytes]
) -> None:
    """Whatever a read refuses as two encryptions, salvage lists as two members."""
    data = _two_headers(
        b"a",
        b"a",
        local_flags=_UTF8 | _ENCRYPTED,
        central_flags=_UTF8 | _ENCRYPTED,
        local_method=local[0],
        local_extra=local[1],
        central_method=central[0],
        central_extra=central[1],
    )
    read = _Read(data)
    same = local == central
    assert read.names == (["a"] if same else ["a", "a"])
    assert any("(encryption)" in d.message for d in read.records) is not same


def test_a_strongly_encrypted_member_has_no_second_copy() -> None:
    """Both headers say strong encryption, which can mask the local one's fields."""
    flags = _UTF8 | _STRONG
    data = _two_headers(b"masked", b"a", local_flags=flags, central_flags=flags)
    read = _Read(data)
    assert read.names == ["a"]
    assert _copies(read) == []


def test_the_text_of_second_copies_counts_against_max_metadata_bytes() -> None:
    """The local header's extra field, which no listed member holds, passes the limit."""
    extra = struct.pack("<HH", 0x9999, 2000) + bytes(2000)
    data = _two_headers(b"x", b"a", local_extra=extra)
    config = replace(SALVAGE, listing_limits=ListingLimits(max_metadata_bytes=1000))
    read = _Read(data, config)
    assert isinstance(read.error, ResourceLimitError)
    assert "the ZIP local headers salvage found hold" in str(read.error)
