"""Zoo's LZW (method 1), decoded in Python.

Codes are read least significant bit first and grow from 9 to 13 bits. Codes 0 to 255
are bytes, 256 clears the table and goes back to 9 bits, 257 ends the member, and the
table's entries start at 258. The code after a clear is always a byte.

This is not ``.Z``'s LZW (:mod:`~archivey_legacy_formats.unix_compress_decoder`): that
one has no end code, starts its entries at 257 and pads its codes to groups of eight at
each change of width.
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING

from archivey.exceptions import CorruptionError, TruncatedError
from archivey_legacy_formats.lzh_decoder import LhaPushDecoder

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

_CLEAR = 256
_END = 257
_FIRST_ENTRY = 258
_MIN_BITS = 9
_MAX_BITS = 13
_MAX_CODES = 1 << _MAX_BITS


class ZooLzwDecoder(LhaPushDecoder):
    """Decodes one member of ``size`` bytes, with the push interface of
    :class:`LhaPushDecoder`, and is the Python twin of
    ``archivey_speedups.lzh.Decompressor("zoo_lzw", size)``. It differs from the LHA
    and ARJ decoders in four ways:

    - the end code ends the stream, not ``size``: data that decodes to more than
      ``size`` bytes is damaged, and what ends before them ends there;
    - a code starts only with all its bits at hand, before and after :meth:`flush`, so
      no zero bytes are read past the input;
    - input bits are read least significant first, and ``_bits`` holds the unread bits
      alone;
    - damage raises once the output decoded before it is handed over.
    """

    def __init__(self, size: int) -> None:
        super().__init__("Zoo LZW", size)
        self._finished = False  # the end code was read
        self._width = _MIN_BITS
        self._next = _FIRST_ENTRY
        self._previous = -1  # the code before, or -1 after a clear
        self._first = 0  # the first byte of the code before
        # An entry is its prefix's code and one byte.
        self._prefix = [0] * _MAX_CODES
        self._suffix = bytearray(_MAX_CODES)
        # The damage met after output that is not handed over yet, as its type and
        # text: an exception that was raised would keep the frames it passed.
        self._damage: tuple[type[CorruptionError], str] | None = None

    @property
    @override
    def needs_input(self) -> bool:
        """Never while damage waits: the next call raises it."""
        return self._damage is None and super().needs_input

    @override
    def _done(self) -> bool:
        return self._finished

    @override
    def _need(self) -> int:
        return self._width

    @override
    def _refill(self, need: int = 24) -> None:
        """Make ``need`` bits available, or as many as the input given has. The bits
        read first are the lowest."""
        while self._nbits < need:
            if self._pos >= len(self._buf):
                if not self._queue:
                    return
                self._buf, self._pos = self._queue.popleft(), 0
                continue
            # A longer integer makes each shift slower, and a shorter one makes more
            # refills.
            run = self._buf[self._pos : self._pos + 32]
            self._bits |= int.from_bytes(run, "little") << self._nbits
            self._pos += len(run)
            self._nbits += 8 * len(run)
            self._loaded += 8 * len(run)

    @override
    def _decode(self, want: int) -> None:
        if self._damage is None:
            self._damage = self._decode_codes(self._start + want)
        if self._damage is not None and len(self._out) == self._start:
            error, message = self._damage
            raise error(message)

    def _decode_codes(self, stop: int) -> tuple[type[CorruptionError], str] | None:
        """Decode until the output reaches ``stop``, the end code, or the end of the
        input given. Returns the damage met, if any."""
        out = self._out
        prefix, suffix = self._prefix, self._suffix
        bits, nbits = self._bits, self._nbits
        width = self._width
        new = self._next
        previous, first = self._previous, self._first
        left = self._left
        damage: tuple[type[CorruptionError], str] | None = None
        while len(out) < stop:
            if nbits < width:
                self._bits, self._nbits = bits, nbits
                self._refill(width)
                bits, nbits = self._bits, self._nbits
                if nbits < width:
                    if self._ended:
                        damage = (
                            TruncatedError,
                            "the Zoo LZW data ends before its end code",
                        )
                    break
            code = bits & ((1 << width) - 1)
            bits >>= width
            nbits -= width

            if code == _END:
                self._finished = True
                break
            if code == _CLEAR:
                width = _MIN_BITS
                new = _FIRST_ENTRY
                previous = -1
                continue
            if previous < 0:
                if code > 0xFF:
                    damage = (
                        CorruptionError,
                        f"the Zoo LZW data has code {code} where a byte must be",
                    )
                    break
                entry = bytearray((code,))
                at = code
            else:
                if code > new:
                    damage = (
                        CorruptionError,
                        f"the Zoo LZW data has code {code}, and the table ends at {new - 1}",
                    )
                    break
                entry = bytearray()
                at = code
                if at == new:
                    # The entry this code is about to make: the one before it, then
                    # that one's first byte.
                    entry.append(first)
                    at = previous
                # A prefix is always an older code, so the walk ends.
                while at > 0xFF:
                    entry.append(suffix[at])
                    at = prefix[at]
                entry.append(at)
                entry.reverse()
            if len(entry) > left:
                damage = (
                    CorruptionError,
                    "the Zoo LZW data decodes to more than the member's size",
                )
                break
            if previous >= 0 and new < _MAX_CODES:
                prefix[new] = previous
                suffix[new] = at
                new += 1
                if new == 1 << width and width < _MAX_BITS:
                    width += 1
            left -= len(entry)
            out += entry
            previous = code
            first = at
        self._bits, self._nbits = bits, nbits
        self._width = width
        self._next = new
        self._previous, self._first = previous, first
        self._left = left
        return damage
