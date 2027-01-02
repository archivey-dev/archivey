"""Salvage's search for the next TAR header after damage: which blocks pass for a
header, and the scans that find one in a window of bytes.

:meth:`~archivey.internal.backends.tar.parser.TarWalker.salvage_search` picks the scan
and runs it.
"""

from __future__ import annotations

import re
from functools import lru_cache

from archivey.internal.backends.tar.fields import (
    BLOCKSIZE,
    GNU_MAGIC,
    NUMBER_FIELDS,
    POSIX_MAGIC,
    BadNumber,
    checksum_matches,
    parse_number,
)
from archivey.internal.salvage import HeaderSearch


def passes_header_search(block: bytes) -> bool:
    """Whether the 512-byte ``block`` passes salvage's header search: its checksum
    matches, and it has the magic ``ustar\\0`` (POSIX, PAX) or ``ustar  \\0`` (GNU),
    or it is a plausible v7 header (:func:`_plausible_v7`).

    A checksum is a byte sum that a random block passes about once in 2**17; the
    magic adds 48 bits. A v7 header has no magic: its checksum field must hold
    octal text in range and its five number fields octal numbers, which a random
    block passes far less often than its checksum (davi, 2026-11-26).
    """
    magic = block[257:265]
    if magic[:6] == POSIX_MAGIC or magic == GNU_MAGIC:
        try:
            stored = parse_number(block[148:156])
        except BadNumber:
            return False
    else:
        plausible = _plausible_v7(block)
        if plausible is None:
            return False
        stored = plausible
    return checksum_matches(block, stored) is not None


# What a writer puts in a v7 header's checksum field: an optional leading NUL, then
# spaces or zeros, octal digits, and a NUL or a space (GNU tar and tarfile write
# "%06o\0 ", v7 and others "%6o\0 " or seven digits and a NUL). Bytes after it are
# not read.
_V7_CHECKSUM = re.compile(rb"\x00?[ ]*([0-7]+)(?:[\x00 ]|\Z)")
# Any checksum: the sum of a block with 8 spaces in its checksum field is at least
# 8 * 0x20 (the rest zeros) and below 0o377000 (davi's bound, above the 504 * 255 +
# 256 that a block can sum to).
_V7_CHECKSUM_RANGE = range(0o400, 0o377000 + 1)
# A v7 number field: an optional leading NUL, spaces, at least one octal digit, then
# a NUL, a space or the end of the field. No base-256: it needs GNU magic.
_V7_NUMBER = re.compile(rb"\x00?[ ]*[0-7]+(?:[\x00 ]|\Z)")
# The bytes a checksum field holds as text, as bit flags: 1 for each (the octal
# digits, NUL and space), and 2 for a digit too (_checksum_text_at).
_CHECKSUM_TEXT_BYTES = bytes(
    3 if 0x30 <= c <= 0x37 else 1 if c in (0x00, 0x20) else 0 for c in range(256)
)


def _plausible_v7(block: bytes) -> int | None:
    """The checksum a ``block`` with no magic stores, when it is a plausible v7
    header: not a zero block, its checksum field octal text (not base-256) whose
    value is in :data:`_V7_CHECKSUM_RANGE`, and its mode, uid, gid, size and mtime
    octal numbers. ``None`` otherwise. The checksum itself is checked by the
    caller."""
    match = _V7_CHECKSUM.match(block[148:156])
    if match is None:
        return None
    stored = int(match.group(1), 8)
    if stored not in _V7_CHECKSUM_RANGE:
        return None
    for _name, lo, hi in NUMBER_FIELDS:
        if _V7_NUMBER.match(block[lo:hi]) is None:
            return None
    return stored


# How many bytes of a search's window the header scans take at a time
# (tar_header_search). Small enough that a header near the search's start ends the
# scan early (a flood of found headers), and large enough that the text-checksum
# scan's setup per stretch stays small next to the scan itself.
_FIND_STRETCH = 64 * BLOCKSIZE


def _ustar_at(window: bytes, start: int, last: int) -> int | None:
    """The first block start from ``start`` to ``last`` (both block starts in
    ``window``) whose block has the ``ustar`` magic and passes
    :func:`passes_header_search`; ``None`` if none. It jumps from one ``ustar`` to
    the next: most blocks hold none. The end bound lets a match start only at a
    candidate's magic up to ``last``."""
    look = start + 257
    while True:
        hit = window.find(b"ustar", look, last + 257 + 5)
        at = hit - 257
        if hit < 0 or at > last:
            return None
        if at % BLOCKSIZE == 0 and passes_header_search(window[at : at + BLOCKSIZE]):
            return at
        look = (at // BLOCKSIZE + 1) * BLOCKSIZE + 257


def _checksum_text_at(window: bytes, start: int, last: int) -> int | None:
    """The first block start from ``start`` to ``last`` (both block starts in
    ``window``, ``start`` <= ``last``) whose checksum field holds only octal digits,
    NULs and spaces, at least one digit among them, and that passes
    :func:`passes_header_search`; ``None`` if none.

    Each byte of the checksum field is taken for every block at once, as a strided
    slice mapped to bit flags (``bytes.translate``, :data:`_CHECKSUM_TEXT_BYTES`)
    and read as one integer with a byte per block. ANDed over the field's eight
    bytes, bit 0 of a block's byte says all are text; ORed, bit 1 says one is a
    digit. Only the blocks with both are checked, so the search runs no Python step
    per block (davi, 2026-11-26). The digit keeps out a field of only spaces, which
    indented source code has at byte 148 of about one block in fifteen."""
    count = (last - start) // BLOCKSIZE + 1
    stride_end = BLOCKSIZE * (count - 1) + 1
    ones = int.from_bytes(b"\x01" * count, "big")
    every = -1
    some = 0
    for k in range(148, 156):
        at = start + k
        flags = window[at : at + stride_end : BLOCKSIZE].translate(_CHECKSUM_TEXT_BYTES)
        value = int.from_bytes(flags, "big")
        every &= value
        if not every & ones:
            return None
        some |= value
    flags = (every & (some >> 1) & ones).to_bytes(count, "big")
    index = flags.find(1)
    while index >= 0:
        at = start + index * BLOCKSIZE
        if passes_header_search(window[at : at + BLOCKSIZE]):
            return at
        index = flags.find(1, index + 1)
    return None


@lru_cache(maxsize=1)
def tar_header_search() -> HeaderSearch:
    """Salvage's :class:`~archivey.internal.salvage.HeaderSearch` for TAR: every
    512-block from the archive's start, each checked by
    :func:`passes_header_search`.

    Two scans, and the first hit of either: one jumps from one ``ustar`` to the
    next, the other checks the blocks whose checksum field is text
    (:func:`_checksum_text_at`), which a v7 header needs. A ustar header whose
    checksum field holds other bytes (a tab, base-256) is found by the first."""

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        # The last candidate position examined: before ``stop``, and with the whole
        # block in the window.
        last = min(len(window) - BLOCKSIZE, stop - 1)
        if last < start:
            return None
        last -= (last - start) % BLOCKSIZE
        # Both scans run over one stretch of the window at a time, so a search
        # that finds a header near its start, as each of a run of headers does,
        # scans that stretch and not the whole window.
        lo = start
        while lo <= last:
            hi = min(last, lo + _FIND_STRETCH - BLOCKSIZE)
            ustar_hit = _ustar_at(window, lo, hi)
            before = hi if ustar_hit is None else ustar_hit - BLOCKSIZE
            if before >= lo:
                v7_hit = _checksum_text_at(window, lo, before)
                if v7_hit is not None:
                    return v7_hit
            if ustar_hit is not None:
                return ustar_hit
            lo = hi + BLOCKSIZE
        return None

    return HeaderSearch(
        find_header,
        step=BLOCKSIZE,
        max_header_size=BLOCKSIZE,
        # What a look at a hinted offset runs over the bytes before it, v7 headers
        # included (``SalvageSegments.confirm_hint``); the walk picks its own.
        unaligned=tar_shifted_header_search(),
        next_header=_block_after_data,
        end_mark=bytes(BLOCKSIZE),
    )


@lru_cache(maxsize=1)
def tar_unaligned_header_search() -> HeaderSearch:
    """Salvage's search for a TAR header at any byte offset, where the walk's phase
    is not proven (a later segment of a compressed stream, design §5): a block with
    the ``ustar`` magic (POSIX or GNU) that passes :func:`passes_header_search`. A v7
    header has no magic to anchor on, so this search takes none. It jumps from one
    ``ustar`` to the next."""

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        return _ustar_anywhere(window, start, min(len(window) - BLOCKSIZE, stop - 1))

    return HeaderSearch(find_header, step=1, max_header_size=BLOCKSIZE)


def _block_after_data(block: bytes) -> int | None:
    """How far past the header ``block`` the block after its data starts, by its size
    field; ``None`` when that does not read. A PAX record can override the size, and
    some writers give a link one that has no data after it: the block there then fails
    its check."""
    try:
        size = parse_number(block[124:136])
    except BadNumber:
        return None
    return None if size < 0 else BLOCKSIZE + size + -size % BLOCKSIZE


def _ustar_anywhere(window: bytes, start: int, last: int) -> int | None:
    """The first offset from ``start`` to ``last`` where a block with the ``ustar``
    magic passes :func:`passes_header_search`; ``None`` if none."""
    look = start + 257
    while look <= last + 257:
        hit = window.find(b"ustar", look, last + 257 + 5)
        if hit < 0:
            return None
        at = hit - 257
        magic = window[hit : hit + 8]
        if (magic[:6] == POSIX_MAGIC or magic == GNU_MAGIC) and passes_header_search(
            window[at : at + BLOCKSIZE]
        ):
            return at
        look = hit + 1
    return None


@lru_cache(maxsize=1)
def tar_shifted_header_search() -> HeaderSearch:
    """Salvage's search for a TAR header where the codec may have handed out a wrong
    count of bytes (``salvage_segments.counts_exactly``): as
    :func:`tar_unaligned_header_search` at every byte offset, and a v7 header, which
    has no magic, where a block starts when no byte was lost. An intact codec stream
    around a damaged tar is the case it keeps: nothing shifted there, and automake
    wrote v7 tars by default for years."""

    def find_header_at(window: bytes, start: int, stop: int, at: int) -> int | None:
        last = min(len(window) - BLOCKSIZE, stop - 1)
        # One stretch at a time, as tar_header_search scans.
        lo = start
        while lo <= last:
            hi = min(last, lo + _FIND_STRETCH - 1)
            ustar_hit = _ustar_anywhere(window, lo, hi)
            before = hi if ustar_hit is None else ustar_hit - 1
            first = lo + -(at + lo) % BLOCKSIZE
            if first <= before:
                v7_hit = _checksum_text_at(
                    window, first, before - (before - first) % BLOCKSIZE
                )
                if v7_hit is not None:
                    return v7_hit
            if ustar_hit is not None:
                return ustar_hit
            lo = hi + 1
        return None

    def find_header(window: bytes, start: int, stop: int) -> int | None:
        return find_header_at(window, start, stop, 0)

    return HeaderSearch(
        find_header, step=1, max_header_size=BLOCKSIZE, find_header_at=find_header_at
    )
