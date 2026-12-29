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
from typing import TYPE_CHECKING, BinaryIO

from archivey.exceptions import ArchiveyUsageError, CorruptionError, TruncatedError
from archivey.formats import ReadStream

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
_READ = 1 << 16
_DECODE = 1 << 16
# How many input bytes join the bit buffer at once: a longer integer makes each shift
# slower, and a shorter one makes more of them.
_REFILL = 32


class _Damage(Exception):
    """The LZW data itself is damaged: apart from the errors of the stream it is read
    from, which are raised as they are."""

    def __init__(self, error: type[CorruptionError], message: str) -> None:
        super().__init__(message)
        self.error = error
        self.message = message


class ZooLzwStream(ReadStream):
    """The decoded bytes of one member of ``size`` bytes, whose stored bytes are
    ``view``. A member that decodes to more than ``size`` is damaged, and so is one
    with anything but zero bits after its end code."""

    # close() reads it, even after a failed __init__.
    _view: BinaryIO | None = None

    def __init__(self, view: BinaryIO, size: int) -> None:
        self._view = view
        self._left = size
        self._input = b""
        self._input_at = 0
        self._bits = 0
        self._bit_count = 0
        self._ended = False
        self._width = _MIN_BITS
        self._next = _FIRST_ENTRY
        self._previous = -1  # the code before, or -1 after a clear
        self._first = 0  # the first byte of the code before
        # An entry is its prefix's code and one byte.
        self._prefix = [0] * _MAX_CODES
        self._suffix = bytearray(_MAX_CODES)
        self._out = b""
        self._out_at = 0
        # The damage met after what is left in ``_out``, as its type and text: an
        # exception that was raised would keep the frames it passed.
        self._damage: tuple[type[CorruptionError], str] | None = None
        # An interrupt or a MemoryError left the table part-way through a code.
        self._broken = False

    def _refill(self) -> None:
        """Add some input to the bit buffer."""
        if self._input_at >= len(self._input):
            assert self._view is not None
            self._input = self._view.read(_READ)
            self._input_at = 0
            if not self._input:
                raise _Damage(
                    TruncatedError, "the Zoo LZW data ends before its end code"
                )
        data = self._input[self._input_at : self._input_at + _REFILL]
        self._input_at += len(data)
        self._bits |= int.from_bytes(data, "little") << self._bit_count
        self._bit_count += 8 * len(data)

    def _decode(self, want: int) -> bytes:
        """At least ``want`` bytes, or fewer when the member ends, or before damage,
        which the next read then raises."""
        out = bytearray()
        try:
            self._decode_into(out, want)
        except _Damage as damage:
            self._damage = damage.error, damage.message
        except BaseException as exc:
            if isinstance(exc, MemoryError) or not isinstance(exc, Exception):
                # It can land between two steps of one code, and decoding on would
                # return wrong bytes.
                self._broken = True
            else:
                # A read of the stored bytes that failed took nothing from the decoder.
                if out and isinstance(exc, CorruptionError):
                    # Those are damaged: their stream raises that again on the next
                    # read, after the bytes before it.
                    return bytes(out)
                self._out, self._out_at = bytes(out), 0
            raise
        return bytes(out)

    def _decode_into(self, out: bytearray, want: int) -> None:
        prefix, suffix = self._prefix, self._suffix
        while len(out) < want:
            width = self._width
            while self._bit_count < width:
                self._refill()
            code = self._bits & ((1 << width) - 1)
            self._bits >>= width
            self._bit_count -= width

            if code == _END:
                self._ended = True
                break
            if code == _CLEAR:
                self._width = _MIN_BITS
                self._next = _FIRST_ENTRY
                self._previous = -1
                continue
            new = self._next
            if self._previous < 0:
                if code > 0xFF:
                    raise _Damage(
                        CorruptionError,
                        f"the Zoo LZW data has code {code} where a byte must be",
                    )
                entry = bytearray((code,))
            else:
                if code > new or code >= _MAX_CODES:
                    raise _Damage(
                        CorruptionError,
                        f"the Zoo LZW data has code {code}, and the table ends at "
                        f"{new - 1}",
                    )
                entry = bytearray()
                at = code
                if at == new:
                    # The entry this code is about to make: the one before it, then
                    # that one's first byte.
                    entry.append(self._first)
                    at = self._previous
                # A prefix is always an older code, so the walk ends.
                while at > 0xFF:
                    entry.append(suffix[at])
                    at = prefix[at]
                entry.append(at)
                entry.reverse()
                if new < _MAX_CODES:
                    prefix[new] = self._previous
                    suffix[new] = at
                    self._next = new + 1
                    if new + 1 == 1 << width and width < _MAX_BITS:
                        self._width = width + 1
            if len(entry) > self._left:
                raise _Damage(
                    CorruptionError,
                    "the Zoo LZW data decodes to more than the member's size",
                )
            self._left -= len(entry)
            out += entry
            self._previous = code
            self._first = entry[0]

    def _check_rest(self) -> None:
        """Refuse a set bit after the end code. What it finds stays in the buffer, so
        a second read past the end raises again."""
        assert self._view is not None
        rest = self._input[self._input_at :]
        while not self._bits and rest.count(0) == len(rest):
            self._input, self._input_at = self._view.read(_READ), 0
            rest = self._input
            if not rest:
                return
        raise CorruptionError("the Zoo LZW data goes on after its end code")

    @override
    def read(self, n: int = -1, /) -> bytes:
        if self._broken:
            raise ArchiveyUsageError(
                "an interrupt or a MemoryError stopped an earlier read part-way: open "
                "the member again"
            )
        try:
            return self._read(n)
        except Exception:
            raise
        except BaseException:
            # An interrupt can land after bytes left ``_out`` or the decoder and
            # before the line that keeps them: reading on would skip them.
            self._broken = True
            raise

    def _read(self, n: int) -> bytes:
        while self._out_at >= len(self._out):
            if self._damage is not None:
                error, message = self._damage
                raise error(message)
            if self._ended:
                self._check_rest()
                return b""
            self._out = self._decode(min(n, _DECODE))
            self._out_at = 0
        data = self._out[self._out_at : self._out_at + n]
        self._out_at += len(data)
        return data

    @override
    def close(self) -> None:
        if self._view is not None:
            self._view.close()
        super().close()
