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

**The structure step** (design §3 of ``openspec/changes/salvage-stream-segments``): a
BGZF member names its own size and an mgzip one the size of its DEFLATE data
(:mod:`.bgzf_index`). When the failed member's size lands on a member header, that
member is tried before anything is searched.

A damaged member's ISIZE is a field no check covers, so a later segment's place in the
decoded stream is not known (design §4).
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Callable, Hashable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.internal.streams.codecs.base import GZIP_WBITS
from archivey.internal.streams.codecs.bgzf_index import (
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
    READ_BUFFER,
    TRIAL_CHUNK,
    TRIAL_FIRST_CHUNK,
    CountedReads,
    ReadBudgetSpent,
    SegmentCodec,
    StreamSegment,
    Trial,
    decoder_work,
    segment_stream,
)
from archivey.internal.streams.decompressor_stream import (
    DecompressorStream,
    release_decoder,
)
from archivey.internal.streams.streamtools.slice import SlicingStream

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig

__all__ = ["GZIP_SEGMENTS"]

_MEMBER_START = b"\x1f\x8b\x08"
_RESERVED_FLAGS = 0xE0
# The most output one call of a trial decode gives, counted by ``draw`` before the next.
_TRIAL_OUTPUT = 1 << 20


class _GzipSegments:
    """gzip's segments (module docstring), a :class:`~.segments.StructuredCodec`."""

    name = "gzip"
    unit = "gzip member"
    # The magic, the method and the flags; zlib checks the rest in the trial.
    header_bytes = 4
    every_unit_checked = True
    sizes_stored = False

    def candidates(self, data: bytes, first_bit: int, end_bit: int) -> list[int]:
        end = -(-end_bit // 8)
        found = []
        at = data.find(_MEMBER_START, -(-first_bit // 8))
        while 0 <= at < end:
            if _starts_member(data[at : at + 4]):
                found.append(8 * at)
            at = data.find(_MEMBER_START, at + 1)
        return found

    def trial(
        self,
        read_at: Callable[[int, int], bytes],
        bit: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        input_end: int | None = None,
        memo: dict[str, Any] | None = None,
    ) -> Trial:
        """Decode the member at ``bit`` to its end."""
        del memo
        start = bit // 8
        decomp = config.natives.zlib_decompressobj(GZIP_WBITS)
        work = decoder_work(config)
        fed = produced = 0
        size = TRIAL_FIRST_CHUNK
        try:
            while not decomp.eof:
                ask = size if max_input is None else min(size, max_input - fed)
                if input_end is not None:
                    ask = min(ask, input_end - start - fed)
                    if ask <= 0 and start + fed >= input_end:
                        break
                if ask <= 0:
                    return Trial(None, fed, limit_reached=True, work=work + fed)
                data = read_at(start + fed, ask)
                if not data:
                    break
                fed += len(data)
                size = min(2 * size, TRIAL_CHUNK)
                while True:
                    try:
                        out = decomp.decompress(data, _TRIAL_OUTPUT)
                    except (zlib.error, CorruptionError):
                        return Trial(None, fed, work=work + fed)
                    if out:
                        produced += len(out)
                        if draw is not None:
                            draw(len(out))
                    data = decomp.unconsumed_tail
                    if decomp.eof or not (data or len(out) == _TRIAL_OUTPUT):
                        break
            passed = decomp.eof and produced > 0
        finally:
            release_decoder(decomp)
        return Trial((start, None) if passed else None, fed, work=work + fed)

    def jump(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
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

    def decoded_start(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int | None,
        found_start: int,
        token: Hashable,
        memo: dict[str, Any],
    ) -> int | None:
        """Never known: ISIZE belongs to the member that failed."""
        return None

    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        """Every member carries a CRC-32."""
        return self.every_unit_checked, self.sizes_stored

    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        """Every member stores its size (ISIZE), which zlib checked in each member
        that passed."""
        return True

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
        stamp: Callable[[ArchiveyError], None] | None = None,
    ) -> BinaryIO:
        from archivey.internal.streams.codecs import Codec
        from archivey.internal.streams.codecs.registry import stream_codec

        codec = stream_codec(Codec.GZIP)

        def engine() -> BinaryIO:
            raw = SlicingStream(source, segment.compressed_start)
            return DecompressorStream(
                io.BufferedReader(raw, buffer_size=READ_BUFFER),
                make_decoder=lambda point, _inner: GzipDecoder(
                    index=config.records_restart_points,
                    collector=config.collector,
                    start=point,
                    natives=config.natives,
                ),
                collector=config.collector,
                codec_name=codec.stream_name,
                report_trailing_data=config.report_trailing_data,
                owns_inner=True,
                # A walk of the sizes BGZF and mgzip members store would trust those
                # of the members after further damage.
                file_index=False,
                source_origin=config.source_origin + segment.compressed_start,
            )

        return segment_stream(
            engine, codec, config, repeat_verdict=repeat_verdict, stamp=stamp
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
    if len(head) < _FIXED_HEADER:
        return None
    xlen = int.from_bytes(head[10:12], "little")
    need = _FIXED_HEADER + xlen
    for most in (len(head), _MGZIP_HEADER_MOST + need):
        if most > len(head):
            head += read_at(start + len(head), most - len(head))
        extra = head[_FIXED_HEADER:need]
        if len(extra) < xlen:
            continue
        size = _block_size(head[:_FIXED_HEADER], extra)
        if size is not None:
            return size
        deflate = _subfield(head[:_FIXED_HEADER], extra, b"MZ", 4)
        if deflate is None:
            return None
        end = _header_end(head, xlen)
        if end is not None:
            return end + deflate + _TRAILER
    return None


GZIP_SEGMENTS: SegmentCodec = _GzipSegments()
