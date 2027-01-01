"""lzip members decoded on threads: the :class:`BlockFinder` for ``block_ahead``.

A member's trailer gives its size, so where one ends and the next header starts, the
trailer says where it began. The finder takes a member only when that is the header it
last found. :class:`~.lzip_decoder._LzipState` uses its output only for a member it has
reached, and checks it against the trailer itself.
"""

from __future__ import annotations

import functools
import lzma
import struct
import zlib

from archivey.internal.streams.block_ahead import BlockJobs, Reserve
from archivey.internal.streams.codecs.isolated import IN_PROCESS

MAGIC = b"LZIP"
HEADER_SIZE = 6
TRAILER_SIZE = 20
_VERSION = 1

# lzip mandates lc=3, lp=0, pb=2: props byte = (pb*5 + lp)*9 + lc = 93 = 0x5D.
PROPS_BYTE = bytes([0x5D])
# "uncompressed size unknown" sentinel — relies on the in-stream EOS marker.
UNKNOWN_SIZE = b"\xff" * 8

# A member with less decodes faster than a thread takes it over.
_MIN_PACKED = 8 << 10
# How far to read on where the members are too small or too large for a job.
_MAX_UNUSED = 2 << 20
# Each thread holds this much output twice.
_CALL = 1 << 18


def passing_header(head: bytes | bytearray) -> bool:
    """Whether ``head`` starts with a member header this decoder reads: the magic,
    version 1, and a dictionary size the format allows."""
    return (
        len(head) >= HEADER_SIZE
        and head.startswith(MAGIC)
        and head[4] == _VERSION
        and 12 <= head[5] & 0x1F <= 29
    )


def alone_header(dictionary: int) -> bytes:
    """The LZMA Alone header ahead of a member's data, which has none."""
    return PROPS_BYTE + struct.pack("<I", dictionary) + UNKNOWN_SIZE


def _decode_member(
    data: bytes, size: int, dictionary: int, reserve: Reserve
) -> tuple[bytearray, int] | None:
    """The member ``data`` and its CRC-32, when it decodes to ``size`` bytes and ends
    where its trailer starts."""
    decomp = IN_PROCESS.lzma_decompressor(format=lzma.FORMAT_ALONE)
    decomp.decompress(alone_header(dictionary))
    out = bytearray(size)
    done = 0
    piece = decomp.decompress(data[HEADER_SIZE:-TRAILER_SIZE], _CALL)
    while piece:
        if done + len(piece) > size or not reserve(len(piece)):
            return None
        out[done : done + len(piece)] = piece
        done += len(piece)
        if decomp.eof:
            break
        piece = decomp.decompress(b"", _CALL)
    if done < size or not decomp.eof or decomp.unused_data:
        return None
    return out, zlib.crc32(out)


class LzipMemberFinder:
    """``origin`` is where the source starts in the file. The keys of the jobs are
    offsets in the file, as :class:`~.lzip_decoder._LzipState` counts."""

    def __init__(self, jobs: BlockJobs[tuple[bytearray, int]], origin: int = 0) -> None:
        self.jobs = jobs
        self._origin = origin
        # The finder holds a member until it has all of it. One with more input does
        # not fit (:meth:`BlockJobs.fits`).
        self._max_packed = jobs.max_bytes // 4
        self.restart(0)

    def restart(self, offset: int) -> None:
        self.jobs.clear()
        self._data = bytearray()
        # The offset of ``_data``, and where the search for the next header goes on.
        self._pos = self._searched = self._origin + offset
        # The last member header found, or else the first byte fed.
        self._last = self._pos
        # Whether a member starts there, as far as the bytes held say.
        self._known = False
        # Where the first member started of those that got no job since the last one
        # that did.
        self._unused: int | None = None

    @property
    def full(self) -> bool:
        unused = self._unused
        return (
            self._searched - self._last > self._max_packed
            or (unused is not None and self._searched - unused > _MAX_UNUSED)
            or self.jobs.full
        )

    def feed(self, data: bytes) -> None:
        held = self._data
        held += data
        self.jobs.found = len(held)
        end = self._pos + len(held)
        while (at := held.find(MAGIC, self._searched - self._pos)) >= 0:
            if at + HEADER_SIZE > len(held):
                self._searched = self._pos + at
                break
            if passing_header(held[at : at + HEADER_SIZE]):
                self._at_end(self._pos + at, is_header=True)
            self._searched = self._pos + at + 1
        else:
            self._searched = max(self._searched, end - len(MAGIC) + 1)
        if end - self._last > self._max_packed or not self.jobs.input_fits:
            self._known = False
        keep = self._last if self._known else self._searched - TRAILER_SIZE
        if keep > self._pos:
            del held[: keep - self._pos]
            self._pos = keep
            self.jobs.found = len(held)

    def end(self) -> None:
        self._at_end(self._pos + len(self._data), is_header=False)

    def _at_end(self, end: int, *, is_header: bool) -> None:
        """A member may end at ``end``, before a header or the end of the source."""
        at = end - self._pos
        if at >= TRAILER_SIZE:
            size, packed = struct.unpack_from("<QQ", self._data, at - 16)
            start = end - packed
            if self._known and start == self._last:
                self._add(start, end, size)
            elif self._known and start > self._last or start < self._origin:
                return  # the magic inside a member
        elif end != self._last:
            return
        if is_header:
            self._last = end
            self._known = True

    def _add(self, start: int, end: int, size: int) -> None:
        at = start - self._pos
        packed = end - start
        dictionary = 1 << (self._data[at + 5] & 0x1F)
        if (
            packed < max(_MIN_PACKED, HEADER_SIZE + TRAILER_SIZE)
            or not size
            or not self.jobs.fits(packed, size, dictionary)
        ):
            if self._unused is None:
                self._unused = start
            return
        self._unused = None
        with memoryview(self._data) as view:  # a slice of ``_data`` copies it twice
            data = bytes(view[at : at + packed])
        self.jobs.add(
            start,
            end,
            packed,
            functools.partial(_decode_member, data, size, dictionary),
            size=size,
            memory=dictionary,
        )
