"""Native 7z reader backend (``BaseArchiveReader`` wiring).

Module split:

- :mod:`.methods` — method-id registry / :class:`MethodKind`
- :mod:`.parser` — signature + header property tree → :class:`SevenZipArchive`
- :mod:`.pipeline` — folder coder plan/execute + encoded-header decode
- this module — passwords, member list, solid-folder demux, CRC/encryption mapping,
  and the archive-open flow (:func:`load_sevenzip_archive`), which lives here because
  decrypting an encoded header needs the password candidates

Open path: signature → ``parse_header_block`` → (one encoded-header layer) →
``materialize_archive`` → list members. A member's data is a slice of its folder's
decoded output: it starts after the earlier members of the folder
(``_MemberRaw.folder_prefix``) and is ``member.size`` long. Member open folds the
folder's packed slices (one view per pack stream; a BCJ2 folder has four) through
:func:`open_folder_pipeline`, then skips to that slice; solid folders use
:class:`~archivey.internal.streams.streamtools.solid.SolidBlockReader` so one
decode serves consecutive files.

Password bytes for the 7z KDF are UTF-16LE (:func:`_password_to_kdf_bytes`). An
empty header after decrypt is treated as a wrong password (never a silent empty
listing) — threat-model O8. Separately, store/AES members with no folder digest
and no member CRC emit ``DIGEST_UNVERIFIABLE`` (decryption cannot be authenticated).
"""

from __future__ import annotations

import functools
import io
import lzma
import re
import stat
import threading
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass, replace
from typing import BinaryIO

from archivey.config import ArchiveyConfig, ListingLimits
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    PackageNotInstalledError,
    ResourceLimitError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal import kernels
from archivey.internal.backends.sevenzip.aes import SevenZipKeyCache
from archivey.internal.backends.sevenzip.methods import (
    METHOD_COPY,
    METHOD_LZMA2,
    is_aes,
    lookup,
)
from archivey.internal.backends.sevenzip.parser import (
    MAGIC_7Z,
    MAX_NEXT_HEADER_SIZE,
    SIGNATURE_HEADER_SIZE,
    ZEROED_START_ERROR,
    EncodedHeader,
    FolderGraph,
    PlainHeader,
    SevenZipArchive,
    SevenZipCoder,
    SevenZipFileRecord,
    SevenZipFolder,
    SignatureHeaderFields,
    SignatureInfo,
    compression_method_for_coder,
    empty_archive,
    encoded_header_slice,
    find_signature_offset,
    folder_is_encrypted,
    folder_unpack_size,
    materialize_archive,
    packed_streams_end,
    parse_decoded_header,
    parse_header_block,
    read_signature_and_next_header,
    start_header_is_zero,
    unpack_signature_header,
)
from archivey.internal.backends.sevenzip.pipeline import (
    LZMA2_GROWTH,
    KeptBlock,
    aes_tail_confirms,
    check_aes_tail_sizes,
    decode_encoded_header,
    decode_whole,
    encoded_header_needs_password,
    folder_aes_tail,
    folder_decoder_memory,
    is_plain_lzma2,
    open_folder_pipeline,
    plain_lzma2_filters,
)
from archivey.internal.backends.sevenzip.salvage import (
    EndHeaderFind,
    RefusedHeaders,
    TailBudget,
    header_parses_to_end,
    lost_start_origin,
    repair_one_byte,
    repair_stored_fields,
    search_tail_crc,
    zeroed_start_candidates,
)
from archivey.internal.backends.sevenzip.salvage_walk import (
    ContentStream,
    DecoderCap,
    ReadAt,
    check_stream_count,
    content_archive,
    walk_packed_area,
)
from archivey.internal.base_reader import (
    UNREADABLE_LINK_TARGET_ERRORS,
    BaseArchiveReader,
    pass_has_data,
)
from archivey.internal.caller_stop import refusal_after_interrupt
from archivey.internal.config import (
    KeyDerivationBudget,
    StreamConfig,
    stream_config_from_archivey,
    without_accelerators,
)
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    ArchiveStructureContext,
    DigestContext,
    SalvageScanContext,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.hashing import crc32_digest
from archivey.internal.link_target_data import (
    MAX_LINK_TARGET_BYTES,
    link_data_refused_by_size,
    read_bounded_link_data,
    settle_empty_reparse_point,
)
from archivey.internal.listing_limits import (
    StageDraws,
    check_metadata_bytes,
    text_bytes,
)
from archivey.internal.logs import (
    backends as backends_logger,
    integrity as integrity_logger,
)
from archivey.internal.naming import (
    emit_member_name_normalized,
    infer_member_name_from_archive,
    normalize_member_name,
)
from archivey.internal.nesting import NestDraws
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import (
    _PasswordCandidates,
    _PasswordCandidatesExhausted,
    wrong_password_error,
)
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_MAX_INPUT_BYTES,
    PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
    PASSWORD_CONFIRM_PREFIX_BYTES,
    REJECTING_CODECS,
    PasswordConfirmPlan,
    PasswordConfirmVerdict,
    attempt_with_confirm,
    plan_password_confirm,
    run_password_confirm_plan,
)
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.reader_state import refuse_reentered_read
from archivey.internal.salvage import ARCHIVE_LAYER, HeaderSearch, search_forward
from archivey.internal.solid_opens import SolidDecoded, SolidOpens, SolidRun
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    MemberStreamParts,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.isolated import natives_for_trials
from archivey.internal.streams.codecs.lzma2_restarts import (
    MIN_RESTART_DISTANCE,
    Lzma2Restarts,
    lzma2_segments,
)
from archivey.internal.streams.crypto import _AesCbcTruncatedError, note_crypto_use
from archivey.internal.streams.decode_ahead import (
    MIN_UNIT_SIZE,
    AheadStream,
    AheadUnit,
    DecodeAhead,
)
from archivey.internal.streams.decompressor_stream import retire_decoder_children
from archivey.internal.streams.kept_errors import without_frames
from archivey.internal.streams.resume import ask_seek_resume_offset
from archivey.internal.streams.small_member_stream import SmallMemberStream
from archivey.internal.streams.streamtools import (
    DelegatingStream,
    ReadableStream,
    ReadOnlyIOStream,
    SharedSource,
    SlicingStream,
    SolidBlockReader,
    check_seek_args,
    is_seekable,
    read_exact,
    skip_forward,
)
from archivey.internal.streams.streamtools.binaryio import read_blocking
from archivey.internal.streams.verification import (
    SpanningCheckError,
    mark_spanning_checksum,
    raise_member_level,
)
from archivey.internal.timestamps import TimestampIssue, filetime_to_datetime
from archivey.internal.trailing_scan import first_nonzero_offset
from archivey.internal.unix_mode import (
    UNIX_FILE_TYPE_MASK,
    is_special_file_mode,
    special_file_type,
)
from archivey.internal.windows_reparse import parse_reparse_data, shorten_reparse_data
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_IS_REPARSE_POINT,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    CompressionMethod,
    CreateSystem,
    HashAlgorithm,
    MemberExtra,
    MemberStreams,
    MemberType,
    SevenZExtra,
    SpecialFileType,
    Verification,
)

_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_ATTRIBUTE_UNIX_EXTENSION = 0x8000


def _unix_mode(attrs: int | None) -> int | None:
    """The Unix ``st_mode`` in 7z's attribute word, or ``None`` when it holds none.

    Every 7z writer measured on Unix (7-Zip, p7zip and libarchive, and libarchive on
    Windows) sets FILE_ATTRIBUTE_UNIX_EXTENSION (``0x8000``) and puts the whole
    ``st_mode``, file type included, in the high word. Neither signal alone
    identifies one: ``0x8000`` is also Windows FILE_ATTRIBUTE_INTEGRITY_STREAM (ReFS),
    and Windows attributes above ``0xFFFF`` (PINNED ``0x80000``, which OneDrive sets)
    make the high word non-zero. A Windows word has no ``S_IFMT`` bits there, while
    every Unix ``st_mode`` does, so the file type is the test, as in 7-Zip 23.01,
    which lists ``0xa1ff0020`` as ``lrwxrwxrwx`` without the bit and ``0x01ff8020``
    with no Unix mode despite it.

    One Windows attribute breaks that: STRICTLY_SEQUENTIAL (``0x20000000``) puts
    ``S_IFCHR`` in the high word, and 7-Zip lists such a file as ``c---------``. Read
    as a device, the file could not be extracted, so a special file type (device,
    FIFO, socket, unknown) counts only with the ``0x8000`` bit that Unix writers set:
    a high word without the bit is not special. The one Windows word that still gets
    through is INTEGRITY_STREAM | STRICTLY_SEQUENTIAL from ReFS (``0x20008000``, and
    ``0x20008020`` with ARCHIVE): it is a char device with mode ``0``, as in 7-Zip,
    because nothing in the word tells it from a Unix char device with no permissions.

    Every field read from the mode (``mode``, the type, ``create_system``,
    ``extra["special_file_type"]``, which slot "Created" fills) asks this one test,
    so no two of them disagree about a record.
    """
    if attrs is None:
        return None
    unix_mode = attrs >> 16
    if not unix_mode & UNIX_FILE_TYPE_MASK:
        return None
    if is_special_file_mode(unix_mode) and not attrs & _FILE_ATTRIBUTE_UNIX_EXTENSION:
        return None
    return unix_mode


def _is_unix_directory(record: SevenZipFileRecord) -> bool:
    """True when the high word's Unix mode says ``S_IFDIR`` and the record has no stream.

    A record with a stream is never a directory, whatever its mode says, as in 7-Zip,
    which extracts an entry that has data as a regular file. Typing it a directory
    would skip its data on every read without an error.
    """
    if not record.emptystream:
        return False
    unix_mode = _unix_mode(record.attributes)
    return unix_mode is not None and stat.S_ISDIR(unix_mode)


def _is_windows_reparse_point(attrs: int | None) -> bool:
    """True when 7z's attribute word flags this entry as a Windows reparse point.

    A Unix-written member carries its mode in the high word, and a POSIX symlink is not
    a reparse point, so the low word's `0x400` is only read when the high word does not
    already say `S_IFLNK`. "Flagged as" is the whole claim: the reparse *tag*, which
    separates a junction from a Windows symlink, is in the member's data, not here.
    """
    if attrs is None or not attrs & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    unix_mode = _unix_mode(attrs)
    return unix_mode is None or not stat.S_ISLNK(unix_mode)


# ``\Z``, not ``$``: ``$`` also matches before a final newline, which would strip the
# suffix from ``name.7z\n`` and leave the newline in the member name.
# The part suffix has ``_NUMBERED_VOLUME_RE``'s shape, so ``big.7z.0000001`` (from
# ``split -d -a 7``) strips too. ``re.ASCII``: see that pattern.
_SEVENZIP_STEM_SUFFIX_RE = re.compile(
    r"\.7z(?:\.0*[0-9]{3,6})?\Z", re.IGNORECASE | re.ASCII
)


# The folder settles a wrong key inside the confirm prefix when a REJECTING_CODECS
# codec decodes the AES output. Filters never reject: ``MethodKind.LZMA_FAMILY`` also
# holds Delta and BCJ, which is why the check is by codec and not by method kind.
def _folder_codec_rejects(folder: SevenZipFolder) -> bool:
    """Whether a decoder of the decrypted bytes rejects random input (confirm rung 3).

    Only a coder downstream of an AES coder in decode order (it reads what AES
    decrypted, directly or through other coders) sees wrong-key garbage. A codec
    that decodes before AES reads the same bytes whatever the key, so it cannot
    reject one. Listing never validates the graph, so the walk tolerates any wiring.
    """
    coders = folder.coders
    graph = FolderGraph.of(folder)
    pending = [index for index, coder in enumerate(coders) if is_aes(coder.method)]
    seen: set[int] = set()
    while pending:
        for index in graph.consumers(pending.pop()):
            if index in seen:
                continue
            seen.add(index)
            method = lookup(coders[index].method)
            if method is not None and method.codec in REJECTING_CODECS:
                return True
            pending.append(index)
    return False


def _compression_coders(folder: SevenZipFolder) -> list[SevenZipCoder]:
    """The folder's coders from its output down each coder's first input.

    Listing never validates the graph (only decoding does, in ``plan_folder``), so this
    walk tolerates any wiring: it stops at a pack stream, an unbound input, a coder
    with no input or a coder it has already visited. A graph with no single output
    falls back to the coder list reversed, which is the same order for a linear chain
    written in list order.
    """
    coders = folder.coders
    graph = FolderGraph.of(folder)
    roots = graph.roots()
    if len(roots) != 1 or any(c.num_out_streams != 1 for c in coders):
        return list(reversed(coders))
    walk: list[SevenZipCoder] = []
    seen: set[int] = set()
    index: int | None = roots[0]
    while index is not None and index not in seen:
        seen.add(index)
        walk.append(coders[index])
        first_input = graph.inputs[index][:1]
        index = graph.producer(first_input[0]) if first_input else None
    return walk


@dataclass
class _SalvageOutcome:
    """What salvage found where the default open failed: the archive read from an
    end header it found (``find``) or from the streams of the packed area
    (``content``), whether a CRC-32 confirmed that header, where the start header
    puts the next header when it passes or was repaired (the packed area ends
    there), whether ``SalvageLimits.max_search_bytes`` stopped a search, and where
    the stream search's decode bound left candidates untried."""

    archive: SevenZipArchive | None = None
    find: EndHeaderFind | None = None
    confirmed: bool = False
    header_start: int | None = None
    limit_reached: bool = False
    #: The streams of the packed area listed as content members, when no end header
    #: was usable (``__salvaged__/7z-stream-NNNN.bin``), in archive order.
    content: list[ContentStream] | None = None
    #: The range, in the source, where the checks of a stream-search window ran
    #: out and its candidates were not tried (``WalkResult.work_cut``).
    work_cut: tuple[int, int] | None = None
    #: How many files the end header names whose folder starts in the bytes lost from
    #: the archive's start, and which are therefore not listed.
    lost_files: int = 0


@dataclass(frozen=True)
class _SalvageOpen:
    """A salvage open: the default's error, raised at the end of the pass, and what
    salvage found."""

    error: CorruptionError | TruncatedError
    outcome: _SalvageOutcome


@dataclass(frozen=True)
class _MemberRaw:
    """What the reader keeps on ``ArchiveMember._raw`` to find a member's data.

    ``folder_index`` and ``file_in_folder`` are copied from the record: None for a
    member with no stream, which reads as empty without a decode.
    """

    record: SevenZipFileRecord
    folder_index: int | None
    file_in_folder: int | None
    #: Where the member's bytes start in its folder's output: the sum of the earlier
    #: members' sizes in that folder. Zero for a member with no folder.
    folder_prefix: int
    #: How many bytes a read of a salvage content member whose size is not known may
    #: give (``ContentStream.read_size``); ``None`` for every other member.
    read_size: int | None = None


def _password_to_kdf_bytes(password: bytes) -> bytes:
    """The bytes 7z's key derivation hashes: the password as UTF-16LE.

    A password that is not UTF-8 cannot be re-encoded and is used as given.
    """
    try:
        return password.decode("utf-8").encode("utf-16le")
    except UnicodeDecodeError:
        return password


HEADER_PASSWORD_REJECTED = "Password(s) rejected for the 7z header"

# Omitting max_members on the archive-level entry point means the ListingLimits
# default, as in sevenzip.parser and rar.parser. None is the explicit UNLIMITED opt-out.
_DEFAULT_MAX_MEMBERS = ListingLimits().max_members
_DEFAULT_MAX_METADATA_BYTES = ListingLimits().max_metadata_bytes


class _ShiftedPaid:
    """A :class:`TailBudget`, which counts from the 7z's own start, as the
    ``PaidBytes`` of a search that counts in the source, from ``origin``."""

    def __init__(self, budget: TailBudget, origin: int) -> None:
        self._budget = budget
        self._origin = origin

    def unpaid(self, low: int, high: int) -> int:
        return self._budget.unpaid(low - self._origin, high - self._origin)

    def reach(self, low: int, budget: int) -> int:
        return self._budget.reach(low - self._origin, budget) + self._origin


def load_sevenzip_archive(
    fp: BinaryIO,
    *,
    passwords: _PasswordCandidates | None = None,
    key_cache: SevenZipKeyCache | None = None,
    stream_config: StreamConfig | None = None,
    collector: DiagnosticCollector | None = None,
    max_members: int | None = _DEFAULT_MAX_MEMBERS,
    max_metadata_bytes: int | None = _DEFAULT_MAX_METADATA_BYTES,
    will_read: Callable[[int, int], None] | None = None,
    budget: NestDraws | StageDraws | None = None,
) -> SevenZipArchive:
    """Two-phase header load: parse → decode encoded → re-parse → materialize.

    The one open flow: :class:`SevenZipReader` and the fuzz harnesses both call it.
    ``fp`` starts at the signature header. ``max_members`` and ``max_metadata_bytes``
    are the reader's ``ListingLimits``; both hold at open (``None`` disables one).
    ``will_read`` takes the next-header range hint
    (:func:`~archivey.internal.backends.sevenzip.parser.read_signature_and_next_header`).
    ``budget`` draws each decode of an encoded header, before it runs.
    """
    signature = read_signature_and_next_header(fp, will_read=will_read)
    if not signature.header_data:
        return empty_archive(signature)
    if signature.start_header_recovered_at is None:
        return _load_from_signature(
            fp,
            signature,
            passwords=passwords,
            key_cache=key_cache,
            stream_config=stream_config,
            collector=collector,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
            budget=budget,
        )
    # The start header was zero and the next header was found by its position, as
    # 7-Zip finds it. A header there that does not parse is the zero start header's
    # error, as 7-Zip refuses the archive then. An unknown property id counts too:
    # the ``01 04`` or ``17 06`` pair the rule takes can be bytes of another field
    # (a file time), and then what follows it is no header at all.
    try:
        archive = _load_from_signature(
            fp,
            signature,
            passwords=passwords,
            key_cache=key_cache,
            stream_config=stream_config,
            collector=collector,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
            budget=budget,
        )
    except (CorruptionError, TruncatedError, UnsupportedFeatureError) as exc:
        raise CorruptionError(ZEROED_START_ERROR) from exc
    archive.start_header_recovered_at = signature.start_header_recovered_at
    return archive


def _load_from_signature(
    fp: BinaryIO,
    signature: SignatureInfo,
    *,
    passwords: _PasswordCandidates | None,
    key_cache: SevenZipKeyCache | None,
    stream_config: StreamConfig | None,
    collector: DiagnosticCollector | None,
    max_members: int | None,
    max_metadata_bytes: int | None,
    budget: NestDraws | StageDraws | None,
    origin: int = 0,
) -> SevenZipArchive:
    """Parse, decode and materialize the next header ``signature`` holds. ``origin``
    is where the signature header is in ``fp`` (:func:`decode_encoded_header`)."""
    block = parse_header_block(signature.header_data, max_members=max_members)
    header_encrypted = False
    encoded_streams_end = 0
    if isinstance(block, EncodedHeader):
        header_encrypted = encoded_header_needs_password(block)
        encoded_streams_end = packed_streams_end(block.streams)
        block = _decode_encoded_header_block(
            fp,
            block,
            passwords=passwords if passwords is not None else _PasswordCandidates(),
            key_cache=key_cache if key_cache is not None else SevenZipKeyCache(),
            stream_config=stream_config,
            collector=collector,
            max_members=max_members,
            budget=budget,
            origin=origin,
        )
    assert isinstance(block, PlainHeader)
    _check_header_metadata(block, max_metadata_bytes)
    return materialize_archive(
        signature,
        block,
        is_header_encrypted=header_encrypted,
        encoded_streams_end=encoded_streams_end,
    )


def _check_header_metadata(header: PlainHeader, max_metadata_bytes: int | None) -> None:
    """Hold the names and comment a parsed header keeps to ``max_metadata_bytes``.

    Checked once the header has parsed, plain or decoded, so a refused archive fails
    at open, as ``max_members`` does, instead of when its members are registered. A
    wrong-password decode never reaches here: the candidate loop has already judged
    it. Each stored name is weighed by registration's weights, as ``name`` and as
    ``raw_name`` (two bytes per character, which under-weighs a character outside
    the BMP: it is two UTF-16 units). Registration weighs the normalized name, which
    can be shorter (``a/./b`` lists as ``a/b``), so such a name weighs a little more
    here. The header has its own bound, ``MAX_NEXT_HEADER_SIZE`` (64 MiB, stored or
    decoded); that is a fixed parser limit, not this budget, so it does not follow
    the caller's setting.
    """
    if max_metadata_bytes is None:
        return
    total = text_bytes(header.comment)
    for record in header.files:
        total += text_bytes(record.filename) + 2 * len(record.filename)
    # Unstamped: the header parses at open, where nothing that recovers from a
    # reader's own refusal runs.
    check_metadata_bytes(
        max_metadata_bytes,
        total,
        detail=f"7z header names and comment hold {total} bytes",
        owner=None,
    )


def _decode_encoded_header_block(
    fp: BinaryIO,
    encoded: EncodedHeader,
    *,
    passwords: _PasswordCandidates,
    key_cache: SevenZipKeyCache,
    stream_config: StreamConfig | None,
    collector: DiagnosticCollector | None,
    max_members: int | None,
    budget: NestDraws | StageDraws | None = None,
    origin: int = 0,
) -> PlainHeader:
    """Decode an encoded header and parse the plain header it holds.

    An encrypted header tries each password candidate in turn. Anything that shows
    the key is wrong becomes the header's rejected-password ``EncryptionError``.
    """

    def decode(password: bytes | None) -> bytes:
        if budget is not None:
            # Decoded whole into memory: drawn, or refused drawing nothing, before
            # the decoder runs. Each password candidate decodes it again.
            size = encoded_header_slice(encoded)[3]
            budget._draw_whole(size, "the encoded 7z header")
        return decode_encoded_header(
            fp,
            encoded,
            password=password,
            key_cache=key_cache,
            stream_config=stream_config,
            collector=collector,
            origin=origin,
        )

    if not encoded_header_needs_password(encoded):
        # Unencrypted self-copy or a hostile nested header stays CorruptionError.
        return parse_decoded_header(decode(None), max_members=max_members)

    def decrypt(password: bytes) -> PlainHeader:
        # AES header decrypt has no MAC: a wrong password yields garbage that fails
        # the codec (CorruptionError, or most often TruncatedError: wrong-key LZMA
        # usually ends short of the declared size) or property parsing, rather
        # than raising EncryptionError in decrypt. All are judged here, per
        # candidate, so a wrong first candidate moves on to the next one instead of
        # ending the attempt. The cost: damaged encoded-header bytes cannot be
        # told from a wrong key, so they read as a rejected password.
        # UnsupportedFeatureError / PackageNotInstalledError from decode (hostile
        # NumCyclesPower, missing cryptography) are not about the password and
        # pass through, as does a speedups kernel panic: a kernel bug, which no
        # key can cause.
        try:
            decoded = decode(_password_to_kdf_bytes(password))
        except CorruptionError as exc:
            if kernels.caused_by_panic(exc):
                raise
            raise EncryptionError(HEADER_PASSWORD_REJECTED) from exc
        try:
            plain = parse_decoded_header(decoded, max_members=max_members)
        except (
            CorruptionError,
            UnsupportedFeatureError,
        ) as exc:
            raise EncryptionError(HEADER_PASSWORD_REJECTED) from exc
        # O8: 7zAES has no password check value. Wrong-key garbage occasionally
        # LZMA-decodes into a header that parses with zero file records (py7zr
        # omits the encoded-header folder CRC). Legitimate writers never encrypt
        # an empty header — treat that as a rejected password.
        if not plain.files:
            raise EncryptionError(HEADER_PASSWORD_REJECTED)
        return plain

    try:
        return passwords.attempt(None, decrypt)
    except _PasswordCandidatesExhausted as exc:
        # Keep "required" apart from "rejected", but name the header in both
        # messages: a listing that needs a password is a different problem from a
        # wrong password on the header.
        if exc.message.startswith("Password required"):
            raise EncryptionError("Password required to decrypt the 7z header") from exc
        raise EncryptionError(HEADER_PASSWORD_REJECTED) from exc


def _infer_nameless_member_name(archive_name: str | None) -> str:
    return infer_member_name_from_archive(
        archive_name, strip_suffix_re=_SEVENZIP_STEM_SUFFIX_RE
    )


def _folder_position(member: ArchiveMember) -> int:
    """``member``'s index among its folder's members (its data order in the folder)."""
    raw = member._raw
    assert isinstance(raw, _MemberRaw) and raw.file_in_folder is not None
    return raw.file_in_folder


def _count(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def _member_stream_size(member: ArchiveMember) -> int:
    if member.size is not None:
        return member.size
    raw = member._raw
    if isinstance(raw, _MemberRaw) and raw.read_size is not None:
        return raw.read_size
    return 0


def _member_crc(member: ArchiveMember) -> int | None:
    """``member``'s stored CRC-32 as an integer, or ``None`` when it has none."""
    raw = member.hashes.get(HashAlgorithm.CRC32) if member.hashes else None
    if not isinstance(raw, bytes):
        return None
    return int.from_bytes(raw, "big") & 0xFFFFFFFF


# Read size for the gap a deferred folder seek hashes (``_FolderChecks._settle_gap``).
_FOLDER_GAP_CHUNK = 1 << 20


class _FolderChecks(DelegatingStream):
    """Hash a 7z folder's decode from its first byte, for the checks no member owns.

    Two checks, each run only when it can prove something a member stream cannot:

    - ``folder_crc``: the folder's unpack digest. When the decode reaches the folder's
      end with every byte hashed in order and the digest matches, ``on_folder_match``
      runs. It is how a member with no CRC of its own, in a folder of several,
      reaches ``CHECKSUM`` (``verification-level-redesign``, the spanning checks).
      When it does not match, ``on_folder_mismatch`` builds the error and it is
      kept as ``failure``: the read that hashed the folder's last byte still returns
      its bytes, and :class:`_FolderEndCheck` raises it from that member's next read,
      the one at its end, as a member's own CRC failure raises. That member's own
      verifier probes its end with that same read, before its own CRC verdict, so
      when the member carries a CRC (``tail``: its start and CRC) the hash here
      checks it too, and ``on_folder_mismatch`` learns whether it matched (``None``:
      no such CRC). When it did not, the member's own error is the one to raise, so
      ``on_folder_mismatch`` returns ``None`` and the end read raises nothing here.
    - ``anchors``: ``(start, size, crc)`` of the folder's members that carry a CRC, in
      folder order. The first that matches runs ``on_key_proved``: a wrong key does
      not decrypt to bytes that match a CRC, so the folder's password is confirmed.
      Only a folder whose password was accepted without such a proof passes any.

    The hash runs only over a decode from offset 0 with no gap. A forward seek from the
    position already hashed keeps it when the inner would decode the skipped bytes
    anyway (its resume point for the target is at or before that position, the rule
    ``MemberVerifier.seek`` follows, DR-4a): the seek only records the target, and the
    next read reads the gap through the hash first (``_settle_gap``). This is how a
    ``seekable_members=True`` read of a compressed folder's last member, which seeks
    its decoder to the member's start, still checks the folder CRC. Any other seek
    (one the inner can jump, as in a stored folder, or one back) stops the hash, and a
    seek to 0 starts it again. A match found twice runs its callback twice, which the
    callbacks allow. Changes no byte, so the verification level looks through it.
    """

    forwards_resume_offset = True
    forwards_verification = True
    # Hashing is a side effect of ``read``: ``readinto`` must not bypass it.
    readinto_passthrough = False

    def __init__(
        self,
        inner: BinaryIO,
        *,
        size: int,
        folder_crc: int | None,
        anchors: tuple[tuple[int, int, int], ...],
        on_folder_match: Callable[[], None],
        on_folder_mismatch: Callable[[int, bool | None], SpanningCheckError | None],
        on_key_proved: Callable[[], None],
        on_folder_unreachable: Callable[[BaseException | None], None] = lambda _: None,
        tail: tuple[int, int] | None = None,
    ) -> None:
        super().__init__(inner)
        self._on_folder_unreachable = on_folder_unreachable
        self._size = size
        self._folder_crc = folder_crc
        self._tail = tail
        self._anchors = anchors
        self._on_folder_match = on_folder_match
        self._on_folder_mismatch = on_folder_mismatch
        # The error of a whole in-order decode whose CRC did not match; a later
        # decode from 0 that matches clears it.
        self.failure: SpanningCheckError | None = None
        self._on_key_proved = on_key_proved
        # A forward seek whose gap the next read hashes first: its target. The inner
        # stays at ``_pos`` until then. ``None`` when no gap is due.
        self._gap_target: int | None = None
        self._restart()

    def _restart(self) -> None:
        # ``_pos``: bytes hashed in order from offset 0, ``None`` once a seek broke
        # the run. ``_next_anchor`` is the anchor being hashed, past the last once
        # one matched: one proof is enough.
        self._pos: int | None = 0
        self._crc = 0
        self._tail_crc = 0
        self._next_anchor = 0
        self._anchor_crc = 0

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        try:
            if self._gap_target is not None and n != 0:
                self._settle_gap()
            data = read_blocking(self._inner, n)
        except Exception as e:
            # The decode failed before the folder's end, so its CRC cannot run.
            self._report_unreachable(e)
            raise
        if data and self._pos is not None:
            self._hash(data)
        elif not data and n != 0 and self._pos is not None and self._pos < self._size:
            # The decode ended short of the folder's end: the same.
            self._report_unreachable(None)
        return data

    def _report_unreachable(self, cause: BaseException | None) -> None:
        if self._folder_crc is not None:
            self._on_folder_unreachable(cause)

    def _settle_gap(self) -> None:
        """Read and hash from ``_pos`` up to the deferred seek's target.

        The inner would decode these bytes anyway to reach the target, so this costs
        only the hash. A decode error in the gap raises from this read, as the inner's
        own lazy seek would raise it; the inner is then sent to the target, a seek that
        decodes nothing, so a caller that reads on gets what the plain seek would give.
        A gap cut short by the decode's end leaves the inner there, as the plain seek
        would.
        """
        target = self._gap_target
        assert target is not None and self._pos is not None
        self._gap_target = None
        try:
            while self._pos < target:
                piece = read_blocking(
                    self._inner, min(_FOLDER_GAP_CHUNK, target - self._pos)
                )
                if not piece:
                    return
                self._hash(piece)
        except BaseException:
            self._pos = None
            with suppress(Exception):
                self._inner.seek(target)
            raise

    def _hash(self, data: bytes) -> None:
        start = self._pos
        assert start is not None
        end = start + len(data)
        self._pos = end
        if self._folder_crc is not None and start < self._size:
            self._crc = zlib.crc32(data, self._crc)
            tail = self._tail
            if tail is not None and end > tail[0]:
                lo = max(start, tail[0])
                self._tail_crc = zlib.crc32(
                    memoryview(data)[lo - start :], self._tail_crc
                )
            if end == self._size:
                if self._crc != self._folder_crc:
                    # The last chunk's bytes are returned, not withheld; the folder's
                    # error follows at the reading member's end (``_FolderEndCheck``).
                    tail_matched = None if tail is None else self._tail_crc == tail[1]
                    self.failure = self._on_folder_mismatch(self._crc, tail_matched)
                else:
                    self.failure = None
                    self._on_folder_match()
        anchors = self._anchors
        if self._next_anchor >= len(anchors):
            return
        view = memoryview(data)
        while self._next_anchor < len(anchors):
            a_start, a_size, a_crc = anchors[self._next_anchor]
            a_end = a_start + a_size
            lo, hi = max(start, a_start), min(end, a_end)
            if lo < hi:
                self._anchor_crc = zlib.crc32(
                    view[lo - start : hi - start], self._anchor_crc
                )
            if end < a_end:
                return
            if self._anchor_crc == a_crc:
                self._next_anchor = len(anchors)
                self._on_key_proved()
                return
            self._next_anchor += 1
            self._anchor_crc = 0

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        offset, whence = check_seek_args(offset, whence)
        due = self._gap_target
        here = due if due is not None else self._pos
        target: int | None = None
        planned: BaseException | None = None
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR and here is not None:
            target = max(0, here + offset)
        if (
            target is not None
            and self._pos is not None
            and self._pos < target < self._size
            and self._checks_pending()
        ):
            # A report the planning escalated (an index build) is this seek's: it
            # raises once the seek has moved, as the inner's own seek raises it.
            resume, planned = ask_seek_resume_offset(self._inner, target)
            if resume is not None and resume <= self._pos:
                self._gap_target = target
                if planned is not None:
                    raise planned
                return target
        if due is not None:
            # The inner is still at ``_pos``, not at the deferred target: a relative
            # seek must count from the target.
            self._gap_target = None
            if whence == io.SEEK_CUR:
                offset, whence = max(0, due + offset), io.SEEK_SET
        try:
            pos = self._inner.seek(offset, whence)
        except BaseException:
            # It may have moved part of the way, so nothing more is in order.
            self._pos = None
            raise
        if pos == 0:
            self._restart()
        elif pos != self._pos:
            self._pos = None
        if planned is not None:
            raise planned
        return pos

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        target = self._gap_target
        return self._inner.tell() if target is None else target

    def _checks_pending(self) -> bool:
        """Whether a hash over the rest of the folder could still prove anything."""
        return self._folder_crc is not None or self._next_anchor < len(self._anchors)


def _folder_checks_under(stream: object) -> _FolderChecks | None:
    """The :class:`_FolderChecks` a member's stream reads through, if any.

    Follows the slice (``_stream``) and pass-through layers (``_inner``) down to the
    folder decode; a handful of layers, so the bound only stops a cycle.
    """
    for _ in range(8):
        if isinstance(stream, _FolderChecks):
            return stream
        nxt = getattr(stream, "_stream", None)
        if nxt is None:
            nxt = getattr(stream, "_inner", None)
        if nxt is None:
            return None
        stream = nxt
    return None


class _FolderEndCheck(DelegatingStream):
    """Raise a failed folder CRC from the member's read at its end.

    :class:`_FolderChecks` returns the bytes of the read that reaches the folder's
    end, so the member's own CRC checks them first; the folder's error is raised here,
    from the next read, which finds the member's end. Only a read that returns
    nothing asks, so a member that ends before the folder's end never raises it.
    """

    forwards_resume_offset = True
    # Changes no byte, so the verification level looks through it.
    forwards_verification = True
    readinto_passthrough = False

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        data = self._inner.read(n)
        if not data and n != 0:
            checks = _folder_checks_under(self._inner)
            if checks is not None and checks.failure is not None:
                raise checks.failure
        return data


class _KeptOutput:
    """The :class:`KeptBlock` of the folder ``index``, and what ``read()`` and ``open()``
    had it decode, as ``SolidOpens`` records it of ordinary opens. The record gets it
    when the block is dropped: until then nothing is decoded again."""

    __slots__ = ("_dropped", "_lock", "_opened", "_solid_opens", "block", "index", "to")

    def __init__(self, index: int, block: KeptBlock, solid_opens: SolidOpens) -> None:
        self.index = index
        self.block = block
        #: How far opens had it decode: where an ordinary open's kept decoder would be.
        #: The block itself decodes in larger steps, and for passes.
        self.to = 0
        self._opened = SolidDecoded()
        self._solid_opens = solid_opens
        self._dropped = False
        self._lock = threading.Lock()

    def note_open(self, run: SolidRun) -> None:
        end = run.offset + run.size
        with self._lock:
            if end <= self.to:
                return
            self._opened.add(run._replace(start=self.to))
            self.to = end
            if self._dropped:
                # Another thread's read took the block's place during this one.
                self._solid_opens.add_decoded(self.index, self._opened)

    def drop(self) -> None:
        with self._lock:
            self._dropped = True
            self._solid_opens.add_decoded(self.index, self._opened)


@dataclass(frozen=True)
class _KeptFolder:
    """A folder's decoder left where the last member read from it stopped, for an
    ``open()`` of a member further on (``SevenZipReader._take_folder``)."""

    index: int
    stream: BinaryIO
    position: int


class _LentFolder(DelegatingStream):
    """A folder's decode while one member's stream reads it, forward only.

    Counts the position in the folder's output from ``position``, where ``inner``
    stands. Closing it gives ``inner`` back through ``give_back`` with the position
    reached, unless a read raised or met the decode's end: that decoder is spent, and
    is closed, so the next open decodes the folder afresh and raises what this one did.
    ``on_stop`` gets that position first, either way.
    """

    # Changes no byte, so the verification level looks through it.
    forwards_verification = True
    readinto_passthrough = False
    _SUBCLASS_CLOSES_INNER = True

    def __init__(
        self,
        inner: BinaryIO,
        position: int,
        give_back: Callable[[BinaryIO, int], None],
        on_stop: Callable[[int], None],
    ) -> None:
        self._position = position
        self._give_back = give_back
        self._on_stop = on_stop
        self._spent = False
        super().__init__(inner)

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        # Until the read returns: whatever it raises leaves the decoder spent.
        spent, self._spent = self._spent, True
        data = read_blocking(self._inner, n)
        self._position += len(data)
        self._spent = spent or (not data and n != 0)
        return data

    @override
    def seekable(self) -> bool:
        return False

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        raise io.UnsupportedOperation("seek")

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        return self._position

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._on_stop(self._position)
            if self._spent:
                self._inner.close()
            else:
                self._give_back(self._inner, self._position)
        finally:
            super().close()


class _LazyFolder:
    """A folder's ``SolidBlockReader``, opened on the first read into it.

    It holds one folder at a time: a caller moving to another folder must ``close()``.
    """

    def __init__(self, open_folder: Callable[[int, ArchiveMember], BinaryIO]) -> None:
        self._open_folder = open_folder
        self._solid: SolidBlockReader | None = None
        self._index: int | None = None

    def get(self, folder_index: int, member: ArchiveMember) -> SolidBlockReader:
        assert self._index is None or self._index == folder_index
        if self._solid is None:
            self._solid = SolidBlockReader(
                self._open_folder(folder_index, member), refusal=refusal_after_interrupt
            )
            self._index = folder_index
        return self._solid

    def close(self) -> None:
        if self._solid is not None:
            self._solid.close()
            self._solid = None
            self._index = None


class _HeadThenRestStream(ReadOnlyIOStream):
    """A member's content when its first bytes were already read from its stream.

    Gives ``head``, then the rest of ``rest``. ``rest`` is the member's own stream,
    which verifies the member's size and CRC once it is read to its end. Owns
    ``rest``. Forward-only, like the folder decode under it.

    ``read(n)`` is full-count, as ``ArchiveStream`` requires of its inner stream: it
    returns ``n`` bytes unless the member ends (ADR 0014). A read that crosses the end
    of ``head`` takes the remainder from ``rest`` in the same call. One call is
    enough, because ``rest`` is full-count too.
    """

    def __init__(self, head: bytes, rest: BinaryIO) -> None:
        super().__init__()
        self._rest = rest
        self._head = head

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        if not self._head:
            return self._rest.read(n)
        if n < 0:
            data = self._head + self._rest.read()
            self._head = b""
            return data
        data = self._head[:n]
        if len(data) < n:
            # The head counts as read only once the rest returns: a read of it that
            # raises leaves the head for the retry.
            data += self._rest.read(n - len(data))
        self._head = self._head[n:]
        return data

    def decoder_layers_below(self) -> tuple[BinaryIO]:
        """``rest``, for ``retire_decoder_children``."""
        return (self._rest,)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._rest.close()
        finally:
            super().close()


def _ahead_dictionary(folder: SevenZipFolder) -> int | None:
    """The dictionary size of a folder that threads may decode ahead: one plain LZMA2
    stream, large enough to gain from it. ``None`` for any other, and for one whose
    coder properties are damaged: its own open raises that, if the pass reads it."""
    if folder_unpack_size(folder) < MIN_UNIT_SIZE:
        return None
    try:
        if not is_plain_lzma2(folder):
            return None
        return plain_lzma2_filters(folder)[0]["dict_size"]
    except ArchiveyError:
        return None


class _FoldersAhead:
    """The folders of one pass, decoded ahead of it on threads."""

    def __init__(
        self,
        reader: SevenZipReader,
        threads: int,
        room: int | None,
        copies: FileCopyPass,
    ) -> None:
        self._reader = reader
        self._copies = copies
        self._threads = threads
        # The decoder memory left beside the units' decoders; ``None`` for no limit.
        self._room = room
        self._entered = -1  # The folder the pass is in.
        self._segments: dict[int, list[AheadUnit] | None] = {}
        self.decode_ahead = DecodeAhead(self._units(), threads)

    def _folder(self, index: int) -> list[AheadUnit] | None:
        if index not in self._segments:
            self._segments[index] = self._reader._ahead_segments(index, self._threads)
        return self._segments[index]

    def _decodes_alone(self, index: int) -> bool:
        """Whether the folder is decoded without threads, by decoders that do not fit
        in ``max_decoder_memory`` beside the units'."""
        if self._room is None or self._folder(index) is not None:
            return False
        try:
            memory = folder_decoder_memory(self._reader._archive.folders[index])
        except ArchiveyError:  # The folder's own open raises it.
            memory = None
        return memory is None or memory > self._room

    def enter(self, index: int) -> None:
        """The pass is about to open the folder's decoders."""
        self._entered = index
        if self._decodes_alone(index):
            self.decode_ahead.drain()

    def enter_in_one_step(self, index: int) -> bool:
        """Whether the pass may read the folder in one step, which it is then about to
        do: not one that the threads decode, or that is decoded without them."""
        if self.reads(index) or self._decodes_alone(index):
            return False
        self.enter(index)
        return True

    def _units(self) -> Iterator[AheadUnit | None]:
        ends = self._wanted_ends()
        for index in range(len(self._reader._archive.folders)):
            left = None if ends is None else ends.get(index, 0)
            if left is not None and left <= 0:
                continue
            if self._decodes_alone(index):
                # Nothing after it is decoded before the pass is past it.
                while self._entered <= index:
                    yield None
                continue
            # A pass reads folders in order, so the units of one before it are gone.
            if left is None:
                yield from self._folder(index) or ()
                continue
            for unit in self._folder(index) or ():
                yield unit if left >= unit.size else replace(unit, read_whole=False)
                left -= unit.size
                if left <= 0:
                    break

    def _wanted_ends(self) -> dict[int, int] | None:
        """Where the last member the pass reads ends in each folder that has one;
        ``None`` when the pass cannot say up front which it reads."""
        if self._copies.wanted is None:
            return None
        ends: dict[int, int] = {}
        for member in self._reader._listed:
            raw = member._raw
            assert isinstance(raw, _MemberRaw)
            # The pass reads a link's target whether or not it yields the link.
            if raw.folder_index is not None and (
                member.type is MemberType.SYMLINK or self._copies.yields(member)
            ):
                size = raw.record.uncompressed_size or 0
                ends[raw.folder_index] = raw.folder_prefix + size
        return ends

    def over(self, index: int, serial: BinaryIO) -> BinaryIO:
        """``serial``, the folder's decode without threads, read ahead."""
        keys = [unit.key for unit in self._folder(index) or ()]
        return AheadStream(self.decode_ahead, keys, serial)

    def reads(self, index: int) -> bool:
        """Whether the folder is decoded ahead."""
        return self._folder(index) is not None

    def close(self) -> None:
        self.decode_ahead.close()


#: The largest solid folder whose small files are read from memory (``KeptBlock``): what
#: the reader then holds until it reads another such folder or is closed.
_KEPT_BLOCK_SIZE = 8 * 1024 * 1024


class SevenZipReader(BaseArchiveReader):
    """Reads 7z archives using the native parser and shared codec streams."""

    _MEMBER_LIST_UPFRONT = True
    _LINK_TARGETS_IN_DATA = True
    _DECODES_AHEAD = True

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
            ArchiveFormat.SEVEN_Z,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        del encoding  # 7z stores names as UTF-16LE.
        self._source = source
        self._passwords = passwords or _PasswordCandidates()
        self._watch_provider_of(passwords)
        kdf_budget = KeyDerivationBudget(self._config.decoder_limits)
        self._usage.watch_key_derivation(kdf_budget)
        self._key_cache = SevenZipKeyCache(budget=kdf_budget)
        self._folder_passwords: dict[int, bytes | None] = {}
        # Folders whose password was accepted on an INCONCLUSIVE confirm: no checksum
        # vouched for the key, so a member stream abandoned before its digest reports
        # ``ENCRYPTED_MEMBER_UNVERIFIED``.
        self._folders_unconfirmed: set[int] = set()
        # A symlink's target is its member data, usually mid-way through a solid
        # folder, so link bytes are read ahead of resolution, a folder at a time
        # (``dev-docs/formats/7z.md``, "Link target rules"):
        # by listing's folder sweep, or by a pass in either mode as its cursor reaches
        # the link; an abandoned pass leaves its entries for a later listing or pass.
        # Keyed by member id. A value that is an exception is the failed read,
        # raised again when the link resolves, so it gets the handling a direct read
        # would have got. Bytes stay charged to ``max_metadata_bytes`` while they are
        # here; a reparse point's are cut to what its parse uses. An error is kept
        # without its traceback, whose frames would weigh three times the error itself.
        self._link_data: dict[int, bytes | ArchiveyError] = {}
        # The link member a data pass is on, and how to open it from that pass's own
        # folder decode. Valid only until the pass moves on; ``extract_all`` reads an
        # accepted link through it (``_link_data_stream``). A pass has the reader to
        # itself, so only the pass's own call can take the offer.
        self._pass_link: (
            tuple[ArchiveMember, Callable[[], ArchiveStreamImpl]] | None
        ) = None
        # The decoder of the folder the last ``open()`` read, for an open of a member
        # further on (``_take_folder``). At most one, and any other folder decode
        # closes it first. Under ``concurrent_operations`` it can exist beside one
        # decoder for each stream still open.
        self._kept_folder: _KeptFolder | None = None
        self._kept_folder_lock = threading.Lock()
        # The last small solid folder that small files were read from, replaced under
        # the lock above: two threads that both miss it decode it twice.
        self._kept_block: _KeptOutput | None = None
        # ``into``: where a read() or open() on this thread learns which block served
        # it.
        self._block_served = threading.local()
        self._one_step_folders: dict[int, bool] = {}
        # A member's or coder's compressed data is the codec's whole input, so a
        # byte its codec leaves unread is refused (``StreamConfig.refuse_input_after_end``).
        self._stream_config = stream_config_from_archivey(
            self._config,
            streaming=streaming,
            seekable=MemberStreams.SEEKABLE in member_streams,
            refuse_input_after_end=True,
            usage=self._usage,
        )
        if not source.seekable():
            raise StreamNotSeekableError(
                "7z archives require a seekable source: the header and packed streams "
                "are addressed by offsets.",
                archive_name=archive_name,
                source_format=ArchiveFormat.SEVEN_Z,
            )
        self._shared = SharedSource(
            source,
            wrap_handle=self._seek_handle_wrapper(),
            refuse_reentry=refuse_reentered_read,
        )
        # Every offset a 7z archive records is relative to its signature header, so the
        # whole file geometry is rebased once here instead of each seek learning about
        # stubs: ``_view`` is the only thing that knows byte 0 of the archive is not
        # byte 0 of the source. ``start_offset`` is detection's ``payload_offset``; the
        # scan on top of it is what makes forced ``format=SEVEN_Z`` work on an SFX file
        # with no detection involved.
        # Where the archive's region ends: a signed executable's certificate table
        # follows it, read from the executable's headers by detection or, under a
        # forced ``format=``, by ``open_archive`` (``ReadBackend.open_read``). Every
        # view stops there (``_view``), so nothing at or past it is read, and no
        # signature inside the table is taken for the archive's.
        self._end: int | None = end_offset
        # A PE program's resources, when the archive may be stored as one: bytes
        # after that resource belong to the program (``_report_trailing_data``).
        self._program_resources = program_resources
        # Set when no signature was found and salvage may look past that, since the
        # format came from ``format=`` or the name (``SalvageState.lost_start``). The
        # origin is then where the source starts, until salvage finds an end header
        # that says where the signature was.
        self._signature_error: CorruptionError | TruncatedError | None = None
        self._origin = start_offset
        probe = self._region_view(start_offset)
        try:
            self._origin += find_signature_offset(probe)
        except (CorruptionError, TruncatedError) as exc:
            if not self._salvage_mode.lost_start:
                raise
            self._signature_error = exc
        finally:
            probe.close()
        self._volume_count = source.volume_count
        # Set when the default open failed and salvage read the archive anyway: the
        # pass ends in the default's error (``_iter_members``).
        self._salvaged: _SalvageOpen | None = None
        self._archive = self._load_archive()
        self._report_recovered_start_header()
        self._init_folder_caches(self._archive)
        self._members = self._build_members()
        self._report_salvaged_members()
        self._folder_members = self._members_by_folder()
        # Folders whose unpack digest proves bytes no member's own CRC covers: several
        # members, and one with no CRC. A one-file folder's digest is already its
        # member's (the parser hands it over).
        self._folder_crc_only: dict[int, int] = {}
        # The folders of ``_folder_crc_only`` whose latest whole in-order decode
        # matched the digest. ``verify_all()`` reads the members of every other one again
        # (``_awaiting_spanning_checks``).
        self._folder_crc_passed: set[int] = set()
        self._key_anchor_cache: dict[int, tuple[tuple[int, int, int], ...]] = {}
        # ``_folder_last_member`` per folder, filled on first use: each member's open
        # asks, and a scan per open makes a folder's read quadratic in its size.
        self._folder_last: dict[int, ArchiveMember | None] = {}
        # Each folder's restart points, found so far (``_folder_restarts``).
        self._restarts: dict[int, Lzma2Restarts | None] = {}
        for index, members in self._folder_members.items():
            folder = self._archive.folders[index]
            if (
                folder.digest_defined
                and folder.crc is not None
                and any(_member_crc(m) is None for m in members)
            ):
                self._folder_crc_only[index] = folder.crc & 0xFFFFFFFF
                # A read of the whole folder in order runs that digest, so it is
                # what these members can reach (``verifiable``). Damage that stops
                # the decode does not lower it (``_folder_crc_unreachable``).
                for member in members:
                    if _member_crc(member) is None:
                        mark_spanning_checksum(member)
        if self._salvaged is None:
            # A salvaged archive's end is not known, and its pass ends in an error.
            self._report_trailing_data()

    def _view(self, start: int, length: int | None = None) -> BinaryIO:
        """A source view whose ``start`` is measured from the signature header.

        The single place the self-extracting stub is subtracted: pack offsets, the
        next-header seek and the encoded-header slices are all signature-relative
        already, so they keep working unchanged for an archive that begins mid-file. In
        salvage mode the signature header may lie before the source's start
        (``_find_lost_start_header``): nothing asks for the bytes lost.
        """
        return self._region_view(self._origin + start, length)

    def _region_view(self, start: int, length: int | None = None) -> BinaryIO:
        """A view of the source from ``start``, cut at the region's end when a
        certificate table follows the archive (``ReadBackend.open_read``)."""
        if self._end is not None:
            room = max(0, self._end - start)
            length = room if length is None else min(length, room)
        return self._shared.view(start, length)

    def _load_archive(self) -> SevenZipArchive:
        # The header is the listing: decoding it at open counts toward
        # ``ListingLimits.max_decoded_bytes``, as a walk step's decoding does.
        with self._listing_work():
            return self._load_archive_counted()

    def _load_archive_counted(self) -> SevenZipArchive:
        try:
            if self._signature_error is not None:
                raise self._signature_error
            return self._load_default()
        except (CorruptionError, TruncatedError) as exc:
            if not self._salvage_mode.enabled:
                raise
            return self._salvage_archive(exc)

    def _load_default(self) -> SevenZipArchive:
        return load_sevenzip_archive(
            self._view(0),
            passwords=self._passwords,
            key_cache=self._key_cache,
            stream_config=self._stream_config,
            collector=self._diagnostics_collector,
            max_members=self._config.listing_limits.max_members,
            max_metadata_bytes=self._config.listing_limits.max_metadata_bytes,
            will_read=lambda start, end: self._will_read(
                self._origin + start, self._origin + end
            ),
            budget=self._stage_draws,
        )

    # Salvage (ArchiveyConfig(salvage=...)) --------------------------------------------

    def _salvage_archive(
        self, error: CorruptionError | TruncatedError
    ) -> SevenZipArchive:
        """Read the archive the default open refused with ``error``, in salvage mode.

        Tries the start-header and end-header repairs and reads the archive from the
        first end header that passes. With no usable end header it walks the packed
        area: a copy of the end header found there is read as the end header, and
        otherwise the streams found there are listed as content members. Either way
        the open succeeds and the pass ends in ``error`` (``_iter_members``), whose
        message then says what salvage did. Only a source with no signature in which
        salvage finds nothing is refused at open. ``dev-docs/formats/7z.md`` §2.6 has
        the rules.
        """
        view = self._view(0)
        try:
            outcome = self._find_salvage_header(view)
        finally:
            view.close()
        self._salvaged = _SalvageOpen(error, outcome)
        if outcome.archive is not None:
            return outcome.archive
        if self._signature_error is not None:
            # No signature, and nothing else that says this is a 7z: only the name or
            # ``format=`` did (``dev-docs/topics/salvage.md``).
            raise self._salvage_error() from error
        return empty_archive(SignatureInfo(0, 4, b"", SIGNATURE_HEADER_SIZE))

    def _find_salvage_header(self, view: BinaryIO) -> _SalvageOutcome:
        file_size = view.seek(0, io.SEEK_END)

        def read_at(offset: int, size: int) -> bytes:
            view.seek(offset)
            return read_exact(view, size)

        outcome = _SalvageOutcome()
        refused = RefusedHeaders()
        signature = read_at(0, SIGNATURE_HEADER_SIZE)
        if len(signature) < SIGNATURE_HEADER_SIZE:
            return outcome
        fields = unpack_signature_header(signature)
        start_header = signature[12:SIGNATURE_HEADER_SIZE]
        budget = TailBudget(self._salvage_mode)
        if self._signature_error is not None:
            # The version is by the signature, so as likely damaged.
            signature = MAGIC_7Z + b"\x00\x04" + signature[8:]
            if not fields.start_header_crc_ok:
                self._find_lost_start_header(
                    view, signature, read_at, file_size, budget, outcome, refused
                )
                self._raise_refused(refused, outcome)
                return outcome
        elif fields.major_version != 0:
            return outcome
        if fields.start_header_crc_ok:
            outcome.header_start = SIGNATURE_HEADER_SIZE + fields.next_header_offset
            find = self._reused_next_header(fields, read_at, file_size, refused)
            if find is None and self._signature_error is not None:
                find = repair_stored_fields(start_header, read_at, file_size)
                if find is not None:
                    find = replace(find, rule="signature")
            if find is not None:
                self._try_salvage_load(view, signature, find, outcome)
        elif start_header_is_zero(signature):
            # The default's rule for a zeroed start header failed; R4 looks further.
            for start, data in zeroed_start_candidates(
                read_at,
                file_size,
                budget,
                max_members=self._config.listing_limits.max_members,
                refused=refused,
            ):
                find = EndHeaderFind(start, data, "R4", crc_checked=False)
                if self._try_salvage_load(view, signature, find, outcome):
                    break
        else:
            stored_crc = int.from_bytes(signature[8:12], "little")
            find = (
                repair_stored_fields(start_header, read_at, file_size)
                or repair_one_byte(start_header, stored_crc, read_at, file_size)
                or search_tail_crc(start_header, read_at, file_size, budget)
            )
            if find is not None:
                outcome.header_start = find.start
                self._try_salvage_load(view, signature, find, outcome)
        if outcome.archive is None:
            budget.stopped(file_size)
            outcome.limit_reached = self._salvage_mode.limit_reached
        if outcome.archive is None and not outcome.limit_reached:
            self._walk_packed_area(
                view, signature, read_at, file_size, budget, outcome, refused
            )
        self._raise_refused(refused, outcome)
        return outcome

    @staticmethod
    def _raise_refused(refused: RefusedHeaders, outcome: _SalvageOutcome) -> None:
        """Raise the error of a header that names more than ``max_members`` members,
        and may be the real one, when no other header loaded."""
        if refused.first is not None and (outcome.archive is None or outcome.content):
            raise refused.first

    def _find_lost_start_header(
        self,
        view: BinaryIO,
        signature: bytes,
        read_at: ReadAt,
        file_size: int,
        budget: TailBudget,
        outcome: _SalvageOutcome,
        refused: RefusedHeaders,
    ) -> None:
        """Read an archive whose start is lost from the end header in its tail, found
        as for a zeroed start header (R4). Every offset in it counts from the
        signature header, whose place the end header's own gives
        (:func:`lost_start_origin`): that becomes the reader's origin, before the
        source's start when bytes are gone. A folder that starts in the lost bytes
        cannot be read, so its files are left out. With no end header, the streams of
        the source are searched for from its first byte."""
        source_start = self._origin
        for start, data in zeroed_start_candidates(
            read_at,
            file_size,
            budget,
            max_members=self._config.listing_limits.max_members,
            refused=refused,
        ):
            origin = lost_start_origin(start, data)
            if origin is None:
                continue
            find = EndHeaderFind(start - origin, data, "lost", crc_checked=False)
            if self._try_salvage_load(view, signature, find, outcome, origin=origin):
                self._origin = source_start + origin
                self._drop_lost_folders(source_start, outcome)
                return
        budget.stopped(file_size)
        outcome.limit_reached = self._salvage_mode.limit_reached
        if not outcome.limit_reached:
            self._walk_packed_area(
                view, signature, read_at, file_size, budget, outcome, refused
            )

    def _drop_lost_folders(self, source_start: int, outcome: _SalvageOutcome) -> None:
        """Leave out the files of each folder with a packed stream that starts before
        ``source_start``, and record the bytes before the first folder kept."""
        archive, find = outcome.archive, outcome.find
        assert archive is not None and find is not None
        base = self._origin + archive.pack_pos
        # Where the first folder kept starts, or the end header when none is.
        first = self._origin + find.start
        lost: set[int] = set()
        pack = 0
        for index, folder in enumerate(archive.folders):
            count = len(folder.packed_indices)
            starts = archive.pack_positions[pack : pack + count]
            pack += count
            if any(base + position < source_start for position in starts):
                lost.add(index)
            else:
                first = min([first, *(base + position for position in starts)])
        kept = [record for record in archive.files if record.folder_index not in lost]
        outcome.lost_files = len(archive.files) - len(kept)
        archive.files = kept
        if first > source_start:
            self._salvage_mode.record_region(
                layer=ARCHIVE_LAYER, offset=source_start, length=first - source_start
            )

    def _walk_packed_area(
        self,
        view: BinaryIO,
        signature: bytes,
        read_at: ReadAt,
        file_size: int,
        budget: TailBudget,
        outcome: _SalvageOutcome,
        refused: RefusedHeaders,
    ) -> None:
        """With no usable end header, walk the packed area. A header
        copy the walk finds is read as the end header; otherwise each stream found is
        a content member. The area ends where the start header puts the next header,
        when it passes or was repaired and that is inside the file, and otherwise at
        the end of the file."""
        end = file_size
        header_start = outcome.header_start
        if header_start is not None and SIGNATURE_HEADER_SIZE <= header_start < end:
            end = header_start
        origin = self._origin
        state = self._salvage_mode
        # R3 and R4 claimed the file's tail already: the walk's tail search and its
        # stream search count only the bytes no claim counted.

        paid = _ShiftedPaid(budget, origin)

        def search(
            start: int, stop: int, finder: HeaderSearch, read: ReadAt
        ) -> int | None:
            # The search driver counts in the source, as the regions it records do.
            # The bytes a claim counted are free to it, where it examines them, and
            # only there: credit given before the search runs would pay for bytes
            # no claim counted.
            result = search_forward(
                state,
                lambda offset, size: read(offset - origin, size),
                finder,
                start=origin + start,
                end=origin + stop,
                base=origin,
                paid=paid,
            )
            return None if result.found is None else result.found - origin

        def claim(lo: int, stop: int) -> int:
            claimed = budget.claim(lo, stop)
            budget.stopped(stop)
            return claimed

        # A header copy is held to the listing's text limit as well as to the
        # parser's limit on a next header, before it is decoded.
        max_metadata = self._config.listing_limits.max_metadata_bytes
        max_header = MAX_NEXT_HEADER_SIZE
        if max_metadata is not None:
            max_header = min(max_header, max_metadata)
        natives = natives_for_trials(self._config.process_isolation)
        cap = DecoderCap(self._config.decoder_limits, self._usage, natives)
        max_members = self._config.listing_limits.max_members
        try:
            walk = walk_packed_area(
                read_at,
                end,
                search=search,
                claim=claim,
                cap=cap,
                max_members=max_members,
                refused=refused,
                max_header=max_header,
                lost_start=self._signature_error is not None and header_start is None,
            )
        finally:
            natives.end_trials()
        outcome.limit_reached = state.limit_reached
        if walk.work_cut is not None:
            outcome.work_cut = (origin + walk.work_cut[0], origin + walk.work_cut[1])
        if walk.copy is not None:
            find = EndHeaderFind(walk.copy.start, walk.copy.data, "copy", False)
            if self._try_salvage_load(view, signature, find, outcome, end_offset=end):
                # The pack layout agrees with the walk, and the file CRCs in the copy
                # check every read.
                outcome.confirmed = True
                return
        if not walk.streams:
            return
        check_stream_count(len(walk.streams), max_members)
        outcome.content = walk.streams
        outcome.archive = content_archive(
            walk.streams,
            major_version=signature[6],
            minor_version=signature[7],
            decoder_limits=self._config.decoder_limits,
            end_offset=end,
        )

    def _reused_next_header(
        self,
        fields: SignatureHeaderFields,
        read_at: Callable[[int, int], bytes],
        file_size: int,
        refused: RefusedHeaders,
    ) -> EndHeaderFind | None:
        """A next header that fails its CRC, or is cut, parsed as it stands: an
        encoded one is then checked by its folder CRC. ``None`` when it passes its CRC
        (the default failed after it) or
        does not parse to its ``kEnd``."""
        start = SIGNATURE_HEADER_SIZE + fields.next_header_offset
        size = fields.next_header_size
        if not 0 < size <= MAX_NEXT_HEADER_SIZE or start >= file_size:
            return None
        data = read_at(start, min(size, file_size - start))
        if len(data) == size and zlib.crc32(data) == fields.next_header_crc:
            return None
        consumed = header_parses_to_end(
            data,
            max_members=self._config.listing_limits.max_members,
            refused=refused,
        )
        if consumed is None:
            return None
        return EndHeaderFind(start, data[:consumed], "next_header", crc_checked=False)

    def _try_salvage_load(
        self,
        view: BinaryIO,
        signature: bytes,
        find: EndHeaderFind,
        outcome: _SalvageOutcome,
        *,
        end_offset: int | None = None,
        origin: int = 0,
    ) -> bool:
        """Parse and decode the end header ``find``, and keep the archive in
        ``outcome`` when it loads. ``end_offset`` is where the archive ends, when the
        header's bytes do not end it (a header copy decoded from a stream).
        ``origin`` is where the signature header is in ``view``, when not at its
        start."""
        if end_offset is None:
            end_offset = find.start + len(find.data)
        info = SignatureInfo(signature[6], signature[7], find.data, end_offset)
        max_members = self._config.listing_limits.max_members
        try:
            block = parse_header_block(find.data, max_members=max_members)
            archive = _load_from_signature(
                view,
                info,
                passwords=self._passwords,
                key_cache=self._key_cache,
                stream_config=self._stream_config,
                collector=self._diagnostics_collector,
                max_members=max_members,
                max_metadata_bytes=self._config.listing_limits.max_metadata_bytes,
                budget=self._stage_draws,
                origin=origin,
            )
        except (CorruptionError, TruncatedError):
            return False
        except UnsupportedFeatureError:
            # A candidate found only by a byte pattern or its parse (R4, a header
            # copy) may be no header at all: an unknown property or coder id in it
            # says so as often as a parse failure, and the next candidate, or the
            # walk, comes next. A CRC-32 confirmed an R1 to R3 find's bytes, so the
            # feature it names is real and the caller hears of it.
            if find.crc_checked:
                raise
            return False
        # A CRC-32 confirmed the end header's bytes, or its decode passed the folder
        # CRC of the encoded header; a plain header found by its parse alone, or an
        # encoded one with no CRC, is confirmed by nothing.
        confirmed = find.crc_checked or (
            isinstance(block, EncodedHeader)
            and all(f.digest_defined for f in block.streams.folders or [])
        )
        outcome.archive = archive
        outcome.find = find
        outcome.confirmed = confirmed
        return True

    def _report_salvaged_members(self) -> None:
        """Record a salvage code for each member salvage listed: ``MEMBER_FOUND_BY_SCAN``
        for one listed from an end header the default open could not use, and
        ``MEMBER_NAME_UNKNOWN`` for a content member (:meth:`_report_content_members`).
        The default raised at open and listed nothing, so every member here is added
        and flagged."""
        salvaged = self._salvaged
        if salvaged is not None and salvaged.outcome.content is not None:
            self._report_content_members(salvaged.outcome.content)
            return
        if salvaged is None or salvaged.outcome.find is None:
            return
        find = salvaged.outcome.find
        confirmed = salvaged.outcome.confirmed
        offset = self._origin + find.start
        unchecked: tuple[str, ...] = () if confirmed else ("position",)
        if find.rule == "copy":
            check = "the file CRCs in it check each read"
        elif confirmed:
            check = "a CRC-32 confirms that end header"
        else:
            check = "only its parse checks that end header"
        for index, member in enumerate(self._members):
            self._diagnostics_collector.emit(
                code=DiagnosticCode.MEMBER_FOUND_BY_SCAN,
                message=(
                    f"7z member {quoted(member.name)} was listed by salvage from the "
                    f"end header at offset {offset}, found by {find.description}: "
                    f"{check}."
                ),
                context=SalvageScanContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=index,
                    format=ArchiveFormat.SEVEN_Z.display_name,
                    method=find.method,
                    offset=offset,
                    confirmed=confirmed,
                    unchecked=unchecked,
                ),
                member=member,
                logger=backends_logger,
            )

    def _report_content_members(self, streams: list[ContentStream]) -> None:
        """Settle each content member and record ``MEMBER_NAME_UNKNOWN`` for it:
        archivey made up its name, nothing says which filter followed
        its codec, and nothing checks its bytes (``verifiable`` is ``UNLOCKED``)."""
        for index, (member, stream) in enumerate(
            zip(self._members, streams, strict=True)
        ):
            raw = member._raw
            assert isinstance(raw, _MemberRaw)
            member.size = stream.size
            member.create_system = None
            member._verifiable = Verification.UNLOCKED
            member._raw = replace(raw, read_size=stream.read_size)
            unchecked: tuple[str, ...] = ("name", "filters")
            if stream.size is None:
                unchecked += ("size",)
            offset = self._origin + stream.start
            codec = "LZMA2" if stream.codec == "lzma2" else "LZMA"
            size = (
                f"{stream.size} bytes"
                if stream.size is not None
                else "of a size not known"
                + (
                    "; its last bytes may not be content (LZMA has no end marker)"
                    if stream.codec == "lzma"
                    else ""
                )
            )
            self._diagnostics_collector.emit(
                code=DiagnosticCode.MEMBER_NAME_UNKNOWN,
                message=(
                    f"7z content member {quoted(member.name)} is the {codec} stream "
                    f"at offset {offset}, {size}, listed by salvage with no header to "
                    "name it. Its bytes are the codec's output: a filter that "
                    "followed it (BCJ, Delta) is not undone."
                ),
                context=SalvageScanContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=index,
                    format=ArchiveFormat.SEVEN_Z.display_name,
                    method="content",
                    offset=offset,
                    confirmed=stream.confirmed,
                    unchecked=unchecked,
                ),
                member=member,
                logger=backends_logger,
            )

    def _salvage_error(self) -> ArchiveyError:
        """The error a salvaged pass ends in: the default's, saying what salvage did."""
        salvaged = self._salvaged
        assert salvaged is not None
        error = salvaged.error
        outcome = salvaged.outcome
        notes: list[str] = []
        if outcome.content is not None:
            notes.append(
                "salvage found no end header it could use and listed "
                f"{_count(len(outcome.content), 'stream')} of the packed area as "
                "content members, flagged MEMBER_NAME_UNKNOWN"
            )
        elif outcome.find is not None:
            notes.append(
                "salvage read the end header at offset "
                f"{self._origin + outcome.find.start}, found by "
                f"{outcome.find.description}, and flagged every member it lists "
                "with MEMBER_FOUND_BY_SCAN"
            )
            if outcome.lost_files:
                notes.append(
                    f"it left out {_count(outcome.lost_files, 'file')} whose data "
                    "started in the bytes lost from the archive's start"
                )
        else:
            notes.append("salvage found no end header it could use")
        # An end header, found or a copy, names every member: nothing the search
        # did not reach could change the listing.
        if outcome.limit_reached and outcome.find is None:
            notes.append(
                "SalvageLimits.max_search_bytes stopped the search, so nothing after "
                "that point is listed"
            )
        if outcome.work_cut is not None and outcome.find is None:
            low, high = outcome.work_cut
            notes.append(
                "the stream search's decode bound stopped its checks from offset "
                f"{low} to {high}, so a stream that starts there may not be listed"
            )
        message = (
            f"{raw_message_of(error).rstrip('.')}. In salvage mode, "
            + "; ".join(notes)
            + "."
        )
        salvage_error = type(error)(message)
        salvage_error.__cause__ = error
        return salvage_error

    def _report_recovered_start_header(self) -> None:
        """Report a start header that was zero, whose next header was found by its
        position (``ARCHIVE_STRUCTURE_INCONSISTENT``, ``structure="start_header"``).

        7-Zip opens such an archive with a warning and exit code 0: its write stopped
        before it filled in the start header. ``offset`` is where the next header used
        starts in the source.
        """
        recovered = self._archive.start_header_recovered_at
        if recovered is None:
            return
        offset = self._origin + recovered
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
            message=(
                "7z start header is zero, as an interrupted 7-Zip write leaves it: "
                f"the end header was found by its position, at offset {offset}, as "
                "7-Zip finds it. No CRC covers where it was found."
            ),
            context=ArchiveStructureContext(
                archive_name=self._archive_name,
                format="7z",
                structure="start_header",
                offset=offset,
            ),
            logger=integrity_logger,
        )

    def _report_trailing_data(self) -> None:
        """Report a non-zero byte after the end of a 7z archive.

        The end is the later of the next header's end and the last packed stream's.
        ``ARCHIVE_TRAILING_DATA`` with ``expected_marker="zeros_to_eof"``, as after a
        TAR trailer: a warning by default, refused under ``DiagnosticPolicy.STRICT``
        (DR-3). Zero padding is silent under DR-3; 7-Zip warns about any tail, zeros
        included. Runs after the header has parsed, so a wrong header password or a
        damaged header is reported as that, not as this. A code-signed
        self-extractor's certificate table is not reported: ``_view`` stops before it,
        because it is identified, not unexplained (maintainer decision; see
        ``dev-docs/formats/7z.md`` §6). Any other tail of a self-extractor is reported,
        measured from the archive's own end, except the rest of the program that the
        archive is stored in as a resource (``ProgramResources.data_after``).
        """
        fp = self._view(self._archive.end_offset)
        try:
            found = first_nonzero_offset(fp)
        finally:
            fp.close()
        if found is None:
            return
        archive_end = self._origin + self._archive.end_offset
        resources = self._program_resources
        if resources is not None:
            data_at = resources.data_after(archive_end, archive_end + found)
            if data_at is None:
                return
            found = data_at - archive_end
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_TRAILING_DATA,
            message=(
                "7z archive continues past its end: a non-zero byte appears "
                f"{found} bytes after the end of its next header and packed streams. "
                "The listing does not account for it (this file may hold something "
                "appended to the archive)."
            ),
            context=ArchiveEofContext(
                archive_name=self._archive_name,
                format="7z",
                expected_marker="zeros_to_eof",
                expected_bytes=0,
                observed_bytes=found,
                observed_kind="nonzero",
            ),
            logger=backends_logger,
        )

    def _init_folder_caches(self, archive: SevenZipArchive) -> None:
        """Derive per-folder indexes used by listing and open.

        Kept as one helper so unit tests that construct a reader via
        ``object.__new__`` can populate the same derived state ``__init__`` does
        without hand-maintaining each cache field.
        """
        self._folder_pack_starts = self._folder_pack_start_indices(archive)
        # Public CompressionMethod tuples are identical for every member in a
        # folder — build once (solid many-member listing hot path).
        self._folder_compression = self._build_folder_compression(archive)

    @staticmethod
    def _folder_pack_start_indices(archive: SevenZipArchive) -> list[int]:
        """The index of each folder's first pack stream.

        Folders take consecutive pack streams in header order, as many as they have
        packed in-streams, so a folder's streams start where the previous one's end.
        """
        starts: list[int] = []
        index = 0
        for folder in archive.folders:
            starts.append(index)
            index += len(folder.packed_indices)
        return starts

    @staticmethod
    def _build_folder_compression(
        archive: SevenZipArchive,
    ) -> list[tuple[CompressionMethod, ...]]:
        """One public compression-chain tuple per folder (shared by its members).

        ``ArchiveMember.compression`` is in compress order: pre-filters first, the
        packing codec last. :func:`_compression_coders` walks the coder graph from the
        folder's output down each coder's first input, which is that order. For a
        linear chain that is every coder (7-Zip's ``-mf=BCJ`` reads ``BCJ LZMA2``). For
        BCJ2 it is BCJ2, then its ``main`` branch: ``(BCJ2, LZMA2)``. The ``call``,
        ``jump`` and ``rc`` side streams are part of BCJ2, not codecs the member was
        packed with, so they are not listed.

        A coder the registry does not know is listed as ``UNKNOWN`` rather than
        dropped, so the chain never looks shorter than it is. AES is left out: it
        is encryption, reported through ``is_encrypted``.
        """
        out: list[tuple[CompressionMethod, ...]] = []
        # A non-solid archive has one folder per member, nearly all wired alike, so
        # the chain is built once per distinct wiring and the tuple shared. The key
        # holds every field the chain is derived from.
        by_wiring: dict[object, tuple[CompressionMethod, ...]] = {}
        for folder in archive.folders:
            key = (
                tuple(
                    (c.method, c.num_in_streams, c.num_out_streams, c.properties)
                    for c in folder.coders
                ),
                tuple(folder.bind_pairs),
            )
            chain = by_wiring.get(key)
            if chain is None:
                chain = by_wiring[key] = tuple(
                    compression_method_for_coder(coder)
                    for coder in _compression_coders(folder)
                    if not is_aes(coder.method)
                )
            out.append(chain)
        return out

    def _build_members(self) -> list[ArchiveMember]:
        # is_current is stamped by BaseArchiveReader's shared last-entry-wins pass.
        # One walk carries a running sum per folder, so each member's folder offset
        # costs one addition. The parser assigns a folder's members in file order,
        # which is also the order their bytes appear in the folder's output.
        folder_ends: dict[int, int] = {}
        members: list[ArchiveMember] = []
        for index, record in enumerate(self._archive.files):
            folder_index = record.folder_index
            prefix = 0
            if folder_index is not None:
                prefix = folder_ends.get(folder_index, 0)
                folder_ends[folder_index] = prefix + (record.uncompressed_size or 0)
            members.append(self._to_member(record, index, folder_prefix=prefix))
        return members

    def _members_by_folder(self) -> dict[int, list[ArchiveMember]]:
        grouped: dict[int, list[ArchiveMember]] = {}
        for member in self._members:
            raw = member._raw
            assert isinstance(raw, _MemberRaw)
            if raw.folder_index is not None:
                grouped.setdefault(raw.folder_index, []).append(member)
        return grouped

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        yield from self._members
        if self._salvaged is not None:
            # The default open raised. Salvage lists past the damage, but the
            # damage is still the error at the end of the pass.
            self._salvage_mode.finish()
            raise self._salvage_error()

    @override
    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        current_folder: int | None = None
        ahead = self._pass_ahead(copies)
        self._ahead = None if ahead is None else ahead.decode_ahead
        folder = self._lazy_folder(ahead)

        def _enter_folder(folder_index: int) -> None:
            nonlocal current_folder
            if folder_index != current_folder:
                folder.close()
                current_folder = folder_index

        def _open(member: ArchiveMember) -> ArchiveStreamImpl | None:
            self._pass_link = None
            raw = member._raw
            assert isinstance(raw, _MemberRaw)
            # A 7z DIRECTORY has no stream by construction (``_is_unix_directory`` and
            # the parser's ``is_directory`` both require ``emptystream``), so its size
            # is 0 and this test is ``member.is_file`` here. The assert below holds it
            # where it is relied on: a directory reaching that path with no folder
            # would be served an empty stream instead of its bytes.
            if not pass_has_data(member):
                if member.type is MemberType.SYMLINK and raw.folder_index is not None:
                    _enter_folder(raw.folder_index)
                    content = self._reach_pass_link(
                        member, raw.folder_index, folder.get
                    )
                    if content is not None:
                        return content
                return None
            assert member.is_file, "a 7z directory carries no stream"
            # Not registered, as the base class's pass streams are not: the pass holds
            # the live-stream slot for all of them (``_iter_stream_members``).
            if raw.folder_index is None:
                return self._member_stream(self._empty_member_parts(member))
            _enter_folder(raw.folder_index)
            folder_index = raw.folder_index
            if (
                self._reads_small_members_whole
                and self._is_one_step_folder(folder_index)
                and (ahead is None or ahead.enter_in_one_step(folder_index))
            ):
                return self._pass_member_stream(
                    member,
                    lambda member: self._folder_member_parts(
                        self._watch_unverified(
                            self._watch_folder_end(
                                folder.get(folder_index, member).open_member(
                                    self._member_prefix(member),
                                    _member_stream_size(member),
                                    lazy=True,
                                ),
                                member,
                            ),
                            member,
                        ),
                        member,
                    ),
                )
            return self._member_stream_from_solid(
                lambda: folder.get(folder_index, member), member
            )

        def _cleanup() -> None:
            self._pass_link = None
            # Captured link bytes are kept even when the pass is abandoned: the archive's
            # bytes are fixed, and a later listing or pass resolves from them instead of
            # decoding the folder again. What stays is one entry per link the pass
            # walked, each bounded by the target cap, released as each link resolves
            # (or when the reader closes).
            try:
                if ahead is not None:
                    # Forgotten last: whatever an interrupt leaves here is stopped
                    # later.
                    ahead.close()
                    # Not a later pass's: this can run once that one has begun.
                    if self._ahead is ahead.decode_ahead:
                        self._ahead = None
            finally:
                folder.close()

        yield from self._drive_pass_streams(
            self._listed_members(),
            open_member=_open,
            cleanup=_cleanup,
        )

    @override
    def _pass_listing(self) -> Sequence[ArchiveMember]:
        # Without the link targets, which are data the pass reads (_listed_members).
        self._ensure_walked()
        return self._listed

    def _pass_ahead(self, copies: FileCopyPass) -> _FoldersAhead | None:
        """The threads that decode the folders ahead of a pass, if it may have them."""
        threads = self._decode_ahead_threads()
        if not threads:
            return None
        largest: int | None = None
        for folder in self._archive.folders:
            dictionary = _ahead_dictionary(folder)
            if dictionary is None:
                continue
            allowed = self._ahead_threads_allowed(folder)
            # One thread gains nothing: this folder is decoded without them.
            if allowed is None or allowed >= 2:
                largest = max(largest or 0, dictionary)
                threads = threads if allowed is None else min(threads, allowed)
        if largest is None:
            return None
        cap = self._config.decoder_limits.max_decoder_memory
        # The threads' decoders, and the one of a folder that the pass left part-way.
        room = None if cap is None else cap - (threads + 1) * largest
        return _FoldersAhead(self, threads, room, copies)

    def _ahead_threads_allowed(self, folder: SevenZipFolder) -> int | None:
        """The most threads whose decoders of ``folder`` stay within
        ``max_decoder_memory`` together; ``None`` for no limit."""
        cap = self._config.decoder_limits.max_decoder_memory
        dictionary = _ahead_dictionary(folder)
        if cap is None or not dictionary:
            return None
        # Besides the threads' decoders: the read's, and the one that stands by.
        return cap // dictionary - 2

    def _ahead_segments(
        self, folder_index: int, threads: int
    ) -> list[AheadUnit] | None:
        """The folder's segments between two restarts, each a unit that decodes on its
        own (:mod:`~archivey.internal.streams.decode_ahead`).

        ``None`` for a folder decoded as without threads: any but one plain LZMA2
        stream, a small one, one whose dictionaries, one a decoder, would pass
        ``max_decoder_memory`` together, and one whose chunk headers do not add up.
        """
        folder = self._archive.folders[folder_index]
        if _ahead_dictionary(folder) is None:
            return None
        allowed = self._ahead_threads_allowed(folder)
        if allowed is not None and threads > allowed:
            return None
        size = folder_unpack_size(folder)
        filters = plain_lzma2_filters(folder)
        opened: list[AheadUnit] = []
        try:
            (view,) = self._folder_pack_views(folder_index)
            packed_size = self._archive.pack_sizes[
                self._folder_pack_starts[folder_index]
            ]
            segments = lzma2_segments(view, packed_size, size)
        except Exception as exc:
            # Any type: a caller's source raises its own, and this can run inside the
            # read of a member of an earlier folder, which it must not fail.
            if from_source_callback(exc):
                raise
            return None
        if segments is None:
            return None
        for index, (start, end, out_start, out_end) in enumerate(segments):
            opened.append(
                AheadUnit(
                    key=(folder_index, index),
                    open_packed=functools.partial(
                        self._packed_slice, folder_index, start, end - start
                    ),
                    packed_size=end - start,
                    size=out_end - out_start,
                    new_decompressor=functools.partial(
                        lzma.LZMADecompressor, lzma.FORMAT_RAW, filters=filters
                    ),
                    # The last one ends in the stream's own end byte.
                    tail=b"" if end == packed_size else b"\x00",
                )
            )
        return opened

    def _packed_slice(self, folder_index: int, start: int, length: int) -> BinaryIO:
        """Part of a one-stream folder's packed bytes."""
        pack_index = self._folder_pack_starts[folder_index]
        offset = self._archive.pack_pos + self._archive.pack_positions[pack_index]
        return self._view(offset + start, length)

    def _lazy_folder(self, ahead: _FoldersAhead | None = None) -> _LazyFolder:
        # Count at the folder decode layer (solid invariant); member wraps pass
        # track_output=False so sequential reads are not double-counted.
        return _LazyFolder(
            lambda index, member: self._track_decompressed(
                self._open_folder_stream(index, member, ahead=ahead)
            )
        )

    def _reach_pass_link(
        self,
        member: ArchiveMember,
        folder_index: int,
        folder_reader: Callable[[int, ArchiveMember], SolidBlockReader],
    ) -> ArchiveStreamImpl | None:
        """A data pass has reached ``member``, a symlink whose target is its data.

        The pass yields no stream for it, and its folder decoder only moves when a later
        member is read, so without this the bytes go by unread and EOF finalization
        would decode the folder again to get them. A pass under ``read_link_targets``
        (streaming or random access; both finalize links at the end) reads them now,
        through its own decoder, and keeps them for finalization. Otherwise the pass
        only offers its decoder for this one member, which is how ``extract_all``
        reads an accepted link without a second decode.

        Returns the member's content when those bytes show it is a file and not a link
        (see ``_capture_link_data``); the pass yields that stream with it.
        """

        def opener() -> ArchiveStreamImpl:
            return self._member_stream_from_solid(
                lambda: folder_reader(folder_index, member), member
            )

        if (
            self._config.read_link_targets
            and member.link_target is None
            and not member._link_target_resolved
            # A random-access listing has read and reported this failure already.
            and not member._link_target_unreadable
        ):
            # The listing's work, done early: what it emits is the listing's
            # (``_listing_scope``), as the base pass's link read is.
            def capture() -> ArchiveStreamImpl | None:
                content = self._capture_link_data(member, opener, in_pass=True)
                member_id = member._member_id
                kept = None if member_id is None else self._link_data.get(member_id)
                if isinstance(kept, UNREADABLE_LINK_TARGET_ERRORS):
                    # Reported now, as the base pass does: a pass left early never
                    # finalizes, and a strict policy must refuse before the link is
                    # handed out. Finalization skips the flagged member.
                    self._report_unreadable_link_target(member, kept)
                return content

            with (
                self._diagnostics_collector.inside(self._listing_scope),
                self._walk_lock,
            ):
                return self._record_once(member._member_id, capture)
        self._pass_link = (member, opener)
        return None

    def _capture_link_data(
        self,
        member: ArchiveMember,
        opener: Callable[[], ArchiveStreamImpl],
        *,
        in_pass: bool = False,
    ) -> ArchiveStreamImpl | None:
        """Read ``member``'s link bytes now and keep them for its resolution.

        Reads what ``_read_link_target_data`` would (and nothing for a member it refuses
        by size), so resolving over the kept bytes answers exactly as a direct read.
        A read that fails is kept as its exception and raised again then.

        ``in_pass``: the caller is a data pass about to yield ``member``. If the bytes
        are a reparse point's and are not a link buffer, the member is resolved now,
        which re-types it to a file, as listing does. The pass then has to yield its
        content: its decoder is past these bytes and cannot go back. So this returns
        a stream that gives the bytes already read and then the rest of the member.
        Deciding only at EOF dropped that content without an error.
        """
        member_id = member._member_id
        assert member_id is not None
        if member_id in self._link_data:
            return None
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        is_reparse_point = _is_windows_reparse_point(raw.record.attributes)
        if link_data_refused_by_size(member, is_reparse_point=is_reparse_point):
            return None
        try:
            self._check_member_method(member)
        except UnsupportedFeatureError as exc:
            self._link_data[member_id] = without_frames(exc)
            return None
        with ExitStack() as owned:
            stream = owned.enter_context(opener())
            try:
                data = read_bounded_link_data(stream, is_reparse_point=is_reparse_point)
            except ArchiveyError as exc:
                self._link_data[member_id] = without_frames(exc)
                return None
            # Every link of a folder, or of the archive, is read before the first one
            # resolves, so what is kept is charged to the listing's metadata.
            kept = (
                shorten_reparse_data(data, MAX_LINK_TARGET_BYTES)
                if is_reparse_point
                else data
            )
            self._listing_tracker.keep(len(kept), "link targets read ahead")
            self._link_data[member_id] = kept
            if not (
                in_pass
                and is_reparse_point
                and bool(data)
                and parse_reparse_data(data) is None
            ):
                return None
            self._resolve_link_target(member)
            if member.type is not MemberType.FILE:
                # A directory-shaped entry stays a link (`apply_reparse_data`).
                return None
            content = self._member_stream(
                self._member_parts(
                    _HeadThenRestStream(data, stream),
                    member.name,
                    size=member.size,
                    track_output=False,
                    seekable=False,
                )
            )
            # The returned stream owns ``stream`` now.
            owned.pop_all()
            return content

    @override
    def _prepare_link_target_reads(self, members: list[ArchiveMember]) -> None:
        """Sweep each folder holding one of ``members`` once, up to its last link.

        Link finalization calls this with every link it is about to resolve. Without
        it, each link's read decoded its folder from the start up to that link, which
        on 7-Zip's default solid layout decodes a folder once per link.
        """
        by_folder: dict[int, list[ArchiveMember]] = {}
        for member in members:
            raw = member._raw
            if (
                member.type is not MemberType.SYMLINK
                or not isinstance(raw, _MemberRaw)
                or raw.folder_index is None
                or raw.file_in_folder is None
                or member._member_id in self._link_data
            ):
                continue
            by_folder.setdefault(raw.folder_index, []).append(member)
        for folder_index, links in by_folder.items():
            self._sweep_folder_links(folder_index, links)

    def _sweep_folder_links(
        self, folder_index: int, links: list[ArchiveMember]
    ) -> None:
        """Decode ``folder_index`` once, from its start, keeping each link's bytes."""
        links.sort(key=_folder_position)
        folder = self._lazy_folder()
        try:
            for link in links:
                self._capture_link_data(
                    link,
                    lambda link=link: self._member_stream_from_solid(
                        lambda: folder.get(folder_index, link), link
                    ),
                )
        finally:
            folder.close()

    def _link_data_stream(
        self, member: ArchiveMember
    ) -> AbstractContextManager[ReadableStream]:
        """Where ``_ensure_link_target`` reads ``member``'s bytes from.

        Bytes read ahead (a listing sweep, a pass in either mode) come first; then the data
        pass sitting on this member, through its own decoder; then a direct open, which
        decodes the folder up to it (``open()`` following a link, a listing of one
        link).
        """
        member_id = member._member_id
        kept = self._link_data.pop(member_id, None) if member_id is not None else None
        if isinstance(kept, ArchiveyError):
            raise kept
        if kept is not None:
            self._listing_tracker.release_kept(len(kept))
            return io.BytesIO(kept)
        pass_link = self._pass_link
        if pass_link is not None and pass_link[0] is member:
            return pass_link[1]()
        return self._open_member_handle(member)

    def _to_member(
        self, record: SevenZipFileRecord, index: int, *, folder_prefix: int = 0
    ) -> ArchiveMember:
        """Build the member for ``record``.

        ``folder_prefix`` is where the member's bytes start in its folder's output,
        computed by :meth:`_build_members`; it stays 0 for a member with no folder.
        """
        attrs = record.attributes
        unix_mode = _unix_mode(attrs)
        special = special_file_type(unix_mode) if unix_mode is not None else None
        member_type = self._member_type(record, unix_mode, special)
        presented_name = record.filename
        if presented_name == "":
            presented_name = _infer_nameless_member_name(self._archive_name)
        name = normalize_member_name(
            presented_name,
            member_type,
            backslash_is_separator=True,
        )
        # surrogatepass undoes the parser's decode, so a lone surrogate comes back
        # as the code unit that was stored.
        raw_name = record.filename.encode("utf-16le", errors="surrogatepass")
        folder_index = record.folder_index
        compression = (
            self._folder_compression[folder_index] if folder_index is not None else ()
        )
        hashes: dict[HashAlgorithm, bytes] = {}
        if record.crc32 is not None:
            hashes[HashAlgorithm.CRC32] = crc32_digest(record.crc32)
        reparse_fallback = self._reparse_fallback_type(record)
        mode = stat.S_IMODE(unix_mode) if unix_mode is not None else None
        # Unix writers (7-Zip, p7zip, libarchive) fill the creation slot from
        # st_ctime, so it maps to ctime and created stays None. A stamp that does
        # not convert is None; its issue is reported once the member exists, below.
        written_on_unix = unix_mode is not None
        ts_issues: list[TimestampIssue] = []
        modified = accessed = created = ctime = None
        # Hot-path shortcut only: filetime_to_datetime also treats 0/None as unset.
        # Keep these guards equivalent to that helper so ZIP (unconditional call)
        # and 7z cannot diverge if the shared 0-handling rule ever changes.
        if record.last_write_time:
            modified, issue = filetime_to_datetime(
                record.last_write_time, presented_name, field="modified"
            )
            if issue is not None:
                ts_issues.append(issue)
        if record.last_access_time:
            accessed, issue = filetime_to_datetime(
                record.last_access_time, presented_name, field="accessed"
            )
            if issue is not None:
                ts_issues.append(issue)
        if record.creation_time:
            stamp, issue = filetime_to_datetime(
                record.creation_time,
                presented_name,
                field="ctime" if written_on_unix else "created",
            )
            if issue is not None:
                ts_issues.append(issue)
            if written_on_unix:
                ctime = stamp
            else:
                created = stamp
        # Folder/substream indices live on ``_raw``; skip the unused public extra
        # bag so listing-limit accounting does not walk a per-member dict.
        extra = (
            MemberExtra({EXTRA_IS_REPARSE_POINT: True})
            if _is_windows_reparse_point(attrs)
            else MemberExtra()
        )
        if special is not None:
            # Whatever the type decided above, the key records what the mode said, so
            # a reparse point that settles or re-types to FILE keeps it (DR-25).
            extra[EXTRA_SPECIAL_FILE_TYPE] = special
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw_name,
            size=record.uncompressed_size,
            compressed_size=record.compressed_size,
            modified=modified,
            accessed=accessed,
            created=created,
            ctime=ctime,
            mode=mode,
            compression=compression,
            is_encrypted=record.is_encrypted,
            create_system=CreateSystem.UNIX
            if unix_mode is not None
            else CreateSystem.WINDOWS_NTFS,
            # The high word is a Unix mode or more Windows attributes, never both.
            windows_attrs=attrs
            if attrs is None or unix_mode is None
            else attrs & 0xFFFF,
            hashes=hashes,
            extra=extra,
            _raw=_MemberRaw(record, folder_index, record.file_in_folder, folder_prefix),
        )
        # Every report below names the member by `index`, its position in the walk,
        # which is the id registration will stamp on it.
        emit_member_name_normalized(
            self._diagnostics_collector,
            member=member,
            presented_name=presented_name,
            archive_name=self._archive_name,
            member_id=index,
        )
        settle_empty_reparse_point(
            self._reports, member, reparse_fallback=reparse_fallback, member_id=index
        )
        if special is not None and member.type is MemberType.FILE:
            # member.type, not member_type: the settle above can re-type a reparse
            # point with no reparse data to the fallback FILE. A reparse point whose
            # data turns out not to be a link buffer is re-typed later, when the
            # target is resolved, and `apply_reparse_data` emits for it then.
            self._reports.special_file_has_data(member, index)
        for issue in ts_issues:
            self._reports.timestamp_invalid(member, index, issue)
        self._report_unauthenticated_decryption(record, member, index)
        return member

    def _report_unauthenticated_decryption(
        self, record: SevenZipFileRecord, member: ArchiveMember, index: int
    ) -> None:
        """Emit ``DIGEST_UNVERIFIABLE`` for an encrypted member nothing can verify.

        That is a member with no CRC of its own in a folder with no digest. 7z AES
        has no password check of its own, so a wrong password cannot be detected
        (as in 7-Zip). The diagnostic says so rather than letting the decryption
        look authenticated.
        """
        folder_index = record.folder_index
        if (
            not record.is_encrypted
            or record.crc32 is not None
            or folder_index is None
            or self._archive.folders[folder_index].digest_defined
        ):
            return
        self._diagnostics_collector.emit(
            code=DiagnosticCode.DIGEST_UNVERIFIABLE,
            message=(
                "Encrypted 7z member has no folder digest and no member CRC; "
                "decryption cannot be authenticated (wrong passwords may go "
                "undetected on store/copy streams)."
            ),
            context=DigestContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                algorithm="",
                reason="no_integrity_anchor",
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _member_type(
        self,
        record: SevenZipFileRecord,
        unix_mode: int | None,
        special: SpecialFileType | None,
    ) -> MemberType:
        """The type of ``record``, given the :func:`_unix_mode` of its attribute word
        and the special type (device, FIFO, socket) that mode stores, both computed once
        by :meth:`_to_member` so the type and the fields beside it cannot disagree.
        """
        if record.is_anti:
            return MemberType.ANTI
        attrs = record.attributes
        if attrs is not None:
            if unix_mode is not None:
                if stat.S_ISLNK(unix_mode):
                    return MemberType.SYMLINK
                if _is_unix_directory(record):
                    return MemberType.DIRECTORY
                if record.emptystream and special is not None:
                    # A device, FIFO or socket with no stream (7-Zip and p7zip store
                    # them that way). With a stream, the special mode does not decide
                    # the type, as 7-Zip reads it: the bytes are the content (DR-25),
                    # so the record is a FILE unless the reparse bit below applies.
                    # ``extra["special_file_type"]`` keeps the stored type either way.
                    return MemberType.OTHER
            if attrs & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
                # Provisional. The bit says the entry was a reparse point on the source
                # filesystem, not that the tag named a link — the tag is in the member's
                # data, so `_ensure_link_target` reads it and reverts to the type below
                # when the data turns out not to be a link buffer.
                return MemberType.SYMLINK
        return self._member_type_ignoring_reparse(record)

    def _member_type_ignoring_reparse(self, record: SevenZipFileRecord) -> MemberType:
        """What the entry is by everything except the reparse-point attribute bit."""
        return MemberType.DIRECTORY if record.is_directory else MemberType.FILE

    def _reparse_fallback_type(self, record: SevenZipFileRecord) -> MemberType | None:
        """For an entry flagged as a Windows reparse point, the type it reverts to when
        its data is not a link buffer (the bit is set for deduplication stubs and cloud
        placeholders too, whose content stays readable); ``None`` for any other entry.

        A Unix mode of ``S_IFDIR`` in the high word types a stream-less entry a directory
        ahead of the bit (`_member_type`), so it has no link target to settle or read.
        """
        attrs = record.attributes
        if not _is_windows_reparse_point(attrs) or _is_unix_directory(record):
            return None
        return self._member_type_ignoring_reparse(record)

    def _folder_pack_views(self, folder_index: int) -> list[BinaryIO]:
        """One view per pack stream of the folder, in ``packed_indices`` order.

        A BCJ2 folder has four; its decoder reads them all at once, so each needs its
        own position on the shared source.
        """
        folder = self._archive.folders[folder_index]
        first = self._folder_pack_starts[folder_index]
        views: list[BinaryIO] = []
        for pack_index in range(first, first + len(folder.packed_indices)):
            if pack_index >= len(self._archive.pack_sizes):
                raise CorruptionError("7z folder references a missing packed stream")
            pack_offset = (
                self._archive.pack_pos + self._archive.pack_positions[pack_index]
            )
            size = self._archive.pack_sizes[pack_index]
            if pack_index == first:
                # The folder's first pack stream, from its start: one request on a
                # remote source (a solid folder decodes from there whatever the
                # member).
                origin = self._origin + pack_offset
                self._will_read(origin, origin + size)
            views.append(self._view(pack_offset, size))
        return views

    def _open_folder_stream(
        self,
        folder_index: int,
        member: ArchiveMember | None,
        *,
        seekable: bool = False,
        track_output: bool = False,
        start: int = 0,
        ahead: _FoldersAhead | None = None,
    ) -> BinaryIO:
        """Open the decoded output of one folder, from its first byte, or from ``start``,
        a restart of it (:meth:`_restart_before`).

        Finds the folder's password first (:meth:`_password_for_folder`). A member
        is a slice of this stream; the caller skips to it. ``ahead`` is a pass's.
        """
        self._close_kept_folder()
        folder = self._archive.folders[folder_index]
        if ahead is not None:
            ahead.enter(folder_index)  # First, since trying a password decodes too.
        password = self._password_for_folder(folder_index, member)
        views = self._folder_pack_views(folder_index)
        over = ahead if ahead is not None and ahead.reads(folder_index) else None
        stream = open_folder_pipeline(
            views,
            folder,
            password=password,
            key_cache=self._key_cache,
            stream_config=self._stream_config,
            collector=self._diagnostics_collector,
            # Beside the threads it stands by, and may be entered at a restart.
            seekable=seekable or start > 0 or over is not None,
            restarts=self._folder_restarts(folder_index),
        )
        if over is not None:
            stream = over.over(folder_index, stream)
        if start:
            # Below the counters: the bytes before it are never decoded. It decodes
            # nothing itself, since the codec has a seek point there.
            try:
                stream.seek(start)
            except BaseException:
                stream.close()
                raise
        stream = self._watch_folder_checks(folder_index, stream)
        # Random ``open()`` passes track_output=True so each from-start folder decode
        # counts; sequential ``_iter_with_data`` already wraps once around SolidBlockReader.
        if track_output:
            return self._track_decompressed(stream)
        return stream

    def _folder_restarts(self, folder_index: int) -> Lzma2Restarts | None:
        """Where else the folder's decode can start than at its first byte, or ``None``.

        Only a folder of one LZMA2 coder and no other has restarts (its chunk headers
        show them); an encrypted folder has a second coder. And only one whose members
        each have a CRC: a damaged chunk size before a restart moves the restart's
        offset, and nothing else would see that the bytes read there are the wrong ones.
        (So no folder in ``_folder_crc_only``, whose CRC needs a decode from the start.)
        Not on a source whose seeks cost a request or a decode: the walk hops through
        the packed bytes, which one fetch from the start would bring in at once.
        """
        try:
            return self._restarts[folder_index]
        except KeyError:
            pass
        restarts: Lzma2Restarts | None = None
        source = self._source
        if (
            source is not None
            and not source.seek_is_expensive
            and is_plain_lzma2(self._archive.folders[folder_index])
            and all(
                _member_crc(member) is not None
                for member in self._folder_members.get(folder_index, ())
            )
        ):
            restarts = Lzma2Restarts()
        # Two threads may both build one: the walk is repeated, nothing else.
        return self._restarts.setdefault(folder_index, restarts)

    def _restart_before(self, folder_index: int, prefix: int) -> int:
        """The last restart of the folder at or before ``prefix``, else 0."""
        if prefix < MIN_RESTART_DISTANCE:
            return 0
        restarts = self._folder_restarts(folder_index)
        if restarts is None:
            return 0
        (view,) = self._folder_pack_views(folder_index)
        try:
            point = restarts.nearest(view, prefix)
        finally:
            view.close()
        return 0 if point is None else point.decompressed_offset

    def _folder_start(self, folder_index: int, prefix: int) -> int:
        """Where a forward read at ``prefix`` starts decoding: where the kept decoder
        stands, or at a restart after it, or at the folder's start.

        A restart after the kept decoder wins however close they are, so that damage
        before the restart fails the read whatever was read before, or never.
        """
        start = self._restart_before(folder_index, prefix)
        kept = self._kept_folder
        if (
            kept is not None
            and kept.index == folder_index
            and start <= kept.position <= prefix
        ):
            return kept.position
        return start

    def _keeps_folders(self) -> bool:
        """Whether an ``open()`` now reads on from the kept decoder, and leaves its own.

        Not one with ``seekable_members=True``, whose folder decode the member's seeks
        move. Not listing work either (a link's target): its decode draws from the
        listing's cap, and a caller's from the nest's alone (``_track_decompressed``).
        """
        listing = self._listing_decode
        return not self._seek_declared() and (listing is None or listing.room() is None)

    def _take_folder(self, folder_index: int, member: ArchiveMember) -> _LentFolder:
        """The folder's decode for a forward read of ``member``, at or before its first
        byte: the kept decoder when it can still reach the member and no restart lies
        between them, else a fresh one from the last restart before the member."""
        prefix = self._member_prefix(member)
        restart = self._restart_before(folder_index, prefix)
        kept = self._take_kept_folder(folder_index, prefix, restart)
        if kept is not None:
            stream, position = kept.stream, kept.position
        else:
            position = restart
            stream = self._open_folder_stream(
                folder_index, member, track_output=True, start=restart
            )

        end = prefix + _member_stream_size(member)

        def give_back(stream: BinaryIO, position: int) -> None:
            self._keep_folder(_KeptFolder(folder_index, stream, position))

        def on_stop(position: int) -> None:
            self._solid_opens.stopped(folder_index, prefix, end, position)

        return _LentFolder(stream, position, give_back, on_stop)

    def _take_kept_folder(
        self, folder_index: int, prefix: int, start: int
    ) -> _KeptFolder | None:
        """The kept decoder, when it stands from ``start`` to ``prefix`` in the folder."""
        # Where the open was judged to start (``_solid_run``). Another thread's stream
        # can give a decoder back since: taking that one would leave a reported restart
        # that never happened.
        judged = self._solid_opens.starts(folder_index, prefix)
        with self._kept_folder_lock:
            kept = self._kept_folder
            if kept is None or kept.index != folder_index:
                return None
            if not start <= kept.position <= prefix:
                return None
            if judged and kept.position not in judged:
                return None
            self._kept_folder = None
            return kept

    def _keep_folder(self, folder: _KeptFolder) -> None:
        """Keep a member stream's decoder when a later member can read on from it."""
        index = folder.index
        members = self._folder_members.get(index, ())
        done: _KeptFolder | None = folder
        with self._kept_folder_lock:
            if (
                len(members) > 1
                and folder.position <= self._member_prefix(members[-1])
                # The checks that span members hash one decode from its first byte,
                # and report against the member being read when they settle.
                and index not in self._folder_crc_only
                and index not in self._folders_unconfirmed
            ):
                # The latest wins: under ``concurrent_operations`` two can come back.
                done, self._kept_folder = self._kept_folder, folder
                self._drop_unfinished_block()
        if done is not None:
            done.stream.close()

    def _close_kept_folder(self) -> None:
        """Before any folder decode, so that one decoder is kept at most: a kept block
        that has not decoded all of its folder goes too."""
        with self._kept_folder_lock:
            kept, self._kept_folder = self._kept_folder, None
            self._drop_unfinished_block()
        if kept is not None:
            kept.stream.close()

    def _drop_unfinished_block(self) -> None:
        """Called with ``_kept_folder_lock`` held."""
        kept = self._kept_block
        if kept is not None and kept.block.has_decoder:
            self._kept_block = None
            kept.drop()

    def _replace_kept_block(self, block: _KeptOutput | None) -> None:
        with self._kept_folder_lock:
            old, self._kept_block = self._kept_block, block
            # Under the lock too: whoever finds it gone finds its opens recorded.
            if old is not None:
                old.drop()

    def _watch_folder_checks(self, folder_index: int, stream: BinaryIO) -> BinaryIO:
        """Wrap a folder decode in the checks that span its members (``_FolderChecks``).

        ``stream`` is returned as it is when neither check can prove anything: the
        common case, a folder whose members all carry a CRC and whose password, if
        any, was confirmed at open.
        """
        folder_crc = self._folder_crc_only.get(folder_index)
        anchors: tuple[tuple[int, int, int], ...] = ()
        if folder_index in self._folders_unconfirmed:
            anchors = self._key_anchors(folder_index)
        if folder_crc is None and not anchors:
            return stream
        return _FolderChecks(
            stream,
            size=folder_unpack_size(self._archive.folders[folder_index]),
            folder_crc=folder_crc,
            anchors=anchors,
            on_folder_match=lambda: self._folder_crc_matched(folder_index),
            on_folder_mismatch=lambda crc, tail_matched: self._folder_crc_failed(
                folder_index, crc, tail_matched=tail_matched
            ),
            tail=self._folder_tail(folder_index) if folder_crc is not None else None,
            on_key_proved=lambda: self._folder_key_proved(folder_index),
            on_folder_unreachable=lambda cause: self._folder_crc_unreachable(
                folder_index, cause
            ),
        )

    def _key_anchors(self, folder_index: int) -> tuple[tuple[int, int, int], ...]:
        """``(start, size, crc)`` of the members whose CRC can prove the folder's key.

        A CRC over fewer than ``PASSWORD_CONFIRM_MIN_VERIFIED_BYTES`` is skipped, as
        the confirm ladder skips it: an empty member's CRC matches under any key.
        Built once per folder: an open of each member of a folder that stays
        unconfirmed would otherwise walk the folder's member list each time.
        """
        cached = self._key_anchor_cache.get(folder_index)
        if cached is not None:
            return cached
        anchors = []
        for member in self._folder_members.get(folder_index, ()):
            crc = _member_crc(member)
            size = _member_stream_size(member)
            if crc is not None and size >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES:
                anchors.append((self._member_prefix(member), size, crc))
        result = self._key_anchor_cache[folder_index] = tuple(anchors)
        return result

    def _folder_key_proved(self, folder_index: int) -> None:
        """A CRC matched over this folder's decode: its password is confirmed.

        Its members' streams stop doubting the key (``_watch_unverified`` asks at each
        sync), and each member's ``verifiable`` rises to what a read of it can now
        prove. Only this folder: another folder may use another password.
        """
        if folder_index not in self._folders_unconfirmed:
            return
        self._folders_unconfirmed.discard(folder_index)
        for member in self._folder_members.get(folder_index, ()):
            ceiling = (
                Verification.CHECKSUM
                if _member_crc(member) is not None
                else Verification.LENGTH
            )
            raise_member_level(member, Verification.NONE, ceiling)

    def _folder_crc_matched(self, folder_index: int) -> None:
        """The folder's digest matched over a whole in-order decode.

        Every byte of every member is proved, so the members with no CRC of their own
        reach ``CHECKSUM``. Those with one reach it through their own reads.
        """
        self._folder_key_proved(folder_index)
        self._folder_crc_passed.add(folder_index)
        self._spanning_check_ran(folder_index)
        for member in self._folder_members.get(folder_index, ()):
            if _member_crc(member) is None:
                raise_member_level(member, Verification.CHECKSUM, Verification.CHECKSUM)

    def _folder_crc_unreachable(
        self, folder_index: int, cause: BaseException | None
    ) -> None:
        """A decode of this folder failed or ended before the folder's end.

        Its CRC cannot run on this decode. That is damage, which does not lower
        ``verifiable`` (the level an undamaged archive would reach): the members only
        that CRC covers are kept for ``verify_all()`` to return as failures
        (``_note_spanning_unreachable``). A later decode that does reach the end and
        match (a password supplied since) still raises them (``_folder_crc_matched``).
        """
        if folder_index not in self._folder_crc_only:
            return
        self._note_spanning_unreachable(
            folder_index, self._folder_members.get(folder_index, ()), cause
        )

    @override
    def _awaiting_spanning_checks(self) -> set[int]:
        """The members of each folder whose digest has not matched a whole decode.

        A read of one member does not run a folder's digest unless it decodes the
        folder in order from its start to its end, which a ``seekable_members=True``
        read that seeks does not. Such reads still leave each member at its ceiling,
        so without this ``verify_all()`` would select none of them and return no
        failure for a folder whose digest does not match. The folder's last member is
        among them, with or without a CRC of its own: its read is the one that ends
        the folder and runs the digest.
        """
        pending: set[int] = set()
        for index in self._folder_crc_only:
            if index not in self._folder_crc_passed:
                pending.update(id(m) for m in self._folder_members.get(index, ()))
        return pending

    def _folder_tail(self, folder_index: int) -> tuple[int, int] | None:
        """``(start, crc)`` of the folder's last member when it carries a CRC.

        Its read is the one that reaches the folder's end (``_FolderChecks``).
        """
        last = self._folder_last_member(folder_index)
        crc = None if last is None else _member_crc(last)
        if last is None or crc is None:
            return None
        return self._member_prefix(last), crc

    def _folder_last_member(self, folder_index: int) -> ArchiveMember | None:
        """The member whose bytes end at the folder's end, if one does."""
        try:
            return self._folder_last[folder_index]
        except KeyError:
            last = self._folder_last[folder_index] = self._scan_folder_last_member(
                folder_index
            )
            return last

    def _scan_folder_last_member(self, folder_index: int) -> ArchiveMember | None:
        """``_folder_last_member`` without the cache: one pass over the folder."""
        size = folder_unpack_size(self._archive.folders[folder_index])
        for member in self._folder_members.get(folder_index, ()):
            length = _member_stream_size(member)
            if length and self._member_prefix(member) + length == size:
                return member
        return None

    def _folder_crc_failed(
        self, folder_index: int, crc: int, *, tail_matched: bool | None
    ) -> SpanningCheckError | None:
        """The error for a folder digest that did not match a whole in-order decode.

        ``tail_matched`` is ``None`` when the folder's last member has no CRC of its
        own. ``True``: it has one, and the same hash found it matching. The error
        reaches that member's stream at its end, before its own verifier gives its
        verdict, so it is raised to ``CHECKSUM`` here: the error is not about it, and
        ``verify_all()`` leaves it out. ``False``: that member is damaged and its own
        verifier says so, which is the more precise error. Then nothing is returned
        for its read to raise; the error is kept for ``verify_all()`` instead
        (``_note_unraised_spanning``), so the members it covers are still returned.

        The members with no CRC of their own are the ones only this digest proves,
        so the error covers them (``SpanningCheckError.covers``) and ``verify_all()``
        returns each. Their levels stay where their reads left them: below
        ``CHECKSUM``, which they can no longer reach.
        """
        # A folder that matched once can only fail a later decode if the source
        # changed under the reader; take it out again so ``verify_all()`` reads it.
        self._folder_crc_passed.discard(folder_index)
        self._spanning_check_ran(folder_index)  # it ran: this error replaces the note
        members = self._folder_members.get(folder_index, ())
        last = self._folder_last_member(folder_index)
        if tail_matched and last is not None:
            raise_member_level(last, Verification.CHECKSUM, Verification.CHECKSUM)
        covers = tuple(member for member in members if _member_crc(member) is None)
        names = ", ".join(quoted(member.name) for member in covers[:5])
        if len(covers) > 5:
            names += f" and {len(covers) - 5} more"
        expected = self._folder_crc_only[folder_index]
        error = SpanningCheckError(
            f"7z folder {folder_index} fails its CRC check: the decoded data gives "
            f"CRC32 {crc:08x}, and the folder records {expected:08x}. The CRC is the "
            f"only check of {names}, so the data of each may be damaged.",
            covers=covers,
        )
        if tail_matched is False:
            error.archive_name = self._archive_name
            error.member_name = None if last is None else last.name
            self._note_unraised_spanning(folder_index, error)
            return None
        return error

    def _password_for_folder(
        self, folder_index: int, member: ArchiveMember | None
    ) -> bytes | None:
        """The key-derivation password for this folder; None when it is unencrypted.

        Chosen once per folder and cached: each folder may use its own password.
        ``member`` is the member whose read asked; a password provider is told it.
        Each candidate goes up the confirm ladder. A single static password tries the
        AES tail-padding check (rung 1) first, then the bounded anchor plan. With
        several candidates or a provider the anchor plan goes first and the tail only
        decides an INCONCLUSIVE, since a crafted archive can make a wrong candidate
        pass the tail. The full plan runs when several candidates survive. A folder
        accepted without proof is kept in ``_folders_unconfirmed``.
        """
        folder = self._archive.folders[folder_index]
        if not folder_is_encrypted(folder):
            return None
        if folder_index in self._folder_passwords:
            return self._folder_passwords[folder_index]

        tail = folder_aes_tail(folder)
        tail_pack_size = 0
        if tail is not None:
            tail_pack_size = self._archive.pack_sizes[
                self._folder_pack_starts[folder_index]
            ]
            check_aes_tail_sizes(tail, tail_pack_size)

        plan = self._folder_password_confirm_plan(folder_index)
        # The plan that walks to the folder's end anchor whatever the codec: it settles
        # a candidate the bounded plan could only call inconclusive, when several
        # candidates survive the bounded one.
        full_plan = self._folder_password_confirm_plan(folder_index, full=True)

        def tail_confirms(kdf_password: bytes) -> bool:
            # Rung 1 of the ladder, the cheap key check: zero padding in the last AES
            # block. Confirm-only, so a False goes on to the anchor plan.
            if tail is None:
                return False
            confirmed = aes_tail_confirms(
                self._folder_pack_views(folder_index)[0],
                tail_pack_size,
                tail,
                password=kdf_password,
                key_cache=self._key_cache,
                excluded=self._stream_config.excluded_libraries,
            )
            note_crypto_use(self._usage)
            return confirmed

        # The callbacks below run once per candidate password, inside
        # ``attempt_with_confirm``: each judges the candidate against the folder,
        # raising the wrong-password error to move on.
        # The tail settles a password first only when no other candidate could be
        # right (one static password: a callback counts as several). Its last block is
        # the archive writer's to choose, so a crafted archive can make a wrong
        # candidate decrypt to zero padding while the right one still reads clean
        # (the member CRC is computed over what the right key gives). With several
        # candidates the anchor goes first, and the tail only breaks an INCONCLUSIVE:
        # in a folder with no CRC it is still the only evidence there is.
        def probe(candidate: bytes) -> tuple[bytes, PasswordConfirmVerdict]:
            kdf_password = _password_to_kdf_bytes(candidate)
            if tail is not None and self._passwords.is_ambiguous():
                verdict = self._confirm_folder_password(
                    folder_index, kdf_password, plan
                )
                if verdict is PasswordConfirmVerdict.INCONCLUSIVE and tail_confirms(
                    kdf_password
                ):
                    verdict = PasswordConfirmVerdict.CONFIRMED
                return kdf_password, verdict
            if tail_confirms(kdf_password):
                return kdf_password, PasswordConfirmVerdict.CONFIRMED
            return kdf_password, self._confirm_folder_password(
                folder_index, kdf_password, plan
            )

        def full_check(candidate: bytes) -> tuple[bytes, PasswordConfirmVerdict]:
            kdf_password = _password_to_kdf_bytes(candidate)
            return kdf_password, self._confirm_folder_password(
                folder_index, kdf_password, full_plan
            )

        try:
            password, verdict = attempt_with_confirm(
                self._passwords,
                member,
                probe,
                None if full_plan == plan else full_check,
            )
        except _PasswordCandidatesExhausted as exc:
            raise EncryptionError(raw_message_of(exc)) from exc
        if verdict is PasswordConfirmVerdict.INCONCLUSIVE:
            self._folders_unconfirmed.add(folder_index)
        self._folder_passwords[folder_index] = password
        return password

    def _folder_password_confirm_plan(
        self, folder_index: int, *, full: bool = False
    ) -> PasswordConfirmPlan:
        """The confirm ladder's plan for one encrypted folder (rungs 2 and 3).

        7z AES has no password check value. Rung 1 is the AES tail-padding check,
        which ``_password_for_folder`` runs before this plan for a single static
        password and after it, as a tie-break, with several candidates; this plan
        starts at the integrity anchor: member
        CRCs in substream order, then the folder digest. The earliest anchor covering
        at least 4 bytes wins; one past ``PASSWORD_CONFIRM_PREFIX_BYTES`` is walked
        only when no decoder in the chain rejects random input, or when ``full`` asks
        for the walk (several candidates survived the bounded plan, and only the
        anchor can tell them apart).
        """
        folder = self._archive.folders[folder_index]
        substreams: list[tuple[int, int | None]] = []
        for folder_member in self._folder_members.get(folder_index, []):
            substreams.append(
                (_member_stream_size(folder_member), _member_crc(folder_member))
            )
        tail_crc = (
            (folder.crc if folder.crc is not None else 0) & 0xFFFFFFFF
            if folder.digest_defined
            else None
        )
        # The folder digest covers the coder graph's unpack size, and the plan checks it
        # over the substream sum. The two agree because the parser rejects a folder
        # whose substreams leave bytes unaccounted for (and skips one declaring zero
        # substreams, which has no members to reach this). If they ever diverged, a
        # correct password would be reported as wrong, so the coupling is pinned here.
        assert tail_crc is None or sum(size for size, _ in substreams) == (
            folder_unpack_size(folder)
        ), "member sizes must sum to the folder unpack size"
        return plan_password_confirm(
            substreams,
            tail_crc,
            budget=PASSWORD_CONFIRM_PREFIX_BYTES,
            codec_rejects=not full and _folder_codec_rejects(folder),
        )

    def _confirm_folder_password(
        self, folder_index: int, kdf_password: bytes, plan: PasswordConfirmPlan
    ) -> PasswordConfirmVerdict:
        """Run ``plan`` over the folder decoded with ``kdf_password``.

        Raises the wrong-password ``EncryptionError`` on ``REJECTED`` so
        ``_PasswordCandidates.attempt`` moves to the next candidate. A bounded plan
        reads at most ``PASSWORD_CONFIRM_MAX_INPUT_BYTES`` of each packed stream: a
        block-transform codec can otherwise consume far more input than the plaintext
        prefix it produces. Running out of that capped input (a short read, or a decoder
        error, once the cap is spent) is not evidence about the key, so it is
        ``INCONCLUSIVE``. A mismatched anchor stays a rejection, however much input it
        took to produce.
        """
        folder = self._archive.folders[folder_index]
        sources: list[BinaryIO] = []
        capped: list[SlicingStream] = []
        first = self._folder_pack_starts[folder_index]
        for k, pack in enumerate(self._folder_pack_views(folder_index)):
            if (
                plan.bounded
                and self._archive.pack_sizes[first + k]
                > PASSWORD_CONFIRM_MAX_INPUT_BYTES
            ):
                # The cap is a whole number of AES blocks, so the cut never lands
                # mid-block. A BCJ2 folder caps each of its pack streams.
                cap = SlicingStream(pack, length=PASSWORD_CONFIRM_MAX_INPUT_BYTES)
                capped.append(cap)
                sources.append(cap)
            else:
                sources.append(pack)

        def input_ran_out() -> bool:
            return any(cap.tell() >= PASSWORD_CONFIRM_MAX_INPUT_BYTES for cap in capped)

        stream = open_folder_pipeline(
            sources,
            folder,
            password=kdf_password,
            key_cache=self._key_cache,
            # The confirm reads a prefix, under the cap. A parallel decoder in a child
            # reads ahead of what it delivers, and hands a cut at the cap back to the
            # standard library, which reads the capped input again: the packed bytes
            # read would pass the cap. The codec sees the folder's packed size, not the
            # cap, so its size gates would not keep the child out.
            stream_config=without_accelerators(self._stream_config),
            collector=self._diagnostics_collector,
        )
        # A trial decode counts and draws like the caller's stream: the measurement
        # counter, the nest's and the listing's decoded caps.
        stream = self._track_decompressed(stream)
        try:
            verdict = run_password_confirm_plan(
                stream, plan, input_exhausted=input_ran_out
            )
        except (
            UnsupportedFeatureError,
            PackageNotInstalledError,
            ResourceLimitError,
            _AesCbcTruncatedError,
        ):
            # Hostile NumCyclesPower / missing cryptography / a spent key-derivation
            # budget / an AES-CBC mid-block truncation must not look like a wrong
            # password. Other TruncatedError (PPMd "File is truncated" on wrong-key
            # garbage) remaps below: ``attempt`` advances only on EncryptionError.
            raise
        except ArchiveyError as exc:
            if kernels.caused_by_panic(exc):
                # A speedups kernel panic is a kernel bug: neither the key nor the cap
                # can cause it, so it is neither a wrong password nor INCONCLUSIVE.
                raise
            # Any decoder error once the cap is spent, not only ``TruncatedError``: a
            # decoder cut mid-block does not reliably say so (indexed_bzip2 raises a
            # bare ``RuntimeError``, mapped to ``CorruptionError``), so the error type
            # cannot tell the cut from a wrong key. A mismatched anchor can, and the
            # runner keeps that one ``REJECTED``.
            if input_ran_out():
                return PasswordConfirmVerdict.INCONCLUSIVE
            # A child that decoded with a rejected key is not reused.
            retire_decoder_children(stream)
            raise wrong_password_error("Wrong password or corrupt 7z folder") from exc
        else:
            if verdict is PasswordConfirmVerdict.REJECTED:
                retire_decoder_children(stream)
        finally:
            stream.close()
        if verdict is PasswordConfirmVerdict.REJECTED:
            raise wrong_password_error("Wrong password or corrupt 7z folder")
        return verdict

    def _watch_folder_end(self, stream: BinaryIO, member: ArchiveMember) -> BinaryIO:
        """Wrap the member that ends its folder in :class:`_FolderEndCheck`.

        Only a folder with a folder CRC to check (``_folder_crc_only``), and only its
        member whose bytes end at the folder's end: no other member's read finds it.
        """
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        folder_index = raw.folder_index
        if folder_index is None or folder_index not in self._folder_crc_only:
            return stream
        if self._folder_last_member(folder_index) is not member:
            return stream
        return _FolderEndCheck(stream)

    def _watch_unverified(self, stream: BinaryIO, member: ArchiveMember) -> BinaryIO:
        """Wrap ``stream`` to report an abandoned read of an unconfirmed folder's member.

        Only folders accepted on an ``INCONCLUSIVE`` confirm are watched. A folder
        confirmed against a CRC needs no report: the key was checked, whatever the
        caller reads.
        """
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        folder_index = raw.folder_index
        if folder_index not in self._folders_unconfirmed:
            return stream
        return self._watch_unverified_read(
            stream,
            member,
            size=_member_stream_size(member),
            # Asked at each sync and at close: another member's CRC can confirm the
            # folder's key while this stream is open (``_folder_key_proved``).
            check=lambda: (
                "confirm_budget_exhausted"
                if folder_index in self._folders_unconfirmed
                else None
            ),
            format_label="7z",
            digest="checksum",
            why="no checksum confirmed the password",
        )

    @override
    def _solid_run(self, member: ArchiveMember) -> SolidRun | None:
        # An open() decodes from where the kept decoder stands, from a restart, or from
        # the folder's start. A member alone in its folder decodes no other member's
        # bytes.
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        if (
            raw.folder_index is None
            or len(self._folder_members.get(raw.folder_index, ())) <= 1
        ):
            return None
        lends = self._keeps_folders()  # ``_open_member`` asks the same
        if lends:
            # Another thread's open can take the kept decoder, or its stream replace it,
            # before this one does (``_take_kept_folder``). This open then decodes from
            # further back unreported: a lost advisory.
            start = self._folder_start(raw.folder_index, raw.folder_prefix)
        elif self._seek_declared() and self._nest.max_decoded_bytes is not None:
            # The seek to the member draws the bytes it passes from the nest's limit,
            # which reads them (``BudgetDrawStream``).
            start = 0
        else:
            start = self._restart_before(raw.folder_index, raw.folder_prefix)
        return SolidRun(
            raw.folder_index,
            raw.folder_prefix,
            _member_stream_size(member),
            start,
            reports_stop=lends,
        )

    def _member_prefix(self, member: ArchiveMember) -> int:
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        return raw.folder_prefix

    @staticmethod
    def _folder_verify_args(
        member: ArchiveMember,
    ) -> tuple[Mapping[HashAlgorithm, bytes] | None, int | None, ArchiveMember | None]:
        """``(expected_hashes, expected_size, verify_member)`` for a member decoded
        from a folder: all ``None`` when the header records neither a size nor a
        digest."""
        if member.size is None and not member.hashes:
            return None, None, None
        return member.hashes, member.size, member

    def _folder_member_parts(
        self, inner: BinaryIO, member: ArchiveMember
    ) -> MemberStreamParts:
        hashes, expected_size, verify_member = self._folder_verify_args(member)
        return self._member_parts(
            inner,
            member.name,
            size=member.size,
            track_output=False,
            expected_hashes=hashes,
            expected_size=expected_size,
            verify_member=verify_member,
        )

    def _empty_member_parts(self, member: ArchiveMember) -> MemberStreamParts:
        return self._member_parts(io.BytesIO(b""), member.name, size=member.size)

    def _member_stream_from_solid(
        self, open_solid: Callable[[], SolidBlockReader], member: ArchiveMember
    ) -> ArchiveStreamImpl:
        """Hand out a stream whose folder decode and positioning run on first read.

        ``open_solid`` opens the member's 7z folder — decompressor setup, and the
        password confirmation for an encrypted folder — the first time any member of
        that folder is actually read. A folder whose members are all skipped is never
        decoded and never asks for a password. Within an opened folder,
        ``open_member(..., lazy=True)`` defers the skip past unread earlier members in
        the same way. Verification is fused into the outer ``ArchiveStream``: a
        never-opened handle skips verify on close, so unread members do not force
        either step.
        """
        prefix = self._member_prefix(member)
        size = _member_stream_size(member)
        hashes, expected_size, verify_member = self._folder_verify_args(member)
        return self._wrap_member_stream(
            member.name,
            lambda: self._watch_unverified(
                self._watch_folder_end(
                    open_solid().open_member(prefix, size, lazy=True), member
                ),
                member,
            ),
            size=member.size,
            track_output=False,
            seekable=False,
            expected_hashes=hashes,
            expected_size=expected_size,
            verify_member=verify_member,
        )

    @override
    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, EOFError):
            return TruncatedError("7z folder ended before the requested member")
        return None

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        if member.type != MemberType.SYMLINK or member.link_target is not None:
            return
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        # Two kinds of member reach this point: a Unix symlink (S_ISLNK in the high
        # word of `attributes`) and a Windows reparse point.
        self._link_target_from_data(
            member,
            lambda: self._link_data_stream(member),
            reparse_fallback=self._reparse_fallback_type(raw.record),
        )

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        raw = member._raw
        assert isinstance(raw, _MemberRaw)
        if raw.folder_index is None:
            return self._empty_member_parts(member)
        want_seekable = self._seek_declared()
        prefix = self._member_prefix(member)
        size = _member_stream_size(member)
        folder_stream: BinaryIO
        skip = prefix
        if self._keeps_folders():
            folder_stream = self._take_folder(raw.folder_index, member)
            skip -= folder_stream.tell()
        else:
            start = (
                0 if want_seekable else self._restart_before(raw.folder_index, prefix)
            )
            folder_stream = self._open_folder_stream(
                raw.folder_index,
                member,
                seekable=want_seekable,
                track_output=True,
                start=start,
            )
            skip -= start
        try:
            # A seekable folder stream leaves positioning to the slice's first read
            # and to the codec (free on a stored folder, decode-and-discard inside
            # the codec otherwise), and the slice stays seekable. A forward-only
            # one is skipped to the prefix here.
            seek_to_prefix = want_seekable and is_seekable(folder_stream)
            if not seek_to_prefix:
                skip_forward(folder_stream, skip)
            inner: BinaryIO = SlicingStream(
                folder_stream,
                start=prefix if seek_to_prefix else None,
                length=size,
                owns_inner=True,
            )
        except EOFError as exc:
            # SlicingStream construction does not seek, so a truncated folder raises
            # from skip_forward here or from the first read, whose EOFError
            # _translate_exception maps. This handler covers skip_forward and
            # closes the folder stream on failure.
            folder_stream.close()
            raise TruncatedError("7z folder ended before the requested member") from exc
        except BaseException:
            folder_stream.close()
            raise
        try:
            inner = self._watch_unverified(
                self._watch_folder_end(inner, member), member
            )
            return self._folder_member_parts(inner, member)
        except BaseException:
            inner.close()
            raise

    @override
    def _small_members_supported(self) -> bool:
        return (
            self._salvaged is None
            and self._source is not None
            and not self._stream_config.natives.isolated
        )

    def _is_one_step_folder(self, folder_index: int) -> bool:
        """Whether the folder may be decoded by :meth:`_small_member_data`: files with a
        CRC-32, packed by LZMA2 or stored, and nothing else. Of several files, all must
        be small, and so must the folder, or a part of it would be decoded both there
        and by the decoder that the other files share."""
        known = self._one_step_folders.get(folder_index)
        if known is None:
            known = self._judge_one_step_folder(folder_index)
            self._one_step_folders[folder_index] = known
        return known

    def _judge_one_step_folder(self, folder_index: int) -> bool:
        members = self._folder_members.get(folder_index, ())
        folder = self._archive.folders[folder_index]
        return (
            len(folder.coders) == 1
            # With one coder, a pair ties one of its own outputs to one of its own
            # inputs: a coder of several outputs, which ``plan_folder`` refuses.
            and not folder.bind_pairs
            and len(folder.packed_indices) == 1
            and lookup(folder.coders[0].method) in (METHOD_LZMA2, METHOD_COPY)
            and self._folder_pack_starts[folder_index] < len(self._archive.pack_sizes)
            and all(m.is_file and _member_crc(m) is not None for m in members)
            and (
                len(members) == 1
                or (
                    len(members) > 1
                    and folder_unpack_size(folder) <= _KEPT_BLOCK_SIZE
                    and all((m.size or 0) <= self._SMALL_MEMBER_SIZE for m in members)
                )
            )
        )

    def _is_stored_folder(self, folder_index: int) -> bool:
        """Whether a folder that :meth:`_is_one_step_folder` accepts is stored."""
        coders = self._archive.folders[folder_index].coders
        return lookup(coders[0].method) is METHOD_COPY

    @override
    def _small_member_keep(self, member: ArchiveMember) -> int:
        # Reading a part of one file saves nothing where the files share a decode.
        raw = member._raw
        if (
            type(raw) is _MemberRaw
            and raw.folder_index is not None
            and len(self._folder_members.get(raw.folder_index, ())) > 1
            and self._is_one_step_folder(raw.folder_index)
        ):
            return self._SMALL_MEMBER_SIZE
        return super()._small_member_keep(member)

    @override
    def _whole_small_member(
        self,
        member: ArchiveMember,
        *,
        hold_to_ratio: bool,
        everything: bool = True,
        stream: SmallMemberStream | None = None,
    ) -> bytes | None:
        """As in the base class, and what a ``read()`` or ``open()`` had a
        :class:`KeptBlock` decode is noted. A pass (``stream``) notes nothing, as for
        ordinary opens."""
        raw, size = member._raw, member.size
        if (
            stream is not None
            or size is None
            or type(raw) is not _MemberRaw
            or raw.folder_index is None
            or len(self._folder_members.get(raw.folder_index, ())) <= 1
            or not self._is_one_step_folder(raw.folder_index)
            # Read in place, so nothing is decoded.
            or self._is_stored_folder(raw.folder_index)
        ):
            return super()._whole_small_member(
                member,
                hold_to_ratio=hold_to_ratio,
                everything=everything,
                stream=stream,
            )
        served: list[_KeptOutput] = []
        self._block_served.into = served
        try:
            data = super()._whole_small_member(
                member, hold_to_ratio=hold_to_ratio, everything=everything
            )
        finally:
            self._block_served.into = None
        if data is not None and served:
            served[0].note_open(SolidRun(raw.folder_index, raw.folder_prefix, size))
        return data

    @override
    def _small_member_data(self, member: ArchiveMember) -> bytes | None:
        raw = member._raw
        size = member.size
        if (
            type(raw) is not _MemberRaw
            or raw.folder_index is None
            or size is None
            or not self._is_one_step_folder(raw.folder_index)
        ):
            return None
        folder = self._archive.folders[raw.folder_index]
        pack_index = self._folder_pack_starts[raw.folder_index]
        packed_size = self._archive.pack_sizes[pack_index]
        total = folder_unpack_size(folder)
        if packed_size > total + LZMA2_GROWTH:
            return None
        start = self._archive.pack_pos + self._archive.pack_positions[pack_index]
        if len(self._folder_members[raw.folder_index]) > 1:
            data = self._shared_folder_data(raw, size, start, packed_size, total)
            if data is None or zlib.crc32(data) != _member_crc(member):
                return None
            return data
        if total != size:
            return None
        if size == 0:
            # The ordinary read does not touch the source for it either. It is also the
            # one that reports a stored CRC that is not the CRC of nothing.
            return b"" if _member_crc(member) == 0 else None
        # As every folder decode does first (``_open_folder_stream``).
        self._close_kept_folder()
        with self._view(start, packed_size) as view:
            packed = view.read(packed_size)
        if len(packed) != packed_size:
            return None
        data = decode_whole(folder, packed, config=self._stream_config)
        if data is None or zlib.crc32(data) != _member_crc(member):
            return None
        return data

    def _shared_folder_data(
        self, raw: _MemberRaw, size: int, start: int, packed_size: int, total: int
    ) -> bytes | None:
        """The data of one file of a small solid folder, its CRC-32 not checked."""
        index = raw.folder_index
        assert index is not None
        folder = self._archive.folders[index]
        if self._is_stored_folder(index):
            if packed_size != total:
                return None
            with self._view(start + raw.folder_prefix, size) as view:
                data = view.read(size)
            return data if len(data) == size else None
        with self._kept_folder_lock:
            kept = self._kept_block
        if kept is not None and kept.index != index:
            kept = None
        served: list[_KeptOutput] | None = getattr(self._block_served, "into", None)
        if served is not None:
            # A read() or open(). One that would decode again what an earlier one did is
            # left to the ordinary open, which reports that (``SolidOpens.note``) or is
            # refused. A block may be kept a second time, so each read further into it
            # is judged too.
            reached = 0 if kept is None else kept.to
            run = SolidRun(index, raw.folder_prefix, size, reached)
            if run.offset + size > reached and self._solid_opens.decodes_again(run):
                return None
        if kept is None:
            # One decoder at a time, as for the kept one of ``_take_folder``.
            self._close_kept_folder()
            self._replace_kept_block(None)
            with self._view(start, packed_size) as view:
                packed = view.read(packed_size)
            if len(packed) != packed_size:
                return None
            block = KeptBlock.of(folder, packed, config=self._stream_config)
            if block is None:
                return None
            kept = _KeptOutput(index, block, self._solid_opens)
            self._replace_kept_block(kept)
        elif self._source is None or self._source.caller_closed:
            return None
        if served is not None:
            served.append(kept)
        return kept.block.read(raw.folder_prefix, size)

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        solid_blocks = sum(
            1 for members in self._folder_members.values() if len(members) > 1
        )
        cost = CostReceipt(
            listing_cost=ListingCost.INDEXED,
            access_cost=AccessCost.SOLID
            if self._archive.is_solid
            else AccessCost.DIRECT,
            stream_capability=StreamCapability.SEEKABLE,
            solid_block_count=solid_blocks if self._archive.is_solid else None,
        )
        info_extra = ArchiveInfoExtra({SevenZExtra.VOLUME_COUNT: self._volume_count})
        return ArchiveInfo(
            format=ArchiveFormat.SEVEN_Z,
            format_version=f"{self._archive.major_version}.{self._archive.minor_version}",
            is_solid=self._archive.is_solid,
            member_count=len(self._members),
            comment=self._archive.comment,
            is_encrypted=self._archive.is_header_encrypted,
            is_multivolume=self._volume_count > 1,
            cost=cost,
            extra=info_extra,
        )

    @override
    def _close_archive(self) -> None:
        self._kept_block = None
        try:
            self._close_kept_folder()
        finally:
            self._shared.close()


__all__ = [
    "SevenZipReader",
    "load_sevenzip_archive",
]
