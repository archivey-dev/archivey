"""One whole deflate block decoded where ``process_isolation`` says, for the small
decodes a reader or a detection check makes itself, outside the codec layer.

A caller with ``ProcessIsolation.NATIVE_DECODERS`` is promised that no native decoder
sees archive data in its own process, zlib included. A reader that calls ``zlib`` itself
breaks that, so it calls :func:`inflate_block`. The codec layer's own streams choose
through ``StreamConfig.natives``.

archivey's own format packages use these names too (``tests/public_names.py``).
"""

from __future__ import annotations

import zlib

from archivey.config import ProcessIsolation
from archivey.internal.streams.codecs.isolated import natives_for


def inflate_block(
    isolation: ProcessIsolation,
    data: bytes,
    max_length: int,
    *,
    wbits: int = zlib.MAX_WBITS,
    zdict: bytes | None = None,
    stream: object | None = None,
) -> tuple[bytes, bool]:
    """The first ``max_length`` bytes (1 or more) that ``data`` inflates to, and whether
    the deflate stream ended there. Bytes after its end are ignored.

    Raises ``zlib.error`` on damaged data, in a child process too, and
    ``ResourceUnavailableError`` when ``isolation`` asks for a child and none can run.
    ``stream`` stands for the one stream the blocks belong to
    (``StreamConfig.child_stream``)."""
    decoder = natives_for(isolation, stream).zlib_decompressobj(wbits, zdict)
    try:
        return decoder.decompress(data, max_length), decoder.eof
    finally:
        # Gives the child back now: PyPy collects a dropped proxy much later.
        close = getattr(decoder, "close", None)
        if close is not None:
            close()
