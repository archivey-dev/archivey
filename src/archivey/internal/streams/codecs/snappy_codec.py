"""Snappy: the ``.sz`` files of Snappy's framing format.

The chunks are parsed and checked in Python (``snappy_framed``); a raw block is decoded
by ``compress-utils`` or ``cramjam`` when installed, and the CRC-32C by
``google-crc32c`` or ``crc32c``. archivey-speedups does a job that has no package, and
Python does it without that one. None of them is required. Under
``ProcessIsolation.NATIVE_DECODERS`` the packages run in a decoder child, and so does
archivey-speedups' block decoder.

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the compressors package (``openspec/changes/plugin-platform``). The
packages are the handler's :attr:`~archivey.formats.CodecHandler.speedups`, built by
``call.native(optional=True)`` (``snappy_worker.SnappyNative``). Until the manifest
exists, core's codec table names :class:`SnappyHandler` and loads it on the first
decode (``internal/streams/codecs/core_handler.py``).
"""

from __future__ import annotations

import typing
from typing import TYPE_CHECKING

from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.formats import CodecCall, CodecHandler, Magic
from archivey.internal.streams.codecs.snappy_framed import (
    STREAM_IDENTIFIER,
    SnappyFormatError,
    SnappyFramedDecompressor,
    chunk_decoder,
)
from archivey.internal.streams.codecs.snappy_worker import CRCS, DECODERS

# ``typing.override`` (Python 3.12) where there is one. A codec written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)


class SnappyHandler(CodecHandler):
    """Snappy framed streams: one :class:`SnappyFramedDecompressor` per file."""

    # No ``stream_format``: Snappy keeps the built-in ``StreamFormat.SNAPPY``, which a
    # handler cannot declare and ``register_codec`` would refuse. Core's table gives
    # it (``core_handler``).
    magic = (Magic(0, STREAM_IDENTIFIER),)
    # Every chunk carries a CRC-32C of its decoded data, checked before it is returned.
    checks_content = True
    # A repeated stream identifier is a chunk of the same stream, so the decompressor
    # reads concatenated streams itself, to the end of the input.
    concatenated = False
    # Every data chunk is a raw block of its own: a decode can start at any data
    # chunk, and with declared seek demand or restart points every chunk it checks is
    # a seek point.
    restart_points = True
    native = "archivey.internal.streams.codecs.snappy_worker:SnappyNative"
    # The block decoders, then the CRC-32C packages, each in archivey's order.
    speedups = DECODERS + CRCS

    @override
    def decompressor(self, call: CodecCall) -> SnappyFramedDecompressor:
        # A chunk is at most 64 KiB decoded and about 76 KiB compressed, whatever the
        # input declares, so there is no declared size to check against the limits.
        return SnappyFramedDecompressor(chunk_decoder(call), restart=call.restart)

    @override
    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, SnappyFormatError):
            return CorruptionError(f"Error reading Snappy stream: {exc}")
        return None
