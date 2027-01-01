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
from typing import cast

from archivey.internal.streams.block_ahead import BlockJobs, InputAhead, Reserve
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
    pieces: list[memoryview], size: int, dictionary: int, reserve: Reserve
) -> tuple[bytearray, int] | None:
    """The member whose data ``pieces`` hold, without its header and trailer, and its
    CRC-32, when it decodes to ``size`` bytes and ends with them."""
    decomp = IN_PROCESS.lzma_decompressor(format=lzma.FORMAT_ALONE)
    decomp.decompress(alone_header(dictionary))
    out = bytearray(size)
    done = 0
    for data in pieces:
        if decomp.eof:
            return None
        # liblzma takes a view as it is. A copy would be one more of each piece.
        piece = decomp.decompress(cast("bytes", data), _CALL)
        while piece:
            if done + len(piece) > size or not reserve(size):
                return None
            out[done : done + len(piece)] = piece
            done += len(piece)
            piece = b"" if decomp.eof else decomp.decompress(b"", _CALL)
    if done < size or not decomp.eof or decomp.unused_data:
        return None
    return out, zlib.crc32(out)


class LzipMemberFinder:
    """``origin`` is where the source starts in the file. The keys of the jobs are
    offsets in the file, as :class:`~.lzip_decoder._LzipState` counts."""

    input: InputAhead

    def __init__(self, jobs: BlockJobs[tuple[bytearray, int]], origin: int = 0) -> None:
        self.jobs = jobs
        self._origin = origin
        # A member is held until all of it was read. One with more input does not fit
        # (:meth:`BlockJobs.fits`).
        self._max_packed = jobs.max_input // 2
        self.restart(0)

    def restart(self, offset: int) -> None:
        self.jobs.clear()
        # The last bytes fed: a header can go on in the next ones, and the trailer in
        # front of it is read once it is found.
        self._tail = b""
        # The offset of ``_tail``, and where the search for the next header goes on.
        self._pos = self._searched = self._origin + offset
        # The last member header found, or else the first byte fed.
        self._last = self._pos
        # Whether a member starts there, as far as the bytes read say, and its
        # dictionary.
        self._known = False
        self._dictionary = 0
        # Where the first member started of those that got no job since the last one
        # that did.
        self._unused: int | None = None

    @property
    def needs_from(self) -> int | None:
        return self._last - self._origin if self._known else None

    def give_up(self) -> None:
        self._known = False

    @property
    def full(self) -> bool:
        unused = self._unused
        return (
            self._searched - self._last > self._max_packed
            or (unused is not None and self._searched - unused > _MAX_UNUSED)
            or self.jobs.full
        )

    def feed(self, data: bytes) -> None:
        held = self._tail + data
        end = self._pos + len(held)
        while (at := held.find(MAGIC, self._searched - self._pos)) >= 0:
            if at + HEADER_SIZE > len(held):
                self._searched = self._pos + at
                break
            head = held[at : at + HEADER_SIZE]
            if passing_header(head):
                before = held[max(at - TRAILER_SIZE, 0) : at]
                self._at_end(self._pos + at, before, head)
            self._searched = self._pos + at + 1
        else:
            self._searched = max(self._searched, end - len(MAGIC) + 1)
        if end - self._last > self._max_packed:
            self._known = False
        keep = max(self._searched - TRAILER_SIZE, self._pos)
        self._tail = held[keep - self._pos :]
        self._pos = keep

    def end(self) -> None:
        self._at_end(self._pos + len(self._tail), self._tail, None)
        self._known = False

    def _at_end(self, end: int, before: bytes, header: bytes | None) -> None:
        """A member may end at ``end``, after the bytes ``before``, which reach
        back over a trailer, and before a ``header`` or the end of the source."""
        if len(before) >= TRAILER_SIZE:
            size, packed = struct.unpack_from("<QQ", before, len(before) - 16)
            start = end - packed
            if self._known and start == self._last:
                self._add(start, end, size)
            elif self._known and start > self._last or start < self._origin:
                return  # the magic inside a member
        elif end != self._last:
            return
        if header is not None:
            self._last = end
            self._known = True
            self._dictionary = 1 << (header[5] & 0x1F)

    def _add(self, start: int, end: int, size: int) -> None:
        packed = end - start
        dictionary = self._dictionary
        if (
            packed < max(_MIN_PACKED, HEADER_SIZE + TRAILER_SIZE)
            or not size
            or not self.jobs.fits(packed, size, dictionary)
        ):
            if self._unused is None:
                self._unused = start
            return
        self._unused = None
        at = start - self._origin
        pieces = self.input.between(at + HEADER_SIZE, end - self._origin - TRAILER_SIZE)
        self.jobs.add(
            start,
            at,
            end,
            functools.partial(_decode_member, pieces, size, dictionary),
            size=size,
            memory=dictionary,
        )
