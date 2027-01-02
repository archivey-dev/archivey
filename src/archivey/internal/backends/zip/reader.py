"""ZIP backend on the v2 ABC.

Layout this code assumes::

    [ local file header + payload ]*   # PK\\x03\\x04 … name | extra | [data]
    [ central directory ]              # walked when the members are first listed (INDEXED)
    [ EOCD (+ optional ZIP64) ]        # at EOF: this reader seeks to it

How members are listed (``_open_index``, then ``_iter_members``):

1. Find the end record near EOF and read where the central directory starts.
2. Walk the central directory, one entry per member, then build each
   :class:`~archivey.ArchiveMember` from its entry (``_to_member``) in data order, the
   order of the local headers in the file. Listing reads a local header only to
   settle a doubt: a CRC-32 field of 0 over data, or a directory length or offset that
   may be wrong (``_directory_walk``).
3. Salvage, when the directory cannot be trusted. A directory damaged part way lists
   the members it holds, then the members the local headers hold past the damage
   (``_past_damage``). An archive with no usable end record lists what a walk over
   the local headers found (``_iter_walked``). Either way the listing then raises.

Opening a member (``_open_member``) reads its local header, checks it against the
directory entry, and reads the payload: decrypt stage if encrypted, codec layer, then
the CRC-32 and size check.

Who does what:

- ``zip.parser`` — the end record, the central directory walk and the local header, as
  plain data. This module builds members from it and owns the handle and its lock.
- ``zip.extras`` — the extra-field walk and what the fields say about a member: times,
  owner, the Info-ZIP Unicode name and comment.
- ``zip.methods`` — the compression method tables and the general-purpose flag bits.
- ``zip.local_headers`` — the overlap guard's bounds, the checks a local header must
  pass against its directory entry, and what a walk over the local headers salvaged.
- Member **data** — slice the local payload, decrypt it if encrypted, and decode via the
  shared codec layer (never ``ZipExtFile``), so accelerators / rewind warnings / CRC
  verification stay uniform.
- Decrypt stages: ZipCrypto (``internal.backends.zip.zipcrypto``, weak 1-byte check) and
  WinZip AES (method 99, ``internal.backends.zip.aes``, real method from extra field
  ``0x9901``). One password ladder for both: a confirm per candidate when
  several are possible (a shared CRC pass for STORED ZipCrypto). The plans and verdicts
  are in ``zip.passwords``; the stages and the candidate loops are here.
- PKWARE Strong Encryption — refused (``UnsupportedFeatureError``).

Multi-volume sets:

- 7-Zip ``.zip.NNN`` split sets are byte slices of one ordinary ZIP. ``open_archive``
  joins the parts before this backend sees them (``source.volume_count > 1``).
- Info-ZIP ``zip -s`` spanned sets (``name.z01`` … ``name.zip``) are joined the same
  way, part by part, and the parser moves each (disk, offset) pair into the join
  (``read_end_record``'s ``disk_starts``, from the joined source's part starts).
- A lone ``.zip.NNN`` segment whose sibling parts are missing is an incomplete set:
  ``open_archive`` raises ``TruncatedError`` naming the missing parts, and so does a
  lone ``.zNN``. The ``TruncatedError`` in ``ZipReader.__init__`` is only the backstop
  for a segment that did not pass through that check. A ``.zip`` whose end records
  name more disks than the parts given is ``TruncatedError`` too, raised when the end
  record is read (``SpannedPartsError``).
"""

from __future__ import annotations

import io
import lzma
import stat
import struct
import threading
import unicodedata
import zlib
from array import array
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache, partial
from itertools import pairwise
from typing import (
    Any,
    BinaryIO,
    Literal,
    NamedTuple,
    NoReturn,
    TypeVar,
    cast,
)

from archivey.config import (
    RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE,
    AcceleratorMode,
    ArchiveyConfig,
)
from archivey.cost import (
    AccessCost,
    CostReceipt,
    ListingCost,
    StreamCapability,
)
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
    ResourceUnavailableError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
    exception_detail,
    raw_message_of,
)
from archivey.internal.backends.zip.aes import (
    ZIP_WRONG_PASSWORD_MSG,
    WinZipAesCodecEnd,
    WinZipAesDecryptStream,
    WinZipAesInfo,
    local_first,
    open_winzip_aes_member,
    parse_winzip_aes_extra,
)
from archivey.internal.backends.zip.detect import (
    LOCAL_HEADER_SIGNATURE,
    LOCAL_HEADER_SIZE,
    ZIP_LONE_PART_MSG,
    is_zip_split_segment_name,
)
from archivey.internal.backends.zip.extras import (
    _NO_OWNER,
    _NO_UNICODE_PATH,
    _UNICODE_PATH_TAG,
    _ZIP_EXTRA_UNICODE_COMMENT,
    _ZIP_EXTRA_UNICODE_PATH,
    _ZIP_EXTRA_ZIP64,
    ExtraField,
    _dos_modified,
    _local_field_renames,
    _rival_unicode_path,
    _unicode_comment_text,
    _unicode_path_name,
    _UnicodePath,
    _unparsed_extra_fields,
    _zip_created,
    _zip_owner,
    _zip_timestamp_field,
    _zip_timestamps,
    _ZipOwner,
    split_extra_fields,
)
from archivey.internal.backends.zip.local_headers import (
    _bound_offset,
    _central_from_local,
    _DataBounds,
    _local_crc_stands_in,
    _local_header_confirms,
    _local_sizes_differ,
    _PastDamage,
    _shifted_bound,
    _WalkedMembers,
)
from archivey.internal.backends.zip.local_walk import (
    DataDescriptor,
    LocalEntry,
    LocalHeaderWalk,
    local_entry_at,
    missing_end_record_error,
)
from archivey.internal.backends.zip.methods import (
    _METHOD_DEFLATE,
    _METHOD_STORED,
    _UNKNOWN_COMPRESSION,
    _WINZIP_AES_METHOD,
    _ZIP_COMPRESSION_ALGOS,
    _ZIP_COMPRESSION_TUPLES,
    _ZIP_EMPTY_BODY_SIZES,
    _ZIP_MASK_COMPRESSED_PATCHED_DATA,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_LZMA_EOS_MARKER,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
    _ZIP_MASK_UTF8,
    _ZIP_METHOD_CODECS,
    DEFLATE_GROWTH,
    SMALL_MEMBER_MAX,
    inflate_whole,
)
from archivey.internal.backends.zip.parser import (
    CENTRAL_HEADER_SIGNATURE,
    CENTRAL_HEADER_SIZE,
    EOCD_SEARCH_WINDOW,
    EOCD_SIZE,
    MAX_DATA_OFFSET,
    NO_END_RECORD_MSG,
    OFFSET_WRAP,
    ZIP64_EXTRA_HEADER,
    ZIP64_LOCATOR_SIZE,
    CentralDirectoryWalk,
    CentralEntry,
    CentralFields,
    DirectoryOffsetWrapped,
    EndRecord,
    EntryCountMismatch,
    HeaderNoEntryStartsAt,
    LocalHeader,
    ReadAt,
    SpannedPartsError,
    WalkFinding,
    local_header_at,
    local_header_fields,
    locate_end_record,
    read_end_record,
    read_local_header,
    spanned_disk_count,
    spanned_parts_missing,
    step_over_directory,
    unused_zip64_values,
    written_by_archive_utility,
)
from archivey.internal.backends.zip.passwords import (
    _CANDIDATE_FAILED_MSG,
    _STRONG_ENCRYPTION_MSG,
    _UNCONFIRMED_PASSWORD_FAILURE,
    _ZIP_REJECTING_METHODS,
    HeaderEncryption,
    _CandidateFailures,
    _is_candidate_integrity_failure,
    _is_encrypted_entry,
    _judge_by_plan,
    _member_crc_anchor,
    _password_confirm_plans,
    _try_candidate,
    _unconfirmed_resource_limit,
    _UnconfirmedZipCryptoStream,
    _uses_strong_encryption,
    _ZipCipher,
    _zipcrypto_check_byte,
    encryption_differences,
)
from archivey.internal.backends.zip.salvage import (
    FoundHeader,
    LocalHeaderSalvage,
    descriptor_length,
    unclaimed,
)
from archivey.internal.backends.zip.zipcrypto import (
    ZIPCRYPTO_HEADER_LEN,
    ZipCryptoDecryptStream,
    keys_after_header,
    parallel_plaintext_crc32,
    password_matches_check_byte,
)
from archivey.internal.base_reader import (
    BaseArchiveReader,
    pass_has_data,
)
from archivey.internal.caller_stop import SourceFailure
from archivey.internal.config import (
    StreamConfig,
    stream_config_from_archivey,
)
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    ArchiveStructureContext,
    DigestContext,
    HeaderAmbiguityContext,
    LocalHeaderContext,
    MemberHeaderRecordContext,
    OffsetWrapContext,
    ReaderDisagreementContext,
    SalvageScanContext,
    SizeWrapContext,
    raw_name_to_base64,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.format_provenance import confirm_format, format_confirmed
from archivey.internal.hashing import crc32_digest
from archivey.internal.link_target_data import settle_empty_reparse_point
from archivey.internal.logs import backends as logger, integrity as integrity_logger
from archivey.internal.name_encoding import NameFallback
from archivey.internal.naming import (
    emit_member_name_normalized,
    may_need_normalizing,
    normalize_member_name,
)
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import (
    _PasswordCandidates,
    _PasswordCandidatesExhausted,
    unverified_data_error,
    wrong_password_error,
)
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
    PASSWORD_CONFIRM_PREFIX_BYTES,
    PasswordConfirmPlan,
    PasswordConfirmVerdict,
    attempt_with_confirm,
    first_crc_match,
)
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.salvage import (
    QuietSalvageState,
    SalvageState,
    noting_search_limit,
)
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    ExceptionTranslator,
    MemberStreamParts,
    RewindWarning,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs import (
    Codec,
    CodecParams,
    decode_lzma_filter_properties,
    open_codec_raw,
    open_codec_stream,
)
from archivey.internal.streams.codecs.rapidgzip_select import (
    _deflate_family_uses_accelerator,
)
from archivey.internal.streams.crypto import note_crypto_use
from archivey.internal.streams.decode_ahead import (
    MIN_UNIT_SIZE,
    AheadStream,
    AheadUnit,
    DecodeAhead,
    InflateAhead,
)
from archivey.internal.streams.small_member_stream import SmallMemberOpenError
from archivey.internal.streams.streamtools import (
    CloseAlsoStream,
    SharedView,
    SlicingStream,
    is_seekable,
    read_exact,
    source_byte_size,
)
from archivey.internal.streams.verify import VerifyingStream
from archivey.internal.timestamps import TimestampIssue
from archivey.internal.trailing_scan import first_nonzero_offset
from archivey.internal.unix_mode import special_file_type
from archivey.internal.windows_reparse import FILE_ATTRIBUTE_REPARSE_POINT
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_ALTERNATE_RAW_NAME,
    EXTRA_IS_REPARSE_POINT,
    EXTRA_SIZE_MOD_2_32,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    CreateSystem,
    DataLayer,
    DataSpan,
    HashAlgorithm,
    MemberExtra,
    MemberStreams,
    MemberType,
    SpecialFileType,
    ZipExtra,
)

_new_tuple = tuple.__new__


# Decoding of a comment under a set UTF-8 flag its name's bytes do not refute: UTF-8,
# else cp437 (the ZIP appnote default, which maps every byte and therefore never fails).
# An unflagged comment, and one whose name was decoded as unflagged because the bytes
# refute the flag, go through `_decode_unflagged_comment`, which shares the fallback
# step (`_decode_unflagged_legacy`) with the unflagged-name sniff.
_ZIP_ENCODINGS = ("utf-8", "cp437")

# Where the end-record search looks, so the open hints that span to a remote source.
_TAIL_HINT = EOCD_SEARCH_WINDOW


def _zip_directory_stores_data(entry: CentralEntry) -> bool:
    """True when a directory entry's body holds something: a declared size, or a
    compressed body larger than an empty one of its method takes (a declared size of
    0 over a real body is the same hidden payload one header field away). A method
    the table does not know reports any body at all."""
    if entry.file_size > 0:
        return True
    return entry.compressed_size > _ZIP_EMPTY_BODY_SIZES.get(entry.method, 0)


# ZIP create-system values whose entries use "\" as a path separator (DOS/Windows family).
# For these, a stored backslash is a separator; for Unix/other entries it is a literal
# filename character (dev-docs/topics/member-model.md §1).
_BACKSLASH_SEPARATOR_SYSTEMS: frozenset[CreateSystem] = frozenset(
    {
        CreateSystem.FAT,
        CreateSystem.OS2_HPFS,
        CreateSystem.WINDOWS_NTFS,
        CreateSystem.VFAT,
    }
)
# ZIP create-system values whose `external_attr` low word is a Win32 DOS attribute word
# (FILE_ATTRIBUTE_*). Deliberately a sibling of _BACKSLASH_SEPARATOR_SYSTEMS rather than
# the same object: the two answer different questions about the same family and are free
# to diverge — a creator could spell paths the DOS way without recording DOS attributes.
_DOS_ATTRIBUTE_SYSTEMS: frozenset[CreateSystem] = frozenset(
    {
        CreateSystem.FAT,
        CreateSystem.OS2_HPFS,
        CreateSystem.WINDOWS_NTFS,
        CreateSystem.VFAT,
    }
)
_CREATE_SYSTEM_BY_VALUE: dict[int, CreateSystem] = {
    member.value: member for member in CreateSystem
}
# APPNOTE 4.4.2.2 gives 10 to Windows NTFS and 11 to MVS, but Info-ZIP's Windows ``zip``
# stamps 11 on NTFS (``FS_NTFS_``), and ``unzip`` reads 11 so.
_CREATE_SYSTEM_BY_VALUE[CreateSystem.MVS.value] = CreateSystem.WINDOWS_NTFS
# _BACKSLASH_SEPARATOR_SYSTEMS by host byte: an enum member hashes in Python, an int
# in C, and the listing asks once per member.
_BACKSLASH_SEPARATOR_HOSTS: frozenset[int] = frozenset(
    host
    for host, system in _CREATE_SYSTEM_BY_VALUE.items()
    if system in _BACKSLASH_SEPARATOR_SYSTEMS
)


# Raised when a member read finds the reader's handle gone.
_CLOSED_ARCHIVE_MESSAGE = "Attempt to use ZIP archive that was already closed"


def _closed_archive_error() -> ArchiveyUsageError:
    """The handle under a live reader was closed — a lifecycle fault, not damage.

    Deliberately not a ``CorruptionError``: the archive bytes are fine, so reporting
    damage sends the caller hunting a bad file. This is the underlying-handle variant of
    using a reader after ``close()``, which already raises ``ArchiveyUsageError``.
    """
    return ArchiveyUsageError(_CLOSED_ARCHIVE_MESSAGE)


# Raw exceptions a ZIP member open can raise before the codec layer takes over (local
# header parse, raw payload view, decrypt-stage header, codec open) that
# _translate_exception maps to typed ArchiveyErrors. Declared once so those catch sites
# cannot drift apart.
_ZIP_MEMBER_READ_ERRORS: tuple[type[Exception], ...] = (
    io.UnsupportedOperation,
    lzma.LZMAError,
    ValueError,
)
# The same, plus the typed errors the parser raises for a damaged local header and the
# overlap guard raises, so a member open stamps them with the member's name, and an
# archivey error of the caller's source, which is stamped the same.
_LOCAL_HEADER_ERRORS: tuple[type[Exception], ...] = (
    ArchiveyError,
    SourceFailure,
    *_ZIP_MEMBER_READ_ERRORS,
)
#: The code each ``LocalHeaderContext.field`` reports under.
_LOCAL_HEADER_CODES: dict[str, DiagnosticCode] = {
    "name": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "method": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "crc32": DiagnosticCode.MEMBER_LOCAL_CRC_USED,
    "offset": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "size": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
}


def _decode_with_fallback(data: bytes) -> str:
    for encoding in _ZIP_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise AssertionError("unreachable: cp437 decodes every byte")


_T = TypeVar("_T")

# PPMd8 restore method 2 (freeze): 7-Zip says "Unsupported Method". 0 and 1 decode;
# anything above 2 is a "Data Error".
_ZIP_PPMD_RESTORE_UNSUPPORTED = 2


# The types whose entry lists no compression method when it stores no data
# (member-model.md §Data fields). A symlink's data is its target.
_NO_DATA_TYPES = frozenset({MemberType.DIRECTORY, MemberType.OTHER})


class _ZipHashes(Mapping[HashAlgorithm, bytes]):
    """A ZIP stores just one digest. Keep the CRC the locator already holds.

    A listing need not allocate a dictionary and convert each CRC to bytes.
    Snapshot the number, not the mutable locator: a descriptor read later
    replaces the member's mapping and must not change a caller's earlier one.

    It is a ``Mapping``, not a ``dict``. Like ``_ReadOnlyDict``, a copy, a deep
    copy or a pickle round trip gives a plain ``dict``, which names no internal
    class and which the caller owns.
    """

    __slots__ = ("_crc",)

    def __init__(self, crc: int) -> None:
        self._crc = crc

    @override
    def __getitem__(self, key: HashAlgorithm) -> bytes:
        if key == HashAlgorithm.CRC32:
            return crc32_digest(self._crc)
        raise KeyError(key)

    @override
    def __iter__(self) -> Iterator[HashAlgorithm]:
        yield HashAlgorithm.CRC32

    @override
    def __len__(self) -> int:
        return 1

    @override
    def __repr__(self) -> str:
        return repr(dict(self))

    def __copy__(self) -> dict[HashAlgorithm, bytes]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, object]) -> dict[HashAlgorithm, bytes]:
        return dict(self)

    @override
    def __reduce__(
        self,
    ) -> tuple[type[dict[HashAlgorithm, bytes]], tuple[dict[HashAlgorithm, bytes]]]:
        return dict, (dict(self),)


@dataclass(slots=True)
class _ZipLocator:
    """What a listed member keeps for reading its data, as ``member._raw``.

    Not the ``CentralEntry``: its extra field and comment would stay alive for every
    member, for data that is read only while listing. Read-only by convention, not
    ``frozen``, for the construction cost (as ``CentralEntry``). Built positionally by
    ``ZipReader._to_member``, for the same cost; test_hot_path_constructors pins this
    field order.
    """

    #: Position in the central directory, or past it for a member a walk over the
    #: local headers found past damage (``_PastDamage.offsets``). Not
    #: the member's id, which counts in data order (``ZipReader._iter_members``). Keys
    #: the overlap guard, which tells same-offset entries apart by it, and decides which
    #: of two copies of a name is current.
    index: int
    #: Absolute position of the local header.
    header_offset: int
    compressed_size: int
    file_size: int
    crc: int
    flags: int
    method: int
    #: The DOS time word: its high byte is the ZipCrypto check byte under bit 3.
    dos_time: int
    #: The central directory's name bytes. ``_checked_local_header`` compares the local
    #: header's with them and reports a difference (``_report_local_name``).
    name: bytes
    #: The WinZip AES record (strength, real method) for method 99; ``None`` when
    #: absent or malformed.
    aes: WinZipAesInfo | None
    strong_encryption: bool
    #: For an entry flagged as a Windows reparse point, the type it reverts to when
    #: its data is not a link buffer (:func:`_reparse_fallback_type`).
    reparse_fallback: MemberType | None
    #: For a member whose size is unknown until a read (:func:`_wrapped_size`): the
    #: stored size and the bounds its real size lies in. ``None`` otherwise.
    size_unknown: _UnknownSize | None = None
    #: Per-open scratch: where the data starts, once an open has read and checked the
    #: local header (:meth:`ZipReader._with_local_method`), so the open reads it once.
    #: Listing never fills it, so it is ``None`` on every listed member. An open works
    #: on a ``replace()`` copy carrying it, so a write to the listed locator
    #: (``_apply_descriptor``) reaches an open only when it comes first: listing
    #: writes stay ahead of every open.
    data_start: int | None = None


#: What may stand before the first local header: the spanning marker, and PKZIP's for
#: a set that ended up as one segment (APPNOTE 8.5.4).
_SEGMENT_MARKERS = frozenset({b"PK\x07\x08", b"PK00"})
#: Deflate's largest expansion: a 258-byte match costs at least two bits.
_DEFLATE_MAX_RATIO = 1032
#: ZIP compression methods macOS Archive Utility writes: stored and deflated.
_ARCHIVE_UTILITY_METHODS = frozenset({0, 8})


@dataclass(frozen=True, slots=True)
class _FoundMembers:
    """What salvage mode's search of the unclaimed bytes found
    (``ZipReader._search_unclaimed``)."""

    headers: list[FoundHeader]
    #: The position of the first one (``_ZipLocator.index``): after every listed one.
    first_index: int
    #: The positions of the listed members whose read always fails: no local header
    #: there, one with a damaged signature, or one the overlap guard or the walk
    #: stops at.
    unreadable: frozenset[int]
    #: Whether the archive is otherwise whole, so each is one its directory leaves out.
    hidden: bool
    #: The listing limit that stopped the search.
    stop: ResourceLimitError | None

    def replaces(self, index: int, held: int) -> bool:
        """Whether the member at ``index`` is current rather than the one of its name
        before it, at ``held``. The listed members come first, so ``held`` ends as the
        one the default makes current, and a found one replaces it only when it cannot
        be read: salvage never changes which of two listed copies is current."""
        return (
            index < self.first_index
            or held >= self.first_index
            or held in self.unreadable
        )


class _EntryClaim(NamedTuple):
    """What a directory entry accounts for (``ZipReader._entry_claim``)."""

    #: The bytes of its local header, data and data descriptor; ``None`` when it points
    #: at no local header.
    span: tuple[int, int] | None = None
    #: Whether a read gets past its local header.
    reads: bool = False
    #: Where its data must end, for the local header's own account of the member.
    bound: int = 0


class _UnknownSize(NamedTuple):
    """What a read checks a member's length against when the archive stores its size
    modulo 2³² alone (:func:`_wrapped_size`)."""

    stored: int
    #: Deflate's upper bound on the size: 1032 times the compressed size.
    high: int

    def check(self, length: int) -> None:
        """Refuse a length the stored size or deflate's ratio rules out."""
        if length % OFFSET_WRAP != self.stored or length > self.high:
            raise CorruptionError(
                f"Decompressed content ended after {length} bytes, which the stored "
                f"size of {self.stored} modulo 2**32 and the compressed size rule out."
            )


def size_may_wrap(entry: CentralEntry, *, zip64: bool) -> bool:
    """Whether ``entry`` may hold the low 32 bits of a size past 4 GiB: one that macOS
    Archive Utility writes, with a method it uses. ``zip64``: the archive has a ZIP64
    end record, which that writer never writes."""
    return (
        entry.method in _ARCHIVE_UTILITY_METHODS
        and not zip64
        and written_by_archive_utility(entry)
    )


def _wrapped_size(entry: CentralEntry) -> tuple[int | None, _UnknownSize | None]:
    """The size of a member of a macOS Archive Utility ZIP, whose sizes past 4 GiB the
    archive stores modulo 2³², and its bounds when that leaves it unknown.

    The real size is the stored one plus a multiple of 2³². A stored member's is its
    compressed size, which the walk measured from the layout, when the two agree
    modulo 2³². A deflated member's is at most 1032 times its compressed size (a
    258-byte match takes two bits at the least). When the stored value is the only
    multiple under that, it is the size. When more fit, the size is unknown: ``None``,
    with the bound a read checks the length against. No lower bound narrows them:
    one that real encoders keep (incompressible data shrinks little) does not hold
    for every valid stream, since empty stored blocks pad one without bound, and a
    size picked on it could be 4 GiB too large. A stored value over the bound (a
    damaged entry) stays, and the read fails on it as before.
    """
    stored = entry.file_size
    compressed = entry.compressed_size
    if entry.method == _METHOD_STORED:
        if compressed % OFFSET_WRAP == stored:
            return compressed, None
        return stored, None
    high = compressed * _DEFLATE_MAX_RATIO
    if stored + OFFSET_WRAP <= high:
        return None, _UnknownSize(stored, high)
    return stored, None


def _stored_text(name: bytes) -> str:
    """Stored name bytes as message text: UTF-8, with any other byte kept as a lone
    surrogate for the message's own escaping to show."""
    return name.decode("utf-8", "surrogateescape")


def _overlap_error(loc: _ZipLocator) -> CorruptionError:
    return CorruptionError(
        f"Overlapped entries: {quoted(_stored_text(loc.name))} (possible zip bomb)"
    )


def _max_members_error(
    max_members: int, counted: str = "ZIP central directory holds"
) -> ResourceLimitError:
    """``counted`` names what crossed the limit: the directory, or the local headers a
    walk over them met."""
    return ResourceLimitError(
        f"Listing limit reached: max_members={max_members} ({counted} more than "
        f"{max_members} entries)"
    )


#: Also the receipt for a seekable source read through its directory. An end record
#: behind more trailing bytes than its search reads is found by a walk over every local
#: header at open, reading the data of each bit-3 member (``_walk_past_members``). A ZIP
#: with no end record at all is listed from the local headers that walk found, and its
#: listing ends by raising the walk's error. Both stay ``INDEXED``: the walk finds the
#: index or salvages a damaged archive (``ListingCost`` says why neither changes it).
_ZIP_COST = CostReceipt(
    listing_cost=ListingCost.INDEXED,
    access_cost=AccessCost.DIRECT,
    stream_capability=StreamCapability.SEEKABLE,
    solid_block_count=None,
)


class _DecodedName(NamedTuple):
    """A ZIP entry's name as archivey reads it, before normalization. A tuple, not a
    dataclass: one is built per member on the listing hot path. The ASCII fast path
    in ``_decode_member_name`` builds it positionally; ``test_zip_native_reader``
    pins the field order."""

    text: str
    """The decoded name; ``member.name`` is this, normalized."""
    raw_name: bytes
    """The bytes ``text`` was decoded from."""
    alternate_raw_name: bytes | None
    """The header's bytes, when the Unicode Path field named the entry instead."""
    fallback_encoding: str | None
    """The codec the fallback decoded ``text`` with, because the bytes are not valid
    UTF-8 and nothing usable declares their encoding (an unflagged name, or one whose
    UTF-8 flag the bytes refute): the caller's fallback encoding or cp437. ``None``
    for a name read as UTF-8 or from a Unicode Path field. For the diagnostic."""
    declared_encoding: str | None
    """``"utf-8"`` when the UTF-8 flag is set over bytes that are not UTF-8, so the
    name and its comment decode as unflagged ones; ``None`` otherwise."""
    unicode_extra_fault: str | None
    """Why a malformed Unicode Path field was dropped, for the diagnostic."""
    unicode_path_used: bool
    """Whether the Unicode Path field named the entry."""


def _stored_as_directory(name: str, host: int) -> bool:
    """Whether a decoded ZIP name ends in a separator, which marks a directory entry.

    The test reads archivey's own decoded name with archivey's own separator rule
    (``\\`` is one only for DOS/Windows-origin entries), never ``ZipInfo.is_dir()``:
    that reads stdlib's rewritten ``filename``, which differs by host (``os.sep``
    becomes ``/`` on Windows, and a trailing ``\\`` counts there) and by Python version
    (3.12+ substitutes the Unicode Path field's name), so one entry would change type
    from one machine to the next.
    """
    return name.endswith("/") or (
        host in _BACKSLASH_SEPARATOR_HOSTS and name.endswith("\\")
    )


# The MS-DOS directory attribute, in the low byte of a DOS/Windows creator's
# ``external_attr`` (APPNOTE 4.4.15).
_DOS_DIRECTORY_ATTRIBUTE = 0x10


def _marked_directory(
    external_attr: int, full_mode: int, create_system: CreateSystem
) -> bool:
    """Whether the entry's attributes mark it a directory: a Unix creator's directory
    mode, or a DOS/Windows creator's directory attribute bit.

    APPNOTE never says a directory's name ends in ``/``; that is Info-ZIP's
    convention, and unzip, ``zipfile`` and Java's ``ZipEntry`` go by the name alone.
    The spec marks the type in the attributes (4.4.15), and 7-Zip and libarchive
    read it there, so an entry these mark is a directory with or without the slash.
    An entry that also carries the reparse-point bit is a link instead, and one whose
    data turns out not to be a link buffer falls back by its name alone
    (``_reparse_fallback_type``); only a crafted archive reaches that.
    """
    if create_system is CreateSystem.UNIX:
        return stat.S_ISDIR(full_mode)
    return create_system in _DOS_ATTRIBUTE_SYSTEMS and bool(
        external_attr & _DOS_DIRECTORY_ATTRIBUTE
    )


def _is_flagged_reparse_point(external_attr: int, create_system: CreateSystem) -> bool:
    """Whether a DOS/Windows creator set ``FILE_ATTRIBUTE_REPARSE_POINT`` on the entry."""
    return create_system in _DOS_ATTRIBUTE_SYSTEMS and bool(
        external_attr & FILE_ATTRIBUTE_REPARSE_POINT
    )


def _reparse_fallback_type(
    external_attr: int, create_system: CreateSystem, *, stored_as_directory: bool
) -> MemberType | None:
    """For an entry flagged as a Windows reparse point (handbook §2.2.1), the type it
    reverts to when its data is not a link buffer; ``None`` for any other entry.

    The bit lives in the low (DOS attribute) word of ``external_attr``, and only a
    DOS/Windows creator puts a Win32 attribute word there. Every other creator writes
    whatever its own platform records — a Unix creator's authority is the mode in the
    high word — so bit ``0x400`` outside :data:`_DOS_ATTRIBUTE_SYSTEMS` is somebody
    else's bit and is not read.

    "Flagged as" is the whole claim: the bit says the entry was a reparse point on the
    source filesystem, not that the archive carries the reparse buffer or that the tag
    named a link. What the data turns out to be decides that, in
    ``archivey.internal.link_target_data.apply_reparse_data``.

    ``stored_as_directory`` was decided under the separator family
    (:data:`_BACKSLASH_SEPARATOR_SYSTEMS`, in :func:`_stored_as_directory`), not this
    function's attribute family. The two hold the same hosts today; nothing here relies
    on that.
    """
    if not _is_flagged_reparse_point(external_attr, create_system):
        return None
    return MemberType.DIRECTORY if stored_as_directory else MemberType.FILE


@lru_cache(maxsize=64)
def _member_typing(
    host: int, external_attr: int, stored_as_directory: bool, empty: bool
) -> tuple[
    CreateSystem,
    int | None,
    MemberType,
    MemberType | None,
    SpecialFileType | None,
    bool,
]:
    """The host, permissions and type that an entry's attributes give.

    The cache is process-wide: every reader, archive and thread shares it. That
    is correct only while the result is a pure function of the four arguments:
    no config, no reader state, no reports, and an immutable return value. Of
    the entry's name and size, the key holds only ``stored_as_directory`` (a
    trailing separator) and ``empty`` (no data). Names, sizes and every
    diagnostic stay with the caller, per entry.

    Returns ``(create_system, mode, type, reparse_fallback, special,
    directory_by_attribute)``:

    - ``create_system``: the host byte as a ``CreateSystem``.
    - ``mode``: the Unix permission bits, or ``None`` for a non-Unix host or a
      zero high word.
    - ``type``: the member type the attributes give, provisional for a reparse
      point.
    - ``reparse_fallback``: for a flagged reparse point, the type to use when its
      data holds no link buffer; else ``None``.
    - ``special``: the device, FIFO or socket type a Unix mode names, else ``None``.
    - ``directory_by_attribute``: the DOS directory attribute alone made it a
      directory.
    """
    create_system = _CREATE_SYSTEM_BY_VALUE.get(host, CreateSystem.UNKNOWN)
    full_mode = external_attr >> 16
    is_unix = host == 3
    # With a zero high word unzip falls back to DOS attributes, not mode 000.
    mode = stat.S_IMODE(full_mode) if (full_mode and is_unix) else None

    # A Windows reparse point (symlink or junction) is marked by a DOS attribute
    # bit in the low word, and 7-Zip's `-snl` is the only common writer that sets
    # it. Checked before the directory marker: a directory reparse point carries
    # both and is a link, not a directory — its trailing "/" is then dropped by
    # normalize_member_name, which is how 7z already presents the same member.
    # The type is provisional: the data decides, in `apply_reparse_data`, whether
    # the entry really holds a link buffer, and a member that does not goes back to
    # `reparse_fallback`.
    reparse_fallback = (
        _reparse_fallback_type(
            external_attr, create_system, stored_as_directory=stored_as_directory
        )
        if external_attr & FILE_ATTRIBUTE_REPARSE_POINT
        else None
    )
    is_reparse_point = reparse_fallback is not None

    special = special_file_type(full_mode) if is_unix else None
    if is_reparse_point:
        member_type = MemberType.SYMLINK
    elif stored_as_directory:
        member_type = MemberType.DIRECTORY
    elif is_unix and stat.S_ISLNK(full_mode):
        member_type = MemberType.SYMLINK
    elif special is not None and empty:
        # A device, FIFO or socket with no data. unzip writes these as empty regular
        # files, but every format types them OTHER, so extraction refuses them
        # everywhere. With data the entry is a FILE: ``zip -FI`` stores a named
        # pipe's content under the pipe's FIFO mode, and every extractor writes the
        # bytes (DR-25). ``extra["special_file_type"]`` keeps the stored type.
        member_type = MemberType.OTHER
    else:
        member_type = MemberType.FILE
    # A directory by its attributes whose name lacks the final "/": a directory,
    # as 7-Zip and libarchive extract it, even over data (APPNOTE 4.3.8 gives a
    # directory none; the listing reports the bytes, as for a "d/" entry's).
    directory_by_attribute = member_type is MemberType.FILE and _marked_directory(
        external_attr, full_mode, create_system
    )
    if directory_by_attribute:
        member_type = MemberType.DIRECTORY
    return (
        create_system,
        mode,
        member_type,
        reparse_fallback,
        special,
        directory_by_attribute,
    )


#: What Info-ZIP ``zip`` writes for every entry on Unix, and all it writes: an Extended
#: Timestamp field (its tag and size, the flags, the modification time), then the
#: owner's field (its tag, size and version, and each id after its length).
_ZIP_COMMAND_EXTRA = struct.Struct("<4sBI6sIBI")
_ZIP_COMMAND_TIME = b"UT\x05\0"
_ZIP_COMMAND_OWNER = b"ux\x0b\0\x01\x04"


def _plain_member(
    fields: CentralFields, name: bytes, extra: bytes, index: int, offset: int
) -> ArchiveMember | None:
    """The member ``ZipReader._to_member`` builds from a central header, built directly
    from its unpacked ``fields`` when it is plain; ``None`` for the walk to make its
    entry and ``_to_member`` to build it (``PlainBuilder``).

    Plain is what nearly every entry of a ZIP is: a file or a directory with a clean
    ASCII name, stored or deflated, with no comment, no encryption, a valid DOS time,
    no size or offset in a ZIP64 field, and no extra field but ``zip``'s own.
    ``_to_member`` would report nothing about it and looks at a dozen features it does
    not have. ``test_zip_plain_entries.py`` compares the two over every field.
    """
    (
        _signature,
        _made_version,
        made_system,
        _needed_version,
        _needed_system,
        flags,
        method,
        dos_time,
        dos_date,
        crc,
        compressed_size,
        size,
        _name_len,
        _extra_len,
        _comment_len,
        disk_start,
        _internal_attr,
        external_attr,
        stored_offset,
    ) = fields
    if (
        not name.isascii()
        or not name
        or (method != _METHOD_DEFLATE and method != _METHOD_STORED)
        or flags & ~_PLAIN_FLAGS
        or size == _ZIP64_SENTINEL
        or compressed_size == _ZIP64_SENTINEL
        or stored_offset == _ZIP64_SENTINEL
        or disk_start == 0xFFFF
        or may_need_normalizing(name)
    ):
        return None
    mtime = uid = gid = None
    if extra:
        if len(extra) != _ZIP_COMMAND_EXTRA.size or ZIP64_EXTRA_HEADER in extra:
            return None
        time_tag, times, mtime, owner_tag, uid, gid_size, gid = (
            _ZIP_COMMAND_EXTRA.unpack(extra)
        )
        if (
            time_tag != _ZIP_COMMAND_TIME
            # The modification time is there, and no bit but the three times'.
            or times & 0xF9 != 1
            # Which time a set top bit makes depends on the DOS date
            # (``_zip_timestamps``).
            or mtime >> 31
            or owner_tag != _ZIP_COMMAND_OWNER
            or gid_size != 4
        ):
            return None
    text = name.decode("ascii")
    ends_in_slash = text[-1] == "/"
    create_system, mode, member_type, reparse_fallback, special, by_attribute = (
        _member_typing(made_system, external_attr, ends_in_slash, size == 0)
    )
    hashes: Mapping[HashAlgorithm, bytes]
    if member_type is MemberType.FILE and not ends_in_slash and (crc or not size):
        hashes = _ZipHashes(crc)
    elif (
        member_type is MemberType.DIRECTORY
        and ends_in_slash
        and not size
        and not compressed_size
    ):
        hashes = {}
    else:
        return None
    if reparse_fallback is not None or special is not None or by_attribute:
        return None
    try:
        modified = _dos_modified(dos_date, dos_time)
    except ValueError:
        return None
    if mtime is not None:
        modified = datetime.fromtimestamp(mtime, UTC)
    # Positional up to ``gid``, in field order: test_hot_path_constructors pins it.
    return ArchiveMember(
        member_type,  # type
        text,  # name
        name,  # raw_name
        size,  # size
        compressed_size,  # compressed_size
        modified,  # modified
        None,  # accessed
        None,  # created
        None,  # ctime
        mode,  # mode
        uid,  # uid
        gid,  # gid
        # A directory here holds no data, so no method describes any (member-model.md
        # §Data fields); ``extra["zip.compress_type"]`` keeps the stored method.
        compression=(
            _ZIP_COMPRESSION_TUPLES[method] if member_type is MemberType.FILE else ()
        ),
        hashes=hashes,
        extra=MemberExtra({ZipExtra.COMPRESS_TYPE: method}),
        create_system=create_system,
        # Positional too, as in ``_to_member``.
        _raw=_ZipLocator(
            index,  # index
            offset,  # header_offset
            compressed_size,  # compressed_size
            size,  # file_size
            crc,  # crc
            flags,  # flags
            method,  # method
            dos_time,  # dos_time
            name,  # name
            None,  # aes
            False,  # strong_encryption
            None,  # reparse_fallback
            None,  # size_unknown
        ),
    )


#: A 32-bit size or offset field that says "see the ZIP64 extra field".
_ZIP64_SENTINEL = 0xFFFF_FFFF

#: The most directory records, and the most bytes of text in them (names, extra fields
#: and comments), that ``reader.info``, which counts them, keeps for the listing after
#: it (``_DirectoryRead``). A larger directory is read twice instead: a caller that only
#: asks for the count should not hold more than about 40 MB for it. A record takes up to
#: about 1 KB besides its text, and a plain one holds its name twice.
_MAX_KEPT_RECORDS = 1 << 15
_MAX_KEPT_TEXT = 4 << 20


class _DirectoryRead(NamedTuple):
    """A whole directory as one walk read it, for a listing: per record the finished
    member of a plain one or the entry, and the local-header offset. ``walk`` holds the
    count and the findings."""

    walk: CentralDirectoryWalk
    records: list[CentralEntry | ArchiveMember | None]
    offsets: array[int]


#: The flag bits a plain entry may set (``_plain_member``, and a member read in one
#: step): the deflate level (bits 1 and 2), a data descriptor and a UTF-8 name. None
#: changes how its bytes are decoded.
_PLAIN_FLAGS = 0x6 | _ZIP_MASK_USE_DATA_DESCRIPTOR | _ZIP_MASK_UTF8


class ZipReader(BaseArchiveReader):
    """Reads a ZIP archive: the central directory and local headers through
    ``zip.parser``, member data through archivey's decrypt stages and codec layer."""

    _MEMBER_LIST_UPFRONT = True
    _LINK_TARGETS_IN_DATA = True
    _DECODES_AHEAD = True
    # A member's data can be read more than once, to tell several passwords apart.
    _REREADS_DATA = True
    # Where the archive starts in the source, set at open: nonzero behind a stub
    # whose ZIP offsets count from the archive's start (``_region``). Range hints and
    # the offsets a message names count from the source's start (``_at``).
    _origin = 0
    # A header signature at the end record's stored offset, inside the directory used:
    # where in it (``_report_end_record_conflicts``), for the walk to settle.
    _stored_header_at: int | None = None

    def __init__(
        self,
        source: ArchiveSource,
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
    ) -> None:
        super().__init__(
            ArchiveFormat.ZIP,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        self._source = source
        self._passwords = passwords or _PasswordCandidates()
        self._watch_provider_of(passwords)
        # Decodes unflagged names that are not UTF-8, before cp437.
        self._names = NameFallback(encoding)
        self._stream_config = stream_config_from_archivey(
            self._config,
            streaming=streaming,
            seekable=MemberStreams.SEEKABLE in member_streams,
            usage=self._usage,
        )
        # What every member's decoder config shares, built once rather than per member.
        # The member's compressed size is the codec's input exactly, so a byte after
        # the codec's end of stream is CorruptionError (DR-3; 7-Zip: "There are some
        # data after the end of the payload data", an error in ZIP). That covers a
        # declared size short of an LZMA or PPMd stream too: the rest of the stream is
        # input left after the size (``DataAfterEndError``).
        self._member_decoder_config = replace(
            self._stream_config,
            refuse_input_after_end=True,
            collector=self._diagnostics_collector,
        )
        # One handle and one lock for everything that reads the archive: the directory
        # walk, local headers, and every member's SharedView. A read holds the lock for
        # one seek and read, so independent members still decode in parallel; closing
        # the archive takes the same lock (_close_archive). Re-entrant, as stdlib's
        # ZipFile lock was: a source whose read closes the archive (a callback that
        # tears the reader down) re-enters it on the same thread.
        self._lock = threading.RLock()
        self._fp: BinaryIO | None = None
        # >1 when the source is a joined volume set. 7-Zip's ``-v`` on a ZIP is a raw
        # byte split, so the join is an ordinary ZIP and the count is reported rather
        # than acted on. The source states it, so no wrapper between the boundary and
        # here can hide it.
        self._volume_count: int = source.volume_count
        # The members a walk over the local headers found, when the archive has no end
        # record: listed from there (``_iter_walked``). ``None`` for every other read.
        self._salvage: _WalkedMembers | None = None
        # The walk over the local headers, once made: by the tail search at open, or
        # for a directory damaged part way, whose members after the damage are listed
        # from it (``_past_damage``). Read and set under ``_past_damage_lock``.
        self._local_walk: _WalkedMembers | None = None
        self._past_damage_lock = threading.Lock()
        # What the listing listed past the damage, for ``_open_member``.
        self._past_damage_found: _PastDamage | None = None
        # Salvage mode: the members the search of the unclaimed bytes found, for
        # ``_open_member`` (``_search_unclaimed``).
        self._found: _FoundMembers | None = None
        # The local header differences already reported, as (``_ZipLocator.index``,
        # field) (``_first_local_report``). Under the reader's lock.
        self._local_reported: set[tuple[int, str]] = set()
        # A PE program's resources, when the archive may be stored as one: bytes
        # after that resource belong to the program (``_report_trailing_data``).
        self._program_resources = program_resources
        self._refuse_lone_split_segment()
        self._open_index(source, start_offset, end_offset)

    def _refuse_lone_split_segment(self) -> None:
        """Refuse a split-set segment read alone."""
        # A split-set segment read alone. A joined set arrives here still carrying
        # part one's name, so the name alone does not decide it: what is refused is a
        # segment that was *not* rejoined. ``open_archive`` refuses such a part by name
        # first (``_refuse_unjoined_volume_names``); this is the backstop for a part
        # that skipped that check.
        if self._volume_count == 1 and is_zip_split_segment_name(self._archive_name):
            raise TruncatedError(
                ZIP_LONE_PART_MSG,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )

    def _open_index(
        self, source: ArchiveSource, start_offset: int, end_offset: int | None
    ) -> None:
        """Find the end record and get ready to walk the central directory."""
        # The counter and the slice over the source close nothing of the caller's;
        # the base closes the source itself after ``_close_archive``.
        handle = whole = self._track_source_seeks(source)
        # A self-extractor's stub starts the region and a signed executable's
        # certificate table ends it (``_region``).
        if start_offset or end_offset is not None:
            handle = self._region(handle, start_offset, end_offset)
        self._fp = handle
        # Where the archive starts in the source, for range hints and messages.
        self._origin = start_offset
        file_size = handle.seek(0, io.SEEK_END)
        # The end record, and the whole directory when it fits: one request on a
        # remote source.
        self._hint(max(file_size - _TAIL_HINT, 0), file_size)
        # Every header offset the listing walk has read, for the overlap guard; then
        # the guard's sorted bounds once the walk is complete (``_data_bounds``).
        self._index_lock = threading.Lock()
        self._bounds: _DataBounds | None = None
        self._member_count: int | None = None
        self._count_known = False
        # The directory as the index pass read it, until a listing takes it.
        self._kept_read: _DirectoryRead | None = None
        try:
            found, stopped = locate_end_record(
                self._read_at, file_size, members_end=self._walk_past_members
            )
            walked = self._local_walk
            if found is None:
                self._refuse_end_record_in_an_earlier_part(
                    source, start_offset, end_offset
                )
            if found is None and walked is not None:
                if walked.error is None:
                    # The walk got past the members, so the step ran from there.
                    assert stopped is not None
                    walked.error = self._missing_end_record(walked, stopped, file_size)
                if walked.offsets or self._salvages_open(walked.error):
                    self._list_walked_members(walked)
                    return
                raise walked.error
            if found is None:
                missing = CorruptionError(NO_END_RECORD_MSG)
                if self._salvages_open(missing):
                    walked = _WalkedMembers()
                    walked.error = missing
                    self._list_walked_members(walked)
                    return
                raise missing
            try:
                self._end: EndRecord = read_end_record(
                    self._read_at,
                    file_size,
                    found,
                    disk_starts=self._disk_starts(source, start_offset, end_offset),
                )
                # A directory larger than the tail: its span, in one request.
                self._hint(self._end.cd_start, self._end.eocd_offset)
            except SpannedPartsError as exc:
                # Parts missing, not damage: the local headers of the parts given
                # would list only some members, so nothing is listed.
                joined = source.joined
                if joined is not None and (start_offset or end_offset is not None):
                    # The region detection cut does not start the first part
                    # (``_disk_starts``), so the parser saw no parts. With one part
                    # per disk they are out of order; with another count, the count
                    # is what is wrong.
                    given = len(joined.volume_ranges)
                    exc = SpannedPartsError(exc.disks, given, cut=given == exc.disks)
                raise spanned_parts_missing(exc) from None
            except CorruptionError as exc:
                # End records that cannot be used (a damaged ZIP64 record after a
                # saturated classic one, a directory that would start before the
                # file): the members are what the local headers hold.
                if from_source_callback(exc):
                    raise
                if self._list_after_bad_end_records(exc, walked):
                    return
                raise
        except ArchiveyError as exc:
            if from_source_callback(exc):
                raise  # the caller's own (``on_source_read``): not rewritten
            if isinstance(exc, CorruptionError):
                # The type is kept (a cut archive stays TruncatedError); the prefix says
                # where it failed.
                opened = type(exc)(f"Could not open ZIP archive: {raw_message_of(exc)}")
                if format_confirmed(exc):
                    confirm_format(opened)
                self._stamp_error_context(opened)
                raise opened from exc
            self._stamp_error_context(exc)
            raise
        self._refuse_declared_count_over_limit()
        self._report_zip64_damage()
        self._report_other_end_record()

        def read_file_at(offset: int, n: int) -> bytes:
            with self._lock:
                # A stored offset is any 64-bit number, and a seek past what the
                # platform's offset type holds raises no archive error. Nothing is
                # past the end of the file, so that is not looked at.
                if not 0 <= offset <= whole.seek(0, io.SEEK_END) - n:
                    handle.seek(handle.tell())
                    return b""
                whole.seek(offset)
                data = read_exact(whole, n)
                # The region shares this handle, and a view over it trusts ``tell()``.
                handle.seek(handle.tell())
                return data

        self._report_end_record_conflicts(read_file_at)
        self._report_trailing_data()

    def _refuse_end_record_in_an_earlier_part(
        self, source: ArchiveSource, start_offset: int, end_offset: int | None
    ) -> None:
        """Raise for a joined set with no end record at its end, when a part before
        the last ends in the end records of a spanned set: the ``.zip`` was not given
        last, with more after it than the tail search reads. The local headers of the
        parts would list only some members as the archive, as for a record found in the
        wrong part (``SpannedPartsError``)."""
        starts = self._disk_starts(source, start_offset, end_offset)
        for part_end in reversed(starts[1:]):
            disks = spanned_disk_count(self._read_at, part_end)
            if disks > 1:
                error = SpannedPartsError(
                    disks, len(starts), end_early=disks == len(starts)
                )
                raise spanned_parts_missing(error) from None

    @staticmethod
    def _disk_starts(
        source: ArchiveSource, start_offset: int, end_offset: int | None
    ) -> list[int]:
        """Where each part of a joined volume set starts, for a spanned set
        (``read_end_record``); empty for a single source. A region cut from a joined
        set (a stub or a certificate table around it) is not offered as one: a
        spanned set's offsets count from the start of each whole part."""
        joined = source.joined
        if joined is None or start_offset or end_offset is not None:
            return []
        return [start for start, _size in joined.volume_ranges]

    def _list_after_bad_end_records(
        self, error: CorruptionError, walked: _WalkedMembers | None
    ) -> bool:
        """List the members the local headers hold, then raise ``error``, for end
        records ``read_end_record`` refused; ``False`` when the walk finds no member,
        and ``error`` is raised at open. A walk that stops first (a cut, a limit)
        raises its own error, which it meets first. ``walked`` is the walk
        the tail search already made, reused; the headers are walked here only when
        it made none."""
        if walked is None:
            walked = self._local_walk = self._walk_local_headers()
        if walked.error is None:
            walked.error = error
        if not walked.offsets and not self._salvages_open(walked.error):
            return False
        self._list_walked_members(walked)
        return True

    def _salvages_open(self, error: ArchiveyError) -> bool:
        """Whether salvage mode lists an archive that has neither a usable end record
        nor a local header at its start, for which the default raises ``error`` at
        open: only when the file holds a local header somewhere. The listing then
        finds the members (``_search_unclaimed``) and raises the error after them.

        This search records nothing and charges a budget of its own; the listing
        makes it again. It stops at the first header, so only a file with none is
        read whole."""
        mode = self._salvage_mode
        if not mode.enabled or not isinstance(error, CorruptionError):
            return False
        quiet = QuietSalvageState(
            requested=True,
            enabled=True,
            limits=mode.limits,
            collector=self._diagnostics_collector,
            archive_name=self._archive_name,
            format_name=self._format.display_name,
        )
        return self._header_salvage(quiet).finds_a_header(self._origin)

    def _missing_end_record(
        self, walked: _WalkedMembers, stopped: int, file_size: int
    ) -> ArchiveyError:
        """Why no end record follows the members the walk passed
        (``missing_end_record_error``); ``stopped`` is where the step
        over the directory after them stopped."""
        return missing_end_record_error(
            self._read_at,
            walked.members_end,
            walked.after,
            stopped,
            file_size=file_size,
            origin=self._origin,
        ) or CorruptionError(NO_END_RECORD_MSG)

    def _list_walked_members(self, walked: _WalkedMembers) -> None:
        """Get ready to list the members the walk found, for a ZIP with no end record:
        what the local headers hold is listed, then the walk's error is raised, as a
        cut TAR lists and raises. The end record stands in for none: no directory, no
        comment, no trailing bytes. The overlap guard's bounds are the walk's offsets,
        ending where the members it passed whole end; the count is unknown."""
        self._salvage = walked
        members_end = walked.members_end
        self._end = EndRecord(
            eocd_offset=members_end,
            zip64=False,
            entries_declared=0,
            cd_size=0,
            cd_offset=members_end,
            base=0,
            comment=b"",
            comment_declared=0,
            trailing=0,
        )
        self._bounds = _DataBounds(walked.offsets, cd_start=members_end)
        self._count_known = True

    @staticmethod
    def _region(handle: BinaryIO, start: int, end: int | None) -> BinaryIO:
        """``handle`` cut to ``[start, end)``.

        The parser adjusts past a stub on its own (``EndRecord.base``), but "adjust
        past whatever precedes the end record" is not the same promise as "the archive
        starts here": a stub carrying its own record-shaped bytes would move the
        answer. Slicing makes the payload the whole world, which is what the start
        offset means. The end does the same at the other side: the end-record search
        and the trailing-data check stop before a signed executable's certificate
        table.
        """
        return SlicingStream(
            handle, start=start, length=None if end is None else end - start
        )

    def _walk_past_members(self) -> int | None:
        """Where the members end, found by walking their local headers from the start
        (``_walk_local_headers``), for an end record the tail search does not find
        behind more trailing bytes than its window holds. ``None`` when the walk does
        not get past the members. The tail search's step, at open: the walk is kept
        in ``_local_walk``, for ``_open_index`` to list when no end record follows or
        the one found cannot be used, and for a damaged directory's listing to go on
        from (``_past_damage``)."""
        walked = self._local_walk = self._walk_local_headers()
        return walked.members_end if walked.error is None else None

    def _walk_local_headers(self) -> _WalkedMembers:
        """Walk the members' local headers from the start: their offsets and
        descriptors, where they end and why the walk stopped.

        No data is decoded: a member whose local header states its size is seeked over,
        and a bit-3 member's data is scanned for its descriptor, so the walk reads at
        most the source once. Each local header is charged against ``max_members``
        before its data is passed: past the limit the walk stops there and the archive
        opens. A streaming pass, which lists as it goes, then yields the members before
        the limit and raises it; a random-access listing raises it with nothing listed,
        since there only damage keeps the members before it (``_materialize_members``).
        Made at most once per reader (``_local_walk``): by the tail search, for end
        records ``read_end_record`` refused when the search found them without it, or
        for a directory damaged part way.
        """
        max_members = self._config.listing_limits.max_members
        walked = _WalkedMembers()
        with self._lock:
            fp = self._fp
            if fp is None:
                raise _closed_archive_error()
            fp.seek(0)
            walk = LocalHeaderWalk(fp)
            while True:
                members_end = walk.source.offset
                walked.members_end = members_end
                try:
                    entry = walk.next_entry()
                except ArchiveyError as exc:
                    walked.error = exc
                    return walked
                if entry is None:
                    walked.after = walk.where()
                    return walked
                if max_members is not None and len(walked.offsets) >= max_members:
                    # Kept like any other stop: the archive opens, and its listing
                    # raises the limit, as at a directory entry past it.
                    walked.error = _max_members_error(
                        max_members, "ZIP local headers name"
                    )
                    return walked
                if entry.damaged_signature:
                    walked.damaged_signatures.add(len(walked.offsets))
                try:
                    descriptor = walk.skip_member(entry)
                except ArchiveyError as exc:
                    walked.add(entry.offset, None)
                    walked.cut = entry.index
                    walked.error = exc
                    return walked
                walked.add(entry.offset, descriptor)

    def _hint(self, start: int, end: int) -> None:
        """``_will_read`` with ZIP offsets, which start at the archive's own start."""
        origin = self._origin
        self._will_read(origin + start, origin + end)

    def _at(self, offset: int) -> int:
        """``offset``, a position in the archive, as an offset in the file, for a
        message: behind a stub, the reader sees the archive alone (``_region``)."""
        return self._origin + offset

    def _read_at(self, offset: int, n: int) -> bytes:
        """Up to ``n`` bytes at absolute ``offset``, under the reader's lock.

        The parser's ``ReadAt``. The handle's position is not restored: every reader of
        the shared handle seeks before it reads (``SharedView`` asks ``tell()``).
        """
        with self._lock:
            fp = self._fp
            if fp is None:
                raise _closed_archive_error()
            fp.seek(offset)
            return read_exact(fp, n)

    def _refuse_declared_count_over_limit(self) -> None:
        """Refuse an end record declaring more entries than ``max_members``, at open.

        Only when the directory is large enough to hold that many (46 bytes each): a
        count it cannot hold is a wrong field, which the walk reports as a count
        mismatch, and the walk charges the entries really there (DR-15b).
        """
        max_members = self._config.listing_limits.max_members
        end = self._end
        if (
            max_members is not None
            and end.entries_declared > max_members
            and end.cd_size >= end.entries_declared * CENTRAL_HEADER_SIZE
        ):
            error = ResourceLimitError(
                f"Listing limit reached: max_members={max_members} (ZIP end record "
                f"declares {end.entries_declared} entries)"
            )
            self._stamp_error_context(error)
            raise error

    def _report_zip64_damage(self) -> None:
        """Report ZIP64 records the classic end record stood in for
        (``EndRecord.zip64_damage``): it holds every value, none saturated, so the
        archive is listed from it."""
        end = self._end
        if end.zip64_damage is None:
            return
        # Set only after a whole ZIP64 locator was read right before the classic
        # record.
        locator_offset = end.eocd_offset - ZIP64_LOCATOR_SIZE
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
            message=(
                f"{end.zip64_damage}; the ZIP end record holds every value, so it is "
                "used instead."
            ),
            context=ArchiveEofContext(
                archive_name=self._archive_name,
                format="zip",
                expected_marker="zip64_end_of_central_directory",
                expected_bytes=0,
                observed_bytes=self._at(locator_offset),
                observed_kind="absent",
            ),
            logger=logger,
        )

    def _report_other_end_record(self) -> None:
        """Report a second usable end record (``EndRecord.other_offset``): a tool that
        takes that one lists other members, or none, so ``DiagnosticPolicy.STRICT``
        refuses the archive."""
        end = self._end
        if end.other_offset is None:
            return
        used, other = self._at(end.eocd_offset), self._at(end.other_offset)
        self._emit_structure(
            "end_record",
            other,
            "ZIP archive holds two end of central directory records, one inside "
            f"the other's comment. The one at offset {used} is used; another tool "
            f"may use the one at offset {other} and list other members.",
        )

    def _report_end_record_conflicts(self, read_file_at: ReadAt) -> None:
        """Report end records that lead to two directories: the stored offset points at
        one and another ends at the records, or the ZIP64 record differs from values
        the classic one stores (``EndRecord.zip64_differs``).
        ``DiagnosticPolicy.STRICT`` refuses both.

        ``read_file_at`` reads at an offset in the file, a stub included: that is where
        a tool that trusts the stored offset looks. A stub or lost bytes move the
        directory, so the stored offset no longer points at it. A central header there
        anyway was put there on purpose, or belongs to another archive in the stub.

        Not the start of a later entry of the directory used: an archive that lost its
        first bytes has an offset too large by as many, which can meet one. A tool that
        starts there meets fewer entries than the end record declares. Only the entries
        show that, so for an offset inside the directory its walk decides
        (``HeaderNoEntryStartsAt``), and the report comes with the listing (DR-15b)."""
        end = self._end
        used, other = self._at(end.cd_start), end.cd_offset
        if other != used and read_file_at(other, 4) == CENTRAL_HEADER_SIGNATURE:
            if used < other < used + end.cd_size:
                self._stored_header_at = other - used
            else:
                self._report_other_directory()
        if end.zip64_differs:
            values = "; ".join(
                f"{name} {value} where the end record stores {stored}"
                for name, stored, value in end.zip64_differs
            )
            self._emit_structure(
                "zip64_end_record",
                self._at(end.eocd_offset),
                f"The ZIP64 end record gives {values}. The end record does not defer "
                "to it there; the ZIP64 values are used, and a tool that uses the end "
                "record's may list other members.",
            )

    def _report_other_directory(self) -> None:
        """Report the directory at the offset the end record stores, not the one
        used."""
        used, other = self._at(self._end.cd_start), self._end.cd_offset
        self._emit_structure(
            "directory",
            other,
            "ZIP archive has two central directories: the one before the end "
            f"record, at offset {used}, is used, as unzip uses it; another tool "
            f"may use the one at offset {other}, which the end record names, and "
            "list other members.",
        )

    def _emit_structure(self, structure: str, offset: int, message: str) -> None:
        """Report ``ARCHIVE_STRUCTURE_INCONSISTENT`` for ``structure`` at ``offset``."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
            message=message,
            context=ArchiveStructureContext(
                archive_name=self._archive_name,
                format="zip",
                structure=structure,
                offset=offset,
            ),
            logger=logger,
        )

    def _report_trailing_data(self) -> None:
        """Report a non-zero byte after the end record and its declared comment.

        ``ARCHIVE_TRAILING_DATA`` with ``expected_marker="zeros_to_eof"``, as after a
        TAR trailer or a 7z archive's end: a warning by default, refused under
        ``DiagnosticPolicy.STRICT`` (DR-3). Zero padding is silent, and the scan
        stops at ``MAX_TRAILING_SCAN`` bytes past the comment. 7-Zip warns on the same
        input; Info-ZIP ``unzip`` says nothing. When the archive is stored as a
        resource of a PE program, the rest of the program is skipped
        (``ProgramResources.data_after``).
        """
        end = self._end
        if end.trailing == 0:
            return
        archive_end = end.eocd_offset + EOCD_SIZE + end.comment_declared
        tail = SharedView(
            cast("BinaryIO", self._fp),
            start=archive_end,
            length=end.trailing,
            lock=self._lock,
        )
        try:
            found = first_nonzero_offset(tail)
        finally:
            tail.close()
        if found is None:
            return
        resources = self._program_resources
        if resources is not None:
            # The resources count from the start of the source, the archive's
            # offsets from the region's start.
            archive_end += self._origin
            data_at = resources.data_after(archive_end, archive_end + found)
            if data_at is None:
                return
            found = data_at - archive_end
        self._emit_trailing_data(found)

    def _emit_trailing_data(self, found: int) -> None:
        """Report a non-zero byte ``found`` bytes past the end record's comment."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_TRAILING_DATA,
            message=(
                "ZIP archive continues past its end: a non-zero byte appears "
                f"{found} bytes after the end of central directory record and its "
                "comment. The listing does not account for it (this file may hold "
                "something appended to the archive)."
            ),
            context=ArchiveEofContext(
                archive_name=self._archive_name,
                format="zip",
                expected_marker="zeros_to_eof",
                expected_bytes=0,
                observed_bytes=found,
                observed_kind="nonzero",
            ),
            logger=logger,
        )

    @override
    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, io.UnsupportedOperation):
            if "seek" in str(exc):
                return StreamNotSeekableError("ZIP archives require a seekable source")
            # Any other unsupported operation says nothing about the archive. Without
            # this return it would reach the ValueError arm below (a subclass) and be
            # reported as corruption.
            return None
        if isinstance(exc, lzma.LZMAError):
            # No known path raises one here: the method-14 properties are typed by
            # decode_lzma_filter_properties (_zip_lzma_params) and the codec layer
            # types the decoder's own errors. Kept so a new one reads as corruption,
            # which the password ladder counts as a failed candidate under ZipCrypto.
            return CorruptionError(
                f"Error decompressing ZIP member: {exception_detail(exc)}"
            )
        if isinstance(exc, ValueError):
            # A raw ValueError from a member read is a malformed structure some layer
            # did not type. A closed handle is *not* corruption and never reaches this
            # arm: the shared boundary (BaseArchiveReader._raise_translated) maps a
            # closed source ahead of this translator (ArchiveyUsageError is
            # deliberately not an ArchiveyError, so it cannot be returned from here).
            return CorruptionError(
                f"Corrupt ZIP member structure: {exception_detail(exc)}"
            )
        if isinstance(exc, EOFError):
            # Short input, from any decoder a member read reaches. The codec layer maps
            # its own EOFError and no ZIP path is known to raise a bare one now; this
            # translator sees every exception a member stream raises, so a new source
            # still reads as truncation rather than escaping untyped.
            return TruncatedError(f"Truncated ZIP member data: {exception_detail(exc)}")
        return None

    @override
    def _iter_members(self) -> Iterator[ArchiveMember | list[ArchiveMember]]:
        """The members, in the order their local headers are in the file (data order).

        The whole directory is walked first, then a member is built from each entry
        in the order of the local-header offsets, whatever order the directory lists
        them in. A member's id is its position in that order. The
        entry's position in the directory stays in ``_ZipLocator.index``: it keys the
        overlap guard (``_DataBounds``) and decides which of two members with one
        name is current (``_reordered_members``). Two entries over one local
        header keep their directory order. Writers put the directory in data order,
        so for nearly every ZIP the two orders are the same and nothing moves.

        The walk holds the entries until it ends. It records each header offset for
        the overlap guard, and charges ``max_members``, and the text it holds against
        ``max_metadata_bytes`` (``_charge_held_directory``): it raises before building
        one member more than the limit. Damage raises after the members before it, and
        after the members the local headers hold past it (``_past_damage``), all in data
        order; the end-record findings come after the last member. A ZIP with no end
        record has no directory to walk: its members come from the local headers the
        walk at open found (``_iter_walked``), already in data order.
        """
        if self._salvage_mode.enabled:
            # A listing that starts over after a failure searches again.
            self._salvage_mode.restart()
        walked = self._salvage
        if walked is not None:
            yield from self._iter_walked(walked)
            return
        read = self._take_kept_read()
        whole = read is not None
        if read is None:
            read = _DirectoryRead(
                self._directory_walk(plain=not self._salvage_mode.enabled),
                [],
                array("q"),
            )
        walk, entries, offsets = read
        past: _PastDamage | None = None
        failure: ArchiveyError | None = None
        try:
            stop = None if whole else self._read_directory(read)
            if stop == "max_members":
                assert self._config.listing_limits.max_members is not None
                raise _max_members_error(self._config.listing_limits.max_members)
            if stop is not None:
                self._charge_held_directory(stop)
        except CorruptionError as damage:
            # A directory damaged part way: the members after the damage are the
            # ones the local headers hold, then the damage is raised (``_past_damage``).
            past = self._past_damage_found = self._past_damage(offsets)
            self._set_bounds(offsets, count=None, bounds=past.bounds)
            failure = self._error_past_damage(past, damage)
        except (UnsupportedFeatureError, ResourceLimitError) as stop:
            # The members before the stop keep their bound, from the offsets the walk
            # read (``_DataBounds``).
            self._set_bounds(offsets, count=None)
            failure = stop
        else:
            self._set_bounds(offsets, count=walk.entries_read)
            self._drop_local_walk()
        listed = past.offsets if past is not None else offsets
        found: _FoundMembers | None = None
        if self._salvage_mode.enabled and not isinstance(failure, ResourceLimitError):
            # Set only once searched: the members a listing before this one found are
            # still read by it (``_found_local_header``).
            found = self._search_past_directory(entries, listed, past, failure)
            self._found = found
        directory_entries = len(entries)

        def build(member_id: int, slot: int, *, keep: bool = False) -> ArchiveMember:
            if slot < directory_entries:
                entry = entries[slot]
                assert entry is not None
                if isinstance(entry, ArchiveMember):
                    return entry
                if not keep:
                    # Freed as it is built, so the held entries and the members
                    # built from them do not peak together.
                    entries[slot] = None
                return self._to_member(entry, member_id, slot)
            assert past is not None
            return self._member_past_damage(past, slot, listed[slot])

        yield from self._in_data_order(listed, build, found, entries)
        self._raise_salvage_stop(found)
        if failure is not None:
            raise noting_search_limit(self._salvage_mode, failure)
        # The end record and the central directory disagree. Info-ZIP unzip and 7-Zip
        # list and test every member, then report the damage; so does this, once the
        # members are out, and a strict policy refuses the archive.
        for finding in walk.findings:
            self._emit_walk_finding(finding)

    def _in_data_order(
        self,
        listed: array[int],
        build: Callable[..., ArchiveMember],
        found: _FoundMembers | None,
        records: Sequence[CentralEntry | ArchiveMember | None] = (),
    ) -> Iterator[ArchiveMember | list[ArchiveMember]]:
        """The members at the offsets ``listed``, each built by ``build(member_id,
        slot)`` from its position in ``listed``, in data order, with the members
        salvage ``found`` among them. ``records`` holds the plain ones at their slots,
        built already; when nothing moves, they come in runs
        (``BaseArchiveReader._iter_members``)."""
        if found is not None and found.headers:
            offsets = array("q", listed)
            offsets.extend(header.offset for header in found.headers)
            first = found.first_index

            def build_any(
                member_id: int, slot: int, *, keep: bool = False
            ) -> ArchiveMember:
                if slot < first:
                    return build(member_id, slot, keep=keep)
                return self._found_member(found, member_id, slot)

            order = sorted(range(len(offsets)), key=offsets.__getitem__)
            yield from self._reordered_members(
                order, build_any, replaces=found.replaces
            )
        # Most directories are in data order. Keep that order implicit: a
        # permutation would hold another Python integer per entry across yields.
        elif all(a <= b for a, b in pairwise(listed)):
            run: list[ArchiveMember] = []
            built = len(records)
            for slot in range(len(listed)):
                record = records[slot] if slot < built else None
                if isinstance(record, ArchiveMember):
                    run.append(record)
                    if len(run) >= self._walk_run_length:
                        yield run
                        run = []
                    continue
                # Built once the run before it is out: what it reports comes after them.
                if run:
                    yield run
                    run = []
                yield build(slot, slot)
            if run:
                yield run
        else:
            # Stable: entries over one offset keep the directory's order.
            order = sorted(range(len(listed)), key=listed.__getitem__)
            yield from self._reordered_members(order, build)

    def _read_directory(
        self, read: _DirectoryRead, *, max_kept: int | None = None
    ) -> Literal["max_members"] | int | None:
        """Walk the directory into ``read``, up to its end or to where a listing stops:
        damage, which raises, or a listing limit, which is returned for the caller to
        refuse. That is ``"max_members"`` at the first record past it, or the text held
        once it is over ``max_metadata_bytes``.

        A member built by the walk holds its name twice, as text too. The walk builds
        members only while those second names fit in ``max_metadata_bytes`` beside the
        text read and all the directory may still hold, so ``read`` never holds more
        than that and one name. A listing builds the rest one by one, as it lists them.

        With ``max_kept``, a directory of more records, or of more text than
        ``_MAX_KEPT_TEXT``, leaves only their offsets."""
        walk, records, offsets = read
        limits = self._config.listing_limits
        max_members = limits.max_members
        max_meta = limits.max_metadata_bytes
        held = 0
        # What is left for second names: the walk reads no byte past ``cd_size``.
        room = None if max_meta is None else max_meta - self._end.cd_size
        if room is not None and room < 0:
            walk.plain = None
        for index, record in enumerate(walk.members_and_entries()):
            if max_members is not None and index >= max_members:
                return "max_members"
            if isinstance(record, ArchiveMember):
                loc = record._raw
                assert isinstance(loc, _ZipLocator)
                offset = loc.header_offset
                # A plain record's extra field is ``zip``'s own, with an owner, or none.
                text = len(loc.name)
                if room is not None:
                    room -= text
                if record.uid is not None:
                    text += _ZIP_COMMAND_EXTRA.size
            else:
                offset = record.header_offset
                text = len(record.name) + len(record.extra) + len(record.comment)
            held += text
            if max_meta is not None and held > max_meta:
                return held
            # ``_bound_offset`` only for an offset out of its range (rare).
            offsets.append(
                offset if 0 <= offset <= MAX_DATA_OFFSET else _bound_offset(offset)
            )
            if room is not None:
                # A record's fixed header is no text.
                room += CENTRAL_HEADER_SIZE
                if room < 0:
                    walk.plain = None
            if max_kept is not None and (index >= max_kept or held > _MAX_KEPT_TEXT):
                records.clear()
                # The records after it are read for their offsets alone.
                walk.plain = None
                continue
            records.append(record)
        return None

    def _take_kept_read(self) -> _DirectoryRead | None:
        """What ``_index_pass`` read of the directory, for one listing: a listing that
        starts over reads it again."""
        with self._index_lock:
            kept, self._kept_read = self._kept_read, None
            return kept

    def _header_salvage(self, state: SalvageState) -> LocalHeaderSalvage:
        """The search for local headers over the archive's bytes. Its offsets are the
        file's (``_at``), as the salvage records give them."""
        origin = self._origin
        with self._lock:
            if self._fp is None:
                raise _closed_archive_error()
            size = self._fp.seek(0, io.SEEK_END)
        return LocalHeaderSalvage(
            state,
            lambda offset, n: self._read_at(offset - origin, n),
            origin + size,
        )

    def _search_past_directory(
        self,
        entries: Sequence[CentralEntry | ArchiveMember | None],
        listed: array[int],
        past: _PastDamage | None,
        failure: ArchiveyError | None,
    ) -> _FoundMembers:
        """Search the bytes no member of the directory, or found past its damage,
        accounts for (``_search_unclaimed``)."""
        salvage = self._header_salvage(self._salvage_mode)
        end = self._end
        claims: list[tuple[int, int]] = []
        unreadable: set[int] = set()
        # The entries' local headers that disagree with them, by offset; ``None`` for
        # one that agrees with some entry over it.
        copies: dict[int, FoundHeader | None] = {}
        for slot, entry in enumerate(entries):
            # A salvage listing has no member built by the walk.
            assert isinstance(entry, CentralEntry)
            claim = self._entry_claim(entry, slot)
            if claim.span is not None:
                claims.append(claim.span)
                offset = claim.span[0]
                if copies.get(offset, True) is not None:
                    copies[offset] = self._second_copy(entry, slot, claim)
            if not claim.reads:
                unreadable.add(slot)
        damaged = failure is not None or bool(unreadable)
        if past is not None:
            claims += self._walked_claims(salvage, past.walked)
            if past.cut is not None:
                unreadable.add(past.cut)
            first = len(past.offsets) - len(past.positions)
            unreadable.update(
                first + i
                for i, position in enumerate(past.positions)
                if position in past.walked.damaged_signatures
            )
        if entries or end.cd_size == 0:
            claims.append((end.cd_start, end.eocd_offset))
        # With no entry read, what the end record calls the directory may be members.
        claims.append(
            (end.eocd_offset, end.eocd_offset + EOCD_SIZE + end.comment_declared)
        )
        return self._search_unclaimed(
            salvage,
            claims,
            listed,
            unreadable,
            copies=[copy for copy in copies.values() if copy is not None],
            damaged=damaged,
        )

    def _entry_claim(self, entry: CentralEntry, slot: int) -> _EntryClaim:
        """The bytes the directory's ``entry`` accounts for, whether a read gets past its
        local header, and where that header's own account of the data must end
        (``bound``). ``span`` is ``None`` when the entry points at no local header:
        whatever is there, no listed member reads it.

        Takes the header a read takes (``_checked_local_header``): the one at the
        listed offset, or at the stored offset when that one confirms the entry and
        the listed one does not. Data the overlap guard refuses is not claimed: its
        size may be the damage."""
        end = self._end
        bounds = self._data_bounds()
        listed = entry.header_offset
        header = self._local_header_or_none(listed)
        bound = bounds.end_after(listed, slot)
        fits = header is not None and (
            header.data_start + entry.compressed_size <= bound
        )
        if end.base and not (header is not None and fits and header.name == entry.name):
            stored = self._local_header_or_none(listed - end.base)
            if stored is not None and _local_header_confirms(stored, entry):
                shifted_bound = _shifted_bound(bounds, listed, slot, end)
                if stored.data_start + entry.compressed_size <= shifted_bound:
                    header, listed, fits = stored, listed - end.base, True
                    bound = shifted_bound
        if header is None:
            return _EntryClaim()
        if not fits:
            return _EntryClaim((listed, header.data_start), False, bound)
        member_end = header.data_start + entry.compressed_size
        if (header.flags | entry.flags) & _ZIP_MASK_USE_DATA_DESCRIPTOR:
            member_end += descriptor_length(
                self._read_at,
                member_end,
                crc=entry.crc,
                compressed_size=entry.compressed_size,
                file_size=entry.file_size,
            )
        return _EntryClaim((listed, member_end), True, bound)

    def _second_copy(
        self, entry: CentralEntry, slot: int, claim: _EntryClaim
    ) -> FoundHeader | None:
        """The local header of ``entry`` as a member of its own, when it really
        disagrees with the directory; ``None`` when the two say the same.

        The directory decides the listed member, and either copy may be the damaged or
        the planted one, so salvage lists both. Not a disagreement: the same name in
        another encoding, separator or Unicode form; fields a writer left zero in one
        copy (the CRC-32 and sizes of a bit-3 local header, whose data descriptor is not
        compared); sizes that differ by a multiple of 2³²; a method other than WinZip
        AES, since a read already goes by the local one; and anything in a member both
        headers mark with
        strong encryption, which can mask the local one's fields."""
        assert claim.span is not None
        offset = claim.span[0]
        try:
            local = local_entry_at(self._read_at, slot, offset)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            return None
        header = local.header
        local_encryption = HeaderEncryption.of(header)
        encryption = HeaderEncryption.of(entry)
        if local_encryption.strong and encryption.strong:
            return None
        differs: list[str] = []
        if header.name and header.name != entry.name:
            texts = {
                unicodedata.normalize(
                    "NFC", self._decode_member_name(copy).text.replace("\\", "/")
                )
                for copy in (_central_from_local(local), entry)
            }
            if len(texts) > 1:
                differs.append("name")
        descriptor: DataDescriptor | None = None
        if local.deferred:
            descriptor = DataDescriptor(
                entry.crc,
                entry.compressed_size,
                entry.file_size,
                length=0,
                measured=entry.compressed_size,
            )
        else:
            if header.crc and entry.crc and header.crc != entry.crc:
                differs.append("CRC-32")
            # A writer that never went back to fill its local header left them zero.
            if (header.crc or header.compressed_size or header.file_size) and (
                (header.compressed_size - entry.compressed_size) % OFFSET_WRAP
                or (header.file_size - entry.file_size) % OFFSET_WRAP
            ):
                differs.append("sizes")
        if local_encryption.differs_from(encryption):
            differs.append("encryption")
        if not differs:
            return None
        return FoundHeader(
            offset, True, "", descriptor, False, claim.bound, tuple(differs)
        )

    def _walked_claims(
        self, salvage: LocalHeaderSalvage, walked: _WalkedMembers
    ) -> list[tuple[int, int]]:
        """The bytes the members the walk passed take. The walk steps by the sizes the
        local headers state, and each next header confirms the one before, so only
        the last member needs a check of its own: a damaged size there may have
        stepped over members. Its data, and that of the member the walk could not get
        past, is claimed only once checked."""
        offsets = walked.offsets
        claims: list[tuple[int, int]] = []
        whole = len(offsets) if walked.cut is None else walked.cut
        if walked.cut is not None:
            entry = local_entry_at(self._read_at, 0, offsets[walked.cut])
            claims.append((entry.offset, entry.header.data_start))
        if whole:
            origin = self._origin
            entry = local_entry_at(
                lambda offset, n: self._read_at(offset - origin, n),
                0,
                origin + offsets[whole - 1],
                damaged_signature=whole - 1 in walked.damaged_signatures,
            )
            member_end = origin + walked.members_end
            confirmed = salvage.confirms(entry, member_end, member_end)
            claims.append(
                (
                    offsets[0],
                    (member_end if confirmed else entry.header.data_start) - origin,
                )
            )
        return claims

    def _search_unclaimed(
        self,
        salvage: LocalHeaderSalvage,
        claims: list[tuple[int, int]],
        listed: array[int],
        unreadable: set[int],
        *,
        damaged: bool,
        copies: Sequence[FoundHeader] = (),
    ) -> _FoundMembers:
        """Salvage: search the bytes that ``claims`` leaves for members the default does
        not list (``zip.salvage``).

        A member found is flagged ``MEMBER_FOUND_BY_SCAN`` when the archive is
        ``damaged``, and ``MEMBER_HIDDEN`` otherwise: ``damaged`` is that the default's
        listing raises, or an entry's local header cannot be read. ``unreadable`` holds
        the positions in ``listed`` of members that cannot be read
        (``_FoundMembers.replaces``). ``copies`` are the local headers that disagree
        with their directory entries (:meth:`_second_copy`): listed too, and counted
        against
        the limits first."""
        origin = self._origin
        if self._read_at(0, 4) in _SEGMENT_MARKERS:
            claims.append((0, 4))
        gaps = [
            (origin + start, origin + end)
            for start, end in unclaimed(claims, salvage.size - origin)
        ]
        limits = self._config.listing_limits
        max_members = limits.max_members
        room = None if max_members is None else max(0, max_members - len(listed))
        kept = salvage.admit(
            copies, self._read_at, max_found=room, max_text=limits.max_metadata_bytes
        )
        headers: list[FoundHeader] = []
        if salvage.stopped_by is None:
            headers = salvage.search(
                gaps,
                max_found=None if room is None else room - len(kept),
                max_text=limits.max_metadata_bytes,
            )
        stop: ResourceLimitError | None = None
        if salvage.stopped_by == "members":
            assert max_members is not None
            stop = _max_members_error(max_members, "ZIP salvage found")
        elif salvage.stopped_by == "text":
            stop = ResourceLimitError(
                f"Listing limit reached: max_metadata_bytes="
                f"{limits.max_metadata_bytes} (the ZIP local headers salvage found "
                f"hold {salvage.text} bytes of names and extra fields)"
            )
        self._salvage_mode.finish()
        for header in headers:
            header.offset -= origin
            if header.bound is not None:
                header.bound -= origin
        # The copies last: of several found under one name, the entry's own local header
        # is current (``_FoundMembers.replaces``).
        headers += kept
        return _FoundMembers(
            headers, len(listed), frozenset(unreadable), not damaged, stop
        )

    def _raise_salvage_stop(self, found: _FoundMembers | None) -> None:
        """Raise the listing limit that stopped the salvage search, if one did, after
        the members before it."""
        if found is not None and found.stop is not None:
            self._stamp_error_context(found.stop)
            raise found.stop

    def _found_member(
        self, found: _FoundMembers, member_id: int, index: int
    ) -> ArchiveMember:
        """The member salvage found at position ``index``, built from its local header
        as ``_iter_walked`` builds one, and recorded."""
        header = found.headers[index - found.first_index]
        member = self._local_member(
            local_entry_at(self._read_at, index, header.offset), index
        )
        descriptor = header.descriptor
        if descriptor is not None:
            self._set_deferred_fields(
                member,
                descriptor.crc,
                descriptor.compressed_size,
                descriptor.file_size,
            )
        if self._salvage_mode.repeat:
            return member
        offset = self._at(header.offset)
        code = (
            DiagnosticCode.MEMBER_HIDDEN
            if found.hidden
            else DiagnosticCode.MEMBER_FOUND_BY_SCAN
        )
        if header.differs:
            method = "second_copy"
            text = (
                f"is what the local header at offset {offset} says; the directory "
                "entry for the same data says otherwise "
                f"({', '.join(header.differs)}), so salvage lists both"
            )
        elif found.hidden:
            method = "unlisted_header"
            text = (
                "is not listed by the archive's directory; salvage found its local "
                f"header at offset {offset}: {header.how}"
            )
        else:
            method = "header_search"
            text = (
                "was found by a salvage search past damage, which found its local "
                f"header at offset {offset}: {header.how}"
            )
        self._diagnostics_collector.emit(
            code=code,
            message=f"ZIP member {quoted(member.name)} {text}.",
            context=SalvageScanContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member_id,
                format=self._format.display_name,
                method=method,
                offset=offset,
                confirmed=header.confirmed,
            ),
            member=member,
            logger=logger,
        )
        return member

    def _reordered_members(
        self,
        order: list[int],
        build: Callable[..., ArchiveMember],
        *,
        replaces: Callable[[int, int], bool] | None = None,
    ) -> Iterator[ArchiveMember]:
        """The members of a directory in another order than the data, in data order:
        ``order`` holds each one's directory slot, and ``build(member_id, slot)``
        builds it. Each is marked current or not, in the directory's order, before it
        is listed.

        Of two members with one name, the one the directory lists last is current,
        as unzip writes it; the members past a damaged directory follow its entries, in
        file order (``_past_damage``). Marked before any is listed, so a streaming pass,
        and extraction, never take a copy the directory supersedes for the current
        one; a lookup by name returns the current copy. ``MEMBER_NAME_DUPLICATE``
        pairs the copies in listing order, as every listing does
        (``_earlier_same_name``): the directory decides only which copy is
        current.

        The names come from a first, muted build of every member, which reports
        nothing and keeps nothing but the names; each member is then built again
        where it is listed, so its reports go to it and to its own place in the
        walk's replay log (``BaseArchiveReader._pull_replayable``). The copies of a
        name are gone through by slot, and each replaces the one before as current,
        unless ``replaces(slot, held)`` says no (``_FoundMembers.replaces``). Building a
        member twice costs only an archive whose directory is out of data order, or a
        salvage listing that found a member (``_in_data_order``). A build that fails
        stops the first one there: the members before it are listed as from a directory
        in data order, marked over the names built, and the listing build raises the
        same error at the same member.
        """
        names: list[str] = []
        with self._diagnostics_collector.muted():
            for member_id, slot in enumerate(order):
                try:
                    names.append(build(member_id, slot, keep=True).name)
                except ArchiveyError:
                    # A strict policy's refusal or damage: the listing build raises
                    # it again at this member.
                    break
        last = self._current_copies(names, order, replaces)
        members: list[ArchiveMember] = []
        for member_id, slot in enumerate(order):
            try:
                member = build(member_id, slot)
            except BaseException:
                # The build failed (damage, a strict refusal or a raising callback):
                # only the members before this one are kept.
                self._keep_current_in(members, names, order, last, replaces)
                raise
            if member_id < len(names) and last[names[member_id]] != member_id:
                member.is_current = False
                member._superseded_by_name = True
            members.append(member)
            try:
                yield member
            except GeneratorExit:
                # The walk stopped here, at a listing limit or a failure while this
                # member was listed: it and the members after it are not kept.
                self._keep_current_in(members[:member_id], names, order, last, replaces)
                raise

    @staticmethod
    def _current_copies(
        names: list[str],
        order: list[int],
        replaces: Callable[[int, int], bool] | None,
    ) -> dict[str, int]:
        """The member id of each name's current copy (``_reordered_members``)."""
        current: dict[str, int] = {}
        for member_id in sorted(range(len(names)), key=order.__getitem__):
            name = names[member_id]
            if replaces is not None:
                held = current.get(name)
                if held is not None and not replaces(order[member_id], order[held]):
                    continue
            current[name] = member_id
        return current

    def _keep_current_in(
        self,
        kept: list[ArchiveMember],
        names: list[str],
        order: list[int],
        last: dict[str, int],
        replaces: Callable[[int, int], bool] | None,
    ) -> None:
        """Mark again the members ``kept`` before a walk that stopped early
        (``_reordered_members``): a copy the listing never kept supersedes nothing.
        Of the kept copies of a name whose current copy was not kept, the current one
        is chosen among them alone, by the same rule (``_current_copies``). With no
        member found, that is the one the directory lists last, as when the directory
        is in data order."""
        current = self._current_copies(names[: len(kept)], order, replaces)
        for member_id, member in enumerate(kept):
            name = names[member_id] if member_id < len(names) else None
            if name is None or last[name] < len(kept):
                continue
            member.is_current = current[name] == member_id
            member._superseded_by_name = not member.is_current

    def _charge_held_directory(self, held: int) -> None:
        """Stop holding directory entries: their text passed ``max_metadata_bytes``.

        The listing holds the entries until the last is read, to list the members in
        data order (``_iter_members``). The held text is what is weighed, charged to the
        listing, which it would have become, so the listing raises
        ``ResourceLimitError`` here.
        """
        self._listing_tracker.account_retained_bytes(held)
        raise AssertionError("held directory text over the cap passed the tracker")

    def _past_damage(self, listed: array[int]) -> _PastDamage:
        """The members past a directory damaged after the entries at ``listed``.

        The local headers are walked once per reader, as for a ZIP with no end record
        (``_local_walk``); a member the directory already listed, by offset, is not
        listed again. Its offset is where its local header is, which for a member before
        bytes the archive lost or gained is its stored offset
        (:meth:`_take_stored_offsets`). ``offsets`` holds those offsets, then the new
        ones in file order, so a member's id is its position there and the overlap guard
        bounds every member listed (``_DataBounds``). The listing and the index pass
        stop at the same entry, so both build the same members past the damage.
        """
        with self._past_damage_lock:
            walked = self._local_walk
            if walked is None:
                walked = self._local_walk = self._walk_local_headers()
        found = set(walked.offsets)
        offsets = array("q", listed)
        moved: frozenset[int] | None = None
        if self._end.base:
            moved = self._take_stored_offsets(offsets)
        seen = set(offsets)
        # The walk steps over each member's data by the size its own local header
        # states, so a real header it did not reach (inside another member's data,
        # or past where it stopped) is read for: it keeps bounding its neighbours,
        # and two entries over it stay an overlap.
        bounds = array(
            "q",
            (
                offset if offset in found or self._holds_local_header(offset) else -1
                for offset in offsets
            ),
        )
        positions: list[int] = []
        cut: int | None = None
        for position, offset in enumerate(walked.offsets):
            if offset in seen:
                continue
            if position == walked.cut:
                cut = len(offsets)
            positions.append(position)
            offsets.append(offset)
            bounds.append(offset)
        guard = _DataBounds(
            bounds,
            cd_start=self._end.cd_start,
            moved=moved,
            walked=(len(listed), walked.members_end),
        )
        return _PastDamage(walked, offsets, guard, positions, cut)

    def _take_stored_offsets(self, offsets: array[int]) -> frozenset[int]:
        """Put in ``offsets``, the directory's up to the damage, the stored offset of
        each entry whose local header is there and not where the directory's position
        puts it, by the rule a read finds it by (:meth:`_shifted_local_header`); the
        positions of those entries.

        The walk over the local headers meets such a member at its stored offset. The
        entries are read again: nothing keeps those of a damaged directory, and only one
        that also moved gets here."""
        moved: list[int] = []
        base = self._end.base
        # The walk goes no further than the entries listed: the next one is damaged.
        entries = zip(range(len(offsets)), self._directory_walk(), strict=False)
        for index, entry in entries:
            at_listed = self._local_header_or_none(entry.header_offset)
            if at_listed is not None and at_listed.name == entry.name:
                continue
            stored = self._local_header_or_none(entry.header_offset - base)
            if stored is not None and _local_header_confirms(stored, entry):
                offsets[index] = entry.header_offset - base
                moved.append(index)
        return frozenset(moved)

    def _local_header_or_none(self, offset: int) -> LocalHeader | None:
        """The local header at ``offset``, or ``None`` when no whole one is there."""
        if not 0 <= offset < self._end.cd_start:
            return None
        try:
            return read_local_header(self._read_at, offset)
        except CorruptionError as exc:
            if from_source_callback(exc):
                raise
            return None

    def _holds_local_header(self, offset: int) -> bool:
        """Whether a local header's signature starts at ``offset``. Every local header
        comes before the directory, so an offset at or past it is not read: a source
        on disk cannot seek to every offset a directory entry can state."""
        return (
            0 <= offset < self._end.cd_start
            and self._read_at(offset, 4) == LOCAL_HEADER_SIGNATURE
        )

    def _drop_local_walk(self) -> None:
        """Free the walk over the local headers: the directory was walked whole, so
        no listing goes on past damage from it."""
        with self._past_damage_lock:
            self._local_walk = None

    def _member_past_damage(
        self, past: _PastDamage, index: int, offset: int
    ) -> ArchiveMember:
        """The member at ``offset`` past the damage, built from its local header as
        ``_iter_walked`` builds one."""
        position = past.positions[index - (len(past.offsets) - len(past.positions))]
        entry = local_entry_at(
            self._read_at,
            index,
            offset,
            damaged_signature=position in past.walked.damaged_signatures,
        )
        member = self._local_member(entry, index)
        if entry.deferred and index != past.cut:
            self._apply_descriptor(member, past.walked, position)
        return member

    def _error_past_damage(
        self, past: _PastDamage, damage: CorruptionError
    ) -> ArchiveyError:
        """What the listing raises after the members past the damage: the directory's
        damage, so the listing's error stays a ``CorruptionError`` and keeps the
        members listed. A limit the walk over the local headers met is raised
        instead, as at a directory entry past it. Any other error that stopped the
        walk is either about the member whose data it could not get past, whose read
        raises it (``_open_member``), or a local header it could not read (one whose
        name or extra field runs past the end), past which nothing more is listed."""
        if isinstance(past.walked.error, ResourceLimitError):
            return self._walked_error(past.walked, None)
        return damage

    def _iter_walked(
        self, walked: _WalkedMembers
    ) -> Iterator[ArchiveMember | list[ArchiveMember]]:
        """The members of a ZIP with no end record, from the local headers the walk at
        open found, then the error that ended the walk (``_list_walked_members``).

        Each member is built from its local header alone (``_local_member``), with a
        bit-3 member's CRC and sizes from its data descriptor; nothing the directory
        alone holds is guessed. A member whose data the walk could not get past is
        listed last, and its read raises the walk's error (``_open_member``).
        """
        cut = walked.cut
        cut_name: str | None = None
        found: _FoundMembers | None = None
        if self._salvage_mode.enabled and not isinstance(
            walked.error, ResourceLimitError
        ):
            found = self._found = self._search_past_walk(walked)

        def build(member_id: int, index: int, *, keep: bool = False) -> ArchiveMember:
            nonlocal cut_name
            entry = local_entry_at(
                self._read_at,
                index,
                walked.offsets[index],
                damaged_signature=index in walked.damaged_signatures,
            )
            member = self._local_member(entry, index)
            if index == cut:
                cut_name = member.name
            elif entry.deferred:
                self._apply_descriptor(member, walked, index)
            return member

        yield from self._in_data_order(walked.offsets, build, found)
        self._raise_salvage_stop(found)
        raise noting_search_limit(
            self._salvage_mode, self._walked_error(walked, cut_name)
        )

    def _search_past_walk(self, walked: _WalkedMembers) -> _FoundMembers:
        """Search the bytes the members of a ZIP with no end record, and the part of a
        directory after them, do not account for (``_search_unclaimed``)."""
        salvage = self._header_salvage(self._salvage_mode)
        claims = self._walked_claims(salvage, walked)
        members_end = walked.members_end
        size = salvage.size - self._origin
        record, stopped = step_over_directory(self._read_at, size, members_end)
        if record is not None:
            stopped = record[0] + EOCD_SIZE + len(record[2])
        claims.append((members_end, stopped))
        unreadable = set(walked.damaged_signatures)
        if walked.cut is not None:
            unreadable.add(walked.cut)
        return self._search_unclaimed(
            salvage, claims, walked.offsets, unreadable, damaged=True
        )

    def _walked_error(
        self, walked: _WalkedMembers, member_name: str | None, *, corrupt: bool = False
    ) -> ArchiveyError:
        """A fresh copy of the error that ended the walk, stamped: the listing raises
        it once per walk, and a cut member's read raises it too. ``corrupt`` makes a
        ``TruncatedError`` a ``CorruptionError``, for a source known not to be cut."""
        error = walked.error
        assert error is not None
        kind = type(error)
        if corrupt and isinstance(error, TruncatedError):
            kind = CorruptionError
        fresh = kind(raw_message_of(error))
        self._stamp_error_context(fresh, member_name)
        return fresh

    def _apply_descriptor(
        self, member: ArchiveMember, walked: _WalkedMembers, index: int
    ) -> None:
        """Give a bit-3 member the walk passed its descriptor's fields."""
        self._set_deferred_fields(
            member,
            walked.crcs[index],
            walked.compressed_sizes[index],
            walked.file_sizes[index],
        )

    @staticmethod
    def _set_deferred_fields(
        member: ArchiveMember, crc: int, compressed_size: int, file_size: int
    ) -> None:
        """Give a bit-3 member the CRC and sizes its data descriptor holds, which a
        read checks the data against, as the directory's would be."""
        loc = cast("_ZipLocator", member._raw)
        loc.crc = crc
        loc.compressed_size = compressed_size
        loc.file_size = file_size
        member.compressed_size = compressed_size
        member.size = file_size
        if member.type in _NO_DATA_TYPES and not file_size:
            member.compression = ()
        if _crc_is_digest(member.type, file_size, crc, loc.aes):
            member.hashes = _ZipHashes(crc)

    def _directory_walk(self, *, plain: bool = False) -> CentralDirectoryWalk:
        """A walk over the directory that reads the name of the local header an offset
        in the directory points at wherever a length or offset field may be wrong: a
        corrected offset, an entry no central header follows, and the first header a
        signature inside an entry's fields chains to. With ``plain``, it can build
        plain records' members (``CentralDirectoryWalk.members_and_entries``)."""
        read_at = self._read_at
        # The last header read, by offset: the walk asks for a header's name and then
        # for where its data starts, and the two share one read.
        last: list[tuple[int, tuple[bytes, int] | None]] = []

        def probe(offset: int) -> tuple[bytes, int] | None:
            if not last or last[0][0] != offset:
                last[:] = [(offset, local_header_at(read_at, offset))]
            return last[0][1]

        def name_at(offset: int) -> bytes | None:
            found = probe(offset)
            return None if found is None else found[0]

        def data_start_at(offset: int) -> int | None:
            found = probe(offset)
            return None if found is None else found[1]

        return CentralDirectoryWalk(
            read_at,
            self._end,
            local_name_at=name_at,
            local_data_start_at=data_start_at,
            stored_header_at=self._stored_header_at,
            plain=_plain_member if plain else None,
        )

    def _emit_walk_finding(self, finding: WalkFinding) -> None:
        """One disagreement between the end record and the central directory."""
        end = self._end
        archive_name = self._archive_name
        if isinstance(finding, HeaderNoEntryStartsAt):
            self._report_other_directory()
            return
        if isinstance(finding, DirectoryOffsetWrapped):
            self._diagnostics_collector.emit(
                code=DiagnosticCode.ARCHIVE_OFFSET_WRAPPED,
                message=(
                    f"ZIP end record stores the central directory's offset as "
                    f"{finding.stored}, but the directory is at {finding.corrected}: "
                    "the archive was written past 4 GiB without ZIP64, and its offsets "
                    "were corrected."
                ),
                context=OffsetWrapContext(
                    archive_name=archive_name,
                    format="zip",
                    record="central_directory",
                    stored_offset=finding.stored,
                    corrected_offset=finding.corrected,
                ),
                logger=logger,
            )
            return
        if isinstance(finding, EntryCountMismatch):
            record = "ZIP64 end of central directory" if finding.zip64 else "end record"
            message = (
                f"ZIP {record} declares {finding.declared} entries, but the central "
                f"directory holds {finding.read}."
            )
            context = ArchiveEofContext(
                archive_name=archive_name,
                format="zip",
                expected_marker="end_of_central_directory",
                expected_bytes=0,
                observed_bytes=self._at(end.eocd_offset),
                observed_kind="nonzero",
            )
        else:
            message = (
                f"ZIP archive comment is declared as {finding.declared} bytes, but the "
                f"file ends {finding.available} bytes after the end record; the "
                "comment is cut short."
            )
            context = ArchiveEofContext(
                archive_name=archive_name,
                format="zip",
                expected_marker="end_of_central_directory",
                expected_bytes=EOCD_SIZE + finding.declared,
                observed_bytes=EOCD_SIZE + finding.available,
                observed_kind="short",
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
            message=message,
            context=context,
            logger=logger,
        )

    def _emit_offset_wrapped(
        self, member: ArchiveMember, entry: CentralEntry, index: int
    ) -> None:
        """``ARCHIVE_OFFSET_WRAPPED`` for a member whose local header offset the walk
        corrected (``CentralDirectoryWalk``)."""
        # Both offsets as the directory counts them, without the stub's length.
        stored = entry.stored_offset
        corrected = stored + entry.offset_correction
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_OFFSET_WRAPPED,
            message=(
                f"ZIP member {quoted(member.name)} stores its local header offset as "
                f"{stored}, but the header is at {corrected}: the archive was written "
                "past 4 GiB without ZIP64, and the offset was corrected."
            ),
            context=OffsetWrapContext(
                archive_name=self._archive_name,
                format="zip",
                member_name=member.name,
                member_id=index,
                record="local_header",
                stored_offset=stored,
                corrected_offset=corrected,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _emit_size_wrapped(
        self, member: ArchiveMember, entry: CentralEntry, index: int
    ) -> None:
        """``MEMBER_SIZE_WRAPPED`` for a member of a macOS Archive Utility ZIP whose
        compressed size the walk measured, or whose size :func:`_wrapped_size` moved or
        left unknown."""
        stored_compressed = entry.compressed_size - entry.compressed_size_correction
        size = member.size
        stored = (
            f"ZIP member {quoted(member.name)} stores {stored_compressed} bytes "
            f"decoding to {entry.file_size}"
        )
        if size is None:
            # Nothing was found wrapped: the writer keeps only the low 32 bits, and
            # the compressed size allows a size past 4 GiB, whatever the archive's.
            message = (
                f"{stored}; macOS Archive Utility stores sizes modulo 2**32 and "
                f"{entry.compressed_size} bytes of deflate can decode to more than "
                "4 GiB, so the size is unknown until a read counts it."
            )
        else:
            message = (
                f"{stored}, but it holds {entry.compressed_size} bytes and decodes "
                f"to {size}: the archive was written past 4 GiB without ZIP64."
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_SIZE_WRAPPED,
            message=message,
            context=SizeWrapContext(
                archive_name=self._archive_name,
                format="zip",
                member_name=member.name,
                member_id=index,
                stored_compressed_size=stored_compressed,
                compressed_size=entry.compressed_size,
                stored_size=entry.file_size,
                size=size,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _set_bounds(
        self,
        offsets: array[int],
        *,
        count: int | None,
        bounds: _DataBounds | None = None,
    ) -> None:
        """Record the offsets a listing walk read, or the ``bounds`` past damage it
        gave, and what it says of the count.

        ``count`` is ``None`` for a walk that ended in damage or at ``max_members``: the
        count is then known to be unknowable. The index pass's early stop sets the same
        state directly (``_index_pass``).
        """
        with self._index_lock:
            if self._bounds is None:
                self._bounds = bounds or _DataBounds(
                    offsets, cd_start=self._end.cd_start
                )
            if not self._count_known:
                self._member_count = count
                self._count_known = True

    def _data_bounds(self) -> _DataBounds:
        """The overlap guard's bounds, walking the directory once more if needed.

        After a listing that ran to the end (or to damage, or to ``max_members``) the
        bounds are already known, and every member open comes after one: random access
        lists before it opens, and a streaming pass walks ahead (``_iter_with_data``).
        Otherwise, when ``member_count`` is asked for first, an **index pass** reads the
        directory ahead of the listing, which then takes what it read. It stops where
        the listing walk stops, at damage or at a limit, and keeps the offsets before
        that point (``_DataBounds``).
        """
        bounds = self._bounds
        if bounds is not None:
            return bounds
        with self._index_lock:
            if self._bounds is None:
                self._index_pass()
            assert self._bounds is not None
            return self._bounds

    def _index_pass(self) -> None:
        """Walk the directory for its offsets and count (``_data_bounds``), and keep
        what it read of a whole one, when ``_read_directory`` keeps it (``max_kept``
        there), for the listing that most often follows (``_take_kept_read``).

        Called under ``_index_lock``.
        """
        # A salvage listing takes entries, and this reader may never have one.
        plain = not self._salvage_mode.enabled
        read = _DirectoryRead(self._directory_walk(plain=plain), [], array("q"))
        walk, records, offsets = read
        try:
            # A limit it stops at is the listing's to raise, at the same entry.
            self._read_directory(read, max_kept=_MAX_KEPT_RECORDS if plain else 0)
        except CorruptionError:
            # The listing raises the damage itself, at the same entry, after the
            # members the local headers hold past it.
            self._bounds = self._past_damage(offsets).bounds
            self._count_known = True
            return
        except UnsupportedFeatureError:
            # So does this one.
            pass
        self._bounds = _DataBounds(offsets, cd_start=self._end.cd_start)
        # ``None`` for a walk stopped early: the bounds are then the entries' before the
        # stop, as after a listing that met it; the count is unknown.
        self._member_count = walk.entries_read
        if walk.entries_read is not None:
            self._drop_local_walk()
            if plain and len(records) == len(offsets):
                self._kept_read = read
        self._count_known = True

    def _known_member_count(self) -> int | None:
        """Entries a complete walk read; ``None`` when the walk fails or stops at
        ``max_members`` (DR-1: absence over a wrong value), and in salvage mode, whose
        listing may add members to the directory's."""
        if self._salvage_mode.enabled:
            return None
        if not self._count_known:
            self._data_bounds()
        # Under the lock: another thread's pass may have set the bounds and not yet the
        # count, and it sets both under the lock.
        with self._index_lock:
            return self._member_count

    def _sniff_unflagged_name(
        self, raw_name: bytes, cp437_decoded: str
    ) -> tuple[str, str | None]:
        """Decode an unflagged ZIP name: prefer valid UTF-8, else the caller's fallback
        encoding or the guess it asks for, else cp437, ZIP's own fallback.

        Returns ``(name, fallback_encoding)``: the codec the fallback used when the bytes
        are not valid UTF-8 (for the diagnostic), else ``None``. UTF-8 is
        self-validating, so a clean decode is strong evidence the bytes are UTF-8;
        legacy bytes that are coincidentally valid UTF-8 are the documented residual
        risk, and no fallback setting changes those names.
        """
        try:
            text = raw_name.decode("utf-8")
        except UnicodeDecodeError:
            return self._names.decode_path(raw_name) or (cp437_decoded, "cp437")
        self._names.note_utf8(raw_name, text)
        return text, None

    def _decode_unflagged_comment(self, raw: bytes) -> str:
        """Decode a comment with no UTF-8 flag, or one whose name's bytes refute the flag,
        the way an unflagged name is decoded, but never guessed.

        A comment is not a name, so no ``member_name_fallback_encoding`` is reported.
        As for a name, ASCII skips the sniff (UTF-8 and cp437 agree on it), and the
        cp437 decode runs only when it is the answer.
        """
        if raw.isascii():
            return raw.decode("ascii")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            known = self._names.decode_text(raw)
            return raw.decode("cp437") if known is None else known[0]

    def _decode_member_name(
        self, entry: CentralEntry, fields: Sequence[ExtraField] | None = None
    ) -> _DecodedName:
        """The entry's name as archivey reads it: the source of ``member.name`` and of
        the directory marker. It reports nothing, so the end-record findings can name
        an entry the listing already decoded. ``fields`` is ``entry.extra`` split, for
        a caller that has split it already."""
        raw_name = entry.name
        is_utf8_flagged = bool(entry.flags & _ZIP_MASK_UTF8)
        if raw_name.isascii():
            # The common case, decided without the steps below: ASCII reads the same
            # under every codec, so only a Unicode Path field can rename it.
            if not is_utf8_flagged and entry.extra:
                if fields is None:
                    fields = split_extra_fields(entry.extra)
                has_unicode_path = any(
                    field.tag == _ZIP_EXTRA_UNICODE_PATH for field in fields
                )
            else:
                has_unicode_path = False
            if not has_unicode_path:
                # Positional, in _DecodedName's order (pinned by a test). The pragma:
                # a NamedTuple is a tuple.
                # pyrefly: ignore[bad-specialization]
                return _new_tuple(
                    _DecodedName,
                    (raw_name.decode("ascii"), raw_name, None, None, None, None, False),
                )
        if is_utf8_flagged:
            try:
                decoded = raw_name.decode("utf-8")
            except UnicodeDecodeError:
                # The flag says UTF-8 and the bytes are not (a code-page name under a
                # wrong flag): decoded the way an unflagged name that is not UTF-8 is,
                # and reported (zip.md, "Name rules" 4). The Unicode Path field stays
                # unread, as for any flagged name.
                text, codec = self._names.decode_path(raw_name) or (
                    raw_name.decode("cp437"),
                    "cp437",
                )
                return _DecodedName(
                    text=text,
                    raw_name=raw_name,
                    alternate_raw_name=None,
                    fallback_encoding=codec,
                    declared_encoding="utf-8",
                    unicode_extra_fault=None,
                    unicode_path_used=False,
                )
        else:
            decoded = raw_name.decode("cp437")
        name_source = decoded
        # An unflagged name with an Info-ZIP Unicode Path extra field (0x7075) whose CRC
        # matches the stored bytes is named by the field, ahead of the sniff and of an
        # fallback encoding, as 7-Zip, Info-ZIP unzip and stdlib zipfile 3.12+ do. The
        # field's UTF-8 bytes become raw_name, so name stays raw_name decoded, and the
        # header's bytes are kept in extra. The field is authoritative, not a guess, so
        # no member_name_fallback_encoding diagnostic is emitted for a name taken from
        # it; the header's spelling stays visible as extra["alternate_raw_name"].
        # A malformed field is dropped with a MEMBER_HEADER_RECORD_SKIPPED diagnostic
        # and the name decoded as if it were absent (`_unicode_path_name`). Only the
        # central directory's field is read: the listing comes from there, and the
        # local header's name is only checked against the central one.
        alternate_raw_name: bytes | None = None
        unicode_name: bytes | None = None
        unicode_extra_fault: str | None = None
        if not is_utf8_flagged and entry.extra:
            if fields is None:
                fields = split_extra_fields(entry.extra)
            unicode_path = _unicode_path_name(fields, raw_name)
            unicode_name = unicode_path.name
            unicode_extra_fault = unicode_path.fault
            if unicode_name is not None:
                if self._names.guesses and not raw_name.isascii():
                    # Evidence for the other names, though the field decides this one.
                    self._sniff_unflagged_name(raw_name, decoded)
                name_source = unicode_name.decode("utf-8")
                if unicode_name != raw_name:
                    alternate_raw_name, raw_name = raw_name, unicode_name
        # Many tools write UTF-8 names without setting the UTF-8 flag (APPNOTE says cp437),
        # so cp437 would yield mojibake. With no authoritative signal (flag clear and no
        # Unicode Path field), prefer UTF-8 when the stored bytes are valid UTF-8, else
        # the caller's fallback encoding or cp437. A set flag over valid
        # UTF-8 is honored as-is (one the bytes refute returned above). ASCII bytes
        # decode identically under UTF-8 and cp437 — skip the sniff.
        fallback_encoding: str | None = None
        if not is_utf8_flagged and unicode_name is None and not raw_name.isascii():
            name_source, fallback_encoding = self._sniff_unflagged_name(
                raw_name, decoded
            )
        return _DecodedName(
            text=name_source,
            raw_name=raw_name,
            alternate_raw_name=alternate_raw_name,
            fallback_encoding=fallback_encoding,
            declared_encoding=None,
            unicode_extra_fault=unicode_extra_fault,
            unicode_path_used=unicode_name is not None,
        )

    def _to_member(
        self, entry: CentralEntry, index: int, slot: int | None = None
    ) -> ArchiveMember:
        """Build the member a central directory ``entry`` describes.

        ``index`` is the member's position in the listing, which becomes its id and
        names it in the reports below. ``slot`` is the entry's position in the
        directory, kept in ``_ZipLocator.index``; ``index`` when not given.
        The steps, in order:

        1. The type and name: the creator's host (``version_made_by``) decides how the
           attributes and a backslash in the name are read.
        2. The compression method; for WinZip AES (method 99) the real one inside it.
        3. The times, from the DOS stamp and any time extra fields.
        4. The CRC-32 digest, and the size, which an Archive Utility ZIP over 4 GiB
           stores modulo 2³².
        5. The member itself, with a :class:`_ZipLocator` for reading its data later.
        6. The fields the constructor call skips: the times, mode, owner ids and
           comment when the entry has them, the leftover extra fields, the
           encryption flag and the creator's host.
        7. The diagnostics for whatever quirk the entry showed.

        This runs once per member on the listing hot path, so the reports are made only
        for an entry with a quirk: one test, in step 7, guards ``_report_entry``.
        """
        # 1. Type and name.
        host = entry.version_made_by >> 8
        # Split once: the name, the times, the owner and the leftovers all read it.
        # This guard and the _zip_created / _zip_owner guards below skip the call for
        # the common empty case; each default matches the callee's own early return.
        fields = split_extra_fields(entry.extra) if entry.extra else ()
        decoded_name = self._decode_member_name(entry, fields)
        name_source = decoded_name.text
        raw_name = decoded_name.raw_name
        stored_as_directory = _stored_as_directory(name_source, host)
        (
            create_system,
            mode,
            member_type,
            reparse_fallback,
            special,
            directory_by_attribute,
        ) = _member_typing(
            host, entry.external_attr, stored_as_directory, entry.file_size == 0
        )
        is_reparse_point = reparse_fallback is not None
        # Convert "\\" to "/" only for DOS/Windows-origin entries (where it is a separator);
        # a Unix (or other) entry keeps a backslash as a literal filename character.
        backslash_is_separator = host in _BACKSLASH_SEPARATOR_HOSTS
        name = normalize_member_name(
            name_source, member_type, backslash_is_separator=backslash_is_separator
        )

        # 2. Compression method.
        method = entry.method
        aes_info = (
            parse_winzip_aes_extra(entry.extra)
            if method == _WINZIP_AES_METHOD
            else None
        )
        if aes_info is not None:
            # Method 99 is a wrapper; surface the underlying compression algorithm.
            algo = _ZIP_COMPRESSION_ALGOS.get(
                aes_info.actual_method, CompressionAlgorithm.UNKNOWN
            )
            compression: tuple[CompressionMethod, ...] = (CompressionMethod(algo=algo),)
        else:
            compression = _ZIP_COMPRESSION_TUPLES.get(method, _UNKNOWN_COMPRESSION)

        # 3. Times.
        modified, accessed, ntfs_ctime, ut_ctime, ts_issues, time_tags = (
            _zip_timestamps(entry, name, fields)
        )
        created, ctime = (
            _zip_created(create_system, ntfs_ctime, ut_ctime)
            if ntfs_ctime is not None or ut_ctime is not None
            else (None, None)
        )
        # 4. Digest and size.
        # Surface the central-directory CRC-32 as a stored digest (4 big-endian
        # bytes under HashAlgorithm.CRC32), so a dedupe pass can key on it
        # without decompressing. Only for
        # members with data: FILE and SYMLINK, and a directory whose header declares
        # some (``open()`` delivers it, so the read is digest-checked like a file's).
        # A directory's CRC field is 0 by convention, so a zero there over declared
        # data is no digest, not a failing one: the member gets no crc32. Whether that
        # leaves the read unchecked depends on the entry's other checks: a WinZip AES
        # member (method 99, AE-1 and AE-2 alike) carries an HMAC over its bytes, so
        # only an entry whose CRC was its only check reports ``DIGEST_UNVERIFIABLE``
        # below (design principle 1: say so instead of implying the bytes were checked;
        # DR-4: CorruptionError is for damage). AE-2 stores CRC 0 by design and relies
        # on the HMAC — never surface a fake crc32 for it.
        is_ae2 = aes_info is not None and aes_info.is_ae2
        crc = entry.crc
        # A central CRC-32 of 0 over a file is 0 for its data only once in 2**32;
        # the local header may hold the real value (``_local_crc_stands_in``).
        local_crc = (
            self._local_crc_for(entry)
            if crc == 0
            and entry.file_size > 0
            and not is_ae2
            and member_type in (MemberType.FILE, MemberType.SYMLINK)
            else None
        )
        if local_crc is not None:
            crc = local_crc
        directory_data = member_type is MemberType.DIRECTORY and entry.file_size > 0
        if member_type in _NO_DATA_TYPES and not entry.file_size:
            # No data, so no method describes any (member-model.md §Data fields);
            # ``extra["zip.compress_type"]`` keeps the stored method.
            compression = ()
        directory_zero_crc = directory_data and entry.crc == 0
        directory_without_anchor = directory_zero_crc and aes_info is None
        if _crc_is_digest(member_type, entry.file_size, entry.crc, aes_info):
            hashes: Mapping[HashAlgorithm, bytes] = _ZipHashes(crc)
        else:
            hashes = {}
        extra = MemberExtra({ZipExtra.COMPRESS_TYPE: method})
        if special is not None:
            # Whatever the type decided above, the key records what the mode said, so
            # a reparse point that settles or re-types to FILE keeps it (DR-25).
            extra[EXTRA_SPECIAL_FILE_TYPE] = special
        if decoded_name.alternate_raw_name is not None:
            extra[EXTRA_ALTERNATE_RAW_NAME] = decoded_name.alternate_raw_name
        if is_reparse_point:
            # From the attribute bit alone, so it is known while listing and stays true
            # even when the data turns out not to be a link buffer and the member is
            # re-typed. `is_junction` needs the tag inside that data, and is set later.
            extra[EXTRA_IS_REPARSE_POINT] = True
        if aes_info is not None:
            extra[ZipExtra.AES_VENDOR_VERSION] = aes_info.vendor_version
            extra[ZipExtra.AES_STRENGTH] = aes_info.strength
            extra[ZipExtra.AES_ACTUAL_METHOD] = aes_info.actual_method
        size: int | None = entry.file_size
        size_unknown: _UnknownSize | None = None
        size_wrapped = False
        if size_may_wrap(entry, zip64=self._end.zip64):
            size, size_unknown = _wrapped_size(entry)
            if size_unknown is not None and not hashes:
                # An unknown size is filled in only once a read's CRC-32 matches;
                # with none to check, the stored size stays.
                size, size_unknown = entry.file_size, None
            size_wrapped = size != entry.file_size or bool(
                entry.compressed_size_correction
            )
            if size_unknown is not None:
                extra[EXTRA_SIZE_MOD_2_32] = entry.file_size
        # 5. The member. Skip defaulted None/False kwargs: this runs once per member
        # on the listing hot path.
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw_name,
            size=size,
            compressed_size=entry.compressed_size,
            compression=compression,
            hashes=hashes,
            extra=extra,
            # What reading the data needs, so _open_member needs no name/id lookup
            # table; not the entry, whose extra field and comment would stay alive.
            # Positional, in field order (a keyword call costs about 0.3 µs more per
            # member); test_hot_path_constructors pins the order.
            _raw=_ZipLocator(
                index if slot is None else slot,  # index
                entry.header_offset,  # header_offset
                entry.compressed_size,  # compressed_size
                entry.file_size if size is None else size,  # file_size
                crc,  # crc
                entry.flags,  # flags
                method,  # method
                entry.dos_time,  # dos_time
                entry.name,  # name
                aes_info,  # aes
                # strong_encryption. The bit test repeats the callee's first line, to
                # skip the call for an unencrypted member; it must stay a necessary
                # condition there.
                bool(entry.flags & _ZIP_MASK_ENCRYPTED)
                and _uses_strong_encryption(entry.flags, entry.extra),
                reparse_fallback,  # reparse_fallback
                size_unknown,  # size_unknown
            ),
        )
        if size_unknown is not None:
            # A verified full read fills ``size`` in (``fill_size``): not final yet.
            member._size_unread = True
        # 6. The fields the constructor call skips: the times, mode, owner ids and
        # comment when the entry has them, the leftover extra fields, the encryption
        # flag and the creator's host.
        if modified is not None:
            member.modified = modified
        if accessed is not None:
            member.accessed = accessed
        if created is not None:
            member.created = created
        if ctime is not None:
            member.ctime = ctime
        if mode is not None:
            member.mode = mode
        owner = _zip_owner(fields) if fields else _NO_OWNER
        if owner.ids is not None:
            member.uid, member.gid = owner.ids
        unicode_comment = _NO_UNICODE_PATH
        if entry.comment:
            member.comment, unicode_comment = self._member_comment(
                entry, fields, decoded_name
            )
        if entry.extra:
            used_tags = list(time_tags)
            if owner.tag is not None:
                used_tags.append(owner.tag)
            if decoded_name.unicode_path_used:
                used_tags.append(_ZIP_EXTRA_UNICODE_PATH)
            if unicode_comment.name is not None:
                used_tags.append(_ZIP_EXTRA_UNICODE_COMMENT)
            unparsed = _unparsed_extra_fields(fields, used_tags)
            if unparsed is not None:
                extra[ZipExtra.EXTRA_FIELDS] = unparsed
        if _is_encrypted_entry(entry.flags, method):
            member.is_encrypted = True
        member.create_system = create_system
        # 7. Diagnostics, behind one test that a clean entry fails: every condition
        # ``_report_entry`` reports under has its term here. ``member_type`` is the type
        # before that settles a reparse point, which has a term of its own.
        if (
            decoded_name.fallback_encoding is not None
            or decoded_name.unicode_extra_fault is not None
            or unicode_comment.fault is not None
            or owner.fault is not None
            or name != name_source
            or is_reparse_point
            or entry.offset_correction
            or size_wrapped
            or directory_by_attribute
            or (entry.extra and _UNICODE_PATH_TAG in entry.extra)
            or entry.undeferred_offset >= 0
            or (
                member_type is MemberType.DIRECTORY
                and _zip_directory_stores_data(entry)
            )
            or special is not None
            or ts_issues
            or local_crc is not None
        ):
            self._report_entry(
                member,
                index,
                entry,
                fields,
                decoded_name,
                unicode_comment=unicode_comment,
                owner=owner,
                create_system=create_system,
                reparse_fallback=reparse_fallback,
                size_wrapped=size_wrapped,
                directory_by_attribute=directory_by_attribute,
                directory_without_anchor=directory_without_anchor,
                special=special,
                ts_issues=ts_issues,
                local_crc=local_crc,
            )
        return member

    def _report_entry(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
        decoded_name: _DecodedName,
        *,
        unicode_comment: _UnicodePath,
        owner: _ZipOwner,
        create_system: CreateSystem,
        reparse_fallback: MemberType | None,
        size_wrapped: bool,
        directory_by_attribute: bool,
        directory_without_anchor: bool,
        special: SpecialFileType | None,
        ts_issues: Sequence[TimestampIssue],
        local_crc: int | None,
    ) -> None:
        """Report each quirk of ``entry``, from which ``_to_member`` built ``member``,
        and settle a reparse point that holds no data.

        Called only for an entry with a quirk: a report added here needs its condition
        added to the test in ``_to_member``. The reports keep their order, which the
        walk's replay log shows. Each names the member by its position in the listing,
        because registration has not stamped ``_member_id`` yet and stamps that same
        position.
        """
        name_source = decoded_name.text
        if decoded_name.fallback_encoding is not None:
            self._report_name_fallback(member, index, decoded_name)
        self._report_dropped_extra_fields(
            member, index, decoded_name, unicode_comment, owner
        )
        if member.name != name_source:
            emit_member_name_normalized(
                self._diagnostics_collector,
                member=member,
                # The decoded name before normalization, from whichever source named
                # it; the cp437 text a sniff or the Unicode Path field replaced is not
                # a normalization.
                presented_name=name_source,
                archive_name=self._archive_name,
                member_id=index,
                # A directory reparse point is stored with the directory convention's
                # trailing "/" and is still a link, so normalization drops the slash.
                # Only this backend knows that, so only this backend says so.
                link_stored_as_directory=reparse_fallback is MemberType.DIRECTORY,
            )
        if reparse_fallback is not None:
            settle_empty_reparse_point(
                self._reports,
                member,
                reparse_fallback=reparse_fallback,
                member_id=index,
            )
        if entry.offset_correction:
            self._emit_offset_wrapped(member, entry, index)
        if size_wrapped:
            self._emit_size_wrapped(member, entry, index)
        if directory_by_attribute:
            self._report_directory_by_attribute(member, index, name_source)
        if entry.extra and _UNICODE_PATH_TAG in entry.extra:
            self._check_unicode_path(
                member, index, entry, fields, decoded_name.raw_name
            )
        if entry.undeferred_offset >= 0:
            self._check_undeferred_zip64(member, index, entry, fields)
        # ``member.type`` from here on: settling a reparse point may have changed it.
        if member.type is MemberType.DIRECTORY and _zip_directory_stores_data(entry):
            # APPNOTE 4.3.8 gives a directory no data; unzip, 7-Zip and bsdtar create
            # the directory and drop the bytes silently. Say so; a read delivers them.
            self._reports.directory_data_ignored(member, index)
            if directory_without_anchor:
                self._report_directory_data_unchecked(member, index, entry.file_size)
        if special is not None and member.type is MemberType.FILE:
            # The gate is kept in the shape the 7z reader needs, where a reparse point
            # with a special mode can settle or re-type to FILE. In ZIP the two
            # attribute families cannot coexist: the mode is read only from a Unix
            # creator and the reparse bit only from a DOS/Windows one, so a member
            # with `special` set is never a reparse point.
            self._reports.special_file_has_data(member, index)
        for issue in ts_issues:
            field = _zip_timestamp_field(create_system, issue.field)
            self._reports.timestamp_invalid(member, index, replace(issue, field=field))
        if local_crc is not None:
            self._emit_local_header_differs(
                member,
                index,
                field="crc32",
                local_crc32=local_crc,
                message=(
                    f"ZIP member {quoted(member.name)}: its central directory entry "
                    f"stores CRC-32 0 and its local header {local_crc:08x}; the data "
                    "is checked against the local header's value, as unzip checks it."
                ),
            )

    def _report_name_fallback(
        self, member: ArchiveMember, index: int, decoded_name: _DecodedName
    ) -> None:
        """Report a name decoded with a fallback encoding, and a set UTF-8 flag its
        bytes refute (``_report_entry``)."""
        codec = decoded_name.fallback_encoding
        assert codec is not None
        flagged = decoded_name.declared_encoding == "utf-8"
        self._reports.name_fallback_encoding(
            member,
            index,
            codec=codec,
            format_label="ZIP",
            why=(
                "has its UTF-8 flag set, but its bytes are not UTF-8"
                if flagged
                else "is not valid UTF-8 and has no UTF-8 flag"
            ),
        )
        if flagged:
            self._reports.name_encoding_mismatch(member, index, codec=codec)

    def _report_dropped_extra_fields(
        self,
        member: ArchiveMember,
        index: int,
        decoded_name: _DecodedName,
        unicode_comment: _UnicodePath,
        owner: _ZipOwner,
    ) -> None:
        """Report each malformed extra field the listing dropped: the Unicode Path,
        the Unicode Comment, the Unix owner (``_report_entry``)."""
        if decoded_name.unicode_extra_fault is not None:
            self._emit_extra_field_dropped(
                member,
                index,
                field="The Unicode Path extra field (0x7075)",
                record="unicode_path",
                tag=_ZIP_EXTRA_UNICODE_PATH,
                fault=decoded_name.unicode_extra_fault,
                outcome="the name was decoded from the header.",
            )
        if unicode_comment.fault is not None:
            self._emit_extra_field_dropped(
                member,
                index,
                field="The Unicode Comment extra field (0x6375)",
                record="unicode_comment",
                tag=_ZIP_EXTRA_UNICODE_COMMENT,
                fault=unicode_comment.fault,
                outcome="the comment was decoded from the header.",
            )
        if owner.fault is not None:
            owner_tag, owner_fault = owner.fault
            self._emit_extra_field_dropped(
                member,
                index,
                field=f"The Unix owner extra field (0x{owner_tag:04x})",
                record="unix_owner",
                tag=owner_tag,
                fault=owner_fault,
                outcome="the member has no owner ids.",
            )

    def _member_comment(
        self, entry: CentralEntry, fields: Sequence[ExtraField], name: _DecodedName
    ) -> tuple[str, _UnicodePath]:
        """Decode the non-empty comment of ``entry``, for ``_to_member``.

        Returns the text and what the Unicode Comment extra field said, whose
        ``fault`` the caller reports. ``name`` is the entry's decoded name: APPNOTE
        puts the member comment under the name's UTF-8 flag, so a flag the name's
        bytes refute is not trusted for the comment either.
        """
        comment = entry.comment
        if entry.flags & _ZIP_MASK_UTF8 and name.declared_encoding is None:
            return _decode_with_fallback(comment), _NO_UNICODE_PATH
        # A comment with bit 11 clear and an Info-ZIP Unicode Comment field (0x6375)
        # whose CRC matches the stored bytes takes the field's text, ahead of the
        # sniff and of the fallback, as 7-Zip does. The rule is the Unicode Path field's
        # for a name: the field is read only when bit 11 is clear, so a flag the name
        # refutes leaves both fields unread, as 7-Zip 23.01 does.
        unicode_comment = _NO_UNICODE_PATH
        if entry.extra and not entry.flags & _ZIP_MASK_UTF8:
            unicode_comment = _unicode_comment_text(fields, comment)
        text = (
            unicode_comment.name.decode("utf-8")
            if unicode_comment.name is not None
            else self._decode_unflagged_comment(comment)
        )
        return text, unicode_comment

    def _emit_extra_field_dropped(
        self,
        member: ArchiveMember,
        index: int,
        *,
        field: str,
        record: str,
        tag: int,
        fault: str,
        outcome: str,
    ) -> None:
        """Report a malformed extra field that ``_to_member`` dropped.

        ``field`` names it at the start of the message, ``outcome`` says what the
        member got instead, and ``record`` and ``tag`` identify it in the context.
        """
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
            message=(
                f"{field} of ZIP member {quoted(member.name)} is malformed and was "
                f"dropped ({fault}); {outcome}"
            ),
            context=MemberHeaderRecordContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                record=record,
                record_id=tag,
                reason=fault,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _report_directory_by_attribute(
        self, member: ArchiveMember, index: int, stored_name: str
    ) -> None:
        """Report a directory known by its attributes alone, whose stored name has no
        final "/": other tools disagree on what it is."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_READERS_DISAGREE,
            message=(
                f"ZIP entry {quoted(stored_name)} is a directory by its "
                "attributes but its name has no final '/': it is listed as the "
                f"directory {quoted(member.name)}, as 7-Zip and bsdtar extract "
                "it; unzip and zipfile go by the name and write a file."
            ),
            context=ReaderDisagreementContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                shape="directory_attribute_without_slash",
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _check_unicode_path(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
        raw_name: bytes,
    ) -> None:
        """Report a Unicode Path extra field that makes readers name the entry
        differently (``_rival_unicode_path``); ``raw_name`` is the name used. In
        ``ARCHIVE_INTEGRITY_CODES``: ``STRICT`` refuses it."""
        rival = _rival_unicode_path(fields, entry.name, raw_name)
        if rival is None:
            return
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
            message=(
                f"ZIP central directory entry {quoted(member.name)} has a Unicode "
                "Path extra field in a shape no known writer stores; another reader "
                f"may name the entry {quoted(_stored_text(rival))}."
            ),
            context=HeaderAmbiguityContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                ambiguity="unicode_path",
                field="name",
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _check_undeferred_zip64(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
    ) -> None:
        """Report a ZIP64 extra field whose values differ from the entry's, when no
        field of the entry defers to it (``CentralEntry.undeferred_offset``). The
        entry's values are used, as APPNOTE, stdlib and unzip read them; a reader that
        takes the field anyway lists another size or reads other bytes. In
        ``ARCHIVE_INTEGRITY_CODES``: ``STRICT`` refuses it. The first ZIP64 field is
        the one such a reader takes."""
        for field in fields:
            if field.tag == _ZIP_EXTRA_ZIP64:
                # Stored values throughout: the walk may have corrected the offset
                # and, for macOS Archive Utility, the compressed size. That writer's
                # blob is its UX field alone (written_by_archive_utility), so the
                # size correction cannot meet a ZIP64 field today; taking it off
                # keeps the comparison on stored values regardless.
                unused = unused_zip64_values(
                    field.data,
                    file_size=entry.file_size,
                    compressed_size=(
                        entry.compressed_size - entry.compressed_size_correction
                    ),
                    header_offset=entry.undeferred_offset,
                )
                break
        else:
            return
        if not unused:
            return
        values = "; ".join(
            f"{name} {value} where the entry stores {stored}"
            for name, stored, value in unused
        )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
            message=(
                f"ZIP central directory entry {quoted(member.name)} has a ZIP64 "
                f"extra field that gives {values}. No field of the entry defers to "
                "the ZIP64 field, so the entry's values are used, as unzip and "
                "zipfile read them; a reader that takes the ZIP64 field anyway "
                "lists another size or reads other bytes."
            ),
            context=HeaderAmbiguityContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                ambiguity="zip64_unused",
                field=unused[0][0],
                more_fields=len(unused) - 1,
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _report_directory_data_unchecked(
        self, member: ArchiveMember, index: int, size: int
    ) -> None:
        """Report a directory with data and a CRC-32 field of 0, the usual value for a
        directory: no digest checks the bytes a read delivers."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.DIGEST_UNVERIFIABLE,
            message=(
                f"Directory {quoted(member.name)} declares {size} "
                "bytes of data but its CRC-32 field is 0, a directory's "
                "conventional value; the bytes a read delivers are not "
                "checked against any digest."
            ),
            context=DigestContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                algorithm="crc32",
                reason="no_integrity_anchor",
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _local_crc_for(self, entry: CentralEntry) -> int | None:
        """The CRC-32 the local header of ``entry`` holds, when it replaces the
        directory's 0 (``_local_crc_stands_in``); else ``None``.

        Read only for a file or link, not WinZip AE-2, whose central CRC-32 is 0 over
        some data, so a listing reads no local header for any other entry. A local
        header that cannot be read gives ``None``: reading the member reports it
        (``_checked_local_header``).
        """
        if not 0 <= entry.header_offset < self._end.cd_start:
            return None
        try:
            header = read_local_header(self._read_at, entry.header_offset)
        except ArchiveyError:
            return None
        if not _local_crc_stands_in(entry, header.flags, header.crc):
            return None
        return header.crc

    def _emit_local_header_differs(
        self,
        member: ArchiveMember,
        member_id: int | None,
        *,
        field: Literal["name", "method", "crc32", "offset", "size"],
        message: str,
        member_name: str | None = None,
        local_name: bytes | None = None,
        local_crc32: int | None = None,
        local_method: int | None = None,
        central_method: int | None = None,
        local_offset: int | None = None,
        central_offset: int | None = None,
    ) -> None:
        """Report that the local header of ``member`` disagrees with its central
        directory entry on ``field``; the ``local_*`` and ``central_*`` values that
        apply to ``field`` go into the context. ``member_name`` is the name the
        listing shows, when it is not ``member``'s own."""
        self._diagnostics_collector.emit(
            code=_LOCAL_HEADER_CODES[field],
            message=message,
            context=LocalHeaderContext(
                archive_name=self._archive_name,
                member_name=member.name if member_name is None else member_name,
                member_id=member_id,
                field=field,
                local_raw_name_base64=raw_name_to_base64(local_name),
                local_crc32=local_crc32,
                local_method=local_method,
                central_method=central_method,
                local_offset=local_offset,
                central_offset=central_offset,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _first_local_report(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        field: Literal["name", "method", "offset", "size"],
    ) -> bool:
        """Whether to report that the local header of ``member`` differs on ``field``,
        and mark it reported: call once, right before the report.

        On the member's first open only, so a password ladder that reads the header once
        per candidate counts it once; a policy that raises on the code raises on every
        open.

        Only for a file or a link: extraction never reads a directory's data, so it
        never reaches a directory's local header.
        """
        if member.type not in (MemberType.FILE, MemberType.SYMLINK):
            return False
        with self._lock:
            first = (loc.index, field) not in self._local_reported
            self._local_reported.add((loc.index, field))
        return first or (
            _LOCAL_HEADER_CODES[field] in self._diagnostics_collector.policy.raise_on
        )

    def _report_local_name(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        local_name: bytes,
    ) -> None:
        """Report that the local header of ``member`` names it ``local_name``.

        Read anyway, by the directory's name: archivey takes every field from the
        directory, so the local copy decides nothing. Reported as
        :meth:`_first_local_report` says.
        """
        if not self._first_local_report(loc, member, "name"):
            return
        message = (
            f"ZIP member {quoted(member.name)}: its local header stores the name "
            f"{quoted(_stored_text(local_name))}; the central directory's name "
            "is used, as unzip and 7-Zip use it."
        )
        self._emit_local_header_differs(
            member,
            member._member_id,
            field="name",
            local_name=local_name,
            message=message,
        )

    def _report_local_method(
        self, loc: _ZipLocator, member: ArchiveMember, local_method: int
    ) -> None:
        """Report that the local header of ``member`` names ``local_method``, which the
        member is decoded by (:meth:`_with_local_method`), as
        :meth:`_first_local_report` says.
        """
        if not self._first_local_report(loc, member, "method"):
            return
        self._emit_local_header_differs(
            member,
            member._member_id,
            field="method",
            local_method=local_method,
            central_method=loc.method,
            message=(
                f"ZIP member {quoted(member.name)}: its local header names compression "
                f"method {local_method} and its central directory entry method "
                f"{loc.method}; the local header's method is used."
            ),
        )

    def _report_local_sizes(
        self, loc: _ZipLocator, member: ArchiveMember, sizes: tuple[int, int]
    ) -> None:
        """Report that the local header of ``member`` gives other ``sizes`` than the
        directory (``_local_sizes_differ``), whose sizes the read uses, as
        :meth:`_first_local_report` says.
        """
        if not self._first_local_report(loc, member, "size"):
            return
        self._emit_local_header_differs(
            member,
            member._member_id,
            field="size",
            message=(
                f"ZIP member {quoted(member.name)}: its local header gives {sizes[0]} "
                f"bytes stored and {sizes[1]} bytes of data, and its central directory "
                f"entry {loc.compressed_size} and {loc.file_size}; the central "
                "directory's sizes are used, as 7-Zip uses them."
            ),
        )

    def _report_local_offset(
        self, loc: _ZipLocator, member: ArchiveMember, local_offset: int
    ) -> None:
        """Report that ``member``'s local header is at its stored offset
        ``local_offset``, not where the directory's position puts it
        (:meth:`_shifted_local_header`), as :meth:`_first_local_report` says.
        """
        if not self._first_local_report(loc, member, "offset"):
            return
        shift = loc.header_offset - local_offset
        change = (
            f"{-shift} bytes are missing" if shift < 0 else f"{shift} bytes were added"
        )
        self._emit_local_header_differs(
            member,
            member._member_id,
            field="offset",
            local_offset=self._at(local_offset),
            central_offset=self._at(loc.header_offset),
            message=(
                f"ZIP member {quoted(member.name)}: its local header is at offset "
                f"{self._at(local_offset)}, as stored, not at "
                f"{self._at(loc.header_offset)}, where the "
                f"central directory's position puts it: {change} between this member "
                "and the directory. The member is read from its stored offset."
            ),
        )

    def _local_member(self, entry: LocalEntry, index: int) -> ArchiveMember:
        """The member as its local header describes it, for one no directory entry lists.

        No field the directory alone holds is guessed: ``mode``, ``create_system`` and
        ``comment`` are ``None``, and the type is ``FILE`` or ``DIRECTORY`` from the
        name.

        ``uid`` and ``gid`` are ``None`` too, although the local header has its own
        extra field and Info-ZIP writers put the owner there: a listing takes the owner
        from the directory alone.

        A backslash is a literal character, as the host that would say otherwise is not
        known, except at the end of the name, which makes the member a ``DIRECTORY``: a
        DOS or Windows writer marks its folders that way. Nothing is reported about the
        member's fields; the listing raises after the members.
        """
        header = entry.header
        central = _central_from_local(entry)
        fields = split_extra_fields(central.extra)
        decoded_name = self._decode_member_name(central, fields)
        stored_as_directory = decoded_name.text.endswith(("/", "\\"))
        member_type = MemberType.DIRECTORY if stored_as_directory else MemberType.FILE
        name = normalize_member_name(
            decoded_name.text, member_type, backslash_is_separator=False
        )
        method = header.method
        aes_info = (
            parse_winzip_aes_extra(header.extra)
            if method == _WINZIP_AES_METHOD
            else None
        )
        if aes_info is not None:
            algo = _ZIP_COMPRESSION_ALGOS.get(
                aes_info.actual_method, CompressionAlgorithm.UNKNOWN
            )
            compression: tuple[CompressionMethod, ...] = (CompressionMethod(algo=algo),)
        else:
            compression = _ZIP_COMPRESSION_TUPLES.get(method, _UNKNOWN_COMPRESSION)
        modified, accessed, ntfs_ctime, ut_ctime, _issues, _tags = _zip_timestamps(
            central, name, fields
        )
        created, ctime = _zip_created(CreateSystem.UNKNOWN, ntfs_ctime, ut_ctime)
        deferred = entry.deferred
        if member_type in _NO_DATA_TYPES and not deferred and not header.file_size:
            # As in ``_to_member``: a directory with no data lists no method. A local
            # header holds no attributes, so no device is typed here. A bit-3 directory
            # is settled when its descriptor gives the size (``_set_deferred_fields``).
            compression = ()
        hashes = (
            _ZipHashes(header.crc)
            if not deferred
            and _crc_is_digest(member_type, header.file_size, header.crc, aes_info)
            else {}
        )
        return ArchiveMember(
            type=member_type,
            name=name,
            raw_name=decoded_name.raw_name,
            name_encoding=decoded_name.fallback_encoding,
            size=None if deferred else header.file_size,
            compressed_size=None if deferred else header.compressed_size,
            compression=compression,
            hashes=hashes,
            extra=MemberExtra({ZipExtra.COMPRESS_TYPE: method}),
            modified=modified,
            accessed=accessed,
            created=created,
            ctime=ctime,
            is_encrypted=_is_encrypted_entry(header.flags, method),
            _raw=_ZipLocator(
                index=index,
                header_offset=entry.offset,
                compressed_size=header.compressed_size,
                file_size=header.file_size,
                crc=header.crc,
                flags=header.flags,
                method=method,
                dos_time=header.dos_time,
                name=header.name,
                aes=aes_info,
                strong_encryption=_uses_strong_encryption(header.flags, header.extra),
                reparse_fallback=None,
            ),
        )

    def _read_zipcrypto_header(
        self, raw: BinaryIO, loc: _ZipLocator, member_name: str
    ) -> bytes:
        """Read the 12-byte ZipCrypto header from the start of ``raw``, the payload.

        A declared size too small for the header is an impossible header,
        ``CorruptionError``, as for WinZip AES. The STORED confirm pass is gated above
        this size, so only the decrypt stage reaches that check. A payload the file cuts short is
        ``TruncatedError`` on every password path. ``raw`` is left open, positioned at
        the ciphertext body.
        """
        if loc.compressed_size < ZIPCRYPTO_HEADER_LEN:
            impossible = CorruptionError(
                "ZipCrypto member too short for its encryption header "
                f"({loc.compressed_size} < {ZIPCRYPTO_HEADER_LEN})",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
            self._stamp_error_context(impossible, member_name)
            raise impossible
        try:
            header = read_exact(raw, ZIPCRYPTO_HEADER_LEN)
        except _ZIP_MEMBER_READ_ERRORS as exc:
            self._reraise_member_error(exc, member_name)
        if len(header) != ZIPCRYPTO_HEADER_LEN:
            truncated = TruncatedError(
                "Truncated ZipCrypto header",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
            self._stamp_error_context(truncated, member_name)
            raise truncated
        return header

    def _local_data_region(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> tuple[int, int]:
        """Return ``(data_start, compressed_size)`` for ``loc`` from its local header
        (:meth:`_checked_local_header`), unless the open has read it already."""
        length = max(0, loc.compressed_size)
        if loc.data_start is not None:
            return loc.data_start, length
        return self._checked_local_header(loc, member).data_start, length

    def _checked_local_header(
        self, loc: _ZipLocator, member: ArchiveMember, *, header_only: bool = False
    ) -> LocalHeader:
        """The local header of ``loc``, once the checks below let it through.

        The parser reads the fixed 30-byte header plus the local name and extra (the
        central extra can differ) and refuses a bad signature, a cut header and an
        offset past ``MAX_DATA_OFFSET``. This refuses a payload that runs into the
        next local header or the directory: the overlap guard. Then, on a payload
        the guard lets through, a local name whose bytes differ from the central
        directory's is reported (``_report_local_name``), and the member reads by
        the directory's name.

        When the header there is refused or names another member, and the directory
        does not sit at its stored offset, the header is looked for once more at the
        member's stored offset (:meth:`_shifted_local_header`): bytes lost or added
        between the members and the directory move the directory, and every offset
        with it, but the members before the damage stay where they were written. Past
        a damaged directory the listing settled which of the two places holds it
        (``_DataBounds.moved``). ``header_only`` says that the data is not read next.
        """
        found = self._found
        if found is not None and loc.index >= found.first_index:
            return self._found_local_header(found, loc)
        moved = self._data_bounds().moved
        if moved is not None and loc.index in moved:
            shifted = self._shifted_local_header(loc, member)
            if shifted is None:
                raise _overlap_error(loc)
            return shifted
        try:
            header = self._listed_local_header(loc, header_only=header_only)
        except CorruptionError:
            shifted = self._shifted_local_header(loc, member) if moved is None else None
            if shifted is None:
                raise
            return shifted
        if header.name != loc.name:
            shifted = self._shifted_local_header(loc, member) if moved is None else None
            if shifted is not None:
                return shifted
            self._report_local_name(loc, member, header.name)
        elif _UNICODE_PATH_TAG in header.extra:
            local = _unicode_path_name(split_extra_fields(header.extra), header.name)
            central_name = member.raw_name
            if (
                local.name is not None
                and not header.flags & _ZIP_MASK_UTF8
                and central_name is not None
                and _local_field_renames(header.name, local.name, central_name)
            ):
                self._report_local_name(loc, member, local.name)
        sizes = _local_sizes_differ(header, loc)
        if sizes is not None:
            self._report_local_sizes(loc, member, sizes)
        return header

    def _found_local_header(
        self, found: _FoundMembers, loc: _ZipLocator
    ) -> LocalHeader:
        """The local header of a member salvage found, through an overlap guard of its
        own: its data ends by the next header listed, or the bytes a listed member
        accounts for (``FoundHeader.bound``)."""
        bound = found.headers[loc.index - found.first_index].bound
        header = read_local_header(self._read_at, loc.header_offset)
        if bound is not None and header.data_start + loc.compressed_size > bound:
            raise CorruptionError(
                f"Overlapped entries: {quoted(_stored_text(loc.name))} runs into the "
                f"next member, at offset {self._at(bound)}"
            )
        return header

    def _refuse_offset_outside(self, loc: _ZipLocator, bounds: _DataBounds) -> None:
        """Refuse a local header that the directory puts where no member's can be."""
        if loc.header_offset < 0:
            raise CorruptionError(self._front_cut_message(loc.header_offset))
        if loc.header_offset >= bounds.last_end(loc.index):
            # A directory entry's local header comes before the directory, as
            # ``_holds_local_header`` says; one the walk added past damage comes before
            # where the walk saw the members end (``_DataBounds.last_end``). Not sought,
            # since a source on disk cannot seek to every offset a directory entry can
            # state. For a ZIP with no end record the directory starts where the walk
            # stopped, at the cut member, whose read ``_open_member`` has already
            # refused with the walk's error.
            raise CorruptionError(
                f"Absurd local-header offset: {self._at(loc.header_offset)}"
            )

    def _listed_local_header(
        self, loc: _ZipLocator, *, header_only: bool = False
    ) -> LocalHeader:
        """The local header where the directory puts ``loc``'s, through the overlap
        guard (:meth:`_checked_local_header`)."""
        bounds = self._data_bounds()
        self._refuse_offset_outside(loc, bounds)
        end = bounds.end_for(loc)
        if not header_only:
            # Header, data and data descriptor, up to the next local header or the
            # directory: one request on a remote source.
            self._hint(loc.header_offset, end)
        try:
            header = read_local_header(self._read_at, loc.header_offset)
        except TruncatedError as exc:
            if isinstance(exc.__cause__, EOFError):
                raise  # the caller's source ended early (``raise_if_source_ended_early``)
            # The directory after every local header is in the file, so a local header
            # the file cuts short sits at a wrong offset: damage, not a cut archive.
            raise CorruptionError(raw_message_of(exc)) from exc
        # stdlib ZipFile.open's guard, with archivey's own bounds: a member whose
        # compressed payload extends past the next entry's start is a zip bomb. It
        # comes before the name check: a second directory entry over an earlier
        # entry's local header almost always names another member, and the overlap
        # refusal must not report that the read goes ahead by the directory's name.
        length = max(0, loc.compressed_size)
        if header.data_start + length > end:
            raise _overlap_error(loc)
        return header

    def _shifted_local_header(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> LocalHeader | None:
        """``loc``'s local header at its stored offset, before ``EndRecord.base``, when
        one with the member's name, method, CRC-32 and sizes is there; ``None``
        otherwise.

        ``base`` is where the directory sits less where the end record says it does.
        It is the length of a self-extractor stub, and of a front cut, and then every
        member is shifted by it. Bytes lost from the middle of an archive (or added
        to it) shift the directory and the members after the damage, but not the
        ones before it, which sit at their stored offsets. Info-ZIP's unzip makes the
        same second try (``extra_bytes`` set to 0); 7-Zip walks the local headers. The
        stored offset is the one other place the format names, so this is no search:
        one header is read, and kept only when it agrees with the directory, with
        the CRC-32 still checked on the read. A member of bit 3 stores no CRC-32 or
        sizes in its local header, so its name and method confirm it.

        The overlap guard counts the same way: the data ends before the next stored
        offset above this one, or the directory. A corrected member then never
        shares a byte with another corrected member, and a byte is read by at most
        two members, one at its listed offset and one at its stored offset.

        The correction is reported once per member (``MEMBER_LOCAL_HEADER_DIFFERS``,
        which ``STRICT`` refuses: the archive has lost or gained bytes).
        """
        base = self._end.base
        if base == 0:
            return None
        listed = loc.header_offset
        stored = listed - base
        if not 0 <= stored < self._end.cd_start:
            return None
        try:
            header = read_local_header(self._read_at, stored)
        except (CorruptionError, TruncatedError):
            return None
        if not _local_header_confirms(header, loc):
            return None
        bound = _shifted_bound(
            self._data_bounds(), loc.header_offset, loc.index, self._end
        )
        if header.data_start + max(0, loc.compressed_size) > bound:
            return None
        self._report_local_offset(loc, member, stored)
        return header

    def _with_local_method(
        self, loc: _ZipLocator, member: ArchiveMember, *, header_only: bool = False
    ) -> _ZipLocator:
        """``loc`` with the compression method its local header names, and the data
        start it gives, so the open reads that header once.

        The local header sits next to the data, so its method decides; the CRC-32 still
        checks the bytes. A method that differs from the directory's is
        reported (``MEMBER_LOCAL_HEADER_DIFFERS``, which ``STRICT`` refuses: a tool that
        trusts the directory decodes other bytes or fails). Headers that disagree on
        the encryption are refused (:func:`encryption_differences`).

        The local header is read and checked here, ahead of the codec and password
        refusals in the open, on purpose: the check holds the overlap guard against a
        zip bomb, so a member whose header fails it raises that ``CorruptionError``
        even when its method is unsupported or no password was given.
        """
        try:
            header = self._checked_local_header(loc, member, header_only=header_only)
        except _LOCAL_HEADER_ERRORS as exc:
            self._reraise_member_error(exc, member.name)
        local_method = header.method
        differ = encryption_differences(
            header.flags,
            local_method,
            # Compared only when both sides are AES (method 99).
            parse_winzip_aes_extra(header.extra)
            if local_method == _WINZIP_AES_METHOD
            else None,
            loc.flags,
            loc.method,
            loc.aes,
        )
        if differ:
            raise CorruptionError(
                f"ZIP member {quoted(member.name)}: its local header and its "
                "central directory entry disagree on its encryption "
                f"({', '.join(differ)}{local_first(differ)}), so the two headers "
                "describe different data",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        if local_method == loc.method:
            return copy_with(loc, data_start=header.data_start)
        self._report_local_method(loc, member, local_method)
        return copy_with(loc, method=local_method, data_start=header.data_start)

    def _front_cut_message(self, header_offset: int) -> str:
        """The refusal for a local header the directory puts before byte 0.

        Every offset is a stored value, never negative, plus ``EndRecord.base``, so
        ``-base`` is at least every member's own shortfall and is the size of a front
        cut when the directory's own offset field is sound. A directory offset or size
        field that is too large gives the same shape with nothing missing, which is why
        the message says "seems". Behind a stub the distances count back from the
        archive's first byte, not the file's, and the message says so.
        """
        missing = max(-self._end.base, -header_offset)
        start = "the start of the archive" if self._origin else "the start of the file"
        detail = (
            ""
            if missing == -header_offset
            else f"; this member's local header would start {-header_offset} bytes "
            f"before {start}"
        )
        return (
            f"The archive seems to be missing at least its first {missing} bytes: "
            f"its central directory puts local headers before {start}"
            f"{detail}"
        )

    def _check_open(self) -> None:
        if self._fp is None:
            raise _closed_archive_error()

    def _raw_member_stream(self, loc: _ZipLocator, member: ArchiveMember) -> BinaryIO:
        """Locked :class:`SharedView` over the member's raw compressed payload."""
        return self._payload_view(*self._local_data_region(loc, member))

    def _payload_view(self, start: int, length: int) -> BinaryIO:
        fp = self._fp
        if fp is None:
            raise _closed_archive_error()
        return SharedView(
            fp,
            start=start,
            length=length,
            lock=self._lock,
            check_open=self._check_open,
        )

    def _zip_lzma_params(self, raw: BinaryIO, *, keyed: bool) -> CodecParams:
        """Peel the ZIP method-14 LZMA header and return RAW LZMA1 :class:`CodecParams`.

        ``keyed`` marks a header a ZipCrypto key decrypted (see
        :attr:`_ZipCipher.keyed_settings`): an lc/lp liblzma cannot decode may then be
        a wrong key's garbage, so it stays a ``CorruptionError`` the password ladder
        counts as a failed candidate.
        """
        # version (2) + properties size (2) + properties
        header = read_exact(raw, 4)
        if len(header) != 4:
            raise TruncatedError(
                "Truncated ZIP LZMA header",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        props_size = struct.unpack_from("<H", header, 2)[0]
        if props_size > 256:
            raise CorruptionError(
                f"Absurd ZIP LZMA properties size: {props_size}",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        props = read_exact(raw, props_size)
        if len(props) != props_size:
            raise TruncatedError(
                "Truncated ZIP LZMA properties",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        try:
            lzma_filter = decode_lzma_filter_properties(
                lzma.FILTER_LZMA1, props, what="ZIP LZMA member"
            )
        except UnsupportedFeatureError as exc:
            # 7-Zip writes and reads lc + lp over 4 (``-mm=LZMA:lc=8``); liblzma
            # cannot decode it, so the archive is valid and unreadable here. When
            # keyed, every ZipCrypto open path re-raises this CorruptionError as the
            # password-or-damage EncryptionError, so its "not supported" wording is
            # only ever read as that error's ``__cause__``.
            error_type = CorruptionError if keyed else UnsupportedFeatureError
            raise error_type(
                raw_message_of(exc),
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            ) from exc
        return CodecParams(filters=[lzma_filter])

    def _zip_ppmd_params(self, raw: BinaryIO, *, keyed: bool) -> CodecParams:
        """Peel the ZIP method-98 2-byte PPMd8 header into :class:`CodecParams`.

        ``keyed`` as in :meth:`_zip_lzma_params`: under ZipCrypto an unsupported
        restore method may be a wrong key's garbage, so it reads as corruption.
        """
        header = read_exact(raw, 2)
        if len(header) != 2:
            raise TruncatedError(
                "Truncated ZIP PPMd header",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        word = struct.unpack("<H", header)[0]
        order = (word & 0xF) + 1
        mem_mb = ((word >> 4) & 0xFF) + 1
        restore = (word >> 12) & 0xF
        if order < 2 or order > 64 or mem_mb < 1:
            raise CorruptionError(
                f"Invalid ZIP PPMd header parameters: order={order} mem_mb={mem_mb}",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        # PPMd8 restore methods: 0 restart, 1 cut off, 2 freeze. 7-Zip builds without
        # freeze and reports it as an unsupported method; anything above 2 is its
        # data error. pyppmd must not be handed these either: it is built without
        # PPMD8_FREEZE_SUPPORT yet accepts any value silently, so a 2 (or a 3 to 15)
        # passed on decodes to wrong bytes once a large member fills the model,
        # rather than failing.
        if restore > _ZIP_PPMD_RESTORE_UNSUPPORTED or (
            restore == _ZIP_PPMD_RESTORE_UNSUPPORTED and keyed
        ):
            raise CorruptionError(
                f"Invalid ZIP PPMd header parameters: restore method {restore}",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        if restore == _ZIP_PPMD_RESTORE_UNSUPPORTED:
            raise UnsupportedFeatureError(
                f"ZIP PPMd restore method {restore} is not supported",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        return CodecParams(
            ppmd_order=order,
            ppmd_mem_size=mem_mb * 1024 * 1024,
            ppmd_restore_method=restore,
        )

    def _member_codec(
        self, method: int, member_name: str, *, suffix: str = ""
    ) -> Codec:
        codec = _ZIP_METHOD_CODECS.get(method)
        if codec is None:
            raise UnsupportedFeatureError(
                f"Unsupported ZIP compression method {method}{suffix}"
                "; a damaged header reads the same way",
                archive_name=self._archive_name,
                member_name=member_name,
                source_format=ArchiveFormat.ZIP,
            )
        return codec

    def _decode_body(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        body: BinaryIO,
        *,
        method: int,
        codec: Codec,
        sequential_body: bool = False,
        keyed_settings: bool = False,
    ) -> ArchiveStreamImpl:
        """Decode a member body through the shared codec layer.

        ``body`` is the member's data as the codec sees it: the raw payload of an
        unencrypted member, or the plaintext out of a decrypt stage. Every encrypted
        member decodes here; an unencrypted one decodes in :meth:`_open_codec_member`,
        with the same config. Failures raise as ``ArchiveyError``.

        ``sequential_body`` marks a body that seeks only by re-reading from its start
        (the ZipCrypto stage). ``AUTO`` accelerators then stay off: they read their
        input at scattered offsets, and every step back would decrypt the member again.
        ``keyed_settings`` marks codec settings a ZipCrypto key decrypted
        (:attr:`_ZipCipher.keyed_settings`).
        """

        def open_codec(config: StreamConfig, params: CodecParams) -> ArchiveStreamImpl:
            stream = open_codec_stream(
                codec,
                body,
                config=config,
                params=params,
                seekable=self._seek_declared(),
                collector=self._diagnostics_collector,
            )
            # The codec borrows ``body``, the member's own decrypt stage or payload
            # view: it closes with the codec's stream. A wrap of the inner stream,
            # not ``on_close``, so it stays with that stream when a candidate's
            # handle collapses into the member's.
            stream._hold_inner(lambda inner: CloseAlsoStream(inner, body.close))
            return stream

        return self._open_decoder(
            loc,
            member,
            body,
            method=method,
            codec=codec,
            sequential_body=sequential_body,
            keyed_settings=keyed_settings,
            open_codec=open_codec,
        )

    def _open_decoder(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        body: BinaryIO,
        *,
        method: int,
        codec: Codec,
        sequential_body: bool,
        keyed_settings: bool,
        open_codec: Callable[[StreamConfig, CodecParams], _T],
    ) -> _T:
        """Read the codec header and build the config ``codec`` opens with.

        ``open_codec`` opens it. ``body`` is closed if anything here fails.
        """
        try:
            try:
                params = self._member_codec_params(
                    loc, body, method=method, size=member.size, keyed=keyed_settings
                )
            except ArchiveyError as exc:
                # A codec header refused where it is read (malformed, cut short, or
                # a setting archivey cannot decode): stamped with the member, as a
                # raw decoder error from the same member would be.
                self._reraise_member_error(exc, member.name)
            return open_codec(
                self._member_config(body, member, codec, sequential_body), params
            )
        except BaseException as exc:
            body.close()
            if isinstance(exc, _ZIP_MEMBER_READ_ERRORS):
                self._reraise_member_error(exc, member.name)
            raise

    def _member_config(
        self,
        body: BinaryIO,
        member: ArchiveMember,
        codec: Codec,
        sequential_body: bool,
    ) -> StreamConfig:
        """The decoder config for one member: one copy of the reader's, or none.

        Each copy of this dataclass costs a few microseconds, and a reader makes one
        per member it opens.
        """
        base = self._member_decoder_config
        if codec is Codec.STORED:
            # ``StoredCodec`` reads nothing from its config, and the codec openers do
            # no config work for a stored stream source.
            return base
        changes: dict[str, Any] = {"expected_decompressed_size": member.size}
        # The codec opener fills the input size from ``body`` as it finds it, in a
        # copy of its own. Filled here instead while ``body`` is still at its start,
        # where the opener would read the same value from the same object. A codec
        # header read (LZMA, PPMd) moves it, and the opener then measures the view
        # it puts over the rest.
        body_seekable = is_seekable(body)
        if not body_seekable or body.tell() == 0:
            input_size = source_byte_size(body)
            if input_size is not None:
                changes["compressed_input_size"] = input_size
        # What ``open_codec``'s own config pass would set, by its rules
        # (``registry._decoder_config``, which points back here), so it finds nothing to
        # change and makes no second copy.
        if body_seekable != base.source_seekable:
            changes["source_seekable"] = body_seekable
        if base.seekable and not body_seekable:
            changes["seekable"] = False
        if sequential_body:
            changes["use_rapidgzip"] = _sequential_accelerator(base.use_rapidgzip)
            changes["use_indexed_bzip2"] = _sequential_accelerator(
                base.use_indexed_bzip2
            )
        return copy_with(base, **changes)

    def _member_codec_params(
        self,
        loc: _ZipLocator,
        body: BinaryIO,
        *,
        method: int,
        size: int | None,
        keyed: bool,
    ) -> CodecParams:
        """The member's :class:`CodecParams`: the method's own settings, some of them read
        from a header in front of its data, with the ZIP method number and flags.

        ``keyed`` as in :meth:`_zip_lzma_params`.
        """
        flags = loc.flags
        known = size if size is not None and size >= 0 else None
        if method == 14:  # ZIP LZMA
            params = self._zip_lzma_params(body, keyed=keyed)
            # Without the EOS-marker flag the stream has no end marker (APPNOTE
            # 4.4.4): the declared size is where it ends, so the decoder stops
            # there. With the flag set it stays unbounded, and an over-long or
            # short stream is caught by the size check on the member stream.
            return replace(
                params,
                unpack_size=None if flags & _ZIP_MASK_LZMA_EOS_MARKER else known,
                method_id=method,
                method_flags=flags,
            )
        if method == 98:  # ZIP PPMd8
            params = self._zip_ppmd_params(body, keyed=keyed)
            # Bound PPMd decode to the member size when known (defensive; PPMd8
            # usually has an end mark, but max_length still matches py7zr practice).
            return replace(
                params, unpack_size=known, method_id=method, method_flags=flags
            )
        if method == 12:  # ZIP bzip2
            # A member is one bzip2 stream, as 7-Zip, Info-ZIP and stdlib zipfile
            # read it: a further stream after its end is input the member does not
            # use, refused like any other (``refuse_input_after_end``), with the
            # accelerator on or off (dev-docs/formats/zip.md §2.3). A Zstd member
            # (93) reads every frame instead, as a .zst file and a 7z coder do: RFC
            # 8878 defines Zstd data as one or more frames.
            return CodecParams(single_stream=True, method_id=method, method_flags=flags)
        # Shrink, Reduce and Implode have no end marker, so the size ends them.
        return CodecParams(
            unpack_size=known if 1 <= method <= 6 else None,
            method_id=method,
            method_flags=flags,
        )

    def _verified_member_parts(
        self,
        decoded: BinaryIO,
        member: ArchiveMember,
        *,
        translate: ExceptionTranslator | None = None,
        rewind_warning: RewindWarning | None = None,
        seekable: bool | None = None,
    ) -> MemberStreamParts:
        """The member's parts, with the stored CRC and size fused in.

        ``translate``, ``rewind_warning`` and ``seekable`` go to
        :meth:`_member_parts`, for a ``decoded`` that is a bare codec stream
        rather than an ``ArchiveStream`` (:meth:`_open_codec_member`).
        """
        hashes = member.hashes
        size = member.size
        if hashes or size is not None:
            loc = member._raw
            unknown = (
                loc.size_unknown
                if size is None and isinstance(loc, _ZipLocator)
                else None
            )
            # A size the archive leaves unknown: the length is checked against what
            # it stores, and filled in once the CRC-32 matches, on the listed member
            # (a ``replace()`` copy stands for it but is never filled).
            fill = None if unknown is None else self._own_member(member)
            return self._member_parts(
                decoded,
                member.name,
                size=size,
                expected_hashes=hashes,
                expected_size=size,
                verify_member=member if fill is None else fill,
                end_check=None if unknown is None else unknown.check,
                fill_size=fill is not None,
                translate=translate,
                rewind_warning=rewind_warning,
                seekable=seekable,
            )
        # A listed member carries a size, or a digest when its size is unknown (with
        # no CRC-32, ``_to_member`` keeps the stored size); only a caller's own
        # copy rebuilt with ``replace(size=None, hashes={})`` gets here, and is then
        # not verified.
        return self._member_parts(
            decoded,
            member.name,
            size=size,
            translate=translate,
            rewind_warning=rewind_warning,
            seekable=seekable,
        )

    def _open_codec_member(
        self, loc: _ZipLocator, member: ArchiveMember, ahead: DecodeAhead | None
    ) -> MemberStreamParts:
        """Decode an unencrypted ZIP member through the shared codec layer, or take what
        ``ahead`` decoded of it.

        The codec opens bare (``open_codec_raw``), and the member stream carries its
        translator and rewind warning, so the member has one ``ArchiveStream``.
        :meth:`_decode_body` instead builds the codec's own stream, which the member
        stream then collapses away. An encrypted member keeps that, because its
        password checks read the decoded body before the member stream exists.
        """
        codec = self._member_codec(loc.method, member.name)
        body = self._open_raw_payload(loc, member)
        # Before the open, which can set what the answer depends on.
        is_ahead = ahead is not None and self._decodes_ahead(loc, member)
        opened = self._open_decoder(
            loc,
            member,
            body,
            method=loc.method,
            codec=codec,
            sequential_body=False,
            keyed_settings=False,
            open_codec=lambda config, params: open_codec_raw(
                codec, body, config=config, params=params
            ),
        )
        # The codec borrows ``body``; a stored codec hands it back as its stream.
        decoded = (
            opened.stream
            if opened.stream is body
            else CloseAlsoStream(opened.stream, body.close)
        )
        # What the codec's own stream, built with ``seekable=`` the config's seek
        # demand, would have answered: seekable only with that demand set and a
        # decoder that can seek, and with a rewind warning only under that demand.
        seek_demand = self._seek_declared()
        if ahead is not None and is_ahead:
            # The id, not the directory's index: the pass goes in listing order.
            key = (member.member_id, loc.data_start)
            decoded = AheadStream(ahead, [key], decoded)
        return self._verified_member_parts(
            decoded,
            member,
            translate=opened.translate,
            rewind_warning=opened.rewind_warning if seek_demand else None,
            seekable=(self._seek_declared() and seek_demand and is_seekable(decoded)),
        )

    @override
    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """The base pass, with large deflated members decoded ahead of it on threads
        when ``config.decode_threads`` allows it."""
        threads = self._decode_ahead_threads()
        if not threads:
            yield from super()._iter_with_data(copies)
            return
        self._ahead = ahead = DecodeAhead(self._ahead_units(copies), threads)
        try:
            yield from super()._iter_with_data(copies)
        finally:
            # Forgotten last: whatever an interrupt leaves here is stopped later.
            ahead.close()
            # Not a later pass's: this can run once that one has begun.
            if self._ahead is ahead:
                self._ahead = None

    @override
    def _pass_member_stream(
        self,
        member: ArchiveMember,
        open_member: Callable[[ArchiveMember], MemberStreamParts] | None = None,
    ) -> ArchiveStreamImpl:
        ahead = self._ahead
        if ahead is not None and open_member is None:
            # Given to the pass's own streams and no others: a member it decodes ahead
            # goes on from where the pass stands, and not from its first byte.
            open_member = partial(self._open_member_over, ahead=ahead)
        return super()._pass_member_stream(member, open_member)

    @override
    def _decode_ahead_threads(self) -> int:
        if (
            self._seek_declared()
            # Asked for by name, it gets every member or raises (DR-11).
            or self._member_decoder_config.use_rapidgzip is AcceleratorMode.ON
        ):
            return 0
        return super()._decode_ahead_threads()

    def _decodes_ahead(self, loc: _ZipLocator, member: ArchiveMember) -> bool:
        """Whether a pass may decode the member ahead: deflated, not encrypted, of a
        known size, large enough to gain from it, and not one rapidgzip takes, which
        reads it on every core by itself."""
        return (
            loc.method == _METHOD_DEFLATE
            and loc.file_size >= MIN_UNIT_SIZE
            and loc.compressed_size > 0
            and loc.size_unknown is None
            and not loc.strong_encryption
            and not _is_encrypted_entry(loc.flags, loc.method)
            and not loc.flags & _ZIP_MASK_COMPRESSED_PATCHED_DATA
            and pass_has_data(member)
            and not self._rapidgzip_takes(loc)
        )

    def _rapidgzip_takes(self, loc: _ZipLocator) -> bool:
        """Whether the codec layer decodes a deflated member through rapidgzip."""
        # AUTO's threshold first: most members end here, before the config copy.
        if loc.compressed_size < RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE:
            return False
        return _deflate_family_uses_accelerator(
            copy_with(
                self._member_decoder_config,
                expected_decompressed_size=loc.file_size,
                compressed_input_size=loc.compressed_size,
                source_seekable=True,  # Or nothing is decoded ahead.
            )
        )

    def _ahead_units(self, copies: FileCopyPass) -> Iterator[AheadUnit]:
        """The members to decode ahead, in listing order, which is the pass's. First
        asked for at a read of the pass, whose listing walk has ended by then."""
        for member in self._listed:
            loc = member._raw
            assert isinstance(loc, _ZipLocator)
            if not (copies.yields(member) and self._decodes_ahead(loc, member)):
                continue
            try:
                self._check_member_method(member)
                # Read here only to find the data. The open checks and reports it, and
                # does not find the unit if its data is somewhere else.
                start = read_local_header(self._read_at, loc.header_offset).data_start
            except Exception as exc:
                # Any type: a caller's source raises its own, and this runs inside the
                # read of an earlier member, which it must not fail.
                if from_source_callback(exc):
                    raise
                continue
            yield AheadUnit(
                key=(member.member_id, start),
                open_packed=partial(self._payload_view, start, loc.compressed_size),
                packed_size=loc.compressed_size,
                size=loc.file_size,
                new_decompressor=InflateAhead,
            )

    def _payload_is_complete(self, loc: _ZipLocator, member: ArchiveMember) -> bool:
        """Whether the file holds every byte of ``loc``'s declared payload."""
        try:
            data_start, length = self._local_data_region(loc, member)
        except _LOCAL_HEADER_ERRORS as exc:
            self._reraise_member_error(exc, member.name)
        with self._lock:
            fp = self._fp
            if fp is None:
                raise _closed_archive_error()
            return data_start + length <= fp.seek(0, io.SEEK_END)

    def _open_raw_payload(self, loc: _ZipLocator, member: ArchiveMember) -> BinaryIO:
        """:meth:`_raw_member_stream`, with a damaged local header raised translated."""
        try:
            return self._raw_member_stream(loc, member)
        except _LOCAL_HEADER_ERRORS as exc:
            self._reraise_member_error(exc, member.name)

    def _zipcrypto_stage(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> Callable[[bytes], BinaryIO]:
        """Return ``stage(password)``: the member's plaintext under ZipCrypto.

        ``stage`` checks the header's check byte (the cheap key check, 2⁻⁸) and raises
        the wrong-password ``EncryptionError`` when it does not match.
        """
        check_byte = _zipcrypto_check_byte(loc)

        def stage(password: bytes) -> BinaryIO:
            raw = self._open_raw_payload(loc, member)
            try:
                header = self._read_zipcrypto_header(raw, loc, member.name)
                # The key state may be archivey-speedups', which can fail too.
                keys, check = keys_after_header(
                    password, header, self._stream_config.excluded_libraries
                )
            except BaseException:
                raw.close()
                raise
            if check != check_byte:
                raw.close()
                raise wrong_password_error(ZIP_WRONG_PASSWORD_MSG)
            return ZipCryptoDecryptStream(
                raw, keys, length=max(0, loc.compressed_size - ZIPCRYPTO_HEADER_LEN)
            )

        return stage

    def _winzip_aes_stage(
        self, loc: _ZipLocator, aes: WinZipAesInfo, member: ArchiveMember
    ) -> Callable[[bytes], BinaryIO]:
        """Return ``stage(password)``: the member's plaintext under WinZip AES.

        ``stage`` checks the two-byte ``pw_verify`` (the cheap key check, 2⁻¹⁶); the
        HMAC runs when a read reaches the end of the ciphertext.
        """

        def stage(password: bytes) -> BinaryIO:
            raw = self._open_raw_payload(loc, member)
            try:
                decrypted = open_winzip_aes_member(
                    raw,
                    aes=aes,
                    password=password,
                    compress_size=loc.compressed_size,
                    excluded=self._stream_config.excluded_libraries,
                )
            except ArchiveyError as exc:
                raw.close()
                self._stamp_error_context(exc, member.name)
                raise
            except BaseException:
                raw.close()
                raise
            note_crypto_use(self._usage)
            return decrypted

        return stage

    def _open_encrypted_member(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> MemberStreamParts:
        """Open a ZipCrypto or WinZip AES member: decrypt stage, then the codec layer.

        Both schemes share one password ladder (``password_confirm``). Their cheap key
        checks (ZipCrypto's check byte, 2⁻⁸; WinZip AES's ``pw_verify``, 2⁻¹⁶) admit
        some wrong passwords, so:

        - **One possible password:** accept it on the cheap check. The CRC (or HMAC)
          at EOF is the real test, and a stream abandoned before it reports
          ``ENCRYPTED_MEMBER_UNVERIFIED``.
        - **Several, STORED ZipCrypto with a CRC-32 digest, at least**
          :data:`~archivey.internal.password_confirm.PASSWORD_CONFIRM_MIN_VERIFIED_BYTES`
          **long:** nothing but the whole-member CRC can tell them apart; one shared
          ciphertext pass decides (:meth:`_open_stored_confirmed`). A smaller member's
          CRC cannot confirm a password, and a member with no digest has none to
          match, so either takes the bounded confirm below.
        - **Several, otherwise:** each candidate runs a bounded confirm: the CRC when
          the member has a CRC-32 digest and it is in reach, codec rejection for a
          codec that rejects random input, and for WinZip AES the HMAC, which covers
          the whole member.

        The CRC a candidate is matched against is the member's CRC-32 digest
        (:func:`_member_crc_anchor`), the one its read is verified against, not the
        header's field.
        """
        if loc.method == _WINZIP_AES_METHOD:
            aes = loc.aes
            if aes is None:
                raise UnsupportedFeatureError(
                    "ZIP compression method 99 without a valid WinZip AES (0x9901) "
                    "extra field",
                    archive_name=self._archive_name,
                    member_name=member.name,
                    source_format=ArchiveFormat.ZIP,
                )
            cipher = _ZipCipher(
                method=aes.actual_method,
                codec=self._member_codec(
                    aes.actual_method, member.name, suffix=" under WinZip AES"
                ),
                stage=self._winzip_aes_stage(loc, aes, member),
                crc_anchor=_member_crc_anchor(member),
                is_aes=True,
            )
        else:
            cipher = _ZipCipher(
                method=loc.method,
                codec=self._member_codec(loc.method, member.name),
                stage=self._zipcrypto_stage(loc, member),
                crc_anchor=_member_crc_anchor(member),
                is_aes=False,
            )

        def decode_body(body: BinaryIO) -> BinaryIO:
            if not cipher.is_aes or cipher.method == _METHOD_STORED:
                # A stored stage is the member's data: its own last read checks the
                # HMAC (or ZipCrypto has none).
                return self._decode_body(
                    loc,
                    member,
                    body,
                    method=cipher.method,
                    codec=cipher.codec,
                    sequential_body=not cipher.is_aes,
                    keyed_settings=cipher.keyed_settings,
                )
            # A codec reads the stage ahead of the caller: the member's end checks
            # the HMAC instead. Deferred before the codec opens, because a codec that
            # peeks at its input at open reaches the end of a tiny ciphertext there.
            assert isinstance(body, WinZipAesDecryptStream)
            body.defer_verdict()
            decoded = self._decode_body(
                loc,
                member,
                body,
                method=cipher.method,
                codec=cipher.codec,
                sequential_body=False,
                keyed_settings=cipher.keyed_settings,
            )
            return WinZipAesCodecEnd(decoded, body)

        def payload_complete() -> bool:
            return self._payload_is_complete(loc, member)

        if not self._REREADS_DATA or not self._passwords.is_ambiguous():
            return self._open_encrypted_unconfirmed(
                loc, member, cipher, decode_body, payload_complete=payload_complete
            )
        if (
            not cipher.is_aes
            and cipher.method == _METHOD_STORED
            and cipher.crc_anchor is not None
            and min(loc.file_size, loc.compressed_size - ZIPCRYPTO_HEADER_LEN)
            >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES
        ):
            # A CRC over fewer bytes can reject a candidate but not confirm one, so a
            # smaller member takes the bounded confirm below, which never promotes it.
            # Both sizes are the archive's word: the declared plaintext and the body
            # the CRC pass will read. ``_open_stored_confirmed`` also checks the bytes
            # the pass actually covered, for a file that ends early. A member with no
            # CRC-32 digest has nothing for that pass to match, and takes the
            # bounded confirm too.
            winner = self._open_stored_confirmed(loc, member, cipher.crc_anchor)
            decoded = decode_body(cipher.stage(winner))
            return self._verified_member_parts(decoded, member)
        return self._open_encrypted_confirmed(
            loc, member, cipher, decode_body, payload_complete=payload_complete
        )

    def _open_encrypted_unconfirmed(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        cipher: _ZipCipher,
        decode_body: Callable[[BinaryIO], BinaryIO],
        *,
        payload_complete: Callable[[], bool],
    ) -> MemberStreamParts:
        """Open with the one possible password, accepted on its cheap key check."""
        stage = cipher.stage
        if cipher.is_aes:
            try:
                decoded: BinaryIO = self._finish_password_attempt(
                    member,
                    lambda: self._passwords.attempt(
                        member, lambda password: decode_body(stage(password))
                    ),
                    ambiguous_holder=None,
                )
            except _ZIP_MEMBER_READ_ERRORS as exc:
                self._reraise_member_error(exc, member.name)
            decoded = self._watch_unverified(
                decoded, loc, member, cipher, check="weak_open_check"
            )
            return self._verified_member_parts(decoded, member)

        size = member.size
        hashes = member.hashes
        verifying: VerifyingStream | None = None

        def decrypt(password: bytes) -> BinaryIO:
            nonlocal verifying
            body = stage(password)
            try:
                decoded = decode_body(body)
            except ResourceUnavailableError:
                # The system ran short (no decoder child, say): not the settings.
                raise
            except ResourceLimitError as exc:
                # The LZMA or PPMd settings decrypted to a size over the cap. The
                # password may be wrong, but the size may be real: say both, and keep
                # the type a caller can act on by raising the cap.
                if not cipher.keyed_settings:
                    raise
                noted = _unconfirmed_resource_limit(exc)
                self._stamp_error_context(noted, member.name)
                raise noted from exc
            except ArchiveyError as exc:
                # The LZMA or PPMd header decrypted to nonsense: the same ambiguity
                # as a failure further in.
                if not _is_candidate_integrity_failure(
                    exc, payload_complete=payload_complete
                ):
                    raise
                raise unverified_data_error(_UNCONFIRMED_PASSWORD_FAILURE) from exc
            # The verifier sits inside the translation, so a CRC mismatch is reported
            # as the ambiguity it is rather than as plain corruption.
            verifying = VerifyingStream(
                decoded,
                hashes,
                expected_size=size,
                collector=self._diagnostics_collector,
                member=member,
                archive_name=self._archive_name,
            )
            return _UnconfirmedZipCryptoStream(
                verifying,
                payload_complete=payload_complete,
                confirmed_after=(
                    PASSWORD_CONFIRM_PREFIX_BYTES
                    if cipher.method in _ZIP_REJECTING_METHODS
                    and size is not None
                    and size > PASSWORD_CONFIRM_PREFIX_BYTES
                    else None
                ),
            )

        stream = self._finish_password_attempt(
            member,
            lambda: self._passwords.attempt(member, decrypt),
            ambiguous_holder=None,
        )
        # Only the check byte vouched for this password; the CRC at EOF is the check.
        stream = self._watch_unverified(
            stream, loc, member, cipher, check="weak_open_check"
        )
        parts = self._member_parts(stream, member.name, size=size)
        assert verifying is not None
        parts.return_failed = verifying.return_failed_chunks
        return parts

    def _open_encrypted_confirmed(
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        cipher: _ZipCipher,
        decode_body: Callable[[BinaryIO], BinaryIO],
        *,
        payload_complete: Callable[[], bool],
    ) -> MemberStreamParts:
        """Pick among several possible passwords with a confirm per candidate.

        Each candidate first runs the per-candidate plan
        (:func:`_password_confirm_plans`), which reads a bounded prefix only when that
        can decide.
        When several pass it and only the member's end can tell them apart, each of
        those then runs the full plan. The winner is opened afresh for the caller.
        """
        # The central directory's size, which the plan trusts;
        # the fused verifier on the caller's stream checks it at EOF.
        size = loc.file_size
        stage = cipher.stage
        plan, reads_to_hmac, full_plan = _password_confirm_plans(
            size,
            method=cipher.method,
            crc_anchor=cipher.crc_anchor,
            is_aes=cipher.is_aes,
        )
        # A ZipCrypto candidate whose decrypted codec settings tripped a decoder
        # limit counts as failing (it may be a wrong key that passed the one-byte
        # check), and that limit is what is raised when no candidate succeeds.
        # WinZip AES keeps propagating the limit: its 16-bit pw_verify and the HMAC
        # make a garbage size from a wrong key negligible.
        failures = _CandidateFailures()

        def run_plan(
            password: bytes, walk: PasswordConfirmPlan, walk_to_hmac: bool
        ) -> tuple[bytes, PasswordConfirmVerdict]:
            # A damaged local header, a short encryption header and a failed cheap
            # check all raise from the stage, before the trial can mistake them for
            # a wrong key's garbage.
            verdict = _try_candidate(
                stage(password),
                decode=decode_body,
                track=self._track_decompressed,
                judge=lambda decoded: _judge_by_plan(
                    decoded, walk, to_hmac=walk_to_hmac
                ),
                failures=failures,
                keyed_settings=cipher.keyed_settings,
                is_aes=cipher.is_aes,
                size=size,
                payload_complete=payload_complete,
            )
            return password, verdict

        def per_candidate_check(
            password: bytes,
        ) -> tuple[bytes, PasswordConfirmVerdict]:
            return run_plan(password, plan, reads_to_hmac)

        def full_check(password: bytes) -> tuple[bytes, PasswordConfirmVerdict]:
            assert full_plan is not None
            return run_plan(password, full_plan, cipher.is_aes)

        password, verdict = self._finish_password_attempt(
            member,
            lambda: attempt_with_confirm(
                self._passwords,
                member,
                per_candidate_check,
                None if full_plan is None else full_check,
            ),
            ambiguous_holder=failures.ambiguous,
            failure_is_damage=cipher.is_aes,
            limit_holder=failures.limits,
        )
        # Fresh stream for the caller: nothing decoded by a probe is handed out.
        try:
            decoded = decode_body(stage(password))
        except _ZIP_MEMBER_READ_ERRORS as exc:
            self._reraise_member_error(exc, member.name)
        stream: BinaryIO = decoded
        if verdict is not PasswordConfirmVerdict.CONFIRMED:
            stream = self._watch_unverified(
                decoded, loc, member, cipher, check="confirm_budget_exhausted"
            )
        return self._verified_member_parts(stream, member)

    def _reraise_member_error(self, exc: Exception, member_name: str) -> NoReturn:
        """Translate a raw member-read error, stamp it with member context, and raise.

        Thin wrapper over the shared base boundary: an ``EncryptionError`` is raised
        without member stamping (it carries its own message and must not be
        reclassified). Shared by the member-open and compressed-confirm decrypt paths
        so their translate/stamp/raise tail stays identical.

        A closed source (``I/O operation on closed file``) is mapped by the shared base
        boundary for every format; the reader's own closed handle raises
        ``ArchiveyUsageError`` where it is found (``_closed_archive_error``).
        """
        self._raise_translated(exc, member_name, stamp_encryption=False)

    def _open_stored_confirmed(
        self, loc: _ZipLocator, member: ArchiveMember, expected_crc: int
    ) -> bytes:
        """Resolve the password for a STORED ZipCrypto member, in four phases.

        A STORED member has no decompressor to reject a wrong key, and ZipCrypto's 1-byte
        header check admits ~1/256 of wrong passwords, so a full CRC pass over the member's
        plaintext is the only way to disambiguate. The caller sends only a member that
        has a CRC-32 digest, passed as ``expected_crc`` (:func:`_member_crc_anchor`),
        and whose declared sizes clear ``PASSWORD_CONFIRM_MIN_VERIFIED_BYTES``; a CRC
        match over fewer bytes than that (a file that ends early) confirms nothing here
        either.
        To keep that pass single and bounded:

        1. **Collect survivors** — run every static candidate through the cheap 1-byte
           check; keep the ~1/256 that pass.
        2. **Disambiguate** — one shared ciphertext pass computes every survivor's plaintext
           CRC-32 in constant memory; the first to match ``expected_crc`` wins.
        3. **Provider fallback** — if no static candidate won, ask the provider one password
           at a time (cheap check, then a per-candidate CRC pass), until one wins or it stops.
        4. **Resolve outcome** — return the winner, which the caller opens fresh;
           otherwise raise the most specific error (integrity-ambiguous /
           password-required / wrong-password).
        """
        ambiguous_failure: EncryptionError | None = None
        check_byte = _zipcrypto_check_byte(loc)

        # The same validated view every member open reads through: the local
        # header's name, data offset and overlap are checked before any pass runs.
        # One view serves the header read and every CRC pass; each pass rewinds it.
        excluded = self._stream_config.excluded_libraries
        raw = self._open_raw_payload(loc, member)
        try:
            header = self._read_zipcrypto_header(raw, loc, member.name)

            def weak_ok(password: bytes) -> bool:
                return password_matches_check_byte(
                    password, header, check_byte, excluded
                )

            def disambiguate(survivors: list[bytes]) -> bytes | None:
                nonlocal ambiguous_failure
                if not survivors:
                    return None
                # No decompressor to reject garbage: one shared ciphertext pass computes
                # every survivor's plaintext CRC-32 in constant memory.
                try:
                    raw.seek(ZIPCRYPTO_HEADER_LEN)  # every pass starts at the body
                    crcs = parallel_plaintext_crc32(
                        survivors, header, raw, excluded=excluded
                    )
                    covered = raw.tell() - ZIPCRYPTO_HEADER_LEN
                except _ZIP_MEMBER_READ_ERRORS as exc:
                    self._reraise_member_error(exc, member.name)
                # A CRC over fewer bytes than the floor cannot confirm a password.
                winner = (
                    first_crc_match(expected_crc, crcs)
                    if covered >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES
                    else None
                )
                if winner is None:
                    failure = EncryptionError(_CANDIDATE_FAILED_MSG)
                    if ambiguous_failure is None:
                        ambiguous_failure = failure
                return winner

            # Phase 1 — collect the static candidates that pass the cheap 1-byte check.
            tried: set[bytes] = set()
            survivors: list[bytes] = []
            for password in self._passwords.iter_candidates():
                tried.add(password)
                if weak_ok(password):
                    survivors.append(password)

            # Phase 2 — one shared CRC pass over the survivors.
            winner = disambiguate(survivors)

            # Phase 3 — provider fallback through ``iter_provider_answers``.
            # The nested generator keeps ``except EncryptionError`` on the
            # provider call. ``disambiguate`` reports a member-read failure
            # through ``_reraise_member_error``, and that path does not stamp
            # an ``EncryptionError`` (``stamp_encryption=False``). A ``try``
            # around the ``for`` would stamp one raised while checking the
            # answer. Each yielded answer is added to ``tried`` because phase 4
            # reads that set: empty means "password required", and any answer
            # already tried means "wrong password".
            if winner is None:

                def provider_answers() -> Iterator[bytes]:
                    try:
                        yield from self._passwords.iter_provider_answers(member, tried)
                    except EncryptionError as exc:
                        self._stamp_error_context(exc, member.name)
                        raise

                for password in provider_answers():
                    tried.add(password)
                    if weak_ok(password):
                        winner = disambiguate([password])
                        if winner is not None:
                            break
        finally:
            raw.close()

        # Phase 4 — resolve the outcome (winner, else the most specific error).
        if winner is not None:
            self._passwords.record_success(winner)
            return winner

        if ambiguous_failure is not None:
            self._raise_unverified_candidates(member, ambiguous_failure)

        # A provider that exists but returned None without yielding a candidate
        # must not read as "wrong password": nothing was tried, so a password is
        # still required.
        if not tried:
            required = EncryptionError("Password required to read this ZIP member")
            self._stamp_error_context(required, member.name)
            raise required
        wrong = wrong_password_error(ZIP_WRONG_PASSWORD_MSG)
        self._stamp_error_context(wrong, member.name)
        raise wrong

    def _raise_unverified_candidates(
        self, member: ArchiveMember, failure: EncryptionError
    ) -> NoReturn:
        """Raise that every candidate failed integrity: wrong password(s) or damage."""
        ambiguous = unverified_data_error(
            "No password candidate produced integrity-verified data for "
            "this ZIP member; the password(s) may be wrong, or "
            "the encrypted member may be corrupt"
        )
        self._stamp_error_context(ambiguous, member.name)
        raise ambiguous from failure

    def _watch_unverified(
        self,
        stream: BinaryIO,
        loc: _ZipLocator,
        member: ArchiveMember,
        cipher: _ZipCipher,
        *,
        check: Literal["weak_open_check", "confirm_budget_exhausted"],
    ) -> BinaryIO:
        """Report ``ENCRYPTED_MEMBER_UNVERIFIED`` if ``stream`` is abandoned before EOF.

        For a password that a check weaker than the member's digest accepted: a wrong
        ZipCrypto password that passes the check byte decrypts to readable garbage,
        and only the CRC at EOF notices. A read that skips bytes after a seek pauses the
        check except under WinZip AES: its HMAC survives seeks, so only a read reaching
        the end counts.
        """
        return self._watch_unverified_read(
            stream,
            member,
            size=loc.file_size,
            check=check,
            format_label="ZIP",
            digest="integrity check",
            why="the password was accepted on a weaker check",
            seek_forfeits=not cipher.is_aes,
        )

    def _finish_password_attempt(
        self,
        member: ArchiveMember,
        attempt: Callable[[], _T],
        *,
        ambiguous_holder: list[EncryptionError] | None,
        failure_is_damage: bool = False,
        limit_holder: list[ResourceLimitError] | None = None,
    ) -> _T:
        """Run ``attempt`` over the passwords, and name what exhausting them means.

        ``attempt`` is the candidate loop: ``_PasswordCandidates.attempt`` for the one
        possible password, :func:`~archivey.internal.password_confirm.attempt_with_confirm`
        for several.

        ``failure_is_damage`` is for WinZip AES: a candidate that failed integrity had
        already passed the 16-bit ``pw_verify``, which a wrong password passes once in
        65 536, so a member every such candidate fails on is far more likely damaged.
        It raises the damage the member has, as the one-password path does:
        ``TruncatedError`` when any candidate found the data ending early (exact for
        a STORED member, whose length no key changes; a heuristic for a compressed
        one), ``CorruptionError`` for anything else (an HMAC mismatch, a codec
        rejection). ZipCrypto's 8-bit check
        leaves the ambiguous ``EncryptionError``.

        ``limit_holder`` holds the first ``ResourceLimitError`` a ZipCrypto candidate's
        decrypted codec settings raised. When it holds one, exhausting the candidates
        raises it, with the note that the password may be wrong, ahead of every other
        outcome: raising the limit may be all a right password needs.
        """
        try:
            return attempt()
        except _PasswordCandidatesExhausted as exc:
            if limit_holder:
                noted = _unconfirmed_resource_limit(limit_holder[0])
                self._stamp_error_context(noted, member.name)
                raise noted from limit_holder[0]
            ambiguous_failure = ambiguous_holder[0] if ambiguous_holder else None
            if ambiguous_failure is not None and failure_is_damage:
                damage_type: type[ArchiveyError] = (
                    TruncatedError
                    if isinstance(ambiguous_failure.__cause__, TruncatedError)
                    else CorruptionError
                )
                damaged = damage_type(
                    "Every password candidate that passed the WinZip AES password "
                    "check failed integrity validation for this ZIP member; the "
                    "member is most likely damaged"
                )
                self._stamp_error_context(damaged, member.name)
                raise damaged from ambiguous_failure
            if ambiguous_failure is not None:
                self._raise_unverified_candidates(member, ambiguous_failure)
            if exc.last_error is not None:
                last_error = exc.last_error
                self._stamp_error_context(last_error, member.name)
                raise last_error from last_error.__cause__
            required = EncryptionError(raw_message_of(exc))
            self._stamp_error_context(required, member.name)
            raise required from None
        except EncryptionError as exc:
            self._stamp_error_context(exc, member.name)
            raise

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        if member.type != MemberType.SYMLINK or member.link_target is not None:
            return
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        if loc.strong_encryption:
            # No password opens it here, so the target is out of reach, not missing.
            self._reports.link_target_unavailable(
                member,
                reason="target_data_encrypted",
                message=(
                    f"The symlink target of {quoted(member.name)} is encrypted with "
                    f"PKWARE Strong Encryption, which archivey does not support; "
                    f"leaving link_target unset."
                ),
                target_in_archive=True,
            )
            return
        # A symlink's target is its (possibly encrypted) file data. A missing/wrong
        # password, or data that fails its check under an unconfirmed ZipCrypto
        # password, leaves link_target unset (following the link later fails with
        # LinkTargetNotFoundError). Damage, a method this reader does not decode, or an
        # optional library the data needs that is not installed propagates, and listing
        # reports the link targetless (`_report_unreadable_link_target`); open and
        # extraction raise it.
        self._link_target_from_data(
            member,
            lambda: self._open_member_handle(member),
            reparse_fallback=loc.reparse_fallback,
        )

    @override
    def _member_header_offset(self, member: ArchiveMember) -> int | None:
        if self._volume_count > 1:
            return None
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        offset = loc.header_offset
        found = self._found
        if found is not None and loc.index >= found.first_index:
            return self._at(offset)
        if self._walk_stopped_at(loc) is not None:
            # The walk read this header, then could not get past the data. The members
            # end before it, so the bound below would refuse it.
            return self._at(offset)
        if self._end.base == 0:
            self._refuse_offset_outside(loc, self._data_bounds())
            return self._at(offset)
        # The header may be at its stored offset (:meth:`_shifted_local_header`).
        try:
            header = self._checked_local_header(loc, member, header_only=True)
        except _LOCAL_HEADER_ERRORS as exc:
            self._reraise_member_error(exc, member.name)
        before_data = LOCAL_HEADER_SIZE + len(header.name) + len(header.extra)
        return self._at(header.data_start - before_data)

    @override
    def _member_data_layers(
        self, member: ArchiveMember
    ) -> tuple[DataLayer, ...] | None:
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        # A size that is not known can be listed as 0.
        if (
            self._unknown_end(loc, member) is None
            and member.type in _NO_DATA_TYPES
            and loc.compressed_size <= 0
        ):
            return ()
        if self._volume_count > 1:
            return None
        self._refuse_unknown_end(loc, member)
        self._refuse_patched_data(loc, member)
        loc = self._with_local_method(loc, member, header_only=True)
        found = self._found
        if (
            found is not None
            and loc.index >= found.first_index
            and not self._payload_is_complete(loc, member)
        ):
            # Any other member's data ends before the directory, which is in the file.
            raise TruncatedError(
                "The ZIP member's data runs past the end of the archive"
            )
        start, length = self._local_data_region(loc, member)
        # The local header's method, which can differ from the listed one. Two headers
        # that disagree on AES were refused above, so the directory's AES record, which
        # names the method under the encryption, stands for both.
        methods = _ZIP_COMPRESSION_TUPLES.get(
            loc.method if loc.aes is None else loc.aes.actual_method,
            _UNKNOWN_COMPRESSION,
        )
        run = DataSpan(self._at(start), length)
        return (DataLayer((run,), methods, member.size, member.is_encrypted),)

    def _walk_stopped_at(self, loc: _ZipLocator) -> _WalkedMembers | None:
        """The walk over the local headers that read ``loc``'s header and could not get
        past its data, or ``None``."""
        past = self._past_damage_found
        if past is not None and loc.index == past.cut:
            return past.walked
        walked = self._salvage
        if walked is not None and loc.index == walked.cut:
            return walked
        return None

    def _refuse_unknown_end(self, loc: _ZipLocator, member: ArchiveMember) -> None:
        error = self._unknown_end(loc, member)
        if error is not None:
            try:
                raise error
            finally:
                # This frame joins the error's traceback, so it must not hold it.
                del error

    def _unknown_end(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> ArchiveyError | None:
        """The error a read of ``member`` raises when its data has no known end: one a
        walk over the local headers could not get past, or one salvage found without
        its sizes. ``None`` for any other member."""
        stopped = self._walk_stopped_at(loc)
        if stopped is not None:
            # A read fails where the walk did. Past a damaged directory the end record
            # follows the member, so the file is not cut: a local header that runs past
            # the end is corruption (``corrupt``).
            past = self._past_damage_found
            return self._walked_error(
                stopped,
                member.name,
                corrupt=past is not None and stopped is past.walked,
            )
        found = self._found
        if (
            found is not None
            and loc.index >= found.first_index
            and found.headers[loc.index - found.first_index].unbounded
        ):
            return CorruptionError(
                "The ZIP member's sizes are in a data descriptor that was not found, "
                "so where its data ends is not known",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        return None

    def _refuse_patched_data(self, loc: _ZipLocator, member: ArchiveMember) -> None:
        if loc.flags & _ZIP_MASK_COMPRESSED_PATCHED_DATA:
            # The body is a patch against another file, not this member's content.
            # Decoding it as the content would return the patch bytes, and a stored CRC
            # that covers those bytes would not catch it. No guessed output: refuse.
            raise UnsupportedFeatureError(
                "ZIP compressed patched data (general-purpose bit 5) is not supported",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        return self._open_member_over(member, None)

    def _open_member_over(
        self, member: ArchiveMember, ahead: DecodeAhead | None
    ) -> MemberStreamParts:
        """:meth:`_open_member`, over what ``ahead`` decoded of it, for the streams of
        the pass that has ``ahead`` (:meth:`_pass_member_stream`)."""
        # The member carries its own locator (`_raw`), so data access needs no name/id
        # map, and a duplicate member name can't resolve to the wrong entry.
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        self._refuse_unknown_end(loc, member)
        if loc.strong_encryption:
            raise UnsupportedFeatureError(
                _STRONG_ENCRYPTION_MSG,
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        self._refuse_patched_data(loc, member)
        loc = self._with_local_method(loc, member)
        # Every member reads as raw payload -> decrypt stage (if encrypted) -> codec
        # layer -> fused CRC/size verify; a small unencrypted stored or deflated member
        # is read whole and its size and stream end checked first
        # (``_speculative_small_member``; its CRC is checked as it is read), with the
        # codec layer as its fallback and the only path under ``use_rapidgzip=ON``.
        if _is_encrypted_entry(loc.flags, loc.method):
            return self._open_encrypted_member(loc, member)
        fast = self._speculative_small_member(loc, member)
        if fast is not None:
            return fast
        return self._open_codec_member(loc, member, ahead)

    @override
    def _small_members_supported(self) -> bool:
        source = self._source
        return (
            # Only members the directory lists, where it says they are.
            self._salvage is None
            and self._found is None
            and self._past_damage_found is None
            and self._data_bounds().moved is None
            and self._member_decoder_config.use_rapidgzip is not AcceleratorMode.ON
            and not self._member_decoder_config.natives.isolated
            and source is not None
            and source.size is not None
            and not source.seek_is_expensive
        )

    @override
    def _small_member_data(self, member: ArchiveMember) -> bytes | None:
        """The local header and the data, in the reads the ordinary open and read make
        of them. So a source that fails fails in the same one, and no byte past the data
        is read, whatever lengths the directory gives. With the checks
        of :meth:`_checked_local_header`, :meth:`_with_local_method` and the verifier.

        ``None`` whenever one of those would refuse the member or report on it: the
        two headers differ in anything but the times, the CRC-32 and the versions
        (which no read compares), or the data is not what the directory says."""
        loc = member._raw
        if (
            type(loc) is not _ZipLocator
            or not _reads_in_one_step(loc)
            or loc.file_size != member.size
            or loc.flags & ~_PLAIN_FLAGS
            or loc.header_offset < 0
            # No CRC-32 to check, which the ordinary open reports.
            or type(member.hashes) is not _ZipHashes
        ):
            return None
        start = loc.header_offset
        room = self._data_bounds().end_for(loc) - start
        name_end = LOCAL_HEADER_SIZE + len(loc.name)
        assert self._source is not None and self._source.size is not None
        if room < name_end or start >= self._source.size:
            # An offset past the end may be past what a seek takes, too.
            return None
        with self._lock:
            fp = self._fp
            if fp is None:
                return None
            # Whether the ordinary open reads the data, too.
            in_open = self._reads_data_in_open(loc)
            raw = b""
            try:
                fp.seek(start)
                fixed = fp.read(LOCAL_HEADER_SIZE)
                if len(fixed) < LOCAL_HEADER_SIZE:
                    return None
                flags, method, stored_sizes, name_len, extra_len = local_header_fields(
                    fixed
                )
                if (
                    not fixed.startswith(LOCAL_HEADER_SIGNATURE)
                    or method != loc.method
                    or flags & ~_PLAIN_FLAGS
                    or name_len != len(loc.name)
                    # The data runs into the next member (the overlap guard).
                    or name_end + extra_len + loc.compressed_size > room
                    or (
                        not flags & _ZIP_MASK_USE_DATA_DESCRIPTOR
                        and stored_sizes != (loc.compressed_size, loc.file_size)
                    )
                ):
                    return None
                names = fp.read(name_len + extra_len)
                if (
                    len(names) < name_len + extra_len
                    or not names.startswith(loc.name)
                    or _UNICODE_PATH_TAG in names[name_len:]
                ):
                    return None
                if in_open:
                    raw = fp.read(loc.compressed_size)
            except Exception as exc:
                raise SmallMemberOpenError(exc) from exc
            if not in_open:
                raw = fp.read(loc.compressed_size)
        if len(raw) < loc.compressed_size:
            return None
        data = inflate_whole(raw, method, loc.file_size)
        if data is None or zlib.crc32(data) != loc.crc:
            return None
        return data

    def _reads_data_in_open(self, loc: _ZipLocator) -> bool:
        """Whether the ordinary open may read the member's data, all of it
        (:meth:`_speculative_small_member`)."""
        return (
            loc.file_size <= SMALL_MEMBER_MAX
            and _reads_in_one_step(loc)
            and not self._seek_declared()
            # A caller that asked for rapidgzip by name gets it, or the error that
            # says it is missing (DR-11): only the codec layer selects it.
            and not (
                loc.method == _METHOD_DEFLATE
                and (
                    self._member_decoder_config.use_rapidgzip is AcceleratorMode.ON
                    # The codec layer decodes in a child process.
                    or self._member_decoder_config.natives.isolated
                )
            )
        )

    def _speculative_small_member(
        self, loc: _ZipLocator, member: ArchiveMember
    ) -> MemberStreamParts | None:
        """A small stored or deflated member, read and checked whole; ``None`` when the
        general path (:meth:`_open_codec_member`) must open it.

        Opening a member through the codec layer costs about a hundred microseconds,
        against about two for the checks themselves. A member of at most
        ``SMALL_MEMBER_MAX`` bytes, read under no seek demand, is read in one call and
        decoded with the general path's checks: the whole payload in the file, a
        deflate stream that ends exactly at the payload's end and the declared size. The
        member stream then serves the bytes, through the same verifier (which checks the
        CRC) and ratio guard as any member. A DEFLATE member under ``use_rapidgzip=ON``
        always takes the general path, where the codec layer uses rapidgzip or raises
        ``PackageNotInstalledError``. On any doubt this returns
        ``None`` and the general path opens the member from scratch, with its own
        result, error and diagnostics: nothing has reached the caller yet, so the
        outcome is the general path's in every case. A doubt costs one more read of at
        most ``SMALL_MEMBER_MAX`` bytes.

        Called after :meth:`_with_local_method`, so the local header has been read,
        checked and reported, and ``loc`` carries its data start and method. The quick
        header check of :meth:`_small_member_data` does not serve here: it leaves a
        header with ZIP64 sizes or a Unicode path field to the ordinary check, which
        then reads the header again.
        """
        if loc.data_start is None or not self._reads_data_in_open(loc):
            return None
        with self._lock:
            fp = self._fp
            if fp is None:
                return None
            failed: Exception | None = None
            raw = b""
            # The local header check usually leaves the handle at the data's start:
            # a seek there would cost a request on a remote source for nothing.
            try:
                if fp.tell() != loc.data_start:
                    fp.seek(loc.data_start)
                raw = read_exact(fp, loc.compressed_size)
            except _LOCAL_HEADER_ERRORS as exc:
                failed = exc
        if failed is not None:
            # An error from the source is no doubt about the data. Reading again could
            # hide it. ``OSError`` propagates by itself.
            self._reraise_member_error(failed, member.name)
        if len(raw) != loc.compressed_size:
            return None
        # The CRC is left to the member's verifier, which checks it as the caller's
        # reads reach the end, as on the general path: a mismatch fails there with
        # the same error, so it is no doubt to hand over.
        data = inflate_whole(raw, loc.method, loc.file_size)
        if data is None:
            return None
        return self._verified_member_parts(
            io.BytesIO(data),
            member,
            translate=None,
            rewind_warning=None,
            seekable=False,
        )

    @override
    def _archive_comment(self) -> str | None:
        comment = self._end.comment
        # The archive comment has no UTF-8 flag of its own.
        return self._decode_unflagged_comment(comment) if comment else None

    @override
    def _cost_receipt(self) -> CostReceipt:
        return _ZIP_COST

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        info_extra = ArchiveInfoExtra({ZipExtra.VOLUME_COUNT: self._volume_count})
        return ArchiveInfo(
            format=ArchiveFormat.ZIP,
            format_version=None,
            is_solid=False,  # ZIP is never solid: each member has an independent offset
            member_count=self._known_member_count(),
            comment=self._archive_comment(),
            is_encrypted=False,  # ZIP has per-member encryption, not header-level
            # True for a rejoined 7-Zip `.zip.NNN` set: it arrived as several files,
            # which is what a caller checking this wants to know. It says nothing
            # about the ZIP structure — the join is a plain single-disk archive.
            is_multivolume=self._volume_count > 1,
            cost=_ZIP_COST,
            extra=info_extra,
        )

    @override
    def _close_archive(self) -> None:
        # Wait out an in-flight read before the handle goes; a later read then fails
        # its SharedView check_open with the closed-archive error. The base closes the
        # source; the wrappers over it (seek counter, slice) are closed here.
        with self._lock:
            fp, self._fp = self._fp, None
        self._kept_read = None
        if fp is not None and fp is not self._source:
            fp.close()


def _reads_in_one_step(loc: _ZipLocator) -> bool:
    """Whether the data of ``loc`` can be read and decoded in one step. The caller
    bounds the size of the file."""
    return (
        loc.method in (_METHOD_STORED, _METHOD_DEFLATE)
        # Data that does not compress grows a little.
        and 0 <= loc.compressed_size <= loc.file_size + DEFLATE_GROWTH
        and loc.file_size >= 0
        and loc.size_unknown is None
    )


def _crc_is_digest(
    member_type: MemberType, file_size: int, crc: int, aes: WinZipAesInfo | None
) -> bool:
    """Whether a member's CRC-32 field is a digest of its data, to list in
    ``hashes``: for a file or symlink, and for a directory that declares data
    unless the field is 0, a directory's conventional value. Never for AE-2, which
    stores 0 by design and relies on its HMAC. The reader's three
    producers of ``hashes[CRC32]`` take it from here: the central directory's
    members, the local headers' and a data descriptor's update, so the read is
    checked, and several passwords anchored, alike on each.
    """
    if aes is not None and aes.is_ae2:
        return False
    if member_type is MemberType.DIRECTORY:
        return file_size > 0 and crc != 0
    return member_type in (MemberType.FILE, MemberType.SYMLINK)


def _sequential_accelerator(mode: AcceleratorMode) -> AcceleratorMode:
    """``AUTO`` off, for a codec input that is expensive to read out of order.

    ``ON`` stays on: the caller asked for the accelerator by name. Over a ZipCrypto
    stage its scattered reads each restart decryption from the member's start, so the
    cost grows with the square of the member size.
    """
    return AcceleratorMode.OFF if mode is AcceleratorMode.AUTO else mode
