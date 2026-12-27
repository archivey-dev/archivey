"""The later stream segments of a damaged single-file stream, listed as members in
salvage mode (salvage step 6, design §6 and §10 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``).

A damaged ``data.txt.bz2`` decodes up to its first damaged block. In salvage mode the
single-file reader lists its one default member first, unchanged, and then one member
for each later segment: the run of units (bzip2 blocks, xz blocks) that decode after a
gap. Nothing names that content, so the member is called ``data.txt.segment-0002`` and
flagged ``MEMBER_NAME_UNKNOWN``. The listing ends in the error the default member's read
raises.

:class:`SegmentMembers` does this for one reader. The search for each segment is the one
the TAR, CPIO and ar walks use
(:class:`~archivey.internal.salvage_segments.SegmentSearch`). Unlike there, segments
share no offset space: each member reads its own segment, from a decoder of its own, so
members open independently as the reader's one member does (``AccessCost.DIRECT``).

**What the listing decodes.** Finding segment ``n + 1`` takes knowing where segment
``n`` ends. The walk decodes ``n`` to its end for that, with the standard library, which
names the unit that failed. A pass that reads members as the walk lists them
(``stream_members()``, extraction) has often decoded the segment already: a
:class:`_DecodeWatch` on the member's stream keeps how it ended, and the walk then
decodes nothing again. A member's own stream does the reading either way, so its bytes,
errors and diagnostics do not depend on the walk.

**A lost start.** When the source does not start with the codec's magic (the format came
from ``format=`` or the file's extension), there is no segment 1 and no default member:
the open searches from offset 0, and raises as without salvage when no unit is found.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, BinaryIO

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
)
from archivey.internal.config import without_accelerators
from archivey.internal.diagnostic_contexts import SalvageScanContext
from archivey.internal.logs import backends as logger
from archivey.internal.salvage import noting_search_limit
from archivey.internal.salvage_segments import SegmentSearch, read_view_at
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs import open_codec_stream
from archivey.internal.streams.codecs.segmented import engine_of
from archivey.internal.streams.codecs.segments import (
    SegmentCodec,
    StreamSegment,
    later_unit_damage,
    open_segment,
)
from archivey.internal.streams.kept_errors import KeptError, unraised
from archivey.terminal import quoted
from archivey.types import ArchiveMember, MemberType, Verification

if TYPE_CHECKING:
    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.config import StreamConfig
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.streams.codecs import CodecId
    from archivey.internal.streams.decompressor_stream import DecompressorStream
    from archivey.internal.streams.streamtools import SharedSource

# How much of a segment the listing's own decode reads at a time.
_LISTING_READ = 256 << 10


@dataclass(frozen=True)
class _SegmentEnd:
    """How a segment's decode ended. ``error`` is ``None`` for a clean end. ``bit`` is
    the bit of the codec's input where the unit that failed starts, when the decoder
    names it. ``size`` is the decoded size of the units the segment holds whole, when
    known: all of it at a clean end, else where the failed unit's output starts. A read
    hands out some of the failed unit's bytes after that, so only a stream that stores
    each unit's size makes it the member's ``size``."""

    error: KeptError | None = None
    bit: int | None = None
    size: int | None = None
    # The bytes the failed unit handed out.
    output: int = 0


def _copy(kept: KeptError) -> ArchiveyError:
    """A copy of the kept error for one listing to end in: a kept error may end several,
    and raising one instance each time would grow its traceback."""
    error = unraised(kept.error)
    assert isinstance(error, ArchiveyError)
    error.__traceback__ = None
    return error


class _DecodeWatch:
    """Notes how a decode of one segment ends, for the walk: :meth:`attach` gives it
    the codec stream, and :meth:`note` each error a read of it raises. It is for a
    stream
    that only reads forward, as a pass's streams do: a seek may pass over damage."""

    def __init__(self, segment: StreamSegment | None) -> None:
        self._base = 0 if segment is None else 8 * segment.compressed_start
        self._engine: DecompressorStream | None = None
        self.damage: _SegmentEnd | None = None

    def attach(self, stream: BinaryIO) -> None:
        self._engine = engine_of(stream)
        if self._engine is not None:
            self._engine.keep_failed_units()

    def note(self, exc: ArchiveyError) -> None:
        engine = self._engine
        if (
            self.damage is not None
            or engine is None
            or not isinstance(exc, CorruptionError)
            or from_source_callback(exc)
        ):
            return
        bit = engine.damaged_unit_bit()
        offset = engine.damaged_unit_offset()
        self.damage = _SegmentEnd(
            KeptError.of(exc),
            None if bit is None else self._base + bit,
            offset,
            0 if offset is None else max(0, engine.tell() - offset),
        )

    def end(self) -> _SegmentEnd | None:
        """How the decode ended, or ``None`` when it did not reach an end, or its
        decoder does not say where (an accelerator)."""
        if self.damage is not None:
            return self.damage
        engine = self._engine
        size = None if engine is None else engine.clean_end()
        return None if size is None else _SegmentEnd(size=size)


class SegmentMembers:
    """The segments of one :class:`~.single_file_reader.SingleFileReader` in salvage mode
    (module docstring)."""

    def __init__(
        self,
        reader: BaseArchiveReader,
        codec_id: CodecId,
        codec: SegmentCodec,
        source: SharedSource,
        config: StreamConfig,
        listing_collector: DiagnosticCollector,
    ) -> None:
        self._reader = reader
        self._codec_id = codec_id
        self._codec = codec
        self._source = source
        # A segment member's stream: the reader's collector, never an accelerator.
        self._config = replace(
            without_accelerators(config), collector=reader._diagnostics_collector
        )
        # The walk's own decodes hand their bytes to nobody: what they would report
        # (trailing data) is the member stream's to report, and the bytes just before
        # damage need no second decode.
        self._listing_config = replace(
            self._config,
            collector=listing_collector,
            seekable=False,
            redecode_before_damage=False,
        )
        self._search = SegmentSearch(reader, codec, self._read_at)
        # The decode of each segment a pass last opened, until the walk asks.
        self._watches: dict[int, _DecodeWatch] = {}
        # The open found the stream's start lost: the first segment, the error the
        # open would have raised, and what that search charged.
        self._lost: tuple[StreamSegment, KeptError] | None = None
        self._lost_searched = 0
        # The open found the first unit damaged: how segment 1 ends.
        self._damaged_start: _SegmentEnd | None = None
        self._started = False

    def _read_at(self, offset: int, size: int) -> bytes:
        return read_view_at(self._source.view(offset), size)

    def input(self) -> BinaryIO:
        """The codec's input from its first byte. Every segment's comes from here, so
        that the live ratio counts what they all read together."""
        return self._source.view(0)

    def watch(self, segment: StreamSegment | None) -> _DecodeWatch:
        """A watch on the read about to start of ``segment`` (``None``: segment 1),
        from which the walk learns where the segment ends."""
        watch = _DecodeWatch(segment)
        self._watches[1 if segment is None else segment.number] = watch
        return watch

    def forget_watch(self) -> None:
        """Drop the watch on segment 1's open-time probe, which read one byte."""
        self._watches.pop(1, None)

    def find_lost_start(self, error: CorruptionError) -> None:
        """Search for the first unit from offset 0, for a source that does not start
        with the codec's magic; ``error`` is what the open met there. Raises it when no
        unit is found."""
        self.forget_watch()
        state = self._reader._salvage_mode
        before = state.searched_bytes
        with self._reader._listing_work():
            segment = self._search.find(
                after_bit=-1,
                number=2,
                config=self._listing_config,
                failed_decoded=None,
                failed_output=0,
            )
        self._lost_searched = state.searched_bytes - before
        if segment is None:
            noted = noting_search_limit(state, error)
            if noted is error:
                raise error
            raise noted from error
        self._lost = (segment, KeptError.of(error))

    def damaged_start(self, error: CorruptionError) -> None:
        """The first unit failed at the open's probe with the codec's magic intact:
        segment 1 holds no bytes, and the walk searches from that unit."""
        end = self._watches.pop(1).end()
        if end is None or end.bit is None:
            # The decoder could not say which unit failed: it is the first.
            end = _SegmentEnd(KeptError.of(error), 0)
        self._damaged_start = end

    def members(self, first: ArchiveMember) -> Iterator[ArchiveMember]:
        """``first`` (the default member), then a member for each later segment; raises
        the first segment's damage at the end. One listing walk; a later call starts
        over."""
        state = self._reader._salvage_mode
        if self._started:
            state.restart()
            self._search.restart()
            state.spend(self._lost_searched)
        self._started = True
        first_error: ArchiveyError | None = None
        segment: StreamSegment | None = None
        member = first
        index = 0
        if self._lost is not None:
            segment, kept = self._lost
            first_error = _copy(kept)
            member = self._member(first, segment, index)
        while True:
            yield member
            number = 1 if segment is None else segment.number
            end = self._end_of(segment, member)
            if segment is not None:
                if member.size is None and (
                    end.error is None or self._search.sizes_stored()
                ):
                    member.size = end.size
                # A later read cannot learn more than the walk did.
                member._size_unread = False
            if end.error is None:
                break
            if first_error is None:
                first_error = _copy(end.error)
            if end.bit is None or state.limit_reached:
                break
            start = 0 if segment is None else segment.decoded_start
            segment = self._search.find(
                after_bit=end.bit,
                number=number + 1,
                config=self._listing_config,
                failed_decoded=(
                    None if start is None or end.size is None else start + end.size
                ),
                failed_output=end.output,
            )
            if segment is None:
                break
            index += 1
            member = self._member(first, segment, index)
        state.finish()
        if first_error is not None:
            raise noting_search_limit(state, first_error)

    def _end_of(
        self, segment: StreamSegment | None, member: ArchiveMember
    ) -> _SegmentEnd:
        """How ``segment`` ends: from the watch on the pass's read of it, else from a
        decode of its own, which counts toward the listing's limits."""
        number = 1 if segment is None else segment.number
        # Dropped on every path: a watch keeps its spent decoder alive.
        watch = self._watches.pop(number, None)
        if segment is None and self._damaged_start is not None:
            return self._damaged_start
        end = None if watch is None else watch.end()
        if end is not None:
            return end
        reader = self._reader
        watch = _DecodeWatch(segment)

        def stamp(exc: ArchiveyError) -> None:
            reader._stamp_error_context(exc, member.name)

        if segment is None:
            decoded: BinaryIO = open_codec_stream(
                self._codec_id,
                self.input(),
                config=self._listing_config,
                repeat_verdict=False,
            )
        else:
            decoded = open_segment(
                self._codec,
                self.input(),
                segment,
                self._listing_config,
                repeat_verdict=False,
            )
        watch.attach(decoded)
        size = 0
        with reader._codec_stage(
            decoded, tally=self._search.tally, key=number
        ) as stream:
            try:
                while chunk := stream.read(_LISTING_READ):
                    size += len(chunk)
            except CorruptionError as exc:
                if from_source_callback(exc):
                    raise
                stamp(exc)
                watch.note(exc)
                return watch.end() or _SegmentEnd(KeptError.of(exc))
            except UnsupportedFeatureError as exc:
                if from_source_callback(exc):
                    raise
                if segment is None:
                    # Reading the member raises it; the listing is what it is without
                    # salvage, which never decodes this far.
                    return _SegmentEnd()
                damage = later_unit_damage(exc)
                stamp(damage)
                watch.note(damage)
                return watch.end() or _SegmentEnd(KeptError.of(damage))
        return _SegmentEnd(size=size)

    def _member(
        self, first: ArchiveMember, segment: StreamSegment, index: int
    ) -> ArchiveMember:
        """The member that lists ``segment``, with its ``MEMBER_NAME_UNKNOWN``."""
        reader = self._reader
        name = f"{first.name}.segment-{segment.number:04d}"
        member = ArchiveMember(
            type=MemberType.FILE, name=name, compression=first.compression
        )
        member._raw = segment
        member._size_unread = True
        if segment.every_unit_checked:
            member._verifiable = Verification.CHECKSUM
        elif segment.sizes_stored:
            member._verifiable = Verification.LENGTH
        else:
            member._verifiable = Verification.UNLOCKED
        known = segment.decoded_start is not None
        where = (
            f"from offset {segment.decoded_start} of the decoded stream"
            if known
            else "after decoded bytes whose count is not known"
        )
        reader._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_NAME_UNKNOWN,
            message=(
                f"Member {quoted(name)} is segment {segment.number} of the damaged "
                f"{self._codec.name} stream, {where}: it starts at the {self._codec.unit} "
                f"at compressed offset {segment.compressed_start}, the next one that "
                "passes its check after the damage. Nothing in the file names it."
            ),
            context=SalvageScanContext(
                archive_name=reader._archive_name,
                member_name=name,
                member_id=index,
                format=reader._format.display_name,
                method="content",
                offset=segment.decoded_start or 0,
                confirmed=True,
                unchecked=("name",) if known else ("name", "position"),
                segment=segment.number,
                decoded_offset_known=known,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )
        return member

    def open(
        self, segment: StreamSegment, member_name: str, *, watched: bool
    ) -> BinaryIO:
        """The decoded bytes of ``segment``, from its first, through a decoder of
        their own. ``watched``: a pass that shares the listing's walk reads them."""
        watch = self.watch(segment) if watched else None

        def stamp(exc: ArchiveyError) -> None:
            self._reader._stamp_error_context(exc, member_name)
            if watch is not None:
                watch.note(exc)

        stream = open_segment(
            self._codec, self.input(), segment, self._config, stamp=stamp
        )
        if watch is not None:
            watch.attach(stream)
        return stream
