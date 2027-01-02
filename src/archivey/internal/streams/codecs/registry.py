"""The codec registry: every openable codec, lookups by id and stream format, and
:func:`open_codec_stream` / :func:`open_codec_raw` / :func:`resolve_codec`.

Detection, the single-file reader and the format backends that decode a codec stream
(ZIP, 7z, compressed TAR, …) open it through here. Readers that decode blocks of their
own format build those decoders directly: CAB's MSZIP and LZX, ISO's zisofs, SquashFS
blocks and the XAR table of contents. An open prepares the config
(``_decoder_config``: whether the source can seek, its size, then the codec's own
:meth:`StreamCodec.prepare_config`), resolves the backend (the codec's ``open`` with
the translator and rewind warning that match the engine the config selects), and wraps
the result in an :class:`ArchiveStreamImpl`, or hands it to a caller that wraps it
itself (:func:`open_codec_raw`).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, BinaryIO

from archivey.config import ProcessIsolation
from archivey.exceptions import ArchiveyError
from archivey.internal.config import (
    DEFAULT_STREAM_CONFIG,
    StreamConfig,
)
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.excluded_libraries import (
    NO_EXCLUSIONS,
    LibrariesOff,
)
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    ExceptionTranslator,
    RewindWarning,
    compose_translators,
    raise_translated,
)
from archivey.internal.streams.codecs.base import (
    _DEFAULT_PARAMS,
    Codec,
    CodecId,
    CodecParams,
    CodecSource,
    StreamCodec,
)
from archivey.internal.streams.codecs.bzip2_codec import Bzip2Codec
from archivey.internal.streams.codecs.deflate64_codec import Deflate64Codec
from archivey.internal.streams.codecs.gzip_codec import GzipCodec
from archivey.internal.streams.codecs.lzma_codec import (
    LzipCodec,
    Lzma2Codec,
    LzmaAloneCodec,
    LzmaCodec,
    XzCodec,
)
from archivey.internal.streams.codecs.ppmd_codec import PpmdCodec
from archivey.internal.streams.codecs.stored_codec import StoredCodec
from archivey.internal.streams.codecs.text_codecs import Base64Codec, UuCodec
from archivey.internal.streams.codecs.zlib_codec import (
    DeflateCodec,
    ZlibCodec,
)
from archivey.internal.streams.codecs.zstd_codec import ZstdCodec
from archivey.internal.streams.decompressor_stream import (
    probe_streams,
    redecoding_before_damage,
)
from archivey.internal.streams.streamtools import (
    fix_stream_start_position,
    is_seekable,
    source_byte_size,
)
from archivey.types import (
    MissingComponent,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.internal.diagnostics_collector import DiagnosticCollector


# Single source of truth for *openable* codecs. Detection, the single-file reader, and
# the backend registry read them through the functions below, at call time, so a codec
# added later by :func:`add_stream_codec` (``archivey.formats.register_codec``) reaches
# every one of them. Filter-only ``Codec`` enum members (DELTA / BCJ_*) are
# intentionally absent — they compose into raw LZMA via ``LZMA_FILTER_IDS``, not
# standalone ``StreamCodec.open``.
_STREAM_CODECS: list[StreamCodec] = [
    StoredCodec(),
    GzipCodec(),
    Bzip2Codec(),
    XzCodec(),
    LzipCodec(),
    LzmaAloneCodec(),
    LzmaCodec(),
    Lzma2Codec(),
    DeflateCodec(),
    ZlibCodec(),
    ZstdCodec(),
    PpmdCodec(),
    Deflate64Codec(),
    UuCodec(),
    Base64Codec(),
]

_BY_CODEC: dict[CodecId, StreamCodec] = {c.codec: c for c in _STREAM_CODECS}
_BY_STREAM_FORMAT: dict[StreamFormat, StreamCodec] = {
    c.stream_format: c for c in _STREAM_CODECS if c.stream_format is not None
}
# What an installed package decodes beside the registered codec of the stream, by stream
# and package (``FormatPolicy.replace``).
_ALTERNATIVES: dict[tuple[StreamFormat, str], StreamCodec] = {}
_version = 0


def codec_list_version() -> int:
    """A number that is another one after every change of the codec list, for a caller
    that keeps what it built from it (``BackendRegistry.derived``)."""
    return _version


def _codecs_changed() -> None:
    """Call it last, once the whole change is in the tables above."""
    global _version
    _version += 1


def stream_codecs() -> tuple[StreamCodec, ...]:
    """Every openable codec, built-in ones first, then registered ones in order."""
    return tuple(_STREAM_CODECS)


def single_file_codecs() -> tuple[StreamCodec, ...]:
    """The codecs presented as standalone single-file formats (a subset of
    :func:`stream_codecs`): each one is also read around a TAR or a sequential
    format (``.tar.gz``, ``.cpio.gz``)."""
    return tuple(c for c in _STREAM_CODECS if c.single_file_format is not None)


def single_file_codec(stream_format: StreamFormat) -> StreamCodec | None:
    """The single-file codec for ``stream_format``, or ``None`` when no codec decodes
    it as a standalone stream (``UNCOMPRESSED`` included)."""
    sc = _BY_STREAM_FORMAT.get(stream_format)
    return sc if sc is not None and sc.single_file_format is not None else None


def add_stream_codec(
    sc: StreamCodec, *, before: Collection[CodecId] = frozenset()
) -> None:
    """Add ``sc`` after every codec there already is, or ahead of the first one in
    ``before``. The caller has checked that its ``codec`` and ``stream_format`` are
    new."""
    assert sc.codec not in _BY_CODEC, sc.codec
    assert sc.stream_format is None or sc.stream_format not in _BY_STREAM_FORMAT
    at = next(
        (i for i, held in enumerate(_STREAM_CODECS) if held.codec in before),
        len(_STREAM_CODECS),
    )
    _STREAM_CODECS.insert(at, sc)
    _BY_CODEC[sc.codec] = sc
    if sc.stream_format is not None:
        _BY_STREAM_FORMAT[sc.stream_format] = sc
    _codecs_changed()


def replace_stream_codec(sc: StreamCodec) -> None:
    """Put ``sc`` in the place of the codec with its ``codec`` and ``stream_format``."""
    held = _BY_CODEC[sc.codec]
    assert sc.stream_format == held.stream_format
    _STREAM_CODECS[_STREAM_CODECS.index(held)] = sc
    _BY_CODEC[sc.codec] = sc
    if sc.stream_format is not None:
        _BY_STREAM_FORMAT[sc.stream_format] = sc
    _codecs_changed()


def add_alternative_codec(provider: str, sc: StreamCodec) -> None:
    """Keep the codec of ``provider`` for a stream that another codec decodes. Only a
    call whose ``FormatPolicy.replace`` names the package decodes with it."""
    assert sc.stream_format is not None
    _ALTERNATIVES[sc.stream_format, provider] = sc
    _codecs_changed()


def alternative_codecs() -> Mapping[tuple[StreamFormat, str], StreamCodec]:
    """What :func:`add_alternative_codec` kept."""
    return _ALTERNATIVES


def save_codec_state() -> Callable[[], None]:
    """Save what :func:`add_stream_codec` and :func:`replace_stream_codec` write; the
    result restores it (tests)."""
    codecs = list(_STREAM_CODECS)
    by_codec = dict(_BY_CODEC)
    by_format = dict(_BY_STREAM_FORMAT)
    alternatives = dict(_ALTERNATIVES)

    def restore() -> None:
        _STREAM_CODECS[:] = codecs
        _BY_CODEC.clear()
        _BY_CODEC.update(by_codec)
        _BY_STREAM_FORMAT.clear()
        _BY_STREAM_FORMAT.update(by_format)
        _ALTERNATIVES.clear()
        _ALTERNATIVES.update(alternatives)
        _codecs_changed()

    return restore


def stream_codec(codec: CodecId) -> StreamCodec:
    """The codec object for ``codec`` (raises ``KeyError`` for a filter-only codec)."""
    return _BY_CODEC[codec]


def stream_codec_for_format(stream_format: StreamFormat) -> StreamCodec:
    """The codec object that decodes a single-file/TAR ``StreamFormat``."""
    return _BY_STREAM_FORMAT[stream_format]


def _codec_under(codec: CodecId, config: StreamConfig) -> StreamCodec:
    """The codec object that decodes ``codec`` under ``config``."""
    chosen = config.chosen_codec
    if chosen is None:
        return _BY_CODEC[codec]
    assert chosen.codec == codec, (chosen.codec, codec)
    return chosen


def codec_for_stream_format(stream_format: StreamFormat) -> CodecId:
    """Map a single-file/TAR ``StreamFormat`` to its codec."""
    return _BY_STREAM_FORMAT[stream_format].codec


def codec_requirement(
    codec: CodecId, excluded: LibrariesOff = NO_EXCLUSIONS
) -> MissingComponent | None:
    """The optional-dependency requirement declared by ``codec``, if any, as a call
    with ``excluded`` reports it (:meth:`StreamCodec.requirement_under`)."""
    sc = _BY_CODEC.get(codec)
    return sc.requirement_under(excluded) if sc is not None else None


def codec_missing_speedups(
    codec: CodecId,
    excluded: LibrariesOff,
    config: ArchiveyConfig,
) -> tuple[MissingComponent, ...]:
    """The absent packages ``codec`` would decode faster with under ``config``
    (:meth:`StreamCodec.missing_speedups`); ``()`` for a codec with none."""
    sc = _BY_CODEC.get(codec)
    return sc.missing_speedups(excluded, config) if sc is not None else ()


def is_codec_available(codec: CodecId, excluded: LibrariesOff = NO_EXCLUSIONS) -> bool:
    """Whether ``codec``'s decompression backend is importable right now, and
    ``excluded`` (a call's ``FormatPolicy._libraries_off``) does not turn it off.

    A codec with no ``requirement`` is stdlib-backed and always available; an optional codec
    reports on its backing package's live sentinel. Used by the registry to compute a
    format's tri-state support compositionally over the codecs it can use. Reads the
    sentinels live, so it reflects test monkeypatching.
    """
    sc = _BY_CODEC.get(codec)
    return sc is None or sc.available(excluded)


@dataclass(frozen=True)
class CodecBackend:
    """A resolved codec backend: its open function (config-bound) and its translator.

    Returned by :func:`resolve_codec` so callers can obtain (and reuse) the backend
    without opening a stream — the "backend dispatch is separable from opening" contract.
    Reuse it only within the scope of ``config.collector``: a backend resolved with a
    reader's collector reports every stream it opens into that reader.
    """

    codec: CodecId
    config: StreamConfig
    translate: ExceptionTranslator
    rewind_warning: RewindWarning | None
    _open: Callable[[CodecSource, CodecParams, StreamConfig], BinaryIO] = field(
        repr=False
    )
    # The codec's ``StreamCodec.checks_content``.
    checks_content: bool = False

    def open(
        self, source: CodecSource, params: CodecParams = _DEFAULT_PARAMS
    ) -> BinaryIO:
        return self._open(source, params, self.config)


def resolve_codec(
    codec: CodecId, config: StreamConfig = DEFAULT_STREAM_CONFIG
) -> CodecBackend:
    """Resolve ``codec`` to its backend (open function + translator) without opening anything.

    The translator must match the *active* backend: when the rapidgzip accelerator is
    the chosen backend (for gzip, zlib, raw DEFLATE or bzip2), its exception taxonomy
    differs from stdlib's, so the codec's :meth:`StreamCodec.translator` selects the right one.
    Whichever it is, :meth:`StreamCodec.eof_truncation` maps the ``EOFError`` it leaves.
    The ``rewind_warning`` also depends on the config (whether to suggest installing the
    accelerator); it is attached to the ``ArchiveStream`` by :func:`open_codec_stream`.

    Raises ``KeyError`` for a filter-only codec (Delta/BCJ), which is composed into a raw
    LZMA chain rather than opened standalone.
    """
    sc = _codec_under(codec, config)
    return CodecBackend(
        codec=codec,
        config=config,
        translate=compose_translators(sc.translator(config), sc.eof_truncation),
        rewind_warning=sc.rewind_warning(config),
        _open=sc.open,
        # A missing codec has nothing to check: its open raises. Not asked then, since a
        # package's codec imports its handler to answer.
        checks_content=sc.available(config.excluded_libraries) and sc.checks_content,
    )


def open_codec_stream(
    codec: CodecId,
    source: CodecSource,
    *,
    config: StreamConfig = DEFAULT_STREAM_CONFIG,
    params: CodecParams = _DEFAULT_PARAMS,
    stamp: Callable[[ArchiveyError], None] | None = None,
    collector: DiagnosticCollector | None = None,
    seekable: bool | None = None,
    on_close: Callable[[], None] | None = None,
    repeat_verdict: bool = True,
) -> ArchiveStreamImpl:
    """Open a decompressing stream for ``codec`` with exceptions translated/stamped.

    The returned stream wraps the backend so corrupt/truncated/non-seekable errors surface
    as ``ArchiveyError`` subclasses (never raw codec exceptions).

    ``config.records_restart_points`` (seek demand or restart points) gates native
    index construction, and ``config.seekable`` alone gates accelerator ``AUTO``
    resolution; for the DEFLATE family and bzip2, ``AUTO`` also takes a large sequential
    read (``_sequential_read_pays`` in ``rapidgzip_select.py``,
    ``_bzip2_sequential_read_pays`` in ``bzip2_codec.py``).
    The ArchiveStream seekability hint is separate: pass ``seekable=False`` to force a
    forward-only public handle (as :func:`~archivey.open_stream` does by default). When
    ``seekable`` is omitted the handle stays seekable so format backends that need
    positioning on an outer codec stream (compressed TAR) keep working — member-stream
    seekability is enforced by the reader wrapper instead.

    ``on_close`` runs when the returned stream closes, after its inner: how a caller that
    built something for this stream alone (``open_stream``'s source) ties it to the
    stream's lifetime.

    ``collector`` goes to the returned stream and, through ``config.collector``, to the
    codec's own decompressor, which is where a degraded seek index is reported. A
    ``config`` that already carries a collector keeps it when ``collector`` is omitted.
    A stored stream source is the exception: its codec emits nothing, so ``collector``
    reaches only the returned stream and ``config`` is passed on unchanged.

    ``repeat_verdict=False`` makes the stream raise each error as the decoder raises
    it, and not repeat the first one after a seek (``ArchiveStreamImpl._fail``). It is for
    a stream that only a reader's own views read. A read seeks the shared handle when it
    is not already there. Some reads still seek, and one seek is enough to mark the
    stream rewound.
    """
    source, config, backend = _prepared_backend(codec, source, config, collector)
    # Default True: internal/format callers may need to seek the codec stream even when
    # ``config.seekable`` is False (no accelerator/index). Public ``open_stream`` passes
    # the caller's ``seekable=`` explicitly.
    stream_seekable = True if seekable is None else seekable
    return ArchiveStreamImpl(
        lambda: _open_backend(backend, source, params, config),
        translate=backend.translate,
        stamp=stamp,
        lazy=False,
        seekable=stream_seekable,
        rewind_warning=backend.rewind_warning if stream_seekable else None,
        collector=collector if collector is not None else config.collector,
        on_close=on_close,
        repeat_verdict=repeat_verdict,
        checks_content=backend.checks_content,
    )


@dataclass(frozen=True, slots=True)
class OpenedCodec:
    """A codec stream opened without an :class:`ArchiveStream` around it.

    ``translate`` and ``rewind_warning`` are what :func:`open_codec_stream` would have
    put on that stream. The caller builds its own stream around ``stream`` with them.
    """

    stream: BinaryIO
    translate: ExceptionTranslator
    rewind_warning: RewindWarning | None


def open_codec_raw(
    codec: CodecId,
    source: CodecSource,
    *,
    config: StreamConfig = DEFAULT_STREAM_CONFIG,
    params: CodecParams = _DEFAULT_PARAMS,
    collector: DiagnosticCollector | None = None,
) -> OpenedCodec:
    """Open ``codec`` over ``source`` now, for a caller that wraps the result itself.

    :func:`open_codec_stream` returns an :class:`ArchiveStream`. A member backend wraps
    that in its member stream, which then collapses the codec stream away on open. A
    caller that would only do that (a ZIP member) calls this instead and passes
    ``translate`` and ``rewind_warning`` to its own stream: one stream object per
    member, not two. An open failure raises what :func:`open_codec_stream` raises for
    it. ``rewind_warning`` is the codec's, whatever the seek demand: the caller drops it
    for a stream that cannot seek, as :func:`open_codec_stream` does for
    ``seekable=False``.
    """
    source, config, backend = _prepared_backend(codec, source, config, collector)
    try:
        stream = _open_backend(backend, source, params, config)
    except Exception as e:  # noqa: BLE001 - re-raised via the translator
        raise_translated(e, backend.translate)
    return OpenedCodec(
        stream=stream,
        translate=backend.translate,
        rewind_warning=backend.rewind_warning,
    )


def _open_backend(
    backend: CodecBackend,
    source: CodecSource,
    params: CodecParams,
    config: StreamConfig,
) -> BinaryIO:
    """``backend.open``; a detection probe's streams (``probe_read_bound``) ask their
    decoder for exactly what each read asks (:func:`probe_streams`), and the streams
    of a caller that set ``recover_partial_data`` to ``OFF`` do not decode again
    (:func:`redecoding_before_damage`)."""
    with redecoding_before_damage(config.redecode_before_damage):
        if config.probe_read_bound is None:
            stream = backend.open(source, params)
        else:
            with probe_streams():
                stream = backend.open(source, params)
    usage = config.usage
    # A detection probe's decode is not the reader's: ``backends_used`` leaves it out
    # even when a recorder reaches the probe.
    if usage is not None and config.probe_read_bound is None:
        sc = _codec_under(backend.codec, config)
        for kind, name in sc.backend_uses(config):
            usage.note_backend(kind, name, sc.stream_name)
    return stream


def _prepared_backend(
    codec: CodecId,
    source: CodecSource,
    config: StreamConfig,
    collector: DiagnosticCollector | None,
) -> tuple[CodecSource, StreamConfig, CodecBackend]:
    """The source, decoder config and backend that both openers above use."""
    is_stream = not isinstance(source, (str, os.PathLike))
    if is_stream:
        # A seekable stream positioned mid-file gets a clean tell()==0 origin (a
        # SlicingStream view), because codec backends address the source with absolute
        # offsets — the seekable XZ/lzip index, stdlib gzip's rewind — and would
        # otherwise read the wrong bytes. Streams at position 0 pass through unchanged
        # (``dev-docs/topics/detection.md``, Guarantees). Expected to be a
        # no-op for every caller today: ``open_stream`` rebases its source first, and the
        # readers hand in views that start at 0. It stays for a direct caller that does
        # not.
        source = fix_stream_start_position(source)
    # A stored stream decodes nothing, so the config work below would build values
    # nothing reads: ``StoredCodec`` opens its source as is, and its translator and
    # rewind warning ignore the config. ZIP opens one per member, so it is skipped
    # (the collector still reaches the stream below). A path source still runs it.
    if not (is_stream and codec is Codec.STORED):
        config = _decoder_config(codec, source, config, collector)
    return source, config, resolve_codec(codec, config)


def _decoder_config(
    codec: CodecId,
    source: CodecSource,
    config: StreamConfig,
    collector: DiagnosticCollector | None,
) -> StreamConfig:
    """``config`` as :func:`open_codec_stream`'s decoder sees it.

    Carries ``collector``, drops seek demand that a stream source cannot meet, notes
    whether the source can seek, fills the known input size, then lets the codec adjust
    it.
    """
    # One copy for all these adjustments, and none when nothing changes: a ZIP reader
    # opens a codec per member, and each copy of this dataclass is a few microseconds.
    changes: dict[str, Any] = {}
    if collector is not None and config.collector is not collector:
        changes["collector"] = collector
    # ``ZipReaderBase._member_config`` fills ``source_seekable`` and clears ``seekable``
    # by these two rules before it gets here, so a ZIP member's config is copied once:
    # a change to either rule belongs there too. ``restart_points`` needs no rule here:
    # only a random-access reader's outer codec stream sets it, and random access
    # refuses a source that cannot seek before any codec opens.
    source_seekable = isinstance(source, (str, os.PathLike)) or is_seekable(source)
    if config.seekable and not source_seekable:
        # Seek demand on a source that cannot seek cannot be met, and it would make
        # accelerator AUTO pick a decoder that fails at open when it asks the
        # source for ``tell``. No public call arrives here so since 0.9.0: ``open_pipe()``
        # takes no seek demand, and the other openers refuse it on such a source. This
        # covers internal callers.
        changes["seekable"] = False
    if source_seekable != config.source_seekable:
        # Lets accelerator AUTO consider a sequential read (``_rapidgzip_wanted``).
        changes["source_seekable"] = source_seekable
    # Fill the AUTO size gate when the caller did not already supply a known length
    # (path ``stat``, ``SlicingStream.size``, ``BytesIO``, …). Unknown stays ``None``.
    if config.compressed_input_size is None:
        size = source_byte_size(source)
        if size is not None:
            changes["compressed_input_size"] = size
    if config.process_isolation is ProcessIsolation.NATIVE_DECODERS:
        changes["child_stream"] = object()
    if changes:
        config = copy_with(config, **changes)
    # Fill before resolve_codec so the translator and rewind_warning agree with open.
    return _codec_under(codec, config).prepare_config(source, config)
