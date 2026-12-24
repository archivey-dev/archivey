"""Core's codecs written on the public interface (:class:`~archivey.formats.CodecHandler`),
as entries of the codec registry.

This is the codec side of ``internal/format_table.py``, and the first form of a
manifest's codec entry (``openspec/changes/plugin-platform``, step 1): the entry holds
what detection and the stream rules read (the stream format, the magic, the flags),
and names the handler by ``"module:Class"``. The handler's module imports
``archivey.formats``, which the registry cannot import while it loads, so the handler
is loaded on the first decode. ``tests/test_core_handler_entries.py`` checks that
every entry declares what its handler does.

A handler here keeps a built-in stream format and codec id, so detection, the format
lists and ``FormatInfo.provider`` do not change; ``register_codec`` would refuse
both. Its decoder runs as a registered codec's does (``codec_adapter``): through
``CodecCall``, with the speedups it takes given back when the stream ends, and its
block states checked as plain values.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar

from archivey.config import ProcessIsolation
from archivey.detection import DetectionConfidence
from archivey.exceptions import ArchiveyError
from archivey.internal.config import StreamConfig
from archivey.internal.excluded_libraries import NO_EXCLUSIONS, LibrariesOff
from archivey.internal.overrides import override
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.base import (
    Codec,
    CodecParams,
    CodecSource,
    MetadataContext,
    StreamCodec,
)
from archivey.internal.streams.codecs.skippable_frames import (
    magic_behind_skippable_frames,
)
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    BackendKindStr,
    BlockStart,
    ContainerFormat,
    MagicSignature,
    MissingComponent,
    OptionalLibrary,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.formats import CodecHandler, Decompressor
    from archivey.internal.streams.codecs.framed_decoder import (
        FrameCheck,
        StreamIndex,
        StreamStart,
    )


# What an LZ4 stream or block needs, shared with mozlz4 and the SquashFS reader's LZ4
# blocks.
LZ4_REQUIREMENT = MissingComponent(
    OptionalLibrary.LZ4,
    "pip install archivey[recommended]",
    ("lz4",),
    reason=deps.unused_reason(OptionalLibrary.LZ4),
)


# What a Brotli stream needs.
BROTLI_REQUIREMENT = MissingComponent(
    OptionalLibrary.BROTLI, "pip install archivey[recommended]", ("brotli",)
)


# What a bzip3 file needs.
BZIP3_REQUIREMENT = MissingComponent(
    OptionalLibrary.BZIP3, "pip install archivey[bzip3]", ("bzip3",)
)


class CoreHandlerCodec(StreamCodec):
    """A codec of core's whose decoder is a :class:`~archivey.formats.CodecHandler`,
    named by ``handler_path`` (``"module:Class"``) and loaded on first use.
    :func:`core_handler_codec` makes one subclass per entry."""

    handler_path: ClassVar[str]
    plugin_block_states = True
    # The ``kernels`` function that says whether archivey-speedups decodes this format,
    # for a handler that takes that decoder in place of ``requirement``'s package.
    speedup_runs: ClassVar[Callable[..., bool] | None] = None
    # The handler's probe as ``content_probe`` runs it, made on the first probe of an
    # entry that has one (``_handler_probe``).
    _probe: ClassVar[Callable[..., DetectionConfidence] | None] = None
    _handler: CodecHandler | None = None

    @property
    def handler(self) -> CodecHandler:
        """The handler, imported and made on first use."""
        handler = self._handler
        if handler is None:
            module, _, name = self.handler_path.partition(":")
            handler = self._handler = getattr(importlib.import_module(module), name)()
        return handler

    @override
    def available(self, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
        # Whether the installed archivey-speedups has the decoder, wherever it would
        # run; ``open`` checks that it can run there.
        return super().available(excluded) or self._speedup(excluded, isolated=False)

    def _speedup(self, excluded: LibrariesOff, *, isolated: bool) -> bool:
        runs = type(self).speedup_runs
        return runs is not None and runs(excluded, isolated=isolated)

    def _uses_speedup(self, config: StreamConfig) -> bool:
        return self._speedup(
            config.excluded_libraries,
            isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
        )

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        excluded = config.excluded_libraries
        if not super().available(excluded) and not self._uses_speedup(config):
            if self._speedup(excluded, isolated=False):
                # Only a decoder child is missing, and the package would need one too.
                from archivey.internal.kernels.child import no_child_error

                raise no_child_error(self.stream_name)
            raise self._missing(
                f"{self.stream_name} streams", note=self.missing_note, excluded=excluded
            )
        return super().open(source, params, config)

    @override
    def backend_uses(
        self, config: StreamConfig
    ) -> tuple[tuple[BackendKindStr, str], ...]:
        # ``CodecCall.speedup`` records archivey-speedups itself.
        return () if self._uses_speedup(config) else super().backend_uses(config)

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        from archivey.internal.codec_adapter import handler_decompressor

        return handler_decompressor(self.handler, params, config, self.stream_name)

    @override
    def decompressor_factory(
        self, params: CodecParams, config: StreamConfig
    ) -> Callable[[BlockStart | None], Decompressor]:
        from archivey.internal.codec_adapter import handler_decompressor_factory

        return handler_decompressor_factory(self, self.handler, params, config)

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        return self.handler.translate_exception(exc)

    @override
    def stream_index(
        self, params: CodecParams, config: StreamConfig
    ) -> StreamIndex | None:
        from archivey.internal.codec_adapter import handler_stream_index

        del params
        return handler_stream_index(self.handler, config, self.stream_name)

    @override
    def frame_check(self) -> FrameCheck | None:
        from archivey.internal.codec_adapter import handler_frame_check

        return handler_frame_check(self, self.handler)

    @override
    def stream_start(self, params: CodecParams) -> StreamStart:
        from archivey.internal.codec_adapter import handler_stream_start

        return handler_stream_start(self, self.handler, params)

    @override
    def extract_metadata(self, ctx: MetadataContext, member: ArchiveMember) -> None:
        from archivey.internal.codec_adapter import apply_stored_metadata

        apply_stored_metadata(self.handler, ctx, member)


def _handler_probe(
    self: CoreHandlerCodec, prefix: bytes, **kwargs: Any
) -> DetectionConfidence:
    """:meth:`StreamCodec.content_probe` for an entry whose handler has a ``probe``:
    the handler's, loaded on the first probe, run as a registered codec's is
    (``codec_adapter.handler_content_probe``)."""
    cls = type(self)
    probe = cls._probe
    if probe is None:
        from archivey.internal.codec_adapter import handler_content_probe

        handler_probe = type(self.handler).probe
        assert handler_probe is not None, f"{cls.handler_path} has no probe"
        probe = handler_content_probe(handler_probe)
        cls._probe = probe
    return probe(self, prefix, **kwargs)


def core_handler_codec(
    handler: str,
    *,
    codec: Codec,
    stream_format: StreamFormat | None,
    magic: tuple[bytes, ...],
    concatenated: bool,
    restart_points: bool,
    holds_back_errors: bool,
    extension_aliases: tuple[str, ...] = (),
    codec_name: str | None = None,
    requirement: MissingComponent | None = None,
    backend_present: Callable[[], bool] | None = None,
    checks_frames: bool = False,
    checks_content: bool = False,
    missing_speedups: Callable[[LibrariesOff], tuple[MissingComponent, ...]]
    | None = None,
    script_payload_check: Callable[..., Any] | None = None,
    probe: bool = False,
    speedup_runs: Callable[..., bool] | None = None,
    skippable_frames: bool = False,
) -> CoreHandlerCodec:
    """The registry's entry for ``handler``, with what detection and the stream rules
    read: each ``magic`` at offset 0, and the handler's flags. A codec that needs an
    optional package gives its ``requirement`` and ``backend_present``, whether the
    package can be used here. ``checks_frames`` and ``checks_content`` repeat the
    handler's ``frame_check`` (set or not) and ``checks_content``, for listing without
    loading it; ``missing_speedups`` gives the speed-ups ``faster_with`` lists, with
    core's own install hints; ``script_payload_check`` is the
    codec's test for a payload inside a shell script (LZ4). ``probe`` says the handler
    has a content probe, for a stream with no magic (Brotli): detection then runs it,
    loading the handler. ``speedup_runs`` is the ``kernels`` function that says whether
    archivey-speedups decodes the format too, without the ``requirement``.
    ``skippable_frames`` says skippable frames may come before the first ``magic``, so
    detection looks behind a run of them (LZ4). A member method that is no file format
    (raw LZO1X) has no ``stream_format`` and no ``magic``."""
    signatures: tuple[MagicSignature, ...] = ()
    if stream_format is not None:
        fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, stream_format)
        signatures = tuple(MagicSignature(0, m, fmt) for m in magic)
    else:
        assert not magic, handler
    attrs: dict[str, object] = {
        "handler_path": handler,
        "codec": codec,
        "stream_format": stream_format,
        "magic": signatures,
        "concatenated": concatenated,
        "restart_points": restart_points,
        "holds_back_errors": holds_back_errors,
        "extension_aliases": extension_aliases,
        "codec_name": codec_name,
        "requirement": requirement,
        "checks_frames": checks_frames,
        "checks_content": checks_content,
    }
    if missing_speedups is not None:
        attrs["missing_speedups"] = lambda self, excluded, config: missing_speedups(
            excluded
        )
    if script_payload_check is not None:
        attrs["script_payload_check"] = staticmethod(script_payload_check)
    if backend_present is not None:
        attrs["_backend_present"] = lambda self: backend_present()
    if speedup_runs is not None:
        attrs["speedup_runs"] = staticmethod(speedup_runs)
    if probe:
        attrs["content_probe"] = _handler_probe
    if skippable_frames:
        attrs["magic_behind_prefix"] = lambda self, prefix: (
            magic_behind_skippable_frames(prefix, magic)
        )
    name = handler.rpartition(":")[2]
    return type(f"{name}Codec", (CoreHandlerCodec,), attrs)()


def unix_compress() -> CoreHandlerCodec:
    """``.Z``, Unix ``compress``."""
    return core_handler_codec(
        "archivey.internal.streams.codecs.unix_compress_codec:UnixCompressHandler",
        codec=Codec.UNIX_COMPRESS,
        stream_format=StreamFormat.UNIX_COMPRESS,
        magic=(b"\x1f\x9d",),
        concatenated=False,
        restart_points=True,
        holds_back_errors=True,
    )


def pbzx() -> CoreHandlerCodec:
    """Apple's pbzx, the xz chunks of a macOS ``.pkg`` payload."""
    return core_handler_codec(
        "archivey.internal.streams.codecs.pbzx_codec:PbzxHandler",
        codec=Codec.PBZX,
        stream_format=StreamFormat.PBZX,
        magic=(b"pbzx",),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
    )


def lz4() -> CoreHandlerCodec:
    """LZ4 frames and legacy streams, which need lz4."""
    from archivey.internal.streams.codecs.script_payload import check_lz4

    return core_handler_codec(
        "archivey.internal.streams.codecs.lz4_codec:Lz4Handler",
        codec=Codec.LZ4,
        stream_format=StreamFormat.LZ4,
        magic=(b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18"),
        concatenated=True,
        restart_points=True,
        holds_back_errors=False,
        requirement=LZ4_REQUIREMENT,
        backend_present=lambda: (
            deps.lz4_frame is not None and deps.lz4_block is not None
        ),
        checks_frames=True,
        script_payload_check=check_lz4,
        skippable_frames=True,
    )


def brotli() -> CoreHandlerCodec:
    """Raw Brotli streams, which need brotli or archivey-speedups and have no magic: a
    probe finds them."""

    def speedup_runs(excluded: LibrariesOff, *, isolated: bool) -> bool:
        # Imported here: the kernels import the codecs package.
        from archivey.internal import kernels

        return kernels.brotli(excluded, isolated=isolated)

    return core_handler_codec(
        "archivey.internal.streams.codecs.brotli_codec:BrotliHandler",
        codec=Codec.BROTLI,
        stream_format=StreamFormat.BROTLI,
        magic=(),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
        extension_aliases=(".brotli",),
        requirement=BROTLI_REQUIREMENT,
        backend_present=lambda: deps.brotli.available(),
        probe=True,
        speedup_runs=speedup_runs,
    )


def bzip3() -> CoreHandlerCodec:
    """bzip3 files, which need the bzip3 package (imported as ``bz3``)."""
    return core_handler_codec(
        "archivey.internal.streams.codecs.bzip3_codec:Bzip3Handler",
        codec=Codec.BZIP3,
        stream_format=StreamFormat.BZIP3,
        magic=(b"BZ3v1",),
        concatenated=False,
        restart_points=True,
        holds_back_errors=True,
        requirement=BZIP3_REQUIREMENT,
        backend_present=lambda: deps.bzip3.available(),
        checks_content=True,
    )


def lzop() -> CoreHandlerCodec:
    """lzop's ``.lzo`` files: no package needed, compress-utils speeds them up."""
    from archivey.internal.streams.codecs import speedups

    return core_handler_codec(
        "archivey.internal.streams.codecs.lzop_codec:LzopHandler",
        codec=Codec.LZOP,
        stream_format=StreamFormat.LZOP,
        magic=(b"\x89LZO\x00\r\n\x1a\n",),
        concatenated=True,
        restart_points=True,
        holds_back_errors=True,
        # Core's own text and install hint.
        missing_speedups=speedups.missing_lzo_native,
    )


def snappy() -> CoreHandlerCodec:
    """Snappy framed streams: no package needed, four optional speed-ups."""
    from archivey.internal.streams.codecs import speedups

    return core_handler_codec(
        "archivey.internal.streams.codecs.snappy_codec:SnappyHandler",
        codec=Codec.SNAPPY,
        stream_format=StreamFormat.SNAPPY,
        magic=(b"\xff\x06\x00\x00sNaPpY",),
        concatenated=False,
        restart_points=True,
        holds_back_errors=False,
        checks_content=True,
        # Core's own text and install hints for the two jobs.
        missing_speedups=speedups.missing_snappy_native,
    )


def mozlz4() -> CoreHandlerCodec:
    """Firefox's mozlz4 files, which need lz4."""
    return core_handler_codec(
        "archivey.internal.streams.codecs.mozlz4_codec:MozLz4Handler",
        codec=Codec.MOZLZ4,
        stream_format=StreamFormat.MOZLZ4,
        magic=(b"mozLz40\x00",),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
        extension_aliases=(".jsonlz4", ".baklz4"),
        requirement=LZ4_REQUIREMENT,
        backend_present=lambda: deps.lz4_block is not None,
    )


def lzo1x() -> CoreHandlerCodec:
    """Raw LZO1X, a SquashFS block's method: no package needed, compress-utils speeds
    it up."""
    from archivey.internal.streams.codecs import speedups

    return core_handler_codec(
        "archivey.internal.streams.codecs.lzo_codec:Lzo1xHandler",
        codec=Codec.LZO,
        stream_format=None,
        magic=(),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
        # Core's own text and install hint.
        missing_speedups=speedups.missing_lzo_native,
    )


def zip_legacy() -> tuple[CoreHandlerCodec, ...]:
    """ZIP's DOS-era methods: Shrink, Implode, Reduce and DCL Implode. No package needed;
    archivey-speedups' kernel, when installed, needs no hint of its own."""
    return tuple(
        core_handler_codec(
            f"archivey.internal.streams.codecs.zip_legacy_codec:{handler}",
            codec=codec,
            stream_format=None,
            magic=(),
            concatenated=False,
            restart_points=False,
            holds_back_errors=True,
        )
        for codec, handler in (
            (Codec.SHRINK, "ShrinkHandler"),
            (Codec.IMPLODE, "ImplodeHandler"),
            (Codec.REDUCE, "ReduceHandler"),
            (Codec.DCL_IMPLODE, "DclImplodeHandler"),
        )
    )


def lz4_block() -> CoreHandlerCodec:
    """A raw LZ4 block, a block call's ``LZ4`` (a SquashFS block), which needs lz4."""
    return core_handler_codec(
        "archivey.internal.streams.codecs.lz4_block_codec:Lz4BlockHandler",
        codec=Codec.LZ4_BLOCK,
        stream_format=None,
        magic=(),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
        # Named as LZ4 in messages and ``backends_used``, as before the port.
        codec_name="lz4",
        requirement=LZ4_REQUIREMENT,
        backend_present=lambda: deps.lz4_block is not None,
    )
