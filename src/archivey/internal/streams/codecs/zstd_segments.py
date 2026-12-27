"""The segments of a damaged zstd stream, for salvage (:mod:`.segments`): frames, found by
their header (the magic, a clear reserved bit)
and decoded to their last block, with the content checksum when a frame has one.

The blocks of a frame share its window, so a decode can start only at a frame.
``pzstd``, the Seekable Zstandard writers and joined ``.zst`` files have several; the
``zstd`` tool writes one, and such a file gains nothing. Skippable frames hold no data
and are passed over.

**The structure step** (design §3 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``): a seek table at the
end of the file (:mod:`.zstd_seek_table`) says where the frame after the failed one
starts. The table has no checksum of its own, so a decoded size it gives counts as known
only where the lost frame's own header declares the same one (design §4)."""

from __future__ import annotations

from collections.abc import Callable, Hashable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO, cast

from archivey.exceptions import ArchiveyError
from archivey.internal.overrides import override
from archivey.internal.streams.codecs.frame_segments import FrameSegments
from archivey.internal.streams.codecs.segments import (
    CountedReads,
    ReadBudgetSpent,
    SegmentCodec,
    Trial,
    layer_size,
)
from archivey.internal.streams.codecs.skippable_frames import skippable_frame_size
from archivey.internal.streams.codecs.zstd_framing import (
    FRAME_MAGIC,
    MAX_FRAME_HEADER_SIZE,
    frame_content_size,
    frame_header_size,
    frame_window_size,
)
from archivey.internal.streams.codecs.zstd_seek_table import (
    FrameBounds,
    read_seek_table,
)
from archivey.internal.streams.helper_streams import ReadAtStream

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import StreamCodec

__all__ = ["ZSTD_SEGMENTS"]

_CHECKSUM_FLAG = 0x04
_CHECKSUM_SIZE = 4
# A block's header, and the block types whose size is not the bytes it takes.
_BLOCK_HEADER = 3
_RLE_BLOCK = 1
_RESERVED_BLOCK = 3


class _ZstdSegments(FrameSegments):
    """zstd's segments (module docstring)."""

    name = "zstd"
    unit = "zstd frame"
    magic = FRAME_MAGIC
    header_bytes = MAX_FRAME_HEADER_SIZE
    sizes_stored = False  # a frame may leave it out: ``segment_flags`` reads each

    @override
    def starts_unit(self, head: bytes) -> bool:
        # A window over the caller's max_decoder_memory ends the search with that limit
        # error (design §11), even when the header is a chance match in damaged bytes.
        return frame_window_size(head) is not None

    @override
    def stream_codec(self) -> StreamCodec:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        return stream_codec(Codec.ZSTD)

    @override
    def jump(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
        charge: Callable[[int, int, int], bool],
        failed_output: int = 0,
        draw_again: Callable[[int], None] | None = None,
    ) -> tuple[Trial, int | None] | None:
        """The trial of the frame the seek table lists after the failed one."""
        counted = CountedReads(read_at, max_input)
        try:
            frames = _seek_table(counted, memo)
        except ReadBudgetSpent:
            return Trial(None, counted.used, limit_reached=True), None
        at = frames.get(failed_byte)
        after = None if at is None else at.compressed_end
        if after not in frames:
            return (Trial(None, counted.used), None) if counted.used else None
        assert after is not None
        trial = self.trial(
            read_at,
            8 * after,
            max_input=None if max_input is None else max_input - counted.used,
            draw=draw,
            config=config,
        )
        return replace(trial, fed=trial.fed + counted.used), None

    @override
    def decoded_start(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int | None,
        found_start: int,
        token: Hashable,
        memo: dict[str, Any],
    ) -> int | None:
        """Past the lost frames, when the seek table lists each of them up to the
        segment and each one's header declares the size the table gives."""
        frames = _seek_table(read_at, memo)
        if failed_decoded is None or not frames:
            return None
        at, decoded = failed_byte, failed_decoded
        while at < found_start:
            frame = frames.get(at)
            if frame is None or (
                frame_content_size(read_at(at, MAX_FRAME_HEADER_SIZE))
                != frame.decompressed_size
            ):
                return None
            at = frame.compressed_end
            decoded += frame.decompressed_size
        return decoded if at == found_start else None

    @override
    def decoded_hint(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int,
        found_start: int,
        memo: dict[str, Any],
    ) -> int | None:
        """From the seek table alone, when it lists every lost frame; else from the
        frames' own headers and block sizes."""
        frames = _seek_table(read_at, memo)
        at, decoded = failed_byte, failed_decoded
        while at < found_start and at in frames:
            decoded += frames[at].decompressed_size
            at = frames[at].compressed_end
        if at == found_start:
            return decoded
        return super().decoded_hint(
            read_at, failed_byte, failed_decoded, found_start, memo
        )

    @override
    def stored_sizes(
        self, read_at: Callable[[int, int], bytes], start: int
    ) -> tuple[int, int] | None:
        """From the frame's content size, and its blocks followed by their sizes to the
        last one."""
        head = read_at(start, MAX_FRAME_HEADER_SIZE)
        skipped = skippable_frame_size(head)
        if skipped is not None:
            return skipped, 0
        content, header = frame_content_size(head), frame_header_size(head)
        if content is None or header is None:
            return None
        at = start + header
        last = False
        while not last:
            field = read_at(at, _BLOCK_HEADER)
            if len(field) < _BLOCK_HEADER:
                return None
            block = int.from_bytes(field, "little")
            last = bool(block & 1)
            kind = block >> 1 & 3
            if kind == _RESERVED_BLOCK:
                return None
            at += _BLOCK_HEADER + (1 if kind == _RLE_BLOCK else block >> 3)
        if head[4] & _CHECKSUM_FLAG:
            at += _CHECKSUM_SIZE
        return at - start, content

    @override
    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        """What the segment's first frame carries: a content checksum, and its content
        size."""
        head = read_at(start, MAX_FRAME_HEADER_SIZE)
        return bool(head[4] & _CHECKSUM_FLAG), frame_content_size(head) is not None

    @override
    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """When a seek table lists every frame."""
        return bool(_seek_table(read_at, memo))


def _seek_table(
    read_at: Callable[[int, int], bytes], memo: dict[str, Any]
) -> dict[int, FrameBounds]:
    """The frames of the input's seek table by where each starts; empty when it has none
    or one that does not match the file. Read once per layer and kept in ``memo``."""
    if "seek_table" not in memo:
        size = layer_size(read_at, memo)
        source = cast(BinaryIO, ReadAtStream(read_at, size))
        try:
            frames = read_seek_table(source, size)
        except ArchiveyError:
            frames = []
        memo["seek_table"] = {f.compressed_start: f for f in frames}
    return memo["seek_table"]


ZSTD_SEGMENTS: SegmentCodec = _ZstdSegments()
