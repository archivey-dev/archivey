"""What the two ZIP readers share: how a member's data is decoded, and the end record.

``ZipReader`` (``zip.reader``) reads a file through its directory. ``ZipPipeReader``
(``zip.pipe_reader``) reads a source that cannot seek, one member after the other. They
find and list members in different ways. From a member's stored bytes on they do the
same, and :class:`ZipReaderBase` does it for both:

- **A member's data**: stored bytes, then a decrypt stage if it is encrypted, then the
  codec layer, then the CRC-32 and size check. Decrypt stages: ZipCrypto
  (``zip.zipcrypto``, weak 1-byte check) and WinZip AES (method 99, ``zip.aes``, real
  method from extra field ``0x9901``). One password ladder for both: a confirm per
  candidate when several are possible (a shared CRC pass for STORED ZipCrypto). The
  plans and verdicts are in ``zip.passwords``; the stages and the candidate loops are
  here.
- **The end record**: the reports about one that is damaged, contradicts itself or is
  followed by something else.

A reader says where the stored bytes come from
(:meth:`ZipReaderBase._raw_member_stream`, :meth:`ZipReaderBase._payload_is_complete`),
and can look at decoded data on its way to the caller
(:meth:`ZipReaderBase._watch_zipcrypto_decoded`,
:meth:`ZipReaderBase._verified_member_parts`).
"""

from __future__ import annotations

import io
import lzma
import struct
from abc import abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any, BinaryIO, Literal, NoReturn, TypeVar

from archivey.config import (
    AcceleratorMode,
    ArchiveyConfig,
)
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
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
    open_winzip_aes_member,
)
from archivey.internal.backends.zip.detect import (
    ZIP_LONE_PART_MSG,
    is_zip_split_segment_name,
)
from archivey.internal.backends.zip.members import (
    ZipMembers,
    _ZipLocator,
)
from archivey.internal.backends.zip.methods import (
    _METHOD_STORED,
    _WINZIP_AES_METHOD,
    _ZIP_MASK_COMPRESSED_PATCHED_DATA,
    _ZIP_MASK_LZMA_EOS_MARKER,
    _ZIP_METHOD_CODECS,
)
from archivey.internal.backends.zip.parser import (
    CENTRAL_HEADER_SIGNATURE,
    CENTRAL_HEADER_SIZE,
    EOCD_SIZE,
    ZIP64_LOCATOR_SIZE,
    DirectoryOffsetWrapped,
    EndRecord,
    EntryCountMismatch,
    HeaderNoEntryStartsAt,
    ReadAt,
    WalkFinding,
)
from archivey.internal.backends.zip.passwords import (
    _CANDIDATE_FAILED_MSG,
    _STRONG_ENCRYPTION_MSG,
    _UNCONFIRMED_PASSWORD_FAILURE,
    _ZIP_REJECTING_METHODS,
    _CandidateFailures,
    _is_candidate_integrity_failure,
    _judge_by_plan,
    _member_crc_anchor,
    _password_confirm_plans,
    _try_candidate,
    _unconfirmed_resource_limit,
    _UnconfirmedZipCryptoStream,
    _ZipCipher,
    _zipcrypto_check_byte,
)
from archivey.internal.backends.zip.zipcrypto import (
    ZIPCRYPTO_HEADER_LEN,
    ZipCryptoDecryptStream,
    keys_after_header,
    parallel_plaintext_crc32,
    password_matches_check_byte,
)
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.caller_stop import SourceFailure
from archivey.internal.config import StreamConfig, stream_config_from_archivey
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    ArchiveStructureContext,
    OffsetWrapContext,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.logs import backends as logger
from archivey.internal.name_encoding import NameFallback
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
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    ExceptionTranslator,
    MemberStreamParts,
    RewindWarning,
)
from archivey.internal.streams.codecs import (
    Codec,
    CodecParams,
    decode_lzma_filter_properties,
    open_codec_raw,
    open_codec_stream,
)
from archivey.internal.streams.crypto import note_crypto_use
from archivey.internal.streams.streamtools import (
    CloseAlsoStream,
    is_seekable,
    read_exact,
    source_byte_size,
)
from archivey.internal.streams.verify import VerifyingStream
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    MemberStreams,
    ZipExtra,
)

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

_T = TypeVar("_T")

# PPMd8 restore method 2 (freeze): 7-Zip says "Unsupported Method". 0 and 1 decode;
# anything above 2 is a "Data Error".
_ZIP_PPMD_RESTORE_UNSUPPORTED = 2


def _sequential_accelerator(mode: AcceleratorMode) -> AcceleratorMode:
    """``AUTO`` off, for a codec input that is expensive to read out of order.

    ``ON`` stays on: the caller asked for the accelerator by name. Over a ZipCrypto
    stage its scattered reads each restart decryption from the member's start, so the
    cost grows with the square of the member size.
    """
    return AcceleratorMode.OFF if mode is AcceleratorMode.AUTO else mode


class ZipReaderBase(BaseArchiveReader):
    """A ZIP reader, without how it finds its members (see the module docstring)."""

    _LINK_TARGETS_IN_DATA = True
    # Whether a member's data can be read more than once, to tell several passwords
    # apart. If not, the first one the member's header accepts is used, and the end of
    # the data judges it.
    _REREADS_DATA: bool
    # Where the archive starts in the source, set at open: nonzero behind a stub
    # whose ZIP offsets count from the archive's start. Range hints and the offsets a
    # message names count from the source's start (``_at``).
    _origin = 0
    # A header signature at the end record's stored offset, inside the directory used:
    # where in it (``_report_end_record_conflicts``), for the walk to settle.
    _stored_header_at: int | None = None
    # The end record, once it has been read.
    _end: EndRecord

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
        self._members = ZipMembers(
            NameFallback(encoding),
            self._diagnostics_collector,
            self._reports,
            self._archive_name,
        )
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
        # >1 when the source is a joined volume set. 7-Zip's ``-v`` on a ZIP is a raw
        # byte split, so the join is an ordinary ZIP and the count is reported rather
        # than acted on. The source states it, so no wrapper between the boundary and
        # here can hide it.
        self._volume_count: int = source.volume_count
        self._refuse_lone_split_segment()

    # -- the end record ----------------------------------------------------------------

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

    def _at(self, offset: int) -> int:
        """``offset``, a position in the archive, as an offset in the file, for a
        message: behind a stub, the reader sees the archive alone (``_region``)."""
        return self._origin + offset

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

    # -- a member's data ---------------------------------------------------------------

    @abstractmethod
    def _raw_member_stream(self, loc: _ZipLocator, member: ArchiveMember) -> BinaryIO:
        """A stream of the member's stored bytes, from their first, for one read."""

    @abstractmethod
    def _payload_is_complete(self, loc: _ZipLocator, member: ArchiveMember) -> bool:
        """Whether the archive holds every stored byte of the member: what tells a
        wrong password from data cut short."""

    def _watch_zipcrypto_decoded(self, decoded: BinaryIO) -> BinaryIO:
        """``decoded``, the content of a ZipCrypto member after its codec, or a stream
        that looks at it on its way to the caller. Below the password checks, so an
        error such a stream raises is judged as one of the data.

        Not called for WinZip AES, whose HMAC check goes over the decoded stream: a
        reader looks at that data in :meth:`_verified_member_parts`."""
        return decoded

    def _open_raw_payload(self, loc: _ZipLocator, member: ArchiveMember) -> BinaryIO:
        """:meth:`_raw_member_stream`, with a damaged local header raised translated."""
        try:
            return self._raw_member_stream(loc, member)
        except _LOCAL_HEADER_ERRORS as exc:
            self._reraise_member_error(exc, member.name)

    def _refuse_undecodable(self, loc: _ZipLocator, member: ArchiveMember) -> None:
        """Refuse a member no password and no codec opens here."""
        if loc.strong_encryption:
            raise UnsupportedFeatureError(
                _STRONG_ENCRYPTION_MSG,
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        self._refuse_patched_data(loc, member)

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
        # no CRC-32, ``ZipMembers.from_entry`` keeps the stored size); only a caller's
        # own copy rebuilt with ``replace(size=None, hashes={})`` gets here, and is then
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
        self,
        loc: _ZipLocator,
        member: ArchiveMember,
        *,
        over: Callable[[BinaryIO], BinaryIO] | None = None,
    ) -> MemberStreamParts:
        """Decode an unencrypted ZIP member through the shared codec layer.

        The codec opens bare (``open_codec_raw``), and the member stream carries its
        translator and rewind warning, so the member has one ``ArchiveStream``.
        :meth:`_decode_body` instead builds the codec's own stream, which the member
        stream then collapses away. An encrypted member keeps that, because its
        password checks read the decoded body before the member stream exists.

        ``over`` puts a stream over the decoded one.
        """
        codec = self._member_codec(loc.method, member.name)
        body = self._open_raw_payload(loc, member)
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
        if over is not None:
            decoded = over(decoded)
        return self._verified_member_parts(
            decoded,
            member,
            translate=opened.translate,
            rewind_warning=opened.rewind_warning if seek_demand else None,
            seekable=(self._seek_declared() and seek_demand and is_seekable(decoded)),
        )

    def _read_zipcrypto_header(
        self, raw: BinaryIO, loc: _ZipLocator, member_name: str
    ) -> bytes:
        """Read the 12-byte ZipCrypto header from the start of ``raw``, the payload.

        A declared size too small for the header is an impossible header,
        ``CorruptionError``, as for WinZip AES. The STORED confirm pass is gated above
        this size, so only the decrypt stage reaches that check. A payload the file cuts
        short is ``TruncatedError`` on every password path. ``raw`` is left open,
        positioned at the ciphertext body.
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
          CRC cannot confirm a password, and a member with no digest has none to match,
          so either takes the bounded confirm below.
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
                plain = self._decode_body(
                    loc,
                    member,
                    body,
                    method=cipher.method,
                    codec=cipher.codec,
                    sequential_body=not cipher.is_aes,
                    keyed_settings=cipher.keyed_settings,
                )
                return plain if cipher.is_aes else self._watch_zipcrypto_decoded(plain)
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
        can decide. When several pass it and only the member's end can tell them apart,
        each of those then runs the full plan. The winner is opened afresh for the
        caller.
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

    def _open_stored_confirmed(
        self, loc: _ZipLocator, member: ArchiveMember, expected_crc: int
    ) -> bytes:
        """Resolve the password for a STORED ZipCrypto member, in four phases.

        A STORED member has no decompressor to reject a wrong key, and ZipCrypto's
        1-byte header check admits ~1/256 of wrong passwords, so a full CRC pass over
        the member's plaintext is the only way to disambiguate. The caller sends only a
        member that has a CRC-32 digest, passed as ``expected_crc``
        (:func:`_member_crc_anchor`), and whose declared sizes clear
        ``PASSWORD_CONFIRM_MIN_VERIFIED_BYTES``; a CRC match over fewer bytes than that
        (a file that ends early) confirms nothing here either. To keep that pass single
        and bounded:

        1. **Collect survivors** — run every static candidate through the cheap 1-byte
           check; keep the ~1/256 that pass.
        2. **Disambiguate** — one shared ciphertext pass computes every survivor's
           plaintext CRC-32 in constant memory; the first to match ``expected_crc``
           wins.
        3. **Provider fallback** — if no static candidate won, ask the provider one
           password at a time (cheap check, then a per-candidate CRC pass), until one
           wins or it stops.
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
        possible password,
        :func:`~archivey.internal.password_confirm.attempt_with_confirm` for several.

        ``failure_is_damage`` is for WinZip AES: a candidate that failed integrity had
        already passed the 16-bit ``pw_verify``, which a wrong password passes once in
        65 536, so a member every such candidate fails on is far more likely damaged. It
        raises the damage the member has, as the one-password path does:
        ``TruncatedError`` when any candidate found the data ending early (exact for a
        STORED member, whose length no key changes; a heuristic for a compressed one),
        ``CorruptionError`` for anything else (an HMAC mismatch, a codec rejection).
        ZipCrypto's 8-bit check leaves the ambiguous ``EncryptionError``.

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

    def _report_encrypted_target(self, member: ArchiveMember) -> None:
        """Report a symlink whose target PKWARE Strong Encryption hides."""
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

    # -- errors and info ---------------------------------------------------------------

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

    @abstractmethod
    def _known_member_count(self) -> int | None:
        """The number of members, or ``None`` before it is known."""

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
            cost=self._cost_receipt(),
            extra=info_extra,
        )
