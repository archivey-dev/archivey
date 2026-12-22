"""Building and naming :class:`~archivey.exceptions.PluginError`.

A check of what a plugin does often runs where nothing knows which plugin it is (a
``ForwardStream``, a decoder's block report). So the check raises the error unnamed, and
the first boundary that knows the plugin names it: the format adapter's and the codec's
error translators (:func:`name_plugin_error`). A codec's own errors are marked, since a
format plugin's error can pass through a codec that reads its bytes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from archivey.exceptions import PluginError
from archivey.internal.providers import CORE_PROVIDER

if TYPE_CHECKING:
    from archivey.types import OpenName


def codec_plugin_error(message: str) -> PluginError:
    """A :class:`PluginError` for what a codec's handler or decoder did, which only
    that codec's translator names."""
    error = PluginError(message)
    error._from_codec = True
    return error


def name_plugin_error(
    error: PluginError, plugin: object, name: OpenName, *, codec: bool = False
) -> None:
    """Put the handler class ``plugin``, registered for ``name``, and the package that
    ships it on ``error``, unless it names a plugin already or is of the other kind."""
    if error.plugin is not None or error._from_codec is not codec:
        return
    from archivey.internal.registry import get_registry

    cls = plugin if isinstance(plugin, type) else type(plugin)
    provider = get_registry().provider_of(name)
    if provider == CORE_PROVIDER and not cls.__module__.startswith("archivey."):
        # The caller's own class, in a built-in format's place
        # (``FormatPolicy.replace``).
        provider = None
    error._name(cls.__name__, provider)
