"""What the salvage searches of zstd and LZ4 frames share (:mod:`.whole_unit_segments`):
both decode through the codec's own one-frame decompressor (:mod:`.framed_decoder`)."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, BinaryIO

from archivey.exceptions import (
    CorruptionError,
    UnsupportedFeatureError,
)
from archivey.internal.overrides import override
from archivey.internal.streams.codecs.base import CodecParams
from archivey.internal.streams.codecs.whole_unit_segments import WholeUnitSegments
from archivey.internal.streams.decompressor_stream import (
    DecompressorStream,
    release_decoder,
)

if TYPE_CHECKING:
    from archivey.formats import Decompressor
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.archive_stream import ExceptionTranslator
    from archivey.internal.streams.codecs.segments import StreamSegment


class _FrameDecode:
    """The decode of one frame (:class:`~.whole_unit_segments.UnitDecode`). It raises
    the library's errors as archivey's."""

    def __init__(self, decomp: Decompressor, translate: ExceptionTranslator) -> None:
        self._decomp = decomp
        self._translate = translate

    @property
    def eof(self) -> bool:
        return self._decomp.eof

    def decompress(self, data: bytes, max_length: int) -> bytes:
        if not data and self._decomp.needs_input:
            return b""
        try:
            return self._decomp.decompress(data, max_length)
        except Exception as exc:
            known = self._translate(exc)
            if known is None:
                raise
            raise known from exc

    def close(self) -> None:
        release_decoder(self._decomp)


class FrameSegments(WholeUnitSegments):
    """A codec's frames as segments (module docstring)."""

    # Only a frame that sets the flag for one carries a check: ``segment_flags``.
    every_unit_checked = False

    @override
    def decode_unit(self, config: StreamConfig) -> _FrameDecode:
        codec = self.stream_codec()
        factory = codec.decompressor_factory(CodecParams(), config)
        return _FrameDecode(factory(None), codec.translator(config))

    @override
    def refuses(self, exc: Exception, config: StreamConfig) -> bool:
        return isinstance(exc, (CorruptionError, UnsupportedFeatureError))

    @override
    def engine(
        self, source: BinaryIO, segment: StreamSegment, config: StreamConfig
    ) -> DecompressorStream:
        config = replace(
            config, seekable=False, restart_points=config.records_restart_points
        )
        return self.stream_codec().open_framed(
            source, CodecParams(), config, owns_inner=True
        )
