"""Provider names: the distribution that ships a format's or codec's code, as
``FormatInfo.provider`` reports it and ``FormatPolicy.providers`` lists it.
"""

from __future__ import annotations

import re

from archivey.exceptions import _UsageTypeError, _UsageValueError

CORE_PROVIDER = "archivey"
"""The provider of every format and codec archivey itself ships."""

_DISTRIBUTION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")


def provider_name(value: object, *, call: str, param: str) -> str:
    """``value`` as a distribution name in its normalized form (PEP 503), so that
    ``archivey_dmg`` and ``archivey-dmg`` are one provider, as they are to ``pip``."""
    if type(value) is not str:
        raise _UsageTypeError(
            f"{call} takes a distribution name as a string for {param}, but got "
            f"{value!r} ({type(value).__name__})."
        )
    if _DISTRIBUTION.fullmatch(value) is None:
        raise _UsageValueError(
            f"{call} got {value!r} for {param}, which is not a distribution name."
        )
    return re.sub(r"[-_.]+", "-", value).lower()


def check_new_provider(provider: str | None, *, call: str) -> str | None:
    """The ``provider=`` of a registration, refusing archivey's own name: a program's
    code must not pass for archivey's under ``providers={"archivey"}``."""
    if provider is None:
        return None
    name = provider_name(provider, call=call, param="provider=")
    if name == CORE_PROVIDER:
        raise _UsageValueError(
            f"{call} got provider={provider!r}, which is archivey's own name. Give the "
            "name of the package that ships the code, or leave provider= out."
        )
    # Imported here: only a registration that names a provider asks.
    from archivey.internal.autoload import is_installed_provider

    if is_installed_provider(name):
        raise _UsageValueError(
            f"{call} got provider={provider!r}, an installed package that adds its own "
            "formats: a program's code must not pass for the package's. Use another "
            "name, or leave provider= out."
        )
    return name
