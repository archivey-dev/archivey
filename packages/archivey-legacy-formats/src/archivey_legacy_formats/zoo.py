"""A Zoo reader (``.zoo``), written against ``archivey.formats``.

A Zoo archive is a header, then a chain of directory entries, each holding the offset of
the next one and of its own member's data. An entry with no next offset ends the chain.
There is no index: the listing follows the chain. Each member is compressed on its own,
so a member is read straight from where its data starts.

Two versions of each structure exist:

- **The archive header** is 34 bytes: a line of text, the tag ``FDC4A7DC``, the first
  entry's offset (and its negative, as a check) and the version needed to read the
  archive. Zoo 2 adds 8 bytes: the archive comment's place, and whether the archive
  keeps generations.
- **A directory entry** is 51 bytes: the tag, method, offsets, a DOS date, the CRC-16 of
  the data, sizes, the deleted mark, the comment's place and a DOS name. Zoo 2's (type 2)
  adds a CRC-16 of the entry, a time zone and a *variable part*: the long name, the
  directory, the system, the Unix permissions and the generation number.

``zoo`` deletes a member by setting its mark, and leaves the data. With generations on,
it adds a new version of a name beside the old ones, which are listed as older versions
(``is_current=False``). Members are stored, or packed with LZW
(:mod:`~archivey_legacy_formats.zoo_lzw_decoder`) or with LZH, which is LHA's ``-lh5-``
(:mod:`~archivey_legacy_formats.lzh_decoder`). The handbook page is
``dev-docs/formats/zoo.md``.
"""

from __future__ import annotations

import functools
import struct
import typing
from collections.abc import Iterator
from datetime import timedelta, timezone
from typing import TYPE_CHECKING, BinaryIO, NamedTuple

from archivey.cost import ListingCost
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    ArchiveEofContext,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    MemberTimestampContext,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
)
from archivey.speedups import LzhFactory
from archivey.terminal import quoted
from archivey.types import (
    ArchiveInfoExtra,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    CreateSystem,
    MemberType,
)
from archivey_legacy_formats import ZOO, ZooExtra, ZooOptions
from archivey_legacy_formats.lha import RunningCrc16, crc16
from archivey_legacy_formats.lzh_decoder import LzhStream, decompressor, is_zeros

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

_TAG = 0xFDC4A7DC

# The text, the tag, the first entry's offset and its negative, the version.
_HEADER = struct.Struct("<20sIIIBB")
# The header's type, the comment's offset and size, the generation settings.
_HEADER_2 = struct.Struct("<BIHB")
_HEADER_2_END = _HEADER.size + _HEADER_2.size

# Tag, type, method, next entry, data, date, time, CRC-16, size, stored size, version
# (2), deleted, structure, comment offset and size, DOS name.
_ENTRY = struct.Struct("<IBBIIHHHIIBBBBIH13s")
# The variable part's size, the time zone, the entry's CRC-16.
_ENTRY_2 = struct.Struct("<HbH")
_ENTRY_2_END = _ENTRY.size + _ENTRY_2.size
# Two size bytes, a name and a directory of up to 255 each, and 8 bytes of attributes
# come to 520. The rest is room for a later version's fields.
_VARIABLE_MAX = 4096

# Quarters of an hour west of UTC. No zone is a day away.
_NO_ZONE = 127
_ZONE_MAX = 95
_HAS_GENERATION = 0x80

_STORED = 0
_LZW = 1
_LZH = 2
_ALGORITHMS = {
    _STORED: CompressionAlgorithm.STORED,
    _LZW: CompressionAlgorithm("lzw"),
    _LZH: CompressionAlgorithm("lzh"),
}
# Each packed method's name in error messages, and the decoder's name for it.
_PACKED = {_LZW: ("LZW", "zoo_lzw"), _LZH: ("LZH", "-lh5-")}

_SYSTEM_DOS = 1
# 2 is "portable", which names no system.
_CREATE_SYSTEMS = {0: CreateSystem.UNIX, _SYSTEM_DOS: CreateSystem.FAT, 2: None}


class _Location(NamedTuple):
    offset: int
    stored: int
    size: int
    method: int
    structure: int
    crc: int


class _Entry(NamedTuple):
    """One directory entry, its variable part read."""

    method: int
    structure: int
    next: int
    data: int
    dos_time: int
    crc: int
    size: int
    stored: int
    deleted: bool
    comment_at: int
    comment_size: int
    name: bytes
    zone: int
    system: int | None
    attributes: int
    generation: int | None
    end: int
    """The offset the entry ends at."""


def _until_nul(data: bytes) -> bytes:
    return data.split(b"\0", 1)[0]


class ZooReader(IndexedReader[_Location]):
    """One open Zoo archive."""

    # Zoo has no index: listing reads one entry after another.
    listing_cost = ListingCost.REQUIRES_SCANNING

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        self._include_deleted = context.options(ZooOptions).include_deleted
        self._crc16 = context.speedup("crc16_arc") or crc16
        # The decompressor class, looked up at the first member that needs one: under
        # NATIVE_DECODERS the first lookup may start a decoder child.
        self._lzh: LzhFactory | None = None
        self._deleted: int | None = None
        self._comment: str | None = None

        _, tag, first, negative, major, minor = source.read_struct(0, _HEADER)
        if tag != _TAG:
            raise CorruptionError("no Zoo archive header at offset 0")
        if (first + negative) & 0xFFFFFFFF:
            raise CorruptionError(
                f"the Zoo header places the first entry at offset {first}, and its "
                "check of that offset fails"
            )
        self._first = first
        self._version = f"{major}.{minor}"
        # The furthest byte the archive is known to use.
        self._end = _HEADER.size
        # Zoo 1 puts the first entry right after its header. Any other place means a
        # longer header.
        if first != _HEADER.size:
            self._read_header_2()

    def _read_header_2(self) -> None:
        if self._first < _HEADER_2_END:
            raise CorruptionError(
                f"the Zoo header places the first entry at offset {self._first}, "
                "inside the header"
            )
        kind, at, size, _ = self._source.read_struct(_HEADER.size, _HEADER_2)
        if kind > 1:
            raise UnsupportedFeatureError(
                f"the Zoo header has type {kind}, which archivey does not read"
            )
        self._end = _HEADER_2_END
        if kind == 1 and size:
            if at < _HEADER_2_END:
                raise CorruptionError(
                    f"the Zoo archive comment is at offset {at}, inside the header"
                )
            self._context.charge_retained_metadata(size, what="the Zoo archive comment")
            self._comment = self._context.decode_name(self._source.read_exact(at, size))
            self._end = at + size

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        extra = ArchiveInfoExtra()
        if self._deleted is not None:
            extra[ZooExtra.DELETED_COUNT] = self._deleted
        return ReaderArchiveInfo(
            is_solid=False,
            format_version=self._version,
            comment=self._comment,
            extra=extra,
        )

    # ── Listing ──────────────────────────────────────────────────────────────────────

    @override
    def iter_members(self) -> Iterator[MemberRecord[_Location]]:
        limit = self._context.config.listing_limits.max_members
        end = self._end
        seen: set[int] = set()
        deleted = 0
        at = self._first
        while True:
            if at < _HEADER.size:
                raise CorruptionError(
                    f"a Zoo directory entry is at offset {at}, inside the header"
                )
            if at in seen:
                raise CorruptionError(
                    f"the Zoo directory comes back to the entry at offset {at}"
                )
            entry = self._read_entry(at)
            end = max(end, entry.end)
            if not entry.next:
                break
            seen.add(at)
            # archivey counts the members it gets. The deleted ones left out have to
            # count too, or a long chain of them would have no bound.
            if limit is not None and len(seen) > limit:
                raise ResourceLimitError(
                    f"the Zoo directory has more than max_members={limit} entries"
                )
            end = max(end, self._extent(entry))
            deleted += entry.deleted
            if not entry.deleted or self._include_deleted:
                location = _Location(
                    entry.data,
                    entry.stored,
                    entry.size,
                    entry.method,
                    entry.structure,
                    entry.crc,
                )
                yield MemberRecord(self._member(entry), location)
            at = entry.next
        self._deleted = deleted
        self._check_end(end)

    def _read_entry(self, at: int) -> _Entry:
        """The directory entry at ``at``. The last one, whose ``next`` is 0, names no
        member."""
        source = self._source
        raw = source.read_exact(at, _ENTRY.size)
        (
            tag,
            kind,
            method,
            following,
            data,
            date,
            time,
            crc,
            size,
            stored,
            _major,
            _minor,
            deleted,
            structure,
            comment_at,
            comment_size,
            name,
        ) = _ENTRY.unpack(raw)
        if tag != _TAG:
            raise CorruptionError(f"no Zoo directory entry at offset {at}")
        if kind not in (1, 2):
            raise UnsupportedFeatureError(
                f"the Zoo directory entry at offset {at} has type {kind}, which "
                "archivey does not read"
            )
        zone = _NO_ZONE
        variable = b""
        end = at + _ENTRY.size
        if kind == 2:
            more = source.read_exact(end, _ENTRY_2.size)
            length, zone, entry_crc = _ENTRY_2.unpack(more)
            if length > _VARIABLE_MAX:
                raise CorruptionError(
                    f"the Zoo directory entry at offset {at} says it has {length} "
                    "bytes of names and attributes"
                )
            variable = source.read_exact(end + _ENTRY_2.size, length)
            end += _ENTRY_2.size + length
            # The CRC covers the whole entry, its own two bytes as zeros.
            if self._crc16(raw + more[:-2] + b"\0\0" + variable, 0) != entry_crc:
                raise CorruptionError(
                    f"the Zoo directory entry at offset {at} fails its CRC"
                )
        if following and deleted > 1:
            raise CorruptionError(
                f"the Zoo directory entry at offset {at} has deleted mark {deleted}"
            )

        # Each field of the variable part is there only when the part is long enough.
        name = _until_nul(name)
        if len(variable) >= 2:
            name_end = 2 + variable[0]
            directory_end = name_end + variable[1]
            if directory_end > len(variable):
                raise CorruptionError(
                    f"the names in the Zoo directory entry at offset {at} run past it"
                )
            name = _until_nul(variable[2:name_end]) or name
            directory = _until_nul(variable[name_end:directory_end])
            variable = variable[directory_end:]
        else:
            directory = variable = b""
        if following and (not name or b"/" in name):
            raise CorruptionError(
                f"the Zoo directory entry at offset {at} has no usable file name"
            )
        if directory:
            name = directory + (b"" if directory.endswith(b"/") else b"/") + name
        flags = variable[5] if len(variable) >= 6 else 0
        return _Entry(
            method=method,
            structure=structure,
            next=following,
            data=data,
            dos_time=date << 16 | time,
            crc=crc,
            size=size,
            stored=stored,
            deleted=bool(deleted),
            comment_at=comment_at,
            comment_size=comment_size,
            name=name,
            zone=zone,
            system=(
                int.from_bytes(variable[:2], "little") if len(variable) >= 2 else None
            ),
            attributes=(
                int.from_bytes(variable[2:5], "little") if len(variable) >= 5 else 0
            ),
            generation=(
                int.from_bytes(variable[6:8], "little")
                if len(variable) >= 8 and flags & _HAS_GENERATION
                else None
            ),
            end=end,
        )

    def _extent(self, entry: _Entry) -> int:
        """Where the data and the comment of ``entry`` end, whichever is later. One
        that runs past the file is damage that its read reports, so it says nothing of
        where the archive ends."""
        size = self._source.size
        ends = [entry.data + entry.stored]
        if entry.comment_size:
            ends.append(entry.comment_at + entry.comment_size)
        return max((end for end in ends if size is None or end <= size), default=0)

    def _check_end(self, end: int) -> None:
        """Report data after the last byte the archive uses."""
        at = self._source.first_nonzero(end)
        if at is not None:
            self._context.report(
                DiagnosticCode.ARCHIVE_TRAILING_DATA,
                f"the Zoo archive has data {at - end} bytes after its end",
                ArchiveEofContext(
                    format="zoo",
                    expected_marker="zeros_to_eof",
                    observed_bytes=at - end,
                    observed_kind="nonzero",
                ),
            )

    def _member(self, entry: _Entry) -> ArchiveMember:
        context = self._context
        name, name_encoding = context.decode_name_and_encoding(entry.name)
        if entry.system == _SYSTEM_DOS:
            name = name.replace("\\", "/")
        comment = None
        if entry.comment_size:
            if entry.comment_at < _HEADER.size:
                raise CorruptionError(
                    f"the comment of {quoted(name)} is at offset {entry.comment_at}, "
                    "inside the Zoo header"
                )
            comment = context.decode_name(
                self._source.read_exact(entry.comment_at, entry.comment_size)
            )
        member = ArchiveMember(
            type=MemberType.FILE,
            name=name,
            raw_name=entry.name,
            name_encoding=name_encoding,
            size=entry.size,
            compressed_size=entry.stored,
            # The top two bits say what the rest is: 1, Unix permissions.
            mode=entry.attributes & 0o777 if entry.attributes >> 22 == 1 else None,
            compression=(
                CompressionMethod(
                    _ALGORITHMS.get(entry.method, CompressionAlgorithm.UNKNOWN)
                ),
            ),
            comment=comment,
            create_system=(
                None
                if entry.system is None
                else _CREATE_SYSTEMS.get(entry.system, CreateSystem.UNKNOWN)
            ),
        )
        member.extra[ZooExtra.METHOD] = entry.method
        if entry.generation is not None:
            member.extra[ZooExtra.GENERATION] = entry.generation
        if entry.deleted:
            member.extra[ZooExtra.DELETED] = True
            # Never the current one of its name, wherever it is in the chain.
            member.is_current = False
        context.set_dos_time(member, "modified", entry.dos_time, source="dos")
        self._set_zone(member, entry.zone)
        context.mark_checked(member)
        return member

    def _set_zone(self, member: ArchiveMember, zone: int) -> None:
        if zone == _NO_ZONE or member.modified is None:
            return
        if abs(zone) > _ZONE_MAX:
            self._context.report(
                DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
                f"Invalid time zone for {quoted(member.name)}: {zone} quarters of an "
                "hour west of UTC; its time is left without one",
                MemberTimestampContext(
                    member_name=member.name,
                    field="modified",
                    source="zoo_zone",
                    value_repr=repr(zone),
                ),
                member=member,
            )
            return
        member.modified = member.modified.replace(
            tzinfo=timezone(timedelta(minutes=-15 * zone))
        )

    # ── Reading ──────────────────────────────────────────────────────────────────────

    @override
    def open_member(self, member: ArchiveMember, locator: _Location) -> MemberData:
        offset, stored, size, method, structure, crc = locator
        if method not in _ALGORITHMS:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} uses Zoo method {method}, which archivey does "
                "not read"
            )
        if structure:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} has Zoo file structure {structure}, which "
                "archivey does not read"
            )
        end = offset + stored
        if stored:
            if offset < _HEADER.size:
                raise CorruptionError(
                    f"the data of {quoted(member.name)} is at offset {offset}, inside "
                    "the Zoo header"
                )
            total = self._source.size
            if total is not None and end > total:
                raise TruncatedError(
                    f"the Zoo archive ends inside the data of {quoted(member.name)}"
                )
        digests = (
            MemberDigest(
                "crc16",
                crc.to_bytes(2, "big"),
                new=functools.partial(RunningCrc16, self._crc16),
            ),
        )
        view = self._source.view(offset, stored)
        if method == _STORED:
            return MemberData(view, digests=digests)
        span = ((offset, end),)
        if self._lzh is None:
            self._lzh = self._context.speedup("lzh") or decompressor
        name, lzh_method = _PACKED[method]
        # Not ``bounded``: the read past the end is what checks the bytes after it.
        stream = _ZooPackedStream(view, lzh_method, size, self._lzh, name)
        return MemberData(stream, digests=digests, ranges=span)


class _ZooPackedStream(LzhStream):
    """An LZH or LZW member's decoded bytes. Zoo ends LZH data with an empty block,
    which is all zero bits, and LZW data with its end code. It pads both to a byte with
    zeros, and a set bit after that end, inside the member's stored size, is damage."""

    def __init__(
        self, view: BinaryIO, method: str, size: int, make: LzhFactory, name: str
    ) -> None:
        self._name = name
        # Kept, so that a second read past the end raises again.
        self._clean = True
        super().__init__(view, method, size, make)

    @override
    def read(self, n: int = -1, /) -> bytes:
        data = super().read(n)
        if not data and n > 0:
            self._check_rest()
        return data

    def _check_rest(self) -> None:
        clean = self._clean and self._push.ends_clean
        while clean and (data := self._more()) is not None:
            clean = is_zeros(data)
        self._clean = clean
        if not clean:
            raise CorruptionError(
                f"the Zoo {self._name} data goes on after the member's end"
            )


class ZooHandler(IndexedFormatHandler):
    """Zoo archives: ``.zoo``."""

    format = ZOO
    extra_keys = (
        ZooExtra.METHOD,
        ZooExtra.GENERATION,
        ZooExtra.DELETED,
        ZooExtra.DELETED_COUNT,
    )
    extensions = (".zoo",)
    magic = (Magic(20, _TAG.to_bytes(4, "little")),)
    uses_encoding = True
    non_seekable_reason = (
        "its directory entries and comments can be anywhere in the file"
    )

    @override
    def open(self, source: ReaderSource, context: ReaderContext) -> ZooReader:
        return ZooReader(source, context)
