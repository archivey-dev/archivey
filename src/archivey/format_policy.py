"""Which format readers one open may use: :class:`FormatPolicy`.

A caller sets it as ``ArchiveyConfig(formats=FormatPolicy(...))``, per call, as it sets
``diagnostic_policy``. Detection still reports the true format; the policy then decides
whether that format opens. Only ``providers`` reaches detection: a barred provider's
code does not run there either, and its signals are left out.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar, cast

from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.internal.arg_checks import check_instance
from archivey.internal.excluded_libraries import (
    LibrariesOff,
    PolicyLibraries,
    is_excluded_module,
)
from archivey.internal.open_names import coerce_name, is_plugin_name
from archivey.internal.overrides import override
from archivey.internal.providers import CORE_PROVIDER, provider_name
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    CompressionMethod,
    ContainerFormat,
    OptionalLibrary,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.formats import IndexedFormatHandler
    from archivey.internal.base_reader import ReadBackend
    from archivey.internal.streams.codecs.base import StreamCodec

__all__ = ["FormatPolicy"]

# One entry of ``only`` or ``exclude``: a container or a compression, each half of an
# ArchiveFormat.
_FormatEntry = ContainerFormat | StreamFormat
# One entry of ``exclude``: a format entry, or a member compression method.
_ExcludeEntry = _FormatEntry | CompressionAlgorithm

# Methods ``exclude`` cannot name: no decoder runs for either, so turning one off would
# refuse nothing or everything.
_UNEXCLUDABLE_METHODS = frozenset(
    {CompressionAlgorithm.STORED, CompressionAlgorithm.UNKNOWN}
)

_CALL = "FormatPolicy()"


def _entry_name(entry: _ExcludeEntry) -> str:
    return repr(entry)


def excluded_method_refusal(method: CompressionAlgorithm) -> str:
    """The refusal text for data that runs ``method`` when ``exclude=`` lists it. A
    decoder that finds the method inside a stream, where no member names it, adds
    where it found it."""
    return (
        f"ArchiveyConfig.formats does not allow {_entry_name(method)}: "
        "exclude= lists it"
    )


def _coerce_entries(
    values: object, *, param: str, methods: bool = False
) -> frozenset[_ExcludeEntry]:
    """``values`` as a frozenset, refusing anything of another type.

    Typed names only, not plain strings: ``"zip"`` would name a container and ``"gz"`` a
    compression, so a string cannot say which half of the format it is.
    ``methods`` admits :class:`~archivey.types.CompressionAlgorithm` members (``exclude=``
    only).
    """
    kinds = (
        "ContainerFormat, StreamFormat and CompressionAlgorithm"
        if methods
        else "ContainerFormat and StreamFormat"
    )
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise _UsageTypeError(
            f"{_CALL} takes a collection of {kinds} members for {param}, got "
            f"{values!r}."
        )
    entries: set[_ExcludeEntry] = set()
    for value in values:
        if isinstance(value, ArchiveFormat):
            raise _UsageTypeError(
                f"{_CALL} takes containers and compressions for {param}, not the "
                f"format {value!r}: pass {_entry_name(value.container)}, and "
                f"{_entry_name(value.stream)} for its compression."
            )
        if isinstance(value, CompressionAlgorithm):
            if not methods:
                raise _UsageTypeError(
                    f"{_CALL} got {_entry_name(value)} in {param}, which takes formats "
                    "only: a member's compression method can be refused with "
                    "exclude=, not allowed with only=."
                )
            if value in _UNEXCLUDABLE_METHODS:
                raise _UsageValueError(
                    f"{_CALL} got {_entry_name(value)} in {param}: STORED decodes "
                    "nothing and UNKNOWN names no method, so neither can be turned "
                    "off."
                )
            entries.add(value)
            continue
        if not isinstance(value, (ContainerFormat, StreamFormat)):
            raise _UsageTypeError(
                f"{_CALL} takes {kinds} members for {param}, got {value!r} "
                f"({type(value).__name__})."
            )
        if value is ContainerFormat.UNKNOWN:
            raise _UsageValueError(
                f"{_CALL} got ContainerFormat.UNKNOWN in {param}, which names no "
                "format."
            )
        entries.add(value)
    return frozenset(entries)


# Standard library modules a caller may try to exclude. Core formats need them, so
# they are refused by name rather than as unknown spellings.
_STDLIB_CODECS = frozenset({"zlib", "bz2", "lzma"})


def _coerce_libraries(
    values: object, param: str = "exclude_libraries="
) -> frozenset[OptionalLibrary]:
    """``exclude_libraries=`` or ``only_libraries=`` as a frozenset of names.

    A string that spells the import name of one of archivey's own packages in any case,
    or with ``-`` for ``_``, gives its constant. A constant's name (``"BZIP3"``) does
    not: it may be another package's import name. Any other string is kept as written,
    for :meth:`FormatPolicy._check_names` to look up when a call starts.
    """
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise _UsageTypeError(
            f"{_CALL} takes a set of OptionalLibrary (or package import names) for "
            f"{param}, but got {values!r}. Pass a set, e.g. "
            "{OptionalLibrary.PYPPMD}."
        )
    libraries = frozenset(
        coerce_name(value, OptionalLibrary, call=_CALL, param=param, values_only=True)
        for value in values
    )
    stdlib = sorted(lib.value for lib in libraries if lib.lower() in _STDLIB_CODECS)
    if stdlib:
        raise _UsageValueError(
            f"{_CALL} got {', '.join(map(repr, stdlib))} in {param}: the "
            "standard library codecs cannot be turned off, since core formats "
            "decode with them. Refuse the containers and compressions that "
            "carry them with only= or exclude= instead."
        )
    return libraries


def _coerce_providers(values: object) -> frozenset[str]:
    """``providers=`` as a frozenset of normalized distribution names."""
    param = "providers="
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise _UsageTypeError(
            f"{_CALL} takes a set of distribution names for {param}, got {values!r}."
        )
    providers = frozenset(
        provider_name(value, call=_CALL, param=param) for value in values
    )
    if CORE_PROVIDER not in providers:
        raise _UsageValueError(
            f"{_CALL} got {param} without {CORE_PROVIDER!r}. archivey's own code runs in "
            "every call, so list it, and choose the formats that open with only= or "
            "exclude=."
        )
    return providers


#: The class of ``FormatPolicy.providers`` in 0.7. A pickle of a policy made there names
#: it, so the name stays for those to load.
_PolicyProviders = frozenset


def _check_named_plugins(
    replace: Mapping[ContainerFormat | StreamFormat, type[IndexedFormatHandler] | str],
    only: frozenset[_FormatEntry] | None,
    excluded: LibrariesOff,
) -> None:
    """Refuse a policy that names a plugin needing a package it excludes.

    The caller named that plugin, in ``replace=`` or by its container in ``only=``,
    so a policy that cannot use it is a mistake in the policy. A plugin registered
    after the policy is built is not checked here; its open refuses instead.
    """
    if not excluded:
        return
    named: list[tuple[str, str, tuple[str, ...]]] = [
        (
            f"replace= reads {_entry_name(container)} with",
            plugin.__name__,
            plugin.requires,
        )
        for container, plugin in replace.items()
        # A package by name is not looked up before an open needs it.
        if not isinstance(plugin, str)
    ]
    listed = {
        e for e in only or () if isinstance(e, ContainerFormat) and is_plugin_name(e)
    }
    if listed:
        # Imported here: the plugin adapter imports the config, which builds a default
        # policy as it loads.
        from archivey.internal.format_adapter import registered_needs

        named.extend(
            (f"only= lists {_entry_name(container)}, read by", handler, requires)
            for container, handler, requires in registered_needs()
            if container in listed
        )
    for where, handler, requires in named:
        clash = sorted(name for name in requires if is_excluded_module(name, excluded))
        if clash:
            raise _UsageValueError(
                f"{_CALL} {where} {handler}, which requires "
                f"{', '.join(clash)}, but exclude_libraries= or only_libraries= "
                f"turns {'it' if len(clash) == 1 else 'them'} off. Drop the plugin, "
                "or let the package run."
            )


class _Replacements(Mapping[_FormatEntry, "type[IndexedFormatHandler] | str"]):
    """A read-only, hashable mapping, so a policy and the config holding it stay
    hashable as every other config field is."""

    __slots__ = ("_items",)

    def __init__(
        self, items: Mapping[_FormatEntry, type[IndexedFormatHandler] | str]
    ) -> None:
        self._items = dict(items)

    @override
    def __getitem__(self, key: _FormatEntry) -> type[IndexedFormatHandler] | str:
        return self._items[key]

    @override
    def __iter__(self) -> Iterator[_FormatEntry]:
        return iter(self._items)

    @override
    def __len__(self) -> int:
        return len(self._items)

    @override
    def __hash__(self) -> int:
        return hash(frozenset(self._items.items()))

    @override
    def __repr__(self) -> str:
        return repr(self._items)


def _coerce_replacements(values: object) -> _Replacements:
    if not isinstance(values, Mapping):
        raise _UsageTypeError(
            f"{_CALL} takes a mapping of ContainerFormat to an IndexedFormatHandler "
            f"subclass or a package name for replace=, got {values!r}."
        )
    found: dict[_FormatEntry, type[IndexedFormatHandler] | str] = {}
    if values:
        # Imported here, and only when there is something to check: the plugin adapter
        # imports the config, which builds a default policy as it loads.
        from archivey.internal.format_adapter import check_replacement

        param = "a key of replace="
        for key, plugin in values.items():
            half: _FormatEntry = (
                key
                if isinstance(key, StreamFormat)
                else coerce_name(key, ContainerFormat, call=_CALL, param=param)
            )
            if half in found:
                raise _UsageValueError(f"{_CALL} got {half!r} twice in replace=.")
            if isinstance(plugin, str):
                plugin = provider_name(plugin, call=_CALL, param="replace=")
            check_replacement(half, plugin)
            found[half] = plugin
    return _Replacements(found)


@dataclass(frozen=True, init=False)
class FormatPolicy:
    """Which formats one call may open.

    Set it on :attr:`ArchiveyConfig.formats <archivey.ArchiveyConfig.formats>`::

        # ZIP, and TAR with or without gzip or xz. Nothing else opens.
        UPLOADS = ArchiveyConfig(
            formats=FormatPolicy(only={C.ZIP, C.TAR, S.GZIP, S.XZ})
        )
        # Everything except RAR, and no code but archivey's own.
        NO_RAR = ArchiveyConfig(formats=FormatPolicy(exclude={C.RAR}, providers={"archivey"}))

    An :class:`~archivey.ArchiveFormat` is a container and a compression, and both
    halves must pass. ``only={C.TAR}`` refuses ``.tar.gz`` until ``S.GZIP`` is listed
    too; ``StreamFormat.UNCOMPRESSED`` always passes. The default policy allows every
    format.

    ``only`` and ``exclude`` check the file the call opens, not what is inside it. A
    stream format there (``S.XZ``) is the compression around the whole file: a ``.xz``
    file, or the xz around a ``.tar.xz``. It is not the xz codec. An xz-compressed ZIP
    member, or the xz payload a plugin reader decodes inside its own archive, still
    decodes under ``exclude={S.XZ}``: a member's compression is part of its archive's
    format. ``providers``, ``exclude_libraries`` and ``only_libraries`` turn off the
    code that decodes, wherever it runs, so they hold for every member too: under
    ``providers={"archivey"}`` no plugin codec decodes anything in the call, and an
    excluded package decodes nothing. A :class:`~archivey.types.CompressionAlgorithm` in
    ``exclude`` turns that decoder off: it refuses every member compressed with that
    method, in every archive the call opens, and a file compressed with it as a whole.
    ``LZMA2`` turns xz off too, as every xz stream holds LZMA2 data.

    :func:`~archivey.open_archive` and :func:`~archivey.open_stream` refuse a format
    the policy does not allow with :class:`~archivey.UnsupportedFeatureError`,
    whose message names every entry to change; ``format=`` does not bypass the policy.
    :func:`~archivey.detect_format` reports the true format whatever ``only`` and
    ``exclude`` say, a plugin's included, so a caller can check :meth:`allows` before
    opening, and a file never reads as one thing under one policy and as another under
    the next. ``providers`` is the exception, because identifying a file can run code: a
    format or codec whose provider it bars is not detected at all. Its magic, extensions
    and content probe are left out of that call, and the detection receipt records each
    tier that left one out as ``NOT_ENABLED_BY_POLICY``.

    Otherwise the policy decides which reader runs, not what detection reads: magic,
    the self-extracting archive scan and the built-in content probes still run on every
    input, within ``ArchiveyConfig.detection_budget``. The one exception is a content
    probe whose format needs a package the policy turns off (``exclude_libraries`` or
    ``only_libraries``), which does not run, so the package is not called.

    ``replace=`` reads a built-in container with a plugin instead of the built-in
    reader (see :attr:`replace`)::

        MY_ZIP = ArchiveyConfig(formats=FormatPolicy(replace={C.ZIP: MyZipPlugin}))

    One preset is provided:

    - ``FormatPolicy.COMMON`` is for files you did not make, such as uploads: the
      formats people send today and nothing else. It is
      ``FormatPolicy(only={C.ZIP, C.TAR, C.RAR, C.SEVEN_Z, C.RAW_STREAM, S.GZIP,
      S.BZIP2, S.XZ, S.ZSTD}, exclude={SHRINK, IMPLODE, REDUCE, DCL_IMPLODE},
      providers={"archivey"})``, the four methods being the ZIP ones only PKZIP 1.x and
      earlier wrote. Disk images, packages, cabinets, the rarer compressions and plugin
      formats are refused, so their readers and their pure-Python decoders do not run,
      and so is a format a later release adds. No plugin's code runs, in detection
      either. Each entry is a deliberate choice, and a release changes one only with a
      changelog line. To add a format, build on it, which keeps every other setting::

          common = FormatPolicy.COMMON
          dataclasses.replace(common, only=common.only | {S.LZIP})

      For a format of a plugin or of one of archivey's packages, add its provider to
      ``providers`` too. ``COMMON`` bounds which code runs, not how long it runs: a 7z
      member's BCJ2 filter and ZipCrypto still decode in Python.
    """

    COMMON: ClassVar[FormatPolicy]

    only: frozenset[ContainerFormat | StreamFormat] | None
    """The containers and compressions of the file the call may open, or ``None`` for
    all of them.

    Only the file the call opens is checked. A member's compression is not: under
    ``only={C.ZIP}`` an xz-compressed ZIP member still decodes."""

    exclude: frozenset[ContainerFormat | StreamFormat | CompressionAlgorithm]
    """The containers and compressions of the file the call may not open, and the
    member compression methods it may not decode.

    A container or a :class:`~archivey.StreamFormat` is checked against the file the
    call opens only. ``exclude={S.XZ}`` refuses a ``.xz`` or ``.tar.xz`` file, but an
    xz-compressed ZIP member, or a plugin's xz payload, still decodes.

    A :class:`~archivey.types.CompressionAlgorithm` turns that decoder off instead. It
    refuses a file compressed with it as a whole: ``CompressionAlgorithm.XZ`` refuses
    a ``.xz`` and a ``.tar.xz`` file, ``DEFLATE`` a ``.gz``, ``LZMA`` a ``.lzma`` and a
    ``.lz``. ``LZMA2`` refuses everything ``XZ`` refuses, because every xz stream holds
    LZMA2 data; ``XZ`` does not refuse a 7z LZMA2 member. And it is checked against
    every member, in every archive the call opens, whatever its format. A member whose
    :attr:`~archivey.ArchiveMember.compression` lists one (or lists ``XZ``, under
    ``LZMA2``) is still listed, with its metadata, but opening, reading or extracting it
    raises :class:`~archivey.UnsupportedFeatureError` that names the entry, before any
    of its data is decoded. A symbolic link whose target is stored as such data is
    listed without a target and reported, as one whose target cannot be decoded is. A
    format that compresses data inside itself without listing the method on its
    members (a ``.deb``'s ``data.tar.xz``, an RPM payload, SquashFS blocks, a
    makeself payload) is refused when it opens, with ``UnsupportedFeatureError``.
    ``.Z`` and bzip3 have no method member, so only ``S("Z")`` and ``S("bz3")`` refuse
    them. ``STORED`` and ``UNKNOWN`` cannot be listed: the first decodes nothing, and
    the second names no method. ``only`` takes no methods.

    Use it to keep slow or rarely used decoders from running on files you did not
    make: ``{CompressionAlgorithm("shrink")}`` turns off a ZIP method only PKZIP 1.x and
    earlier wrote. ``FormatPolicy.COMMON`` turns off all four such methods, which are
    decoded in pure Python. To turn off a package wherever it decodes, use
    ``exclude_libraries`` or ``only_libraries``."""

    providers: frozenset[str] | None
    """The distributions whose code may run in this call, by name, or ``None`` for any.

    ``"archivey"`` is archivey's own formats and codecs, and has to be listed. A plugin
    has the name its registration gave (``register_format(provider=)``), and one that
    gave none is barred by every value but ``None``. Names are compared as ``pip`` does:
    ``archivey_dmg`` is ``archivey-dmg``. :attr:`FormatInfo.provider
    <archivey.detection.FormatInfo.provider>` says who provides a detected format.

    A barred provider's code runs nowhere in the call: not to identify a file, not as
    the compression of the file opened, and not inside an archive, when a reader (a
    ``replace=`` plugin, for example) asks ``ReaderContext.decompress`` for its codec or
    ``ReaderContext.open_nested`` for its format. Opening one raises
    :class:`~archivey.UnsupportedFeatureError` that names this setting. ``only`` and
    ``exclude`` do not do that: the code that identifies a format they refuse still
    runs. A handler class in ``replace=`` is the caller's own, so it runs whatever this
    says; a policy whose ``replace=`` names a package that is not listed here is
    refused."""

    replace: Mapping[ContainerFormat | StreamFormat, type[IndexedFormatHandler] | str]
    """Formats read by another reader than the usual one.

    Experimental, with ``archivey.formats``: any release may change it.

    A value is the name of an installed package, or a handler class. A key is a
    ``ContainerFormat`` or its name as a string, or a ``StreamFormat`` for a compressed
    file type.

    **A package** is named as in :attr:`providers`, and reads any container its manifest
    has, archivey's own (TAR included) or another package's::

        FormatPolicy(replace={"dwarfs": "archivey-extra-formats-experimental"})

    ``"archivey"`` is archivey's own reader. The package that reads the format anyway
    may be named, and changes nothing. A package that is not installed, or that does not
    have the format, raises :class:`~archivey.PackageNotInstalledError` when a file of
    the format is opened.

    A ``StreamFormat`` key takes a package only, whose codec decodes the compression
    around the whole file: with ``{StreamFormat.GZIP: package}`` a ``.gz`` file and the
    gzip of a ``.tar.gz``. A compressed member of an archive is decoded as without it.
    In salvage mode, damage ends such a file's data: only archivey's own codecs look for
    more.

    **A handler class** replaces a built-in reader. A key is then
    ``ContainerFormat.ZIP``, ``SEVEN_Z``, ``RAR``, ``ISO``, ``SQUASHFS``, ``CAB``,
    ``XAR``, ``LHA``, ``ARJ`` or ``zoo``. Its plugin is a
    ``archivey.formats.IndexedFormatHandler`` that is not registered: its ``format`` is
    the built-in one (``ArchiveFormat.ZIP``), and it declares no ``extensions``,
    ``magic`` or ``probe``.

    With both, the file is found as it is without ``replace=``. The reader's ``format``
    does not change, and ``format_info.provider`` is who reads the format without it
    (``"archivey"`` for ZIP), which :attr:`providers` has to list. The plugin gets what
    any plugin gets, a source from the start of the archive, so a multi-volume set and
    an archive behind a self-extracting stub are refused with
    :class:`~archivey.UnsupportedFeatureError`, a source that cannot seek with
    :class:`~archivey.exceptions.StreamNotSeekableError`, and a raw CD sector image
    detected as ISO (only the built-in reader strips its sectors). The
    format's own ``ArchiveyConfig`` options reach the plugin through
    ``ReaderContext.config``."""

    exclude_libraries: frozenset[OptionalLibrary]
    """Optional packages that read as not installed in this call.

    Each entry is an :class:`~archivey.types.OptionalLibrary` or its name as a string,
    such as ``"pyppmd"``, for a package that archivey or a plugin decodes with. A name
    nothing uses is refused when a call starts, so a typo cannot leave a package on:
    it is known when archivey has a constant for it or a registered plugin names it (in
    ``requires`` or ``speedups``). An excluded
    package decodes nothing in the call, inside an archive as for a whole file, and
    one that archivey imports on first use (``brotli``, ``pyppmd``, ``inflate64``,
    ``rapidgzip``) is not imported for it. What happens is what happens when the
    package is missing: an accelerator under ``AUTO`` falls back to the standard
    library, a member that needs it raises :class:`~archivey.PackageNotInstalledError`
    when opened, and a format that needs it refuses at open. The error's ``missing``
    names the package with this setting as its ``reason``.
    :func:`~archivey.format_availability` answers for it when passed the config. Other
    calls in the process, on any thread, are unaffected.

    archivey uses one zstd module per process, ``compression.zstd`` where it imports
    and ``backports.zstd`` otherwise; excluding that module turns zstd off, and
    excluding the other changes nothing. ``zlib``, ``bz2`` and ``lzma`` cannot be
    excluded. A policy that names a plugin (in ``replace=``, or by its container in
    ``only=``) whose ``requires`` lists an excluded package is refused."""

    only_libraries: frozenset[OptionalLibrary] | None
    """The optional packages the call may decode with, or ``None`` for all of them.

    The allowlist form of :attr:`exclude_libraries`, as ``only`` is of ``exclude``:
    every package it does not list reads as not installed in this call, with the same
    effects, whether archivey or a plugin needs it, including a package a later
    archivey release adds. ``only_libraries=set()`` runs with no optional package; on
    Python 3.14 that also turns off the standard library's ``compression.zstd``, which
    is listed as one. Both may be set, as long as no package is in both.

    A plugin whose ``requires`` names a package has it listed here too, or its format
    reads as not available. A plugin may also use a package it does not declare, so
    this takes any installed package, which :attr:`exclude_libraries` does not. The
    standard library's other modules are not packages, so
    they stay on. Zstandard runs on ``compression.zstd`` where the interpreter has
    it and ``backports.zstd`` otherwise, so list both to keep zstd everywhere."""

    _libraries_off: LibrariesOff = field(init=False, repr=False, compare=False)
    """Every package the call reads as not installed: :attr:`exclude_libraries`, and
    each one :attr:`only_libraries` does not list. Every check reads this, never the
    two fields."""

    _plugin_names: tuple[_ExcludeEntry | OptionalLibrary, ...] = field(
        init=False, repr=False, compare=False
    )
    """The names in :attr:`only`, :attr:`exclude`, :attr:`exclude_libraries` and
    :attr:`only_libraries`, and the keys of :attr:`replace` that name a package, that
    archivey has no constant for: what
    :meth:`_check_names` has to look up."""

    # A hand-written __init__, as DiagnosticPolicy has: the parameters take any
    # iterable, and the fields always hold frozensets.
    def __init__(
        self,
        *,
        only: Iterable[ContainerFormat | StreamFormat] | None = None,
        exclude: Iterable[ContainerFormat | StreamFormat | CompressionAlgorithm] = (),
        providers: Iterable[str] | None = None,
        replace: Mapping[
            ContainerFormat | StreamFormat, type[IndexedFormatHandler] | str
        ]
        | Mapping[ContainerFormat, type[IndexedFormatHandler] | str]
        | Mapping[StreamFormat, str]
        | Mapping[str, type[IndexedFormatHandler] | str]
        | None = None,
        exclude_libraries: Iterable[OptionalLibrary | str] = (),
        only_libraries: Iterable[OptionalLibrary | str] | None = None,
    ) -> None:
        only_parsed = (
            None
            if only is None
            # Without ``methods``, every entry is a format entry.
            else cast("frozenset[_FormatEntry]", _coerce_entries(only, param="only="))
        )
        exclude_parsed = _coerce_entries(exclude, param="exclude=", methods=True)
        providers_parsed = None if providers is None else _coerce_providers(providers)
        if StreamFormat.UNCOMPRESSED in exclude_parsed:
            raise _UsageValueError(
                f"{_CALL} got StreamFormat.UNCOMPRESSED in exclude=, which would turn "
                "off every container (ZIP, TAR, 7z and the rest) and directories alike. "
                "List the containers to refuse instead."
            )
        if only_parsed is not None:
            both = only_parsed & exclude_parsed
            if both:
                names = ", ".join(sorted(_entry_name(e) for e in both))
                raise _UsageValueError(
                    f"{_CALL} got entries in both only= and exclude=: {names}."
                )
            listed_plugins = [e for e in only_parsed if is_plugin_name(e)]
            if listed_plugins and providers_parsed == {CORE_PROVIDER}:
                names = ", ".join(sorted(_entry_name(e) for e in listed_plugins))
                raise _UsageValueError(
                    f"{_CALL} lists the plugin formats {names} in only=, but "
                    "providers= allows archivey's own code only. Add the plugin's "
                    "provider, or drop the format."
                )
        replace_parsed = _coerce_replacements({} if replace is None else replace)
        for container in replace_parsed:
            if container in exclude_parsed or (
                only_parsed is not None and container not in only_parsed
            ):
                raise _UsageValueError(
                    f"{_CALL} replaces {_entry_name(container)} but only= or exclude= "
                    "turns it off. Allow the container, or drop the replacement."
                )
        libraries = _coerce_libraries(exclude_libraries)
        only_libs = (
            None
            if only_libraries is None
            else _coerce_libraries(only_libraries, "only_libraries=")
        )
        if only_libs is not None:
            both_libs = only_libs & libraries
            if both_libs:
                names = ", ".join(sorted(lib.value for lib in both_libs))
                raise _UsageValueError(
                    f"{_CALL} got packages in both only_libraries= and "
                    f"exclude_libraries=: {names}."
                )
        barred = {
            p
            for p in replace_parsed.values()
            if isinstance(p, str) and p not in (providers_parsed or {p})
        }
        if barred:
            raise _UsageValueError(
                f"{_CALL} replace= names {', '.join(map(repr, sorted(barred)))}, which "
                "providers= does not list, so its code may not run. List it in "
                "providers= too, or do not name it in replace=."
            )
        libraries_off = PolicyLibraries(libraries, only_libs, providers_parsed)
        _check_named_plugins(replace_parsed, only_parsed, libraries_off)
        object.__setattr__(self, "replace", replace_parsed)
        object.__setattr__(self, "exclude_libraries", libraries)
        object.__setattr__(self, "only_libraries", only_libs)
        object.__setattr__(self, "_libraries_off", libraries_off)
        object.__setattr__(self, "only", only_parsed)
        object.__setattr__(self, "exclude", exclude_parsed)
        object.__setattr__(self, "providers", providers_parsed)
        listed = (
            *(only_parsed or ()),
            *exclude_parsed,
            *libraries,
            *(only_libs or ()),
            *(c for c, plugin in replace_parsed.items() if isinstance(plugin, str)),
        )
        object.__setattr__(
            self,
            "_plugin_names",
            tuple(e for e in listed if is_plugin_name(e)),
        )

    def _provider_refusal(
        self, name: ContainerFormat | StreamFormat | CompressionAlgorithm
    ) -> str | None:
        """Why :attr:`providers` bars the code behind ``name``, or ``None``."""
        if self.providers is None:
            return None
        from archivey.internal.registry import get_registry

        if isinstance(name, CompressionAlgorithm):
            provider = get_registry().method_package(name)
            if provider is None:
                return None
        elif is_plugin_name(name):
            provider = get_registry().provider_of(name)
        else:
            return None
        if provider is None:
            return (
                f"providers= is set, and the plugin for {_entry_name(name)} was "
                "registered with no provider="
            )
        if provider in self.providers:
            return None
        return f"providers= does not list {provider!r}, which adds {_entry_name(name)}"

    def _allows_provider(self, fmt: ArchiveFormat) -> bool:
        """Whether :attr:`providers` lets the code that identifies, reads and decodes
        ``fmt`` run: what detection asks before it uses one of the format's signals."""
        return not self._barred_names(fmt)

    def _barred_names(
        self, fmt: ArchiveFormat
    ) -> tuple[ContainerFormat | StreamFormat, ...]:
        """The halves of ``fmt`` whose provider :attr:`providers` bars."""
        if self.providers is None:
            return ()
        halves = (fmt.container, fmt.stream)
        return tuple(name for name in halves if self._provider_refusal(name))

    def _replacement_for(self, fmt: ArchiveFormat) -> type[ReadBackend] | None:
        """The backend of what :attr:`replace` names to read ``fmt``, or ``None`` for
        the registered one.

        The one place that answers it: the open's refusals for a replacement and the
        reader it opens with both follow this answer.
        """
        plugin = self.replace.get(fmt.container)
        if plugin is None:
            return None
        assert isinstance(fmt.container, ContainerFormat)
        # Imported here: both import the config, which builds a policy as it loads.
        if isinstance(plugin, str):
            from archivey.internal.registry import get_registry

            return get_registry().alternative(fmt.container, plugin)
        from archivey.internal.format_adapter import replacement_backend

        return replacement_backend(plugin) if plugin.format == fmt else None

    def _codec_for(self, stream: StreamFormat) -> StreamCodec | None:
        """What :attr:`replace` names to decode the compression ``stream`` around a
        whole file, or ``None`` for the registered codec."""
        package = self.replace.get(stream)
        if package is None:
            return None
        assert isinstance(package, str)
        # Imported here: the registry imports the config, which builds a policy as it
        # loads.
        from archivey.internal.registry import get_registry

        return get_registry().alternative_codec(stream, package)

    def _check_names(self, call: str) -> None:
        """Refuse a name nothing goes by, when a call starts: a container, a stream, a
        compression method or a package.

        Not when the policy is built, so that one read from a config file loads
        before its plugins register. ``ContainerFormat("xz")`` is refused here too: a
        name under the wrong type never becomes an exclusion. :meth:`allows` and
        :meth:`allows_library` ask too: their answers must not differ from the open's.
        """
        if not self._plugin_names:
            return
        from archivey.internal.format_args import (
            unknown_library,
            unknown_method,
            unknown_name,
        )

        for name in self._plugin_names:
            if isinstance(name, OptionalLibrary):
                problem = unknown_library(
                    name,
                    [p for p in self.replace.values() if not isinstance(p, str)],
                    excluded=name in self.exclude_libraries,
                )
            elif isinstance(name, CompressionAlgorithm):
                problem = unknown_method(name)
            else:
                problem = unknown_name(name)
            if problem is not None:
                raise _UsageValueError(
                    f"{call} got a FormatPolicy that lists {problem}"
                )

    def allows(self, fmt: ArchiveFormat) -> bool:
        """Whether ``fmt`` may open under this policy.

        Raises:
            ArchiveyUsageError: ``fmt`` is not an :class:`~archivey.ArchiveFormat`, or
                it or the policy has a name that no format goes by, as when an archive
                is opened with it.
        """
        # Imported here: the arguments' module reads the registry's tables.
        from archivey.internal.format_args import checked_names

        call = "FormatPolicy.allows()"
        check_instance(
            fmt, ArchiveFormat, call="FormatPolicy.allows(fmt=…)", allow_none=False
        )
        self._check_names(call)
        checked_names(fmt, call=call)
        return self._refusal(fmt) is None

    def allows_library(self, module: OptionalLibrary | str) -> bool:
        """Whether the call may decode with ``module``, an import name.

        ``False`` when :attr:`exclude_libraries` lists the package ``module`` is or is
        part of (``lz4.block`` is part of ``lz4``), or :attr:`only_libraries` is set and
        does not list it, whether archivey or a plugin uses it. A standard library
        module, such as ``zlib``, is always allowed, except ``compression.zstd``, which
        is an :class:`~archivey.types.OptionalLibrary`. ``module`` is the exact import
        name and is case-sensitive (``"LZ4"`` is not ``lz4``); a non-string raises
        ``ArchiveyUsageError``, and so does a policy that lists a name nothing goes by,
        as for :meth:`allows`. A plugin reader that imports an optional package outside
        its ``requires`` asks this before it imports it.
        """
        check_instance(
            module, str, call="FormatPolicy.allows_library(module=…)", allow_none=False
        )
        self._check_names("FormatPolicy.allows_library()")
        return not is_excluded_module(str(module), self._libraries_off)

    def _refusal(self, fmt: ArchiveFormat) -> str | None:
        """The refusal text for ``fmt``, naming every entry to change, or ``None``."""
        reasons = self._reasons(fmt)
        if not reasons:
            return None
        return (
            f"ArchiveyConfig.formats does not allow {fmt.display_name}: "
            f"{', and '.join(reasons)}."
        )

    def _excluded_methods(
        self, compression: tuple[CompressionMethod, ...]
    ) -> tuple[tuple[CompressionAlgorithm, CompressionAlgorithm], ...]:
        """The methods of a member's ``compression`` chain that :attr:`exclude` turns
        off, as ``(method, entry)`` pairs in chain order and once each: ``entry`` is
        the :attr:`exclude` entry, ``method`` itself or a method it decodes with
        (``format_table.decodes_with``). Empty when the member may decode."""
        if not self.exclude:
            return ()
        hits: list[tuple[CompressionAlgorithm, CompressionAlgorithm]] = []
        for method in compression:
            listed = self._listed_method(method.algo)
            if listed is not None and (method.algo, listed) not in hits:
                hits.append((method.algo, listed))
        return tuple(hits)

    def _listed_method(
        self, method: CompressionAlgorithm
    ) -> CompressionAlgorithm | None:
        """The entry of :attr:`exclude` that turns ``method`` off: ``method`` itself,
        or a method its data also decodes with (``format_table.decodes_with``), else ``None``."""
        # Not imported at the top: the table's codec ids import ``archivey.config``,
        # which imports this module.
        from archivey.internal.format_table import decodes_with

        for decoder in decodes_with(method):
            if decoder in self.exclude:
                return decoder
        return None

    def _listed_stream_method(
        self, stream: StreamFormat
    ) -> CompressionAlgorithm | None:
        """The entry of :attr:`exclude` that turns off the method ``stream`` (a
        whole-file compression) decodes with, or ``None``."""
        from archivey.internal.format_table import stream_methods

        method = stream_methods().get(stream)
        return None if method is None else self._listed_method(method)

    def _codec_refusal(self, codec: StreamFormat | CompressionAlgorithm) -> str | None:
        """The refusal text for ``codec`` decoding inside an open (a member's data, or
        the rest of an archive a reader hands on), or ``None``.

        Only ``providers``, ``exclude_libraries``, ``only_libraries`` and a method in
        ``exclude`` reach that far; ``only`` and the format entries of ``exclude`` choose the file
        opened, so they are not asked. An excluded package is refused by the codec
        layer, which reads it as missing.
        """
        if isinstance(codec, CompressionAlgorithm):
            listed = self._listed_method(codec)
            if listed == codec:
                return excluded_method_refusal(codec)
            if listed is not None:
                return (
                    f"ArchiveyConfig.formats does not allow {_entry_name(codec)}: "
                    f"exclude= lists {_entry_name(listed)}, which it decodes with"
                )
            barred = self._provider_refusal(codec)
            if barred is not None:
                return (
                    f"ArchiveyConfig.formats does not allow {_entry_name(codec)}: "
                    f"{barred}"
                )
            return None
        method = self._listed_stream_method(codec)
        if method is not None:
            return (
                f"ArchiveyConfig.formats does not allow {_entry_name(codec)} data in "
                f"this archive: exclude= lists {_entry_name(method)}, which it "
                "decodes with"
            )
        barred = self._provider_refusal(codec)
        if barred is None:
            return None
        return (
            f"ArchiveyConfig.formats does not allow the plugin codec "
            f"{_entry_name(codec)}, inside an archive as for a whole file: {barred}"
        )

    def _nested_refusal(self, fmt: ArchiveFormat) -> str | None:
        """The refusal text for ``fmt`` read as an archive inside an open
        (``ReaderContext.open_nested``), or ``None``.

        As for :meth:`_codec_refusal`, only ``providers`` and a method in ``exclude``
        reach that far here: a barred provider's container or codec does not run, and a
        stream format whose method ``exclude`` lists does not run at all.
        ``exclude_libraries`` holds in the reader lookup.
        """
        reasons: list[str] = []
        stream = fmt.stream
        method = self._listed_stream_method(stream)
        if method is not None:
            reasons.append(
                f"exclude= lists {_entry_name(method)}, which "
                f"{_entry_name(stream)} decodes with"
            )
        for name in (fmt.container, fmt.stream):
            barred = self._provider_refusal(name)
            if barred is not None:
                reasons.append(barred)
        if not reasons:
            return None
        return (
            f"ArchiveyConfig.formats does not allow {fmt.display_name} inside an "
            f"archive: {', and '.join(reasons)}."
        )

    def _reasons(self, fmt: ArchiveFormat) -> list[str]:
        """Why ``fmt`` is refused, one reason per setting to change, so a format that
        fails on both halves names both in one refusal."""
        reasons: list[str] = []
        unlisted: list[_FormatEntry] = []
        container = fmt.container
        barred = self._provider_refusal(container)
        if barred is not None:
            reasons.append(barred)
        elif container in self.exclude:
            reasons.append(f"exclude= lists {_entry_name(container)}")
        elif self.only is not None and container not in self.only:
            unlisted.append(container)
        stream = fmt.stream
        barred = self._provider_refusal(stream)
        if barred is not None:
            reasons.append(barred)
        elif stream is not StreamFormat.UNCOMPRESSED:
            method = self._listed_stream_method(stream)
            if stream in self.exclude:
                reasons.append(f"exclude= lists {_entry_name(stream)}")
            elif method is not None:
                reasons.append(
                    f"exclude= lists {_entry_name(method)}, which "
                    f"{_entry_name(stream)} decodes with"
                )
            elif self.only is not None and stream not in self.only:
                unlisted.append(stream)
        if unlisted:
            names = " or ".join(_entry_name(e) for e in unlisted)
            pronoun = "it" if len(unlisted) == 1 else "them"
            reasons.append(f"only= does not list {names}; add {pronoun} to open this")
        return reasons


FormatPolicy.COMMON = FormatPolicy(
    only={
        ContainerFormat.ZIP,
        ContainerFormat.TAR,
        ContainerFormat.RAR,
        ContainerFormat.SEVEN_Z,
        ContainerFormat.RAW_STREAM,
        StreamFormat.GZIP,
        StreamFormat.BZIP2,
        StreamFormat.XZ,
        StreamFormat.ZSTD,
    },
    exclude={
        CompressionAlgorithm("shrink"),
        CompressionAlgorithm("implode"),
        CompressionAlgorithm("reduce"),
        CompressionAlgorithm("dcl_implode"),
    },
    providers={CORE_PROVIDER},
)
