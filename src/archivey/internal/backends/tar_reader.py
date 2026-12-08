"""TAR backend on the v2 ABC, over archivey's own header parser (``tar_parser.py``).

On-disk layout::

    [ 512-byte header ][ file data, padded to 512 ]*
    [ 512 zero bytes ][ 512 zero bytes ]   # two null end-of-archive trailers

There is no central directory: listing is a header walk (``REQUIRES_SCANNING``) or a
progressive forward pass. :class:`~archivey.internal.backends.tar_parser.TarWalker`
does the walk and applies each member's extended headers; this module turns each
``TarEntry`` it returns into an :class:`~archivey.ArchiveMember`
(:meth:`TarReader._to_member`), reports what the walk found, and opens member data
from the ``TarSpan`` each member keeps. Compressed forms (``.tar.gz`` / …) wrap the
same layout in a stream codec and behave as **solid** for random member opens.

Random-access reading (``streaming=False``) needs a seekable source (decompressing
first for a compressed tar) and opens any member on demand: a member's stream is a
view over its data area. Forward-only (``streaming=True``, or ``pipe=True`` for a
non-seekable source) walks one progressive pass, via ``_iter_with_data()`` /
``stream_members()``; a member's data is read through the walker, which skips what the
consumer left.

After a full walk, :meth:`TarReader._verify_tar_eof` checks the end, from the
:class:`~archivey.internal.backends.tar_parser.TarEnd` the walk stopped on:

- A header that does not parse → ``CorruptionError``, in both access modes and
  whatever follows it.
- A missing two-block null trailer → ``ARCHIVE_EOF_MARKER_MISSING``.
- A trailer whose first block is zero and whose second is not, after at least one
  member → ``ARCHIVE_EOF_MARKER_MISSING`` (``expected_marker="second_zero_block"``).
  With no member before the zero block it is ``CorruptionError``, so a file that is
  not a tar does not open as an empty one.
- A non-zero byte within ``_MAX_TRAILING_SCAN`` bytes of a complete trailer, or of a
  damaged second trailer block → ``ARCHIVE_TRAILING_DATA``. Zero padding passes.
- A ``DIRTYPE`` header with a size as the last member, the walk stopped on a zero block
  inside the span that size declares → ``MEMBER_DATA_IGNORED`` naming the directory:
  the declared blocks, if there, were read as the marker and hid the members behind
  them, and nothing tells that from a trailer after a header whose blocks were
  never written (:meth:`TarReader._report_directory_span`). A block that is neither a
  header nor zero where the data would begin → ``CorruptionError`` naming the directory.
  A walk that stopped at or past the span's end read all of it: ordinary checks only.

A directory listed from an old-style regular-file header named ``d/`` keeps its declared
``size`` and is reported with ``MEMBER_DATA_IGNORED`` at listing; ``open()``
and ``stream_members()`` deliver the bytes, extraction creates the directory (DR-3). A
``DIRTYPE`` header whose size is a PAX record is read the same way, as GNU tar skips
those bytes.

A symlink or hard link header with a size is listed as a link with no ``size``. When
the block after it is not a member header, or the size is a PAX record, the walker
skips the declared blocks (see ``TarWalker._place_link_data``) and the link is reported
with ``MEMBER_DATA_IGNORED`` at listing; extraction creates the link.

These codes follow the diagnostic policy like any other: a caller who wants one to fail
sets it to ``RAISE`` (``DiagnosticPolicy.STRICT`` does so for all of them).
"""

from __future__ import annotations

import bisect
import io
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, BinaryIO, Literal, assert_never, cast

from archivey.config import ArchiveyConfig
from archivey.cost import (
    AccessCost,
    CostReceipt,
    ListingCost,
    StreamCapability,
)
from archivey.diagnostics import (
    ArchiveEofContext,
    DiagnosticCode,
    DigestContext,
    DirectoryDataContext,
    HeaderAmbiguityContext,
    LinkDataContext,
    MemberHeaderDamageContext,
    MemberHeaderRecordContext,
    ReaderDisagreementContext,
    SalvageScanContext,
    UnknownMemberTypeContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ReadError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.tar_parser import (
    BLOCKSIZE,
    MAX_OFFSET,
    SPARSE_ENTRY_BYTES,
    Ambiguity,
    Budget,
    GlobalRecords,
    LinkData,
    NameSource,
    PaxValue,
    SearchSpace,
    TarEnd,
    TarEndKind,
    TarEntry,
    TarSpan,
    TarWalker,
    shown_value,
    starts_with_header,
    validate_sparse_map,
)
from archivey.internal.base_reader import (
    BaseArchiveReader,
    ReadBackend,
    open_at_script_payload,
    pass_has_data,
)
from archivey.internal.callback_scope import is_own_refusal
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.listing_limits import TEXT_ENTRY_BYTES, metadata_limit_error
from archivey.internal.logs import (
    backends as backends_logger,
    integrity as integrity_logger,
)
from archivey.internal.naming import (
    COMPRESSED_TAR_SHORT_SUFFIXES,
    emit_member_name_normalized,
    normalize_member_name,
)
from archivey.internal.nesting import NestDraws
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.registry import register_reader
from archivey.internal.salvage import ARCHIVE_LAYER, noting_search_limit
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    MemberStreamParts,
)
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
)
from archivey.internal.streams.checked_spans import CheckedSpans, find_checked_spans
from archivey.internal.streams.codecs.segmented import (
    SEGMENT_SPAN,
    SegmentedStream,
    max_segments,
)
from archivey.internal.streams.codecs.segments import (
    SegmentCodec,
    find_next_segment,
    open_segment,
    segment_codec,
)
from archivey.internal.streams.decompressor_stream import StreamChecksumError
from archivey.internal.streams.readahead import ReadAheadStream
from archivey.internal.streams.resume import (
    ask_resume_offset,
    restarts_follow_decoding,
)
from archivey.internal.streams.streamtools import (
    HandleLock,
    LockedStream,
    ReadOnlyIOStream,
    SharedView,
    SparseStream,
    ensure_bufferedio,
)
from archivey.internal.streams.streamtools.binaryio import read_blocking
from archivey.internal.streams.verification import (
    ask_verification_proofs,
    drop_spanning_ceiling,
    mark_spanning_checksum,
    raise_member_level,
)
from archivey.internal.timestamps import TimestampIssue, unix_to_datetime
from archivey.internal.unix_mode import special_file_type_from_tar_typeflag
from archivey.internal.walk_handoff import MemberDataView
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    ContainerFormat,
    MagicSignature,
    MemberExtra,
    MemberStreams,
    MemberType,
    StreamFormat,
    Verification,
    _ReadOnlyDict,
)

if TYPE_CHECKING:
    from archivey.internal.bomb_tracker import ReadRatioTally

# Read size for the trailing-bytes scan. The tail past the trailer is unbounded (a
# concatenated archive, a padded record, arbitrary junk), so it is consumed in chunks
# rather than with one read().
_TRAILING_SCAN_CHUNK = 64 * 1024

# How far past the trailer the trailing-bytes scan looks before it stops. An effort
# bound, not a ceiling: nothing is refused when it is reached, the scan only stops
# looking. `tar` pads to 10 KiB records by default, so a concatenated archive's header
# lands within ~10 KiB of the trailer in the ordinary case; this is a hundred times
# that. Measured on a gzipped tar with an all-zero tail (the worst case, since the scan
# stops at the first non-zero byte), 1 MiB costs ~5 ms. A constant rather than a config
# field: promoting it later is backward compatible, demoting a field is not, and on
# ``ListingLimits`` a ``None`` would have to mean "scan to EOF", inverting what ``None``
# means on every other field there.
_MAX_TRAILING_SCAN = 1 * 2**20

# Stream formats that carry, or can carry, a checksum over the whole decoded stream
# or its last block, which is checked only when the stream's end is read. For these a
# trailing scan that stops at ``_MAX_TRAILING_SCAN`` leaves that checksum unchecked, and
# says so.
_STREAMS_WITH_CHECKSUM = frozenset(
    (
        StreamFormat.GZIP,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.ZSTD,
        StreamFormat.LZ4,
        StreamFormat.LZIP,
        StreamFormat.ZLIB,
    )
)

# The subset whose failed check reads, to archivey, like any other decode failure: the
# bzip2 block CRC and the xz block check. For these, a tail that fails to decode in the
# trailing scan may be a failed check over members already read, and says so.
_STREAMS_WITH_UNTYPED_CHECKSUM = frozenset((StreamFormat.BZIP2, StreamFormat.XZ))

# What :meth:`TarReader._verify_tar_eof` found where the end-of-archive marker belongs:
# no block, a partial one, a non-null block after a zero block that ended at least one
# member (the marker is damaged, the listing whole), a header that does not parse (the
# listing is shortened), or a non-null block after a zero block with no member before
# it.
_EofFinding = Literal[
    "absent", "short", "damaged_second_block", "rejected_header", "no_member"
]

# Typeflags whose member is a file: regular (``0`` and the old NUL), contiguous (``7``)
# and old GNU sparse (``S``) all carry the file's data. Devices, FIFOs and GNU's
# multi-volume continuation (``M``) and volume header (``V``) list as OTHER, their data
# skipped by size. A typeflag none of these sets names is unknown (``_KNOWN_TYPES``).
_FILE_TYPES = frozenset((b"0", b"\x00", b"7", b"S"))
# The walk's read-ahead over a codec stream or a view. Fixed rather than io's default,
# which Python 3.14 raised from 8 KiB to 128 KiB: a larger read-ahead reads and decodes
# further past what the listing needs, so listing costs and source reads would differ
# by Python version.
_WALK_BUFFER = 8 * 1024
# What a salvage walk keeps per found header offset it holds for the second pass
# (``_TarReader._note_found``): about what CPython keeps for an int in a set.
_FOUND_OFFSET_BYTES = 64
# What a later stream segment's stream keeps while the reader is open, once its decoder
# is given back (``SegmentedStream``): its buffered view of the source, the decode
# stages around it, its seek points and its kept error: about 23 kB on CPython 3.11,
# about twice that on free-threaded 3.13. Charged to ``max_metadata_bytes``, so a file
# of many tiny segments cannot grow memory the listing limits do not see.
_SEGMENT_BYTES = 32 << 10
# How many of the other fields one MEMBER_HEADER_AMBIGUOUS report names; it counts
# the rest. A PAX header can hold a shape for thousands of keys.
_AMBIGUOUS_FIELDS_NAMED = 3

# How many followed damaged headers the end-of-pass error names; the rest it counts
# (the same limit as rar.headers._NAMED_DAMAGES).
_NAMED_DAMAGES = 4

# GNU tar's incremental dumps store a directory as a ``D`` (dumpdir) entry, whose data
# lists the directory's contents at dump time. GNU tar extracts it as a directory; the
# list is skipped.
_DIRECTORY_TYPES = frozenset((b"5", b"D"))

_SYMLINK_TYPE = b"2"
_HARDLINK_TYPE = b"1"
# Character and block devices and FIFOs, which carry device numbers.
_DEVICE_TYPES = frozenset((b"3", b"4", b"6"))
# GNU's multi-volume continuation and volume header. GNU tar knows both and extracts
# neither: it skips a ``V`` and refuses an ``M`` ("continued from another volume").
_VOLUME_TYPES = frozenset((b"M", b"V"))
# Every typeflag a member header can have that archivey knows. The extended headers
# (``x``, ``X``, ``g``, ``L``, ``K``) never reach a member: the walker applies them.
_KNOWN_TYPES = (
    _FILE_TYPES
    | _DIRECTORY_TYPES
    | _DEVICE_TYPES
    | _VOLUME_TYPES
    | {_SYMLINK_TYPE, _HARDLINK_TYPE}
)


# The MEMBER_READERS_DISAGREE shapes a TAR header can take.
_TarDisagreement = Literal[
    "file_named_as_directory", "link_name_on_file", "star_prefix", "gnu_prefix_bytes"
]


def _member_type(entry: TarEntry) -> MemberType:
    typeflag = entry.typeflag
    if typeflag in _DIRECTORY_TYPES or entry.old_style_directory:
        return MemberType.DIRECTORY
    if typeflag == _SYMLINK_TYPE:
        return MemberType.SYMLINK
    if typeflag == _HARDLINK_TYPE:
        return MemberType.HARDLINK
    if typeflag in _FILE_TYPES:
        return MemberType.FILE
    if typeflag not in _KNOWN_TYPES and entry.size:
        # An unknown typeflag that declares data: GNU tar extracts it as a regular
        # file with a warning, and 7-Zip 23.01 extracts it as one. The data area is the
        # structure (DR-25; maintainer ruling, 2026-10-17). _to_member reports it.
        return MemberType.FILE
    # Character/block devices, FIFOs, multi-volume and volume headers, and an unknown
    # typeflag with no data.
    return MemberType.OTHER


def _directory_has_data(entry: TarEntry) -> bool:
    """Whether ``entry`` is a directory with a data area: an old-style ``d/``
    regular-file header with a size, or a ``DIRTYPE`` header a PAX ``size`` gave one
    (GNU tar skips those bytes). A GNU dumpdir's data is its listing, not this."""
    if entry.old_style_directory:
        return entry.size > 0
    return entry.typeflag == b"5" and entry.stored_size > 0


def _directory_declaring_blocks(member: ArchiveMember | None) -> TarSpan | None:
    """``member``'s span when it is a ``DIRTYPE`` header with a non-zero size, else None.

    Such a header announces blocks it has no data area for (``NO_DATA_TYPES``), so the
    walker read the next header right behind it; where the walk stopped decides what
    the size meant (:meth:`TarReader._verify_tar_eof`). An old-style ``d/`` regular-file
    header is not this case: its typeflag carries data, which is read by size.
    """
    if member is None:
        return None
    span = member._raw
    assert isinstance(span, TarSpan), "TAR member is missing its span"
    if span.typeflag != b"5" or not span.size or span.stored_size:
        # A stored size is a PAX size, which framed the blocks: they were read.
        return None
    return span


def _declared_span_end(span: TarSpan) -> int:
    """The offset right after the blocks ``span``'s size field declares, were they
    there: a ``NO_DATA`` typeflag's ``data_offset`` is the block after its header and
    its ``stored_size`` is 0, so the span is measured from the declared ``size``."""
    return span.data_offset + (span.size + BLOCKSIZE - 1) // BLOCKSIZE * BLOCKSIZE


# TAR's own extensions. Its pair with each single-file codec (``.tar.gz``, ``.tar.lz``,
# ``.tar.brotli``) the registry makes from ``PAIR_EXTENSIONS`` and the codecs, so a
# codec registered later has one too; the short aliases (``.tgz``) and ``.cbt``
# (comic-book TAR) are listed here.
_TAR_EXTENSIONS: dict[str, ArchiveFormat] = {
    ".tar": ArchiveFormat.TAR,
    ".cbt": ArchiveFormat.TAR,
    **{
        suffix: ArchiveFormat(ContainerFormat.TAR, stream)
        for suffix, stream in COMPRESSED_TAR_SHORT_SUFFIXES.items()
    },
}


# Shared across FILE/HARDLINK members — avoid per-member CompressionMethod construction.
_STORED_COMPRESSION: tuple[CompressionMethod, ...] = (
    CompressionMethod(algo=CompressionAlgorithm.STORED),
)


def _pax_text(entry: TarEntry, key: bytes) -> str | None:
    """The PAX record ``key`` in force for ``entry`` as text, or ``None`` when it is
    absent or empty (``parse_pax_records`` stores an empty value for every keyword
    outside ``_EMPTY_VALUE_SKIPPED``; this helper reads it as absent)."""
    value = entry.pax.get(key)
    if value is None or not value.value:
        return None
    return value.value.decode("utf-8", "surrogateescape")


# A PAX time as GNU tar 1.35 reads it (``decode_timespec``): an optional minus, ASCII
# digits, then an optional point and more digits.
_PAX_TIME = re.compile(r"-?[0-9]+(?:\.[0-9]*)?")


def _pax_time(
    entry: TarEntry, key: str, name: str
) -> tuple[datetime | None, TimestampIssue | None]:
    """Parse a PAX time record (decimal Unix seconds) into a tz-aware UTC datetime.

    Covers the standard ``mtime``, ``atime`` and ``ctime`` records and libarchive's
    ``LIBARCHIVE.creationtime`` extension keyword (not a standard PAX record).

    Returns ``(None, None)`` when the record is absent, and ``(None, TimestampIssue)``
    when it is present but not a number or outside ``datetime``'s range, so a bad
    record is reported the same way as a bad header ``mtime``.

    A number is what GNU tar 1.35 accepts: an optional ``-``, ASCII digits, then
    optionally a ``.`` and more digits (``1000.`` included). Python float syntax
    beyond that (``+1``, ``1e3``, ``1_000``, blanks, ``.5``, ``inf``) is reported,
    as GNU tar reports it ("invalid mtime").
    """
    raw = _pax_text(entry, key.encode())
    if raw is None:
        return None, None
    value = (
        unix_to_datetime(float(raw)) if _PAX_TIME.fullmatch(raw) is not None else None
    )
    if value is not None:
        return value, None
    return None, _tar_time_issue(name, key, shown_value(raw), pax_record=True)


# The ArchiveMember field each TAR time fills, which is what a timestamp diagnostic
# names in every format.
_TAR_TIME_FIELDS = {
    "mtime": "modified",
    "atime": "accessed",
    "ctime": "ctime",
    "LIBARCHIVE.creationtime": "created",
}


def _tar_time_issue(
    name: str, key: str, value_repr: str, *, pax_record: bool
) -> TimestampIssue:
    """The ``MEMBER_TIMESTAMP_INVALID`` finding for one TAR time field.

    ``value_repr`` is the raw PAX record for a record, and the header's ``mtime`` for
    one that ``datetime`` cannot hold.
    """
    label = f"PAX {key}" if pax_record else key
    return TimestampIssue(
        field=_TAR_TIME_FIELDS[key],
        source="tar",
        value_repr=value_repr,
        message=f"Invalid TAR {label} for {quoted(name)}: {value_repr}",
    )


def _modified_time(
    entry: TarEntry, name: str, issues: list[TimestampIssue]
) -> datetime | None:
    """The member's ``modified``: a PAX ``mtime`` when there is one, else the
    header's. A time that is bad or out of range is ``None``, and its issue is added
    to ``issues``. ``name`` is the decoded name, for the message."""
    if entry.pax and _pax_text(entry, b"mtime") is not None:
        modified, issue = _pax_time(entry, "mtime", name)
        if issue is not None:
            issues.append(issue)
        return modified
    if entry.header.mtime is None:
        # A field of only NULs and blanks records no time; GNU tar and tarfile
        # read all NULs as 0, but 1970 would be a guess (DR-1), so the member
        # has no ``modified``.
        return None
    # A hostile out-of-range value (a base-256 mtime beyond datetime's range)
    # must not sink the whole listing, so it degrades to None and is reported.
    modified = unix_to_datetime(entry.header.mtime)
    if modified is None:
        issues.append(
            _tar_time_issue(name, "mtime", repr(entry.header.mtime), pax_record=False)
        )
    return modified


def _set_pax_times(
    member: ArchiveMember,
    entry: TarEntry,
    name: str,
    issues: list[TimestampIssue],
) -> None:
    """Set the times only PAX records hold: ``accessed``, ``ctime`` and
    ``created``. A bad record leaves its field unset and adds its issue to
    ``issues``."""
    accessed, issue = _pax_time(entry, "atime", name)
    if accessed is not None:
        member.accessed = accessed
    elif issue is not None:
        issues.append(issue)
    # PAX ``ctime`` is st_ctime (inode change), never a birth time, so it is
    # ``ctime``, never ``created``.
    ctime, issue = _pax_time(entry, "ctime", name)
    if ctime is not None:
        member.ctime = ctime
    elif issue is not None:
        issues.append(issue)
    # libarchive writes the source's birth time, where the OS has one, as a PAX
    # extension keyword. It is the only TAR writer known to store a birth time.
    birth, issue = _pax_time(entry, "LIBARCHIVE.creationtime", name)
    if birth is not None:
        member.created = birth
    elif issue is not None:
        issues.append(issue)


def _ambiguity_description(ambiguity: Ambiguity, key: bytes) -> str:
    """What a ``MEMBER_HEADER_AMBIGUOUS`` message says the headers have, for one
    field ``key``, and how the walk read it."""
    field = key.decode("ascii", "backslashreplace")
    if ambiguity is Ambiguity.BOTH_FAMILIES:
        gnu = "long name" if key == b"path" else "long link name"
        return f"a GNU {gnu} header that a PAX record overrides; the PAX record is used"
    if ambiguity is Ambiguity.REPEATED:
        return (
            f"{field} set more than once; the last value is used (the first in "
            "a global header)"
        )
    if ambiguity is Ambiguity.GLOBAL_MEMBER_FIELD:
        return (
            f"a global PAX header setting {field}, which then applies to every "
            "member after it"
        )
    if ambiguity is Ambiguity.NUL_IN_VALUE and b"\x00" in key:
        return (
            f"a PAX record whose keyword {field} holds a NUL byte; the whole "
            "keyword is used"
        )
    if ambiguity is Ambiguity.NUL_IN_VALUE:
        return f"a PAX {field} record holding a NUL byte; the value ends there"
    if ambiguity is Ambiguity.MIXED_CHAIN:
        return (
            "both a GNU long name (or link name) header and a PAX x header; "
            "both apply to the member"
        )
    if ambiguity is Ambiguity.GLOBAL_IN_CHAIN:
        return (
            "a global PAX header between an extended header and the member; "
            "the extended header applies to the member"
        )
    if ambiguity is Ambiguity.EMPTY_VALUE:
        return (
            f"an empty PAX {field} record; it is skipped, and the value in "
            "force before it stays"
        )
    if ambiguity is Ambiguity.LEADING_ZERO:
        return f"a PAX {field} with a leading zero; it is read as decimal"
    if ambiguity is Ambiguity.FIELD_TAIL:
        # An extended header's size comes as "x size", "L size", ...
        typeflag, _, header_field = field.rpartition(" ")
        where = (
            f"the {header_field} field of the {typeflag} header before it"
            if typeflag
            else f"a {field} field"
        )
        return (
            f"{where}, with bytes after the NUL or blank that ends it; they are ignored"
        )
    if ambiguity is Ambiguity.SIZE_ON_NO_DATA:
        return (
            "a size on a directory or link header that another header follows; "
            "the size names no data"
        )
    if ambiguity is Ambiguity.SIGNED_CHECKSUM:
        return (
            "a header checksum that matches only the signed sum of its bytes; "
            "it is accepted"
        )
    if ambiguity is Ambiguity.MAGIC_VERSION:
        return (
            "the POSIX magic with a version other than 00 or NULs; the header "
            "is read as ustar"
        )
    if ambiguity is Ambiguity.NEWLINE_IN_VALUE and b"\n" in key:
        return (
            f"a PAX record whose keyword {field} holds a newline; records are "
            "framed by their length, so it is part of the keyword"
        )
    if ambiguity is Ambiguity.NEWLINE_IN_VALUE:
        return (
            f"a PAX {field} value holding a newline; records are framed by "
            "their length, so it is part of the value"
        )
    if ambiguity is Ambiguity.GLOBAL_REPLACED:
        return (
            f"a global PAX header that drops the {field} an earlier global header "
            "set; it no longer applies"
        )
    assert_never(ambiguity)


def _other_fields_sentence(others: list[bytes]) -> str:
    """The sentence that names the other fields of one ambiguity report: the first
    ``_AMBIGUOUS_FIELDS_NAMED`` of them, then a count of the rest. Empty when there
    are none."""
    if not others:
        return ""
    names = [
        quoted(k.decode("ascii", "backslashreplace"))
        for k in others[:_AMBIGUOUS_FIELDS_NAMED]
    ]
    rest = len(others) - len(names)
    if rest > 0:
        names.append(f"{rest} more")
    listed = (
        names[0]
        if len(names) == 1
        else ", ".join(names[:-1])
        + ("," if len(names) > 2 else "")
        + f" and {names[-1]}"
    )
    # Names the other fields only: under one shape a field can be read otherwise
    # than the first (a NUL in a keyword or in a value, a long name or a long link
    # name).
    fields = "field" if len(others) == 1 else "fields"
    return f" Also on {len(others)} more {fields}: {listed}."


# Chunk for a skip decoded through: one chunk of extra memory, whatever the skip.
_SKIP_READ = 64 * 1024


class _DecodeThroughSkips(ReadOnlyIOStream):
    """The walk's handle on a compressed tar's codec stream: skips data by decoding it.

    A random-access walk seeks over each member's data. On a codec stream with no
    restart point past where it is, that seek decodes every byte in between anyway,
    but a seek clears the stream's "read from the start with no gap" proof, so the
    codec's whole-stream checksum (a gzip trailer) could no longer count for the
    members (``TarReader._raise_members_the_codec_checked``). This handle reads those
    bytes instead, at the same decoding cost, and keeps the proof. A skip that a
    restart point can jump (an indexed codec: bgzip, Seekable Zstandard) still seeks,
    since its bytes are never decoded. A restart point of rapidgzip's index does not
    count: rapidgzip indexes only output its prefetch has decoded, so that seek would
    skip no decoding and would lose the proof (``restarts_follow_decoding``). Reading
    those bytes is also faster than asking the child for a restart point at every
    member. Any other seek passes through. A forward read-through that meets the
    stream's end stops there and returns where it stopped: a seek past the end
    would count bytes no decoder produced (a member size that lies past the end),
    and the ratio guard would refuse the archive for them.

    Borrows the codec stream: the reader closes it, never this handle.
    """

    def __init__(self, inner: BinaryIO) -> None:
        super().__init__()
        self._inner = inner
        # Asked once. A standard-library takeover can replace the rapidgzip layer
        # later; the walk then reads through where it could have seeked, which is
        # never wrong.
        self._restarts_skip_decoding = not restarts_follow_decoding(inner)

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        return read_blocking(self._inner, n)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        inner = self._inner
        if whence != io.SEEK_SET:
            return inner.seek(offset, whence)
        here = inner.tell()
        if offset <= here:
            pos = inner.seek(offset, whence)
        else:
            resume = self._resume_ahead(offset)
            if resume is not None:
                # A restart point past here: the seek to it skips decoding. It is
                # a point the codec decoded or indexed, so it lies inside the data.
                here = inner.seek(resume)
            pos = self._read_to(here, offset)
        return pos

    def jumps(self, target: int) -> bool:
        """Whether a seek to ``target`` would jump a restart point past where the
        stream stands (``tar_parser.RestartPoints``)."""
        return target > self._inner.tell() and self._resume_ahead(target) is not None

    def _resume_ahead(self, target: int) -> int | None:
        """The restart point a seek to ``target`` would resume from, when it lies
        past where the stream stands: a point the decoder found, or one of the
        file's own index when seeking was declared (``seekable_members``)."""
        if not self._restarts_skip_decoding:
            return None
        resume = ask_resume_offset(self._inner, target)
        here = self._inner.tell()
        return resume if resume is not None and resume > here else None

    def _read_to(self, here: int, offset: int) -> int:
        """Read the stream from ``here`` to ``offset``, or to its end if that comes
        first, and return where it stopped."""
        inner = self._inner
        remaining = offset - here
        while remaining > 0:
            chunk = read_blocking(inner, min(remaining, _SKIP_READ))
            if not chunk:
                # The stream ends first: stay at its end.
                return inner.tell()
            remaining -= len(chunk)
        return offset

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._inner.tell()

    @override
    def seekable(self) -> bool:
        return True

    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)


def _text_weight(raw: bytes) -> int:
    """At least what the text decoded from ``raw`` weighs in the listing limits
    (``str_retained_bytes``). Valid UTF-8 is what the member keeps (a valid UTF-8
    name wins over ``encoding=``), so it weighs exactly that. Other bytes may
    decode to one character each, so they weigh the upper bound, four per byte."""
    if raw.isascii():
        return len(raw)
    try:
        return 4 * len(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return 4 * len(raw)


def _held_weight(entry: TarEntry) -> int:
    """At least the metadata the member typed from ``entry`` keeps
    (:func:`member_metadata_bytes`, and the sparse map ``_register_member`` adds):
    its name twice (the name and ``raw_name``), its link target, owner names, PAX
    records (``extra["tar.pax_headers"]``) and special file type, and its sparse
    map."""
    total = len(entry.name) + _text_weight(entry.name) + len(entry.typeflag)
    special = special_file_type_from_tar_typeflag(entry.typeflag)
    if special is not None:
        total += len(special)
    uname = entry.uname if entry.uname_pax is None else entry.uname_pax.value
    gname = entry.gname if entry.gname_pax is None else entry.gname_pax.value
    for raw in (entry.linkname, uname, gname):
        if raw:
            total += _text_weight(raw)
    for key, value in entry.pax.items():
        total += TEXT_ENTRY_BYTES + _text_weight(key) + _text_weight(value.value)
    if entry.sparse is not None:
        total += len(entry.sparse) * SPARSE_ENTRY_BYTES
    return total


@dataclass(frozen=True)
class _WalkState:
    """What a found chain may change for the rest of the walk, at one point of it:
    the PAX global records. It is kept from before a found chain until its member is
    confirmed (``_SalvageWalk.provisional``), and from the start of each gap for the
    second pass (``_Gap.state``)."""

    records: GlobalRecords


@dataclass(frozen=True)
class _Gap:
    """A range of a found member's data the first salvage pass read past without
    searching it (``_SalvageWalk.gaps``), and the state a search from its start
    uses (:meth:`_SalvageWalk.search_state`), which the second pass puts back
    before it searches there. The re-walk after the gap before it may end with
    other PAX global records (``TarReader._rewalk``)."""

    start: int
    stop: int
    state: _WalkState


@dataclass
class _SalvageWalk:
    """One walk's salvage mode (``ArchiveyConfig(salvage=...)``): where the default
    walk ended, and what the searches past it have found.

    ``default_end`` is the end the walk would stop on without salvage, with the last
    member and the member count at that point: the pass ends in its error once the
    searches are done (Q3). ``found_at`` is where the chain of the entry about to be
    listed starts, when a search found it. ``trusted`` is, for the member
    just listed, its member header's offset, when a forward-only walk trusted its
    size (``TarWalker.salvage_confirms``).

    A found chain is provisional until its member is confirmed: what it changes for
    the rest of the walk (``_WalkState``) is kept as it stood before the search
    found it, put back when the next search starts (:meth:`search_starts`), and
    dropped when the member is confirmed (:meth:`confirm`). Every way a found member
    ends up unconfirmed (its chain makes no member, the block after its data does
    not confirm it, or nothing confirms the size a forward-only walk trusted) leads
    to a next search, so that one point puts the state back on every path. A gap
    the first pass leaves is such a search, deferred: it keeps the state that
    search starts from (:meth:`search_state`), and the second pass starts from it
    (:meth:`enter_gap`).

    The two-pass rule (design.md, "Notes from the TAR PR"): on a random-access walk (a
    plain file or a codec stream) the first pass reads the layer forward once, and
    ``gaps`` holds, in order, the ranges of found members' data it read past without
    searching them, which the second pass searches. ``known`` is where the chain of each
    member the first pass listed past the default end starts, and every header its
    searches found past its first gap, a chain that made no member included
    (``_note_found``); ``clean_end`` is where a step found the clean end, and
    ``clean_span`` where it can start in the zeros the first pass read to
    the stream's end: the second pass confirms from them a member whose data ends past
    the range it searches. ``gap`` is that range while the second pass runs.
    """

    default_end: TarEnd | None = None
    default_last: ArchiveMember | None = None
    default_count: int = 0
    found_at: int | None = None
    provisional: _WalkState | None = None
    trusted: int | None = None
    limit_reached: bool = False
    gaps: list[_Gap] = field(default_factory=list)
    known: set[int] = field(default_factory=set)
    clean_end: int | None = None
    clean_span: tuple[int, int] | None = None
    gap: tuple[int, int] | None = None
    # While the re-walk decides held entries again (``_TarReader._rewalk``): the
    # offsets in ``known``, sorted, where its look through a member's claim stops.
    stops: list[int] | None = None
    # ``known`` sorted, made once per walk: nothing adds to ``known`` after the
    # first pass (``_note_found`` returns inside a gap, and the re-walk does not
    # search), so every re-walk shares it.
    sorted_known: list[int] | None = None
    # The listing limit's refusal of a held entry (``_TarReader._hold_found``),
    # raised once the members before ``cutoff``, in archive order, are listed.
    refused: ResourceLimitError | None = None
    cutoff: int | None = None
    # The offsets ``_note_found`` charged, in order: what ``_drop_furthest`` can drop.
    noted: list[int] = field(default_factory=list)
    # The first offset it dropped from ``known``: a member whose data ends there or
    # past it can no longer be confirmed as in a listing without the limit.
    forgot_from: int | None = None
    # The default walk's own error, when codec damage ended it (a damaged bzip2
    # block): the pass ends in it once the later segments are walked.
    default_error: ArchiveyError | None = None
    # ``max_search_bytes`` stopped the search for the next segment in the codec's
    # input: its stop is no offset of the decoded stream, and every member listed
    # lies before it.
    codec_limit: bool = False
    # Where the walk expected its next header when codec damage ended a segment
    # (``_salvage_step``): past the lost bytes, in a segment whose decoded start is
    # known, the walk goes on there (``_TarReader._segment_jump``).
    expected: int | None = None
    # The header the walk went on at after a gap, without a search, while the chain
    # it starts is walked: its members are flagged ``"stream_segment"``.
    jumped: int | None = None

    def search_starts(self, walker: TarWalker) -> None:
        """Before a search: the found chain before it, if not confirmed, changed
        nothing that outlives it. Its member was not confirmed, so the PAX global
        records go back to where they stood before it."""
        before, self.provisional = self.provisional, None
        if before is not None:
            walker.restore_global_records(before.records)
        self.trusted = None
        self.jumped = None

    def chain_found(self, walker: TarWalker) -> None:
        """A search found a chain: what it changes is provisional from here."""
        self.provisional = self._state(walker)

    def _state(self, walker: TarWalker) -> _WalkState:
        return _WalkState(walker.global_records())

    def search_state(self, walker: TarWalker) -> _WalkState:
        """The state a search from here starts from: the one before the pending
        found chain, whose member is not confirmed, or the walk's own."""
        if self.provisional is not None:
            return self.provisional
        return self._state(walker)

    def enter_gap(
        self, walker: TarWalker, state: _WalkState, records: GlobalRecords | None
    ) -> None:
        """Before the second pass searches a gap: the state at its start, with
        ``records`` in place of its records when the re-walk after the gap before
        ended with others."""
        walker.restore_global_records(state.records if records is None else records)
        self.provisional = None
        self.trusted = None

    def confirm(self) -> None:
        """The found member is confirmed: what its chain changed stands."""
        self.provisional = None
        self.trusted = None

    def begin(self, end: TarEnd, last: ArchiveMember | None, count: int) -> None:
        """Keep the default walk's end, the first time the walk ends on damage."""
        if self.default_end is None:
            self.default_end = end
            self.default_last = last
            self.default_count = count


@dataclass(frozen=True)
class _Found:
    """What :meth:`TarReader._check_found` decided for a member listed past the
    default walk's end, for its ``MEMBER_FOUND_BY_SCAN`` record: where its chain
    starts, whether a search found it, what confirms it, and where the next search
    starts (``None``: the normal walk goes on)."""

    offset: int
    confirmed: bool
    unchecked: tuple[str, ...]
    how: str
    search_from: int | None
    searched: bool
    method: Literal["header_search", "stream_segment"] = "header_search"


@dataclass(frozen=True)
class _Held:
    """An entry a salvage pass holds until the second pass is done, with what
    :meth:`TarReader._check_found` decided for it. ``records`` are the PAX global
    records the first pass parsed its chain with, for the re-walk after a gap
    (:meth:`TarReader._rewalk`); ``None`` for an entry the second pass found."""

    entry: TarEntry
    found: _Found
    records: GlobalRecords | None


def _held_offset(item: _Held) -> int:
    return item.found.offset


class TarReader(BaseArchiveReader):
    """Reads a TAR archive (plain or compressed) with :class:`TarWalker`.

    A seekable source can open any member, but ``_MEMBER_LIST_UPFRONT`` is False —
    there is no central directory, so a complete list always requires a scan (or a
    finished stream pass).
    """

    # TAR has no central directory and scans lazily: the member list only exists after a
    # scan, so the report peek has nothing to return before one. (RAR scans too, but at
    # open, so its peek has a list.) Once iterated, the base serves the cached list anyway.
    _MEMBER_LIST_UPFRONT = False

    def __init__(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
    ) -> None:
        # password rejection is central: open_archive checks ReadBackend.SUPPORTS_PASSWORD.
        super().__init__(
            format,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        self._encoding = encoding
        # The codec for header and GNU name fields that are not valid UTF-8, and for
        # PAX values that are not.
        self._codec = encoding if encoding is not None else "utf-8"
        self._source = source
        self._compressed = format.stream != StreamFormat.UNCOMPRESSED
        # Streaming only: the buffer in front of the codec stream or the source, built
        # by this reader, so closed by it. Random access keeps each walk's view
        # (``_walker_view``) and each compressed member's view instead, so a reader
        # holds ``_owned_stream`` or ``_walker_view``, never both.
        self._owned_stream: BinaryIO | None = None
        # A compressed tar's codec stream, in either mode. In random access nothing
        # wraps it, so it is closed here explicitly (streaming's buffer also closes it;
        # a second close is a no-op): left to the garbage collector, a stream held by a
        # failed open's traceback would keep its rapidgzip child process running.
        self._owned_codec_stream: BinaryIO | None = None
        # The listed files whose data are the codec stream's own bytes, by data offset:
        # their ranges and members, in listing order, which is offset order. A member
        # rises to CHECKSUM once the codec's block checks cover its range
        # (``_refresh_member_levels``); ``_level_done`` marks those raised.
        self._level_starts: list[int] = []
        self._level_ends: list[int] = []
        self._level_members: list[ArchiveMember] = []
        self._level_done: list[bool] = []
        self._level_lock = threading.Lock()
        # Random access only: the current walk's own buffered view (see _new_walker).
        self._walker_view: BinaryIO | None = None
        # The last PAX records a member without records of its own was built from,
        # and the ``extra["tar.pax_headers"]`` every such member shares
        # (:meth:`_extra_pax_headers`).
        self._shared_pax: tuple[Mapping[bytes, PaxValue], _ReadOnlyDict] | None = None
        # Shared-handle lock: CONCURRENT readers serialize every read of the shared
        # byte stream; streaming readers also take a lock (exclusive / normally
        # uncontended) so the same critical-section shape covers the walk, member
        # reads, the end check and close.
        self._handle_lock = (
            HandleLock()
            if MemberStreams.CONCURRENT in member_streams or streaming
            else None
        )

        # The data offsets of the members a salvage search found and nothing
        # confirms, on a forward-only walk: their data reads from the walk's window
        # and does not move the walk (TarWalker.open_held_data).
        self._held_spans: set[int] = set()
        # The data offsets of found members whose size a forward-only walk trusted
        # (``_SalvageWalk.trusted``): their data ends quietly where the stream ends
        # (TarWalker.open_data, ``quiet_end``).
        self._trusted_spans: set[int] = set()
        # Salvage over a damaged compressed stream's segments (design §5 of
        # ``openspec/changes/salvage-stream-segments``): the decoded stream's segments
        # in one offset space, the codec's segment search, and per later segment the
        # phase of its 512-byte blocks once a header there proves it.
        self._segments: SegmentedStream | None = None
        self._segment_codec: SegmentCodec | None = None
        self._phases: dict[int, int] = {}
        # The decoded bytes of every segment and trial decode, for the archive-wide
        # ratio (one running total over the listing, design §7).
        self._segment_tally: ReadRatioTally | None = None
        self._trials = 0
        # How many later segments' open streams are charged to max_metadata_bytes
        # (_next_segment); a walk started over closes them and takes the charge off
        # (_forget_segments).
        self._segments_kept = 0
        try:
            self._stream = self._open_byte_stream(
                source, format, streaming, member_streams=member_streams
            )
            # The first member's headers are parsed at open, so a file that is not a
            # tar fails here (DR-15b).
            self._walker = self._new_walker()
            salvage = _SalvageWalk()
            # Part of the first listing pass: what it decodes counts toward the cap.
            with self._listing_work():
                first = self._first_entry(self._walker, salvage)
            self._check_first(first)
            # The walk that hands out ``first`` is the open-time one; a random-access
            # walk started over after a discarded failure builds its own.
            self._open_walk: (
                tuple[TarWalker, TarEntry | TarEnd, _SalvageWalk] | None
            ) = (self._walker, first, salvage)
        except ArchiveyError as exc:
            # Release before re-raising: the exception traceback keeps this frame alive
            # and would otherwise pin the owned stream until the caller drops the
            # exception (inventory/fuzz catch-and-continue loops).
            self._release_owned_stream()
            self._stamp_error_context(exc)
            raise
        except BaseException:
            self._release_owned_stream()
            raise

    def _release_owned_stream(self) -> None:
        """Close the streams this reader opened, if any. Safe to call more than once."""
        try:
            # Never both (see __init__), so the codec stream alone needs the finally.
            self._close_walker_view()
            if self._segments is not None:
                # Closes the later segments' streams, not segment 1: that is the
                # codec stream, closed below.
                self._segments.close()
            if self._owned_stream is not None:
                owned, self._owned_stream = self._owned_stream, None
                owned.close()
        finally:
            if self._owned_codec_stream is not None:
                codec, self._owned_codec_stream = self._owned_codec_stream, None
                codec.close()

    def _close_walker_view(self) -> None:
        if self._walker_view is not None:
            view, self._walker_view = self._walker_view, None
            view.close()

    def _open_byte_stream(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        *,
        member_streams: MemberStreams,
    ) -> BinaryIO:
        """The TAR bytes: the source for a plain tar, archivey's codec stream for a
        compressed one."""
        if self._compressed:
            stream = self._open_outer_codec_stream(
                source, format.stream, streaming, member_streams=member_streams
            )
            self._owned_codec_stream = stream
            spans = find_checked_spans(stream)
            if spans is not None:
                # Before the first member is listed (``_refresh_member_levels``).
                spans.watch()
            if not streaming:
                # Each walk buffers its own view (_new_walker). A second buffer here
                # would fill the first one in a loop, and a loop that reaches a damaged
                # codec tail raises and drops the bytes already decoded, though the
                # walk may need none of the tail.
                segmented = self._segmented(source, stream)
                return stream if segmented is None else segmented
            # The walker reads 512-byte blocks: a buffer in front makes each one a copy
            # from memory, not a decoder call. It reads the codec once per read, so a
            # cut member's recoverable prefix comes before its TruncatedError.
            self._owned_stream = ReadAheadStream(
                stream,
                _WALK_BUFFER,
                # On a source that cannot seek, the codec reads what has arrived
                # (_codec_input), and so does this buffer: a short tar on a pipe
                # whose writer keeps it open opens, and its members read, at once.
                fill_arrived=not source.seekable(),
            )
            return self._owned_stream
        if streaming and not source.seekable():
            # The buffer fills from what has arrived, not a full 8 KiB, so a short
            # tar on a pipe whose writer keeps it open opens at once. Its own reads
            # still gather until they are full, as the walker needs.
            view = cast("BinaryIO", source.arrived_view())
            self._owned_stream = cast(
                "BinaryIO", ensure_bufferedio(self._track_source_seeks(view))
            )
            return self._owned_stream
        stream = self._track_source_seeks(source)
        if streaming:
            # Random access buffers each walk's own view instead (_new_walker).
            self._owned_stream = cast("BinaryIO", ensure_bufferedio(stream))
            return self._owned_stream
        return stream

    @property
    def _plain_source_size(self) -> int | None:
        """The file size a plain tar's walk and member views clamp reads to.

        A plain file's length is a fact, so a member read is clamped to the bytes the
        file holds and issued once. A compressed stream's length is not: ``None``.
        """
        assert self._source is not None
        return None if self._compressed else self._source.size

    def _new_walker(self) -> TarWalker:
        """A walker from the start of the archive.

        Streaming: over the reader's one forward stream, whose only reader it is
        (member data is read through it). Random access: over a buffered view of its
        own, which repositions the shared stream under the handle lock when the
        handle is not already there, so member reads never move the walk. A pass
        reads member data through this buffer too, so on a compressed tar the
        buffer's read-ahead into a member's data never makes a member read seek
        the decoder back.
        """
        end = self._plain_source_size
        if self._streaming:
            assert self._source is not None
            return TarWalker(
                self._stream,
                seekable=False,
                end=end,
                source_seekable=self._source.seekable(),
                owner=self._nest.refusal_stamp,
            )
        # Plain file: a read larger than the buffer rewinds the prefetched tail and
        # returns the file's own buffer. Joining the tail on would copy the member.
        # A codec keeps the join: rewinding it would decode the tail again.
        handle: BinaryIO = self._stream
        restarts: _DecodeThroughSkips | None = None
        if self._compressed:
            handle = restarts = _DecodeThroughSkips(handle)

        view = ReadAheadStream(
            SharedView(handle, 0, lock=self._io_guard()),
            _WALK_BUFFER,
            rewind_oversize=not self._compressed,
        )
        # Only one walk runs at a time, and a pass's member streams are closed when it
        # ends, so a walk started over replaces the last one's view.
        self._close_walker_view()
        self._walker_view = view
        # A salvage walk reads through a window from its first search on, a plain
        # file's as a codec stream's: both follow the two-pass rule
        # (TarWalker.salvage_search).
        walker = TarWalker(
            view,
            seekable=True,
            end=end,
            restarts=restarts,
            owner=self._nest.refusal_stamp,
        )
        if self._segments is not None:
            walker.spaces = self._space_of
        return walker

    def _io_guard(self) -> AbstractContextManager[object]:
        return self._handle_lock if self._handle_lock is not None else nullcontext()

    def _walk_guard(self) -> AbstractContextManager[object]:
        """Held around the walker's own reads. A streaming walker reads the shared
        stream directly; a random-access one reads through a locked view."""
        return self._handle_guard() if self._streaming else nullcontext()

    def _step(self, walker: TarWalker) -> TarEntry | TarEnd:
        with self._walk_guard():
            return walker.next_entry(self._header_budget())

    def _first_entry(
        self, walker: TarWalker, salvage: _SalvageWalk
    ) -> TarEntry | TarEnd:
        """The walk's first entry. In salvage mode a first header that does not
        parse is damage at the archive's start, such as a lost start (design
        decision 9): the search runs from there at once, so a file in which it finds
        no header fails at open as it does without salvage."""
        try:
            first = self._step(walker)
        except CorruptionError as exc:
            # A damaged first unit of the codec (design §10): segment 1 holds no
            # header, and the walk goes on in the next segment.
            if from_source_callback(exc) or not self._codec_damage(exc, salvage):
                raise
            salvage.begin(TarEnd(TarEndKind.REJECTED, 0, reason=str(exc)), None, 0)
            salvage.default_error = exc
            found = self._salvage_next(walker, 0, salvage)
            if found is None:
                raise
            return found
        if (
            self._salvage_mode.enabled
            and isinstance(first, TarEnd)
            and first.kind is TarEndKind.REJECTED
        ):
            salvage.begin(first, None, 0)
            found = self._salvage_next(walker, first.offset, salvage)
            if found is not None:
                return found
        return first

    def _check_first(self, first: TarEntry | TarEnd) -> None:
        """Refuse a file whose first block is not a member header or a zero block."""
        if not isinstance(first, TarEnd):
            return
        if first.kind == TarEndKind.ABSENT:
            raise TruncatedError("TAR archive is truncated: the file is empty")
        if first.kind == TarEndKind.SHORT:
            raise TruncatedError(
                f"TAR archive is truncated: it holds {first.observed_bytes} bytes, "
                "less than one header block"
            )
        if first.kind == TarEndKind.REJECTED:
            raise CorruptionError(
                f"Not a TAR archive, or a damaged one: the header at offset "
                f"{first.offset} does not parse ({first.reason})"
            )

    def _header_budget(self) -> Budget:
        """``(bytes left, cap)`` of ``max_metadata_bytes`` for the next member's headers.

        Every walk enforces the running total, so the next member may use what the
        listing has not yet retained. Every TAR accounting path enforces the cap, so
        the total never exceeds it (only a link target read on request is weighed
        without enforcing, and a TAR link's target is in its header). During the
        second salvage pass what the first pass keeps past the header being parsed
        is dropped to make room for it before its bytes are read (``_make_room``),
        so the total stays within the cap there too.
        """
        cap = self._config.listing_limits.max_metadata_bytes
        if cap is None:
            return None
        counted = self._listing_tracker.metadata_bytes
        assert counted <= cap, (counted, cap)
        return (cap - counted, cap)

    @override
    def _reports_member_read(self, member: ArchiveMember) -> bool:
        span = member._raw
        return isinstance(span, TarSpan) and span.damaged_header is not None

    @override
    def _report_member_read(self, member: ArchiveMember) -> None:
        """``MEMBER_HEADER_DAMAGED`` for a member listed from a header that failed its
        checksum (``TarSpan.damaged_header``), on each read and never at listing.

        A TAR member has no checksum of its own: what vouches for its size is the
        header that size pointed at, which passed its checksum. Its other fields are
        checked by nothing.
        """
        span = member._raw
        assert isinstance(span, TarSpan) and span.damaged_header is not None
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_DAMAGED,
            message=(
                f"TAR member {quoted(member.name)} is listed from a header that "
                f"failed its checksum (at offset {span.damaged_header}); the header "
                "its size points at confirmed the size, but its name, type, mode, "
                "owner and times are checked by nothing and may be wrong."
            ),
            context=MemberHeaderDamageContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member.member_id,
                format=ArchiveFormat.TAR.display_name,
                volume_index=None,
                header_offset=span.damaged_header,
            ),
            member=member,
            logger=integrity_logger,
        )

    @override
    def _member_data_is_stream_bytes(self, member: ArchiveMember) -> bool:
        # A TAR is compressed as a whole, so a member's data is a slice of the decoded
        # stream, except a sparse member's, whose holes read as zeros it does not store.
        span = member._raw
        return isinstance(span, TarSpan) and span.sparse is None

    @override
    def _register_member(
        self,
        idx: int,
        member: ArchiveMember,
    ) -> None:
        """Register as the base does, then weigh a sparse member's retained map.

        The map can hold millions of entries from a few kilobytes of compressed
        archive, and it stays on the member's span for the life of the listing.
        """
        super()._register_member(idx, member)
        codec = self._owned_codec_stream
        if (
            codec is not None
            and member.is_file
            and self._member_data_is_stream_bytes(member)
        ):
            if self._in_later_segment(member):
                # A later segment cannot reach the stream's whole-stream check
                # (design §9): only its own units' checks can raise the member.
                self._track_member_level(member)
            elif ask_verification_proofs(codec).content_possible:
                # The codec's checksum covers this member's bytes, and a walk to the
                # end runs it (``_raise_members_the_codec_checked``).
                mark_spanning_checksum(member)
                self._track_member_level(member)
        span = member._raw
        if isinstance(span, TarSpan) and span.sparse is not None:
            self._listing_tracker.account_retained_bytes(
                len(span.sparse) * SPARSE_ENTRY_BYTES
            )

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        """The member walk (``_walk_members``). Damage that ends it before the codec's
        end leaves the codec's checksum unable to run; the members it would cover keep
        their ceiling and are failures of ``verify_all()``
        (``_note_spanning_unreachable``)."""
        try:
            yield from self._walk_members()
        except StreamChecksumError:
            # The codec reported its checksum failing (gzip, zlib, lzip, zstd, LZ4):
            # it stays the ceiling of the members it covers, which verify_all()
            # returns. An xz or bzip2 check failure reads as damage, handled below.
            self._spanning_check_ran("codec")
            raise
        except ArchiveyError as e:
            # Damage ended the walk before the codec's end, so its checksum cannot
            # run. Damage does not lower ``verifiable``: the members only that
            # checksum covers are failures of verify_all() instead.
            self._note_spanning_unreachable("codec", self._listed, e)
            raise
        self._raise_followed_damage()

    def _raise_followed_damage(self) -> None:
        """End a walk that followed a damaged header in :class:`CorruptionError`,
        once every member is listed and the end checked: the archive is damaged
        even though no member was lost (``TarWalker.followed``), as a RAR walk that
        followed one ends."""
        walker = self._walker
        if not walker.followed:
            return
        # The first few are named and the rest counted, as RAR's ``_add_damage``
        # does: an archive of thousands of damaged headers cannot grow the message
        # with its size.
        text = "; also ".join(
            f"the {'extended' if extended else 'member'} header at offset {offset} "
            f"failed its checksum ({reason})"
            for offset, reason, extended in walker.followed[:_NAMED_DAMAGES]
        )
        more = len(walker.followed) - _NAMED_DAMAGES
        if more == 1:
            text += "; and 1 more damaged header was followed"
        elif more > 1:
            text += f"; and {more} more damaged headers were followed"
        listed = "Its member is" if len(walker.followed) == 1 else "Their members are"
        raise CorruptionError(
            f"TAR archive is corrupt: {text}. {listed} listed, and the walk went on "
            "from where each size points, which the header there confirmed."
        )

    def _walk_members(self) -> Iterator[ArchiveMember]:
        """The member walk, one header per pull.

        Each member is registered (and counted against the listing limits) before the
        next header is parsed, so a header bomb stops at the member that crosses a cap.
        A random-access walk started over after a discarded failure walks again from
        the start with a walker of its own.
        """
        if self._open_walk is not None:
            walker, first, salvage = self._open_walk
            self._open_walk = None
        else:
            walker = self._new_walker()
            salvage = _SalvageWalk()
            # Only a listing walk started over after a discarded failure gets here
            # (the base's ``_abandon_walk``): it searches and records again from zero,
            # and the base replays each position's records, so each is kept once. A
            # member read after the listing reads its data area by offset
            # (``_independent_data``) and walks nothing, so no walk for data needs a
            # quiet state of its own.
            self._salvage_mode.restart()
            self._forget_segments()
            with self._translated_errors():
                first = self._first_entry(walker, salvage)
        # A pass reads the data of the member the walk is at through this walker.
        self._walker = walker
        index = 0
        last_member: ArchiveMember | None = None
        # The members the first salvage pass lists after its first gap, held until
        # the second pass has searched the gaps, so the listing keeps archive order.
        held: list[_Held] = []
        # ``None`` once the salvage searches have found nothing more.
        entry: TarEntry | TarEnd | None = first
        if salvage.default_end is not None and isinstance(first, TarEnd):
            entry = None
        while entry is not None:
            # A ResourceLimitError in the first pass while it holds members (a
            # listing limit on a held member or a found header's offset, or a
            # decoder's archive-wide ratio refusal) keeps the members before it in
            # archive order.
            try:
                if isinstance(entry, TarEntry):
                    if salvage.trusted is not None:
                        # The block after a trusted member's data made this entry, and
                        # passed the checks a confirmation makes
                        # (TarWalker.salvage_confirms): the member is confirmed.
                        salvage.confirm()
                    search_from = None
                    if salvage.default_end is not None:
                        # Past the default walk's end every member is an added one.
                        salvage.known.add(entry.header_offset)
                        defer = bool(salvage.gaps)
                        found = self._check_found(walker, entry, salvage)
                        search_from = found.search_from
                        if defer:
                            if not self._hold_found(entry, found, salvage, held):
                                # The listing limit: the second pass may still list
                                # members before this one, in the gaps.
                                entry = None
                                break
                            held.append(_Held(entry, found, walker.chain_records))
                        else:
                            last_member = self._to_member(entry, index)
                            self._emit_found(last_member, index, found)
                            yield last_member
                            index += 1
                    else:
                        last_member = self._to_member(entry, index)
                        yield last_member
                        index += 1
                    if search_from is not None:
                        entry = self._salvage_next(walker, search_from, salvage)
                    else:
                        entry = self._salvage_step(walker, salvage)
                    # The step decoded through the member's data: its blocks may cover
                    # it.
                    self._refresh_member_levels()
                    continue
                start = self._salvage_start(walker, entry, salvage)
                trusted = salvage.trusted
                if (
                    trusted is not None
                    and not salvage.limit_reached
                    and (start is not None or entry.kind is not TarEndKind.ZERO_BLOCK)
                ):
                    # Nothing confirms the size a forward-only walk trusted (the block
                    # at its claimed end, or the stream's end before that): search back
                    # inside the member's data, as far as the walk's window still keeps
                    # it (design.md, "Notes from the TAR PR").
                    start = walker.search_floor(trusted + BLOCKSIZE)
                if start is None:
                    break
                salvage.begin(entry, last_member, index)
                entry = self._salvage_next(walker, start, salvage)
            except ResourceLimitError as exc:
                # Only a refusal of archivey's own limits is recovered from: one out of
                # a callback, a logging handler or the caller's source leaves the read
                # here. It is recovered from while a gap before it is still to search,
                # whether or not a member is held yet.
                if not (held or salvage.gaps) or not is_own_refusal(
                    exc, self._nest.refusal_stamp
                ):
                    raise
                self._first_pass_refused(exc, salvage, held)
                break
        if salvage.gaps and not salvage.limit_reached:
            # Where the first pass's read reached the stream's end inside a search,
            # no step saw the clean end: the zeros it read there say where it is.
            salvage.clean_span = walker.clean_end_span()
            # What the first pass keeps past a header the second pass parses gives
            # way to it, furthest first, before the header's bytes are read: the
            # members first in archive order win.
            walker.make_room = lambda nbytes, at: self._make_room(
                salvage, held, nbytes, at
            )
            try:
                held += self._second_pass(walker, salvage, held)
            finally:
                walker.make_room = None
            held.sort(key=lambda item: item.found.offset)
        limit_at = self._limit_at(salvage)
        if salvage.cutoff is not None:
            limit_at = (
                salvage.cutoff if limit_at is None else min(salvage.cutoff, limit_at)
            )
        if limit_at is not None:
            # The search stopped there for max_search_bytes, which lists nothing
            # after it, or the listing limit holds nothing more from there: a
            # member the first pass found past it is dropped.
            for item in held:
                if item.found.offset >= limit_at:
                    self._listing_tracker.release(item.entry)
            held = [item for item in held if item.found.offset < limit_at]
        for item in held:
            self._listing_tracker.release(item.entry)
            member = self._to_member(item.entry, index)
            self._emit_found(member, index, item.found)
            yield member
            index += 1
        if salvage.refused is not None:
            raise salvage.refused
        self._refresh_member_levels()
        if self._salvage_mode.enabled:
            self._salvage_mode.finish()
        if salvage.default_error is not None:
            # Codec damage ended the default walk: the pass ends in its error (Q3).
            raise noting_search_limit(self._salvage_mode, salvage.default_error)
        if salvage.default_end is not None:
            # The pass ends in the default walk's error (Q3), whatever the searches
            # found after it.
            self._verify_tar_eof(
                walker,
                salvage.default_end,
                last_member=salvage.default_last,
                member_count=salvage.default_count,
                salvage=salvage,
            )
            raise AssertionError("a salvaged TAR walk ended without its error")
        assert isinstance(entry, TarEnd)
        self._verify_tar_eof(walker, entry, last_member=last_member, member_count=index)
        self._raise_members_the_codec_checked()

    # Salvage (ArchiveyConfig(salvage=...)) --------------------------------------------

    @property
    def _salvage_layer(self) -> str:
        """The layer the search runs on: the archive's bytes, or the codec's decoded
        stream for a compressed tar (``RegionSkippedContext.layer``)."""
        if not self._compressed:
            return ARCHIVE_LAYER
        return self._format.stream.name.lower()

    def _salvage_step(
        self, walker: TarWalker, salvage: _SalvageWalk
    ) -> TarEntry | TarEnd:
        """The walk's next entry. Past the default walk's end (a salvage walk after
        a found member), damage inside a chain ends the chain as a header that does
        not parse ends it, so the search runs on from there; before it, every error
        is the default's own."""
        try:
            with self._translated_errors():
                return self._step(walker)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            if self._codec_damage(exc, salvage):
                # Codec damage ends the segment: the search from here meets it
                # again and moves to the next segment (``_salvage_next``), where
                # the walk may go on at this header (``_segment_jump``). The first
                # one is the default walk's own end.
                if salvage.default_end is None:
                    salvage.default_error = exc
                salvage.expected = walker.position
                return TarEnd(TarEndKind.REJECTED, walker.position, reason=str(exc))
            if salvage.default_end is None:
                raise
            return TarEnd(TarEndKind.REJECTED, walker.position, reason=str(exc))

    def _salvage_start(
        self, walker: TarWalker, end: TarEnd, salvage: _SalvageWalk
    ) -> int | None:
        """Where a search starts after the walk ended on ``end``, or ``None`` when
        the walk is over.

        A header that does not parse starts one at its block (design decision 6). A
        zero block does only past the default walk's end, and only when it is no
        clean end: a nested tar's end marker, with the outer archive's members
        after it. The default walk's own clean end, and any end of the stream, start
        none.
        """
        if not self._salvage_mode.enabled or salvage.limit_reached:
            return None
        if end.kind is TarEndKind.REJECTED:
            return end.offset
        if end.kind is not TarEndKind.ZERO_BLOCK or salvage.default_end is None:
            return None
        try:
            with self._translated_errors(), self._walk_guard():
                walker.resume_after_zero_end()
                clean = walker.zeros_to_end(end.offset + BLOCKSIZE)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            # Codec damage after the zero block: the search from it moves on to
            # the next segment.
            return end.offset if self._codec_damage(exc, salvage) else None
        if clean:
            salvage.clean_end = end.offset
            return None
        return end.offset

    def _salvage_next(
        self,
        walker: TarWalker,
        start: int,
        salvage: _SalvageWalk,
        *,
        end: int | None = None,
    ) -> TarEntry | None:
        """Search from ``start`` and parse what the search finds, as the walk parses
        any header. Return the first found member's entry, with
        ``salvage.found_at`` set to where its chain starts, or ``None`` when the
        search finds no more.

        A found header whose chain does not make a member (it does not parse, or
        names data past the end) is passed over: the search goes on at the block
        after it, or at the next byte where the walk's phase is not proven. Each
        search first puts back what the found chain before it changed
        (:meth:`_SalvageWalk.search_starts`). Damage to a codec stream around the
        tar ends the search, as it ends the default walk, except where the stream
        has segments (salvage step 6): in the first pass the search then goes on
        in the next segment, from its first byte (:meth:`_next_segment`).
        """
        # The header the walk expected when codec damage ended its segment, if this
        # search starts there: the next segment may go on at it.
        expected = salvage.expected if salvage.expected == start else None
        salvage.expected = None
        while True:
            salvage.search_starts(walker)
            if end is not None and start >= end:
                return None
            self._forget_phase(walker, start)
            try:
                with self._translated_errors(), self._walk_guard():
                    result = walker.salvage_search(
                        self._salvage_mode,
                        start,
                        layer=self._salvage_layer,
                        end=end,
                    )
            except CorruptionError as exc:
                if from_source_callback(exc):
                    raise
                if not self._codec_damage(exc, salvage):
                    return None
                origin = self._next_segment(exc, salvage)
                if origin is None:
                    return None
                jumped = self._segment_jump(walker, expected, origin, salvage, end)
                expected = None
                if jumped is not None:
                    return jumped
                start = origin
                continue
            if result.found is None:
                damage = walker.take_search_damage()
                if (
                    damage is not None
                    and not result.limit_reached
                    and self._codec_damage(damage, salvage)
                ):
                    # The segment ends on damage after the bytes searched.
                    origin = self._next_segment(damage, salvage)
                    if origin is not None:
                        jumped = self._segment_jump(
                            walker, expected, origin, salvage, end
                        )
                        expected = None
                        if jumped is not None:
                            return jumped
                        start = origin
                        continue
                salvage.limit_reached = salvage.limit_reached or result.limit_reached
                return None
            found = result.found
            self._note_found(found, salvage)
            salvage.chain_found(walker)
            try:
                with self._translated_errors():
                    entry = self._step(walker)
            except CorruptionError as exc:
                if from_source_callback(exc):
                    raise
                entry = None
            if isinstance(entry, TarEntry):
                self._realign(walker, found)
                salvage.found_at = found
                return entry
            start = found + (1 if walker.space(found).phase is None else BLOCKSIZE)

    # Salvage over stream segments (salvage step 6) ---------------------------------

    def _segmented(
        self, source: ArchiveSource, stream: BinaryIO
    ) -> SegmentedStream | None:
        """The random-access walk's stream over a compressed tar's codec stream
        ``stream``, in salvage mode on a seekable source whose codec has a segment
        search (bzip2, xz): a :class:`SegmentedStream`, which reads segment 1 as
        ``stream`` and each later segment the walk finds at an origin of its own.
        ``None`` otherwise: the walk reads ``stream`` as on main."""
        from archivey.internal.streams.codecs import codec_for_stream_format

        if not self._salvage_mode.enabled or not source.seekable():
            return None
        codec = segment_codec(codec_for_stream_format(self._format.stream))
        if codec is None:
            return None
        self._segment_codec = codec
        segmented = SegmentedStream(stream)
        if segmented.checked_spans is not None:
            # Segment 1's spans are watched already (``_open_byte_stream``).
            segmented.checked_spans.watch()
        self._segments = segmented
        return segmented

    def _space_of(self, offset: int) -> SearchSpace:
        """The search space of ``offset`` (``TarWalker.spaces``): segment 1 is the
        decoded stream's own offsets. A later segment whose decoded start ``S`` is known
        (the xz index or the damaged block's stored sizes give it, design §4) counts in
        those offsets too: its space's origin is the segment's origin less ``S``, and
        its phase is the archive's own, proven (design §5). Any other later segment
        counts from its origin, and its phase is that of the header that started the
        chain the walk is on."""
        segments = self._segments
        assert segments is not None
        number = segments.segment_at(offset)
        origin = segments.origin(number)
        if number == 1:
            return SearchSpace(end=origin + SEGMENT_SPAN)
        segment = segments.segment(number)
        assert segment is not None
        if segment.decoded_start is not None:
            return SearchSpace(
                origin - segment.decoded_start,
                number,
                0,
                known=True,
                end=origin + SEGMENT_SPAN,
            )
        return SearchSpace(
            origin,
            number,
            self._phases.get(number),
            known=False,
            end=origin + SEGMENT_SPAN,
        )

    def _forget_segments(self) -> None:
        """Before a walk started over: unmount the later segments the last walk
        found, with their phases and the decoded bytes they counted toward the
        ratio. The walk finds each again through the segment search, which charges
        its search and its trial decodes again and records the bytes between, as a
        fresh walk does (the base replays each record once). The closed streams'
        charge to ``max_metadata_bytes`` comes off with them, and each stream
        mounted again is charged again (:meth:`_next_segment`): the headers the walk
        reads before it reaches a segment do not count streams it no longer
        holds."""
        if self._segments is None:
            return
        self._segments.unmount_later()
        self._listing_tracker.release_kept(_SEGMENT_BYTES * self._segments_kept)
        self._segments_kept = 0
        self._phases.clear()
        self._segment_tally = None
        self._trials = 0

    def _codec_damage(self, exc: BaseException, salvage: _SalvageWalk) -> bool:
        """Whether ``exc`` is codec damage that ends a segment, to walk on from in the
        next one: in salvage mode's first pass over a segmented stream. The second
        pass searches only gaps inside segments, which codec damage ends as it ends a
        search on main."""
        segments = self._segments
        return (
            segments is not None
            and salvage.gap is None
            and segments.failed(exc) is not None
        )

    def _next_segment(self, exc: BaseException, salvage: _SalvageWalk) -> int | None:
        """The origin of the segment after the one whose codec damage raised ``exc``,
        found by the codec's segment search (``codecs.segments``) and mounted on the
        walk's stream; ``None`` when no unit passes before the input ends, or the
        search budget ran out. Its phase is not proven: the next search in it runs
        at every byte offset."""
        segments = self._segments
        codec = self._segment_codec
        assert segments is not None and codec is not None
        number = segments.failed(exc)
        assert number is not None
        if number < segments.count:
            # A search met this damage again; the next segment is mounted already.
            return segments.origin(number + 1)
        bit = segments.failed_bit(number)
        state = self._salvage_mode
        if bit is None or state.limit_reached:
            return None
        if number >= max_segments():
            # The next segment's offsets would pass 2**63: stop, and say so.
            state.limit_reached = True
            state.record_search_limit(
                layer=ARCHIVE_LAYER,
                started_at=bit // 8,
                examined_from=bit // 8,
                stopped_at=bit // 8,
                cause=(
                    f"the walk has {number} stream segments, as many as their "
                    "offsets allow"
                ),
            )
            salvage.limit_reached = True
            salvage.codec_limit = True
            return None
        tally = self._ratio_tally()
        tally.advance(1, segments.reached(1))
        config = self._outer_codec_config(
            self._source_for_segments(), False, self._member_streams
        )
        segment = find_next_segment(
            state,
            codec,
            self._read_codec_input,
            after_bit=bit,
            number=number + 1,
            layer=ARCHIVE_LAYER,
            draw=self._draw_trial,
            config=config,
            failed_decoded=segments.failed_decoded(number),
        )
        if segment is None:
            if state.limit_reached:
                salvage.limit_reached = True
                salvage.codec_limit = True
            return None
        # The segment's stream stays open with the reader: charge what it keeps,
        # until a walk started over closes it (_forget_segments).
        self._listing_tracker.keep(
            _SEGMENT_BYTES, "the streams of the salvage walk's stream segments"
        )
        self._segments_kept += 1
        view = SharedView(
            self._source_for_segments(),
            0,
            lock=self._io_guard(),
            probe_source_size=False,
        )
        # As the archive's own codec stream: read only through views, where a
        # repeated verdict would drop the prefix of the read that meets the damage.
        decoded = open_segment(codec, view, segment, config, repeat_verdict=False)
        stream = self._codec_stage(decoded, tally=tally, key=segment.number)
        return segments.mount(segment, stream)

    def _source_for_segments(self) -> ArchiveSource:
        assert self._source is not None
        return self._source

    def _read_codec_input(self, offset: int, size: int) -> bytes:
        """``size`` bytes of the codec's input from ``offset``, fewer only where it
        ends: what the segment search reads."""
        view = SharedView(
            self._source_for_segments(),
            offset,
            lock=self._io_guard(),
            probe_source_size=False,
        )
        out = bytearray()
        while len(out) < size:
            chunk = read_blocking(view, size - len(out))
            if not chunk:
                break
            out += chunk
        return bytes(out)

    def _ratio_tally(self) -> ReadRatioTally:
        from archivey.internal.bomb_tracker import ReadRatioTally

        if self._segment_tally is None:
            self._segment_tally = ReadRatioTally()
        return self._segment_tally

    def _draw_trial(self, count: int) -> None:
        """Count a trial decode's output toward the listing's decoded bytes and the
        archive-wide ratio, as a segment's read counts (design §7)."""
        self._trials += 1
        self._draw_stage_bytes(count, self._ratio_tally(), -self._trials)

    def _realign(self, walker: TarWalker, found: int) -> None:
        """A header found where the walk's phase is not proven made a member: the
        chain it starts is walked at its phase (design §5, "a header found by an
        unaligned search"), until the walk falls back to a search
        (:meth:`_forget_phase`)."""
        space = walker.space(found)
        if space.segment is not None and space.phase is None:
            self._phases[space.segment] = (found - space.origin) % BLOCKSIZE

    def _segment_jump(
        self,
        walker: TarWalker,
        expected: int | None,
        origin: int,
        salvage: _SalvageWalk,
        end: int | None,
    ) -> TarEntry | None:
        """The entry at the header the walk expected after codec damage
        (``expected``), read in the segment just mounted at ``origin``, when both
        that header's segment and this one count in the decoded stream's offsets and
        the header lies past the lost bytes (design §5, first row): the walk goes on
        there as the normal walk, without a search. ``None`` when it does not apply,
        or the header there makes no member: the search then runs from the
        segment's first byte, which covers the bytes before it. ``end`` bounds it as
        it bounds the search the jump stands in for."""
        if expected is None:
            return None
        before = walker.space(expected)
        space = walker.space(origin)
        if not (before.known and space.known):
            return None
        target = space.origin + (expected - before.origin)
        if target < origin or (space.end is not None and target >= space.end):
            return None
        if end is not None and target >= end:
            return None
        walker.resume_at(target)
        salvage.chain_found(walker)
        try:
            with self._translated_errors():
                entry = self._step(walker)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            entry = None
        if not isinstance(entry, TarEntry):
            salvage.search_starts(walker)
            return None
        self._note_found(target, salvage)
        salvage.found_at = target
        salvage.jumped = target
        return entry

    def _forget_phase(self, walker: TarWalker, start: int) -> None:
        """A search from ``start`` in a later segment runs at every byte offset
        again: the phase a found header proved holds only for its own chain. A tar
        stored in a member at an offset that is not a multiple of 512 makes a chain
        at its own phase, and the outer tar's headers after it are at another."""
        space = walker.space(start)
        if space.segment is not None:
            self._phases.pop(space.segment, None)

    def _in_later_segment(self, member: ArchiveMember) -> bool:
        """Whether ``member``'s data lies in a segment after the first."""
        span = member._raw
        return (
            self._segments is not None
            and isinstance(span, TarSpan)
            and self._segments.segment_at(span.data_offset) > 1
        )

    def _codec_spans(self) -> CheckedSpans | None:
        """The checked spans the members' levels are raised from: every segment's,
        in the walk's offsets, or the codec stream's own."""
        if self._segments is not None:
            return self._segments.checked_spans
        codec = self._owned_codec_stream
        return find_checked_spans(codec) if codec is not None else None

    def _search_position(self, at: int) -> int:
        """The search position of the space ``at`` is in, in the walk's offsets."""
        space = self._walker.space(at)
        return space.origin + self._salvage_mode.position(
            self._salvage_layer, None, space.segment
        )

    def _limit_at(self, salvage: _SalvageWalk) -> int | None:
        """Where ``max_search_bytes`` stopped a search, in the walk's offsets: nothing
        found at or past it is listed. ``None`` when it stopped none, or stopped the
        search for the next segment in the codec's input, past every member found."""
        state = self._salvage_mode
        if not state.enabled or state.limit_at is None or salvage.codec_limit:
            return None
        segment = state.limit_segment
        if segment is None:
            return state.limit_at
        assert self._segments is not None
        space = self._space_of(self._segments.origin(segment))
        return space.origin + state.limit_at

    def _note_found(self, found: int, salvage: _SalvageWalk) -> None:
        """Keep the offset of a block the search found for the second pass.

        Such a block confirms a member whose data ends there, whether or not its chain
        makes a member, and the second pass answers from these past its gap. Only the
        first pass of a walk that has left a gap keeps them: the second pass asks only
        about positions past a gap's end, and a forward-only walk never asks. Each one
        is charged to ``max_metadata_bytes`` (``_FOUND_OFFSET_BYTES``), so a flood of
        headers that make no member cannot grow memory the listing limits do not see."""
        if (
            self._streaming
            or not salvage.gaps
            or salvage.gap is not None
            or found in salvage.known
        ):
            return
        self._listing_tracker.charge_walk(
            _FOUND_OFFSET_BYTES, "offsets of headers the salvage search found"
        )
        salvage.known.add(found)
        bisect.insort(salvage.noted, found)

    def _check_found(
        self, walker: TarWalker, entry: TarEntry, salvage: _SalvageWalk
    ) -> _Found:
        """Decide what confirms a member listed past the default walk's end, and
        where the next search starts (:class:`_Found`); :meth:`_emit_found` records
        it once the member has its place in the listing.

        Every such member is flagged (the add-only rule): one a search found, and one
        the normal walk reached after a confirmed found member. For a member a search
        found, the next search starts at the block after its header when nothing
        confirms it (design decision 6); ``None`` lets the normal walk go on. A
        member the normal walk reached is followed by the walk when the block at its
        claimed end confirms it, or when a forward-only walk cannot see that far
        (its size is then trusted). Otherwise it is searched inside, as a found
        member that nothing confirms: its size points past the archive's end, or
        the block at its claimed end is not a header.

        On a random-access walk (the two-pass rule, design.md "Notes from the TAR
        PR"), the first pass looks at the block after a found member's data by
        moving forward to it, whatever its size (a codec decodes, a plain file
        seeks to the hold before it). When that block does not confirm it, the
        search goes on from the first byte the walk's window still keeps, at most
        4 MiB before the block, and the data before that is a gap for the second
        pass. The second pass does not decode past the gap it searches to look: a
        member whose data ends past the gap is confirmed when the first pass listed
        a member there or found the clean end there.
        """
        searched = salvage.found_at is not None
        found = salvage.found_at if searched else entry.header_offset
        assert found is not None
        salvage.found_at = None
        gap = salvage.gap
        try:
            with self._translated_errors(), self._walk_guard():
                looked = walker.salvage_confirms(
                    far_to=None if gap is None else gap[1],
                    keep=None if gap is None else entry.header.offset + BLOCKSIZE,
                    stops=salvage.stops,
                    budget=self._salvage_mode,
                    layer=self._salvage_layer,
                )
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            looked = False
        far = walker.looked_far
        # The second pass, past its gap and the hold: what the first pass listed
        # there answers. A member the walk reached that it does not confirm is
        # searched inside, since the walk cannot go on past the gap.
        known = looked is None and not self._streaming
        if known:
            pos = walker.position
            span = salvage.clean_span
            looked = (
                pos in salvage.known
                or pos == salvage.clean_end
                or (span is not None and span[0] <= pos <= span[1])
            )
            forgot = salvage.forgot_from
            if not looked and forgot is not None and pos >= forgot:
                # A found offset there was dropped to make room (_drop_furthest):
                # without the limit it may have confirmed this member, so the listing
                # ends before it, in the limit's error.
                assert salvage.refused is not None
                raise salvage.refused
        # ``None``: a forward-only walk cannot see the block after the data within
        # the span it holds. The member's size is then trusted: the walk reads
        # on through its data. When the block there does not confirm the member, or
        # the stream ends first, the search goes back through the bytes the window
        # still holds. This fallback stays for forward-only walks.
        trusted = looked is None
        confirmed = bool(looked)
        provisional = salvage.provisional
        # Whether a g header in the found chain changed the global records.
        global_in_chain = (
            searched
            and provisional is not None
            and walker.global_records().records is not provisional.records.records
        )
        if confirmed and searched:
            salvage.confirm()
        # Otherwise the chain stays provisional: an unconfirmed member's next search
        # puts back what it changed, and a trusted member's waits for the block
        # after its data.
        if trusted:
            # The member header, not the chain's start: a search back starts after
            # it, so the chain before it is not found again.
            salvage.trusted = entry.header.offset
            if self._streaming:
                self._trusted_spans.add(entry.data_offset)
        if searched and looked is False and self._streaming:
            self._held_spans.add(entry.data_offset)
        # A member the walk reached whose size points past the archive's end, or
        # whose claimed end holds a block that is not a header: the walk cannot go
        # on from there, so the search goes inside its data, as for a found member
        # that nothing confirms (recall-first). A member inside the claim is then
        # listed, not lost behind it.
        reached = not searched and not confirmed
        beyond = reached and (known or walker.points_past_end())
        past = beyond or (reached and looked is not None)
        search_from: int | None = None
        unread = 0
        if (searched or past) and not confirmed and not trusted:
            # After the member's own header: its data is searched, and the chain
            # before it is not found again.
            after_header = entry.header.offset + BLOCKSIZE
            search_from = after_header
            if far:
                search_from = walker.search_floor(search_from)
                unread = search_from - after_header
                if gap is None and unread:
                    # A search deferred to the second pass: it starts from what a
                    # search from here would, without this chain if unconfirmed.
                    salvage.gaps.append(
                        _Gap(after_header, search_from, salvage.search_state(walker))
                    )
        # Reached at the header the walk expected past a stream's lost bytes, at a
        # decoded offset the stream's structure gives, or by the walk on from that
        # member: its position is checked.
        at_jump = searched and salvage.jumped == found
        walked = salvage.jumped is not None
        unchecked: tuple[str, ...] = () if walked else ("position",)
        if searched and entry.header.offset == found and walker.found_name_full:
            unchecked += ("name",)
        if at_jump:
            how = (
                "the walk went on at the header it expected after the bytes the "
                "compressed stream lost, at the decoded offset the compressed "
                "stream's structure gives (its index or the damaged block's stored "
                "sizes)"
                + (
                    ", and the header after its data passes the same checks"
                    if confirmed
                    else "; nothing after its data confirms its size, so the search "
                    "goes on inside its data"
                )
            )
        elif past:
            how = (
                "the walk reached it from a member the search found, and its size "
                + (
                    "points past the end of the archive"
                    if beyond
                    else "ends where no header passes the same checks"
                )
                + ", so the search goes on inside its data"
            )
        elif trusted:
            how = (
                ""
                if searched
                else "the walk reached it from a member the search found; "
            ) + (
                "its data runs past the bytes a forward-only read holds, so its size "
                "is trusted and the walk reads on through it; if the header after "
                "its data does not pass the same checks, the search goes back "
                "inside the last of its data"
            )
        elif not searched:
            how = (
                "the walk reached it from a member it went on to past the bytes the "
                "compressed stream lost"
                if salvage.jumped is not None
                else "the walk reached it from a member the search found"
            ) + (
                ", and the header after its data passes the same checks"
                if confirmed
                else ""
            )
        elif confirmed:
            how = (
                "the header after its data passes the same checks, so its size is "
                "confirmed"
            )
        elif unread and gap is None:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside the last of its data that the walk still holds, and a "
                "second pass over the stream searches the rest"
            )
        elif unread:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside the last of its data that the walk still holds"
            )
        else:
            how = (
                "nothing after its data confirms its size, so the search goes on "
                "inside its data"
            )
        if searched and not confirmed and global_in_chain:
            how += (
                "; a global PAX header in its chain applies to later members only "
                "if the header after its data passes the same checks"
                if trusted
                else "; a global PAX header in its chain applies to it alone, "
                "because nothing confirms it"
            )
        return _Found(
            found,
            confirmed,
            unchecked,
            how,
            search_from,
            searched,
            "stream_segment" if walked else "header_search",
        )

    def _emit_found(self, member: ArchiveMember, index: int, found: _Found) -> None:
        """Record ``MEMBER_FOUND_BY_SCAN`` for ``member``, listed at ``index``."""
        # A repeat reader (an inner tar built again to reach member data) finds the
        # members the listing's reader found and flagged (``SalvageRequest.repeat``).
        if self._salvage_mode.repeat:
            return
        space = self._walker.space(found.offset)
        offset = found.offset - space.origin
        where = f"at offset {offset}"
        if space.segment is not None and space.known:
            where += (
                f" of the {self._salvage_layer} stream, in its segment "
                f"{space.segment} (the compressed stream's structure, its index or "
                "the damaged block's stored sizes, gives the size of the bytes lost "
                "before it)"
            )
        elif space.segment is not None:
            where += (
                f" of segment {space.segment} of the {self._salvage_layer} stream "
                "(counted from the segment's first byte: the size of the bytes lost "
                "before it is not known)"
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_FOUND_BY_SCAN,
            message=(
                f"TAR member {quoted(member.name)} was "
                + (
                    "reached by salvage's walk"
                    if found.method == "stream_segment"
                    else "found by salvage's header search"
                )
                + f" {where}, past damage: {found.how}."
                + (
                    " Nothing says it belongs at this level of the archive (it may "
                    "be a member of an archive stored inside another member)."
                    if "position" in found.unchecked
                    else ""
                )
            ),
            context=SalvageScanContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                format=ArchiveFormat.TAR.display_name,
                method=found.method,
                offset=offset,
                confirmed=found.confirmed,
                unchecked=found.unchecked,
                segment=space.segment,
                decoded_offset_known=space.known,
            ),
            member=member,
            logger=backends_logger,
        )

    def _hold_entry(self, entry: TarEntry) -> None:
        """Charge an entry a salvage pass holds until the second pass is done to the
        listing limits, as one member and at least the metadata its member will keep
        (:func:`_held_weight`), so the walk's header budget counts it. Registration
        takes the charge off and counts the member itself."""
        self._listing_tracker.hold(
            entry,
            _held_weight(entry),
            "held for the second salvage pass",
            name=entry.name.decode("utf-8", "replace"),
        )

    @staticmethod
    def _pass_refused(
        exc: ResourceLimitError, salvage: _SalvageWalk, stood: int
    ) -> None:
        """End a salvage pass at a ``ResourceLimitError`` that no hold made room
        for: keep the first refusal for the listing to raise, and list nothing from
        ``stood``, where the refusing pass stood (``_SalvageWalk.cutoff``)."""
        if salvage.refused is None:
            salvage.refused = exc
        salvage.cutoff = stood if salvage.cutoff is None else min(salvage.cutoff, stood)

    def _first_pass_refused(
        self, exc: ResourceLimitError, salvage: _SalvageWalk, held: list[_Held]
    ) -> None:
        """End the first pass at a ``ResourceLimitError`` while it holds members
        or has left a gap: a listing limit (a held member, a found header's offset,
        which can come before any member is held), or a decoder's archive-wide ratio
        refusal. The second pass still searches the gaps before it, and the listing
        lists what it can hold up to where the first pass's search had reached, then
        raises ``exc`` (:meth:`_hold_found`). After a decoder refusal the second pass
        stays bounded: it decodes only offsets the ratio guard already judged, and a
        read past the refused offset raises again. No ``revisiting`` block is open, so
        the position is the first pass's own."""
        stood = self._search_position(self._walker.position)
        if held:
            stood = max(stood, held[-1].found.offset + 1)
        self._pass_refused(exc, salvage, stood)

    def _hold_found(
        self,
        entry: TarEntry,
        found: _Found,
        salvage: _SalvageWalk,
        held: list[_Held],
    ) -> bool:
        """Hold ``entry`` (:meth:`_hold_entry`), found at ``found.offset``, for the
        listing after the second pass. Where the listing limits refuse it, the members
        first in archive order win, as in a one-pass listing: the entry of ``held``, the
        first pass's, furthest in the archive past this one is dropped to make room, and
        nothing from its offset on is listed (``_SalvageWalk.cutoff``). ``False`` when
        nothing held lies past this entry, or it lies past the cutoff: it is not listed,
        and the walk searches no further. The listing raises the first refusal once the
        members before the cutoff are listed (``_SalvageWalk.refused``)."""
        offset = found.offset
        while salvage.cutoff is None or offset < salvage.cutoff:
            try:
                self._hold_entry(entry)
            except ResourceLimitError as exc:
                if not is_own_refusal(exc, self._nest.refusal_stamp):
                    raise
                if salvage.refused is None:
                    salvage.refused = exc
                if self._drop_furthest(salvage, held, offset) is None:
                    break
                continue
            return True
        salvage.cutoff = (
            offset if salvage.cutoff is None else min(salvage.cutoff, offset)
        )
        return False

    def _drop_furthest(
        self, salvage: _SalvageWalk, held: list[_Held], past: int
    ) -> int | None:
        """Drop what the first pass keeps for the listing furthest in the archive
        past offset ``past``, to make room for what lies before it: the members first in
        archive order win, as in a one-pass listing. That is the last held entry, or the
        last offset of a header its search found (``_note_found``), whichever lies
        further. Nothing from its offset on is listed (``_SalvageWalk.cutoff``), and the
        listing ends in the limit's error. Returns the bytes freed, or ``None`` when
        nothing lies past ``past``."""
        held_at = held[-1].found.offset if held else -1
        noted_at = salvage.noted[-1] if salvage.noted else -1
        at = max(held_at, noted_at)
        if at <= past:
            return None
        tracker = self._listing_tracker
        before = tracker.metadata_bytes
        if held_at == at:
            tracker.release(held.pop().entry)
        else:
            salvage.noted.pop()
            tracker.release_walk(_FOUND_OFFSET_BYTES)
            salvage.known.discard(at)
            salvage.sorted_known = None
            salvage.forgot_from = (
                at if salvage.forgot_from is None else min(salvage.forgot_from, at)
            )
        salvage.cutoff = at if salvage.cutoff is None else min(salvage.cutoff, at)
        if salvage.refused is None:
            cap = self._config.listing_limits.max_metadata_bytes
            assert cap is not None
            salvage.refused = metadata_limit_error(
                cap,
                f"what salvage held from offset {at} on gave way to earlier data",
                owner=self._nest.refusal_stamp,
            )
        return before - tracker.metadata_bytes

    def _make_room(
        self, salvage: _SalvageWalk, held: list[_Held], nbytes: int, at: int
    ) -> int:
        """Free at least ``nbytes`` of what the listing retains for a header the
        second pass parses at offset ``at`` (:data:`MakeRoom`), dropping what the
        first pass keeps past it, furthest first (:meth:`_drop_furthest`). Returns
        the bytes freed, fewer when nothing more lies past ``at``: the header's
        parse is then refused, and nothing from it on is listed."""
        freed = 0
        while freed < nbytes:
            dropped = self._drop_furthest(salvage, held, at)
            if dropped is None:
                break
            freed += dropped
        return freed

    def _second_pass(
        self, walker: TarWalker, salvage: _SalvageWalk, held: list[_Held]
    ) -> list[_Held]:
        """The second salvage pass of a random-access walk: search the gaps the first pass
        recorded (``_SalvageWalk.gaps``), in order, and return what it lists there.
        After each gap, the entries the first pass held after it (``held``) are
        decided again when the gap held a PAX global header, or when a member found
        there ends where the one pass goes on (:meth:`_rewalk`).

        The walk goes back to the first gap once, which on a codec stream decodes
        again from a restart point, and reads forward from there: each search is bounded
        by its gap's end, and a member found in a gap is followed by the normal walk
        while that walk stays in the gap. So the layer decodes at most twice,
        whatever the member count. A search the second pass would need behind where
        it stands searches the window it keeps instead (``_check_found``); there is
        no third pass."""
        out: list[_Held] = []
        layer = self._salvage_layer
        reached = 0
        # The records in force at the first pass's end, for the walk after this one.
        final = walker.global_records()
        # The records the re-walk after the last gap ended with, at this gap's start.
        rewalked: GlobalRecords | None = None
        gaps = salvage.gaps
        for number, gap in enumerate(gaps):
            at_start, rewalked = rewalked, None
            gap_stop = gap.stop
            if salvage.cutoff is not None and gap.start >= salvage.cutoff:
                # The listing limit lists nothing from here (_hold_found).
                break
            if gap_stop <= reached:
                continue
            if gap.start >= reached:
                # A global header the first pass read after this gap does not
                # apply to what the search finds in it. A walk that ran on into the
                # gap from the one before has the state in force already.
                salvage.enter_gap(walker, gap.state, at_start)
            start = max(gap.start, reached)
            salvage.gap = (start, gap_stop)
            confirmed_end: int | None = None
            space = walker.space(start)
            try:
                with self._salvage_mode.revisiting(
                    layer,
                    start - space.origin,
                    gap_stop - space.origin,
                    segment=space.segment,
                ):
                    # A refusal no hold made room for (a header bigger than the
                    # cap, say) ends the pass where it stood, read here before
                    # revisiting puts the first pass's position back.
                    try:
                        entry = self._salvage_next(walker, start, salvage, end=gap_stop)
                        while entry is not None:
                            found = self._check_found(walker, entry, salvage)
                            if not self._hold_found(entry, found, salvage, held):
                                break
                            out.append(_Held(entry, found, None))
                            confirmed_end = None
                            if found.search_from is None:
                                confirmed_end = walker.position
                            if found.search_from is not None:
                                entry = self._salvage_next(
                                    walker, found.search_from, salvage, end=gap_stop
                                )
                                continue
                            reached = max(reached, walker.position)
                            if walker.position >= gap_stop:
                                break
                            step = self._salvage_step(walker, salvage)
                            if isinstance(step, TarEntry):
                                entry = step
                                continue
                            after = self._salvage_start(walker, step, salvage)
                            if after is None:
                                break
                            entry = self._salvage_next(
                                walker, after, salvage, end=gap_stop
                            )
                    except ResourceLimitError as exc:
                        if not is_own_refusal(exc, self._nest.refusal_stamp):
                            raise
                        stood = max(
                            self._search_position(start),
                            out[-1].found.offset + 1 if out else start,
                        )
                        self._pass_refused(exc, salvage, stood)
            finally:
                salvage.gap = None
            if (
                salvage.limit_reached
                or salvage.refused is not None
                and (salvage.cutoff is not None and salvage.cutoff <= gap_stop)
            ):
                break
            in_force = walker.global_records()
            following = gaps[number + 1].start if number + 1 < len(gaps) else None
            # A member the second pass confirmed whose data ends past the gap: the
            # one-pass walk goes on there.
            reached_at = (
                confirmed_end
                if confirmed_end is not None and confirmed_end >= gap_stop
                else None
            )
            rewalked = self._rewalk(
                walker, salvage, held, gap_stop, following, reached_at
            )
            walker.restore_global_records(in_force)
        walker.restore_global_records(final)
        return out

    def _rewalk(
        self,
        walker: TarWalker,
        salvage: _SalvageWalk,
        held: list[_Held],
        start: int,
        stop: int | None,
        reached_at: int | None,
    ) -> GlobalRecords | None:
        """Decide again the entries the first pass held from ``start``, a gap's end,
        to ``stop``, the next gap's start, as the one-pass walk decides them, now
        that the second pass has searched the gap; replace them in ``held``, and
        return the PAX global records in force at the next gap's start, or ``None``
        when that gap's own (``_Gap.state``) stay right.

        Two things the first pass could not know change how the one-pass walk
        reads a held entry. A global header inside the gap reached only the second
        pass, so the held entries were parsed with older records (design.md, "the
        two-pass rule"). And a member the second pass confirmed ends where the one
        pass goes on (``reached_at``): the held entries before that end are inside
        its data and dropped, and the entry there is reached, not found by a
        search, so its chain is no longer provisional. Each entry decided again can
        change the next one the same way: its records, and whether it is confirmed
        and so reaches the next.

        Each entry is decided by :meth:`_check_found`, with its chain provisional
        when it was found (``_SalvageWalk.chain_found``), as in the first pass. The
        re-walk stops where the walk's state equals the first pass's (the same
        records, and the entry reached or found as there), and the first pass's
        entries stand from there. It reads forward from where the second pass
        stands, never back past what the window keeps, so the layer still decodes
        at most twice. A confirmed end past the next gap's start, a chain that no
        longer makes a member, or one behind what the walk's window keeps stops the
        re-walk; the first pass's entries from there keep its decisions. A chain the
        first pass passed over as noise, and a header it read as data inside a
        member that is now confirmed, are not looked at again, and no new gap is
        recorded.
        """
        # ``held`` is in archive order: a bisection finds where the gap's held
        # entries start and end, so the re-walks look at each entry a bounded
        # number of times, not once per gap.
        index = bisect.bisect_left(held, start, key=_held_offset)
        end = len(held)
        if stop is not None:
            end = bisect.bisect_left(held, stop, lo=index, key=_held_offset)
        # Where the last confirmed member's data ends, while the walk goes on there.
        confirmed_end = reached_at
        changed = False
        try:
            while True:
                # Any parse below can drop held entries past it to make room for its
                # headers (_make_room), so the bound is read again before each step.
                end = min(end, len(held))
                if index >= end and confirmed_end is None:
                    break
                if confirmed_end is not None:
                    if stop is not None and confirmed_end > stop:
                        return None
                    # The held entries inside a confirmed member's data: the one pass
                    # never reads them as headers.
                    inside = next(
                        (
                            i
                            for i in range(index, end)
                            if held[i].found.offset >= confirmed_end
                        ),
                        end,
                    )
                    for item in held[index:inside]:
                        self._listing_tracker.release(item.entry)
                    del held[index:inside]
                    end -= inside - index
                    if index == end or held[index].found.offset != confirmed_end:
                        # No held entry where the one pass goes on: the first pass
                        # passed a chain there over as noise, or read no header there.
                        # The one pass reaches it: a global header in it applies.
                        if not self._reread_reached_chain(walker, confirmed_end):
                            return None
                        changed = True
                        confirmed_end = None
                        continue
                old = held[index]
                offset = old.found.offset
                reached = confirmed_end == offset
                records = walker.global_records()
                if old.records == records and reached != old.found.searched:
                    # The state the first pass read this entry in: its decisions
                    # stand from here.
                    return None
                if not walker.reread_at(offset):
                    return None
                if not reached:
                    salvage.found_at = offset
                    salvage.chain_found(walker)
                # Pass 1 already recorded each damaged header this chain follows.
                followed = len(walker.followed)
                try:
                    with self._translated_errors():
                        entry = self._step(walker)
                except CorruptionError as exc:
                    if from_source_callback(exc):
                        raise
                    entry = None
                del walker.followed[followed:]
                if (
                    not isinstance(entry, TarEntry)
                    or entry.data_offset != old.entry.data_offset
                ):
                    salvage.found_at = None
                    salvage.search_starts(walker)
                    return None
                salvage.gap = (start, MAX_OFFSET if stop is None else stop)
                # Outside every gap: the look past the member's claim stops only where
                # the first pass found a header.
                if salvage.sorted_known is None:
                    salvage.sorted_known = sorted(salvage.known)
                salvage.stops = salvage.sorted_known
                try:
                    found = self._check_found(walker, entry, salvage)
                finally:
                    salvage.gap = None
                    salvage.stops = None
                changed = True
                self._listing_tracker.release(old.entry)
                # The old entry keeps its slot while the new one is charged, so a
                # replacement moves no entry after it; an
                # eviction pops only entries past it.
                if not self._hold_found(entry, found, salvage, held):
                    del held[index]
                    return None
                held[index] = _Held(entry, found, records)
                index += 1
                if found.search_from is None:
                    salvage.confirm()
                    confirmed_end = entry.data_end
                else:
                    # Its chain was found and nothing confirms it: what it changed goes
                    # back, as at the search that follows it in the first pass. A
                    # member the walk reached keeps what its chain changed.
                    if found.searched:
                        salvage.search_starts(walker)
                    confirmed_end = None
        except ResourceLimitError as exc:
            # A refusal no hold made room for, while the entry at ``index`` is
            # parsed again: nothing from it on is listed.
            if not is_own_refusal(exc, self._nest.refusal_stamp):
                raise
            # A confirmed member's data ends where the walk stands, and the held
            # entries from there on lie past it. The cutoff is that end, even with
            # no held entry left, so the members the re-walk confirmed stay listed.
            if confirmed_end is not None:
                stood = confirmed_end
            else:
                stood = held[index].found.offset if index < len(held) else start
            self._pass_refused(exc, salvage, stood)
            return None
        return walker.global_records() if changed else None

    def _reread_reached_chain(self, walker: TarWalker, offset: int) -> bool:
        """Read the chain at ``offset``, where a confirmed member's data ends and the
        first pass listed nothing, as the one-pass walk reaches it (``_rewalk``):
        a global header in it applies to what follows, as in any reached chain,
        and the walk ends there, so the next entry is found by a search. ``False``
        when the window no longer keeps it, or when it makes a member the first
        pass did not list: the re-walk stops there."""
        if not walker.reread_at(offset):
            return False
        # Pass 1 already recorded each damaged header this chain follows.
        followed = len(walker.followed)
        try:
            with self._translated_errors():
                entry = self._step(walker)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            entry = None
        del walker.followed[followed:]
        return not isinstance(entry, TarEntry)

    def _raise_members_the_codec_checked(self) -> None:
        """Raise every listed file to ``CHECKSUM`` when the codec's checksum covered it.

        Runs when a walk has ended. On a compressed tar the end-of-archive checks read
        on to the codec's end, where its whole-stream checksum (a gzip trailer, a
        bzip2 stream CRC) is checked. When the codec stream proves it matched over a
        decode from its start with no gap, every member's bytes passed it, read or not
        (``verification-level-redesign``, the spanning checks). A sparse member's holes
        are not stored bytes, so it is left to its own reads. A walk cut short raises
        nothing. When the walk ended without that proof because a frame has no
        check, the members marked as covered fall to what their own reads reach
        (``drop_spanning_ceiling``). When the check exists and the walk did not reach
        it, most likely because the archive ends early, that is treated as damage:
        they keep the ceiling and are failures of every later ``verify_all()``
        (``_note_spanning_unreachable``).
        """
        codec = self._owned_codec_stream
        if codec is None:
            return
        proofs = ask_verification_proofs(codec)
        if not (proofs.ended and proofs.content):
            if proofs.frame_unchecked or not proofs.content_possible:
                # A frame with no check: no read of this archive can check every
                # byte, so the members marked as covered fall to what their own
                # reads reach. That is the format, not damage.
                for member in self._listed:
                    drop_spanning_ceiling(member, Verification.LENGTH)
            else:
                # The check exists but this walk did not reach it, most likely
                # because the archive ends early. Treated as damage: the ceiling
                # stays and the covered members are failures of verify_all().
                self._note_spanning_unreachable("codec", self._listed, None)
            return
        self._spanning_check_ran("codec")
        for member in self._listed:
            if member.is_file and self._member_data_is_stream_bytes(member):
                raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    @override
    def _pass_reads_through_walk(self) -> bool:
        """A random-access pass reads through the walk until it ends, so a compressed
        tar is decoded once for the headers and the data, not once for each."""
        return True

    @override
    def _open_member_in_walk(self, member: ArchiveMember) -> MemberStreamParts:
        # The raw body, not another ArchiveStream: the pass's lazy handle adopts the
        # parts and is the one wrapper.
        with self._translated_errors(member.name):
            return self._member_parts(
                self._member_body(member, in_walk=True),
                member.name,
                size=member.size,
                draw_budget=self._member_draws(member),
            )

    @override
    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        if not self._streaming:
            yield from super()._iter_with_data(copies)
            return
        # Pull from the shared instance-held progressive pass so __iter__,
        # stream_members, and members_report share one cursor and finalization.
        # close_previous=False: the walk's next header leaves the previous member's
        # stream unreadable, and the walk reads through whatever it left.
        with self._translated_errors():

            def _open(member: ArchiveMember) -> ArchiveStreamImpl | None:
                if not pass_has_data(member):
                    return None
                return self._streamed_member_stream(member)

            yield from self._drive_pass_streams(
                self._begin_forward_pass(),
                open_member=_open,
                close_previous=False,
            )

    def _verify_tar_eof(
        self,
        walker: TarWalker,
        end: TarEnd,
        *,
        last_member: ArchiveMember | None,
        member_count: int,
        salvage: _SalvageWalk | None = None,
    ) -> None:
        """Check the end-of-archive marker from where the walk stopped.

        ``member_count`` is how many members the walk yielded and ``last_member`` the
        last of them, or None. When its header is a ``DIRTYPE`` with a size, the
        walker read the next header where its data would begin (a directory has no
        data area, so it skipped none), and a walk that ends on a zero block inside
        the span the size declares has two readings nobody can tell apart: the
        declared blocks are zeros, read as the end-of-archive marker with the members
        behind them dropped, or they were never written and the trailer follows the
        header. :meth:`_report_directory_span` says so with
        ``MEMBER_DATA_IGNORED``, the weight DR-3 gives a directory's
        declared data, and the marker checks below run unchanged. When the block
        where the data would begin does not parse, :meth:`_refuse_directory_blocks`
        names the directory in the ``CorruptionError`` the rejected header is anyway.
        A walk that stopped at or past the declared span's end (an extended-header
        chain that spans it, say) read everything the size could have hidden, so it
        gets the ordinary checks alone. The same header followed by a member header
        that parses is GNU tar's, bsdtar's and 7-Zip's clean case, listed with no size
        and no report, and never reaches this method as ``last_member``.

        A header that does not parse (a corrupt member header after the first) means
        the listing was cut short, and that escalates to ``CorruptionError`` whatever
        the diagnostic policy says. This needs no further read, so it holds in both
        access modes whatever follows the rejected header: nothing, a zero block (a
        member whose data starts with one), or more members.

        A zero block ends the members. An ``x`` or ``L`` header right before it is
        left unused, as GNU tar 1.35 lists such an archive, with no diagnostic. Only
        the *second* marker block is checked: reading two here would demand a third
        block of trailing zeros and wrongly flag a minimal ``tar -b1`` trailer. A short
        or empty read is a truncated or absent trailer, reported as
        ``ARCHIVE_EOF_MARKER_MISSING`` under the ordinary diagnostic policy.

        A non-null block there, after a zero block with members listed, means the
        end-of-archive marker itself is damaged: every member before it is listed and
        whole, as GNU tar and 7-Zip list them with a warning, so it is
        ``ARCHIVE_EOF_MARKER_MISSING`` under the ordinary policy
        (``DiagnosticPolicy.STRICT`` refuses it), and the scan past the trailer runs
        from the block after it. A zero block and then a non-null one with no member
        before them is ``CorruptionError``.
        """
        directory = _directory_declaring_blocks(last_member)
        if end.kind == TarEndKind.REJECTED:
            if directory is not None and end.offset == directory.data_offset:
                assert last_member is not None
                self._refuse_directory_blocks(last_member, directory)
            self._emit_eof_marker(
                "rejected_header",
                observed_bytes=BLOCKSIZE,
                rejected=end,
                salvage=salvage,
            )
            return
        if (
            directory is not None
            and end.kind == TarEndKind.ZERO_BLOCK
            and end.offset < _declared_span_end(directory)
        ):
            assert last_member is not None
            self._report_directory_span(
                last_member, directory, member_id=member_count - 1
            )
        if end.kind != TarEndKind.ZERO_BLOCK:
            self._emit_eof_marker(
                "absent" if end.kind == TarEndKind.ABSENT else "short",
                observed_bytes=end.observed_bytes,
            )
            return
        stream = walker.stream_after_end()
        with self._translated_errors(), self._walk_guard():
            chunk = stream.read(BLOCKSIZE)
        if len(chunk) == BLOCKSIZE and chunk == bytes(BLOCKSIZE):
            self._verify_nothing_but_zeros_to_eof(stream)
            return
        if len(chunk) == BLOCKSIZE:
            if member_count == 0:
                self._emit_eof_marker("no_member", observed_bytes=BLOCKSIZE)
                return
            # One zero block, then a damaged one: the marker is damaged, not the
            # listing. The scan past it still runs, because on a compressed tar it is
            # where the codec's whole-stream checksum over the members just listed is
            # usually reached.
            self._emit_eof_marker("damaged_second_block", observed_bytes=BLOCKSIZE)
            self._verify_nothing_but_zeros_to_eof(stream)
            return
        self._emit_eof_marker(
            "absent" if len(chunk) == 0 else "short", observed_bytes=len(chunk)
        )

    def _report_directory_span(
        self, member: ArchiveMember, directory: TarSpan, *, member_id: int
    ) -> None:
        """Report ``MEMBER_DATA_IGNORED`` for a ``DIRTYPE`` header with a
        size when the walk ended on a zero block inside the span that size declares.

        The bytes have two readings: the declared blocks are zeros, which the walker
        read as the end-of-archive marker (a lone block, or a complete marker when the
        span is two blocks or more), so the members behind them are not listed, as GNU
        tar lists the directory and stops ("A lone zero block", or no word at all); or
        the blocks were never written and the trailer follows the header, as a writer
        that carried ``st_size`` leaves it. Nothing in the file tells them apart, so
        the report says what the header declares and what the walk saw, and the
        directory is listed with no ``size``: the declared bytes cannot be told from
        the trailer, so ``open()`` has nothing to deliver. The code is in
        ``ARCHIVE_INTEGRITY_CODES``, so ``DiagnosticPolicy.STRICT`` refuses the
        archive, the weight DR-3 gives a directory's declared data in every format.
        The marker checks that follow report the trailer as they would after a file.
        The finding is attached to the member, as the old-style directory's is, which
        is why the walk keeps its last member and not only its last entry.
        """
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_DATA_IGNORED,
            message=(
                f"Directory {quoted(member.name)} declares {directory.size} bytes of "
                "data and the archive ends on a zero block inside the span those bytes "
                "would occupy: a TAR directory entry has no data area, so if the "
                "blocks are there they were read as the end-of-archive marker and the "
                "members behind them are not listed. Extraction creates the directory; "
                "the bytes cannot be told from the trailer, so there is nothing to "
                "read."
            ),
            context=DirectoryDataContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                size=directory.size,
                compressed_size=None,
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _refuse_directory_blocks(
        self, member: ArchiveMember, directory: TarSpan
    ) -> None:
        """Raise ``CorruptionError`` naming a ``DIRTYPE`` header with a size when the
        block where its data would begin is neither a member header nor a zero block.

        The archive is damaged there whichever reading holds, the declared blocks
        present and read as a header or absent with junk behind the directory; GNU tar
        reports "Skipping to next header" and exits 2 on both. The generic rejected
        header report would raise anyway; this one names the directory, since its
        declared size is the likeliest reason a header sits where none parses. A
        rejected block further on, past a header chain that did parse, is not this
        case and gets the generic report.
        """
        raise CorruptionError(
            f"TAR header for {quoted(member.name)} is a directory that declares "
            f"{directory.size} bytes of data, and the block where that data would "
            "begin is neither a member header nor a zero block: a directory entry has "
            "no data area, so either the declared blocks are there and were read as a "
            "header, or the archive is damaged right after the directory",
            archive_name=self._archive_name,
            member_name=member.name,
        )

    def _verify_nothing_but_zeros_to_eof(self, stream: BinaryIO) -> None:
        """Report a non-zero byte within ``_MAX_TRAILING_SCAN`` bytes of the trailer.

        Without this, a complete trailer asserted only that the two trailer blocks were
        present — 4 KiB of arbitrary appended bytes passed silently. Zeros still pass,
        deliberately: writers pad to 10 KiB records routinely, so "nothing but zeros" is
        the strongest rule that does not flag what ``tar(1)`` itself writes.

        Concatenated archives are reported here, which is the intended answer — they are
        two archives and only the first was listed.

        The scan is bounded because it is not free: on a compressed tar the tail must be
        decompressed to be inspected. Past the bound it stops looking and reports
        nothing, so a second archive further out goes unseen; the bound is an effort
        limit, not a claim that the rest is zero. Read in bounded chunks: the tail may be
        arbitrarily long and must not be materialized. On a forward-only source the
        reads go past the trailer too, so a pipe held open after the tar ends blocks
        here until more bytes or EOF arrive; ``docs/formats.md`` says so to callers.

        A tail that fails to *decode* never raises. Every member was already read
        whole, so a decode failure out here must not turn a good listing into an
        error, and it is not trailing tar data, so it is not reported as that. The one
        exception is a :class:`StreamChecksumError`: a codec checksum that covers the
        whole decoded stream (gzip's CRC-32 and ISIZE, zlib's Adler-32, the zstd and lz4
        content checksums, lzip's CRC-32) failed, so the members already read are
        damaged, and that raises. A ``tar -b128`` record pads 64 KiB past the trailer,
        so this scan is often where the checksum is reached.

        A compressed stream that ends early (a cut gzip footer, a cut lz4 end mark and
        content checksum) is :class:`TruncatedError` here. The checksum that would
        cover the members was never reached, so on any codec that can carry one this is
        ``DIGEST_UNVERIFIABLE`` (``reason="trailing_stream_truncated"``). Junk after
        the compressed stream is reported by the codec itself, as
        ``ARCHIVE_TRAILING_DATA``.

        Any other decode failure here (a damaged deflate stream past the trailer, say)
        is ``DIGEST_UNVERIFIABLE`` (``reason="trailing_decode_failed"``) on a codec
        that can carry a checksum, not silence. It is worded as "cannot be told", not
        "never reached": the bytes that failed may be in the members' own stream, or
        in a further compressed member (``cat a.tar.gz b.gz``) whose predecessor's
        checksum was already checked, and nothing here tells the two apart. A further
        member that fills a whole scan chunk (``_TRAILING_SCAN_CHUNK``) of output
        in a read that does not fail is reported as trailing data instead; one that
        fails before that loses its output with the failing read.
        bzip2 and xz check each block, and neither reports a failed check differently
        from junk after the stream, so on those the failure may be that check itself.
        When the codec had already read to the failure during the last member's read,
        it fails there instead, as ``CorruptionError`` from that read.

        The first non-zero byte ends the scan, on every codec. Reading on to the
        stream's checksum would look more thorough, but nothing here says where the
        listed members' compressed stream ends: in a concatenated ``.tar.gz`` the
        trailing bytes are a second gzip member, whose checksum covers none of the
        listed members, while the first member's was already checked on the way in.
        So past trailing bytes the scan claims nothing about the checksum either way;
        ``ARCHIVE_TRAILING_DATA`` is the report, and ``STRICT`` refuses it.

        When the scan stops at its bound with the compressed stream not yet at its end,
        that checksum was never checked, and ``DIGEST_UNVERIFIABLE`` says so.
        """
        offset = 0
        while offset <= _MAX_TRAILING_SCAN:
            # One byte past the bound, to learn whether the stream ended there.
            want = min(_TRAILING_SCAN_CHUNK, _MAX_TRAILING_SCAN - offset) or 1
            try:
                with self._translated_errors(), self._walk_guard():
                    chunk = stream.read(want)
            except StreamChecksumError:
                # Nothing non-zero has come out since the trailer, so the stream this
                # checksum covers holds the members already read: this is damage to
                # them, not a tail that failed to decode. (A codec's read-ahead can
                # also check a short further member whose output this read has not
                # returned yet; that is attributed to the members too.)
                raise
            except TruncatedError as exc:
                if from_source_callback(exc):
                    # The caller's own stop (a diagnostic's delivery, a read
                    # callback), not damage to the tail.
                    raise
                # The compressed stream ends before its footer, so the checksum it
                # would carry over the members already read was never reached.
                self._emit_stream_checksum_unverified(
                    reason="trailing_stream_truncated"
                )
                return
            except ReadError as exc:
                if from_source_callback(exc):
                    raise
                # In the members' stream or a further one: whether the checksum over
                # the members passed cannot be told.
                self._emit_stream_checksum_unverified(reason="trailing_decode_failed")
                return
            if not chunk:
                return
            if offset == _MAX_TRAILING_SCAN:
                self._emit_stream_checksum_unverified(reason="trailing_scan_limit")
                return
            stripped = chunk.lstrip(b"\x00")
            if stripped:
                self._emit_trailing_data(
                    observed_bytes=offset + (len(chunk) - len(stripped))
                )
                return
            offset += len(chunk)

    def _emit_stream_checksum_unverified(self, *, reason: str) -> None:
        """Report a compressed stream whose checksum the trailing scan could not check.

        ``reason`` is ``"trailing_scan_limit"`` when the scan stopped at its bound
        before the stream's end, ``"trailing_stream_truncated"`` when the compressed
        stream ended before its footer, and ``"trailing_decode_failed"`` when the
        tail failed to decode in another way (see
        :meth:`_verify_nothing_but_zeros_to_eof`). Only for a codec that can carry
        such a checksum; the zstd, lz4 and xz ones are optional, so the message says
        "if it carries one".
        """
        stream = self._format.stream
        if stream not in _STREAMS_WITH_CHECKSUM:
            return
        if reason == "trailing_scan_limit":
            what = (
                f"continues more than {_MAX_TRAILING_SCAN} bytes past the "
                "end-of-archive marker, and the scan stopped there: the stream's "
                "checksum, if it carries one, was not checked"
            )
        elif reason == "trailing_stream_truncated":
            what = (
                "ends before its footer, past the end-of-archive marker: the stream's "
                "checksum, if it carries one, was never reached"
            )
        elif stream in _STREAMS_WITH_UNTYPED_CHECKSUM:
            what = (
                "fails to decode past the end-of-archive marker: this codec reports a "
                "failed check the same way as junk after the stream, so whether the "
                "checksum passed cannot be told"
            )
        else:
            what = (
                "fails to decode past the end-of-archive marker: the failure may be "
                "in the stream that holds the members or in a further compressed "
                "member after it, so whether the checksum passed cannot be told"
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.DIGEST_UNVERIFIABLE,
            message=(
                f"The {stream.value} stream around this TAR archive {what}, so damage "
                "to the members already read may go unseen."
            ),
            context=DigestContext(
                archive_name=self._archive_name,
                algorithm=f"{stream.value} stream checksum",
                reason=reason,
            ),
            logger=integrity_logger,
        )

    def _emit_trailing_data(self, *, observed_bytes: int) -> None:
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_TRAILING_DATA,
            message=(
                "TAR archive continues past its end-of-archive marker: a non-zero byte "
                f"appears {observed_bytes} bytes after the trailer. The listing does not "
                "account for it (this file may be two archives concatenated)."
            ),
            context=ArchiveEofContext(
                archive_name=self._archive_name,
                format="tar",
                expected_marker="zeros_to_eof",
                expected_bytes=0,
                observed_bytes=observed_bytes,
                observed_kind="nonzero",
            ),
            logger=backends_logger,
        )

    def _emit_eof_marker(
        self,
        end: _EofFinding,
        *,
        observed_bytes: int,
        rejected: TarEnd | None = None,
        salvage: _SalvageWalk | None = None,
    ) -> None:
        """Report a missing or damaged two-zero-block end-of-archive marker.

        ``end`` says what was found where the marker belongs (see :data:`_EofFinding`).
        ``"rejected_header"`` and ``"no_member"`` are corruption whatever the policy:
        the first means a header that does not parse ended the walk and shortened the
        listing, the second that a file with no member is a zero block and then junk,
        which must not open as an empty tar. The other three follow the policy.
        For ``"rejected_header"``, ``rejected`` is the walker's end: where the header
        sits and why it was refused. The message quotes both, as the report on a bad
        first header does. ``salvage`` is the walk's salvage state when salvage mode
        searched past that header; the message then says so, and names the search limit
        when it stopped the search. ``"damaged_second_block"`` gets its own
        ``expected_marker``, ``"second_zero_block"``, so a caller can tell a whole
        listing from a shortened one by the context, not the message.
        """
        expected_marker = "two_zero_blocks"
        expected_bytes = 1024
        observed_kind: Literal["absent", "short", "nonzero"] = "nonzero"
        escalate_as: type[BaseException] | None = None
        if end == "damaged_second_block":
            message = (
                "TAR archive's end-of-archive marker is damaged: a zero block ends the "
                "members, but the block after it is not zero. Every member before it is "
                "listed."
            )
            expected_marker = "second_zero_block"
            expected_bytes = 512
        elif end == "rejected_header":
            assert rejected is not None
            why = f" ({rejected.reason})" if rejected.reason else ""
            if salvage is None:
                after = "so the members after it are not listed."
            else:
                after = (
                    "and salvage mode searched past it: the members it found are "
                    "flagged with MEMBER_FOUND_BY_SCAN."
                )
                if salvage.limit_reached:
                    after += (
                        " SalvageLimits.max_search_bytes stopped the search, so "
                        "nothing after that point is listed."
                    )
            message = (
                f"TAR archive is corrupt: the member header at offset "
                f"{rejected.offset} does not parse{why}. It sits where the next header "
                f"or the end-of-archive marker was expected, {after}"
            )
            escalate_as = CorruptionError
        elif end == "no_member":
            message = (
                "TAR archive is corrupt: it has no member, and the block after its "
                "first zero block is not zero. A file that is only a zero block and "
                "then other bytes is not shown to be a TAR archive, so it does not "
                "open as an empty one."
            )
            escalate_as = CorruptionError
        else:
            message = (
                "TAR archive may be truncated: missing or short end-of-archive marker "
                "block(s)."
            )
            observed_kind = end
        escalate_kwargs: dict[str, object] | None = None
        if escalate_as is not None:
            escalate_kwargs = {
                "source_format": self._format,
                "archive_name": self._archive_name,
            }
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
            message=message,
            context=ArchiveEofContext(
                archive_name=self._archive_name,
                format="tar",
                expected_marker=expected_marker,
                expected_bytes=expected_bytes,
                observed_bytes=observed_bytes,
                observed_kind=observed_kind,
            ),
            logger=backends_logger,
            escalate_as=escalate_as,
            escalate_kwargs=escalate_kwargs,
        )

    def _source_stream_capability(self) -> StreamCapability:
        assert self._source is not None
        if self._source.seekable():
            return StreamCapability.SEEKABLE
        return StreamCapability.FORWARD_ONLY

    def _extra_pax_headers(self, entry: TarEntry) -> _ReadOnlyDict:
        """``extra["tar.pax_headers"]`` for ``entry``: its PAX records, the global ones
        in force included, as text.

        A read-only copy. Members that carry only the PAX global records share one,
        as the walker shares the records: one per member would cost the global records
        once for every 512-byte member header. Read-only so that sharing it is
        invisible: a change made through one member cannot show on another.
        """
        if entry.has_own_pax:
            return _ReadOnlyDict(self._pax_headers_text(entry.pax))
        shared = self._shared_pax
        if shared is None or shared[0] is not entry.pax:
            shared = self._shared_pax = (
                entry.pax,
                _ReadOnlyDict(self._pax_headers_text(entry.pax)),
            )
        return shared[1]

    def _pax_headers_text(self, records: Mapping[bytes, PaxValue]) -> dict[str, str]:
        """PAX records as text. Keys and values are UTF-8 when their bytes are valid
        UTF-8, under ``hdrcharset=BINARY`` too, as the member's name is; a value that is
        not falls back to the archive codec (``_decode_not_utf8``)."""
        text: dict[str, str] = {}
        for key, entry in records.items():
            value = entry.value
            try:
                decoded = value.decode("utf-8")
            except UnicodeDecodeError:
                decoded = self._decode_not_utf8(value)
            text[key.decode("utf-8", "surrogateescape")] = decoded
        return text

    def _decode_not_utf8(self, raw: bytes) -> str:
        """Bytes that are not valid UTF-8, decoded with the archive codec: the
        caller's ``fallback_encoding``, else UTF-8, with undecodable bytes kept as
        surrogates.

        ``surrogateescape`` can escape only a byte of 0x80 or more, so a codec that
        does not read ASCII bytes as ASCII can still fail: ``utf-16`` on an odd byte
        count, ``utf-32`` on a code point out of range, ``utf-7`` on a ``+`` shift
        that ends badly; ``idna`` refuses the handler outright. Such a name decodes as
        it would with no ``fallback_encoding``, as in ZIP, RAR and ISO.
        """
        try:
            return raw.decode(self._codec, "surrogateescape")
        except UnicodeError:
            return raw.decode("utf-8", "surrogateescape")

    def _decode_name(self, raw: bytes) -> tuple[str, str | None]:
        """A name, link name, user or group name as text, and the codec the fallback
        decoded it with (``None`` when it is UTF-8): the caller's fallback encoding, or
        ``"surrogateescape"``.

        A PAX value is UTF-8 unless its block says ``hdrcharset=BINARY``; one that is
        not valid UTF-8 falls back to the archive codec. A ustar or GNU field, or a
        ``BINARY`` PAX value, declares no encoding: it is UTF-8 when its bytes are
        valid UTF-8, else the caller's fallback encoding (UTF-8 with surrogateescape by
        default), the rule every format follows. Whether the field was PAX or a
        header does not matter here: valid UTF-8 wins either way. This repeats
        ``_decode_not_utf8``'s step because it also returns the codec it used.
        """
        # UTF-8 is tried before the codec, ASCII included: ``fallback_encoding="cp037"``
        # would otherwise turn the ASCII name ``abc`` into ``/ÂÄ``.
        try:
            return raw.decode("utf-8"), None
        except UnicodeDecodeError:
            pass
        if self._encoding is not None:
            try:
                return raw.decode(self._encoding, "surrogateescape"), self._encoding
            except UnicodeError:
                pass
        return raw.decode("utf-8", "surrogateescape"), "surrogateescape"

    def _to_member(self, entry: TarEntry, index: int) -> ArchiveMember:
        """Type one member. ``index`` is its position in the walk, the id registration
        stamps, so the diagnostics raised here can name it before it has one.

        The walker has already applied the extended headers, so ``entry`` holds the
        final name, sizes and PAX records. This decodes the names, reads the times,
        builds ``extra``, and then reports what the walk found about the member
        (:meth:`_report_member_findings`).
        """
        member_type = _member_type(entry)
        presented, fallback = self._decode_name(entry.name)
        if entry.name_source is NameSource.PAX or member_type == MemberType.DIRECTORY:
            # A PAX path is read with its trailing slashes removed, as tarfile reads
            # it; a directory's slash is its type.
            presented = presented.rstrip("/") or presented
        # TAR is a POSIX format: a backslash is a legal filename character, not a separator.
        name = normalize_member_name(
            presented, member_type, backslash_is_separator=False
        )

        link_target: str | None = None
        if entry.linkname is not None:
            link_target, _ = self._decode_name(entry.linkname)

        timestamp_issues: list[TimestampIssue] = []
        modified = _modified_time(entry, presented, timestamp_issues)

        compression = (
            _STORED_COMPRESSION
            if member_type in (MemberType.FILE, MemberType.HARDLINK)
            else ()
        )
        # Refuses a device or FIFO header that declares data.
        extra = self._member_extra(entry, name)

        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=entry.name,
            # An old-style directory keeps its declared size: its regular-file
            # typeflag gives it a data area, which open() and a pass deliver (DR-3), and
            # so does a DIRTYPE one whose size is a PAX record. A DIRTYPE header's own
            # size names no data area, so it is dropped here and judged at the end of
            # the walk (_verify_tar_eof).
            size=entry.size
            if member_type == MemberType.FILE or _directory_has_data(entry)
            else None,
            modified=modified,
            # The permission bits are the low twelve, which is what stat.S_IMODE
            # keeps. Masked here rather than through S_IMODE, which refuses the
            # negative or wider-than-32-bit value a GNU base-256 mode field can hold.
            mode=entry.header.mode & 0o7777,
            uid=entry.uid,
            gid=entry.gid,
            compression=compression,
            extra=extra,
            # The span alone, so _open_member needs no name/id lookup table and the
            # parsed entry (header, names, PAX records) is not kept per member.
            _raw=entry.span(),
        )
        # The fields below are set only when there is a value: their defaults are
        # None or False, and skipping the assignment is cheaper on the listing's hot
        # path.
        if entry.pax:
            _set_pax_times(member, entry, presented, timestamp_issues)
        uname = self._owner_name(entry.uname, entry.uname_pax)
        if uname:
            member.uname = uname
        gname = self._owner_name(entry.gname, entry.gname_pax)
        if gname:
            member.gname = gname
        if link_target is not None and member_type in (
            MemberType.SYMLINK,
            MemberType.HARDLINK,
        ):
            member.link_target = link_target
        # All four GNU encodings: an ``S`` in an old GNU header and PAX sparse 0.0 / 0.1 /
        # 1.0, which GNU tar writes under ``--format=pax`` with a plain ``0`` typeflag.
        if entry.sparse_format is not None:
            member.is_sparse = True
        self._report_member_findings(
            member, entry, index, presented, timestamp_issues, fallback=fallback
        )
        return member

    def _member_extra(self, entry: TarEntry, name: str) -> MemberExtra:
        """The member's ``extra``: the stored typeflag, the special file type, the
        PAX records and the device numbers. ``name`` is the normalized name, for the
        message when a device or FIFO header declares data, which is refused here."""
        # The typeflag as stored: NUL or 0 for an old-style directory, so a caller can
        # tell it from a DIRTYPE one.
        extra = MemberExtra({"tar.type": entry.typeflag})
        special = special_file_type_from_tar_typeflag(entry.typeflag)
        if special is not None:
            if entry.size:
                # The typeflag is structure in TAR, so a device or FIFO header has no
                # data: GNU tar and libarchive ignore its size field and read the next
                # header where the "data" starts. An all-zero payload would then read
                # as the end-of-archive marker and every later member would vanish
                # without a word, so the header is refused as damage (DR-25). A PAX
                # size is refused too, though GNU tar 1.35 skips the bytes it declares
                # and extracts the entry: only a crafted archive has one there (DR-5a).
                raise CorruptionError(
                    f"TAR header for {quoted(name)} is a {special.replace('_', ' ')} "
                    f"that declares {entry.size} bytes of data; a device or FIFO entry "
                    "has no data, so a size on its header is damage",
                    archive_name=self._archive_name,
                    member_name=name,
                )
            # The cross-format key says which kind the archive recorded (DR-25).
            extra[EXTRA_SPECIAL_FILE_TYPE] = special
        if entry.pax:
            extra["tar.pax_headers"] = self._extra_pax_headers(entry)
        if entry.header.devmajor is not None and entry.header.devminor is not None:
            # Set for a ustar or GNU character or block device only: a FIFO or a v7
            # header holds no device number, and GNU tar reads none there.
            extra["tar.devmajor"] = entry.header.devmajor
            extra["tar.devminor"] = entry.header.devminor
        return extra

    def _report_member_findings(
        self,
        member: ArchiveMember,
        entry: TarEntry,
        index: int,
        presented: str,
        timestamp_issues: list[TimestampIssue],
        *,
        fallback: str | None,
    ) -> None:
        """Emit the diagnostics about one member, once it is built: a normalized
        name, bad times, a name the fallback decoded, and what the
        walk found in its headers. ``presented`` is the decoded name before
        normalization."""
        # emit_member_name_normalized makes the same check; making it here skips the
        # call for the common unchanged name.
        if member.name != presented:
            emit_member_name_normalized(
                self._diagnostics_collector,
                member=member,
                presented_name=presented,
                archive_name=self._archive_name,
                member_id=index,
            )
        for issue in timestamp_issues:
            self._emit_timestamp_invalid(member, index, issue)
        if fallback is not None:
            self._emit_name_fallback_encoding(
                member, index, codec=fallback, format_label="TAR"
            )
        if entry.header.device_number_fault is not None:
            # GNU tar 1.35 reports the field and lists the device with a garbage
            # number. Here the numbers are absent, never wrong, and the walk goes on.
            self._diagnostics_collector.emit(
                code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
                message=(
                    f"TAR device {quoted(member.name)}: "
                    f"{entry.header.device_number_fault}; the member has no device "
                    "numbers."
                ),
                context=MemberHeaderRecordContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=index,
                    record="device_numbers",
                    reason=entry.header.device_number_fault,
                ),
                member=member,
                attach_to_member=True,
                logger=backends_logger,
            )
        if _directory_has_data(entry):
            # An old-style directory, or a DIRTYPE one a PAX size gave a data area:
            # GNU tar creates the directory and skips the bytes without a word (7-Zip
            # too, for NUL and 0). Say so; read() delivers them.
            self._emit_directory_data_ignored(member, index)
        if entry.link_data is not None:
            self._emit_link_data_ignored(member, index, entry)
        # One report per shape, however many fields it holds for: a PAX header of
        # many keys each with a newline would otherwise make one report per key.
        by_shape: dict[Ambiguity, list[bytes]] = {}
        for ambiguity, key in entry.ambiguities:
            by_shape.setdefault(ambiguity, []).append(key)
        for ambiguity, keys in by_shape.items():
            self._emit_header_ambiguous(member, index, ambiguity, keys)
        if entry.typeflag not in _KNOWN_TYPES:
            self._emit_member_type_unknown(member, index, entry.typeflag)
        if entry.old_style_directory:
            self._emit_readers_disagree(member, index, "file_named_as_directory")
        elif member.type is MemberType.FILE and (
            entry.header.linkname
            or (entry.pax and _pax_text(entry, b"linkpath") is not None)
        ):
            # In the header field or a PAX linkpath: neither applies to a file.
            self._emit_readers_disagree(member, index, "link_name_on_file")
        if (
            entry.header.prefix_shape is not None
            and entry.name_source is NameSource.HEADER
        ):
            self._emit_readers_disagree(member, index, entry.header.prefix_shape)

    def _emit_readers_disagree(
        self, member: ArchiveMember, member_id: int, shape: _TarDisagreement
    ) -> None:
        """Report ``MEMBER_READERS_DISAGREE`` for a header shape real writers produce
        that other readers make another tree of. Advisory: the member is read as GNU
        tar reads it."""
        if shape == "file_named_as_directory":
            what = (
                "is a regular file whose name ends in '/': it is listed as a "
                "directory, as GNU tar extracts it (v7 tars store directories this "
                "way); another reader may make an empty file of it"
            )
        elif shape == "link_name_on_file":
            what = (
                "is a regular file that also stores a link name, in its header or a "
                "PAX linkpath: the link name is not "
                "used, as GNU tar ignores it; a reader that goes by the link name "
                "makes a link"
            )
        elif shape == "star_prefix":
            what = (
                "has star's layout, with a prefix longer than star's 131 bytes: the "
                "whole prefix field is part of the name, as GNU tar reads it; star "
                "reads its end as times and names the member differently"
            )
        elif shape == "gnu_prefix_bytes":
            what = (
                "has an old GNU header with times where ustar keeps the name prefix: "
                "they are not part of the name, as GNU tar reads it; a reader that "
                "joins the prefix for any magic names the member after them"
            )
        else:
            assert_never(shape)
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_READERS_DISAGREE,
            message=f"TAR member {quoted(member.name)} {what}.",
            context=ReaderDisagreementContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                shape=shape,
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _emit_header_ambiguous(
        self,
        member: ArchiveMember,
        member_id: int,
        ambiguity: Ambiguity,
        keys: list[bytes],
    ) -> None:
        """Report ``MEMBER_HEADER_AMBIGUOUS`` for a header shape no known writer
        produces (:class:`Ambiguity`). The walk read it as GNU tar 1.35 does; the
        report says so, because ``tarfile`` and other tools read it otherwise and list
        another name or size. In ``ARCHIVE_INTEGRITY_CODES``: ``STRICT`` refuses it.

        One report for every field of ``keys`` the shape holds for: the first one is
        described (:func:`_ambiguity_description`), and the message names a few of
        the others (``_AMBIGUOUS_FIELDS_NAMED``) and counts the rest.
        """
        key, others = keys[0], keys[1:]
        what = _ambiguity_description(ambiguity, key)
        also = _other_fields_sentence(others)
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
            message=(
                f"TAR headers of {quoted(member.name)} have {what}, as GNU tar reads "
                f"them.{also} No known writer produces this, and other readers may "
                "read the headers differently: list another name or size, or refuse "
                "them."
            ),
            context=HeaderAmbiguityContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                ambiguity=ambiguity.value,
                field=key.decode("ascii", "backslashreplace"),
                more_fields=len(others),
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _emit_link_data_ignored(
        self, member: ArchiveMember, member_id: int, entry: TarEntry
    ) -> None:
        """Report ``MEMBER_DATA_IGNORED`` for a link header whose declared
        blocks the walk took as its data (:class:`LinkData`).

        A TAR link has no data area. The walker skipped the declared blocks, so a
        zero block among them did not end the listing, as the maintainer ruled
        (2026-10-17); GNU tar and ``tarfile`` stop at such a block and drop the members
        after it. The code is in ``ARCHIVE_INTEGRITY_CODES``: a warning by default,
        refused under ``DiagnosticPolicy.STRICT``. The finding is attached to the
        member.
        """
        kind = "Symlink" if member.type == MemberType.SYMLINK else "Hard link"
        declares = f"{kind} {quoted(member.name)} declares {entry.size} bytes of data"
        if entry.link_data is LinkData.FRAMED:
            what = (
                f"{declares} in a PAX size record; a TAR link entry has no data area, "
                "so the blocks are skipped, as GNU tar skips them."
            )
        elif entry.link_data is LinkData.ENDS_ARCHIVE:
            what = (
                f"{declares}, and the archive ends on zero bytes before the span those "
                "bytes would occupy ends: if the blocks are there, they are zeros cut "
                "short; if not, the zero block is the end-of-archive marker."
            )
        else:
            what = (
                f"{declares}; a TAR link entry has no data area, so the blocks are "
                "skipped. If they are all zeros and no member header follows them, "
                "they are read as the end-of-archive marker, as for a link whose "
                "blocks were never written, and the listing ends there."
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_DATA_IGNORED,
            message=(
                f"{what} Extraction creates the link and does not write the bytes."
            ),
            context=LinkDataContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                size=entry.size,
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _emit_member_type_unknown(
        self, member: ArchiveMember, member_id: int, typeflag: bytes
    ) -> None:
        """Report ``MEMBER_TYPE_UNKNOWN`` for a header whose typeflag archivey does
        not know. GNU tar warns too ("Unknown file type"); the code is advisory."""
        stored_type = typeflag.decode("latin-1")
        if member.type == MemberType.FILE:
            outcome = (
                f"it declares {member.size} bytes of data, so it is listed as a file, "
                "as GNU tar extracts it"
            )
        else:
            outcome = "it declares no data, so it is listed as OTHER and not extracted"
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_TYPE_UNKNOWN,
            message=(
                f"TAR member {quoted(member.name)} has the unknown type "
                f"{stored_type!r}: {outcome}."
            ),
            context=UnknownMemberTypeContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                stored_type=stored_type,
                size=member.size,
            ),
            member=member,
            attach_to_member=True,
            logger=backends_logger,
        )

    def _owner_name(self, header: bytes, pax: PaxValue | None) -> str:
        """``uname`` or ``gname``: a PAX record of that name overrides the header's."""
        if pax is not None:
            return self._decode_name(pax.value)[0]
        return self._decode_name(header)[0]

    @override
    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        # The stream layer (streamtools) raises builtins, never archivey errors.
        # Today the one EOFError a member read can raise is a sparse member's
        # SparseStream, when the stream under it returned no bytes instead of raising
        # its own TruncatedError. The message says only what every source shares, so
        # a new one still reads as truncation and is not blamed on a sparse member.
        if isinstance(exc, EOFError):
            return TruncatedError(f"TAR member data ended early: {exc}")
        return None

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        with self._translated_errors(member.name):
            return self._member_parts(
                self._member_body(member, in_walk=False),
                member.name,
                size=member.size,
                draw_budget=self._member_draws(member),
            )

    def _track_member_level(self, member: ArchiveMember) -> None:
        """Keep ``member``'s data range, so the codec's block checks can raise it."""
        span = member._raw
        if not isinstance(span, TarSpan) or span.stored_size <= 0:
            return
        start = span.data_offset
        end = start + span.stored_size
        spans = self._codec_spans()
        with self._level_lock:
            if self._level_starts and start < self._level_starts[-1]:
                return  # not in offset order: left to the walk's end
            # A check that passed before the member was listed (the walk decodes
            # ahead of the headers it parses) was taken already: test it here.
            done = spans is not None and spans.covers(start, end)
            self._level_starts.append(start)
            self._level_ends.append(end)
            self._level_members.append(member)
            self._level_done.append(done)
        if done:
            raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    @override
    def _unproven_checksum_ids(self) -> set[int]:
        """The files the codec's block checks raised.

        A block check proves the block's bytes, not that the blocks are all there and
        in order: a whole block cut out between two intact markers leaves a file that
        straddles the gap at ``CHECKSUM`` with the next block's bytes. The whole-stream
        check (bzip2's combined CRC, xz's index) shows that. Damage that keeps it from
        running (``_note_spanning_unreachable``) makes these files failures of
        ``verify_all()``; their level stays. Once it passes, nothing is noted.
        """
        with self._level_lock:
            return {
                id(member)
                for member, done in zip(
                    self._level_members, self._level_done, strict=True
                )
                # A later segment's member never had the whole-stream check to
                # wait for (design §9).
                if done and not self._in_later_segment(member)
            }

    @override
    def _refresh_member_levels(self) -> None:
        """Raise to ``CHECKSUM`` every tracked member whose data the codec's block or
        frame checks now cover (``checked_spans``), without waiting for the walk to
        reach the stream's end.

        Only the members a newly checked range touches are looked at, and a member's
        range is tested against all the checked spans, so a member that two decodes
        covered in two pieces rises too.
        """
        if self._owned_codec_stream is None or not self._level_starts:
            return
        spans = self._codec_spans()
        if spans is None:
            return
        with self._level_lock:
            starts, ends = self._level_starts, self._level_ends
            for start, end in spans.take_new():
                i = bisect.bisect_right(ends, start)
                while i < len(starts) and starts[i] < end:
                    if not self._level_done[i] and spans.covers(starts[i], ends[i]):
                        self._level_done[i] = True
                        member = self._level_members[i]
                        raise_member_level(
                            member, Verification.CHECKSUM, Verification.CHECKSUM
                        )
                    i += 1

    def _member_body(self, member: ArchiveMember, *, in_walk: bool) -> BinaryIO:
        """``member``'s bytes, before the public wrapper.

        A bad sparse map raises here. ``in_walk`` reads through the walk's own stream,
        as a streaming walk does. The pass closes the stream before the walk moves on."""
        span = member._raw
        assert isinstance(span, TarSpan), "TAR member is missing its span"
        if span.sparse is not None:
            sparse_error = validate_sparse_map(
                span.sparse, span.size, span.stored_size, quoted(member.name)
            )
            if sparse_error is not None:
                raise sparse_error
        stream: BinaryIO
        if self._streaming and span.data_offset in self._held_spans:
            stream = self._walker.open_held_data(span, self._held_drawer())
        elif self._streaming:
            stream = self._walker.open_data(
                span, quiet_end=span.data_offset in self._trusted_spans
            )
        elif in_walk:
            with self._walk_lock:
                stream = self._walk_data(span)
        else:
            stream = self._independent_data(span)
        if span.sparse is not None:
            stream = SparseStream(
                stream,
                span.sparse.offsets,
                span.sparse.lengths,
                span.size,
                draw_hole=self._hole_drawer(),
                raise_now=from_callers_source,
            )
        if self._streaming:
            assert self._handle_lock is not None
            stream = LockedStream(stream, self._handle_lock)
        return stream

    def _member_draws(self, member: ArchiveMember) -> bool:
        """Whether ``member``'s data stream draws what it delivers from the budget.

        Not on a compressed tar, whose codec stream draws every byte it decodes, and
        not for the data of a member a salvage search found and nothing confirms on
        a forward-only walk, which draws each byte of the stream once itself
        (:meth:`_held_drawer`)."""
        if self._compressed:
            return False
        span = member._raw
        return not (
            self._streaming
            and isinstance(span, TarSpan)
            and span.data_offset in self._held_spans
        )

    def _held_drawer(self) -> Callable[[int], object] | None:
        """What draws the bytes of a held member's data (``open_held_data``), as
        ``_track_decompressed`` would draw them, but each byte of the stream once:
        overlapping found members share their bytes. ``None`` on a compressed tar,
        whose codec stream drew them as it decoded them."""
        if self._compressed:
            return None
        count = self._listing_decode
        stage = count is not None and count.room() is not None
        budget = self._stage_draws if stage else self._nest
        if budget is None or (
            isinstance(budget, NestDraws) and budget.max_decoded_bytes is None
        ):
            return None
        return budget._draw_bytes

    def _hole_drawer(self) -> Callable[[int], int] | None:
        """Draws a sparse member's holes from the budget when its stored bytes are
        drawn below it, by the codec stream of a compressed tar. The member itself
        draws nothing then (``draw_budget=False``), and holes are bytes no decoder
        produces."""
        budget = self._nest
        if budget is None or not self._compressed:
            return None

        def draw(want: int) -> int:
            count = budget._read_cap(want)
            budget._draw_bytes(count)
            return count

        return draw

    def _independent_data(self, span: TarSpan, start: int = 0) -> BinaryIO:
        """``span``'s data area from ``start``, read independently of the walk.

        A view of its own: a read seeks the shared stream under the handle lock when
        the handle is elsewhere, so members and the walk read independently. The view
        clamps its length to the source size when it has one, so a read past the end
        of the file is not issued; MemberDataView reports a cut member either way. A
        plain tar passes its known size rather than probing it on every open. A codec
        stream keeps the probe: its size comes from the decompressor (try_get_size),
        not from the source.
        """
        view = SharedView(
            self._stream,
            span.data_offset,
            span.stored_size,
            lock=self._io_guard(),
            source_size=self._plain_source_size,
            probe_source_size=self._compressed,
        )
        if start:
            view.seek(start)
        stream: BinaryIO = MemberDataView(
            view, span.data_offset, span.stored_size, what="TAR archive"
        )
        if self._compressed:
            # The codec stream has no buffer of its own here (_open_byte_stream), so
            # a read smaller than this would cost a decoder seek and read. The buffer
            # sits above the view and reads it at most once per read, so a cut
            # member's recoverable prefix comes before its TruncatedError.
            stream = ReadAheadStream(stream, _WALK_BUFFER)
        return stream

    def _walk_data(self, span: TarSpan) -> BinaryIO:
        """``span``'s data for a pass, through the walk when the walk is at it, else a
        view of its own (``_open_member_in_walk``). Called under the walk lock."""
        data = self._walker.open_data(span)
        if data.in_place():
            return data
        return self._independent_data(span)

    def _streamed_member_stream(self, member: ArchiveMember) -> ArchiveStreamImpl:
        """Open ``member``'s data for a streaming pass. A bad sparse map raises on the
        first read: a forward-only consumer that skips the member does not read the
        bad map, and the walk moves on to the next header by the member's stored size.

        A random-access pass does not come through here: it opens the raw body
        (see :meth:`_member_body`) and wraps it once."""
        span = member._raw
        assert isinstance(span, TarSpan), "TAR member is missing its span"
        if span.sparse is not None:
            sparse_error = validate_sparse_map(
                span.sparse, span.size, span.stored_size, quoted(member.name)
            )
            if sparse_error is not None:

                def _refuse(
                    error: CorruptionError | UnsupportedFeatureError = sparse_error,
                ) -> BinaryIO:
                    raise error

                return self._wrap_member_stream(member.name, _refuse, size=member.size)
        return self._member_stream(
            self._member_parts(
                self._member_body(member, in_walk=False),
                member.name,
                size=member.size,
                draw_budget=self._member_draws(member),
            )
        )

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        stream_cap = self._source_stream_capability()
        if self._compressed:
            cost = CostReceipt(
                listing_cost=ListingCost.REQUIRES_DECOMPRESSION,
                access_cost=AccessCost.SOLID,  # one compression stream over all members
                stream_capability=stream_cap,
                solid_block_count=1,
            )
        else:
            cost = CostReceipt(
                listing_cost=ListingCost.REQUIRES_SCANNING,  # walk 512-byte headers, no index
                access_cost=AccessCost.DIRECT,  # each member is at a known, independent offset
                stream_capability=stream_cap,
                solid_block_count=None,
            )
        return ArchiveInfo(
            format=self._format,
            format_version=None,
            is_solid=self._compressed,
            member_count=None,  # no central directory: a count requires a full scan
            comment=None,
            is_encrypted=False,
            is_multivolume=False,
            cost=cost,
        )

    @override
    def _close_archive(self) -> None:
        # Close what this reader built, even when a close raises: teardown runs once.
        # The source closes with the reader, after this. Under the handle lock, so a
        # concurrent member read never runs on a stream being closed.
        with self._handle_guard():
            self._release_owned_stream()


class TarReadBackend(ReadBackend):
    """Backend factory for TAR archives (plain and compressed)."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.TAR,)
    # TAR inside each single-file compression stream: TAR_GZ, TAR_XZ, and so on.
    STREAM_PAIRS = True
    PAIR_EXTENSIONS = (".tar",)
    EXTENSIONS: Mapping[str, ArchiveFormat] = _TAR_EXTENSIONS
    # Plain tar is recognized by the POSIX/GNU "ustar" magic at offset 257. Compressed tars
    # carry only their outer codec's magic; detection's inner-container probe (see
    # internal/detection.py) decompresses a prefix and finds this same signature, as
    # INNER_MAGIC, to report TAR_GZ etc.
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(257, b"ustar", ArchiveFormat.TAR),
    )
    INNER_MAGIC: tuple[MagicSignature, ...] = MAGIC
    # A v7 tar (``tar --format=v7``, old bsdtar, star) has no magic. Its first header's
    # checksum identifies it instead, as ``tarfile.is_tarfile`` and GNU tar take it.
    HEADER_CHECKS: tuple[tuple[ArchiveFormat, Callable[[bytes], bool]], ...] = (
        (ArchiveFormat.TAR, starts_with_header),
    )
    # TAR is walkable front-to-back, so pipe=True works on a non-seekable source
    # (random access always needs a seekable one — that side is format-independent).
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    # Salvage mode searches past damage for the next header (TarWalker.salvage_search).
    SUPPORTS_SALVAGE = True
    USES_ENCODING = True  # the fallback codec for names that are not valid UTF-8

    @override
    def open_read(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        start_offset: int = 0,
        end_offset: int | None = None,
        program_resources: ProgramResources | None = None,
    ) -> TarReader:
        # A stream behind a ``#!`` script starts past it (detection's payload offset).
        open_at_script_payload(
            source, start_offset, format, archive_name, end_offset, program_resources
        )
        # `format` carries the concrete (TAR, <stream>) variant the detector/caller resolved;
        # the backend uses its stream to pick the codec to decompress with.
        return TarReader(
            source,
            format,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )


register_reader(TarReadBackend)
