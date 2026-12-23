"""The content checks archivey keeps for a format that a package of its own reads.

A format of the hint table (``format_table.HINTED_FORMATS``) is recognised on every
install, whether or not its package is there and whatever providers a caller allows. For
most, signatures and extensions are enough, and those are data. A format with no
signature strong enough to be data, that an outer format would otherwise be read in
place of (a binary CPIO inside a ``.gz``), has a check here instead, which archivey runs
itself (``openspec/changes/plugin-platform``, ruling R13).

The bar for one is high: arithmetic over the bytes detection already holds, in a few
lines, with no decoding and no reading.
"""

from __future__ import annotations

import struct

from archivey.detection import DetectionConfidence


def binary_cpio(prefix: bytes) -> DetectionConfidence:
    """A binary CPIO header: the two-byte magic (``0o070707`` as a 16-bit word, in
    either byte order) is too weak a signature alone, so the header must also hold a
    name of the size it declares, ending in a NUL. The check tells yes from no, so a
    match is ``PROBABLE``."""
    if len(prefix) < 26:
        return DetectionConfidence.REJECTED
    for order, magic in (("<", b"\xc7\x71"), (">", b"\x71\xc7")):
        if prefix[:2] != magic:
            continue
        name_size = struct.unpack_from(f"{order}H", prefix, 20)[0]
        end = 26 + name_size
        if 1 < name_size and end <= len(prefix) and prefix[end - 1] == 0:
            return DetectionConfidence.PROBABLE
        return DetectionConfidence.REJECTED
    return DetectionConfidence.REJECTED
