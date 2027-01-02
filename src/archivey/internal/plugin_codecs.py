"""``ReaderContext.decompress`` and the calls beside it: archivey's codec layer as a
plugin's reader uses it."""

from __future__ import annotations

import io
import lzma
import weakref
from collections.abc import (
    Callable,
)
from typing import Any, BinaryIO

from archivey.config import ArchiveyConfig
from archivey.exceptions import (
    CorruptionError,
    PluginError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    _TakenBytes,
)
from archivey.internal.config import (
    StreamConfig,
    check_decoder_memory,
)
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.open_names import is_plugin_name
from archivey.internal.plugin_streams import full_count
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.streams.codecs import (
    Codec,
    CodecId,
    CodecParams,
    codec_for_stream_format,
    decode_lzma_filter_properties,
    open_codec_stream,
)
from archivey.internal.streams.read_hints import mark_read_span, read_span_hint
from archivey.internal.streams.streamtools import (
    is_seekable,
    source_byte_size,
)
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    StreamFormat,
)

# Methods that a package decodes, by name: they have no constant.
_LZ4 = CompressionAlgorithm("lz4")
_LZO = CompressionAlgorithm("lzo")

# The stream formats ``ReaderContext.decompress(one_stream=True)`` reads: those whose
# decoder refuses a byte after its end, as a ZIP or 7z member's does (under rapidgzip,
# zlib streams with a forged last trailer read as one, as in a ZIP member). gzip, whose
# decoders skip what follows its last member, and the others are refused there.
_ONE_STREAM_FORMATS = frozenset(
    {
        StreamFormat.ZLIB,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.LZMA_ALONE,
        StreamFormat.ZSTD,
        StreamFormat("lz4"),
        StreamFormat("br"),
    }
)

# The methods ``ReaderContext.decompress`` decodes. PPMd, the branch filters and RAR
# need parameters or framing a plain method name cannot carry.
PLUGIN_CODECS: dict[CompressionAlgorithm, Codec] = {
    CompressionAlgorithm.STORED: Codec.STORED,
    CompressionAlgorithm.DEFLATE: Codec.DEFLATE,
    CompressionAlgorithm.DEFLATE64: Codec.DEFLATE64,
    CompressionAlgorithm.BZIP2: Codec.BZIP2,
    CompressionAlgorithm.ZSTD: Codec.ZSTD,
    CompressionAlgorithm("lz4"): Codec.LZ4,
    CompressionAlgorithm("brotli"): Codec.BROTLI,
    CompressionAlgorithm.LZMA: Codec.LZMA,
    CompressionAlgorithm.LZMA2: Codec.LZMA2,
    CompressionAlgorithm.XZ: Codec.XZ,
    CompressionAlgorithm("lzo"): Codec.LZO,
    CompressionAlgorithm("lzw"): Codec.UNIX_COMPRESS,
    CompressionAlgorithm("bzip3"): Codec.BZIP3,
}


class PluginCodecs:
    """The codec calls of one plugin reader's :class:`~archivey.formats.ReaderContext`.

    They run only while a call into the plugin does, so under the lock that call
    holds."""

    def __init__(
        self,
        *,
        config: ArchiveyConfig,
        decoder_config: StreamConfig,
        usage: ResourceUsageRecorder,
        collector: DiagnosticCollector,
        format: ArchiveFormat,
        archive_name: str | None,
        plugin_error: Callable[[str], PluginError],
    ) -> None:
        self._config = config
        self._decoder_config = decoder_config
        self._usage = usage
        self._collector = collector
        self._format = format
        self._archive_name = archive_name
        self._plugin_error = plugin_error
        # The ``take()`` streams that archivey reads for the plugin: one given to
        # ``ReaderContext.decompress``, whose decoder reads it, and one an inner reader
        # was given as it is (``PluginNests``; a pipe, where no view of the bytes can
        # be had). The plugin cannot end one of these itself
        # (``SequentialReaderAdapter._take_span_checked``).
        self.takes_given_inward: weakref.WeakSet[_TakenBytes] = weakref.WeakSet()

    def refuse_off_by_policy(self, method: object) -> None:
        """Refuse a codec ``config.formats`` turns off, before its code runs."""
        if not isinstance(method, (StreamFormat, CompressionAlgorithm)):
            return
        refusal = self._config.formats._codec_refusal(method)
        if refusal is not None:
            raise UnsupportedFeatureError(
                refusal, source_format=self._format, archive_name=self._archive_name
            )

    def decompress(
        self,
        data: BinaryIO,
        method: CompressionAlgorithm | StreamFormat,
        size: int | None,
        properties: bytes | None,
        one_stream: bool = False,
        *,
        block: bool = False,
    ) -> BinaryIO:
        """``ReaderContext.decompress``: ``data`` through archivey's codec layer.

        ``one_stream`` keeps the member decoder config's ``refuse_input_after_end``
        for a stream format too, and bzip2 and LZMA Alone end at their first stream.
        ``block`` is :meth:`decompress_block`'s: ``LZ4`` is then one raw block."""
        taken = data if isinstance(data, _TakenBytes) else None
        # Full-count here, where a plugin's stream enters the codec layer: STORED hands
        # it straight through, and no codec below would refuse an over-read for it.
        data = full_count(data)
        whole_file = not one_stream
        call = "decompress_block" if block else "decompress"
        self.refuse_off_by_policy(method)
        is_stream = isinstance(method, StreamFormat)
        if one_stream and is_stream and method not in _ONE_STREAM_FORMATS:
            raise UnsupportedFeatureError(
                f"ReaderContext.{call}(one_stream=True) does not decode "
                f"{method.name}: its decoder cannot refuse bytes after its end",
                source_format=self._format,
                archive_name=self._archive_name,
            )
        codec: CodecId | None
        if is_stream:
            try:
                codec = codec_for_stream_format(method)
            except KeyError:
                codec = None
        elif block and method == _LZ4:
            codec = Codec.LZ4_BLOCK
        else:
            codec = PLUGIN_CODECS.get(method)
        if codec is None:
            raise UnsupportedFeatureError(
                f"ReaderContext.{call}() does not decode {method.name}",
                source_format=self._format,
                archive_name=self._archive_name,
            )
        params = self._params(
            codec, method, size, properties, is_stream=is_stream and whole_file
        )
        # Per call, as ZIP fills them per member (``_member_decoder_config``): the
        # output size, and the input size while ``data`` is at its start. The
        # accelerators choose by them, and rapidgzip's length check needs the first.
        changes: dict[str, Any] = {"expected_decompressed_size": size}
        if is_stream and whole_file:
            # A whole stream reads as a file of its format does: bytes after its end
            # are reported (``ARCHIVE_TRAILING_DATA``), not refused. Most stream
            # codecs have no refusal; the report is what they all share.
            changes["refuse_input_after_end"] = False
            changes["report_trailing_data"] = True
        if not is_seekable(data) or data.tell() == 0:
            input_size = source_byte_size(data)
            if input_size is not None:
                changes["compressed_input_size"] = input_size
        decoded = open_codec_stream(
            codec,
            data,
            config=copy_with(self._decoder_config, **changes),
            params=params,
            collector=self._collector,
        )
        if taken is not None:
            # The decoder reads the take from here on, and how far is not the
            # plugin's to say (``_take_span_checked``). Only now: a refusal above
            # opened no decoder, and the take is still the plugin's to finish.
            self.takes_given_inward.add(taken)
        # A decoder over a view reads the view's span.
        hint = read_span_hint(data)
        if hint is not None:
            mark_read_span(decoded, hint)
        return decoded

    def check_library(self, method: CompressionAlgorithm) -> None:
        """``ReaderContext.check_compression_allowed`` past the policy:
        ``PackageNotInstalledError`` when the library ``method`` decodes with is
        missing or the policy turns it off, as the decode itself would raise it.

        For ``LZ4`` it asks for ``lz4.block`` only, what a raw block needs (SquashFS
        asks at open, then decodes blocks); a frame decode also needs ``lz4.frame``,
        which ``decompress()`` itself asks for."""
        codec: CodecId | None
        if method == _LZ4:
            codec = Codec.LZ4_BLOCK
        else:
            codec = PLUGIN_CODECS.get(method)
        if codec is None:
            return
        from archivey.internal.streams.codecs.registry import stream_codec

        try:
            sc = stream_codec(codec)
        except KeyError:
            return
        excluded = self._config.formats._libraries_off
        if not sc.available(excluded):
            error = sc._missing(f"{method.name} data", excluded=excluded)
            error.archive_name = self._archive_name
            raise error

    def decompress_block(
        self,
        data: bytes,
        method: CompressionAlgorithm | StreamFormat,
        size: int,
        one_stream: bool,
    ) -> bytes:
        """``ReaderContext.decompress_block``: one block, held whole, decoded to at
        most ``size`` bytes (its ``max_size``)."""
        if method in (CompressionAlgorithm.LZMA, CompressionAlgorithm.LZMA2):
            # Raw LZMA needs properties the call cannot carry.
            raise self._plugin_error(
                f"decompress_block() does not take {method.name}, whose data needs "
                "properties; use decompress()"
            )
        # The block is held whole: up to ``size`` decoded bytes in memory, whatever
        # the method, so ``size`` is refused above max_decoder_memory before the decode.
        check_decoder_memory(
            size,
            limits=self._decoder_config.decoder_limits,
            what="the decoded block size",
            usage=self._usage,
        )
        # Only raw LZO1X and a raw LZ4 block take the size, as the most they decode
        # to; another method's ``size`` is an exact length (raw LZMA1 ends there).
        sized = method in (_LZO, _LZ4)
        with self.decompress(
            io.BytesIO(data),
            method,
            size if sized else None,
            None,
            one_stream,
            block=True,
        ) as decoded:
            try:
                out = decoded.read(size + 1)
                # A codec reports a cut stream or a bad check value on the read after
                # its data ends, so read on until it ends.
                while len(out) <= size and (more := decoded.read(size + 1 - len(out))):
                    out += more
            except TruncatedError as exc:
                # The block was handed over whole: a stream that stops early means a
                # damaged block, not a cut-off one.
                raise CorruptionError(str(exc)) from None
        if len(out) > size:
            raise CorruptionError(f"a block decodes to more than {size} bytes")
        return out

    def _params(
        self,
        codec: CodecId,
        method: CompressionAlgorithm | StreamFormat,
        size: int | None,
        properties: bytes | None,
        *,
        is_stream: bool,
    ) -> CodecParams:
        """The codec parameters for one ``decompress`` call: what ``codec`` needs
        beyond the bytes, read from the call's ``size`` and ``properties``.
        ``is_stream`` says ``method`` is a stream format read as a whole file
        (``decompress``), not a member's method or a stream format read with
        ``one_stream``."""
        # A bzip2 member is one stream, as in ZIP and 7z: a further stream after its
        # end is refused. So is LZMA Alone, which has no further streams of its own,
        # read with ``one_stream`` (a XAR member). Zstd and LZ4 data
        # may be several frames, read together (RFC 8878, the LZ4 frame format), and xz
        # several streams with their padding, as a ZIP xz member may. A stream format
        # read as a file (``decompress``) is read as a file of that format is, so a
        # ``.bz2`` stream may hold several, as bzip2 itself decodes them.
        params = CodecParams(
            single_stream=not is_stream and codec in (Codec.BZIP2, Codec.LZMA_ALONE)
        )
        if isinstance(method, StreamFormat) and is_plugin_name(method):
            # A registered codec parses its own properties (``CodecCall``).
            params = CodecParams(unpack_size=size, properties=properties)
        if codec is Codec.LZMA or codec is Codec.LZMA2:
            want = 5 if codec is Codec.LZMA else 1
            if properties is None or len(properties) != want:
                raise CorruptionError(
                    f"{method.name} needs {want} bytes of properties, got "
                    f"{'none' if properties is None else len(properties)}",
                    source_format=self._format,
                    archive_name=self._archive_name,
                )
            what = f"{self._format.display_name} {method.name} member"
            filter_id = lzma.FILTER_LZMA1 if codec is Codec.LZMA else lzma.FILTER_LZMA2
            # Its own params, with no ``single_stream``: raw LZMA needs none.
            params = CodecParams(
                filters=[
                    decode_lzma_filter_properties(filter_id, properties, what=what)
                ],
                # Raw LZMA1 may have no end marker: it stops at the stored size.
                unpack_size=size if codec is Codec.LZMA else None,
            )
        if codec is Codec.LZO:
            if size is None:
                raise UnsupportedFeatureError(
                    "ReaderContext.decompress() needs size= for LZO: raw LZO1X does "
                    "not store its decoded length",
                    source_format=self._format,
                    archive_name=self._archive_name,
                )
            params = CodecParams(unpack_size=size)
        if codec is Codec.LZ4_BLOCK:
            params = CodecParams(unpack_size=size)
        return params
