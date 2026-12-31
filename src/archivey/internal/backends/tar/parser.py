"""Native TAR header parser and header walker (structure only: no member mapping).

Reads TAR headers one at a time from a byte stream and returns small data objects;
``tar/reader.py`` maps them to members. Its tests compare it with ``tarfile`` and GNU
tar.

One member goes through these steps, all driven by :meth:`TarWalker.next_entry`
(a member described by one plain header skips them: :meth:`TarWalker.plain_run`):

1. :func:`parse_header_block` decodes each 512-byte block into a
   :class:`HeaderBlock`, a :class:`ZeroBlock` or a :class:`RejectedBlock`. Either of
   the last two ends the walk (:class:`TarEnd`).
2. Extended headers come first. Their data (PAX records from
   :func:`parse_pax_records`, or a GNU long name) is collected in a ``_Chain``. A
   global ``g`` header's records apply to every later member instead.
3. The first member header ends the chain. ``TarWalker._resolve`` applies the chain
   to it: names, sizes, ids and the sparse map. The result is a :class:`TarEntry`.
4. The walker skips the member's data area, so the next call starts at the next
   header. The reader keeps only :class:`TarSpan` per member, to open its data later.

On-disk layout this parser assumes::

    [ 512-byte header ]  v7, POSIX ustar ("ustar\\0" "00") or old GNU ("ustar  \\0")
    [ data, padded to 512 ]          only for types that carry data
    ...
    [ zero block ] [ zero block ]    the end-of-archive marker

    Extended headers come before the member they describe, in any order:
      x / X   PAX records for the next member      g  PAX records for every later member
      L       GNU long name                        K  GNU long link name
    Each is a header block plus its data, which holds the records or the name.

Every header encoding ``tarfile`` reads is read here: base-256 numbers, the ustar
``prefix``, PAX records (per-member and global) and the four GNU sparse encodings (old
GNU ``S`` with extension blocks, PAX 0.0, 0.1 and 1.0).

The walk is a loop, not a recursion, and allocates nothing whose size comes from a
header field before the caller's budget allows it: an extended header is charged
before it is read, and a sparse map is charged by its entry count before its entries
are parsed. Strings stay ``bytes``; decoding happens in the reader, where the caller's
``fallback_encoding`` is known.

Where GNU tar 1.35 and ``tarfile`` read a malformed archive differently, this parser
follows GNU tar, the format's official tool (design rule DR-6), unless a comment says
otherwise.
"""

from __future__ import annotations

import bisect
import errno
import os
import re
import struct
import zlib
from array import array
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING, BinaryIO, Literal, Protocol, Self, cast

from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.callback_scope import own_refusal
from archivey.internal.caller_stop import is_interrupt, lost_bytes_on_interrupt
from archivey.internal.listing_limits import TEXT_ENTRY_BYTES
from archivey.internal.overrides import override
from archivey.internal.salvage import (
    WINDOW_SIZE,
    HeaderSearch,
    PaidRange,
    SalvageState,
    SearchResult,
    search_forward,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.decompressor_stream import _LARGE_READ_STEP
from archivey.internal.streams.streamtools import read_within_reach
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.kept import KeptBytes
from archivey.terminal import quoted

if TYPE_CHECKING:
    from archivey.internal.streams.streamtools.slice import FileRegion
    from archivey.types import ArchiveMember

BLOCKSIZE = 512

# A size or offset past this is no file's size: seeking there fails (OverflowError,
# EINVAL) on every stream archivey reads from.
MAX_OFFSET = 2**63 - 1

# What a sparse map entry is charged against ``max_metadata_bytes``, which counts
# header text, not allocator bytes: 24 is the width of an entry in its fixed-width
# encoding (two 12-byte numbers in an old GNU header), whatever encoding the map came
# in. `dev-docs/topics/limits.md` lists this weight. A SparseMap holds 16 bytes per
# entry.
SPARSE_ENTRY_BYTES = 24

# What each distinct keyword of a PAX header is charged against the member's budget
# while the header is parsed, beyond the header's own bytes. `dev-docs/topics/limits.md`
# lists this weight. Each distinct keyword keeps a dict entry, a set entry, a PaxValue
# and its decoded text, 270 bytes at the peak against 9 stored (CPython 3.11), so by
# its bytes alone a header of millions of short keywords under the default cap would
# keep about 30 times its size. Honest headers hold a handful of keywords, so this
# costs them a few kilobytes of budget.
PAX_KEYWORD_BYTES = 256

# The most significant digits a PAX number may have: 20, the width of the largest
# ``uintmax_t``. GNU tar reads PAX numbers with ``strtoumax``, so a longer one is out of
# range, and it reads each number of a sparse 1.0 map into a buffer of this size. Two
# reasons make it structural, not a policy limit. ``int()`` refuses more than
# ``sys.int_max_str_digits`` (4300 by default) with a builtin ``ValueError``, so every
# PAX number is measured before it is converted (``_pax_decimal``, ``_map_number``).
# And the streaming 1.0 map reader would otherwise grow one buffer for as long as the
# archive lasts on a number with no newline after it.
PAX_NUMBER_DIGITS = 20

# The largest PAX ``uid`` or ``gid`` read: ``uid_t`` and ``gid_t`` are 32-bit unsigned
# on every platform GNU tar ships on, and GNU tar 1.35 reports a larger id ("out of
# range 0..4294967295") and keeps the header's.
MAX_PAX_ID = 2**32 - 1

# The read step for what the walk reads and a header sizes: an extended header, the
# data area a forward-only walk skips (``_discard``), and a link's declared data span
# it scans for zeros (``_read_zeros``). A declared size is attacker-chosen, so it is
# never one read. The skip stays at this step: on a compressed source it is bound by
# the decoder (1 MiB measured no faster listing a compressed tar of 1 MiB members), on
# an uncompressed one buffered reads are cheap, and a smaller step over-reads less at
# the end of a short archive.
READ_STEP = 64 * 1024
# The read step for member data a consumer reads through the walk (``_ForwardSlice``)
# from a stream of unknown length: still a bound on the allocation a declared size can
# cause, at 1 MiB. It matches the piece the member verifier's sized drain reads
# (``verify._SIZED_DRAIN_CHUNK``, which is this constant too), so one such piece is one
# read here, not sixteen reads and a join as at 64 KiB. A caller's larger read is still
# split.
DATA_READ_STEP = _LARGE_READ_STEP

POSIX_MAGIC = b"ustar\x00"
# star writes "tar\0" at 508 and keeps only 131 bytes of the 155-byte prefix field,
# with atime and ctime after them.
_STAR_MARK = b"tar\x00"
_STAR_PREFIX_LENGTH = 131
# Those two times, each eleven octal digits and a blank or a NUL, or left out. npm's own
# tar library (node-tar, ``lib/header.js``) stores them there too, without star's mark.
_STAR_TIMES = re.compile(rb"(?:[0-7]{11}[ \x00]|\x00{12}){2}")
GNU_MAGIC = b"ustar  \x00"
# The version bytes after POSIX_MAGIC that writers use: "00", and NULs, which some Java
# archivers write. Any other is MAGIC_VERSION.
_USTAR_VERSIONS = (b"00", b"\x00\x00")

# Typeflags.
SPARSE_TYPE = b"S"
LINK_TYPES = frozenset((b"1", b"2"))
PAX_MEMBER_TYPES = frozenset((b"x", b"X"))  # ``X`` is Solaris's spelling of ``x``
PAX_GLOBAL_TYPE = b"g"
LONG_NAME_TYPE = b"L"
LONG_LINK_TYPE = b"K"
EXTENDED_TYPES = PAX_MEMBER_TYPES | {PAX_GLOBAL_TYPE, LONG_NAME_TYPE, LONG_LINK_TYPE}
# Types whose size field does not announce a data area. ``tarfile`` skips no data
# after these; GNU tar skips none after a directory and fails on the others with
# "Skipping to next header". Data declared on one of them is read as the next header,
# as both tools read it. The size field of every other typeflag announces a data area,
# whatever either tool makes of the type: the regular types, ``D``, ``M``, ``V``, and
# typeflags the reader does not know (``tar.reader._KNOWN_TYPES``) all have their data
# skipped by size.
NO_DATA_TYPES = frozenset((b"1", b"2", b"3", b"4", b"5", b"6"))
# A link (``1`` or ``2``) with a size is the exception, ruled by the maintainer over GNU
# tar's reading (2026-10-17): when the block after its header is not a member header,
# the declared blocks are read as the link's data and skipped, so a zero block among
# them does not end the walk (TarWalker._place_link_data). All of this is about the
# header's own size field: a PAX size, which GNU tar 1.35 skips, gives these typeflags a
# data area (LinkData.FRAMED for a link, tar_reader._directory_has_data for ``5``; a
# device or FIFO with one is refused by the reader).

# Typeflags whose header size the walk can read as naming no data at all, the block
# after the header being the next one (a device or FIFO with a size is refused by the
# reader instead).
_SIZE_NAMES_NO_DATA = NO_DATA_TYPES - frozenset((b"3", b"4", b"6"))

# The regular-file typeflags whose entry is a directory when its final name ends in
# "/": AREGTYPE (NUL), REGTYPE (``0``) and CONTTYPE (``7``), the three GNU tar's
# extract.c sends to ``extract_dir`` on a trailing slash. Old GNU sparse ``S`` is not
# among them: GNU tar extracts it as a file whatever its name.
_OLD_STYLE_DIRECTORY_TYPES = frozenset((b"\x00", b"0", b"7"))


class HeaderFormat(Enum):
    """Which header layout a block uses, from its magic field."""

    V7 = "v7"
    USTAR = "ustar"
    GNU = "gnu"


class NameSource(Enum):
    """Which record a member's name or link name came from."""

    HEADER = "header"  # the ustar/v7/GNU header block (with the ustar prefix)
    GNU_LONG = "gnu_long"  # a GNU ``L`` or ``K`` header
    PAX = "pax"  # a PAX ``path``/``linkpath`` or ``GNU.sparse.name`` record


class SparseFormat(Enum):
    """Which of GNU tar's four encodings a sparse member's map came in."""

    OLD_GNU = "old_gnu"
    PAX_0_0 = "0.0"
    PAX_0_1 = "0.1"
    PAX_1_0 = "1.0"


# --------------------------------------------------------------------------- blocks


# Not frozen, as no caller writes to it: a frozen init costs a microsecond per header
# on the listing's hot path. Built positionally by parse_header_block, for the same
# cost; test_hot_path_constructors pins this field order.
@dataclass(slots=True)
class HeaderBlock:
    """One decoded 512-byte header block. Strings are the stored bytes, cut at the
    first NUL; ``name`` already has the ustar ``prefix`` joined to it."""

    offset: int
    format: HeaderFormat
    name: bytes
    mode: int
    uid: int
    gid: int
    size: int
    # ``None`` when the field holds no octal digit (only NULs and blanks): no time is
    # recorded, and reading it as 1970 would be a guess (DR-1).
    mtime: int | None
    typeflag: bytes
    linkname: bytes
    uname: bytes
    gname: bytes
    # ``None`` unless the header is a ustar or GNU device (typeflag 3 or 4): no
    # other header holds a device number (see ``_DEVICE_NUMBER_TYPES``). Both are
    # also ``None`` when such a device's field is not a number, and
    # ``device_number_fault`` then says which.
    devmajor: int | None
    devminor: int | None
    # Old GNU ``S`` only: the four in-header map slots, whether extension blocks
    # follow, and the logical size.
    sparse_slots: tuple[tuple[int, int], ...] = ()
    sparse_extended: bool = False
    sparse_realsize: int = 0
    device_number_fault: str | None = None
    # The checksum matches only the signed sum (_checksum_matches).
    signed_checksum: bool = False
    # ``"star_prefix"`` or ``"gnu_prefix_bytes"`` when the bytes at 345.. read as
    # another name to another reader (_prefix_shape); ``None`` otherwise.
    prefix_shape: Literal["star_prefix", "gnu_prefix_bytes"] | None = None


@dataclass(frozen=True, slots=True)
class ZeroBlock:
    """A block of 512 NUL bytes: the first block of an end-of-archive marker."""

    offset: int


@dataclass(frozen=True, slots=True)
class RejectedBlock:
    """A full block that is not a valid header. ``reason`` names what failed."""

    offset: int
    reason: str


class BadNumber(ValueError):
    pass


def _cut_nul(field: bytes) -> bytes:
    end = field.find(b"\x00")
    return field if end < 0 else field[:end]


# C ``isspace`` in the C locale, which is what GNU tar skips and stops at.
_BLANKS = b" \t\n\v\f\r"
# An octal header field after its optional leading NUL: blanks, digits, then a NUL, a
# blank or the end of the field. The bytes after that terminator are not read. The run
# of blanks is possessive (``*+``): in " 5x" the blank before the digit must not be
# taken for the terminator of a number with no digits.
_OCTAL_FIELD = re.compile(
    rb"[" + _BLANKS + rb"]*+([0-7]*)(?:[\x00" + _BLANKS + rb"]|\Z)"
)
_HIGH_BYTES = bytes(range(0x80, 0x100))
_ZERO_BLOCK = bytes(BLOCKSIZE)


def parse_number(field: bytes) -> int:
    """A numeric header field: octal or GNU base-256.

    Octal is read the way GNU tar 1.35 reads it (``from_header``): one leading NUL is
    skipped (an old writer of unknown vintage put one there when the previous field
    overflowed), then leading blanks, then octal digits up to the first byte that is
    not one. That byte must be a NUL or a blank, or the end of the field; whatever
    follows it is ignored, as GNU tar ignores it (``tarfile`` too, after a NUL). A
    field with no digits is 0, as ``tarfile`` reads it (GNU tar reports a field of
    only blanks and reads it as -1). Base-256 is flagged by the first byte: ``0x80`` positive,
    ``0xFF`` negative (two's complement over the field).

    Every field, the checksum included, is read this way: GNU tar reads the checksum
    with the same function, and the checksum itself is what guards the header.

    The base-256 form is ``tarfile``'s: a field starting with any other byte that has
    the high bit set, ``0x81`` for one, is :class:`BadNumber` here. GNU tar 1.35 flags
    base-256 by ``0x80`` and ``0xFF`` alone too, so any other high-bit byte is not a
    number to it either: it reports "where numeric ... value expected" and skips the
    header for a ``size``, or lists -1 for an id or a time (measured 2026-10-30).
    Refusing the header here keeps one answer for every field. No real archive loses
    anything by it: such a field would hold a value of at least 2**56 in magnitude.
    """
    if not field:
        return 0
    first = field[0]
    if first == 0x80 or first == 0xFF:
        value = int.from_bytes(field[1:], "big")
        if first == 0xFF:
            value -= 1 << (8 * (len(field) - 1))
        return value
    # The leading NUL is skipped whenever it is there (``where += !*where``), never
    # matched as the terminator of an empty number: "\0junk" is not a number.
    match = _OCTAL_FIELD.match(field, 1 if first == 0 else 0)
    if match is None:
        raise BadNumber(field)
    digits = match.group(1)
    return int(digits, 8) if digits else 0


def records_no_time(block: bytes) -> bool:
    """Whether the ``mtime`` field of ``block``, which :func:`parse_number` reads as 0,
    is 0 only because no digit was read. Then there is no time, not the epoch, whatever
    follows the byte that ended the number."""
    field = block[_MTIME_FIELD]
    if field[0] == 0x80:
        return False
    return not field[1 if field[0] == 0 else 0 :].lstrip(_BLANKS)[:1].isdigit()


# Adler-32's low 16 bits are 1 plus the byte sum modulo 65521. A piece of 256 bytes
# sums to at most 255 * 256 = 65280, below the modulus, so each piece's value is the
# exact sum. It saves about 1 µs per header over ``sum()`` on CPython 3.11 and 3.12;
# re-check with benchmarks/tar_listing_baseline.py before keeping or dropping it.
_SUM_PIECE = 256


def _byte_sum(data: bytes) -> int:
    """``sum(data)``, computed in C."""
    total = 0
    for start in range(0, len(data), _SUM_PIECE):
        total += (zlib.adler32(data[start : start + _SUM_PIECE]) & 0xFFFF) - 1
    return total


def _checksum_matches(
    block: bytes, stored: int
) -> Literal["unsigned", "signed"] | None:
    """Which sum of ``block``, with its checksum field as spaces, ``stored`` is:
    ``"unsigned"``, ``"signed"``, or ``None`` when it is neither.

    Old SunOS and Ultrix tars summed signed bytes; GNU tar and ``tarfile`` accept
    either sum. The signed one is SIGNED_CHECKSUM: no current writer produces it.
    """
    unsigned = _byte_sum(block) - sum(block[148:156]) + 8 * 0x20
    if stored == unsigned:
        return "unsigned"
    rest = block[:148] + block[156:]
    high = len(rest) - len(rest.translate(None, _HIGH_BYTES))
    return "signed" if stored == unsigned - 256 * high else None


_FIELDS = (
    ("mode", 100, 108),
    ("uid", 108, 116),
    ("gid", 116, 124),
    ("size", 124, 136),
    ("mtime", 136, 148),
)
# Read again by :func:`records_no_time` when it reads as 0.
_MTIME_FIELD = slice(*_FIELDS[-1][1:])
_NO_DIGIT = b"\x00" + _BLANKS
# The five numeric fields in _FIELDS order, as raw bytes, in one C call. A test checks
# that it cuts the same bytes as _FIELDS. The device numbers are not among them: they
# are read only for a device (``_DEVICE_NUMBER_TYPES``).
split_numbers = struct.Struct("100x8s8s8s12s12s364x").unpack
# Most numeric fields repeat across an archive (mode, ids, the device numbers, often
# the times), so a cache hit replaces the strip/translate/int. Bounded, so a hostile
# archive of distinct values costs a cache miss per field and no more memory. Measured
# per header against a plain dict lookup: the same within noise.
cached_number = lru_cache(maxsize=4096)(parse_number)


def _field_named(block: bytes) -> str:
    """The name of the first numeric field of ``block`` that is not a number, for the
    rejection message; only called once the parse has failed."""
    for field, start, end in _FIELDS:
        try:
            parse_number(block[start:end])
        except BadNumber:
            return field
    raise AssertionError("no field failed")  # pragma: no cover


# The typeflags whose devmajor and devminor fields GNU tar reads: character and block
# devices, in a ustar or GNU header. For any other header (a FIFO included) GNU tar
# never parses the two fields, so bytes there that are not a number are no damage.
# On a device, a field that is not a number does not reject the header either: GNU tar
# 1.35 reports it, lists the device with a garbage number and reads on. The header
# leaves both numbers out and names the fault, for the reader to report on the member.
_DEVICE_NUMBER_TYPES = (b"3", b"4")


# The two reasons a block fails its checksum, which a walk may follow past
# (``TarWalker._follow_damaged``): every other rejection names a field that does not
# parse, which no size can be read past.
CHECKSUM_NOT_A_NUMBER = "the checksum field is not a number"
BAD_CHECKSUM = "bad header checksum"
_CHECKSUM_FAULTS = (BAD_CHECKSUM, CHECKSUM_NOT_A_NUMBER)


def with_fixed_checksum(block: bytes) -> bytes:
    """``block`` with its checksum field set to the byte sum it holds, so that a header
    whose checksum failed parses from its other fields (a damaged header the walk
    follows). The hot path never pays for it."""
    total = sum(block[:148]) + 8 * 0x20 + sum(block[156:])
    return block[:148] + b"%06o\x00 " % total + block[156:]


def parse_header_block(
    block: bytes, offset: int
) -> HeaderBlock | ZeroBlock | RejectedBlock:
    """Decode one full 512-byte block.

    No exception for an outcome the walk expects: a zero block ends the walk and a
    rejected block is classified by the caller, which knows whether it came first.
    """
    assert len(block) == BLOCKSIZE
    if block == _ZERO_BLOCK:
        return ZeroBlock(offset)
    try:
        stored_sum = parse_number(block[148:156])
    except BadNumber:
        return RejectedBlock(offset, CHECKSUM_NOT_A_NUMBER)
    checksum = _checksum_matches(block, stored_sum)
    if checksum is None:
        return RejectedBlock(offset, BAD_CHECKSUM)
    try:
        mode, uid, gid, size, mtime = map(cached_number, split_numbers(block))
    except BadNumber:
        return RejectedBlock(offset, f"the {_field_named(block)} field is not a number")
    if not mtime and records_no_time(block):
        mtime = None
    if size < 0:
        return RejectedBlock(offset, f"negative size {size}")
    if size > MAX_OFFSET:
        return RejectedBlock(offset, f"size {size} is past any file's size")
    typeflag = block[156:157]
    magic = block[257:265]
    name = _cut_nul(block[0:100])
    devmajor: int | None = None
    devminor: int | None = None
    device_number_fault: str | None = None
    sparse_slots: tuple[tuple[int, int], ...] = ()
    sparse_extended = False
    sparse_realsize = 0
    if magic == GNU_MAGIC:
        header_format = HeaderFormat.GNU
    elif magic[:6] == POSIX_MAGIC:
        header_format = HeaderFormat.USTAR
    else:
        header_format = HeaderFormat.V7
    if header_format is HeaderFormat.V7:
        # A v7 header ends at byte 257: uname, gname and the device numbers are
        # ustar fields, and GNU tar reads none of them from a v7 header.
        uname = gname = b""
    else:
        uname = _cut_nul(block[265:297])
        gname = _cut_nul(block[297:329])
        if typeflag in _DEVICE_NUMBER_TYPES:
            devmajor, devminor, device_number_fault = _device_numbers(block)
    if typeflag == SPARSE_TYPE and header_format is HeaderFormat.GNU:
        # The old GNU sparse slots, which only an old GNU header holds. GNU tar 1.35
        # reads an "S" under ustar or v7 magic as a regular file: in a ustar header
        # bytes 345.. are the name prefix. (tarfile reads the slots whatever the
        # magic says.)
        old_gnu_sparse = _old_gnu_sparse_fields(block)
        if isinstance(old_gnu_sparse, str):
            return RejectedBlock(offset, old_gnu_sparse)
        sparse_slots, sparse_realsize, sparse_extended = old_gnu_sparse
    prefix_shape: Literal["star_prefix", "gnu_prefix_bytes"] | None = None
    if header_format is HeaderFormat.USTAR:
        # GNU tar joins the prefix for any "ustar\0" magic, whatever the version
        # bytes, and never for old GNU or v7 headers, whose bytes 345.. hold other
        # fields or nothing. (tarfile joins it for every header but GNU types.)
        prefix = _cut_nul(block[345:500])
        if prefix:
            name = prefix + b"/" + name
            if len(prefix) > _STAR_PREFIX_LENGTH and block[508:512] == _STAR_MARK:
                # star's own layout: a 131-byte prefix, then atime and ctime. GNU tar
                # joins the whole field; star reads the rest as times (N10).
                prefix_shape = "star_prefix"
    elif (
        header_format is HeaderFormat.GNU
        and block[345] != 0
        and typeflag != SPARSE_TYPE
    ):
        # Old GNU times (incremental archives) where ustar keeps the prefix. GNU tar
        # never joins them; tarfile joins the prefix for any magic but its GNU types,
        # and names the member after the time (N11).
        prefix_shape = "gnu_prefix_bytes"
    # Positional, in field order: a keyword call of twenty fields costs about half a
    # microsecond more per header. test_hot_path_constructors pins the order.
    return HeaderBlock(
        offset,  # offset
        header_format,  # format
        name,  # name
        mode,  # mode
        uid,  # uid
        gid,  # gid
        size,  # size
        mtime,  # mtime
        typeflag,  # typeflag
        _cut_nul(block[157:257]),  # linkname
        uname,  # uname
        gname,  # gname
        devmajor,  # devmajor
        devminor,  # devminor
        sparse_slots,  # sparse_slots
        sparse_extended,  # sparse_extended
        sparse_realsize,  # sparse_realsize
        device_number_fault,  # device_number_fault
        checksum == "signed",  # signed_checksum
        prefix_shape,  # prefix_shape
    )


def _device_numbers(block: bytes) -> tuple[int | None, int | None, str | None]:
    """A device header's ``(devmajor, devminor, fault)``. When a field is not a
    number, both numbers are ``None`` and ``fault`` names that field
    (``_DEVICE_NUMBER_TYPES`` says why this does not reject the header)."""
    numbers: list[int] = []
    for field, start in (("devmajor", 329), ("devminor", 337)):
        try:
            numbers.append(cached_number(block[start : start + 8]))
        except BadNumber:
            fault = (
                f"the {field} field {shown_value(block[start : start + 8])} "
                "is not a number"
            )
            return None, None, fault
    devmajor, devminor = numbers
    return devmajor, devminor, None


def _old_gnu_sparse_fields(
    block: bytes,
) -> tuple[tuple[tuple[int, int], ...], int, bool] | str:
    """An old GNU ``S`` header's ``(map slots, real size, extension blocks
    follow)``, or why the header is rejected."""
    try:
        sparse_slots = _sparse_slots(block, 386, 4)
        sparse_realsize = parse_number(block[483:495])
    except BadNumber:
        return "an old GNU sparse field is not a number or past any file's size"
    if not 0 <= sparse_realsize <= MAX_OFFSET:
        # GNU tar 1.35: "Archive value -1 is out of off_t range". Listed, it would
        # be the member's size; a negative one with an empty map read as an empty
        # file.
        return (
            f"old GNU sparse real size {sparse_realsize} is negative or past "
            "any file's size"
        )
    return sparse_slots, sparse_realsize, _sparse_extended(sparse_slots, 4, block[482])


def starts_with_header(prefix: bytes) -> bool:
    """Whether ``prefix`` opens with a TAR header block the walk would accept.

    Detection's check for a TAR without magic: a v7 header, or one an old writer filled
    in without ``ustar``. The block must parse as :func:`parse_header_block` parses it,
    so its checksum matches the block's byte sum (the field itself counted as eight
    spaces) and every numeric field is a number. Its name must also be non-empty. A zero
    block is not a header: an empty TAR has no header to check.

    Text and binary data pass only when built to. It is the test ``tarfile.is_tarfile``
    and Commons Compress make, and GNU tar's own reading of the first block.
    """
    if len(prefix) < BLOCKSIZE:
        return False
    header = parse_header_block(prefix[:BLOCKSIZE], 0)
    return isinstance(header, HeaderBlock) and bool(header.name)


def _sparse_slots(block: bytes, start: int, count: int) -> tuple[tuple[int, int], ...]:
    """Old GNU map slots: ``count`` (offset, numbytes) pairs of 12-byte numbers.

    The list ends at the first slot whose numbytes field is empty, as GNU tar reads
    it (``oldgnu_add_sparse``); a real final entry ``(realsize, 0)`` is stored as
    digits, so it is kept.
    """
    slots = []
    for i in range(count):
        pos = start + 24 * i
        if block[pos + 12] == 0:
            break
        offset = parse_number(block[pos : pos + 12])
        length = parse_number(block[pos + 12 : pos + 24])
        # A base-256 field reaches 2**95 either side of zero. A negative entry that
        # fits is kept, for validate_sparse_map to name with its offset.
        if not all(-MAX_OFFSET - 1 <= n <= MAX_OFFSET for n in (offset, length)):
            raise BadNumber(block[pos : pos + 24])
        slots.append((offset, length))
    return tuple(slots)


def _sparse_extended(slots: tuple[tuple[int, int], ...], room: int, flag: int) -> bool:
    """Whether an extension block follows a header or an extension block that has
    room for ``room`` map slots: its ``isextended`` byte says so, and an empty slot has
    not ended the map before (GNU tar 1.35 then reads none, whatever the byte says)."""
    return flag != 0 and len(slots) == room


# ------------------------------------------------------------------------ PAX records


_PAX_LENGTH = re.compile(rb"([0-9]{1,20}) ")
# The skipped empty values EMPTY_VALUE reports: a name, or a number GNU tar 1.35 calls
# invalid. Each leaves the value in force before it. Not reported: GNU tar writes an
# empty SCHILY.xattr.<name> for an empty extended attribute (tar --xattrs), and a
# comment or vendor record names and frames nothing.
_EMPTY_VALUE_REPORTED = frozenset(
    (b"path", b"mtime", b"atime", b"ctime", b"uid", b"gid")
)
# The keywords whose empty value is skipped: those above, ``hdrcharset``, and
# ``size``, which raises instead. Every other empty value is stored, as GNU tar 1.35's
# decoders store any string: ``linkpath``, ``uname`` and ``gname`` become empty, a
# ``GNU.sparse.*`` record is kept for the sparse checks to judge, and a key archivey
# does not read, such as an empty xattr, stays in ``extra["tar.pax_headers"]``
# (maintainer ruling 2026-10-31: it is the only trace that the xattr exists).
_EMPTY_VALUE_SKIPPED = _EMPTY_VALUE_REPORTED | {b"hdrcharset", b"size"}
# The keywords whose value is a C string to GNU tar 1.35, cut at its first NUL as an
# ``L`` or ``K`` payload and a header field are. The cut comes before the empty-value
# rule, so a ``path`` that is empty after it is skipped and the value in force stays.
_C_STRING_KEYS = frozenset(
    (b"path", b"GNU.sparse.name", b"linkpath", b"uname", b"gname")
)


@dataclass(frozen=True, slots=True)
class PaxValue:
    """One PAX record's value, with whether its block declared ``hdrcharset=BINARY``
    (then a name value has no declared encoding; otherwise it is UTF-8)."""

    value: bytes
    binary: bool


@dataclass(slots=True)
class PaxRecords:
    """One PAX block's records.

    ``values`` holds the last value of each key, or the first with ``first_wins``
    (:func:`parse_pax_records`). ``sparse_offsets`` and
    ``sparse_numbytes`` hold the ``GNU.sparse.offset`` and ``GNU.sparse.numbytes``
    values in order: a PAX sparse 0.0 map is the only record order that matters.
    """

    values: dict[bytes, PaxValue]
    sparse_offsets: list[bytes]
    sparse_numbytes: list[bytes]
    # Keys set more than once in the block, apart from the sparse 0.0 map's, each
    # once (a dict, so a block of one key repeated holds one entry).
    repeated: dict[bytes, None]
    # Keys of _C_STRING_KEYS whose value held a NUL and was cut there, and keys
    # holding a NUL themselves, each once.
    nul_cut: dict[bytes, None]
    # Keys of _EMPTY_VALUE_REPORTED whose empty value was skipped and is the
    # block's last record of that key, each once.
    emptied: dict[bytes, None]
    # Keys whose value holds a record after a newline (_RECORD_AFTER_NEWLINE), outside
    # _NEWLINE_ALLOWED_PREFIXES, or that hold a newline themselves, each once.
    newlines: dict[bytes, None]


# The keywords whose values real writers fill with newlines: extended attributes and
# ACLs hold arbitrary bytes or lines (GNU tar --xattrs, star, libarchive).
_NEWLINE_ALLOWED_PREFIXES = (b"SCHILY.xattr.", b"LIBARCHIVE.xattr.", b"SCHILY.acl.")
# A line inside a value that reads as a record of its own, "12 size=512", to a reader
# that splits the records on lines. The whitespace and the sign are what int() and
# strtol() accept before the length. A newline with no such line after it is ordinary:
# GNU tar writes one for a file whose name holds it, and a comment can have several
# lines.
_RECORD_AFTER_NEWLINE = re.compile(rb"\n[ \t\r\v\f]*\+?[0-9]+[ \t][^=\n]*=")
# The PAX sparse 0.0 map repeats these two keys by design.
_SPARSE_MAP_KEYS = frozenset((b"GNU.sparse.offset", b"GNU.sparse.numbytes"))
# The PAX numbers LEADING_ZERO reports: the ones that frame a member or give its listed
# size. A sparse map's offsets and lengths are left out: the walk checks that the
# chunks sum to the stored size, so a map read as octal cannot frame anything, and no
# case of tar-minefield (whose F26 is about size) covers them.
_LEADING_ZERO_KEYS = (b"size", b"GNU.sparse.size", b"GNU.sparse.realsize")
# Keys that name or frame one member, which a global header applies to every member.
_MEMBER_KEYS = (b"path", b"linkpath", b"size")


class Ambiguity(Enum):
    """Header shapes no known writer produces, on which readers disagree. The walk
    reads each as GNU tar 1.35 does; the reader reports it (``MEMBER_HEADER_AMBIGUOUS``).
    """

    # A GNU long name (or link name) read for a member whose name (or link target)
    # came from a PAX record after all: its own or a global path, its GNU.sparse.name,
    # or a linkpath. GNU tar uses the PAX record, tarfile the one that comes first.
    BOTH_FAMILIES = "both_families"
    # One field set twice for one member: two L or two K headers, a PAX key twice in
    # one block, or two x headers (field b"x"; GNU tar drops all but the last, tarfile
    # merges them). GNU tar keeps the last (the first in a global header), tarfile the
    # first L.
    REPEATED = "repeated"
    # A global header carrying path, linkpath or size: every later member gets it.
    GLOBAL_MEMBER_FIELD = "global_member_field"
    # A PAX string value holding a NUL byte: GNU tar cuts it there, tarfile does not.
    NUL_IN_VALUE = "nul_in_value"
    # A global header that drops a key an earlier global header set (one entry per
    # key; the reader folds them into one report):
    # GNU tar replaces the global records, tarfile and POSIX merge them.
    GLOBAL_REPLACED = "global_replaced"
    # GNU long headers (L or K) and an x header in one member's chain, in either
    # order, when BOTH_FAMILIES is not reported on the member: any BOTH_FAMILIES,
    # on path or linkpath, already names the mix and stands in for this one. To a
    # reader that knows only PAX, an L header is a member of an unknown type, so the
    # x header's records (a size among them) apply to it, not to the member.
    MIXED_CHAIN = "mixed_chain"
    # A global header between an x or L header and the member it extends. GNU tar
    # applies the x or L header to the member; a reader can apply it to the global
    # header instead, and the member keeps its header's name.
    GLOBAL_IN_CHAIN = "global_in_chain"
    # An x header's last record of path or a number (_EMPTY_VALUE_REPORTED) with an
    # empty value, which is skipped: POSIX has it delete a field, and readers disagree
    # on which. GNU tar keeps the value in force before it (and reports an empty
    # number as invalid).
    EMPTY_VALUE = "empty_value"
    # A PAX size or sparse size (_LEADING_ZERO_KEYS) with a leading zero, such as 0777:
    # 777 to GNU tar and POSIX, 511 to a reader that takes it as octal, as the
    # header's numbers are.
    LEADING_ZERO = "leading_zero"
    # A member header's size, name, prefix or linkname field, or an extended
    # header's size (field "x size", "L size", ...), with bytes after the NUL or
    # blank that ends it. GNU tar ignores them; a reader that skips the blank in
    # "000000 1000" reads a size of 512 and the next header as data. Only a member
    # field the member uses counts: not a name or size an extended header overrode.
    FIELD_TAIL = "field_tail"
    # A size in the header of a directory or link, when the block after it is a
    # header (member or extended): GNU tar reads that header next, a reader that
    # skips the size reads it as data and loses the member.
    SIZE_ON_NO_DATA = "size_on_no_data"
    # A header whose checksum matches only the signed sum of its bytes, as SunOS 4 and
    # Ultrix tars wrote it (field "chksum"). GNU tar accepts it; a reader that takes
    # the POSIX unsigned sum refuses the header, or skips to the next one and frames
    # every member after it differently (tar-minefield F06).
    SIGNED_CHECKSUM = "signed_checksum"
    # The POSIX magic with a version other than "00" or NULs (field "version"). GNU
    # tar reads it as ustar and joins the prefix; a reader that takes it as v7 drops
    # the prefix and names the member differently (tar-minefield F11).
    MAGIC_VERSION = "magic_version"
    # A PAX value other than an extended attribute's or an ACL's
    # (_NEWLINE_ALLOWED_PREFIXES) with a line that looks like a record after a newline
    # (_RECORD_AFTER_NEWLINE). Records are framed by their length, so it is part of the
    # value; a reader that splits records on lines reads another record, a path or a
    # size (tar-minefield F13, F28). Any newline inside a keyword is this shape too.
    NEWLINE_IN_VALUE = "newline_in_value"


def _record_ambiguities(
    records: PaxRecords, found: list[tuple[Ambiguity, bytes]], *, is_global: bool
) -> None:
    """Add one PAX block's ambiguities to ``found``."""
    values = records.values
    found += [(Ambiguity.REPEATED, key) for key in records.repeated]
    found += [(Ambiguity.NUL_IN_VALUE, key) for key in records.nul_cut]
    found += [(Ambiguity.NEWLINE_IN_VALUE, key) for key in records.newlines]
    if is_global:
        found += [
            (Ambiguity.GLOBAL_MEMBER_FIELD, key)
            for key in _MEMBER_KEYS
            if key in values
        ]
        return
    # In a global header an empty value is how POSIX unsets a global record, and a
    # global size is GLOBAL_MEMBER_FIELD already.
    # A value empty only after the NUL cut is NUL_IN_VALUE: the record is not empty.
    found += [
        (Ambiguity.EMPTY_VALUE, key)
        for key in records.emptied
        if key not in records.nul_cut
    ]
    for key in _LEADING_ZERO_KEYS:
        number = values.get(key)
        if number is not None and len(number.value) > 1 and number.value[:1] == b"0":
            found.append((Ambiguity.LEADING_ZERO, key))


def parse_pax_records(
    data: bytes,
    *,
    binary_default: bool,
    first_wins: bool = False,
    charge: Charge | None = None,
) -> PaxRecords:
    """Parse ``"<length> <key>=<value>\\n"`` records.

    ``length`` is decimal and counts the whole record, itself and the newline
    included; it must land on the newline. Parsing stops at a NUL byte where a record
    would start, which is the block padding. ``hdrcharset`` in the same block applies
    to every name value in it (POSIX); ``binary_default`` is the global one in force.
    Raises :class:`CorruptionError` on a record that does not parse.

    A repeated key keeps one value, so a block of many records of one key holds no
    object per record: the last one, as GNU tar 1.35 applies a member's records in
    order, or the first with ``first_wins``, as it applies a global header's (it
    keeps them in a list it prepends to). An empty value is read as GNU tar reads it
    (``_EMPTY_VALUE_SKIPPED``): an empty ``path``, number or ``hdrcharset`` is left
    out, so the value in force before it stays (GNU tar skips an empty ``path`` and
    reports an empty number as invalid), an empty ``size`` is
    :class:`CorruptionError` (GNU tar reports it as "invalid size=", and the size
    frames the member), and any other keyword is stored empty: ``linkpath``,
    ``uname`` and ``gname`` become empty, and a ``GNU.sparse.*`` or vendor record is
    kept. The keywords in ``_C_STRING_KEYS`` are cut at their first NUL before
    that rule applies. ``hdrcharset`` is kept by the same rule as any key, and the one
    kept decides whether the block's names are binary.

    ``charge``, when given, is called with ``PAX_KEYWORD_BYTES`` for each distinct
    keyword as it is first read, before the parse keeps anything for it.
    """
    raw: dict[bytes, bytes] = {}
    offsets: list[bytes] = []
    numbytes: list[bytes] = []
    repeated: dict[bytes, None] = {}
    nul_cut: dict[bytes, None] = {}
    emptied: dict[bytes, None] = {}
    newlines: dict[bytes, None] = {}
    seen: set[bytes] = set()
    pos = 0
    end = len(data)
    while pos < end and data[pos] != 0:
        match = _PAX_LENGTH.match(data, pos)
        if match is None:
            raise CorruptionError(
                f"TAR PAX header has a malformed record at byte {pos}"
            )
        length = int(match.group(1))
        record_end = pos + length
        # The shortest record is "5 x=\n".
        if length < 5 or record_end > end or data[record_end - 1] != 0x0A:
            raise CorruptionError(
                f"TAR PAX header has a record at byte {pos} whose length {length} "
                f"does not end on a newline"
            )
        key, equals, value = data[match.end() : record_end - 1].partition(b"=")
        if not key or not equals:
            raise CorruptionError(
                f"TAR PAX header has a record at byte {pos} with no key"
            )
        if charge is not None and key not in seen:
            charge(PAX_KEYWORD_BYTES, "a PAX keyword")
        # A newline in the keyword is the same smuggled record one byte earlier: a
        # reader that splits on lines reads what follows it as another record. The
        # allow-list is for values only; no keyword holds one.
        if 0x0A in key or (
            0x0A in value
            and not key.startswith(_NEWLINE_ALLOWED_PREFIXES)
            and _RECORD_AFTER_NEWLINE.search(value)
        ):
            newlines[key] = None
        # A NUL in the keyword: a reader that cuts the keyword there reads another
        # key (path\0junk as path). The whole keyword is kept.
        if 0 in key:
            nul_cut[key] = None
        if key in _C_STRING_KEYS and 0 in value:
            value = _cut_nul(value)
            nul_cut[key] = None
        if key == b"GNU.sparse.offset":
            offsets.append(value)
        elif key == b"GNU.sparse.numbytes":
            numbytes.append(value)
        pos = record_end
        # Every record of a key after its first counts, an empty one too: one key
        # set twice in one header is REPEATED whichever value wins.
        if key in seen and key not in _SPARSE_MAP_KEYS:
            repeated[key] = None
        seen.add(key)
        if not value and key in _EMPTY_VALUE_SKIPPED:
            if key == b"size":
                raise CorruptionError(
                    f"TAR PAX header has an empty size record at byte "
                    f"{pos - length}: the size frames the member's data"
                )
            if key in _EMPTY_VALUE_REPORTED:
                emptied[key] = None
            continue
        # The sparse 0.0 map repeats its keys by design: not reported above, but the
        # value kept still follows first_wins like any other key.
        if key in raw and first_wins:
            continue
        # A value stored after an empty record of its key is the one in force, so the
        # empty record no longer kept an earlier value.
        emptied.pop(key, None)
        raw[key] = value
    # hdrcharset follows the block's own rule (last in x, first in g) like any key,
    # and an empty one is skipped like any other empty value.
    hdrcharset = raw.get(b"hdrcharset")
    binary = binary_default if hdrcharset is None else hdrcharset == b"BINARY"
    # Each value is replaced in place, so the dict is never held twice.
    values = cast("dict[bytes, PaxValue]", raw)
    for key, value in raw.items():
        values[key] = PaxValue(value, binary)
    return PaxRecords(values, offsets, numbytes, repeated, nul_cut, emptied, newlines)


_SHOWN_CHARACTERS = 40


def shown_value(value: bytes | str) -> str:
    """``value`` quoted for a message, cut to 40 characters with ``...`` inside the
    quotes when longer, so a cut value never reads as a complete one. A byte that is
    not printable ASCII shows as one backslash escape, as ``bytes`` repr writes it."""
    cut = len(value) > _SHOWN_CHARACTERS
    # repr of the cut bytes escapes each byte once; the b prefix is dropped.
    shown = (
        repr(value[:_SHOWN_CHARACTERS])[1:]
        if isinstance(value, bytes)
        else repr(value[:_SHOWN_CHARACTERS])
    )
    return shown[:-1] + "..." + shown[-1] if cut else shown


def _pax_decimal(text: bytes) -> int | None:
    """A PAX decimal number (ASCII digits only), or ``None`` when ``text`` is not one
    or has more than 20 significant digits, past any ``uintmax_t``.

    The digit count is checked before ``int()``, which refuses more than 4300 digits
    with a builtin ``ValueError`` (``sys.int_max_str_digits``). GNU tar reads the
    value with ``strtoumax``: leading zeros are allowed, and a longer number is out
    of range.
    """
    if not text.isdigit():
        return None
    significant = text.lstrip(b"0")
    if len(significant) > PAX_NUMBER_DIGITS:
        return None
    return int(significant) if significant else 0


def _pax_int(records: Mapping[bytes, PaxValue], key: bytes, name: str) -> int | None:
    """The PAX record ``key`` as a size or offset, or ``None`` when it is absent or
    empty. ``name`` is the member's, already quoted. A value that is not a number,
    or one past :data:`MAX_OFFSET`, is :class:`CorruptionError`."""
    entry = records.get(key)
    if entry is None or not entry.value:
        return None
    text = entry.value
    if not text.isdigit():
        raise CorruptionError(
            f"TAR PAX record {key.decode()} is not a number: {shown_value(text)}"
        )
    value = _pax_decimal(text)
    if value is None or value > MAX_OFFSET:
        raise CorruptionError(
            f"TAR PAX {key.decode()} {shown_value(text)} of {name} is past any "
            "file's size"
        )
    return value


def _sparse_major_1_or_more(major: PaxValue | None) -> bool:
    """Whether a ``GNU.sparse.major`` value is a number of 1 or more.

    Read from the digits, not through ``int()``: a value of thousands of digits is still
    a version of 1 or more, and ``int()`` refuses one past Python's digit limit."""
    if major is None:
        return False
    value = major.value
    return value.isdigit() and value.strip(b"0") != b""


# ------------------------------------------------------------------------ sparse maps


@dataclass(slots=True)
class SparseMap:
    """A sparse member's chunks: ``offsets[i]`` is where chunk ``i`` sits in the
    logical file, ``lengths[i]`` how many stored bytes it holds. Chunks are stored
    one after another in the data area, in this order."""

    offsets: array[int]
    lengths: array[int]

    def __len__(self) -> int:
        return len(self.offsets)

    @classmethod
    def from_pairs(cls, pairs: list[int]) -> SparseMap:
        assert len(pairs) % 2 == 0, "a sparse map is (offset, length) pairs"
        try:
            return cls(array("q", pairs[0::2]), array("q", pairs[1::2]))
        except OverflowError:
            # The parsers refuse such a number with a better message first.
            raise CorruptionError(
                "TAR sparse map has an entry past any file's size"
            ) from None


Charge = Callable[[int, str], None]
"""``charge(nbytes, what)``: count ``nbytes`` of retained header text against the
member's budget, raising :class:`ResourceLimitError` when it is spent. ``what`` names
the cost for the message."""


def _map_number(item: bytes, name: str, what: str) -> int:
    """One decimal number of a PAX sparse map. ``name`` is already quoted."""
    if not item.isdigit() or len(item) > PAX_NUMBER_DIGITS:
        raise CorruptionError(
            f"TAR sparse map of {name} ({what}) has a bad number: {shown_value(item)}"
        )
    value = int(item)
    if value > MAX_OFFSET:
        raise CorruptionError(
            f"TAR sparse map of {name} ({what}) has {value}, past any file's size"
        )
    return value


def _parse_map_numbers(text: bytes, name: str, *, what: str) -> list[int]:
    return [_map_number(item, name, what) for item in text.split(b",")]


def sparse_map_0_1(value: bytes, name: str, charge: Charge) -> SparseMap:
    """PAX sparse 0.1: ``GNU.sparse.map`` is ``offset,numbytes,offset,numbytes...``.

    The entry count is charged from the comma count before any number is parsed.
    """
    commas = value.count(b",")
    if commas % 2 == 0:
        raise CorruptionError(
            f"TAR sparse map of {name} (GNU.sparse.map) has an odd count of numbers"
        )
    charge(((commas + 1) // 2) * SPARSE_ENTRY_BYTES, "sparse map")
    return SparseMap.from_pairs(_parse_map_numbers(value, name, what="GNU.sparse.map"))


def sparse_map_0_0(
    offsets: list[bytes], lengths: list[bytes], name: str, charge: Charge
) -> SparseMap:
    """PAX sparse 0.0: the values of the repeated ``GNU.sparse.offset`` /
    ``GNU.sparse.numbytes`` records, in order. Charged from the record count before
    parsing."""
    if len(offsets) != len(lengths):
        raise CorruptionError(
            f"TAR sparse map of {name} (GNU.sparse.offset/numbytes) has "
            f"{len(offsets)} offsets and {len(lengths)} lengths"
        )
    charge(len(offsets) * SPARSE_ENTRY_BYTES, "sparse map")
    pairs: list[int] = []
    for offset, length in zip(offsets, lengths, strict=True):
        # One number per record: a comma is not a separator here.
        pairs.append(_map_number(offset, name, "GNU.sparse.offset"))
        pairs.append(_map_number(length, name, "GNU.sparse.numbytes"))
    return SparseMap.from_pairs(pairs)


def read_sparse_map_1_0(
    read: Callable[[int], bytes], stored_size: int, name: str, charge: Charge
) -> tuple[SparseMap, int]:
    """PAX sparse 1.0: the map is decimal lines at the start of the data area — the
    entry count, then an offset and a length per entry — padded to a whole block.

    ``read(n)`` reads the data area from its start. Returns the map and how many bytes
    of the data area it takes (whole blocks); the chunks start there. The count is
    charged before the entries are read.
    """
    buffer = bytearray()
    consumed = 0
    numbers: list[int] = []
    wanted: int | None = None

    def next_number() -> int:
        nonlocal consumed
        while True:
            newline = buffer.find(b"\n")
            if newline >= 0:
                item = bytes(buffer[:newline])
                del buffer[: newline + 1]
                return _map_number(item, name, "1.0")
            if len(buffer) > PAX_NUMBER_DIGITS:
                raise CorruptionError(
                    f"TAR sparse map of {name} (1.0) has a number longer than "
                    f"{PAX_NUMBER_DIGITS} digits"
                )
            if consumed + BLOCKSIZE > stored_size:
                raise CorruptionError(
                    f"TAR sparse map of {name} (1.0) runs past the member's data"
                )
            block = read(BLOCKSIZE)
            if len(block) < BLOCKSIZE:
                raise TruncatedError(
                    f"TAR archive is truncated inside the sparse map of {name}"
                )
            consumed += BLOCKSIZE
            buffer.extend(block)

    wanted = next_number()
    charge(wanted * SPARSE_ENTRY_BYTES, "sparse map")
    for _ in range(2 * wanted):
        numbers.append(next_number())
    return SparseMap.from_pairs(numbers), consumed


def validate_sparse_map(
    sparse: SparseMap, size: int, stored: int, name: str
) -> CorruptionError | UnsupportedFeatureError | None:
    """The error opening this sparse member must raise, or ``None``.

    ``size`` is the logical size, ``stored`` the bytes the data area holds for the
    chunks (the 1.0 map's own blocks excluded). ``name`` goes into the message as it
    is, so the caller passes it through ``quoted()``. Damage is
    :class:`CorruptionError`: a logical size that is negative or past
    :data:`MAX_OFFSET` (no caller passes a negative one today, since the header and
    PAX parsers refuse it; the check keeps a future caller from slipping one
    through), a negative entry, a chunk past the logical size, or chunks that do not
    add up to exactly the stored bytes (more would read the next header as data;
    fewer leaves bytes inside the member that nothing names, DR-3). A map whose
    chunks are out of order or overlap is valid data archivey will not serve:
    ``tarfile`` stitched such chunks into the wrong bytes, and serving them in
    logical order in a forward pass would buffer up to the logical size. It is
    :class:`UnsupportedFeatureError`, and only when the map has no damage. An empty
    entry is exempt from the order check: GNU tar ends a map with ``(realsize, 0)``
    when the file ends in a hole.
    """
    if not 0 <= size <= MAX_OFFSET:
        return CorruptionError(
            f"TAR sparse member {name} has a logical size of {size} bytes, "
            "negative or past any file's size"
        )
    total = 0
    previous_end = 0
    unordered: UnsupportedFeatureError | None = None
    for offset, length in zip(sparse.offsets, sparse.lengths, strict=True):
        if offset < 0 or length < 0:
            return CorruptionError(
                f"TAR sparse map of {name} has a negative entry "
                f"(offset {offset}, {length} bytes)"
            )
        if offset + length > size:
            return CorruptionError(
                f"TAR sparse map of {name} has a chunk at offset {offset} "
                f"({length} bytes) that ends past the member's size of {size} bytes"
            )
        if length:
            if offset < previous_end and unordered is None:
                unordered = UnsupportedFeatureError(
                    f"TAR sparse map of {name} is out of order or overlapping: a chunk "
                    f"at offset {offset} starts before the previous chunk ends at "
                    f"{previous_end}"
                )
            previous_end = max(previous_end, offset + length)
        total += length
    if total != stored:
        return CorruptionError(
            f"TAR sparse map of {name} accounts for {total} bytes of data, but the "
            f"member stores {stored}"
        )
    return unordered


# --------------------------------------------------------------------------- entries


@dataclass(slots=True)
class TarEntry:
    """One member, after its extended headers are applied.

    ``data_offset`` is where its stored bytes start in the stream and ``stored_size``
    how many there are (exact, before block padding). For a sparse member these are
    the chunks alone: an old GNU map's extension blocks and a PAX 1.0 map come before
    ``data_offset``. ``size`` is the logical size: the same as ``stored_size`` except
    for a sparse member.
    """

    header: HeaderBlock
    header_offset: int  # where the first header of the member's chain starts
    data_offset: int
    stored_size: int
    size: int
    name: bytes
    name_source: NameSource
    name_binary: bool  # a PAX name under hdrcharset=BINARY: no declared encoding
    linkname: bytes | None
    linkname_source: NameSource | None
    linkname_binary: bool
    uname: bytes
    uname_pax: PaxValue | None
    gname: bytes
    gname_pax: PaxValue | None
    uid: int
    gid: int
    # The PAX records in force: the global records, then the member's own on top.
    # Shared, read-only, between members that have none of their own.
    pax: Mapping[bytes, PaxValue]
    has_own_pax: bool
    # An AREGTYPE (NUL), REGTYPE (0) or CONTTYPE (7) entry whose final name ends in
    # "/": a directory, as GNU tar reads it (7-Zip agrees for NUL and 0). Its
    # declared size is a real data area (the typeflag carries data), which the
    # reader lists and reports.
    old_style_directory: bool
    # Set only for a member type that carries data: sparse records on a link,
    # device, FIFO or directory leave both None.
    sparse_format: SparseFormat | None = None
    sparse: SparseMap | None = None
    # Set only for a link whose size field or PAX size declares blocks that the walk
    # took as its data (see LinkData). ``size`` keeps the declared byte count;
    # ``stored_size`` is 0, since nothing delivers the bytes.
    link_data: LinkData | None = None
    # Header shapes no known writer produces in this member's chain, each once, with
    # the PAX key or name field involved (b"path" for an L header, b"linkpath" for K).
    ambiguities: tuple[tuple[Ambiguity, bytes], ...] = ()
    # Where the first header of the chain that failed its checksum starts, when the
    # walk followed it (``TarWalker._follow_damaged``); ``None`` for a clean chain.
    damaged_header: int | None = None

    @property
    def typeflag(self) -> bytes:
        return self.header.typeflag

    def span(self) -> TarSpan:
        """The fields a reader needs after listing: where the data is and how to
        read it. Kept in place of the entry, which holds the parsed header, names
        and PAX records (~500 bytes a member) that the member no longer needs."""
        return TarSpan(
            self.header.typeflag,
            self.data_offset,
            self.stored_size,
            self.size,
            self.sparse,
            self.damaged_header,
        )

    @property
    def data_end(self) -> int:
        """Where the next header starts."""
        return self.data_offset + _round_up(self.stored_size)


@dataclass(slots=True)
class TarSpan:
    """A member's data area, as :meth:`TarEntry.span` keeps it after listing.

    The fields mean what they mean on :class:`TarEntry`.
    """

    typeflag: bytes
    data_offset: int
    stored_size: int
    size: int
    sparse: SparseMap | None
    damaged_header: int | None = None


def _field_tails(block: bytes, entry: TarEntry) -> list[tuple[Ambiguity, bytes]]:
    """FIELD_TAIL for each of the member header's size, name, prefix and linkname
    fields that has bytes after the NUL or blank that ends it, and that the member
    uses (a name or size an extended header overrode does not count). The walk calls
    it only when a check inline at its call site, which every member pays for, finds
    a field that may have a tail or a link name to look at.

    A name field (``name``, ``linkname``, and ``prefix`` under the ustar magic, which
    is the only one that joins it) has a tail when it still holds a NUL once its
    trailing NULs go: a blank is a byte of a name, so a blank after the NUL counts.
    The access and change times star and npm store at the end of ``prefix`` are not a
    tail (:func:`_prefix_has_tail`).
    """
    found = []
    if _size_has_tail(block) and b"size" not in entry.pax:
        found.append((Ambiguity.FIELD_TAIL, b"size"))
    if entry.name_source is NameSource.HEADER:
        if b"\x00" in block[0:100].rstrip(b"\x00"):
            found.append((Ambiguity.FIELD_TAIL, b"name"))
        if block[257:263] == POSIX_MAGIC and _prefix_has_tail(block):
            found.append((Ambiguity.FIELD_TAIL, b"prefix"))
    if entry.linkname_source is NameSource.HEADER and b"\x00" in block[157:257].rstrip(
        b"\x00"
    ):
        found.append((Ambiguity.FIELD_TAIL, b"linkname"))
    return found


def _prefix_has_tail(block: bytes) -> bool:
    """Whether a ustar header's prefix field has bytes after the NUL that ends it.

    Two times in the field's last 24 bytes, past a prefix that ended before them, are
    star's layout and no tail: every reader ends the prefix at its NUL.
    """
    prefix = block[345:500]
    kept = prefix[:_STAR_PREFIX_LENGTH]
    if kept.endswith(b"\x00") and _STAR_TIMES.fullmatch(prefix, _STAR_PREFIX_LENGTH):
        prefix = kept
    return b"\x00" in prefix.rstrip(b"\x00")


def _size_has_tail(block: bytes) -> bool:
    """Whether a header block's size field has bytes other than NULs and blanks after
    the NUL or blank that ends its digits.

    The size parsed, so stripped of the NULs and blanks around it, it is all digits
    unless a tail follows them, or it is base-256 (first byte 0x80 or 0xFF).
    """
    digits = block[124:136].strip(_NO_DIGIT)
    return bool(digits) and block[124] < 0x80 and not digits.isdigit()


def _round_up(n: int) -> int:
    return (n + BLOCKSIZE - 1) // BLOCKSIZE * BLOCKSIZE


def carries_data(typeflag: bytes) -> bool:
    return typeflag not in NO_DATA_TYPES


# --------------------------------------------------------------------------- walker


class LinkData(Enum):
    """What the walk did with the blocks a link header's size declares."""

    # The block after the header is not a member header: the declared blocks were
    # skipped and the walk went on from their end. When they are all zeros and no
    # member header follows them, the walk then ends on their first block
    # (TarWalker._end_at_zero_span).
    SKIPPED = "skipped"
    # The block after the header is a zero block and every byte from there to the end
    # of the archive is zero, fewer bytes than the size declares: the zero block ends
    # the walk, as a trailer after a header whose blocks were never written.
    ENDS_ARCHIVE = "ends_archive"
    # A PAX ``size`` declared the blocks. GNU tar skips them whatever they hold, so
    # the walk did too, without looking at the block after the header.
    FRAMED = "framed"


class TarEndKind(Enum):
    """Why a walk stopped."""

    ZERO_BLOCK = "zero_block"  # the first block of an end-of-archive marker
    REJECTED = "rejected"  # a full block, or a chain of headers, that does not parse
    ABSENT = "absent"  # the stream ended exactly where a header should start
    SHORT = "short"  # the stream ended inside a header block


@dataclass(frozen=True, slots=True)
class TarEnd:
    """Why a walk stopped, and where. ``reason`` says why a header was rejected, or
    names the extended header that a zero block left with no member;
    ``observed_bytes`` is how much of a short block the stream held."""

    kind: TarEndKind
    offset: int
    reason: str = ""
    observed_bytes: int = 0


Budget = tuple[int, int] | None
"""``(bytes left, cap)`` of ``max_metadata_bytes`` for one member's headers, or
``None`` for no limit."""

MakeRoom = Callable[[int, int], int]
"""``make_room(nbytes, offset)``: free at least ``nbytes`` of what the listing
retains, dropping only what lies past ``offset``, where the chain being parsed
starts; returns the bytes freed, fewer when nothing more lies past it."""


class _Charger:
    """The :data:`Charge` of one member: its extended headers and sparse map draw on
    one budget. The limit message names the member once :meth:`name_member` has
    given its name, and "a TAR member" before.

    ``lacks`` is set for a chain a salvage search found
    (:meth:`TarWalker._ends_before`):
    see :meth:`claim`. ``make_room`` (:data:`MakeRoom`), with ``at`` where the
    chain starts, is asked to free what a charge lacks before it is refused."""

    __slots__ = (
        "_at",
        "_lacks",
        "_make_room",
        "_name",
        "_owner",
        "_raw_name",
        "cap",
        "left",
    )

    def __init__(
        self,
        budget: Budget,
        lacks: Callable[[int], bool] | None = None,
        make_room: MakeRoom | None = None,
        at: int = 0,
        owner: object | None = None,
    ) -> None:
        self._owner = owner
        self.left, self.cap = budget if budget is not None else (-1, -1)
        self._name: str | None = "a TAR member"
        self._raw_name = b""
        self._lacks = lacks
        self._make_room = make_room
        self._at = at

    @property
    def name(self) -> str:
        """The member's name, quoted for a message. Quoted on first use: most members
        never need it."""
        if self._name is None:
            self._name = quoted(self._raw_name.decode("utf-8", "surrogateescape"))
        return self._name

    def name_member(self, raw_name: bytes) -> None:
        self._raw_name = raw_name
        self._name = None

    def __call__(self, nbytes: int, what: str) -> None:
        if self.cap < 0:
            return
        if nbytes > self.left and self._make_room is not None:
            self.left += self._make_room(nbytes - self.left, self._at)
        if nbytes > self.left:
            raise own_refusal(
                ResourceLimitError(
                    f"Listing limit reached: max_metadata_bytes={self.cap} ({what} of "
                    f"{self.name} weighs {nbytes} bytes, {max(self.left, 0)} left)"
                ),
                self._owner,
            )
        self.left -= nbytes

    def claim(
        self, nbytes: int, what: str, *, needs: int, within: int | None = None
    ) -> None:
        """Charge ``nbytes`` for ``what``, which a header claims and which needs the
        stream to hold at least the bytes before offset ``needs`` (and, for a map
        in a member's data area, no more than that area, which ends at ``within``).

        In a chain a salvage search found, the header's numbers may be noise. When
        the charge fails and the claim cannot be held (``needs`` past ``within``,
        or past where the walk knows the stream ends), the chain names no member:
        :class:`TruncatedError`, which the search passes over as any found chain
        that does not parse. Anywhere else, and when the walk cannot tell without
        reading, the limit stays a limit, as in the default walk. That is decided
        before anything is dropped to make room for the claim.
        """
        lacks = self._lacks
        if (
            0 <= self.cap
            and self.left < nbytes
            and lacks is not None
            and ((within is not None and needs > within) or lacks(needs))
        ):
            raise TruncatedError(
                f"TAR archive: {what} of {self.name}, found by salvage's header "
                f"search, needs data up to offset {needs}, more than the archive "
                "holds there"
            )
        self(nbytes, what)


class _Chain:
    """One member's chain of headers, as :meth:`TarWalker._next_entry` reads it.

    The extended headers before a member header describe that member: ``L`` and
    ``K`` give a long name and link name, ``x`` the member's own PAX records. Each
    one read sets its field here. :meth:`TarWalker._resolve` then applies them to
    the member header. A global ``g`` header changes the walker's global records
    instead.
    """

    __slots__ = (
        "ambiguities",
        "damage",
        "extended_at",
        "long_link",
        "long_name",
        "note",
        "own",
        "pending",
        "sparse_numbytes",
        "sparse_offsets",
        "start",
        "x_seen",
    )

    def __init__(self, start: int) -> None:
        self.start = start  # where the chain's first header starts
        # The member's own PAX records, from its last x header.
        self.own: dict[bytes, PaxValue] = {}
        # This member's PAX sparse 0.0 map records, in order, from its last x header.
        self.sparse_offsets: list[bytes] = []
        self.sparse_numbytes: list[bytes] = []
        # The data of the last L and K headers, cut at the first NUL.
        self.long_name: bytes | None = None
        self.long_link: bytes | None = None
        self.x_seen = False
        # Where the last extended header other than a global one starts, once there
        # is one: the chain must then end in a member header. A global header
        # describes no member, so it starts no chain.
        self.extended_at: int | None = None
        # The header shapes found so far (TarEntry.ambiguities), in order, repeats
        # included.
        self.ambiguities: list[tuple[Ambiguity, bytes]] = []
        # The first header in the chain that failed its checksum and that the walk
        # followed: its offset, why it failed, ``extended_at`` as it stood before it,
        # which is what a stop there reports (TarWalker._stop_at_damage), and whether
        # it is an extended header rather than the member header.
        self.damage: tuple[int, str, int | None, bool] | None = None
        # Whether the last header read failed its checksum and still waits for the
        # block its size points at to confirm it.
        self.pending = False
        # Added to the stop's reason: why a forward-only walk (a pipe, or a file
        # opened with streaming=True) could not check the header after.
        self.note = ""


@dataclass(frozen=True)
class GlobalRecords:
    """The PAX global records in force at one point of a walk
    (:meth:`TarWalker.global_records`). A global header replaces the walker's
    dictionary rather than changing it (``_apply_global``), so holding these
    references keeps the records as they were. The walk's per-chain record
    (``chain_records``) depends on this too: :meth:`TarWalker._next_entry` keeps it
    while the references are the same."""

    records: dict[bytes, PaxValue]
    view: Mapping[bytes, PaxValue]
    binary: bool


@dataclass(frozen=True)
class SearchSpace:
    """Where a salvage search at some offset of the walk's stream runs: the offset
    space of the stream segment that offset is in (salvage step 6, design §5).

    A compressed TAR whose stream a damaged unit split into segments is walked in one
    offset space (``codecs.segmented.SegmentedStream``): segment 1 at the decoded
    stream's own offsets, each later one from an ``origin`` of its own. A search's
    records and its search position count from that origin, in ``segment``;
    ``known`` says whether that is the decoded stream's own offset
    (``RegionSkippedContext.decoded_offset_known``). ``phase`` is where the 512-byte
    blocks fall, as an offset from the origin modulo 512, or ``None`` while it is not
    proven: the bytes lost before a later segment have no known size, so its first
    search runs at every byte offset (:func:`tar_unaligned_header_search`) and the
    walk realigns to a header that makes a member, for the chain it starts. ``end``
    is where the segment's offsets end: a size that points past it points past the
    segment's bytes, whatever segment is mounted there (:meth:`TarWalker._seek`). A
    stream that is not segmented (``TarWalker.spaces`` is ``None``) has the default
    space: origin 0, phase 0, no end. Segment 1 of a segmented stream has origin 0 and
    phase 0, and its ``end``."""

    origin: int = 0
    segment: int | None = None
    phase: int | None = 0
    known: bool = True
    end: int | None = None


_ONE_SPACE = SearchSpace()


class TarWalker:
    """Walks the headers of one TAR byte stream, one member per :meth:`next_entry`.

    ``seekable`` walks skip a member's data with a seek; forward-only walks read
    through it in steps, so the cost is the bytes the archive holds, not the size a
    header declares. Both read the declared span of a link header whose first block
    is zero (:meth:`_place_link_data`), once and bounded the same way. The walker
    owns the stream position between calls: a caller that reads member data on a
    seekable stream may move it freely (each call seeks back), and on a forward-only
    stream reads through :meth:`open_data`, whose reads the walker counts.
    """

    def __init__(
        self,
        stream: BinaryIO,
        *,
        seekable: bool,
        end: int | None = None,
        source_seekable: bool = False,
        restarts: RestartPoints | None = None,
        owner: object | None = None,
        counts_exactly: bool = True,
    ) -> None:
        self._stream = stream
        self._seekable = seekable
        # What a member's header budget stamps its refusal with: the reader's
        # refusal stamp (``NestDraws.refusal_stamp``, ``callback_scope.own_refusal``).
        self._owner = owner
        # Why a forward-only walk could not check the header after a damaged member:
        # a source that can seek is read past the damage without streaming=True, any
        # other once it is saved to a file.
        self._hold_note = (
            _STREAMING_HOLD_NOTE if source_seekable else _FORWARD_HOLD_NOTE
        )
        # The codec stream's restart points (bgzip, Seekable Zstandard): a move past
        # the window that one lets skip decoding seeks, and keeps nothing behind.
        self._restarts = restarts
        # False over a codec whose damage can shift the bytes after it
        # (``salvage_segments.counts_exactly``): a header may then lie at any offset.
        self._counts_exactly = counts_exactly
        # Byte length of the archive when it is a fact (a plain file). A read is then
        # clamped to what the file holds, so one member is one read. Unknown (a
        # compressed stream, a test buffer) keeps the stepped read.
        self._end = end
        self._pos = 0  # where the next header starts, once the current data is skipped
        self._stream_pos = 0  # forward-only: bytes consumed from the stream so far
        # Set when an interrupt stopped a read and the walk cannot read those bytes
        # again (a forward-only walk, or a stream that cannot say where it stands):
        # every later read raises (``_raise_lost_position``).
        self._position_lost = False
        # While a far look checks the clean tail after its block: where the hold
        # counts from (salvage_confirms).
        self._hold_from: int | None = None
        self._global: dict[bytes, PaxValue] = {}
        self._global_view: Mapping[bytes, PaxValue] = _ReadOnly({})
        self._global_binary = False
        # The end of the last member's data area, while it is still to be checked
        # (see _check_data_present).
        self._unchecked_data_end: int | None = None
        self.end: TarEnd | None = None
        # Forward-only: a block read ahead and not yet used, with its offset: the block
        # after a link header with a size, which such a walk cannot read twice. A
        # seekable walk reads it again: a caller may move that stream between calls,
        # and the header loop reads an extended header's records from where the
        # stream stands after its block.
        self._held_block: tuple[int, bytes] | None = None
        # A link's skipped span that began with a zero block and held only zeros, as
        # (start, end), until the next header after it is read (_end_at_zero_span).
        self._zero_span: tuple[int, int] | None = None
        # What follows the zero block the walk ended on, when that block starts a
        # link's zero span the walk had already read past. Served by stream_after_end
        # in place of a seek back, which on a compressed source decodes the stream
        # again from its start.
        self._replay: _ReplayStream | None = None
        # The first error next_entry raised: the walk is over, and later calls
        # raise it again.
        self._failed: ArchiveyError | None = None
        # How many headers in a row, up to the last one read, failed their checksum
        # and were followed (capped at _MAX_DAMAGED_HEADER_RUN).
        self._damage_run = 0
        # Each damaged header the walk followed and listed a member from, as
        # (offset, why its checksum failed, whether it is an extended header), in
        # walk order. The reader ends the pass in CorruptionError when there is one.
        self.followed: list[tuple[int, str, bool]] = []
        # Salvage mode only (``ArchiveyConfig(salvage=...)``): where the chain the last
        # search found starts, and whether the member header there has a full
        # 100-byte name field (no NUL in it).
        self._found_at = -1
        self.found_name_full = False
        # Salvage mode's second pass: what the reader drops, past the chain being
        # parsed, to make room for its headers (_Charger, MakeRoom).
        self.make_room: MakeRoom | None = None
        # The PAX global records in force where the last chain read starts: what a
        # salvage re-walk compares (TarReader._rewalk).
        self.chain_records = GlobalRecords(self._global, self._global_view, False)
        # Where the block after the data of a found member whose size the walk
        # trusted starts (salvage_confirms): that block confirms the member only if
        # it passes the search's checks.
        self._confirm_at: int | None = None
        # The stream as a window (_Window, or _FileWindow on a plain file), once a
        # look ahead on a forward-only walk or any salvage search needs one.
        self._win: _Window | None = None
        # Where the stream ends, once a read short of a limit has shown it.
        self._eof_at: int | None = None
        # What the clean-end checks know of the zeros before the stream's end, as
        # (end, start, exact): the bytes from start to end are all zero, and with
        # exact the byte before start is not (:meth:`_zeros_before`).
        self._zero_tail: tuple[int, int, bool] | None = None
        # Whether the last salvage_confirms moved forward past the hold to look (a
        # random-access walk): its window then keeps the last hold before the block.
        self.looked_far = False
        # The bytes the second pass's look counted up to and through the header
        # it found, free to the search that goes on from it.
        self._look_paid: PaidRange | None = None
        # A forward-only walk: the furthest offset of the bytes the data of members
        # nothing confirms has handed out (open_held_data), which each count once.
        self._held_drawn_to = 0
        # The search space of an offset (:class:`SearchSpace`), when the stream is a
        # damaged compressed stream walked segment after segment; ``None``: one space.
        self.spaces: Callable[[int], SearchSpace] | None = None
        # On such a stream: the codec damage that ended the bytes the last search
        # read, short of what it asked for (:meth:`_salvage_read`).
        self._search_damage: CorruptionError | None = None
        # On such a stream: an offset in the segment the walk is in, where the last
        # search started or found its header. A size never moves the walk to
        # another segment (:meth:`_seek`).
        self._chain_from = 0

    # The stream ---------------------------------------------------------------

    def _seek(self, offset: int) -> None:
        if offset > MAX_OFFSET:
            raise CorruptionError(
                f"TAR archive asks for offset {offset}, past any file's size"
            )
        if self._seekable:
            target = offset
            if self.spaces is not None:
                # A size that points past the end of the segment the walk is in
                # points past that segment's bytes, not into the next segment: the
                # read there reads the segment's own stream past what it holds, so
                # the walk ends where the segment ends whatever is mounted after it.
                # Only a search moves the walk to another segment (_chain_from).
                end = self.space(self._chain_from).end
                if end is not None and offset >= end:
                    target = end - 1
            try:
                self._stream.seek(target)
            except (OverflowError, ValueError) as exc:
                raise CorruptionError(
                    f"TAR archive asks for offset {offset}, which the source cannot "
                    "seek to"
                ) from exc
            except OSError as exc:
                if exc.errno in _SEEK_RANGE_ERRNOS:
                    raise TruncatedError(
                        f"TAR archive is truncated: it ends before offset {offset}"
                    ) from exc
                raise
            self._stream_pos = offset
            return
        self._discard(offset - self._stream_pos)

    def _discard(self, count: int) -> None:
        assert count >= 0, "a forward-only walk never goes back"
        while count:
            want = min(count, READ_STEP)
            self._raise_lost_position()
            before = self._stream_pos
            got = -1
            try:
                got = len(self._stream.read(want))
                self._stream_pos = before + got
            except BaseException as exc:
                if is_interrupt(exc):
                    self._recount_after_interrupt(before, got, exc)
                raise
            count -= got
            # Only an empty read is the cut: after a short one the loop reads again,
            # so that an error the stream holds for its next read (a codec's verdict
            # on the bytes after those it handed back) comes out as itself.
            if not got:
                raise TruncatedError(
                    f"TAR archive is truncated: a member's or header's data "
                    f"runs to offset {self._stream_pos + count}, but the archive ends at "
                    f"{self._stream_pos}"
                )

    def _read(
        self,
        size: int,
        step: int = READ_STEP,
        give_back: Callable[[bytes], None] | None = None,
    ) -> bytes:
        """Read ``size`` bytes, in ``step`` pieces when the end is not known.

        When a later piece raises, the pieces before it have left the stream: they
        go to ``give_back``, which must count them as read (``_stream_pos``).
        """
        end = self._end
        # ``end`` is a fact, so clamping cannot hide bytes the file really holds.
        # Without it a declared size is read in steps: one joined copy per member
        # larger than the step.
        remaining = None if end is None else max(0, end - self._stream_pos)
        if self._position_lost:
            self._raise_lost_position()
        before = self._stream_pos
        got = -1
        try:
            data = read_within_reach(
                self._stream, size, remaining=remaining, step=step, give_back=give_back
            )
            got = len(data)
            self._stream_pos = before + got
            return data
        except BaseException as exc:
            if is_interrupt(exc):
                self._recount_after_interrupt(before, got, exc)
                if got > 0 and not self._seekable and lost_bytes_on_interrupt(exc):
                    # Counted, and stopped before the caller had them: a
                    # forward-only walk cannot read them again.
                    self._position_lost = True
            raise

    def _recount_after_interrupt(
        self, before: int, got: int, exc: BaseException
    ) -> None:
        """Keep ``_stream_pos`` true after an interrupt (Ctrl-C) stopped a read.

        It can land after the stream gave bytes and before the line that counts
        them, here (``got`` is then known) or in any layer below: a decoder, a
        read-ahead buffer, a count, a limit.

        A walk that seeks asks the stream where it stands, and its next step seeks
        from there. A forward-only walk cannot ask for bytes again, and no answer
        from below makes up for that: a layer that lost bytes between its own read
        and its count answers with a position that looks right. So such a walk
        refuses to read on after any interrupt whose count it does not have.
        """
        if got >= 0:
            self._stream_pos = before + got
            return
        if not self._seekable:
            # A stop of the caller's own is kept below and raised again by every
            # later read: the walk must not answer for it with its own refusal.
            if lost_bytes_on_interrupt(exc):
                self._position_lost = True
            return
        try:
            self._stream_pos = self._stream.tell()
        except (OSError, AttributeError, ValueError):
            # ``io.UnsupportedOperation`` is both an OSError and a ValueError.
            self._position_lost = True

    def _raise_lost_position(self) -> None:
        if self._position_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this TAR archive: an interrupt stopped a read "
                "part way, and this walk cannot read those bytes again. "
                "Open the archive again."
            )

    def _read_block(self, offset: int) -> bytes:
        held = self._held_block
        if held is not None:
            self._held_block = None
            # Held only at _pos, the next header's offset, which is what the header
            # loop asks for next; any other offset would be a read back on a
            # forward-only stream.
            assert held[0] == offset, (held[0], offset)
            return held[1]
        self._seek(offset)
        return self._read_header_bytes(BLOCKSIZE)

    def _read_header_bytes(self, size: int) -> bytes:
        """Read ``size`` bytes of a header: a header block, an extended header or a
        block of a sparse map.

        A short read is the end (ADR 0014), but a codec stream hands back the bytes
        before damage and raises on the next read. So after a short read this reads
        once more: a held codec error raises as itself, where a corrupt compressed
        TAR would otherwise read as cut inside a header (a warning or
        ``TruncatedError`` on a seekable source, where a pipe raises the codec's
        error). The bytes that read would drop do not matter: a short header ends
        the walk either way.
        """
        data = self._read(size)
        if data and len(data) < size:
            data += self._read(size - len(data))
        return data

    def _read_zeros(self, count: int) -> tuple[bool, int]:
        """Read up to ``count`` bytes from the current position, stopping after the
        first chunk with a non-zero byte or at the end of the stream. Return whether
        every byte read is zero, and how many bytes were read."""
        read = 0
        while read < count:
            chunk = self._read(min(count - read, READ_STEP))
            read += len(chunk)
            if chunk.count(0) != len(chunk):
                return False, read
            if not chunk:
                break
        return True, read

    def _check_data_present(self, end: int) -> None:
        """On a seekable stream, raise unless the byte before ``end`` exists.

        A seek past the end succeeds, so a data area (a member's, or a global
        header's) that the archive cuts short would otherwise read as a clean end.
        ``tarfile`` makes the same check.
        """
        if not self._seekable:
            return
        self._seek(end - 1)
        if not self._read(1):
            raise TruncatedError(
                f"TAR archive is truncated: a member's or header's data runs to "
                f"offset {end}, past the end of the archive"
            )

    @property
    def position(self) -> int:
        """Where the next header starts (the end of the last member's data area)."""
        return self._pos

    def open_data(self, span: TarSpan, *, quiet_end: bool = False) -> _ForwardSlice:
        """A forward-only stream over ``span``'s data area (``stored_size`` bytes),
        read through the walk's own stream. It is good while the walk stays at the
        data, that is until the next :meth:`next_entry`; its ``in_place()`` tells
        whether it still is. With ``quiet_end`` (a found member whose size a
        forward-only salvage walk trusted), the data ends with no error where the
        stream ends, as :meth:`open_held_data` does."""
        return _ForwardSlice(self, span.data_offset, span.stored_size, quiet_end)

    def open_held_data(
        self, span: TarSpan, draw: Callable[[int], object] | None
    ) -> _HeldSlice:
        """``span``'s data area, on a forward-only walk, for a member a salvage search
        found and nothing confirms: read from the walk's window without moving the
        walk, which goes back into that data to search it. Its size is not trusted,
        so it ends, with no error, where the stream ends or at the walk's hold
        (:data:`_FORWARD_HOLD` past where the walk stands). ``draw`` takes the
        count of the bytes handed out, each byte of the stream once, however many
        such members cover it."""
        assert not self._seekable
        start = span.data_offset
        length = max(0, min(span.stored_size, self._stream_pos + _FORWARD_HOLD - start))
        return _HeldSlice(self, start, length, draw)

    def _held_peek(
        self, offset: int, count: int, draw: Callable[[int], object] | None
    ) -> bytes:
        data = self._peek(offset, count)
        end = offset + len(data)
        new = end - max(offset, self._held_drawn_to)
        if new > 0:
            self._held_drawn_to = end
            if draw is not None:
                draw(new)
        return data

    def stream_after_end(self) -> BinaryIO:
        """The stream, positioned right after the zero block the walk ended on, for
        the caller's check of the rest of the end-of-archive marker and what follows
        it."""
        assert self.end is not None and self.end.kind is TarEndKind.ZERO_BLOCK
        if self._replay is not None:
            return cast(BinaryIO, self._replay)
        self._seek(self.end.offset + BLOCKSIZE)
        return self._stream

    # Salvage (ArchiveyConfig(salvage=...)) --------------------------------------

    def space(self, offset: int) -> SearchSpace:
        """The search space ``offset`` is in (:class:`SearchSpace`)."""
        spaces = self.spaces
        return _ONE_SPACE if spaces is None else spaces(offset)

    def salvage_search(
        self,
        state: SalvageState,
        start: int,
        *,
        layer: str,
        end: int | None = None,
    ) -> SearchResult:
        """Search forward from ``start`` for the next header that passes
        :func:`passes_header_search`, and put the walk there when one does.

        The reader calls this where the walk ended on damage, or after a found
        member that nothing confirms (from the block after its header). Every walk reads
        through its window from the first search on: a codec or forward-only one by
        reading (:class:`_Window`), a plain file's by :class:`_FileWindow`, which reads
        only what it is asked for. The window keeps the last :data:`_FORWARD_HOLD` bytes
        the walk read: the search reads them again, and the walk goes back to the found
        header within them. Bytes a forward-only walk has read past and no longer
        keeps are not searched: they read as zeros, which never pass. With a header
        found, the walk's next :meth:`next_entry` parses it as it parses any header.
        ``end`` bounds where a header may start: the second salvage pass searches one
        range the first pass stepped over (``TarReader._second_pass``).

        A ``start`` at or past the end (``end``, or the archive's known end) searches
        nothing: the walk can end there, past a member whose size the archive cuts
        short, and the shared search takes a start past its end as a bug.

        On a stream with segments (:attr:`spaces`), the search runs in the space of
        ``start`` (:class:`SearchSpace`): its records, its search position and its
        budget count from the segment's origin, and where the segment's phase is not
        proven it examines every byte offset (:func:`tar_unaligned_header_search`).
        So does every search over a codec that may hand out a wrong count of bytes
        before its check fails, which still finds v7 headers where the walk expects
        block starts (:func:`tar_shifted_header_search`).
        """
        if self._end is not None:
            end = self._end if end is None else min(end, self._end)
        if end is not None and start >= end:
            # Nothing is left to search: a size that points past the archive's end.
            return SearchResult(found=None)
        self._window().keep_behind(_FORWARD_HOLD)
        paid, self._look_paid = self._look_paid, None
        self._search_damage = None
        self._chain_from = start
        space = self.space(start)
        origin = space.origin
        if space.phase is None:
            # A later segment whose phase nothing proves yet: every byte offset.
            search = tar_unaligned_header_search()
            base = 0
        elif not self._counts_exactly:
            search = tar_shifted_header_search()
            base = 0
        else:
            search = tar_header_search()
            # The last block start at or before ``start``, at the segment's phase.
            base = start - origin - (start - origin - space.phase) % BLOCKSIZE
        if end is not None and search.step == 1:
            # The search that took up from ``end`` examined no header that
            # starts before it: read the whole block of one that runs past it.
            end += BLOCKSIZE - 1
            if self._end is not None:
                end = min(end, self._end)
        if paid is not None and origin:
            paid = PaidRange(paid.low - origin, paid.high - origin)

        def read(offset: int, size: int) -> bytes:
            return self._salvage_read(origin + offset, size)

        result = search_forward(
            state,
            read,
            search,
            start=start - origin,
            end=None if end is None else end - origin,
            base=base,
            layer=layer,
            segment=space.segment,
            decoded_offset_known=space.known,
            paid=paid,
            # A walk through its window reads each search with one full window
            # from the start: the confirmation after a found member skips the
            # window forward and keeps only what that skip reads (_Window.skip_to),
            # so the search floor depends on how far the search read ahead. The
            # small first window lost members on a codec stream that the same
            # plain tar lists.
            first_window_size=WINDOW_SIZE,
        )
        if origin and result.found is not None:
            result = SearchResult(found=origin + result.found)
        found = result.found
        if found is not None:
            if not self._seekable:
                # The search read the found header from the window, so it is
                # still there.
                self._window().seek(found)
                self._stream_pos = found
            self.resume_at(found)
        return result

    def search_step(self, offset: int) -> int:
        """How far past a header the search found at ``offset`` the next search
        starts when that header made no member: one candidate position."""
        aligned = self._counts_exactly and self.space(offset).phase is not None
        return BLOCKSIZE if aligned else 1

    def _salvage_read(self, offset: int, size: int) -> bytes:
        """``size`` bytes from ``offset``, fewer only where the stream ends.

        A forward-only walk reads zeros for bytes it has read past and its window no
        longer keeps, then the window, which reads on from the stream.

        On a stream with segments (:attr:`spaces`), codec damage ends the read where
        it is, as the layer's end would, and is kept for the reader
        (:meth:`take_search_damage`): a segment's search examines the bytes before
        the damage that ends the segment, those the window holds included, then the
        walk moves to the next one."""
        if self._seekable:
            self._seek(offset)
            if self.spaces is None:
                return self._read_header_bytes(size)
            # The bytes the window holds first: a read that asks for more reads
            # the codec for the rest, and its damage would drop them with it.
            window = self._win
            held = 0 if window is None else max(0, min(size, window.end - offset))
            data = self._read(held) if held else b""
            try:
                # One step a read: a read of several steps that meets the damage in
                # its last drops the full steps before it.
                while len(data) < size:
                    more = self._read(min(size - len(data), READ_STEP))
                    if not more:
                        break
                    data += more
            except CorruptionError as exc:
                if from_source_callback(exc):
                    raise
                self._search_damage = exc
            return data
        window = self._window()
        gap = min(size, max(0, window.start - offset))
        out = bytes(gap)
        if size > gap:
            window.seek(offset + gap)
            self._stream_pos = offset + gap
            out += self._read_header_bytes(size - gap)
        return out

    def take_search_damage(self) -> CorruptionError | None:
        """The codec damage that ended the bytes the last search read, once
        (:meth:`_salvage_read`); ``None`` when the bytes ended with the stream or
        the search found a header."""
        damage, self._search_damage = self._search_damage, None
        return damage

    def _window(self) -> _Window:
        """The stream as a :class:`_Window`, wrapped the first time it is needed,
        with the held block given back to it: the next read reads that block
        again."""
        window = self._win
        held = self._held_block
        self._held_block = None
        if window is None:
            offset, head = held if held is not None else (self._stream_pos, b"")
            if self._seekable and self._end is not None:
                # A plain file: the window reads only what it is asked for.
                window = _FileWindow(self._stream, offset, head=head, size=self._end)
            else:
                window = _Window(
                    self._stream,
                    offset,
                    head=head,
                    seekable=self._seekable,
                    restarts=self._restarts,
                )
            self._stream = cast(BinaryIO, window)
            self._win = window
        elif held is not None:
            window.seek(held[0])
        if held is not None:
            self._stream_pos = held[0]
        return window

    def resume_at(self, offset: int) -> None:
        """Start the walk again at ``offset``, where a salvage search found a
        header: the next :meth:`next_entry` reads its chain."""
        self._pos = offset
        self._chain_from = offset
        self._found_at = offset
        self.found_name_full = False
        self.end = None
        self._failed = None
        self._held_block = None
        self._zero_span = None
        self._replay = None
        self._unchecked_data_end = None
        self._damage_run = 0
        self._confirm_at = None

    def reread_at(self, offset: int) -> bool:
        """Put the walk at ``offset``, where a chain the walk parsed before starts,
        to parse it again with other PAX global records (``TarReader._rewalk``).
        Only when that does not go back before what the window keeps, so a codec
        stream decodes nothing again, and a plain file reads as one does; ``False``,
        with the walk where it was, otherwise."""
        window = self._window()
        if offset < window.start:
            return False
        window.seek(offset)
        self._stream_pos = offset
        self.resume_at(offset)
        return True

    def global_records(self) -> GlobalRecords:
        """The PAX global records in force where the walk stands, to put back with
        :meth:`restore_global_records` when a salvage pass walks there again.
        :meth:`_next_entry` builds the same value inline: a field added here goes
        into its identity check and its construction too."""
        return GlobalRecords(self._global, self._global_view, self._global_binary)

    def restore_global_records(self, records: GlobalRecords) -> None:
        """Put back the PAX global records :meth:`global_records` gave: the walk
        goes back to where they were in force, and a later global header applies
        only to what comes after it in the archive."""
        self._global = records.records
        self._global_view = records.view
        self._global_binary = records.binary

    def resume_after_zero_end(self) -> None:
        """Before a search from a zero block the walk ended on: a forward-only walk
        reads what follows that block from the bytes it had already read past
        (:meth:`stream_after_end`)."""
        assert self.end is not None and self.end.kind is TarEndKind.ZERO_BLOCK
        if self._seekable:
            return
        replay = self._replay
        if replay is not None:
            self._stream = cast(BinaryIO, replay)
            # The window, if any, is under the replay now: the next one wraps it.
            self._win = None
            self._replay = None
            self._stream_pos = self.end.offset + BLOCKSIZE

    def zeros_to_end(self, pos: int) -> bool:
        """Whether the archive from ``pos`` on holds at least one block and only
        zeros to its end, read no further than :data:`_CLEAN_END_SCAN` bytes: with
        the zero block before ``pos``, the archive's clean end."""
        return self._clean_tail(pos, BLOCKSIZE) is True

    def salvage_confirms(
        self,
        *,
        far_to: int | None = None,
        keep: int | None = None,
        stops: Sequence[int] | None = None,
        budget: SalvageState | None = None,
        layer: str = "",
    ) -> bool | None:
        """Whether the block where the next header starts confirms the member listed
        past the default walk's end: a header that passes the search's own check, or
        the archive's clean end (the end-of-archive marker, then only zeros).

        ``None`` when the block is more than :data:`_FORWARD_HOLD` bytes past where
        the walk stands (:meth:`_look_ahead`) and the walk does not look there: a
        forward-only walk cannot before it reads the member's data, so the reader
        trusts the member's size, as GNU tar reads a pipe, and searches the last
        bytes the window keeps if the block there does not confirm it
        (:meth:`search_floor`). The forward-only walk checks that block when it
        reads it: one that is not a zero block and does not pass the same checks
        ends the walk there as a header that does not parse, so a later entry
        confirms the member only on the checks a look makes.

        A random-access walk looks past the hold by moving its window forward to the
        block, decoding a codec stream to it, which it reads next anyway, and seeking a
        plain file to the hold before it: the first salvage pass reads the layer forward
        once (design.md, "the two-pass rule"). The window then keeps the last
        :data:`_FORWARD_HOLD` bytes before the block, and :attr:`looked_far` is set.
        ``far_to`` bounds that look in the second pass: past it the answer is ``None``,
        and the reader answers from what the first pass listed. ``keep`` is where the
        second pass's search goes on if the block does not confirm the member. No later
        pass searches the bytes the look decodes past, so the look checks them as the
        search would, and stops at the first header among them: the member is then not
        confirmed, and the search finds that header. A header inside a real member's
        data, which the one pass skips, is listed then: recall first. ``stops``, sorted,
        replaces that check where the bytes are outside every gap (the re-walk after
        one): the look stops only at one of these offsets, where the first pass found a
        header, so a block the one pass skipped inside the member's data does not decide
        it.

        The bytes the look checks count against ``SalvageLimits.max_search_bytes`` in
        ``budget``, the walk's search state, on every walk: a plain file seeks past them
        otherwise, and a codec stream counts them the same so the two list the same. The
        look examines each byte of the member's data it passes once, and the search
        after a hit examines again at most the hold before it. When the budget runs out
        inside the look, the search stops there as a search does (``layer`` names it in
        the ``"search_limit"`` record), and the answer is that the member is not
        confirmed.
        """
        self.looked_far = False
        self._look_paid = None
        if self.end is not None:
            return False
        pos = self._pos
        if self._far_look(pos) and (far_to is None or pos < far_to):
            # Decode forward to the block through the window, which keeps the hold
            # before it for a search, or stops at the stream's end and keeps the
            # hold before that; a restart point ahead is seeked to (_Window.skip_to).
            self.looked_far = True
            window = self._window()
            # The second pass: the bytes the look passes are searched as it passes
            # them, and a header among them answers that the member is not
            # confirmed, with the window still holding that header.
            try:
                if (
                    keep is not None
                    and pos - keep > _FORWARD_HOLD
                    and self._scan_toward(window, keep, pos, stops, budget, layer)
                ):
                    return False
                window.skip_to(pos, keep=_FORWARD_HOLD)
            finally:
                # Also when codec damage ended the look or the scan: record where the
                # window stands, so the member's stream reads through the walk only
                # when that is still the start of its data (_ForwardSlice.in_place).
                self._stream_pos = window.tell()
            look: bytes | _HoldExceeded = self._peek(pos, BLOCKSIZE)
        else:
            look = self._look_ahead(pos, BLOCKSIZE)
        if isinstance(look, _HoldExceeded):
            if not self._seekable:
                self._confirm_at = pos
            return None
        if len(look) < BLOCKSIZE:
            return False
        if passes_header_search(look):
            return True
        if look != _ZERO_BLOCK:
            return False
        # After a far look, the clean tail is read forward from the block, which
        # the walk decodes from next anyway: its hold counts from there, not from
        # the window's start before it.
        self._hold_from = pos if self.looked_far else None
        try:
            return self.zeros_to_end(pos + BLOCKSIZE)
        finally:
            self._hold_from = None

    def _every_offset(self, start: int) -> bool:
        """Whether a search from ``start`` examines every byte offset: it starts in a
        later segment of a compressed stream whose decoded start is not known, or the
        codec may hand out a wrong count of bytes. The phase of such a segment is that
        of the chain the walk is on, which a search does not take over
        (``TarReader._forget_phase``)."""
        return not self._counts_exactly or self._start_unknown(start)

    def _start_unknown(self, start: int) -> bool:
        space = self.space(start)
        return space.segment is not None and not space.known

    def _scan_toward(
        self,
        window: _Window,
        start: int,
        pos: int,
        stops: Sequence[int] | None = None,
        budget: SalvageState | None = None,
        layer: str = "",
    ) -> bool:
        """Decode forward from ``start`` toward ``pos``, checking each block, or each
        byte offset where a search does (:meth:`_every_offset`), with salvage's header
        search; ``True`` at the first that passes, with the window still holding it.
        With ``stops`` (sorted), ``True`` at the first of these offsets instead, and no
        block is checked. The window keeps :data:`_FORWARD_HOLD` bytes behind each step,
        and is left with its read position at its start.

        The blocks checked count against ``budget`` (:meth:`salvage_confirms`);
        ``True`` too where it runs out first, with the search-limit record made and
        ``budget.limit_reached`` set."""
        window.keep_behind(_FORWARD_HOLD)
        origin = self.space(start).origin
        if self._every_offset(start):
            # As salvage_search runs here: every byte offset. The space's phase is
            # that of the member's own chain, and a tar inside its data may be at
            # another one.
            search = (
                tar_unaligned_header_search()
                if self._start_unknown(start)
                else tar_shifted_header_search()
            )
            at = max(start, window.start)
        else:
            search = tar_header_search()
            # The first block start at or after what the window keeps, at the phase of
            # ``start``, a header's own block start.
            at = start + max(0, -(-(window.start - start) // BLOCKSIZE)) * BLOCKSIZE
        target = pos
        if stops is not None:
            i = bisect.bisect_left(stops, at)
            target = stops[i] if i < len(stops) and stops[i] < pos else pos
        hit = False
        first = at
        while at < pos:
            stop = min(pos, at + _SCAN_STEP)
            if stops is not None:
                if target < stop:
                    window.peek(at, target + BLOCKSIZE - at)
                    hit = True
                    break
                data = window.peek(at, stop - at)
            else:
                left = None if budget is None else budget.remaining_bytes()
                limited = left is not None and left < stop - at
                if limited:
                    stop = at + left // BLOCKSIZE * BLOCKSIZE
                data = window.peek(at, stop - at + BLOCKSIZE - 1)
                if search.find_header_at is not None:
                    found = search.find_header_at(data, 0, stop - at, at - origin)
                else:
                    found = search.find_header(data, 0, stop - at)
                if budget is not None:
                    seen = stop - at if found is None else found + BLOCKSIZE
                    budget.spend(min(seen, len(data)))
                if found is not None:
                    if budget is not None:
                        self._look_paid = PaidRange(first, at + found + BLOCKSIZE)
                    hit = True
                    break
                if limited and len(data) >= stop - at:
                    assert budget is not None
                    budget.limit_reached = True
                    space = self.space(first)
                    budget.record_search_limit(
                        layer=layer,
                        started_at=first - space.origin,
                        examined_from=first - space.origin,
                        stopped_at=stop - space.origin,
                        segment=space.segment,
                        decoded_offset_known=space.known,
                    )
                    hit = True
                    break
            if len(data) < stop - at:
                break
            at = stop
            window.seek(at)
            window._trim()
        window.seek(window.start)
        return hit

    def clean_end_span(self) -> tuple[int, int] | None:
        """The offsets where a member's data could end for the clean end to confirm
        it (:meth:`salvage_confirms`: a zero block, then only zeros to the end,
        within :data:`_CLEAN_END_SCAN`), as the first and last such offset, once a
        random-access walk's window has reached the stream's end. Only the zeros its
        window still holds count, so an offset before them is not in the span. ``None``
        when the
        walk has not read to the end, or no offset qualifies."""
        window = self._win
        if window is None or window.eof_at is None:
            return None
        end = window.eof_at
        data = window.peek(window.start, end - window.start)
        zeros = window.start + len(data.rstrip(b"\0"))
        # Not rounded to block starts: the offset checked against the span is a block
        # start at its own chain's phase, which in a later segment of a compressed
        # stream is not known after the walk (a search forgets it).
        first = max(zeros, end - _CLEAN_END_SCAN - BLOCKSIZE)
        last = end - 2 * BLOCKSIZE
        return (first, last) if first <= last else None

    def points_past_end(self) -> bool:
        """Whether the next header's offset is past the archive's end, as far as the
        walk knows it: a file's size, or where a read of the stream came back
        short. Called after :meth:`salvage_confirms`, whose look reads there."""
        pos = self._pos
        end = self._end
        if end is None:
            end = self._eof_at
        if end is None and self._win is not None:
            end = self._eof_at = self._win.eof_at
            if end is None:
                end = self._win.ended_by
        if end is None and self._seekable and self._win is None and pos > 0:
            # A seekable stream of unknown length: the byte before ``pos`` says.
            self._seek(pos - 1)
            return not self._read(1)
        return end is not None and pos > end

    def search_floor(self, start: int) -> int:
        """Where a search back into a member's data starts after the walk read past
        it (see :meth:`salvage_confirms`): ``start``, or the first byte the walk's
        window still keeps, if that is later. The window keeps the last
        :data:`_FORWARD_HOLD` bytes before where the walk's read ended. The later
        byte is a block start at ``start``'s phase, so that no block lies across it: the
        second pass searches only up to it. Where a search examines every byte offset
        there is no such place (:meth:`salvage_search` reads past its ``end`` there)."""
        if self._win is None:
            return start
        floor = max(start, self._win.start)
        if self._every_offset(start):
            return floor
        return start + _round_up(floor - start)

    # The walk -----------------------------------------------------------------

    def next_entry(self, budget: Budget = None) -> TarEntry | TarEnd:
        """Parse the next member's headers and return it, or the end of the walk.

        ``budget`` bounds this member's extended headers and sparse map together.
        Raises :class:`CorruptionError`, :class:`TruncatedError` or
        :class:`ResourceLimitError` for damage inside a member's headers; a block that
        is not a header at all ends the walk as a :class:`TarEnd` for the caller to
        classify. After an error, every later call raises the same error.
        """
        if self._failed is not None:
            raise self._failed
        if self.end is not None:
            return self.end
        try:
            return self._next_entry(budget)
        except ArchiveyError as exc:
            self._failed = exc
            raise

    def plain_run(
        self,
        build: Callable[[bytes, int], ArchiveMember | None],
        count: int,
        region: FileRegion | None = None,
    ) -> list[ArchiveMember]:
        """The next members, at most ``count``, for as long as ``build`` makes one from
        a member header alone (``tar/plain.py``). Fewer, or none, when the header after
        them is another matter: a caller then asks :meth:`next_entry` for it, which
        also raises an error a read met here.

        For a walk with salvage off, right where :meth:`next_entry` would go on.
        ``count`` past 1 is for a walk that seeks, whose caller reads no member's data
        between them. With ``region``, the part of a file the stream reads, headers
        are read there by position (``os.pread``) and the stream is not moved.
        """
        run: list[ArchiveMember] = []
        if self._failed is not None or self.end is not None or self._global:
            return run
        offset = self._pos
        size = 0
        limit = 0
        if region is not None:
            # A file may have grown since the open: end where the stream's reads do.
            limit = region.length
            if self._end is not None:
                limit = min(limit, self._end)
        try:
            while len(run) < count:
                if region is not None:
                    if offset + BLOCKSIZE > limit:
                        break
                    block = os.pread(region.fd, BLOCKSIZE, region.start + offset)
                    member = build(block, offset)
                else:
                    block = self._read_block(offset)
                    member = build(block, offset)
                    if member is None and (not run or not self._seekable):
                        # For next_entry, which follows at once: a seekable stream may
                        # be moved before it does once a run is handed out.
                        self._held_block = (offset, block)
                if member is None:
                    break
                run.append(member)
                assert member.size is not None
                size = member.size
                offset += BLOCKSIZE + _round_up(size)
        except ArchiveyError as exc:
            self._failed = exc
        except OSError:
            if region is None:
                raise
            # next_entry reads the header again, through the stream, and fails as it
            # would without the region.
        if region is not None:
            # Asked after the reads: a file still open now was open during them, so
            # they did not come from another file under the same number.
            for check in region.checks:
                check()
        if run:
            self._pos = offset
            # What _read_chain and _place_next_header leave after such a member.
            self._unchecked_data_end = offset if size else None
            self._zero_span = None
            self._damage_run = 0
        return run

    def _next_entry(self, budget: Budget) -> TarEntry | TarEnd:
        """Read one member's chain of headers (:meth:`_read_chain`).

        A chain that holds a header the walk followed past a failed checksum
        (:meth:`_follow_damaged`) and then does not end in a confirmed member stops
        the walk where today's walk stops, at that header, whatever else went wrong
        after it: the sizes it pointed at were not confirmed, so nothing they framed
        is trusted, an error included.
        """
        chain = _Chain(self._pos)
        # global_records() inline, once per member on the walk's hot path, and the
        # last record kept while it still holds the same references: a global header
        # replaces the dictionaries, so the same ones mean the same records.
        last = self.chain_records
        if not (
            last.records is self._global
            and last.view is self._global_view
            and last.binary is self._global_binary
        ):
            self.chain_records = GlobalRecords(
                self._global, self._global_view, self._global_binary
            )
        try:
            result = self._read_chain(budget, chain)
        except ArchiveyError:
            if chain.damage is None:
                raise
            return self._stop_at_damage(chain)
        if chain.damage is not None and isinstance(result, TarEnd):
            return self._stop_at_damage(chain)
        return result

    def _read_chain(self, budget: Budget, chain: _Chain) -> TarEntry | TarEnd:
        """Read one member's chain of headers and build its entry.

        1. Read the block at the current offset, starting where the last member's
           data area ends.
        2. A short block, a zero block or a block that is not a header ends the walk
           (:meth:`_end_at_short_block`, :meth:`_end_at_non_header`).
        3. An extended header (``x``, ``X``, ``g``, ``L`` or ``K``) is folded into the
           chain (:meth:`_read_extended_header`), and the loop reads the block after
           its data.
        4. The first member header ends the chain: :meth:`_resolve` applies the chain
           to it and builds the :class:`TarEntry`.
        5. The header shapes the chain held are recorded on the entry
           (:meth:`_record_member_ambiguities`), and :meth:`_place_next_header` sets
           where the next call starts.
        """
        offset = self._pos
        # A chain a salvage search found: a limit its numbers hit is checked against
        # what the archive holds (_Charger.claim).
        charge = _Charger(
            budget,
            self._ends_before if offset == self._found_at else None,
            self.make_room,
            offset,
            self._owner,
        )
        # Two facts the last call left for this one's first block.
        unchecked = self._unchecked_data_end
        self._unchecked_data_end = None
        zero_span = self._zero_span
        self._zero_span = None
        confirm_at, self._confirm_at = self._confirm_at, None
        while True:
            block = self._read_block(offset)
            if (
                confirm_at is not None
                and offset == confirm_at
                and len(block) == BLOCKSIZE
                and block != _ZERO_BLOCK
                and not passes_header_search(block)
            ):
                return self._reject(
                    offset,
                    "the block after a trusted member's data does not pass "
                    "salvage's header checks",
                )
            if len(block) < BLOCKSIZE:
                if not block and offset == unchecked and chain.extended_at is None:
                    # Only an empty read leaves it open whether the data area before it,
                    # the last member's or a global header's, is whole. Checked only
                    # here, so a walk over a stream that a member read has moved on
                    # never seeks back.
                    self._check_data_present(offset)
                return self._end_at_short_block(block, offset, chain, zero_span)
            parsed = parse_header_block(block, offset)
            if (
                isinstance(parsed, RejectedBlock)
                and parsed.reason in _CHECKSUM_FAULTS
                # Right after a link's zero span, any non-header makes the span the
                # trailer (_end_at_zero_span); following an unchecked size there would
                # pick between that reading and a member on bytes nothing vouches for.
                and (zero_span is None or offset != zero_span[1])
            ):
                followed = self._follow_damaged(block, parsed, chain)
                if isinstance(followed, TarEnd):
                    return followed
                parsed, block = followed
            elif chain.pending:
                # The block a damaged extended header's size points at.
                if not _confirms(parsed):
                    return self._stop_at_damage(chain)
                chain.pending = False
                self._damage_run = 0
            elif self._damage_run:
                self._damage_run = 0
            if isinstance(parsed, ZeroBlock | RejectedBlock):
                return self._end_at_non_header(parsed, block, offset, chain, zero_span)
            if parsed.signed_checksum:
                chain.ambiguities.append((Ambiguity.SIGNED_CHECKSUM, b"chksum"))
            if (
                parsed.format is HeaderFormat.USTAR
                and block[263:265] not in _USTAR_VERSIONS
            ):
                chain.ambiguities.append((Ambiguity.MAGIC_VERSION, b"version"))
            if parsed.typeflag in EXTENDED_TYPES:
                rejected = self._read_extended_header(
                    parsed, block, offset, chain, charge
                )
                if rejected is not None:
                    return rejected
                offset += BLOCKSIZE + _round_up(parsed.size)
                if parsed.size % BLOCKSIZE:
                    # The records were read whole, the padding after them was not.
                    unchecked = offset
                continue
            try:
                entry = self._resolve(parsed, offset, chain, charge)
            except _RejectedHeader as exc:
                return self._reject(offset, exc.reason)
            if offset == self._found_at:
                # A member header found by a salvage search with no extended header
                # before it: a full name field may have had a long name record in
                # the lost bytes.
                self.found_name_full = b"\x00" not in block[:100]
            self._record_member_ambiguities(entry, chain, block)
            self._place_next_header(entry, parsed)
            if chain.damage is not None:
                return self._confirm_damaged_entry(entry, chain)
            return entry

    # Damaged headers ------------------------------------------------------------

    def _follow_damaged(
        self, block: bytes, rejected: RejectedBlock, chain: _Chain
    ) -> tuple[HeaderBlock, bytes] | TarEnd:
        """Read a header that failed its checksum from its other fields, as ``unrar``
        reads a RAR header that failed its CRC (the maintainer ruled TAR the same,
        2026-11-07).

        The walk goes on from where its size points, and keeps what it read only when
        the block there confirms it (:func:`_confirms`, :meth:`_confirms_at`). Up to
        :data:`_MAX_DAMAGED_HEADER_RUN` damaged headers in a row are followed. A
        header whose other fields do not parse, or that has no ``ustar`` magic,
        stops the walk at once: a block of member data where a header was expected
        (after a directory that declares a size, say) fails its checksum too, and its
        empty fields parse, but it holds no magic. GNU tar
        scans block by block for the next header instead; that search is salvage
        mode's, not the default's (a deliberate DR-6 departure, ruled with this
        step).

        Returns the header and the block with its checksum set, or the walk's end.
        """
        fixed = with_fixed_checksum(block)
        parsed = parse_header_block(fixed, rejected.offset)
        if chain.damage is None:
            extended = (
                isinstance(parsed, HeaderBlock) and parsed.typeflag in EXTENDED_TYPES
            )
            chain.damage = (
                rejected.offset,
                rejected.reason,
                chain.extended_at,
                extended,
            )
        if (
            not isinstance(parsed, HeaderBlock)
            or not _confirms(parsed)
            or self._damage_run >= _MAX_DAMAGED_HEADER_RUN
        ):
            return self._stop_at_damage(chain)
        self._damage_run += 1
        chain.pending = True
        return parsed, fixed

    def _confirm_damaged_entry(
        self, entry: TarEntry, chain: _Chain
    ) -> TarEntry | TarEnd:
        """Return ``entry``, flagged, once the chain's damage is confirmed; else stop
        at the damage. A chain whose member header is the damaged one is confirmed by
        the block its size points at (:meth:`_confirms_at`); one whose damaged header
        was an extended header was confirmed by the block after it already."""
        assert chain.damage is not None
        if self._zero_span is not None:
            # A link's zero span read past: two readings, so no confirmation.
            return self._stop_at_damage(chain)
        if chain.pending:
            confirmed = self._confirms_at(self._pos)
            if confirmed is not True:
                chain.note = confirmed
                return self._stop_at_damage(chain)
        offset, reason, _, extended = chain.damage
        entry.damaged_header = offset
        self.followed.append((offset, reason, extended))
        return entry

    def _confirms_at(self, pos: int) -> Literal[True] | str:
        """Whether the block at ``pos``, where a damaged member header's size points,
        confirms it: ``True``, or the note for the stop (empty, or why a pipe could
        not look).

        A member header that passes its checksum and has the ``ustar`` magic confirms
        it (a block of random bytes passes the checksum about once in 2**17; the magic
        adds 48 bits). So does the end-of-archive marker when only zeros follow it to
        the end of the archive (:meth:`_clean_end_at`). A header there that failed its
        checksum too is followed by its own size, while the run stays under the cap:
        the chain is confirmed by the block after it, as a RAR chain is.
        """
        run = self._damage_run
        while True:
            look = self._look_ahead(pos, BLOCKSIZE)
            if isinstance(look, _HoldExceeded):
                return self._hold_note
            if len(look) < BLOCKSIZE:
                return ""
            parsed = parse_header_block(look, pos)
            if isinstance(parsed, ZeroBlock):
                return self._clean_end_at(pos)
            if _confirms(parsed):
                return True
            if (
                not isinstance(parsed, RejectedBlock)
                or parsed.reason not in _CHECKSUM_FAULTS
                or run >= _MAX_DAMAGED_HEADER_RUN
            ):
                return ""
            header = parse_header_block(with_fixed_checksum(look), pos)
            after = _bare_next_header(header, pos)
            if after is None:
                return ""
            pos = after
            run += 1

    def _clean_end_at(self, pos: int) -> Literal[True] | str:
        """Whether the archive from ``pos`` on is an end-of-archive marker and only
        zeros to its end, read no further than :data:`_CLEAN_END_SCAN` bytes: a size
        that lands there lands where the archive's own trailer starts."""
        clean = self._clean_tail(pos, 2 * BLOCKSIZE)
        if isinstance(clean, _HoldExceeded):
            return self._hold_note
        return True if clean else ""

    def _clean_tail(self, pos: int, least: int) -> bool | _HoldExceeded:
        """Whether the stream from ``pos`` to its end holds at least ``least`` bytes,
        no more than :data:`_CLEAN_END_SCAN`, and only zeros.

        The answer reads what no earlier answer read, so a walk that asks at every
        member reads each byte once. An end the walk knows (a file's size, or a read
        that came back short) more than the scan away answers at once. Otherwise one
        byte past the scan's span says whether the stream ends within it. The zeros
        before the end are scanned once (:meth:`_zeros_before`). Only the stream's
        end counts as its end: a look ahead cut short by the walk's hold is
        :data:`_HOLD_EXCEEDED`.
        """
        end = self._end_within(pos)
        if isinstance(end, _HoldExceeded):
            return end
        if end is None or not least <= end - pos <= _CLEAN_END_SCAN:
            return False
        return self._zeros_before(pos, end)

    def _end_within(self, pos: int) -> int | None | _HoldExceeded:
        """Where the stream ends when that is at most :data:`_CLEAN_END_SCAN` bytes
        past ``pos``; ``None`` when it ends later."""
        limit = pos + _CLEAN_END_SCAN
        end = self._end if self._end is not None else self._eof_at
        if end is None:
            if self._seekable and self._win is None:
                self._seek(limit)
                if self._read(1):
                    return None
                self._seek(pos)
                end = pos + len(self._read_header_bytes(_CLEAN_END_SCAN))
            else:
                if self._beyond_hold(pos):
                    return _HOLD_EXCEEDED
                if self._peek(limit, 1):
                    return None
                window = self._window()
                if window.eof_at is None:
                    # The stream ends at or before where a seek put the window.
                    assert window.ended_by is not None, (
                        "a window read short only at its end"
                    )
                    return window.ended_by if window.ended_by <= limit else None
                end = window.eof_at
            self._eof_at = end
        return end if end <= limit else None

    def _zeros_before(self, pos: int, end: int) -> bool | _HoldExceeded:
        """Whether every byte from ``pos`` to ``end``, the stream's end, is zero.
        Reads only the bytes before those an earlier call scanned (``_zero_tail``)."""
        tail = self._zero_tail
        start, exact = (end, False) if tail is None or tail[0] != end else tail[1:]
        if pos >= start:
            return True
        if exact:
            return False
        look = self._look_ahead(pos, start - pos)
        if isinstance(look, _HoldExceeded):
            return look
        if len(look) < start - pos:
            return False
        data = look.rstrip(b"\0")
        self._zero_tail = (end, pos + len(data), bool(data))
        return not data

    def _look_ahead(self, pos: int, count: int) -> bytes | _HoldExceeded:
        """Up to ``count`` bytes from ``pos`` on, without moving the walk.

        A seekable walk with no window seeks; the next read seeks back anyway. A
        forward-only walk, and a random-access salvage walk once it has a window, read
        through their window (:class:`_Window`), which keeps the bytes for the walk's
        later reads, so the member's data stays readable through :meth:`open_data`, and
        copies out only the ``count`` bytes asked for. Such a walk looks no further than
        :data:`_FORWARD_HOLD` bytes past where it stands, the maintainer's ruling for
        a pipe (2026-11-21); past that it returns
        :data:`_HOLD_EXCEEDED`.
        """
        if self._seekable and self._win is None:
            self._seek(pos)
            return self._read_header_bytes(count)
        if self._beyond_hold(pos):
            return _HOLD_EXCEEDED
        return self._peek(pos, count)

    def _far_look(self, pos: int) -> bool:
        """Whether a random-access salvage walk moves its window forward to ``pos``
        (a plain file seeks, a codec stream decodes): past the hold, or where the
        block there was read ahead, since filling the window up to it would decode
        the bytes before it again."""
        win = self._win
        return (
            self._seekable
            and win is not None
            and (self._beyond_hold(pos) or win.remembers(pos))
        )

    def _beyond_hold(self, pos: int) -> bool:
        held = self._held_block
        start = held[0] if held is not None else self._stream_pos
        if self._hold_from is not None:
            start = max(start, self._hold_from)
        return pos - start > _FORWARD_HOLD

    def _peek(self, pos: int, count: int) -> bytes:
        if self._end is not None:
            count = max(0, min(count, self._end - pos))
        return self._window().peek(pos, count)

    def _stop_at_damage(self, chain: _Chain) -> TarEnd:
        """End the walk at the chain's first damaged header, as a walk that never
        followed it ends there (:meth:`_end_at_non_header`)."""
        assert chain.damage is not None
        offset, reason, extended_at, _ = chain.damage
        if extended_at is not None:
            reason = (
                f"the extended header at offset {extended_at} is followed by a "
                f"block that is no header ({reason})"
            )
        # A block a look ahead or _header_follows held is past the end set here, so
        # no later read of this walk asks for it.
        self._held_block = None
        self.end = TarEnd(TarEndKind.REJECTED, offset, reason=reason + chain.note)
        return self.end

    def _end_at_short_block(
        self,
        block: bytes,
        offset: int,
        chain: _Chain,
        zero_span: tuple[int, int] | None,
    ) -> TarEnd:
        """End the walk where the stream holds less than a block at ``offset``.

        Inside a chain this is truncation. Right after a link's zero span it is the
        span's end (:meth:`_end_at_zero_span`). Otherwise the stream ended where a
        header should start (``ABSENT``) or inside one (``SHORT``).
        """
        if chain.extended_at is not None:
            raise TruncatedError(
                "TAR archive is truncated after the extended header at "
                f"offset {chain.extended_at}"
            )
        if zero_span is not None and offset == zero_span[1]:
            # The span's end is this call's first block (_place_link_data set _pos
            # to it), so this asks "is this the span just read".
            assert offset == chain.start, (offset, chain.start)
            return self._end_at_zero_span(zero_span, block)
        kind = TarEndKind.SHORT if block else TarEndKind.ABSENT
        self.end = TarEnd(kind, offset, observed_bytes=len(block))
        return self.end

    def _end_at_non_header(
        self,
        parsed: ZeroBlock | RejectedBlock,
        block: bytes,
        offset: int,
        chain: _Chain,
        zero_span: tuple[int, int] | None,
    ) -> TarEnd:
        """End the walk at a full block that is a zero block or no header at all.

        Right after a link's zero span, either one ends the walk on the span's first
        block (:meth:`_end_at_zero_span`). A zero block is the end-of-archive marker,
        even after an extended header. A rejected block after an extended header
        rejects the chain; anywhere else it is the reader's to classify.
        """
        if (
            chain.extended_at is None
            and zero_span is not None
            and offset == zero_span[1]
        ):
            assert offset == chain.start, (offset, chain.start)
            return self._end_at_zero_span(zero_span, block)
        if isinstance(parsed, ZeroBlock):
            # GNU tar 1.35 lists an archive whose last x or L header comes right
            # before the end marker cleanly; the reason names the unused header so
            # the reader can report it.
            reason = (
                ""
                if chain.extended_at is None
                else f"the extended header at offset {chain.extended_at} "
                "describes no member"
            )
            self.end = TarEnd(TarEndKind.ZERO_BLOCK, offset, reason=reason)
        elif chain.extended_at is not None:
            return self._reject(
                offset,
                f"the extended header at offset {chain.extended_at} is followed "
                f"by a block that is no header ({parsed.reason})",
            )
        else:
            self.end = TarEnd(TarEndKind.REJECTED, offset, reason=parsed.reason)
        return self.end

    def _ends_before(self, end: int) -> bool:
        """Whether the stream is known to end before ``end``: its length is a fact,
        or a seekable stream read without a window has no byte at ``end - 1``.
        A forward-only walk answers ``False``: it would have to read up to there."""
        if self._end is not None:
            return self._end < end
        if self._eof_at is not None:
            return self._eof_at < end
        if not self._seekable or self._win is not None:
            return False
        self._seek(end - 1)
        return not self._read(1)

    def _read_extended_header(
        self,
        parsed: HeaderBlock,
        block: bytes,
        offset: int,
        chain: _Chain,
        charge: _Charger,
    ) -> TarEnd | None:
        """Read the data of the extended header at ``offset`` and fold it into
        ``chain``.

        An ``L`` or ``K`` header's data is the member's long name or long link name.
        An ``x`` (or ``X``) header's data is the member's own PAX records; a later
        one replaces an earlier one. A ``g`` header's records replace the global
        records (:meth:`_apply_global`), which apply to this member and every later
        one; a ``g`` header is no part of the chain. The data is charged against the
        member's budget before it is read.

        Returns the walk's end when PAX records do not parse, else ``None``.
        """
        typeflag = parsed.typeflag
        if typeflag != PAX_GLOBAL_TYPE:
            chain.extended_at = offset
        elif chain.extended_at is not None:
            chain.ambiguities.append((Ambiguity.GLOBAL_IN_CHAIN, b"g"))
        # The size frames the header's own data, so a reader that takes a tail in it
        # reads other records or another name, and frames every header after it
        # elsewhere.
        if _size_has_tail(block):
            chain.ambiguities.append((Ambiguity.FIELD_TAIL, typeflag + b" size"))
        charge.claim(
            parsed.size, "an extended header", needs=offset + BLOCKSIZE + parsed.size
        )
        data = self._read_header_bytes(parsed.size)
        if len(data) < parsed.size:
            raise TruncatedError(
                f"TAR archive is truncated inside an extended header at offset {offset}"
            )
        if typeflag == LONG_NAME_TYPE:
            if chain.long_name is not None:
                chain.ambiguities.append((Ambiguity.REPEATED, b"path"))
            chain.long_name = _cut_nul(data)
            return None
        if typeflag == LONG_LINK_TYPE:
            if chain.long_link is not None:
                chain.ambiguities.append((Ambiguity.REPEATED, b"linkpath"))
            chain.long_link = _cut_nul(data)
            return None
        is_global = typeflag == PAX_GLOBAL_TYPE
        try:
            records = parse_pax_records(
                data,
                binary_default=self._global_binary,
                first_wins=is_global,
                charge=charge,
            )
        except CorruptionError as exc:
            # Records that do not parse make a header that does not parse, which the
            # reader classifies like any rejected block.
            return self._reject(offset, str(exc))
        _record_ambiguities(records, chain.ambiguities, is_global=is_global)
        if is_global:
            chain.ambiguities += [
                (Ambiguity.GLOBAL_REPLACED, key)
                for key in self._global
                if key not in records.values and key != b"hdrcharset"
            ]
            self._apply_global(records.values)
            return None
        # A later x header replaces an earlier one for the same member, as GNU tar
        # 1.35 keeps only the last: merging them would let a dropped size frame the
        # member differently.
        if chain.x_seen:
            chain.ambiguities.append((Ambiguity.REPEATED, b"x"))
        chain.x_seen = True
        chain.own = records.values
        chain.sparse_offsets = records.sparse_offsets
        chain.sparse_numbytes = records.sparse_numbytes
        return None

    def _record_member_ambiguities(
        self, entry: TarEntry, chain: _Chain, block: bytes
    ) -> None:
        """Add the shapes that depend on the resolved entry to the chain's, and store
        them all on ``entry``, each once. ``block`` is the member header's block."""
        ambiguities = chain.ambiguities
        # Asked of _resolve's answer, so only a long name a PAX record overrode
        # counts, and a field the typeflag does not use never does.
        if chain.long_name is not None and entry.name_source is NameSource.PAX:
            ambiguities.append((Ambiguity.BOTH_FAMILIES, b"path"))
        if chain.long_link is not None and entry.linkname_source is NameSource.PAX:
            ambiguities.append((Ambiguity.BOTH_FAMILIES, b"linkpath"))
        if (
            (chain.long_name is not None or chain.long_link is not None)
            and chain.x_seen
            and not any(a is Ambiguity.BOTH_FAMILIES for a, _ in ambiguities)
        ):
            ambiguities.append((Ambiguity.MIXED_CHAIN, b"x"))
        # FIELD_TAIL (_field_tails), its common no-tail case inline: this runs for
        # every member.
        if (
            not block[124:136].strip(_NO_DIGIT).isdigit()
            or b"\x00" in block[0:100].rstrip(b"\x00")
            or b"\x00" in block[345:500].rstrip(b"\x00")
            or entry.linkname_source is not None
        ):
            ambiguities += _field_tails(block, entry)
        if ambiguities:
            entry.ambiguities = tuple(dict.fromkeys(ambiguities))

    def _place_next_header(self, entry: TarEntry, header: HeaderBlock) -> None:
        """Set where the header after ``entry`` starts, normally the end of its data
        area.

        A link header's declared blocks need a decision. A PAX size frames them, so
        they are skipped and nothing delivers them (``LinkData.FRAMED``). The
        header's own size field is settled by :meth:`_place_link_data`. A directory
        or link whose header size names no data, with a header right after it, is
        ``SIZE_ON_NO_DATA``.
        """
        self._pos = entry.data_end
        if entry.stored_size:
            self._unchecked_data_end = entry.data_end
            if entry.typeflag in LINK_TYPES:
                entry.link_data = LinkData.FRAMED
                entry.stored_size = 0
        elif entry.size and entry.typeflag in LINK_TYPES:
            self._place_link_data(entry)
        if (
            header.size
            and entry.typeflag in _SIZE_NAMES_NO_DATA
            and entry.link_data is None
            and b"size" not in entry.pax
            and self._header_follows(entry.data_end)
        ):
            entry.ambiguities += ((Ambiguity.SIZE_ON_NO_DATA, b"size"),)

    def _header_follows(self, offset: int) -> bool:
        """Whether the block at ``offset``, where the next header starts, is a member
        or extended header. On a forward-only stream the block is held for the
        header loop to read next, as :meth:`_place_link_data` holds it."""
        held = self._held_block
        if held is not None:
            assert held[0] == offset, (held[0], offset)
            block = held[1]
        else:
            block = self._read_block(offset)
            if not self._seekable:
                self._held_block = (offset, block)
        return len(block) == BLOCKSIZE and isinstance(
            parse_header_block(block, offset), HeaderBlock
        )

    def _place_link_data(self, entry: TarEntry) -> None:
        """Decide where the next header starts after a link header with a size.

        The maintainer ruled (2026-10-17) that a link's declared blocks are skipped,
        so that a zero block among them is not read as the end-of-archive marker. GNU
        tar and ``tarfile`` skip nothing after a link and stop there; 7-Zip skips a
        symlink's blocks. A size alone does not prove the blocks are there, so the
        block right after the header decides, as for a ``DIRTYPE`` header:

        - A member header: the size names no data, and the walk reads that header
          next, as GNU tar, ``tarfile`` and bsdtar read it. The walk records
          :attr:`Ambiguity.SIZE_ON_NO_DATA`, as no known writer puts a size there.
        - A short block or none: the walk reads it next, and the reader reports the
          missing end-of-archive marker.
        - Any other full block (data, or a zero block): the declared blocks are the
          link's data. The walk goes on from their end and ``link_data`` is
          :attr:`LinkData.SKIPPED`. Blocks the archive cuts short are truncation, as
          for a file's data.

        A span that begins with a zero block is read here (once, and no further than
        its end), because zeros there have a second reading: the trailer after a
        header whose blocks were never written. When every byte of it is zero, the
        walk keeps it, and if the walk then ends right at its end (no member header
        follows), :meth:`_end_at_zero_span` moves the end back to the span's first
        block, so the trailer checks see the zeros as the trailer. When the archive
        ends inside such a span, the zero block ends the walk at once and
        ``link_data`` is :attr:`LinkData.ENDS_ARCHIVE`.
        """
        start = entry.data_offset
        block = self._read_block(start)
        if len(block) < BLOCKSIZE or isinstance(
            parse_header_block(block, start), HeaderBlock
        ):
            if not self._seekable:
                self._held_block = (start, block)
            return
        end = start + _round_up(entry.size)
        entry.link_data = LinkData.SKIPPED
        self._pos = end
        self._unchecked_data_end = end
        if block.count(0) != BLOCKSIZE:
            return
        rest = end - start - BLOCKSIZE
        all_zero, read = self._read_zeros(rest)
        if not all_zero:
            return
        if read == rest:
            # Read whole, so the span needs no presence check: on a compressed source
            # that check is a seek back.
            self._unchecked_data_end = None
            self._zero_span = (start, end)
            return
        entry.link_data = LinkData.ENDS_ARCHIVE
        self._unchecked_data_end = None
        self.end = TarEnd(TarEndKind.ZERO_BLOCK, start)
        self._replay = self._replay_from(read, b"", start + BLOCKSIZE + read)

    def _end_at_zero_span(self, span: tuple[int, int], block: bytes) -> TarEnd:
        """End the walk on the first block of a link's zero span, when the block at
        the span's end, ``block``, is no member header.

        The span and what follows it are then the same bytes as a trailer (and
        whatever comes after one) behind a header whose blocks were never written, as
        GNU tar and ``tarfile`` read them, so the trailer checks run from the span's
        first block. The link stays reported (:attr:`LinkData.SKIPPED`).
        """
        start, end = span
        self.end = TarEnd(TarEndKind.ZERO_BLOCK, start)
        self._replay = self._replay_from(
            end - start - BLOCKSIZE, block, end + len(block)
        )
        return self.end

    def _replay_from(self, zeros: int, head: bytes, resume: int) -> _ReplayStream:
        """``zeros`` zero bytes and ``head``, the bytes the walk read up to
        ``resume``, then the stream from ``resume``. The stream is moved there only
        when the replay reaches it, with a forward seek: a seekable stream may have
        been moved since."""
        return _ReplayStream(zeros, head, self._stream, lambda: self._seek(resume))

    def _reject(self, offset: int, reason: str) -> TarEnd:
        self.end = TarEnd(TarEndKind.REJECTED, offset, reason=reason)
        return self.end

    def _apply_global(self, records: dict[bytes, PaxValue]) -> None:
        """Make a global header's records the ones in force.

        They replace the records of any earlier global header, as GNU tar 1.35 reads
        them (``xheader_decode_global`` empties its list first). POSIX and ``tarfile``
        merge them instead; the two readings frame a member
        differently when an earlier global header set ``size`` and a later one does
        not, which would hide a member from one tool or the other (DR-6). Only
        ``hdrcharset`` carries over, archivey's reading rather than a measured one (a
        listing cannot show what GNU tar does with it): it says how to decode names,
        not what they are.
        """
        hdrcharset = records.get(b"hdrcharset")
        if hdrcharset is not None:
            self._global_binary = hdrcharset.value == b"BINARY"
        self._global = dict(records)
        self._global_view = _ReadOnly(self._global)

    def _resolve(
        self,
        header: HeaderBlock,
        offset: int,
        chain: _Chain,
        charge: _Charger,
    ) -> TarEntry:
        """Apply ``chain`` and the global PAX records to the member header at
        ``offset``, and build the member's :class:`TarEntry`.

        Each field takes the strongest source that sets it: a PAX record (the
        member's own over a global one), then a GNU ``L`` or ``K`` header, then the
        header block. The sparse map, when the member has one, is read here too
        (:meth:`_old_gnu_map`, :meth:`_pax_sparse`). An old GNU map's extension
        blocks and a PAX 1.0 map sit in the data area, so ``data_offset`` comes after
        them; a 0.x map is in the PAX records. A PAX size or sparse record that does not parse is
        :class:`CorruptionError`; an old GNU map extension block that does not is
        :class:`_RejectedHeader`.
        """
        own = chain.own
        if own:
            if self._global:
                # The member gets a copy of the global records, here and as text in
                # its extra["tar.pax_headers"]. Registration weighs that text only
                # once both copies are built, so the copy is charged here first: a
                # global header copied into each member with a record of its own is
                # then refused before the copy that crosses the cap is made.
                charge(
                    TEXT_ENTRY_BYTES * len(self._global),
                    "a copy of the PAX global records",
                )
            merged: Mapping[bytes, PaxValue] = _ReadOnly({**self._global, **own})
        else:
            merged = self._global_view

        def pax(key: bytes) -> PaxValue | None:
            value = merged.get(key)
            # Only a GNU.sparse.* record, or a keyword an empty value clears, can
            # be empty here (parse_pax_records); for those this means "not set".
            return value if value is not None and value.value else None

        name, name_source, name_binary = header.name, NameSource.HEADER, False
        if chain.long_name is not None:
            name, name_source = chain.long_name, NameSource.GNU_LONG
        # PAX wins over a GNU long name, whichever came first, as GNU tar applies it.
        # GNU.sparse.name is the real name of a PAX sparse member (whose path is a
        # GNUSparseFile.N placeholder), so it wins over path.
        # Most archives have no PAX records at all; each lookup is skipped for them.
        has_pax = bool(merged)
        # parse_pax_records cut a name at its first NUL and skipped one empty after it.
        for key in (b"path", b"GNU.sparse.name") if has_pax else ():
            value = pax(key)
            if value is not None:
                name, name_source, name_binary = (
                    value.value,
                    NameSource.PAX,
                    value.binary,
                )
        charge.name_member(name)

        typeflag = header.typeflag
        linkname: bytes | None = None
        linkname_source: NameSource | None = None
        linkname_binary = False
        if typeflag in LINK_TYPES:
            linkname, linkname_source = header.linkname, NameSource.HEADER
            if chain.long_link is not None:
                linkname, linkname_source = chain.long_link, NameSource.GNU_LONG
            # An empty linkpath clears the target, as GNU tar 1.35 reads it.
            value = merged.get(b"linkpath") if has_pax else None
            if value is not None:
                linkname, linkname_source, linkname_binary = (
                    value.value,
                    NameSource.PAX,
                    value.binary,
                )

        stored_size = header.size
        pax_size = (
            _pax_int(merged, b"size", charge.name)
            if has_pax and pax(b"size") is not None
            else None
        )
        if pax_size is not None:
            stored_size = pax_size

        uid, gid = header.uid, header.gid
        for key in (b"uid", b"gid") if has_pax else ():
            value = pax(key)
            number = None if value is None else _pax_decimal(value.value)
            if number is None or number > MAX_PAX_ID:
                # A PAX id that is not a number, or is past uid_t's range, is
                # ignored and the header's kept, as GNU tar 1.35 keeps it. GNU tar
                # also reports such an id ("out of range", exit 2); archivey keeps
                # the header's value silently.
                continue
            if key == b"uid":
                uid = number
            else:
                gid = number

        data_offset = offset + BLOCKSIZE
        size = stored_size
        sparse_format: SparseFormat | None = None
        sparse: SparseMap | None = None
        if typeflag == SPARSE_TYPE and header.format is HeaderFormat.GNU:
            sparse_format = SparseFormat.OLD_GNU
            sparse, data_offset = self._old_gnu_map(
                header, data_offset, charge.name, charge
            )
            size = header.sparse_realsize
        elif carries_data(typeflag) and has_pax:
            # Sparse records on a link, device, FIFO or directory describe no data
            # area: the member is not sparse. Without PAX records it has none.
            pax_sparse = self._pax_sparse(
                merged, chain, data_offset, stored_size, charge
            )
            if pax_sparse is not None:
                sparse_format, sparse, data_offset, stored_size, size = pax_sparse

        # The final name decides, after any PAX path or GNU long name: a regular-file
        # typeflag with a name ending in "/" is a pre-POSIX directory entry
        # (``_OLD_STYLE_DIRECTORY_TYPES`` says which typeflags count).
        old_style_directory = typeflag in _OLD_STYLE_DIRECTORY_TYPES and name.endswith(
            b"/"
        )
        if not carries_data(typeflag) and pax_size is None:
            # The size field of a link, device, FIFO or directory announces no data
            # area: the next header follows this one. A PAX size does: GNU tar 1.35
            # skips that many bytes after a directory, a link or a FIFO (measured
            # 2026-10-30), so a member stored in them is no member to it, and the walk
            # skips them too.
            stored_size = 0
        return TarEntry(
            header=header,
            header_offset=chain.start,
            data_offset=data_offset,
            stored_size=stored_size,
            size=size,
            name=name,
            name_source=name_source,
            name_binary=name_binary,
            linkname=linkname,
            linkname_source=linkname_source,
            linkname_binary=linkname_binary,
            uname=header.uname,
            uname_pax=merged.get(b"uname") if has_pax else None,
            gname=header.gname,
            gname_pax=merged.get(b"gname") if has_pax else None,
            uid=uid,
            gid=gid,
            pax=merged,
            has_own_pax=bool(own),
            old_style_directory=old_style_directory,
            sparse_format=sparse_format,
            sparse=sparse,
        )

    def _pax_sparse(
        self,
        merged: Mapping[bytes, PaxValue],
        chain: _Chain,
        data_offset: int,
        stored_size: int,
        charge: _Charger,
    ) -> tuple[SparseFormat, SparseMap, int, int, int] | None:
        """Read a PAX sparse member's map, or return ``None`` when the member is not
        sparse.

        GNU tar writes a sparse file under ``--format=pax`` as a plain file whose
        data area holds only the stored chunks, with ``GNU.sparse.*`` records that
        say where they go. Which of the three encodings the member uses is chosen
        from its own records, in this order:

        - 1.0: a ``GNU.sparse.major`` or ``GNU.sparse.realsize`` record, with a
          major (the member's own or a global one) of 1 or more. The map is the
          first blocks of the data area.
        - 0.1: ``GNU.sparse.map``, one record holding every pair.
        - 0.0: a ``GNU.sparse.size`` record or at least one ``GNU.sparse.offset``
          record. The map is the ``GNU.sparse.offset`` / ``GNU.sparse.numbytes``
          records, in order.

        A ``GNU.sparse.major`` or ``GNU.sparse.realsize`` with none of these is
        :class:`CorruptionError`. ``merged`` is the records in force (the global ones
        under the member's own), ``data_offset`` and ``stored_size`` the data area
        the header and a PAX size declare. Returns ``(format, map, data_offset,
        stored_size, size)``: the chunks' data area, after a 1.0 map's blocks, and
        the logical size.
        """
        own = chain.own
        # GNU tar 1.35 reads any major version of 1 or more as 1.0, whatever the minor
        # (measured with 1.1, 1.5, 2.0 and 9.9) and whatever 0.x records came with it:
        # with a GNU.sparse.size it lists the realsize, and with a GNU.sparse.map it
        # warns about the excess map and still reads the 1.0 map. Only the member's
        # own records choose, as for 0.x below; the major may be a global default.
        if (b"GNU.sparse.major" in own or b"GNU.sparse.realsize" in own) and (
            _sparse_major_1_or_more(merged.get(b"GNU.sparse.major"))
        ):
            realsize_record = merged.get(b"GNU.sparse.realsize")
            if realsize_record is not None and not realsize_record.value:
                # Present and empty is damage, as for the 0.x records below; GNU
                # tar 1.35 and tarfile both refuse it.
                raise CorruptionError(
                    f"TAR PAX record GNU.sparse.realsize of {charge.name} is empty"
                )
            realsize = _pax_int(merged, b"GNU.sparse.realsize", charge.name)
            # The map is the first blocks of the data area. It is read here, as
            # tarfile and GNU tar read it, so a bad map fails the listing as in the
            # other encodings and its entries count against this member's budget.
            self._seek(data_offset)
            map_start, map_end = data_offset, data_offset + stored_size

            def charge_map(nbytes: int, what: str) -> None:
                # The only charge: the entry count, before the entries are read.
                # Each entry is two numbers of at least "0\n".
                entries = nbytes // SPARSE_ENTRY_BYTES
                charge.claim(
                    nbytes, what, needs=map_start + 4 * entries, within=map_end
                )

            sparse, used = read_sparse_map_1_0(
                self._read_header_bytes, stored_size, charge.name, charge_map
            )
            whole_size = stored_size
            data_offset += used
            stored_size -= used
            if realsize is None:
                # No realsize record: GNU tar 1.35 takes the stored size (the header
                # or a PAX `size` record, map blocks included) as the bound, extracts
                # up to the greatest chunk end, and calls the member malformed when a
                # chunk ends past that size. A realsize of 0 stays 0, and a chunk past
                # it fails as in GNU tar.
                size = max(
                    (
                        o + n
                        for o, n in zip(sparse.offsets, sparse.lengths, strict=True)
                    ),
                    default=0,
                )
                if size > whole_size:
                    raise CorruptionError(
                        f"TAR sparse map of {charge.name} has a chunk ending at "
                        f"{size}, past the member's stored size (header or PAX "
                        f"size) of {whole_size} bytes and with no GNU.sparse.realsize"
                    )
            else:
                size = realsize
            return SparseFormat.PAX_1_0, sparse, data_offset, stored_size, size
        # The 0.x encodings are chosen by the presence of the records that define
        # their map, not by their value: a sparse record whose value is empty is
        # damage, and reading the member as a plain file would serve its compacted
        # data as the content. Only the member's own records choose: a map describes
        # one member's data area, so a global sparse record makes no member sparse,
        # as GNU tar 1.35 reads it. The values still read the global defaults.
        if b"GNU.sparse.map" in own:
            sparse = sparse_map_0_1(
                merged[b"GNU.sparse.map"].value, charge.name, charge
            )
            size = _pax_int(merged, b"GNU.sparse.size", charge.name) or 0
            return SparseFormat.PAX_0_1, sparse, data_offset, stored_size, size
        if b"GNU.sparse.size" in own or chain.sparse_offsets:
            sparse = sparse_map_0_0(
                chain.sparse_offsets, chain.sparse_numbytes, charge.name, charge
            )
            size = _pax_int(merged, b"GNU.sparse.size", charge.name) or 0
            return SparseFormat.PAX_0_0, sparse, data_offset, stored_size, size
        if b"GNU.sparse.major" in own or b"GNU.sparse.realsize" in own:
            # GNU tar refuses a major of 0, an empty one, or one that is not a number
            # when no 0.x map came with it. A realsize with no major is refused too:
            # it declares a 1.0 member's logical size, and GNU tar fails on it. (A
            # minor alone is read as a plain file, as GNU tar reads it.) Read as a
            # plain file, the member would serve its map blocks as content.
            major = merged.get(b"GNU.sparse.major")
            version = "(none)" if major is None else shown_value(major.value)
            raise CorruptionError(
                f"TAR member {charge.name} has GNU sparse major version "
                f"{version} and no sparse map"
            )
        return None

    def _old_gnu_map(
        self, header: HeaderBlock, data_offset: int, name: str, charge: _Charger
    ) -> tuple[SparseMap, int]:
        """Read an old GNU map: the header's slots, then 21-slot extension blocks
        while each says another follows and the map has not ended
        (_sparse_extended). Each block is charged before it is kept."""
        pairs: list[int] = []
        charge(len(header.sparse_slots) * SPARSE_ENTRY_BYTES, "sparse map")
        for slot in header.sparse_slots:
            pairs.extend(slot)
        extended = header.sparse_extended
        while extended:
            block = self._read_block(data_offset)
            if len(block) < BLOCKSIZE:
                raise TruncatedError(
                    f"TAR archive is truncated inside the sparse map of {name}"
                )
            try:
                slots = _sparse_slots(block, 0, 21)
            except BadNumber:
                # tarfile rejects the whole header here, and so does the walk.
                raise _RejectedHeader(
                    f"the sparse map of {name} has an extension block with a bad number"
                ) from None
            charge(len(slots) * SPARSE_ENTRY_BYTES, "sparse map")
            for slot in slots:
                pairs.extend(slot)
            extended = _sparse_extended(slots, 21, block[504])
            data_offset += BLOCKSIZE
        return SparseMap.from_pairs(pairs), data_offset


# What a filesystem answers to a seek past the offsets it supports (ext4 for a
# base-256 size of 2**62): the archive is shorter than that offset, as GNU tar reports.
_SEEK_RANGE_ERRNOS = frozenset((errno.EINVAL, errno.EOVERFLOW))


class _ReplayStream:
    """``zeros`` zero bytes, then ``head``, then the rest of ``stream``: a walk's
    view of bytes it had read past, as stream_after_end serves them. The zeros are
    made as they are read, so a long span costs no memory."""

    def __init__(
        self,
        zeros: int,
        head: bytes,
        stream: BinaryIO,
        position: Callable[[], None],
    ) -> None:
        self._zeros = zeros
        self._head = head
        # Where the unread part of ``head`` starts: slicing it on every read would
        # copy a held span of megabytes once per block.
        self._at = 0
        self._stream = stream
        # Puts the stream where the replayed bytes end, once, before its first read.
        self._position: Callable[[], None] | None = position

    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a replayed TAR tail is read in sized steps")
        # Filled across the parts, so a short read means the end, as on the stream.
        n = min(size, self._zeros)
        self._zeros -= n
        out = bytes(n)
        if len(out) < size and self._at < len(self._head):
            end = self._at + size - len(out)
            out += self._head[self._at : end]
            self._at = min(end, len(self._head))
        if len(out) < size:
            if self._position is not None:
                self._position()
                self._position = None
            out += self._stream.read(size - len(out))
        return out


class RestartPoints(Protocol):
    """A codec stream's restart points, as a codec walk's window asks about them
    (``TarReader``'s ``_DecodeThroughSkips``)."""

    def jumps(self, target: int) -> bool:
        """Whether a seek forward to ``target`` would jump a restart point past
        where the stream stands, and so skip decoding the bytes in between."""
        ...

    def remembers(self, target: int) -> bool:
        """Whether the bytes at ``target`` were read ahead of the walk and kept, so
        that everything before them has been decoded once already
        (``SegmentedStream.remember``)."""
        ...


class _Window:
    """A walk's stream that keeps bytes around where it reads: those a look ahead
    fetched before the walk reads them, and up to ``keep_behind`` of those it has
    read (:meth:`TarWalker._window`).

    The bytes it holds run from :attr:`start` to :attr:`end`, where the inner stream
    stands. A seek inside them moves only the read position, and :meth:`peek`
    copies out only what it returns, so a look ahead or a search that reads the
    same bytes again reads none of the inner stream again.

    A forward-only inner is only read forward. A seekable inner (a codec stream)
    is seeked back to an offset before the held bytes. Past them, it is seeked only
    when a restart point lies between the held bytes and the offset
    (:class:`RestartPoints`: bgzip, Seekable Zstandard): the seek then skips decoding
    the bytes in between, and keeps none of them. Otherwise the codec would decode those
    bytes on a seek anyway, so the window reads through to the offset and keeps the hold
    it is asked for. Every move stops at the stream's end, where a seek past it would
    count bytes no decoder produced (a size that lies past the end, which the ratio
    guard then refuses); a read through also learns where the stream ends.
    """

    def __init__(
        self,
        inner: BinaryIO,
        offset: int,
        *,
        head: bytes,
        seekable: bool,
        restarts: RestartPoints | None = None,
    ) -> None:
        self._inner = inner
        self._seekable = seekable
        self._restarts = restarts if seekable else None
        self._buf: bytearray | _FileSpan = bytearray(head)
        self._start = offset
        self._pos = offset
        # Bytes before the read position kept for a seek back: enough to give back
        # a held block, until salvage asks for more.
        self._keep = BLOCKSIZE
        # Where the inner stream ended, once a read of it came back empty.
        self.eof_at: int | None = None
        # The stream ends at or before this offset: a read right after a seek past
        # its end came back empty (_note_end).
        self.ended_by: int | None = None
        self._blind = False
        # The furthest end the held bytes had before a seek moved them.
        self._max_end = offset

    def _jumps(self, offset: int) -> bool:
        """Whether a seek of the inner to ``offset`` skips decoding to it."""
        return self._restarts is not None and self._restarts.jumps(offset)

    def remembers(self, offset: int) -> bool:
        """Whether a seek of the inner to ``offset`` finds bytes read ahead there
        (:meth:`RestartPoints.remembers`)."""
        return self._restarts is not None and self._restarts.remembers(offset)

    @property
    def furthest(self) -> int:
        """The furthest offset of the inner stream this window has read to."""
        return max(self._max_end, self.end)

    @property
    def start(self) -> int:
        return self._start

    @property
    def end(self) -> int:
        return self._start + len(self._buf)

    def keep_behind(self, count: int) -> None:
        self._keep = max(self._keep, count)

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = 0, /) -> int:
        if whence != 0:
            raise ValueError("a TAR walk's window seeks to offsets only")
        if self._start <= offset <= self.end:
            self._pos = offset
            return offset
        if offset > self.end and not self._jumps(offset):
            # Forward: the next read reads the inner on to it (_reach).
            self._pos = offset
            return offset
        assert self._seekable, "a forward-only window never goes back"
        self._inner.seek(offset)
        self._restart(offset)
        return offset

    def _restart(self, offset: int) -> None:
        self._max_end = max(self._max_end, self.end)
        self._buf = bytearray()
        self._start = self._pos = offset
        self.eof_at = None
        # A seek put the held bytes here, and nothing is read yet: when the stream
        # gives none, it ends at or before ``offset``, not exactly there.
        self._blind = True
        self.ended_by = None

    def _reach(self, offset: int) -> None:
        """Make the held bytes reach ``offset``, keeping none of what is passed."""
        self.skip_to(offset)
        self._pos = offset

    def skip_to(self, offset: int, keep: int = 0) -> None:
        """Move the held bytes forward to end at ``offset``, or at the stream's end
        if that comes first, keeping the last ``keep`` bytes before it, held ones
        included, and put the read position at their start. A codec with a restart
        point ahead is seeked there, keeping nothing; any other inner is read
        through (see the class docstring). On an error, the read position stays
        where it was, or moves up to the first held byte if that is later."""
        if offset <= self.end:
            return
        if self._jumps(offset):
            self._inner.seek(offset)
            self._restart(offset)
            return
        self._max_end = max(self._max_end, self.end)
        # Nothing is kept past what ``keep`` asks for, held bytes included: those
        # it covers stay, so a skip just past them, or past the stream's end, gives
        # none back that the window already had.
        self._drop_before(keep)
        try:
            while self.end < offset:
                data = self._inner.read(min(offset - self.end, 1 << 20))
                if not data:
                    self.eof_at = self.end
                    break
                self._buf += data
                self._drop_before(keep)
        except BaseException:
            # Codec damage, or any other error of the inner's read: the read position
            # may be before the held bytes now, where a read would take the bytes held
            # for the ones asked for.
            self._pos = max(self._pos, self._start)
            raise
        self._pos = self._start

    def _drop_before(self, keep: int) -> None:
        """Keep only the last ``keep`` held bytes."""
        drop = len(self._buf) - keep
        if drop > 0:
            del self._buf[:drop]
            self._start += drop

    def peek(self, offset: int, count: int) -> bytes:
        """Up to ``count`` bytes from ``offset`` (at or after :attr:`start`), fewer
        only where the stream ends, without moving the read position."""
        if offset < self._start:
            assert self._seekable, "a forward-only window never goes back"
            pos = self._pos
            self._inner.seek(offset)
            self._restart(offset)
            # The read position stays; a read past the held bytes seeks to it.
            self._pos = pos
        self._fill(offset + count)
        return _take(self._buf, offset - self._start, count)

    def _note_end(self) -> None:
        """A read of the inner came back empty at :attr:`end`: that is the stream's
        end, unless a seek put the held bytes there and nothing was read since, when
        the end is only known to be at or before it."""
        if self._blind and not self._buf:
            self.ended_by = self.end
        else:
            self.eof_at = self.end

    def _fill(self, offset: int) -> None:
        """Read the inner stream on until the held bytes reach ``offset`` or the
        stream ends."""
        while self.end < offset:
            data = self._inner.read(offset - self.end)
            if not data:
                self._note_end()
                return
            self._blind = False
            self._buf += data

    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a TAR walk's window is read in sized steps")
        if self._pos > self.end:
            self._reach(self._pos)
            if self._pos > self.end:
                # The stream ended before the read position.
                return b""
        out = _take(self._buf, self._pos - self._start, size)
        if len(out) < size:
            # One read of the inner for the rest, as a full-count stream does.
            data = self._inner.read(size - len(out))
            if not data:
                self._note_end()
            else:
                self._blind = False
            self._buf += data
            out += data
        self._pos += len(out)
        self._trim()
        return out

    def _trim(self) -> None:
        """Drop held bytes more than ``keep_behind`` before the read position, once
        they are a quarter of what is held (so each byte is moved a bounded number
        of times)."""
        drop = self._pos - self._keep - self._start
        if drop > 0 and drop >= max(len(self._buf) // 4, 1 << 16):
            del self._buf[:drop]
            self._start += drop


def _take(buf: bytearray | _FileSpan, at: int, count: int) -> bytes:
    """``count`` bytes of ``buf`` from index ``at``, fewer where it ends, copied
    once: a ``bytearray`` slice then ``bytes`` would copy them twice, and a
    search's window is 1 MiB."""
    if isinstance(buf, _FileSpan):
        return buf[at : at + count]
    # Both views are released here, the slice too: a view still open when the
    # window grows or trims ``buf`` makes that resize fail, and PyPy frees an
    # unreleased one only at a later collection.
    with memoryview(buf) as view, view[at : at + count] as part:
        return bytes(part)


# How many slices a plain file's window keeps (_FileSpan).
_FILE_SLICES = 4


class _FileSpan:
    """The bytes a :class:`_FileWindow` holds, as the offsets they span in a plain
    file: nothing is read until a slice of them is asked for.

    The last :data:`_FILE_SLICES` slices read stay in memory, and a slice that starts
    inside one reads only what lies past it: a search that starts again just after a
    found header reads again the window the search before read, and a codec window
    serves that from its buffer, so a flood of found headers does not read the file once
    per header. More than one, because the look at the block after each found member's
    data reads elsewhere between two searches. Each slice is one asked for: a search's
    window, a look's step or a header. A slice longer than :data:`_FILE_SLICE_MAX`, such
    as a long PAX header's, is not kept, and one the window has moved past is dropped,
    so the window keeps at most :data:`_FILE_SLICES` times that."""

    def __init__(self, inner: BinaryIO, start: int, length: int = 0) -> None:
        self._inner = inner
        self.start = start
        self.length = length
        self._slices: list[tuple[int, bytes]] = []

    def __len__(self) -> int:
        return self.length

    def __getitem__(self, span: slice) -> bytes:
        lo, hi, _ = span.indices(self.length)
        if hi <= lo:
            return b""
        first, stop = self.start + lo, self.start + hi
        slices = self._slices
        for i, (at, held) in enumerate(slices):
            if at <= first < at + len(held):
                if stop <= at + len(held):
                    if i:
                        slices.insert(0, slices.pop(i))
                    if first == at and stop == at + len(held):
                        return held
                    return held[first - at : stop - at]
                del slices[i]
                # One copy: the held tail through a view, then what lies past it.
                with memoryview(held) as view:
                    out = b"".join(
                        (view[first - at :], self._read(at + len(held), stop))
                    )
                break
        else:
            out = self._read(first, stop)
        if len(out) <= _FILE_SLICE_MAX:
            slices.insert(0, (first, out))
            del slices[_FILE_SLICES:]
        return out

    def _read(self, first: int, stop: int) -> bytes:
        """The file's bytes from ``first`` to ``stop``, fewer only where it ends: a
        read that comes back short is read on."""
        inner = self._inner
        inner.seek(first)
        out = bytearray()
        while len(out) < stop - first:
            data = inner.read(stop - first - len(out))
            if not data:
                break
            out += data
        return bytes(out)

    def __iadd__(self, data: bytes) -> Self:
        # The codec window's read-through appends what it read; a file window
        # overrides every move that reads (_FileWindow), so none appends here.
        raise AssertionError("a file window never holds bytes it read")

    def __delitem__(self, span: slice) -> None:
        assert span.start is None and span.step is None, "only a prefix is dropped"
        drop = min(span.stop, self.length)
        self.start += drop
        self.length -= drop
        start = self.start
        self._slices = [
            (at, held) for at, held in self._slices if at + len(held) > start
        ]


class _FileWindow(_Window):
    """A plain file's window: it holds the same offsets a codec stream's window
    would (:class:`_Window`), so a salvage walk of a plain tar makes the same
    moves and the same two passes as one of the same tar compressed, but it reads
    only the bytes it is asked for, with a seek (:class:`_FileSpan`). A move
    forward reads nothing it passes, and the held bytes are read again from the
    file when asked for. ``size`` is the file's length: the held bytes stop there,
    and reaching it is the stream's end."""

    def __init__(self, inner: BinaryIO, offset: int, *, head: bytes, size: int) -> None:
        super().__init__(inner, offset, head=b"", seekable=True)
        self._size = size
        self._buf = _FileSpan(inner, offset, min(len(head), max(0, size - offset)))
        self._note_size()

    @override
    def _jumps(self, offset: int) -> bool:
        return offset > self.end

    @override
    def _restart(self, offset: int) -> None:
        super()._restart(offset)
        self._buf = _FileSpan(self._inner, offset)

    @override
    def skip_to(self, offset: int, keep: int = 0) -> None:
        if offset <= self.end:
            return
        stop = min(offset, self._size)
        if stop - keep > self.end:
            self._restart(stop - keep)
        self._fill(stop)
        self._drop_before(keep)
        self._pos = self._start

    @override
    def _fill(self, offset: int) -> None:
        stop = min(offset, self._size)
        if stop > self.end:
            buf = self._buf
            assert isinstance(buf, _FileSpan)
            buf.length += stop - self.end
            self._blind = False
        self._note_size()

    def _note_size(self) -> None:
        """Held bytes that reach the file's length reach its end, as a codec read
        that came back empty there would say."""
        if self.end >= self._size:
            self.eof_at = self._size

    @override
    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("a TAR walk's window is read in sized steps")
        if self._pos > self.end:
            self._reach(self._pos)
            if self._pos > self.end:
                return b""
        self._fill(self._pos + size)
        out = _take(self._buf, self._pos - self._start, size)
        self._pos += len(out)
        self._trim()
        return out


# Damaged headers (TarWalker._follow_damaged) ---------------------------------------

# The most headers in a row that failed their checksum and that a walk follows, as for
# RAR (rar.headers._MAX_DAMAGED_HEADER_CHAIN).
_MAX_DAMAGED_HEADER_RUN = 8

# How far a walk reads to tell that a damaged header's size lands on the archive's
# trailer: the end-of-archive marker and only zeros after it, to the end. GNU tar pads
# to its 10240-byte record; 1 MiB is the trailing scan RAR uses for the same question.
_CLEAN_END_SCAN = 1 << 20

# The bytes before the block it checks that a forward-only walk holds to confirm a
# damaged header: the maintainer's ruling for a pipe (2026-11-21).
_FORWARD_HOLD = 4 << 20

# How far one step of the second pass's checked look decodes (_scan_toward).
_SCAN_STEP = 1 << 20
# The longest slice a plain file's window keeps (_FileSpan): a search's window or a
# look's step, with the rest of a header that starts in its last block.
_FILE_SLICE_MAX = max(WINDOW_SIZE, _SCAN_STEP) + BLOCKSIZE

_FORWARD_HOLD_NOTE = (
    "; from a file, the walk could check the header its size points at and go on: "
    "save the archive to a file to read past the damage"
)
# The same note when the source can seek and only streaming=True kept the walk
# forward-only (``stream_members()`` never seeks).
_STREAMING_HOLD_NOTE = (
    "; a random-access walk could check the header its size points at and go on: "
    "open the archive without streaming=True to read past the damage"
)

# The member header types whose data area a bare header frames by its own size, and
# those that carry none: what a run of damaged headers is followed by
# (_bare_next_header). Any other type needs its chain or the block after it.
_BARE_DATA_TYPES = (b"0", b"\x00", b"7")
_BARE_NO_DATA_TYPES = (b"1", b"2", b"5")


# Salvage's header search (TarWalker.salvage_search) ----------------------------


def passes_header_search(block: bytes) -> bool:
    """Whether the 512-byte ``block`` passes salvage's header search: its checksum
    matches, and it has the magic ``ustar\\0`` (POSIX, PAX) or ``ustar  \\0`` (GNU),
    or it is a plausible v7 header (:func:`_plausible_v7`).

    A checksum is a byte sum that a random block passes about once in 2**17; the
    magic adds 48 bits. A v7 header has no magic: its checksum field must hold
    octal text in range and its five number fields octal numbers, which a random
    block passes far less often than its checksum (davi, 2026-11-26).
    """
    magic = block[257:265]
    if magic[:6] == POSIX_MAGIC or magic == GNU_MAGIC:
        try:
            stored = parse_number(block[148:156])
        except BadNumber:
            return False
    else:
        plausible = _plausible_v7(block)
        if plausible is None:
            return False
        stored = plausible
    return _checksum_matches(block, stored) is not None


# What a writer puts in a v7 header's checksum field: an optional leading NUL, then
# spaces or zeros, octal digits, and a NUL or a space (GNU tar and tarfile write
# "%06o\0 ", v7 and others "%6o\0 " or seven digits and a NUL). Bytes after it are
# not read.
_V7_CHECKSUM = re.compile(rb"\x00?[ ]*([0-7]+)(?:[\x00 ]|\Z)")
# Any checksum: the sum of a block with 8 spaces in its checksum field is at least
# 8 * 0x20 (the rest zeros) and below 0o377000 (davi's bound, above the 504 * 255 +
# 256 that a block can sum to).
_V7_CHECKSUM_RANGE = range(0o400, 0o377000 + 1)
# A v7 number field: an optional leading NUL, spaces, at least one octal digit, then
# a NUL, a space or the end of the field. No base-256: it needs GNU magic.
_V7_NUMBER = re.compile(rb"\x00?[ ]*[0-7]+(?:[\x00 ]|\Z)")
# The bytes a checksum field holds as text, as bit flags: 1 for each (the octal
# digits, NUL and space), and 2 for a digit too (_checksum_text_at).
_CHECKSUM_TEXT_BYTES = bytes(
    3 if 0x30 <= c <= 0x37 else 1 if c in (0x00, 0x20) else 0 for c in range(256)
)


def _plausible_v7(block: bytes) -> int | None:
    """The checksum a ``block`` with no magic stores, when it is a plausible v7
    header: not a zero block, its checksum field octal text (not base-256) whose
    value is in :data:`_V7_CHECKSUM_RANGE`, and its mode, uid, gid, size and mtime
    octal numbers. ``None`` otherwise. The checksum itself is checked by the
    caller."""
    match = _V7_CHECKSUM.match(block[148:156])
    if match is None:
        return None
    stored = int(match.group(1), 8)
    if stored not in _V7_CHECKSUM_RANGE:
        return None
    for _name, lo, hi in _FIELDS:
        if _V7_NUMBER.match(block[lo:hi]) is None:
            return None
    return stored


# How many bytes of a search's window the header scans take at a time
# (tar_header_search). Small enough that a header near the search's start ends the
# scan early (a flood of found headers), and large enough that the text-checksum
# scan's setup per stretch stays small next to the scan itself.
_FIND_STRETCH = 64 * BLOCKSIZE


def _ustar_at(window: bytes, start: int, last: int) -> int | None:
    """The first block start from ``start`` to ``last`` (both block starts in
    ``window``) whose block has the ``ustar`` magic and passes
    :func:`passes_header_search`; ``None`` if none. It jumps from one ``ustar`` to
    the next: most blocks hold none. The end bound lets a match start only at a
    candidate's magic up to ``last``."""
    look = start + 257
    while True:
        hit = window.find(b"ustar", look, last + 257 + 5)
        at = hit - 257
        if hit < 0 or at > last:
            return None
        if at % BLOCKSIZE == 0 and passes_header_search(window[at : at + BLOCKSIZE]):
            return at
        look = (at // BLOCKSIZE + 1) * BLOCKSIZE + 257


def _checksum_text_at(window: bytes, start: int, last: int) -> int | None:
    """The first block start from ``start`` to ``last`` (both block starts in
    ``window``, ``start`` <= ``last``) whose checksum field holds only octal digits,
    NULs and spaces, at least one digit among them, and that passes
    :func:`passes_header_search`; ``None`` if none.

    Each byte of the checksum field is taken for every block at once, as a strided
    slice mapped to bit flags (``bytes.translate``, :data:`_CHECKSUM_TEXT_BYTES`)
    and read as one integer with a byte per block. ANDed over the field's eight
    bytes, bit 0 of a block's byte says all are text; ORed, bit 1 says one is a
    digit. Only the blocks with both are checked, so the search runs no Python step
    per block (davi, 2026-11-26). The digit keeps out a field of only spaces, which
    indented source code has at byte 148 of about one block in fifteen."""
    count = (last - start) // BLOCKSIZE + 1
    stride_end = BLOCKSIZE * (count - 1) + 1
    ones = int.from_bytes(b"\x01" * count, "big")
    every = -1
    some = 0
    for k in range(148, 156):
        at = start + k
        flags = window[at : at + stride_end : BLOCKSIZE].translate(_CHECKSUM_TEXT_BYTES)
        value = int.from_bytes(flags, "big")
        every &= value
        if not every & ones:
            return None
        some |= value
    flags = (every & (some >> 1) & ones).to_bytes(count, "big")
    index = flags.find(1)
    while index >= 0:
        at = start + index * BLOCKSIZE
        if passes_header_search(window[at : at + BLOCKSIZE]):
            return at
        index = flags.find(1, index + 1)
    return None


@lru_cache(maxsize=1)
def tar_header_search() -> HeaderSearch:
    """Salvage's :class:`~archivey.internal.salvage.HeaderSearch` for TAR: every
    512-block from the archive's start, each checked by
    :func:`passes_header_search`.

    Two scans, and the first hit of either: one jumps from one ``ustar`` to the
    next, the other checks the blocks whose checksum field is text
    (:func:`_checksum_text_at`), which a v7 header needs. A ustar header whose
    checksum field holds other bytes (a tab, base-256) is found by the first."""

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        # The last candidate position examined: before ``stop``, and with the whole
        # block in the window.
        last = min(len(window) - BLOCKSIZE, stop - 1)
        if last < start:
            return None
        last -= (last - start) % BLOCKSIZE
        # Both scans run over one stretch of the window at a time, so a search
        # that finds a header near its start, as each of a run of headers does,
        # scans that stretch and not the whole window.
        lo = start
        while lo <= last:
            hi = min(last, lo + _FIND_STRETCH - BLOCKSIZE)
            ustar_hit = _ustar_at(window, lo, hi)
            before = hi if ustar_hit is None else ustar_hit - BLOCKSIZE
            if before >= lo:
                v7_hit = _checksum_text_at(window, lo, before)
                if v7_hit is not None:
                    return v7_hit
            if ustar_hit is not None:
                return ustar_hit
            lo = hi + BLOCKSIZE
        return None

    return HeaderSearch(
        find_header,
        step=BLOCKSIZE,
        max_header_size=BLOCKSIZE,
        # What a look at a hinted offset runs over the bytes before it, v7 headers
        # included (``SalvageSegments.confirm_hint``); the walk picks its own.
        unaligned=tar_shifted_header_search(),
        next_header=_block_after_data,
        end_mark=bytes(BLOCKSIZE),
    )


@lru_cache(maxsize=1)
def tar_unaligned_header_search() -> HeaderSearch:
    """Salvage's search for a TAR header at any byte offset, where the walk's phase
    is not proven (a later segment of a compressed stream, design §5): a block with
    the ``ustar`` magic (POSIX or GNU) that passes :func:`passes_header_search`. A v7
    header has no magic to anchor on, so this search takes none. It jumps from one
    ``ustar`` to the next."""

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        return _ustar_anywhere(window, start, min(len(window) - BLOCKSIZE, stop - 1))

    return HeaderSearch(find_header, step=1, max_header_size=BLOCKSIZE)


def _block_after_data(block: bytes) -> int | None:
    """How far past the header ``block`` the block after its data starts, by its size
    field; ``None`` when that does not read. A PAX record can override the size, and
    some writers give a link one that has no data after it: the block there then fails
    its check."""
    try:
        size = parse_number(block[124:136])
    except BadNumber:
        return None
    return None if size < 0 else BLOCKSIZE + size + -size % BLOCKSIZE


def _ustar_anywhere(window: bytes, start: int, last: int) -> int | None:
    """The first offset from ``start`` to ``last`` where a block with the ``ustar``
    magic passes :func:`passes_header_search`; ``None`` if none."""
    look = start + 257
    while look <= last + 257:
        hit = window.find(b"ustar", look, last + 257 + 5)
        if hit < 0:
            return None
        at = hit - 257
        magic = window[hit : hit + 8]
        if (magic[:6] == POSIX_MAGIC or magic == GNU_MAGIC) and passes_header_search(
            window[at : at + BLOCKSIZE]
        ):
            return at
        look = hit + 1
    return None


@lru_cache(maxsize=1)
def tar_shifted_header_search() -> HeaderSearch:
    """Salvage's search for a TAR header where the codec may have handed out a wrong
    count of bytes (``salvage_segments.counts_exactly``): as
    :func:`tar_unaligned_header_search` at every byte offset, and a v7 header, which
    has no magic, where a block starts when no byte was lost. An intact codec stream
    around a damaged tar is the case it keeps: nothing shifted there, and automake
    wrote v7 tars by default for years."""

    def find_header_at(window: bytes, start: int, stop: int, at: int) -> int | None:
        last = min(len(window) - BLOCKSIZE, stop - 1)
        # One stretch at a time, as tar_header_search scans.
        lo = start
        while lo <= last:
            hi = min(last, lo + _FIND_STRETCH - 1)
            ustar_hit = _ustar_anywhere(window, lo, hi)
            before = hi if ustar_hit is None else ustar_hit - 1
            first = lo + -(at + lo) % BLOCKSIZE
            if first <= before:
                v7_hit = _checksum_text_at(
                    window, first, before - (before - first) % BLOCKSIZE
                )
                if v7_hit is not None:
                    return v7_hit
            if ustar_hit is not None:
                return ustar_hit
            lo = hi + 1
        return None

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        return find_header_at(window, start, stop, 0)

    return HeaderSearch(
        find_header, step=1, max_header_size=BLOCKSIZE, find_header_at=find_header_at
    )


class _HoldExceeded:
    """The span a forward-only look ahead would hold is past :data:`_FORWARD_HOLD`."""


_HOLD_EXCEEDED = _HoldExceeded()


def _confirms(parsed: HeaderBlock | ZeroBlock | RejectedBlock) -> bool:
    """Whether ``parsed``, where a damaged header's size points, confirms it: a header
    that passes its checksum and has the ``ustar`` magic (a v7 header has none, and a
    checksum alone is a weak check)."""
    return isinstance(parsed, HeaderBlock) and parsed.format is not HeaderFormat.V7


def _bare_next_header(
    header: HeaderBlock | ZeroBlock | RejectedBlock, pos: int
) -> int | None:
    """Where the header after the damaged member header ``header`` at ``pos`` starts,
    from the header alone, or ``None`` when that takes more than the header (its type
    is an extended header, a link with a size, or one the type byte's damage made).
    Each damaged header in a run is followed again, with its chain, when the walk
    reaches it."""
    if not isinstance(header, HeaderBlock) or not _confirms(header):
        return None
    if header.typeflag in _BARE_DATA_TYPES:
        return pos + BLOCKSIZE + _round_up(header.size)
    if header.typeflag in _BARE_NO_DATA_TYPES and not header.size:
        return pos + BLOCKSIZE
    return None


class _RejectedHeader(Exception):
    """A member's headers do not parse: the walk ends as at a rejected block."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ReadOnly(dict[bytes, PaxValue]):
    """The PAX records in force for a member, shared by members with none of their
    own. A plain ``dict`` on purpose: one is built per member with its own records,
    and a ``MappingProxyType`` would add a layer to every lookup. The ``Mapping``
    annotation on :attr:`TarEntry.pax` is what keeps callers from writing to it;
    the walker never writes to one once it is made."""

    __slots__ = ()


class _HeldSlice(ReadOnlyIOStream):
    """The data of a member a salvage search found and nothing confirms, on a
    forward-only walk (:meth:`TarWalker.open_held_data`)."""

    def __init__(
        self,
        walker: TarWalker,
        start: int,
        length: int,
        draw: Callable[[int], object] | None,
    ) -> None:
        super().__init__()
        self._walker = walker
        self._start = start
        self._length = length
        self._draw = draw
        self._done = 0

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._done

    def in_place(self) -> bool:
        return True

    @override
    def read(self, size: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed TAR member stream")
        left = self._length - self._done
        want = left if size is None or size < 0 else min(size, left)
        if want <= 0:
            return b""
        data = self._walker._held_peek(self._start + self._done, want, self._draw)
        self._done += len(data)
        if len(data) < want:
            # The stream ended: so does this member's data.
            self._length = self._done
        return data


class _ForwardSlice(ReadOnlyIOStream):
    """Forward-only reads of one member's data area, counted by its walker.

    A read that fails after earlier read steps took bytes from the stream keeps
    them (:class:`KeptBytes`), and the next read returns them first, so a retry
    returns every byte or raises again.
    """

    def __init__(
        self, walker: TarWalker, start: int, length: int, quiet_end: bool = False
    ) -> None:
        super().__init__()
        self._walker = walker
        self._start = start
        self._length = length
        self._quiet_end = quiet_end
        # Bytes taken from the walk's stream, kept bytes included.
        self._done = 0
        self._kept = KeptBytes()

    @override
    def tell(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        return self._done - len(self._kept.data)

    def in_place(self) -> bool:
        """Whether the walk is still where this stream reads next."""
        return self._walker._stream_pos == self._start + self._done

    def _give_back(self, data: bytes) -> None:
        # The bytes left the walk's stream: count them there and here, and keep
        # them for the next read.
        self._walker._stream_pos += len(data)
        self._done += len(data)
        self._kept.data += data

    @override
    def read(self, size: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed TAR member stream")
        kept = self._kept
        whole = size is None or size < 0
        error = kept.error
        if error is not None and (whole or not kept.data):
            kept.error = None
            try:
                raise error
            finally:
                # Else the raise's traceback holds this frame and the frame the error.
                del error
        walker = self._walker
        # Before the place check: a walk that lost its position is not in place, and
        # the caller did not move it.
        walker._raise_lost_position()
        if not self.in_place():
            raise ValueError(
                "TAR member data is no longer readable: the walk has moved on"
            )
        held = kept.data
        if held and not whole and (size <= len(held) or error is not None):
            return kept.take(size)
        left = self._length - self._done
        want = left if whole else min(size - len(held), left)
        # The kept bytes stay kept until this read has its data: ``_give_back`` adds
        # the bytes of a read that failed part-way behind them. ``done`` and ``data``
        # let the interrupt arm set the same state whichever line it stopped.
        done = self._done
        data: bytes | None = None
        try:
            data = walker._read(want, DATA_READ_STEP, self._give_back)
            self._done = done + len(data)
            kept.data = b""
        except Exception as exc:
            if whole or not held:
                raise
            # A sized read returns the kept bytes and the next read raises, as a
            # sized read returns the bytes before an error (full count), so a reader
            # in sized steps reaches every byte before the error.
            kept.error = exc
            # The error's traceback keeps this frame: it must not hold the bytes
            # returned, which the caller may drop before the next read.
            del held
            return kept.take()
        except BaseException as exc:
            if data is not None:
                # An interrupt after the read returned: its bytes are kept behind
                # those already kept, and the next read returns them all.
                self._done = done + len(data)
                kept.data = held + data
            elif lost_bytes_on_interrupt(exc) and not self.in_place():
                # The walk counted bytes that never reached this stream: they are
                # gone, and the walk says so from its next read on.
                walker._position_lost = True
            raise
        if held:
            data = held + data
            want += len(held)
            del held
        if self._quiet_end and len(data) < want:
            # A trusted size the stream does not hold: the data ends here, and the
            # walk's next step reports the stream end, where the search goes back.
            self._length = self._done
            return data
        if whole and data and len(data) < want:
            # A read with no size asks for the whole member, so the error at the cut
            # belongs in this call and the bytes before it are not returned. The next
            # read raises a decoder's deferred error, or gets no bytes.
            # When that read raises, they are kept for the retry.
            try:
                rest = walker._read(want - len(data), DATA_READ_STEP, self._give_back)
            except BaseException as exc:
                kept.data = data + kept.data
                if lost_bytes_on_interrupt(exc) and not self.in_place():
                    walker._position_lost = True
                raise
            self._done += len(rest)
            data = b""
        if data and len(data) < want:
            # A short read is the end (ADR 0014). The bytes go to the caller now, and
            # the next read, which gets none, raises.
            return data
        if len(data) < want:
            error = TruncatedError(
                "TAR archive is truncated inside a member's data at offset "
                f"{walker._stream_pos}"
            )
            # The archive ends inside this member, so the walk ends here too, and
            # its next call raises this same error rather than a second report of
            # the same cut.
            walker._failed = error
            raise error
        return data
