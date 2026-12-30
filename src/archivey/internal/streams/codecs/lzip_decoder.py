"""Seekable lzip decoder for :class:`~.decompressor_stream.DecompressorStream`.

Opened via :class:`~.codecs.LzipCodec` / ``open_codec_stream(Codec.LZIP, …)``.
Pure-stdlib over Python's ``lzma`` module.

lzip format (per the lzip manual): a file is a sequence of one or more *members* that may
be concatenated freely. Each member carries its own sizes in a 20-byte trailer (the
"distributed index"), enabling random access without a separate index.

  Per member:
    Header  (6 bytes):  magic b"LZIP"(4) + version(1; only 1 is read, see below) +
                        coded_dict(1; dict_size = 1 << (coded_dict & 0x1F), exp 12-29)
    LZMA1 data:         raw LZMA1 with an end-of-stream marker, fixed lc=3,lp=0,pb=2.
                        The 13-byte LZMA_ALONE header is absent and synthesised here.
    Trailer (20 bytes): crc32(4 LE) + data_size(8 LE) + member_size(8 LE)

Version 0 (lzip before 1.0, with a 12-byte trailer and no member size) and any later
version are refused with :class:`UnsupportedFeatureError` by the forward decoder, and
by the backward index walk at each member header it reaches. A full ``LZIP`` magic
always starts a member, so a version-0 member after a version-1 one is refused too,
not read past as trailing data, as ``lzip`` itself reports "Version 0 member format
not supported" for it. The walk cannot reach a real version-0 member strictly
between two version-1 members; it fails as corrupt there, the seek index degrades,
and the forward decoder refuses the member (:func:`_iter_trailers_backwards`).

Spec: https://www.nongnu.org/lzip/manual/lzip_manual.html#File-format
"""

from __future__ import annotations

import functools
import itertools
import lzma
import os
import re
import struct
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO

from archivey.exceptions import (
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.config import (
    DecoderLimits,
    check_decoder_memory,
    probe_dictionary_origin,
    probe_lzma_dictionary,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.hashing import crc32_combine
from archivey.internal.overrides import override
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.streams.codecs.isolated import IN_PROCESS, Natives
from archivey.internal.streams.codecs.lzip_ahead import (
    HEADER_SIZE,
    MAGIC,
    TRAILER_SIZE,
    LzipMemberFinder,
    alone_header,
)
from archivey.internal.streams.codecs.xz_decoder import lzma_error_to_archivey
from archivey.internal.streams.decompressor_stream import (
    TRAILING_DATA_CANDIDATES,
    TRAILING_DATA_SEARCH,
    BaseDecoder,
    DecodeOut,
    DecompressorStream,
    SeekPoint,
    SpacedCollector,
    StreamChecksumError,
    build_index_backwards,
    damaged_stream_error,
    near_stream_magic,
    release_decoder,
)
from archivey.terminal import quoted

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.streams.block_ahead import BlockJobs

_VERSION = 1
# The trailer's last field, the member size.
_SIZE_FIELD = 8


def _check_version(header: bytes, offset: int) -> None:
    """Refuse a member header, magic already matched, whose version is not 1.

    A header shorter than :data:`HEADER_SIZE` is not checked, even when it holds the
    version byte: it is a cut-off member, and the forward decoder, which never starts a
    member from fewer bytes, reports it as truncated. The caller reports it the same way.
    """
    if len(header) >= HEADER_SIZE and header[4] != _VERSION:
        raise UnsupportedFeatureError(
            f"Unsupported lzip version {header[4]} in the member at offset {offset}: "
            f"only version {_VERSION} is read; a damaged header reads the same way"
        )


@dataclass(slots=True)
class _MemberBounds:
    compressed_start: int
    decompressed_start: int
    compressed_size: int
    decompressed_size: int

    @property
    def decompressed_end(self) -> int:
        return self.decompressed_start + self.decompressed_size


def _member_ends_at(
    stream: BinaryIO, end: int, stop_at: int, window: bytes = b"", base: int = 0
) -> bool:
    """Whether a member's trailer ends at ``end``: its size leads back to a header.

    Any version counts, so a member archivey does not read is still found as a member
    and refused by the walk (:func:`_check_version`), not taken for trailing data.

    ``window`` holds the source's bytes from ``base``; bytes it covers are not read
    again.
    """
    if end - stop_at < HEADER_SIZE + TRAILER_SIZE:
        return False
    if end - TRAILER_SIZE >= base and end <= base + len(window):
        trailer = window[end - TRAILER_SIZE - base : end - base]
    else:
        stream.seek(end - TRAILER_SIZE)
        trailer = stream.read(TRAILER_SIZE)
    if len(trailer) < TRAILER_SIZE:
        return False
    member_size = int.from_bytes(trailer[12:20], "little")
    start = end - member_size
    if member_size < HEADER_SIZE + TRAILER_SIZE or start < stop_at:
        return False
    if base <= start and start + len(MAGIC) <= base + len(window):
        header = window[start - base : start - base + len(MAGIC)]
    else:
        stream.seek(start)
        header = stream.read(len(MAGIC))
    return header == MAGIC


def _data_end(stream: BinaryIO, file_size: int, stop_at: int, origin: int = 0) -> int:
    """Where the lzip data ends: ``file_size``, or the last member before trailing data.

    ``origin`` is where ``stream`` starts in the file, added to the offsets errors name.

    The lzip manual allows data after the last member (§7), and ``lzip`` finds the
    last member the same way: the latest trailer, within the final
    :data:`TRAILING_DATA_SEARCH` bytes, whose member size leads back to a member
    header. A member size is below the file size, so its high bytes are zero, and it is
    not zero, so one of its bytes is not: a trailer ends at most 7 bytes past the
    start of a run of zeros, and never deeper inside one. Each run of zeros therefore
    gives at most a few candidate ends, however long it is, and at most
    :data:`TRAILING_DATA_CANDIDATES` of them are tried in all. The forward decoder
    reports the appended bytes when a read reaches them.

    A member immediately followed by the lzip magic is not the last one: the forward
    decoder starts a member there, so the later member's trailer is damaged. That is
    corruption, not appended data, and is raised so the last member is never dropped
    from the size and the seek range. The magic must follow at once, with no padding
    skipped first as xz does: lzip has no stream padding, and the forward decoder
    treats zeros after a member as the end of the data, so a member behind zeros is
    trailing data on both paths. A member there whose version is not 1 is refused as
    unsupported (:func:`_check_version`), as the forward decoder refuses it, before its
    trailer is judged: a version-0 trailer has no member size, so it is never found.
    A magic damaged in a few places (:func:`near_stream_magic`) after the member is
    corruption too, as the forward decoder finds it, and as ``lzip`` reports it.
    """
    if _member_ends_at(stream, file_size, stop_at):
        return file_size
    base = max(stop_at, file_size - TRAILING_DATA_SEARCH)
    stream.seek(base)
    window = stream.read(file_size - base)
    high_zeros = max(1, 8 - (file_size.bit_length() + 7) // 8)

    def candidate_ends() -> Iterator[int]:
        # Runs are found in the reversed window, so the latest comes first and a long
        # run is one match rather than one step per byte.
        for run in re.finditer(b"\x00{%d,}" % high_zeros, window[::-1]):
            start, stop = len(window) - run.end(), len(window) - run.start()
            last = min(stop, start + _SIZE_FIELD - 1)
            yield from range(last, start + high_zeros - 1, -1)

    for end in itertools.islice(candidate_ends(), TRAILING_DATA_CANDIDATES):
        if _member_ends_at(stream, base + end, stop_at, window, base):
            if window[end : end + len(MAGIC)] == MAGIC:
                _check_version(window[end : end + HEADER_SIZE], origin + base + end)
                raise CorruptionError(
                    f"Lzip member starting at offset {origin + base + end} has no valid "
                    "trailer at the end of the file"
                )
            if near_stream_magic(window[end : end + len(MAGIC)], MAGIC):
                raise damaged_stream_error(origin + base + end)
            return base + end
    raise CorruptionError(
        "Lzip trailer not found at the end of the file or in the "
        f"{len(window)} bytes before it (at most {TRAILING_DATA_CANDIDATES} "
        "candidates tried)"
    )


def _iter_trailers_backwards(
    stream: BinaryIO, file_size: int, stop_at: int = 0, origin: int = 0
) -> Iterator[tuple[int, int, int, int]]:
    """Yield ``(compressed_start, data_size, member_size, crc32)`` from the last member back.

    Reads only trailers and the 6-byte header at each computed member start — no
    decompression. The magic check catches a corrupt ``member_size`` before it cascades
    into wrong offsets for every earlier member. Data after the last member is looked
    past (:func:`_data_end`). A member whose version is not 1 raises
    :class:`UnsupportedFeatureError`: at each member start, after the last member
    (:func:`_data_end`), and first at ``stop_at``, since a version-0 trailer has no
    member size and the walk could not reach that member from its end.

    A real version-0 member strictly between two version-1 members is reached by none
    of those checks: the walk reads the end of its LZMA data and its 12-byte trailer as
    a 20-byte trailer, and fails on the member size it finds there with
    :class:`CorruptionError`. That error degrades the seek index
    (:func:`build_index_backwards`), so a seek falls back to the sequential read, and
    the forward decoder refuses the member. A seek therefore never skips it, but the
    error from this walk is corruption, not the version.

    ``origin`` is where ``stream`` starts in the file, added to the offsets errors name.
    """
    stream.seek(stop_at)
    header = stream.read(HEADER_SIZE)
    if header[:4] == MAGIC:
        _check_version(header, origin + stop_at)
    compressed_end = _data_end(stream, file_size, stop_at, origin)
    while compressed_end > stop_at:
        if compressed_end < TRAILER_SIZE:
            raise CorruptionError("Lzip file is too small to contain a valid trailer")
        stream.seek(compressed_end - TRAILER_SIZE)
        trailer = stream.read(TRAILER_SIZE)
        if len(trailer) < TRAILER_SIZE:
            raise CorruptionError("Lzip file truncated during backward index scan")
        crc32, data_size, member_size = struct.unpack_from("<IQQ", trailer, 0)
        if member_size < HEADER_SIZE + TRAILER_SIZE:
            raise CorruptionError(
                f"Lzip member_size {member_size} in trailer is too small to be valid"
            )
        compressed_start = compressed_end - member_size
        if compressed_start < 0:
            raise CorruptionError(
                f"Lzip member_size {member_size} exceeds remaining file size"
            )
        stream.seek(compressed_start)
        header = stream.read(HEADER_SIZE)
        if header[:4] != MAGIC:
            raise CorruptionError(
                "Lzip magic not found at expected member start "
                f"{origin + compressed_start} "
                f"(got {quoted(header[:4].decode('ascii', 'surrogateescape'))}); "
                "member_size in trailer may be corrupt"
            )
        _check_version(header, origin + compressed_start)
        yield compressed_start, int(data_size), int(member_size), int(crc32)
        compressed_end = compressed_start


def _read_index_backwards(
    stream: BinaryIO,
    file_size: int,
    stop_at: int = 0,
    start_decompressed_offset: int = 0,
    on_thinned: Callable[[], None] | None = None,
    origin: int = 0,
) -> list[_MemberBounds]:
    """Build the member index by scanning trailers backwards (no decompression).

    ``origin`` is where ``stream`` starts in the file, added to the offsets errors name
    (``StreamConfig.source_origin``).

    A member can be as small as 26 bytes, so the members kept are thinned
    (:class:`SpacedCollector`) once there are more than the seek-table cap; the last
    member is always kept, so the total size stays exact. Callers that need only totals
    use :func:`peek_index_summary`, which folds the walk and keeps nothing.
    """
    # Each entry is (decompressed distance from member start to the end, trailer).
    # Walking backwards that distance only grows, which is what the collector needs.
    kept: SpacedCollector[tuple[int, tuple[int, int, int, int]]] = SpacedCollector(
        lambda e: e[0]
    )
    total = 0
    for entry in _iter_trailers_backwards(stream, file_size, stop_at, origin):
        total += entry[1]
        kept.add((total, entry))
    if kept.thinned and on_thinned is not None:
        on_thinned()
    end = start_decompressed_offset + total
    return [
        _MemberBounds(comp_start, end - dist, comp_size, decomp_size)
        for dist, (comp_start, decomp_size, comp_size, _crc) in reversed(kept.items)
    ]


def last_member_is_the_whole_file(stream: BinaryIO, file_size: int) -> bool:
    """Whether the last lzip member starts at offset 0, read from its trailer.

    Reads the last 20 bytes only when they hold a plausible trailer, so on a remote
    source a multi-member file costs no more requests than a single-member one
    (fsspec-integration design D1): a member size equal to the file size is one
    member, a smaller valid one is an earlier member. Anything else (data appended
    after the last member, damage) falls back to the first step of the full walk,
    which looks past appended data and checks the member's header. A wrong "earlier
    member" answer only leaves the size unknown; the forward decoder still checks
    every member.
    """
    if file_size >= TRAILER_SIZE:
        stream.seek(file_size - TRAILER_SIZE)
        trailer = stream.read(TRAILER_SIZE)
        if len(trailer) == TRAILER_SIZE:
            member_size = int.from_bytes(trailer[12:20], "little")
            if member_size == file_size:
                return True
            if HEADER_SIZE + TRAILER_SIZE <= member_size < file_size:
                return False
    for start, _data_size, _member_size, _crc in _iter_trailers_backwards(
        stream, file_size
    ):
        return start == 0
    return True


def peek_index_summary(stream: BinaryIO, file_size: int) -> tuple[int, int]:
    """One backward index scan → ``(total_decompressed_size, combined_crc32)``.

    Folds each trailer into a running suffix total as the walk goes, so the listing-time
    probe holds no per-member state however many members the file declares.
    """
    total = 0
    crc = 0
    for _start, data_size, _member_size, member_crc in _iter_trailers_backwards(
        stream, file_size
    ):
        # Walking backwards, the member goes in front of the suffix combined so far. An
        # empty member contributes nothing, whatever CRC its trailer claims.
        if data_size:
            crc = crc32_combine(member_crc, crc, total)
            total += data_size
    return total, crc


class _LzipState:
    """Streaming state machine for multi-member lzip decompression.

    Cycles per member: NEED_HEADER → IN_MEMBER → NEED_TRAILER → NEED_HEADER, with TAKEN
    for IN_MEMBER when a thread decoded the member (``ahead``). ``feed`` and
    ``flush`` return ``(decompressed_bytes, completed_members)`` where each completed
    member is ``(decompressed_size, compressed_size)``.
    """

    _NEED_HEADER = 0
    _IN_MEMBER = 1
    _NEED_TRAILER = 2
    _TAKEN = 3

    def __init__(
        self,
        limits: DecoderLimits,
        offset: int,
        read_bound: int | None = None,
        natives: Natives = IN_PROCESS,
        usage: ResourceUsageRecorder | None = None,
        *,
        one_member: bool = False,
        ahead: LzipMemberFinder | None = None,
    ) -> None:
        # The members decoded on threads (``lzip_ahead``), and the output of the one
        # taken that was not given out yet.
        self._ahead = ahead
        self._jobs = None if ahead is None else ahead.jobs
        self._ready = memoryview(b"")
        self._limits = limits
        self._read_bound = read_bound
        self._natives = natives
        self._usage = usage
        # File offset of the current member's header, for error messages.
        self._comp_offset = offset
        self._state = self._NEED_HEADER
        self._buf = bytearray()
        self._dec: Decompressor | None = None
        self._crc = 0
        self._member_size = 0
        # Compressed bytes of the current member consumed so far, header included; the
        # trailer's member_size is checked against it (plus the trailer) in
        # _verify_trailer, because LzipDecoder uses member_size as a seek offset.
        self._member_comp_size = 0
        self._finished = False
        self._members_seen = 0
        # End after the first member, without looking at what follows it.
        self._one_member = one_member
        # Where the current member starts, in the source and in the output, counted from
        # this state's start.
        self.member = (0, 0)
        # The current member's decode failed.
        self.failed = False
        self.truncated = False
        # Bytes fed past the last member that start no further one (see Decoder).
        self.trailing_bytes: int | None = None

    def feed(
        self, data: bytes, max_length: int = -1
    ) -> tuple[bytes, list[tuple[int, int]]]:
        if self._finished:
            if self.trailing_bytes is None:
                self._end_at(data)  # only zeros so far: keep looking
            return b"", []
        self._buf.extend(data)
        try:
            return self._process(max_length=max_length)
        except Exception:
            self.failed = True
            raise
        finally:
            if self._ahead is not None:
                self._ahead.jobs.decoding = len(self._buf)

    def flush(self) -> tuple[bytes, list[tuple[int, int]]]:
        try:
            result = self._flush()
        except Exception:
            self.failed = True
            raise
        self.failed = self.failed or self.truncated
        return result

    def _flush(self) -> tuple[bytes, list[tuple[int, int]]]:
        self._ahead = None  # no more input comes to wait for
        if self._state == self._NEED_HEADER:
            head = bytes(self._buf[:4])
            if self._members_seen == 0:
                # The source ended before a first header. Nothing, or the start of the
                # magic, is a cut-short lzip file; anything else was never one, since
                # trailing data is allowed only *after* a member (lzip spec §7).
                if head != MAGIC[: len(head)]:
                    raise CorruptionError(
                        f"Not a valid lzip file: expected magic {MAGIC!r}, "
                        f"got {quoted(head.decode('ascii', 'surrogateescape'))}"
                    )
                self.truncated = True
                return b"", []
            if head == MAGIC:
                self.truncated = True
                return b"", []
            if near_stream_magic(head, MAGIC):
                raise damaged_stream_error(self._comp_offset)
            self._end_at(bytes(self._buf))
            return b"", []
        out, units = self._process(max_length=-1)
        if self._finished:
            return out, units
        if self._dec is not None and not self._dec.needs_input:
            try:
                more = self._dec.decompress(b"")
                out = out + more
                self._crc = zlib.crc32(more, self._crc) & 0xFFFFFFFF
            except lzma.LZMAError as e:
                # A corrupt tail is what truncation looks like here, so it stays a
                # truncation, as on xz. Any other cause is not damage and is raised.
                # A real member cannot produce one: the properties byte is fixed
                # (``PROPS_BYTE``), the decompressor has no memlimit, and
                # FORMAT_ALONE has no integrity check, so the options, memory and
                # check causes of ``lzma_error_to_archivey`` are out of reach. The
                # arm is kept so a future liblzma cause is not hidden as truncation.
                failure = lzma_error_to_archivey(e, "Error reading Lzip archive")
                if not isinstance(failure, CorruptionError):
                    raise failure from e
        self.truncated = True
        return out, units

    def _end_at(self, rest: bytes) -> None:
        """End the data before ``rest``: bytes after a member that start no further one.

        The lzip manual allows them (§7) and ``lzip`` ignores them unless asked not
        to; archivey reports them. Zeros are padding and pass.
        """
        self._finished = True
        self._buf.clear()
        rest = rest.lstrip(b"\x00")
        if rest:
            self.trailing_bytes = len(rest)

    def is_finished(self) -> bool:
        return self._finished

    def close(self) -> None:
        """Release the current member's decoder, for a decode abandoned part-way."""
        release_decoder(self._dec)
        self._dec = None
        self._ready = memoryview(b"")

    @property
    def needs_input(self) -> bool:
        if self._finished or self._awaited():
            return True
        if self._ready:
            return False
        if self._dec is not None and not self._dec.needs_input:
            return False
        return not self._buf

    def _awaited(self) -> bool:
        """Whether a thread has the member that starts here, and some of its input is
        still to come: it is taken once this has all of it too."""
        if self._ahead is None or self._state != self._NEED_HEADER:
            return False
        end = self._ahead.jobs.end_of(self._comp_offset)
        return end is not None and len(self._buf) < end - self._comp_offset

    def _take_member(self) -> bool:
        """Take the member at this header from the thread that decoded it. The trailer
        is checked as for any other."""
        assert self._ahead is not None
        jobs = self._ahead.jobs
        end = jobs.end_of(self._comp_offset)
        if end is None or (taken := jobs.take(self._comp_offset)) is None:
            return False
        out, self._crc = taken
        self._ready = memoryview(out)
        self._member_size = len(out)
        self._member_comp_size = end - self._comp_offset - TRAILER_SIZE
        del self._buf[: self._member_comp_size]
        return True

    def _process(self, max_length: int = -1) -> tuple[bytes, list[tuple[int, int]]]:
        output = bytearray()
        new_members: list[tuple[int, int]] = []
        while True:
            if max_length >= 0 and len(output) >= max_length:
                break
            if self._state == self._NEED_HEADER:
                if len(self._buf) < HEADER_SIZE or self._awaited():
                    break
                header = bytes(self._buf[:HEADER_SIZE])
                dictionary = self._check_header(header)
                if dictionary is None:
                    self._end_at(bytes(self._buf))
                    break
                if self._ahead is not None and self._take_member():
                    self._state = self._TAKEN
                    continue
                if self._jobs is not None:
                    self._jobs.decoder_takes(dictionary)
                self._start_member(dictionary)
                del self._buf[:HEADER_SIZE]
                self._state = self._IN_MEMBER

            elif self._state == self._IN_MEMBER:
                assert self._dec is not None
                if not self._buf and self._dec.needs_input:
                    break
                chunk = bytes(self._buf)
                self._buf.clear()
                try:
                    remaining = max_length - len(output) if max_length >= 0 else -1
                    plain = self._dec.decompress(chunk, remaining)
                except lzma.LZMAError as e:
                    # Only damage reaches here for a real member (see ``flush``).
                    raise lzma_error_to_archivey(e, "Error reading Lzip archive") from e
                self._member_comp_size += len(chunk)
                if plain:
                    self._crc = zlib.crc32(plain, self._crc)
                    self._member_size += len(plain)
                    output.extend(plain)
                if self._dec.eof:
                    self._member_comp_size -= len(self._dec.unused_data)
                    self._buf[0:0] = self._dec.unused_data
                    release_decoder(self._dec)
                    self._dec = None
                    if self._jobs is not None:
                        self._jobs.decoder_takes(0)
                    self._state = self._NEED_TRAILER
                elif not self._dec.needs_input:
                    if not plain and not chunk:
                        break
                    continue
                else:
                    break

            elif self._state == self._TAKEN:
                size = max_length - len(output) if max_length >= 0 else len(self._ready)
                output += self._ready[:size]
                self._ready = self._ready[size:]
                if not self._ready:
                    self._state = self._NEED_TRAILER

            elif self._state == self._NEED_TRAILER:
                if len(self._buf) < TRAILER_SIZE:
                    break
                trailer = bytes(self._buf[:TRAILER_SIZE])
                del self._buf[:TRAILER_SIZE]
                new_members.append(self._verify_trailer(trailer))
                self._state = self._NEED_HEADER
                if self._one_member:
                    self._finished = True
                    break
        return bytes(output), new_members

    def _check_header(self, header: bytes) -> int | None:
        """The dictionary to decode the member at ``header`` with; ``None`` for valid
        trailing data after a member."""
        if header[:4] != MAGIC:
            if self._members_seen == 0:
                raise CorruptionError(
                    f"Not a valid lzip file: expected magic {MAGIC!r}, "
                    f"got {quoted(header[:4].decode('ascii', 'surrogateescape'))}"
                )
            if near_stream_magic(header, MAGIC):
                # lzip's own rule: "corrupt header in multimember file".
                raise damaged_stream_error(self._comp_offset)
            return None  # lzip spec §7: trailing data after members is allowed
        _check_version(header, self._comp_offset)
        exp = header[5] & 0x1F
        if not (12 <= exp <= 29):
            raise CorruptionError(
                f"Invalid lzip dict_size exponent {exp}: valid range is 12-29"
            )
        dict_size = 1 << exp
        # A detection probe decodes with only the dictionary its read needs, and that
        # is what the cap is checked against: the dictionary liblzma reserves.
        decode_dict = probe_lzma_dictionary(dict_size, self._read_bound)
        # The format's own ceiling is 512 MiB (exponent 29), under the default cap, so
        # this refuses only for a caller who set a smaller one.
        probe = self._read_bound is not None
        check_decoder_memory(
            decode_dict,
            limits=self._limits,
            what=(
                "the lzip dictionary a detection probe reserves"
                if probe
                else "lzip dictionary size"
            ),
            counted_from=probe_dictionary_origin(dict_size) if probe else None,
            usage=self._usage,
        )
        return decode_dict

    def _start_member(self, dictionary: int) -> None:
        """Initialise a new member, decoded here."""
        try:
            self._dec = self._natives.lzma_decompressor(format=lzma.FORMAT_ALONE)
            self._dec.decompress(alone_header(dictionary))
        except lzma.LZMAError as e:
            # Only damage reaches here for a real member (see ``flush``).
            raise lzma_error_to_archivey(e, "Error reading lzip header") from e
        self._crc = 0
        self._member_size = 0
        self._member_comp_size = HEADER_SIZE

    def _verify_trailer(self, trailer: bytes) -> tuple[int, int]:
        crc32_stored, data_size, member_size = struct.unpack_from("<IQQ", trailer, 0)
        if (self._crc & 0xFFFFFFFF) != crc32_stored:
            raise StreamChecksumError(
                f"Lzip CRC32 mismatch: stored {crc32_stored:#010x}, "
                f"computed {self._crc & 0xFFFFFFFF:#010x}"
            )
        if self._member_size != data_size:
            raise StreamChecksumError(
                f"Lzip size mismatch: stored {data_size}, actual {self._member_size}"
            )
        actual_member_size = self._member_comp_size + TRAILER_SIZE
        if member_size != actual_member_size:
            raise CorruptionError(
                f"Lzip member size mismatch: stored {member_size}, "
                f"actual {actual_member_size}"
            )
        self._members_seen += 1
        self._comp_offset += int(member_size)
        self.member = (self.member[0] + member_size, self.member[1] + data_size)
        return (int(data_size), int(member_size))


class MemberDecode:
    """The decode of one member, from its header to its trailer, for a salvage trial
    (:class:`~.whole_unit_segments.UnitDecode`)."""

    def __init__(self, limits: DecoderLimits, natives: Natives) -> None:
        self._state = _LzipState(limits, 0, natives=natives, one_member=True)

    @property
    def eof(self) -> bool:
        return self._state.is_finished()

    def decompress(self, data: bytes, max_length: int) -> bytes:
        return self._state.feed(data, max_length=max_length)[0]

    def close(self) -> None:
        self._state.close()


class LzipDecoder(BaseDecoder):
    """Lzip decoder: member-start seek points (before-placement) + trailer index."""

    def __init__(
        self,
        state: _LzipState,
        *,
        comp_cursor: int,
        decomp_cursor: int,
        collector: DiagnosticCollector | None,
        limits: DecoderLimits,
        read_bound: int | None = None,
        natives: Natives = IN_PROCESS,
        usage: ResourceUsageRecorder | None = None,
        origin: int = 0,
        ahead: LzipMemberFinder | None = None,
    ) -> None:
        self._ahead = ahead
        self._state = state
        # Where the source starts in the file, added to offsets errors name.
        self._origin = origin
        self._limits = limits
        self._read_bound = read_bound
        self._natives = natives
        self._usage = usage
        self._comp_cursor = comp_cursor
        self._decomp_cursor = decomp_cursor
        # Where ``state`` starts, in the source and in the output.
        self._start = (comp_cursor, decomp_cursor)
        self._collector = collector

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> LzipDecoder:
        del inner
        return LzipDecoder(
            _LzipState(
                self._limits,
                self._origin + point.compressed_offset,
                self._read_bound,
                self._natives,
                self._usage,
                ahead=self._ahead,
            ),
            comp_cursor=point.compressed_offset,
            decomp_cursor=point.decompressed_offset,
            collector=self._collector,
            limits=self._limits,
            read_bound=self._read_bound,
            natives=self._natives,
            usage=self._usage,
            origin=self._origin,
            ahead=self._ahead,
        )

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        data, units = self._state.feed(chunk, max_length=max_length)
        return DecodeOut(data, self._points_for_units(units))

    def flush(self) -> DecodeOut:
        data, units = self._state.flush()
        if self._state.truncated:
            self._pending_error = TruncatedError("Lzip file is truncated")
        return DecodeOut(data, self._points_for_units(units))

    @property
    def finished(self) -> bool:
        return self._state.is_finished() and not self._state.truncated

    @property
    def damaged_unit_bit(self) -> int | None:
        """Once a decode failed, the source bit where the member that failed starts;
        else ``None``. Salvage starts its search for the next member there
        (``codecs.segments``)."""
        if not self._state.failed:
            return None
        return 8 * (self._start[0] + self._state.member[0])

    @property
    def damaged_unit_offset(self) -> int | None:
        """The output offset where the member :attr:`damaged_unit_bit` names starts."""
        if not self._state.failed:
            return None
        return self._start[1] + self._state.member[1]

    @property
    @override
    def trailing_bytes(self) -> int | None:
        return self._state.trailing_bytes

    @property
    @override
    def needs_input(self) -> bool:
        return self._state.needs_input

    def _points_for_units(self, units: list[tuple[int, int]]) -> list[SeekPoint]:
        points: list[SeekPoint] = []
        for decompressed_size, compressed_size in units:
            # Before-placement: point at member start, then advance cursors. A member
            # with no output gets no point (the rule on DecodeOut.points).
            if decompressed_size:
                points.append(SeekPoint(self._decomp_cursor, self._comp_cursor))
            self._comp_cursor += compressed_size
            self._decomp_cursor += decompressed_size
        return points

    @override
    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]:
        return build_index_backwards(
            inner,
            last_known,
            functools.partial(_read_index_backwards, origin=self._origin),
            lambda m: SeekPoint(m.decompressed_start, m.compressed_start),
            "Lzip backwards index scan failed; falling back to sequential "
            "decompression. Reason: %s",
            codec_name="lzip",
            collector=self._collector,
            scan="backwards_trailer",
        )


def LzipDecompressorStream(
    path: str | os.PathLike[str] | BinaryIO,
    *,
    collector: DiagnosticCollector | None = None,
    seekable: bool = True,
    decoder_limits: DecoderLimits = DecoderLimits(),
    report_trailing_data: bool = False,
    probe_read_bound: int | None = None,
    natives: Natives = IN_PROCESS,
    usage: ResourceUsageRecorder | None = None,
    file_index: bool = True,
    source_origin: int = 0,
    owns_inner: bool = False,
    jobs: BlockJobs[tuple[bytearray, int]] | None = None,
) -> DecompressorStream:
    """Seekable lzip decompressor backed by stdlib ``lzma``.

    ``decoder_limits`` caps each member header's dictionary size; it defaults to the
    public default, not to no cap. ``probe_read_bound`` is
    ``StreamConfig.probe_read_bound``: each member decodes with only the dictionary
    that read needs. ``source_origin`` is ``StreamConfig.source_origin``: where
    ``path`` starts in the file, added to every offset a message names. ``jobs`` decode
    the members on threads (``block_ahead``).
    """
    ahead = None if jobs is None else LzipMemberFinder(jobs, source_origin)

    def make_decoder(point: SeekPoint, inner: BinaryIO) -> LzipDecoder:
        del inner
        return LzipDecoder(
            _LzipState(
                decoder_limits,
                source_origin + point.compressed_offset,
                probe_read_bound,
                natives,
                usage,
                ahead=ahead,
            ),
            comp_cursor=point.compressed_offset,
            decomp_cursor=point.decompressed_offset,
            collector=collector,
            limits=decoder_limits,
            read_bound=probe_read_bound,
            natives=natives,
            usage=usage,
            origin=source_origin,
            ahead=ahead,
        )

    return DecompressorStream(
        path,
        make_decoder=make_decoder,
        collector=collector,
        codec_name="lzip",
        seekable=seekable,
        report_trailing_data=report_trailing_data,
        file_index=file_index,
        owns_inner=owns_inner,
        source_origin=source_origin,
        block_finder=ahead,
    )
