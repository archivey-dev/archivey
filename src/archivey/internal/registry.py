"""Backend registry: maps each :class:`~archivey.ArchiveFormat` to the
:class:`ReadBackend` class that reads it.

Registration is **unconditional**: every known backend — core and optional alike —
is registered on the registry's first use (:func:`get_registry`), from core's format
table (``internal/format_table.py``); ``import archivey`` imports no reader.
Availability is then derived centrally from the optional dependency's module-or-``None``
sentinel, so the registry can report a tri-state, compositional
:class:`~archivey.types.FormatSupport` (FULL / PARTIAL / NONE) and produce install-hint
errors, rather than silently dropping a format whose dependency is absent (see
``dev-docs/topics/format-support.md``).

Who writes it:

* ``format_table.register_core_backends`` walks core's table: for a module written
  against ``BaseArchiveReader`` it registers the backend class its entry names with
  :meth:`BackendRegistry.register_reader`, and for a format written against
  ``archivey.formats`` it calls ``format_adapter.register_entry``, which builds
  the backend class and registers it the same way;
* ``format_adapter.register_plugin`` (``archivey.formats.register_format``) makes
  an entry of the handler and passes it to the same function, which registers a
  plugin's backend with :meth:`BackendRegistry.register_plugin_backend`, after them;
* ``format_adapter.register_hint`` puts a stand-in for each format that a package of
  its own reads, and that package's backend later takes its place
  (:meth:`BackendRegistry.register_hinted`).

Who reads it: ``detection`` builds its tables from the detection methods (magic,
extensions, content probes), and ``open_archive`` asks
:meth:`BackendRegistry.reader_for_format` for the backend class of the format it
settled on. A call's ``FormatPolicy`` can name a plugin that replaces a built-in
container, or an installed package that reads a format beside the registered reader
(:meth:`BackendRegistry.add_alternative`); that backend is answered in place of the
registered one, and detection never sees it.
"""

from __future__ import annotations

import dataclasses
import functools
import importlib
import os
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from archivey.config import (
    DEFAULT_ARCHIVEY_CONFIG,
    ArchiveyConfig,
    DecoderLimits,
    ProcessIsolation,
)
from archivey.cost import StreamCapability
from archivey.exceptions import (
    ArchiveyUsageError,
    PackageNotInstalledError,
    UnsupportedFeatureError,
)
from archivey.internal.arg_checks import check_bool, check_config
from archivey.internal.base_reader import ReadBackend, RefinementCheck
from archivey.internal.enum_args import normalize_spelling
from archivey.internal.excluded_libraries import (
    NO_EXCLUSIONS,
    LibrariesOff,
    any_provider,
    as_excluded,
    is_excluded_module,
    is_stdlib,
)
from archivey.internal.format_args import coerce_archive_format
from archivey.internal.format_table import (
    container_optional_codecs,
    container_speedup_codecs,
)
from archivey.internal.native_codec import module_installed
from archivey.internal.open_names import (
    OpenName,
    core_names,
    core_spellings,
    is_core_name,
    is_plugin_name,
)
from archivey.internal.probe_verdict import ProbeVerdict
from archivey.internal.providers import CORE_PROVIDER
from archivey.internal.sfx import HitValidator
from archivey.internal.streams.codecs import (
    StreamCodec,
    codec_for_stream_format,
    codec_missing_speedups,
    codec_requirement,
    is_codec_available,
    single_file_codec,
    single_file_codecs,
    stream_codec_for_format,
    stream_codecs,
)
from archivey.internal.streams.codecs.registry import (
    alternative_codecs,
    codec_list_version,
)
from archivey.internal.streams.lazy_optional import warn_import_failed
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    FormatAvailability,
    FormatSupport,
    MagicSignature,
    MissingComponent,
    OptionalLibrary,
    StreamFormat,
    TrailerSignature,
)

if TYPE_CHECKING:
    from archivey.format_policy import FormatPolicy

T = TypeVar("T")


class ContentProbe(Protocol):
    """Callable shape for registry content probes, which answer a
    :data:`~archivey.internal.probe_verdict.ProbeVerdict`.

    ``source_length`` is optional: when detection knows a cheap byte size it is passed
    through so a probe can reject declared framing that cannot fit, or an incomplete
    decode when the whole source is visible. ``read_at`` is an optional bounded read
    facility for probes that follow a self-describing block chain past the peeked
    prefix; absent by default. ``charge_decode(n)`` asks the caller's decode allowance
    for the total ``[0, n)`` of compressed bytes a probe will read and decode past its
    sample (Brotli's chain decode), before it reads them; ``False`` means not covered,
    and the probe keeps its verdict.
    ``isolation`` is the caller's ``process_isolation``: where the probe's trial decode
    runs. ``decoder_limits`` is the caller's :class:`~archivey.config.DecoderLimits`: a trial
    decode whose decoder is over its ``max_decoder_memory`` raises
    ``ResourceLimitError``, which detection reads as "can't tell".
    """

    def __call__(
        self,
        prefix: bytes,
        /,
        *,
        source_length: int | None = None,
        read_at: Callable[[int, int], bytes | None] | None = None,
        charge_decode: Callable[[int], bool] | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
    ) -> ProbeVerdict: ...


__all__ = [
    "BackendRegistry",
    "ContentProbe",
    "MissingComponent",
    "format_availability",
    "get_registry",
    "list_known_formats",
    "list_known_libraries",
    "list_supported_formats",
]


@functools.cache
def _optional(name: str) -> ModuleType | None:
    """Return the named module, or ``None`` when it (the optional extra) is not installed
    or does not import.

    Memoized, because Python has no negative import cache: a *present* module is a
    ``sys.modules`` hit, but a **missing** one re-runs the finders over every
    ``sys.path`` entry on every call — measured at ~46 µs against ~0.6 µs. That cost
    lands on the ``open_archive`` path (``reader_for_format`` -> ``format_availability``
    -> here) and once per format in ``list_supported_formats()``, so an environment that
    skipped an extra pays it repeatedly for an answer that does not change.

    The accepted trade is that a dependency installed into an already-running
    interpreter is not picked up; a caller that needs it to be can call
    ``_optional.cache_clear()``. That is a real difference from ``extension_map()``
    below, which is also cached but *invalidated* — ``register_reader`` drops its cache
    so a registration after first use cannot be missed. Nothing invalidates this one,
    because a registration can happen mid-process and an install cannot. Tests that
    simulate a missing extra replace this function rather than hiding the module, so the
    memo does not leak between them.
    """
    try:
        return importlib.import_module(name)
    except ImportError:
        return None
    except Exception as exc:  # noqa: BLE001 - any import failure means absent
        warn_import_failed(name, exc)
        return None


_last_ordering: tuple[tuple[MagicSignature, ...], list[MagicSignature]] | None = None


def _longer_signatures_first(entries: list[MagicSignature]) -> list[MagicSignature]:
    """``entries`` in their order, except that each one moves ahead of the first
    earlier one it refines: same offset, and its bytes start with that one's bytes.

    Detection asks on every call with the same list, so the last answer is kept: the
    comparison is quadratic, the equality check of the key is not.
    """
    global _last_ordering
    key = tuple(entries)
    last = _last_ordering
    if last is not None and last[0] == key:
        return list(last[1])
    ordered = _order_longer_first(entries)
    _last_ordering = (key, ordered)
    return list(ordered)


def _required_source(backend_cls: type[ReadBackend]) -> StreamCapability:
    """What a source must be able to do for ``backend_cls`` to read it."""
    return (
        StreamCapability.FORWARD_ONLY
        if backend_cls.SUPPORTS_STREAMING_NON_SEEKABLE
        else StreamCapability.SEEKABLE
    )


def _order_longer_first(entries: list[MagicSignature]) -> list[MagicSignature]:
    ordered: list[MagicSignature] = []
    for entry in entries:
        at = next(
            (
                i
                for i, held in enumerate(ordered)
                if held.offset == entry.offset
                and len(entry.magic) > len(held.magic)
                and entry.magic.startswith(held.magic)
            ),
            len(ordered),
        )
        ordered.insert(at, entry)
    return ordered


def _kept(build: Callable[[BackendRegistry], T]) -> Callable[[BackendRegistry], T]:
    """A method whose answer :meth:`BackendRegistry.derived` keeps. Every caller gets the
    same object, and may not change it."""

    @functools.wraps(build)
    def answer(self: BackendRegistry) -> T:
        return self.derived(build, lambda: build(self))

    return answer


class BackendRegistry:
    """Central registry mapping formats to their read backends."""

    def __init__(self) -> None:
        self._readers: dict[ArchiveFormat, type[ReadBackend]] = {}
        # Unique reader classes in registration order (a class may serve several formats).
        self._reader_classes: list[type[ReadBackend]] = []
        # Plugin backends (``archivey.formats.register_format``), kept apart so every
        # detection table lists them after the built-in backends and core's stream
        # codecs (a plugin codec's signatures come after those too, see
        # ``magic_entries``). Detection also tries a plugin format's signatures in a
        # later tier of its own, so a built-in signal wins either way.
        self._plugin_classes: list[type[ReadBackend]] = []
        # What an installed package reads beside the registered reader of the format,
        # by container and package (``FormatPolicy.replace``).
        self._alternatives: dict[tuple[ContainerFormat, str], type[ReadBackend]] = {}
        # The backend of each container in ``format_table.HINTED_FORMATS``: a stand-in
        # that reads nothing, until the package the table names registers its own.
        # Either one is in ``_reader_classes``, so its signatures and extensions, which
        # are the table's, count as archivey's. A content probe is the package's code.
        self._hinted: dict[ContainerFormat, type[ReadBackend]] = {}
        # The codecs a package decodes and core's table keeps the place of
        # (``format_table.CodecEntry.package``), to that package: the names of streams,
        # and of the methods only containers use.
        self._hinted_codecs: dict[StreamFormat | CompressionAlgorithm, str] = {}
        self._method_packages: dict[CompressionAlgorithm, str] = {}
        # A plugin container or stream name to its ``provider=``; one namespace.
        self._providers: dict[str, str | None] = {}
        # The backend with ``RAW_STREAMS``, which reads a bare single-file compressed
        # stream (``.gz``, ``.xz``): those formats have no ``_readers`` entry of their
        # own, so a codec registered later is readable too (``_backend_for``).
        self._raw_stream_backend: type[ReadBackend] | None = None
        # What :meth:`derived` has built from the tables above and the codec list.
        self._derived: dict[object, object] = {}

    def derived(self, key: object, build: Callable[[], T]) -> T:
        """What ``build`` returns, kept under ``key`` until a backend or a codec is
        registered, replaced or removed.

        For the tables detection reads on every open. ``build`` must depend on nothing
        but the registered backends and codecs, and its result is shared, so nobody may
        change it. What a call's ``FormatPolicy`` or an installed package decides is no
        part of it.
        """
        # A registration replaces the dict. A table that another thread began to build
        # before it goes into the old one, and is not seen again. A change of the codec
        # list changes the key instead, with the same effect.
        kept = self._derived
        key = (codec_list_version(), key)
        if key not in kept:
            kept[key] = build()
        return cast("T", kept[key])

    def _tables_changed(self) -> None:
        self._derived = {}

    def register_reader(self, backend_cls: type[ReadBackend]) -> None:
        """Register a built-in backend for each format in its ``FORMATS``.

        A later registration for a format replaces the earlier one.
        """
        if backend_cls not in self._reader_classes:
            self._reader_classes.append(backend_cls)
        for fmt in backend_cls.FORMATS:
            self._readers[fmt] = backend_cls
        if backend_cls.RAW_STREAMS:
            self._raw_stream_backend = backend_cls
        self._tables_changed()

    def register_hinted(self, backend_cls: type[ReadBackend]) -> None:
        """Register the backend of a hinted format: the stand-in first, and the
        package's own in its place."""
        (fmt,) = backend_cls.FORMATS
        held = self._hinted.get(fmt.container)
        if held is not None:
            self._reader_classes[self._reader_classes.index(held)] = backend_cls
        self._hinted[fmt.container] = backend_cls
        self.register_reader(backend_cls)

    def hint_codec(
        self,
        name: StreamFormat | CompressionAlgorithm,
        package: str,
        method: CompressionAlgorithm | None,
    ) -> None:
        """Keep the codec ``name`` for ``package``. ``method`` is what a member's
        ``compression`` calls data it decodes."""
        self._hinted_codecs[name] = package
        if method is not None:
            self._method_packages[method] = package
        if isinstance(name, StreamFormat):
            self._providers[name] = package
        self._tables_changed()

    def hinted_package(
        self, name: ContainerFormat | StreamFormat | CompressionAlgorithm
    ) -> str | None:
        """The distribution archivey keeps ``name`` for (``format_table.HINTED_FORMATS``
        and ``CodecEntry.package``), or ``None``. Its signatures and extensions are
        archivey's own data, whatever is installed."""
        if not isinstance(name, ContainerFormat):
            return self._hinted_codecs.get(name)
        if name not in self._hinted:
            return None
        return self._providers[name]

    def core_probes(self, name: ContainerFormat) -> bool:
        """Whether the content probe of ``name``, a format archivey does not read
        itself, is archivey's own check (``ReadBackend.CORE_PROBES``)."""
        held = self._hinted.get(name)
        return held is not None and held.CORE_PROBES

    def method_package(self, method: CompressionAlgorithm) -> str | None:
        """The distribution whose code decodes ``method``, or ``None`` for a method that
        archivey decodes."""
        return self._method_packages.get(method)

    def _missing_package(
        self, backend_cls: type[ReadBackend]
    ) -> MissingComponent | None:
        """What to install, or what is wrong with it, when ``backend_cls`` is the
        stand-in of a hinted format."""
        if backend_cls.READS_FOR is None:
            return None
        from archivey.internal import autoload

        return autoload.missing_package(
            backend_cls.READS_FOR, backend_cls.FORMATS[0].container
        )

    def _backend_for(self, fmt: ArchiveFormat) -> type[ReadBackend] | None:
        """The backend that reads ``fmt``, or ``None``.

        A registered format first. Else a stream pair, made from the codecs there are
        now: a single compressed file goes to the ``RAW_STREAMS`` backend, and a
        container inside a single-file stream to the backend of the uncompressed
        container, when it is ``STREAM_PAIRS``.
        """
        backend = self._readers.get(fmt)
        if backend is not None or fmt.stream is StreamFormat.UNCOMPRESSED:
            return backend
        if single_file_codec(fmt.stream) is None:
            return None
        if fmt.container is ContainerFormat.RAW_STREAM:
            return self._raw_stream_backend
        base = self._readers.get(
            ArchiveFormat(fmt.container, StreamFormat.UNCOMPRESSED)
        )
        return base if base is not None and base.STREAM_PAIRS else None

    def stream_pair_bases(self) -> list[ArchiveFormat]:
        """The formats read inside each single-file stream (``STREAM_PAIRS``): TAR and
        each sequential plugin format."""
        return [
            fmt
            for cls in (*self._reader_classes, *self._plugin_classes)
            if cls.STREAM_PAIRS
            for fmt in cls.FORMATS
            if self._readers.get(fmt) is cls
        ]

    def stream_pair_extensions(self) -> list[str]:
        """Every ``PAIR_EXTENSIONS`` entry, which a stream's extension follows."""
        return [
            ext
            for cls in (*self._reader_classes, *self._plugin_classes)
            if cls.STREAM_PAIRS
            for ext in cls.PAIR_EXTENSIONS
        ]

    def _known_formats(self) -> list[ArchiveFormat]:
        """Every format a backend reads, in registration order: each backend's own,
        each followed by its stream pairs, built-in backends before plugins."""
        stream_formats = [
            codec.single_file_format
            for codec in single_file_codecs()
            if codec.single_file_format is not None
        ]
        known: dict[ArchiveFormat, None] = {}
        for cls in (*self._reader_classes, *self._plugin_classes):
            if cls.RAW_STREAMS and self._raw_stream_backend is cls:
                known.update(dict.fromkeys(stream_formats))
            for fmt in cls.FORMATS:
                if self._readers.get(fmt) is not cls:
                    continue
                known[fmt] = None
                if cls.STREAM_PAIRS:
                    known.update(
                        dict.fromkeys(
                            ArchiveFormat(fmt.container, raw.stream)
                            for raw in stream_formats
                        )
                    )
        return list(known)

    def knows_name(self, name: ContainerFormat | StreamFormat) -> bool:
        """Whether archivey or a registered plugin has a container (a stream, for a
        :class:`~archivey.StreamFormat`) of this name."""
        return is_core_name(name) or name in self.plugin_names(type(name))

    def knows_unusable_name(self, name: ContainerFormat | StreamFormat) -> bool:
        """Whether an installed package that cannot be used has a format of this name:
        then a call with it says what is wrong with the package."""
        return self._unusable(name) is not None

    def _unusable(
        self, name: ContainerFormat | StreamFormat
    ) -> MissingComponent | None:
        from archivey.internal import autoload

        if self.knows_name(name):
            return None
        why = autoload.why_unusable(name, type(name))
        return why[1] if why is not None and why[0] == name else None

    def plugin_names(self, role: type[OpenName]) -> set[OpenName]:
        """The container or stream names registered beside archivey's constants."""
        names: Iterable[OpenName | None] = (
            (fmt.container for fmt in self._readers)
            if role is ContainerFormat
            else (codec.stream_format for codec in stream_codecs())
        )
        return {n for n in names if n is not None and not is_core_name(n)}

    def provider_of(self, name: OpenName) -> str | None:
        """Who ships the container or stream ``name``: ``"archivey"``, the
        ``provider=`` a plugin was registered with, or ``None`` without one. For a name
        of an installed package that cannot be used, that package."""
        if is_core_name(name):
            return CORE_PROVIDER
        if name in self._providers:
            return self._providers[name]
        if not isinstance(name, (ContainerFormat, StreamFormat)):
            return None
        unusable = self._unusable(name)
        return None if unusable is None else unusable.name

    def set_provider(self, name: OpenName, provider: str | None) -> None:
        self._providers[name] = provider
        self._tables_changed()

    def plugin_libraries(self) -> tuple[str, ...]:
        """The modules the registered plugins declare, in their ``requires`` and
        ``speedups``."""
        from archivey.internal.codec_adapter import PluginCodec

        backends = (*self.plugin_backends(), *self._alternatives.values())
        names = [n for cls in backends for n in cls.REQUIRED_MODULES]
        for codec in (*stream_codecs(), *alternative_codecs().values()):
            # archivey's own codecs of this shape too: their packages have constants.
            if isinstance(codec, PluginCodec):
                names += (*codec.requires, *codec.speedups)
        return tuple(dict.fromkeys(names))

    def check_new_name(self, handler: str, new: ContainerFormat | StreamFormat) -> None:
        """Refuse a name a handler registers when another format goes by it.

        Containers and streams share one namespace, as ``FormatPolicy`` holds both in
        one set. Another spelling does not make a name new: case, ``-`` for ``_`` and a
        constant's own name (``seven_z``) all read as the constant in
        ``ArchiveFormat()`` (``open_names.coerce_name``).
        """
        key = normalize_spelling(new)
        streams = (n for n in self._hinted_codecs if isinstance(n, StreamFormat))
        for kept in (*self._hinted, *streams):
            if normalize_spelling(kept) == key:
                raise ArchiveyUsageError(
                    f"{handler}: archivey keeps the name {kept.value!r} for the package "
                    f"{self._providers[kept]}"
                )
        for role in (ContainerFormat, StreamFormat):
            other = core_spellings(role).get(key)
            if other is not None:
                raise ArchiveyUsageError(
                    f"{handler}: {new!r} is a built-in format's name ({other!r})"
                )
        for role in (ContainerFormat, StreamFormat):
            for taken in self.plugin_names(role):
                if taken == new and role is type(new):
                    from archivey.internal import autoload

                    provider = self.provider_of(taken)
                    by_manifest = provider in autoload.registered_packages()
                    raise ArchiveyUsageError(
                        f"{handler}: {new!r} is already registered"
                        + (
                            f" by the manifest of the installed package {provider}. "
                            "A package with a manifest does not register its format in "
                            "code too."
                            if by_manifest
                            else ""
                        )
                    )
                if normalize_spelling(taken) == key:
                    raise ArchiveyUsageError(
                        f"{handler}: {new!r} is already used by another plugin "
                        f"({taken!r})"
                    )

    def save_builtin_state(self) -> Callable[[], None]:
        """Snapshot the built-in backends; the returned callable restores it, as many
        times as it is called.

        For :func:`_register_core_formats`, which undoes a failed first registration.
        """
        readers = dict(self._readers)
        classes = list(self._reader_classes)
        raw_stream = self._raw_stream_backend

        def restore() -> None:
            # Copies, so the snapshot can be restored again after more registrations.
            self._readers = dict(readers)
            self._reader_classes = list(classes)
            self._raw_stream_backend = raw_stream
            self._tables_changed()

        return restore

    def register_plugin_backend(self, backend_cls: type[ReadBackend]) -> None:
        """Register a plugin's backend after every built-in one (see ``_plugin_classes``)."""
        self._plugin_classes.append(backend_cls)
        for fmt in backend_cls.FORMATS:
            self._readers[fmt] = backend_cls
        self._tables_changed()

    def add_alternative(self, provider: str, backend_cls: type[ReadBackend]) -> None:
        """Keep the backend of ``provider`` for a format that another reader has. Only a
        call whose ``FormatPolicy.replace`` names the package reads with it."""
        self._alternatives[backend_cls.FORMATS[0].container, provider] = backend_cls
        self._tables_changed()

    def alternative(
        self, fmt: ArchiveFormat, provider: str
    ) -> type[ReadBackend] | None:
        """The backend that reads ``fmt`` under ``FormatPolicy(replace={fmt.container:
        provider})``: ``None`` when the registered reader is that package's own, and for
        a stream pair that no reader has (:meth:`_backend_for`), which naming a package
        does not add. For a package that cannot read the format here, a stand-in whose
        open says why."""
        container = fmt.container
        if (
            fmt.stream is not StreamFormat.UNCOMPRESSED
            and self._backend_for(fmt) is None
        ):
            return None
        if self.provider_of(container) == provider:
            return None
        kept = self._alternatives.get((container, provider))
        if kept is not None:
            return kept
        # Imported here: the plugin adapter imports this module.
        from archivey.internal.format_adapter import missing_alternative

        default = self._readers.get(ArchiveFormat(container))
        return missing_alternative(
            container, provider, default is not None and default.STREAM_PAIRS
        )

    def alternative_codec(
        self, stream: StreamFormat, provider: str
    ) -> StreamCodec | None:
        """The codec that ``FormatPolicy(replace={stream: provider})`` decodes with, as
        :meth:`alternative` answers for a container. ``None`` too for a type that no
        codec here has, such as one only an unusable package names: the default lookup
        says why."""
        if single_file_codec(stream) is None or self.provider_of(stream) == provider:
            return None
        kept = alternative_codecs().get((stream, provider))
        if kept is not None:
            return kept
        # Imported here: the plugin adapter imports this module.
        from archivey.internal.codec_adapter import missing_alternative_codec

        return missing_alternative_codec(stream, provider)

    def plugin_backends(self) -> tuple[type[ReadBackend], ...]:
        """The backends of the formats archivey does not read itself: the hinted ones,
        a stand-in included, then those :meth:`register_plugin_backend` registered."""
        return (*self._hinted.values(), *self._plugin_classes)

    def save_plugin_state(self) -> Callable[[], None]:
        """Save what :meth:`register_plugin_backend` and :meth:`register_hinted` write;
        the result restores it, as many times as it is called."""
        readers = dict(self._readers)
        reader_classes = list(self._reader_classes)
        hinted = dict(self._hinted)
        hinted_codecs = dict(self._hinted_codecs)
        method_packages = dict(self._method_packages)
        plugin_classes = list(self._plugin_classes)
        alternatives = dict(self._alternatives)
        providers = dict(self._providers)

        def restore() -> None:
            self._readers = dict(readers)
            self._reader_classes = list(reader_classes)
            self._hinted = dict(hinted)
            self._hinted_codecs = dict(hinted_codecs)
            self._method_packages = dict(method_packages)
            self._plugin_classes = list(plugin_classes)
            self._alternatives = dict(alternatives)
            self._providers = dict(providers)
            self._tables_changed()

        return restore

    # --- detection tables (aggregated from two sources) ----------------------------------
    # The container format backends (`ReadBackend.MAGIC`/`EXTENSIONS`/`CONTENT_PROBES`) and
    # the stream-codec objects (`stream_codecs()`). The detector reads both via these methods,
    # so a new standalone codec is detectable by adding one `StreamCodec` — no edits here.
    # Every open reads most of them, so they are built once (`_kept`).

    @_kept
    def magic_entries(self) -> Sequence[MagicSignature]:
        """All exact magic signals across registered backends and the stream codecs.

        Detection takes the first one that matches. Among the built-in ones a
        signature goes ahead of every shorter one at the same offset that it starts
        with, so a refinement stated as a longer signature (deb's ``!<arch>\\n`` then
        ``debian-binary``, over ar's ``!<arch>\\n``) wins whatever the table order.
        A plugin's signatures, a plugin codec's included, come after all of them and
        take no part in that reordering: a plugin cannot refine a built-in format on
        its own word. Detection holds that rule a second way too, by trying plugin
        formats' signatures in a later tier of their own (``detection.py``). Among the
        plugins the one registered first is asked first, whatever the lengths, and
        among one provider's formats and codecs a longer signature goes ahead as above.
        """
        builtin: list[MagicSignature] = []
        for cls in self._reader_classes:
            builtin.extend(cls.MAGIC)
        for codec in stream_codecs():
            if not self._is_plugin_codec(codec):
                builtin.extend(codec.magic)
        entries = _longer_signatures_first(builtin)
        entries.extend(self._plugin_magic())
        return entries

    def check_new_signatures(
        self, who: str, signatures: Iterable[tuple[int, bytes]]
    ) -> None:
        """Refuse an ``(offset, bytes)`` signature of ``who`` (a handler, or an
        installed package) that another format or codec has."""
        taken = {(sig.offset, sig.magic): sig.format for sig in self.magic_entries()}
        for offset, data in signatures:
            owner = taken.get((offset, data))
            if owner is not None:
                raise ArchiveyUsageError(
                    f"{who}: its signature 0x{data.hex()} at offset {offset} is "
                    f"{owner.display_name}'s"
                )

    def _is_plugin_codec(self, codec: StreamCodec) -> bool:
        name = codec.stream_format
        return is_plugin_name(name) and name not in self._hinted_codecs

    def _plugin_magic(self) -> list[MagicSignature]:
        signatures: list[tuple[OpenName, Iterable[MagicSignature]]] = [
            (cls.FORMATS[0].container, cls.MAGIC) for cls in self._plugin_classes
        ]
        signatures.extend(
            (codec.stream_format, codec.magic)
            for codec in stream_codecs()
            if codec.stream_format is not None and self._is_plugin_codec(codec)
        )
        return self._plugins_in_order(signatures)

    def _plugins_in_order(
        self, signatures: list[tuple[OpenName, Iterable[MagicSignature]]]
    ) -> list[MagicSignature]:
        """The plugins' ``signatures``, each with the name of its format or codec: the
        provider registered first goes first, and among one provider's a longer
        signature goes ahead of what it starts with."""
        # ``_providers`` is in the order of registration, formats and codecs together.
        place = {name: at for at, name in enumerate(self._providers)}
        signatures = sorted(signatures, key=lambda s: place.get(s[0], len(place)))
        by_owner: dict[object, list[MagicSignature]] = {}
        for name, entries in signatures:
            provider = self._providers.get(name)
            # Without a provider nothing says two formats have one owner.
            owner = (name,) if provider is None else provider
            by_owner.setdefault(owner, []).extend(entries)
        return [sig for own in by_owner.values() for sig in _order_longer_first(own)]

    @_kept
    def inner_magic_entries(self) -> Sequence[MagicSignature]:
        """Magic the inner-container probe matches in decoded bytes (``INNER_MAGIC``).

        Built-in backends first, so TAR's ``ustar`` is tried before any plugin's magic.
        Each group is in the order of :meth:`magic_entries` (a longer signature ahead of
        what it starts with), so that a file and its compressed copy are detected as the
        same format.
        """
        builtin: list[MagicSignature] = []
        for cls in self._reader_classes:
            builtin.extend(cls.INNER_MAGIC)
        entries = _order_longer_first(builtin)
        entries.extend(
            self._plugins_in_order(
                [
                    (cls.FORMATS[0].container, cls.INNER_MAGIC)
                    for cls in self._plugin_classes
                ]
            )
        )
        return entries

    @_kept
    def magic_prefix_walks(
        self,
    ) -> Sequence[tuple[ArchiveFormat, Callable[[bytes], bool]]]:
        """(format, walk) pairs for magic that may sit behind a format's own prefix frames.

        ``walk(prefix)`` answers "is my exact magic in there, behind structural frames I
        define?" — today zstd and LZ4, whose skippable frames may precede the first real
        frame. Declared on the codec like every other detection signal, so the detector
        stays format-agnostic; a hit is reported as the exact magic match it is.
        """
        return [
            (codec.single_file_format, codec.magic_behind_prefix)
            for codec in single_file_codecs()
            if codec.walks_magic_prefix and codec.single_file_format is not None
        ]

    @_kept
    def header_checks(self) -> Sequence[tuple[ArchiveFormat, Callable[[bytes], bool]]]:
        """(format, check) pairs for formats whose first block checks itself.

        ``check(prefix)`` answers "does the source open with my header?" for a format
        with no magic but a self-checking header (``ReadBackend.HEADER_CHECKS``; today
        TAR, by its header checksum). Built-in backends first, then plugins, then the
        stream codecs that declare a :meth:`StreamCodec.header_check` (uuencode and
        base64, whose first lines prove the format without a magic).
        """
        checks: list[tuple[ArchiveFormat, Callable[[bytes], bool]]] = []
        for cls in (*self._reader_classes, *self._plugin_classes):
            checks.extend(cls.HEADER_CHECKS)
        checks.extend(
            (codec.single_file_format, codec.header_check)
            for codec in single_file_codecs()
            if codec.checks_header and codec.single_file_format is not None
        )
        return checks

    def sfx_magic_entries(self) -> list[MagicSignature]:
        """Magic the SFX scan hunts for behind an executable stub.

        Only the backends that can ship as a self-extracting archive declare any
        (``ReadBackend.SFX_MAGIC``); the stream codecs never do, since a stub plus a
        bare compressed stream is not a thing anyone produces.
        """
        entries: list[MagicSignature] = []
        for cls in self._reader_classes:
            entries.extend(cls.SFX_MAGIC)
        return entries

    def sfx_hit_validators(
        self,
    ) -> dict[ArchiveFormat, HitValidator]:
        """Format-owned checks the SFX scan calls on a candidate-relative view.

        Collected from ``ReadBackend.SFX_HIT_VALIDATOR`` next to ``SFX_MAGIC``. A
        missing validator means a needle match is enough. Each format that reads a
        prefixed archive supplies one, so ``detection.py`` parses none of them.
        """
        mapping: dict[ArchiveFormat, HitValidator] = {}
        for cls in self._reader_classes:
            validator = cls.SFX_HIT_VALIDATOR
            if validator is None:
                continue
            for sig in cls.SFX_MAGIC:
                mapping[sig.format] = validator
        return mapping

    def script_payload_entries(
        self,
    ) -> tuple[list[MagicSignature], dict[ArchiveFormat, HitValidator]]:
        """The compressed streams the SFX scan also looks for behind a ``#!`` script,
        and their header checks.

        From the single-file codecs that set ``script_payload_check``: a shell
        installer carries a compressed TAR, and the inner-container probe then names
        the TAR. Only for a script: an executable stub never carries a bare stream.
        """
        entries: list[MagicSignature] = []
        validators: dict[ArchiveFormat, HitValidator] = {}
        for codec in single_file_codecs():
            check = codec.script_payload_check
            fmt = codec.single_file_format
            if check is None or fmt is None:
                continue
            for sig in codec.magic:
                entries.append(MagicSignature(sig.offset, sig.magic, fmt))
            validators[fmt] = check
        return entries, validators

    def sfx_parser_scanned_formats(self) -> frozenset[ArchiveFormat]:
        """Formats whose parser runs its own capped SFX scan.

        Collected from ``ReadBackend.SFX_PARSER_SCANS``. The detector applies the
        rejection cap to these formats only.
        """
        return frozenset(
            sig.format
            for cls in self._reader_classes
            if cls.SFX_PARSER_SCANS
            for sig in cls.SFX_MAGIC
        )

    @_kept
    def magic_refinements(
        self,
    ) -> Mapping[ArchiveFormat, Sequence[tuple[ArchiveFormat, RefinementCheck | None]]]:
        """For a format whose magic matched, the narrower formats that may claim the
        file instead, with each one's check (``ReadBackend.MAGIC_REFINEMENTS``)."""
        refinements: dict[
            ArchiveFormat, list[tuple[ArchiveFormat, RefinementCheck | None]]
        ] = {}
        for cls in (*self._reader_classes, *self._plugin_classes):
            for base, check in cls.MAGIC_REFINEMENTS:
                refinements.setdefault(base, []).append((cls.FORMATS[0], check))
        return refinements

    @_kept
    def trailer_entries(self) -> Sequence[TrailerSignature]:
        """Trailer magic declared by registered backends.

        Exact magic at the start of a fixed-length block at EOF. The detector
        reads that block only on a cheap seek, and a hit outranks a near-magic
        format the trailer lists in ``preempts``.
        """
        entries: list[TrailerSignature] = []
        for cls in self._reader_classes:
            entries.extend(cls.TRAILER)
        return entries

    def trailer_can_preempt(self, format: ArchiveFormat) -> bool:
        """Whether a source whose start names ``format`` may be another format by its
        trailer, which detection cannot read from a pipe."""
        return any(format in entry.preempts for entry in self.trailer_entries())

    @_kept
    def content_probes(
        self,
    ) -> Sequence[tuple[ArchiveFormat, ContentProbe]]:
        """(format, probe) pairs for formats recognized by a content probe.

        Drawn from the backends and from the stream codecs that override the no-op base
        content probe (Brotli, which has no magic; zlib, whose 2-byte header is too
        unspecific to trust on its own; LZMA Alone, whose properties byte is similarly
        too weak for exact magic). Probes accept ``prefix`` and optional
        ``source_length=``. A package's come last, also when it fills a hinted
        format's place, so installing one changes no format archivey recognises.
        """
        probes: list[tuple[ArchiveFormat, ContentProbe]] = []
        packaged = [cls for cls in self._hinted.values() if not cls.CORE_PROBES]
        for cls in self._reader_classes:
            if cls not in packaged:
                probes.extend(cls.CONTENT_PROBES)
        for codec in single_file_codecs():
            if codec.probes_content and codec.single_file_format is not None:
                probes.append((codec.single_file_format, codec.content_probe))
        for cls in (*packaged, *self._plugin_classes):
            probes.extend(cls.CONTENT_PROBES)
        return probes

    @_kept
    def extension_map(self) -> Mapping[str, ArchiveFormat]:
        """The merged ``extension -> format`` map across backends and the stream codecs."""
        merged: dict[str, ArchiveFormat] = {}
        codecs = single_file_codecs()
        for cls in self._reader_classes:
            merged.update(self._extensions_of(cls, codecs))
        for codec in codecs:
            if codec.single_file_format is not None:
                for ext in codec.extensions:
                    merged[ext] = codec.single_file_format
        for cls in self._plugin_classes:
            # Registration refuses an extension already in the map, so a plugin
            # never overwrites a built-in entry here.
            merged.update(self._extensions_of(cls, codecs))
        return merged

    @staticmethod
    def _extensions_of(
        backend: type[ReadBackend], codecs: tuple[StreamCodec, ...]
    ) -> dict[str, ArchiveFormat]:
        """``backend.EXTENSIONS``, and for a ``STREAM_PAIRS`` backend each of its
        ``PAIR_EXTENSIONS`` followed by each codec's (``.tar.gz``, ``.cpio.br``)."""
        if not backend.STREAM_PAIRS:
            return dict(backend.EXTENSIONS)
        extensions: dict[str, ArchiveFormat] = {}
        for ext in backend.PAIR_EXTENSIONS:
            fmt = backend.EXTENSIONS.get(ext)
            assert fmt is not None, (
                f"{backend.__name__}.PAIR_EXTENSIONS has {ext!r}, which is not an "
                "EXTENSIONS key"
            )
            for codec in codecs:
                if codec.stream_format is None:
                    continue
                pair = ArchiveFormat(fmt.container, codec.stream_format)
                for codec_ext in codec.extensions:
                    extensions[f"{ext}{codec_ext}"] = pair
        # The backend's own spellings last, so a short alias it lists (``.tgz``) is
        # never overwritten.
        extensions.update(backend.EXTENSIONS)
        return extensions

    # --- availability --------------------------------------------------------------------

    @staticmethod
    def _needed_modules(backend_cls: type[ReadBackend]) -> tuple[str, ...]:
        """The modules ``backend_cls`` needs to read: its ``OPTIONAL_DEPENDENCY``, then
        its ``REQUIRED_MODULES``."""
        dep = backend_cls.OPTIONAL_DEPENDENCY
        return (*((dep,) if dep is not None else ()), *backend_cls.REQUIRED_MODULES)

    def _missing_dependency(
        self, backend_cls: type[ReadBackend], excluded: LibrariesOff
    ) -> str | None:
        """The first module the backend needs that does not import, or that
        ``excluded`` turns off, else ``None``. An excluded one is not imported.

        Nor is any that an installed package's backend needs: it may be the package's
        own, and the call may bar the package. One that is there and does not import is
        reported by the open (``_PluginBackend.handler_for_open``)."""
        for name in self._needed_modules(backend_cls):
            if is_excluded_module(name, excluded):
                return name
            if backend_cls.PROVIDER is not None:
                if not module_installed(name):
                    return name
            elif _optional(name) is None:
                return name
        return None

    def format_availability(
        self,
        fmt: ArchiveFormat,
        *,
        check_programs: bool = False,
        excluded: LibrariesOff = NO_EXCLUSIONS,
        replacement: type[ReadBackend] | None = None,
        chosen_codec: StreamCodec | None = None,
        config: ArchiveyConfig = DEFAULT_ARCHIVEY_CONFIG,
    ) -> FormatAvailability:
        """Compute the tri-state support of ``fmt`` compositionally
        (see ``dev-docs/topics/format-support.md``).

        ``check_programs`` also asks the backend for missing external programs
        (``ReadBackend.missing_programs``), which can run them to identify them. Only
        the public query sets it: a missing program never makes a format ``NONE``, so
        the open path and ``list_supported_formats`` get the same answer without it.

        ``excluded`` and ``replacement`` are a call's ``FormatPolicy`` answers: the
        packages it turns off, which count as absent, and the plugin that reads ``fmt``
        in place of the registered backend (``FormatPolicy._replacement_for``).
        ``chosen_codec`` is one more, what decodes the stream around the whole file in
        place of the registered codec (``FormatPolicy._codec_for``). ``config`` is
        handed to ``missing_programs``, for a setting that names the
        program to run (``RarOptions.unrar_path``).
        """
        if replacement is not None:
            return self._backend_availability(
                fmt,
                replacement,
                check_programs=check_programs,
                member_codecs=False,
                excluded=excluded,
                config=config,
                chosen_codec=chosen_codec,
            )
        backend_cls = self._backend_for(fmt)
        if backend_cls is None:
            # No backend, so no source shape to report: the SEEKABLE default stands as
            # the conservative answer. An installed package that cannot be used may
            # have the name, and then says why.
            missing = tuple(
                component
                for name in (fmt.container, fmt.stream)
                if (component := self._unusable(name)) is not None
            )
            return FormatAvailability(fmt, FormatSupport.NONE, missing)
        return self._backend_availability(
            fmt,
            backend_cls,
            check_programs=check_programs,
            member_codecs=True,
            excluded=excluded,
            config=config,
            chosen_codec=chosen_codec,
        )

    def _unavailable(
        self,
        fmt: ArchiveFormat,
        backend_cls: type[ReadBackend],
        excluded: LibrariesOff,
        chosen_codec: StreamCodec | None,
    ) -> FormatAvailability | None:
        """The ``NONE`` answer when ``backend_cls`` cannot read ``fmt`` here at all, else
        ``None``. The part of :meth:`_backend_availability` that an open needs."""
        # Derived from the flag open_archive() itself enforces, so the queryable answer
        # cannot drift from the enforced one. Reported on every path below, including the
        # unavailable ones — whether a format needs to seek does not depend on whether
        # its dependency happens to be installed.
        required_source = _required_source(backend_cls)

        if not backend_cls.READ_IMPLEMENTED:
            # Recognised, not readable. An empty ``missing`` is the answer: there
            # is nothing to install, and open raises UnsupportedFeatureError
            # before the seekability check. ``required_source`` is still the
            # flag, which is what the spool recipe branches on.
            return FormatAvailability(fmt, FormatSupport.NONE, (), required_source)

        package = self._missing_package(backend_cls)
        if package is not None:
            return FormatAvailability(
                fmt, FormatSupport.NONE, (package,), required_source
            )

        dep = self._missing_dependency(backend_cls, excluded)
        if dep is not None:
            hint = backend_cls.INSTALL_HINT or f"install {dep}"
            return FormatAvailability(
                fmt,
                FormatSupport.NONE,
                (
                    as_excluded(MissingComponent(dep, hint))
                    if is_excluded_module(dep, excluded)
                    else MissingComponent(dep, hint),
                ),
                required_source,
            )

        # The format's own stream codec — a bare single-file compressor's sole codec, or
        # the outer codec of a compressed tar (`tar.<codec>`). With it missing the archive
        # cannot even be listed, so the format is NONE (the single-codec rule in
        # ``dev-docs/topics/format-support.md``), not PARTIAL.
        if fmt.stream != StreamFormat.UNCOMPRESSED:
            stream_codec = codec_for_stream_format(fmt.stream)
            if not (
                is_codec_available(stream_codec, excluded)
                if chosen_codec is None
                else chosen_codec.available(excluded)
            ):
                requirement = (
                    codec_requirement(stream_codec, excluded)
                    if chosen_codec is None
                    else chosen_codec.requirement_under(excluded)
                )
                assert requirement is not None  # an optional codec always declares one
                return FormatAvailability(
                    fmt, FormatSupport.NONE, (requirement,), required_source
                )
        return None

    def _backend_availability(
        self,
        fmt: ArchiveFormat,
        backend_cls: type[ReadBackend],
        *,
        check_programs: bool,
        member_codecs: bool,
        excluded: LibrariesOff,
        config: ArchiveyConfig,
        chosen_codec: StreamCodec | None,
    ) -> FormatAvailability:
        """The support of ``fmt`` when ``backend_cls`` reads it.

        ``member_codecs`` folds in the optional member codecs the built-in reader of
        the container can use; a replacement plugin decodes its members its own way,
        so only its own ``requires`` count. A package in ``excluded`` counts as
        absent, with the policy as its ``reason``.
        """

        unavailable = self._unavailable(fmt, backend_cls, excluded, chosen_codec)
        if unavailable is not None:
            return unavailable
        required_source = _required_source(backend_cls)

        # Backend + stream codec usable; fold in the optional *member* codecs the
        # container can use. A multi-codec container missing some still opens -> PARTIAL.
        missing: list[MissingComponent] = []
        for codec in container_optional_codecs(fmt.container) if member_codecs else ():
            if not is_codec_available(codec, excluded):
                requirement = codec_requirement(codec, excluded)
                assert requirement is not None  # an optional codec always declares one
                _add_missing(missing, requirement)
        if check_programs:
            missing.extend(backend_cls.missing_programs(config))

        faster_with = self._missing_speedups(
            fmt, member_codecs, excluded, config, chosen_codec
        )
        if not missing:
            return FormatAvailability(
                fmt, FormatSupport.FULL, (), required_source, faster_with
            )
        return FormatAvailability(
            fmt, FormatSupport.PARTIAL, tuple(missing), required_source, faster_with
        )

    @staticmethod
    def _missing_speedups(
        fmt: ArchiveFormat,
        member_codecs: bool,
        excluded: LibrariesOff,
        config: ArchiveyConfig,
        chosen_codec: StreamCodec | None,
    ) -> tuple[MissingComponent, ...]:
        """``FormatAvailability.faster_with`` for a readable ``fmt``: the absent
        speed-up packages of its stream codec and, with ``member_codecs``, of the
        member codecs its built-in reader uses, that ``config`` would use if they were
        installed. Each package once, first seen first."""
        missing: list[MissingComponent] = []
        if fmt.stream != StreamFormat.UNCOMPRESSED:
            outer = chosen_codec or stream_codec_for_format(fmt.stream)
            missing.extend(outer.missing_speedups(excluded, config))
        for codec in container_speedup_codecs(fmt.container) if member_codecs else ():
            missing.extend(codec_missing_speedups(codec, excluded, config))
        found: dict[str, MissingComponent] = {}
        for component in missing:
            found.setdefault(str(component.name), component)
        return tuple(found.values())

    # --- selection -----------------------------------------------------------------------

    def unread_format_message(self, fmt: ArchiveFormat) -> str | None:
        """The refusal text for a format that is recognised but not read, else ``None``.

        ``open_archive`` raises it with the archive name before it asks for a reader;
        ``reader_for_format`` raises the same text for a direct caller.
        """
        backend_cls = self._backend_for(fmt)
        if backend_cls is None or backend_cls.READ_IMPLEMENTED:
            return None
        return (
            backend_cls.UNSUPPORTED_MESSAGE
            or f"Reading {fmt.display_name} is not supported."
        )

    def needs_seekable_source(self, fmt: ArchiveFormat) -> bool:
        """Whether ``fmt`` cannot be read from a non-seekable source in either mode.

        ``format_availability(fmt).required_source`` for a registered format, which is
        read from the backend class, never from its optional package, so the answer
        is the same whether or not that package imports. ``open_archive`` refuses a
        read-once source with it before ``reader_for_format``, so a pipe is not told to
        install a package it still could not be read with. ``False`` for a format with
        no backend: ``reader_for_format`` names that absence instead.
        """
        backend = self._backend_for(fmt)
        if backend is None:
            return False
        # One derivation of the flag, shared with ``format_availability``, so the
        # refusal and the queryable ``required_source`` cannot drift apart.
        return _required_source(backend) is StreamCapability.SEEKABLE

    def needs_excluded_package(
        self, fmt: ArchiveFormat, excluded: LibrariesOff
    ) -> bool:
        """Whether the backend registered for ``fmt`` needs a module ``excluded`` turns
        off: its ``OPTIONAL_DEPENDENCY`` or one of its ``REQUIRED_MODULES``."""
        backend = self._backend_for(fmt)
        if backend is None or not excluded:
            return False
        return any(
            is_excluded_module(name, excluded) for name in self._needed_modules(backend)
        )

    def registered_reader(self, fmt: ArchiveFormat) -> type[ReadBackend] | None:
        """The backend class registered for ``fmt``, without the availability check.

        Its class attributes (``SUPPORTS_PASSWORD``, ``USES_ENCODING``, ...) are
        readable whether or not its optional package imports. ``None`` when no backend
        is registered. Use ``reader_for_format`` to get a class that can open.
        """
        return self._backend_for(fmt)

    def reader_for_format(
        self,
        fmt: ArchiveFormat,
        *,
        replacement: type[ReadBackend] | None = None,
        chosen_codec: StreamCodec | None = None,
        excluded: LibrariesOff = NO_EXCLUSIONS,
    ) -> type[ReadBackend]:
        """The backend class that opens ``fmt``: ``replacement``'s, else the registered
        one.

        ``replacement`` is what ``FormatPolicy._replacement_for(fmt)`` answered for the
        caller's policy; ``None`` asks for the registered backend. Raises when that
        backend cannot read here: ``UnsupportedFeatureError`` for no backend or a
        recognised-only format, ``PackageNotInstalledError`` for a missing package, a
        replacement plugin's ``requires`` included, and one in ``excluded`` (the
        caller's ``FormatPolicy._libraries_off``). The caller has already refused a
        format the policy does not allow. ``chosen_codec`` is as for
        :meth:`format_availability`.
        """
        if replacement is not None:
            # Imported here: the plugin adapter imports this module.
            from archivey.internal.format_adapter import replacement_name

            availability = self.format_availability(
                fmt,
                excluded=excluded,
                replacement=replacement,
                chosen_codec=chosen_codec,
            )
            if availability.support is FormatSupport.NONE:
                hints = "; ".join(
                    f"{m.name} ({m.advice})" for m in availability.missing
                )
                raise PackageNotInstalledError(
                    f"Format {fmt.display_name} is read by "
                    f"{replacement_name(replacement)} "
                    f"(ArchiveyConfig.formats.replace), which is not available: "
                    f"missing {hints}",
                    missing=availability.missing,
                    source_format=fmt,
                )
            return replacement
        backend = self._backend_for(fmt)
        if backend is not None:
            # What :meth:`format_availability` answers beside this (the missing member
            # codecs and speed-ups) refuses no open.
            availability = self._unavailable(fmt, backend, excluded, chosen_codec)
        else:
            availability = self.format_availability(fmt, excluded=excluded)
        if availability is not None:
            if backend is None and not availability.missing:
                raise UnsupportedFeatureError(
                    f"No read backend registered for format {fmt.display_name}",
                    source_format=fmt,
                )
            unread_message = self.unread_format_message(fmt)
            if unread_message is not None:
                raise UnsupportedFeatureError(unread_message, source_format=fmt)
            hints = "; ".join(f"{m.name} ({m.advice})" for m in availability.missing)
            raise PackageNotInstalledError(
                f"Format {fmt.display_name} is not available: missing {hints}",
                missing=availability.missing,
                source_format=fmt,
            )
        assert backend is not None  # ``format_availability`` answers NONE otherwise
        return backend

    # --- queries -------------------------------------------------------------------------

    def list_known_formats(self) -> list[ArchiveFormat]:
        """Every format the registry knows, including those with support NONE."""
        return self._known_formats()

    def list_supported_formats(
        self, policy: FormatPolicy | None = None
    ) -> list[ArchiveFormat]:
        """Formats readable now — support FULL or PARTIAL (NONE excluded) — under
        ``policy``'s excluded libraries and replacements when one is given."""
        if policy is None:
            return [
                fmt
                for fmt in self._known_formats()
                if self.format_availability(fmt).support is not FormatSupport.NONE
            ]
        return [
            fmt
            for fmt in self._known_formats()
            if self.format_availability(
                fmt,
                excluded=any_provider(policy._libraries_off),
                replacement=policy._replacement_for(fmt),
                chosen_codec=policy._codec_for(fmt.stream),
            ).support
            is not FormatSupport.NONE
        ]


# The process-wide registry. Core's own formats register on first use, from core's
# format table (:func:`get_registry`); a plugin registers when ``register_format`` or
# ``register_codec`` is called, which may be mid-process. Nothing unregisters, except
# ``format_adapter.registration_scope``, which tests use to undo plugin and codec
# registrations.
_registry = BackendRegistry()

# Core's formats are registered once: not yet, under way (on the thread that holds
# ``_core_lock``), or done. ``_core_lock`` is reentrant because registering imports
# reader and codec modules, and a codec module calls :func:`get_registry` when it
# registers; that call gets the registry as it stands.
_CORE_NOT_LOADED, _CORE_LOADING, _CORE_LOADED = range(3)
_core_state = _CORE_NOT_LOADED
_core_lock = threading.RLock()

# What the registry and the spellings held before the first attempt to register core,
# taken once. Every attempt starts from it, so a retry starts clean even when the undo
# of an earlier attempt was itself cut short (a second Ctrl-C).
_before_core: tuple[tuple[Callable[[], None], ...], dict[str, ArchiveFormat]] | None = (
    None
)


def _add_missing(missing: list[MissingComponent], part: MissingComponent) -> None:
    """Add ``part`` to ``missing``, or to the entry already there for the same package:
    one package can bring several of a container's codecs. The one entry names all that
    they unlock. When the commands differ, as when each codec needs a library of its own
    besides the package, the entry's command installs the words of both."""
    for index, entry in enumerate(missing):
        if (entry.name, entry.reason) == (part.name, part.reason):
            words = [*entry.install_hint.split(), *part.install_hint.split()]
            missing[index] = dataclasses.replace(
                entry,
                install_hint=" ".join(dict.fromkeys(words)),
                unlocks=entry.unlocks + part.unlocks,
            )
            return
    missing.append(part)


def registration_lock() -> threading.RLock:
    """The lock a call that registers a format, a codec or a package holds: the one core
    registers under, which a fork waits for (:func:`_hold_core_lock_for_fork`)."""
    return _core_lock


def _core_lock_holds() -> int:
    """How many times this thread holds ``_core_lock`` (0 when another thread does).
    ``RLock._recursion_count`` is in CPython and PyPy from 3.11, but not typed."""
    return cast("Any", _core_lock)._recursion_count()


def _hold_core_lock_for_fork() -> None:
    """``os.fork``'s ``before`` hook: take ``_core_lock``, also when interrupted.

    ``os.fork()`` ignores an exception from this hook and forks anyway, so an interrupt
    that left the lock untaken would give the child a copy held by a thread it does
    not have, and its first open would wait forever. The interrupt is lost either
    way, since ``os.fork()`` discards it. An interrupt can also arrive just after
    ``acquire()`` has taken the lock; the hold count tells that case apart, so the
    lock is taken exactly once (``after_in_parent`` releases it once).

    Two instants stay open, because Python code cannot hold signals off its own
    bytecode: an interrupt before the ``try`` is entered, and a second one while the
    ``except`` clause handles the first. Either can leave the lock untaken.
    """
    count: int | None = None
    while True:
        try:
            if count is None:
                count = _core_lock_holds()
            _core_lock.acquire()
        except BaseException:  # noqa: BLE001 - see the docstring
            if count is not None and _core_lock_holds() > count:
                return
            continue
        return


# A fork while another thread registers would copy the lock held by a thread the child
# does not have, and the child's first open would wait on it forever. So a fork waits
# until registration has finished or been undone, and the child gets the lock free.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_hold_core_lock_for_fork,
        after_in_parent=_core_lock.release,
        after_in_child=_core_lock.release,
    )


def _restore_before_core() -> None:
    """Put the registry, what is known of the installed plugin packages, and the
    spellings back to :data:`_before_core`."""
    from archivey.internal import format_args

    assert _before_core is not None
    restores, spellings = _before_core
    for restore in restores:
        restore()
    format_args._plugin_spellings.clear()
    format_args._plugin_spellings.update(spellings)


def _register_core_formats() -> None:
    """Register core's own formats, once (``format_table.register_core_backends``),
    then those of the installed plugin packages (``autoload.register_installed``).

    Another thread that asks meanwhile waits for the lock, so it never sees a registry
    with part of core in it. An attempt that fails part way (an import error, or
    ``KeyboardInterrupt`` during the first open) is undone: the registry's built-in
    backends and the registered spellings go back to what they were, and the state to
    not loaded, so the next call starts over. Each attempt also starts by putting them
    back, so a retry starts clean even if an undo was cut short. The state is set in
    a ``finally``, so no interrupt can leave it at loading once this frame is gone.
    """
    global _core_state, _before_core
    with _core_lock:
        if _core_state != _CORE_NOT_LOADED:
            return
        from archivey.internal import autoload, format_args
        from archivey.internal.format_table import register_core_backends
        from archivey.internal.streams.codecs.registry import save_codec_state

        loaded = False
        try:
            _core_state = _CORE_LOADING
            if _before_core is None:
                _before_core = (
                    (
                        # In this order: the first writes ``_readers`` whole too.
                        _registry.save_plugin_state(),
                        _registry.save_builtin_state(),
                        save_codec_state(),
                        autoload.save(switch=False),
                    ),
                    dict(format_args._plugin_spellings),
                )
            else:
                _restore_before_core()
            try:
                register_core_backends(_registry)
                autoload.register_installed(_registry)
                loaded = True
            finally:
                if not loaded:
                    _restore_before_core()
        finally:
            _core_state = _CORE_LOADED if loaded else _CORE_NOT_LOADED


def get_registry() -> BackendRegistry:
    """The process-wide :class:`BackendRegistry`, with core's own formats and those of
    the installed plugin packages registered.

    The first call registers core's table and imports only the reader modules written
    against ``BaseArchiveReader``; a handler module loads on the first open, probe or
    check of its format. Of an installed package it reads the manifest and imports
    nothing. ``import archivey`` imports no reader module
    (``tests/test_import_cost.py``).
    """
    if _core_state != _CORE_LOADED:
        _register_core_formats()
    return _registry


def format_availability(
    fmt: ArchiveFormat | str,
    *,
    check_programs: bool = True,
    config: ArchiveyConfig | None = None,
) -> FormatAvailability:
    """Public query: the tri-state support level of ``fmt`` and its missing components.

    ``fmt`` is an :class:`~archivey.ArchiveFormat` — the ``(container, stream)`` pair —
    or that format spelled as a string, such as ``"zip"`` or ``"tar.gz"``. Anything
    else, a :class:`~archivey.StreamFormat` or a :class:`~archivey.ContainerFormat`
    included, raises :class:`~archivey.ArchiveyUsageError` rather than answering: each
    is half of the pair, not a format.

    RAR is ``PARTIAL``, with ``unrar`` in ``missing``, when no RARLAB ``unrar`` or
    ``rar`` 6.0 or later is on ``PATH``: it still opens and lists, and stored members
    read. To find out, the first call runs each candidate once to read its banner, for
    at most 10 seconds each; the answer is cached per binary.
    It describes the default ``RarOptions.decompressor`` (``AUTO``).
    ``check_programs=False`` runs no program: missing programs are then not counted,
    and RAR reports as it would with ``unrar`` installed.

    Without ``config`` the answer is what this environment provides. With it, three
    fields of ``config.formats`` change it, and no other field of ``config.formats``: a
    package that ``exclude_libraries`` lists or ``only_libraries`` leaves out counts as
    absent, listed in ``missing`` with the policy as its ``reason``, and a container in
    ``replace`` is answered for the plugin that reads it, whose ``requires`` count as a
    registered plugin's do. With ``check_programs=True``, ``RarOptions.unrar_path`` in
    ``config.format_options`` changes it too: it picks the ``unrar`` binary to look
    for. ``unar_path`` and ``decompressor`` do not. Whether the format may open is another question,
    answered by ``config.formats.allows(fmt)``; a caller needs both.
    """
    # Anything that is not a format is refused here: a StreamFormat, a ContainerFormat
    # or a stray string would otherwise reach the method and fail with an untranslated
    # AttributeError, where the caller should get an ArchiveyUsageError that names the
    # pairs. The check is here rather than on
    # the method so internal callers, which hold an ArchiveFormat by construction, keep
    # the plain lookup.
    resolved = coerce_archive_format(
        fmt, call="format_availability()", allow_none=False
    )
    check_config(config, call="format_availability(config=…)")
    check_bool(check_programs, call="format_availability(check_programs=…)")
    if config is None:
        return get_registry().format_availability(
            resolved, check_programs=check_programs
        )
    policy = config.formats
    return get_registry().format_availability(
        resolved,
        check_programs=check_programs,
        excluded=any_provider(policy._libraries_off),
        replacement=policy._replacement_for(resolved),
        chosen_codec=policy._codec_for(resolved.stream),
        config=config,
    )


def list_supported_formats(
    *, config: ArchiveyConfig | None = None
) -> list[ArchiveFormat]:
    """Public query: formats readable now (support FULL or PARTIAL).

    With ``config``, the formats whose :func:`format_availability` under that config is
    FULL or PARTIAL. It does not filter by ``config.formats.allows()``: the formats a
    call may open are ``[f for f in list_supported_formats(config=cfg) if
    cfg.formats.allows(f)]``.
    """
    check_config(config, call="list_supported_formats(config=…)")
    return get_registry().list_supported_formats(
        None if config is None else config.formats
    )


def list_known_libraries() -> list[OptionalLibrary]:
    """Public query: every package that archivey or a registered plugin may decode
    with, installed or not.

    The :class:`~archivey.types.OptionalLibrary` constants, then the packages the
    plugins name in ``requires`` and ``speedups``. ``FormatPolicy(exclude_libraries=)``
    and ``only_libraries=`` take any of them.
    """
    libraries = list(core_names(OptionalLibrary))
    for module in get_registry().plugin_libraries():
        if not is_stdlib(module) and not is_excluded_module(module, libraries):
            libraries.append(OptionalLibrary(module))
    return libraries


def list_known_formats() -> list[ArchiveFormat]:
    """Public query: every format the registry knows, including support NONE."""
    return get_registry().list_known_formats()
