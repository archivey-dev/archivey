"""The native decoder objects the codecs build, all in this process.

Every native decoder construction in the codec layer goes through a :class:`Natives`,
which notes what the decoder allocates (``native_memory``) where PyPy needs to know. A
codec that decodes in a child process chooses that itself: rapidgzip
(``rapidgzip_child``) and a package codec's ``CodecCall.native``.
"""

from __future__ import annotations

import lzma
import zlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from archivey.internal.streams.codecs import deps
from archivey.internal.streams.native_memory import note_native_memory

if TYPE_CHECKING:
    from archivey.formats import Decompressor


class ZlibDecompressor(Protocol):
    """``zlib.decompressobj()``'s surface."""

    def decompress(self, data: bytes, max_length: int = ..., /) -> bytes: ...

    def flush(self, length: int = ..., /) -> bytes: ...

    @property
    def eof(self) -> bool: ...

    @property
    def unused_data(self) -> bytes: ...

    @property
    def unconsumed_tail(self) -> bytes: ...


# What a decoder of an unknown stream most likely holds outside PyPy's heap
# (``native_memory`` has why it matters and which decoders report). liblzma: the
# dictionary of the default preset (6). zstd: the largest window of the levels a
# default compressor picks.
_TYPICAL_DECODER_MEMORY = 8 << 20
# libbz2: the default (and largest) 900 kB block size.
_BZ2_DECODER_MEMORY = 3600 << 10


def _lzma_decoder_memory(
    memlimit: int | None, filters: list[dict[str, Any]] | None
) -> int:
    """What a liblzma decoder most likely allocates: the dictionary a raw filter chain
    names, else the default one, never more than ``memlimit``."""
    estimate = _TYPICAL_DECODER_MEMORY
    if filters is not None:
        estimate = max(
            (
                int(f.get("dict_size", _TYPICAL_DECODER_MEMORY))
                for f in filters
                if f.get("id") in (lzma.FILTER_LZMA1, lzma.FILTER_LZMA2)
            ),
            default=_TYPICAL_DECODER_MEMORY,
        )
    return estimate if memlimit is None else min(estimate, memlimit)


def _zstd_decoder_memory(options: Mapping[int, int] | None) -> int:
    """What a zstd decoder most likely holds: the typical window, never more than the
    ``window_log_max`` it is given.

    A frame can declare a window up to that cap (2 GiB under the default
    ``max_decoder_memory``), and nothing frees it before a collection. Reporting the
    cap would force a major collection per decoder, so the estimate stays typical.
    """
    zstd = deps.zstd.load()
    assert zstd is not None
    log_max = (options or {}).get(zstd.DecompressionParameter.window_log_max)
    if log_max is None:
        return _TYPICAL_DECODER_MEMORY
    return min(_TYPICAL_DECODER_MEMORY, 1 << int(log_max))


class Natives:
    """Builds the native decoder objects. One shared instance: :data:`IN_PROCESS`."""

    def zlib_decompressobj(
        self, wbits: int = zlib.MAX_WBITS, zdict: bytes | None = None
    ) -> ZlibDecompressor:
        if zdict is None:
            return zlib.decompressobj(wbits)
        return zlib.decompressobj(wbits, zdict=zdict)

    def bz2_decompressor(self) -> Decompressor:
        import bz2

        decoder = bz2.BZ2Decompressor()
        note_native_memory(decoder, _BZ2_DECODER_MEMORY)
        return decoder

    def lzma_decompressor(
        self,
        format: int = lzma.FORMAT_AUTO,
        memlimit: int | None = None,
        filters: list[dict[str, Any]] | None = None,
    ) -> Decompressor:
        decoder = lzma.LZMADecompressor(
            format=format, memlimit=memlimit, filters=filters
        )
        note_native_memory(decoder, _lzma_decoder_memory(memlimit, filters))
        return decoder

    def zstd_decompressor(
        self, options: Mapping[int, int] | None = None
    ) -> Decompressor:
        """Needs zstd installed (``deps.zstd``); the codec checks first."""
        zstd = deps.zstd.load()
        assert zstd is not None
        decoder = zstd.ZstdDecompressor(options=options)
        note_native_memory(decoder, _zstd_decoder_memory(options))
        return decoder

    def inflater(self) -> Any:
        """An ``inflate64.Inflater``; needs inflate64 installed."""
        inflate64 = deps.inflate64.load()
        assert inflate64 is not None
        return inflate64.Inflater()


IN_PROCESS = Natives()
