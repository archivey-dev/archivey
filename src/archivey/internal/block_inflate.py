"""One whole deflate block decoded where ``process_isolation`` says, for the small
decodes a reader or a detection check makes itself, outside the codec layer.

A caller with ``ProcessIsolation.NATIVE_DECODERS`` is promised that no native decoder
sees archive data in its own process, zlib included. A reader that calls ``zlib`` itself
breaks that, so it calls :meth:`~archivey.formats.ReaderContext.inflate`, or the
``inflate`` a ``refines`` check is given, which are :func:`inflate_block`. The codec
layer's own streams choose through ``StreamConfig.natives``.
"""

from __future__ import annotations

import sys
import zlib

from archivey.config import ProcessIsolation
from archivey.exceptions import CorruptionError, PluginError
from archivey.internal.streams.codecs.isolated import natives_for
from archivey.internal.streams.decompressor_stream import release_decoder


def inflate_block(
    isolation: ProcessIsolation,
    data: bytes,
    max_size: int,
    *,
    wbits: int = zlib.MAX_WBITS,
    dictionary: bytes | None = None,
    stream: object | None = None,
) -> tuple[bytes, bool]:
    """The first ``max_size`` bytes (1 or more) that ``data`` inflates to, and whether
    the deflate stream ended there. Bytes after its end are ignored.

    Raises ``PluginError`` for a ``max_size`` that is not an ``int`` of 1 or more
    (zlib takes 0 as no limit), ``CorruptionError`` on damaged data, and
    ``ResourceUnavailableError`` when ``isolation`` asks for a child and none can run.
    ``stream`` stands for the one stream the blocks belong to
    (``StreamConfig.child_stream``): a bare ``object()``, as for :func:`natives_for`."""
    if type(max_size) is not int or max_size < 1:
        raise PluginError(f"inflate() takes a max_size of 1 or more, not {max_size!r}")
    # zlib takes a C ``ssize_t``, and no output is longer.
    max_size = min(max_size, sys.maxsize)
    decoder = natives_for(isolation, stream).zlib_decompressobj(wbits, dictionary)
    try:
        return decoder.decompress(data, max_size), decoder.eof
    except zlib.error as exc:
        raise CorruptionError(f"deflate data does not decode: {exc}") from exc
    finally:
        release_decoder(decoder)
