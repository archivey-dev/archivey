"""ZIP read front to back with no seek: a pipe, a socket, a remote object read once.

Layout this reader walks (``zip.local_walk``)::

    [ local file header · data · data descriptor? ] × n   # member by member
    [ central directory ] [ end records ]                  # after the last member

Each member is yielded with what its local header says, and its data is read through
the walk as the caller reads it. The fields only the central directory holds (mode,
host, comment, the types those decide) arrive after the last member, so the members
already yielded are updated in place then, before the pass ends; until then each has
``member_state_final`` false.
``openspec/changes/archive/2026-10-30-native-zip-reader/design.md``
§"Streaming: a forward walk over local headers" is the contract.

A seekable source never comes here:
:class:`~archivey.internal.backends.zip.reader.ZipReader` reads its directory first.
"""

from __future__ import annotations

import heapq
import io
import sys
import zlib
from array import array
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import fields, replace
from typing import BinaryIO, Literal, NamedTuple, cast

from archivey.config import AcceleratorMode, ListingLimits
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.diagnostics import DiagnosticCode, UnlistedDataContext
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.zip.aes import (
    _HMAC_LEN,
    FORWARD_READ,
    ZIP_WRONG_PASSWORD_MSG,
    WinZipAesCodecEnd,
    WinZipAesDecryptStream,
    WinZipAesForwardStream,
    WinZipAesInfo,
    local_first,
    open_winzip_aes_forward,
    open_winzip_aes_member,
    parse_winzip_aes_extra,
)
from archivey.internal.backends.zip.extras import _local_field_renames
from archivey.internal.backends.zip.local_headers import (
    _bound_offset,
    _DataBounds,
    _local_crc_stands_in,
    _local_header_confirms,
    _shifted_bound,
)
from archivey.internal.backends.zip.local_walk import (
    _CODEC_RETAIN,
    DataDescriptor,
    ForwardTail,
    LocalEntry,
    LocalHeaderWalk,
    MemberData,
    descriptor_by_crc,
)
from archivey.internal.backends.zip.methods import (
    _METHOD_DEFLATE,
    _WINZIP_AES_METHOD,
    _ZIP_MASK_COMPRESSED_PATCHED_DATA,
    _ZIP_MASK_LZMA_EOS_MARKER,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
    SMALL_MEMBER_MAX,
    inflate_whole,
)
from archivey.internal.backends.zip.parser import (
    CENTRAL_HEADER_SIZE,
    EOCD_SEARCH_WINDOW,
    EOCD_SIZE,
    CentralDirectoryWalk,
    CentralEntry,
    EndRecord,
    written_by_archive_utility,
)
from archivey.internal.backends.zip.passwords import (
    _STRONG_ENCRYPTION_MSG,
    _UNCONFIRMED_PASSWORD_FAILURE,
    _ZIP_KEYED_SETTINGS_METHODS,
    _ZIP_REJECTING_METHODS,
    _CandidateFailures,
    _is_candidate_integrity_failure,
    _is_encrypted_entry,
    _judge_by_plan,
    _password_confirm_plans,
    _try_candidate,
    _unconfirmed_resource_limit,
    _zipcrypto_check_byte,
    encryption_differences,
)
from archivey.internal.backends.zip.reader import (
    ZipReader,
    _max_members_error,
    _ZipHashes,
    _ZipLocator,
)
from archivey.internal.backends.zip.zipcrypto import (
    ZIPCRYPTO_HEADER_LEN,
    ZipCryptoDecryptStream,
    keys_after_header,
)
from archivey.internal.base_reader import (
    MAX_LINK_TARGET_BYTES,
    _apply_last_entry_wins_is_current,
)
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError
from archivey.internal.caller_stop import (
    is_interrupt,
    lost_bytes_on_interrupt,
    raised_in_call_of,
)
from archivey.internal.listing_limits import member_metadata_bytes
from archivey.internal.logs import backends as logger
from archivey.internal.overrides import override
from archivey.internal.password import unverified_data_error, wrong_password_error
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_CHUNK_BYTES,
    PASSWORD_CONFIRM_MAX_INPUT_BYTES,
    PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
    PASSWORD_CONFIRM_PREFIX_BYTES,
    PasswordConfirmVerdict,
    attempt_with_confirm,
)
from archivey.internal.salvage import emit_salvage_unavailable
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    MemberStreamParts,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs import open_codec_stream
from archivey.internal.streams.crypto import note_crypto_use
from archivey.internal.streams.decompressor_stream import DataAfterEndError
from archivey.internal.streams.streamtools import (
    OneReadEachStream,
    ReadableStream,
    read_exact,
)
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.kept import KeptBytes, read_keeping
from archivey.internal.streams.verification import (
    ask_verification_proofs,
    raise_member_level,
)
from archivey.internal.streams.verify import deferrable_failure
from archivey.internal.trailing_scan import MAX_TRAILING_SCAN
from archivey.internal.windows_reparse import (
    REPARSE_HEADER_BYTES,
    parse_reparse_data,
    reparse_payload_length,
)
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    HashAlgorithm,
    MemberType,
    Verification,
    ZipExtra,
)

# Read size when the pass reads through data nobody asked for.
_DRAIN_CHUNK = 1 << 16
#: A watch size no read reaches, for a stream whose check runs only at EOF.
_NO_END_BEFORE_EOF = sys.maxsize
#: The most ciphertext kept for an encrypted member that may be a link: twice the
#: target's cap, room for the encryption header, the AES code and a codec's framing.
#: Not a limit on what is read: a longer sized member (deflate padded with empty
#: blocks) is decrypted as the pass drains it instead under ``read_link_targets``, at
#: the cost of one key derivation, so it bounds only the bytes held until the
#: directory arrives.
_MAX_KEPT_CIPHERTEXT = 2 * MAX_LINK_TARGET_BYTES

#: Why a member's kept data was dropped (``ZipForwardReader._hold``): the pass held
#: ``max_metadata_bytes`` of short members' data, and this member's was the longest.
_DROPPED = "dropped"
_END_CHECK_STOPPED = (
    "an interrupt stopped the check at the end of a member's data part way, and "
    "the check cannot run again"
)
_SOURCE_READ_LOST = (
    "an interrupt stopped a read below the member's stream, which may have taken "
    "bytes of the source that cannot be asked for again"
)
#: What a link's read is given for data the pass knows is no reparse buffer but did
#: not keep (``ZipForwardReader._link_target_opener``).
_NOT_A_REPARSE_BUFFER = b"\0"
#: The data a member read with several possible passwords keeps to confirm one on
#: (``_PassData._confirm_password``): the compressed input a bounded confirm may take
#: (``PASSWORD_CONFIRM_MAX_INPUT_BYTES``), and room for the encryption header.
#: At most ``_CODEC_RETAIN``: a bit-3 codec member's spool can run past its data, and
#: the walk finds its descriptor among the last ``_CODEC_RETAIN`` bytes handed out
#: (a test pins it).
_CONFIRM_SPOOL = PASSWORD_CONFIRM_MAX_INPUT_BYTES + 64
#: How much of a bit-3 WinZip AES codec member's ciphertext stays out of its HMAC
#: until the descriptor says where the data ended: the walk finds the descriptor
#: among the last ``_CODEC_RETAIN`` bytes handed out and one read more, so the
#: codec's layers cannot have read further past the end than that, plus the code.
#: About 4 MiB, held on top of the walk's own window over the same bytes, so a bit-3
#: AES codec member costs twice ``_CODEC_RETAIN`` while it is read.
_AES_HOLD_BACK = _CODEC_RETAIN + FORWARD_READ + _HMAC_LEN

# A forward pass decides nothing by seeking back, and reads each member's data once.
_ZIP_FORWARD_COST = CostReceipt(
    listing_cost=ListingCost.REQUIRES_SCANNING,  # members are found by their headers
    access_cost=AccessCost.DIRECT,  # each member's data is independent
    stream_capability=StreamCapability.FORWARD_ONLY,
    solid_block_count=None,
)

# Fields the end of the pass leaves as they are: the reader's identity stamps, and
# what the base settles itself (``is_current`` when the walk ends, links when the
# listing resolves them).
_KEPT_ON_UPDATE = frozenset(
    {
        "_member_id",
        "_archive_id",
        "_diagnostics",
        "_listing_pending",
        "_link_target_unread",
        "is_current",
        "link_target_member",
        # What a read proved stays: a level never falls (verification levels).
        "_verified",
        "_verifiable",
        "_frame_unchecked",
        "_spanning_checksum",
    }
)


def _contradicts(descriptor: DataDescriptor, central: CentralEntry) -> bool:
    """Whether a data descriptor's CRC or sizes differ from the directory entry's.

    A 4-byte descriptor holds the size modulo 2**32 (its compressed size was matched
    in full). So does the directory entry of a member past 4 GiB that macOS Archive
    Utility wrote, whose compressed size the walk measured
    (``CentralDirectoryWalk``).

    A compressed size both state counts too when the data the pass measured has
    another length (``DataDescriptor.measured``): a file read takes the stated number
    of bytes, and fails."""
    file_size = descriptor.file_size
    sizes = (central.file_size, central.file_size & 0xFFFF_FFFF)
    return (
        descriptor.crc != central.crc
        or descriptor.compressed_size != central.compressed_size
        or descriptor.measured != descriptor.compressed_size
        or (
            file_size not in sizes
            and not (
                file_size & 0xFFFF_FFFF == central.file_size
                and written_by_archive_utility(central)
            )
        )
    )


def _header_disagreements(
    local: _ZipLocator, central: CentralEntry, *, crc_used: bool
) -> list[str]:
    """The fields a member's local header (its pass-time ``_raw``) and ``central``
    disagree on, out of those that decide what a read yields.

    The pass reads a member's data as its local header describes it; a file read reads
    it as the directory does. The CRC and sizes count only when the local header holds
    them (no bit 3): a data descriptor's are checked by :func:`_contradicts`. The CRC
    counts only when a read checks it (``crc_used``: not WinZip AE-2). The method does
    not count: the data the pass decoded matched the CRC and size the directory gives,
    and a file read decodes by the local method too, reporting
    ``MEMBER_LOCAL_HEADER_DIFFERS`` as the pass does. A disagreement on the encryption
    counts (:func:`encryption_differences`), as a file read refuses it too.
    """
    flags, crc = local.flags, local.crc
    compressed_size, file_size = local.compressed_size, local.file_size
    differ = encryption_differences(
        flags,
        local.method,
        local.aes,
        central.flags,
        central.method,
        parse_winzip_aes_extra(central.extra),
    )
    if not flags & _ZIP_MASK_USE_DATA_DESCRIPTOR:
        # A central CRC-32 of 0 over data against a local value is no
        # contradiction, whatever the member's type: a file or link takes the local
        # value (``_local_crc_for``), and a directory keeps no digest
        # (``DIGEST_UNVERIFIABLE``), as from a file, which never compares the two.
        if (
            crc_used
            and crc != central.crc
            and not _local_crc_stands_in(central, flags, crc)
        ):
            differ.append(f"CRC-32 {crc:08x} against {central.crc:08x}")
        if compressed_size != central.compressed_size:
            differ.append(
                f"{compressed_size} bytes stored against {central.compressed_size}"
            )
        if file_size != central.file_size:
            differ.append(f"{file_size} bytes against {central.file_size}")
    return differ


def _header_error(member: ArchiveMember, differ: list[str]) -> CorruptionError:
    return CorruptionError(
        f"ZIP member {quoted(member.name)}: its local header and its central "
        f"directory entry disagree ({', '.join(differ)}{local_first(differ)}); the data the "
        "stream held for it was read as the local header describes it, and a read "
        "that follows the directory reads it differently",
        member_name=member.name,
        source_format=ArchiveFormat.ZIP,
    )


def _descriptor_error(
    member: ArchiveMember, descriptor: DataDescriptor, central: CentralEntry
) -> CorruptionError:
    stored = descriptor.compressed_size
    if descriptor.measured != stored == central.compressed_size:
        return CorruptionError(
            f"ZIP member {quoted(member.name)}: its data is {descriptor.measured} bytes "
            f"long, but the data descriptor after it and its central directory entry "
            f"both give {stored} bytes stored",
            member_name=member.name,
            source_format=ArchiveFormat.ZIP,
        )
    return CorruptionError(
        f"ZIP member {quoted(member.name)}: the data descriptor after its data "
        f"(CRC-32 {descriptor.crc:08x}, {stored} bytes stored, "
        f"{descriptor.file_size} bytes) "
        f"differs from its central directory entry (CRC-32 {central.crc:08x}, "
        f"{central.compressed_size} bytes stored, {central.file_size} bytes); the "
        "bytes the stream held for it are not the data the directory describes",
        member_name=member.name,
        source_format=ArchiveFormat.ZIP,
    )


def _missing_error(
    member: ArchiveMember, offset: int, rejected: ArchiveyError | None = None
) -> CorruptionError:
    """The failure of a directory entry with no local entry: none at ``offset``, or
    one there that did not parse (``rejected``, chained as the cause)."""
    if rejected is None:
        return CorruptionError(
            f"ZIP central directory entry {quoted(member.name)} points to offset "
            f"{offset}, where the stream held no local header",
            member_name=member.name,
            source_format=ArchiveFormat.ZIP,
        )
    error = CorruptionError(
        f"ZIP central directory entry {quoted(member.name)} points to offset "
        f"{offset}, where the local header did not parse: {rejected.message}",
        member_name=member.name,
        source_format=ArchiveFormat.ZIP,
    )
    error.__cause__ = rejected
    return error


def _taken_by_shift_error(member: ArchiveMember, offset: int) -> CorruptionError:
    """The failure of a directory entry whose local header, where the directory puts
    it, belongs to another member, one read from its stored offset
    (``ZipForwardReader._shifted_offset``)."""
    return CorruptionError(
        f"ZIP central directory entry {quoted(member.name)} points to offset "
        f"{offset}, where the local header is another member's, one the directory "
        "places at its stored offset",
        member_name=member.name,
        source_format=ArchiveFormat.ZIP,
    )


def _without_frames(exc: ArchiveyError) -> ArchiveyError:
    """``exc`` and the errors it was raised from (``__cause__``, the reader's own
    translation chain) with no traceback, to keep for a report: a traceback keeps
    its frames and their locals alive. Each one's ``__context__`` link is dropped,
    not followed: it may be an exception the caller was handling when it drove the
    pass, whose traceback is the caller's."""
    visited: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in visited:
        visited.add(id(link))
        link.__traceback__ = None
        link.__context__ = None
        link = link.__cause__
    return exc


def _declared_reparse_buffer(header: bytes) -> int:
    """The length of a Windows reparse buffer starting with ``header``: the header
    and the payload a link tag declares. The file read reads one byte more
    (``_read_bounded_link_data``)."""
    return REPARSE_HEADER_BYTES + reparse_payload_length(header)


#: The most of a reparse buffer the pass keeps for a member it cannot yet tell is one:
#: a symlink buffer as Windows lays it out (header, name offsets, flags), with both
#: names at the target cap in UTF-16 and their terminators. A target a longer buffer
#: holds is padded or over the cap; Windows itself holds at most 16 KiB.
_MAX_REPARSE_PREFIX = REPARSE_HEADER_BYTES + 12 + 2 * (2 * MAX_LINK_TARGET_BYTES + 2)


def _tail_bound(limits: ListingLimits) -> int | None:
    """How many bytes after the members a pass holds to find the directory in.

    The most a directory within the listing limits takes (each entry's fixed header
    and its text), then four end-record search windows (64 KiB and 22 bytes each) for
    what may follow it: the end record with its comment and any bytes after them
    (the window the record is searched in), a digital signature record, a ZIP64 end
    record's extensible data, and one more for bytes between the last member and the
    directory. Past it the pass keeps the last that many bytes, for an archive that
    ends the stream, and, when a directory or end record follows the members right
    away, the first that many too, for one followed by other bytes. A directory or
    ZIP64 end record further from both is a ``ResourceLimitError``. At the default
    limits the bound is about 76 MiB, so a pass holds up to about 152 MiB here, and
    a copy of the kept tail for a moment when it joins it. ``None`` when a limit is
    off.
    """
    if limits.max_members is None or limits.max_metadata_bytes is None:
        return None
    return (
        limits.max_members * CENTRAL_HEADER_SIZE
        + limits.max_metadata_bytes
        + 4 * EOCD_SEARCH_WINDOW
    )


class _PassData:
    """One member's data in a forward pass, read once, checked when it ends.

    The caller's stream and the pass itself (when it moves on to the next header) read
    through the same object, so every byte is decoded once. When the data ends, its
    CRC and size are checked against the local header, or for a bit-3 member against
    the data descriptor that follows, and a bit-3 member's sizes and CRC are filled in
    on the member.

    A member whose data could be a symlink's target (at most
    :data:`MAX_LINK_TARGET_BYTES` decoded bytes) keeps them: the directory, which says
    whether it is a link, comes after the data. An encrypted one nobody read keeps its
    ciphertext instead (:class:`_KeptCiphertext`). Longer data keeps the start a
    Windows reparse buffer's parse reads (:attr:`reparse_prefix`), at most
    :data:`_MAX_REPARSE_PREFIX` and one byte.
    """

    # The failure found by the caller's read that returned its bytes anyway, at
    # ``PartialDataRecovery.ALL``: an overrun past the declared size
    # (``_read_chunk(trim=True)``) or the check at the end (``read``). The next read
    # raises it.
    _pending_failure: ArchiveyError | None = None
    # An overrun a read found: the bytes past the declared size were dropped, so the
    # size and CRC counted on what is left must not pass (``_finish``).
    _overran: CorruptionError | None = None
    # Decoded bytes a read that raised had taken, counted in ``_size``: the next read
    # returns them first.
    _owed = b""
    # The data was read to its end, and the source failed inside the check there
    # (``_check_at_end``): the next read runs it again before it returns anything.
    _check_due = False
    # ``PartialDataRecovery.ALL`` on the caller's handle (``return_failed_chunks``).
    _returns_failed = False
    # An interrupt stopped the check at the end of the data: every later read raises
    # this (``_stop_after_interrupt``).
    _stopped: ArchiveyUsageError | None = None

    def return_failed_chunks(self) -> None:
        """Have the caller's read that runs past the declared size return the bytes up
        to it and raise on the next read, as the verifier does at ``ALL``."""
        self._returns_failed = True

    def __init__(
        self,
        reader: ZipForwardReader,
        entry: LocalEntry,
        member: ArchiveMember,
        data: MemberData,
    ) -> None:
        self._reader = reader
        self.entry = entry
        self.member = member
        self._data = data
        self._decoded: BinaryIO | None = None
        #: Decrypted with a password that only ZipCrypto's one-byte check, or a
        #: confirm that could not reach the CRC, vouched for: a failed integrity check
        #: may be a wrong password, until ``_confirmed_after`` bytes have decoded.
        self._unconfirmed = False
        #: How many decoded bytes confirm that password; ``None`` when only the CRC
        #: can. As the file read's (``_UnconfirmedZipCryptoStream``).
        self._confirmed_after: int | None = None
        #: The stream ended inside the data (not a wrong key's short output).
        self._cut_short = False
        #: What an encrypted member's read raised, or why the start of data over the
        #: target cap was not kept (``reparse_prefix``), for its link target's read.
        self._failure: ArchiveyError | None = None
        #: The length of a reparse buffer the data declares over
        #: ``_MAX_REPARSE_PREFIX``, which the pass did not keep.
        self._overlong_buffer: int | None = None
        #: Encrypted data over the target cap that nobody read: the pass neither
        #: decrypts it nor keeps its ciphertext.
        self._unread_encrypted = False
        #: What opening the decoded stream raised: it runs once, as the decrypt
        #: stage reads its header from the data (a second try would read past it).
        self._open_error: ArchiveyError | None = None
        #: The data's bytes the open that is running has read (``_WatchedData``).
        self._opening: list[bytes] | None = None
        #: An encrypted member's ciphertext, kept by ``drain`` for a link target.
        self._kept: _KeptCiphertext | None = None
        #: ``drain`` read past an encrypted bit-3 member too long to be a link
        #: target without keeping it.
        self._too_long = False
        #: A bit-3 WinZip AES codec member's decrypt stage, which authenticates once
        #: the descriptor says where the data ended (``_finish``).
        self._aes_pass: WinZipAesForwardStream | None = None
        #: Any WinZip AES decrypt stage this member's read opened (not a confirm's
        #: trial): ``_finish`` asks it whether its code matched.
        self._aes_stage: BinaryIO | None = None
        #: The decrypt stage this member's read opened (not a confirm's trial). The
        #: codec's decoder borrows it, so this closes it after the decoder
        #: (``_close_decoded``), and after the code check a bit-3 AES member's stage
        #: makes at the end (``_finish``).
        self._owned_stage: BinaryIO | None = None
        #: Which weaker check the password was taken on, for the report when the
        #: caller's stream closes before the end; ``None`` once a confirm settled it.
        self._check: Literal["weak_open_check", "confirm_budget_exhausted"] | None = (
            "weak_open_check"
        )
        #: The kept first bytes of the data and the rest, as the confirm's winner
        #: reads them (``_confirm_password``).
        self._replay: _Replay | None = None
        #: Decoding kept ciphertext for a link target: the walk has settled it.
        self._from_kept = isinstance(data, _KeptData)
        self._crc = 0
        self._size = 0
        #: Nobody reads the data: the pass decodes it only as far as a link target or
        #: a reparse buffer can reach, taking bytes before their block's check, so a
        #: bzip2 member costs that window, not its whole first block (``skim``).
        self._skim = False
        self._capture: bytearray | None = bytearray()
        # Once the data is over the target cap: how much of its start the capture
        # keeps, for a Windows reparse buffer (``_declared_reparse_buffer``).
        self._prefix_want: int | None = None
        #: The data has ended and been checked, or the pass has moved past it.
        self.done = False
        #: The data was decoded to its end and checked (``_finish``). ``done`` without
        #: it means the decode failed part way, ``abandon`` stopped the pass, or, for
        #: a bit-3 member, the data runs on past the reparse prefix. The pass decodes
        #: one byte past the prefix (``_wants_decoded``), so data that ends there is
        #: checked, and longer data is passed by the scan unchecked
        #: (``reparse_prefix``), as the file read's bounded read stops at the prefix
        #: and gives the target.
        self._checked = False
        #: The walk has moved on: the caller's stream reads nothing more.
        self.passed = False
        #: Set when the caller read up to the end and every check passed.
        self.verified = False

    @property
    def captured(self) -> bytes | None:
        """The member's whole decoded data, when it is short enough to be a link
        target and was read to its end; else ``None``."""
        if not self.verified or self._capture is None or self._prefix_want is not None:
            return None
        return bytes(self._capture)

    @property
    def reparse_prefix(self) -> bytes | None:
        """The start of data over the target cap, as far as a Windows reparse buffer's
        parse reads it, when it was decoded that far; else ``None``.

        A link buffer's target may sit anywhere in its declared payload, up to 64 KiB,
        and data whose tag is no link's goes back to being a file whatever follows, so
        the file read reads no more than this (``_read_bounded_link_data``). Whether the
        member is a reparse point at all is only known from the directory, so the pass
        keeps no buffer longer than ``_MAX_REPARSE_PREFIX`` (``uncaptured`` says so).
        """
        capture = self._capture
        want = self._prefix_want
        if capture is None or want is None:
            return None
        if self._deferred():
            # The file read reads this prefix (the buffer and one byte) and reaches
            # the end only when the data is no longer. The pass decodes one byte past
            # the prefix (``_wants_decoded``), since only a decode that returns
            # nothing tells bit-3 data it has ended; both stop at the same place. A
            # decode that failed part way was not checked (``_checked``).
            ended = self.verified or (self._checked and self._size <= want)
        else:
            ended = self.verified or self._size >= self.entry.header.file_size
        if ended and not self.verified:
            # Read to its end and failed its check, as the file read's byte past the
            # buffer finds.
            return None
        # Data shorter than the buffer declares is all there is to parse.
        if len(capture) < want and not ended:
            return None
        return bytes(capture)

    def _over_cap(self) -> bool:
        """The local header states a size over the target cap."""
        return (
            not self._deferred() and self.entry.header.file_size > MAX_LINK_TARGET_BYTES
        )

    def _keep(self, chunk: bytes, size: int) -> None:
        """Add ``chunk``, just decoded, to what the pass keeps of the data. ``size``
        is the decoded size with ``chunk``."""
        capture = self._capture
        if capture is None:
            return
        want = self._prefix_want
        if want is None:
            if self._over_cap():
                if size < REPARSE_HEADER_BYTES:
                    capture += chunk
                    return
            elif size <= MAX_LINK_TARGET_BYTES:
                capture += chunk
                return
            # Over the cap: only a reparse buffer's start stays. Its header is in
            # what was kept and this chunk.
            head = bytes(capture[:REPARSE_HEADER_BYTES])
            head += chunk[: REPARSE_HEADER_BYTES - len(head)]
            declared = _declared_reparse_buffer(head)
            if declared > _MAX_REPARSE_PREFIX:
                # The member's own bytes say how much the pass keeps of every such
                # member until the directory comes, so no more than a target within
                # the cap needs. The length alone is kept: the message is built only
                # if the directory makes the member a link.
                self._capture = None
                self._overlong_buffer = declared
                return
            want = self._prefix_want = declared + 1
            del capture[want:]
        room = want - len(capture)
        if room > 0:
            capture += chunk[:room]

    def _wants_prefix(self) -> int:
        """How many more decoded bytes the capture wants, to tell a target or a reparse
        buffer's start."""
        capture = self._capture
        if capture is None:
            return 0
        if self._prefix_want is not None:
            return max(0, self._prefix_want - len(capture))
        if self._deferred():
            # No size to go by: the data is within the target cap only if it ends
            # by the byte past it.
            return max(0, MAX_LINK_TARGET_BYTES + 1 - self._size)
        # ``drain`` asks a sized member only of data over the cap.
        return max(0, REPARSE_HEADER_BYTES - self._size)

    def _wants_decoded(self) -> int:
        """How many more decoded bytes ``drain`` takes of bit-3 codec data: what the
        capture wants, then one byte past a reparse prefix. The prefix is the buffer
        and one byte, all the file read reads; it checks data no longer than that
        (``reparse_prefix``). Bit-3 data has no size, so the pass learns that it ended
        there only from a decode past the prefix that returns nothing."""
        want = self._wants_prefix()
        if want or self._capture is None or self._prefix_want is None:
            return want
        return max(0, self._prefix_want + 1 - self._size)

    def _deferred(self) -> bool:
        return self.entry.deferred

    def _runs_on(self) -> bool:
        """The data has no end of its own: only the codec finds it (bit 3). Kept
        ciphertext ends where the walk's scan found the data's end."""
        return self._deferred() and self._method() != 0 and not self._from_kept

    def _method(self) -> int:
        """The compression method, under WinZip AES the one its extra field names."""
        aes = cast("_ZipLocator", self.member._raw).aes
        return self.entry.header.method if aes is None else aes.actual_method

    def skim(self) -> None:
        """Decode the data, if nothing has opened its decoder yet, only as a pass that
        nobody reads it for does: each byte as the codec makes it, before its check
        (``StreamConfig.bounded_unchecked_read``). What decides anything from those
        bytes is checked anyway or cannot be a link: data within the target cap is
        decoded to its end, where its CRC is checked; a reparse prefix that stops
        short of the end is data longer than the buffer it declares, which no parse
        takes for a link (``parse_reparse_data``)."""
        if self._decoded is None and self._open_error is None:
            self._skim = True

    def _open_decoded(self) -> BinaryIO:
        if self._decoded is not None:
            return self._decoded
        if self._open_error is not None:
            raise self._open_error
        taken = self._opening = []
        try:
            decoded = self._open_decoded_once()
            if self._method() != 0:
                # A codec member's decoded bytes are drawn here, not by the caller's
                # stream (``_open_member``), so a drain past a member nobody read
                # draws them too.
                decoded = self._reader._budget_drawn(decoded, stage=True)
            self._decoded = decoded
        except ArchiveyError as exc:
            self._open_error = exc
            raise
        except BaseException:
            # The source failed inside the encryption header, the confirm's bytes or
            # the codec's: the next read opens again, from the same bytes.
            self._close_stage()
            self._aes_pass = self._aes_stage = self._replay = None
            self._data.give_back(b"".join(taken))
            raise
        finally:
            self._opening = None
        return self._decoded

    def _open_decoded_once(self) -> BinaryIO:
        member = self.member
        header = self.entry.header
        reader = self._reader
        # The walk drains a member nobody read through this decoder too: a member
        # whose method the policy excludes is refused here, and the drain skips its
        # data undecoded as it skips any member it cannot decode.
        reader._check_member_method(member)
        if header.flags & _ZIP_MASK_COMPRESSED_PATCHED_DATA:
            raise UnsupportedFeatureError(
                "ZIP compressed patched data (general-purpose bit 5) is not supported",
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        loc = member._raw
        assert isinstance(loc, _ZipLocator)
        method = self._method()
        deferred = self._deferred()
        if deferred and method == 14 and not header.flags & _ZIP_MASK_LZMA_EOS_MARKER:
            raise UnsupportedFeatureError(
                "A ZIP LZMA member with no end-of-stream marker and its sizes in a "
                "data descriptor cannot be read from a source that cannot seek: "
                "nothing marks where its data ends",
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        if _is_encrypted_entry(header.flags, header.method):
            keyed = loc.aes is None and method in _ZIP_KEYED_SETTINGS_METHODS
            return self._decrypted(
                loc, lambda source: self._decode(loc, source, keyed=keyed)
            )
        if method == 0:
            return self._data
        return self._decode(loc, _WatchedData(self._data, self), keyed=False)

    def _decode(
        self,
        loc: _ZipLocator,
        source: BinaryIO,
        *,
        keyed: bool,
        note_limit: bool = True,
    ) -> BinaryIO:
        """``source`` (the member's data, decrypted) through its codec. A sized,
        unencrypted deflate member of at most ``SMALL_MEMBER_MAX`` bytes is inflated
        whole by ``inflate_whole`` instead, and anything it doubts is replayed into
        the codec.

        ``keyed``: ZipCrypto decrypted the codec's settings, so settings a wrong key
        could produce read as corruption, and a decoder limit they trip may be a
        wrong password's doing. ``note_limit``: say so on that limit's error; a
        candidate's probe leaves it raw, for the attempt to note once.
        """
        member = self.member
        header = self.entry.header
        reader = self._reader
        method = self._method()
        deferred = self._deferred()
        if method == 0:
            return source
        # A small member skips the codec layer, as the file reader's
        # ``_speculative_small_member`` does. Not for a bit-3 member: its data has no
        # stated end to read whole. Not for an encrypted one (ZipCrypto or AES). Not
        # under rapidgzip ``ON``: a caller who names it gets it, or the error that says
        # it is missing (DR-11), and only the codec layer makes that choice. Not under
        # ``NATIVE_DECODERS``: the codec layer decodes in a child process. A doubt
        # changes nothing the caller sees: nothing has reached them yet, and ``_Replay``
        # hands the codec layer the same bytes.
        if (
            method == _METHOD_DEFLATE
            and not deferred
            and not _is_encrypted_entry(header.flags, header.method)
            and 0 <= header.compressed_size <= SMALL_MEMBER_MAX
            and 0 <= header.file_size <= SMALL_MEMBER_MAX
            and reader._member_decoder_config.use_rapidgzip is not AcceleratorMode.ON
            and not reader._member_decoder_config.natives.isolated
        ):
            raw = source.read(header.compressed_size)
            data = inflate_whole(raw, method, header.file_size)
            if data is not None:
                return io.BytesIO(data)
            # A doubt: the codec layer decodes it from the bytes already read.
            source = _Replay(raw, source)
        codec = reader._member_codec(
            method,
            member.name,
            suffix=" under WinZip AES" if loc.aes is not None else "",
        )
        size = None if deferred else header.file_size
        # A sized member's data is its codec's input exactly, so a byte after the
        # codec's end is refused as from a file (DR-3). A bit-3 member's data runs on
        # into the descriptor, so there the same refusal is how its end is found.
        config = replace(
            reader._stream_config,
            expected_decompressed_size=size,
            refuse_input_after_end=True,
            seekable=False,
            bounded_unchecked_read=self._skim,
        )
        try:
            params = reader._member_codec_params(
                loc, source, method=method, size=size, keyed=keyed
            )
        except ResourceLimitError as exc:
            # The LZMA or PPMd settings a ZipCrypto key decrypted ask for more than
            # the cap: the password may be wrong, or the size real (as from a file).
            # Only the settings are read here, no decoder is built, so this is never
            # a ResourceUnavailableError, which the decode below lets through.
            if not keyed or not note_limit:
                raise
            noted = _unconfirmed_resource_limit(exc)
            reader._stamp_error_context(noted, member.name)
            raise noted from exc
        if deferred:
            # The input goes on past the member. PPMd holds a sized member's input
            # until it is all in, so without a size it is fed in pieces, in a child
            # process. Shrink, which has no end marker, refuses such a member. The
            # other codecs decode as input arrives and do not ask.
            params = replace(params, input_runs_on=True)
            # The data reads ahead in small steps (``MemberData._read_ahead``),
            # which a ``BufferedReader`` in front of the decoder would fill.
            source = OneReadEachStream(source)
        return open_codec_stream(
            codec,
            source,
            config=config,
            params=params,
            seekable=False,
            collector=reader._diagnostics_collector,
        )

    def _decrypted(
        self, loc: _ZipLocator, decode: Callable[[BinaryIO], BinaryIO]
    ) -> BinaryIO:
        """The member's decoded data (``decode`` over its plaintext), decrypted from its
        data as the pass reads it.

        One possible password is taken on its cheap check (ZipCrypto's check byte,
        WinZip AES's ``pw_verify``), as from a file; the CRC or the HMAC at the end is
        the real test (``_unconfirmed``). Several are judged by a bounded confirm on
        the first bytes of the data, which the pass keeps to replay to the winner
        (``_confirm_password``). Its header is read once, so a second candidate could
        not start over without them.

        A bit-3 member's data has no size to decrypt by. A STORED one's ends where
        the walk's scan finds its descriptor, on the ciphertext, as does a codec
        one's kept by ``drain``; a codec one's read from the walk where the decrypted
        codec ends, and the AES code is checked once the descriptor says where that
        was (``_finish``).
        """
        reader = self._reader
        member = self.member
        if loc.strong_encryption:
            raise UnsupportedFeatureError(
                _STRONG_ENCRYPTION_MSG,
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        if loc.aes is None and self.entry.header.method == 99:
            raise UnsupportedFeatureError(
                "ZIP compression method 99 without a valid WinZip AES (0x9901) "
                "extra field",
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        raw = _WatchedData(self._data, self)
        if reader._passwords.is_ambiguous():
            return self._confirm_password(loc, raw, decode)
        decrypted = reader._finish_password_attempt(
            member,
            lambda: reader._passwords.attempt(
                member, lambda password: self._stage(loc, raw, password)
            ),
            ambiguous_holder=None,
        )
        self._unconfirmed = loc.aes is None
        self._confirmed_after = self._prefix_that_confirms()
        self._check = "weak_open_check"
        return self._decode_stage(decrypted, decode)

    def _decode_stage(
        self, stage: BinaryIO, decode: Callable[[BinaryIO], BinaryIO]
    ) -> BinaryIO:
        """``decode`` over the decrypt ``stage`` this member's read opened.

        A sized WinZip AES stage under a codec leaves its HMAC to the member's end,
        as from a file (:class:`WinZipAesCodecEnd`): the codec reads ahead, and can
        take the whole ciphertext to answer the first read. The verdict is deferred
        before the codec opens, which can read the start of the data. A bit-3 one's
        is checked once the descriptor says where the data ended (``_finish``).
        """
        if not isinstance(stage, WinZipAesDecryptStream) or self._method() == 0:
            return decode(stage)
        stage.defer_verdict()
        return WinZipAesCodecEnd(decode(stage), stage)

    def _stage(
        self,
        loc: _ZipLocator,
        raw: BinaryIO,
        password: bytes,
        *,
        probe: bool = False,
        ends_with_data: bool | None = None,
    ) -> BinaryIO:
        """The decrypt stage over ``raw`` for ``password``; raises the wrong-password
        ``EncryptionError`` when its cheap check fails.

        ``probe``: a confirm's trial, which leaves this member's state alone.
        ``ends_with_data``: ``raw`` ends where the data does (by default, unless the
        data runs on into what follows it).
        """
        reader = self._reader
        member = self.member
        header = self.entry.header
        deferred = self._deferred()
        if ends_with_data is None:
            # A bit-3 STORED member's data, or kept ciphertext, ends where its
            # ciphertext does.
            ends_with_data = not self._runs_on()
        aes = loc.aes
        if aes is not None:
            excluded = self._reader._stream_config.excluded_libraries
            if not deferred:
                stage = open_winzip_aes_member(
                    raw,
                    aes=aes,
                    password=password,
                    compress_size=header.compressed_size,
                    excluded=excluded,
                )
                note_crypto_use(reader._usage)
                if not probe:
                    self._aes_stage = self._owned_stage = stage
                return stage
            forward = open_winzip_aes_forward(
                raw,
                aes=aes,
                password=password,
                hold_back=None if ends_with_data else _AES_HOLD_BACK,
                excluded=excluded,
            )
            note_crypto_use(reader._usage)
            if not probe:
                self._aes_stage = self._owned_stage = forward
                if not ends_with_data:
                    self._aes_pass = forward
            return forward
        # Inside the attempt, so a missing password is reported first, as from a
        # file.
        if not deferred and header.compressed_size < ZIPCRYPTO_HEADER_LEN:
            raise CorruptionError(
                "ZipCrypto member too short for its encryption header "
                f"({header.compressed_size} < {ZIPCRYPTO_HEADER_LEN})",
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        head = read_exact(raw, ZIPCRYPTO_HEADER_LEN)
        if len(head) != ZIPCRYPTO_HEADER_LEN:
            # Only a bit-3 member gets here: a sized one's data raises
            # TruncatedError itself when the stream ends inside it. A codec one's
            # data runs on to the end of the stream; a STORED one's scan found the
            # descriptor first, so the data is whole and short.
            if not ends_with_data:
                raise TruncatedError(
                    "ZIP stream ends inside the encryption header of "
                    f"member {quoted(member.name)}",
                    archive_name=reader._archive_name,
                    member_name=member.name,
                    source_format=ArchiveFormat.ZIP,
                )
            raise CorruptionError(
                "ZipCrypto member too short for its encryption header "
                f"({len(head)} < {ZIPCRYPTO_HEADER_LEN})",
                archive_name=reader._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        keys, check = keys_after_header(
            password, head, reader._stream_config.excluded_libraries
        )
        if check != _zipcrypto_check_byte(loc):
            raise wrong_password_error(ZIP_WRONG_PASSWORD_MSG)
        # The length bounds seeks only, and nothing seeks a pass.
        length = max(0, header.compressed_size - ZIPCRYPTO_HEADER_LEN)
        decrypted = ZipCryptoDecryptStream(raw, keys, length=length)
        if not probe:
            self._owned_stage = decrypted
        return decrypted

    def _confirm_password(
        self,
        loc: _ZipLocator,
        raw: BinaryIO,
        decode: Callable[[BinaryIO], BinaryIO],
    ) -> BinaryIO:
        """Pick among several possible passwords, as the file read does, on the data's
        first ``_CONFIRM_SPOOL`` bytes.

        Each candidate that passes its cheap check decrypts and decodes those bytes
        (``_probe``): a CRC or HMAC reached in them confirms it, a codec's rejection or
        a mismatch rejects it, and anything else leaves it inconclusive. The data goes
        by once, so the walk to the end the file read takes to tell several
        inconclusive candidates apart is not available: the first of them wins, and
        its CRC or HMAC at the end is the test, as for one password. The kept bytes
        are replayed in front of the rest of the data for the winner.
        """
        reader = self._reader
        member = self.member
        spool = read_exact(raw, _CONFIRM_SPOOL)
        # The data ended inside the kept bytes: they are all of it.
        whole = self._ends_in(spool, raw)
        failures = _CandidateFailures()
        survivors = 0
        # Per candidate, the data length a WinZip AES code matched over in the kept
        # bytes.
        proven: dict[bytes, int] = {}

        def probe(password: bytes) -> tuple[bytes, PasswordConfirmVerdict]:
            nonlocal survivors
            verdict = self._probe(loc, spool, whole, password, failures, proven)
            survivors += 1
            return password, verdict

        password, verdict = reader._finish_password_attempt(
            member,
            lambda: attempt_with_confirm(reader._passwords, member, probe, None),
            ambiguous_holder=failures.ambiguous,
            failure_is_damage=loc.aes is not None,
            limit_holder=failures.limits,
        )
        confirmed = verdict is PasswordConfirmVerdict.CONFIRMED
        # As with one password: what the confirm could not settle, the caller's reads
        # do. The first of several survivors may be the wrong one however far it
        # decodes, so its failure stays ambiguous.
        self._unconfirmed = loc.aes is None and not confirmed
        self._confirmed_after = self._prefix_that_confirms() if survivors == 1 else None
        self._check = None if confirmed else "confirm_budget_exhausted"
        self._replay = _Replay(spool, raw)
        stage = self._stage(loc, self._replay, password)
        proven_len = proven.get(password) if confirmed else None
        if proven_len is not None:
            # The winner's code matched over the data, which ended inside the kept
            # bytes the stage now reads again: checking it again proves nothing new.
            assert isinstance(stage, WinZipAesForwardStream)
            stage.carry_proof(proven_len)
        return self._decode_stage(stage, decode)

    def _prefix_that_confirms(self) -> int | None:
        """The decoded length that confirms a ZipCrypto password only a weak check
        vouched for, by the file read's rule (davi, 2026-12-03): the confirm's prefix of
        a longer member whose codec rejects a wrong key. A bit-3 member's length is not
        known yet: one that turns out to end with the prefix has only its CRC, which
        ``_as_read_failure`` allows for."""
        if self._method() not in _ZIP_REJECTING_METHODS:
            return None
        if (
            not self._deferred()
            and self.entry.header.file_size <= PASSWORD_CONFIRM_PREFIX_BYTES
        ):
            return None
        return PASSWORD_CONFIRM_PREFIX_BYTES

    def _ends_in(self, spool: bytes, raw: BinaryIO) -> bool:
        """Whether the member's data ended inside ``spool``, read from ``raw``."""
        if len(spool) < _CONFIRM_SPOOL:
            # A short read is the data's end, except for a bit-3 codec member, whose
            # data runs on: there it is the stream's.
            return not self._runs_on()
        if self._deferred():
            return False
        return len(spool) >= self.entry.header.compressed_size

    def _probe(
        self,
        loc: _ZipLocator,
        spool: bytes,
        whole: bool,
        password: bytes,
        failures: _CandidateFailures,
        proven: dict[bytes, int],
    ) -> PasswordConfirmVerdict:
        """Judge one candidate on the kept bytes; never ``REJECTED``, which raises
        the error that rejects the candidate instead. A bit-3 WinZip AES candidate
        whose code matched over the kept bytes enters ``proven`` with the data
        length it covered."""
        view = _SpoolView(spool)
        # The kept bytes stop short of the data's end, or of the stream's.
        partial = not whole and len(spool) == _CONFIRM_SPOOL

        def ran_out() -> bool:
            # A read reached the kept bytes' end before the data's: what ended
            # there is not the key's doing.
            return view.ended and partial

        aes = loc.aes
        keyed = aes is None and self._method() in _ZIP_KEYED_SETTINGS_METHODS
        deferred = self._deferred()
        # A wrong key raises its EncryptionError from the stage, before the trial can
        # mistake a damaged header for garbage.
        body = self._stage(loc, view, password, probe=True, ends_with_data=whole)

        def judge(decoded: BinaryIO) -> PasswordConfirmVerdict:
            if deferred:
                return self._judge_deferred(decoded, body, view, spool, whole, ran_out)
            return self._judge_sized(decoded, aes, ran_out)

        try:
            verdict = _try_candidate(
                body,
                decode=lambda stage: self._decode(
                    loc, stage, keyed=keyed, note_limit=False
                ),
                track=self._reader._track_decompressed,
                judge=judge,
                failures=failures,
                keyed_settings=keyed,
                is_aes=aes is not None,
                # A bit-3 member's local header declares no size to hold it to.
                size=None if deferred else self.entry.header.file_size,
                # As the member's own read judges it: a stream cut inside the data
                # is damage, whichever key read it.
                payload_complete=lambda: not self._cut_short,
                ran_out=ran_out,
            )
        finally:
            # The stage the trial's decoder borrowed.
            body.close()
        if (
            verdict is PasswordConfirmVerdict.CONFIRMED
            and isinstance(body, WinZipAesForwardStream)
            and (proven_len := body.proven_length()) is not None
        ):
            proven[password] = proven_len
        return verdict

    def _judge_sized(
        self,
        decoded: BinaryIO,
        aes: WinZipAesInfo | None,
        ran_out: Callable[[], bool],
    ) -> PasswordConfirmVerdict:
        """The file read's plan (:func:`_password_confirm_plans`) for a member whose
        local header states its size and CRC: the CRC when it is within the budget,
        else the codec's rejection; under WinZip AES the code at the end when the plan
        would walk there anyway."""
        header = self.entry.header
        size = header.file_size
        if aes is None and self._method() == 0:
            # As the file read's CRC pass over a STORED member: the body the
            # header's compressed size holds, whatever size it declares.
            size = max(0, header.compressed_size - ZIPCRYPTO_HEADER_LEN)
        # A directory's conventional zero CRC, or AE-2's, is no digest to confirm
        # on, as the file read's anchor (``_member_crc_anchor``) is not.
        anchor = (
            header.crc if self._crc_is_digest(header.crc, header.file_size) else None
        )
        plan, to_hmac, _full = _password_confirm_plans(
            size, method=self._method(), crc_anchor=anchor, is_aes=aes is not None
        )
        return _judge_by_plan(decoded, plan, to_hmac=to_hmac, input_exhausted=ran_out)

    def _judge_deferred(
        self,
        decoded: BinaryIO,
        body: BinaryIO,
        view: _SpoolView,
        spool: bytes,
        whole: bool,
        ran_out: Callable[[], bool],
    ) -> PasswordConfirmVerdict:
        """A bit-3 member's size and CRC follow its data, so only a member that ends
        inside the kept bytes can be confirmed: by the AES code when the stage ends
        with the data, or after a codec's end by the descriptor in the kept bytes
        that states the decoded size (and CRC, but for AE-2), which says where the
        code is; else by the descriptor's CRC, the one the walk found there (a
        STORED member's scan, kept ciphertext) or, after a codec's end, one in the
        kept bytes that states the decoded CRC and size. Otherwise the codec's
        rejection is the one signal, as for a sized member past the budget.

        A STORED member that the kept bytes hold whole is read to its end, as the
        sized one is (``_judge_sized``): it has no codec for the budget to judge, and
        its check is in reach."""
        aes = cast("_ZipLocator", self.member._raw).aes
        crc = 0
        got = 0
        budget = (
            len(spool)
            if whole and self._method() == 0
            else PASSWORD_CONFIRM_PREFIX_BYTES
        )
        codec_ended = False
        while got <= budget:
            try:
                chunk = decoded.read(
                    min(PASSWORD_CONFIRM_CHUNK_BYTES, budget + 1 - got)
                )
            except DataAfterEndError:
                # The codec ended and its input goes on: the descriptor is next.
                codec_ended = True
                break
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
            got += len(chunk)
        # The codec's own end stands even when its read-ahead reached the kept
        # bytes' end.
        if got > budget or (ran_out() and not codec_ended):
            return PasswordConfirmVerdict.INCONCLUSIVE
        if aes is not None and whole:
            # The stage ends with the data, and the read that found the end checked
            # the code.
            return PasswordConfirmVerdict.CONFIRMED
        if aes is not None:
            # An AE-2 member's descriptor stores no CRC: zero.
            found = descriptor_by_crc(
                spool,
                crc=0 if self._ae2() else crc,
                file_size=got,
                base=0,
                zip64=self.entry.zip64,
                at_end=False,
            )
            if found is None:
                return PasswordConfirmVerdict.INCONCLUSIVE
            at, descriptor = found
            assert isinstance(body, WinZipAesForwardStream)
            try:
                body.authenticate_end(
                    descriptor.compressed_size, spool[view.consumed : at]
                )
            except CorruptionError:
                return PasswordConfirmVerdict.REJECTED
            return PasswordConfirmVerdict.CONFIRMED
        if self._ae2():
            # No CRC.
            return PasswordConfirmVerdict.INCONCLUSIVE
        if whole:
            descriptor = self._data.found_descriptor
            if descriptor is None:
                return PasswordConfirmVerdict.INCONCLUSIVE
            if crc != descriptor.crc:
                return PasswordConfirmVerdict.REJECTED
            if got < PASSWORD_CONFIRM_MIN_VERIFIED_BYTES:
                # A CRC over so few bytes rejects, and cannot confirm.
                return PasswordConfirmVerdict.INCONCLUSIVE
            return PasswordConfirmVerdict.CONFIRMED
        if got < PASSWORD_CONFIRM_MIN_VERIFIED_BYTES:
            return PasswordConfirmVerdict.INCONCLUSIVE
        # A codec ended inside the kept bytes, which run on past the data. A wrong
        # key's garbage that a codec ends early states no descriptor after it.
        found = descriptor_by_crc(
            spool,
            crc=crc,
            file_size=got,
            base=0,
            zip64=self.entry.zip64,
            at_end=False,
        )
        if found is None:
            return PasswordConfirmVerdict.INCONCLUSIVE
        return PasswordConfirmVerdict.CONFIRMED

    def read(self, n: int) -> bytes:
        """Up to ``n`` decoded bytes; ``b""`` once the data has ended and checked.

        The read that reaches the end raises ``CorruptionError`` when the data fails
        its CRC or size check, or for a ZipCrypto member the password may be wrong,
        the ``EncryptionError`` that says so, as from a file. A member whose local
        header states its size reaches the end with the read that reaches that size:
        it probes one byte past it, so the bytes of that read are withheld when the
        check fails (ADR 0014), or at ``PartialDataRecovery.ALL`` returned, with the
        next read raising, as the file read's verifier does."""
        try:
            if self._stopped is not None:
                raise self._stopped
            if self._check_due:
                self._check_at_end()
            owed = self._owed
            if not owed:
                return self._read_on(n)
            from_owed = n <= len(owed) or self.done
            try:
                if from_owed:
                    self._owed = owed[n:]
                    return owed[:n]
                self._owed = b""
                return owed + self._read_on(n - len(owed))
            except BaseException as exc:
                if from_owed:
                    # Only an interrupt raises here: the bytes are still owed.
                    self._owed = owed
                elif self._owed is not owed and (
                    # A verdict on the data withholds them; an interrupt does not.
                    not self.done or is_interrupt(exc)
                ):
                    self._owed = owed + self._owed
                raise
        except ArchiveyError as exc:
            failure = self._as_read_failure(exc)
            if self._encrypted():
                self._failure = failure
            if failure is exc:
                raise
            raise failure from exc

    def _read_on(self, n: int) -> bytes:
        """``read(n)`` past the bytes owed."""
        self._open_unless_done(n)
        need = self._to_confirm()
        if not 0 < need < n:
            return self._read_part(n)
        # Up to the confirm point on its own, so damage further on, in the same call, is
        # known to come after it, as the file read splits it.
        head = b""
        try:
            head = self._read_part(need)
            if len(head) < need:
                return head
            return head + self._read_part(n - need)
        except BaseException as exc:
            # A verdict on the data withholds the bytes; an interrupt does not.
            if head and (not self.done or is_interrupt(exc)):
                self._owed = head + self._owed
            raise

    def _open_unless_done(self, n: int) -> None:
        if n and not self.done:
            self._open_decoded()

    def _to_confirm(self) -> int:
        """How many more bytes decode before the password counts as confirmed; 0 when
        nothing is left to confirm that way."""
        if not self._unconfirmed or self._confirmed_after is None:
            return 0
        return max(0, self._confirmed_after - self._size)

    def _read_part(self, n: int) -> bytes:
        """One read of the decoder, and the member's checks when it reaches the end."""
        pending = self._pending_failure
        if pending is not None:
            self._pending_failure = None
            raise pending
        chunk = b""
        try:
            chunk = self._read_chunk(n, trim=self._returns_failed)
            if self.done or (chunk and not self._reached_declared_size()):
                return chunk
            self._owed = chunk
            self._check_due = True
            self._check_at_end()
            self._owed = b""
            return chunk
        except BaseException as exc:
            if chunk and is_interrupt(exc):
                # The chunk is counted, and the caller has not received it.
                self._owed = chunk
            raise

    def _check_at_end(self) -> None:
        """Run the member's checks once its data was read to the end. ``_owed`` holds
        the read's bytes: they are withheld for good by a verdict on the data, kept for
        the next read by any other error, and at ``PartialDataRecovery.ALL`` returned
        by this read, with the verdict kept for the next one."""
        if self.done:
            # The check gave its answer, and an interrupt stopped the call before
            # it could say so (``_finish``).
            self._check_due = False
            return
        try:
            if self._owed and self._reached_declared_size():
                # The byte past the size: the codec's overrun check, and where an AES
                # stage checks its code.
                self._read_chunk(1)
            self._finish(raise_mismatch=True)
        except ArchiveyError as exc:
            if not deferrable_failure(exc):
                raise
            self._check_due = False
            if self._owed and self._returns_failed:
                self._pending_failure = exc.with_traceback(None)
                return
            self._owed = b""
            raise
        self._check_due = False

    def _reached_declared_size(self) -> bool:
        """The data's local header states its size, and the reads reached it. A
        failure a read returned its bytes past (``_pending_failure``) is raised
        first."""
        return (
            not self._deferred()
            and self._pending_failure is None
            and self._size >= self.entry.header.file_size
        )

    def _encrypted(self) -> bool:
        header = self.entry.header
        return _is_encrypted_entry(header.flags, header.method)

    def _as_read_failure(self, exc: ArchiveyError) -> ArchiveyError:
        """``exc`` as the caller sees it: under ZipCrypto, a failed integrity check
        may be a wrong password, and the error says so, as from a file, until enough
        of the data has decoded to confirm the password (``_confirmed_after``)."""
        confirmed_after = self._confirmed_after
        if (
            confirmed_after is not None
            and self._size >= confirmed_after
            # Bit-3 data that ended right there fits the prefix: only its CRC can tell.
            and not (self._size == confirmed_after and self._deferred() and self.done)
        ):
            return exc
        if self._unconfirmed and _is_candidate_integrity_failure(
            exc, payload_complete=lambda: not self._cut_short
        ):
            failure = unverified_data_error(_UNCONFIRMED_PASSWORD_FAILURE)
            failure.__cause__ = exc
            return failure
        return exc

    def _read_chunk(self, n: int, *, trim: bool = False) -> bytes:
        """Up to ``n`` decoded bytes, or ``b""`` once the codec or the data ends.

        A chunk that runs past the declared size raises ``CorruptionError``. With
        ``trim`` (the caller's read at ``PartialDataRecovery.ALL``), it returns the
        bytes up to the declared size first, when there are any, and keeps the error
        for the next read, as the file read's verifier does at that level."""
        if self.done or n == 0:
            return b""
        assert n > 0, "callers ask for a number of bytes"
        decoded = self._open_decoded()
        declared = None if self._deferred() else self.entry.header.file_size
        if declared is not None:
            # Nothing past the declared size and one byte is decoded: that byte is
            # the overrun, refused as the file read refuses it. The raise below
            # keeps ``_size`` at or under ``declared``, so this asks for one at least.
            n = min(n, declared + 1 - self._size)
        # The count before this chunk, and what the pass kept: the lines below set
        # each from these, so the interrupt arm can run them again.
        crc, size = self._crc, self._size
        capture = self._capture
        kept = (-1 if capture is None else len(capture), self._prefix_want)
        raw: bytes | None = None
        try:
            try:
                raw = decoded.read(n)
            except DataAfterEndError:
                if not self._deferred():
                    raise
                # The codec ended and its input goes on: the descriptor is next.
                raw = b""
            return self._count_chunk(raw, crc, size, declared, trim)
        except BaseException as exc:
            if raw and is_interrupt(exc):
                self._recount_after_interrupt(raw, crc, size, declared, capture, kept)
            elif (
                raw is None
                and self._stopped is None
                and lost_bytes_on_interrupt(exc)
                and raised_in_call_of(exc, decoded)
            ):
                # Raised under the decoder's read: a layer there (the decoder, its
                # byte count, the walk, the pipe) may have taken bytes it did not
                # pass on, and none of them can ask the pipe again. Reading on
                # would call sound data cut or damaged.
                self._stop_after_interrupt(_SOURCE_READ_LOST)
            raise

    def _count_chunk(
        self, chunk: bytes, crc: int, size: int, declared: int | None, trim: bool
    ) -> bytes:
        """Count ``chunk``, just decoded after ``size`` bytes whose CRC is ``crc``,
        and return the part of it within the declared size."""
        if declared is not None and size + len(chunk) > declared:
            # The file read's verifier words it (``streams/verify.py``); the
            # ``_fixtures()`` table in ``test_zip_pipe_encrypted.py`` compares them.
            error = _overrun_error(declared)
            chunk = chunk[: declared - size]
            # What was counted stops at the declared size: it must not pass
            # (``_finish``).
            self._overran = error
            if not (trim and chunk):
                raise error
            self._pending_failure = error
        if chunk:
            # ``_keep`` first and ``_size`` last: ``_recount_after_interrupt`` reads
            # a capture that moved with a ``_size`` that did not as a keep that was
            # stopped part way, and a ``_size`` that moved as a chunk fully counted.
            self._keep(chunk, size + len(chunk))
            self._crc = zlib.crc32(chunk, crc)
            self._size = size + len(chunk)
        return chunk

    def _recount_after_interrupt(
        self,
        chunk: bytes,
        crc: int,
        size: int,
        declared: int | None,
        capture: bytearray | None,
        kept: tuple[int, int | None],
    ) -> None:
        """Count ``chunk`` after an interrupt (Ctrl-C) stopped the read that decoded
        it, and owe it to the next read (``_owed``).

        The interrupt can land after the decoder gave the chunk and before it was
        counted. The chunk has left a source that cannot seek, so dropping it would
        make the next read return the bytes after it, and the member's CRC fail on
        sound data.
        """
        if declared is not None and size + len(chunk) > declared:
            chunk = chunk[: declared - size]
            if self._overran is None:
                self._overran = _overrun_error(declared)
            # After the bytes owed, the next read raises it.
            self._pending_failure = self._overran
        if not chunk:
            return
        now = (
            -1 if self._capture is None else len(self._capture),
            self._prefix_want,
        )
        if self._capture is capture and now == kept:
            self._keep(chunk, size + len(chunk))
        elif self._size != size + len(chunk):
            # Stopped while the pass was keeping the chunk: what it kept may lack
            # a part of it, so it keeps nothing of this member.
            self._capture = None
        self._crc = zlib.crc32(chunk, crc)
        self._size = size + len(chunk)
        self._owed = chunk + self._owed

    def _finish(self, *, raise_mismatch: bool) -> CorruptionError | None:
        """Settle the data and check what was read against the header or descriptor.

        A mismatch is the caller's to see when the caller read the data; data the
        pass read past on its own is not checked for the caller, as a skipped member
        is not in the seekable read, and only loses its kept bytes. Returns the
        mismatch it did not raise.

        An error of the source's own while the data is settled leaves everything as it
        was, so the check can run again (``_check_at_end``).
        """
        checked = False
        try:
            mac_error = self._authenticate_sized_stage()
            error = self._check_end(raise_mismatch=raise_mismatch, mac_error=mac_error)
            checked = True
            self._end()
            return error
        except ArchiveyError as exc:
            if not from_source_callback(exc):
                self._end()
            raise
        except BaseException as exc:
            if lost_bytes_on_interrupt(exc):
                if checked:
                    # The check gave its answer: only the bookkeeping was stopped.
                    self._end()
                else:
                    self._stop_after_interrupt()
            raise

    def _stop_after_interrupt(self, why: str = _END_CHECK_STOPPED) -> None:
        """Give the member up after an interrupt (Ctrl-C) that left the walk in a
        place nobody knows. By default: it stopped the member's end check part way.
        The check reads past the data (a descriptor, an AES code) and settles the
        walk, and nobody knows how far it got, so it cannot run again: a second run
        would report sound data as damaged. Every later read raises, and so does
        the walk, unless it had already found the data's end."""
        # The type every later read of a pipe raises after a read that may have
        # taken bytes with it (member-streams.md, section 3; the TAR walk's too).
        error = ArchiveyUsageError(
            f"Cannot read on in this ZIP archive: {why}. Open the archive again."
        )
        self._stopped = error
        self._check_due = False
        self._owed = b""
        self.done = True
        self._data.stop_walk(error)

    def _end(self) -> None:
        """The data was read to its end and its check gave an answer."""
        self.done = True
        self._checked = True
        # Only now: a bit-3 WinZip AES member's stage checks its code in ``_check_end``
        # (``authenticate_end``).
        self._close_decoded()

    def _authenticate_sized_stage(self) -> CorruptionError | None:
        """Check a sized WinZip AES stage's HMAC once its data reached the declared
        size, before the stage closes; returns the mismatch.

        Under a codec the stage leaves its HMAC to a read that finds the data's end
        (``WinZipAesCodecEnd``), and not every pass makes one: the drain stops once
        the reparse prefix it keeps is in, which can be exactly the declared size.
        A stage already checked returns at once, or raises its mismatch again.
        """
        stage = self._aes_stage
        if (
            not isinstance(stage, WinZipAesDecryptStream)
            or self._deferred()
            or self._size < self.entry.header.file_size
        ):
            return None
        try:
            stage.authenticate()
        except CorruptionError as exc:
            return exc
        return None

    def _check_end(
        self, *, raise_mismatch: bool, mac_error: CorruptionError | None = None
    ) -> CorruptionError | None:
        """``_finish``'s settling and checks, before the decoder and its decrypt stage
        close. ``mac_error``: a sized AES stage's HMAC mismatch
        (``_authenticate_sized_stage``)."""
        header = self.entry.header
        data = self._data
        member = self.member
        error: CorruptionError | None = mac_error
        if self._deferred():
            if self._method() == 0:
                descriptor = data.settle()
            else:
                # An AE-2 member's descriptor stores no CRC: zero.
                crc = 0 if self._ae2() else self._crc
                descriptor = data.settle(crc=crc, file_size=self._size)
            assert descriptor is not None
            if self._aes_pass is not None:
                try:
                    # The data's bytes the stage did not read: what is left of the
                    # kept ones, then what the descriptor's search read past.
                    replayed = b"" if self._replay is None else self._replay.unread
                    self._aes_pass.authenticate_end(
                        descriptor.compressed_size, replayed + data.passed_over
                    )
                except CorruptionError as exc:
                    error = exc
            crc, file_size = descriptor.crc, descriptor.file_size
            # A kept member is decoded for its link target after the directory has
            # updated it: stamping the descriptor's view now would overwrite the
            # directory's, and ``drain`` already noted this descriptor.
            if not self._from_kept:
                self._reader._note_descriptor(self.entry, descriptor)
                # The descriptor dates the end from its own position, so its
                # compressed size is the member's, past any byte the codec's layers
                # read ahead.
                member.compressed_size = descriptor.compressed_size
                member.size = self._size
                if (
                    crc == self._crc
                    and not self._ae2()
                    and member.type is not MemberType.DIRECTORY
                ):
                    member.hashes = _ZipHashes(crc)
        else:
            data.settle()
            crc, file_size = header.crc, header.file_size
        # A 4-byte descriptor holds the size modulo 2**32.
        size_ok = file_size == self._size or (
            self._deferred() and file_size == self._size & 0xFFFF_FFFF
        )
        # A failed AES code comes first: the data is not what was written. Then an
        # overrun a read found: what was counted stops at the declared size.
        if error is None and self._overran is not None:
            error = self._overran
        elif error is None and not size_ok:
            # In the words a read through the size check gives (streams/verify.py).
            if self._size < file_size:
                error = TruncatedError(
                    f"Decompressed content ended after {self._size} of "
                    f"{file_size} expected bytes."
                )
            else:
                error = CorruptionError(
                    "Decompressed content exceeds its declared size of "
                    f"{file_size} bytes."
                )
        elif error is None and crc != self._crc and self._crc_is_digest(crc, file_size):
            # In the file read's verifier's words (``streams/verify.py``);
            # ``test_sized_crc_failure_matches_file_read`` compares them.
            error = CorruptionError(
                "Digest mismatch for 'crc32': stored value does not match the "
                "decompressed content."
            )
        if error is None:
            self.verified = True
            # A pass that decoded the data raises its member as a read would (design
            # Decision 4): to CHECKSUM once the CRC (a sized member's local header's,
            # or a bit-3 member's descriptor's) or the WinZip AES code covered every
            # byte, which also proves the key; else LENGTH, never past a ceiling a key
            # nothing proved holds lower. The AES stage answers only once its code
            # matched.
            stage = self._aes_stage
            mac_matched = stage is not None and ask_verification_proofs(stage).content
            if mac_matched or self._crc_is_digest(crc, file_size):
                raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)
            else:
                raise_member_level(
                    member, min(Verification.LENGTH, member.verifiable), None
                )
        elif raise_mismatch:
            raise error
        return error

    def _crc_is_digest(self, crc: int, file_size: int) -> bool:
        """Whether the stored ``crc`` checks the data, by the file read's rule for a
        directory (``zip.reader._crc_is_digest``).

        Not for WinZip AE-2, which stores no CRC. For a directory, only when it
        declares data (``file_size`` above 0) under a non-zero field: 0 is a
        directory's conventional value, so the file read lists no digest for it and
        reports ``DIGEST_UNVERIFIABLE``, and a pass that reads the directory's data
        delivers it unchecked too (DR-5). Any other member's stored CRC is checked.
        """
        if self._ae2():
            return False
        if self.member.type is MemberType.DIRECTORY:
            return file_size > 0 and crc != 0
        return True

    def _ae2(self) -> bool:
        """A WinZip AE-2 member stores no CRC: its HMAC is the check."""
        aes = cast("_ZipLocator", self.member._raw).aes
        return aes is not None and aes.is_ae2

    def _close_decoded(self) -> None:
        """Close the decoder, then the decrypt stage it borrows."""
        self._close_decoder()
        self._close_stage()

    def _close_decoder(self) -> None:
        decoded, self._decoded = self._decoded, None
        if decoded is not None and decoded is not self._data:
            decoded.close()

    def _close_stage(self) -> None:
        stage, self._owned_stage = self._owned_stage, None
        if stage is not None:
            stage.close()

    def drain(self) -> None:
        """Read past what is left of the data, so the walk can go on.

        How much is decoded depends on what the directory, read later, may need:

        - Data short enough to be a link target is decoded and kept. Encrypted data
          nobody read keeps its ciphertext instead, unless its ciphertext is over
          ``_MAX_KEPT_CIPHERTEXT``.
        - Longer data with a stated size is skipped by that size, after decoding the
          start a Windows reparse buffer's parse reads, unless it is encrypted and
          nobody read it.
        - Bit-3 data, whose size only its end gives, is decoded no further than the
          byte past the target cap, then the reparse prefix and one byte more; the
          walk's scan finds the end on the stored bytes. A bit-3 STORED member is
          read to its end. Encrypted bit-3 data that is STORED, or that nobody read,
          is not decoded.

        The details follow.

        A member whose local header states its size is skipped without decoding, unless
        it is short enough to be a link target: the directory may yet make it one, and
        its target is these bytes. Of a longer one only the start a Windows reparse
        buffer's parse reads is decoded (``reparse_prefix``), unless it is encrypted and
        nobody read it (no key is derived for it, and its target's read says so). When
        the prefix reaches the data's end its CRC is checked, as the file read's byte
        past the buffer checks it. As with data within the cap, ``read_link_targets``
        off does not stop that decode: no key is derived and no provider asked, and a
        file read still reads the target when asked. That costs every such member a
        decoder, which a file read does not pay for a member it does not read: about
        0.1 ms, and for PPMd, whose decoder holds a sized member's input until it is all
        in, that input up to ``DecoderLimits``' in-process bound, past which a child
        process starts. That decode is only for the target, so its failure loses the bytes and
        nothing else, as a member nobody reads costs nothing from a file. An encrypted
        one keeps its ciphertext instead, decrypted only if the directory makes it a
        link (``_KeptCiphertext``): no key is derived for a member nobody asked for,
        unless its ciphertext is over ``_MAX_KEPT_CIPHERTEXT``, and then it is decoded
        here, its failure kept for the target's read. That decryption, unlike the
        reparse prefix, happens only under ``read_link_targets``, which allows reading a
        target nobody asked for, and asking a password provider for it: the member may
        turn out to be no link, which only a padded codec stream makes this long.

        A bit-3 STORED member is read to its end, which its scan finds. A bit-3 codec
        member is decoded no further than the byte past the target cap, then the
        reparse prefix the file read reads (the buffer and one byte) and one byte past
        it (``_wants_decoded``). Its codec finds its end only by decoding all of it,
        which no limit bounds, so where the decode stops short of that end, and where
        it fails, the walk's scan finds the end on the stored bytes, with no key
        (``_scan_rest``). An encrypted one, STORED or nobody read
        it, is not decoded: the scan finds its end on the ciphertext, and its
        ciphertext is kept as a sized one's is, if it is short enough to be a link's.
        One the caller opened is decoded with the key it was opened with.
        """
        if self.done:
            return
        header = self.entry.header
        encrypted = _is_encrypted_entry(header.flags, header.method)
        deferred = self._deferred()
        unopened = self._decoded is None and self._open_error is None
        # Nobody opened the data: the pass decodes only its start.
        self.skim()
        if (
            deferred
            and encrypted
            and self._decoded is None
            and self._reader._walker.scan_starts_at_data_start(self._data)
        ):
            # A decrypt stage that failed to open (no password, or none passed its
            # check) read only the data's first bytes, which the scan puts back: the
            # member is passed over as one nobody read, as from a file. The
            # ciphertext kept then serves a member nobody read; one whose read
            # failed reports that failure instead (``uncaptured``).
            unopened = True
        # The data's end is found without decoding it: by its size, or for encrypted
        # bit-3 data by the scan, on the ciphertext.
        ends_undecoded = not deferred or (
            encrypted and (self._method() == 0 or unopened)
        )
        if deferred and ends_undecoded and self._method() != 0:
            self._data = self._reader._walker.scan_member_data(self._data)
        kept: bytes | None = None
        over_cap = False
        if deferred:
            skip = False
            if ends_undecoded and unopened:
                # Keep what a link target could be, and one byte more to tell.
                kept = read_exact(self._data, _MAX_KEPT_CIPHERTEXT + 1)
                skip = True
        else:
            skip = over_cap = header.file_size > MAX_LINK_TARGET_BYTES
            if (
                encrypted
                and not skip
                and unopened
                and header.compressed_size <= _MAX_KEPT_CIPHERTEXT
            ):
                # No key derived yet, and none is derived for a member nobody read
                # unless the directory makes it a link.
                kept = read_exact(self._data, header.compressed_size)
                skip = True
            elif (
                encrypted
                and not skip
                and unopened
                and not self._reader._config.read_link_targets
            ):
                # Decoding it here is reading a target nobody asked for, which
                # ``read_link_targets`` off rules out, with any password: no key
                # derived and no provider asked.
                self._failure = EncryptionError(
                    f"The pass did not decrypt {quoted(self.member.name)}: nobody "
                    f"read it, its ciphertext is over the {_MAX_KEPT_CIPHERTEXT} "
                    "bytes the pass keeps for a symlink target, and "
                    "read_link_targets is off"
                )
                skip = True
        if not skip and deferred and encrypted and self._failure is not None:
            # The caller's read failed inside the data.
            skip = self._scan_rest()
        if not skip:
            try:
                if self._runs_on():
                    # Decoding a bit-3 codec member to its end is the only way its
                    # codec finds it, at a cost nothing bounds: a bzip2 member of
                    # 900 bytes decodes to 1 GiB. Only what the capture wants, and
                    # the byte past it, is decoded (``_wants_decoded``); the scan
                    # finds where the rest ends.
                    while (want := self._wants_decoded()) and self._read_chunk(want):
                        pass
                    # With bytes still wanted the codec ended first, and the data is
                    # checked below as a read to its end is.
                    if not want:
                        skip = self._scan_rest()
                else:
                    while self._read_chunk(_DRAIN_CHUNK):
                        pass
            except AlwaysStopResourceLimitError:
                # The Budget or the listing's decode cap: archive-wide, never a
                # reason to skip this member and walk on.
                raise
            except ArchiveyError as exc:
                failure = self._as_read_failure(exc) if encrypted else exc
                # Only bit-3 data is decoded to find its end.
                if not ends_undecoded and not self._scan_rest():
                    # As the member's own read words it.
                    if failure is exc:
                        raise
                    raise failure from exc
                if encrypted:
                    self._failure = failure
                skip = True
        if over_cap and encrypted and unopened:
            # No key is derived for it, and the pass keeps no ciphertext of data
            # that decodes past the target cap: the reason, for its target's report.
            self._capture = None
            self._unread_encrypted = True
        elif over_cap:
            # Data over the target cap that nobody read to its end: its start, which
            # decides a reparse point's type and target once the directory makes it
            # one, as a file read reads it (``reparse_prefix``).
            try:
                while (want := self._wants_prefix()) and self._read_chunk(want):
                    pass
            except AlwaysStopResourceLimitError:
                raise
            except ArchiveyError as exc:
                self._capture = None
                self._failure = self._as_read_failure(exc) if encrypted else exc
            else:
                if self._size >= header.file_size:
                    # The start is all the data, as for most reparse buffers: the
                    # file read's byte past the buffer reaches the end and checks it.
                    self._finish_prefix(encrypted=encrypted)
                    return
        if skip:
            self.done = True
            if self._prefix_want is None:
                self._capture = None
            self._close_decoded()
            descriptor = self._data.settle()
            if descriptor is not None:
                self._reader._note_descriptor(self.entry, descriptor)
            if kept is not None and len(kept) <= _MAX_KEPT_CIPHERTEXT:
                self._kept = _KeptCiphertext(self.entry, kept, descriptor)
            elif kept is not None:
                self._too_long = True
            return
        if not self.done:
            error = self._finish(raise_mismatch=False)
            if encrypted and error is not None:
                self._failure = self._as_read_failure(error)

    def _finish_prefix(self, *, encrypted: bool) -> None:
        """Check data whose reparse prefix reached its end; a mismatch loses the
        prefix and is kept for the target's read."""
        error = self._finish(raise_mismatch=False)
        if error is not None:
            self._capture = None
            self._failure = self._as_read_failure(error) if encrypted else error

    def _scan_rest(self) -> bool:
        """Find the end of a bit-3 codec member by the walk's scan on its stored bytes,
        so the walk goes on as it does past an encrypted one nobody read: one whose
        decode failed, or one decoded as far as the capture wants and no further.

        After a failed decode the file read fails the member alone. The data is
        damaged, or a wrong key that passed its check byte decoded garbage; either way
        the codec's end is not the data's. The scan starts at the last bytes the walk
        kept (``LocalHeaderWalk.scan_member_data``). False for STORED data, which the
        walk already scans."""
        if self._method() == 0:
            return False
        self._close_decoded()
        self._data = self._reader._walker.scan_member_data(self._data)
        return True

    @property
    def uncaptured(
        self,
    ) -> str | int | ArchiveyError | _KeptCiphertext | _UnverifiedData | None:
        """Why a drained member's bytes were not kept, when not for their length:
        what the read of an encrypted member raised, its kept ciphertext, the length
        of a reparse buffer over ``_MAX_REPARSE_PREFIX``, or ``"damaged"``, with the
        data when all of it was kept (``_UnverifiedData``; see
        ``ZipForwardReader._link_target_opener``).
        """
        if self._failure is not None:
            return self._failure
        if self._overlong_buffer is not None:
            return self._overlong_buffer
        if self._unread_encrypted:
            return "encrypted"
        if self._kept is not None:
            return self._kept
        if self._too_long:
            return None
        header = self.entry.header
        if not self.verified and (
            self._deferred()
            or header.file_size <= MAX_LINK_TARGET_BYTES
            or self._size >= header.file_size
        ):
            capture = self._capture
            if capture is not None and self._prefix_want is None:
                return _UnverifiedData(bytes(capture))
            return "damaged"
        return None

    def abandon(self) -> None:
        """Release the decoder of a pass that will not read on."""
        self.done = True
        self._close_decoded()


def _overrun_error(declared: int) -> CorruptionError:
    return CorruptionError(
        f"Decompressed content exceeds its declared size of {declared} bytes."
    )


class _UnverifiedData:
    """A member's whole decoded data, within the target cap, that failed its check.

    Kept because a file read of a Windows reparse buffer stops one byte past the
    buffer: when the data runs on past that, the file read never meets the failed
    check, and the data is no link buffer, so the member is a file
    (``ZipForwardReader._link_target_opener``). Any other link reports the damage.
    """

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __len__(self) -> int:
        return len(self.data)


#: What ``ZipForwardReader._hold`` leaves for dropped data that is no reparse buffer
#: as a file read reads one: the header, the payload it declares and one byte
#: (``_file_read_parses_no_buffer``). A reparse point's answer is then decided without
#: the bytes: the parse rejects the data, so the member is a file, or a
#: directory-shaped link with no target, as from a file
#: (``ZipForwardReader._link_target_opener``). Any other link has lost its data as the
#: reason each maps to says: dropped, or damaged for data that failed its check.
_DROPPED_NO_BUFFER = "dropped, no buffer"
_DAMAGED_NO_BUFFER = "damaged, no buffer"
_NO_BUFFER_REASONS = {_DROPPED_NO_BUFFER: _DROPPED, _DAMAGED_NO_BUFFER: "damaged"}


def _file_read_parses_no_buffer(data: bytes, *, check_failed: bool) -> bool:
    """Whether a file read of a reparse point holding ``data`` finds no link buffer.

    The file read reads the header, the payload it declares and one byte. Without
    ``check_failed``, ``data`` is what ``_captured`` holds: the whole data, which
    passed its check, or the start a file read reads of longer data
    (``_PassData.reparse_prefix``, which keeps none of data that ended within it and
    failed its check). Either way it holds every byte the file read parses, so that
    parse decides, verified or not. With ``check_failed``, ``data`` is the whole data
    of a member that failed its check (``_UnverifiedData``): it is no buffer only when
    it runs on past that read, which then never meets the failed check, and the parse
    rejects data longer than the buffer it declares; data ending within that read is
    damage instead.
    """
    reach = REPARSE_HEADER_BYTES + reparse_payload_length(data) + 1
    if check_failed:
        return len(data) > reach
    return parse_reparse_data(data[:reach]) is None


class _KeptCiphertext:
    """An encrypted member's ciphertext, kept as the pass read past it, so its link
    target is decrypted only once the directory says it is a link: a member nobody
    asked for costs no key derivation, as from a file."""

    def __init__(
        self, entry: LocalEntry, data: bytes, descriptor: DataDescriptor | None
    ) -> None:
        self.entry = entry
        self.data = data
        #: What followed a bit-3 member's data, which the walk read past it.
        self.descriptor = descriptor

    def __len__(self) -> int:
        return len(self.data)

    @contextmanager
    def open(
        self, reader: ZipForwardReader, member: ArchiveMember
    ) -> Generator[BinaryIO, None, None]:
        """The plaintext, read as the caller's stream reads it: the same password
        attempt, codec and checks, so a failure is the one a read raises. The link
        target's read (``_read_bounded_link_data``) reads as far as it would from a
        file, a reparse buffer's declared payload included. Leaving releases the
        decoder, whether the read reached the end, stopped short of it or failed."""
        decoder = _PassData(reader, self.entry, member, _KeptData(self))
        try:
            yield _PassStream(decoder)
        finally:
            decoder.abandon()


class _KeptData(MemberData):
    """Kept ciphertext, read as the member's data from the walk would be."""

    def __init__(self, kept: _KeptCiphertext) -> None:  # noqa: PLW0231 - no walk
        ReadOnlyIOStream.__init__(self)
        self.entry = kept.entry
        self.consumed = 0
        self.passed_over = b""
        self._settled = False
        self._unread = KeptBytes()
        self._kept = kept.data
        self._descriptor = kept.descriptor

    @override
    def _read_some(self, size: int) -> bytes:
        chunk = self._kept[self.consumed : self.consumed + size]
        self.consumed += len(chunk)
        return chunk

    @property
    @override
    def found_descriptor(self) -> DataDescriptor | None:
        return self._descriptor

    @override
    def settle(
        self,
        used: int | None = None,
        *,
        crc: int | None = None,
        file_size: int | None = None,
    ) -> DataDescriptor | None:
        # Nothing after it to read past: the walk did, and kept the descriptor.
        self._settled = True
        return self._descriptor

    @override
    def stop_walk(self, error: ArchiveyError | ArchiveyUsageError) -> None:
        self._settled = True  # no walk reads on from kept bytes


class _SpoolView(ReadOnlyIOStream):
    """The kept first bytes of a member's data, as one confirm trial reads them.
    ``ended`` is set once a read found their end."""

    def __init__(self, data: bytes) -> None:
        super().__init__()
        self._data = data
        self._pos = 0
        self.ended = False

    @property
    def consumed(self) -> int:
        """How many of the kept bytes the trial has read."""
        return self._pos

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        end = len(self._data) if n < 0 else self._pos + n
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        if n != 0 and self._pos >= len(self._data) and (n < 0 or len(chunk) < n):
            self.ended = True
        return chunk


class _Replay(ReadOnlyIOStream):
    """The kept first bytes of a member's data, then the rest from ``source``: the
    data as the confirm's winner reads it. Closing it leaves ``source`` open."""

    def __init__(self, kept: bytes, source: BinaryIO) -> None:
        super().__init__()
        self._kept = kept
        self._pos = 0
        self._source = source

    @property
    def unread(self) -> bytes:
        """The kept bytes not read yet."""
        return self._kept[self._pos :]

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if self._pos < len(self._kept):
            end = len(self._kept) if n < 0 else self._pos + n
            chunk = self._kept[self._pos : end]
            if n < 0 or len(chunk) < n:
                # Run on into the source, so a short read still means the end. The
                # kept bytes count as read only once it returns: a source read that
                # raises leaves them for the retry.
                rest = self._source.read(-1 if n < 0 else n - len(chunk))
                self._pos += len(chunk)
                return chunk + rest
            self._pos += len(chunk)
            return chunk
        return self._source.read(n)


class _WatchedData(ReadOnlyIOStream):
    """The member's data as a decrypt stage or a codec reads it. It notes on its
    ``_PassData`` when the stream ends inside the data: that ``TruncatedError`` is the
    archive's, not a wrong key's. While the stages open it also keeps there what they
    read, for an open the source failed to start again (``_PassData._open_decoded``).
    Closing it leaves the data open, for the walk to settle."""

    def __init__(self, data: MemberData, owner: _PassData) -> None:
        super().__init__()
        self._data = data
        self._owner = owner

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        chunk = b""
        passed_on = False
        try:
            try:
                chunk = self._data.read(n)
            except TruncatedError:
                self._owner._cut_short = True
                raise
            opening = self._owner._opening
            if opening is not None and chunk:
                opening.append(chunk)
                # The open step gives these back when it does not finish.
                passed_on = True
            if (
                not chunk
                and n != 0
                and self._owner._runs_on()
                and not self._data.read_end_record
            ):
                # A bit-3 codec member's data runs on into what follows it, so its
                # end is the stream's: cut, unless the archive's end record went by
                # first, as the walk judges a descriptor it does not find.
                self._owner._cut_short = True
            return chunk
        except BaseException as exc:
            if lost_bytes_on_interrupt(exc) and (
                (bool(chunk) and not passed_on)
                or (not chunk and raised_in_call_of(exc, self._data))
            ):
                # The walk, or this read after it, took bytes of the pipe that
                # the decoder never got, and the pipe cannot give them again: the
                # decoder's next read would find its input cut.
                self._owner._stop_after_interrupt(_SOURCE_READ_LOST)
            raise


class _PassStream(ReadOnlyIOStream):
    """The caller's view of the member a forward pass is at.

    Good until the walk moves on to the next header, as a streaming TAR member's is.
    """

    def __init__(self, data: _PassData) -> None:
        super().__init__()
        self._pass_data = data
        # What a failed read to the end took: the next read returns it first.
        self._unread = KeptBytes()

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("read from a closed ZIP member stream")
        data = self._pass_data
        if data.passed:
            raise ValueError(
                "ZIP member data is no longer readable: the walk has moved on"
            )
        if n is None:
            n = -1
        if n >= 0 and not self._unread.owed:
            return data.read(n)
        # A read to the end keeps what it took before a later read raised, and
        # returns it first, so the retry does not start past it.
        return read_keeping(self._unread, n, data.read, _DRAIN_CHUNK)


class _DirectoryMatch(NamedTuple):
    """How the directory's entries matched the members the walk built
    (``ZipForwardReader._match_directory``)."""

    #: Each matched member and the entry that describes it, in directory order.
    updates: list[tuple[ArchiveMember, CentralEntry]]
    #: Member id -> the name its local header gave, when the entry's differs.
    renamed: dict[int, bytes]
    #: Member id -> the method its local header gave, when the entry's differs.
    remethoded: dict[int, int]
    #: The local header offsets some entry matched.
    matched: set[int]
    #: The matched members, in directory order.
    order: list[ArchiveMember]
    #: Positions of entries over a local header an earlier entry already took.
    shared: list[int]
    #: ``(position, member, error)`` for each member that fails at the end.
    failed: list[tuple[int, ArchiveMember, CorruptionError]]
    #: Listed and missing members in directory order, for ``is_current``.
    placed: list[ArchiveMember]
    #: Member id -> the stored offset of a member found there, not where the
    #: directory's position puts it (``ZipForwardReader._shifted_offset``).
    shifted: dict[int, int]
    #: Whether some entry names a local header the walk never met.
    any_missing: bool


class ZipForwardReader(ZipReader):
    """Reads a ZIP front to back through its local headers (``LocalHeaderWalk``).

    Only ``open_pipe()`` reaches it: its source never seeks.
    """

    # The member list exists only once the walk has passed every member.
    _MEMBER_LIST_UPFRONT = False
    # Names come from the central directory, read last (_read_directory).
    _NAMES_FINAL_AT_REGISTRATION = False
    _REVISES_YIELDED_MEMBERS = True

    @override
    def _open_index(
        self, source: ArchiveSource, start_offset: int, end_offset: int | None
    ) -> None:
        if self._salvage_mode.enabled:
            # The search reads back to a found member's data, which a source that
            # reads forward only cannot give.
            self._salvage_mode.enabled = False
            if not self._salvage_mode.repeat:
                emit_salvage_unavailable(
                    self._diagnostics_collector,
                    archive_name=self._archive_name,
                    format_name=ArchiveFormat.ZIP.display_name,
                    reason="forward_only_reader",
                )
        self._fp = None
        self._walker = LocalHeaderWalk(source, offset=0, find_start=True)
        # ``end_offset`` is not used: detection reports no payload end for a source
        # that cannot seek, because it cannot tell where such a stream starts in the
        # object a size counts from, and a seekable source goes to ``ZipReader``.
        # ``open_archive`` reads none for a forced ``format=ZIP`` on it either, so the
        # two agree: a certificate after the archive is reported as trailing data.
        if start_offset:
            # The detector found a stub: read past it, so the walk starts at the
            # first local header and its offsets stay those of the file.
            skipped = self._walker.source.skip(start_offset)
            if skipped < start_offset:
                raise TruncatedError(
                    "ZIP stream ends inside the stub in front of the archive",
                    archive_name=self._archive_name,
                    source_format=ArchiveFormat.ZIP,
                )
        self._pass_data: _PassData | None = None
        # Local header offset -> why the header the directory names there, in the
        # bytes kept after the walk, did not parse (``_walk_held_members``): the
        # error alone, its frames dropped. Cleared on a pass that completes, with
        # the other maps of the walk; a pass that raises leaves them on the reader.
        self._rejected_headers: dict[int, ArchiveyError] = {}
        # How many local headers the walk has met: the next member's index, and
        # what ``max_members`` is charged on. Reset where the walk starts
        # (``_iter_members``).
        self._local_count = 0
        # Local header offset -> the member built from it, for the directory to
        # update in place at the end.
        self._by_offset: dict[int, ArchiveMember] = {}
        # Every local header offset the walk met, which the directory must account
        # for. ``max_members`` bounds its length, as it bounds the seekable read's offsets,
        # though a set costs some 60 bytes an offset against their array's 8, for a
        # lookup per directory entry.
        self._local_offsets: set[int] = set()
        # Local header offset -> where its data starts, for the bit-3 headers with the
        # ``UX`` extra field macOS Archive Utility writes: the directory walk measures
        # their compressed sizes past 4 GiB from them (``CentralDirectoryWalk``).
        self._mac_data_starts: dict[int, int] = {}
        # Local header offset -> where its data starts, for every header the pass
        # walked: a member placed at its stored offset must end before the next
        # stored offset, as a file read checks (``_shifted_offset``).
        self._data_starts: dict[int, int] = {}
        # Member id -> its whole data, when short enough to be a link target, or the
        # start a Windows reparse buffer's parse reads of longer data
        # (``_PassData.reparse_prefix``), until the directory says which members are
        # links. Bounded with the kept ciphertext by ``_hold``, not charged to the
        # listing: most of it is files' data, which a file read does not keep.
        self._captured: dict[int, bytes] = {}
        # What ``_captured``, the kept ciphertext and the data held as
        # ``_UnverifiedData`` hold, in bytes, and a heap of (-length, member id) over
        # them, so ``_hold`` drops the longest first.
        self._kept_bytes = 0
        self._kept_heap: list[tuple[int, int]] = []
        # Member id -> why its data is not in ``_captured``, when not for its length
        # (``_PassData.uncaptured``), so a link's missing target says why. Two values
        # carry bytes rather than a reason: the kept ciphertext and the data that failed
        # its check (``_UnverifiedData``). ``_hold`` replaces what it drops with
        # ``_DROPPED``, ``"damaged"`` or one of ``_NO_BUFFER_REASONS``.
        self._uncaptured: dict[
            int, str | int | ArchiveyError | _KeptCiphertext | _UnverifiedData
        ] = {}
        # Local header offset -> what the data descriptor after a bit-3 member's data
        # said, for the directory to confirm at the end.
        self._descriptors: dict[int, DataDescriptor] = {}
        # The kept members in the directory's order, once it has been read.
        self._directory_order: list[ArchiveMember] | None = None
        self._end_record: EndRecord | None = None
        self._entries_read: int | None = None
        # The members whose local header the walk went past by its sizes, its
        # signature damaged (``LocalEntry.damaged_signature``): ``id()`` of each.
        self._damaged_signatures: set[int] = set()
        # The first header is parsed at open, so a stream that is no ZIP fails here
        # (DR-15b), as a TAR's does.
        try:
            self._first_entry: LocalEntry | None = self._walker.next_entry()
        except ArchiveyError as exc:
            self._stamp_error_context(exc)
            raise

    # -- the walk ----------------------------------------------------------------

    @override
    def _reports_member_read(self, member: ArchiveMember) -> bool:
        return id(member) in self._damaged_signatures

    @override
    def _report_member_read(self, member: ArchiveMember) -> None:
        """Refuse the read of a member whose local signature is damaged, as a read
        from a file refuses it (``zip.parser.read_local_header``): ``unzip`` and
        7-Zip refuse it too. The walk went past it by its sizes
        (``LocalHeaderWalk._follow_damaged_signature``), so the members after it
        still read."""
        raise CorruptionError(
            "Bad magic number for file header",
            member_name=member.name,
            source_format=ArchiveFormat.ZIP,
        )

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        walker = self._walker
        self._local_count = 0
        entry = self._first_entry
        self._first_entry = None
        while True:
            if self._local_count:
                self._leave_member()
                with self._translated_errors():
                    entry = walker.next_entry()
            if entry is None:
                break
            yield self._begin_member(entry)
        yield from self._read_directory()

    def _begin_member(self, entry: LocalEntry) -> ArchiveMember:
        """The member ``entry`` describes, its data open on the walk at it."""
        max_members = self._config.listing_limits.max_members
        index = self._local_count
        if max_members is not None and index >= max_members:
            error = _max_members_error(max_members, "ZIP local headers name")
            self._stamp_error_context(error)
            raise error
        member = self._local_member(entry, index)
        aes = cast("_ZipLocator", member._raw).aes
        self._pass_data = _PassData(
            self,
            entry,
            member,
            self._walker.member_data(
                entry,
                encrypted=_is_encrypted_entry(entry.header.flags, entry.header.method),
                # WinZip AES names the real method in its extra field.
                stored=None if aes is None else aes.actual_method == 0,
            ),
        )
        self._by_offset[entry.offset] = member
        self._local_offsets.add(entry.offset)
        if entry.damaged_signature:
            self._damaged_signatures.add(id(member))
        self._data_starts[entry.offset] = entry.header.data_start
        if entry.deferred and entry.header.extra[:2] == b"UX":
            self._mac_data_starts[entry.offset] = entry.header.data_start
        self._local_count = index + 1
        return member

    def _walk_held_members(
        self, tail: ForwardTail, offsets: Iterable[int]
    ) -> Iterator[ArchiveMember]:
        """Yield the members the directory places after the walk's end, read from
        the bytes the pass kept there.

        The walk ends at the first bytes after a member that are no local header:
        the directory, or bytes between two members (a gap a writer left, a stray
        data descriptor), or a first archive's directory with a second archive
        after it (``cat a.zip b.zip``). A file read seeks to each offset the
        directory names, so the pass reads each such member from the kept bytes
        the same way, at those offsets only: no local header the directory does
        not name is read there. A directory entry whose local header the bound
        dropped is ``ResourceLimitError``, as a directory there is
        (``ForwardTail.end_record``): higher limits keep those bytes.

        Each entry is read from its offset to its data's end, or as far as its
        local header got before it failed to parse, and nothing keeps that short
        of the end of the stream, so entries whose bytes overlap would read the
        kept bytes once each. Every byte each attempt reads is counted, however it
        ends, and once the count reaches the bytes held, the next entry is
        ``CorruptionError`` before it is read: entries a writer laid out apart never
        take that much, so their bytes overlap, and no limit would relieve it.
        Together the attempts read the kept bytes at most twice. A local header
        that is there and does not parse fails its entry at the end of the pass,
        with the parse error as the reason (``_rejected_headers``).

        The directory walk has run by then, so its callbacks never see these
        members: ``local_name_at`` cannot correct a held member's offset wrapped
        past 4 GiB, and ``local_data_start_at`` gives no data start for a held
        bit-3 member with the macOS ``UX`` field. Both need an archive over 4 GiB
        with bytes in front of the member; the member then fails as missing, or
        its size is the directory's 32-bit one.
        """
        main = self._walker
        budget = len(tail.head) + len(tail.data)
        consumed = 0
        try:
            # Among the members' data, which the walk read as such, or past the end
            # of the stream, no local header is there to read.
            held_offsets = {
                offset for offset in offsets if tail.members_end <= offset < tail.size
            }
            for offset in sorted(held_offsets - self._local_offsets):
                if consumed >= budget:
                    raise CorruptionError(
                        "ZIP central directory places entries after the members a "
                        f"forward read walked ({tail.after}) whose bytes overlap: "
                        f"reading them has taken the {budget} bytes held there, "
                        "and entries a writer laid out apart never do",
                        archive_name=self._archive_name,
                        source_format=ArchiveFormat.ZIP,
                    )
                held = tail.held_from(offset)
                if held is None:
                    raise ResourceLimitError(
                        "ZIP central directory places a local header at stream "
                        f"offset {offset}, past the members a forward read walked "
                        f"({tail.after}), and the {tail.size - offset} bytes from "
                        "there to the end of the stream are more than it holds "
                        "within the listing limits",
                        archive_name=self._archive_name,
                        source_format=ArchiveFormat.ZIP,
                    )
                self._walker = LocalHeaderWalk(
                    held, offset=offset, find_start=False, index=self._local_count
                )
                try:
                    try:
                        with self._translated_errors():
                            entry = self._walker.next_entry()
                    except ArchiveyError as exc:
                        # A local header there that does not parse: the entry fails
                        # at the end of the pass, with this as the reason.
                        self._rejected_headers[offset] = _without_frames(exc)
                        continue
                    if entry is None:
                        # Other bytes: the entry fails as missing, as from a file.
                        continue
                    yield self._begin_member(entry)
                    self._leave_member()
                finally:
                    # Every byte this attempt read counts, however it ended.
                    consumed += self._walker.source.offset - offset
        finally:
            self._walker = main

    def _leave_member(self) -> None:
        """Read past the data of the member the walk is at, before the next header."""
        current = self._pass_data
        if current is None:
            return
        current.passed = True
        member = current.member
        try:
            with self._translated_errors(member.name):
                current.drain()
        except BaseException:
            # The walk ends here: release the decoder (a PPMd child process).
            current.abandon()
            raise
        finally:
            self._pass_data = None
        captured = current.captured
        if captured is None:
            captured = current.reparse_prefix
        assert member._member_id is not None
        if captured is not None:
            self._captured[member._member_id] = captured
            self._hold(member._member_id, len(captured))
        elif (why := current.uncaptured) is not None:
            self._uncaptured[member._member_id] = why
            if isinstance(why, _KeptCiphertext | _UnverifiedData):
                self._hold(member._member_id, len(why))

    def _hold(self, member_id: int, length: int) -> None:
        """Count ``length`` bytes just kept for ``member_id`` against the most the pass
        keeps for link targets, and drop the longest kept data while over it.

        Every member short enough to be a link keeps its data until the directory says
        which members are links, so an archive of many small files keeps most of its
        data. The pass holds at most ``max_metadata_bytes`` of it (none is charged to
        the listing, which a file read's never holds), on top of what the listing
        holds. Real link targets are paths, far shorter than most files, so the
        longest data goes first: a link loses its target only behind
        ``max_metadata_bytes`` of kept data no longer than its own, and is then listed
        without one (``_ensure_link_target``).

        A drop keeps no bytes. It leaves the reason, and for data that a reparse
        buffer's parse would reject as the file read reads it, that verdict
        (``_NO_BUFFER_REASONS``), so a reparse point whose data the bound dropped is
        still re-typed as from a file. The verdict costs one parse of at most the
        dropped data, at the drop, and nothing held: the verdict is a constant
        reason string, as the plain reason is.
        """
        budget = self._config.listing_limits.max_metadata_bytes
        if budget is None:
            return
        self._kept_bytes += length
        heap = self._kept_heap
        heapq.heappush(heap, (-length, member_id))
        while self._kept_bytes > budget:
            negative, dropped = heapq.heappop(heap)
            self._kept_bytes += negative
            kept = self._captured.pop(dropped, None)
            was = self._uncaptured.get(dropped)
            # Data that failed its check stays damaged without its bytes, for a link
            # that is no reparse point; kept ciphertext is not decoded to decide.
            if isinstance(was, _UnverifiedData):
                no_buffer = _file_read_parses_no_buffer(was.data, check_failed=True)
                why = _DAMAGED_NO_BUFFER if no_buffer else "damaged"
            else:
                no_buffer = kept is not None and _file_read_parses_no_buffer(
                    kept, check_failed=False
                )
                why = _DROPPED_NO_BUFFER if no_buffer else _DROPPED
            self._uncaptured[dropped] = why

    # -- the directory -------------------------------------------------------------

    def _read_directory(self) -> Iterator[ArchiveMember]:
        """Read the directory and end records, and update the members in place.

        The bytes after the last member are kept up to ``_tail_bound`` (``read_rest``)
        and parsed with the seekable read's code: ``find_end_record`` picks the end
        record a file read picks, and ``CentralDirectoryWalk`` reads the directory it
        names, so the pass lists what a file read lists and reports the same
        disagreements between the end record and the directory, except where
        ``ForwardTail.end_record`` refuses a record the pass cannot see (passed, or
        past the bound) or lets the classic end record stand in for a ZIP64 record
        among the members' data. Each local entry is matched to its directory
        entry by offset. The directory is authoritative: a member it describes is
        rebuilt from it, as the seekable read builds it, and the yielded object takes
        every field of that build. The entries are charged against ``max_members``
        as they are read, as the seekable read's directory walk charges them.

        The entries are held until every one has been read. Their names, extra fields
        and comments are weighed against ``max_metadata_bytes`` as they arrive
        (``_charge_held_directory``).

        A local entry no directory entry points to is dropped from the listing and
        reported (``ARCHIVE_UNLISTED_DATA``). Of two members with the same name, the
        later in the directory is current (``_listed_in_index_order``). A member whose
        local header names it differently takes the directory's name and is reported
        (``MEMBER_LOCAL_HEADER_DIFFERS``), as a file read reports it when it reads that
        local header. A member whose data descriptor or local header the directory
        contradicts fails (``_failed_at_end``): the pass raises for the first, after a
        directory entry with no local entry and two entries for one local entry.
        """
        limits = self._config.listing_limits
        with self._translated_errors():
            tail = self._walker.read_rest(_tail_bound(limits))
            end = tail.end_record()
        self._end_record = self._end = end
        # Weighed now that it is known, as a file read weighs it before the first
        # member.
        self._account_archive_comment()
        self._refuse_declared_count_over_limit()
        self._report_zip64_damage()
        self._report_other_end_record()
        self._report_end_record_conflicts(tail.read_at)
        walk, offsets, entries, damage = self._walk_directory(tail, end)
        yield from self._walk_held_members(tail, offsets)
        # A walk that met damage read no count.
        self._entries_read = None if damage is not None else walk.entries_read
        match = self._match_directory(offsets, entries)
        updates = match.updates
        order = match.order
        failed = match.failed
        unlisted = sorted(self._local_offsets - match.matched)
        if damage is not None:
            # Past the damage, the members keep their local headers, in file order
            # after the directory's, as the seekable read lists them; they take part
            # in which copy of a name is current.
            kept = [self._by_offset[offset] for offset in unlisted]
            order.extend(kept)
            match.placed.extend(kept)
            unlisted = []
        for member, central in updates:
            # Nested, the outer listing keeps the name it copied (``_outer_copy``):
            # the inner rename below does not reach it.
            listed_name = member.name if self._nested_depth else None
            local_stored = cast("_ZipLocator", member._raw).name
            local_raw_name = member.raw_name
            self._update_from_directory(member, central)
            stored = match.shifted.get(cast("int", member._member_id))
            if stored is not None:
                # A file or link only, as from a file (``_report_local_offset``).
                self._report_local_offset(
                    cast("_ZipLocator", member._raw), member, stored
                )
            local_name = match.renamed.get(cast("int", member._member_id))
            if (
                local_name is None
                and local_raw_name != member.raw_name
                and local_raw_name is not None
                and member.raw_name is not None
                and _local_field_renames(local_stored, local_raw_name, member.raw_name)
            ):
                local_name = local_raw_name
            if local_name is not None:
                # A file or link only, as from a file (``_report_local_name``).
                self._report_local_name(
                    cast("_ZipLocator", member._raw),
                    member,
                    local_name,
                    listed_name=listed_name,
                )
            local_method = match.remethoded.get(cast("int", member._member_id))
            if local_method is not None and _WINZIP_AES_METHOD not in (
                local_method,
                central.method,
            ):
                # The pass decoded by the local method, as a file read does
                # (``_with_local_method``); a file or link only, as from a file. A
                # file read reports once its local-header checks pass and before it
                # decodes, so it reports a member whose data then fails on a CRC-32
                # or size the directory contradicts, and so does the pass, which
                # fails that member at the end. It reports nothing for a member those
                # checks refuse: WinZip AES on one side, skipped here, and a central
                # compressed size the overlap guard refuses, not skipped. The pass
                # would have to rebuild the guard's bound (the next local header or
                # the directory, per member) to tell those apart, so it reports
                # them: a crafted-only difference (DR-5a), named in zip.md.
                self._report_local_method(
                    cast("_ZipLocator", member._raw), member, local_method
                )
        if match.any_missing:
            # A missing entry has a name too, and takes part in last-entry-wins as the
            # seekable read's listing does: a listed copy it follows is not current.
            # The stamp over the listed members alone (``_end_walk``) leaves a member
            # made not current here as it is.
            _apply_last_entry_wins_is_current(match.placed)
        self._directory_order = order
        self._failed_at_end = [(member, error) for _, member, error in failed]
        self._keep_link_data_only(updates)
        self._report_unlisted(unlisted)
        # The names are the directory's now, and the unlisted members are gone. The
        # duplicates pair in listing order, as from a file: the directory decides
        # only which copy is current.
        self._emit_name_duplicates(
            sorted(order, key=lambda member: member._member_id or 0)
        )
        for finding in () if damage is not None else walk.findings:
            self._emit_walk_finding(finding)
        # Scanned from the end of the end record and its declared comment, which
        # the tail holds (``ForwardTail.end_record``), as far as a file read scans.
        found = tail.first_nonzero(
            end.eocd_offset + EOCD_SIZE + end.comment_declared, MAX_TRAILING_SCAN
        )
        if found is not None:
            self._emit_trailing_data(found)
        self._forget_walk()
        if damage is not None:
            # The listing's error, as from a file; a member that fails a check of its
            # own fails at the end of the pass (``_failed_at_end``).
            raise damage
        shared = match.shared
        if shared:
            first = shared[0]
            raise CorruptionError(
                f"ZIP central directory entry {self._directory_entry_label(entries, first)} "
                f"points to the local header at offset {offsets[first]}, "
                f"which an earlier entry already describes ({len(shared)} such entries); "
                "a source that cannot seek reads that data once, for one member",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.ZIP,
            )
        if failed:
            _, _, error = failed[0]
            raise error

    def _walk_directory(
        self, tail: ForwardTail, end: EndRecord
    ) -> tuple[
        CentralDirectoryWalk, array[int], list[CentralEntry], CorruptionError | None
    ]:
        """Read every central directory entry from the bytes kept after the members.

        Returns the walk (for its count and findings), each entry's local header
        offset in directory order, the entries, and the damage that stopped the walk
        part way, if any. The entries before the damage still update their members;
        the members after it keep their local headers, and the caller raises the
        damage at the end, as the seekable read lists past it (``_past_damage``).
        ``max_members`` and ``max_metadata_bytes`` are charged as entries arrive.
        """
        limits = self._config.listing_limits
        max_members = limits.max_members
        max_meta = limits.max_metadata_bytes
        by_offset = self._by_offset

        def local_name_at(offset: int) -> bytes | None:
            # The pass has every local header it met. The walk asks for the name of
            # the one an offset in the directory points at wherever a length or
            # offset field may be wrong: a corrected offset, an entry no central
            # header follows, and the first header a signature inside an entry's
            # fields chains to (an offset no local header has to back).
            member = by_offset.get(offset)
            return None if member is None else cast("_ZipLocator", member._raw).name

        walk = CentralDirectoryWalk(
            tail.read_at,
            end,
            local_name_at=local_name_at,
            local_data_start_at=self._mac_data_starts.get,
            stored_header_at=self._stored_header_at,
        )
        offsets = array("q")
        entries: list[CentralEntry] = []
        held = 0
        damage: CorruptionError | None = None
        try:
            with self._translated_errors():
                for central in walk:
                    if max_members is not None and len(offsets) >= max_members:
                        raise _max_members_error(max_members)
                    # Clamped as the seekable read's are: one past what the array
                    # holds points at no local header either, and fails as missing.
                    offsets.append(_bound_offset(central.header_offset))
                    held += (
                        len(central.name) + len(central.extra) + len(central.comment)
                    )
                    if max_meta is not None and held > max_meta:
                        self._charge_held_directory(held)
                    entries.append(central)
        except CorruptionError as exc:
            damage = exc
        return walk, offsets, entries, damage

    def _match_directory(
        self, offsets: array[int], entries: list[CentralEntry]
    ) -> _DirectoryMatch:
        """Match each directory entry to the member the walk built at its offset.

        Nothing is changed or reported here; :meth:`_read_directory` acts on the
        result. A directory entry with no local header the walk met becomes a missing
        member that fails at the end. A second entry over one local header is
        ``shared``. A matched member whose local header or data descriptor the entry
        contradicts fails at the end too.
        """
        by_offset = self._by_offset
        local_offsets = self._local_offsets
        updates: list[tuple[ArchiveMember, CentralEntry]] = []
        # Members whose local header named them differently, by member id: the name
        # the local header gave.
        renamed: dict[int, bytes] = {}
        remethoded: dict[int, int] = {}
        matched: set[int] = set()
        order: list[ArchiveMember] = []
        # Entries pointing at a local header an earlier entry already took (by
        # position in the directory).
        shared: list[int] = []
        failed: list[tuple[int, ArchiveMember, CorruptionError]] = []
        # Listed and missing members in the directory's order, for is_current.
        placed: list[ArchiveMember] = []
        any_missing = False
        shifted: dict[int, int] = {}
        # Local headers that a member read from its stored offset took.
        taken_by_shift: set[int] = set()
        end = self._end
        bounds = _DataBounds(offsets, cd_start=end.cd_start) if end.base != 0 else None
        for position, offset in enumerate(offsets):
            stored = (
                None
                if bounds is None
                else self._shifted_offset(
                    entries[position], position, offset, matched, bounds
                )
            )
            if stored is not None:
                offset = stored
                shifted[cast("int", by_offset[stored]._member_id)] = stored
            elif offset not in local_offsets:
                missing = self._missing_member(entries[position], len(failed))
                failed.append(
                    (
                        position,
                        missing,
                        _missing_error(
                            missing,
                            entries[position].header_offset,
                            self._rejected_headers.get(offset),
                        ),
                    )
                )
                placed.append(missing)
                any_missing = True
                continue
            if offset in taken_by_shift and stored is None:
                # The header where the directory puts this entry belongs to a member
                # read from its stored offset: a file read reads that header for this
                # entry, by the directory's name, and its data fails, while the other
                # entry reads. Fail this member alone, not the pass.
                missing = self._missing_member(entries[position], len(failed))
                failed.append(
                    (position, missing, _taken_by_shift_error(missing, offset))
                )
                placed.append(missing)
                any_missing = True
                continue
            if offset in matched:
                shared.append(position)
                continue
            matched.add(offset)
            if stored is not None:
                taken_by_shift.add(offset)
            member = by_offset[offset]
            order.append(member)
            placed.append(member)
            central = entries[position]
            local_name = cast("_ZipLocator", member._raw).name
            if central.name != local_name:
                # Reported once the member has the directory's name (``_read_directory``).
                assert member._member_id is not None
                renamed[member._member_id] = local_name
            local_method = cast("_ZipLocator", member._raw).method
            if central.method != local_method:
                assert member._member_id is not None
                remethoded[member._member_id] = local_method
            updates.append((member, central))
            # ``_raw`` still holds the local header's fields: the directory replaces
            # it only in ``_update_from_directory``, after the match.
            local = cast("_ZipLocator", member._raw)
            differ = _header_disagreements(
                local, central, crc_used=local.aes is None or not local.aes.is_ae2
            )
            descriptor = self._descriptors.get(offset)
            if differ:
                failed.append((position, member, _header_error(member, differ)))
            elif descriptor is not None and _contradicts(descriptor, central):
                failed.append(
                    (position, member, _descriptor_error(member, descriptor, central))
                )
        return _DirectoryMatch(
            updates=updates,
            renamed=renamed,
            remethoded=remethoded,
            matched=matched,
            order=order,
            shared=shared,
            failed=failed,
            placed=placed,
            any_missing=any_missing,
            shifted=shifted,
        )

    def _shifted_offset(
        self,
        central: CentralEntry,
        position: int,
        offset: int,
        matched: set[int],
        bounds: _DataBounds,
    ) -> int | None:
        """The stored offset of ``central``'s local header, before ``EndRecord.base``,
        when the pass walked a local header there that agrees with the entry and no
        entry took it yet, and the one at ``offset``, where the directory's position
        puts it, is missing, taken or names another member; ``None`` otherwise.

        The file read's second try (``ZipReader._shifted_local_header``), on the local
        headers the pass met: bytes lost from the middle of the archive leave the
        members before them at their stored offsets, so a pipe places the same members
        a file read reads, with the same overlap bound (``_shifted_bound``).
        """
        base = self._end.base
        if base == 0:
            return None
        at_offset = self._by_offset.get(offset)
        if (
            at_offset is not None
            and offset not in matched
            and cast("_ZipLocator", at_offset._raw).name == central.name
        ):
            return None
        stored = central.header_offset - base
        member = self._by_offset.get(stored)
        if member is None or stored in matched:
            return None
        if not _local_header_confirms(cast("_ZipLocator", member._raw), central):
            return None
        data_end = self._data_starts[stored] + max(0, central.compressed_size)
        if data_end > _shifted_bound(
            bounds, central.header_offset, position, self._end
        ):
            return None
        return stored

    def _keep_link_data_only(
        self, updates: list[tuple[ArchiveMember, CentralEntry]]
    ) -> None:
        """Drop the data kept for every member the directory did not make a link.

        Only a link's bytes are read again, for its target; of data over the target
        cap, only a Windows reparse point's start. This frees memory and guards
        nothing: a plain symlink over the cap is refused by its size before its bytes
        are asked for. ``size`` is the central entry's by now; the ``None`` arm is
        for the type.
        """
        links = {
            member._member_id
            for member, _ in updates
            if member.type is MemberType.SYMLINK
            and (
                cast("_ZipLocator", member._raw).reparse_fallback is not None
                or member.size is None
                or member.size <= MAX_LINK_TARGET_BYTES
            )
        }
        self._captured = {
            member_id: data
            for member_id, data in self._captured.items()
            if member_id in links
        }
        self._uncaptured = {
            member_id: why
            for member_id, why in self._uncaptured.items()
            if member_id in links
        }
        self._kept_heap = []
        self._kept_bytes = 0

    def _forget_walk(self) -> None:
        """Free the maps the walk filled, once the directory has settled every member."""
        self._by_offset = {}
        self._local_offsets = set()
        self._mac_data_starts = {}
        self._data_starts = {}
        self._descriptors = {}
        self._rejected_headers = {}

    @override
    def _local_crc_for(self, entry: CentralEntry) -> int | None:
        """The seekable read's :meth:`ZipReader._local_crc_for`, from the local header
        the pass met at ``entry``'s offset rather than a read of it."""
        member = self._by_offset.get(_bound_offset(entry.header_offset))
        if member is None:
            return None
        local = cast("_ZipLocator", member._raw)
        if not _local_crc_stands_in(entry, local.flags, local.crc):
            return None
        return local.crc

    @override
    def _directory_data_reach(self, entry: CentralEntry) -> str | None:
        """A directory whose local header defers its sizes to a data descriptor (bit
        3) has no size when a pass reaches it, so the pass yields no stream and its
        data goes past unread: say so instead of promising a stream. The message is
        emitted on any listing, a pass or not, so it says what a pass does. Only a
        seekable source, which a reader lists from its central directory first,
        offers those bytes."""
        member = self._by_offset.get(_bound_offset(entry.header_offset))
        if member is None:
            return None
        local = cast("_ZipLocator", member._raw)
        if not local.flags & _ZIP_MASK_USE_DATA_DESCRIPTOR:
            return None
        return (
            "its data descriptor comes after them, so stream_members() over a source "
            "that cannot seek yields no stream for it; open() delivers them from a "
            "seekable source"
        )

    def _missing_member(self, central: CentralEntry, nth: int) -> ArchiveMember:
        """The member a directory entry with no local entry describes, for the end of
        the pass to fail (``_failed_at_end``).

        The pass never yielded it and the listing does not keep it; its id follows
        those the walk gave out, so it is told apart from every listed member. Its
        name counts for which copy is current (``_read_directory``).
        """
        member = self._to_member(central, self._walk_position + nth)
        member._member_id = self._walk_position + nth
        member._archive_id = self._archive_id
        return member

    def _report_unlisted(self, offsets: list[int]) -> None:
        """Drop the members at ``offsets`` from the listing, and report each.

        No directory entry lists them, so the seekable read never sees them: an update
        appended to the archive without rewriting its directory, or a member planted
        between two others. Data outside any member is a warning (DR-3). The report is
        the signal: the object the pass yielded keeps its fields (``is_current``
        among them), and only leaves the listing.

        A dropped member's metadata stays charged to the listing limits: the pass
        held it while it walked, as it holds any member, and refunding it would let
        planted entries cost nothing. So a pipe read can go over the limits on
        entries a file read never sees (DR-5a).
        """
        if not offsets:
            return
        by_offset = self._by_offset
        dropped = [by_offset[offset] for offset in offsets if offset in by_offset]
        if dropped:
            self._drop_listed(dropped)
        for offset in offsets:
            member = by_offset.get(offset)
            name = "" if member is None else member.name
            what = "a local entry" if member is None else f"member {quoted(name)}"
            self._diagnostics_collector.emit(
                code=DiagnosticCode.ARCHIVE_UNLISTED_DATA,
                message=(
                    f"ZIP stream holds {what} at offset {offset} that the central "
                    "directory does not list; it is left out, as reading the "
                    "archive from a file leaves it out (the archive may carry "
                    "something added to it without its directory being rewritten)."
                ),
                context=UnlistedDataContext(
                    archive_name=self._archive_name,
                    format="zip",
                    member_name=name,
                    member_id=None if member is None else member._member_id,
                    offset=offset,
                    compressed_size=None if member is None else member.compressed_size,
                ),
                logger=logger,
            )

    def _note_descriptor(self, entry: LocalEntry, descriptor: DataDescriptor) -> None:
        """Keep what a bit-3 member's data descriptor said, for the directory to
        confirm (``_read_directory``)."""
        self._descriptors[entry.offset] = descriptor

    @override
    def _listed_in_index_order(self) -> list[ArchiveMember]:
        """The kept members in the directory's order, once it has been read.

        The walk's order before then."""
        order = self._directory_order
        if order is None:
            return self._listed
        return order

    def _directory_entry_label(self, entries: list[CentralEntry], position: int) -> str:
        """The entry's name, quoted."""
        return quoted(self._decode_member_name(entries[position]).text)

    def _update_from_directory(
        self, member: ArchiveMember, central: CentralEntry
    ) -> None:
        """Give ``member`` the fields the seekable read builds from ``central``."""
        member_id = member._member_id
        assert member_id is not None
        old_name = member.name
        weighed = member_metadata_bytes(member)
        # What the pass counted, and the digest it matched (``_PassData._finish``).
        counted, counted_hashes = member.size, member.hashes
        fresh = self._to_member(central, member_id)
        for f in fields(ArchiveMember):
            if f.name in _KEPT_ON_UPDATE:
                continue
            setattr(member, f.name, getattr(fresh, f.name))
        self._keep_counted_size(member, counted, counted_hashes)
        member._diagnostics = member._diagnostics + fresh._diagnostics
        # The directory adds what no local header holds (a comment, its own extra
        # field); the limits weigh it when the pass is published, as they weigh the
        # seekable read's members when it lists them.
        self._listing_tracker.account_retained_bytes(
            member_metadata_bytes(member) - weighed, enforce=False
        )
        if member.name != old_name:
            self._reindex_name(member, old_name)
        if (
            member.type is MemberType.SYMLINK
            and member.link_target is None
            and not member._link_target_resolved
        ):
            member._link_target_unread = True

    def _keep_counted_size(
        self,
        member: ArchiveMember,
        counted: int | None,
        counted_hashes: Mapping[HashAlgorithm, bytes],
    ) -> None:
        """Give a member whose size the directory leaves unknown (a macOS Archive
        Utility ZIP past 4 GiB, ``_wrapped_size``) the size the pass counted, when the
        pass decoded it to the end with the directory's CRC-32 and the count fits what
        the directory stores, as a file read fills it in."""
        loc = member._raw
        if (
            member.size is not None
            or counted is None
            or not counted_hashes
            or counted_hashes != member.hashes
            or not isinstance(loc, _ZipLocator)
            or loc.size_unknown is None
        ):
            return
        try:
            loc.size_unknown.check(counted)
        except CorruptionError:
            return
        member.size = counted
        member._size_unread = False

    def _reindex_name(self, member: ArchiveMember, old_name: str) -> None:
        # By identity, though an equality scan would also find ``member``: its new
        # name is already set, so no other entry under ``old_name`` equals it.
        self._unindex_members(old_name, {id(member)})
        self._index_member_name(member)

    # -- data ----------------------------------------------------------------------

    @override
    def _unread_member_has_data(
        self, member: ArchiveMember, stream: ReadableStream
    ) -> bool:
        # The start of a member nobody reads is decoded as the pass's drain decodes
        # it (``_PassData.skim``): a bzip2 member's first byte would otherwise decode
        # its whole first block.
        current = self._pass_data
        if current is not None and current.member._member_id == member._member_id:
            current.skim()
        return super()._unread_member_has_data(member, stream)

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        current = self._pass_data
        if current is None or current.member is not member:
            raise ValueError(
                f"ZIP member {quoted(member.name)} is not the one the walk is at; "
                "a source that cannot seek is read once, member by member"
            )
        stream: BinaryIO = _PassStream(current)
        header = current.entry.header
        if _is_encrypted_entry(header.flags, header.method):
            # Only a cheap check vouched for the password, unless a confirm settled
            # it: ``_PassData._check``, known once the first read picked it, so read
            # at close, and nothing once the pass's check passed. A sized member's
            # CRC or HMAC runs on the read that reaches its size, a bit-3 member's on
            # the read after the last byte, so no size is handed to the watch: the
            # pass says when its check ran. Seeks would forfeit the check, but
            # nothing seeks a pass.
            stream = self._watch_unverified_read(
                stream,
                member,
                size=_NO_END_BEFORE_EOF,
                check=lambda: None if current.verified else current._check,
                format_label="ZIP",
                digest="integrity check",
                why="the password was accepted on a weaker check",
            )
        # A codec member's bytes are drawn as they decode (``_PassData._open_decoded``),
        # read or drained; a STORED member's, decoded by nothing, as the caller reads.
        parts = self._member_parts(
            stream,
            member.name,
            size=member.size,
            draw_budget=current._method() == 0,
        )
        # The pass checks the declared size itself, below the handle's verifier.
        parts.return_failed = current.return_failed_chunks
        return parts

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        member_id = member._member_id
        why = None if member_id is None else self._uncaptured.get(member_id)
        if (
            isinstance(why, str)
            and why in _NO_BUFFER_REASONS
            and cast("_ZipLocator", member._raw).reparse_fallback is None
        ):
            why = _NO_BUFFER_REASONS[why]
        if (
            member.type is not MemberType.SYMLINK
            or member.link_target is not None
            or why != _DROPPED
        ):
            super()._ensure_link_target(member)
            return
        # ``_hold`` dropped the data to stay within the bound. The archive is not
        # damaged and a file read lists the target, so the link is listed without
        # one and says why, as for any target the read cannot reach; the rest of
        # the listing stands.
        budget = self._config.listing_limits.max_metadata_bytes
        assert budget is not None, "data is dropped only under a budget"
        self._emit_link_target_unavailable(
            member,
            reason="target_data_dropped",
            message=(
                f"The symlink target of {quoted(member.name)} was not kept: reading "
                "from a stream that cannot seek, the pass holds at most "
                f"max_metadata_bytes={budget} of the data of members short enough "
                "to be links until the directory says which are, and dropped this "
                "member's data as the longest; leaving link_target unset."
            ),
            target_in_archive=True,
        )

    @override
    def _link_target_opener(
        self, member: ArchiveMember
    ) -> Callable[[], AbstractContextManager[ReadableStream]]:
        """The bytes the pass kept for the link (``_leave_member``); without them, the
        error that says why, so the target is reported as the file read reports it."""
        member_id = member._member_id
        assert member_id is not None
        captured = self._captured.get(member_id)
        why = self._uncaptured.get(member_id)
        if (
            captured is None
            and isinstance(why, int)
            and member.size is not None
            and member.size > why
        ):
            # The pass kept nothing of a buffer over its bound, but the member's data
            # runs on past the buffer its header declares, so it is no link buffer
            # (``parse_reparse_data``) and the file read makes it a file. One byte, too
            # short for any buffer's header, gets the same answer from the same parse.
            # The report names the member's size from the directory (checked above),
            # not this byte's.
            captured = _NOT_A_REPARSE_BUFFER
        if isinstance(why, str) and why in _NO_BUFFER_REASONS:
            # ``_hold`` dropped the data, having found it no buffer as the file read
            # reads one: the same stand-in gets the same answer.
            if cast("_ZipLocator", member._raw).reparse_fallback is not None:
                captured = _NOT_A_REPARSE_BUFFER
            why = _NO_BUFFER_REASONS[why]
        if isinstance(why, _UnverifiedData):
            if cast("_ZipLocator", member._raw).reparse_fallback is not None:
                # What the file read reads of a reparse buffer: the header, the
                # payload it declares and one byte. Data longer than that is never
                # read to its failed check there, and parses as no buffer.
                data = why.data
                reach = REPARSE_HEADER_BYTES + reparse_payload_length(data) + 1
                if len(data) > reach:
                    captured = data[:reach]
            why = "damaged"

        def missing() -> ArchiveyError:
            if isinstance(why, ArchiveyError):
                return why
            cap = MAX_LINK_TARGET_BYTES
            if why == "encrypted":
                # Not an EncryptionError, which reports a missing password: the pass
                # did not try one.
                return CorruptionError(
                    f"The pass did not decrypt {quoted(member.name)}: nobody read it, "
                    f"and it decodes to more than the {cap}-byte symlink target cap, "
                    "past which the pass keeps no ciphertext"
                )
            if why == "damaged":
                return CorruptionError(
                    f"The data of symlink {quoted(member.name)} failed its check as "
                    "the pass read it"
                )
            if isinstance(why, int):
                # A target report takes a CorruptionError: the pass cannot read what
                # the file read would.
                return CorruptionError(
                    f"The data of {quoted(member.name)} starts with a reparse buffer "
                    f"of {why} bytes, over the {_MAX_REPARSE_PREFIX} the pass keeps "
                    "of one before the directory says it is a link"
                )
            return CorruptionError(
                f"The symlink target of {quoted(member.name)} was not kept as the "
                f"pass read its data: it is over {cap} bytes"
            )

        @contextmanager
        def open_data() -> Generator[ReadableStream, None, None]:
            if captured is not None:
                yield io.BytesIO(captured)
            elif isinstance(why, _KeptCiphertext):
                with (
                    self._translated_errors(member.name),
                    why.open(self, member) as plain,
                ):
                    yield plain
            else:
                raise missing()

        return open_data

    # -- what the caller sees ------------------------------------------------------

    @override
    def _account_archive_comment(self) -> None:
        # The walk starts before the end record is read: ``_read_directory`` weighs
        # the comment once it is. The base call at the start of the walk has to be
        # suppressed, not passed through with no comment: the tracker latches the
        # comment as counted on its first call, even for ``None``, so the later one
        # would weigh nothing.
        if self._end_record is not None:
            super()._account_archive_comment()

    @override
    def _archive_comment(self) -> str | None:
        end = self._end_record
        if end is None or not end.comment:
            return None
        return self._decode_unflagged_comment(end.comment)

    @override
    def _known_member_count(self) -> int | None:
        return self._entries_read

    @override
    def _cost_receipt(self) -> CostReceipt:
        return _ZIP_FORWARD_COST

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        return ArchiveInfo(
            format=ArchiveFormat.ZIP,
            format_version=None,
            is_solid=False,
            member_count=self._known_member_count(),
            comment=self._archive_comment(),
            is_encrypted=False,
            is_multivolume=self._volume_count > 1,
            cost=_ZIP_FORWARD_COST,
            extra=ArchiveInfoExtra({ZipExtra.VOLUME_COUNT: self._volume_count}),
        )

    @override
    def _close_archive(self) -> None:
        current, self._pass_data = self._pass_data, None
        if current is not None:
            current.abandon()


__all__ = ["ZipForwardReader"]
