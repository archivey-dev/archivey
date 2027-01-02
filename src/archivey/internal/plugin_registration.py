"""Registration of formats written against ``archivey.formats``: step 1 of the three
steps in ``format_adapter``.

An entry (:class:`~archivey.internal.format_table.HandlerEntry`) describes the format as
data. It comes from a handler class (:func:`entry_of`, for ``register_format()``), from
an installed package's manifest (:func:`register_found`, :func:`register_alternative`),
or from core's hint table (:func:`register_hint`). :func:`_backend_class` makes one
:class:`ReadBackend` subclass from it, which imports the handler on the first open of
the format and then builds the adapter that reads it. This module also checks a handler
(:func:`_check_plugin`), makes the class for a ``FormatPolicy(replace=…)`` entry
(:func:`replacement_backend`), and holds a plugin's probes to what detection promises
(:func:`prefix_probe`). ``codec_adapter`` registers a
:class:`~archivey.formats.CodecHandler`, with helpers from here.
"""

from __future__ import annotations

import functools
import inspect
import logging
import sys
from collections.abc import (
    Callable,
    Generator,
    Iterable,
)
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, ClassVar, ParamSpec, TypeVar, cast

from archivey.config import DecoderLimits, ProcessIsolation
from archivey.detection_cost import BALANCED_BUDGET
from archivey.exceptions import (
    ArchiveyUsageError,
    PackageNotInstalledError,
    ResourceLimitError,
    ResourceUnavailableError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.formats import (
    FormatHandler,
    IndexedFormatHandler,
    SequentialFormatHandler,
)
from archivey.internal import format_args
from archivey.internal.base_reader import (
    ReadBackend,
    reject_start_offset,
)
from archivey.internal.detection import INNER_CONTAINER_PROBE_BYTES
from archivey.internal.discovery import PluginRefusedError
from archivey.internal.format_adapter import (
    IndexedReaderAdapter,
    SequentialReaderAdapter,
    _PluginAdapter,
)
from archivey.internal.format_args import (
    add_plugin_spellings,
    plugin_spelling_clash,
)
from archivey.internal.format_table import HandlerEntry, load, replaceable_containers
from archivey.internal.logs import detection as detection_logger
from archivey.internal.open_names import is_plugin_name
from archivey.internal.open_request import OpenRequest
from archivey.internal.overrides import override
from archivey.internal.probe_verdict import PROBE_REJECTED, PROBE_VERDICTS, ProbeVerdict
from archivey.internal.providers import CORE_PROVIDER, check_new_provider, provider_name
from archivey.internal.registry import BackendRegistry, ContentProbe, get_registry
from archivey.internal.sfx import (
    HitValidator,
    ScanNeedle,
)
from archivey.internal.streams.codecs import (
    single_file_codecs,
)
from archivey.internal.streams.codecs.registry import save_codec_state
from archivey.types import (
    ArchiveFormat,
    ContainerFormat,
    MagicSignature,
    MissingComponent,
    StreamFormat,
)

_P = ParamSpec("_P")
_T = TypeVar("_T")


class _PluginBackend(ReadBackend):
    """Base of the backend class :func:`_backend_class` builds for each entry."""

    HANDLER: ClassVar[str | type[FormatHandler]]
    """The handler, or its dotted path until the first open of the format."""

    LOAD: ClassVar[Callable[[str], object]] = staticmethod(load)
    """What imports ``HANDLER``: an installed package's own loader, which runs only that
    package's files."""

    @classmethod
    def handler(cls) -> type[FormatHandler]:
        """The handler this backend reads with, imported now if it was not yet."""
        if isinstance(cls.HANDLER, str):
            handler = cls.LOAD(cls.HANDLER)
            assert isinstance(handler, type) and issubclass(handler, FormatHandler)
            cls.HANDLER = handler
        return cls.HANDLER

    @classmethod
    def handler_for_open(cls, archive_name: str | None) -> type[FormatHandler]:
        """:meth:`handler`, where a package that cannot be used is the caller's to
        hear about: one refused, or one whose module imports something missing."""
        try:
            return cls.handler()
        except (PluginRefusedError, ImportError) as exc:
            if cls.PROVIDER is None:
                raise
            reason = (
                str(exc)
                if isinstance(exc, PluginRefusedError)
                else f"importing {cls.HANDLER} failed: {exc}"
            )
            fmt = cls.FORMATS[0]
            raise PackageNotInstalledError(
                f"Format {fmt.display_name} is not available: the package "
                f"{cls.PROVIDER} cannot be used: {reason}",
                missing=(
                    MissingComponent(
                        cls.PROVIDER, f"pip install {cls.PROVIDER}", reason=reason
                    ),
                ),
                source_format=fmt,
                archive_name=archive_name,
            ) from exc

    @classmethod
    def _stub_scan(cls) -> tuple[tuple[ScanNeedle, ...], HitValidator] | None:
        """What an open scans for past a stub: ``None`` for a format with none."""
        if not cls.SFX_PARSER_SCANS or cls.SFX_HIT_VALIDATOR is None:
            return None
        needles = tuple(ScanNeedle(sig.magic, sig.offset) for sig in cls.SFX_MAGIC)
        return needles, cls.SFX_HIT_VALIDATOR

    @override
    def open_read(self, request: OpenRequest) -> _PluginAdapter:
        handler = self.handler_for_open(request.archive_name)
        reader: _PluginAdapter
        if issubclass(handler, SequentialFormatHandler):
            reject_start_offset(request)
            reader = SequentialReaderAdapter(
                request,
                handler(),
                supports_password=self.SUPPORTS_PASSWORD,
                uses_encoding=self.USES_ENCODING,
            )
        else:
            # Only a built-in format that declares SFX magic is handed a region, which
            # its reader reads as the whole source (``IndexedReaderAdapter``).
            if not self.SFX_MAGIC:
                reject_start_offset(request)
            reader = IndexedReaderAdapter(
                request,
                handler(),
                supports_password=self.SUPPORTS_PASSWORD,
                uses_encoding=self.USES_ENCODING,
                stub_scan=self._stub_scan(),
            )
        # The packages the handler reads with: a plugin's ``requires``.
        for library in (self.OPTIONAL_DEPENDENCY, *self.REQUIRED_MODULES):
            if library is not None:
                reader._usage.note_backend(
                    "library", str(library), request.format.display_name
                )
        return reader


class _SourceRaised(BaseException):
    """Carries ``error``, which the source raised in a read that a plugin's check made,
    past the ``except`` clauses that take a failing check for no match, the check's own
    among them."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


def source_read(read: Callable[_P, _T]) -> Callable[_P, _T]:
    """``read`` for a plugin's check to call: what the source raises (a stop of the
    caller's, a closed file) is no failure of the check, and ends the detection as in
    any other read (:func:`source_errors_out`). A call that ``read`` does not take, or
    an argument that is no offset or length, is the check's own mistake, refused before
    the read."""
    takes = inspect.signature(read)

    def carried(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        takes.bind(*args, **kwargs)  # its ``TypeError`` is the check's
        for value in (*args, *kwargs.values()):
            if not isinstance(value, int) or not 0 <= value <= sys.maxsize:
                raise ArchiveyUsageError(
                    "a detection read takes offsets and lengths of 0 or more, "
                    f"got {value!r}"
                )
        try:
            return read(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - carried to source_errors_out()
            raise _SourceRaised(exc) from None

    return carried


@contextmanager
def source_errors_out() -> Generator[None]:
    """Raise what a :func:`source_read` in the block carries as itself."""
    try:
        yield
        return
    except _SourceRaised as carrier:
        error = carrier.error
    raise error


def prefix_probe(probe: object) -> ContentProbe:
    """Adapt a plugin's ``probe(prefix)`` to the registry's probe shape.

    The plugin gets the peeked prefix only: no ``read_at`` and no decode allowance, so
    it cannot make detection read more of an untrusted source. A codec's probe with a
    parameter named ``context`` is called with ``context=``, a
    :class:`~archivey.formats.ProbeContext` held to the detection budget
    (``codec_adapter``), and a ``ResourceLimitError`` from it propagates: "can't
    tell", which detection records. Its answer must be a
    verdict (``REJECTED``, ``GUESS`` or ``PROBABLE``). Any other answer, ``None``, a
    bool or ``CERTAIN`` among them, is a plugin bug and taken as no match, logged as a
    probe that raises is.
    """
    assert callable(probe)
    # Per registration, so the probe need not be hashable and nothing outlives it.
    warned = False

    def content_probe(
        prefix: bytes,
        /,
        *,
        source_length: int | None = None,
        read_at: Callable[[int, int], bytes | None] | None = None,
        charge_decode: Callable[[int], bool] | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
        context: object = None,
    ) -> ProbeVerdict:
        nonlocal warned
        # A probe that raises (a struct.unpack past a short prefix, say) is no match:
        # one plugin must not change how unrelated input fails to be detected. Out of
        # memory and OS errors are not the probe's parsing, and propagate as everywhere.
        try:
            verdict = (
                probe(prefix) if context is None else probe(prefix, context=context)
            )
        except (MemoryError, OSError):
            raise
        except Exception as exc:
            if context is not None and isinstance(exc, ResourceLimitError):
                raise  # the context's decoder is over the caller's limit: "can't tell"
            # WARNING the first time, so its author sees the bug; DEBUG after that, so
            # a bad plugin does not flood every detection.
            detection_logger.log(
                logging.DEBUG if warned else logging.WARNING,
                "plugin probe %r raised; taken as no match",
                probe,
                exc_info=True,
            )
            warned = True
            return PROBE_REJECTED
        # By identity, so an unhashable answer is a plugin bug too, not a TypeError.
        for known in PROBE_VERDICTS:
            if verdict is known:
                return known
        detection_logger.log(
            logging.DEBUG if warned else logging.WARNING,
            "plugin probe %r answered %r, not REJECTED, GUESS or PROBABLE; taken as no match",
            probe,
            verdict,
        )
        warned = True
        return PROBE_REJECTED

    return content_probe


def _check_plugin(plugin: type[FormatHandler]) -> ArchiveFormat:
    """Refuse a handler ``register_format`` cannot take, before anything is
    registered; return its format.

    The handler must be one of the two shapes, with a new container name
    and an ``UNCOMPRESSED`` stream. Its ``format=`` spellings and extensions (with a
    sequential format's compressed pairs) must be new, so registering it never
    changes what an existing spelling or extension means.
    """
    if not (
        isinstance(plugin, type)
        and issubclass(plugin, (IndexedFormatHandler, SequentialFormatHandler))
    ):
        raise ArchiveyUsageError(
            "register_format() takes an IndexedFormatHandler or a "
            f"SequentialFormatHandler subclass, got {plugin!r}"
        )
    fmt = getattr(plugin, "format", None)
    if not isinstance(fmt, ArchiveFormat):
        raise ArchiveyUsageError(
            f"{plugin.__name__}.format must be an ArchiveFormat, got {fmt!r}"
        )
    sequential = issubclass(plugin, SequentialFormatHandler)
    if fmt.stream != StreamFormat.UNCOMPRESSED:
        raise ArchiveyUsageError(
            f"{plugin.__name__}.format must have an UNCOMPRESSED stream: "
            + (
                "archivey adds the compressed forms of a sequential format itself"
                if sequential
                else "an indexed format inside a compression stream is not supported"
            )
        )
    check_requires(plugin.__name__, plugin.requires)
    if plugin.probe is not None and not callable(plugin.probe):
        raise ArchiveyUsageError(f"{plugin.__name__}.probe must be callable or None")
    for magic in plugin.magic:
        if magic.offset < 0 or not magic.data:
            raise ArchiveyUsageError(
                f"{plugin.__name__}: magic {magic!r} needs a non-negative offset "
                "and at least one byte"
            )
    entry = entry_of(plugin)
    _check_entry(plugin.__name__, entry)
    for ext, owner in _taken_extensions(entry).items():
        raise ArchiveyUsageError(
            f"{plugin.__name__}: extension {ext!r} is already claimed by "
            f"{owner.display_name}"
        )
    get_registry().check_new_signatures(plugin.__name__, entry.magic)
    return fmt


def _check_entry(who: str, entry: HandlerEntry) -> None:
    """Refuse a format of ``who`` (a handler, or an installed package) that archivey
    cannot take beside the ones it has: an extension is no end of a file name, its name
    or a ``format=`` spelling is another's, or a signature of a sequential format ends
    too late."""
    fmt = entry.format
    for ext in entry.extensions:
        # A further dot is legal here, where a codec's extension refuses it: ``.tar.gz``
        # is a format's. A separator is in no file's last name component, for either.
        if not ext.startswith(".") or len(ext) < 2 or "/" in ext or "\\" in ext:
            raise ArchiveyUsageError(
                f"{who}: extension {ext!r} must be a dot followed by at least one "
                "character, with no path separator"
            )
    get_registry().check_new_name(who, fmt.container)
    for each in (fmt, *(compressed_formats(fmt) if entry.sequential else ())):
        clash = plugin_spelling_clash(each)
        if clash is not None:
            spelling, owner = clash
            raise ArchiveyUsageError(
                f"{who}: format= spelling {spelling!r} already names "
                f"{owner.display_name}; choose a container name no "
                "format uses"
            )
    for offset, data in entry.magic:
        end = offset + len(data)
        if entry.sequential and end > INNER_CONTAINER_PROBE_BYTES:
            # Detection finds a sequential format inside a compression stream by this
            # magic, in the bytes it already decodes for TAR's: one that ends later
            # would make it decode more.
            raise ArchiveyUsageError(
                f"{who}: magic 0x{data.hex()} at offset {offset} ends at byte {end}; a "
                "sequential format's magic must end within the first "
                f"{INNER_CONTAINER_PROBE_BYTES} bytes"
            )


def _taken_extensions(entry: HandlerEntry) -> dict[str, ArchiveFormat]:
    """The extensions of ``entry``, and those of a sequential format's compressed pairs,
    that another format has, with that format."""
    claimed = {
        ext.lower(): owner for ext, owner in get_registry().extension_map().items()
    }
    return {
        ext: owner
        for ext in _extensions(entry)
        if (owner := claimed.get(ext.lower())) is not None
    }


def _check_loaded(entry: HandlerEntry, provider: str, handler: object) -> None:
    """Refuse an installed package's handler that is not what its manifest says.

    archivey goes by the manifest, so what only the handler says would have no effect.
    The manifest may say more, and an attribute at its default says nothing."""
    fmt = entry.format
    shape = SequentialFormatHandler if entry.sequential else IndexedFormatHandler
    if not (isinstance(handler, type) and issubclass(handler, shape)):
        problem = f"is no {shape.__name__}"
    elif getattr(handler, "format", None) != fmt:
        problem = f"does not read {fmt.display_name}"
    else:
        try:
            differ = _unsaid(entry, entry_of(handler))
        except Exception as exc:  # noqa: BLE001 - nothing has checked the class yet
            problem = f"has a class attribute archivey cannot read: {exc}"
        else:
            if not differ:
                return
            problem = f"says something else for {', '.join(differ)}"
    raise PluginRefusedError(
        f"{provider} names {entry.handler} in its manifest, which {problem}"
    )


def _unsaid(entry: HandlerEntry, said: HandlerEntry) -> list[str]:
    """What a handler sets, by its own entry ``said``, and its manifest leaves out."""
    return [
        f"{attribute} ({key} in the manifest)"
        for attribute, key, has, wants in (
            ("extensions", "extensions", said.extensions, entry.extensions),
            ("magic", "signatures", said.magic, entry.magic),
            ("probe", "probe", said.probe is not None, entry.probe is not None),
            (
                "supports_password",
                "password",
                said.supports_password,
                entry.supports_password,
            ),
            ("uses_encoding", "encoding", said.uses_encoding, entry.uses_encoding),
            ("requires", "requires", said.requires, entry.requires),
            ("install_hint", "install_hint", said.install_hint, entry.install_hint),
            (
                "non_seekable_reason",
                "non_seekable_reason",
                said.non_seekable_reason,
                entry.non_seekable_reason,
            ),
        )
        if has and not _covers(wants, has)
    ]


def _covers(wants: object, has: object) -> bool:
    """Whether the manifest's value says all the handler's does."""
    if isinstance(has, tuple):
        return isinstance(wants, tuple) and set(has) <= set(wants)
    return has == wants


def register_alternative(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> str | None:
    """Keep a format of the installed package ``provider`` that another reader has, for
    a call that names the package in ``FormatPolicy.replace``; return what to tell a
    person. ``None``, with nothing kept, when no other reader has the format.

    The file is found by the signatures of the registered reader, so those of ``entry``
    are not used.
    """
    container = entry.format.container
    default = registry.registered_reader(entry.format)
    owner = registry.provider_of(container)
    if default is None or container in UNREPLACEABLE or owner == provider:
        return None
    who = f"the format {container.value!r} of {provider}"
    if entry.sequential != default.STREAM_PAIRS:
        raise ArchiveyUsageError(
            f"{who}: {owner or 'another plugin'} has it as a format that is "
            f"{'' if default.STREAM_PAIRS else 'not '}read in one pass"
        )
    if entry.salvage:
        raise ArchiveyUsageError(_salvage_refusal(who))
    written = entry
    entry = replace(entry, extensions=(), magic=(), probe=None, refines=())

    def checked(path: str) -> object:
        loaded = load(path)
        _check_loaded(written, provider, loaded)
        return loaded

    registry.add_alternative(
        provider, _backend_class(entry, provider=provider, load=checked)
    )
    return (
        f"{who} is not the default, because {owner or 'another plugin'} has that "
        f"format: FormatPolicy(replace={{{container!r}: {provider!r}}}) reads "
        "with it"
    )


def _salvage_refusal(who: str) -> str:
    """The search is not public, so another package's claim would be false."""
    return (
        f"{who}: 'salvage' is for archivey's own packages, since the search it "
        "promises is not public"
    )


def register_found(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> list[str]:
    """Register a format of the installed package ``provider``, whose code ``load``
    imports; return what was left out of it.

    An extension is weak evidence, which unrelated formats share, so one that is taken
    is left out alone. A name or a signature that is taken refuses the format.
    """
    who = f"the format {entry.format.container.value!r} of {provider}"
    written, import_code = entry, load

    def load(path: str) -> object:
        loaded = import_code(path)
        if path == written.handler:
            _check_loaded(written, provider, loaded)
        return loaded

    if registry.hinted_package(entry.format.container) == provider:
        return _register_hinted(registry, who, entry, provider=provider, load=load)
    _check_entry(who, entry)
    registry.check_new_signatures(who, entry.magic)
    if entry.salvage:
        # After the checks of its name and signatures, which no change to this key
        # would pass.
        raise ArchiveyUsageError(_salvage_refusal(who))
    left_out: dict[str, ArchiveFormat] = {}
    for ext in entry.extensions:
        # ``.ace``, or a pair made from it (``.ace.gz``).
        for owner in _taken_extensions(replace(entry, extensions=(ext,))).values():
            left_out.setdefault(ext, owner)
    entry = replace(
        entry, extensions=tuple(e for e in entry.extensions if e not in left_out)
    )
    # A format takes files from another only within one package: the manifest names
    # formats of its own alone, and one of those may have been refused.
    ours = [
        b for b in entry.refines if registry.provider_of(b[0].container) == provider
    ]
    register_entry(
        registry, replace(entry, refines=tuple(ours)), provider=provider, load=load
    )
    return [
        *(
            f"{who}: its extension {ext!r} is {owner.display_name}'s, so it is not used"
            for ext, owner in left_out.items()
        ),
        *unreached_signatures(who, entry.magic),
    ]


def unreached_signatures(who: str, magic: Iterable[tuple[int, bytes]]) -> list[str]:
    """What to tell the author of each signature that ends past the far window.

    Detection reads ``max_far_bytes`` for a signature further in, and archivey's three
    budgets all set it to the end of an ISO image's. A signature that ends later is
    kept, and matches only under a budget a caller builds with a wider window, so it is
    a problem to report and no reason to refuse the format.
    """
    window = BALANCED_BUDGET.max_far_bytes
    return [
        f"{who}: its signature 0x{data.hex()} at offset {offset} ends at byte "
        f"{offset + len(data)}, past the {window} bytes detection reads for a "
        "signature by default, so it finds the format only when the caller's "
        "detection budget sets a wider max_far_bytes"
        for offset, data in magic
        if offset + len(data) > window
    ]


def register_hint(registry: BackendRegistry, entry: HandlerEntry) -> None:
    """Keep the place of a format that a package of its own reads
    (``format_table.HINTED_FORMATS``): its name, signatures and extensions, with a
    stand-in for the reader."""
    assert isinstance(entry.handler, str)
    # Compared with the installed packages' names, which are in this form.
    assert entry.handler == provider_name(entry.handler, call="", param="")
    backend = _backend_class(entry, provider=entry.handler)
    backend.READS_FOR = entry.handler
    # A probe here is archivey's own (``hint_checks``), as the table has no other code.
    backend.CORE_PROBES = entry.probe is not None
    registry.register_hinted(backend)
    registry.set_provider(entry.format.container, entry.handler)
    for each in _spelled(entry):
        add_plugin_spellings(each)


def _register_hinted(
    registry: BackendRegistry,
    who: str,
    entry: HandlerEntry,
    *,
    provider: str,
    load: Callable[[str], object],
) -> list[str]:
    """Register a format in the place archivey keeps for ``provider``.

    Detection goes by archivey's own signatures, trailers and extensions, so a file is
    the same format whether or not the package is installed. One that only the package
    lists is left out and reported: the package is newer than archivey's table.
    """
    kept = registry.registered_reader(entry.format)
    if kept is None or kept.READS_FOR is None:
        raise ArchiveyUsageError(f"{who}: it is registered already")
    if entry.sequential != kept.STREAM_PAIRS:
        raise ArchiveyUsageError(
            f"{who}: archivey knows it as a format that is "
            f"{'' if kept.STREAM_PAIRS else 'not '}read in one pass"
        )
    magic = tuple((sig.offset, sig.magic) for sig in kept.MAGIC)
    extensions = tuple(kept.EXTENSIONS)
    known_bases = [base for base, _ in kept.MAGIC_REFINEMENTS]
    unknown = [
        *(
            f"signature 0x{d.hex()} at offset {o}"
            for o, d in entry.magic
            if (o, d) not in magic
        ),
        *(f"extension {ext!r}" for ext in entry.extensions if ext not in extensions),
        *(
            f"refinement of {base.container.value!r}"
            for base, _ in entry.refines
            if base not in known_bases
        ),
    ]
    # Every signal that is data stays the table's.
    entry = replace(
        entry,
        magic=magic,
        extensions=extensions,
        trailers=kept.TRAILER,
        refines=tuple(each for each in entry.refines if each[0] in known_bases),
        behind_stub=bool(kept.SFX_MAGIC),
        stub_parser_scans=kept.SFX_PARSER_SCANS,
    )
    backend = _backend_class(entry, provider=provider, load=load)
    # archivey's own check of a hit, not the package's: the same file is found.
    if kept.SFX_HIT_VALIDATOR is not None:
        backend.SFX_HIT_VALIDATOR = staticmethod(kept.SFX_HIT_VALIDATOR)
    if kept.CORE_PROBES:
        backend.CONTENT_PROBES = kept.CONTENT_PROBES
        backend.CORE_PROBES = True
    backend.HEADER_CHECKS = kept.HEADER_CHECKS
    registry.register_hinted(backend)
    return [
        f"{who}: this archivey does not know its {each}, so it is not used"
        for each in unknown
    ]


def _spelled(entry: HandlerEntry) -> tuple[ArchiveFormat, ...]:
    """What a plugin's format is called by: itself, and its compressed pairs."""
    pairs = compressed_formats(entry.format) if entry.sequential else ()
    return (entry.format, *pairs)


def takes_keyword(
    function: Callable[..., object], name: str, *, only: bool = False
) -> bool:
    """Whether ``function`` names a parameter ``name`` that can be passed by keyword,
    which is how a plugin's function opts into an argument it need not take. With
    ``only``, one that can be passed no other way."""
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get(name)
    if parameter is None:
        return False
    return parameter.kind is inspect.Parameter.KEYWORD_ONLY or (
        not only and parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    )


def check_requires(name: str, requires: object) -> None:
    """Refuse a handler's ``requires`` given as one string, which would be read as one
    module per character. Shared by ``register_format``, ``register_codec`` and
    ``FormatPolicy(replace=)``."""
    if isinstance(requires, str):
        raise ArchiveyUsageError(f"{name}.requires must be a tuple of module names")


def compressed_formats(fmt: ArchiveFormat) -> tuple[ArchiveFormat, ...]:
    """``fmt`` inside each single-file compression stream archivey decodes now, as
    ``TAR_GZ`` is TAR inside gzip."""
    return tuple(
        ArchiveFormat(fmt.container, codec.stream_format)
        for codec in single_file_codecs()
        if codec.stream_format is not None
    )


def _extensions(entry: HandlerEntry) -> dict[str, ArchiveFormat]:
    """The entry's extensions, and for a sequential format each one followed by a
    compression stream's (``.cpio`` gives ``.cpio.gz``, ``.cpio.xz``, …)."""
    fmt = entry.format
    extensions = dict.fromkeys(entry.extensions, fmt)
    if entry.sequential:
        for codec in single_file_codecs():
            if codec.stream_format is None:
                continue
            pair = ArchiveFormat(fmt.container, codec.stream_format)
            for ext in entry.extensions:
                for codec_ext in codec.extensions:
                    extensions[f"{ext}{codec_ext}"] = pair
    return extensions


UNREPLACEABLE = frozenset(
    {
        ContainerFormat.DIRECTORY,
        ContainerFormat.RAW_STREAM,
        ContainerFormat.UNKNOWN,
        StreamFormat.UNCOMPRESSED,
    }
)
"""The containers that no reader of an archive file has, and the stream no codec has."""


def check_replacement(
    container: ContainerFormat | StreamFormat, plugin: object
) -> None:
    """Refuse a ``FormatPolicy(replace={container: plugin})`` entry that cannot be used.

    Run when the policy is built, so a bad plugin fails before any open.
    """
    call = "FormatPolicy(replace=…)"
    if isinstance(plugin, str):
        _check_replacing_package(container, plugin, call)
        return
    if isinstance(container, StreamFormat):
        raise _UsageTypeError(
            f"{call} takes the name of an installed package for {container!r}, got "
            f"{plugin!r}."
        )
    if container not in replaceable_containers():
        names = ", ".join(
            sorted(f"ContainerFormat.{c.name}" for c in replaceable_containers())
        )
        raise _UsageValueError(
            f"{call} cannot replace ContainerFormat.{container.name} with a handler "
            f"class; that takes {names}."
        )
    if isinstance(plugin, type) and issubclass(plugin, SequentialFormatHandler):
        raise _UsageValueError(
            f"{call}: {plugin.__name__} is a SequentialFormatHandler; a replacement "
            "reads an indexed container and subclasses IndexedFormatHandler."
        )
    if not (isinstance(plugin, type) and issubclass(plugin, IndexedFormatHandler)):
        raise _UsageTypeError(
            f"{call} takes an IndexedFormatHandler subclass or the name of an "
            f"installed package for ContainerFormat.{container.name}, got {plugin!r}."
        )
    name = plugin.__name__
    expected = ArchiveFormat(container, StreamFormat.UNCOMPRESSED)
    fmt = getattr(plugin, "format", None)
    if fmt != expected:
        raise _UsageValueError(
            f"{call}: {name}.format must be {expected!r} to replace "
            f"ContainerFormat.{container.name}, got {fmt!r}."
        )
    if plugin.extensions or plugin.magic or plugin.probe is not None:
        raise _UsageValueError(
            f"{call}: {name} declares extensions, magic or a probe. A replacement is "
            "found by the built-in detection and declares none."
        )
    check_requires(name, plugin.requires)


def _check_replacing_package(
    container: ContainerFormat | StreamFormat, package: str, call: str
) -> None:
    """Refuse what no installed package could make right. Whether the package is there
    is the open's question (:func:`missing_alternative`)."""
    if container in UNREPLACEABLE:
        raise _UsageValueError(
            f"{call} cannot replace {type(container).__name__}.{container.name}, which "
            "is no format of a file."
        )
    if package == CORE_PROVIDER and is_plugin_name(container):
        raise _UsageValueError(
            f"{call} got {CORE_PROVIDER!r} for {container!r}, which archivey does not "
            "read itself: name the package that does."
        )


@functools.cache
def replacement_backend(plugin: type[FormatHandler]) -> type[ReadBackend]:
    """The backend that reads a built-in container with ``plugin``, built once per
    plugin class. It is not registered, so detection never sees it."""
    return _backend_class(entry_of(plugin))


def replacement_name(backend: type[ReadBackend]) -> str:
    """What a message calls the reader ``FormatPolicy.replace`` names: the package, or
    the handler class."""
    if backend.PROVIDER is not None:
        return backend.PROVIDER
    return cast("type[_PluginBackend]", backend).handler().__name__


@functools.cache
def missing_alternative(
    container: ContainerFormat, provider: str, sequential: bool
) -> type[ReadBackend]:
    """The stand-in for a package that ``FormatPolicy.replace`` names and that has no
    reader for ``container`` here. ``autoload.missing_package`` says why at the open."""
    entry = HandlerEntry(provider, ArchiveFormat(container), sequential=sequential)
    backend = _backend_class(entry, provider=provider)
    backend.READS_FOR = provider
    return backend


def _backend_class(
    entry: HandlerEntry,
    *,
    provider: str | None = None,
    load: Callable[[str], object] = load,
) -> type[_PluginBackend]:
    """The :class:`ReadBackend` subclass that reads ``entry``'s format.

    It translates the entry into the class attributes the registry and detection read
    (``FORMATS``, ``EXTENSIONS``, ``MAGIC``, ``CONTENT_PROBES``, ...), and its
    ``open_read`` builds the adapter. Code the entry names by path (the handler, a
    probe, a refinement check, a stub validator) is imported on its first use, not here,
    with ``load``. ``provider`` is the installed package the entry comes from.
    """
    fmt = entry.format
    sequential = entry.sequential
    magic = tuple(MagicSignature(offset, data, fmt) for offset, data in entry.magic)
    attrs: dict[str, object] = {
        "HANDLER": entry.handler,
        "LOAD": staticmethod(load),
        "PROVIDER": provider,
        "FORMATS": (fmt,),
        # A sequential format reads through every single-file compression stream;
        # the registry makes those pairs, so a codec registered later has one too.
        "STREAM_PAIRS": sequential,
        "PAIR_EXTENSIONS": entry.extensions if sequential else (),
        "EXTENSIONS": dict.fromkeys(entry.extensions, fmt),
        "MAGIC": magic,
        "INNER_MAGIC": magic if sequential else (),
        "CONTENT_PROBES": (
            (
                (
                    fmt,
                    prefix_probe(
                        _lazy(entry.probe, functools.partial(load_probe, load=load))
                    ),
                ),
            )
            if entry.probe is not None
            else ()
        ),
        "USES_ENCODING": entry.uses_encoding,
        "SUPPORTS_PASSWORD": entry.supports_password,
        # A sequential format reads a pipe in a streaming pass, so it has no reason
        # to refuse one.
        "SUPPORTS_STREAMING_NON_SEEKABLE": sequential,
        "INSTALL_HINT": entry.install_hint,
        "REQUIRED_MODULES": entry.requires,
        "TRAILER": entry.trailers,
        "MAGIC_REFINEMENTS": tuple(
            (base, _refinement_check(check, load, provider, api=entry.api))
            for base, check in entry.refines
        ),
        "SUPPORTS_SALVAGE": entry.salvage,
    }
    if not sequential:
        attrs["NON_SEEKABLE_REASON"] = (
            entry.non_seekable_reason or "its reader needs random access to the archive"
        )
    if entry.behind_stub:
        attrs["SFX_MAGIC"] = magic
        if entry.stub_validator is not None:
            attrs["SFX_HIT_VALIDATOR"] = staticmethod(_lazy(entry.stub_validator, load))
        attrs["SFX_PARSER_SCANS"] = entry.stub_parser_scans
    if entry.header_check is not None:
        attrs["HEADER_CHECKS"] = ((fmt, _lazy(entry.header_check, load)),)
    handler = entry.handler
    name = handler.rpartition(":")[2] if isinstance(handler, str) else handler.__name__
    return type(f"{name}Backend", (_PluginBackend,), attrs)


def _lazy(
    target: str | Callable[..., Any], load: Callable[[str], object] = load
) -> Callable[..., Any]:
    """``target``, or for a dotted path a function that imports the one it names on its
    first call, with ``load``, and calls it.

    That function's name is ``lazy <path>``, so a log line about it (a probe that
    raised) names the function it stands for.
    """
    if not isinstance(target, str):
        return target
    path = target
    loaded: list[Callable[..., Any]] = []

    def call(*args: Any, **kwargs: Any) -> Any:
        if not loaded:
            loaded.append(cast("Callable[..., Any]", load(path)))
        return loaded[0](*args, **kwargs)

    call.__name__ = call.__qualname__ = f"lazy {path}"
    return call


def load_probe(probe: str, load: Callable[[str], object] = load) -> object:
    """The probe that ``probe`` (``"module:name"``) names. A module that fails to load
    with an ``OSError`` (a shared library it needs is not there) raises ``ImportError``:
    :func:`prefix_probe` lets an ``OSError`` through as the source's, and this one is
    the package's."""
    try:
        return load(probe)
    except OSError as exc:
        raise ImportError(f"importing {probe} failed: {exc}") from exc


def _refinement_check(
    path: str,
    load: Callable[[str], object],
    provider: str | None,
    *,
    api: tuple[int, int] | None,
) -> Callable[..., bool] | None:
    """The check a refinement names, or ``None`` when the entry has none: the place
    kept for a package (``HandlerEntry.refines``).

    ``inflate`` came in plugin API 1.1, so a check of a package that asks for 1.0 is
    called with two arguments: a parameter of that name is its own."""
    if not path:
        return None
    # The function, and whether it takes ``inflate``: read once, at the first call.
    loaded: list[tuple[Callable[..., object], bool]] = []

    def check(
        peek: Callable[[int], bytes], name: str | None, *, inflate: Callable[..., Any]
    ) -> bool:
        """The check, imported at its first call, given ``inflate`` if it takes it."""
        if not loaded:
            function = cast("Callable[..., object]", load(path))
            offered = api is None or api >= (1, 1)
            takes_it = offered and takes_keyword(function, "inflate", only=True)
            loaded.append((function, takes_it))
        function, takes_inflate = loaded[0]
        if takes_inflate:
            return bool(function(peek, name, inflate=inflate))
        return bool(function(peek, name))

    if provider in (None, CORE_PROVIDER):
        return check

    def quiet(
        peek: Callable[[int], bytes], name: str | None, *, inflate: Callable[..., Any]
    ) -> bool:
        """An installed package's: one that fails says no, and the file stays the wider
        format, which the same package reads. What the source raises in ``peek`` is no
        failure of the check: it ends the detection. So an ``OSError`` that arrives here
        is the check's own (a data file its package lacks)."""
        with source_errors_out():
            try:
                return check(source_read(peek), name, inflate=inflate)
            except MemoryError:
                raise
            except ResourceUnavailableError as exc:
                # No decoder child could run: the check could not tell, as for a probe.
                detection_logger.info(
                    "refinement check %r could not run: %s", path, exc
                )
                return False
            except Exception as exc:  # noqa: BLE001 - as for a probe
                detection_logger.warning("refinement check %r failed: %r", path, exc)
                return False

    return quiet


def entry_of(handler: type[FormatHandler]) -> HandlerEntry:
    """The entry for a handler registered as a class: what it declares, as data, and
    the class and its probe themselves where a manifest has their paths."""
    sequential = issubclass(handler, SequentialFormatHandler)
    return HandlerEntry(
        handler,
        handler.format,
        extensions=tuple(handler.extensions),
        magic=tuple((m.offset, m.data) for m in handler.magic),
        probe=handler.probe,
        supports_password=bool(handler.supports_password),
        requires=tuple(handler.requires),
        install_hint=handler.install_hint,
        sequential=sequential,
        uses_encoding=bool(handler.uses_encoding),
        # Not sequential, so indexed: ``_check_plugin`` and ``check_replacement`` admit
        # no other shape.
        non_seekable_reason=(
            None
            if sequential
            else cast("type[IndexedFormatHandler]", handler).non_seekable_reason
        ),
    )


def register_entry(
    registry: BackendRegistry,
    entry: HandlerEntry,
    *,
    provider: str | None,
    load: Callable[[str], object] | None = None,
) -> None:
    """Register in ``registry`` the format a plugin's ``entry`` describes, which
    ``provider`` ships, after the built-in backends: a built-in signal always wins
    detection. The format gets its spellings, and a sequential one's compressed pairs
    theirs (``"ar.gz"``). ``load`` imports the code of an installed package's entry.
    """
    backend = (
        _backend_class(entry)
        if load is None
        else _backend_class(entry, provider=provider, load=load)
    )
    registry.register_plugin_backend(backend)
    registry.set_provider(entry.format.container, provider)
    for each in _spelled(entry):
        add_plugin_spellings(each)


def register_plugin(
    plugin: type[FormatHandler], *, provider: str | None = None
) -> None:
    """Check ``plugin`` and register its entry (``register_format``)."""
    provider = check_new_provider(provider, call="register_format()")
    _check_plugin(plugin)
    register_entry(get_registry(), entry_of(plugin), provider=provider)


def registered_needs() -> tuple[tuple[ContainerFormat, str, tuple[str, ...]], ...]:
    """Each plugin format's container, the name of its handler and the modules it
    requires, in registration order. Imports no handler."""
    needs: list[tuple[ContainerFormat, str, tuple[str, ...]]] = []
    for cls in get_registry().plugin_backends():
        handler = cast("type[_PluginBackend]", cls).HANDLER
        name = (
            handler.rpartition(":")[2] if isinstance(handler, str) else handler.__name__
        )
        needs.append((cls.FORMATS[0].container, name, cls.REQUIRED_MODULES))
    return tuple(needs)


@contextmanager
def registration_scope() -> Generator[None]:
    """Undo, on exit, every :func:`register_plugin` and ``register_codec`` made
    inside it.

    ``register_format`` is permanent by design, so this is for tests. It restores each
    table :func:`register_plugin` writes; a table that function comes to write is saved
    here too, next to the others.
    """
    from archivey.internal import autoload

    registry = get_registry()
    restore_registry = registry.save_plugin_state()
    restore_codecs = save_codec_state()
    restore_packages = autoload.save()
    spellings = dict(format_args._plugin_spellings)
    try:
        yield
    finally:
        restore_registry()
        restore_codecs()
        restore_packages()
        format_args._plugin_spellings.clear()
        format_args._plugin_spellings.update(spellings)
