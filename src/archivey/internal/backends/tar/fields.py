"""The fixed fields of a 512-byte TAR header: where its numbers sit, how each is read,
and the checksum that guards them.

What the parser (``tar/parser.py``) and the salvage header search (``tar/search.py``)
both read a block with.
"""

from __future__ import annotations

import re
import struct
import zlib
from functools import lru_cache
from typing import Literal

BLOCKSIZE = 512
# A size or offset past this is no file's size: seeking there fails (OverflowError,
# EINVAL) on every stream archivey reads from.
MAX_OFFSET = 2**63 - 1

POSIX_MAGIC = b"ustar\x00"
GNU_MAGIC = b"ustar  \x00"


class BadNumber(ValueError):
    pass


# C ``isspace`` in the C locale, which is what GNU tar skips and stops at.
_BLANKS = b" \t\n\v\f\r"
# An octal header field after its optional leading NUL: blanks, digits, then a NUL, a
# blank or the end of the field. The bytes after that terminator are not read. The run
# of blanks is possessive (``*+``): in " 5x" the blank before the digit must not be
# taken for the terminator of a number with no digits.
_OCTAL_FIELD = re.compile(
    rb"[" + _BLANKS + rb"]*+([0-7]*)(?:[\x00" + _BLANKS + rb"]|\Z)"
)
_HIGH_BYTES = bytes(range(0x80, 0x100))


def parse_number(field: bytes) -> int:
    """A numeric header field: octal or GNU base-256.

    Octal is read the way GNU tar 1.35 reads it (``from_header``): one leading NUL is
    skipped (an old writer of unknown vintage put one there when the previous field
    overflowed), then leading blanks, then octal digits up to the first byte that is not
    one. That byte must be a NUL or a blank, or the end of the field; whatever follows
    it is ignored, as GNU tar ignores it (``tarfile`` too, after a NUL). A field with no
    digits is 0, as ``tarfile`` reads it (GNU tar reports a field of only blanks and
    reads it as -1). Base-256 is flagged by the first byte: ``0x80`` positive, ``0xFF``
    negative (two's complement over the field).

    Every field, the checksum included, is read this way: GNU tar reads the checksum
    with the same function, and the checksum itself is what guards the header.

    The base-256 form is ``tarfile``'s: a field starting with any other byte that has
    the high bit set, ``0x81`` for one, is :class:`BadNumber` here. GNU tar 1.35 flags
    base-256 by ``0x80`` and ``0xFF`` alone too, so any other high-bit byte is not a
    number to it either: it reports "where numeric ... value expected" and skips the
    header for a ``size``, or lists -1 for an id or a time (measured 2026-10-30).
    Refusing the header here keeps one answer for every field. No real archive loses
    anything by it: such a field would hold a value of at least 2**56 in magnitude.
    """
    if not field:
        return 0
    first = field[0]
    if first == 0x80 or first == 0xFF:
        value = int.from_bytes(field[1:], "big")
        if first == 0xFF:
            value -= 1 << (8 * (len(field) - 1))
        return value
    # The leading NUL is skipped whenever it is there (``where += !*where``), never
    # matched as the terminator of an empty number: "\0junk" is not a number.
    match = _OCTAL_FIELD.match(field, 1 if first == 0 else 0)
    if match is None:
        raise BadNumber(field)
    digits = match.group(1)
    return int(digits, 8) if digits else 0


def records_no_time(block: bytes) -> bool:
    """Whether the ``mtime`` field of ``block``, which :func:`parse_number` reads as 0,
    is 0 only because no digit was read. Then there is no time, not the epoch, whatever
    follows the byte that ended the number."""
    field = block[_MTIME_FIELD]
    if field[0] == 0x80:
        return False
    return not field[1 if field[0] == 0 else 0 :].lstrip(_BLANKS)[:1].isdigit()


# Adler-32's low 16 bits are 1 plus the byte sum modulo 65521. A piece of 256 bytes
# sums to at most 255 * 256 = 65280, below the modulus, so each piece's value is the
# exact sum. It saves about 1 µs per header over ``sum()`` on CPython 3.11 and 3.12;
# re-check with benchmarks/tar_listing_baseline.py before keeping or dropping it.
_SUM_PIECE = 256


def _byte_sum(data: bytes) -> int:
    """``sum(data)``, computed in C."""
    total = 0
    for start in range(0, len(data), _SUM_PIECE):
        total += (zlib.adler32(data[start : start + _SUM_PIECE]) & 0xFFFF) - 1
    return total


def checksum_matches(block: bytes, stored: int) -> Literal["unsigned", "signed"] | None:
    """Which sum of ``block``, with its checksum field as spaces, ``stored`` is:
    ``"unsigned"``, ``"signed"``, or ``None`` when it is neither.

    Old SunOS and Ultrix tars summed signed bytes; GNU tar and ``tarfile`` accept
    either sum. The signed one is SIGNED_CHECKSUM: no current writer produces it.
    """
    unsigned = _byte_sum(block) - sum(block[148:156]) + 8 * 0x20
    if stored == unsigned:
        return "unsigned"
    rest = block[:148] + block[156:]
    high = len(rest) - len(rest.translate(None, _HIGH_BYTES))
    return "signed" if stored == unsigned - 256 * high else None


NUMBER_FIELDS = (
    ("mode", 100, 108),
    ("uid", 108, 116),
    ("gid", 116, 124),
    ("size", 124, 136),
    ("mtime", 136, 148),
)
# Read again by :func:`records_no_time` when it reads as 0.
_MTIME_FIELD = slice(*NUMBER_FIELDS[-1][1:])
NO_DIGIT = b"\x00" + _BLANKS
# The five numeric fields in NUMBER_FIELDS order, as raw bytes, in one C call. A test
# checks that it cuts the same bytes as NUMBER_FIELDS. The device numbers are not among
# them: they are read only for a device (``parser._DEVICE_NUMBER_TYPES``).
split_numbers = struct.Struct("100x8s8s8s12s12s364x").unpack
# Most numeric fields repeat across an archive (mode, ids, the device numbers, often
# the times), so a cache hit replaces the strip/translate/int. Bounded, so a hostile
# archive of distinct values costs a cache miss per field and no more memory. Measured
# per header against a plain dict lookup: the same within noise.
cached_number = lru_cache(maxsize=4096)(parse_number)
