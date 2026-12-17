"""Raw LZO1X as a member method (a SquashFS block), and the choice of LZO1X block
decoder for it.

LZO1X has no stream framing of its own: a block is decoded whole, to a size the
container stores. Three decoders can decode a block, tried in this order:
``archivey-speedups`` (a Rust port of archivey's Python decoder) when it is installed
and allowed; ``compress-utils`` when it is installed and built with LZO1X, which is a
build option (``is_available``); and archivey's decoder in Python
(``lzo_decoder.lzo1x_decompress_python``). The ``.lzo`` file format ``lzop`` writes is
``lzop_codec``, which makes the same choice through public names.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO

from archivey.exceptions import (
    CorruptionError,
    ResourceUnavailableError,
    UnsupportedFeatureError,
)
from archivey.internal import kernels
from archivey.internal.config import StreamConfig, check_decoder_memory
from archivey.internal.overrides import override
from archivey.internal.streams.codecs import deps, speedups
from archivey.internal.streams.codecs.base import (
    Codec,
    CodecParams,
    CodecSource,
    StreamCodec,
)
from archivey.internal.streams.codecs.decoder_child import DecoderChildImportError
from archivey.internal.streams.codecs.isolated import IN_PROCESS, Natives
from archivey.internal.streams.codecs.lzo_decoder import (
    LzoError,
    lzo1x_decompress_python,
)
from archivey.internal.streams.decompressor_stream import (
    BaseDecoder,
    DecodeOut,
    Decoder,
    DecompressorStream,
    SeekPoint,
)
from archivey.types import MissingComponent, OptionalLibrary

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.internal.resource_usage import ResourceUsageRecorder


# What compress-utils says when its process-wide output cap, not the data, stops a
# decode (``CU_ERR_SIZE_LIMIT`` in 0.12.1).
_SIZE_LIMIT = "decompressed size exceeds configured limit"


def _child_has_lzo(package: deps.LazyOptional, natives: Natives) -> bool:
    """Whether compress-utils in a decoder child imports and has LZO1X, asked once."""
    if package.child_import_failed:
        return False
    has = package.child_has.get("lzo")
    if has is None:
        try:
            has = natives.lzo_available()
        except ResourceUnavailableError as exc:
            # Isolated, the package is only looked up here, not imported, so one
            # that is found but does not import fails in the child. Fall back as
            # ``deps.compress_utils.load()`` does in this process: the Python decoder
            # needs no child (DR-11). Any other reason no child starts still raises.
            # Only isolated decoders take note: this process may import it all the
            # same.
            if not isinstance(exc.__cause__, DecoderChildImportError):
                raise
            package.failed_in_child(exc.__cause__)
            return False
        package.child_has["lzo"] = has
    return has


def _compress_utils(
    excluded: frozenset[OptionalLibrary],
    natives: Natives = IN_PROCESS,
    usage: ResourceUsageRecorder | None = None,
) -> Callable[[bytes, int], bytes] | None:
    """compress-utils' LZO1X decoder, in this process or a child as ``natives`` says,
    or ``None`` when it is absent, ``excluded`` or built without LZO1X.

    In this process that is known here, and the caller records the backend. A child is
    asked on the first block, which falls back to the Python decoder when the answer
    is no; ``usage`` records ``compress_utils`` only once a child has it.
    """
    package = deps.compress_utils
    if OptionalLibrary.COMPRESS_UTILS in excluded or not natives.package_available(
        package
    ):
        return None
    if natives.isolated:
        if package.child_import_failed or package.child_has.get("lzo") is False:
            return None
    elif not natives.lzo_available():
        # compress-utils builds each algorithm as an option; without LZO1X it
        # refuses every block as it refuses damaged ones.
        return None
    errors = natives.lzo_errors()
    noted = not natives.isolated

    def decompress(data: bytes, limit: int) -> bytes:
        nonlocal noted
        if natives.isolated and not _child_has_lzo(package, natives):
            return lzo1x_decompress_python(data, limit)
        if not noted:
            noted = True
            if usage is not None:
                usage.note_backend(
                    "library", OptionalLibrary.COMPRESS_UTILS.value, "lzo"
                )
        try:
            return natives.lzo_decompress(data, limit)
        except errors as exc:
            if _SIZE_LIMIT in str(exc):
                # compress-utils' process-wide output cap
                # (``set_max_decompressed_size``) is the host's setting, not a
                # verdict on the data: decode the block here, under ``limit``.
                return lzo1x_decompress_python(data, limit)
            raise LzoError(str(exc)) from None
        except ResourceUnavailableError as exc:
            # As in ``_child_has_lzo``: a child that cannot import it now.
            if not isinstance(exc.__cause__, DecoderChildImportError):
                raise
            package.failed_in_child(exc.__cause__)
            return lzo1x_decompress_python(data, limit)

    return decompress


def _archivey_speedups(
    excluded: frozenset[OptionalLibrary],
    natives: Natives,
    usage: ResourceUsageRecorder | None,
) -> Callable[[bytes, int], bytes] | None:
    """archivey-speedups' LZO1X kernel when :func:`archivey.internal.kernels.lzo1x`
    picks it, with :func:`lzo1x_decompress_python`'s contract: at most ``limit``
    bytes, and :class:`LzoError` with the same message on damage. Under
    ``NATIVE_DECODERS`` each block decodes in a decoder child."""
    kernel = kernels.lzo1x(excluded, isolated=natives.isolated)
    if kernel.library is None:
        return None
    decode = kernel.decompress
    if usage is not None:
        usage.note_backend("library", kernel.library.value, "lzo")

    def decompress(data: bytes, limit: int) -> bytes:
        # ``max_size``: a SquashFS block gives only the most it may decode to.
        try:
            return decode(data, max_size=limit)
        except CorruptionError as exc:
            if kernels.caused_by_panic(exc):
                raise
            raise LzoError(str(exc)) from None

    return decompress


def lzo1x_decompressor(
    excluded: frozenset[OptionalLibrary] = frozenset(),
    natives: Natives = IN_PROCESS,
    usage: ResourceUsageRecorder | None = None,
) -> Callable[[bytes, int], bytes]:
    """The LZO1X block decoder to use, in this order (design question 11):
    archivey-speedups when installed and allowed; compress-utils when present, allowed
    and built with LZO1X; else :func:`lzo1x_decompress_python`, which is Python and so
    runs in this process whatever ``natives`` says. ``usage`` records the package that
    decodes."""
    kernel = _archivey_speedups(excluded, natives, usage)
    if kernel is not None:
        return kernel
    package = _compress_utils(excluded, natives, usage)
    if package is None:
        return lzo1x_decompress_python
    if usage is not None and not natives.isolated:
        usage.note_backend("library", OptionalLibrary.COMPRESS_UTILS.value, "lzo")
    return package


class Lzo1xDecoder(BaseDecoder):
    """A whole raw LZO1X member (a SquashFS block), decoded once its input has ended.

    LZO1X has no framing a decoder could stream over, and its end marker (17, 0, 0)
    can also occur inside the data, so the input is held whole and decoded at the end
    of the source. ``size`` is the most the data may decode to: a SquashFS block's
    decoded length is the block size or less. It also bounds the input held, to the
    most LZO1X takes to store that many bytes.
    """

    def __init__(self, decode_block: Callable[[bytes, int], bytes], size: int) -> None:
        self._decode_block = decode_block
        self._size = size
        # The most input any decodable LZO1X stream takes for ``size`` bytes, so longer
        # input is refused as it arrives rather than held. Only a literal run's
        # instruction byte takes input that is not output; a run (4 bytes or more,
        # after the first) is always followed by a match of 3 bytes or more, which
        # takes no more input than it writes. So at most one byte in 7 is extra, plus
        # the first run's byte and the 3-byte end marker. liblzo2's
        # ``lzo1x_worst_compress`` (``size // 16``) bounds what its compressor writes,
        # not what its decoder accepts, and a valid stream can be longer.
        self._max_input = size + size // 7 + 64 + 3
        self._in = bytearray()
        self._done = False

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> Decoder:
        del point, inner
        return Lzo1xDecoder(self._decode_block, self._size)

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        del max_length
        if self._done:
            self._past_end(chunk)
        else:
            if len(self._in) + len(chunk) > self._max_input:
                raise CorruptionError(
                    f"LZO block: over {self._max_input} bytes of input, more than "
                    f"LZO1X takes to store {self._size} bytes"
                )
            self._in += chunk
        return DecodeOut(b"")

    def flush(self) -> DecodeOut:
        if self._done:
            return DecodeOut(b"")
        self._done = True
        # Released before the decode, so the input is not held twice while it runs.
        data = bytes(self._in)
        self._in = bytearray()
        # The container stores the block's length, so input that ends inside an
        # instruction is a damaged block, not a cut-off one.
        try:
            out = self._decode_block(data, self._size)
        except LzoError as exc:
            raise CorruptionError(f"LZO block: {exc}") from None
        return DecodeOut(out)

    @property
    def finished(self) -> bool:
        return self._done


class Lzo1xCodec(StreamCodec):
    """Raw LZO1X with no header, as SquashFS stores a block. Container-only.

    Needs ``params.unpack_size``: LZO1X does not store its decoded length, and the
    data may decode to at most that many bytes. A SquashFS block passes its block
    size, which a file's last block decodes to less than.
    """

    codec = Codec.LZO

    @override
    def missing_speedups(
        self, excluded: frozenset[OptionalLibrary], config: ArchiveyConfig
    ) -> tuple[MissingComponent, ...]:
        del config
        return speedups.missing_lzo_native(excluded)

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        size = params.unpack_size
        if size is None:
            raise UnsupportedFeatureError(
                "raw LZO1X data cannot be read without its decoded size"
            )
        check_decoder_memory(
            size,
            limits=config.decoder_limits,
            what="a raw LZO1X block's size",
            usage=config.usage,
        )
        decode_block = lzo1x_decompressor(
            config.excluded_libraries, config.natives, config.usage
        )
        return DecompressorStream(
            source,
            make_decoder=lambda _p, _i: Lzo1xDecoder(decode_block, size),
            codec_name="lzo",
            collector=config.collector,
            refuse_input_after_end=config.refuse_input_after_end,
        )
