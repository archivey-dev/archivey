"""The optional packages a call's ``FormatPolicy`` turns off (``_libraries_off``).

An excluded package reads as not installed for that call only. Nothing process-wide
changes: every availability check takes the call's excluded set, carried on the reader's
``ArchiveyConfig`` and on the ``StreamConfig`` a codec opens with, and answers "absent"
for an excluded name before it looks the package up. So another call, on any thread,
sees the package as it is.

The set is a ``Container[str]`` (:data:`LibrariesOff`): under ``only_libraries`` it
holds every package the policy does not list, one nobody has heard of included, so it
cannot be written out.
"""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Container, Iterable
from dataclasses import dataclass
from typing import TypeAlias

from archivey.exceptions import PackageNotInstalledError
from archivey.internal.open_names import core_names
from archivey.internal.overrides import override
from archivey.types import MissingComponent, OptionalLibrary

LibrariesOff: TypeAlias = Container[str]
"""The packages one call reads as not installed. False when there are none."""

NO_EXCLUSIONS: LibrariesOff = frozenset()
"""The excluded set of a call whose policy excludes nothing: every check as without one."""

EXCLUDED_REASON = (
    "ArchiveyConfig.formats turns it off (exclude_libraries= lists it, or "
    "only_libraries= does not)"
)
"""``MissingComponent.reason`` for an excluded package: installing it would not help."""


def _packages(module: str) -> Iterable[str]:
    """``module`` and each package it is inside: ``a.b``, ``a`` for ``a.b``."""
    while module:
        yield module
        module = module.rpartition(".")[0]


@dataclass(frozen=True)
class PolicyLibraries(Container[str]):
    """The packages a ``FormatPolicy`` turns off: each one ``exclude`` names, and, when
    ``only`` is a set, each one it does not name, whoever needs it.

    A module goes with its package. The standard library's own modules are not
    packages, so ``only`` leaves them on, except ``compression.zstd``, which is an
    :class:`~archivey.types.OptionalLibrary`.
    """

    exclude: frozenset[OptionalLibrary] = frozenset()
    only: frozenset[OptionalLibrary] | None = None
    providers: frozenset[str] | None = None
    """``FormatPolicy.providers``, for a codec that an installed plugin package decodes
    inside a container of archivey's own (:func:`bars_provider`). It turns no library
    off, so it does not count for the truth value."""

    def __bool__(self) -> bool:
        return bool(self.exclude) or self.only is not None

    @override
    def __contains__(self, module: object) -> bool:
        if not self or not isinstance(module, str):
            return False
        inside = tuple(_packages(module))
        if any(package in self.exclude for package in inside):
            return True
        if self.only is None or any(package in self.only for package in inside):
            return False
        # A package only part of which is listed (``foo`` for ``foo.bar``): importing
        # the part imports it.
        if any(listed.startswith(f"{module}.") for listed in self.only):
            return False
        optional = core_names(OptionalLibrary)
        if any(package in optional for package in inside):
            return True
        return not is_stdlib(module)


def is_stdlib(module: str) -> bool:
    """Whether ``module`` is the standard library's (or archivey's own, which is no more
    a package to turn off). ``compression`` is on every Python version, though it is new
    in 3.14, so a policy gets one answer on all of them."""
    top = module.partition(".")[0]
    return top in sys.stdlib_module_names or top in ("archivey", "compression")


def bars_provider(provider: str, off: LibrariesOff) -> bool:
    """Whether the call's ``FormatPolicy.providers`` leaves out the package ``provider``,
    whose codec then reads as not installed."""
    providers = off.providers if isinstance(off, PolicyLibraries) else None
    return providers is not None and provider not in providers


def any_provider(off: LibrariesOff) -> LibrariesOff:
    """``off`` without ``FormatPolicy.providers``, for a question about what this install
    can read: whose code a call may run is ``FormatPolicy.allows()``'s to answer."""
    if isinstance(off, PolicyLibraries):
        return dataclasses.replace(off, providers=None)
    return off


def as_excluded(component: MissingComponent) -> MissingComponent:
    """``component`` as reported when the caller's policy turns it off."""
    return dataclasses.replace(component, reason=EXCLUDED_REASON)


def as_reported(
    component: MissingComponent, excluded: LibrariesOff
) -> MissingComponent:
    """``component`` with the policy as its reason when ``excluded`` names it."""
    return as_excluded(component) if component.name in excluded else component


def is_excluded_module(module: str, excluded: LibrariesOff) -> bool:
    """Whether ``module`` is an excluded package or part of one: ``lz4.block`` is off
    when ``excluded`` holds ``lz4``. A plugin's ``requires`` names modules, not
    packages."""
    return any(package in excluded for package in _packages(module))


def library_missing(
    name: str, purpose: str, excluded: LibrariesOff
) -> PackageNotInstalledError | None:
    """``ReaderContext.require_library``: the refusal when the package imported as
    ``name`` is turned off by ``excluded`` (then it is not imported) or does not
    import, else ``None``. The hint is archivey's own for a package it knows, and
    ``install <name>`` for another, as for a plugin's ``requires``. A dotted ``name``
    counts as its top-level package's for the hint."""
    # Imported here: the registry and the crypto module import this one.
    from archivey.internal import registry
    from archivey.internal.streams.crypto import CRYPTO_REQUIREMENT

    known = {CRYPTO_REQUIREMENT.name: CRYPTO_REQUIREMENT}
    # A sub-module (``cryptography.hazmat``) is its package's: the same hint and record.
    component = known.get(name.partition(".")[0]) or MissingComponent(
        name, f"install {name}"
    )
    if is_excluded_module(name, excluded):
        component = as_excluded(component)
    elif registry._optional(name) is not None:
        return None
    return PackageNotInstalledError(component.message(purpose), missing=(component,))
