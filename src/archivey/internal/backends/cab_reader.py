"""A Microsoft cabinet reader, written against ``archivey.formats``.

The layout, from the Microsoft Cabinet Format specification (MS-CAB) and libmspack's
``cabd.c``: a 36-byte ``CFHEADER``, optional reserve sizes and reserve area, then one
``CFFOLDER`` record per folder and, at ``coffFiles``, one ``CFFILE`` record per file. A
folder is one compressed stream, stored as ``CFDATA`` blocks of at most 32 KiB of output
each; a file is a range of its folder's output. The blocks each carry a checksum over
their stored bytes, which the read checks (0 means none).

A folder is stored, MSZIP (one raw deflate stream per block, each with the previous
block's output as its dictionary), LZX (one bit stream over all the blocks, decoded by
:mod:`~archivey.internal.streams.codecs.lzx_decoder`, or archivey-speedups' kernel when
it can run) or Quantum, which archivey lists but does not read. A compressed folder is
solid: a file is reached by decoding its folder from the start. The reader keeps the
folder decoder the last member stream left behind, so members read in data order decode
each folder once. The members come in table order, or sorted into data order when table
order would decode a block twice (:meth:`CabReader.iter_members`).

The listing is the file table: each ``CFFILE`` record becomes a ``FILE`` member whose
locator is its folder and its offset in that folder's output. Opening a member reads
the folder's ``CFDATA`` headers once (the block table), then reaches that offset: a
stored folder from the block that holds it, a compressed one by decoding, from the
folder's start or on from the parked decoder.

Bytes after the cabinet's declared end, and after the signature its header points at,
are reported (:meth:`CabReader._report_trailing_data`).

Cabinet sets (a folder continued in the next ``.cab``) are refused. The handbook page
is ``dev-docs/formats/cab.md``.
"""

from __future__ import annotations

import io
import struct
import threading
import typing
import zlib
from collections.abc import Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, NamedTuple

from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    UnexpectedNameDuplicateContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    DEFAULT_TRAILING_SCAN,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    ReaderArchiveInfo,
    ReaderContext,
    ReaderSource,
)
from archivey.internal.streams.codecs.lzx_decoder import (
    FRAME_SIZE,
    MAX_WINDOW_BITS,
    MIN_WINDOW_BITS,
    Decompressor as PythonLzx,
)
from archivey.speedups import LzxDecompressor, LzxFactory
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    MemberType,
)

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

MAGIC = b"MSCF\0\0\0\0"

_HEADER = struct.Struct("<4sIIIIIBBHHHHH")
_RESERVE = struct.Struct("<HBB")
# The header's reserve area in a signed cabinet, 20 bytes: a marker, then where the
# Authenticode signature is and how long, which signtool and osslsigncode put after the
# cabinet, then 8 zero bytes.
_SIGNATURE = struct.Struct("<III8x")
_SIGNATURE_MARKER = 0x00100000
_FOLDER = struct.Struct("<IHH")
_FILE = struct.Struct("<IIHHHH")
_DATA = struct.Struct("<IHH")

_PREV_CABINET = 0x0001
_NEXT_CABINET = 0x0002
_RESERVE_PRESENT = 0x0004

# CFFILE.iFolder values that continue a file from or into another cabinet.
_CONTINUED = 0xFFFD

# cabd.c reads a name (and a set's cabinet and disk names) into a 256-byte buffer and
# refuses one with no NUL in it.
_NAME_MAX = 256
# A block decodes to at most 32 KiB, and stores at most 6 KiB more (cab.h).
_BLOCK_MAX = 32768
_INPUT_MAX = _BLOCK_MAX + 6144

_STORED = 0
_MSZIP = 1
_QUANTUM = 2
_LZX = 3
_METHODS = {
    _STORED: CompressionAlgorithm.STORED,
    _MSZIP: CompressionAlgorithm.DEFLATE,
    _QUANTUM: CompressionAlgorithm.QUANTUM,
    _LZX: CompressionAlgorithm.LZX,
}
_READABLE = frozenset({_STORED, _MSZIP, _LZX})

# Read the file table this many bytes at a time.
_TABLE_CHUNK = 65536


class _Folder(NamedTuple):
    start: int
    """Where its first CFDATA block starts."""
    blocks: int
    method: int
    """``_STORED``, ``_MSZIP``, ``_QUANTUM`` or ``_LZX``, or a value no writer uses."""
    window_bits: int
    """The LZX window size as a power of two; ignored for the other methods."""


class _Block(NamedTuple):
    payload: int
    """Where its stored bytes start."""
    stored: int
    """How many bytes it stores."""
    decoded: int
    """How many bytes of folder output it decodes to."""
    checksum: int
    """The ``CFDATA`` checksum, 0 when the writer left it out."""


# ``_A_EXEC`` and ``_A_NAME_IS_UTF``: bits a cabinet gives its own meaning, which in a
# Windows attribute mask are FILE_ATTRIBUTE_DEVICE and FILE_ATTRIBUTE_NORMAL.
_CAB_ONLY_ATTRIBUTES = 0x40 | 0x80

# What one block costs in a kept block table, as ``max_metadata_bytes`` weighs it: about
# 128 bytes measured for empty blocks, more once offsets and checksums outgrow the small
# ints Python shares. A 4 GiB cabinet of full blocks keeps about 32 MiB.
_BLOCK_WEIGHT = 256


class _BlockTable(NamedTuple):
    blocks: tuple[_Block, ...]
    output: tuple[int, ...]
    """Where each block's output starts in the folder's output, and, last, the total."""
    complete: bool
    """``False`` when the table stops before the folder's last block header: the
    cabinet ends there, or that header is refused (``refused``)."""
    first_unchecked: int | None
    """The first block without a stored checksum, or ``None`` when every block has one.
    No default: ``None`` lets a member be reported checksum-verified, so every table
    must state it."""
    refused: str | None = None
    """Why the block header after the last one in the table is damage. As in libmspack,
    which reads each header only when the decoder needs that block, the refusal is
    raised when a read reaches the block, not when the table is read."""


class _Record(NamedTuple):
    """One CFFILE record, as the table stores it."""

    size: int
    offset: int
    folder: int
    stamp: int
    """The DOS date in the high 16 bits, the time in the low."""
    attribs: int
    raw: bytes
    """The stored name."""


class _Location(NamedTuple):
    """Where a member's bytes are: an index into the folder records, and where the
    member starts in that folder's decoded output."""

    folder: int
    offset: int


def _checksum(data: bytes, seed: int = 0) -> int:
    """libmspack's ``cabd_checksum``: the little-endian 32-bit words XORed together,
    then the 1 to 3 bytes left, the first one highest.

    The words are read as one little-endian integer and folded in halves cut on a word
    boundary until one word is left: each fold XORs words in pairs, which keeps the
    XOR of them all. One Python-level XOR per word is about seven times slower on a
    32 KiB block, and slower than inflating the block.
    """
    whole = len(data) & ~3
    value = int.from_bytes(memoryview(data)[:whole], "little")
    bits = whole * 8
    while bits > 32:
        # The low half: a whole number of words, at most half of them.
        half = (bits >> 6) << 5
        value = (value & ((1 << half) - 1)) ^ (value >> half)
        bits -= half
    tail = 0
    for byte in data[whole:]:
        tail = tail << 8 | byte
    return value ^ seed ^ tail


def _block_checksum(payload: bytes, decoded: int, reserve: bytes = b"") -> int:
    # Over the stored bytes, then the block's two size fields and its reserve area
    # (MS-CAB, ``CFDATA.csum``). libmspack leaves the reserve out.
    sizes = _DATA.pack(0, len(payload), decoded)[4:]
    return _checksum(sizes + reserve, _checksum(payload))


class CabReader(IndexedReader[_Location]):
    """One open cabinet."""

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        header = self._read(0, _HEADER.size, "the cabinet header")
        (
            _magic,
            _reserved1,
            self._size,
            _reserved2,
            self._files_at,
            _reserved3,
            minor,
            major,
            folders,
            self._file_count,
            flags,
            _set_id,
            _index,
        ) = _HEADER.unpack(header)
        self._version = f"{major}.{minor}"
        if flags & (_PREV_CABINET | _NEXT_CABINET):
            raise UnsupportedFeatureError(
                "the cabinet is part of a set that spans several files; archivey "
                "reads a single cabinet"
            )
        pos = _HEADER.size
        folder_reserve = 0
        self._data_reserve = 0
        signature = None
        if flags & _RESERVE_PRESENT:
            header_reserve, folder_reserve, self._data_reserve = _RESERVE.unpack(
                self._read(pos, _RESERVE.size, "the reserve sizes")
            )
            pos += _RESERVE.size
            if header_reserve == _SIGNATURE.size:
                marker, start, length = _SIGNATURE.unpack(
                    self._read(pos, _SIGNATURE.size, "the reserve area")
                )
                if marker == _SIGNATURE_MARKER:
                    signature = (start, start + length)
            pos += header_reserve
        self._folders = self._read_folders(pos, folders, folder_reserve)
        self._solid = any(f.method != _STORED for f in self._folders)
        self._lock = threading.Lock()
        self._tables: dict[int, _BlockTable] = {}
        # What the kept tables weigh, against ``max_metadata_bytes``: folders may all
        # name the same run of block headers, so they are not bounded by the file.
        self._table_bytes = 0
        self._max_meta = context.config.listing_limits.max_metadata_bytes
        # The folder decoder a member stream left behind, to go on from.
        self._parked: _FolderStream | None = None
        # Where each folder's files end, when the whole file table was read
        # (``_check_file_layout``). ``None`` when the table ends early or holds a bad
        # record: the members before it then read unchecked.
        self._extents: dict[int, int] | None = None
        self._check_file_layout()
        self._report_trailing_data(signature)

    # ── Header ───────────────────────────────────────────────────────────────────────

    def _read(self, pos: int, length: int, what: str) -> bytes:
        try:
            return self._source.read_exact(pos, length)
        except TruncatedError:
            raise TruncatedError(
                f"the cabinet ends inside {what} at offset {pos}"
            ) from None

    def _report_trailing_data(self, signature: tuple[int, int] | None) -> None:
        """Report a non-zero byte after the cabinet's end, except in ``signature``,
        the span the header gives for a signature after it.

        The end is the one the header declares (``cbCabinet``). Nothing else reads that
        field, so it is checked where it would give a wrong answer: when it is past the
        end of the file, and would hide what is appended, or when a non-zero byte
        follows it, which may be the cabinet's own. The end is then where the last
        folder's data blocks end, whose headers are read only here."""
        end = self._size
        if self._past_the_file(end):
            end = self._data_end()
        found = self._first_after(end, signature)
        if found is not None and end == self._size:
            data_end = self._data_end()
            if data_end > end:
                end = data_end
                found = self._first_after(end, signature)
        if found is None:
            return
        self._context.report(
            DiagnosticCode.ARCHIVE_TRAILING_DATA,
            f"The cabinet ends at byte {end}, and a non-zero byte at {found} belongs "
            "to nothing it names (this file may hold something appended to the "
            "cabinet)",
            ArchiveEofContext(
                format="cab",
                expected_marker="zeros_to_eof",
                observed_bytes=found - end,
                observed_kind="nonzero",
            ),
        )

    def _past_the_file(self, end: int) -> bool:
        size = self._source.size
        if size is not None:
            return end > size
        return end > 0 and not self._source.read_at(end - 1, 1)

    def _data_end(self) -> int:
        """Where the data blocks of the folder that starts last end, or the file table
        when no folder has any. Only a folder that holds files counts: a read of them
        finds blocks that run off the file, and nothing would find another's."""
        last = max(
            (
                (folder.start, index)
                for index, folder in enumerate(self._folders)
                if folder.blocks and (self._extents is None or index in self._extents)
            ),
            default=None,
        )
        if last is None:
            return self._table_end
        # Not ``_block_table``, which keeps what it reads and raises at a limit: this is
        # a check on the way to a report.
        pos, index = last
        for _ in range(self._folders[index].blocks):
            header = pos + _DATA.size + self._data_reserve
            try:
                raw = self._read(pos, _DATA.size, "a data block header")
            except TruncatedError:
                return header  # the file is cut here: nothing follows it
            _checksum, stored, decoded = _DATA.unpack(raw)
            if not decoded or stored > _INPUT_MAX or decoded > _BLOCK_MAX:
                break  # damage, which a read that gets here raises
            pos = header + stored
        return max(pos, self._table_end)

    def _first_after(self, end: int, signature: tuple[int, int] | None) -> int | None:
        """The first non-zero byte after ``end`` that is not in ``signature``."""
        spans = [(end, None)]
        if signature is not None and signature[0] >= end:
            spans = [(end, signature[0]), (signature[1], None)]
        for start, stop in spans:
            length = DEFAULT_TRAILING_SCAN
            if stop is not None:
                length = min(length, stop - start)
            found = self._source.first_nonzero(start, length) if length else None
            if found is not None:
                return found
        return None

    def _read_folders(self, pos: int, count: int, reserve: int) -> tuple[_Folder, ...]:
        record = _FOLDER.size + reserve
        raw = self._read(pos, count * record, "the folder records")
        folders = []
        for index in range(count):
            start, blocks, kind = _FOLDER.unpack_from(raw, index * record)
            folders.append(_Folder(start, blocks, kind & 0x0F, (kind >> 8) & 0x1F))
        return tuple(folders)

    def _check_file_layout(self) -> None:
        """Refuse a file table whose files do not tile their folders.

        No checksum covers a ``CFFILE`` record: the ``CFDATA`` checksums cover the
        folder's bytes, not where each file says it starts. A damaged offset or size
        makes a file read other, correctly checksummed bytes of its folder, and the
        read would pass. Every writer lays a folder's files back to back from its
        first byte, in some order, so the files of a folder, sorted by offset, must
        each start where the one before ended, from 0. A gap or an overlap is damage,
        and since it cannot tell which record is wrong, the whole cabinet is refused
        with ``CorruptionError``. Empty files read no bytes and are not checked. The
        end of the last file is compared with the folder's decoded size when the
        folder's block table is read (:meth:`open_member`).

        A separate step on purpose: a salvage read would skip it, read the members
        anyway and mark them damaged. A table that ends early or holds a bad record
        is left to the listing, which reports it at that record. The records before
        it are still checked for overlaps, which no later record can undo. A gap
        could be filled by a record past the bad one, so gaps and folder ends are
        not judged, and the members before it read unchecked (``LENGTH``): nothing
        vouched for their offsets.
        """
        table = _Cursor(self, self._files_at)
        self._table_end = self._files_at
        ranges: dict[int, list[tuple[int, int]]] = {}
        complete = True
        try:
            for _ in range(self._file_count):
                size, offset, folder, *_rest = _FILE.unpack(
                    table.read(_FILE.size, "a file record")
                )
                table.read_name()
                self._table_end = table.tell()
                if folder >= len(self._folders):
                    complete = False  # the listing refuses it at this record
                    break
                if size:
                    ranges.setdefault(folder, []).append((offset, size))
        except (TruncatedError, CorruptionError):
            complete = False
        extents: dict[int, int] = {}
        for folder, spans in ranges.items():
            spans.sort()
            end = 0
            for offset, size in spans:
                if offset < end or (complete and offset != end):
                    where = "overlaps" if offset < end else "leaves a gap after"
                    raise CorruptionError(
                        f"a file in folder {folder} starts at byte {offset}, which "
                        f"{where} the files before it (they end at byte {end}); the "
                        "file table is damaged"
                    )
                end = offset + size
            extents[folder] = end
        if complete:
            self._extents = extents

    # ── Listing ──────────────────────────────────────────────────────────────────────

    @override
    def iter_members(self) -> Iterator[MemberRecord[_Location]]:
        """One member per file record, in table order, or, where table order would
        decode a block twice, in data order (the entries a later record supersedes
        first).

        A member stream goes on from the folder decoder the last one left behind
        (``_folder_stream``) only when it is in the same folder, at or after where
        that one stopped. Writers list files in the order their bytes are in the
        folders, so reading the members in table order decodes each folder once. A
        table in another order (reversed, or with the folders interleaved) would
        decode a compressed folder from its start again for each member that starts
        before the last one ended: for a reversed table, a whole folder per member.
        When replaying table order (``_decodes_twice``) says a block would decode
        twice, the members come sorted by folder and then by offset, the order of
        their bytes, so each block decodes once. Empty members and members of a folder
        archivey refuses (``_opens``) open no stream, so their place does not count;
        a member of a stored folder decodes nothing but takes the kept stream's place.
        ``_check_file_layout`` refuses overlapping members, so none reach a read.

        A cabinet that lists one name twice is sorted too, but the table still says
        which entry is current: the one it lists last. Sorted, the entries a later
        record supersedes come first, in data order, then the others in data order,
        so the current entry still comes after the entries it supersedes, and each
        block decodes at most twice. Each later entry of the name, by table
        position, reports ``MEMBER_NAME_DUPLICATE_UNEXPECTED``: a cabinet has no way
        to update a file, so no writer repeats a name.

        A damaged table yields the members before the damage, then the error, as when
        each record is read as it is reached; those members are sorted by the same
        rule, since a crafted table could otherwise add one bad record at its end to
        turn the sort off.

        The whole table is read before the first member comes. That holds at most
        65 535 records, each a stored name read once from the table and six numbers,
        so it is bounded by the cabinet's own bytes, not charged early: listing
        65 535 files peaks about 6 MiB higher than reading each record as it is
        reached (8.6 MiB when it sorts). Each member is charged to the listing limits
        as it comes.
        """
        records: list[_Record] = []
        failure: ArchiveyError | None = None
        try:
            self._read_records(records)
        except ArchiveyError as exc:
            failure = exc
        repeated, superseded = self._repeated_names(records)
        order: Sequence[int] = range(len(records))
        if _decodes_twice(self._folders, records, order):
            order = sorted(
                order,
                key=lambda i: (
                    i not in superseded,
                    records[i].folder,
                    records[i].offset,
                ),
            )
        for index in order:
            yield self._record(records[index], repeated=index in repeated)
        if failure is not None:
            raise failure

    def _read_records(self, records: list[_Record]) -> None:
        """Read the file table into ``records``, up to the first damaged record."""
        table = _Cursor(self, self._files_at)
        for _ in range(self._file_count):
            size, offset, folder, date, time, attribs = _FILE.unpack(
                table.read(_FILE.size, "a file record")
            )
            raw = table.read_name()
            if folder >= _CONTINUED or folder >= len(self._folders):
                name = self._context.decode_name(raw).replace("\\", "/")
                if folder >= _CONTINUED:
                    raise CorruptionError(
                        f"file {quoted(name)} continues into another cabinet, but "
                        "this cabinet is not part of a set"
                    )
                raise CorruptionError(
                    f"file {quoted(name)} is in folder {folder}; the cabinet has "
                    f"{len(self._folders)}"
                )
            records.append(
                _Record(size, offset, folder, date << 16 | time, attribs, raw)
            )

    def _repeated_names(self, records: list[_Record]) -> tuple[set[int], set[int]]:
        """The table positions of the records whose name, normalized as the listing
        presents it, an earlier record has, and of those a later record has (the
        superseded ones)."""
        context = self._context
        last: dict[str, int] = {}
        repeated: set[int] = set()
        superseded: set[int] = set()
        for index, record in enumerate(records):
            text, _ = context.decode_name_and_encoding(record.raw)
            name = context.normalize_name(text.replace("\\", "/"), MemberType.FILE)
            earlier = last.get(name)
            if earlier is not None:
                repeated.add(index)
                superseded.add(earlier)
            last[name] = index
        return repeated, superseded

    def _record(self, record: _Record, *, repeated: bool) -> MemberRecord[_Location]:
        name, name_encoding = self._context.decode_name_and_encoding(record.raw)
        member = ArchiveMember(
            type=MemberType.FILE,
            name=name.replace("\\", "/"),
            raw_name=record.raw,
            name_encoding=name_encoding,
            size=record.size,
            windows_attrs=record.attribs & ~_CAB_ONLY_ATTRIBUTES,
            compression=(
                CompressionMethod(
                    _METHODS.get(
                        self._folders[record.folder].method,
                        CompressionAlgorithm.UNKNOWN,
                    )
                ),
            ),
        )
        if (
            record.size
            and self._extents is not None
            and self._folders[record.folder].method in _READABLE
        ):
            # The blocks of nearly every cabinet carry checksums, and a read
            # checks them; the first open settles it at LENGTH when a block of
            # this file has none.
            self._context.mark_checked(member)
        self._context.set_dos_time(member, "modified", record.stamp, source="dos")
        if repeated:
            self._context.report(
                DiagnosticCode.MEMBER_NAME_DUPLICATE_UNEXPECTED,
                f"File {quoted(member.name)} has the name of a file listed before it "
                "in the file table. A cabinet has no way to update or append a file, "
                "so no writer makes this: the file listed later supersedes the "
                "earlier one.",
                UnexpectedNameDuplicateContext(format="cab"),
                member=member,
            )
        return MemberRecord(member, _Location(record.folder, record.offset))

    # ── Data ─────────────────────────────────────────────────────────────────────────

    def _block_table(self, index: int) -> _BlockTable:
        """The folder's CFDATA headers, read once: where each block's bytes are, and
        where its output starts. Every table is kept, and weighed against
        ``max_metadata_bytes`` as it is read."""
        with self._lock:
            table = self._tables.get(index)
        if table is not None:
            return table
        folder = self._folders[index]
        blocks = []
        output = [0]
        pos = folder.start
        header = _DATA.size + self._data_reserve
        size = self._source.size
        complete = True
        refused: str | None = None
        first_unchecked: int | None = None
        max_meta = self._max_meta
        for number in range(folder.blocks):
            if max_meta is not None and (
                self._table_bytes + (number + 1) * _BLOCK_WEIGHT > max_meta
            ):
                raise self._table_limit(index, number + 1)
            if size is not None and pos + header > size:
                complete = False
                break
            try:
                raw = self._read(pos, _DATA.size, "a data block header")
            except TruncatedError:
                # The same cut as above, on a source whose size is not known.
                complete = False
                break
            checksum, stored, decoded = _DATA.unpack(raw)
            if not decoded:
                # libmspack reads this as a block split across cabinets, and fails
                # it when there is no next cabinet. Sets are refused at open.
                refused = (
                    f"data block {number} of folder {index} has no output: a block "
                    "split across cabinets, in a cabinet that is not part of a set"
                )
            elif stored > _INPUT_MAX or decoded > _BLOCK_MAX:
                refused = (
                    f"data block {number} of folder {index} stores {stored} bytes "
                    f"for {decoded}; a block holds at most {_INPUT_MAX} for "
                    f"{_BLOCK_MAX}"
                )
            if refused is not None:
                complete = False
                break
            if not checksum and first_unchecked is None:
                first_unchecked = number
            blocks.append(_Block(pos + header, stored, decoded, checksum))
            output.append(output[-1] + decoded)
            pos += header + stored
        table = _BlockTable(
            tuple(blocks), tuple(output), complete, first_unchecked, refused
        )
        with self._lock:
            kept = self._tables.get(index)
            if kept is not None:  # another thread read it meanwhile
                return kept
            self._table_bytes += len(blocks) * _BLOCK_WEIGHT
            if max_meta is not None and self._table_bytes > max_meta:
                self._table_bytes -= len(blocks) * _BLOCK_WEIGHT
                raise self._table_limit(index, len(blocks))
            self._tables[index] = table
        return table

    def _table_limit(self, index: int, block: int) -> ResourceLimitError:
        assert self._max_meta is not None
        return self._context.metadata_limit_error(
            f"the block tables kept weigh {self._table_bytes} bytes, and folder "
            f"{index}'s passes the limit at block {block} of "
            f"{self._folders[index].blocks}"
        )

    @override
    def open_member(self, member: ArchiveMember, locator: _Location) -> MemberData:
        folder = self._folders[locator.folder]
        if folder.method == _QUANTUM:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} is Quantum-compressed, which archivey does "
                "not read"
            )
        if folder.method not in _METHODS:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} uses cabinet compression method "
                f"{folder.method}, which archivey does not know"
            )
        if folder.method == _LZX and not (
            MIN_WINDOW_BITS <= folder.window_bits <= MAX_WINDOW_BITS
        ):
            raise CorruptionError(
                f"folder {locator.folder} declares an LZX window of "
                f"2**{folder.window_bits} bytes"
            )
        if folder.method == _LZX:
            self._context.check_decoder_memory(
                1 << folder.window_bits,
                what=f"folder {locator.folder}'s LZX window",
            )
        size = member.size or 0
        if not size:
            # Nothing to decode: do not run the folder up to the member's offset.
            return MemberData(io.BytesIO(b""), bounded=True)
        table = self._block_table(locator.folder)
        end = locator.offset + size
        if table.refused is not None and end > table.output[-1]:
            raise CorruptionError(table.refused)
        if table.complete and end > table.output[-1]:
            raise CorruptionError(
                f"{quoted(member.name)} ends at byte {end} of folder "
                f"{locator.folder}, which decodes to {table.output[-1]}"
            )
        extent = None if self._extents is None else self._extents.get(locator.folder)
        if table.complete and extent is not None and extent != table.output[-1]:
            # The files tile the folder from 0 (``_check_file_layout``), so they
            # must end exactly where the folder's output does: short means a size
            # was made smaller, long means one runs past the folder.
            raise CorruptionError(
                f"the files of folder {locator.folder} end at byte {extent}, but "
                f"the folder decodes to {table.output[-1]}; the file table is "
                "damaged"
            )
        # The member is checked when the whole file table vouched for its offset
        # and every block up to its end carries a checksum.
        last = _block_at(table, max(end - 1, 0))
        checked = (
            self._extents is not None
            and last is not None
            and (table.first_unchecked is None or last < table.first_unchecked)
        )
        stream = self._folder_stream(locator.folder, folder, table, locator.offset)
        return MemberData(
            _MemberStream(self, stream, size),
            checked=checked,
            bounded=True,
        )

    def _folder_stream(
        self, index: int, folder: _Folder, table: _BlockTable, offset: int
    ) -> _FolderStream:
        """A folder stream positioned at ``offset`` of folder ``index``'s output.

        The parked stream is taken when it is on the same folder and not yet past
        ``offset``, so members read in order decode the folder once. Otherwise a
        compressed folder decodes again from its first block, because each block
        depends on the output before it.
        """
        with self._lock:
            parked, self._parked = self._parked, None
        if parked is not None and parked.index == index and parked.position <= offset:
            stream = parked
        else:
            if parked is not None:
                parked.release()
            stream = self._new_folder_stream(index, folder, table, offset)
        try:
            stream.skip(offset - stream.position)
        except BaseException:
            stream.release()
            raise
        return stream

    def _new_folder_stream(
        self, index: int, folder: _Folder, table: _BlockTable, offset: int
    ) -> _FolderStream:
        if folder.method == _STORED:
            # Stored blocks need no history: start at the block holding ``offset``.
            return _FolderStream(self, index, folder, table, _block_at(table, offset))
        return _FolderStream(self, index, folder, table, 0)

    def _park(self, stream: _FolderStream) -> None:
        # Two members open at once (``concurrent_operations``) can both park: the one
        # replaced gives back its decoder child now.
        with self._lock:
            old, self._parked = self._parked, stream
        if old is not None and old is not stream:
            old.release()

    @override
    def close(self) -> None:
        with self._lock:
            parked, self._parked = self._parked, None
        if parked is not None:
            parked.release()

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        return ReaderArchiveInfo(is_solid=self._solid, format_version=self._version)


def _opens(folder: _Folder) -> bool:
    """Whether a member of ``folder`` opens a folder stream: Quantum, unknown methods
    and LZX windows out of range are refused before one is made. It must match the
    refusals at the top of ``CabReader.open_member``."""
    if folder.method == _LZX:
        return MIN_WINDOW_BITS <= folder.window_bits <= MAX_WINDOW_BITS
    return folder.method in (_STORED, _MSZIP)


def _decodes_twice(
    folders: tuple[_Folder, ...], records: list[_Record], order: Iterable[int]
) -> bool:
    """Whether reading the members in ``order``, each to its end, would decode a block
    of a compressed folder twice. It replays ``CabReader._folder_stream``: one decoder
    is kept, and a member goes on from it only in its folder at or after where it
    stopped; any other member of a compressed folder starts the folder again."""
    parked: tuple[int, int] | None = None
    started: set[int] = set()
    for index in order:
        record = records[index]
        folder = record.folder
        if not record.size or not _opens(folders[folder]):
            continue  # opens no folder stream, so leaves the kept one
        if folders[folder].method != _STORED and not (
            parked is not None and parked[0] == folder and parked[1] <= record.offset
        ):
            if folder in started:
                return True
            started.add(folder)
        parked = (folder, record.offset + record.size)
    return False


def _block_at(table: _BlockTable, offset: int) -> int | None:
    """The block whose output holds byte ``offset`` of the folder, or the next block
    when ``offset`` is where one starts; ``None`` at or past the end of the blocks
    read."""
    output = table.output
    lo, hi = 0, len(output) - 1
    if hi == 0 or offset >= output[-1]:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if output[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo


class _Cursor:
    """Reads on through the file table, a chunk at a time."""

    def __init__(self, reader: CabReader, pos: int) -> None:
        self._reader = reader
        self._pos = pos
        self._buf = b""
        self._at = 0

    def _fill(self, need: int) -> None:
        source = self._reader._source
        while len(self._buf) - self._at < need:
            chunk = source.read_at(self._pos, _TABLE_CHUNK)
            if not chunk:
                return
            self._buf = self._buf[self._at :] + chunk
            self._at = 0
            self._pos += len(chunk)

    def tell(self) -> int:
        return self._pos - (len(self._buf) - self._at)

    def read(self, n: int, what: str) -> bytes:
        self._fill(n)
        data = self._buf[self._at : self._at + n]
        if len(data) < n:
            raise TruncatedError(f"the cabinet ends inside {what}")
        self._at += n
        return data

    def read_name(self) -> bytes:
        self._fill(_NAME_MAX)
        end = self._buf.find(b"\0", self._at, self._at + _NAME_MAX)
        if end < 0:
            if len(self._buf) - self._at < _NAME_MAX:
                raise TruncatedError("the cabinet ends inside a file name")
            raise CorruptionError(
                f"a file name runs past {_NAME_MAX - 1} bytes with no end"
            )
        if end == self._at:
            raise CorruptionError("a file record has an empty name")
        name = self._buf[self._at : end]
        self._at = end + 1
        return name


class _FolderStream:
    """A folder's output, decoded block by block from where it starts.

    ``first`` is the block to start at: 0 for a compressed folder, any block for a
    stored one, or ``None`` for an offset at or past the end of the blocks read. That
    one starts at the end of those blocks' output, so its first read raises
    ``TruncatedError``; a member of size 0 there never reads.
    """

    def __init__(
        self,
        reader: CabReader,
        index: int,
        folder: _Folder,
        table: _BlockTable,
        first: int | None,
    ) -> None:
        self.index = index
        self._reader = reader
        self._folder = folder
        self._table = table
        self._next = len(table.blocks) if first is None else first
        self.position = (
            table.output[self._next] if first is not None else (table.output[-1])
        )
        # Decoded bytes not yet handed out.
        self._pending = b""
        # MSZIP: the last 32 KiB of output, the next block's deflate dictionary.
        self._history = b""
        # Set when a decode raised, so the stream is not parked for the next member.
        self.failed = False
        self._lzx: LzxDecompressor | None = None
        # LZX: the next block whose bytes the decoder pulls through ``_lzx_more``.
        self._lzx_input = self._next
        # LZX: the decoder knows the folder's size, and its input has ended.
        self._lzx_sized = False
        self._lzx_ended = False
        # LZX: the output length the decoder was last told, while the folder's size is
        # not known.
        self._lzx_told = -1
        # LZX: the decoder's own error. It decodes nothing after one, so a read after a
        # retry or a seek raises this again.
        self._lzx_error: CorruptionError | None = None
        if folder.method == _LZX:
            make: LzxFactory = reader._context.speedup("lzx") or PythonLzx
            # The decoder sets the last frame's length from the folder's size.
            size = table.output[-1] if table.complete else None
            self._lzx = make(folder.window_bits, output_size=size)
            self._lzx_sized = size is not None

    def release(self) -> None:
        """Give back the decoder child the LZX kernel holds under ``NATIVE_DECODERS``
        now, not when the stream is collected. The stream is not read after this."""
        lzx, self._lzx = self._lzx, None
        close = getattr(lzx, "close", None)
        if close is not None:
            close()

    def _payload(self, number: int) -> bytes:
        block = self._table.blocks[number]
        # The reserve area lies between the block's header and its stored bytes.
        extra = self._reader._data_reserve
        data = self._reader._read(
            block.payload - extra, extra + block.stored, "a data block"
        )
        reserve = b""
        if extra:
            reserve, data = data[:extra], data[extra:]
        if block.checksum and block.checksum != _block_checksum(
            data, block.decoded, reserve
        ):
            raise CorruptionError(
                f"data block {number} of folder {self.index} fails its checksum"
            )
        return data

    def _lzx_more(self) -> bytes | None:
        """The LZX decoder's input: the next block's stored bytes, checked when its
        checksum is not 0; ``None`` after the last."""
        if self._lzx_input >= len(self._table.blocks):
            return None
        data = self._payload(self._lzx_input)
        self._lzx_input += 1
        return data

    def _lzx_frame(self, frame_size: int) -> bytes:
        """The next LZX frame, ``frame_size`` bytes, with input pulled block by block
        through ``_lzx_more``. A damaged block raises from the frame that reads it."""
        d = self._lzx
        assert d is not None
        if self._lzx_error is not None:
            kept = self._lzx_error
            raise type(kept)(kept.raw_message) from kept
        if not self._lzx_sized:
            # Without an output size the decoder ends the stream where its input
            # does, at a frame boundary; a frame asked for past that is cut short,
            # so the decoder is told this frame is wanted. Told once for each frame: a
            # read repeated after the source failed goes on inside the same frame.
            wanted = d.total_out + frame_size
            if wanted != self._lzx_told:
                d.set_output_size(wanted)
                self._lzx_told = wanted
        while True:
            out = self._lzx_step(b"", frame_size)
            if out:
                return out
            if self._lzx_ended or d.eof:
                raise TruncatedError("LZX stream ends before its output")
            data = self._lzx_more()
            if data is None:
                self._lzx_ended = True
                continue
            out = self._lzx_step(data, frame_size)
            if out:
                return out

    def _lzx_step(self, data: bytes, frame_size: int) -> bytes:
        """One call of the LZX decoder, whose error is kept (``_lzx_error``)."""
        d = self._lzx
        assert d is not None
        try:
            if self._lzx_ended:
                return d.flush(frame_size)
            return d.decompress(data, frame_size)
        except CorruptionError as exc:
            self._lzx_error = type(exc)(exc.raw_message)
            raise

    def _decode_next(self) -> bytes:
        """The next block's output (for LZX, the next 32 KiB frame)."""
        table = self._table
        if self._folder.method == _LZX:
            assert self._lzx is not None
            # Frames are 32 KiB, the last one shorter, whatever the blocks hold.
            left = table.output[-1] - self.position
            if table.complete and left <= 0:
                raise TruncatedError(
                    f"folder {self.index} ends after {self.position} bytes"
                )
            if table.refused is not None and left <= 0:
                raise CorruptionError(table.refused)
            frame = min(FRAME_SIZE, left) if table.complete else FRAME_SIZE
            try:
                return self._lzx_frame(frame)
            except TruncatedError:
                # The input ran out at the refused block, not at a cut.
                if table.refused is not None:
                    raise CorruptionError(table.refused) from None
                raise
        number = self._next
        if number >= len(table.blocks):
            if table.refused is not None:
                raise CorruptionError(table.refused)
            raise TruncatedError(
                f"folder {self.index} ends after {self.position} bytes"
                if table.complete
                else f"the cabinet ends inside folder {self.index}"
            )
        out = self._decode_block(number)
        # Counted only now: a read repeated after the source failed, or after a seek,
        # decodes this block again, never the one after it.
        self._next = number + 1
        return out

    def _decode_block(self, number: int) -> bytes:
        """The output of block ``number`` of a stored or MSZIP folder."""
        block = self._table.blocks[number]
        method = self._folder.method
        data = self._payload(number)
        if method == _STORED:
            if len(data) != block.decoded:
                raise CorruptionError(
                    f"stored data block {number} of folder {self.index} holds "
                    f"{len(data)} bytes and says {block.decoded}"
                )
            return data
        # MSZIP: "CK", then a raw deflate stream with the last output as dictionary.
        if data[:2] != b"CK":
            raise CorruptionError(
                f"MSZIP data block {number} of folder {self.index} does not start "
                "with CK"
            )
        decoder = (
            zlib.decompressobj(-15, zdict=self._history)
            if self._history
            else zlib.decompressobj(-15)
        )
        try:
            out = decoder.decompress(data[2:], block.decoded + 1)
        except zlib.error as exc:
            raise CorruptionError(
                f"MSZIP data block {number} of folder {self.index}: {exc}"
            ) from None
        if len(out) != block.decoded or not decoder.eof:
            raise CorruptionError(
                f"MSZIP data block {number} of folder {self.index} decodes to "
                f"{len(out)} bytes{'' if decoder.eof else ' and does not end'}; "
                f"it says {block.decoded}"
            )
        self._history = (self._history + out)[-32768:]
        return out

    def read(self, n: int) -> bytes:
        while not self._pending:
            try:
                self._pending = self._decode_next()
            except BaseException:
                self.failed = True
                raise
        data = self._pending[:n]
        self._pending = self._pending[n:]
        self.position += len(data)
        return data

    def unread(self, data: bytes) -> None:
        """Take back ``data``, the last bytes :meth:`read` returned."""
        self._pending = data + self._pending
        self.position -= len(data)

    def skip(self, n: int) -> None:
        """Pass ``n`` bytes of output. A compressed folder decodes them, and draws
        them from the reader's budget here: a member's own stream draws only what
        its caller reads."""
        if self._folder.method != _STORED:
            # Up to a block or frame (32 KiB) past the budget is decoded before the
            # draw refuses it, as a read stops one decoder call past it. ``read``
            # never returns ``b""``: past the folder's end it raises, so
            # ``skip_decoded`` always skips all ``n`` bytes and its count is not needed.
            self._reader._context.skip_decoded(self.read, n)
            return
        while n > 0:
            if not self._pending:
                # Whole stored blocks are skipped without reading them.
                block = (
                    self._table.blocks[self._next]
                    if (self._next < len(self._table.blocks))
                    else None
                )
                if block is not None and block.decoded <= n:
                    self._next += 1
                    self.position += block.decoded
                    n -= block.decoded
                    continue
            n -= len(self.read(n))


class _MemberStream(io.RawIOBase):
    """One member: ``size`` bytes of its folder's output, from where it starts."""

    # Set before ``__init__`` runs, so ``close()`` works on any instance.
    _folder: _FolderStream | None = None

    def __init__(self, reader: CabReader, folder: _FolderStream, size: int) -> None:
        self._reader = reader
        self._folder = folder
        self._left = size

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # Full-count (ADR 0014): archivey takes a short read from its own stream as
        # the member's end, and a folder read stops at the end of each data block (at
        # most 32 KiB) or LZX frame, so read on until the buffer is full or the member
        # ends.
        with memoryview(b) as outer, outer.cast("B") as view:
            n = 0
            while n < len(view) and self._left > 0 and self._folder is not None:
                try:
                    data = self._folder.read(min(len(view) - n, self._left))
                except BaseException:
                    # The caller gets none of this call's bytes: the next read starts
                    # with them again.
                    self._folder.unread(bytes(view[:n]))
                    self._left += n
                    raise
                if not data:
                    break
                view[n : n + len(data)] = data
                n += len(data)
                self._left -= len(data)
            return n

    @override
    def close(self) -> None:
        folder, self._folder = self._folder, None
        if folder is not None and not folder.failed:
            # The next member of the folder goes on from here.
            self._reader._park(folder)
        elif folder is not None:
            folder.release()
        super().close()


class CabHandler(IndexedFormatHandler):
    """Microsoft cabinets: ``.cab``."""

    format = ArchiveFormat.CAB
    extensions = (".cab",)
    magic = (Magic(0, MAGIC),)
    uses_encoding = True
    non_seekable_reason = "its file table points at folders anywhere in the file"

    @override
    def open(self, source: ReaderSource, context: ReaderContext) -> CabReader:
        return CabReader(source, context)
