"""Seek points of a raw LZMA2 stream: the chunks that reset the dictionary.

An LZMA2 stream is a chain of chunks, each behind a header of one to six bytes that
gives its packed and unpacked size, up to a ``00`` end byte. A chunk whose control byte
is ``01``, or ``E0`` and up, resets the dictionary, and liblzma then takes no state from
before it (it requires new LZMA properties too). So the stream decodes from there as
from its start, and hopping from header to header finds these chunks without decoding.

A multi-threaded LZMA2 encoder (7-Zip's default, for enough data) writes one such chunk
per block, about every four dictionary sizes. A single-threaded one writes only the
first.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import BinaryIO

from archivey.internal.streams.decompressor_stream import (
    MAX_SEEK_POINTS,
    SeekPoint,
    spaced_subset,
)
from archivey.internal.streams.streamtools.binaryio import read_exact

# Decoded bytes that are cheaper to decode than to look for a restart in, so also the
# least distance between two points kept. 7-Zip's smallest LZMA2 block is 1 MiB.
MIN_RESTART_DISTANCE = 1 << 20

# What a chunk unpacks to is only its header's claim: seven bytes can claim 2 MiB. So the
# work and the memory below are bounded by packed bytes, which the archive has to hold.
#
# The walk gives up on chunks far smaller than an encoder writes (up to 64 KiB packed or
# 2 MiB unpacked; 2 MiB of zeros packs to 383 bytes): each is a Python step, which must
# not cost more than decoding. Chunks allowed: this many, and one more for each
# ``_PACKED_PER_CHUNK`` packed bytes.
_CHUNK_SLACK = 256
_PACKED_PER_CHUNK = 256
# The least packed distance between two points kept. A point takes about 140 bytes.
# Blocks that pack smaller share a point: they hold runs, which decode fast.
_PACKED_PER_POINT = 1024

_START = SeekPoint(0, 0)
_LONGEST_HEADER = 5  # The bytes with sizes in them; a properties byte may follow.


@dataclass(frozen=True)
class _Walk:
    """How far the chunk chain was followed, and the restarts on the way."""

    points: tuple[SeekPoint, ...] = ()
    compressed: int = 0
    decompressed: int = 0
    chunks: int = 0
    spacing: int = MIN_RESTART_DISTANCE
    # No later chunk is looked at: the chain ended, broke, or has tiny chunks.
    done: bool = False
    # It ended in its end byte, at ``compressed``.
    ended: bool = False


class Lzma2Restarts:
    """The restart points of one LZMA2 stream, found as far as they are asked for.

    One object serves every decoder of the same bytes, on any thread: a walk goes on
    from a copy of the state and publishes the result in one assignment, so two walks at
    once repeat work and lose nothing. A chain that breaks keeps the points before the
    break, and the decode from the last of them raises what a decode from the start
    raises there.
    """

    def __init__(self) -> None:
        self._walk = _Walk()

    def points_to(self, source: BinaryIO, target: int) -> tuple[SeekPoint, ...]:
        """The points found, at least up to decoded offset ``target``.

        ``source`` holds the stream's packed bytes from offset 0. The walk moves it and
        does not put it back; only chunk headers are read.
        """
        walk = self._walk
        last = walk.points[-1].decompressed_offset if walk.points else 0
        # Nearer than that to the last point, no other is kept.
        if (
            not walk.done
            and walk.decompressed <= target
            and target - last >= walk.spacing
        ):
            walk = _walk_on(walk, source, target)
            if walk.compressed > self._walk.compressed or walk.done:
                self._walk = walk
        return walk.points

    def nearest(self, source: BinaryIO, target: int) -> int:
        """The last restart at or before ``target``, or 0; see :meth:`points_to`."""
        found = 0
        for point in self.points_to(source, target):
            if point.decompressed_offset > target:
                break
            found = point.decompressed_offset
        return found


def lzma2_segments(
    source: BinaryIO, packed_size: int, size: int
) -> list[tuple[int, int, int, int]] | None:
    """The stream cut at its restarts, or ``None`` when it is not one whole chain.

    Each segment is ``(compressed start, compressed end, decoded start, decoded end)``.
    The chain must end at ``packed_size`` and hold ``size`` decoded bytes; the last
    segment includes the end byte, and the others need one added.
    """
    # Past ``size``, so that the walk meets the end byte.
    walk = _walk_on(_Walk(), source, size)
    if (
        not walk.ended
        or walk.compressed + 1 != packed_size
        or walk.decompressed != size
    ):
        return None
    starts = [(0, 0)]
    starts += [(p.compressed_offset, p.decompressed_offset) for p in walk.points]
    ends = [*starts[1:], (packed_size, size)]
    return [(c, ce, d, de) for (c, d), (ce, de) in zip(starts, ends, strict=True)]


def _walk_on(walk: _Walk, source: BinaryIO, target: int) -> _Walk:
    points = list(walk.points)
    compressed, decompressed = walk.compressed, walk.decompressed
    chunks, spacing = walk.chunks, walk.spacing
    done = ended = False
    while decompressed <= target:
        if chunks > _CHUNK_SLACK + compressed // _PACKED_PER_CHUNK:
            done = True
            break
        source.seek(compressed)
        header = read_exact(source, _LONGEST_HEADER)
        control = header[0] if header else 0
        if control >= 0x80 and len(header) == _LONGEST_HEADER:
            unpacked = ((control & 0x1F) << 16) + int.from_bytes(header[1:3], "big") + 1
            packed = int.from_bytes(header[3:5], "big") + 1
            packed += 6 if control >= 0xC0 else 5  # with a properties byte, without
        elif control in (1, 2) and len(header) >= 3:
            unpacked = int.from_bytes(header[1:3], "big") + 1
            packed = unpacked + 3
        else:
            # The end byte, no chunk header, or the end of the source.
            done = True
            ended = header[:1] == b"\x00"
            break
        last = points[-1] if points else _START
        if (
            (control == 1 or control >= 0xE0)
            and decompressed - last.decompressed_offset >= spacing
            and compressed - last.compressed_offset >= _PACKED_PER_POINT
        ):
            points.append(SeekPoint(decompressed, compressed))
            if len(points) > MAX_SEEK_POINTS:
                spacing *= 2
                points = spaced_subset(
                    points, lambda point: point.decompressed_offset, spacing
                )
        compressed += packed
        decompressed += unpacked
        chunks += 1
    return _Walk(tuple(points), compressed, decompressed, chunks, spacing, done, ended)
