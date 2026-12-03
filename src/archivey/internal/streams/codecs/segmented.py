"""A damaged compressed stream's segments in one offset space, for a container walk in
salvage mode (salvage step 6, design §5 of
``openspec/changes/salvage-stream-segments``).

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

A later segment's stream is closed once its decode raises, and opened again only when
a read comes back to it. Every segment but the last mounted ended on damage, so what
the walk keeps open is one segment's decoder, not one for every segment it passed: a
file of many tiny segments costs memory for each segment's few records, not for each
decoder's buffers.
"""

from __future__ import annotations

import bisect
import io
from collections.abc import Callable
from typing import BinaryIO

from archivey.exceptions import CorruptionError
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.checked_spans import CheckedSpans, find_checked_spans
from archivey.internal.streams.codecs.segments import StreamSegment
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    source_byte_size,
)
from archivey.internal.streams.verification import MAX_WRAPPER_DEPTH

__all__ = ["SEGMENT_SPAN", "SegmentedStream", "max_segments"]

# The offsets each segment has: 256 TiB of decoded bytes. Far more than one segment
# decodes to, and few enough that 2**15 segments fit below 2**63, the first offset
# archivey refuses (``tar_parser.MAX_OFFSET`` is one less). No more are mounted
# (:func:`max_segments`).
SEGMENT_SPAN = 1 << 48
_OFFSET_CEILING = 1 << 63


def max_segments() -> int:
    """How many segments fit below the offset ceiling: the last one's offsets end
    before it. The walk mounts no segment past this."""
    return _OFFSET_CEILING // SEGMENT_SPAN


def _engine(stream: object) -> DecompressorStream | None:
    """The :class:`DecompressorStream` under ``stream``, following ``_inner``."""
    for _ in range(MAX_WRAPPER_DEPTH):
        if stream is None:
            return None
        if isinstance(stream, DecompressorStream):
            return stream
        stream = getattr(stream, "_inner", None)
    return None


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
    the segment's origin. A segment opened again adds the new stream's spans to the
    ones it had. Nothing is added to it directly."""

    def __init__(self) -> None:
        super().__init__()
        self._origins: list[int] = []
        self._spans: list[list[CheckedSpans]] = []
        self._watching = False

    def add_segment(self, origin: int, spans: CheckedSpans) -> None:
        if self._watching:
            spans.watch()
        if self._origins and self._origins[-1] >= origin:
            # The segment opened again: its stream's spans join the earlier ones.
            index = self._origins.index(origin)
            self._spans[index].append(spans)
            return
        self._origins.append(origin)
        self._spans.append([spans])

    def _all(self) -> list[tuple[int, CheckedSpans]]:
        return [
            (origin, spans)
            for origin, group in zip(self._origins, self._spans, strict=True)
            for spans in group
        ]

    @override
    def watch(self) -> None:
        self._watching = True
        for _origin, spans in self._all():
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
        return any(
            spans.covers(start - origin, end - origin) for spans in self._spans[i]
        )

    @override
    def take_new(self) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        for origin, spans in self._all():
            out.extend((origin + lo, origin + hi) for lo, hi in spans.take_new())
        return out


class SegmentedStream(ReadOnlyIOStream):
    """Segment 1 (``first``, the default decode, which the reader owns) and the later
    segments mounted on it, each read at its origin (module docstring). Closes the
    later segments' streams, not ``first``."""

    def __init__(self, first: BinaryIO) -> None:
        super().__init__()
        self._inner = first
        # A later segment's stream is ``None`` while it is closed after its decode
        # raised; ``_openers`` opens it again.
        self._streams: list[BinaryIO | None] = [first]
        self._openers: list[Callable[[], BinaryIO] | None] = [None]
        self._segments: list[StreamSegment | None] = [None]
        self._pos = 0
        # The furthest offset each segment's reads reached, in its own offsets.
        self._reached: list[int] = [0]
        # The segment whose decode raised last, and its error.
        self._failure: tuple[int, BaseException] | None = None
        # Each failed segment's ``failed_bit``, taken when its decode raised.
        self._failed_bits: dict[int, int | None] = {}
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

    def mount(self, segment: StreamSegment, open_stream: Callable[[], BinaryIO]) -> int:
        """Add ``segment`` after the last one, read through the stream
        ``open_stream`` returns (from its first byte), and return its origin.
        ``open_stream`` is called again for a read after the stream was closed."""
        if segment.number != len(self._streams) + 1:
            raise AssertionError(
                f"segment {segment.number} mounted after {len(self._streams)}"
            )
        if segment.number > max_segments():
            raise AssertionError(f"segment {segment.number} is past the offsets")
        self._streams.append(None)
        self._openers.append(open_stream)
        self._segments.append(segment)
        self._reached.append(0)
        self._stream(segment.number)
        return self.origin(segment.number)

    def _stream(self, number: int) -> BinaryIO:
        """Segment ``number``'s stream, opened again if it was closed."""
        stream = self._streams[number - 1]
        if stream is not None:
            return stream
        opener = self._openers[number - 1]
        assert opener is not None
        stream = self._streams[number - 1] = opener()
        spans = find_checked_spans(stream)
        if self.checked_spans is not None and spans is not None:
            assert isinstance(self.checked_spans, _SegmentSpans)
            self.checked_spans.add_segment(self.origin(number), spans)
        return stream

    def _let_go(self, number: int) -> None:
        """Close later segment ``number``'s stream, whose decode raised: it is
        opened again only if a read comes back to it."""
        stream = self._streams[number - 1]
        if number == 1 or stream is None:
            return
        self._streams[number - 1] = None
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

    def _unit_bit(self, number: int) -> int | None:
        engine = _engine(self._streams[number - 1])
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
        number = self.segment_at(self._pos)
        stream = self._stream(number)
        offset = self._pos - self.origin(number)
        if stream.tell() != offset:
            stream.seek(offset)
        try:
            data = stream.read(n)
        except CorruptionError as exc:
            # TruncatedError included: a segment's decode that ends on damage.
            if not from_source_callback(exc):
                self._failure = (number, exc)
                self._failed_bits[number] = self._unit_bit(number)
                self._let_go(number)
            raise
        self._pos += len(data)
        reached = offset + len(data)
        self._reached[number - 1] = max(self._reached[number - 1], reached)
        return data

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if whence == io.SEEK_CUR:
            offset += self._pos
        elif whence == io.SEEK_END:
            number = len(self._streams)
            end = self._stream(number).seek(offset, io.SEEK_END)
            offset = self.origin(number) + end
        elif whence != io.SEEK_SET:
            raise ValueError(f"invalid whence: {whence}")
        if offset < 0:
            raise ValueError(f"negative seek position {offset}")
        self._pos = offset
        return offset

    @override
    def tell(self) -> int:
        return self._pos

    @override
    def seekable(self) -> bool:
        return True

    def nearest_resume_offset(self, target: int) -> int | None:
        """Where a seek to ``target`` resumes decoding: in another segment than the
        one the stream stands in, that segment's own point at or before it, which
        is at least its origin, so a forward seek there decodes nothing between."""
        number = self.segment_at(target)
        origin = self.origin(number)
        stream = self._streams[number - 1]
        # A closed segment resumes from its first byte, where it opens again.
        inner = 0 if stream is None else ask_resume_offset(stream, target - origin)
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
                if stream is not None:
                    stream.close()
        finally:
            super().close()
