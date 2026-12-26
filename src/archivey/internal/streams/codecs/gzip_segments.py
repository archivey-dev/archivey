"""The segments of a damaged gzip stream, for salvage (:mod:`.segments`): gzip members,
found by their header and checked by their CRC-32 and ISIZE.

Every gzip member starts a fresh DEFLATE stream, so a member after a damaged one decodes
on its own. Nothing inside a member does, so a file of one member (what ``gzip`` and
``pigz`` write) gains nothing. Concatenated ``.gz`` files, ``bgzip`` (BGZF) and mgzip
files are the ones that do.

**The finder** takes ``1f 8b 08`` at any byte with the three reserved flag bits zero.
The rest of the header, its CRC-16 too when it has one, is checked by zlib in the trial
decode. The trial decodes the member to its end, where zlib checks its CRC-32 and ISIZE.
A member that decodes to nothing, such as the end marker of a BGZF file, starts no
segment: it holds nothing to recover, and would be listed as an empty member.

**The structure step** (design §3 of
``openspec/changes/archive/2026-12-23-salvage-stream-segments``): a BGZF member names
its own size and an mgzip one the size of its DEFLATE data (:mod:`.bgzf_index`). When
the failed member's size lands on a member header, that member is tried before anything
is searched.

A damaged member's ISIZE is a field no check covers, so a later segment's place in the
decoded stream is not known (design §4).
"""

from __future__ import annotations

import zlib
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.internal.overrides import override
from archivey.internal.streams.codecs.base import GZIP_WBITS
from archivey.internal.streams.codecs.bgzf_index import (
    _FEXTRA,
    _FIXED_HEADER,
    _MGZIP_HEADER_FIRST,
    _MGZIP_HEADER_MOST,
    _TRAILER,
    _block_size,
    _header_end,
    _subfield,
)
from archivey.internal.streams.codecs.deflate_decoder import GzipDecoder
from archivey.internal.streams.codecs.segments import (
    CountedReads,
    ReadBudgetSpent,
    SegmentCodec,
    Trial,
)
from archivey.internal.streams.codecs.whole_unit_segments import WholeUnitSegments
from archivey.internal.streams.decompressor_stream import (
    DecompressorStream,
    release_decoder,
)

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import StreamCodec
    from archivey.internal.streams.codecs.segments import StreamSegment

__all__ = ["GZIP_SEGMENTS"]

_MEMBER_START = b"\x1f\x8b\x08"
_RESERVED_FLAGS = 0xE0


class _GzipMember:
    """The decode of one member (:class:`~.whole_unit_segments.UnitDecode`)."""

    def __init__(self, config: StreamConfig) -> None:
        self._decomp: Any = config.natives.zlib_decompressobj(GZIP_WBITS)
        self._more = False

    @property
    def eof(self) -> bool:
        return self._decomp.eof

    def decompress(self, data: bytes, max_length: int) -> bytes:
        data = self._decomp.unconsumed_tail + data
        if not data and not self._more:
            return b""
        out = self._decomp.decompress(data, max_length)
        # zlib may hold output back only when the call gave all it was allowed.
        self._more = len(out) == max_length
        return out

    def close(self) -> None:
        release_decoder(self._decomp)


class _GzipSegments(WholeUnitSegments):
    """gzip's segments (module docstring)."""

    name = "gzip"
    unit = "gzip member"
    magic = _MEMBER_START
    # The magic, the method and the flags; zlib checks the rest in the trial.
    header_bytes = 4
    sizes_stored = True

    @override
    def starts_unit(self, head: bytes) -> bool:
        return _starts_member(head)

    @override
    def decode_unit(self, config: StreamConfig) -> _GzipMember:
        return _GzipMember(config)

    @override
    def refuses(self, exc: Exception, config: StreamConfig) -> bool:
        return isinstance(exc, zlib.error) or super().refuses(exc, config)

    @override
    def stream_codec(self) -> StreamCodec:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        return stream_codec(Codec.GZIP)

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
        """The trial of the member after the failed one, where a BGZF or mgzip size in
        the failed one's header says it starts."""
        del memo
        counted = CountedReads(read_at, max_input)
        try:
            size = _stored_size(counted, failed_byte)
            if size is None or not _starts_member(counted(failed_byte + size, 4)):
                return Trial(None, counted.used), None
        except ReadBudgetSpent:
            return Trial(None, counted.used, limit_reached=True), None
        trial = self.trial(
            read_at,
            8 * (failed_byte + size),
            max_input=None if max_input is None else max_input - counted.used,
            draw=draw,
            config=config,
        )
        return replace(trial, fed=trial.fed + counted.used), None

    @override
    def stored_sizes(
        self, read_at: Callable[[int, int], bytes], start: int
    ) -> tuple[int, int] | None:
        """From a BGZF or mgzip header, and the ISIZE at the end it gives."""
        size = _stored_size(read_at, start)
        if size is None or size < _FIXED_HEADER + _TRAILER:
            return None
        isize = read_at(start + size - 4, 4)
        return (size, int.from_bytes(isize, "little")) if len(isize) == 4 else None

    @override
    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """Every member stores its size (ISIZE), which zlib checked in each member
        that passed."""
        return True

    @override
    def engine(
        self, source: BinaryIO, segment: StreamSegment, config: StreamConfig
    ) -> DecompressorStream:
        return DecompressorStream(
            source,
            make_decoder=lambda point, _inner: GzipDecoder(
                index=config.records_restart_points,
                collector=config.collector,
                start=point,
                natives=config.natives,
            ),
            collector=config.collector,
            codec_name=self.stream_codec().stream_name,
            report_trailing_data=config.report_trailing_data,
            owns_inner=True,
            file_index=False,
            source_origin=config.source_origin,
        )


def _starts_member(head: bytes) -> bool:
    """Whether ``head`` starts a gzip member: the magic, method 8 (DEFLATE) and no
    reserved flag, which RFC 1952 has a decoder refuse."""
    return (
        len(head) >= 4
        and head.startswith(_MEMBER_START)
        and not head[3] & _RESERVED_FLAGS
    )


def _stored_size(read_at: Callable[[int, int], bytes], start: int) -> int | None:
    """The size of the member at ``start``, when it is a BGZF or mgzip member whose
    header states it."""
    head = read_at(start, _MGZIP_HEADER_FIRST)
    # Without an extra field, bytes 10 and 11 are no length: nothing more is read.
    if len(head) < _FIXED_HEADER or not _starts_member(head) or not head[3] & _FEXTRA:
        return None

    def read_to(end: int) -> None:
        nonlocal head
        if end > len(head):
            head += read_at(start + len(head), end - len(head))

    xlen = int.from_bytes(head[10:12], "little")
    extra_end = _FIXED_HEADER + xlen
    read_to(extra_end)
    if len(head) < extra_end:
        return None
    fixed, extra = head[:_FIXED_HEADER], head[_FIXED_HEADER:extra_end]
    size = _block_size(fixed, extra)
    if size is not None:
        return size
    deflate = _subfield(fixed, extra, b"MZ", 4)
    if deflate is None:
        return None
    # Only an mgzip size needs the rest of the header, to count from its end.
    end = _header_end(head, xlen)
    if end is None:
        read_to(extra_end + _MGZIP_HEADER_MOST)
        end = _header_end(head, xlen)
    return None if end is None else end + deflate + _TRAILER


GZIP_SEGMENTS: SegmentCodec = _GzipSegments()
