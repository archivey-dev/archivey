"""ARJ method 4, "fastest", decoded in Python.

ARJ's other methods (1 to 3) are LHA's static-Huffman stream
(:mod:`~archivey.internal.streams.codecs.lzh_decoder`); method 4 is a plain LZ77 with
no tables. Each command opens with a length code: unary bits counting a width from
0 to 7, then that many bits. A length of 0 is a literal, its 8 bits next; a length
``n`` is a match of ``n + 2`` bytes, whose distance less one is coded the same way
with widths 9 to 13. Bits are read most significant first.

The decoder follows ``decode_f`` in Robert Jung's UNARJ (public), which ARJ's own
source keeps: the dictionary is 26 624 bytes, and decoding stops at the member's size,
the last match cut there and input left after it ignored. A match from before the
first byte of output reads ARJ's uninitialised buffer, so it is refused as
``CorruptionError``; no ARJ writer makes one.
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING

from archivey.exceptions import CorruptionError
from archivey.internal.streams.codecs.lzh_decoder import LhaPushDecoder

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

_DICTIONARY = 26624
_THRESHOLD = 3
# unarj's STRTL/STOPL and STRTP/STOPP: the widths a length and a distance code take.
_LENGTH_WIDTHS = (0, 7)
_DISTANCE_WIDTHS = (9, 13)
# Bits at hand before each command: the longest is 7 + 7 + 4 + 13 = 31.
COMMAND_BITS = 32


class ArjFastDecoder(LhaPushDecoder):
    """Decodes one method-4 member, ``size`` bytes of output, with the push interface
    of :class:`~archivey.internal.streams.codecs.lzh_decoder.LhaPushDecoder`: the
    Python twin of ``archivey_speedups.lzh.Decompressor("arj4", size)``."""

    def __init__(self, size: int) -> None:
        super().__init__("ARJ method 4", size, history=_DICTIONARY)

    @override
    def _need(self) -> int:
        return COMMAND_BITS

    @staticmethod
    def _code(bits: int, nbits: int, first: int, last: int) -> tuple[int, int]:
        """A length or distance code (unary width bits, then the value's bits) read
        from ``nbits``: the value and the bits left."""
        plus = 0
        width = first
        while width < last:
            nbits -= 1
            if not (bits >> nbits) & 1:
                break
            plus += 1 << width
            width += 1
        nbits -= width
        return ((bits >> nbits) & ((1 << width) - 1)) + plus, nbits

    @override
    def _decode(self, want: int) -> None:
        out = self._out
        code = self._code
        before = len(out)
        stop = before + min(self._left, self._start + want - before)
        bits, nbits = self._bits, self._nbits
        floor = COMMAND_BITS + max(0, self._loaded - self._given)
        while len(out) < stop:
            if nbits < floor:
                self._bits, self._nbits = bits, nbits
                floor = self._ready(nbits, COMMAND_BITS)
                if floor < 0:
                    break
                bits, nbits = self._bits, self._nbits
            length, nbits = code(bits, nbits, *_LENGTH_WIDTHS)
            if length == 0:
                nbits -= 8
                out.append((bits >> nbits) & 0xFF)
                continue
            count = length - 1 + _THRESHOLD
            distance, nbits = code(bits, nbits, *_DISTANCE_WIDTHS)
            distance += 1
            start = len(out) - distance
            if start < 0:
                raise CorruptionError(
                    f"ARJ method 4 match reaches {distance} bytes back, before the "
                    f"start of the output ({len(out)} bytes)"
                )
            if count <= distance:
                out += out[start : start + count]
            else:
                pattern = out[start:]
                out += (pattern * ((count + distance - 1) // distance))[:count]
        self._bits, self._nbits = bits, nbits
        self._left -= len(out) - before
        self._finish()
