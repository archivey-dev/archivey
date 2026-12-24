"""The data file a plugin package describes its formats in, ``archivey-manifest.toml``
(``openspec/changes/plugin-platform`` design.md §1).

archivey reads it as a file: nothing of the package is imported or run. It says the same
as an entry of core's own table (``format_table``), and becomes one: a
:class:`~archivey.internal.format_table.HandlerEntry` whose code is named by dotted
path.

::

    api = "1.0"

    [[format]]
    name = "zoo"
    extensions = [".zoo"]
    signatures = [{ offset = 20, hex = "dca7c4fd" }]
    handler = "archivey_zoo.reader:ZooHandler"

:func:`read_manifest` reads the envelope first, which is the ``api`` line and each
entry's name. Those keep their meaning in every API version, so a package made for
another one is reported by the names of its formats. The rest is read only when this
archivey offers the API version asked for, and a key it does not know is then a mistake
in the file, never skipped.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from archivey.exceptions import ArchiveyUsageError
from archivey.internal.format_table import HandlerEntry
from archivey.types import ArchiveFormat

API_VERSION = (1, 0)
"""The plugin interface this archivey offers, as ``(major, minor)``. It has numbers of
its own: within a major it only grows, and a minor counts what was added. A manifest's
``api = "1.2"`` runs on major 1 from minor 2."""

MAX_MANIFEST_BYTES = 1 << 20
"""A larger file is refused unread. The largest of archivey's own is a few KiB."""

_T = TypeVar("_T")

_API = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")
_TARGET = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):([A-Za-z_]\w*)", re.ASCII)
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)


class ManifestError(Exception):
    """What is wrong with a manifest. Kept as the provider's reason, never raised to a
    caller: a bad plugin package does not stop archivey."""


@dataclass(frozen=True)
class Manifest:
    """A manifest as read. ``names`` are its formats' names, for any ``api``;
    ``formats`` is empty unless :attr:`compatible`."""

    api: tuple[int, int]
    names: tuple[str, ...]
    formats: tuple[HandlerEntry, ...] = ()

    @property
    def compatible(self) -> bool:
        """Whether this archivey offers the API the package was made for."""
        return self.api[0] == API_VERSION[0] and self.api[1] <= API_VERSION[1]


def read_manifest(data: bytes, *, package: str) -> Manifest:
    """The manifest in ``data``, a file of the top-level package ``package``.

    Raises:
        ManifestError: The file does not say what a manifest has to.
    """
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"it is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        document = tomllib.loads(data.decode("utf-8"))
    except ValueError as exc:
        # Not only TOMLDecodeError: a decimal number past Python's digit limit too.
        raise ManifestError(f"it is not a TOML file: {exc}") from exc
    except RecursionError as exc:
        raise ManifestError("its tables are nested too deep") from exc

    api = _api(document.get("api"))
    tables = _tables(document)
    names = tuple(_name(table) for table in tables)
    if len(set(names)) != len(names):
        raise ManifestError(f"it lists a format twice: {', '.join(names)}")
    envelope = Manifest(api, names)
    if not envelope.compatible:
        return envelope
    if unknown := document.keys() - {"api", "format"}:
        raise ManifestError(
            f"it has {_listed(unknown)}, which API {api[0]}.{api[1]} does not"
        )
    if not tables:
        raise ManifestError("it lists no [[format]]")
    return Manifest(
        api, names, tuple(_format(t, package=package, api=api) for t in tables)
    )


def _shown(value: object) -> str:
    try:
        return repr(value)
    except ValueError:
        # A hexadecimal number has no digit limit when read, but one when written.
        return "a value with too many digits to show"


def _api(value: object) -> tuple[int, int]:
    match = _API.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ManifestError(f'its api is {_shown(value)}, not a version such as "1.0"')
    return int(match[1]), int(match[2])


def _tables(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    tables = document.get("format", [])
    if not isinstance(tables, list) or not all(isinstance(t, dict) for t in tables):
        raise ManifestError("its formats are not [[format]] tables")
    return tables


def _name(table: Mapping[str, Any]) -> str:
    name = table.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ManifestError(
            f"a format's name is {_shown(name)}: use lower-case ASCII letters, digits, "
            "'.', '_' and '-'"
        )
    return name


class _Fields:
    """The keys of one ``[[format]]`` table, each read once with its type checked."""

    def __init__(self, table: Mapping[str, Any], name: str) -> None:
        self._left = dict(table)
        self._name = name

    def error(self, key: str, problem: str) -> ManifestError:
        return ManifestError(f"format {self._name!r}: {key} {problem}")

    def take(self, key: str, read: Callable[[object], _T | None], default: _T) -> _T:
        """The value of ``key`` through ``read``, which gives ``None`` for a value of
        the wrong shape, or ``default`` when the table has no such key."""
        if key not in self._left:
            return default
        raw = self._left.pop(key)
        value = read(raw)
        if value is None:
            raise self.error(key, f"is {_shown(raw)}, which it cannot be")
        return value

    def rest(self) -> set[str]:
        return set(self._left)


def _bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _texts(value: object) -> tuple[str, ...] | None:
    if isinstance(value, list) and all(isinstance(v, str) and v for v in value):
        return tuple(value)
    return None


def _extensions(value: object) -> tuple[str, ...] | None:
    texts = _texts(value)
    if texts is None or any(not t.startswith(".") or len(t) < 2 for t in texts):
        return None
    return texts


def _modules(value: object) -> tuple[str, ...] | None:
    texts = _texts(value)
    if texts is None or any(_MODULE.fullmatch(t) is None for t in texts):
        return None
    return texts


def _signatures(value: object) -> tuple[tuple[int, bytes], ...] | None:
    if not isinstance(value, list):
        return None
    found: list[tuple[int, bytes]] = []
    for each in value:
        if not isinstance(each, dict) or each.keys() != {"offset", "hex"}:
            return None
        offset, text = each["offset"], each["hex"]
        if type(offset) is not int or offset < 0 or not isinstance(text, str):
            return None
        try:
            data = bytes.fromhex(text)
        except ValueError:
            return None
        if not data:
            return None
        found.append((offset, data))
    return tuple(found)


def _format(
    table: Mapping[str, Any], *, package: str, api: tuple[int, int]
) -> HandlerEntry:
    name = _name(table)
    fields = _Fields(table, name)

    def target(value: object) -> str | None:
        """A ``module:name`` path into the manifest's own package."""
        match = _TARGET.fullmatch(value) if isinstance(value, str) else None
        return (
            match[0]
            if match is not None and match[1].partition(".")[0] == package
            else None
        )

    fields.take("name", _text, name)
    handler = fields.take("handler", target, None)
    if handler is None:
        raise fields.error(
            "handler", f'is missing: name it as "{package}.module:Class"'
        )
    try:
        fmt = ArchiveFormat(name)
    except ArchiveyUsageError as exc:
        raise ManifestError(f"format {name!r}: {exc}") from exc
    sequential = fields.take("sequential", _bool, False)
    requires = fields.take("requires", _modules, ())
    entry = HandlerEntry(
        handler,
        fmt,
        extensions=fields.take("extensions", _extensions, ()),
        magic=fields.take("signatures", _signatures, ()),
        probe=fields.take("probe", target, None),
        supports_password=fields.take("password", _bool, False),
        requires=requires,
        install_hint=fields.take("install_hint", _text, None),
        sequential=sequential,
        uses_encoding=fields.take("encoding", _bool, False),
        non_seekable_reason=fields.take("non_seekable_reason", _text, None),
    )
    if unknown := fields.rest():
        raise ManifestError(
            f"format {name!r} has {_listed(unknown)}, which API {api[0]}.{api[1]} does "
            "not"
        )
    if sequential and entry.non_seekable_reason is not None:
        raise fields.error(
            "non_seekable_reason", "is for a format that is not sequential"
        )
    return entry


def _listed(keys: set[str]) -> str:
    return ", ".join(repr(key) for key in sorted(keys))
