"""The optional packages a call's ``FormatPolicy`` turns off (``_libraries_off``).

An excluded package reads as not installed for that call only. Nothing process-wide
changes: every availability check takes the call's excluded set, carried on the reader's
``ArchiveyConfig`` and on the ``StreamConfig`` a codec opens with, and answers "absent"
for an excluded name before it looks the package up. So another call, on any thread,
sees the package as it is.
"""

from __future__ import annotations

import dataclasses

from archivey.exceptions import PackageNotInstalledError
from archivey.types import MissingComponent, OptionalLibrary

NO_EXCLUSIONS: frozenset[OptionalLibrary] = frozenset()
"""The excluded set of a call whose policy excludes nothing: every check as without one."""

EXCLUDED_REASON = (
    "ArchiveyConfig.formats turns it off (exclude_libraries= lists it, or "
    "only_libraries= does not)"
)
"""``MissingComponent.reason`` for an excluded package: installing it would not help."""


def as_excluded(component: MissingComponent) -> MissingComponent:
    """``component`` as reported when the caller's policy turns it off."""
    return dataclasses.replace(component, reason=EXCLUDED_REASON)


def as_reported(
    component: MissingComponent, excluded: frozenset[OptionalLibrary]
) -> MissingComponent:
    """``component`` with the policy as its reason when ``excluded`` names it."""
    return as_excluded(component) if component.name in excluded else component


def is_excluded_module(module: str, excluded: frozenset[OptionalLibrary]) -> bool:
    """Whether ``module`` is an excluded package or part of one: ``lz4.block`` is off
    when ``excluded`` holds ``lz4``. A plugin's ``requires`` names modules, not
    packages."""
    return any(module == lib or module.startswith(f"{lib}.") for lib in excluded)


def library_missing(
    name: str, purpose: str, excluded: frozenset[OptionalLibrary]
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
