"""An ARJ reader (``.arj``), written against ``archivey.formats``.

An ARJ archive is a run of headers, each the bytes ``60 EA``, a 2-byte size, a *basic
header* of that size, its CRC-32, and *extended headers* (a 2-byte size, the bytes,
their CRC-32), ended by a size of 0. The first is the main header, for the archive; each
one after it is a member, its compressed bytes right after its headers. A basic header
of size 0 ends the archive. There is no index: the listing reads each header and seeks
past the member's data to the next one.

A basic header starts with a fixed part whose first byte is its own size (30 bytes in
ARJ 1, 34 with the position a split member starts at, 46 with the access and creation
times of ARJ 2.62 and later), then the name and a comment, each ended by a NUL. It holds
the host OS, flags, method, file type, a DOS time (a Unix time when the host is Unix),
the sizes, the CRC-32 of the data and the file mode.

File types: 0 binary and 1 text are files, 3 a directory, 4 a volume label and 5 a
chapter label (listed as ``OTHER``), and 6 a Unix special file, which ARJ for Unix
writes with a ``U`` extended header naming what it is: a symlink and its target, a
hard link and the earlier member it names, a FIFO or a device.

The methods are 0 (stored), 1 to 3 (LHA's static-Huffman stream with a 26 624-byte
dictionary, :mod:`~archivey.internal.streams.codecs.lzh_decoder`) and 4 (a plain LZ77,
:mod:`~archivey.internal.streams.codecs.arj_fast_decoder`). Garbled (password-protected)
members are read with ``password=``: the original garble XORs each stored byte with the
password, so only the member's CRC-32 tells a wrong one. ARJ's later GOST cipher is
listed and refused when read. The handbook page is ``dev-docs/formats/arj.md``.

A volume set (``.arj``, ``.a01`` …) reaches this reader as its volumes back to back
(``internal/volumes.py`` finds them). Each volume is a whole archive: a main header,
whose flag says another volume follows, members and an end header. The listing goes on
from one volume's end header to the next one's main header. A member that did not fit is
split into parts, one per volume, each with a header of its own and compressed and
checksummed on its own (:class:`_SplitStream`).

This module uses public archivey names only, as a format outside archivey would: it
leaves core with LHA's decoders in the legacy-formats package
(``openspec/changes/plugin-platform``). The stub scan's names from ``internal.sfx`` are
the exception, until core runs the scan from the format's entry.
"""

from __future__ import annotations

import contextlib
import io
import re
import struct
import typing
import zlib
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, BinaryIO, Literal, NamedTuple, Protocol, cast

from archivey.cost import ListingCost
from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    MemberHeaderDamageContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberDigest,
    MemberRecord,
    NeedsPassword,
    PasswordConfirmVerdict,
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
    rebased_source,
    scan_miss_error,
    scan_reader_source,
)
from archivey.internal.streams.codecs.lzh_decoder import LzhReads, decompressor
from archivey.speedups import LzhFactory
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveMember,
    ArjExtra,
    CompressionAlgorithm,
    CompressionMethod,
    CreateSystem,
    HashAlgorithm,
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

# The member fields a stored time sets.
_TimeField = Literal["modified", "accessed", "created"]

_MAGIC = b"\x60\xea"
# unarj's HEADERSIZE_MAX: no writer makes a longer basic header.
_HEADER_MAX = 2600
_FIXED_MIN = 30
_FIXED_EXT_POS = 34
_FIXED_TIMES = 46
_FIXED = struct.Struct("<BBBBBBBBIIIIHHBB")

_FLAG_GARBLED = 0x01
# The member goes on in the next volume; in a main header, another volume follows.
_FLAG_VOLUME = 0x04
_FLAG_EXTFILE = 0x08  # the member started in the previous volume
# The names ``arj`` gives the volumes of a set, as a main header has them.
_VOLUME_EXT_RE = re.compile(rb"\.(arj|a(?!00)[0-9]{2}|[1-9][0-9]{2})\Z", re.IGNORECASE)
# In the main header: the archive carries an ARJ-SECURITY envelope (a signature
# made by a registered ARJ) right after its end header. The main header's size field
# holds where the envelope starts and its mode field the envelope's length.
_FLAG_SECURED = 0x40

_TYPE_TEXT = 1
_TYPE_MAIN = 2
_TYPE_DIRECTORY = 3
_TYPE_UNIX_SPECIAL = 6
_FILE_TYPES = frozenset({0, _TYPE_TEXT})

_METHOD_STORED = 0
_METHODS_LZH = frozenset({1, 2, 3})
_METHOD_FAST = 4

_OS_UNIX = 2
_OS_NEXT = 8
# The hosts whose times are Unix times, as ARJ for Unix writes them.
_UNIX_TIME_HOSTS = frozenset({_OS_UNIX, _OS_NEXT})
# Hosts that write paths with backslashes: MS-DOS, OS/2, Windows 95, Win32.
_BACKSLASH_HOSTS = frozenset({0, 5, 10, 11})
_CREATE_SYSTEMS = {
    0: CreateSystem.FAT,  # MS-DOS
    2: CreateSystem.UNIX,
    3: CreateSystem.AMIGA,
    4: CreateSystem.MACINTOSH,
    5: CreateSystem.OS2_HPFS,
    7: CreateSystem.ATARI_ST,
    8: CreateSystem.UNIX,  # NeXT
    9: CreateSystem.OPENVMS,
    10: CreateSystem.VFAT,  # Windows 95
    11: CreateSystem.WINDOWS_NTFS,  # Win32
}

# The ``U`` extended header of a Unix special file: a byte with the kind in its top
# three bits and the data's length in the low five, 31 meaning a 2-byte length follows.
_UX_TAG = ord("U")
_UX_FIFO = 0
_UX_HARDLINK = 1
_UX_SYMLINK = 2
_UX_CHAR = 3
_UX_BLOCK = 4
_UX_LONG = 0x1F
# The shared ``extra["special_file_type"]`` names; any other kind is "unknown".
_UX_SPECIAL_NAMES = {
    _UX_FIFO: "fifo",
    _UX_CHAR: "char_device",
    _UX_BLOCK: "block_device",
}

_DATA_CHUNK = 1 << 16
_TAIL_SCAN = 1 << 16
# ARJ pads nothing after the end header; DOS tools may add an end-of-file byte.
_PADDING = b"\0\x1a"


class _Location(NamedTuple):
    offset: int
    """Where the member's stored bytes start."""
    stored: int
    method: int
    crc: int
    flags: int
    modifier: int
    """The garble's password modifier, the header's byte 7."""
    size: int
    """The size of the decoded bytes these stored ones hold."""
    more: tuple[_Location, ...] = ()
    """The parts of a split member after this one, in later volumes."""
    missing: bool = False
    """A part of the member is not in these volumes."""
    damaged_header: tuple[int | None, int] | None = None
    """Where this part's header is when that header failed its own check and the walk
    went on past it: the volume's 0-based position (``None`` for an archive in one
    file) and the offset in that file. ``None`` for a header that checked."""


class _Split:
    """A member split across volumes, while the listing gathers its parts."""

    __slots__ = ("cut_before", "first", "parts", "size", "stored")

    def __init__(self, first: _Header) -> None:
        self.first = first
        self.parts: list[_Location] = []
        self.size = 0
        self.stored = 0
        # Its first part found here says it started in an earlier volume.
        self.cut_before = bool(first.flags & _FLAG_EXTFILE)
        self.add(first)

    def add(self, header: _Header) -> None:
        self.parts.append(_location(header))
        self.size += header.size
        self.stored += header.stored

    def goes_on_in(self, header: _Header) -> bool:
        """Whether ``header``, the first of the next volume, is this member's next
        part. ARJ writes where in the member a part starts, from ARJ 2 on."""
        return (
            bool(header.flags & _FLAG_EXTFILE)
            and header.name == self.first.name
            and (self.cut_before or header.part_start in (None, self.size))
        )


def _volume_number(main: _Header) -> int | None:
    """Where a volume stands in its set, the ``.arj`` being 0, from the name its main
    header has: ``arj`` writes there the name it gave the volume. ``None`` for a name
    that is not a volume's."""
    match = _VOLUME_EXT_RE.search(main.name)
    if match is None:
        return None
    ext = match.group(1).lower()
    return 0 if ext == b"arj" else int(ext.removeprefix(b"a"))


class _Header:
    """One basic header and its extended headers, as stored."""

    __slots__ = (
        "accessed",
        "comment",
        "crc",
        "created",
        "damage",
        "damaged_at",
        "end",
        "file_type",
        "flags",
        "host_os",
        "method",
        "mode",
        "modified",
        "modifier",
        "name",
        "offset",
        "part_start",
        "size",
        "stored",
        "unix_special",
    )

    def __init__(self, offset: int) -> None:
        self.offset = offset
        self.host_os = 0
        self.flags = 0
        self.method = 0
        self.file_type = 0
        self.modified = 0
        self.modifier = 0
        self.accessed = 0
        self.created = 0
        self.stored = 0
        self.size = 0
        self.crc = 0
        self.mode = 0
        self.name = b""
        self.comment = b""
        self.unix_special: tuple[int, bytes] | None = None
        # Where in a split member this part starts, ``None`` before ARJ 2.
        self.part_start: int | None = None
        self.end = 0
        """Where the member's stored bytes start."""
        self.damage: str | None = None
        """Why the header failed its own check (its CRC-32, or an extended header's),
        when the caller keeps such a header; ``None`` for a header that checked."""
        self.damaged_at: tuple[int | None, int] | None = None
        """``_Location.damaged_header``, once the walk went on past its damage."""


def _location(header: _Header) -> _Location:
    return _Location(
        header.end,
        header.stored,
        header.method,
        header.crc,
        header.flags,
        header.modifier,
        header.size,
        damaged_header=header.damaged_at,
    )


class _HeaderSource(Protocol):
    """What reading headers needs of a source: a :class:`ReaderSource`, or the bytes
    the self-extracting scan peeks at a candidate (:class:`~archivey.internal.sfx.PeekSource`)."""

    @property
    def size(self) -> int | None: ...

    def read_at(self, offset: int, n: int) -> bytes: ...

    def read_exact(self, offset: int, n: int) -> bytes: ...


class _Headers:
    """Reads headers, checking each one's CRC-32 as it is read."""

    def __init__(self, source: _HeaderSource, *, probe_cut: bool = True) -> None:
        self._source = source
        # Whether a source of unknown size is asked for a member's last byte. The
        # self-extracting scan's peek does not: a byte past the peek says nothing.
        self._probe_cut = probe_cut

    # ── Headers ──────────────────────────────────────────────────────────────────────

    def _at(self, offset: int) -> int:
        """``offset`` as a file offset, for a message: past a self-extracting stub,
        the source starts at the archive (``sfx.file_offset``)."""
        return file_offset(self._source, offset)

    def _read(self, pos: int, length: int, what: str) -> bytes:
        try:
            return self._source.read_exact(pos, length)
        except TruncatedError:
            raise TruncatedError(
                f"the ARJ archive ends inside {what} at offset {self._at(pos)}"
            ) from None

    def _read_header(
        self, offset: int, *, keep_damaged: bool = False
    ) -> _Header | None:
        """The header at ``offset``, or ``None`` for the end header.

        With ``keep_damaged``, a header that fails only a CRC-32 (its own, or an
        extended header's) is returned with ``damage`` set, and the caller checks
        where its stored size points. Otherwise it is refused."""
        start = self._read(offset, 4, "a header")
        if start[:2] != _MAGIC:
            raise CorruptionError(
                "the ARJ archive has no header at offset "
                f"{self._at(offset)} (expected 60 EA)"
            )
        size = int.from_bytes(start[2:], "little")
        if size == 0:
            return None
        if not _FIXED_MIN <= size <= _HEADER_MAX:
            raise CorruptionError(
                "the ARJ header at offset "
                f"{self._at(offset)} has size {size}; ARJ allows "
                f"{_FIXED_MIN} to {_HEADER_MAX}"
            )
        raw = self._read(offset + 4, size + 4, "a header")
        body = raw[:size]
        header = _Header(offset)
        if zlib.crc32(body) != int.from_bytes(raw[size:], "little"):
            header.damage = f"the ARJ header at offset {self._at(offset)} fails its CRC"
            if not keep_damaged:
                raise CorruptionError(header.damage)
        first = body[0]
        if not _FIXED_MIN <= first <= size:
            raise CorruptionError(
                "the ARJ header at offset "
                f"{self._at(offset)} has a fixed part of {first} bytes "
                f"in {size}"
            )
        (
            _first,
            _version,
            _min_version,
            header.host_os,
            header.flags,
            header.method,
            header.file_type,
            header.modifier,
            header.modified,
            header.stored,
            header.size,
            header.crc,
            _filespec,
            header.mode,
            _host_data,
            _chapter,
        ) = _FIXED.unpack_from(body)
        if first >= _FIXED_EXT_POS:
            header.part_start = int.from_bytes(
                body[_FIXED_MIN:_FIXED_EXT_POS], "little"
            )
        if first >= _FIXED_TIMES:
            header.accessed, header.created = struct.unpack_from(
                "<II", body, _FIXED_EXT_POS
            )
        name, nul, rest = body[first:].partition(b"\0")
        if not nul:
            raise CorruptionError(
                f"the name in the ARJ header at offset {self._at(offset)} has no end"
            )
        header.name = name
        header.comment = rest.partition(b"\0")[0]
        pos = offset + 4 + size + 4
        # Each extended header is read, checked and dropped (only a ``U`` header is
        # kept), so the chain is bounded by its 2-byte lengths and the file's size.
        while True:
            length = int.from_bytes(self._read(pos, 2, "an extended header"), "little")
            pos += 2
            if length == 0:
                break
            ext = self._read(pos, length + 4, "an extended header")
            data = ext[:length]
            if zlib.crc32(data) != int.from_bytes(ext[length:], "little"):
                damage = (
                    "an extended header of the ARJ header at offset "
                    f"{self._at(offset)} fails its CRC"
                )
                if not keep_damaged:
                    raise CorruptionError(damage)
                if header.damage is None:
                    header.damage = damage
                # What it holds may no longer parse. That costs the member its
                # special type, not the listing.
                with contextlib.suppress(CorruptionError):
                    self._apply_extended(header, data)
            else:
                self._apply_extended(header, data)
            pos += length + 4
        header.end = pos
        if header.file_type == _TYPE_MAIN:
            header.stored = 0
        data_end = header.end + header.stored
        source_size = self._source.size
        if source_size is not None:
            cut = data_end > source_size
        else:
            # A source whose size is not known: is the member's last byte there?
            cut = (
                self._probe_cut
                and header.stored > 0
                and not self._source.read_at(data_end - 1, 1)
            )
        if cut:
            if header.damage is not None:
                # The size is the damaged header's: the damage is the likelier cause.
                raise CorruptionError(header.damage)
            raise TruncatedError(
                "the ARJ archive ends inside the data of the member at offset "
                f"{self._at(offset)}"
            )
        return header

    @staticmethod
    def _apply_extended(header: _Header, data: bytes) -> None:
        # A tag, a byte of flags (continued in the next volume), then the data.
        if len(data) < 3 or data[0] != _UX_TAG:
            return
        kind_byte = data[2]
        kind = kind_byte >> 5
        length = kind_byte & _UX_LONG
        body = data[3:]
        if length == _UX_LONG:
            if len(body) < 2:
                raise CorruptionError("an ARJ Unix special header is cut short")
            length = int.from_bytes(body[:2], "little")
            body = body[2:]
        if length > len(body):
            raise CorruptionError("an ARJ Unix special header is cut short")
        header.unix_special = (kind, body[:length])


class ArjReader(_Headers, IndexedReader[_Location]):
    """One open ARJ archive."""

    # The listing walks the headers through the file: there is no index.
    listing_cost = ListingCost.REQUIRES_SCANNING

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        source = _payload(source)
        super().__init__(source)
        # The same source, for the member views the header protocol does not offer.
        self._payload = source
        self._context = context
        # The LZH decompressor class (every method but 0), looked up at the first
        # member that needs it: under NATIVE_DECODERS the first lookup may start a
        # decoder child.
        self._lzh: LzhFactory | None = None
        main = self._read_header(0)
        if main is None or main.file_type != _TYPE_MAIN:
            raise CorruptionError("the ARJ archive has no main header")
        self._main = main
        self._first_member = main.end

    # ── Listing ──────────────────────────────────────────────────────────────────────

    @override
    def iter_members(self) -> Iterator[MemberRecord[_Location]]:
        pos = self._first_member
        # The current volume's main header.
        volume = self._main
        volume_index = volume_start = 0
        split: _Split | None = None
        starts_volume = True
        # A part or a volume the set needs is not here: said after the whole listing,
        # as for a RAR set. A gap between two whole members shows only in the names.
        number = _volume_number(volume)
        missing = bool(number) and bool(volume.flags & _FLAG_VOLUME)
        # The first header that failed its own check, and where the walk went on.
        went_on: tuple[str, int] | None = None
        while True:
            ended = not self._source.read_at(pos, 1)
            header = None if ended else self._read_header(pos, keep_damaged=True)
            if header is None:
                if ended:
                    self._report_no_end()
                    follows = None
                else:
                    follows = self._next_volume(volume, pos + 4)
                if follows is not None:
                    before, number = number, _volume_number(follows)
                    if before is not None and number is not None:
                        missing = missing or number != before + 1
                    volume_index += 1
                    volume_start = self._envelope_end(volume, pos + 4)
                    volume, pos, starts_volume = follows, follows.end, True
                    continue
                if split is not None:
                    yield self._split_record(split, missing=True)
                damage = ""
                if went_on is not None:
                    damage = (
                        f"{went_on[0]}; the listing went on at offset {went_on[1]}, "
                        "where its size points, since a header that checks or the end "
                        "header is there"
                    )
                if missing or split is not None or volume.flags & _FLAG_VOLUME:
                    # Ahead of the damage: the caller can get the volume.
                    raise TruncatedError(
                        f"{damage}{'; also, ' if damage else ''}"
                        "the ARJ archive is one of a set of volumes, and a volume "
                        "before or after the ones read is missing; open it with "
                        "every volume (.arj, .a01, ...) in one folder, or as a list "
                        "in order"
                    )
                if damage:
                    raise CorruptionError(damage)
                return
            if header.damage is not None:
                after = header.end + header.stored
                if not self._confirms(after):
                    raise CorruptionError(header.damage)
                in_set = volume_index > 0 or bool(volume.flags & _FLAG_VOLUME)
                header.damaged_at = (
                    volume_index if in_set else None,
                    # A self-extracting stub can come only before the first volume.
                    pos - volume_start if volume_index else self._at(pos),
                )
                if went_on is None:
                    went_on = (header.damage, self._at(after))
            if split is not None:
                goes_on = starts_volume and split.goes_on_in(header)
                if goes_on:
                    split.add(header)
                    if not header.flags & _FLAG_VOLUME:
                        missing = missing or split.cut_before
                        yield self._split_record(split, missing=split.cut_before)
                        split = None
                else:
                    missing = True
                    yield self._split_record(split, missing=True)
                    split = None
                if goes_on:
                    starts_volume = False
                    pos = header.end + header.stored
                    continue
            if header.file_type == _TYPE_MAIN:
                raise CorruptionError(
                    "the ARJ archive has a second main header at offset "
                    f"{self._at(pos)}"
                )
            if header.flags & _FLAG_VOLUME:
                split = _Split(header)
            elif header.flags & _FLAG_EXTFILE:
                missing = True
                yield self._split_record(_Split(header), missing=True)
            else:
                yield MemberRecord(self._member(header), _location(header))
            starts_volume = False
            pos = header.end + header.stored

    def _confirms(self, offset: int) -> bool:
        """Whether a damaged header's size, pointing at ``offset``, is confirmed: a
        header that passes its own checks is there, or the end header."""
        try:
            self._read_header(offset)
        except ArchiveyError:
            return False
        return True

    def _next_volume(self, volume: _Header, end: int) -> _Header | None:
        """The main header of the volume after ``volume``, whose end header ends at
        ``end``; ``None`` when no volume follows, after reporting data that does."""
        if volume.flags & _FLAG_VOLUME:
            start = self._envelope_end(volume, end)
            if self._source.read_at(start, 2) == _MAGIC:
                header = self._read_header(start)
                if header is None or header.file_type != _TYPE_MAIN:
                    raise CorruptionError(
                        f"the ARJ volume at offset {self._at(start)} has no main header"
                    )
                return header
        self._check_end(volume, end)
        return None

    def _split_record(self, split: _Split, *, missing: bool) -> MemberRecord[_Location]:
        """The record of a member split across volumes: the first part's metadata,
        and the sizes of all of them, or no size when a part is ``missing``. Each part
        has a CRC-32 of its own, checked as it is read, so the member lists none."""
        member = self._member(split.first)
        if member.size is not None:
            member.size = None if missing else split.size
            member.compressed_size = None if missing else split.stored
            member.hashes = {}
        first, *more = split.parts
        return MemberRecord(member, first._replace(more=tuple(more), missing=missing))

    def _report_no_end(self) -> None:
        self._context.report(
            DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
            "the ARJ archive has no end header after its last member",
            ArchiveEofContext(
                format="arj",
                expected_marker="end_of_archive_header",
                expected_bytes=4,
                observed_bytes=0,
                observed_kind="absent",
            ),
        )

    @staticmethod
    def _envelope_end(main: _Header, end: int) -> int:
        """Where an ARJ-SECURITY envelope at ``end``, right after the end header of
        ``main``'s volume, ends; ``end`` when there is none."""
        if main.flags & _FLAG_SECURED and main.offset + main.size == end:
            return end + main.mode
        return end

    def _check_end(self, main: _Header, end: int) -> None:
        """Report data after the end header, past an ARJ-SECURITY envelope there."""
        end = self._envelope_end(main, end)
        tail = self._source.read_at(end, _TAIL_SCAN)
        stripped = tail.lstrip(_PADDING)
        if stripped:
            at = len(tail) - len(stripped)
            self._context.report(
                DiagnosticCode.ARCHIVE_TRAILING_DATA,
                f"the ARJ archive has data {at} bytes after its end header",
                ArchiveEofContext(
                    format="arj",
                    expected_marker="zeros_to_eof",
                    observed_bytes=at,
                    observed_kind="nonzero",
                ),
            )

    def _member(self, header: _Header) -> ArchiveMember:
        context = self._context
        raw = header.name
        name, name_encoding = context.decode_name_and_encoding(raw)
        if header.host_os in _BACKSLASH_HOSTS:
            # On the decoded name: in a double-byte code page (cp932) 0x5C can be the
            # second byte of a character.
            name = name.replace("\\", "/")
        file_type = header.file_type
        link_target: str | None = None
        special: str | None = None
        is_file = False
        if file_type in _FILE_TYPES:
            member_type = MemberType.FILE
            is_file = True
        elif file_type == _TYPE_DIRECTORY:
            member_type = MemberType.DIRECTORY
        elif file_type == _TYPE_UNIX_SPECIAL and header.unix_special is not None:
            kind, data = header.unix_special
            if kind == _UX_SYMLINK:
                member_type = MemberType.SYMLINK
                link_target, _ = context.decode_name_and_encoding(data)
            elif kind == _UX_HARDLINK:
                member_type = MemberType.HARDLINK
                link_target, _ = context.decode_name_and_encoding(data)
            else:
                member_type = MemberType.OTHER
                special = _UX_SPECIAL_NAMES.get(kind, "unknown")
        else:
            member_type = MemberType.OTHER
        method = header.method
        # A directory whose header declares data keeps it: listing reports it
        # (MEMBER_DATA_IGNORED), a read delivers it, extraction drops it.
        has_data = is_file or (
            member_type is MemberType.DIRECTORY and bool(header.size or header.stored)
        )
        if not has_data:
            compression: tuple[CompressionMethod, ...] = ()
        elif method == _METHOD_STORED:
            compression = (CompressionMethod(CompressionAlgorithm.STORED),)
        elif method in _METHODS_LZH:
            compression = (CompressionMethod(CompressionAlgorithm.LZH),)
        elif method == _METHOD_FAST:
            compression = (CompressionMethod(CompressionAlgorithm.ARJ_FAST),)
        else:
            compression = (CompressionMethod(CompressionAlgorithm.UNKNOWN),)
        unix = header.host_os in _UNIX_TIME_HOSTS
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw,
            name_encoding=name_encoding,
            size=header.size if has_data else None,
            compressed_size=header.stored if has_data else None,
            mode=header.mode & 0o7777 if unix else None,
            # The other hosts store DOS attributes there.
            windows_attrs=None if unix else header.mode & 0xFF,
            link_target=link_target,
            compression=compression,
            comment=context.decode_name(header.comment) if header.comment else None,
            create_system=_CREATE_SYSTEMS.get(header.host_os, CreateSystem.UNKNOWN),
            is_encrypted=bool(header.flags & _FLAG_GARBLED),
            # The CRC-32 of the data, in the basic header, known before a read.
            hashes={HashAlgorithm.CRC32: header.crc.to_bytes(4, "big")}
            if has_data
            else {},
        )
        member.extra[ArjExtra.METHOD] = method
        member.extra[ArjExtra.FILE_TYPE] = file_type
        if special is not None:
            member.extra[EXTRA_SPECIAL_FILE_TYPE] = special
        times: tuple[tuple[_TimeField, int], ...] = (
            ("modified", header.modified),
            ("accessed", header.accessed),
            ("created", header.created),
        )
        for field, value in times:
            # A DOS time of 0 is unset. A Unix modification time of 0 is the epoch;
            # the access and creation fields are 0 when the header has none.
            if value or (unix and field == "modified"):
                self._set_time(member, field, value, unix=unix)
        return member

    def _set_time(
        self, member: ArchiveMember, field: _TimeField, value: int, *, unix: bool
    ) -> None:
        if unix:
            self._context.set_unix_time(member, field, value, source="unix")
        else:
            self._context.set_dos_time(member, field, value, source="dos")

    # ── Data ─────────────────────────────────────────────────────────────────────────

    @override
    def open_member(
        self, member: ArchiveMember, locator: _Location
    ) -> MemberData | NeedsPassword[bytes, MemberData]:
        if locator.missing:
            raise TruncatedError(
                f"{quoted(member.name)} is split across ARJ volumes, and a volume "
                "that holds a part of it is missing"
            )
        parts = (locator, *locator.more)
        for part in parts:
            if part.damaged_header is not None:
                self._report_damaged(member, part.damaged_header)
                break
        for part in parts:
            method = part.method
            if method != _METHOD_STORED and (
                method not in _METHODS_LZH and method != _METHOD_FAST
            ):
                raise UnsupportedFeatureError(
                    f"{quoted(member.name)} uses ARJ method {method}, which archivey "
                    "does not read"
                )
        if locator.flags & _FLAG_GARBLED:
            return self._garbled(member, locator)
        return self._member_data(member, locator, None)

    def _report_damaged(
        self, member: ArchiveMember, damaged: tuple[int | None, int]
    ) -> None:
        """Report a read of a member listed from the damaged header at ``damaged``
        (``_Location.damaged_header``)."""
        volume, offset = damaged
        where = f"offset {offset}"
        if volume is not None:
            where += f" of volume {volume + 1}"
        self._context.report(
            DiagnosticCode.MEMBER_HEADER_DAMAGED,
            f"ARJ member {quoted(member.name)} is listed from a header that failed its "
            f"own check (at {where}); the header or end header its size points "
            "at confirmed the size, and the data is still checked against the CRC-32 the header "
            "stores, but its name, type, mode and times are checked by nothing and may "
            "be wrong.",
            MemberHeaderDamageContext(
                member_name=member.name,
                format="ARJ",
                volume_index=volume,
                header_offset=offset,
            ),
            member=member,
        )

    def _member_data(
        self,
        member: ArchiveMember,
        locator: _Location,
        password: bytes | None,
        unlocked: PasswordConfirmVerdict | None = None,
    ) -> MemberData:
        """The member's data, degarbled with ``password`` when set."""
        name = quoted(member.name)
        unconfirmed = name if unlocked is PasswordConfirmVerdict.INCONCLUSIVE else None
        if locator.more:
            parts = (locator, *locator.more)
            return MemberData(
                _SplitStream(
                    name,
                    parts,
                    lambda part: self._part_stream(part, password, unconfirmed),
                    unconfirmed=unconfirmed is not None,
                ),
                # Not ``bounded``: the read past the end is what checks the last part.
                checked=True,
                unlocked=unlocked,
                ranges=tuple((p.offset, p.offset + p.stored) for p in parts),
            )
        stream = self._part_stream(locator, password, unconfirmed)
        digests = (MemberDigest("crc32", locator.crc.to_bytes(4, "big")),)
        if locator.method == _METHOD_STORED:
            return MemberData(stream, digests=digests, unlocked=unlocked)
        span = ((locator.offset, locator.offset + locator.stored),)
        return MemberData(
            stream, digests=digests, unlocked=unlocked, bounded=True, ranges=span
        )

    def _part_stream(
        self, part: _Location, password: bytes | None, unconfirmed: str | None = None
    ) -> BinaryIO | io.RawIOBase:
        """The decoded bytes of one run of stored bytes: a member, or one part of a
        split one (each part's header has a garble modifier of its own)."""
        key = None if password is None else _garble_key(password, part.modifier)
        if part.method == _METHOD_STORED:
            view = self._payload.view(part.offset, part.stored)
            return view if key is None else _Degarbled(view, key)
        return _ArjStream(
            self._payload,
            part,
            part.size,
            self._lzh_factory(),
            key,
            unconfirmed=unconfirmed,
        )

    def _garbled(
        self,
        member: ArchiveMember,
        locator: _Location,
    ) -> NeedsPassword[bytes, MemberData]:
        """A garbled member: ask for the password, and degarble with it.

        The garble XORs each stored byte with a password byte plus the header's
        modifier, so nothing tells a wrong password before the member's CRC-32: the
        check passes every password, and the full check decodes the member to it.
        """
        if self._main.modifier >= _ENCRYPTION_GOST:
            raise UnsupportedFeatureError(
                f"{quoted(member.name)} is encrypted with ARJ's GOST cipher "
                f"(encryption version {self._main.modifier}); archivey reads only "
                "the original garble"
            )
        self._check_ratio(member, locator)

        def check(password: bytes) -> tuple[bytes | None, PasswordConfirmVerdict]:
            if not password:
                return None, PasswordConfirmVerdict.REJECTED
            return password, PasswordConfirmVerdict.INCONCLUSIVE

        def full_check(
            password: bytes,
        ) -> tuple[bytes | None, PasswordConfirmVerdict]:
            if not password:
                return None, PasswordConfirmVerdict.REJECTED
            return self._full_check(member, locator, password)

        def then(password: bytes, verdict: PasswordConfirmVerdict) -> MemberData:
            return self._member_data(member, locator, password, verdict)

        return NeedsPassword(
            quoted(member.name), check, full_check=full_check, member=member, then=then
        )

    def _check_ratio(self, member: ArchiveMember, locator: _Location) -> None:
        """Refuse a garbled member whose recorded sizes break the ratio limit.

        The full check decodes the member to its header's size once per candidate
        password, outside the member handle and so outside its ratio guard. That size
        bounds each decode, so this check, the one archivey makes from recorded sizes
        before an extraction, bounds them all before any of them runs. A recorded
        compressed size of 0 skips it: the decoder then stops on the empty input."""
        limits = self._context.config.decoder_limits
        size = member.size or 0
        stored = locator.stored + sum(part.stored for part in locator.more)
        if limits.max_ratio is None or not stored:
            return
        if size > max(limits.ratio_activation_threshold, limits.max_ratio * stored):
            raise ResourceLimitError(
                f"Decompression ratio {size / stored:.0f}:1 exceeds limit "
                f"max_ratio={limits.max_ratio:.0f}:1 (from recorded sizes: {size} "
                f"bytes from {stored} compressed)",
                member_name=member.name,
            )

    def _full_check(
        self, member: ArchiveMember, locator: _Location, password: bytes
    ) -> tuple[bytes | None, PasswordConfirmVerdict]:
        """Decode the member under ``password`` to its CRC-32, in bounded chunks. Of a
        split member, the parts up to the first of 4 bytes or more, each with a CRC-32
        of its own.

        A decoder failure over the member's whole stored bytes is the password's: a
        wrong key feeds the decoder noise. A source that ends or fails inside them is
        not, and that error propagates. The decoded bytes are drawn from the nested
        archives' decoded-byte cap (``skip_decoded``), as the member stream's are, so a
        limit they cross raises ``ResourceLimitError``, which ends the search.
        """
        for part in (locator, *locator.more):
            verdict = self._check_part(member, part, password)
            if verdict is not PasswordConfirmVerdict.INCONCLUSIVE:
                break
        if verdict is PasswordConfirmVerdict.REJECTED:
            return None, verdict
        return password, verdict

    def _check_part(
        self, member: ArchiveMember, locator: _Location, password: bytes
    ) -> PasswordConfirmVerdict:
        """What one part (:meth:`_full_check`) says of ``password``."""
        crc = 0

        def checked(data: BinaryIO) -> Callable[[int], bytes]:
            def read(n: int) -> bytes:
                nonlocal crc
                chunk = data.read(min(n, _DATA_CHUNK))
                crc = zlib.crc32(chunk, crc)
                return chunk

            return read

        if locator.method == _METHOD_STORED:
            with self._part_stream(locator, password) as raw:
                data = cast("BinaryIO", raw)
                size = self._context.skip_decoded(checked(data), locator.stored)
            if size < locator.stored:
                raise TruncatedError(
                    f"{quoted(member.name)}: the file ends inside its stored data"
                )
        else:
            stream = cast("_ArjStream", self._part_stream(locator, password))
            try:
                with stream:
                    decoded = cast("BinaryIO", stream)
                    size = self._context.skip_decoded(checked(decoded), locator.size)
            except CorruptionError:
                if stream._source_failed:
                    raise
                return PasswordConfirmVerdict.REJECTED
        if crc != locator.crc:
            return PasswordConfirmVerdict.REJECTED
        # Below 4 bytes a CRC-32 is weaker than the strength rule asks.
        if size < 4:
            return PasswordConfirmVerdict.INCONCLUSIVE
        return PasswordConfirmVerdict.CONFIRMED

    def _lzh_factory(self) -> LzhFactory:
        """The decompressor class of methods 1 to 4."""
        if self._lzh is None:
            self._lzh = self._context.speedup("lzh") or decompressor
        return self._lzh

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        main = self._main
        return ReaderArchiveInfo(
            is_solid=False,
            comment=self._context.decode_name(main.comment) if main.comment else None,
        )


class _ArjStream(io.RawIOBase):
    """One member's decoded bytes."""

    # close() reads these, even after a failed __init__.
    _view: BinaryIO | None = None
    _closer: Callable[[], None] | None = None

    def __init__(
        self,
        source: ReaderSource,
        locator: _Location,
        size: int,
        lzh: LzhFactory,
        key: bytes | None = None,
        *,
        unconfirmed: str | None = None,
    ) -> None:
        """``key`` (``_garble_key``), when set, degarbles the member's stored bytes
        before they are decoded.

        ``unconfirmed`` names a member whose password no check confirmed: a decoder
        failure over its stored bytes then raises the wrong-password-or-damage
        ``EncryptionError``, as a ZIP member's does. A source that fails or ends inside
        them raises its own error."""
        self._view = source.view(locator.offset, locator.stored)
        self._key = key
        self._pos = 0
        self._stored = locator.stored
        self._unconfirmed = unconfirmed
        self._source_failed = False
        # ``lzh`` builds the decompressor: ``"arj"`` for methods 1 to 3, ``"arj4"``
        # for method 4.
        decoder = lzh("arj4" if locator.method == _METHOD_FAST else "arj", size)
        self._closer = decoder.close
        self._decoder = LzhReads(decoder, self._more)

    def _more(self) -> bytes | None:
        assert self._view is not None
        try:
            data = self._view.read(_DATA_CHUNK)
        except BaseException:
            self._source_failed = True
            raise
        if not data:
            if self._pos < self._stored:
                self._source_failed = True  # the source ends inside the member
            return None
        if self._key is not None:
            data = _degarble(data, self._key, self._pos)
        self._pos += len(data)
        return data

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        with memoryview(b) as outer, outer.cast("B") as view:
            if not len(view):
                return 0
            try:
                data = self._decoder.read(len(view))
            except CorruptionError as exc:
                if self._unconfirmed is None or self._source_failed:
                    raise
                raise EncryptionError(
                    f"{self._unconfirmed} could not be decoded: the password may be "
                    "wrong, or the data damaged"
                ) from exc
            view[: len(data)] = data
            return len(data)

    @override
    def close(self) -> None:
        if self._closer is not None:
            # Gives back the decoder child an archivey-speedups decompressor runs in.
            closer, self._closer = self._closer, None
            closer()
        if self._view is not None:
            self._view.close()
        super().close()


class _SplitStream(io.RawIOBase):
    """The decoded bytes of a member split across volumes, one part after another,
    each held to its header's size and CRC-32 as it ends. Only the part being read is
    open."""

    # close() reads it, even after a failed __init__.
    _part: BinaryIO | io.RawIOBase | None = None

    def __init__(
        self,
        name: str,
        parts: tuple[_Location, ...],
        open_part: Callable[[_Location], BinaryIO | io.RawIOBase],
        *,
        unconfirmed: bool,
    ) -> None:
        """``unconfirmed``: no check confirmed the password, so a part that fails its
        CRC-32 raises the wrong-password-or-damage ``EncryptionError``."""
        self._name = name
        self._parts = parts
        self._open_part = open_part
        self._unconfirmed = unconfirmed
        self._index = 0
        self._crc = 0
        self._left = 0
        # Bytes a read took before a later step of it raised: the next one returns
        # them first. They are already in ``_crc`` and ``_left``.
        self._unread = b""

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        """Fills ``b`` across parts: archivey takes a short read from a built-in
        reader's stream for its end."""
        with memoryview(b) as outer, outer.cast("B") as view:
            got = 0
            while got < len(view):
                try:
                    data = self._read_some(len(view) - got)
                except ArchiveyError:
                    if got:
                        break  # hand back what came before; the next read raises it
                    raise
                except BaseException:
                    self._unread = bytes(view[:got])
                    raise
                if not data:
                    break
                view[got : got + len(data)] = data
                got += len(data)
            return got

    def _read_some(self, n: int) -> bytes:
        """Up to ``n`` bytes of the current part, or of the next one with any."""
        if self._unread:
            data, self._unread = self._unread[:n], self._unread[n:]
            return data
        while self._index < len(self._parts):
            location = self._parts[self._index]
            if self._part is None:
                self._part = self._open_part(location)
                self._crc = 0
                self._left = location.size
            data = self._part.read(n) or b""
            if len(data) > self._left:
                raise CorruptionError(
                    f"{self._name}: part {self._index + 1} holds more than the "
                    f"{location.size} bytes its header says"
                )
            if data:
                self._crc = zlib.crc32(data, self._crc)
                self._left -= len(data)
                return data
            self._end_part(location)
        return b""

    def _end_part(self, location: _Location) -> None:
        number = self._index + 1
        if self._left:
            raise TruncatedError(
                f"{self._name}: part {number} ends {self._left} bytes before the "
                f"{location.size} its header says"
            )
        if self._crc != location.crc:
            if self._unconfirmed:
                raise EncryptionError(
                    f"{self._name} fails its CRC-32: the password may be wrong, or the "
                    "data damaged"
                )
            raise CorruptionError(f"{self._name}: part {number} fails its CRC-32")
        # Before the close, which may raise: this part is read, and never opened again.
        self._index += 1
        self._close_part()

    def _close_part(self) -> None:
        if self._part is not None:
            part, self._part = self._part, None
            part.close()

    @override
    def close(self) -> None:
        self._close_part()
        super().close()


# ── Garbled members ──────────────────────────────────────────────────────────────

# The main header's byte 7 is the encryption version: 0 and 1 are the original garble,
# 2 and later ARJ's GOST 28147-89 cipher (ARJCRYPT).
_ENCRYPTION_GOST = 2


def _garble_key(password: bytes, modifier: int) -> bytes:
    """The bytes the garble XORs with, repeating: each password byte plus the header's
    modifier, modulo 256."""
    return bytes((byte + modifier) & 0xFF for byte in password)


def _degarble(data: bytes, key: bytes, pos: int) -> bytes:
    """``data``, the stored bytes from offset ``pos`` of the member, degarbled."""
    start = pos % len(key)
    repeats = (start + len(data)) // len(key) + 1
    stream = (key * repeats)[start : start + len(data)]
    value = int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")
    return value.to_bytes(len(data), "little")


class _Degarbled(io.RawIOBase):
    """A stored member's bytes degarbled, seekable when its view is."""

    def __init__(self, view: BinaryIO, key: bytes) -> None:
        self._view = view
        self._key = key

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return self._view.seekable()

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._view.seek(offset, whence)

    @override
    def tell(self) -> int:
        return self._view.tell()

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        with memoryview(b) as outer, outer.cast("B") as view:
            pos = self._view.tell()
            data = self._view.read(len(view))
            view[: len(data)] = _degarble(data, self._key, pos)
            return len(data)

    @override
    def close(self) -> None:
        self._view.close()
        super().close()


# ── Self-extracting archives ───────────────────────────────────────────────────────

# An archive behind a stub (ARJ's own ARJSFX modules, a DOS ``MZ`` program or, from ARJ
# for Unix, an ELF one) is found by its main header's two magic bytes. Two bytes turn
# up in any stub's code; the header's CRC-32 tells the main header from them.
_SFX_NEEDLES = (ScanNeedle(_MAGIC, 0),)


def validate_stub_hit(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """Whether an ARJ main header starts at the candidate: its size, CRC-32, layout
    and extended headers check out, and its file type is the main header's.

    The CRC-32 leaves a stub's ``60 EA`` bytes a chance of 1 in 2^32, so, unlike LHA's
    8-bit sum, one header is enough: the validator does not walk on to the members. A
    main header the source ends inside is ``DAMAGED``.
    """
    headers = _Headers(PeekSource(peek_more, remaining), probe_cut=False)
    try:
        header = headers._read_header(0)
    except ShortPeek:
        return HitOutcome.NOT_THIS_FORMAT
    except TruncatedError:
        return HitOutcome.DAMAGED
    except ArchiveyError:
        return HitOutcome.NOT_THIS_FORMAT
    if header is None or header.file_type != _TYPE_MAIN:
        return HitOutcome.NOT_THIS_FORMAT
    return HitOutcome.VALID


def _payload(source: ReaderSource) -> ReaderSource:
    """``source`` from its main header: byte 0, or past a self-extracting stub, found
    as detection finds it (the same needle, validator and window), so a forced
    ``format=`` reads the archive detection would."""
    if source.read_at(0, 2) == _MAGIC:
        return source
    scan = scan_reader_source(source, _SFX_NEEDLES, validate_stub_hit)
    if scan.hit is None:
        raise scan_miss_error("an ARJ", scan)
    return rebased_source(source, scan.hit.candidate_origin)


class ArjHandler(IndexedFormatHandler):
    """ARJ archives: ``.arj``."""

    format = ArchiveFormat.ARJ
    extra_keys = (
        ArjExtra.METHOD,
        ArjExtra.FILE_TYPE,
    )
    extensions = (".arj",)
    # Two bytes, as for ``.Z``: the main header's size and CRC-32 then confirm it at
    # open, where anything else fails as CorruptionError.
    magic = (Magic(0, _MAGIC),)
    uses_encoding = True
    # Garbled members take password= (``ArjReader._garbled``).
    supports_password = True
    non_seekable_reason = "archivey finds each member by seeking past the one before"

    @override
    def open(self, source: ReaderSource, context: ReaderContext) -> ArjReader:
        return ArjReader(source, context)
