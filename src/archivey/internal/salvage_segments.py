"""The later stream segments of a salvage walk over a damaged compressed archive
(salvage step 6, ``openspec/changes/archive/2026-12-23-salvage-stream-segments``).

A random-access walk over an archive inside a compression stream (a ``.tar.bz2``, a
``.cpio.xz``) reads the decoded stream through a :class:`SegmentedStream`: segment 1
is the stream from its start, and where codec damage ends a segment, the codec's
segment search (``codecs.segments``) finds the next unit that passes and mounts it at
an origin of its own. :class:`SalvageSegments` holds what that takes for one reader,
so the TAR walk and the format API's sequential walks (CPIO, ar) share one
implementation: the segment search, its trial decodes' charge to the listing's
decoded bytes and the archive-wide ratio (design §7), each later segment's stream
and its charge to ``max_metadata_bytes``, and the reset before a walk started over.

Each container walk decides for itself where to go on in a segment once it is
mounted (design §5).

:class:`SegmentSearch` is the part that does not need the one offset space: the search
for the next segment of the reader's codec input, and the totals its decodes count
toward. The single-file reader, whose later segments are members of their own (design
§6), uses it alone.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO

from archivey.config import SalvageLimits
from archivey.exceptions import CorruptionError
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError
from archivey.internal.salvage import (
    ARCHIVE_LAYER,
    QuietSalvageState,
    search_forward,
)
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.registry import stream_codec_for_format
from archivey.internal.streams.codecs.segmented import (
    SEGMENT_SPAN,
    SegmentedStream,
    max_segments,
)
from archivey.internal.streams.codecs.segments import (
    SegmentCodec,
    StructuredCodec,
    find_next_segment,
    open_segment,
    segment_codec,
)
from archivey.internal.streams.streamtools import SharedView
from archivey.internal.streams.streamtools.binaryio import read_blocking
from archivey.types import StreamFormat

if TYPE_CHECKING:
    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.bomb_tracker import ReadRatioTally
    from archivey.internal.config import StreamConfig
    from archivey.internal.salvage import HeaderSearch, SalvageState
    from archivey.internal.source import ArchiveSource
    from archivey.internal.streams.codecs.base import StreamCodec
    from archivey.internal.streams.codecs.segments import StreamSegment
    from archivey.types import MemberStreams

# What a later stream segment's stream keeps while the reader is open, once its decoder
# is given back (``SegmentedStream``): its buffered view of the source, the decode
# stages around it, its seek points and its kept error: about 23 kB on CPython 3.11,
# about twice that on free-threaded 3.13. Charged to ``max_metadata_bytes``, so a file
# of many tiny segments cannot grow memory the listing limits do not see.
SEGMENT_BYTES = 32 << 10
# The most one read of :meth:`SalvageSegments.confirm_hint` decodes on the way to a
# header.
_PROBE_STEP = 1 << 20
# And the most it keeps of what follows the first header: a format's walk reads up
# to 64 KiB at once. Each hint replaces what the one before kept.
_KEPT_BYTES = 64 << 10
# And of what precedes the second one: the padding after the member's data, which a
# walk reads on its own (CPIO's 3 bytes at most, AR's 1).
_KEPT_PADDING = 16


# Core's compression formats whose decoders hand out every byte at its own offset in
# the decoded stream, whatever the damage: bzip2 hands a block out only once its CRC
# passes, xz's LZMA2 chunk headers state each chunk's size, and the text formats refuse
# a character outside their alphabet, so a wrong one changes bytes and not their count.
# The others hand out bytes before the check of the unit that holds them, from a stream
# that does not state how many there are: a damaged byte can change the count, and
# shifts every byte after it until the check fails.
_EXACT_COUNTS = frozenset(
    {
        StreamFormat.UNCOMPRESSED,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.UU,
        StreamFormat.BASE64,
    }
)


def counts_exactly(
    stream_format: StreamFormat, chosen: StreamCodec | None = None
) -> bool:
    """Whether every byte ``stream_format``'s decoder hands out stands at its own
    offset in the decoded stream, whatever the damage: for a package's codec, whether it
    checks each byte first (``CodecHandler.checks_before_output``). Where it does not, a
    container's headers after damage may lie at any offset, so a salvage walk searches
    every byte (design §5 of
    ``openspec/changes/archive/2026-12-23-salvage-stream-segments``, "the phase").
    ``chosen`` is
    what decodes the stream in place of the registered codec."""
    if chosen is not None:
        return chosen.checks_before_output
    return (
        stream_format in _EXACT_COUNTS
        or stream_codec_for_format(stream_format).checks_before_output
    )


class SegmentSearch:
    """The segment search of one reader's compressed input, and the totals its trial
    decodes and the listing's own decodes count toward (design §7): one running total
    over the listing for the archive-wide ratio, and
    ``ListingLimits.max_decoded_bytes``. ``read_at`` reads the codec's input as
    :func:`~.streams.codecs.segments.find_next_segment` asks."""

    def __init__(
        self,
        reader: BaseArchiveReader,
        codec: SegmentCodec,
        read_at: Callable[[int, int], bytes],
    ) -> None:
        self._reader = reader
        self._codec = codec
        self._read_at = read_at
        self._tally: ReadRatioTally | None = None
        # The searches so far, and the output of the last one's trials.
        self._searches = 0
        self._trial_output = 0

    @property
    def tally(self) -> ReadRatioTally:
        """The decoded bytes of every segment and trial decode, for the archive-wide
        ratio."""
        from archivey.internal.bomb_tracker import ReadRatioTally

        if self._tally is None:
            self._tally = ReadRatioTally()
        return self._tally

    def restart(self) -> None:
        """Count from zero again, for a walk started over."""
        self._tally = None
        self._searches = 0

    def find(
        self,
        *,
        after_bit: int,
        number: int,
        config: StreamConfig,
        failed_decoded: int | None,
        failed_output: int,
    ) -> StreamSegment | None:
        """Segment ``number``, after the unit that failed at ``after_bit``
        (:func:`~.streams.codecs.segments.find_next_segment`)."""
        self._searches += 1
        self._trial_output = 0
        segment = find_next_segment(
            self._reader._salvage_mode,
            self._codec,
            self._read_at,
            after_bit=after_bit,
            number=number,
            layer=ARCHIVE_LAYER,
            draw=self._draw_trial,
            config=config,
            failed_decoded=failed_decoded,
            failed_output=failed_output,
            draw_again=self._reader._draw_listing_bytes,
        )
        if segment is not None and segment.trial_output:
            # A read of the segment decodes its first unit again: the ratio is about
            # what the archive holds, so it counts that output once.
            self.tally.move(segment.trial_output, -self._searches, number)
        return segment

    def sizes_stored(self) -> bool:
        """Whether the stream's structure gives each unit's decoded size
        (``StructuredCodec.stream_sizes_stored``)."""
        codec = self._codec
        if not isinstance(codec, StructuredCodec):
            return False
        structures = self._reader._salvage_mode.structures
        memo = structures.setdefault((ARCHIVE_LAYER, None), {})
        return codec.stream_sizes_stored(self._read_at, memo)

    def _draw_trial(self, count: int) -> None:
        """Count a trial decode's output toward the listing's decoded bytes and the
        archive-wide ratio, as a segment's read counts (design §7)."""
        self._trial_output += count
        self._reader._draw_stage_bytes(
            count, self.tally, -self._searches, position=self._trial_output
        )


def read_view_at(view: BinaryIO, size: int) -> bytes:
    """``size`` bytes from where ``view`` stands, fewer only where it ends."""
    out = bytearray()
    while len(out) < size:
        chunk = read_blocking(view, size - len(out))
        if not chunk:
            break
        out += chunk
    return bytes(out)


class SalvageSegments:
    """The later stream segments one reader's salvage walk finds and mounts on
    :attr:`stream` (module docstring). Built by :meth:`open`, which gives ``None``
    where segments do not apply."""

    def __init__(
        self,
        reader: BaseArchiveReader,
        source: ArchiveSource,
        codec: SegmentCodec,
        stream: BinaryIO,
        member_streams: MemberStreams,
    ) -> None:
        self._reader = reader
        self._source = source
        self._codec = codec
        self._member_streams = member_streams
        self.stream = SegmentedStream(stream)
        self._search = SegmentSearch(reader, codec, self._read_codec_input)
        # How many later segments' open streams are charged to max_metadata_bytes
        # (:meth:`next_origin`); :meth:`forget` closes them and takes the charge off.
        self._kept = 0
        # The last :meth:`next_origin` that gave nothing stopped for
        # ``max_search_bytes`` in the codec's input, or for the segment count.
        self.codec_limit = False

    @classmethod
    def open(
        cls,
        reader: BaseArchiveReader,
        source: ArchiveSource,
        stream: BinaryIO,
        member_streams: MemberStreams,
    ) -> SalvageSegments | None:
        """The segments of ``stream``, the decoded bytes of ``reader``'s own codec
        stream, in salvage mode on a seekable source whose codec has a segment search
        (gzip, lzip, zstd, LZ4, bzip2, xz). ``None`` otherwise: the walk reads
        ``stream`` as without segments."""
        from archivey.internal.streams.codecs import codec_for_stream_format

        if not reader._salvage_mode.enabled or not source.seekable():
            return None
        if reader._config.formats._codec_for(reader._format.stream) is not None:
            # The search decodes with archivey's own codec, not one the caller chose.
            return None
        codec = segment_codec(codec_for_stream_format(reader._format.stream))
        if codec is None:
            return None
        return cls(reader, source, codec, stream, member_streams)

    def failed(self, exc: BaseException) -> int | None:
        """The number of the segment whose codec damage raised ``exc``, or ``None``
        when ``exc`` is not such damage (``SegmentedStream.failed``)."""
        return self.stream.failed(exc)

    def segment(self, offset: int) -> tuple[int, StreamSegment | None]:
        """The number of the segment ``offset`` is in, and what the search found for
        it (``None`` for segment 1)."""
        number = self.stream.segment_at(offset)
        return number, self.stream.segment(number)

    def space_origin(self, offset: int) -> int:
        """Where the offsets of ``offset``'s segment count from in the records: the
        segment's origin, less its decoded start when that is known, so a known
        segment counts in the decoded stream's own offsets (design §4)."""
        number, segment = self.segment(offset)
        origin = self.stream.origin(number)
        if segment is not None and segment.decoded_start is not None:
            return origin - segment.decoded_start
        return origin

    def end(self, offset: int) -> int:
        """Where the offsets of ``offset``'s segment end."""
        return self.stream.origin(self.stream.segment_at(offset)) + SEGMENT_SPAN

    def next_origin(self, exc: BaseException) -> int | None:
        """The origin of the segment after the one whose codec damage raised ``exc``,
        found by the codec's segment search and mounted on :attr:`stream`; ``None``
        when no unit passes before the input ends, or a limit stopped the search
        (:attr:`codec_limit` then says the limit stopped it in the codec's input).
        A segment mounted already (a search met this damage again) is given back
        without a search."""
        reader = self._reader
        segments = self.stream
        self.codec_limit = False
        number = segments.failed(exc)
        assert number is not None
        if number < segments.count:
            return segments.origin(number + 1)
        bit = segments.failed_bit(number)
        state = reader._salvage_mode
        if bit is None and number == 1 and state.lost_start and not segments.reached(1):
            # The stream does not start as the codec's do, so its decoder names no
            # unit: its start is lost (design §10), and the search runs from offset 0.
            bit = -1
        if bit is None or state.limit_reached:
            return None
        if number >= max_segments():
            # The next segment's offsets would pass 2**63: stop, and say so.
            state.limit_reached = True
            state.record_search_limit(
                layer=ARCHIVE_LAYER,
                started_at=max(bit, 0) // 8,
                examined_from=max(bit, 0) // 8,
                stopped_at=max(bit, 0) // 8,
                cause=(
                    f"the walk has {number} stream segments, as many as their "
                    "offsets allow"
                ),
            )
            self.codec_limit = True
            return None
        tally = self._search.tally
        tally.advance(1, segments.reached(1))
        config = reader._outer_codec_config(self._source, False, self._member_streams)
        segment = self._search.find(
            after_bit=bit,
            number=number + 1,
            config=config,
            failed_decoded=segments.failed_decoded(number),
            failed_output=segments.failed_output(number),
        )
        if segment is None:
            self.codec_limit = state.limit_reached
            return None
        # The segment's stream stays open with the reader: charge what it keeps,
        # until a walk started over closes it (:meth:`forget`).
        reader._listing_tracker.keep(
            SEGMENT_BYTES, "the streams of the salvage walk's stream segments"
        )
        self._kept += 1
        view = SharedView(
            self._source, 0, lock=reader._handle_guard(), probe_source_size=False
        )
        # As the archive's own codec stream: read only through views, where a
        # repeated verdict would drop the prefix of the read that meets the damage.
        decoded = open_segment(self._codec, view, segment, config, repeat_verdict=False)
        stream = reader._codec_stage(decoded, tally=tally, key=segment.number)
        return segments.mount(segment, stream)

    def confirm_hint(
        self, expected: int, origin: int, search: HeaderSearch, state: SalvageState
    ) -> None:
        """Make the decoded start of the segment just mounted at ``origin`` known, when
        the search only had a hint of it and the archive's headers bear the hint out
        (design §4): the header the walk expected at ``expected`` when codec damage
        ended the segment before passes ``search``'s check where the hint puts it, and
        so does the one after its data, or the archive's end mark. A header at the
        hinted place alone may lie inside a member's data. And no header passes before
        it in the segment: a hint too far by whole members stands at a header too, and
        going on there would skip the members before it (:meth:`_header_before`).

        The look decodes ahead to the second header. The walk then comes back for both,
        so they stay in memory (:meth:`SegmentedStream.remember`), with what follows the
        first one: a long name, or the records of an extended header. Only a hint the
        look does not confirm makes the walk decode again, from the segment's first byte
        to where the look stopped, and so does a read of that first member's data.

        Sizes in the archive say how far the look goes, so what it decodes counts
        against ``SalvageLimits.max_search_bytes`` in ``state``, the walk's search
        state, and it goes nowhere that would take more than is left: the hint then
        stays a hint, and the search runs with the budget it has."""
        number, segment = self.segment(origin)
        if (
            segment is None
            or segment.decoded_start is not None
            or segment.decoded_hint is None
            or search.next_header is None
            or expected >= origin
        ):
            return
        before = self.segment(expected)[1]
        if before is not None and before.decoded_start is None:
            return
        at = expected - self.space_origin(expected) - segment.decoded_hint
        if not 0 <= at < SEGMENT_SPAN:
            return
        left = state.remaining_bytes()
        most = SEGMENT_SPAN if left is None else min(SEGMENT_SPAN, left)
        if at + search.max_header_size > most:
            return
        stream = self.stream
        position = stream.tell()
        stream.seek(origin)
        try:
            if self._header_before(origin, at, search):
                return
            header = self._read_on(origin + at, search.max_header_size)
            if search.find_header(header, 0, 1) != 0:
                return
            gap = search.next_header(header)
            if gap is None or at + gap + search.max_header_size > most:
                return
            # What the walk may read after the first header, up to the second.
            rest = min(gap, _KEPT_BYTES) - len(header)
            header += read_view_at(stream, max(0, rest))
            lead = min(gap, _KEPT_PADDING)
            second = origin + at + gap - lead
            ahead = self._read_on(second, lead + search.max_header_size)
            after = ahead[lead:]
        except AlwaysStopResourceLimitError:
            return
        except CorruptionError as exc:
            if from_source_callback(exc) or self.failed(exc) is None:
                raise
            return
        finally:
            state.spend(stream.tell() - origin)
            # The walk keeps its own count of where the stream stands.
            stream.seek(position)
        if search.find_header(after, 0, 1) == 0 or after == search.end_mark:
            stream.set_decoded_start(number, segment.decoded_hint)
            stream.remember([(origin + at, header), (second, ahead)])

    def _header_before(self, origin: int, at: int, search: HeaderSearch) -> bool:
        """Whether the search the walk would run from ``origin``, at every byte, finds
        a header that ends before ``origin + at``. The header there then is not the
        first one after the lost bytes, or it follows an archive stored in a member's
        data, which the search lists too. It charges and records nothing: the caller
        charges what the look decodes."""
        reader = self._reader
        stream = self.stream
        quiet = QuietSalvageState(
            requested=True,
            enabled=True,
            limits=SalvageLimits(),
            collector=reader._diagnostics_collector,
            archive_name=None,
            format_name="",
        )
        # Offsets that put the hinted header at a multiple of the step: a search at
        # every byte may look for some headers only there (``find_header_at``).
        shift = -at % search.step

        def read(offset: int, size: int) -> bytes:
            stream.seek(origin + offset - shift)
            return read_view_at(stream, size)

        found = search_forward(
            quiet,
            read,
            search.unaligned or search,
            start=shift,
            end=shift + at,
            base=shift,
        ).found
        return found is not None

    def _read_on(self, offset: int, size: int) -> bytes:
        """``size`` bytes of the segments' stream at ``offset``, decoding up to it when
        it lies past what the stream has read: a seek to an offset a size field gave
        would be charged without a decode. Fewer bytes where the segment ends."""
        stream = self.stream
        if offset < stream.tell():
            stream.seek(offset)
        while (left := offset - stream.tell()) > 0:
            if not read_blocking(stream, min(left, _PROBE_STEP)):
                return b""
        return read_view_at(stream, size)

    def forget(self) -> None:
        """Before a walk started over: unmount the later segments the last walk
        found, with the decoded bytes they counted toward the ratio. The walk finds
        each again through the segment search, which charges its search and its trial
        decodes again and records the bytes between, as a fresh walk does (the base
        replays each record once). The closed streams' charge to
        ``max_metadata_bytes`` comes off with them, and each stream mounted again is
        charged again (:meth:`next_origin`): the headers the walk reads before it
        reaches a segment do not count streams it no longer holds."""
        self.stream.unmount_later()
        self._reader._listing_tracker.release_kept(SEGMENT_BYTES * self._kept)
        self._kept = 0
        self._search.restart()

    def _read_codec_input(self, offset: int, size: int) -> bytes:
        """``size`` bytes of the codec's input from ``offset``, fewer only where it
        ends: what the segment search reads."""
        view = SharedView(
            self._source,
            offset,
            lock=self._reader._handle_guard(),
            probe_source_size=False,
        )
        return read_view_at(view, size)
