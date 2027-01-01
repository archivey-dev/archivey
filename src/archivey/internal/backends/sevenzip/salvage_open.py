"""The 7z open in salvage mode (``ArchiveyConfig(salvage=...)``), once the default open
failed.

:class:`SalvageOpen` runs the searches of :mod:`.salvage` and :mod:`.salvage_walk` in
order and loads what they find. What it returns, :class:`SalvagedArchive`, also writes
the reports and the error that a salvaged archive needs. ``dev-docs/formats/7z.md``
§2.6 has the rules.
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import BinaryIO

from archivey.config import ArchiveyConfig
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal.backends.sevenzip.parser import (
    MAGIC_7Z,
    MAX_NEXT_HEADER_SIZE,
    SIGNATURE_HEADER_SIZE,
    EncodedHeader,
    SevenZipArchive,
    SignatureHeaderFields,
    SignatureInfo,
    parse_header_block,
    start_header_is_zero,
    unpack_signature_header,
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
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.logs import backends as backends_logger
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.salvage import (
    ARCHIVE_LAYER,
    HeaderSearch,
    SalvageState,
    search_forward,
)
from archivey.internal.streams.codecs.isolated import natives_for_trials
from archivey.internal.streams.streamtools import read_exact
from archivey.terminal import quoted
from archivey.types import ArchiveFormat, ArchiveMember, Verification

#: Parses, decodes and materializes a next header: the archive's view, the header, and
#: where the signature header is in the view.
LoadHeader = Callable[[BinaryIO, SignatureInfo, int], SevenZipArchive]


def _count(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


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


@dataclass
class SalvagedArchive:
    """What salvage found where the default open failed: the archive read from an
    end header it found (``find``) or from the streams of the packed area
    (``content``), whether a CRC-32 confirmed that header, where the start header
    puts the next header when it passes or was repaired (the packed area ends
    there), whether ``SalvageLimits.max_search_bytes`` stopped a search, and where
    the stream search's decode bound left candidates untried."""

    #: The default open's error, raised at the end of the pass (:meth:`pass_error`).
    error: CorruptionError | TruncatedError
    #: Where the archive's signature header is in the source: before its start when the
    #: start of the archive is lost and bytes of it are gone.
    origin: int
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

    def report_members(
        self,
        members: list[ArchiveMember],
        archive_name: str | None,
        collector: DiagnosticCollector,
    ) -> None:
        """Record a salvage code for each member salvage listed: ``MEMBER_FOUND_BY_SCAN``
        for one listed from an end header the default open could not use, and
        ``MEMBER_NAME_UNKNOWN`` for a content member (:meth:`_report_content`).
        The default raised at open and listed nothing, so every member here is added
        and flagged. A content member is also settled here: its ``size``,
        ``create_system`` and ``verifiable``."""
        if self.content is not None:
            self._report_content(self.content, members, archive_name, collector)
            return
        find = self.find
        if find is None:
            return
        confirmed = self.confirmed
        offset = self.origin + find.start
        unchecked: tuple[str, ...] = () if confirmed else ("position",)
        if find.rule == "copy":
            check = "the file CRCs in it check each read"
        elif confirmed:
            check = "a CRC-32 confirms that end header"
        else:
            check = "only its parse checks that end header"
        for index, member in enumerate(members):
            collector.emit(
                code=DiagnosticCode.MEMBER_FOUND_BY_SCAN,
                message=(
                    f"7z member {quoted(member.name)} was listed by salvage from the "
                    f"end header at offset {offset}, found by {find.description}: "
                    f"{check}."
                ),
                context=SalvageScanContext(
                    archive_name=archive_name,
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

    def _report_content(
        self,
        streams: list[ContentStream],
        members: list[ArchiveMember],
        archive_name: str | None,
        collector: DiagnosticCollector,
    ) -> None:
        """Settle each content member and record ``MEMBER_NAME_UNKNOWN`` for it:
        archivey made up its name, nothing says which filter followed
        its codec, and nothing checks its bytes (``verifiable`` is ``UNLOCKED``)."""
        for index, (member, stream) in enumerate(zip(members, streams, strict=True)):
            member.size = stream.size
            member.create_system = None
            member._verifiable = Verification.UNLOCKED
            unchecked: tuple[str, ...] = ("name", "filters")
            if stream.size is None:
                unchecked += ("size",)
            offset = self.origin + stream.start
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
            collector.emit(
                code=DiagnosticCode.MEMBER_NAME_UNKNOWN,
                message=(
                    f"7z content member {quoted(member.name)} is the {codec} stream "
                    f"at offset {offset}, {size}, listed by salvage with no header to "
                    "name it. Its bytes are the codec's output: a filter that "
                    "followed it (BCJ, Delta) is not undone."
                ),
                context=SalvageScanContext(
                    archive_name=archive_name,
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

    def pass_error(self) -> ArchiveyError:
        """The error a salvaged pass ends in: the default's, saying what salvage did."""
        error = self.error
        notes: list[str] = []
        if self.content is not None:
            notes.append(
                "salvage found no end header it could use and listed "
                f"{_count(len(self.content), 'stream')} of the packed area as "
                "content members, flagged MEMBER_NAME_UNKNOWN"
            )
        elif self.find is not None:
            notes.append(
                "salvage read the end header at offset "
                f"{self.origin + self.find.start}, found by "
                f"{self.find.description}, and flagged every member it lists "
                "with MEMBER_FOUND_BY_SCAN"
            )
            if self.lost_files:
                notes.append(
                    f"it left out {_count(self.lost_files, 'file')} whose data "
                    "started in the bytes lost from the archive's start"
                )
        else:
            notes.append("salvage found no end header it could use")
        # An end header, found or a copy, names every member: nothing the search
        # did not reach could change the listing.
        if self.limit_reached and self.find is None:
            notes.append(
                "SalvageLimits.max_search_bytes stopped the search, so nothing after "
                "that point is listed"
            )
        if self.work_cut is not None and self.find is None:
            low, high = self.work_cut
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


class SalvageOpen:
    """One salvage open of a 7z whose default open failed with ``error``.

    ``view`` starts where the signature header is, or should be, which is ``origin`` in
    the source. ``signature_lost`` says that there is no signature there, and that only
    the name or ``format=`` says that this is a 7z.

    :meth:`run` tries the start-header and end-header repairs and reads the archive
    from the first end header that passes. With no usable end header it walks the packed
    area: a copy of the end header found there is read as the end header, and otherwise
    the streams found there are listed as content members.
    """

    def __init__(
        self,
        view: BinaryIO,
        error: CorruptionError | TruncatedError,
        *,
        origin: int,
        signature_lost: bool,
        load: LoadHeader,
        state: SalvageState,
        config: ArchiveyConfig,
        usage: ResourceUsageRecorder,
    ) -> None:
        self._view = view
        self._signature_lost = signature_lost
        self._load = load
        self._state = state
        self._config = config
        self._usage = usage
        self._found = SalvagedArchive(error, origin)
        self._refused = RefusedHeaders()
        self._budget = TailBudget(state)
        self._file_size = view.seek(0, io.SEEK_END)
        self._signature = self._read_at(0, SIGNATURE_HEADER_SIZE)

    def _read_at(self, offset: int, size: int) -> bytes:
        self._view.seek(offset)
        return read_exact(self._view, size)

    def _tail_headers(self) -> Iterator[tuple[int, bytes]]:
        """The headers in the file's tail that may be the end header (R4)."""
        return zeroed_start_candidates(
            self._read_at,
            self._file_size,
            self._budget,
            max_members=self._config.listing_limits.max_members,
            refused=self._refused,
        )

    def _stop_budget(self) -> None:
        self._budget.stopped(self._file_size)
        self._found.limit_reached = self._state.limit_reached

    def run(self) -> SalvagedArchive:
        """Look for the archive, and return what was found.

        Raises the error of a header that names more than ``max_members`` members, and
        may be the real one, when no other header loaded; and the
        ``UnsupportedFeatureError`` of a header that a CRC-32 confirmed.
        """
        found = self._found
        if len(self._signature) == SIGNATURE_HEADER_SIZE:
            self._search()
            refused = self._refused.first
            if refused is not None and (found.archive is None or found.content):
                raise refused
        return found

    def _search(self) -> None:
        found = self._found
        file_size = self._file_size
        read_at = self._read_at
        signature = self._signature
        fields = unpack_signature_header(signature)
        start_header = signature[12:SIGNATURE_HEADER_SIZE]
        if self._signature_lost:
            # The version is by the signature, so as likely damaged.
            signature = self._signature = MAGIC_7Z + b"\x00\x04" + signature[8:]
            if not fields.start_header_crc_ok:
                self._find_lost_start_header()
                return
        elif fields.major_version != 0:
            return
        if fields.start_header_crc_ok:
            found.header_start = SIGNATURE_HEADER_SIZE + fields.next_header_offset
            find = self._reused_next_header(fields)
            if find is None and self._signature_lost:
                find = repair_stored_fields(start_header, read_at, file_size)
                if find is not None:
                    find = replace(find, rule="signature")
            if find is not None:
                self._try_load(find)
        elif start_header_is_zero(signature):
            # The default's rule for a zeroed start header failed; R4 looks further.
            for start, data in self._tail_headers():
                find = EndHeaderFind(start, data, "R4", crc_checked=False)
                if self._try_load(find):
                    break
        else:
            stored_crc = int.from_bytes(signature[8:12], "little")
            find = (
                repair_stored_fields(start_header, read_at, file_size)
                or repair_one_byte(start_header, stored_crc, read_at, file_size)
                or search_tail_crc(start_header, read_at, file_size, self._budget)
            )
            if find is not None:
                found.header_start = find.start
                self._try_load(find)
        if found.archive is None:
            self._stop_budget()
        if found.archive is None and not found.limit_reached:
            self._walk_packed_area()

    def _find_lost_start_header(self) -> None:
        """Read an archive whose start is lost from the end header in its tail, found
        as for a zeroed start header (R4). Every offset in it counts from the signature
        header, whose place the end header's own gives (:func:`lost_start_origin`): that
        becomes ``origin`` of what is found, before the source's start when bytes are
        gone. A folder that starts in the lost bytes cannot be read, so its files are
        left out. With no end header, the streams of
        the source are searched for from its first byte."""
        found = self._found
        source_start = found.origin
        for start, data in self._tail_headers():
            origin = lost_start_origin(start, data)
            if origin is None:
                continue
            find = EndHeaderFind(start - origin, data, "lost", crc_checked=False)
            if self._try_load(find, origin=origin):
                found.origin = source_start + origin
                self._drop_lost_folders(source_start)
                return
        self._stop_budget()
        if not found.limit_reached:
            self._walk_packed_area()

    def _drop_lost_folders(self, source_start: int) -> None:
        """Leave out the files of each folder with a packed stream that starts before
        ``source_start``, and record the bytes before the first folder kept."""
        found = self._found
        archive, find = found.archive, found.find
        assert archive is not None and find is not None
        base = found.origin + archive.pack_pos
        # Where the first folder kept starts, or the end header when none is.
        first = found.origin + find.start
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
        found.lost_files = len(archive.files) - len(kept)
        archive.files = kept
        if first > source_start:
            self._state.record_region(
                layer=ARCHIVE_LAYER, offset=source_start, length=first - source_start
            )

    def _walk_packed_area(self) -> None:
        """With no usable end header, walk the packed area. A header copy the
        walk finds is read as the end header; otherwise each stream found is a content
        member. The area ends where the start header puts the next header,
        when it passes or was repaired and that is inside the file, and otherwise at
        the end of the file."""
        found = self._found
        budget = self._budget
        end = self._file_size
        header_start = found.header_start
        if header_start is not None and SIGNATURE_HEADER_SIZE <= header_start < end:
            end = header_start
        origin = found.origin
        state = self._state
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
                self._read_at,
                end,
                search=search,
                claim=claim,
                cap=cap,
                max_members=max_members,
                refused=self._refused,
                max_header=max_header,
                lost_start=self._signature_lost and header_start is None,
            )
        finally:
            natives.end_trials()
        found.limit_reached = state.limit_reached
        if walk.work_cut is not None:
            found.work_cut = (origin + walk.work_cut[0], origin + walk.work_cut[1])
        if walk.copy is not None:
            find = EndHeaderFind(walk.copy.start, walk.copy.data, "copy", False)
            if self._try_load(find, end_offset=end):
                # The pack layout agrees with the walk, and the file CRCs in the copy
                # check every read.
                found.confirmed = True
                return
        if not walk.streams:
            return
        check_stream_count(len(walk.streams), max_members)
        found.content = walk.streams
        found.archive = content_archive(
            walk.streams,
            major_version=self._signature[6],
            minor_version=self._signature[7],
            decoder_limits=self._config.decoder_limits,
            end_offset=end,
        )

    def _reused_next_header(
        self, fields: SignatureHeaderFields
    ) -> EndHeaderFind | None:
        """A next header that fails its CRC, or is cut, parsed as it stands: an
        encoded one is then checked by its folder CRC. ``None`` when it passes its CRC
        (the default failed after it) or does not parse to its ``kEnd``."""
        start = SIGNATURE_HEADER_SIZE + fields.next_header_offset
        size = fields.next_header_size
        if not 0 < size <= MAX_NEXT_HEADER_SIZE or start >= self._file_size:
            return None
        data = self._read_at(start, min(size, self._file_size - start))
        if len(data) == size and zlib.crc32(data) == fields.next_header_crc:
            return None
        consumed = header_parses_to_end(
            data,
            max_members=self._config.listing_limits.max_members,
            refused=self._refused,
        )
        if consumed is None:
            return None
        return EndHeaderFind(start, data[:consumed], "next_header", crc_checked=False)

    def _try_load(
        self,
        find: EndHeaderFind,
        *,
        end_offset: int | None = None,
        origin: int = 0,
    ) -> bool:
        """Parse and decode the end header ``find``, and keep the archive in
        ``self._found`` when it loads. ``end_offset`` is where the archive ends, when
        the header's bytes do not end it (a header copy decoded from a stream).
        ``origin`` is where the signature header is in the view, when not at its
        start."""
        if end_offset is None:
            end_offset = find.start + len(find.data)
        info = SignatureInfo(
            self._signature[6], self._signature[7], find.data, end_offset
        )
        max_members = self._config.listing_limits.max_members
        try:
            block = parse_header_block(find.data, max_members=max_members)
            archive = self._load(self._view, info, origin)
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
        found = self._found
        found.archive = archive
        found.find = find
        found.confirmed = confirmed
        return True
