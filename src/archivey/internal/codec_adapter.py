"""A :class:`~archivey.formats.CodecHandler` as a :class:`StreamCodec`: what
``register_codec`` adds to the codec registry.

The entry's :meth:`~StreamCodec.decompressor` is the handler's, so it decodes through
:class:`StreamCodec`'s default ``open``, as bzip2, zstd and LZ4 do: the handler gets the
same rules for padding, further streams and trailing data as those codecs have.
"""

from __future__ import annotations

import functools
import io
import logging
import weakref
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, cast, overload

from archivey.config import ArchiveyConfig, DecoderLimits, ProcessIsolation
from archivey.detection import DetectionConfidence
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    PackageNotInstalledError,
    PluginError,
)
from archivey.formats import CodecCall, ProbeContext, StoredMetadata
from archivey.internal import logs
from archivey.internal.config import StreamConfig
from archivey.internal.detection_workspace import (
    DETECTION_LIMIT,
    PROBE_READ_AT_MAX_OFFSET_NONSEEKABLE,
)
from archivey.internal.diagnostic_contexts import SeekIndexContext
from archivey.internal.diagnostics_collector import resolve_collector
from archivey.internal.discovery import PluginRefusedError
from archivey.internal.excluded_libraries import (
    NO_EXCLUSIONS,
    LibrariesOff,
    as_excluded,
    bars_provider,
    is_excluded_module,
)
from archivey.internal.filters import is_extractable_file_name
from archivey.internal.format_args import (
    add_plugin_spellings,
    pair_takes_spelling,
    plugin_spelling_clash,
)
from archivey.internal.kernels import CallSpeedups, KernelLease, speedups_of
from archivey.internal.native_codec import NativeTarget, module_installed
from archivey.internal.overrides import override
from archivey.internal.plugin_errors import codec_plugin_error, name_plugin_error
from archivey.internal.plugin_registration import (
    check_requires,
    load_probe,
    prefix_probe,
    source_errors_out,
    source_read,
    takes_keyword,
    unreached_signatures,
)
from archivey.internal.providers import CORE_PROVIDER, check_new_provider
from archivey.internal.registry import _optional, get_registry
from archivey.internal.resource_usage import handler_name
from archivey.internal.streams import decompressor_stream
from archivey.internal.streams.callers_source import from_source_read
from archivey.internal.streams.codecs.base import (
    Codec,
    CodecId,
    CodecParams,
    CodecSource,
    ForwardProbeSample,
    MetadataContext,
    ProbeChargeDecode,
    ProbeReadAccess,
    ProbeReadAt,
    StreamCodec,
)
from archivey.internal.streams.codecs.framed_decoder import (
    BLOCKS_ONLY,
    FrameCheck,
    StreamIndex,
    StreamStart,
    never_starts,
    no_file_index,
    offset0_start,
    weigh_plugin_block_state,
)
from archivey.internal.streams.codecs.isolated import IN_PROCESS, ISOLATED
from archivey.internal.streams.codecs.registry import (
    add_alternative_codec,
    add_stream_codec,
    alternative_codecs,
    replace_stream_codec,
    single_file_codec,
    stream_codec_for_format,
    stream_codecs,
)
from archivey.internal.streams.codecs.skippable_frames import (
    magic_behind_skippable_frames,
)
from archivey.internal.streams.codecs.xz_decoder import (
    XzStreamDecompressor,
    report_unverifiable_check,
    xz_filters_off,
)
from archivey.internal.streams.decompressor_stream import (
    BlockState,
    SeekPoint,
    SpacedCollector,
    emit_index_thinned,
    release_decoder,
)
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    BackendKindStr,
    BlockStart,
    CompressionAlgorithm,
    ContainerFormat,
    MagicSignature,
    MissingComponent,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.formats import CodecHandler, Decompressor
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.discovery import PluginPackage
    from archivey.internal.format_table import HandlerCodecEntry
    from archivey.internal.registry import BackendRegistry
    from archivey.internal.streams.codecs.codec_hints import CodecHint


class PluginCodec(StreamCodec):
    """A plugin's codec in the registry: the :class:`StreamCodec` that decodes with a
    :class:`~archivey.formats.CodecHandler` (``handler``). :func:`plugin_codec_class`
    builds one subclass per handler, when ``register_codec`` adds it.

    The public class a plugin writes is the handler; this is archivey's side of it,
    as ``format_adapter``'s readers are for a :class:`~archivey.formats.FormatHandler`.
    """

    _handler: CodecHandler
    plugin_block_states = True

    # Per registration, as ``plugin_registration.prefix_probe``'s flag: nothing
    # outlives it.
    _detection_error_logged = False

    @property
    def handler(self) -> CodecHandler:
        return self._handler

    # What a listing asks, with no decode: from the class here, and from the manifest
    # for an installed package's codec, whose code a listing does not run.

    @property
    def requires(self) -> tuple[str, ...]:
        return tuple(self.handler.requires)

    @property
    def speedups(self) -> tuple[str, ...]:
        return tuple(self.handler.speedups)

    @property
    def install_hint(self) -> str | None:
        return self.handler.install_hint

    @override
    def backend_uses(
        self, config: StreamConfig
    ) -> tuple[tuple[BackendKindStr, str], ...]:
        del config
        # The plugin, then the packages its ``requires`` names, as a format plugin's
        # are listed. A codec archivey ships through the plugin interface is
        # archivey's own code, so only its packages are listed. The speed-ups a
        # decode uses are noted when ``call.native(optional=True)`` builds them.
        name = handler_name(self.handler)
        uses: list[tuple[BackendKindStr, str]] = []
        if name != "archivey":
            uses.append(("codec", name))
        uses.extend(("library", module) for module in self.requires)
        return tuple(uses)

    @override
    def missing_speedups(
        self, excluded: LibrariesOff, config: ArchiveyConfig
    ) -> tuple[MissingComponent, ...]:
        del config
        return _missing_speedups(
            self.speedups, self.install_hint, self.stream_name, excluded
        )

    def detection_error_level(self) -> int:
        """The level to log the decoder's exception at when detection takes it as no
        inner container: WARNING the first time for this registration, so the plugin's
        author sees the bug, and DEBUG after that, so a bad plugin does not flood every
        detection."""
        level = logging.DEBUG if self._detection_error_logged else logging.WARNING
        self._detection_error_logged = True
        return level

    @override
    def requirement_under(self, excluded: LibrariesOff) -> MissingComponent | None:
        """The first module in ``requires`` that ``excluded`` turns off or that does
        not import, else the first one, so a codec that needs any reports one."""
        requires = self.requires
        if not requires:
            return None
        name = next(
            (
                n
                for n in requires
                if is_excluded_module(n, excluded) or not self._has_module(n)
            ),
            requires[0],
        )
        hint = self.install_hint or f"install {name}"
        component = MissingComponent(name, hint, (self.stream_name,))
        return (
            as_excluded(component) if is_excluded_module(name, excluded) else component
        )

    @override
    def _backend_present(self) -> bool:
        return all(self._has_module(name) for name in self.requires)

    def _has_module(self, name: str) -> bool:
        """Whether a module of ``requires`` is there: here, whether it imports."""
        return _optional(name) is not None

    @override
    def excluded_by(self, excluded: LibrariesOff) -> bool:
        return any(is_excluded_module(n, excluded) for n in self.requires)

    @override
    def available(self, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
        return not self.excluded_by(excluded) and self._backend_present()

    @override
    def decompressor(self, params: CodecParams, config: StreamConfig) -> Decompressor:
        return handler_decompressor(self.handler, params, config, self.stream_name)

    @override
    def decompressor_factory(
        self, params: CodecParams, config: StreamConfig
    ) -> Callable[[BlockStart | None], Decompressor]:
        return handler_decompressor_factory(self, self.handler, params, config)

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, PluginError):
            # Not the archive's fault, whatever the handler maps.
            _name_codec_error(exc, self.handler)
            return None
        return self.handler.translate_exception(exc)

    @override
    def extract_metadata(self, ctx: MetadataContext, member: ArchiveMember) -> None:
        apply_stored_metadata(self.handler, ctx, member)

    @override
    def member_name(self, ctx: MetadataContext, source_name: str | None) -> str | None:
        return handler_member_name(self.handler, ctx, source_name)

    def _replaced_handler(self) -> CodecHandler | None:
        """The handler when a call chose another codec for the file, or ``None`` when it
        does not load. A caller may have chosen the other codec because this one is
        broken, so neither that nor a bug in its hooks refuses the file. Loading reads
        no source, so no error of the source is lost here."""
        try:
            return self.handler
        except Exception:  # noqa: BLE001 - whatever the package's code raises
            return None

    @override
    def extract_replaced_metadata(
        self, ctx: MetadataContext, member: ArchiveMember
    ) -> None:
        handler = self._replaced_handler()
        if handler is not None:
            apply_stored_metadata(handler, ctx, member, replaced=True)

    @override
    def replaced_member_name(
        self, ctx: MetadataContext, source_name: str | None
    ) -> str | None:
        handler = self._replaced_handler()
        if handler is None:
            return None
        return handler_member_name(handler, ctx, source_name, replaced=True)

    @override
    def stream_index(
        self, params: CodecParams, config: StreamConfig
    ) -> StreamIndex | None:
        del params
        return handler_stream_index(self.handler, config, self.stream_name)

    @override
    def frame_check(self) -> FrameCheck | None:
        return handler_frame_check(self, self.handler)

    @override
    def stream_start(self, params: CodecParams) -> StreamStart:
        return handler_stream_start(self, self.handler, params)


def _missing_speedups(
    speedups: tuple[str, ...],
    hint: str | None,
    stream_name: str,
    excluded: LibrariesOff,
) -> tuple[MissingComponent, ...]:
    """Each module of ``speedups`` that is not installed, or that
    ``excluded`` turns off (reported with the policy as its reason)."""
    missing: list[MissingComponent] = []
    for name in speedups:
        component = MissingComponent(name, hint or f"install {name}", (stream_name,))
        if is_excluded_module(name, excluded):
            missing.append(as_excluded(component))
        elif not module_installed(name):
            missing.append(component)
    return tuple(missing)


def handler_frame_check(owner: StreamCodec, handler: CodecHandler) -> FrameCheck | None:
    """The handler's public ``frame_check`` as the framed decoder's own record, made
    once per codec entry (``owner``, which holds ``handler``): each stream that opens
    asks for it. Kept on the entry, not keyed by the handler, which may be a mutable
    dataclass with no hash."""
    made: tuple[FrameCheck | None] | None = vars(owner).get("_made_frame_check")
    if made is None:
        check = handler.frame_check
        made = (
            (None,)
            if check is None
            else (FrameCheck(head=check.head, judge=check.judge),)
        )
        vars(owner)["_made_frame_check"] = made
    return made[0]


def handler_stream_start(
    owner: StreamCodec, handler: CodecHandler, params: CodecParams
) -> StreamStart:
    """How a further stream starts for a handler's codec: never for a coder that is one
    stream or a codec that is not ``concatenated``; else one of the handler's
    ``further_stream_magic``, or of the codec's offset-0 magics when it gives none.
    Those are ``owner``'s, since an installed package may give them in its manifest
    alone. Made once per codec entry (``owner``), as :func:`handler_frame_check`."""
    if params.single_stream or not handler.concatenated:
        return never_starts
    start: StreamStart | None = vars(owner).get("_made_stream_start")
    if start is None:
        further = handler.further_stream_magic
        if further is None:
            start = offset0_start(((m.offset, m.magic) for m in owner.magic), True)
        else:
            start = offset0_start(((0, magic) for magic in further), True)
        vars(owner)["_made_stream_start"] = start
    return start


def handler_stream_index(
    handler: CodecHandler, config: StreamConfig, codec_name: str
) -> StreamIndex | None:
    """The :class:`StreamIndex` of a handler's codec: its further-stream starts
    (``further_stream_restarts``) and its header index (``seek_index``), for a codec
    with ``restart_points``, once the stream keeps seek points. Without either hook,
    the blocks a decode reports (``BLOCKS_ONLY``)."""
    from archivey.formats import CodecHandler

    if not handler.restart_points or not config.records_restart_points:
        return None
    kind = type(handler)
    restarts = kind.further_stream_restarts is not CodecHandler.further_stream_restarts
    indexed = kind.seek_index is not CodecHandler.seek_index
    if not restarts and not indexed:
        return BLOCKS_ONLY
    collector = config.collector

    def build(
        inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]:
        return handler_seek_points(handler, inner, last_known, collector, codec_name)

    return StreamIndex(
        resumes_at=handler.further_stream_restarts if restarts else _never,
        build=build if indexed else no_file_index,
    )


def _never(head: bytes) -> bool:
    del head
    return False


def handler_seek_points(
    handler: CodecHandler,
    inner: BinaryIO,
    last_known: SeekPoint,
    collector: DiagnosticCollector | None,
    codec_name: str,
) -> tuple[list[SeekPoint], int | None]:
    """The seek points of ``handler.seek_index(inner)`` after ``last_known``, and the
    size, checked as decode-time blocks are and thinned past the seek-table cap.

    The blocks are taken one at a time as the handler yields them, so memory stays at
    the cap whatever the block count. Of several blocks at one output offset (an
    empty block), the last is kept: a decode reports the block that holds the bytes
    there, and two index points at one output offset could not both match it.

    An index with a block at or past the end of ``inner`` is dropped and reported: a
    header a damaged file gives can name any offset, and a seek there would raise for
    data that decodes. The archivey indexes need no such check, since each counts its
    offsets inside the file. The blocks come in order, so the last one decides.

    ``inner`` is handed to the hook at offset 0, wherever the decode has reached; the
    caller (``DecompressorStream._scan_index``) puts it back afterwards."""
    inner.seek(0)
    blocks = _call_index_hook(handler, inner, collector, codec_name, None)
    if blocks is _INDEX_FAILED:
        return [], None
    if not isinstance(blocks, Iterator):
        raise codec_plugin_error(
            f"{codec_name}: seek_index() must be a generator of BlockStart, not "
            + type(blocks).__name__
        )
    kept: SpacedCollector[SeekPoint] = SpacedCollector(
        lambda p: p.decompressed_offset,
        _block_charge,
        decompressor_stream.MAX_BLOCK_STATE_BYTES,
    )
    last: tuple[int, int] | None = None
    held: SeekPoint | None = None
    while True:
        step = _call_index_hook(handler, inner, collector, codec_name, blocks)
        if step is _INDEX_FAILED:
            return [], None
        if isinstance(step, _IndexEnd):
            size = step.size
            break
        block = step
        problem = _index_block_problem(block, last)
        charge = 0
        if problem is None:
            weight = weigh_plugin_block_state(block.state)
            if isinstance(weight, str):
                problem = weight
            else:
                charge = weight
        if problem is not None:
            raise codec_plugin_error(
                f"{codec_name}: seek_index() gave a bad block: {problem}"
            )
        last = (block.input_offset, block.output_offset)
        point = SeekPoint(
            block.output_offset, block.input_offset, BlockState(block.state, charge)
        )
        if held is not None and held.decompressed_offset != point.decompressed_offset:
            kept.add(held)
        held = point
    if size is not None and (
        isinstance(size, bool) or not isinstance(size, int) or size < 0
    ):
        raise codec_plugin_error(
            f"{codec_name}: seek_index() returned a bad size: {size!r}"
        )
    if size is not None and last is not None and last[1] > size:
        raise codec_plugin_error(
            f"{codec_name}: seek_index() gave a block past its size"
        )
    if last is not None and last[0] >= (end := inner.seek(0, io.SEEK_END)):
        _report_dropped_index(
            collector,
            codec_name,
            CorruptionError(
                f"it gives a block at compressed offset {last[0]}, at or past the end "
                f"of the data ({end} bytes)"
            ),
        )
        return [], None
    if held is not None:
        kept.add(held)
    if kept.thinned:
        emit_index_thinned(
            collector,
            codec_name,
            f"{codec_name}_blocks",
            units="blocks",
            over_state_bytes=kept.charge_thinned,
        )
    points = [
        point
        for point in kept.items
        if point.decompressed_offset > last_known.decompressed_offset
    ]
    return points, size


def _block_charge(point: SeekPoint) -> int:
    """What an index point's plugin block state is charged (each is a BlockState)."""
    state = point.state
    return state.charge if isinstance(state, BlockState) else 0


class _IndexEnd:
    """The end of a ``seek_index`` walk: the size its generator returned."""

    __slots__ = ("size",)

    def __init__(self, size: object) -> None:
        self.size = size


# What ``_call_index_hook`` gives for a hook that failed with an error it reported:
# not ``None``, which a hook may wrongly return or yield and must be refused.
_INDEX_FAILED = object()


def _call_index_hook(
    handler: CodecHandler,
    inner: BinaryIO,
    collector: DiagnosticCollector | None,
    codec_name: str,
    blocks: Iterator[Any] | None,
) -> Any:
    """``handler.seek_index(inner)`` when ``blocks`` is ``None``, else its next block
    or an :class:`_IndexEnd`. ``_INDEX_FAILED`` when the hook raised an ``ArchiveyError`` or an
    error its handler maps, reported as ``SEEK_INDEX_DEGRADED``: the index is dropped.
    Any other error propagates: one the caller's source raised, or a bug in the hook."""
    try:
        if blocks is None:
            return handler.seek_index(inner)
        try:
            return next(blocks)
        except StopIteration as stop:
            return _IndexEnd(stop.value)
    except PluginError as exc:
        _name_codec_error(exc, handler)
        raise
    except Exception as exc:
        if from_source_read(exc):
            raise  # says nothing about the index
        error = (
            exc if isinstance(exc, ArchiveyError) else handler.translate_exception(exc)
        )
        if error is None:
            raise
        _report_dropped_index(collector, codec_name, error)
        return _INDEX_FAILED


def _report_dropped_index(
    collector: DiagnosticCollector | None, codec_name: str, error: ArchiveyError
) -> None:
    """Report that a handler's seek index is not used, because of ``error``."""
    resolve_collector(collector).emit(
        code=DiagnosticCode.SEEK_INDEX_DEGRADED,
        message=(
            f"{codec_name} index could not be read, so seeks decode from an "
            f"earlier point: {error}"
        ),
        context=SeekIndexContext(
            codec=codec_name,
            scan="plugin_seek_index",
            error_type=type(error).__name__,
        ),
        logger=logs.streams,
    )


def _index_block_problem(block: object, last: tuple[int, int] | None) -> str | None:
    """Why ``block`` cannot follow the block at ``last`` in a seek index, or ``None``."""
    if not isinstance(block, BlockStart):
        return f"a {type(block).__name__}, not a BlockStart"
    offsets = (block.input_offset, block.output_offset)
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in offsets):
        return "offsets must be ints of 0 or more"
    if last is not None and (offsets[0] <= last[0] or offsets[1] < last[1]):
        return (
            "blocks must come in order: each input_offset past the last block's, "
            "and each output_offset at or past it"
        )
    return None


def handler_member_name(
    handler: CodecHandler,
    ctx: MetadataContext,
    source_name: str | None,
    *,
    replaced: bool = False,
) -> str | None:
    """The name ``handler.member_name`` gives the member of a file called
    ``source_name``, or ``None`` for archivey's own rule.

    The hook may take part of the name from the file's header, which a crafted file
    sets. So a name that an extraction could refuse, and an error that means a damaged
    header (as in :func:`apply_stored_metadata`), give ``None`` and not an error.
    With ``replaced`` (another codec decodes the file) so does a bug in the hook."""
    from archivey.formats import CodecHandler

    if type(handler).member_name is CodecHandler.member_name:
        return None
    # Read outside the ``try``, as in ``apply_stored_metadata``.
    head = ctx.peek_header(handler.metadata_head) if handler.metadata_head > 0 else b""
    try:
        name = handler.member_name(source_name, head)
    except PluginError as exc:
        if replaced:
            return None
        _name_codec_error(exc, handler)
        raise
    except Exception as exc:
        if (
            replaced
            or isinstance(exc, ArchiveyError)
            or handler.translate_exception(exc)
        ):
            return None
        raise
    if name is None:
        return None
    if not isinstance(name, str):
        if replaced:
            return None
        error = codec_plugin_error(
            f"member_name() must return a str or None, not {type(name).__name__}"
        )
        _name_codec_error(error, handler)
        raise error
    return name if is_extractable_file_name(name) else None


def apply_stored_metadata(
    handler: CodecHandler,
    ctx: MetadataContext,
    member: ArchiveMember,
    *,
    replaced: bool = False,
) -> None:
    """Put what ``handler.stored_metadata`` reads from the file's first bytes on
    ``member``. A damaged header adds nothing: an ``ArchiveyError`` from the hook, or
    an error the handler's ``translate_exception`` maps, which the read then raises
    for; or a stored name its encoding cannot decode, which drops the whole record.
    Any other error from the hook is a bug in it and propagates, as from a
    decoder; with ``replaced`` (another codec decodes the file) it adds nothing."""
    if handler.metadata_head <= 0:
        return
    # Read outside the ``try``: an error reading the source is the source's, not a
    # damaged header the hook found.
    head = ctx.peek_header(handler.metadata_head)
    try:
        record = handler.stored_metadata(head)
    except PluginError as exc:
        if replaced:
            return
        _name_codec_error(exc, handler)
        raise
    except Exception as exc:
        if (
            replaced
            or isinstance(exc, ArchiveyError)
            or handler.translate_exception(exc)
        ):
            return
        raise
    if record is None:
        return
    if not isinstance(record, StoredMetadata):
        if replaced:
            return
        error = codec_plugin_error(
            "stored_metadata() must return a StoredMetadata or None, not "
            + type(record).__name__
        )
        _name_codec_error(error, handler)
        raise error
    if record.name is not None and record.name_key is not None:
        try:
            # surrogateescape keeps stray bytes; a multi-byte encoding can still
            # fail (odd length, lone surrogate): a damaged header, so nothing.
            name = record.name.decode(
                record.name_encoding or "utf-8", "surrogateescape"
            )
        except UnicodeError:  # also punycode's, which is no UnicodeDecodeError
            return
        member.raw_name = record.name
        member.extra[record.name_key] = name
    for key, value in record.extra.items():
        member.extra[key] = value
    if record.modified is not None:
        member.modified = record.modified
    if record.mode is not None:
        member.mode = record.mode
    if record.size is not None:
        member.size = record.size


class LeasedDecompressor:
    """A plugin codec's decompressor, and the lease of the speedups its handler took
    for it. It passes every attribute through to the decompressor. Its
    ``close()`` gives back those speedups' decoder children, and the stream calls it
    when it releases its decoder (``release_decoder``, ``release_decoder_children``
    in decompressor_stream.py look for ``holds_decoder_child``). The lease belongs to
    this object, so two decompressors that compare equal, or one that cannot be
    hashed, each give back their own."""

    __slots__ = ("_lease", "_plugin", "block_starts")

    holds_decoder_child = True

    def __init__(self, plugin: Decompressor, lease: KernelLease) -> None:
        self._plugin = plugin
        self._lease = lease
        # Looked up for each new stream, by the restart-points check and by the
        # stream: kept here, where a read skips ``__getattr__``. Left unset for a
        # decompressor without it, so ``getattr`` with a default still says so.
        block_starts = getattr(plugin, "block_starts", None)
        if block_starts is not None:
            self.block_starts = block_starts

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        out = self._plugin.decompress(data, max_length)
        if not isinstance(out, (bytes, bytearray, memoryview)):
            # ``None`` would read as no output, and end as a truncated archive.
            raise codec_plugin_error(
                f"decompress() must return bytes, not {type(out).__name__}"
            )
        return out

    # The flags the stream reads after every call, as properties: a miss that falls
    # through to ``__getattr__`` costs several times more.
    @property
    def eof(self) -> bool:
        return self._plugin.eof

    @property
    def needs_input(self) -> bool:
        return self._plugin.needs_input

    @property
    def unused_data(self) -> bytes:
        return self._plugin.unused_data

    def __getattr__(self, name: str) -> Any:
        # Only names this object lacks come here. Its own unset slots (a copy being
        # made) must not look themselves up again, and a special name is this
        # object's, not the plugin's: PyPy looks ``__getstate__`` up on the instance,
        # and passing it through made a copy take the plugin's state as its own.
        if name in LeasedDecompressor.__slots__ or (
            name.startswith("__") and name.endswith("__")
        ):
            raise AttributeError(name)
        return getattr(self._plugin, name)

    def close(self) -> None:
        """Release the plugin's decompressor as the stream releases its own (a child
        it holds, an in-process liblzma decoder), then give back the decoder children
        of the speedups the handler took."""
        try:
            release_decoder(self._plugin)
        finally:
            self._lease.release()


# Per handler class: ``native`` and its settings are class attributes.
_NATIVE_TARGETS: weakref.WeakKeyDictionary[type, NativeTarget | None] = (
    weakref.WeakKeyDictionary()
)


def _native_target(handler_class: type[CodecHandler]) -> NativeTarget | None:
    """The :class:`NativeTarget` of ``handler_class``, made at its first call."""
    try:
        return _NATIVE_TARGETS[handler_class]
    except KeyError:
        pass
    path = handler_class.native
    target = (
        None
        if path is None
        else NativeTarget(
            path,
            handler_class.native_isolation,
            frozenset(handler_class.native_errors),
            tuple(handler_class.speedups),
        )
    )
    _NATIVE_TARGETS[handler_class] = target
    return target


class HandlerCalls:
    """The decompressors ``handler`` makes for one decode of ``params`` under
    ``config`` (``label``: the stream's name, for ``backends_used``): the caller's
    policy and the :class:`CodecCall` they share are made
    once, so a file of many small frames does not make them again for each. Each
    decompressor gets a lease of its own, given back when the stream releases it.
    """

    __slots__ = ("_call", "_config", "_handler", "_params", "_policy")

    def __init__(
        self,
        handler: CodecHandler,
        params: CodecParams,
        config: StreamConfig,
        label: str,
    ) -> None:
        self._handler = handler
        self._params = params
        self._config = config
        self._policy = CallSpeedups(
            config.excluded_libraries,
            usage=config.usage,
            isolation=config.process_isolation.name,
            native=_native_target(type(handler)),
            label=label,
            excluded_methods=config.excluded_methods,
            collector=config.collector,
        )
        self._call = codec_call(params, config, self._policy)

    def decompressor(
        self,
        restart: BlockStart | None = None,
        reopen_input: Callable[[], BinaryIO | None] | None = None,
    ) -> LeasedDecompressor:
        """The handler's decompressor, at ``restart`` when that is set (else where
        ``params`` says), holding the lease of the speedups it takes.
        ``reopen_input`` is what its ``CodecCall.reopen_input()`` calls."""
        speedups = self._policy.fresh()
        if restart is None:
            call = _with_speedups(self._call, speedups, reopen_input)
        else:
            call = codec_call(
                replace(self._params, restart=restart),
                self._config,
                speedups,
                reopen_input,
            )
        try:
            decompressor = self._handler.decompressor(call)
            if not callable(getattr(decompressor, "decompress", None)):
                raise codec_plugin_error(
                    "decompressor() must return an object with a decompress() method, "
                    f"not {type(decompressor).__name__}"
                )
        except BaseException:
            # A traceback can keep what the handler made alive: give it back now.
            speedups.lease.release()
            raise
        # What the handler took through ``call.speedup()``, now or later, is given
        # back when the stream releases this decompressor (``release_decoder``).
        return LeasedDecompressor(decompressor, speedups.lease)


def _with_speedups(
    call: CodecCall,
    speedups: CallSpeedups,
    reopen_input: Callable[[], BinaryIO | None] | None = None,
) -> CodecCall:
    """A copy of ``call`` with ``speedups`` and ``reopen_input``: what
    ``dataclasses.replace`` gives, at a fraction of the cost, since it runs no
    ``__init__`` (``CodecCall`` keeps its fields, ``_speedups`` and ``_reopen_input``
    in the instance's ``__dict__``)."""
    copy = object.__new__(CodecCall)
    copy.__dict__.update(call.__dict__)
    copy.__dict__["_speedups"] = speedups
    copy.__dict__["_reopen_input"] = reopen_input
    return copy


def _name_codec_error(error: PluginError, handler: CodecHandler) -> None:
    """Name ``handler`` on ``error``. A method's handler has no stream format to look
    its package up by: the codec that loaded it knows the package."""
    stream: StreamFormat | None = getattr(handler, "stream_format", None)
    chosen = next(
        (
            package
            for (_, package), c in alternative_codecs().items()
            if isinstance(c, PackagedCodec) and c._loaded is handler
        ),
        None,
    )
    provider: str | None
    if chosen is not None:
        provider = chosen
    elif stream is not None:
        provider = get_registry().provider_of(stream)
    else:
        provider = next(
            (
                c.package
                for c in stream_codecs()
                if isinstance(c, PackagedCodec) and c._loaded is handler
            ),
            CORE_PROVIDER,
        )
    name_plugin_error(error, handler, provider, codec=True)


def handler_decompressor(
    handler: CodecHandler, params: CodecParams, config: StreamConfig, label: str
) -> Decompressor:
    """``handler``'s decompressor for ``params`` and ``config``, holding the lease of
    the speedups it takes. ``label`` is the stream's name, what
    ``backends_used`` says a speed-up was used for."""
    return HandlerCalls(handler, params, config, label).decompressor()


def handler_decompressor_factory(
    codec: StreamCodec,
    handler: CodecHandler,
    params: CodecParams,
    config: StreamConfig,
) -> Callable[[BlockStart | None], Decompressor]:
    """:meth:`StreamCodec.decompressor_factory` for a codec that decodes with
    ``handler``: one :class:`HandlerCalls` for the decode, each decompressor
    checked by :meth:`StreamCodec.checked_decompressor`."""
    calls = HandlerCalls(handler, params, config, codec.stream_name)
    return lambda restart, reopen_input=None: codec.checked_decompressor(
        calls.decompressor(restart, reopen_input), config
    )


def codec_call(
    params: CodecParams,
    config: StreamConfig,
    speedups: CallSpeedups | None = None,
    reopen_input: Callable[[], BinaryIO | None] | None = None,
) -> CodecCall:
    """The :class:`CodecCall` a handler's decoder is given for ``params`` and
    ``config``."""
    return CodecCall(
        size=params.unpack_size,
        properties=params.properties,
        limits=config.decoder_limits,
        probe_bound=config.probe_read_bound,
        restart=params.restart,
        method_id=params.method_id,
        method_flags=params.method_flags,
        _speedups=speedups,
        _reopen_input=reopen_input,
    )


def core_decompressor(call: CodecCall, stream_format: StreamFormat) -> Decompressor:
    """:meth:`archivey.formats.CodecCall.core_decompressor`: core's decoder for one
    ``stream_format`` stream, under ``call.limits`` and the caller's isolation, excluded
    methods, usage record and diagnostics (none for a detection probe), kept in the
    call's lease so the stream gives back a decoder child
    it holds when it releases the handler's decompressor."""
    if stream_format is not StreamFormat.XZ:
        raise codec_plugin_error(
            f"CodecCall.core_decompressor() serves StreamFormat.XZ only, not "
            f"{stream_format!r}"
        )
    speedups = speedups_of(call)
    natives = ISOLATED if speedups.isolated else IN_PROCESS
    return speedups.lease.track(XzStreamDecompressor)(
        call.limits,
        natives,
        speedups.usage,
        xz_filters_off(speedups.excluded_methods),
        None
        if call.probe_bound is not None
        else functools.partial(
            report_unverifiable_check,
            reported=speedups.reported_checks,
            collector=speedups.collector,
        ),
    )


# How far ``ProbeContext.decodes(end)`` reaches: the 1 MiB reach of a non-seekable
# ``read_at``, applied to seekable sources too, so no source is decoded further for
# detection. Under detection the caller's ``charge_decode`` applies this bound with the
# budget's (and records the skip); the context applies it itself when it is not metered.
PROBE_DECODE_MAX_END = PROBE_READ_AT_MAX_OFFSET_NONSEEKABLE


class _DetectionProbeContext:
    """The :class:`~archivey.formats.ProbeContext` archivey hands one probe call."""

    __slots__ = ("_decodes", "_read_at", "_read_available", "_source_length")

    def __init__(
        self,
        source_length: int | None,
        read_at: Callable[[int, int], bytes | None],
        read_available: Callable[[int, int], tuple[bytes, bool] | None],
        decodes: Callable[[int | None], bool | None],
    ) -> None:
        self._source_length = source_length
        self._read_at = read_at
        self._read_available = read_available
        self._decodes = decodes

    @property
    def source_length(self) -> int | None:
        return self._source_length

    def read_at(self, offset: int, length: int) -> bytes | None:
        return self._read_at(offset, length)

    def read_available(self, offset: int, length: int) -> tuple[bytes, bool] | None:
        return self._read_available(offset, length)

    @overload
    def decodes(self) -> bool: ...
    @overload
    def decodes(self, end: int) -> bool | None: ...
    def decodes(self, end: int | None = None) -> bool | None:
        return self._decodes(end)


def takes_context(probe: Callable[..., object]) -> bool:
    """Whether a handler's ``probe`` opts into a
    :class:`~archivey.formats.ProbeContext`: it has a parameter named ``context``
    that can be passed by keyword. Any other probe gets the bytes alone."""
    return takes_keyword(probe, "context")


def _bytes_at(
    prefix: bytes,
    source_length: int | None,
    offset: int,
    length: int,
    read_at: ProbeReadAt | None,
) -> bytes | None:
    """``length`` bytes at ``offset``, served from ``prefix`` first, then ``read_at``.

    ``None`` when the bytes cannot be reached: ``read_at`` declined, or it is absent
    and the prefix is not the whole source. Short or empty at EOF.
    """
    if offset < 0 or length < 0:
        raise codec_plugin_error(
            f"ProbeContext reads need a non-negative offset and length, not "
            f"{offset} and {length}"
        )
    end = offset + length
    whole = source_length is not None and len(prefix) >= source_length
    if end <= len(prefix) or (whole and read_at is None):
        return prefix[offset:end]
    if read_at is None:
        # Past the prefix with nothing to read further: cannot see, cannot disprove.
        return None
    if offset < len(prefix):
        rest = read_at(len(prefix), end - len(prefix))
        return None if rest is None else prefix[offset:] + rest
    return read_at(offset, length)


def probe_context(
    codec: StreamCodec,
    prefix: bytes,
    *,
    source_length: int | None,
    read_at: ProbeReadAt | None,
    charge_decode: ProbeChargeDecode | None,
    isolation: ProcessIsolation,
    decoder_limits: DecoderLimits,
    excluded: LibrariesOff,
) -> ProbeContext:
    """The :class:`~archivey.formats.ProbeContext` for one call of ``codec``'s probe
    on ``prefix``, from what detection hands :meth:`StreamCodec.content_probe`."""
    available = read_at.available if isinstance(read_at, ProbeReadAccess) else None
    # The verdict of the decode of the bytes the probe was handed, once it ran: a
    # second ``decodes()`` returns it, and a later decode those bytes already covered
    # needs no second run.
    window: bool | None = None

    def read(offset: int, length: int) -> bytes | None:
        return _bytes_at(prefix, source_length, offset, length, read_at)

    def read_available(offset: int, length: int) -> tuple[bytes, bool] | None:
        if available is not None and source_length is None:
            if offset < 0 or length < 0:
                read(offset, length)  # raises for a negative offset or length
            return available(offset, length)
        data = read(offset, length)
        return None if data is None else (data, len(data) < length)

    def decodes(end: int | None) -> bool | None:
        nonlocal window
        if end is None:
            if window is None:
                window = codec._decodes_sample(
                    prefix,
                    source_length=source_length,
                    isolation=isolation,
                    decoder_limits=decoder_limits,
                    excluded=excluded,
                )
            return window
        if isinstance(end, bool) or not isinstance(end, int) or end < 0:
            raise codec_plugin_error(
                f"ProbeContext.decodes() takes a non-negative end, not {end!r}"
            )
        if source_length is not None and end > source_length:
            return None  # the source does not reach ``end``
        whole = source_length is not None and source_length <= len(prefix)
        if window is True and (whole or end <= min(len(prefix), DETECTION_LIMIT)):
            return True  # the decode of the bytes handed over covered these
        return _decodes_to(
            codec,
            prefix,
            end,
            source_length=source_length,
            read_at=read_at,
            read_available=available,
            charge_decode=charge_decode,
            isolation=isolation,
            decoder_limits=decoder_limits,
            excluded=excluded,
        )

    return _DetectionProbeContext(source_length, read, read_available, decodes)


def _decodes_to(
    codec: StreamCodec,
    prefix: bytes,
    end: int,
    *,
    source_length: int | None,
    read_at: ProbeReadAt | None,
    read_available: Callable[[int, int], tuple[bytes, bool] | None] | None,
    charge_decode: ProbeChargeDecode | None,
    isolation: ProcessIsolation,
    decoder_limits: DecoderLimits,
    excluded: LibrariesOff,
) -> bool | None:
    """``ProbeContext.decodes(end)``: whether the source's first ``end`` bytes decode
    as ``codec``, the stream free to run past them; ``None`` when the budget or the
    source does not reach them.

    The input is charged before it is fetched. On a pipe the decode reads arrived
    bytes only as it needs them and stops once its stream ends
    (:class:`ForwardProbeSample`), so a writer that holds the pipe open after a whole
    stream does not stall it.
    """
    if read_available is not None and source_length is None:
        if end > PROBE_DECODE_MAX_END:
            if charge_decode is not None:
                charge_decode(end)  # records why the bytes are out of reach
            return None
        if charge_decode is not None and not charge_decode(end):
            return None
        with ForwardProbeSample(read_available, end) as sample:
            return codec._decodes_probe_stream(
                sample,
                out_budget=end,
                isolation=isolation,
                decoder_limits=decoder_limits,
                excluded=excluded,
            )
    if charge_decode is None:
        if end > PROBE_DECODE_MAX_END:
            return None
    elif not charge_decode(end):
        return None
    data = _bytes_at(prefix, source_length, 0, end, read_at)
    if data is None:
        return None
    # ``source_length`` is left out on purpose: a sample that ends at EOF would
    # otherwise get the 64 KiB completeness drain, which a stored block's copy alone
    # can fill before the decoder reaches what follows it.
    return codec._decodes_sample(
        data,
        sample_bytes=len(data),
        isolation=isolation,
        decoder_limits=decoder_limits,
        excluded=excluded,
    )


def handler_content_probe(
    probe: Callable[..., DetectionConfidence],
) -> Callable[..., DetectionConfidence]:
    """A handler's ``probe`` as :meth:`StreamCodec.content_probe`.

    A format plugin's probe wrapper (``plugin_registration.prefix_probe``) does the
    work: one that raises or answers no verdict is no match, logged. A probe without a
    ``context`` parameter gets the peeked prefix only; one with it gets a
    :class:`~archivey.formats.ProbeContext` too (:func:`probe_context`), whose decodes
    use none of the packages in ``excluded``.
    """
    # Called with ``context=`` too, which ``ContentProbe`` (the registry's shape)
    # does not name.
    check: Callable[..., DetectionConfidence] = prefix_probe(probe)
    with_context = takes_context(probe)

    def content_probe(
        self: StreamCodec,
        prefix: bytes,
        *,
        source_length: int | None = None,
        read_at: ProbeReadAt | None = None,
        charge_decode: ProbeChargeDecode | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
        excluded: LibrariesOff = NO_EXCLUSIONS,
    ) -> DetectionConfidence:
        if not with_context:
            return check(prefix)
        if isinstance(read_at, ProbeReadAccess):
            read_at = ProbeReadAccess(
                source_read(read_at.read_at),
                None if read_at.available is None else source_read(read_at.available),
            )
        elif read_at is not None:
            read_at = source_read(read_at)
        context = probe_context(
            self,
            prefix,
            source_length=source_length,
            read_at=read_at,
            charge_decode=charge_decode,
            isolation=isolation,
            decoder_limits=decoder_limits,
            excluded=excluded,
        )
        with source_errors_out():
            return check(prefix, context=context)

    return content_probe


def plugin_codec_class(handler: type[CodecHandler]) -> type[PluginCodec]:
    """The :class:`StreamCodec` subclass that decodes with ``handler``."""
    stream_format = handler.stream_format
    fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, stream_format)
    attrs: dict[str, Any] = {
        "_handler": handler(),
        "codec": stream_format,
        "stream_format": stream_format,
        "magic": tuple(MagicSignature(m.offset, m.data, fmt) for m in handler.magic),
        "extension_aliases": tuple(handler.extension_aliases),
        "checks_content": bool(handler.checks_content),
        "concatenated": bool(handler.concatenated),
        "restart_points": bool(handler.restart_points),
        "holds_back_errors": bool(handler.holds_back_errors),
        "checks_before_output": bool(handler.checks_before_output),
        "checks_frames": handler.frame_check is not None,
    }
    if handler.probe is not None:
        attrs["content_probe"] = handler_content_probe(handler.probe)
    return type(f"{handler.__name__}Codec", (PluginCodec,), attrs)


def _check_handler(handler: type[CodecHandler]) -> StreamFormat:
    """Refuse a handler ``register_codec`` cannot take, before anything is registered;
    return its stream format."""
    # Imported here: archivey.formats imports this module's neighbours.
    from archivey.formats import CodecHandler

    if not (isinstance(handler, type) and issubclass(handler, CodecHandler)):
        raise ArchiveyUsageError(
            f"register_codec() takes a CodecHandler subclass, got {handler!r}"
        )
    name = handler.__name__
    stream = getattr(handler, "stream_format", None)
    if not isinstance(stream, StreamFormat):
        raise ArchiveyUsageError(
            f"{name}.stream_format must be a StreamFormat, got {stream!r}"
        )
    _check_new_stream(name, stream)
    extensions = (f".{stream.value}", *handler.extension_aliases)
    _check_extensions(name, extensions)
    for taken, owner in _taken_extensions(extensions).items():
        raise ArchiveyUsageError(
            f"{name}: extension {taken!r} is already claimed by {owner.display_name}"
        )
    _check_declaration(handler)
    get_registry().check_new_signatures(
        name, tuple((m.offset, m.data) for m in handler.magic)
    )
    return stream


def _check_new_stream(who: str, stream: StreamFormat) -> None:
    """Refuse a stream name of ``who`` (a handler, or an installed package) that another
    format goes by, or whose ``format=`` spellings (the file's, and each pair's, as in
    ``cpio.toy``) already mean something."""
    registry = get_registry()
    registry.check_new_name(who, stream)
    raw = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
    pairs = [
        ArchiveFormat(base.container, stream) for base in registry.stream_pair_bases()
    ]
    for each in (raw, *(p for p in pairs if pair_takes_spelling(p.container))):
        clash = plugin_spelling_clash(each)
        if clash is not None:
            spelling, owner = clash
            raise ArchiveyUsageError(
                f"{who}: format= spelling {spelling!r} already names "
                f"{owner.display_name}; choose a stream name no "
                "format uses"
            )


def _check_extensions(who: str, extensions: tuple[str, ...]) -> None:
    for ext in extensions:
        if not ext.startswith(".") or len(ext) < 2 or any(c in ext[1:] for c in "./\\"):
            raise ArchiveyUsageError(
                f"{who}: extension {ext!r} must be a dot followed by at least one "
                "character, with no further dot or path separator"
            )


def _taken_extensions(extensions: tuple[str, ...]) -> dict[str, ArchiveFormat]:
    """Those of a stream's ``extensions`` that another format has, alone or after a
    sequential format's (``.cpio.toy``), with that format."""
    registry = get_registry()
    claimed = {ext.lower(): owner for ext, owner in registry.extension_map().items()}
    return {
        base + ext: owner
        for base in ("", *registry.stream_pair_extensions())
        for ext in extensions
        if (owner := claimed.get(f"{base}{ext}".lower())) is not None
    }


def _check_declaration(handler: type[CodecHandler]) -> None:
    """Refuse a handler whose class attributes are not what :class:`CodecHandler` says
    of them."""
    from archivey.formats import FrameCheck as PublicFrameCheck

    name = handler.__name__
    for magic in handler.magic:
        if magic.offset < 0 or not magic.data:
            raise ArchiveyUsageError(
                f"{name}: magic {magic!r} needs a non-negative offset and at least "
                "one byte"
            )
    speedups = handler.speedups
    if not (
        isinstance(speedups, tuple) and all(isinstance(m, str) and m for m in speedups)
    ):
        raise ArchiveyUsageError(
            f"{name}.speedups must be a tuple of module names, as requires is"
        )
    both = set(speedups) & set(handler.requires)
    if both:
        raise ArchiveyUsageError(
            f"{name}: {', '.join(sorted(both))} is in both requires and speedups; a "
            "module is needed or only speeds the codec up, not both"
        )
    for flag in ("restart_points", "holds_back_errors", "checks_before_output"):
        if not isinstance(getattr(handler, flag), bool):
            raise ArchiveyUsageError(f"{name}.{flag} must be True or False")
    if handler.checks_before_output and not handler.checks_content:
        raise ArchiveyUsageError(
            f"{name}.checks_before_output needs checks_content = True"
        )
    further = handler.further_stream_magic
    if further is not None and not (
        isinstance(further, tuple)
        and further
        and all(isinstance(m, bytes) and m for m in further)
    ):
        raise ArchiveyUsageError(
            f"{name}.further_stream_magic must be None or a non-empty tuple of "
            "non-empty bytes"
        )
    if further is not None and not handler.concatenated:
        # Read only for further streams: without ``concatenated`` it does nothing.
        raise ArchiveyUsageError(
            f"{name}.further_stream_magic needs concatenated = True"
        )
    if handler.concatenated:
        # Zeros after a stream are padding (``FramedDecoder._next_stream`` strips
        # them), so a further stream whose magic starts with one would never be read.
        starts = (
            further
            if further is not None
            else tuple(m.data for m in handler.magic if m.offset == 0)
        )
        if _starts_with_zero(starts):
            raise ArchiveyUsageError(f"{name}: {_ZERO_START}")
    check = handler.frame_check
    if check is not None and not (
        isinstance(check, PublicFrameCheck)
        and type(check.head) is int
        and check.head > 0
        and callable(check.judge)
    ):
        raise ArchiveyUsageError(
            f"{name}.frame_check must be None or a FrameCheck with a positive int "
            "head and a callable judge"
        )
    if check is not None and handler.checks_content:
        raise ArchiveyUsageError(
            f"{name}: checks_content says every byte is checked, frame_check that "
            "the check is optional per frame; set one of them"
        )
    if handler.probe is not None and not callable(handler.probe):
        raise ArchiveyUsageError(f"{name}.probe must be callable or None")
    errors = handler.native_errors
    if not (
        isinstance(errors, tuple) and all(isinstance(e, str) and e for e in errors)
    ):
        # A bare string would be matched one character at a time.
        raise ArchiveyUsageError(
            f"{name}.native_errors must be a tuple of exception class names"
        )
    if handler.native_isolation not in ("known_crashes", "native_decoders"):
        raise ArchiveyUsageError(
            f"{name}.native_isolation must be 'known_crashes' or 'native_decoders'"
        )
    head = handler.metadata_head
    if type(head) is not int or head < 0:
        raise ArchiveyUsageError(f"{name}.metadata_head must be a non-negative int")
    check_requires(name, handler.requires)


class PackagedCodec(PluginCodec):
    """The codec of an installed package, known by its manifest's entry
    (:attr:`entry`), or without one the place archivey keeps for :attr:`package`
    (``CodecEntry.package``): then it reads as not installed. The package's code runs at
    the first decode or probe, which the call's policy has allowed by then.
    :attr:`hint` is what archivey knows in code of a codec its own packages decode
    (``codec_hints``). :func:`packaged_codec` makes one subclass per entry."""

    name: ClassVar[StreamFormat | CompressionAlgorithm]
    package: ClassVar[str]
    entry: ClassVar[HandlerCodecEntry | None] = None
    files: ClassVar[PluginPackage | None] = None
    hint: ClassVar[CodecHint | None] = None
    _loaded: CodecHandler | None = None

    @property
    @override
    def handler(self) -> CodecHandler:
        loaded = self._loaded
        if loaded is None:
            loaded = self._loaded = self._load()
        return loaded

    def _load(self) -> CodecHandler:
        entry, files = self.entry, self.files
        assert entry is not None and files is not None, "asked for a missing package"
        try:
            handler = cast("type[CodecHandler]", files.load(entry.handler))
            _check_loaded_codec(entry, self.package, handler)
            if handler.native is not None:
                own = files.origin(handler.native)
                _NATIVE_TARGETS[handler] = NativeTarget(
                    handler.native,
                    handler.native_isolation,
                    frozenset(handler.native_errors),
                    entry.speedups,
                    own,
                    None if own is None else files.load,
                )
        except (PluginRefusedError, ImportError) as exc:
            reason = (
                str(exc)
                if isinstance(exc, PluginRefusedError)
                else f"importing {entry.handler} failed: {exc}"
            )
            raise PackageNotInstalledError(
                f"{self.stream_name} is not available: the package {self.package} "
                f"cannot be used: {reason}",
                missing=(
                    MissingComponent(
                        self.package, f"pip install {self.package}", reason=reason
                    ),
                ),
            ) from exc
        return handler()

    @property
    @override
    def requires(self) -> tuple[str, ...]:
        return () if self.entry is None else self.entry.requires

    @property
    @override
    def speedups(self) -> tuple[str, ...]:
        return () if self.entry is None else self.entry.speedups

    @property
    @override
    def install_hint(self) -> str | None:
        return None if self.entry is None else self.entry.install_hint

    @override
    def backend_uses(
        self, config: StreamConfig
    ) -> tuple[tuple[BackendKindStr, str], ...]:
        uses = super().backend_uses(config)
        if self.requirement is None:
            return uses
        codec = tuple(use for use in uses if use[0] == "codec")
        if self._speedup_runs(
            config.excluded_libraries,
            isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
        ):
            # ``CodecCall.speedup`` records archivey-speedups itself.
            return codec
        # The library by the name archivey has for it, not the module's.
        return codec + StreamCodec.backend_uses(self, config)

    def _speedup_runs(self, excluded: LibrariesOff, *, isolated: bool) -> bool:
        """Whether archivey-speedups decodes this in place of the library in
        ``requirement`` (``CodecHint.speedup_runs``)."""
        runs = None if self.hint is None else self.hint.speedup_runs
        return (
            runs is not None
            and self.entry is not None
            and not bars_provider(self.package, excluded)
            and runs(excluded, isolated=isolated)
        )

    @override
    def available(self, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
        # Whether the installed archivey-speedups has the decoder, asked without
        # importing it; ``open`` checks that it runs where it has to.
        if super().available(excluded):
            return True
        installed = None if self.hint is None else self.hint.speedup_installed
        return (
            installed is not None
            and self.entry is not None
            and not bars_provider(self.package, excluded)
            and installed(excluded)
        )

    @override
    def open(
        self, source: CodecSource, params: CodecParams, config: StreamConfig
    ) -> BinaryIO:
        excluded = config.excluded_libraries
        if (
            config.process_isolation is ProcessIsolation.NATIVE_DECODERS
            and not super().available(excluded)
            and self._speedup_runs(excluded, isolated=False)
            and not self._speedup_runs(excluded, isolated=True)
        ):
            # Only a decoder child is missing, and the library would need one too.
            from archivey.internal.kernels.child import no_child_error

            raise no_child_error(self.stream_name)
        return super().open(source, params, config)

    @override
    def missing_speedups(
        self, excluded: LibrariesOff, config: ArchiveyConfig
    ) -> tuple[MissingComponent, ...]:
        if self.hint is not None and self.hint.missing_speedups is not None:
            return self.hint.missing_speedups(excluded)
        return super().missing_speedups(excluded, config)

    @override
    def excluded_by(self, excluded: LibrariesOff) -> bool:
        if bars_provider(self.package, excluded):
            return True
        if self.requirement is not None:
            return StreamCodec.excluded_by(self, excluded)
        return super().excluded_by(excluded)

    @override
    def _backend_present(self) -> bool:
        if self.entry is None:
            return False
        if self.hint is not None and self.hint.present is not None:
            return self.hint.present()
        return super()._backend_present()

    @override
    def _library_loads(self, config: StreamConfig) -> bool:
        if self.hint is None or self.hint.loads is None:
            return True
        isolated = config.process_isolation is ProcessIsolation.NATIVE_DECODERS
        excluded = config.excluded_libraries
        if self._speedup_runs(excluded, isolated=isolated):
            return True
        return self.hint.loads(isolated)

    @override
    def _has_module(self, name: str) -> bool:
        # Not imported, as for a format (``registry._missing_dependency``): it may be
        # the package's own. A module that is there and fails to import is reported when
        # the handler loads.
        return module_installed(name)

    @override
    def requirement_under(self, excluded: LibrariesOff) -> MissingComponent | None:
        if bars_provider(self.package, excluded):
            return MissingComponent(
                self.package,
                "",
                (self.stream_name,),
                reason="ArchiveyConfig.formats turns it off (providers= does not list "
                "it)",
            )
        library = (
            StreamCodec.requirement_under(self, excluded)
            if self.requirement is not None
            else None
        )
        if self.entry is None:
            from archivey.internal.autoload import missing_package

            if library is not None and library.reason:
                # The library is barred, or unusable on this interpreter: installing
                # the package, or both, would not help.
                return library
            missing = missing_package(self.package, self.name)
            both = self.hint.install_both if self.hint is not None else None
            if both and missing.install_hint == f"pip install {self.package}":
                # One command brings the package and the library it decodes with.
                missing = replace(missing, install_hint=both)
            return replace(missing, unlocks=(self.stream_name,))
        return library or super().requirement_under(excluded)


def _of_handler(flag: str) -> object:
    """A :class:`StreamCodec` setting that a decode reads, from the handler's class."""

    def read(self: PackagedCodec) -> Any:
        return getattr(self.handler, flag)

    return property(read)


def packaged_codec(
    name: StreamFormat | CompressionAlgorithm,
    package: str,
    *,
    codec: CodecId | None = None,
    entry: HandlerCodecEntry | None = None,
    files: PluginPackage | None = None,
    extensions: tuple[str, ...] = (),
    magic: tuple[tuple[int, bytes], ...] = (),
    hint: CodecHint | None = None,
) -> PackagedCodec:
    """The registry's codec for ``name``, which ``package`` decodes. ``extensions`` and
    ``magic`` are what detection goes by, with ``hint`` what archivey knows of a codec
    of its own packages."""
    stream = name if isinstance(name, StreamFormat) else None
    signatures: tuple[MagicSignature, ...] = ()
    if stream is not None:
        fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
        signatures = tuple(MagicSignature(offset, data, fmt) for offset, data in magic)
        codec = stream if codec is None else codec
    assert codec is not None, name
    attrs: dict[str, object] = {
        "name": name,
        "package": package,
        "entry": entry,
        "files": files,
        "codec": codec,
        "codec_name": name.value,
        "stream_format": stream,
        "magic": signatures,
        "extension_aliases": extensions,
    }
    if entry is not None:
        for flag in (
            "checks_content",
            "concatenated",
            "restart_points",
            "holds_back_errors",
            "checks_before_output",
        ):
            attrs[flag] = _of_handler(flag)
        attrs["checks_frames"] = property(
            lambda self: self.handler.frame_check is not None
        )
        if entry.probe is not None:
            assert files is not None
            attrs["content_probe"] = _lazy_content_probe(entry.probe, files.load)
    if hint is not None:
        attrs |= {
            "hint": hint,
            "requirement": hint.requirement,
            # As archivey knows them, so a listing runs none of the package's code.
            "checks_content": hint.checks_content,
            "checks_frames": hint.checks_frames,
        }
        if hint.codec_name is not None:
            attrs["codec_name"] = hint.codec_name
        if hint.script_payload_check is not None:
            attrs["script_payload_check"] = staticmethod(hint.script_payload_check)
        if hint.skippable_frames:
            starts = tuple(data for offset, data in magic if offset == 0)
            attrs["magic_behind_prefix"] = lambda self, prefix: (
                magic_behind_skippable_frames(prefix, starts)
            )
    return type(f"{name.value}Codec", (PackagedCodec,), attrs)()


def _lazy_content_probe(
    path: str, load: Callable[[str], object]
) -> Callable[..., DetectionConfidence]:
    """:func:`handler_content_probe` for a probe that is imported at its first call. An
    import that fails is no match, logged as a probe that raises is, and the next call
    tries again. While a library the codec needs is missing, the probe is no match and
    nothing of the package runs."""
    made: list[Callable[..., DetectionConfidence]] = []

    def import_probe(prefix: bytes) -> DetectionConfidence:
        probe = cast("Callable[..., DetectionConfidence]", load_probe(path, load))
        made.append(handler_content_probe(probe))
        return DetectionConfidence.REJECTED

    import_probe.__name__ = import_probe.__qualname__ = f"lazy {path}"
    # One for all the attempts, so that only the first failure is logged as a warning.
    importing = prefix_probe(import_probe)

    def content_probe(
        self: StreamCodec,
        prefix: bytes,
        *,
        excluded: LibrariesOff = NO_EXCLUSIONS,
        **kwargs: Any,
    ) -> DetectionConfidence:
        if not self.available(excluded):
            return DetectionConfidence.REJECTED
        if not made:
            importing(prefix)
        if not made:
            return DetectionConfidence.REJECTED
        return made[0](self, prefix, excluded=excluded, **kwargs)

    return content_probe


_ZERO_START = (
    "a magic that starts a further stream cannot start with a zero byte: zeros after "
    "a stream are read as padding"
)


def _starts_with_zero(starts: Iterable[bytes]) -> bool:
    return any(magic.startswith(b"\x00") for magic in starts)


def _check_loaded_codec(
    entry: HandlerCodecEntry, package: str, handler: object
) -> None:
    """Refuse an installed package's handler that is not what its manifest says, as
    ``plugin_registration._check_loaded`` does for a format's."""
    from archivey.formats import CodecHandler

    if not (isinstance(handler, type) and issubclass(handler, CodecHandler)):
        problem = "is no CodecHandler"
    else:
        try:
            wants = entry.name if isinstance(entry.name, StreamFormat) else None
            if getattr(handler, "stream_format", None) != wants:
                problem = (
                    f"does not decode {entry.name.value}"
                    if wants is not None
                    else "has a stream_format, which a method does not"
                )
            elif differ := _unsaid_by_codec(entry, handler):
                problem = f"says something else for {', '.join(differ)}"
            elif (
                handler.concatenated
                and handler.further_stream_magic is None
                and _starts_with_zero(data for at, data in entry.magic if at == 0)
            ):
                # ``_check_declaration`` sees only the handler's own ``magic``.
                problem = f"cannot be used: {_ZERO_START}"
            else:
                _check_declaration(handler)
                return
        except Exception as exc:  # noqa: BLE001 - nothing has checked the class yet
            problem = f"has a class attribute archivey cannot read: {exc}"
    raise PluginRefusedError(
        f"{package} names {entry.handler} in its manifest, which {problem}"
    )


def _unsaid_by_codec(
    entry: HandlerCodecEntry, handler: type[CodecHandler]
) -> list[str]:
    """What the handler sets and its manifest leaves out."""
    magic = {(m.offset, m.data) for m in handler.magic}
    sets: tuple[tuple[str, str, set[Any], tuple[Any, ...]], ...] = (
        (
            "extension_aliases",
            "extensions",
            set(handler.extension_aliases),
            entry.extensions,
        ),
        ("magic", "signatures", magic, entry.magic),
        ("requires", "requires", set(handler.requires), entry.requires),
        ("speedups", "speedups", set(handler.speedups), entry.speedups),
    )
    differ = [
        f"{attribute} ({key} in the manifest)"
        for attribute, key, has, wants in sets
        if not has <= set(wants)
    ]
    if handler.probe is not None and entry.probe is None:
        differ.append("probe (probe in the manifest)")
    if handler.install_hint is not None and handler.install_hint != entry.install_hint:
        differ.append("install_hint (install_hint in the manifest)")
    return differ


def register_codec_hint(
    registry: BackendRegistry,
    codec: Codec,
    package: str,
    *,
    stream: StreamFormat | None,
    method: CompressionAlgorithm | None,
    extensions: tuple[str, ...] = (),
    magic: tuple[tuple[int, bytes], ...] = (),
) -> None:
    """Keep the place of a codec that a package of its own decodes
    (``format_table.CodecEntry.package``), as ``plugin_registration.register_hint`` does
    for a format: a file compressed with it is recognised, and a member whose method it
    is lists, on every install."""
    from archivey.internal.format_table import CORE_CODECS
    from archivey.internal.streams.codecs.codec_hints import CODEC_HINTS

    name = stream if stream is not None else method
    assert name is not None, codec
    order = [row.codec for row in CORE_CODECS]
    add_stream_codec(
        packaged_codec(
            name,
            package,
            codec=codec,
            extensions=extensions,
            magic=magic,
            hint=CODEC_HINTS.get(codec),
        ),
        # Detection asks the codecs in the order of archivey's table, whoever has them.
        before=frozenset(order[order.index(codec) + 1 :]),
    )
    registry.hint_codec(name, package, method)
    if stream is not None:
        _add_spellings(registry, stream)


def register_alternative_codec(
    registry: BackendRegistry,
    entry: HandlerCodecEntry,
    *,
    provider: str,
    package: PluginPackage,
) -> str | None:
    """Keep a codec of the installed package ``provider`` for a compressed file type
    that another codec decodes, as ``plugin_registration.register_alternative`` does for
    a format. ``None``, with nothing kept, for any other codec and for a method."""
    stream = entry.name
    if not isinstance(stream, StreamFormat) or single_file_codec(stream) is None:
        return None
    owner = registry.provider_of(stream)
    if owner == provider:
        return None
    add_alternative_codec(
        provider, _alternative_codec(stream, provider, entry=entry, files=package)
    )
    owner = owner or "another plugin"
    return (
        f"the codec {stream.value!r} of {provider} is not the default, because {owner} "
        f"has that format: FormatPolicy(replace={{{stream!r}: {provider!r}}}) reads "
        "with it"
    )


def missing_alternative_codec(stream: StreamFormat, provider: str) -> StreamCodec:
    """The stand-in for a package that ``FormatPolicy.replace`` names and that has no
    codec for ``stream`` here. It reads as not installed, and says why."""
    return _alternative_codec(stream, provider)


def _alternative_codec(
    stream: StreamFormat,
    provider: str,
    *,
    entry: HandlerCodecEntry | None = None,
    files: PluginPackage | None = None,
) -> PackagedCodec:
    # The file is found by what the registered codec declares.
    default = stream_codec_for_format(stream)
    return packaged_codec(
        stream,
        provider,
        codec=default.codec,
        entry=entry,
        files=files,
        extensions=default.extension_aliases,
        magic=tuple((sig.offset, sig.magic) for sig in default.magic),
    )


def register_found_codec(
    registry: BackendRegistry,
    entry: HandlerCodecEntry,
    *,
    provider: str,
    package: PluginPackage,
) -> list[str]:
    """Register a codec or method of the installed package ``provider``; return what was
    left out of it (``plugin_registration.register_found`` for a ``CodecHandler``)."""
    name = entry.name
    if isinstance(name, StreamFormat):
        who = f"the codec {name.value!r} of {provider}"
    else:
        who = f"the method {name.value!r} of {provider}"
    if registry.hinted_package(name) == provider:
        return _fill_codec_hint(who, entry, provider=provider, package=package)
    if not isinstance(name, StreamFormat):
        raise ArchiveyUsageError(
            f"{who}: archivey takes a method only from the package its own readers "
            "know for it"
        )
    _check_new_stream(who, name)
    canonical = f".{name.value}"
    _check_extensions(who, (canonical, *entry.extensions))
    for taken, owner in _taken_extensions((canonical,)).items():
        raise ArchiveyUsageError(
            f"{who}: extension {taken!r} is already claimed by {owner.display_name}"
        )
    registry.check_new_signatures(who, entry.magic)
    left_out = {
        ext: next(iter(taken.values()))
        for ext in entry.extensions
        if (taken := _taken_extensions((ext,)))
    }
    add_stream_codec(
        packaged_codec(
            name,
            provider,
            entry=entry,
            files=package,
            extensions=tuple(e for e in entry.extensions if e not in left_out),
            magic=entry.magic,
        )
    )
    registry.set_provider(name, provider)
    _add_spellings(registry, name)
    return [
        *(
            f"{who}: its extension {ext!r} is {owner.display_name}'s, so it is not used"
            for ext, owner in left_out.items()
        ),
        *unreached_signatures(who, entry.magic),
    ]


def _fill_codec_hint(
    who: str, entry: HandlerCodecEntry, *, provider: str, package: PluginPackage
) -> list[str]:
    """Put the package's codec in the place archivey keeps for it. Detection goes by
    archivey's own signatures and extensions, so a file is the same format whether or
    not the package is installed; one that only the package lists is reported."""
    kept = next(
        c
        for c in stream_codecs()
        if isinstance(c, PackagedCodec)
        and c.name == entry.name
        # A stream and a method of one name are two codecs.
        and type(c.name) is type(entry.name)
    )
    if kept.entry is not None:
        raise ArchiveyUsageError(f"{who}: it is registered already")
    magic = tuple((sig.offset, sig.magic) for sig in kept.magic)
    assert isinstance(kept.codec, Codec)
    replace_stream_codec(
        packaged_codec(
            entry.name,
            provider,
            codec=kept.codec,
            entry=entry,
            files=package,
            extensions=kept.extension_aliases,
            magic=magic,
            hint=kept.hint,
        )
    )
    unknown = [
        *(
            f"signature 0x{d.hex()} at offset {o}"
            for o, d in entry.magic
            if (o, d) not in magic
        ),
        *(
            f"extension {ext!r}"
            for ext in entry.extensions
            if ext not in kept.extension_aliases
        ),
    ]
    return [
        f"{who}: this archivey does not know its {each}, so it is not used"
        for each in unknown
    ]


def _add_spellings(registry: BackendRegistry, stream: StreamFormat) -> None:
    """The ``format=`` spellings of a registered stream: its file, and each pair."""
    add_plugin_spellings(ArchiveFormat(ContainerFormat.RAW_STREAM, stream))
    for base in registry.stream_pair_bases():
        pair = ArchiveFormat(base.container, stream)
        if pair_takes_spelling(pair.container):
            add_plugin_spellings(pair)


def register_plugin_codec(
    handler: type[CodecHandler], *, provider: str | None = None
) -> None:
    """Add ``handler``'s codec to the registry (``register_codec``)."""
    provider = check_new_provider(provider, call="register_codec()")
    stream = _check_handler(handler)
    add_stream_codec(plugin_codec_class(handler)())
    registry = get_registry()
    registry.set_provider(stream, provider)
    _add_spellings(registry, stream)


__all__ = [
    "PluginCodec",
    "handler_decompressor",
    "handler_decompressor_factory",
    "plugin_codec_class",
    "register_codec_hint",
    "register_found_codec",
    "register_plugin_codec",
]
