"""The segments of a damaged lzip stream, for salvage (:mod:`.segments`): lzip members,
found by their header (``LZIP``, version 1, a dictionary size the format allows) and
checked by the CRC-32, the data size and the member size in their trailer.

``plzip``, and ``lzip -b``, write a member for each few MiB of input, so a large file of
theirs goes on past damage. A file of one member gains nothing.

The trailer says where a member started, not where the next one starts, so there is no
structure step: only the member *before* a trailer is named by it."""

from __future__ import annotations

import lzma
import struct
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.internal.overrides import override
from archivey.internal.streams.codecs.lzip_ahead import (
    HEADER_SIZE,
    MAGIC,
    passing_header,
)
from archivey.internal.streams.codecs.lzip_decoder import (
    LzipDecompressorStream,
    MemberDecode,
)
from archivey.internal.streams.codecs.segments import SegmentCodec
from archivey.internal.streams.codecs.whole_unit_segments import WholeUnitSegments

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import StreamCodec
    from archivey.internal.streams.codecs.segments import StreamSegment
    from archivey.internal.streams.decompressor_stream import DecompressorStream

__all__ = ["LZIP_SEGMENTS"]

# The last two fields of a member's trailer: its data size and its member size.
_TRAILER_SIZES = 16


class _LzipSegments(WholeUnitSegments):
    """lzip's segments (module docstring)."""

    name = "lzip"
    unit = "lzip member"
    magic = MAGIC
    header_bytes = HEADER_SIZE
    sizes_stored = True

    @override
    def starts_unit(self, head: bytes) -> bool:
        return passing_header(head)

    @override
    def decode_unit(self, config: StreamConfig) -> MemberDecode:
        return MemberDecode(config.decoder_limits, config.natives)

    @override
    def refuses(self, exc: Exception, config: StreamConfig) -> bool:
        return isinstance(exc, lzma.LZMAError) or super().refuses(exc, config)

    @override
    def stream_codec(self) -> StreamCodec:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        return stream_codec(Codec.LZIP)

    @override
    def decoded_hint(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int,
        found_start: int,
        memo: dict[str, Any],
    ) -> int | None:
        """A member states its sizes at its end: read back from the segment's start,
        trailer by trailer, to the failed member's."""
        end, decoded = found_start, failed_decoded
        while end > failed_byte:
            if end - failed_byte < HEADER_SIZE + _TRAILER_SIZES:
                return None
            trailer = read_at(end - _TRAILER_SIZES, _TRAILER_SIZES)
            data_size, member_size = struct.unpack("<QQ", trailer)
            if not member_size:
                return None
            decoded += data_size
            end -= member_size
        return decoded if end == failed_byte else None

    @override
    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """Every member's trailer stores its data size, checked in each member that
        passed."""
        return True

    @override
    def engine(
        self, source: BinaryIO, segment: StreamSegment, config: StreamConfig
    ) -> DecompressorStream:
        return LzipDecompressorStream(
            source,
            collector=config.collector,
            seekable=config.records_restart_points,
            file_index=False,
            decoder_limits=config.decoder_limits,
            report_trailing_data=config.report_trailing_data,
            natives=config.natives,
            usage=config.usage,
            source_origin=config.source_origin,
            owns_inner=True,
        )


LZIP_SEGMENTS: SegmentCodec = _LzipSegments()
