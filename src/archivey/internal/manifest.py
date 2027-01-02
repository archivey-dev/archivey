"""The data file a plugin package describes its formats in, ``archivey-manifest.toml``
(``openspec/changes/archive/2026-12-26-plugin-platform`` design.md §1).

archivey reads it as a file: nothing of the package is imported or run. It says the same
as an entry of core's own table (``format_table``), and becomes one: a
:class:`~archivey.internal.format_table.HandlerEntry` whose code is named by dotted
path.

::

    api = "1.0"

    [[format]]
    name = "ace"
    extensions = [".ace"]
    signatures = [{ offset = 7, hex = "2a2a4143452a2a" }]
    handler = "archivey_ace.reader:AceHandler"

    [[codec]]
    name = "zoz"
    signatures = [{ offset = 0, hex = "5a4f5a" }]
    handler = "archivey_ace.zoz:ZozHandler"

A ``[[codec]]`` is a compressed file type, which a ``CodecHandler`` decodes, and a
``[[method]]`` is a compression method that only containers use, such as ZIP's Shrink.
``experimental = true``, beside ``api``, is for a package that comes after every other
one: a format that another package reads too stays with that package.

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
from typing import Any, TypeAlias, TypeVar

from archivey.exceptions import ArchiveyUsageError
from archivey.internal.format_table import HandlerCodecEntry, HandlerEntry
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    StreamFormat,
)

API_VERSION = (1, 3)
"""The plugin interface this archivey offers, as ``(major, minor)``. It has numbers of
its own: within a major it only grows, and a minor counts what was added. A manifest's
``api = "1.2"`` runs on major 1 from minor 2."""

MAX_MANIFEST_BYTES = 1 << 20
"""A larger file is refused unread. The largest of archivey's own is a few KiB."""

EntryName: TypeAlias = ContainerFormat | StreamFormat | CompressionAlgorithm

_KINDS: dict[str, type[EntryName]] = {
    "format": ContainerFormat,
    "codec": StreamFormat,
    "method": CompressionAlgorithm,
}
"""The tables of a manifest, each with the type its ``name`` is of."""

_T = TypeVar("_T")

_EXPERIMENTAL_API = (1, 3)
"""The first version with the ``experimental`` key."""

_API = re.compile(r"(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*|Z")
"""Lower case, but for ``Z``, the name archivey has always had for Unix compress."""
_TARGET = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):([A-Za-z_]\w*)", re.ASCII)
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)


class ManifestError(Exception):
    """What is wrong with a manifest. Kept as the provider's reason, never raised to a
    caller: a bad plugin package does not stop archivey."""


@dataclass(frozen=True)
class Manifest:
    """A manifest as read. ``names`` are its entries' names, for any ``api``: a
    :class:`~archivey.types.ContainerFormat` for a ``[[format]]``, a
    :class:`~archivey.types.StreamFormat` for a ``[[codec]]`` and a
    :class:`~archivey.types.CompressionAlgorithm` for a ``[[method]]``. ``formats`` and
    ``codecs`` (the last two) are empty unless :attr:`compatible`."""

    api: tuple[int, int]
    names: tuple[EntryName, ...]
    formats: tuple[HandlerEntry, ...] = ()
    codecs: tuple[HandlerCodecEntry, ...] = ()
    experimental: bool = False
    """Whether the package takes no format that another package reads. ``False`` too
    when the manifest is not :attr:`compatible`, as nothing of it is used then."""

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
    tables = {kind: _tables(document, kind) for kind in _KINDS}
    names: list[EntryName] = []
    for kind, role in _KINDS.items():
        texts = [_name(table, kind) for table in tables[kind]]
        if len(set(texts)) != len(texts):
            raise ManifestError(f"it lists a {kind} twice: {', '.join(texts)}")
        names += map(role, texts)
    envelope = Manifest(api, tuple(names))
    if not envelope.compatible:
        return envelope
    known = {"api", *_KINDS}
    if api >= _EXPERIMENTAL_API:
        known.add("experimental")
    if unknown := document.keys() - known:
        raise ManifestError(
            f"it has {_listed(unknown)}, which API {api[0]}.{api[1]} does not"
        )
    experimental = _bool(document.get("experimental", False))
    if experimental is None:
        raise ManifestError(
            f"its experimental is {_shown(document['experimental'])}, not true or false"
        )
    if not names:
        raise ManifestError("it lists no [[format]], [[codec]] or [[method]]")
    formats = tuple(_format(t, package=package, api=api) for t in tables["format"])
    earlier: list[ArchiveFormat] = []
    for entry in formats:
        for base, _check in entry.refines:
            # Formats are registered in this order, and a check goes with the wider
            # format's entry, which has to be there by then.
            if base not in earlier:
                raise ManifestError(
                    f"format {entry.format.container.value!r}: refines names "
                    f"{base.container.value!r}, which is no earlier format of this file"
                )
        earlier.append(entry.format)
    return Manifest(
        api,
        envelope.names,
        formats,
        tuple(
            _codec(t, kind, package=package, api=api)
            for kind in ("codec", "method")
            for t in tables[kind]
        ),
        experimental,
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


def _tables(document: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    tables = document.get(kind, [])
    if not isinstance(tables, list) or not all(isinstance(t, dict) for t in tables):
        raise ManifestError(f"its {kind}s are not [[{kind}]] tables")
    return tables


def _name(table: Mapping[str, Any], kind: str) -> str:
    name = table.get("name")
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ManifestError(
            f"a {kind}'s name is {_shown(name)}: use lower-case ASCII letters, digits, "
            "'.', '_' and '-'"
        )
    return name


class _Fields:
    """The keys of one entry, each read once with its type checked."""

    def __init__(self, table: Mapping[str, Any], kind: str, package: str) -> None:
        self._left = dict(table)
        self.name = _name(table, kind)
        del self._left["name"]
        self._who = f"{kind} {self.name!r}"
        self._package = package

    def error(self, key: str, problem: str) -> ManifestError:
        return ManifestError(f"{self._who}: {key} {problem}")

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

    def target(self, value: object) -> str | None:
        """A ``module:name`` path into the manifest's own package."""
        match = _TARGET.fullmatch(value) if isinstance(value, str) else None
        if match is None or match[1].partition(".")[0] != self._package:
            return None
        return match[0]

    def refinements(
        self, value: object
    ) -> tuple[tuple[ArchiveFormat, str], ...] | None:
        """``{ format, check }`` tables: a format of this manifest, and the path of the
        function that tells this one from it."""
        if not isinstance(value, list):
            return None
        found = []
        for each in value:
            if not isinstance(each, dict) or each.keys() != {"format", "check"}:
                return None
            base, check = each["format"], self.target(each["check"])
            if not isinstance(base, str) or _NAME.fullmatch(base) is None or not check:
                return None
            found.append((ArchiveFormat(base), check))
        return tuple(found)

    def handler(self) -> str:
        handler = self.take("handler", self.target, None)
        if handler is None:
            raise self.error(
                "handler", f'is missing: name it as "{self._package}.module:Class"'
            )
        return handler

    def done(self, api: tuple[int, int]) -> None:
        """Refuse the keys nothing has taken."""
        if self._left:
            raise ManifestError(
                f"{self._who} has {_listed(set(self._left))}, which API "
                f"{api[0]}.{api[1]} does not"
            )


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
    fields = _Fields(table, "format", package)
    try:
        fmt = ArchiveFormat(fields.name)
    except ArchiveyUsageError as exc:
        raise ManifestError(f"format {fields.name!r}: {exc}") from exc
    sequential = fields.take("sequential", _bool, False)
    entry = HandlerEntry(
        fields.handler(),
        fmt,
        extensions=fields.take("extensions", _extensions, ()),
        magic=fields.take("signatures", _signatures, ()),
        probe=fields.take("probe", fields.target, None),
        supports_password=fields.take("password", _bool, False),
        requires=fields.take("requires", _modules, ()),
        install_hint=fields.take("install_hint", _text, None),
        sequential=sequential,
        uses_encoding=fields.take("encoding", _bool, False),
        non_seekable_reason=fields.take("non_seekable_reason", _text, None),
        refines=fields.take("refines", fields.refinements, ()),
        salvage=fields.take("salvage", _bool, False),
        api=api,
    )
    fields.done(api)
    if sequential and entry.non_seekable_reason is not None:
        raise fields.error(
            "non_seekable_reason", "is for a format that is not sequential"
        )
    return entry


def _codec(
    table: Mapping[str, Any], kind: str, *, package: str, api: tuple[int, int]
) -> HandlerCodecEntry:
    """A ``[[codec]]``, or a ``[[method]]``, which has no file of its own to find."""
    fields = _Fields(table, kind, package)
    handler = fields.handler()
    requires = fields.take("requires", _modules, ())
    speedups = fields.take("speedups", _modules, ())
    if both := set(requires) & set(speedups):
        raise fields.error("speedups", f"lists {_listed(both)}, and requires does too")
    install_hint = fields.take("install_hint", _text, None)
    if kind == "method":
        entry = HandlerCodecEntry(
            handler,
            CompressionAlgorithm(fields.name),
            requires=requires,
            speedups=speedups,
            install_hint=install_hint,
        )
    else:
        entry = HandlerCodecEntry(
            handler,
            StreamFormat(fields.name),
            extensions=fields.take("extensions", _extensions, ()),
            magic=fields.take("signatures", _signatures, ()),
            probe=fields.take("probe", fields.target, None),
            requires=requires,
            speedups=speedups,
            install_hint=install_hint,
        )
    fields.done(api)
    return entry


def _listed(keys: set[str]) -> str:
    return ", ".join(repr(key) for key in sorted(keys))
