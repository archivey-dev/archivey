"""A damaged compressed stream's segments in one offset space, for a container walk in
salvage mode (salvage step 6, design §5 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``).

:class:`SegmentedStream` reads segment 1 (the default decode) at its own offsets, and
each later segment from an origin of its own, :data:`SEGMENT_SPAN` bytes past the one
before: segment ``n`` starts at ``(n - 1) * SEGMENT_SPAN``. The bytes lost before a
later segment have no known size (bzip2 stores none), so its offsets cannot continue
segment 1's; an origin far past them keeps every segment's offsets apart, and a TAR
walk over the stream needs no other change to read, seek and list across segments.
The offsets of a later segment count from its origin wherever archivey reports them
(``decoded_offset_known=False``).

A read in a segment reads that segment's own stream, which raises where its codec
raises: at the unit that failed, which ends the segment. A read never runs from one
segment into the next (Q5: bytes are never filled). The stream keeps the error a
segment's decode raised last (:meth:`SegmentedStream.failed`), so the walk can tell
codec damage, which moves it to the next segment, from damage to the container.

Segments are added by the walk (:meth:`SegmentedStream.mount`), each when the one
before has ended on damage and :func:`~.segments.find_next_segment` found where the
next one starts.

Once a later segment's decode raises, its decoder is given back
(``DecompressorStream.release_failed_decoder``) and its stream, with its seek points,
stays open for later reads. Every segment but the last mounted ended on damage, so a
file of many tiny segments costs memory for each segment's stream and records, not
for a decoder's buffers each, and a read that comes back to a segment resumes at its
nearest seek point.
"""

from __future__ import annotations

import bisect
import io
from dataclasses import replace
from typing import BinaryIO

from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.checked_spans import CheckedSpans, find_checked_spans
from archivey.internal.streams.child_process import is_no_verdict
from archivey.internal.streams.codecs.segments import (
    StreamSegment,
    later_unit_damage,
)
from archivey.internal.streams.codecs.stdlib_takeover import _StdlibOnAcceleratorError
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    resolve_seek,
    source_byte_size,
)
from archivey.internal.streams.verification import MAX_WRAPPER_DEPTH

__all__ = ["SEGMENT_SPAN", "SegmentedStream", "engine_of", "max_segments"]

# The offsets each segment has: 256 TiB of decoded bytes. Far more than one segment
# decodes to, and few enough that 2**15 segments fit below 2**63, the first offset
# archivey refuses (``tar.parser.MAX_OFFSET`` is one less). No more are mounted
# (:func:`max_segments`).
SEGMENT_SPAN = 1 << 48
_OFFSET_CEILING = 1 << 63


def max_segments() -> int:
    """How many segments fit below the offset ceiling: the last one's offsets end
    before it. The walk mounts no segment past this."""
    return _OFFSET_CEILING // SEGMENT_SPAN


def engine_of(stream: object) -> DecompressorStream | None:
    """The :class:`DecompressorStream` under ``stream``, following ``_inner``."""
    for _ in range(MAX_WRAPPER_DEPTH):
        if stream is None:
            return None
        if isinstance(stream, DecompressorStream):
            return stream
        stream = getattr(stream, "_inner", None)
    return None


def _keep_failed_units(stream: object) -> None:
    """Have the :class:`DecompressorStream` under ``stream`` keep the unit that failed
    across a decoder swap, which :meth:`SegmentedStream.failed_bit` asks for; or the
    one that takes over from an accelerator when the accelerator meets the damage."""
    for _ in range(MAX_WRAPPER_DEPTH):
        if stream is None:
            return
        if isinstance(stream, (DecompressorStream, _StdlibOnAcceleratorError)):
            stream.keep_failed_units()
        stream = getattr(stream, "_inner", None)


def _caused_by(exc: BaseException, cause: BaseException) -> bool:
    """Whether ``exc`` is ``cause``, or carries it as its cause or context."""
    seen: BaseException | None = exc
    for _ in range(MAX_WRAPPER_DEPTH):
        if seen is None:
            return False
        if seen is cause:
            return True
        seen = seen.__cause__ or seen.__context__
    return False


class _SegmentSpans(CheckedSpans):
    """The checked spans of every segment, in the segmented stream's offsets: each
    segment's own :class:`CheckedSpans` (in its offsets from its first byte), moved to
    the segment's origin. Nothing is added to it directly."""

    def __init__(self) -> None:
        super().__init__()
        self._origins: list[int] = []
        self._spans: list[CheckedSpans] = []
        self._watching = False

    def add_segment(self, origin: int, spans: CheckedSpans) -> None:
        if self._watching:
            spans.watch()
        self._origins.append(origin)
        self._spans.append(spans)

    def keep_first(self) -> None:
        """Drop every segment's spans but segment 1's (:meth:`SegmentedStream.unmount_later`)."""
        del self._origins[1:]
        del self._spans[1:]

    @override
    def watch(self) -> None:
        self._watching = True
        for spans in self._spans:
            spans.watch()

    @override
    def add(self, start: int, end: int) -> None:
        raise AssertionError("a segmented stream's spans come from its segments")

    @override
    def covers(self, start: int, end: int) -> bool:
        i = bisect.bisect_right(self._origins, start) - 1
        if i < 0:
            return False
        origin = self._origins[i]
        if end > origin + SEGMENT_SPAN:
            return False
        return self._spans[i].covers(start - origin, end - origin)

    @override
    def take_new(self) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        for origin, spans in zip(self._origins, self._spans, strict=True):
            out.extend((origin + lo, origin + hi) for lo, hi in spans.take_new())
        return out


class SegmentedStream(ReadOnlyIOStream):
    """Segment 1 (``first``, the default decode, which the reader owns) and the later
    segments mounted on it, each read at its origin (module docstring). Closes the
    later segments' streams, not ``first``."""

    def __init__(self, first: BinaryIO) -> None:
        super().__init__()
        self._inner = first
        self._streams: list[BinaryIO] = [first]
        self._segments: list[StreamSegment | None] = [None]
        self._pos = 0
        # The furthest offset each segment's reads reached, in its own offsets.
        self._reached: list[int] = [0]
        # The segment whose decode raised last, and its error.
        self._failure: tuple[int, BaseException] | None = None
        # Each failed segment's ``failed_bit``, taken when its decode raised.
        self._failed_bits: dict[int, int | None] = {}
        # And where that unit's output starts, in the decoded stream's offsets, when
        # the decoder knows it and the segment's own start is known.
        self._failed_decoded: dict[int, int | None] = {}
        self._failed_output: dict[int, int] = {}
        # Each failed segment's error, and the offset, in its own offsets, of the
        # read that raised it: a read from there on raises it again without moving
        # the segment's stream (:meth:`read`).
        self._failed_at: dict[int, tuple[int, KeptError]] = {}
        # What :meth:`remember` kept, by offset.
        self._remembered: list[tuple[int, bytes]] = []
        _keep_failed_units(first)
        # Present only when segment 1 keeps checked spans; each later segment adds
        # its own.
        first_spans = find_checked_spans(first)
        self.checked_spans: CheckedSpans | None = None
        if first_spans is not None:
            spans = _SegmentSpans()
            spans.add_segment(0, first_spans)
            self.checked_spans = spans

    # Segments ------------------------------------------------------------------------

    @property
    def count(self) -> int:
        """How many segments are mounted, segment 1 included."""
        return len(self._streams)

    @staticmethod
    def origin(number: int) -> int:
        """The offset of segment ``number``'s first byte."""
        return (number - 1) * SEGMENT_SPAN

    def segment_at(self, offset: int) -> int:
        """The number of the segment ``offset`` is in: the last one mounted at or
        before it."""
        return min(offset // SEGMENT_SPAN + 1, len(self._streams))

    def segment(self, number: int) -> StreamSegment | None:
        """What the search found for segment ``number``; ``None`` for segment 1."""
        return self._segments[number - 1]

    def mount(self, segment: StreamSegment, stream: BinaryIO) -> int:
        """Add ``segment``, read through ``stream`` (from its first byte), after the
        last one, and return its origin."""
        if segment.number != len(self._streams) + 1:
            raise AssertionError(
                f"segment {segment.number} mounted after {len(self._streams)}"
            )
        if segment.number > max_segments():
            raise AssertionError(f"segment {segment.number} is past the offsets")
        origin = self.origin(segment.number)
        _keep_failed_units(stream)
        self._streams.append(stream)
        self._segments.append(segment)
        self._reached.append(0)
        spans = find_checked_spans(stream)
        if self.checked_spans is not None and spans is not None:
            assert isinstance(self.checked_spans, _SegmentSpans)
            self.checked_spans.add_segment(origin, spans)
        return origin

    def set_decoded_start(self, number: int, offset: int) -> None:
        """Segment ``number``'s first byte is at ``offset`` of the decoded stream: what
        the walk confirmed of a hint (``StreamSegment.decoded_hint``)."""
        segment = self._segments[number - 1]
        assert segment is not None and segment.decoded_start is None
        self._segments[number - 1] = replace(segment, decoded_start=offset)

    def remember(self, windows: list[tuple[int, bytes]]) -> None:
        """Keep ``windows``, bytes read ahead by the offset they start at, in place of
        the ones kept before. A read that starts inside one takes from it what it holds
        and leaves the segment's decoder where it stands, so a walk that comes back for
        a header read ahead decodes nothing again."""
        self._remembered = windows

    def remembers(self, offset: int) -> bool:
        """Whether a read at ``offset`` starts in what :meth:`remember` kept: a seek
        there decodes nothing, and everything before it has been decoded."""
        return bool(self._from_memory(offset))

    def _from_memory(self, offset: int) -> bytes:
        """The bytes kept from ``offset`` on, or none."""
        for start, data in self._remembered:
            if start <= offset < start + len(data):
                return data[offset - start :]
        return b""

    def unmount_later(self) -> None:
        """Close and drop every segment after segment 1, as if none had been mounted:
        a walk started over finds them again, and pays for them again. What segment
        1's decode met stays: its bytes did not change."""
        later, self._streams[1:] = self._streams[1:], []
        del self._segments[1:]
        del self._reached[1:]
        self._remembered = []
        self._failed_bits = {n: b for n, b in self._failed_bits.items() if n == 1}
        self._failed_decoded = {n: d for n, d in self._failed_decoded.items() if n == 1}
        self._failed_output = {n: o for n, o in self._failed_output.items() if n == 1}
        self._failed_at = {n: f for n, f in self._failed_at.items() if n == 1}
        if self._failure is not None and self._failure[0] > 1:
            self._failure = None
        if isinstance(self.checked_spans, _SegmentSpans):
            self.checked_spans.keep_first()
        for stream in later:
            stream.close()

    def reached(self, number: int) -> int:
        """The furthest offset a read of segment ``number`` reached, from its first
        byte: the bytes its decode handed out."""
        return self._reached[number - 1]

    def failed(self, exc: BaseException) -> int | None:
        """The number of the segment whose decode raised ``exc`` (or the error
        ``exc`` carries as its cause), or ``None`` when no segment's decode did."""
        failure = self._failure
        if failure is None or not _caused_by(exc, failure[1]):
            return None
        return failure[0]

    def failed_bit(self, number: int) -> int | None:
        """The bit of the codec's input where the unit that ended segment ``number``
        starts (``DecompressorStream.damaged_unit_bit``), or ``None`` when its
        decoder does not name it (an accelerator) or its decode has not raised."""
        return self._failed_bits.get(number)

    def failed_decoded(self, number: int) -> int | None:
        """The decoded stream's offset where the unit that ended segment ``number``
        starts (``DecompressorStream.damaged_unit_offset``), or ``None`` when its
        decoder does not know it or the segment's own decoded start is not known:
        what the segment search turns into the next segment's decoded start when the
        failed unit stores its size (``codecs.segments``, design §4)."""
        return self._failed_decoded.get(number)

    def failed_output(self, number: int) -> int:
        """The bytes the unit that ended segment ``number`` handed out before it
        failed, or 0 when its decoder does not know where that unit's output starts."""
        return self._failed_output.get(number, 0)

    def _unit_output(self, number: int) -> int:
        engine = engine_of(self._streams[number - 1])
        offset = None if engine is None else engine.damaged_unit_offset()
        return 0 if offset is None else max(0, self._reached[number - 1] - offset)

    def _unit_decoded(self, number: int) -> int | None:
        engine = engine_of(self._streams[number - 1])
        if engine is None:
            return None
        offset = engine.damaged_unit_offset()
        if offset is None:
            return None
        segment = self._segments[number - 1]
        if segment is None:
            return offset
        start = segment.decoded_start
        return None if start is None else start + offset

    def _unit_bit(self, number: int) -> int | None:
        engine = engine_of(self._streams[number - 1])
        if engine is None:
            return None
        bit = engine.damaged_unit_bit()
        if bit is None:
            return None
        segment = self._segments[number - 1]
        return bit if segment is None else bit + 8 * segment.compressed_start

    # The stream ----------------------------------------------------------------------

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        remembered = self._from_memory(self._pos)
        if remembered:
            data = remembered if n < 0 else remembered[:n]
            self._pos += len(data)
            if n < 0 or len(data) < n:
                try:
                    data += self.read(-1 if n < 0 else n - len(data))
                except CorruptionError as exc:
                    if from_source_callback(exc):
                        raise
                    # The next read raises it again (``_failed_at``).
            return data
        number = self.segment_at(self._pos)
        stream = self._streams[number - 1]
        offset = self._pos - self.origin(number)
        kept = self._failed_at.get(number)
        if kept is not None and offset >= max(kept[0], self._reached[number - 1]):
            # Past where the segment's decode raised: the damage lies between, so
            # the read raises it again. Seeking the segment's stream there would
            # decode nothing and count every byte it passes against the
            # archive-wide ratio, as a skip past a size the damage hides asks.
            # A fresh copy each time, caused by where it was first raised: callers
            # add context to the error they catch (``kept_errors``).
            try:
                kept[1].raise_again()
            except CorruptionError as again:
                self._failure = (number, again)
                raise
        if stream.tell() != offset:
            stream.seek(offset)
        try:
            try:
                data = stream.read(n)
            except UnsupportedFeatureError as exc:
                if number == 1 or from_source_callback(exc) or is_no_verdict(exc):
                    # The first segment, the caller's own error, or a refusal by the
                    # format policy: none of them says that this unit is damaged.
                    raise
                raise later_unit_damage(exc) from exc
        except CorruptionError as exc:
            # TruncatedError included: a segment's decode that ends on damage.
            if not from_source_callback(exc):
                # A later read can raise the kept error again, from a decoder
                # already given back: the bit is the first raise's. Finding it may
                # read the source, and a read that raises there keeps nothing here:
                # the next read meets the failure again and looks again.
                if number not in self._failed_bits:
                    bit, decoded = self._unit_bit(number), self._unit_decoded(number)
                    output = self._unit_output(number)
                    self._failed_decoded[number] = decoded
                    self._failed_output[number] = output
                    self._failed_bits[number] = bit
                self._failure = (number, exc)
                if number not in self._failed_at or offset < self._failed_at[number][0]:
                    self._failed_at[number] = (offset, KeptError.of(exc))
                if number > 1:
                    # Its decoder is spent: nothing feeds it again, and a read that
                    # comes back restarts from a seek point (module docstring).
                    engine = engine_of(stream)
                    if engine is not None:
                        engine.release_failed_decoder()
            raise
        self._pos += len(data)
        reached = offset + len(data)
        self._reached[number - 1] = max(self._reached[number - 1], reached)
        return data

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=self._end)
        return self._pos

    def _end(self) -> int:
        number = len(self._streams)
        return self.origin(number) + self._streams[number - 1].seek(0, io.SEEK_END)

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._pos

    @override
    def seekable(self) -> bool:
        return True

    def nearest_resume_offset(self, target: int) -> int | None:
        """Where a seek to ``target`` resumes decoding: in another segment than the
        one the stream stands in, that segment's own point at or before it, which
        is at least its origin, so a forward seek there decodes nothing between. An
        offset :meth:`remember` kept the bytes of is its own such point."""
        if self.remembers(target):
            return target
        number = self.segment_at(target)
        origin = self.origin(number)
        inner = ask_resume_offset(self._streams[number - 1], target - origin)
        if number != self.segment_at(self._pos):
            return origin + (inner or 0)
        return None if inner is None else origin + inner

    def try_get_size(self) -> int | None:
        """Segment 1's size while it is the only segment; else unknown."""
        if len(self._streams) == 1:
            return source_byte_size(self._inner)
        return None

    @override
    def close(self) -> None:
        # ``__init__`` may have raised before it assigned ``_streams``.
        streams = getattr(self, "_streams", [])
        later, streams[1:] = streams[1:], []
        try:
            for stream in later:
                stream.close()
        finally:
            super().close()
