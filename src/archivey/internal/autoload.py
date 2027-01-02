"""The formats of installed plugin packages in the registry
(``openspec/changes/archive/2026-12-26-plugin-platform`` design.md §3).

The registry's first use registers what :func:`archivey.internal.discovery.find_plugins`
finds (:func:`register_installed`), after core's own formats. Only the manifests are
read. A package's code runs when a call needs it, and its ``FormatPolicy`` has allowed
the package by then: a barred provider's signals are not candidates in detection
(``detection._candidate_tables``) and its formats do not open.

``ARCHIVEY_PLUGIN_AUTOLOAD=0`` or :func:`disable` skips that listing for the process,
and :func:`load_one` then registers one package by name.

A package that cannot be used leaves its formats' names known (:func:`why_unusable`), so
a lookup by such a name says what is wrong with the package, not that nothing goes by
the name.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from archivey.exceptions import ArchiveyUsageError, PackageNotInstalledError
from archivey.formats import ProviderInfo, ProviderStatus
from archivey.internal.discovery import FoundPlugin, PluginRefusedError, find_plugins
from archivey.internal.enum_args import normalize_spelling
from archivey.internal.providers import provider_name
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    MissingComponent,
    StreamFormat,
)

if TYPE_CHECKING:
    from archivey.internal.manifest import EntryName
    from archivey.internal.registry import BackendRegistry

SWITCH = "ARCHIVEY_PLUGIN_AUTOLOAD"
_ON = ("", "1", "true", "yes", "on")

_STATUS = {
    "refused": ProviderStatus.REFUSED,
    "unreadable": ProviderStatus.UNREADABLE,
    "incompatible": ProviderStatus.INCOMPATIBLE,
}


@dataclass
class _State:
    """What this process has made of the installed packages, by provider name."""

    disabled: bool = False
    listed: bool = False
    """The registry's first use has passed: the packages are registered, or the listing
    was off and skipped."""
    off: bool = False
    """Which of the two it was. The environment may change after that."""
    packages: dict[str, tuple[FoundPlugin, ProviderInfo]] = field(default_factory=dict)
    left_out: dict[tuple[str, EntryName], str] = field(default_factory=dict)
    """Why archivey did not take a format, codec or method, by its provider and its
    name."""


_state = _State()


def is_off() -> bool:
    """Whether this process registers only the packages it names, which the registry's
    first use decides."""
    return _state.off if _state.listed else _switched_off()


def _switched_off() -> bool:
    """Any value of the variable but the ones that say yes turns the listing off."""
    return _state.disabled or os.environ.get(SWITCH, "").strip().lower() not in _ON


def disable() -> None:
    """``archivey.formats.disable_autoload()``."""
    if _state.listed and not is_off():
        raise ArchiveyUsageError(
            "disable_autoload() came too late: archivey has registered the installed "
            "plugin packages already. Call it before the first archive is opened or "
            f"format looked up, or set {SWITCH}=0 in the environment."
        )
    _state.disabled = True


def register_installed(registry: BackendRegistry) -> None:
    """Register every installed plugin package, on the registry's first use."""
    _state.off = _switched_off()
    if not _state.off:
        # The experimental ones last, so that each finds the others' formats taken. The
        # sort keeps the order of the names among equals.
        for found in sorted(find_plugins(), key=_is_experimental):
            _register(registry, found)
    _state.listed = True


def _is_experimental(found: FoundPlugin) -> bool:
    return found.manifest is not None and found.manifest.experimental


def load_one(registry: BackendRegistry, name: str) -> None:
    """``archivey.formats.load_provider()``."""
    provider = provider_name(name, call="load_provider()", param="name")
    known = _state.packages.get(provider)
    if known is None:
        found = find_plugins(provider)
        if not found:
            raise PackageNotInstalledError(
                f"load_provider() found no installed package {provider!r} that adds "
                "formats to archivey.",
                missing=(MissingComponent(provider, f"pip install {provider}"),),
            )
        known = (found[0], _register(registry, found[0]))
    _, info = known
    if info.status is not ProviderStatus.LOADED:
        raise PackageNotInstalledError(
            f"load_provider() cannot use the package {provider!r}: "
            f"{'; '.join(info.problems)}.",
            missing=(_component(info),),
        )


def _register(registry: BackendRegistry, found: FoundPlugin) -> ProviderInfo:
    """Register the formats, codecs and methods of ``found`` and keep what came of it.
    One archivey cannot take is left out, with the reason, and the others stay."""
    from archivey.internal.codec_adapter import (
        register_alternative_codec,
        register_found_codec,
    )
    from archivey.internal.plugin_registration import (
        register_alternative,
        register_found,
    )

    problems: list[str] = [found.reason] if found.reason is not None else []
    formats: list[ArchiveFormat] = []
    methods: list[CompressionAlgorithm] = []
    alternatives = 0
    if found.status == "found":
        assert found.manifest is not None and found.package is not None
        for entry in found.manifest.formats:
            load = found.package.load
            try:
                kept = register_alternative(
                    registry, entry, provider=found.provider, load=load
                )
                if kept is not None:
                    alternatives += 1
                    problems.append(kept)
                    continue
                problems += register_found(
                    registry, entry, provider=found.provider, load=load
                )
            except ArchiveyUsageError as exc:
                problems.append(str(exc))
                _state.left_out[found.provider, entry.format.container] = str(exc)
            else:
                formats.append(entry.format)
        for codec in found.manifest.codecs:
            package = found.package
            try:
                kept = register_alternative_codec(
                    registry, codec, provider=found.provider, package=package
                )
                if kept is not None:
                    alternatives += 1
                    problems.append(kept)
                    continue
                problems += register_found_codec(
                    registry, codec, provider=found.provider, package=package
                )
            except ArchiveyUsageError as exc:
                problems.append(str(exc))
                _state.left_out[found.provider, codec.name] = str(exc)
            else:
                if isinstance(codec.name, StreamFormat):
                    raw = ArchiveFormat(ContainerFormat.RAW_STREAM, codec.name)
                    formats.append(raw)
                else:
                    methods.append(codec.name)
        in_use = formats or methods or alternatives
        status = ProviderStatus.LOADED if in_use else ProviderStatus.REFUSED
    else:
        status = _STATUS[found.status]
    info = ProviderInfo(
        found.provider,
        found.version,
        status,
        tuple(formats),
        tuple(problems),
        methods=tuple(methods),
    )
    _state.packages[found.provider] = (found, info)
    return info


def installed() -> tuple[ProviderInfo, ...]:
    """``archivey.formats.list_providers()``: every installed plugin package, sorted
    by name. The one-owner check of a loaded package runs here too, since a caller who
    asks wants to know before a format fails to open."""
    infos: list[ProviderInfo] = []
    for found in _everything():
        known = _state.packages.get(found.provider)
        if known is None:
            infos.append(
                ProviderInfo(
                    found.provider,
                    found.version,
                    ProviderStatus.NOT_LOADED
                    if found.status == "found"
                    else _STATUS[found.status],
                    (),
                    (_not_loaded(found) if found.reason is None else found.reason,),
                )
            )
            continue
        info = known[1]
        if info.status is ProviderStatus.LOADED and found.package is not None:
            try:
                found.package.check_owner()
            except PluginRefusedError as exc:
                info = replace(
                    info,
                    status=ProviderStatus.REFUSED,
                    problems=(*info.problems, str(exc)),
                )
        infos.append(info)
    return tuple(infos)


def _everything() -> Iterable[FoundPlugin]:
    """The packages registered, and those the switch left out."""
    if not is_off():
        return [_state.packages[name][0] for name in sorted(_state.packages)]
    found = {each.provider: each for each in find_plugins()}
    found.update({name: known[0] for name, known in _state.packages.items()})
    return [found[name] for name in sorted(found)]


def _not_loaded(found: FoundPlugin) -> str:
    return (
        f"the package {found.provider} {found.version} is installed, and this process "
        f"does not load installed packages by itself ({SWITCH} or disable_autoload()): "
        f"call archivey.formats.load_provider({found.provider!r}) first"
    )


def _left_out_by_the_switch(found: FoundPlugin) -> MissingComponent:
    """What keeps a package that this process did not load from being used."""
    if found.reason is not None:
        return _unusable(found.provider, found.version, found.reason)
    return MissingComponent(found.provider, "", reason=_not_loaded(found))


def _unusable(name: str, version: str, why: str) -> MissingComponent:
    return MissingComponent(
        name,
        f"pip install {name}",
        reason=f"the package {name} {version} cannot be used: {why}",
    )


def _component(info: ProviderInfo, name: EntryName | None = None) -> MissingComponent:
    """What keeps the package from being used, or, when it is in use, its format, codec
    or method ``name``."""
    if info.status is ProviderStatus.LOADED and name is not None:
        why = _state.left_out[info.name, name]
        return MissingComponent(
            info.name,
            "",
            reason=f"{info.name} {info.version} is loaded without this {_kind(name)}: {why}",
        )
    return _unusable(info.name, info.version, "; ".join(info.problems))


def _kind(name: EntryName) -> str:
    return "method" if isinstance(name, CompressionAlgorithm) else "format"


def missing_package(provider: str, name: EntryName) -> MissingComponent:
    """What a caller lacks to read ``name``, a format, codec or method archivey knows
    and ``provider`` reads (``format_table.HINTED_FORMATS``, ``CodecEntry.package``),
    when that package did not register it."""
    known = _state.packages.get(provider)
    if known is not None:
        found, info = known
        if info.status is not ProviderStatus.LOADED:
            return _component(info)
        if (provider, name) in _state.left_out:
            return _component(info, name)
        return MissingComponent(
            provider,
            f"pip install --upgrade {provider}",
            reason=f"the package {provider} {found.version} has no {_kind(name)} "
            f"{name.value!r}: another version may have it",
        )
    if is_off():
        for found in find_plugins(provider):
            return _left_out_by_the_switch(found)
    return MissingComponent(provider, f"pip install {provider}")


def why_unusable(
    name: str, role: type[ContainerFormat | StreamFormat] | None = None
) -> tuple[ContainerFormat | StreamFormat, MissingComponent] | None:
    """For a name no registered format goes by: the name as an installed package's
    manifest writes it, and what keeps that package from being used. ``None`` when no
    installed package has the name (as a ``role``, when that is given), or the one that
    has it reads the format: ``name`` is then a spelling of its name that is not the
    format's."""
    key = normalize_spelling(name)

    def has(found: FoundPlugin) -> ContainerFormat | StreamFormat | None:
        names = found.manifest.names if found.manifest is not None else ()
        for each in names:
            if (
                not isinstance(each, CompressionAlgorithm)
                and (role is None or isinstance(each, role))
                and normalize_spelling(each) == key
            ):
                return each
        return None

    for found, info in _state.packages.values():
        written = has(found)
        in_use = info.status is ProviderStatus.LOADED
        if written is None or (in_use and (info.name, written) not in _state.left_out):
            continue
        return written, _component(info, written)
    if is_off():
        for found in find_plugins():
            written = has(found)
            if written is not None and found.provider not in _state.packages:
                return written, _left_out_by_the_switch(found)
    return None


def unusable_names() -> list[ContainerFormat | StreamFormat]:
    """The names of formats and codecs that :func:`why_unusable` has an answer for, as
    the manifests of the installed packages write them. By the same two branches, so
    that the disk is read once and not for every name."""

    def written(found: FoundPlugin) -> list[ContainerFormat | StreamFormat]:
        names = found.manifest.names if found.manifest is not None else ()
        return [name for name in names if not isinstance(name, CompressionAlgorithm)]

    names = [
        name
        for found, info in _state.packages.values()
        for name in written(found)
        if info.status is not ProviderStatus.LOADED
        or (info.name, name) in _state.left_out
    ]
    if is_off():
        for found in find_plugins():
            if found.provider not in _state.packages:
                names += written(found)
    return list(dict.fromkeys(names))


def unusable_format_sequential(name: ContainerFormat) -> bool | None:
    """Whether the manifest of an installed package that cannot be used says that its
    format ``name`` is read in one pass. ``None`` when no such package has the name, or
    its manifest is for another ``api``, of which only the names are read."""
    if why_unusable(name, ContainerFormat) is None:
        return None
    found = [found for found, _ in _state.packages.values()]
    if is_off():
        found += find_plugins()
    for each in found:
        for entry in each.manifest.formats if each.manifest is not None else ():
            if entry.format.container == name:
                return entry.sequential
    return None


def registered_packages() -> frozenset[str]:
    """The packages this process registered formats of."""
    return frozenset(
        name
        for name, (_, info) in _state.packages.items()
        if info.status is ProviderStatus.LOADED
    )


def with_problems() -> tuple[str, ...]:
    """The packages with a format or more that this process does not read, by name."""
    return tuple(
        sorted(
            name
            for name, (_, info) in _state.packages.items()
            if info.status is not ProviderStatus.LOADED
            or any(provider == name for provider, _ in _state.left_out)
        )
    )


def is_installed_provider(name: str) -> bool:
    """Whether an installed plugin package goes by the (normalized) ``name``."""
    if not _state.listed:
        # A registration may be the process's first use of the registry.
        from archivey.internal.registry import get_registry

        get_registry()
    return name in _state.packages or (is_off() and bool(find_plugins(name)))


def save(*, switch: bool = True) -> Callable[[], None]:
    """Save what the process knows of the packages; the result restores it. For tests,
    and with ``switch=False`` for a first registration that fails: what the program said
    by :func:`disable` in between stays."""
    saved = replace(
        _state, packages=dict(_state.packages), left_out=dict(_state.left_out)
    )

    def restore() -> None:
        if switch:
            _state.disabled = saved.disabled
        _state.listed = saved.listed
        _state.off = saved.off
        _state.packages = dict(saved.packages)
        _state.left_out = dict(saved.left_out)

    return restore
