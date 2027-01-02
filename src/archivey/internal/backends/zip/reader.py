"""ZIP backend on the v2 ABC.

Layout this code assumes::

    [ local file header + payload ]*   # PK\\x03\\x04 … name | extra | [data]
    [ central directory ]              # walked when the members are first listed (INDEXED)
    [ EOCD (+ optional ZIP64) ]        # at EOF: this reader seeks to it

How members are listed (``_open_index``, then ``_iter_members``):

1. Find the end record near EOF and read where the central directory starts.
2. Walk the central directory, one entry per member, then build each
   :class:`~archivey.ArchiveMember` from its entry (``zip.members``) in data order, the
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
  plain data. This module lists from it and owns the handle and its lock.
- ``zip.members`` — the :class:`~archivey.ArchiveMember` of a directory entry or a local
  header, and the reports about it.
- ``zip.extras`` — the extra-field walk and what the fields say about a member: times,
  owner, the Info-ZIP Unicode name and comment.
- ``zip.methods`` — the compression method tables and the general-purpose flag bits.
- ``zip.local_headers`` — the overlap guard's bounds, the checks a local header must
  pass against its directory entry, and what a walk over the local headers salvaged.
- ``zip.shared_reader`` — what this reader and the one for pipes (``zip.pipe_reader``)
  have in common: decoding a member's data (decrypt stage, password ladder, codec layer,
  CRC-32 and size check), and the reports about the end record. Member data never goes
  through ``ZipExtFile``, so accelerators, rewind warnings and CRC verification stay
  uniform.
- PKWARE Strong Encryption — refused (``UnsupportedFeatureError``).

Multi-volume sets:

- 7-Zip ``.zip.NNN`` split sets are byte slices of one ordinary ZIP. ``open_archive``
  joins the parts before this backend sees them (``source.volume_count > 1``).
- Info-ZIP ``zip -s`` spanned sets (``name.z01`` … ``name.zip``) are joined the same
  way, part by part, and the parser moves each (disk, offset) pair into the join
  (``read_end_record``'s ``disk_starts``, from the joined source's part starts).
- A lone ``.zip.NNN`` segment whose sibling parts are missing is an incomplete set:
  ``open_archive`` raises ``TruncatedError`` naming the missing parts, and so does a
  lone ``.zNN``. The ``TruncatedError`` in ``ZipReaderBase.__init__`` is only the
  backstop for a segment that did not pass through that check. A ``.zip`` whose end
  records name more disks than the parts given is ``TruncatedError`` too, raised when
  the end record is read (``SpannedPartsError``).
"""

from __future__ import annotations

import io
import threading
import zlib
from array import array
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from itertools import pairwise
from typing import BinaryIO, Literal, NamedTuple, cast

from archivey.config import (
    RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE,
    AcceleratorMode,
    ArchiveyConfig,
)
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal.backends.zip.aes import local_first, parse_winzip_aes_extra
from archivey.internal.backends.zip.detect import (
    LOCAL_HEADER_SIGNATURE,
    LOCAL_HEADER_SIZE,
)
from archivey.internal.backends.zip.extras import (
    _UNICODE_PATH_TAG,
    _local_field_renames,
    _unicode_path_name,
    split_extra_fields,
)
from archivey.internal.backends.zip.local_headers import (
    _bound_offset,
    _DataBounds,
    _local_crc_stands_in,
    _local_header_confirms,
    _local_sizes_differ,
    _max_members_error,
    _PastDamage,
    _shifted_bound,
    _WalkedMembers,
    local_header_or_none,
)
from archivey.internal.backends.zip.local_walk import (
    LocalHeaderWalk,
    local_entry_at,
    missing_end_record_error,
)
from archivey.internal.backends.zip.members import (
    _LOCAL_HEADER_CODES,
    _NO_DATA_TYPES,
    _PLAIN_FLAGS,
    _ZIP_COMMAND_EXTRA,
    _plain_member,
    _stored_text,
    _ZipHashes,
    _ZipLocator,
    set_deferred_fields,
)
from archivey.internal.backends.zip.methods import (
    _METHOD_DEFLATE,
    _METHOD_STORED,
    _UNKNOWN_COMPRESSION,
    _WINZIP_AES_METHOD,
    _ZIP_COMPRESSION_TUPLES,
    _ZIP_MASK_COMPRESSED_PATCHED_DATA,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
    _ZIP_MASK_UTF8,
    DEFLATE_GROWTH,
    SMALL_MEMBER_MAX,
    inflate_whole,
)
from archivey.internal.backends.zip.parser import (
    CENTRAL_HEADER_SIZE,
    EOCD_SEARCH_WINDOW,
    EOCD_SIZE,
    MAX_DATA_OFFSET,
    NO_END_RECORD_MSG,
    CentralDirectoryWalk,
    CentralEntry,
    EndRecord,
    LocalHeader,
    SpannedPartsError,
    local_header_at,
    local_header_fields,
    locate_end_record,
    read_end_record,
    read_local_header,
    spanned_disk_count,
    spanned_parts_missing,
)
from archivey.internal.backends.zip.passwords import (
    _is_encrypted_entry,
    encryption_differences,
)
from archivey.internal.backends.zip.salvage import (
    LocalHeaderSalvage,
    UnclaimedSearch,
    _FoundMembers,
    file_read_at,
)
from archivey.internal.backends.zip.shared_reader import (
    _LOCAL_HEADER_ERRORS,
    ZipReaderBase,
)
from archivey.internal.base_reader import pass_has_data
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.format_provenance import confirm_format, format_confirmed
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.salvage import QuietSalvageState, noting_search_limit
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    MemberStreamParts,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.rapidgzip_select import (
    _deflate_family_uses_accelerator,
)
from archivey.internal.streams.decode_ahead import (
    MIN_UNIT_SIZE,
    AheadStream,
    AheadUnit,
    DecodeAhead,
    InflateAhead,
)
from archivey.internal.streams.small_member_stream import SmallMemberOpenError
from archivey.internal.streams.streamtools import SharedView, SlicingStream, read_exact
from archivey.internal.trailing_scan import first_nonzero_offset
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    DataLayer,
    DataSpan,
    MemberStreams,
    MemberType,
)

# Where the end-record search looks, so the open hints that span to a remote source.
_TAIL_HINT = EOCD_SEARCH_WINDOW


# Raised when a member read finds the reader's handle gone.
_CLOSED_ARCHIVE_MESSAGE = "Attempt to use ZIP archive that was already closed"


def _closed_archive_error() -> ArchiveyUsageError:
    """The handle under a live reader was closed — a lifecycle fault, not damage.

    Deliberately not a ``CorruptionError``: the archive bytes are fine, so reporting
    damage sends the caller hunting a bad file. This is the underlying-handle variant of
    using a reader after ``close()``, which already raises ``ArchiveyUsageError``.
    """
    return ArchiveyUsageError(_CLOSED_ARCHIVE_MESSAGE)


def _overlap_error(loc: _ZipLocator) -> CorruptionError:
    return CorruptionError(
        f"Overlapped entries: {quoted(_stored_text(loc.name))} (possible zip bomb)"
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


class ZipReader(ZipReaderBase):
    """Reads a ZIP archive: the central directory and local headers through
    ``zip.parser``, member data through archivey's decrypt stages and codec layer."""

    _MEMBER_LIST_UPFRONT = True
    _DECODES_AHEAD = True
    _REREADS_DATA = True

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
            source,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        # One handle and one lock for everything that reads the archive: the directory
        # walk, local headers, and every member's SharedView. A read holds the lock for
        # one seek and read, so independent members still decode in parallel; closing
        # the archive takes the same lock (_close_archive). Re-entrant, as stdlib's
        # ZipFile lock was: a source whose read closes the archive (a callback that
        # tears the reader down) re-enters it on the same thread.
        self._lock = threading.RLock()
        self._fp: BinaryIO | None = None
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
        # ``_open_member`` (``UnclaimedSearch``).
        self._found: _FoundMembers | None = None
        # The local header differences already reported, as (``_ZipLocator.index``,
        # field) (``_first_local_report``). Under the reader's lock.
        self._local_reported: set[tuple[int, str]] = set()
        # A PE program's resources, when the archive may be stored as one: bytes
        # after that resource belong to the program (``_report_trailing_data``).
        self._program_resources = program_resources
        self._open_index(source, start_offset, end_offset)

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
        finds the members (``UnclaimedSearch``) and raises the error after them.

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
        origin = self._origin
        return LocalHeaderSalvage(
            quiet, file_read_at(self._read_at, origin), origin + self._archive_size()
        ).finds_a_header(origin)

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
        search: UnclaimedSearch | None = None
        if self._salvage_mode.enabled and not isinstance(failure, ResourceLimitError):
            # Set only once searched: the members a listing before this one found are
            # still read by it (``_found_local_header``).
            search = self._unclaimed_search()
            found = search.past_directory(
                entries,
                listed,
                past,
                self._data_bounds(),
                damaged=failure is not None,
            )
            self._found = found
        directory_entries = len(entries)
        from_entry, zip64 = self._members.from_entry, self._end.zip64
        local_crc_for = self._local_crc_for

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
                return from_entry(
                    entry, member_id, slot, zip64=zip64, local_crc_for=local_crc_for
                )
            assert past is not None
            return self._member_past_damage(past, slot, listed[slot])

        yield from self._in_data_order(listed, build, search, found, entries)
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
        search: UnclaimedSearch | None,
        found: _FoundMembers | None,
        records: Sequence[CentralEntry | ArchiveMember | None] = (),
    ) -> Iterator[ArchiveMember | list[ArchiveMember]]:
        """The members at the offsets ``listed``, each built by ``build(member_id,
        slot)`` from its position in ``listed``, in data order, with the members
        the salvage ``search`` ``found`` among them. ``records`` holds the plain ones at
        their slots, built already; when nothing moves, they come in runs
        (``BaseArchiveReader._iter_members``)."""
        if search is not None and found is not None and found.headers:
            offsets = array("q", listed)
            offsets.extend(header.offset for header in found.headers)
            first = found.first_index

            def build_any(
                member_id: int, slot: int, *, keep: bool = False
            ) -> ArchiveMember:
                if slot < first:
                    return build(member_id, slot, keep=keep)
                return search.member(found, member_id, slot)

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

    def _archive_size(self) -> int:
        with self._lock:
            if self._fp is None:
                raise _closed_archive_error()
            return self._fp.seek(0, io.SEEK_END)

    def _unclaimed_search(self) -> UnclaimedSearch:
        """Salvage mode's search, for a listing that has settled what it lists."""
        return UnclaimedSearch(
            self._read_at,
            self._archive_size(),
            origin=self._origin,
            end=self._end,
            limits=self._config.listing_limits,
            mode=self._salvage_mode,
            members=self._members,
            collector=self._diagnostics_collector,
            archive_name=self._archive_name,
        )

    def _raise_salvage_stop(self, found: _FoundMembers | None) -> None:
        """Raise the listing limit that stopped the salvage search, if one did, after
        the members before it."""
        if found is not None and found.stop is not None:
            self._stamp_error_context(found.stop)
            raise found.stop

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
        base, cd_start = self._end.base, self._end.cd_start
        # The walk goes no further than the entries listed: the next one is damaged.
        entries = zip(range(len(offsets)), self._directory_walk(), strict=False)
        for index, entry in entries:
            at_listed = local_header_or_none(
                self._read_at, entry.header_offset, cd_start
            )
            if at_listed is not None and at_listed.name == entry.name:
                continue
            stored = local_header_or_none(
                self._read_at, entry.header_offset - base, cd_start
            )
            if stored is not None and _local_header_confirms(stored, entry):
                offsets[index] = entry.header_offset - base
                moved.append(index)
        return frozenset(moved)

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
        member = self._members.from_local(entry, index)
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

        Each member is built from its local header alone (``ZipMembers.from_local``),
        with a bit-3 member's CRC and sizes from its data descriptor; nothing the
        directory alone holds is guessed. A member whose data the walk could not get
        past is listed last, and its read raises the walk's error (``_open_member``).
        """
        cut = walked.cut
        cut_name: str | None = None
        found: _FoundMembers | None = None
        search: UnclaimedSearch | None = None
        if self._salvage_mode.enabled and not isinstance(
            walked.error, ResourceLimitError
        ):
            search = self._unclaimed_search()
            found = self._found = search.past_walk(walked)

        def build(member_id: int, index: int, *, keep: bool = False) -> ArchiveMember:
            nonlocal cut_name
            entry = local_entry_at(
                self._read_at,
                index,
                walked.offsets[index],
                damaged_signature=index in walked.damaged_signatures,
            )
            member = self._members.from_local(entry, index)
            if index == cut:
                cut_name = member.name
            elif entry.deferred:
                self._apply_descriptor(member, walked, index)
            return member

        yield from self._in_data_order(walked.offsets, build, search, found)
        self._raise_salvage_stop(found)
        raise noting_search_limit(
            self._salvage_mode, self._walked_error(walked, cut_name)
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
        set_deferred_fields(
            member,
            walked.crcs[index],
            walked.compressed_sizes[index],
            walked.file_sizes[index],
        )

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

    @override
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
        self._members.emit_local_header_differs(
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
        self._members.emit_local_header_differs(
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
        self._members.emit_local_header_differs(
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
        self._members.emit_local_header_differs(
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

    @override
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

    @override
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

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        if member.type != MemberType.SYMLINK or member.link_target is not None:
            return
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        if loc.strong_encryption:
            self._report_encrypted_target(member)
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
        self._refuse_undecodable(loc, member)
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
        # Asked before the open, which can set what the answer depends on.
        if ahead is None or not self._decodes_ahead(loc, member):
            return self._open_codec_member(loc, member)
        return self._open_codec_member(
            loc,
            member,
            # The id, not the directory's index: the pass goes in listing order. The
            # open has found where the data starts.
            over=lambda decoded: AheadStream(
                ahead, [(member.member_id, loc.data_start)], decoded
            ),
        )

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
        return self._members.decode_unflagged_comment(comment) if comment else None

    @override
    def _cost_receipt(self) -> CostReceipt:
        return _ZIP_COST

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
