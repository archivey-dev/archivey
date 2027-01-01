"""One whole deflate block decoded for the small decodes a reader or a detection check
makes itself, outside the codec layer: :meth:`~archivey.formats.ReaderContext.inflate`,
and the ``inflate`` a ``refines`` check is given."""

from __future__ import annotations

import sys
import zlib

from archivey.exceptions import CorruptionError, PluginError


def inflate_block(
    data: bytes,
    max_size: int,
    *,
    wbits: int = zlib.MAX_WBITS,
    dictionary: bytes | None = None,
) -> tuple[bytes, bool]:
    """The first ``max_size`` bytes (1 or more) that ``data`` inflates to, and whether
    the deflate stream ended there. Bytes after its end are ignored.

    Raises ``PluginError`` for a ``max_size`` that is not an ``int`` of 1 or more
    (zlib takes 0 as no limit), and ``CorruptionError`` on damaged data."""
    if type(max_size) is not int or max_size < 1:
        raise PluginError(f"inflate() takes a max_size of 1 or more, not {max_size!r}")
    # zlib takes a C ``ssize_t``, and no output is longer.
    max_size = min(max_size, sys.maxsize)
    if dictionary is None:
        decoder = zlib.decompressobj(wbits)
    else:
        decoder = zlib.decompressobj(wbits, zdict=dictionary)
    try:
        return decoder.decompress(data, max_size), decoder.eof
    except zlib.error as exc:
        raise CorruptionError(f"deflate data does not decode: {exc}") from exc
