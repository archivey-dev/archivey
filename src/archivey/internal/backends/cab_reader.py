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
are reported (:meth:`CabReader._report_trailing_data`), unless they belong to a program
the cabinet is stored in. A cabinet inside an installer is found by
:func:`validate_stub_hit`, as detection's scan finds it.

A set (``makecab`` splitting its output over several ``.cab`` files) reaches this reader
as its cabinets back to back (``internal/volumes.py`` finds them). Each is a whole
cabinet with a file table of its own. The last folder of one can go on as the first
folder of the next, with a data block split between them, and the files that cross the
border are in both tables. :meth:`CabReader._join` makes one folder of the two, and
``_records`` lists such a file once. The handbook page is ``dev-docs/formats/cab.md``.
"""

from __future__ import annotations

import io
import itertools
import struct
import threading
import typing
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import suppress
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
from archivey.internal.sfx import (
    HitOutcome,
    PeekSource,
    ScanNeedle,
    ShortPeek,
    file_offset,
    gaps_after_program,
    rebased_source,
    scan_miss_error,
    scan_reader_source,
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

# CFFILE.iFolder values of a file that crosses into another cabinet of the set: from the
# previous one, into the next one, or both. The first and the last are in the cabinet's
# first folder, the second is in its last.
_FROM_PREV = 0xFFFD
_TO_NEXT = 0xFFFE
_FROM_PREV_TO_NEXT = 0xFFFF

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


class _Cabinet(NamedTuple):
    """One cabinet's header. Offsets are the source's."""

    start: int
    end: int
    """Where the header says the cabinet ends (``cbCabinet``)."""
    signature: tuple[int, int] | None
    """Where the header puts an Authenticode signature, start and end."""
    files_at: int
    file_count: int
    flags: int
    set_id: int
    index: int
    """Its place in the set, from 0."""
    previous: str
    """The file name the header gives for the cabinet before it, or ``""``."""
    next: str
    folders: tuple[_Folder, ...]
    """Its own folder records."""


class _Part(NamedTuple):
    """The data blocks one cabinet holds of a folder."""

    start: int
    """Where its first CFDATA block starts."""
    blocks: int
    reserve: int
    """The size of the reserve area after each block's header."""


class _Folder(NamedTuple):
    parts: tuple[_Part, ...]
    """One, or one for each cabinet a folder of a set runs through."""
    method: int
    """``_STORED``, ``_MSZIP``, ``_QUANTUM`` or ``_LZX``, or a value no writer uses."""
    window_bits: int
    """The LZX window size as a power of two; ignored for the other methods."""
    before: str | None = None
    """The cabinet the folder starts in, when it is not here."""
    after: str | None = None
    """The cabinet the folder goes on in, when it is not here."""


class _Piece(NamedTuple):
    """The stored bytes one cabinet holds of a block split between cabinets."""

    payload: int
    stored: int
    checksum: int
    reserve: int


class _Block(NamedTuple):
    payload: int
    """Where its stored bytes start."""
    stored: int
    """How many bytes it stores."""
    decoded: int
    """How many bytes of folder output it decodes to."""
    checksum: int
    """The ``CFDATA`` checksum, 0 when the writer left it out."""
    reserve: int
    """The size of the reserve area before its stored bytes."""
    split: tuple[_Piece, ...] = ()
    """The pieces before these bytes, each at the end of an earlier cabinet."""


# ``_A_EXEC`` and ``_A_NAME_IS_UTF``: bits a cabinet gives its own meaning, which in a
# Windows attribute mask are FILE_ATTRIBUTE_DEVICE and FILE_ATTRIBUTE_NORMAL.
_CAB_ONLY_ATTRIBUTES = 0x40 | 0x80

# What one block costs in a kept block table, as ``max_metadata_bytes`` weighs it: about
# 128 bytes measured for empty blocks, more once offsets and checksums outgrow the small
# ints Python shares. A 4 GiB cabinet of full blocks keeps about 32 MiB.
_BLOCK_WEIGHT = 256
# What a folder or file record of a set weighs. One cabinet has at most 65 535 of each;
# a set's are bounded by this alone.
_RECORD_WEIGHT = 256


class _BlockTable(NamedTuple):
    blocks: tuple[_Block, ...]
    output: tuple[int, ...]
    """Where each block's output starts in the folder's output, and, last, the total."""
    complete: bool
    """``False`` when the table stops before the folder's last block header: the
    cabinet ends there, the folder goes on in a cabinet that is not here, or that
    header is refused (``refused``)."""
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
    """An index into ``CabReader._folders``."""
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
    """One open cabinet, or a set of them read as one."""

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._source = source
        self._context = context
        self._max_meta = context.config.listing_limits.max_metadata_bytes
        self._version = ""
        self._cabinets = self._read_cabinets()
        # Which folder of ``_folders`` each cabinet's own folders are.
        self._folder_of: list[tuple[int, ...]] = []
        self._folders = self._join()
        self._solid = any(f.method != _STORED for f in self._folders)
        self._lock = threading.Lock()
        self._tables: dict[int, _BlockTable] = {}
        # What the kept tables weigh, against ``max_metadata_bytes``: folders may all
        # name the same run of block headers, so they are not bounded by the file.
        self._table_bytes = 0
        # The folder decoder a member stream left behind, to go on from.
        self._parked: _FolderStream | None = None
        # Where each folder's files end, when the whole file table was read
        # (``_check_file_layout``). ``None`` when the table ends early or holds a bad
        # record: the members before it then read unchecked.
        self._extents: dict[int, int] | None = None
        self._check_file_layout()
        self._report_trailing_data()

    # ── Header ───────────────────────────────────────────────────────────────────────

    def _read(self, pos: int, length: int, what: str) -> bytes:
        try:
            return self._source.read_exact(pos, length)
        except TruncatedError:
            raise TruncatedError(
                f"the cabinet ends inside {what} at offset "
                f"{file_offset(self._source, pos)}"
            ) from None

    def _read_cabinets(self) -> tuple[_Cabinet, ...]:
        """The cabinet at the start of the source, and those of its set after it."""
        cabinets = [self._read_cabinet(0)]
        records = 0
        while cabinets[-1].flags & (_PREV_CABINET | _NEXT_CABINET):
            last = cabinets[-1]
            signature = _signature_after(last, last.end)
            end = last.end if signature is None else signature[1]
            if end <= last.start:
                break  # a wrong size: the search would find this cabinet again
            start = self._source.first_nonzero(end)
            if start is None or self._source.read_at(start, len(MAGIC)) != MAGIC:
                break
            cabinet = self._read_cabinet(start)
            if not last.flags & _NEXT_CABINET and cabinet.set_id != last.set_id:
                break  # data after the set's last cabinet, reported as such
            if cabinet.set_id != last.set_id or cabinet.index <= last.index:
                raise CorruptionError(
                    f"cabinet {len(cabinets) + 1} says it is number "
                    f"{cabinet.index + 1} of set {cabinet.set_id}, after number "
                    f"{last.index + 1} of set {last.set_id}: the files are not one set "
                    "of cabinets in order"
                )
            records += len(cabinet.folders) + cabinet.file_count + 1
            if self._max_meta is not None and records * _RECORD_WEIGHT > self._max_meta:
                raise self._context.metadata_limit_error(
                    f"the cabinets of the set hold more than {records} folder and file "
                    "records"
                )
            cabinets.append(cabinet)
        return tuple(cabinets)

    def _read_cabinet(self, start: int) -> _Cabinet:
        """The header and folder records of the cabinet at ``start``."""
        (
            _magic,
            _reserved1,
            size,
            _reserved2,
            files_at,
            _reserved3,
            minor,
            major,
            folders,
            file_count,
            flags,
            set_id,
            index,
        ) = _HEADER.unpack(self._read(start, _HEADER.size, "the cabinet header"))
        self._version = self._version or f"{major}.{minor}"
        pos = start + _HEADER.size
        folder_reserve = data_reserve = 0
        signature = None
        if flags & _RESERVE_PRESENT:
            header_reserve, folder_reserve, data_reserve = _RESERVE.unpack(
                self._read(pos, _RESERVE.size, "the reserve sizes")
            )
            pos += _RESERVE.size
            if header_reserve == _SIGNATURE.size:
                marker, at, length = _SIGNATURE.unpack(
                    self._read(pos, _SIGNATURE.size, "the reserve area")
                )
                if marker == _SIGNATURE_MARKER:
                    signature = (start + at, start + at + length)
            pos += header_reserve
        names = _Cursor(self, pos)
        previous = following = ""
        if flags & _PREV_CABINET:
            previous = self._read_set_name(names)
        if flags & _NEXT_CABINET:
            following = self._read_set_name(names)
        return _Cabinet(
            start,
            start + size,
            signature,
            start + files_at,
            file_count,
            flags,
            set_id,
            index,
            previous,
            following,
            self._read_folders(
                start, names.offset, folders, folder_reserve, data_reserve
            ),
        )

    def _read_set_name(self, cursor: _Cursor) -> str:
        """The file name of a cabinet's neighbour in the set, for messages; the disk
        label after it is passed over."""
        name = cursor.read_name(empty=True)
        cursor.read_name(empty=True)
        return self._context.decode_name(name) or "(no name)"

    def _join(self) -> tuple[_Folder, ...]:
        """The folders of all the cabinets, a folder that goes on in the next cabinet
        made one with that cabinet's first."""
        cabinets = self._cabinets
        if len(cabinets) == 1 and not cabinets[0].flags & (
            _PREV_CABINET | _NEXT_CABINET
        ):
            self._folder_of = [tuple(range(len(cabinets[0].folders)))]
            return cabinets[0].folders
        folders: list[_Folder] = []
        # Each one's parts, put together at the end: a folder may run through every
        # cabinet of the set.
        parts: list[list[_Part]] = []
        crossed_out = False
        for number, cabinet in enumerate(cabinets):
            crosses_in, crosses_out = self._crossings(cabinet)
            own = list(cabinet.folders)
            last = cabinets[number - 1] if number else None
            follows = last is not None and cabinet.index == last.index + 1
            first = len(folders)
            if own and follows and folders and (crossed_out or crosses_in):
                left, right = folders[-1], own.pop(0)
                if left.method != right.method or (
                    left.method == _LZX and left.window_bits != right.window_bits
                ):
                    raise CorruptionError(
                        f"the last folder of cabinet {number} goes on in cabinet "
                        f"{number + 1}, whose first folder has another compression"
                    )
                parts[-1] += right.parts
                first -= 1
            else:
                if crossed_out and last is not None:
                    folders[-1] = folders[-1]._replace(after=last.next)
                if own and crosses_in:
                    own[0] = own[0]._replace(before=cabinet.previous)
            folders += own
            parts += [list(folder.parts) for folder in own]
            self._folder_of.append(tuple(range(first, first + len(cabinet.folders))))
            crossed_out = crosses_out and bool(cabinet.folders)
        if crossed_out:
            folders[-1] = folders[-1]._replace(after=cabinets[-1].next)
        return tuple(
            folder._replace(parts=tuple(own))
            for folder, own in zip(folders, parts, strict=True)
        )

    def _crossings(self, cabinet: _Cabinet) -> tuple[bool, bool]:
        """Whether a file of ``cabinet``'s table comes from the cabinet before, and
        whether one goes on in the next, up to the first damaged record."""
        table = _Cursor(self, cabinet.files_at)
        crosses_in = crosses_out = False
        try:
            for _ in range(cabinet.file_count):
                folder = _FILE.unpack(table.read(_FILE.size, "a file record"))[2]
                table.read_name()
                crosses_in |= folder in (_FROM_PREV, _FROM_PREV_TO_NEXT)
                crosses_out |= folder in (_TO_NEXT, _FROM_PREV_TO_NEXT)
        except (TruncatedError, CorruptionError):
            pass  # the listing raises it at this record
        return (
            crosses_in and bool(cabinet.flags & _PREV_CABINET),
            crosses_out and bool(cabinet.flags & _NEXT_CABINET),
        )

    def _missing(self) -> str | None:
        """What to say about the cabinets of the set that are not here, or ``None``."""
        cabinets = self._cabinets
        absent = []
        if cabinets[0].flags & _PREV_CABINET:
            absent.append(cabinets[0].previous)
        for before, after in itertools.pairwise(cabinets):
            if after.index != before.index + 1:
                absent.append(before.next)
        if cabinets[-1].flags & _NEXT_CABINET:
            absent.append(cabinets[-1].next)
        if not absent:
            return None
        names = " and ".join(quoted(name) for name in absent)
        return (
            f"the cabinet is one of a set, and {names} of that set is not here: put "
            "every cabinet of the set in one folder, under the names they were made "
            "with, or pass them all as a list, in order"
        )

    def _report_trailing_data(self) -> None:
        """Report a non-zero byte after the end of a cabinet, except in the span the
        header gives for a signature after it. What follows a cabinet that is not the
        last, up to the next one, is only zeros and such a signature, so only the bytes
        before the signature are left to check there. What belongs to the program the
        cabinet is stored in is not reported either.

        The end is the one the header declares (``cbCabinet``). For the last cabinet the
        only other use of that field is the search for a cabinet after it, which stops
        at bytes that are not a cabinet header. So the field is checked where it would
        give a wrong answer: when it is past the end of the file, and would hide what is
        appended, or when a non-zero byte follows it, which may be the cabinet's own.
        The end is then where the last folder's data blocks end, whose headers are read
        only here.
        """
        found = None
        end = 0
        for cabinet in self._cabinets[:-1]:
            end = cabinet.end
            signature = _signature_after(cabinet, end)
            if signature is not None:
                found = self._first_between(end, end, signature[0])
            if found is not None:
                break
        if found is None:
            last = self._cabinets[-1]
            end = last.end
            if self._past_the_file(end):
                end = self._data_end()
            found = self._first_after(last, end)
            if found is not None and end == last.end:
                data_end = self._data_end()
                if data_end > end:
                    end = data_end
                    found = self._first_after(last, end)
        if found is None:
            return
        self._context.report(
            DiagnosticCode.ARCHIVE_TRAILING_DATA,
            f"The cabinet ends at byte {file_offset(self._source, end)}, and a non-zero "
            f"byte at {file_offset(self._source, found)} belongs to nothing it names "
            "(this file may hold something appended to the cabinet)",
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
        """Where the data blocks of the last cabinet's folder that starts last end, or
        its file table when no folder has any. Only a folder that holds files counts: a
        read of them finds blocks that run off the file, and nothing would find
        another's."""
        cabinet = self._cabinets[-1]
        folders = zip(cabinet.folders, self._folder_of[-1], strict=True)
        parts = [
            folder.parts[0]
            for folder, index in folders
            if folder.parts[0].blocks
            and (self._extents is None or index in self._extents)
        ]
        if not parts:
            return self._table_end(cabinet)
        part = max(parts, key=lambda part: part.start)
        # Not ``_block_table``, which keeps what it reads and raises at a limit: this is
        # a check on the way to a report.
        pos = part.start
        for _ in range(part.blocks):
            header = pos + _DATA.size + part.reserve
            try:
                raw = self._read(pos, _DATA.size, "a data block header")
            except TruncatedError:
                return header  # the file is cut here: nothing follows it
            _checksum, stored, decoded = _DATA.unpack(raw)
            if stored > _INPUT_MAX or decoded > _BLOCK_MAX:
                break  # damage, which a read that gets here raises
            pos = header + stored
        return pos

    def _table_end(self, cabinet: _Cabinet) -> int:
        table = _Cursor(self, cabinet.files_at)
        with suppress(TruncatedError, CorruptionError):
            for _ in range(cabinet.file_count):
                table.read(_FILE.size, "a file record")
                table.read_name()
        return table.offset

    def _first_after(self, cabinet: _Cabinet, end: int) -> int | None:
        """The first non-zero byte after ``end`` that is not in ``cabinet``'s
        signature."""
        signature = _signature_after(cabinet, end)
        if signature is None:
            return self._first_between(end, end, None)
        found = self._first_between(end, end, signature[0])
        if found is None:
            found = self._first_between(end, signature[1], None)
        return found

    def _first_between(self, end: int, start: int, stop: int | None) -> int | None:
        """The first non-zero byte from ``start`` to ``stop``, for a cabinet that ends
        at ``end``, not counting the program the cabinet is stored in."""
        found = self._first_nonzero(start, stop)
        if found is None:
            return None
        gaps = gaps_after_program(self._source, end, found)
        if gaps is None:
            return found
        for gap_start, gap_end in gaps:
            found = self._first_nonzero(
                max(start, gap_start), gap_end if stop is None else min(stop, gap_end)
            )
            if found is not None:
                return found
        return None

    def _first_nonzero(self, start: int, stop: int | None) -> int | None:
        length = DEFAULT_TRAILING_SCAN
        if stop is not None:
            length = min(length, stop - start)
        return self._source.first_nonzero(start, length) if length > 0 else None

    def _read_folders(
        self, cabinet: int, pos: int, count: int, reserve: int, data_reserve: int
    ) -> tuple[_Folder, ...]:
        record = _FOLDER.size + reserve
        raw = self._read(pos, count * record, "the folder records")
        folders = []
        for index in range(count):
            start, blocks, kind = _FOLDER.unpack_from(raw, index * record)
            part = _Part(cabinet + start, blocks, data_reserve)
            folders.append(_Folder((part,), kind & 0x0F, (kind >> 8) & 0x1F))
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
        ranges: dict[int, list[tuple[int, int]]] = {}
        complete = True
        try:
            for record in self._table_records():
                if record.size:
                    ranges.setdefault(record.folder, []).append(
                        (record.offset, record.size)
                    )
        except (TruncatedError, CorruptionError):
            complete = False  # the listing raises it at this record
        extents: dict[int, int] = {}
        for folder, spans in ranges.items():
            spans.sort()
            # The files before these are in a cabinet that is not here.
            end = 0 if self._folders[folder].before is None else spans[0][0]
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
        block decodes at most twice. An entry whose stored name an earlier one has,
        byte for byte, reports ``MEMBER_NAME_DUPLICATE_UNEXPECTED``: a cabinet has no
        way to update a file, so a repeated name means nothing the format defines.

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
            records.extend(self._table_records())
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
        missing = self._missing()
        if missing is not None:
            raise TruncatedError(missing)

    def _table_records(self) -> Iterator[_Record]:
        """The records of the file tables, one cabinet's after another, a file that
        crosses from one into the next once; then the error of the first damaged
        record."""
        # The files of the cabinet before that go on in this one.
        crossing: set[tuple[int, int, bytes]] = set()
        for cabinet, folder_of in zip(self._cabinets, self._folder_of, strict=True):
            table = _Cursor(self, cabinet.files_at)
            listed, crossing = crossing, set()
            for _ in range(cabinet.file_count):
                size, offset, folder, date, time, attribs = _FILE.unpack(
                    table.read(_FILE.size, "a file record")
                )
                raw = table.read_name()
                from_prev = folder in (_FROM_PREV, _FROM_PREV_TO_NEXT)
                to_next = folder in (_TO_NEXT, _FROM_PREV_TO_NEXT)
                if (from_prev and not cabinet.flags & _PREV_CABINET) or (
                    to_next and not cabinet.flags & _NEXT_CABINET
                ):
                    raise CorruptionError(
                        f"file {quoted(self._slashed(raw))} continues into another "
                        "cabinet, but this cabinet is not part of a set that has one"
                    )
                if from_prev:
                    folder = 0
                elif to_next:
                    folder = max(len(folder_of) - 1, 0)
                if folder >= len(folder_of):
                    raise CorruptionError(
                        f"file {quoted(self._slashed(raw))} is in folder {folder}; the "
                        f"cabinet has {len(folder_of)}"
                    )
                key = (size, offset, raw)
                if to_next:
                    crossing.add(key)
                if from_prev and key in listed:
                    continue
                yield _Record(
                    size, offset, folder_of[folder], date << 16 | time, attribs, raw
                )

    def _slashed(self, raw: bytes) -> str:
        return self._context.decode_name(raw).replace("\\", "/")

    def _repeated_names(self, records: list[_Record]) -> tuple[set[int], set[int]]:
        """The table positions of the records whose stored name an earlier record has,
        byte for byte, and of those whose name, normalized as the listing presents it,
        a later record has (the superseded ones).

        The first set is narrower because a writer can list one file under two
        spellings (``.\\a`` and ``.\\.\\a``: Microsoft's Visual C++ 2010 installer).
        """
        context = self._context
        last: dict[str, int] = {}
        stored: set[bytes] = set()
        repeated: set[int] = set()
        superseded: set[int] = set()
        for index, record in enumerate(records):
            if record.raw in stored:
                repeated.add(index)
            stored.add(record.raw)
            name = context.normalize_name(self._slashed(record.raw), MemberType.FILE)
            earlier = last.get(name)
            if earlier is not None:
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
            and self._folders[record.folder].before is None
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
                "so the format gives this no meaning: archivey takes the file listed "
                "later as the current one.",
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
        pos = 0
        blocks: list[_Block] = []
        output = [0]
        size = self._source.size
        complete = folder.after is None
        refused: str | None = None
        first_unchecked: int | None = None
        max_meta = self._max_meta
        # Headers read, and the pieces read of a block split between cabinets, with the
        # bytes they store: a block may be split over every cabinet of the set.
        read = 0
        split: list[_Piece] = []
        split_stored = 0
        for part, last_part, number in _headers_of(folder):
            if not number:
                pos = part.start
            header = _DATA.size + part.reserve
            read += 1
            if max_meta is not None and (
                self._table_bytes + read * _BLOCK_WEIGHT > max_meta
            ):
                raise self._table_limit(index, read)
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
            total = stored + split_stored
            if total > _INPUT_MAX or decoded > _BLOCK_MAX:
                refused = (
                    f"data block {len(blocks)} of folder {index} stores {total} bytes "
                    f"for {decoded}; a block holds at most {_INPUT_MAX} for "
                    f"{_BLOCK_MAX}"
                )
            elif not decoded and number == part.blocks - 1 and not last_part:
                # The next cabinet's first block of the folder holds the rest, and
                # what the whole decodes to.
                split.append(_Piece(pos + header, stored, checksum, part.reserve))
                split_stored = total
                continue
            elif not decoded and number == part.blocks - 1 and folder.after is not None:
                break
            elif not decoded:
                refused = (
                    f"data block {len(blocks)} of folder {index} has no output: a block "
                    "split across cabinets, with no cabinet after it that has the rest"
                )
            if refused is not None:
                complete = False
                break
            if first_unchecked is None and not (
                checksum and all(piece.checksum for piece in split)
            ):
                first_unchecked = len(blocks)
            blocks.append(
                _Block(
                    pos + header, stored, decoded, checksum, part.reserve, tuple(split)
                )
            )
            split, split_stored = [], 0
            output.append(output[-1] + decoded)
            pos += header + stored
        table = _BlockTable(
            tuple(blocks), tuple(output), complete, first_unchecked, refused
        )
        with self._lock:
            kept = self._tables.get(index)
            if kept is not None:  # another thread read it meanwhile
                return kept
            self._table_bytes += read * _BLOCK_WEIGHT
            if max_meta is not None and self._table_bytes > max_meta:
                self._table_bytes -= read * _BLOCK_WEIGHT
                raise self._table_limit(index, read)
            self._tables[index] = table
        return table

    def _table_limit(self, index: int, block: int) -> ResourceLimitError:
        assert self._max_meta is not None
        return self._context.metadata_limit_error(
            f"the block tables kept weigh {self._table_bytes} bytes, and folder "
            f"{index}'s passes the limit at block {block} of "
            f"{sum(part.blocks for part in self._folders[index].parts)}"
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
        if folder.before is not None:
            raise TruncatedError(
                f"the folder of {quoted(member.name)} starts in the cabinet "
                f"{quoted(folder.before)} of the set, which is not here"
            )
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


def _signature_after(cabinet: _Cabinet, end: int) -> tuple[int, int] | None:
    """``cabinet``'s signature, when it is at or after ``end``, where the cabinet
    ends."""
    signature = cabinet.signature
    return signature if signature is not None and signature[0] >= end else None


def _headers_of(folder: _Folder) -> Iterator[tuple[_Part, bool, int]]:
    """Each block header of ``folder``: its part, whether that is the last part, and
    its place in the part."""
    for part in folder.parts:
        for number in range(part.blocks):
            yield part, part is folder.parts[-1], number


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

    @property
    def offset(self) -> int:
        """Where the next byte is in the source."""
        return self._pos - (len(self._buf) - self._at)

    def _fill(self, need: int) -> None:
        source = self._reader._source
        while len(self._buf) - self._at < need:
            chunk = source.read_at(self._pos, _TABLE_CHUNK)
            if not chunk:
                return
            self._buf = self._buf[self._at :] + chunk
            self._at = 0
            self._pos += len(chunk)

    def read(self, n: int, what: str) -> bytes:
        self._fill(n)
        data = self._buf[self._at : self._at + n]
        if len(data) < n:
            raise TruncatedError(f"the cabinet ends inside {what}")
        self._at += n
        return data

    def read_name(self, *, empty: bool = False) -> bytes:
        self._fill(_NAME_MAX)
        end = self._buf.find(b"\0", self._at, self._at + _NAME_MAX)
        if end < 0:
            if len(self._buf) - self._at < _NAME_MAX:
                raise TruncatedError("the cabinet ends inside a file name")
            raise CorruptionError(
                f"a file name runs past {_NAME_MAX - 1} bytes with no end"
            )
        if end == self._at and not empty:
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
        last = _Piece(block.payload, block.stored, block.checksum, block.reserve)
        # Only the last piece of a split block says what the block decodes to.
        data = b"".join(self._piece(number, piece, 0) for piece in block.split)
        return data + self._piece(number, last, block.decoded)

    def _piece(self, number: int, piece: _Piece, decoded: int) -> bytes:
        # The reserve area lies between the block's header and its stored bytes.
        extra = piece.reserve
        data = self._reader._read(
            piece.payload - extra, extra + piece.stored, "a data block"
        )
        reserve = b""
        if extra:
            reserve, data = data[:extra], data[extra:]
        if piece.checksum and piece.checksum != _block_checksum(data, decoded, reserve):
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

    def _ended(self) -> ArchiveyError:
        """The error of a read past the last block of the table."""
        if self._table.refused is not None:
            return CorruptionError(self._table.refused)
        if self._table.complete:
            message = f"folder {self.index} ends after {self.position} bytes"
        elif self._folder.after is not None:
            message = (
                f"folder {self.index} goes on in the cabinet "
                f"{quoted(self._folder.after)} of the set, which is not here"
            )
        else:
            message = f"the cabinet ends inside folder {self.index}"
        return TruncatedError(message)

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
            if left <= 0 and (
                table.complete
                or table.refused is not None
                or self._lzx_input >= len(table.blocks)
            ):
                raise self._ended()
            frame = min(FRAME_SIZE, left) if table.complete else FRAME_SIZE
            try:
                return self._lzx_frame(frame)
            except TruncatedError:
                if table.complete:
                    raise
                # The input ran out where the block table stops.
                raise self._ended() from None
        number = self._next
        if number >= len(table.blocks):
            raise self._ended()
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


# ── Cabinets inside a program ──────────────────────────────────────────────────────

# An installer keeps its cabinet as a resource of the program (IExpress), at the end of
# the resource section (Microsoft's own update packages) or after the program (WiX).
_SFX_NEEDLES = (ScanNeedle(MAGIC, 0),)


def validate_stub_hit(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """Whether a cabinet starts at the candidate: its header is version 1.3 and names
    at least one folder and one file, and the first record of each fits in the size the
    header gives, the file's with a name and a folder the cabinet has.

    No checksum covers these fields, and a program that unpacks cabinets can hold the
    signature in its code. A cabinet the source ends inside, after the name of its first
    file, is ``VALID`` too: the members before the cut read. One cut before that gives
    too little to tell.
    """
    source = PeekSource(peek_more, remaining)
    try:
        header = _HEADER.unpack(source.read_exact(0, _HEADER.size))
        _, _, size, _, files_at, _, minor, major, folders, files, flags, _, _ = header
        if (major, minor) != (1, 3) or not folders or not files:
            return HitOutcome.NOT_THIS_FORMAT
        folders_end = _HEADER.size + folders * _FOLDER.size
        if files_at < folders_end or files_at + _FILE.size + 2 > size:
            return HitOutcome.NOT_THIS_FORMAT
        # The folder records follow what the flags add to the header, which only a set
        # or a reserve area does: then the first record's place takes a full parse.
        if not flags & (_PREV_CABINET | _NEXT_CABINET | _RESERVE_PRESENT):
            data_at, _, _ = _FOLDER.unpack(source.read_exact(_HEADER.size, 8))
            if not folders_end <= data_at <= size:
                return HitOutcome.NOT_THIS_FORMAT
        record = source.read_exact(files_at, _FILE.size)
        _, _, folder, _, _, _ = _FILE.unpack(record)
        if folder >= folders and folder < _FROM_PREV:
            return HitOutcome.NOT_THIS_FORMAT
        name = source.read_at(files_at + _FILE.size, _NAME_MAX)
        if name.startswith(b"\0") or b"\0" not in name:
            return HitOutcome.NOT_THIS_FORMAT
    except (ShortPeek, TruncatedError):
        return HitOutcome.NOT_THIS_FORMAT
    return HitOutcome.VALID


def _payload(source: ReaderSource) -> ReaderSource:
    """``source`` from its cabinet: byte 0, or inside a program, found as detection
    finds it (the same needle, validator and window), so a forced ``format=`` reads the
    cabinet detection would. When there is none and the file starts with ``MSCF``, byte
    0 it is: a cabinet whose reserved field is not zero, which detection does not take."""
    head = source.read_at(0, len(MAGIC))
    if MAGIC.startswith(head):  # or a file cut inside the signature
        return source
    scan = scan_reader_source(source, _SFX_NEEDLES, validate_stub_hit)
    if scan.hit is None:
        if head.startswith(MAGIC[:4]):
            return source
        raise scan_miss_error("a CAB", scan)
    return rebased_source(source, scan.hit.candidate_origin)


class CabHandler(IndexedFormatHandler):
    """Microsoft cabinets: ``.cab``, and one inside an installer."""

    format = ArchiveFormat.CAB
    extensions = (".cab",)
    magic = (Magic(0, MAGIC),)
    uses_encoding = True
    non_seekable_reason = "its file table points at folders anywhere in the file"

    @override
    def open(self, source: ReaderSource, context: ReaderContext) -> CabReader:
        return CabReader(_payload(source), context)
