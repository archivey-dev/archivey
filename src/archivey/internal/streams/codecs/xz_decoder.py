"""Seekable XZ decoder for :class:`~.decompressor_stream.DecompressorStream`.

Opened via :class:`~.codecs.XzCodec` / ``open_codec_stream(Codec.XZ, …)``. Backward
index scan + streaming state machine over stdlib ``lzma``.

XZ binary format (summary):
  A file is a sequence of one or more XZ streams, optionally separated by 4-byte-aligned
  null padding.

  Per stream:
    Header  (12 bytes): magic(6) + stream flags(2) + CRC32(4)
    Blocks  (variable): one or more LZMA2 blocks
    Index   (variable): MBI-encoded list of (unpadded_size, uncompressed_size) per block;
                        preceded by a 0x00 indicator byte; padded to a 4-byte boundary;
                        followed by CRC32(4)
    Footer  (12 bytes): CRC32(4) + backward_size(4) + stream flags(2) + magic(2)

  backward_size encodes the index size: actual_bytes = (value + 1) * 4.

XZ spec: https://tukaani.org/xz/xz-file-format.txt
"""

from __future__ import annotations

import functools
import hashlib
import io
import itertools
import lzma
import os
import struct
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, BinaryIO

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.format_policy import excluded_method_refusal
from archivey.internal.config import (
    DecoderLimits,
    check_decoder_memory,
    probe_dictionary_origin,
    probe_lzma_dictionary,
)
from archivey.internal.diagnostic_contexts import DigestContext, SeekIndexContext
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    resolve_collector,
)
from archivey.internal.logs import streams as logger
from archivey.internal.overrides import override
from archivey.internal.streams.child_process import mark_no_verdict
from archivey.internal.streams.codecs.declared_memory import noting
from archivey.internal.streams.codecs.isolated import IN_PROCESS, Natives
from archivey.internal.streams.decompressor_stream import (
    TRAILING_DATA_CANDIDATES,
    TRAILING_DATA_SEARCH,
    BaseDecoder,
    DecodeOut,
    DecompressorStream,
    FrameChecks,
    PrebuiltIndex,
    SeekPoint,
    SpacedCollector,
    build_index_backwards,
    damaged_stream_error,
    emit_index_thinned,
    near_stream_magic,
    release_decoder,
    truncated_message,
)
from archivey.terminal import quoted
from archivey.types import CompressionAlgorithm

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.resource_usage import ResourceUsageRecorder
    from archivey.internal.streams.codecs.xz_ahead import XzBlockFinder

_XZ_STREAM_MAGIC = b"\xfd7zXZ\x00"
_XZ_FOOTER_MAGIC = b"YZ"
STREAM_HEADER_SIZE = 12
_STREAM_FOOTER_SIZE = 12


def _round_up_4(n: int) -> int:
    return (n + 3) & ~3


def _decode_mbi(data: Iterator[int], what: str) -> tuple[int, int]:
    """Decode a multi-byte integer from ``data``; return ``(value, bytes_consumed)``.
    ``what`` names the structure it is read from, for an error (``"index"``)."""
    value = 0
    shift = 0
    for i in range(9):  # XZ spec: max 9 bytes per MBI
        byte = next(data, None)
        if byte is None:
            raise CorruptionError(f"XZ {what} MBI truncated")
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            if byte == 0 and i > 0:
                # XZ spec §1.2 requires the shortest encoding; liblzma rejects a
                # trailing 0x00 byte, so this does too.
                raise CorruptionError(f"XZ {what} MBI is not minimally encoded")
            return value, i + 1
        shift += 7
    raise CorruptionError(f"XZ {what} MBI exceeds 9 bytes")


@dataclass(slots=True)
class _XzBlockBounds:
    """One block's place in the file, and what resuming from it needs.

    The ``stream_*`` fields come from the stream's footer and index, not from the other
    blocks: ``_XzBlockResume`` decodes from this block to where the stream's blocks end,
    so a seek table can keep any subset of a stream's blocks.
    """

    compressed_start: int
    decompressed_start: int
    unpadded_size: int
    uncompressed_size: int
    check: int
    # Where the stream's last block ends and its index starts.
    blocks_end: int
    stream_decompressed_end: int
    # Just past the stream footer, where the next stream (or padding) begins.
    stream_compressed_end: int

    @property
    def decompressed_end(self) -> int:
        return self.decompressed_start + self.uncompressed_size


def _parse_xz_header(data: bytes) -> int:
    if len(data) < STREAM_HEADER_SIZE:
        raise CorruptionError(f"XZ stream header too short: {len(data)} bytes")
    if data[:6] != _XZ_STREAM_MAGIC:
        raise CorruptionError(
            "XZ stream header magic not found "
            f"(got {quoted(data[:6].decode('ascii', 'surrogateescape'))})"
        )
    stream_flags = data[6:8]
    stored_crc = struct.unpack_from("<I", data, 8)[0]
    computed_crc = zlib.crc32(stream_flags) & 0xFFFFFFFF
    if stored_crc != computed_crc:
        raise CorruptionError(
            f"XZ stream header CRC32 mismatch: stored {stored_crc:#010x}, "
            f"computed {computed_crc:#010x}"
        )
    if stream_flags[0] != 0:
        raise CorruptionError(
            f"XZ stream flags reserved byte is non-zero: {stream_flags[0]:#04x}"
        )
    return stream_flags[1] & 0x0F


class _ReservedFooterFlagsError(CorruptionError):
    """A stream footer whose magic and CRC hold sets flag bits the format reserves.
    liblzma has another error for this than for damage."""


def _parse_xz_footer(data: bytes) -> tuple[int, int]:
    if len(data) < _STREAM_FOOTER_SIZE:
        raise CorruptionError(f"XZ stream footer too short: {len(data)} bytes")
    if data[10:12] != _XZ_FOOTER_MAGIC:
        raise CorruptionError(
            "XZ stream footer magic 'YZ' not found "
            f"(got {quoted(data[10:12].decode('ascii', 'surrogateescape'))})"
        )
    stored_crc = struct.unpack_from("<I", data, 0)[0]
    backward_size_raw = struct.unpack_from("<I", data, 4)[0]
    stream_flags = data[8:10]
    computed_crc = zlib.crc32(data[4:10]) & 0xFFFFFFFF
    if stored_crc != computed_crc:
        raise CorruptionError(
            f"XZ stream footer CRC32 mismatch: stored {stored_crc:#010x}, "
            f"computed {computed_crc:#010x}"
        )
    if stream_flags[0] or stream_flags[1] & 0xF0:
        raise _ReservedFooterFlagsError(
            f"XZ stream footer sets reserved flag bits: {stream_flags.hex()}"
        )
    check = stream_flags[1]
    backward_size_bytes = (backward_size_raw + 1) * 4
    return check, backward_size_bytes


def _iter_xz_index(data: bytes) -> Iterator[tuple[int, int]]:
    """:func:`_walk_xz_index` over an index held in memory."""
    return _walk_xz_index(iter(data), len(data))


def _walk_xz_index(data: Iterator[int], length: int) -> Iterator[tuple[int, int]]:
    """Yield one stream's ``(unpadded_size, uncompressed_size)`` records, validating.

    ``data`` gives the index bytes (without its CRC32) one at a time and ``length`` is
    how many there are, so the backward scan can feed an index from the file in bounded
    chunks (:class:`_XzIndexSource`) instead of holding it whole. A ``data`` that ends
    early is a truncated index. A record can be as small as two bytes, so callers that
    may meet millions walk the records rather than store them. The length and padding
    checks run after the last record, so a caller must exhaust the iterator for the
    index to count as valid.
    """
    indicator = next(data, None)
    if indicator != 0x00:
        raise CorruptionError(
            f"XZ index indicator byte expected 0x00, got {indicator:#04x}"
            if indicator is not None
            else "XZ index is empty"
        )
    offset = 1
    num_records, consumed = _decode_mbi(data, "index")
    offset += consumed
    for _ in range(num_records):
        unpadded_size, consumed = _decode_mbi(data, "index")
        offset += consumed
        uncompressed_size, consumed = _decode_mbi(data, "index")
        offset += consumed
        if unpadded_size == 0:
            raise CorruptionError("XZ index: unpadded_size must be > 0")
        yield unpadded_size, uncompressed_size
    # The footer's backward size fixes the index length, so the records plus padding
    # must fill it exactly: fewer records than the index carries, or padding cut short,
    # is a malformed index (liblzma, which does the decoding, rejects both).
    padded_len = _round_up_4(offset)
    if padded_len != length:
        raise CorruptionError(
            f"XZ index length mismatch: records end at {padded_len}, "
            f"index is {length} bytes"
        )
    for i in range(offset, padded_len):
        byte = next(data, None)
        if byte is None:
            raise CorruptionError("XZ index truncated")
        if byte != 0:
            raise CorruptionError(f"XZ index padding byte {i} is non-zero: {byte:#04x}")


# The backward scan reads a stream's index from the file at most this many bytes at a
# time. Only the 12-byte footer must be valid for its backward size to be believed, so
# an index declared larger than this is never read whole: a footer can claim an index
# as large as the file. A real index takes a few bytes per block, so below about
# 200 000 blocks it is one read.
_INDEX_READ_CHUNK = 1 << 20


def _index_chunks(stream: BinaryIO, start: int, length: int) -> Iterator[bytes]:
    """Yield ``length`` bytes of ``stream`` from ``start``, at most a chunk at a time.

    The stream is moved before each read, so another walk may use it in between.
    """
    end = start + length
    while start < end:
        stream.seek(start)
        chunk = stream.read(min(_INDEX_READ_CHUNK, end - start))
        if not chunk:
            raise CorruptionError("XZ index truncated")
        start += len(chunk)
        yield chunk


class _XzIndexSource:
    """One stream's index (without its CRC32) in the file, checked and walked.

    An index declared at most :data:`_INDEX_READ_CHUNK` bytes long is read once and
    kept; a larger one is re-read from the file, a chunk at a time, by every pass. The
    choice keys on the declared length, never on how much a read returned.
    """

    def __init__(self, stream: BinaryIO, start: int, size_with_crc: int) -> None:
        self._stream = stream
        self._start = start
        self.length = size_with_crc - 4
        self._held: bytes | None = None
        self._held_crc = b""
        if self.length <= _INDEX_READ_CHUNK:
            stream.seek(start)
            data = stream.read(size_with_crc)
            if len(data) < size_with_crc:
                raise CorruptionError("XZ index truncated")
            self._held = data[: self.length]
            self._held_crc = data[self.length :]

    def _chunks(self) -> Iterator[bytes]:
        if self._held is not None:
            return iter((self._held,))
        return _index_chunks(self._stream, self._start, self.length)

    def check_crc(self) -> None:
        """Raise :class:`CorruptionError` unless the index matches its CRC32."""
        computed = 0
        for chunk in self._chunks():
            computed = zlib.crc32(chunk, computed)
        if self._held is not None:
            stored_bytes = self._held_crc
        else:
            self._stream.seek(self._start + self.length)
            stored_bytes = self._stream.read(4)
            if len(stored_bytes) < 4:
                raise CorruptionError("XZ index truncated")
        stored = struct.unpack("<I", stored_bytes)[0]
        if stored != computed:
            raise CorruptionError(
                f"XZ index CRC32 mismatch: stored {stored:#010x}, "
                f"computed {computed:#010x}"
            )

    def records(self) -> Iterator[tuple[int, int]]:
        """:func:`_walk_xz_index` over the index; each call walks it from the start."""
        if self._held is not None:
            return _walk_xz_index(iter(self._held), self.length)
        return _walk_xz_index(
            itertools.chain.from_iterable(self._chunks()), self.length
        )


def _stream_padding_length(data: bytes | bytearray, offset: int = 0) -> int:
    """How many bytes of stream padding (4-byte groups of zeros) start at ``offset``.

    The forward decoder (``_XzState``) and :func:`_data_end` both use it, so they agree
    on where the next stream header starts. No padding, the common case, costs one byte
    compare; a run of zeros is measured with ``lstrip`` over slices of at most
    :data:`_PADDING_SCAN_CHUNK`, so the cost follows the run, not the buffer.
    """
    if data[offset : offset + 1] != b"\x00":
        return 0
    run = 0
    pos = offset
    while pos < len(data):
        piece = data[pos : pos + _PADDING_SCAN_CHUNK]
        rest = len(piece.lstrip(b"\x00"))
        run += len(piece) - rest
        if rest:
            break
        pos += len(piece)
    return run - run % 4


# Stream padding is scanned backwards this many bytes per read, and measured forwards
# this many bytes per slice; a multiple of 4.
_PADDING_SCAN_CHUNK = 64 * 1024


def _skip_stream_padding_backwards(
    stream: BinaryIO, compressed_end: int, stop_at: int
) -> int:
    """Return the end of the stream before any zero padding that ends at ``compressed_end``.

    Stream padding (XZ spec §2.2) is 4-byte groups of zeros, aligned to the end being
    walked back from, and unbounded on a well-formed file. Most streams carry none, so
    the first read is one group; each all-zero read grows the next sixteenfold, up to
    :data:`_PADDING_SCAN_CHUNK`. No padding costs 4 bytes, and megabytes of it cost a
    few dozen reads rather than one ``seek`` + ``read(4)`` per group. The result is the
    offset just past the last group holding a non-zero byte, or a value ``<= stop_at``
    when every group down to ``stop_at`` is zero. As with a group-at-a-time walk, the
    lowest group may reach up to 3 bytes below ``stop_at``, and a group that would start
    before offset 0 is an error.
    """
    chunk_limit = 4
    while compressed_end > stop_at:
        groups = -(-(compressed_end - stop_at) // 4)
        groups = min(groups, chunk_limit // 4, compressed_end // 4)
        if groups == 0:
            raise CorruptionError("XZ data too small to contain a valid stream")
        start = compressed_end - 4 * groups
        stream.seek(start)
        chunk = stream.read(4 * groups)
        if len(chunk) < 4 * groups:
            raise CorruptionError("XZ data truncated during backward scan")
        nonzero_end = len(chunk.rstrip(b"\x00"))
        if nonzero_end:
            return start + _round_up_4(nonzero_end)
        compressed_end = start
        chunk_limit = min(chunk_limit * 16, _PADDING_SCAN_CHUNK)
    return compressed_end


def _ends_with_footer(stream: BinaryIO, end: int, stop_at: int) -> bool:
    """Whether a valid stream footer ends at ``end``, after any stream padding."""
    try:
        end = _skip_stream_padding_backwards(stream, end, stop_at)
        if end - stop_at < _STREAM_FOOTER_SIZE:
            return False
        stream.seek(end - _STREAM_FOOTER_SIZE)
        _parse_xz_footer(stream.read(_STREAM_FOOTER_SIZE))
    except CorruptionError:
        return False
    return True


def _data_end(stream: BinaryIO, file_size: int, stop_at: int, origin: int = 0) -> int:
    """Where the xz data ends: ``file_size``, or the last footer before trailing data.

    ``origin`` is where ``stream`` starts in the file, added to the offsets errors name.

    A file with something appended does not end with a footer. The footer's magic,
    its CRC-32 and the 4-byte alignment every stream keeps (XZ spec §2.1) find the last
    one in the final :data:`TRAILING_DATA_SEARCH` bytes, trying at most
    :data:`TRAILING_DATA_CANDIDATES` occurrences of the magic; the walk then checks
    every index and header as usual. The forward decoder reports the appended bytes
    when a read reaches them.

    A footer followed (after any stream padding) by a stream header's magic is not the
    last one: the forward decoder starts a stream there, so the later stream's own
    footer is damaged. That is corruption, not appended data, and is raised so the
    last stream is never dropped from the size and the seek range. A header magic
    damaged in a few places (:func:`near_stream_magic`) is corruption too, as the
    forward decoder finds it.
    """
    if _ends_with_footer(stream, file_size, stop_at):
        return file_size
    start = max(stop_at, file_size - TRAILING_DATA_SEARCH)
    stream.seek(start)
    window = stream.read(file_size - start)
    at = len(window)
    for _ in range(TRAILING_DATA_CANDIDATES):
        at = window.rfind(_XZ_FOOTER_MAGIC, 0, at + 1)
        if at < 0:
            break
        end = start + at + len(_XZ_FOOTER_MAGIC)
        if end % 4 == 0 and at + 2 >= _STREAM_FOOTER_SIZE:
            try:
                _parse_xz_footer(window[at + 2 - _STREAM_FOOTER_SIZE : at + 2])
            except CorruptionError:
                pass
            else:
                after = at + 2
                # Same padding rule as _XzState._process (_NEED_HEADER); the two
                # must agree on where the next header starts.
                after += _stream_padding_length(window, after)
                header = window[after : after + 6]
                if header == _XZ_STREAM_MAGIC:
                    raise CorruptionError(
                        f"XZ stream starting at offset {origin + start + after} has "
                        "no valid "
                        "footer at the end of the file"
                    )
                if near_stream_magic(header, _XZ_STREAM_MAGIC):
                    raise damaged_stream_error(origin + start + after)
                return end
        at -= 1
        if at < 0:
            break
    raise CorruptionError(
        "XZ stream footer not found at the end of the file or in the "
        f"{len(window)} bytes before it (at most {TRAILING_DATA_CANDIDATES} "
        "candidates tried)"
    )


class _MoreStreams(Exception):
    """The walk met a stream before the ones it was allowed to read."""


def last_stream_is_the_whole_file(stream: BinaryIO, file_size: int) -> bool:
    """Whether the last xz stream starts at offset 0, read from its footer and index.

    Reads the last stream's footer and index only (and its header when it starts at
    offset 0), and stops before any earlier stream: on a remote source a
    multi-stream file then costs no more requests than a single-stream one
    (fsspec-integration design D1).
    """
    try:
        _read_xz_index_backwards(stream, file_size, last_stream_only=True)
    except _MoreStreams:
        return False
    return True


def _read_xz_index_backwards(
    stream: BinaryIO,
    file_size: int,
    stop_at: int = 0,
    start_decompressed_offset: int = 0,
    on_thinned: Callable[[], None] | None = None,
    last_stream_only: bool = False,
    origin: int = 0,
) -> list[_XzBlockBounds]:
    """Walk XZ streams from EOF toward ``stop_at``, building a block index.

    Reads only footers and indices — no decompression. Returns blocks in forward order
    with absolute compressed/decompressed offsets.

    Past the seek-table cap the blocks kept are thinned by decompressed distance
    (:class:`SpacedCollector`) and ``on_thinned`` is called; any subset of blocks
    resumes correctly (``_XzBlockResume``). Within a stream the records are walked
    forward and thinned there first, so a stream declaring millions of blocks is never
    held whole. The last block is always kept, so the total stays exact.

    With ``last_stream_only``, the walk raises ``_MoreStreams`` when the last stream
    does not start at ``stop_at``, before reading that stream's header.

    ``origin`` is where ``stream`` starts in the file, added to the offsets errors name
    (``StreamConfig.source_origin``).
    """
    # Keyed on decompressed distance from the block's start to the end of the scan,
    # which only grows as the walk goes back.
    kept: SpacedCollector[tuple[int, _XzBlockBounds]] = SpacedCollector(lambda e: e[0])
    thinned = False
    total = 0
    compressed_end = _data_end(stream, file_size, stop_at, origin)

    while compressed_end > stop_at:
        stream_start = compressed_end
        compressed_end = _skip_stream_padding_backwards(stream, compressed_end, stop_at)

        if compressed_end <= stop_at:
            if stop_at == 0 and compressed_end < stream_start:
                # Same rule as _XzState._process (_NEED_HEADER): padding follows a
                # stream, and the data's first bytes follow none.
                raise CorruptionError(
                    f"XZ data starts with {stream_start - max(compressed_end, 0)} "
                    f"bytes of stream padding at offset {origin}"
                )
            break

        if compressed_end < _STREAM_FOOTER_SIZE:
            raise CorruptionError(
                f"Not enough bytes for XZ footer at offset {origin + compressed_end}"
            )
        stream.seek(compressed_end - _STREAM_FOOTER_SIZE)
        footer_data = stream.read(_STREAM_FOOTER_SIZE)
        if len(footer_data) < _STREAM_FOOTER_SIZE:
            raise CorruptionError("XZ footer truncated")
        check, index_size_bytes = _parse_xz_footer(footer_data)

        index_end = compressed_end - _STREAM_FOOTER_SIZE
        index_with_crc_start = index_end - index_size_bytes
        if index_with_crc_start < 0:
            raise CorruptionError("XZ index extends before start of file")

        index = _XzIndexSource(stream, index_with_crc_start, index_size_bytes)
        index.check_crc()

        blocks_compressed_total = 0
        stream_size = 0
        for unpadded_size, uncompressed_size in index.records():
            blocks_compressed_total += _round_up_4(unpadded_size)
            stream_size += uncompressed_size
        stream_header_start = (
            index_with_crc_start - blocks_compressed_total - STREAM_HEADER_SIZE
        )
        if stream_header_start < 0:
            raise CorruptionError("XZ stream header start computes to negative offset")

        if last_stream_only and stream_header_start > stop_at:
            # Before the header read: on a remote source the header of a large last
            # stream is far from both the head and the tail windows.
            raise _MoreStreams
        stream.seek(stream_header_start)
        header_data = stream.read(STREAM_HEADER_SIZE)
        if len(header_data) < STREAM_HEADER_SIZE:
            raise CorruptionError("XZ stream header truncated")
        header_check = _parse_xz_header(header_data)
        if header_check != check:
            raise CorruptionError(
                f"XZ stream header check {header_check} != footer check {check}"
            )

        # Blocks in forward order, offsets relative to the stream for now. Thinned on
        # their own (keyed on the in-stream offset) and the stream's last block always
        # added back, so the collector below sees them last first.
        in_stream: SpacedCollector[_XzBlockBounds] = SpacedCollector(
            lambda b: b.decompressed_start
        )
        block_compressed_start = stream_header_start + STREAM_HEADER_SIZE
        block_decompressed_start = 0
        last: _XzBlockBounds | None = None
        for unpadded_size, uncompressed_size in index.records():
            last = _XzBlockBounds(
                compressed_start=block_compressed_start,
                decompressed_start=block_decompressed_start,
                unpadded_size=unpadded_size,
                uncompressed_size=uncompressed_size,
                check=check,
                blocks_end=index_with_crc_start,
                stream_decompressed_end=stream_size,
                stream_compressed_end=compressed_end,
            )
            in_stream.add(last)
            block_compressed_start += _round_up_4(unpadded_size)
            block_decompressed_start += uncompressed_size
        blocks = in_stream.items
        if last is not None and blocks[-1] is not last:
            blocks.append(last)
        thinned = thinned or in_stream.thinned
        # Relative offsets become distances from the end of the scan.
        for block in reversed(blocks):
            kept.add((total + stream_size - block.decompressed_start, block))
        total += stream_size
        compressed_end = stream_header_start

    thinned = thinned or kept.thinned
    if thinned and on_thinned is not None:
        on_thinned()
    end = start_decompressed_offset + total
    result: list[_XzBlockBounds] = []
    for dist, block in reversed(kept.items):
        start = end - dist
        # stream_decompressed_end still holds the stream's size.
        block.stream_decompressed_end += start - block.decompressed_start
        block.decompressed_start = start
        result.append(block)
    return result


# liblzma's ``memlimit`` counts a decoder's whole working set: the dictionary the
# header declares plus the decoder's own overhead. The overhead depends on the liblzma
# build: measured at 65 592 bytes for a lone LZMA2 filter and 65 408 for an LZMA Alone
# decoder on Ubuntu's liblzma 5.4.5, and at 66 200 and 66 016 on the liblzma in the
# python-build-standalone CPython 3.14; the longest chain xz allows (four filters)
# measured 67 992 on 5.4.5. The allowance, about twice that, keeps a dictionary exactly
# at ``max_decoder_memory`` readable, as it is on the raw LZMA and lzip paths, which
# compare the declared dictionary itself. It is kept small because it is also slack:
# the allowance minus the overhead, about 64 KiB on the builds measured. A cap set that
# much or less below a size an xz or .lzma header declares admits that size there.
_LIBLZMA_OVERHEAD_ALLOWANCE = 128 * 1024
_LIBLZMA_MEMLIMIT_MAX = 2**64 - 1


def new_capped_decompressor(
    limits: DecoderLimits,
    format: int = lzma.FORMAT_XZ,
    natives: Natives = IN_PROCESS,
) -> Decompressor:
    """A liblzma decompressor that refuses a dictionary over ``max_decoder_memory``.

    xz and LZMA Alone (``format``) let liblzma read the dictionary size: an xz block
    header declares its own, and ``_XzState`` hands liblzma whole streams without
    walking their blocks; a ``.lzma`` header declares one per stream. liblzma
    compares ``memlimit`` against the declared dictionary after decoding the header
    and before allocating anything for it, which is the same guarantee
    :func:`~archivey.internal.config.check_decoder_memory` gives the other paths. The
    refusal comes from ``decompress``, so on read, not on open.
    """
    cap = limits.max_decoder_memory
    # liblzma's memlimit is a uint64. A cap whose allowance-padded value does not fit
    # refuses nothing liblzma could be asked for, so it is left off, as for no cap.
    if cap is None or cap + _LIBLZMA_OVERHEAD_ALLOWANCE > _LIBLZMA_MEMLIMIT_MAX:
        return natives.lzma_decompressor(format=format)
    return natives.lzma_decompressor(
        format=format, memlimit=cap + _LIBLZMA_OVERHEAD_ALLOWANCE
    )


# A binding with no message for ``LZMA_MEMLIMIT_ERROR`` words it by its code, 6 (PyPy:
# "Unrecognised error from liblzma: 6"); CPython's message starts "Memory usage limit".
_NUMERIC_MEMLIMIT_SUFFIX = "error from liblzma: 6"


def lzma_error_to_archivey(
    exc: lzma.LZMAError, context: str, limits: DecoderLimits | None = None
) -> ArchiveyError:
    """Map a liblzma error to archivey's by its cause.

    CPython raises every liblzma failure as the one ``LZMAError`` type and tells them
    apart only by message text, the same on 3.10 to 3.14, so the text is what there
    is to match on. An options error names a filter or filter property this liblzma
    cannot decode (a block header with a valid CRC naming an unknown filter gets
    here). liblzma gives the same message for corrupt filter properties, but the
    callers that decode properties themselves (the ZIP and 7z readers) classify that
    as corruption before it can arrive here. An unsupported check names an integrity
    check it does not implement, and a memlimit error is a configured cap refusing a
    declared dictionary. None of those is damage. Anything else (corrupt data, a
    header that is not LZMA, an unrecognized code) stays :class:`CorruptionError`.
    ``LZMA_MEM_ERROR`` never gets here: CPython raises it as ``MemoryError``. PyPy's
    ``lzma`` has no message for ``LZMA_MEMLIMIT_ERROR`` and words it by its code
    (:data:`_NUMERIC_MEMLIMIT_SUFFIX`).

    ``limits`` are the limits the decompressor was built with
    (:func:`new_capped_decompressor`). Only a decompressor built with a ``memlimit``
    raises "Memory usage limit exceeded", and that memlimit is ``max_decoder_memory``
    plus the overhead allowance, so the message names the cap when ``limits`` has one.
    """
    text = str(exc)
    if text.startswith(
        ("Invalid or unsupported options", "Unsupported integrity check")
    ):
        return UnsupportedFeatureError(f"{context}: {exc} (liblzma cannot decode this)")
    if text.startswith("Memory usage limit") or text.endswith(_NUMERIC_MEMLIMIT_SUFFIX):
        cap = limits.max_decoder_memory if limits is not None else None
        if cap is not None:
            return ResourceLimitError(
                f"Decoder limit reached: max_decoder_memory={cap} ({context}: the "
                f"stream's declared dictionary needs more than that; liblzma refused "
                f"it before allocating). The archive chose this number; raise "
                f"DecoderLimits.max_decoder_memory if the archive is trusted."
            )
        return ResourceLimitError(
            f"{context}: {exc}. The archive declared a dictionary larger than the "
            f"decoder memory cap; raise DecoderLimits.max_decoder_memory if the "
            f"archive is trusted."
        )
    return CorruptionError(f"{context}: {exc}")


class XzStreamDecompressor:
    """One xz stream for a codec that wraps xz (pbzx's chunks), as
    :meth:`archivey.formats.CodecCall.core_decompressor` gives it: liblzma under
    ``max_decoder_memory`` (:func:`new_capped_decompressor`), noting the dictionary
    the first block declares, with liblzma's errors raised as archivey's own.
    ``filters_off`` is as for :class:`_XzState`: a block that runs one of them is
    refused once the blocks before it are out. ``on_check`` is given the check ID of the
    stream's header before any of its data is decoded, and may raise.

    Its decoder child goes back when the stream ends, as plain xz gives back each
    stream's (``release_decoder`` at a stream's end): a codec that drops this object
    then holds no child until the collector frees it, which PyPy does only at a later
    collection. :meth:`close` gives it back before that; the call's lease runs it when
    the member stream closes. ``__slots__`` hides the child from
    ``release_decoder_children``, so those two are the only ways back."""

    __slots__ = (
        "__weakref__",
        "_ended",
        "_filters_off",
        "_guard",
        "_head",
        "_inner",
        "_limits",
        "_on_check",
        "_stopped",
        "_unused",
    )

    def __init__(
        self,
        limits: DecoderLimits,
        natives: Natives,
        usage: ResourceUsageRecorder | None,
        filters_off: frozenset[int] = frozenset(),
        on_check: Callable[[int], None] | None = None,
    ) -> None:
        self._limits = limits
        self._filters_off = filters_off
        self._on_check = on_check
        # The stream header as it arrives; ``None`` once it was read.
        self._head: bytearray | None = bytearray()
        self._guard: _XzFilterGuard | None = None
        # What the guard stopped the stream on, raised once ``_inner`` has given what
        # comes before it.
        self._stopped: ArchiveyError | None = None
        # ``None`` once the decoder went back: at the stream's end (``_ended``), or
        # at ``close()``.
        self._inner: Decompressor | None = noting(
            new_capped_decompressor(limits, natives=natives),
            usage,
            header_size=STREAM_HEADER_SIZE + BLOCK_HEADER_MAX,
            declared=_stream_dictionary,
            what="an xz stream's LZMA2 dictionary",
        )
        self._ended = False
        self._unused = b""

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        inner = self._inner
        if inner is None:
            if not self._ended:
                raise ValueError("decompress() on a closed xz stream decoder")
            # As liblzma's decoder: any call after the end raises, empty input too.
            raise EOFError("Already at end of stream")
        if self._stopped is not None:
            data = b""
        elif data and (self._head is not None or self._guard is not None):
            data = self._checked(data)
        try:
            out = inner.decompress(data, max_length)
        except lzma.LZMAError as exc:
            raise lzma_error_to_archivey(
                exc, "Error reading xz stream", self._limits
            ) from exc
        if self._stopped is not None and not out and inner.needs_input:
            raise self._stopped
        if inner.eof:
            self._ended = True
            self._unused = inner.unused_data
            self._inner = None
            release_decoder(inner)
        return out

    def _checked(self, data: bytes) -> bytes:
        """``data``, up to a block the policy refuses; reads the stream header."""
        after = 0  # of ``data``, the bytes of the stream header
        head = self._head
        if head is not None:
            after = min(STREAM_HEADER_SIZE - len(head), len(data))
            head += data[:after]
            if len(head) < STREAM_HEADER_SIZE:
                return data
            self._head = None
            try:
                check = _parse_xz_header(bytes(head))
            except CorruptionError:
                return data  # liblzma refuses it too, with its own error
            if self._filters_off:
                self._guard = _XzFilterGuard(
                    self._filters_off, check, pos=STREAM_HEADER_SIZE
                )
            if self._on_check is not None:
                self._on_check(check)
        guard = self._guard
        if guard is None:
            return data
        allowed = guard.feed(data[after:])
        if guard.error is not None:
            self._stopped = guard.error
            return data[: after + allowed]
        return data

    @property
    def eof(self) -> bool:
        return self._ended

    @property
    def unused_data(self) -> bytes:
        inner = self._inner
        return self._unused if inner is None else inner.unused_data

    @property
    def needs_input(self) -> bool:
        inner = self._inner
        if inner is None or self._stopped is not None:
            return False  # a stopped stream has output or its error to give
        return inner.needs_input

    def close(self) -> None:
        inner, self._inner = self._inner, None
        if inner is not None:
            release_decoder(inner)


def _stream_dictionary(head: bytes) -> int | None:
    """The LZMA2 dictionary the first block header of the xz stream ``head`` starts
    declares, or ``None`` when ``head`` does not hold that header whole yet, or it
    declares none."""
    return first_block_dictionary(head[STREAM_HEADER_SIZE:])[1]


def report_unverifiable_check(
    check: int, reported: set[int], collector: DiagnosticCollector | None
) -> None:
    """Emit ``DIGEST_UNVERIFIABLE`` for a stream whose check liblzma cannot compute.

    liblzma decodes such a stream without verifying it, and CPython never asks for
    ``LZMA_TELL_UNSUPPORTED_CHECK``, so nothing else would say so. Check 0 (none) is
    supported: the stream offers no check to run. ``reported`` holds the check IDs
    already reported for this file, so a seek that decodes a stream again, or a second
    stream with the same check, does not report it twice.
    """
    if lzma.is_check_supported(check) or check in reported:
        return
    reported.add(check)
    resolve_collector(collector).emit(
        code=DiagnosticCode.DIGEST_UNVERIFIABLE,
        message=(
            f"XZ stream declares integrity check ID {check}, which liblzma cannot "
            "compute; its data is decoded without that check."
        ),
        context=DigestContext(
            algorithm=f"xz check {check}",
            reason="unknown_algorithm_or_backend",
        ),
        logger=logger,
    )


# A walk kept only for block checks gives up once its stream averages fewer compressed
# bytes than this per LZMA2 chunk, past ``_CHECK_WALK_SLACK`` chunks (``_chunk``).
# liblzma writes chunks of up to 64 KiB compressed, and only a block's last chunk is
# short.
_CHECK_WALK_BYTES_PER_CHUNK = 4096
_CHECK_WALK_SLACK = 64


def _runs_check(check: int) -> bool:
    """Whether liblzma runs a stream's check: not ``CHECK_NONE``, and one it implements
    (an unknown ID is decoded without it, ``report_unverifiable_check``)."""
    return check != lzma.CHECK_NONE and lzma.is_check_supported(check)


def _note_check(check: int, frame_checks: FrameChecks) -> None:
    """Note whether a stream's check is one liblzma runs."""
    frame_checks.note(_runs_check(check))


def _encode_mbi(value: int) -> bytes:
    """``value`` as an xz multibyte integer (xz spec §1.2)."""
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


@dataclass(slots=True, frozen=True)
class _WalkedBlock:
    """One block a forward decode passed, with offsets relative to its stream: the
    compressed one from the stream header's first byte, the decompressed one from the
    stream's first output byte."""

    compressed_start: int
    decompressed_start: int
    unpadded_size: int
    uncompressed_size: int


@dataclass(slots=True, frozen=True)
class _WalkedStream:
    """What :class:`_XzBlockWalker` found in one stream that liblzma decoded whole.

    ``padding`` is the stream padding before the stream's header, which the stream's
    compressed size (and so ``XzDecoder``'s cursor) counts in.
    """

    padding: int
    blocks: list[_WalkedBlock]
    # Stream-relative, like the blocks: where the last block ends and the index starts.
    blocks_end: int
    check: int
    # More blocks than the seek-table cap: ``blocks`` is a spaced subset.
    thinned: bool = False


class _XzBlockWalker:
    """Finds the blocks of one xz stream in the bytes fed to liblzma, without decoding.

    A block is its header (its size is in its first byte), LZMA2 data, padding to four
    bytes, and its check. LZMA2 data is a run of chunks whose headers give their sizes
    (xz spec §5.3.1 and the LZMA2 chunk format), up to a 0x00 end marker. So a forward
    read finds every block's start and decompressed size from a few header bytes per
    chunk, and xz block points need neither the file's index nor a seek.

    The walk is only kept when liblzma decodes the stream to its end: it has then
    checked the stream's index against the blocks it decoded. The walk checks the same
    index against the blocks it found (a digest of their records, whose length and
    count it knows), so a point the walk makes is a block liblzma verified. Anything
    the walk does not expect makes it give up; liblzma reports the damage itself.
    """

    def __init__(self, check: int, *, pos: int = STREAM_HEADER_SIZE) -> None:
        """``pos`` is the offset of the first byte fed, counted so that a block
        starts at a multiple of four (from the stream header's first byte)."""
        self.check = check
        self._check_size = _check_size(check)
        self._pos = pos  # stream-relative offset of the next byte
        self._out = 0  # decompressed size of the blocks walked so far
        self._skip = 0  # bytes to pass over before the next field
        self._hashing = False  # whether skipped bytes go to the index digest
        self._buf = bytearray()
        self._need = 1
        self._step: Callable[[bytes], None] = self._block_start
        self._block_pos = 0
        self._block_out = 0
        self._chunk_control = 0
        self._count = 0
        self._expected_count = b""
        self._records = hashlib.sha256()
        self._records_len = 0
        self._index = hashlib.sha256()
        self.blocks: SpacedCollector[_WalkedBlock] = SpacedCollector(
            key=lambda b: b.decompressed_start
        )
        self.blocks_end = 0
        self.failed = False
        # The index was read and matches the blocks walked.
        self.done = False
        # Every block walked, as stream-relative ``(start, end)`` output ranges, until
        # :class:`_XzState` takes them (``_take_checked``); unlike ``blocks``, never
        # thinned.
        self.ended: list[tuple[int, int]] = []
        # LZMA2 chunk headers read, and whether the walk is kept only to tell which
        # output each block check covers, which gives up on tiny chunks (``_chunk``).
        self.chunks = 0
        self.checks_only = False
        # Whether ``ended`` is kept: only ``_XzState`` takes it (``_note_checked``).
        self.keep_ended = True
        # The walk stopped on purpose (tiny chunks), not on bytes it cannot follow.
        self.gave_up = False
        # Each block walked, as ``(start, end, decoded end, data end)``: where its
        # header starts, where its check ends, the decoded size up to its end, and
        # where its LZMA2 data ends (before its padding), until
        # the engine drops it (:func:`_prune_block_ends`). What
        # :func:`_failed_block` names the block that failed from. The entries are
        # contiguous: each starts where the one before ends. Blocks that decode to
        # nothing past ``_EMPTY_BLOCKS_KEPT`` in a row share one entry, whose data
        # end is ``_EMPTY_RUN``: their decoded offsets are all the same, so the
        # engine's prune keeps them, and one entry each would grow the list with
        # the block count.
        self.block_ends: deque[tuple[int, int, int, int]] = deque()
        self._empty_run = 0
        # Where the index starts, once the walk reaches it.
        self.index_at: int | None = None
        # Where the last block walked ends, its check included; ``pos`` before any.
        self.last_end = pos
        # The start of the block in which a walk kept for block checks stops: where
        # it gives up on tiny chunks (``_chunk``), whether or not this walk is one,
        # or where this walk met a chunk it cannot follow.
        # ``_BlockwiseDecompressor`` cuts its input at no block end past it.
        self.uncut_from: int | None = None

    @property
    def decompressed_size(self) -> int:
        return self._out

    @property
    def index_end(self) -> int:
        """Stream-relative: where the footer starts, once the walk is done."""
        return self._pos

    @property
    def index_padding(self) -> int:
        """The zero bytes between the index's records and its CRC32."""
        return -(1 + len(_encode_mbi(self._count)) + self._records_len) % 4

    def feed(self, data: bytes) -> None:
        if self.failed or self.done:
            return
        view = memoryview(data)
        i, n = 0, len(view)
        while i < n and not (self.failed or self.done):
            if self._skip:
                take = min(self._skip, n - i)
                if self._hashing:
                    self._index.update(view[i : i + take])
                self._skip -= take
                self._pos += take
                i += take
                continue
            take = min(self._need - len(self._buf), n - i)
            self._buf += view[i : i + take]
            self._pos += take
            i += take
            if len(self._buf) == self._need:
                field = bytes(self._buf)
                self._buf.clear()
                self._step(field)

    def _expect(self, need: int, step: Callable[[bytes], None], skip: int = 0) -> None:
        self._need = need
        self._step = step
        self._skip = skip

    def _block_start(self, field: bytes) -> None:
        if field[0] == 0:
            # The index indicator: the blocks end here. Its record count is the number
            # of blocks walked, and its records are as long as theirs.
            self.blocks_end = self._pos - 1
            self.index_at = self._pos - 1
            count = _encode_mbi(self._count)
            self._expect(len(count), self._index_count)
            self._expected_count = count
            return
        self._block_pos = self._pos - 1
        self._block_out = 0
        self._expect(1, self._chunk, skip=(field[0] + 1) * 4 - 1)

    def _chunk(self, field: bytes) -> None:
        self.chunks += 1
        if self.chunks > _CHECK_WALK_SLACK + self._pos // _CHECK_WALK_BYTES_PER_CHUNK:
            # Each chunk header is a Python step: a stream of chunks far smaller than
            # an encoder writes would make the walk cost far more than liblzma's
            # decode. A walk kept only for block checks gives up; its members wait for
            # the stream's end. A walk for block points goes on (threat model, "No
            # CPU or wall-clock bound"), and notes where the other kind stops.
            if self.uncut_from is None:
                self.uncut_from = self._block_pos
            if self.checks_only:
                self.failed = True
                self.gave_up = True
                return
        control = field[0]
        if control == 0:
            self._end_block()
        elif control in (1, 2):
            self._expect(2, self._uncompressed_chunk)
        elif control >= 0x80:
            self._chunk_control = control
            # A properties byte follows the sizes when the chunk resets the state and
            # sets new properties (0xC0 and up).
            self._expect(5 if control >= 0xC0 else 4, self._lzma_chunk)
        else:
            self.failed = True
            if self.uncut_from is None:
                self.uncut_from = self._block_pos

    def _uncompressed_chunk(self, field: bytes) -> None:
        size = int.from_bytes(field, "big") + 1
        self._block_out += size
        self._expect(1, self._chunk, skip=size)

    def _lzma_chunk(self, field: bytes) -> None:
        unpacked = ((self._chunk_control & 0x1F) << 16) + (
            int.from_bytes(field[0:2], "big") + 1
        )
        packed = int.from_bytes(field[2:4], "big") + 1
        self._block_out += unpacked
        self._expect(1, self._chunk, skip=packed)

    def _end_block(self) -> None:
        unpadded = self._pos - self._block_pos + self._check_size
        block = _WalkedBlock(self._block_pos, self._out, unpadded, self._block_out)
        self.blocks.add(block)
        record = _encode_mbi(unpadded) + _encode_mbi(self._block_out)
        self._records.update(record)
        self._records_len += len(record)
        self._count += 1
        if self.keep_ended:
            self.ended.append((self._out, self._out + self._block_out))
        self._out += self._block_out
        padding = -self._pos % 4
        end = self._pos + padding + self._check_size
        self.last_end = end
        ends = self.block_ends
        if self._block_out:
            self._empty_run = 0
            ends.append((self._block_pos, end, self._out, self._pos))
        elif self._empty_run < _EMPTY_BLOCKS_KEPT or not ends:
            self._empty_run += 1
            ends.append((self._block_pos, end, self._out, self._pos))
        else:
            ends[-1] = (ends[-1][0], end, self._out, _EMPTY_RUN)
        self._expect(1, self._block_start, skip=padding + self._check_size)

    def _index_count(self, field: bytes) -> None:
        if field != self._expected_count:
            self.failed = True
            return
        self._hashing = True
        # Padding to four bytes, then the index's CRC32.
        tail = -(1 + len(field) + self._records_len) % 4 + 4
        self._expect(tail, self._index_end, skip=self._records_len)

    def _index_end(self, field: bytes) -> None:
        del field  # liblzma checks the padding and the CRC
        self._hashing = False
        if self._index.digest() == self._records.digest():
            self.done = True
        else:
            self.failed = True

    def result(self, padding: int) -> _WalkedStream | None:
        """The walk, if it read the index and the index matched every block."""
        if not self.done:
            return None
        return _WalkedStream(
            padding,
            self.blocks.items,
            self.blocks_end,
            self.check,
            thinned=self.blocks.thinned,
        )


# The most blocks that decode to nothing a walk keeps in ``block_ends`` one entry
# each, in a row; the rest of the run shares one entry, marked by ``_EMPTY_RUN`` as
# its data end. Every block with output keeps its own entry, until the engine's
# prune drops it once liblzma hands out past it, so the list holds at most the
# blocks of the input liblzma has not decoded yet.
_EMPTY_BLOCKS_KEPT = 64
_EMPTY_RUN = -1


@dataclass(slots=True, frozen=True)
class FailedUnit:
    """Where the xz unit that failed starts: its first byte in the engine's source
    (``offset``) and the decoded offset of its first output byte, from the engine's
    first output byte (``decoded``). ``check`` is its stream's check ID, or ``None``
    when the unit is a stream header.

    ``pending``: the blocks walked from ``offset`` on that liblzma did not hand out
    past the end of, as ``(start, data end, end, decoded end)``. liblzma may have
    passed them all the same (it can raise before handing out a block's last byte),
    so :meth:`XzDecoder._settle` decodes them alone, in order: the first that fails
    is the unit that failed, and when all pass, what follows the last does.
    """

    offset: int
    decoded: int
    check: int | None
    pending: tuple[tuple[int, int, int, int], ...] = ()

    def moved(self, by: int, decoded_by: int) -> FailedUnit:
        return FailedUnit(
            self.offset + by,
            self.decoded + decoded_by,
            self.check,
            tuple(
                (start + by, data_end + by, end + by, decoded_end + decoded_by)
                for start, data_end, end, decoded_end in self.pending
            ),
        )


class _BlockwiseDecompressor:
    """A liblzma decoder of one xz stream that is given its input a block at a time.

    The liblzma call that writes a block's last byte goes on to the header or the index
    behind the block when it has that input, and raises when it is damaged; the binding
    then drops the byte. Here the input stops at each block's end until liblzma has
    handed out all of the block, so damage behind an intact block costs none of it. For
    the second decode up to an error (``Decoder.stop_at_units``) only: an ordinary
    decode does not pay for a second walk and a call per block.

    ``inner`` has taken the stream's header, and ``check`` is the check it names. When
    the walk gives up on tiny chunks (``checks_only``), the input goes on uncut."""

    def __init__(self, inner: Decompressor, check: int) -> None:
        self._inner = inner
        self._walker = _XzBlockWalker(check)
        self._walker.checks_only = True
        self._walker.keep_ended = False
        self._held = bytearray()
        # The offset of ``_held``'s first byte, as the walker counts.
        self._pos = STREAM_HEADER_SIZE

    def _next_input(self) -> bytes:
        """What ``inner`` is given next: ``_held`` up to the end of the block it
        starts in."""
        ends = self._walker.block_ends
        while ends and ends[0][1] <= self._pos:
            ends.popleft()
        size = len(self._held)
        if ends:
            size = min(size, ends[0][1] - self._pos)
        piece = bytes(self._held[:size])
        del self._held[:size]
        self._pos += size
        return piece

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self._walker.feed(data)
        self._held += data
        while True:
            piece = self._next_input() if self._inner.needs_input else b""
            out = self._inner.decompress(piece, max_length)
            # Output goes out before a later block's input can raise.
            if out or self._inner.eof or self.needs_input:
                return out

    @property
    def eof(self) -> bool:
        return self._inner.eof

    @property
    def unused_data(self) -> bytes:
        return self._inner.unused_data + bytes(self._held)

    @property
    def needs_input(self) -> bool:
        return not self._held and self._inner.needs_input


def _prune_block_ends(walker: _XzBlockWalker, out: int) -> None:
    """Drop the walked blocks :func:`_failed_block` no longer needs: every one before
    the last whose output ends before ``out``, the decoded bytes liblzma has handed
    out (and so whose check liblzma has passed)."""
    ends = walker.block_ends
    while len(ends) >= 2 and ends[1][2] < out:
        ends.popleft()


def _walk_failed_call(walker: _XzBlockWalker, raised_on: bytes) -> None:
    """Give ``walker`` the input of the liblzma call that raised, to name the block
    that failed in it (:func:`_failed_block` with ``in_call``).

    The tiny-chunk give-up of a walk kept for block checks (``checks_only``) is off
    for this feed. That rule bounds the cost of walking a whole stream beside
    liblzma's decode. This walk is bounded another way: it reads one call's input,
    which liblzma was already given, once per failure. With it on, a call that spans
    many small blocks made the walk give up, and then no block was named and nothing
    after the damage was recovered. A walk that gave up before this call stays
    stopped."""
    checks_only, walker.checks_only = walker.checks_only, False
    try:
        walker.feed(raised_on)
    finally:
        walker.checks_only = checks_only


def _failed_block(
    walker: _XzBlockWalker,
    out: int,
    first: int,
    check: int,
    *,
    in_call: bool = False,
) -> FailedUnit | None:
    """The block that failed, in the walker's offsets, from the blocks ``walker``
    walked and ``out``, the decoded bytes liblzma handed out before it raised.
    ``first`` is where the walk's first block starts.

    liblzma reads a block's check right after its data, before any output of the
    next block. So a walked block whose output ends before ``out`` passed, and the
    unit that failed is the block after the last such one, or one of the walked
    blocks after it (``FailedUnit.pending``). The walk follows the structure liblzma
    follows, so the blocks it ended before ``out`` are the blocks liblzma ended.

    A pending block is one liblzma began to hand out (its output starts at or
    before ``out``), or one that decodes to nothing right after a pending block: as
    liblzma can hold back a block's last byte, such a block begins past ``out``
    although liblzma may have reached it. Decoding a pending block alone costs no
    more than the default decode did, or one header for an empty one. ``None`` when
    a pending entry is a run of empty blocks that share it (``_EMPTY_RUN``): they
    cannot be decoded alone, so the failed unit is not known.

    ``in_call``: liblzma raised inside a call, and the binding dropped the output of
    that call. ``out`` then says nothing about the blocks of the call's input: liblzma
    may have passed any number of them before the one that failed, so every walked
    block after the last one known to have passed is pending. They are blocks of
    input liblzma was given, so decoding them alone still costs no more than the
    decode that failed."""
    start, decoded = first, 0
    pending: list[tuple[int, int, int, int]] = []
    for block_start, end, decoded_end, data_end in walker.block_ends:
        if decoded_end < out and not pending:
            start, decoded = end, decoded_end
            continue
        begins = pending[-1][3] if pending else decoded
        expected = pending[-1][2] if pending else start
        empty = decoded_end == begins
        if block_start != expected or (
            not in_call and begins > out and not (empty and pending)
        ):
            break
        if data_end == _EMPTY_RUN:
            return None
        pending.append((block_start, data_end, end, decoded_end))
    return FailedUnit(start, decoded, check, tuple(pending))


def synthetic_stream_header(check: int) -> bytes:
    """A stream header for ``check``, put ahead of a block that is decoded without
    its own stream's header (``_XzBlockResume``)."""
    flags = bytes([0x00, check])
    return _XZ_STREAM_MAGIC + flags + struct.pack("<I", zlib.crc32(flags))


def single_block_end(check: int, unpadded: int, size: int) -> bytes:
    """The index and footer of a stream whose one block has these sizes, put behind a
    block that is decoded alone."""
    index = bytearray(b"\x00" + _encode_mbi(1))
    index += _encode_mbi(unpadded) + _encode_mbi(size)
    index += bytes(-len(index) % 4)
    index += struct.pack("<I", zlib.crc32(index))
    backward = struct.pack("<I", len(index) // 4 - 1)
    flags = bytes([0x00, check])
    footer = struct.pack("<I", zlib.crc32(backward + flags)) + backward + flags
    return bytes(index) + footer + _XZ_FOOTER_MAGIC


# The input :func:`decode_one_block` feeds liblzma per call, and the output it asks
# for per call.
_ONE_BLOCK_CHUNK = 64 << 10


def decode_one_block(
    read_at: Callable[[int, int], bytes],
    start: int,
    data_end: int,
    check: int,
    *,
    limits: DecoderLimits,
    natives: Natives = IN_PROCESS,
    head: bytes | None = None,
    draw: Callable[[int], None] | None = None,
) -> tuple[str, int, int]:
    """Decode the one block whose header starts at ``start`` and whose LZMA2 data
    ends at ``data_end``, then its padding and its check, behind a stream header for
    ``check`` (``head``, or a synthetic one), and close the stream with an index and
    footer made for that block alone. Returns ``(verdict, fed, out)``: ``"pass"``
    when liblzma accepts all of it, so the block ends where the walk said and its
    check holds; ``"data"`` when liblzma refuses the block's header or data, whatever
    the check type; ``"check"`` when only what comes after the data fails; then the
    input read and the bytes decoded.

    Only liblzma's verdict on the data counts: a memory cap refusal or an option
    liblzma does not know raises, as from the default decode. ``draw`` is given the
    size of each piece of output as liblzma hands it out, pass or fail, and may raise
    a limit error, which stops the decode and raises."""
    dec = new_capped_decompressor(limits, natives=natives)
    fed = 0
    out = 0
    padded_end = data_end + (-(data_end - start) % 4)
    try:

        def take(piece: bytes) -> None:
            nonlocal out
            out += len(piece)
            if draw is not None and piece:
                draw(len(piece))

        def run(data: bytes) -> None:
            take(dec.decompress(data, _ONE_BLOCK_CHUNK))
            while not dec.needs_input and not dec.eof:
                piece = dec.decompress(b"", _ONE_BLOCK_CHUNK)
                if not piece:
                    break
                take(piece)

        def verdict(exc: lzma.LZMAError) -> None:
            failure = lzma_error_to_archivey(exc, "XZ block", limits)
            if not isinstance(failure, CorruptionError):
                raise failure from exc

        try:
            run(head if head is not None else synthetic_stream_header(check))
            pos = start
            while pos < padded_end:
                chunk = read_at(pos, min(_ONE_BLOCK_CHUNK, padded_end - pos))
                if not chunk:
                    return "data", fed, out
                fed += len(chunk)
                pos += len(chunk)
                run(chunk)
        except lzma.LZMAError as e:
            verdict(e)
            return "data", fed, out
        size = _check_size(check)
        tail = read_at(padded_end, size) if size else b""
        fed += len(tail)
        if len(tail) < size:
            return "check", fed, out
        try:
            run(tail + single_block_end(check, data_end - start + size, out))
        except lzma.LZMAError as e:
            verdict(e)
            return "check", fed, out
        return ("pass" if dec.eof else "check"), fed, out
    finally:
        release_decoder(dec)


# The xz filter IDs that run a decoder of their own ahead of LZMA2 (xz spec §5.3), as
# the method a ``FormatPolicy`` entry names: Delta, and the branch filters x86,
# PowerPC, IA-64, ARM, ARM-Thumb, SPARC, ARM64 and RISC-V, which the 7z reader lists as
# BCJ too.
_XZ_FILTER_METHODS: dict[int, CompressionAlgorithm] = {
    0x03: CompressionAlgorithm.DELTA,
    **dict.fromkeys(range(0x04, 0x0C), CompressionAlgorithm.BCJ),
}
_NO_FILTERS_OFF: frozenset[int] = frozenset()


def xz_filters_off(excluded: frozenset[CompressionAlgorithm]) -> frozenset[int]:
    """The xz filter IDs whose method ``excluded`` (``StreamConfig.excluded_methods``)
    lists; empty, and so no block header walk, when it lists none of them."""
    if not excluded:
        return _NO_FILTERS_OFF
    return frozenset(i for i, m in _XZ_FILTER_METHODS.items() if m in excluded)


def filter_refusal(filter_id: int) -> ArchiveyError:
    """The policy's refusal of a block that runs ``filter_id``. It is no verdict on
    the data: a seek that resumes at the block raises it, rather than doubt the index
    and decode again from the start to the same refusal."""
    return mark_no_verdict(
        UnsupportedFeatureError(
            f"{excluded_method_refusal(_XZ_FILTER_METHODS[filter_id])}, and an xz "
            f"block runs it (filter {filter_id:#04x})"
        )
    )


def _unread_header() -> ArchiveyError:
    """The guard's stop at a block header it cannot follow, raised only if liblzma
    accepts that header; it is no verdict on the data, as :func:`filter_refusal`."""
    return mark_no_verdict(
        UnsupportedFeatureError(
            "XZ block header is not one the check for the filters "
            "ArchiveyConfig.formats excludes can read"
        )
    )


def block_sizes(header: bytes) -> tuple[int, int] | None:
    """The packed and unpacked size a whole block header gives, when it gives both and
    its CRC32 holds."""
    body = header[:-4]
    if (
        body[1] & 0xC0 != 0xC0
        or zlib.crc32(body) != struct.unpack("<I", header[-4:])[0]
    ):
        return None
    try:
        packed, n = _decode_mbi(iter(body[2:]), "block header")
        unpacked, _ = _decode_mbi(iter(body[2 + n :]), "block header")
    except CorruptionError:
        return None
    return packed, unpacked


def _block_filters(header: bytes) -> list[tuple[int, bytes]]:
    """The filters a whole block header declares, in chain order, as ``(filter ID,
    properties)``. The header's CRC32 is not checked here.

    ``header`` is hostile: each field is bounds-checked against the header's own size.
    Reserved flag bits raise ``UnsupportedFeatureError``, as liblzma reads them as
    options it does not know; any other header that does not parse raises
    ``CorruptionError``.
    """
    body = header[:-4]
    flags = body[1]
    if flags & 0x3C:
        raise UnsupportedFeatureError("XZ block header has reserved flags set")
    pos = 2
    for size_present in (flags & 0x40, flags & 0x80):
        if size_present:  # compressed, then uncompressed size: not needed here
            pos += _decode_mbi(iter(body[pos : pos + 9]), "block header")[1]
    filters: list[tuple[int, bytes]] = []
    for _ in range((flags & 0x03) + 1):
        filter_id, n = _decode_mbi(iter(body[pos : pos + 9]), "block header")
        pos += n
        props_size, n = _decode_mbi(iter(body[pos : pos + 9]), "block header")
        pos += n
        props = body[pos : pos + props_size]
        pos += props_size
        if len(props) != props_size:
            raise CorruptionError("XZ block header filter properties are truncated")
        filters.append((filter_id, props))
    if any(body[pos:]):
        raise CorruptionError("XZ block header padding is not zero")
    return filters


class _XzFilterGuard:
    """Reads each block header of one xz stream before liblzma is fed its bytes, and
    stops the stream at a block whose filter chain holds a filter in ``filters_off``.

    A ``FormatPolicy`` method entry names BCJ or Delta, but whether an xz stream runs
    them is in each block's header, and any block of a stream may declare its own
    chain. So every header is read, not only the first. Finding the next header takes
    the LZMA2 chunk headers in between (as :class:`_XzBlockWalker` reads them): one
    Python step per chunk. An encoder writes a full chunk per 64 KiB of input, but a
    hostile stream can hold one chunk per few bytes, and the guard does not give up on
    it as the check walk does, since a guard that stopped would let a later block
    through. That is the cost of the block-point walk too (threat model, "No CPU or
    wall-clock bound"). The guard exists only while the policy names one of these
    filters.

    :meth:`feed` sees every byte before liblzma does and says how many of them liblzma
    may take: all of them, or, with :attr:`error` set, none past the start of the
    refused block's header. A header that arrives over several calls has its first
    part with liblzma already, but never its last byte, so liblzma never reads the
    chain. The engine raises ``error`` once liblzma has decoded what it
    was given, so the blocks before the refused one still read. The walk follows the
    stream as liblzma does for any data liblzma accepts. It stops at the index.

    A block header the guard cannot follow (its CRC32 does not match,
    :func:`_block_filters` cannot parse it, or its chain does not end in LZMA2) is one
    liblzma refuses before it decodes the block. liblzma is given that header whole,
    and nothing after it: its own error then stands, so the policy does not change the
    error for a header it does not refuse. Should a liblzma accept such a header,
    ``error`` (:func:`_unread_header`) is raised before it gets any of the block, so
    no later block runs unchecked either. An LZMA2 chunk control byte that liblzma
    refuses too makes ``error`` a ``CorruptionError``, rather than a walk that loses
    its place.
    """

    __slots__ = (
        "_buf",
        "_check_size",
        "_fed",
        "_field_at",
        "_filters_off",
        "_head",
        "_mark",
        "_need",
        "_pos",
        "_skip",
        "_step",
        "done",
        "error",
    )

    def __init__(self, filters_off: frozenset[int], check: int, *, pos: int) -> None:
        """``pos`` is the offset of the first byte fed, from a 4-byte-aligned point
        of the stream (the stream header, or a block's start)."""
        self._filters_off = filters_off
        self._check_size = _check_size(check)
        self._pos = pos
        self._skip = 0
        self._buf = bytearray()
        self._need = 1
        self._step: Callable[[bytes], None] = self._block_start
        self._head = b""
        # Bytes fed so far; where the field being parsed, and the structure an error
        # stops before (a block header or a chunk header), start among them.
        self._fed = 0
        self._field_at = 0
        self._mark = 0
        self.done = False
        self.error: ArchiveyError | None = None

    def feed(self, data: bytes) -> int:
        """Walk ``data``; return how many of its bytes liblzma may be fed."""
        n = len(data)
        if self.done:
            return 0 if self.error is not None else n
        base = self._fed
        view = memoryview(data)
        i = 0
        while i < n and not self.done:
            if self._skip:
                take = min(self._skip, n - i)
                self._skip -= take
                self._pos += take
                i += take
                continue
            if not self._buf:
                self._field_at = base + i
            take = min(self._need - len(self._buf), n - i)
            self._buf += view[i : i + take]
            self._pos += take
            i += take
            if len(self._buf) == self._need:
                field = bytes(self._buf)
                self._buf.clear()
                try:
                    self._step(field)
                except ArchiveyError as e:
                    self.error = e
                    self.done = True
                    return max(0, self._mark - base)
        self._fed = base + n
        return n

    def _expect(self, need: int, step: Callable[[bytes], None], skip: int = 0) -> None:
        self._need = need
        self._step = step
        self._skip = skip

    def _block_start(self, field: bytes) -> None:
        if field[0] == 0:
            # The index indicator: the stream has no more blocks. The index and the
            # footer run no filter; liblzma checks them.
            self.done = True
            return
        self._mark = self._field_at
        self._head = field
        self._expect(field[0] * 4 + 3, self._block_header)

    def _block_header(self, rest: bytes) -> None:
        header = self._head + rest
        try:
            if zlib.crc32(header[:-4]) != int.from_bytes(header[-4:], "little"):
                raise CorruptionError("XZ block header CRC32 mismatch")
            ids = [filter_id for filter_id, _ in _block_filters(header)]
        except ArchiveyError:
            ids = None
        if ids is not None:
            for filter_id in ids:
                if filter_id in self._filters_off:
                    raise filter_refusal(filter_id)
        if ids is None or ids[-1] != lzma.FILTER_LZMA2:
            # liblzma refuses this header with its own error, the same with the
            # policy as without it: it gets the whole header, and none of the block.
            self._mark = self._field_at + len(rest)
            raise _unread_header()
        self._expect(1, self._chunk)

    def _chunk(self, field: bytes) -> None:
        control = field[0]
        if control == 0:
            # The block's end: padding to four bytes, then its check.
            self._expect(1, self._block_start, skip=-self._pos % 4 + self._check_size)
        elif control in (1, 2):
            self._expect(2, self._uncompressed_chunk)
        elif control >= 0x80:
            # Unpacked size, packed size, then a properties byte from 0xC0 up.
            self._expect(5 if control >= 0xC0 else 4, self._lzma_chunk)
        else:
            self._mark = self._field_at
            raise CorruptionError(
                f"XZ LZMA2 chunk control byte {control:#04x} is invalid"
            )

    def _uncompressed_chunk(self, field: bytes) -> None:
        self._expect(1, self._chunk, skip=int.from_bytes(field, "big") + 1)

    def _lzma_chunk(self, field: bytes) -> None:
        self._expect(1, self._chunk, skip=int.from_bytes(field[2:4], "big") + 1)


@dataclass(slots=True, frozen=True)
class _StreamUnit:
    """A stream ``_XzState`` decoded to its end."""

    decompressed_size: int
    # Stream padding before it included.
    compressed_size: int
    walked: _WalkedStream | None = None


class _XzState:
    """Streaming state machine for multi-stream XZ decompression."""

    _NEED_HEADER = 0
    _IN_STREAM = 1

    def __init__(
        self,
        limits: DecoderLimits,
        on_check: Callable[[int], None],
        *,
        after_stream: bool = False,
        start_offset: int = 0,
        natives: Natives = IN_PROCESS,
        walk_blocks: bool = False,
        usage: ResourceUsageRecorder | None = None,
        filters_off: frozenset[int] = _NO_FILTERS_OFF,
        ahead: XzBlockFinder | None = None,
    ) -> None:
        """``after_stream``: start just past a stream decoded elsewhere, where padding,
        more streams or the end of the data may follow, as after any stream here.
        ``on_check`` is given each stream's check ID once its header has decoded.
        ``start_offset`` is the file offset of the first byte fed, for errors.
        ``walk_blocks``: find each stream's blocks as it decodes
        (:class:`_XzBlockWalker`) and report them with the stream.
        ``usage`` is noted the dictionary each stream's first block header declares
        (``_note_block_head``).
        ``filters_off``: xz filter IDs a block may not run (:class:`_XzFilterGuard`).
        ``ahead``: the blocks decoded on threads (``xz_ahead``)."""
        self._ahead = ahead
        self._walk_blocks = walk_blocks
        self._filters_off = filters_off
        self._guard: _XzFilterGuard | None = None
        # What the guard stopped the stream on, raised once liblzma has decoded the
        # bytes before it.
        self._stopped: ArchiveyError | None = None
        self._walker: _XzBlockWalker | None = None
        # The output of this engine before the current stream's first byte.
        self._out_before_stream = 0
        # Blocks walked whose check liblzma has not passed yet, as output ranges from
        # this engine's first byte; and those it has passed, until ``take_checked``.
        self._unchecked: deque[tuple[int, int]] = deque()
        self._checked: list[tuple[int, int]] = []
        # The current stream's check is one liblzma runs (``_runs_check``).
        self._walk_checks = False
        self._limits = limits
        self._usage = usage
        # The start of the current stream's first block header, while it is
        # collected for ``usage``; ``None`` once noted, or with no ``usage``.
        self._block_head: bytearray | None = None
        self._natives = natives
        self._on_check = on_check
        self._state = self._NEED_HEADER
        self._buf = bytearray()
        self._dec: Decompressor | None = None
        self._bytes_fed = 0
        self._streams_seen = 1 if after_stream else 0
        self._finished = False
        self._stream_decomp_bytes = 0
        # Stream padding stripped since the last stream ended. It is counted into the
        # next stream's compressed size so that XzDecoder's compressed cursor stays on
        # real file offsets; the per-stream backward scan reads the footer from there.
        self._padding_before_stream = 0
        # The source offset where the current stream, or its padding, starts.
        self._stream_offset = start_offset
        self.truncated = False
        # Bytes fed past the last stream that start no further one (see Decoder).
        self.trailing_bytes: int | None = None
        # Whether any byte that is not stream padding followed the last stream, a zero
        # too (see Decoder.input_after_end).
        self.input_after_end = False
        # The unit that failed, once a decode raised on damage, in source offsets
        # with ``start_offset`` added (``XzDecoder.damaged_unit_bit``).
        self.failed: FailedUnit | None = None
        self._blockwise = False

    def stop_at_units(self) -> None:
        """Give liblzma each stream a block at a time (:class:`_BlockwiseDecompressor`).
        Called before the first ``feed``."""
        self._blockwise = True

    def feed(
        self, data: bytes, max_length: int = -1
    ) -> tuple[bytes, list[_StreamUnit]]:
        if self._finished:
            if self.trailing_bytes is None:
                self._end_at(data)  # only zeros so far: keep looking
            return b"", []
        self._buf.extend(data)
        return self._process(max_length=max_length)

    def _end_at(self, rest: bytes) -> None:
        """End the data before ``rest``: bytes past a stream that start no further one.

        Zeros are padding, as XZ's own stream padding is; the first non-zero byte
        starts the trailing data. Any byte of ``rest`` is input after the end, a zero
        too. From ``_process`` and ``flush``, ``rest`` holds no complete stream
        padding, because the 4-byte groups of zeros are stripped before a header is
        looked for: what is left is zeros that do not fill a group of four, which
        xz-utils and 7-Zip refuse, or bytes that start no stream. From ``feed`` the
        data is already past the end, where nothing is padding.
        """
        self._finished = True
        self._buf.clear()
        if rest:
            self.input_after_end = True
        rest = rest.lstrip(b"\x00")
        if rest:
            self.trailing_bytes = len(rest)

    def flush(self) -> tuple[bytes, list[_StreamUnit]]:
        if self._state == self._NEED_HEADER:
            if self._streams_seen == 0:
                # The source ended before a first header: nothing, or the start of the
                # magic, is a cut-short xz file; anything else was never one.
                head = bytes(self._buf[:6])
                self._fail_at_header()
                if self._padding_before_stream or head != _XZ_STREAM_MAGIC[: len(head)]:
                    raise CorruptionError("Not valid XZ data: no streams found")
                self.truncated = True
                return b"", []
            if len(self._buf) >= 6 and bytes(self._buf[:6]) == _XZ_STREAM_MAGIC:
                self._fail_at_header()
                self.truncated = True
                return b"", []
            if near_stream_magic(bytes(self._buf), _XZ_STREAM_MAGIC):
                self._fail_at_header()
                raise damaged_stream_error(self._header_offset())
            self._end_at(bytes(self._buf))
            return b"", []
        # Mid-stream: drain any remaining buffered input for a recoverable prefix,
        # then arm truncation (decoder owns pending_error).
        out, units = self._process(max_length=-1)
        if self._finished:
            return out, units
        if self._dec is not None and not self._dec.needs_input:
            try:
                more = self._dec.decompress(b"")
                out = out + more
            except lzma.LZMAError as e:
                # A corrupt tail is what truncation looks like here, so it stays a
                # truncation. A memlimit or options refusal is not damage and is not
                # swallowed.
                failure = lzma_error_to_archivey(
                    e, "XZ decompression error", self._limits
                )
                if not isinstance(failure, CorruptionError):
                    raise failure from e
        self._fail_in_stream()
        self.truncated = True
        return out, units

    def _fail_at_header(self) -> None:
        """Name the stream header awaited as the unit that failed."""
        self.failed = FailedUnit(self._header_offset(), self._out_before_stream, None)

    def _fail_in_stream(self, raised_on: bytes | None = None) -> None:
        """Name the block of the current stream that failed (:func:`_failed_block`).

        ``raised_on``: the input of the liblzma call that raised. The walk has not
        seen it yet, and the blocks liblzma passed inside it are in no output, so the
        walk takes it first and every block it finds is one that may have passed."""
        walker = self._walker
        if walker is not None and raised_on is not None:
            _walk_failed_call(walker, raised_on)
        if walker is None or walker.gave_up:
            self.failed = None
            return
        base = self._stream_offset + self._padding_before_stream
        unit = _failed_block(
            walker,
            self._stream_decomp_bytes,
            STREAM_HEADER_SIZE,
            walker.check,
            in_call=raised_on is not None,
        )
        self.failed = (
            None if unit is None else unit.moved(base, self._out_before_stream)
        )

    def _note_block_head(self, chunk: bytes) -> None:
        """Collect the stream's first block header from ``chunk``, the next bytes
        fed to liblzma, and note the LZMA2 dictionary it declares to ``usage``.

        liblzma reads the dictionary itself and refuses one over its ``memlimit``
        (:func:`new_capped_decompressor`), but archivey never sees the number. The
        decoders of a nest of archives share ``max_decoder_memory``
        (``_PluginAdapter._nested_config``), and an archive inside this stream's
        output gets the cap less what this decoder declared. Only the first block of
        each stream is read: xz writes one dictionary for every block of a stream.
        """
        head = self._block_head
        assert head is not None and self._usage is not None
        head += chunk[: BLOCK_HEADER_MAX - len(head)]
        whole, declared = first_block_dictionary(bytes(head))
        if not whole:
            return
        self._block_head = None
        if declared is not None:
            self._usage.note_decoder_memory(declared, "an xz block's LZMA2 dictionary")

    def _header_offset(self) -> int:
        """The file offset of ``_buf[0]`` while a stream header is awaited."""
        return self._stream_offset + self._padding_before_stream

    def is_finished(self) -> bool:
        return self._finished

    @property
    def needs_input(self) -> bool:
        if self._finished:
            return True
        if self._dec is not None and not self._dec.needs_input:
            return False
        return not self._buf

    def _process(self, max_length: int = -1) -> tuple[bytes, list[_StreamUnit]]:
        output = bytearray()
        new_streams: list[_StreamUnit] = []
        while True:
            if max_length >= 0 and len(output) >= max_length:
                break
            if self._state == self._NEED_HEADER:
                # XZ spec §2.2 "Stream Padding": concatenated streams may be separated by
                # null bytes whose length is a multiple of four (to keep streams 4-byte
                # aligned). Strip all leading 4-byte runs in one delete. Padding follows
                # a stream: a file must not start with it, and ``xz`` refuses one that
                # does, so before the first stream the zeros fail the magic check below.
                padding = _stream_padding_length(self._buf) if self._streams_seen else 0
                if padding:
                    del self._buf[:padding]
                    self._padding_before_stream += padding

                if len(self._buf) < STREAM_HEADER_SIZE:
                    break
                header = bytes(self._buf[:STREAM_HEADER_SIZE])
                if header[:6] != _XZ_STREAM_MAGIC:
                    if self._streams_seen == 0:
                        self._fail_at_header()
                        raise CorruptionError(
                            f"Not valid XZ data: expected magic {_XZ_STREAM_MAGIC!r}, "
                            f"got {quoted(header[:6].decode('ascii', 'surrogateescape'))}"
                        )
                    if near_stream_magic(header, _XZ_STREAM_MAGIC):
                        self._fail_at_header()
                        raise damaged_stream_error(self._header_offset())
                    self._end_at(bytes(self._buf))
                    break
                failed_header = FailedUnit(
                    self._header_offset(), self._out_before_stream, None
                )
                del self._buf[:STREAM_HEADER_SIZE]
                try:
                    self._dec = new_capped_decompressor(
                        self._limits, natives=self._natives
                    )
                    remaining = max_length - len(output) if max_length >= 0 else -1
                    plain = self._dec.decompress(header, remaining)
                except lzma.LZMAError as e:
                    self.failed = failed_header
                    raise lzma_error_to_archivey(
                        e, "XZ stream header error", self._limits
                    ) from e
                # liblzma accepted the header, so its CRC holds and byte 6 is zero.
                check = header[7] & 0x0F
                if self._blockwise:
                    self._dec = _BlockwiseDecompressor(self._dec, check)
                elif self._ahead is not None:
                    self._dec = self._ahead.decompressor(
                        self._dec, check, self._header_offset()
                    )
                self._on_check(check)
                # Walked for block points, to tell which output each block check
                # covers (``_note_checked``), and to name the block that fails
                # (``_fail_in_stream``).
                self._walker = _XzBlockWalker(check)
                self._walker.checks_only = not self._walk_blocks
                self._walk_checks = _runs_check(check)
                if self._filters_off:
                    self._guard = _XzFilterGuard(
                        self._filters_off, check, pos=STREAM_HEADER_SIZE
                    )
                self._unchecked.clear()
                self._bytes_fed = STREAM_HEADER_SIZE
                self._stream_decomp_bytes = len(plain)
                output.extend(plain)
                self._state = self._IN_STREAM
                if self._usage is not None:
                    self._block_head = bytearray()

            elif self._state == self._IN_STREAM:
                assert self._dec is not None
                if self._stopped is not None and self._dec.needs_input:
                    raise self._stopped
                if not self._buf and self._dec.needs_input:
                    break
                chunk = bytes(self._buf)
                self._buf.clear()
                guard = self._guard
                if guard is not None:
                    # Before liblzma takes the bytes: it decodes a block as soon as
                    # it has them. Past a refused block, it takes none.
                    allowed = guard.feed(chunk)
                    if guard.error is not None:
                        chunk = chunk[:allowed]
                        self._stopped = guard.error
                if self._block_head is not None:
                    self._note_block_head(chunk)
                try:
                    remaining = max_length - len(output) if max_length >= 0 else -1
                    plain = self._dec.decompress(chunk, remaining)
                except lzma.LZMAError as e:
                    self._fail_in_stream(raised_on=chunk)
                    raise lzma_error_to_archivey(
                        e, "XZ decompression error", self._limits
                    ) from e
                if self._walker is not None and not self._dec.eof:
                    self._walker.feed(chunk)
                    _prune_block_ends(
                        self._walker, self._stream_decomp_bytes + len(plain)
                    )
                self._bytes_fed += len(chunk)
                self._stream_decomp_bytes += len(plain)
                output.extend(plain)
                if self._dec.eof:
                    unused = self._dec.unused_data
                    if self._walker is not None:
                        self._walker.feed(chunk[: len(chunk) - len(unused)])
                    self._note_checked(stream_end=True)
                    compressed_size = (
                        self._padding_before_stream + self._bytes_fed - len(unused)
                    )
                    new_streams.append(
                        _StreamUnit(
                            self._stream_decomp_bytes,
                            compressed_size,
                            self._walked(compressed_size),
                        )
                    )
                    self._padding_before_stream = 0
                    self._out_before_stream += self._stream_decomp_bytes
                    self._stream_offset += compressed_size
                    self._streams_seen += 1
                    release_decoder(self._dec)
                    self._dec = None
                    self._buf[0:0] = unused
                    self._state = self._NEED_HEADER
                    self._walker = None
                    self._guard = None
                    continue
                self._note_checked(stream_end=False)
                if not self._dec.needs_input:
                    # More output available under the budget; loop to drain with b"".
                    # If a drain produced nothing, stop — avoid spinning on a stuck
                    # decompressor that reports needs_input=False with empty output.
                    if not plain and not chunk:
                        break
                    continue
                break
        return bytes(output), new_streams

    def _note_checked(self, *, stream_end: bool) -> None:
        """Move the walked blocks whose check liblzma has passed to ``_checked``.

        liblzma reads a block's check right after its data, before any output of the
        next block, so a block is checked once the output is past its end, or once the
        stream has ended. At the end, the walk must agree with what liblzma decoded,
        as for block points (``_walked``); a walk that gave up names no block.
        """
        walker = self._walker
        if walker is None:
            return
        if walker.failed or not self._walk_checks:
            walker.ended.clear()
            self._unchecked.clear()
            self._walk_checks = False
            return
        base = self._out_before_stream
        self._unchecked.extend((base + a, base + b) for a, b in walker.ended if b > a)
        walker.ended.clear()
        if stream_end:
            if walker.done and walker.decompressed_size == self._stream_decomp_bytes:
                self._checked.extend(self._unchecked)
            self._unchecked.clear()
            return
        out = base + self._stream_decomp_bytes
        while self._unchecked and self._unchecked[0][1] < out:
            self._checked.append(self._unchecked.popleft())

    def take_checked(self) -> list[tuple[int, int]]:
        """The output ranges, from this engine's first byte, whose block checks passed
        since the last call."""
        checked, self._checked = self._checked, []
        return checked

    def _walked(self, compressed_size: int) -> _WalkedStream | None:
        """The finished stream's walk, when it agrees with what liblzma decoded."""
        walker = self._walker
        if walker is None or not self._walk_blocks:
            return None
        walked = walker.result(self._padding_before_stream)
        if walked is None:
            return None
        stream_size = compressed_size - self._padding_before_stream
        if (
            walker.decompressed_size != self._stream_decomp_bytes
            or walker.index_end + _STREAM_FOOTER_SIZE != stream_size
        ):
            return None
        return walked


class _XzBlockResume:
    """Decode one XZ stream from one of its blocks to the end of its blocks.

    liblzma decodes whole streams, so it is given a synthetic stream header (built from
    the stream's check type) followed by the stream's real bytes from ``start`` up to
    where its index begins. Each block still has its header and check verified. The
    stream's index is not fed, since it lists the blocks before ``start`` too; instead
    the output must come to exactly the size the index gives for the rest of the
    stream. Needing only ``start`` is what lets a seek table keep any subset of blocks.

    Exposes the same feed/flush/is_finished interface as ``_XzState``. ``inner`` is
    shared with the ``DecompressorStream`` driving ``feed``, which reads ahead; this
    engine moves it only once, at construction, before anything is read.
    """

    def __init__(
        self,
        start: _XzBlockBounds,
        inner: BinaryIO,
        limits: DecoderLimits,
        on_check: Callable[[int], None],
        natives: Natives = IN_PROCESS,
        filters_off: frozenset[int] = _NO_FILTERS_OFF,
    ) -> None:
        self._limits = limits
        # A block starts 4-byte aligned, so the guard counts from it.
        self._guard = (
            _XzFilterGuard(filters_off, start.check, pos=0) if filters_off else None
        )
        self._stopped: ArchiveyError | None = None
        self._to_feed = start.blocks_end - start.compressed_start
        self._to_output = start.stream_decompressed_end - start.decompressed_start
        self._finished = False
        self.truncated = False
        # Names the block that fails (``failed``); a block starts at a multiple of
        # four from its stream's header, as the walk counts from offset 12.
        self._walker = _XzBlockWalker(start.check)
        self._walker.checks_only = True
        self._walker.keep_ended = False
        self._start = start.compressed_start
        self._out = 0
        self.failed: FailedUnit | None = None
        inner.seek(start.compressed_start)
        self._dec: Decompressor = new_capped_decompressor(limits, natives=natives)
        stream_flags = bytes([0x00, start.check])
        header_crc = zlib.crc32(stream_flags) & 0xFFFFFFFF
        synthetic_header = (
            _XZ_STREAM_MAGIC + stream_flags + struct.pack("<I", header_crc)
        )
        try:
            self._dec.decompress(synthetic_header)
        except lzma.LZMAError as e:
            raise CorruptionError(f"XZ synthetic header error: {e}") from e
        # The stream's real header may never be read on this path.
        on_check(start.check)
        self._check = start.check

    def stop_at_units(self) -> None:
        """As :meth:`_XzState.stop_at_units`."""
        self._dec = _BlockwiseDecompressor(self._dec, self._check)

    def feed(
        self, data: bytes, max_length: int = -1
    ) -> tuple[bytes, list[_StreamUnit]]:
        if self._finished:
            return b"", []
        # Bytes past the blocks (the index, the footer, later streams) are dropped;
        # XzDecoder repositions inner once this engine has finished.
        if self._stopped is not None and self._dec.needs_input:
            raise self._stopped
        chunk = data[: self._to_feed]
        self._to_feed -= len(chunk)
        guard = self._guard
        if guard is not None:
            allowed = guard.feed(chunk)
            if guard.error is not None:
                chunk = chunk[:allowed]
                self._stopped = guard.error
        try:
            plain = self._dec.decompress(chunk, max_length)
        except lzma.LZMAError as e:
            # As ``_XzState._fail_in_stream``: the walk takes the call's input first.
            _walk_failed_call(self._walker, chunk)
            self._fail(in_call=True)
            raise lzma_error_to_archivey(
                e, "XZ block decompression error", self._limits
            ) from e
        self._to_output -= len(plain)
        self._out += len(plain)
        self._walker.feed(chunk)
        _prune_block_ends(self._walker, self._out)
        if self._stopped is not None:
            # The blocks' end checks no longer apply: the refusal is raised instead.
            return plain, []
        if self._to_output < 0:
            self._fail()
            raise CorruptionError(
                "XZ blocks decode to more than the stream index declares"
            )
        if self._to_feed == 0 and self._dec.needs_input:
            if self._to_output:
                self._fail()
                raise CorruptionError(
                    "XZ blocks end where the stream index starts, "
                    f"{self._to_output} bytes short of the size it declares"
                )
            self._finished = True
        return plain, []

    def flush(self) -> tuple[bytes, list[_StreamUnit]]:
        out, units = self.feed(b"")
        if not self._finished:
            self._fail()
            self.truncated = True
        return out, units

    def _fail(self, *, in_call: bool = False) -> None:
        """Name the block that failed (:func:`_failed_block`), in source offsets."""
        walker = self._walker
        if walker.gave_up:
            self.failed = None
            return
        unit = _failed_block(
            walker, self._out, STREAM_HEADER_SIZE, walker.check, in_call=in_call
        )
        self.failed = (
            None if unit is None else unit.moved(self._start - STREAM_HEADER_SIZE, 0)
        )

    def is_finished(self) -> bool:
        return self._finished

    @property
    def needs_input(self) -> bool:
        return self._finished or self._dec.needs_input


# The index walks salvage makes over one layer read at most this many times the
# layer's size, plus ``_INDEX_WALK_SLACK`` bytes (:class:`IndexWalks`).
_INDEX_WALK_RATIO = 2
_INDEX_WALK_SLACK = 64 << 10


class IndexWalks:
    """What the index walks (:func:`_index_end`) over one layer's input may still
    read, shared by its salvage search and every segment reader from it.

    A walk is one Python step per byte, and its length comes from a record count in
    the input: a ``00`` and a large count after each block would make every walk run
    to the input's end, once per segment. So the bound is per layer, not per walk:
    ``_INDEX_WALK_RATIO`` times the layer's size and ``_INDEX_WALK_SLACK``. An index
    is a small share of its stream, so this runs out only when many segments end at
    one large index or at fake ones. A walk past it stops and finds no index there,
    and ``spent`` says so: the segment ends at that index, and the search still finds
    a later stream by its header."""

    __slots__ = ("left", "spent")

    def __init__(self, input_size: int) -> None:
        self.left = _INDEX_WALK_RATIO * input_size + _INDEX_WALK_SLACK
        self.spent = False

    def read(
        self, read_at: Callable[[int, int], bytes], offset: int, size: int
    ) -> bytes | None:
        """``read_at(offset, size)``, counted; ``None`` (and ``spent``) once nothing
        is left, so a walk reads at most one read past the bound."""
        if self.left <= 0:
            self.spent = True
            return None
        data = read_at(offset, size)
        self.left -= len(data)
        return data


@dataclass(frozen=True, slots=True)
class XzBlockStart:
    """The resume state of an xz block found by salvage, with no index to say where
    its stream's blocks end (``codecs.segments``): only its stream's check ID.
    :class:`_XzSegmentResume` decodes from it. ``walks``: the layer's bound on index
    walks, not part of the state's identity. It is required, so every state an
    engine can resume from (the segment's start, each block's seek point) carries
    the bound."""

    check: int
    walks: IndexWalks = field(compare=False, repr=False)


# The index after a salvaged segment's blocks is read this many bytes at a time.
_SEGMENT_INDEX_READ = 64 << 10
# The largest index a stream footer can declare: its backward size field is 32 bits
# of 4-byte units.
_MAX_INDEX_SIZE = 4 << 32


def _index_end(
    read_at: Callable[[int, int], bytes],
    at: int,
    check: int,
    walks: IndexWalks | None = None,
) -> int | None:
    """Where the stream whose index starts at ``at`` ends: just past its footer, when
    the index parses, matches its CRC32, and the footer after it passes and declares
    that index's size and ``check``. ``None`` otherwise.

    The index lists blocks a salvaged segment never decoded, so its records are not
    compared with the blocks; it only says where the stream ends. Its record count
    comes from the input, so the walk stops past the largest index a footer can
    declare (``_MAX_INDEX_SIZE``), and at ``walks`` when given (salvage's bound on
    the index walks over one layer). A caller with a smaller budget bounds
    ``read_at``."""

    def read(offset: int, size: int) -> bytes | None:
        return (
            read_at(offset, size)
            if walks is None
            else walks.read(read_at, offset, size)
        )

    def data() -> Iterator[int]:
        pos = at
        while True:
            chunk = read(pos, _SEGMENT_INDEX_READ)
            if not chunk:
                return
            pos += len(chunk)
            yield from chunk

    try:
        it = data()
        if next(it, None) != 0x00:
            return None
        length = 1
        count, n = _decode_mbi(it, "index")
        length += n
        for _ in range(2 * count):
            length += _decode_mbi(it, "index")[1]
            if length > _MAX_INDEX_SIZE:
                return None
    except CorruptionError:
        return None
    padded = _round_up_4(length)
    body = read(at, padded + 4)
    if body is None or len(body) < padded + 4 or any(body[length:padded]):
        return None
    if zlib.crc32(body[:padded]) != struct.unpack_from("<I", body, padded)[0]:
        return None
    footer = read_at(at + padded + 4, _STREAM_FOOTER_SIZE)
    try:
        footer_check, backward = _parse_xz_footer(footer)
    except CorruptionError:
        return None
    if backward != padded + 4 or footer_check != check:
        return None
    return at + padded + 4 + _STREAM_FOOTER_SIZE


# The least of its input a salvaged segment's engine walks to find the next piece
# for liblzma; each later walk is twice the one before
# (``_XzSegmentResume._next_piece``).
_SEGMENT_FIRST_WALK = 256


class _XzSegmentResume:
    """Decode an xz stream from a block salvage found (:class:`XzBlockStart`) to the
    end of that stream's blocks, with no index to say where they end.

    As ``_XzBlockResume``, liblzma is given a synthetic stream header and then the
    stream's bytes, and checks each block's header and check. Where the blocks end
    comes from a walk of the bytes ahead of liblzma (:class:`_XzBlockWalker`): it
    finds the index indicator where liblzma would, and liblzma is fed nothing past
    it, since the index lists blocks before the segment too. The index and footer
    then say where the stream ends (:func:`_index_end`), and ``XzDecoder`` goes on
    with any later stream. An index that does not parse fails the segment there.

    The walk is one Python step per LZMA2 chunk, so it stays just ahead of liblzma:
    a call's input is walked and handed on in pieces of whole blocks
    (:meth:`_next_piece`). Salvage starts an engine at each block it finds after
    damage, and in a file of many small damaged blocks each engine fails a few dozen
    bytes in; an engine that walked its whole call first made such a file cost the
    segment count times the call size. Each call gives the bytes, or raises the
    error, that it would if liblzma were given the call's input whole
    (:meth:`feed`). The block named as failed can differ: the walk reaches only the
    blocks given to liblzma, so the blocks that may have failed
    (``FailedUnit.pending``) end there, and a long run of empty blocks past the
    last piece walked no longer hides the failed block. A run inside the pieces
    walked still does (:func:`_failed_block` names none when it meets such a run).

    Each block that passes is a seek point (``take_points``) and, when the check is
    one liblzma runs, a checked span (``take_checked``)."""

    def __init__(
        self,
        offset: int,
        token: XzBlockStart,
        inner: BinaryIO,
        limits: DecoderLimits,
        on_check: Callable[[int], None],
        natives: Natives = IN_PROCESS,
        filters_off: frozenset[int] = _NO_FILTERS_OFF,
    ) -> None:
        check = token.check
        self._walks = token.walks
        self._limits = limits
        self._inner = inner
        self._start = offset
        self._check = check
        self._runs = _runs_check(check)
        self._guard = _XzFilterGuard(filters_off, check, pos=0) if filters_off else None
        self._stopped: ArchiveyError | None = None
        # Never gives up: it is what says where the blocks end.
        self._walker = _XzBlockWalker(check)
        self._walker.keep_ended = False
        self._at_index = False
        # An index that does not parse, raised on the call after the one that
        # handed out the last block's bytes (and reported its check).
        self._index_error: CorruptionError | None = None
        self._finished = False
        self.truncated = False
        self.failed: FailedUnit | None = None
        # Where the stream ends, once its index has been read.
        self.handoff: int | None = None
        self.output = 0
        self._verified_to = STREAM_HEADER_SIZE
        self._verified_out = 0
        self._points: list[tuple[int, int]] = []
        self._checked: list[tuple[int, int]] = []
        # The input of ``feed`` calls not all given to liblzma yet: ``_given`` bytes
        # of it are, and the walk has read ``_walked`` (at least as many).
        # ``_held_pos`` is where its first byte is, as the walker counts.
        self._held = b""
        self._given = 0
        self._walked = 0
        self._held_pos = STREAM_HEADER_SIZE
        self._stride = _SEGMENT_FIRST_WALK
        # The decoded size of the blocks given to liblzma, while every piece so far
        # ended at a block end; ``None`` once liblzma was given all of a call that
        # ends inside a block, until a piece ends at a block end again.
        self._given_out: int | None = 0
        # The decoder is the block-wise one (``stop_at_units``), up to where it
        # stops cutting.
        self._blockwise = False
        inner.seek(offset)
        self._dec: Decompressor = new_capped_decompressor(limits, natives=natives)
        self._raw = self._dec
        try:
            self._dec.decompress(synthetic_stream_header(check))
        except lzma.LZMAError as e:
            raise lzma_error_to_archivey(e, "XZ synthetic header error", limits) from e
        on_check(check)

    def stop_at_units(self) -> None:
        """As :meth:`_XzState.stop_at_units`."""
        self._dec = _BlockwiseDecompressor(self._dec, self._check)
        self._blockwise = True

    def _source(self, pos: int) -> int:
        """The source offset of walk offset ``pos``."""
        return self._start + pos - STREAM_HEADER_SIZE

    def feed(
        self, data: bytes, max_length: int = -1
    ) -> tuple[bytes, list[_StreamUnit]]:
        """Decode ``data`` after the input held from earlier calls.

        liblzma gets the input in pieces (:meth:`_next_piece`), and this goes on
        with the next piece until it has the output asked for, the input is used
        up, or liblzma raises, so a call ends as one liblzma call over all its
        input does. That call's output would be dropped when it raises; here the
        output of the pieces before the one that raised is dropped too.

        One thing liblzma does with all the input at hand needs a step of its own.
        When the output asked for ends with a block's last byte, liblzma goes on to
        the block's check and the header after it in the same call, and raises when
        one is damaged. So when the output asked for is full and liblzma has handed
        out all that the blocks it was given decode to, it is given the next piece
        with no room for output (:meth:`_top_up`).

        The block-wise decoder (``stop_at_units``) cuts the input at block ends
        itself and hands out a block before it gives liblzma the next one. While
        it cuts, a call ends with the first output, as it does when that decoder
        is given the call whole."""
        if self._finished:
            return b"", []
        if self._index_error is not None:
            raise self._index_error
        if self._stopped is not None and self._dec.needs_input:
            raise self._stopped
        if data and not self._at_index and self._stopped is None:
            given = self._given
            self._held = self._held[given:] + data if given < len(self._held) else data
            self._held_pos += given
            self._walked -= given
            self._given = 0
        got: list[bytes] = []
        size = 0
        try:
            while True:
                piece = self._next_piece() if self._dec.needs_input else b""
                plain = self._dec.decompress(
                    piece, max_length - size if max_length >= 0 else -1
                )
                if plain:
                    got.append(plain)
                    size += len(plain)
                if 0 <= max_length <= size:
                    if not self._blockwise:
                        self._top_up(self.output + size)
                    break
                if (
                    # The block-wise decoder holds blocks of the piece, or (at the
                    # index only) liblzma met the end of its stream.
                    not self._dec.needs_input
                    or self._given >= len(self._held)
                    or (size and self._blockwise)
                ):
                    break
        except lzma.LZMAError as e:
            self._fail(in_call=True)
            raise lzma_error_to_archivey(
                e, "XZ block decompression error", self._limits
            ) from e
        self.output += size
        self._verify(self.output)
        # The byte after the blocks given so far says whether the index is next.
        self._walk(self._given + 1)
        if (
            self._at_index
            and self._dec.needs_input
            and self._given >= len(self._held)
            and self._stopped is None
            and self._index_error is None
        ):
            self._end_blocks()
        if (
            self._stopped is not None
            and not size
            and not data
            and self._dec.needs_input
        ):
            # The guard met the refused block in a piece of input held from an
            # earlier call, which had the error ready for this one.
            raise self._stopped
        return b"".join(got), []

    def _top_up(self, out: int) -> None:
        """Give liblzma, with no room for output, the pieces it would read at once
        if it had the whole input: while it has handed out (``out`` bytes) all that
        the blocks it was given decode to, the next piece, up to a block with
        output. liblzma reads on through checks, headers and blocks that decode to
        nothing, and raises here on damage in them."""
        while (
            self._given_out is not None
            and out >= self._given_out
            and self._given < len(self._held)
            and self._stopped is None
        ):
            piece = self._next_piece()
            if piece:
                self._raw.decompress(piece, 0)

    def _walk(self, end: int) -> None:
        """Walk the held input up to offset ``end`` of it. At the index the held
        input ends: liblzma is fed nothing from there on."""
        walked = self._walked
        end = min(end, len(self._held))
        if end <= walked or self._at_index:
            return
        walker = self._walker
        walker.feed(self._held[walked:end])
        self._walked = end
        if walker.index_at is not None:
            self._at_index = True
            self._held = self._held[: walker.index_at - self._held_pos]
            self._walked = len(self._held)

    def _next_piece(self) -> bytes:
        """The next bytes of the held input for liblzma, walked first: every block
        that ends in the first ``_stride`` bytes not walked yet (more, until one does),
        where ``_stride`` doubles with each walk that leaves input past it, so sound
        data pays a few more liblzma calls once per engine. A call that ends inside a
        block gives that part as it is. Once the walk cannot follow the input, the piece
        is all of it, as nothing is left to walk.

        The block-wise decoder is given the same pieces, which it cuts into blocks
        as it would cut the call given whole, up to where its own walk stops
        (``_XzBlockWalker.uncut_from``): past that it cuts nothing, and liblzma
        takes its place."""
        walker = self._walker
        held_pos = self._held_pos
        given = self._given
        uncut = walker.uncut_from if self._blockwise else None
        while True:
            size = len(self._held)
            if given >= size:
                return b""
            if uncut is not None and uncut - held_pos <= given:
                self._blockwise = False
                self._dec = self._raw
                uncut = None
            if walker.failed and uncut is None:
                end, at_block_end = size, False
                break
            block_end = (
                walker.last_end if uncut is None else min(walker.last_end, uncut)
            )
            if block_end - held_pos > given:
                end, at_block_end = block_end - held_pos, True
                break
            if self._walked >= size:
                end, at_block_end = size, False
                break
            ahead = self._walked + self._stride
            self._walk(min(size, ahead))
            if ahead < size:
                # Only a step with input left past it grows: one that doubled
                # with every call would grow without limit over a long segment.
                self._stride *= 2
            uncut = walker.uncut_from if self._blockwise else None
        if end > size:
            # The block's padding and check are past the call's end.
            end, at_block_end = size, False
        self._walk(end)
        piece = self._held[given:end]
        self._given = end
        self._given_out = walker.decompressed_size if at_block_end else None
        guard = self._guard
        if guard is not None and piece:
            allowed = guard.feed(piece)
            if guard.error is not None:
                piece = piece[:allowed]
                self._stopped = guard.error
                self._held_pos += len(self._held)
                self._held = b""
                self._given = self._walked = 0
        return piece

    def _verify(self, out: int) -> None:
        """Note the walked blocks liblzma has passed: those whose output ends before
        ``out``."""
        for start, end, decoded_end, _data_end in self._walker.block_ends:
            if decoded_end >= out:
                break
            if end <= self._verified_to:
                continue
            # A block with no output gives no point: the next block with output
            # starts at the same offset, and one point per offset keeps every
            # pass's points the same.
            if start != STREAM_HEADER_SIZE and decoded_end > self._verified_out:
                self._points.append((self._verified_out, self._source(start)))
            if self._runs and decoded_end > self._verified_out:
                self._checked.append((self._verified_out, decoded_end))
            self._verified_to, self._verified_out = end, decoded_end
        _prune_block_ends(self._walker, out)

    def _end_blocks(self) -> None:
        """liblzma has decoded every block up to the index: read where the stream
        ends."""
        # Every block before the index passed: liblzma read its check.
        self._verify(self.output + 1)
        index_at = self._walker.index_at
        assert index_at is not None
        inner = self._inner

        def read_at(offset: int, size: int) -> bytes:
            inner.seek(offset)
            return inner.read(size)

        walks = self._walks
        end = _index_end(read_at, self._source(index_at), self._check, walks)
        if end is None:
            self.failed = FailedUnit(self._source(index_at), self.output, self._check)
            self._index_error = CorruptionError(
                "XZ index after the salvaged blocks was not read: salvage's bound on "
                "index walks over this input ran out"
                if walks.spent
                else "XZ index after the salvaged blocks does not parse, or its "
                "footer does not match it"
            )
            return
        self.handoff = end
        self._finished = True

    def flush(self) -> tuple[bytes, list[_StreamUnit]]:
        out, units = self.feed(b"")
        if not self._finished:
            self._fail()
            self.truncated = True
        return out, units

    def _fail(self, *, in_call: bool = False) -> None:
        if self._index_error is not None:
            # Every block passed: the index is what failed (``_end_blocks``).
            return
        unit = _failed_block(
            self._walker,
            self.output,
            STREAM_HEADER_SIZE,
            self._check,
            in_call=in_call,
        )
        self.failed = (
            None if unit is None else unit.moved(self._start - STREAM_HEADER_SIZE, 0)
        )

    def take_points(self) -> list[tuple[int, int]]:
        """Blocks passed since the last call, as ``(decoded, source offset)`` from
        this engine's first output byte."""
        points, self._points = self._points, []
        return points

    def take_checked(self) -> list[tuple[int, int]]:
        checked, self._checked = self._checked, []
        return checked

    def is_finished(self) -> bool:
        return self._finished

    @property
    def needs_input(self) -> bool:
        return self._finished or (
            self._dec.needs_input and self._given >= len(self._held)
        )


def _add_block_points(
    blocks: Iterable[_XzBlockBounds], stream_decomp_start: int, points: list[SeekPoint]
) -> bool:
    """Add a point for each of a stream's blocks worth seeking to, from its index or a
    forward walk alike; return whether one is the stream's start.

    A block of zero decoded size is skipped: it shares its offset with the next block.
    The stream's first block is a point only past offset 0 (point 0 always exists), and
    then it carries resume state, so no ``state=None`` placeholder is needed there and
    it cannot collide with a ``build_index`` point at the same offset. A thinned stream
    still keeps its first block.
    """
    at_start = False
    for b in blocks:
        if b.uncompressed_size == 0 or b.decompressed_start < stream_decomp_start:
            continue
        if b.decompressed_start == stream_decomp_start:
            if stream_decomp_start == 0:
                continue
            at_start = True
        points.append(SeekPoint(b.decompressed_start, b.compressed_start, state=b))
    return at_start


class XzDecoder(BaseDecoder):
    """XZ decoder: sequential ``_XzState``, or a block resume via ``recreate``.

    A point carrying an ``_XzBlockBounds`` resumes with ``_XzBlockResume``, which ends
    with that block's stream. The decoder then moves ``inner`` just past the stream
    (``handoff``) and carries on with a sequential ``_XzState``. Everything a resume
    needs is on the point itself, so it never depends on which other points the seek
    table holds.
    """

    # The hand-off moved ``inner``, so the count of the bytes fed no longer says where
    # it stands (``DecompressorStream._read_feed_slice``).
    moved_source = False

    @property
    def takes_blocks(self) -> bool:
        """Whether this can use blocks decoded on threads: not while it resumes inside
        a stream, nor after the hand-off, which moves the source."""
        return isinstance(self._engine, _XzState) and not self.moved_source

    def __init__(
        self,
        engine: _XzState | _XzBlockResume | _XzSegmentResume,
        *,
        inner: BinaryIO,
        comp_cursor: int,
        decomp_cursor: int,
        index_enabled: bool,
        collector: DiagnosticCollector | None,
        index_built: Callable[[], bool],
        limits: DecoderLimits,
        reported_checks: set[int],
        handoff: SeekPoint | None = None,
        natives: Natives = IN_PROCESS,
        frame_checks: FrameChecks | None = None,
        walk_blocks: bool = False,
        usage: ResourceUsageRecorder | None = None,
        filters_off: frozenset[int] = _NO_FILTERS_OFF,
        origin: int = 0,
        segment_start: XzBlockStart | None = None,
        ahead: XzBlockFinder | None = None,
    ) -> None:
        self._ahead = ahead
        self._engine = engine
        self._segment_start = segment_start
        # A decode raised on damage (``damaged_unit_bit``); the unit named, once
        # resolved.
        self._failed = False
        self._failed_unit: FailedUnit | None = None
        self._resolved = False
        self._filters_off = filters_off
        # Where the source starts in the file, added to offsets errors name.
        self._origin = origin
        self._walk_blocks = walk_blocks
        self._usage = usage
        # Each stream's check, as its header (or a resumed block's footer) gives it.
        self.frame_checks = frame_checks if frame_checks is not None else FrameChecks()
        self._natives = natives
        self._reported_checks = reported_checks
        self._limits = limits
        self._handoff = handoff
        self._inner = inner
        self._comp_cursor = comp_cursor
        self._decomp_cursor = decomp_cursor
        # The output offset of the engine's first byte.
        self._engine_origin = decomp_cursor
        self._index_enabled = index_enabled
        self._collector = collector
        self._index_built = index_built
        self._stops_at_units = False

    @override
    def stop_at_units(self) -> None:
        self._stops_at_units = True
        self._engine.stop_at_units()

    @classmethod
    def from_point(
        cls,
        point: SeekPoint,
        inner: BinaryIO,
        *,
        index_enabled: bool,
        collector: DiagnosticCollector | None,
        index_built: Callable[[], bool],
        limits: DecoderLimits,
        reported_checks: set[int],
        natives: Natives = IN_PROCESS,
        walk_blocks: bool = False,
        usage: ResourceUsageRecorder | None = None,
        filters_off: frozenset[int] = _NO_FILTERS_OFF,
        origin: int = 0,
        segment_start: XzBlockStart | None = None,
        ahead: XzBlockFinder | None = None,
    ) -> XzDecoder:
        """``reported_checks`` is shared by every decoder of one file (see
        :func:`report_unverifiable_check`). ``walk_blocks``: make block points from
        the blocks a decode passes (:class:`_XzBlockWalker`), for a stream that keeps
        restart points but does not read the file's index. ``usage`` is noted each
        stream's dictionary (:meth:`_XzState._note_block_head`); a block resume notes
        none. ``filters_off``: xz filter IDs a block may not run, on both engines
        (:class:`_XzFilterGuard`). ``origin`` is where ``inner`` starts in the file
        (``StreamConfig.source_origin``), added to every offset an error names.
        ``segment_start``: ``inner`` starts with a block salvage found
        (``codecs.segments``), not a stream header, so a decode from offset 0
        resumes there."""

        frame_checks = FrameChecks()
        if (
            segment_start is not None
            and point.state is None
            and point.decompressed_offset == 0
        ):
            point = SeekPoint(0, point.compressed_offset, state=segment_start)

        def on_check(check: int) -> None:
            _note_check(check, frame_checks)
            report_unverifiable_check(check, reported_checks, collector)

        handoff: SeekPoint | None = None
        engine: _XzState | _XzBlockResume | _XzSegmentResume
        if point.state is None:
            engine = _XzState(
                limits,
                on_check,
                # A point with no state past offset 0 is the end of the stream before
                # it (``_progressive_stream_points``), ahead of any Stream Padding:
                # the position decides, since this engine has decoded no stream.
                after_stream=point.compressed_offset > 0,
                start_offset=origin + point.compressed_offset,
                natives=natives,
                walk_blocks=walk_blocks,
                usage=usage,
                filters_off=filters_off,
                ahead=ahead,
            )
        elif isinstance(point.state, XzBlockStart):
            engine = _XzSegmentResume(
                point.compressed_offset,
                point.state,
                inner,
                limits,
                on_check,
                natives,
                filters_off,
            )
        else:
            start: _XzBlockBounds = point.state
            engine = _XzBlockResume(
                start, inner, limits, on_check, natives, filters_off
            )
            handoff = SeekPoint(
                start.stream_decompressed_end, start.stream_compressed_end
            )
        return cls(
            engine,
            inner=inner,
            comp_cursor=point.compressed_offset,
            decomp_cursor=point.decompressed_offset,
            index_enabled=index_enabled,
            collector=collector,
            index_built=index_built,
            limits=limits,
            reported_checks=reported_checks,
            handoff=handoff,
            natives=natives,
            frame_checks=frame_checks,
            walk_blocks=walk_blocks,
            usage=usage,
            filters_off=filters_off,
            origin=origin,
            segment_start=segment_start,
            ahead=ahead,
        )

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> XzDecoder:
        return XzDecoder.from_point(
            point,
            inner,
            index_enabled=self._index_enabled,
            collector=self._collector,
            index_built=self._index_built,
            limits=self._limits,
            reported_checks=self._reported_checks,
            natives=self._natives,
            walk_blocks=self._walk_blocks,
            usage=self._usage,
            filters_off=self._filters_off,
            origin=self._origin,
            segment_start=self._segment_start,
            ahead=self._ahead,
        )

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        try:
            data, units = self._engine.feed(chunk, max_length=max_length)
        except CorruptionError:
            self._failed = True
            raise
        points = self._points_for_units(units) + self._segment_points()
        checked = self._take_checked()
        self._hand_off_if_resume_done()
        return DecodeOut(data, points, checked)

    def _segment_points(self) -> list[SeekPoint]:
        """The blocks a salvaged segment's engine has passed, as seek points."""
        engine = self._engine
        if not isinstance(engine, _XzSegmentResume):
            return []
        state = XzBlockStart(engine._check, engine._walks)
        origin = self._engine_origin
        return [
            SeekPoint(origin + decoded, offset, state=state)
            for decoded, offset in engine.take_points()
        ]

    def _take_checked(self) -> list[tuple[int, int]]:
        """The output ranges whose block checks passed in the last engine call, at
        their offsets in the whole output. An index block resume reports none."""
        take = getattr(self._engine, "take_checked", None)
        if take is None:
            return []
        origin = self._engine_origin
        return [(origin + a, origin + b) for a, b in take()]

    def flush(self) -> DecodeOut:
        try:
            data, units = self._engine.flush()
        except CorruptionError:
            self._failed = True
            raise
        if getattr(self._engine, "truncated", False):
            self._failed = True
            self._pending_error = TruncatedError("XZ data is truncated")
        elif self._handoff is not None and self._engine.is_finished():
            # A guard, not a path DecompressorStream reaches today: feed() hands off as
            # soon as the resume finishes, and flush() runs only once inner is
            # exhausted, which cannot happen before the stream's index that the resume
            # point was read from. Should a resume ever finish here with the hand-off
            # still owed (a seek table that outlived the file it was built from), fail
            # loudly rather than report finished and publish a size that stops short.
            self._pending_error = TruncatedError("XZ data is truncated")
        return DecodeOut(data, self._points_for_units(units), self._take_checked())

    def _hand_off_if_resume_done(self) -> None:
        """Continue sequentially past the stream once ``_XzBlockResume`` has finished.

        A finished resume has already dropped the rest of the chunk it was fed, so
        moving ``inner`` here cannot hand ``feed`` bytes it is still consuming.
        """
        engine = self._engine
        if (
            self._handoff is None
            and isinstance(engine, _XzSegmentResume)
            and engine.handoff is not None
        ):
            self._handoff = SeekPoint(
                self._engine_origin + engine.output, engine.handoff
            )
        if self._handoff is None or not self._engine.is_finished():
            return
        point = self._handoff
        self._handoff = None
        self._inner.seek(point.compressed_offset)
        self.moved_source = True

        frame_checks = self.frame_checks
        assert frame_checks is not None  # set in __init__

        def on_check(check: int) -> None:
            _note_check(check, frame_checks)
            report_unverifiable_check(check, self._reported_checks, self._collector)

        self._engine = _XzState(
            self._limits,
            on_check,
            after_stream=True,
            start_offset=self._origin + point.compressed_offset,
            natives=self._natives,
            walk_blocks=self._walk_blocks,
            usage=self._usage,
            filters_off=self._filters_off,
        )
        if self._stops_at_units:
            self._engine.stop_at_units()
        self._comp_cursor = point.compressed_offset
        self._decomp_cursor = point.decompressed_offset
        self._engine_origin = point.decompressed_offset

    @property
    def damaged_unit_bit(self) -> int | None:
        """Once a decode raised on damage, the source bit where the xz unit that
        failed starts: the block (or stream header) liblzma refused, found from the
        blocks walked ahead of it (:func:`_failed_block`). ``None`` before any
        damage, and when the walk gave up. Salvage searches for the next segment
        from there (``codecs.segments``)."""
        unit = self._resolve_failed()
        return None if unit is None else 8 * unit.offset

    @property
    def damaged_unit_offset(self) -> int | None:
        """The decoded offset where the unit :attr:`damaged_unit_bit` names starts,
        in this decoder's output offsets."""
        unit = self._resolve_failed()
        return None if unit is None else unit.decoded

    def _resolve_failed(self) -> FailedUnit | None:
        if not self._failed:
            return None
        if self._resolved:
            return self._failed_unit
        unit: FailedUnit | None = getattr(self._engine, "failed", None)
        if unit is None:
            self._resolved = True
            return None
        if isinstance(self._engine, _XzState):
            # Its offsets count from the file, ``origin`` included.
            unit = unit.moved(-self._origin, 0)
        unit = unit.moved(0, self._engine_origin)
        if unit.pending and unit.check is not None:
            # Reads the source: a read that raises leaves the question open.
            unit = self._settle(unit)
        self._failed_unit = unit
        self._resolved = True
        return unit

    def _settle(self, unit: FailedUnit) -> FailedUnit:
        """Decode the blocks ``unit.pending`` names alone, in order: the first that
        fails is the unit that failed; when all pass, what follows the last does."""
        check = unit.check
        assert check is not None
        inner = self._inner
        saved = inner.tell()

        def read_at(offset: int, size: int) -> bytes:
            inner.seek(offset)
            return inner.read(size)

        offset, decoded = unit.offset, unit.decoded
        try:
            for start, data_end, end, decoded_end in unit.pending:
                verdict, _fed, _out = decode_one_block(
                    read_at,
                    start,
                    data_end,
                    check,
                    limits=self._limits,
                    natives=self._natives,
                )
                if verdict != "pass":
                    break
                offset, decoded = end, decoded_end
        finally:
            inner.seek(saved)
        return FailedUnit(offset, decoded, check)

    @property
    def finished(self) -> bool:
        return self._engine.is_finished() and not getattr(
            self._engine, "truncated", False
        )

    @property
    @override
    def trailing_bytes(self) -> int | None:
        # Only the sequential engine meets the end of the data; a block resume hands
        # off to one before then.
        return getattr(self._engine, "trailing_bytes", None)

    @property
    @override
    def input_after_end(self) -> bool:
        # Further streams and stream padding are part of the xz data, so they are not
        # input after its end: 7-Zip reads them in a ZIP member too.
        return getattr(self._engine, "input_after_end", False)

    @property
    @override
    def needs_input(self) -> bool:
        return self._engine.needs_input

    def _points_for_units(self, units: list[_StreamUnit]) -> list[SeekPoint]:
        # Only _XzState reports finished streams; _XzBlockResume never does.
        if not units:
            return []
        return self._progressive_stream_points(units)

    def _progressive_stream_points(
        self, new_streams: list[_StreamUnit]
    ) -> list[SeekPoint]:
        points: list[SeekPoint] = []
        for unit in new_streams:
            decompressed_size = unit.decompressed_size
            compressed_size = unit.compressed_size
            stream_comp_start = self._comp_cursor
            stream_decomp_start = self._decomp_cursor
            stream_comp_end = stream_comp_start + compressed_size
            emitted_stream_start = False
            if unit.walked is not None and not self._index_enabled:
                emitted_stream_start = self._walked_points(
                    unit, stream_comp_start, stream_decomp_start, points
                )
            if (
                self._index_enabled
                and not self._index_built()
                and self._inner.seekable()
            ):
                saved_pos = self._inner.tell()
                try:
                    thinned: list[bool] = []
                    blocks = _read_xz_index_backwards(
                        self._inner,
                        stream_comp_end,
                        stop_at=stream_comp_start,
                        start_decompressed_offset=stream_decomp_start,
                        on_thinned=functools.partial(thinned.append, True),
                        origin=self._origin,
                    )
                    if thinned:
                        emit_index_thinned(
                            self._collector, "xz", "per_stream", units="blocks"
                        )
                    emitted_stream_start = _add_block_points(
                        blocks, stream_decomp_start, points
                    )
                except CorruptionError as e:
                    message = (
                        "XZ per-stream backward scan failed; block-level seek points for "
                        f"this stream will not be available: {e}"
                    )
                    resolve_collector(self._collector).emit(
                        code=DiagnosticCode.SEEK_INDEX_DEGRADED,
                        message=message,
                        context=SeekIndexContext(
                            codec="xz",
                            scan="per_stream",
                            error_type=type(e).__name__,
                        ),
                        logger=logger,
                    )
                finally:
                    self._inner.seek(saved_pos)
            # Only emit a state=None stream-start placeholder when we have no block
            # info yet *and* the index is not already populated (a prior SEEK_END /
            # try_get_size build_index would already hold the richer block point).
            if (
                stream_decomp_start > 0
                and not emitted_stream_start
                and not self._index_built()
            ):
                points.append(
                    SeekPoint(stream_decomp_start, stream_comp_start, state=None)
                )
            self._comp_cursor = stream_comp_end
            self._decomp_cursor += decompressed_size
        return points

    def _walked_points(
        self,
        unit: _StreamUnit,
        stream_comp_start: int,
        stream_decomp_start: int,
        points: list[SeekPoint],
    ) -> bool:
        """Add a point per block the walk found; whether one is the stream's start."""
        walked = unit.walked
        assert walked is not None
        if walked.thinned:
            emit_index_thinned(self._collector, "xz", "forward_walk", units="blocks")
        header = stream_comp_start + walked.padding
        blocks = [
            _XzBlockBounds(
                compressed_start=header + block.compressed_start,
                decompressed_start=stream_decomp_start + block.decompressed_start,
                unpadded_size=block.unpadded_size,
                uncompressed_size=block.uncompressed_size,
                check=walked.check,
                blocks_end=header + walked.blocks_end,
                stream_decompressed_end=stream_decomp_start + unit.decompressed_size,
                stream_compressed_end=stream_comp_start + unit.compressed_size,
            )
            for block in walked.blocks
        ]
        return _add_block_points(blocks, stream_decomp_start, points)

    @override
    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]:
        return build_index_backwards(
            inner,
            last_known,
            functools.partial(_read_xz_index_backwards, origin=self._origin),
            lambda b: SeekPoint(b.decompressed_start, b.compressed_start, state=b),
            "XZ backwards index scan failed; falling back to sequential decompression. "
            "Reason: %s",
            codec_name="xz",
            collector=self._collector,
            # Zero-uncompressed_size blocks share a decompressed_start with the next
            # real block; they are never useful seek targets and must not collide.
            include_block=lambda b: b.uncompressed_size > 0,
            empty_is_whole=True,
        )


def XzDecompressorStream(
    path: str | os.PathLike[str] | BinaryIO,
    *,
    collector: DiagnosticCollector | None = None,
    seekable: bool = True,
    decoder_limits: DecoderLimits = DecoderLimits(),
    report_trailing_data: bool = False,
    refuse_input_after_end: bool = False,
    initial_index: PrebuiltIndex | None = None,
    natives: Natives = IN_PROCESS,
    file_index: bool = True,
    usage: ResourceUsageRecorder | None = None,
    filters_off: frozenset[int] = _NO_FILTERS_OFF,
    source_origin: int = 0,
    ahead: XzBlockFinder | None = None,
) -> DecompressorStream:
    """Seekable XZ decompressor backed by stdlib ``lzma``.

    ``decoder_limits`` caps the dictionary each block header declares (see
    :func:`new_capped_decompressor`); it defaults to the public default, not to no cap.
    ``usage`` is the reader's recorder, noted each stream's dictionary.
    ``filters_off`` (:func:`xz_filters_off`): a block whose header declares one of
    these filters raises ``UnsupportedFeatureError`` before liblzma decodes it.
    ``initial_index`` is an index scan already made over the same source, used in
    place of a second one (see :class:`PrebuiltIndex`).
    ``ahead`` decodes the blocks on threads (``xz_ahead``).

    ``stream_cell`` late-binds the constructed stream: the ``index_built`` closure
    that ``make_decoder`` passes to each :class:`XzDecoder` reads the stream's
    ``_index_built`` through it. Fine for XZ; when another indexed codec needs the
    same, prefer an explicit seek-table / index-state handle passed into
    ``make_decoder`` rather than another private-attr cell.
    """
    stream_cell: list[DecompressorStream | None] = [None]
    reported_checks: set[int] = set()

    def make_decoder(point: SeekPoint, inner: BinaryIO) -> XzDecoder:
        def index_built() -> bool:
            stream = stream_cell[0]
            assert stream is not None
            return stream._index_built

        return XzDecoder.from_point(
            point,
            inner,
            # The per-stream backward scan reads the file's index too. Without it, a
            # stream that keeps restart points finds its blocks as it decodes them.
            index_enabled=seekable and file_index,
            walk_blocks=seekable and not file_index,
            collector=collector,
            index_built=index_built,
            limits=decoder_limits,
            reported_checks=reported_checks,
            natives=natives,
            usage=usage,
            filters_off=filters_off,
            origin=source_origin,
            ahead=ahead,
        )

    stream = DecompressorStream(
        path,
        make_decoder=make_decoder,
        collector=collector,
        codec_name="xz",
        seekable=seekable,
        report_trailing_data=report_trailing_data,
        refuse_input_after_end=refuse_input_after_end,
        initial_index=initial_index,
        file_index=file_index,
        source_origin=source_origin,
        block_finder=ahead,
    )
    stream_cell[0] = stream
    return stream


# --- the detection probe's bounded decode --------------------------------------------

# Compressed bytes the probe decode reads at a time.
_HEAD_READ_SIZE = 4096
# The xz filters a probe decodes ahead of LZMA2: delta and the BCJ filters Python's
# ``lzma`` can build for a raw decoder (ARM64 and RISC-V it cannot).
_HEAD_BCJ_FILTERS = frozenset(
    {
        lzma.FILTER_X86,
        lzma.FILTER_POWERPC,
        lzma.FILTER_IA64,
        lzma.FILTER_ARM,
        lzma.FILTER_ARMTHUMB,
        lzma.FILTER_SPARC,
    }
)


def _check_size(check: int) -> int:
    """Bytes of a block's check field for a stream's check ID (xz spec §3.4)."""
    return 0 if check == 0 else 4 << ((check - 1) // 3)


def _lzma2_dictionary(code: int) -> int:
    """The dictionary an LZMA2 properties byte declares (xz spec §5.3.1)."""
    if code > 40:
        raise CorruptionError(f"XZ LZMA2 dictionary byte {code} is over 40")
    if code == 40:
        return 0xFFFFFFFF
    return (2 | (code & 1)) << (code // 2 + 11)


# The largest xz block header: its size byte counts 4-byte units, 1024 bytes at most.
BLOCK_HEADER_MAX = 1024


def first_block_dictionary(head: bytes) -> tuple[bool, int | None]:
    """What the first block header of an xz stream declares, from ``head``, the bytes
    after the stream header: whether ``head`` holds enough to tell, and the LZMA2
    dictionary (``None`` for the index, which a stream with no block starts with, or
    a header that does not parse here)."""
    if not head:
        return False, None
    if head[0] == 0:
        return True, None
    size = (head[0] + 1) * 4
    if len(head) < size:
        return False, None
    return True, _block_dictionary(head[:size])


def _block_dictionary(header: bytes) -> int | None:
    """The LZMA2 dictionary the block header ``header`` declares, or ``None`` when
    the header does not parse here. Its CRC is not checked: liblzma checks it, and
    refuses the block, before it decodes anything."""
    try:
        chain = _head_filter_chain(header, None, None)
    except (ArchiveyError, IndexError):
        return None
    return chain[-1].get("dict_size") if chain else None


def _head_filter_chain(
    header: bytes,
    read_bound: int | None,
    limits: DecoderLimits | None,
    filters_off: frozenset[int] = _NO_FILTERS_OFF,
) -> list[dict[str, int]]:
    """The raw filter chain a block header declares, its LZMA2 dictionary clamped.

    ``header`` is the whole block header, CRC included and already checked. Delta and
    the BCJ filters are kept as declared; only the LZMA2 dictionary changes, to
    :func:`~archivey.internal.config.probe_lzma_dictionary`, or stays as declared
    with no ``read_bound``. A chain this cannot build raises
    ``UnsupportedFeatureError``, which the probe reads as "can't tell". The clamped
    dictionary, which is what liblzma reserves, is checked against ``limits``; with no
    ``limits`` (reading a declaration, not building a decoder) it is not checked.
    A filter in ``filters_off`` raises the policy's ``UnsupportedFeatureError``, which
    the probe reads as "can't tell" too.
    """
    filters = _block_filters(header)
    last = len(filters) - 1
    chain: list[dict[str, int]] = []
    for index, (filter_id, props) in enumerate(filters):
        if filter_id in filters_off:
            raise filter_refusal(filter_id)
        props_size = len(props)
        if index == last and filter_id == lzma.FILTER_LZMA2 and props_size == 1:
            declared = _lzma2_dictionary(props[0])
            dict_size = probe_lzma_dictionary(declared, read_bound)
            if limits is not None:
                check_decoder_memory(
                    dict_size,
                    limits=limits,
                    what="the LZMA2 dictionary a detection probe reserves",
                    counted_from=probe_dictionary_origin(declared),
                )
            chain.append({"id": lzma.FILTER_LZMA2, "dict_size": dict_size})
        elif index < last and filter_id == lzma.FILTER_DELTA and props_size == 1:
            chain.append({"id": lzma.FILTER_DELTA, "dist": props[0] + 1})
        elif index < last and filter_id in _HEAD_BCJ_FILTERS and props_size in (0, 4):
            bcj: dict[str, int] = {"id": filter_id}
            if props_size:
                bcj["start_offset"] = int.from_bytes(props, "little")
            chain.append(bcj)
        else:
            raise UnsupportedFeatureError(
                f"XZ filter {filter_id:#x} at position {index} of the chain is not "
                "decoded by the detection probe"
            )
    return chain


class _HeadInput:
    """The compressed input of :func:`_decode_xz_head`: bytes read ahead, then ``read``."""

    def __init__(self, read: Callable[[int], bytes]) -> None:
        self._read = read
        self.pending = bytearray()

    def fill(self, n: int) -> bool:
        """Hold at least ``n`` bytes; ``False`` when the input ends first."""
        while len(self.pending) < n:
            chunk = self._read(max(n - len(self.pending), _HEAD_READ_SIZE))
            if not chunk:
                return False
            self.pending.extend(chunk)
        return True

    def take(self, n: int) -> bytes:
        if not self.fill(n):
            raise TruncatedError(truncated_message("XZ"))
        taken = bytes(self.pending[:n])
        del self.pending[:n]
        return taken

    def take_all(self) -> bytes:
        """Everything held, or the next read when nothing is; truncated at the end."""
        if not self.pending and not self.fill(1):
            raise TruncatedError(truncated_message("XZ"))
        taken = bytes(self.pending)
        self.pending.clear()
        return taken


# An index byte translated through this: ``E`` where it ends an MBI (high bit clear),
# ``C`` where the MBI continues.
_MBI_ENDS = bytes.maketrans(bytes(range(256)), b"E" * 0x80 + b"C" * 0x80)
# An MBI is at most 9 bytes, so 9 continuation bytes in a row are corrupt.
_MBI_TOO_LONG = b"C" * 9


def _mbi_marks(data: bytearray) -> bytearray:
    """``data`` translated through ``_MBI_ENDS``."""
    return data.translate(_MBI_ENDS)


def _skip_index_and_footer(source: _HeadInput) -> None:
    """Consume a stream's index (its 0x00 indicator already taken) and its footer.

    Only the index's own record count says where it ends, so the records are walked:
    each is two MBIs, and only where they end matters, not their values. MBI ends are
    counted a slice at a time, never wider than the MBIs still to end, since each MBI
    takes at least one byte: a slice never reaches past the index, so a short index
    costs a scan of its own bytes, and a count no input can hold costs one pass over
    the bytes the probe may read before it runs into the end of the input and is
    truncated. Any 9 bytes in a row end an MBI, so a slice as wide as ``left`` ends at
    least a ninth of them: the slices per index grow with the logarithm of its count
    (plus one per read), not with the count. The index CRC32 and the footer magic are
    checked.
    """
    crc = zlib.crc32(b"\x00")
    length = 1

    def consume(n: int) -> bytes:
        nonlocal crc, length
        data = source.take(n)
        crc = zlib.crc32(data, crc)
        length += n
        return data

    def vli() -> int:
        value = 0
        for i in range(9):
            byte = consume(1)[0]
            value |= (byte & 0x7F) << (7 * i)
            if not byte & 0x80:
                return value
        raise CorruptionError("XZ index MBI exceeds 9 bytes")

    left = vli() * 2  # MBIs still to end: unpadded and uncompressed size per record
    run = 0  # continuation bytes since the last MBI ended
    while left:
        if not source.pending and not source.fill(1):
            raise TruncatedError(truncated_message("XZ"))
        # ``left`` MBIs take at least ``left`` bytes: this slice is all index.
        marks = _mbi_marks(source.pending[:left])
        if _MBI_TOO_LONG in b"C" * run + marks:
            raise CorruptionError("XZ index MBI exceeds 9 bytes")
        last_end = marks.rfind(b"E")
        run = run + len(marks) if last_end < 0 else len(marks) - 1 - last_end
        left -= marks.count(b"E")
        consume(len(marks))
    padding = consume(-length % 4)
    if any(padding):
        raise CorruptionError("XZ index padding is not zero")
    (stored,) = struct.unpack("<I", source.take(4))
    if crc & 0xFFFFFFFF != stored:
        raise CorruptionError("XZ index CRC32 mismatch")
    if source.take(_STREAM_FOOTER_SIZE)[-2:] != _XZ_FOOTER_MAGIC:
        raise CorruptionError("XZ stream footer magic not found")


def _starts_next_stream(source: _HeadInput) -> bool:
    """Skip stream padding (zeros, four at a time); whether another stream follows.

    ``False`` at the end of the input, and at bytes that start no stream: what follows
    the last stream is the open's business (``ARCHIVE_TRAILING_DATA``), not the probe's.
    """
    while source.fill(4) and source.pending[:4] == b"\x00\x00\x00\x00":
        del source.pending[:4]
    return source.fill(6) and source.pending[:6] == _XZ_STREAM_MAGIC


def _decode_xz_head(
    read: Callable[[int], bytes],
    size: int,
    natives: Natives = IN_PROCESS,
    limits: DecoderLimits = DecoderLimits(),
    filters_off: frozenset[int] = _NO_FILTERS_OFF,
) -> bytes:
    """Up to ``size`` bytes of the xz data ``read`` returns, its dictionaries clamped.

    Each block is decoded raw, with the filter chain its header declares and the LZMA2
    dictionary clamped to what ``size`` bytes of output need (see
    :func:`_head_filter_chain`). Stream header, block header and index CRCs are
    checked; a block's check is not, since a bounded read rarely reaches it. Past a
    stream's index the walk goes on through stream padding into the next stream, as
    ``XzDecoder`` does, and stops at ``size`` bytes or at the end of the xz data.
    """
    source = _HeadInput(read)
    check = _parse_xz_header(source.take(STREAM_HEADER_SIZE))
    out = bytearray()
    while len(out) < size:
        first = source.take(1)
        if first == b"\x00":  # the index indicator: this stream has no more blocks
            _skip_index_and_footer(source)
            if not _starts_next_stream(source):
                break
            check = _parse_xz_header(source.take(STREAM_HEADER_SIZE))
            continue
        header = first + source.take(first[0] * 4 + 3)
        (stored,) = struct.unpack_from("<I", header, len(header) - 4)
        if zlib.crc32(header[:-4]) & 0xFFFFFFFF != stored:
            raise CorruptionError("XZ block header CRC32 mismatch")
        dec = natives.lzma_decompressor(
            format=lzma.FORMAT_RAW,
            filters=_head_filter_chain(header, size, limits, filters_off),
        )
        fed = 0
        try:
            while not dec.eof and len(out) < size:
                data = b""
                if dec.needs_input:
                    data = source.take_all()
                    fed += len(data)
                out += dec.decompress(data, size - len(out))
            if not dec.eof:
                break  # ``size`` reached inside the block
            unused = dec.unused_data
        finally:
            release_decoder(dec)
        source.pending[:0] = unused
        compressed = len(header) + fed - len(unused)
        source.take(-compressed % 4 + _check_size(check))  # block padding, then check
    return bytes(out)


def open_xz_head(
    source: BinaryIO,
    size: int,
    natives: Natives = IN_PROCESS,
    limits: DecoderLimits = DecoderLimits(),
    *,
    filters_off: frozenset[int] = _NO_FILTERS_OFF,
) -> BinaryIO:
    """The first ``size`` bytes an xz source decodes to, for a detection probe.

    liblzma reserves the dictionary a block header declares, up to 4 GiB, when its
    xz decoder reads that header; a probe reading 512 bytes needs 4 KiB of it. So
    this decodes each block raw with the dictionary clamped instead
    (``StreamConfig.probe_read_bound``), which gives the same bytes. The stream ends
    at ``size``. ``source`` is the probe's bounded reader: nothing here limits how
    much input a block reads to reach ``size`` bytes.
    """
    return io.BytesIO(_decode_xz_head(source.read, size, natives, limits, filters_off))
