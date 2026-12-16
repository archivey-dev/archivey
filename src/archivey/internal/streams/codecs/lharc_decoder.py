"""LHA's oldest methods, decoded in Python: LHarc's ``-lh1-`` and LArc's ``-lzs-`` and
``-lz5-``.

- ``-lh1-`` is Okumura's LZHUF, as LHarc 1.x wrote it: a 4 KiB window, and one adaptive
  Huffman tree of 314 symbols (256 literals, then match lengths 3 to 60) that is
  updated after each symbol and rebuilt with halved counts when its root reaches
  32 768. A match's distance is a 6-bit low part after a high part of 3 to 8 bits from
  a fixed code.
- ``-lzs-`` (LArc): a 2 KiB ring. A 1 bit and 8 bits are a literal; a 0 bit, an 11-bit
  ring position and a 4-bit length (2 to 17) copy from the ring.
- ``-lz5-`` (LArc, and LHarc's ``-lz5-``): a 4 KiB ring that starts with a fixed
  pattern. A flag byte gives eight commands, least significant bit first: a 1 is a
  literal byte, a 0 two bytes holding a 12-bit ring position and a 4-bit length (3 to
  18).

Bits are read most significant first. The decoders follow lhasa's ``lh1_decoder.c``,
``lzs_decoder.c`` and ``lz5_decoder.c``, and so agree with it on every stream: the
windows start filled with spaces (``-lz5-`` with its pattern), and a ring position may
name bytes the stream has not written yet. Decoding stops at the member's size. A stream
that ends first raises ``TruncatedError``; no code here can name a byte outside the
window, so there is no other damage to catch before the CRC.

Each decoder has the push interface of
:class:`~archivey.internal.streams.codecs.lzh_decoder.LhaPushDecoder`, and is the Python
twin of ``archivey_speedups.lzh.Decompressor`` for its method: a command starts only
with as many bits at hand as the longest reads.
"""

from __future__ import annotations

import typing
from collections.abc import Callable
from typing import TYPE_CHECKING

from archivey.internal.streams.codecs.lzh_decoder import LhaPushDecoder

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

# ── -lh1- ───────────────────────────────────────────────────────────────────────────

_LH1_CODES = 314
_LH1_NODES = 2 * _LH1_CODES - 1  # 627
_LH1_ROOT = _LH1_NODES - 1
_LH1_REORDER = 0x8000
_LH1_WINDOW = 4096
# Bits at hand before a command: a tree of 314 leaves is at most 313 deep (the 0x8000
# count cap keeps the real tree near 22, but 313 needs no proof), then the distance
# reads at most 8 + 6.
LH1_COMMAND_BITS = 336

# The high part of a distance: the next 8 bits name it and its length (3 to 8 bits),
# as in LZHUF's d_code and d_len tables.
_LH1_HIGH = bytearray(256)
_LH1_HIGH_BITS = bytearray(64)


def _lh1_tables() -> None:
    code = high = 0
    for bits, count in enumerate((1, 3, 8, 12, 24, 16), 3):
        span = 1 << (8 - bits)
        for _ in range(count):
            _LH1_HIGH[code : code + span] = bytes([high]) * span
            _LH1_HIGH_BITS[high] = bits
            code += span
            high += 1


_lh1_tables()


class Lh1Decoder(LhaPushDecoder):
    """``-lh1-``: LZHUF's adaptive Huffman tree and a 4 KiB window."""

    def __init__(self, size: int) -> None:
        super().__init__("-lh1-", size, history=_LH1_WINDOW, prefill=_LH1_WINDOW)
        n, t = _LH1_CODES, _LH1_NODES
        freq = [0] * (t + 1)
        son = [0] * t
        parent = [0] * (t + n)
        for i in range(n):
            freq[i] = 1
            son[i] = i + t
            parent[i + t] = i
        i = 0
        for j in range(n, t):
            freq[j] = freq[i] + freq[i + 1]
            son[j] = i
            parent[i] = parent[i + 1] = j
            i += 2
        freq[t] = 0xFFFF  # a sentinel past the last node
        self._freq, self._son, self._parent = freq, son, parent

    def _rebuild(self) -> None:
        """Halve the counts and rebuild the tree, as LZHUF's ``reconst``."""
        t, n = _LH1_NODES, _LH1_CODES
        freq, son, parent = self._freq, self._son, self._parent
        j = 0
        for i in range(t):
            if son[i] >= t:
                freq[j] = (freq[i] + 1) // 2
                son[j] = son[i]
                j += 1
        i = 0
        for j in range(n, t):
            f = freq[i] + freq[i + 1]
            k = j - 1
            while f < freq[k]:
                k -= 1
            k += 1
            freq[k + 1 : j + 1] = freq[k:j]
            freq[k] = f
            son[k + 1 : j + 1] = son[k:j]
            son[k] = i
            i += 2
        for i in range(t):
            k = son[i]
            if k >= t:
                parent[k] = i
            else:
                parent[k] = parent[k + 1] = i

    def _update(self, symbol: int) -> None:
        if self._freq[_LH1_ROOT] == _LH1_REORDER:
            self._rebuild()
        freq, son, parent = self._freq, self._son, self._parent
        t = _LH1_NODES
        c = parent[symbol + t]
        while True:
            freq[c] += 1
            k = freq[c]
            swap = c + 1
            if k > freq[swap]:
                # Move the node past every node of a lower count.
                while k > freq[swap + 1]:
                    swap += 1
                freq[c] = freq[swap]
                freq[swap] = k
                i = son[c]
                parent[i] = swap
                if i < t:
                    parent[i + 1] = swap
                j = son[swap]
                son[swap] = i
                parent[j] = c
                if j < t:
                    parent[j + 1] = c
                son[c] = j
                c = swap
            c = parent[c]
            if c == 0:
                break

    @override
    def _need(self) -> int:
        return LH1_COMMAND_BITS

    @override
    def _decode(self, want: int) -> None:
        out = self._out
        t = _LH1_NODES
        son = self._son  # rebuilt in place
        update = self._update
        before = len(out)
        stop = before + min(self._left, self._start + want - before)
        bits, nbits = self._bits, self._nbits
        floor = LH1_COMMAND_BITS + max(0, self._loaded - self._given)
        while len(out) < stop:
            if nbits < floor:
                self._bits, self._nbits = bits, nbits
                floor = self._ready(nbits, LH1_COMMAND_BITS)
                if floor < 0:
                    break
                bits, nbits = self._bits, self._nbits
            c = son[_LH1_ROOT]
            while c < t:
                nbits -= 1
                c = son[c + ((bits >> nbits) & 1)]
            c -= t
            update(c)
            if c < 256:
                out.append(c)
                continue
            high = _LH1_HIGH[(bits >> (nbits - 8)) & 0xFF]
            nbits -= _LH1_HIGH_BITS[high] + 6
            distance = (high << 6 | ((bits >> nbits) & 0x3F)) + 1
            count = c - 253
            start = len(out) - distance
            if count <= distance:
                out += out[start : start + count]
            else:
                pattern = out[start:]
                out += (pattern * ((count + distance - 1) // distance))[:count]
        self._bits, self._nbits = bits, nbits
        self._left -= len(out) - before
        self._finish()


# ── -lzs- and -lz5- ─────────────────────────────────────────────────────────────────


class LzsDecoder(LhaPushDecoder):
    """``-lzs-``: LArc's 2 KiB ring, addressed by position."""

    _RING = 2048
    # Bits at hand before a command: a copy reads 1 + 15.
    COMMAND_BITS = 16

    def __init__(self, size: int) -> None:
        super().__init__("-lzs-", size)
        self._ring = bytearray(b" " * self._RING)
        self._at = self._RING - 17

    @override
    def _need(self) -> int:
        return self.COMMAND_BITS

    @override
    def _decode(self, want: int) -> None:
        out = self._out
        ring = self._ring
        mask = self._RING - 1
        need = self.COMMAND_BITS
        at = self._at
        before = len(out)
        stop = before + min(self._left, self._start + want - before)
        bits, nbits = self._bits, self._nbits
        floor = need + max(0, self._loaded - self._given)
        while len(out) < stop:
            if nbits < floor:
                self._bits, self._nbits = bits, nbits
                floor = self._ready(nbits, need)
                if floor < 0:
                    break
                bits, nbits = self._bits, self._nbits
            nbits -= 1
            if (bits >> nbits) & 1:
                nbits -= 8
                byte = (bits >> nbits) & 0xFF
                out.append(byte)
                ring[at] = byte
                at = (at + 1) & mask
                continue
            nbits -= 15
            command = (bits >> nbits) & 0x7FFF
            pos = command >> 4
            for k in range((command & 15) + 2):
                byte = ring[(pos + k) & mask]
                out.append(byte)
                ring[at] = byte
                at = (at + 1) & mask
        self._bits, self._nbits = bits, nbits
        self._at = at
        self._left -= len(out) - before
        self._finish()


def _lz5_ring() -> bytearray:
    """``-lz5-``'s starting ring, as LArc fills it."""
    ring = bytearray()
    for i in range(256):
        ring += bytes([i]) * 13
    ring += bytes(range(256))
    ring += bytes(range(255, -1, -1))
    ring += bytes(128) + b" " * 110 + bytes(18)
    return ring


class Lz5Decoder(LhaPushDecoder):
    """``-lz5-``: LArc's 4 KiB ring, flag bytes, two-byte copy commands."""

    _RING = 4096
    # Bits at hand before a command: a flag byte, then a copy's two bytes.
    COMMAND_BITS = 24

    def __init__(self, size: int) -> None:
        super().__init__("-lz5-", size)
        self._ring = _lz5_ring()
        self._at = self._RING - 18
        self._flags = 0
        self._flag_bits = 0

    @override
    def _need(self) -> int:
        return self.COMMAND_BITS

    @override
    def _decode(self, want: int) -> None:
        out = self._out
        ring = self._ring
        mask = self._RING - 1
        need = self.COMMAND_BITS
        at = self._at
        flags, flag_bits = self._flags, self._flag_bits
        before = len(out)
        stop = before + min(self._left, self._start + want - before)
        bits, nbits = self._bits, self._nbits
        floor = need + max(0, self._loaded - self._given)
        while len(out) < stop:
            if nbits < floor:
                self._bits, self._nbits = bits, nbits
                floor = self._ready(nbits, need)
                if floor < 0:
                    break
                bits, nbits = self._bits, self._nbits
            if not flag_bits:
                nbits -= 8
                flags = (bits >> nbits) & 0xFF
                flag_bits = 8
            flag = flags & 1
            flags >>= 1
            flag_bits -= 1
            if flag:
                nbits -= 8
                byte = (bits >> nbits) & 0xFF
                out.append(byte)
                ring[at] = byte
                at = (at + 1) & mask
                continue
            nbits -= 16
            low = (bits >> (nbits + 8)) & 0xFF
            high = (bits >> nbits) & 0xFF
            pos = (high & 0xF0) << 4 | low
            for k in range((high & 15) + 3):
                byte = ring[(pos + k) & mask]
                out.append(byte)
                ring[at] = byte
                at = (at + 1) & mask
        self._bits, self._nbits = bits, nbits
        self._at = at
        self._flags, self._flag_bits = flags, flag_bits
        self._left -= len(out) - before
        self._finish()


DECODERS: dict[str, Callable[[int], LhaPushDecoder]] = {
    "-lh1-": Lh1Decoder,
    "-lzs-": LzsDecoder,
    "-lz5-": Lz5Decoder,
}
"""Each method's decoder, built from the member's size."""
