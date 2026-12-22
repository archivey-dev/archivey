"""Which installed packages ship archivey plugins, and the code of theirs that runs
(``openspec/changes/plugin-platform`` design.md §3).

:func:`find_plugins` is passive. It lists the ``archivey.plugins`` entry points without
loading them, and reads each package's ``archivey-manifest.toml`` as a file of the
distribution the entry point belongs to. It imports and runs nothing of any package.

:meth:`PluginPackage.load` is the one place where a manifest's text becomes code. The
import system finds a module by name on ``sys.path`` and knows nothing of
distributions, so a policy that allows ``archivey-zoo`` would also run whatever else
answers to its module names. ``load`` therefore ties each module it executes to a file
of that distribution: one distribution alone may expose the top-level name, and each
part of a dotted path is executed from a spec whose origin is the listed file.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import os
import re
import sys
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from importlib import metadata
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any, Literal

from archivey.internal.manifest import (
    API_VERSION,
    MAX_MANIFEST_BYTES,
    Manifest,
    ManifestError,
    read_manifest,
)
from archivey.internal.providers import CORE_PROVIDER

ENTRY_POINT_GROUP = "archivey.plugins"
MANIFEST_NAME = "archivey-manifest.toml"

PluginStatus = Literal["found", "refused", "unreadable", "incompatible"]
"""``refused``: the package's metadata does not say whose files its code is, or two
packages claim the name. ``unreadable``: the manifest is missing or wrong.
``incompatible``: it asks for a plugin API this archivey does not offer."""


class PluginRefusedError(Exception):
    """Why a package's code may not run. The caller turns it into its own error."""


@dataclass(frozen=True)
class FoundPlugin:
    """One distribution with an ``archivey.plugins`` entry point.

    ``provider`` is its normalized name. ``package`` and ``manifest`` are set when it is
    ``"found"``, and ``manifest`` for ``"incompatible"`` too, with the names of its
    formats. ``reason`` says what is wrong for any other status than ``"found"``."""

    provider: str
    version: str
    status: PluginStatus
    reason: str | None = None
    package: PluginPackage | None = None
    manifest: Manifest | None = None


@dataclass(frozen=True)
class PluginPackage:
    """The top-level package ``name`` of one distribution, and which files are its own.

    ``root`` holds the package's directory. ``listed`` is the distribution's file list
    under it, as ``/``-separated paths, or ``None`` for an editable install, whose list
    names no file of the package: there the directory itself stands for the list."""

    provider: str
    name: str
    root: str
    listed: frozenset[str] | None
    _loaded: dict[str, Any] = field(
        default_factory=dict, repr=False, compare=False, hash=False
    )

    def _files_of(self, module: str) -> list[str]:
        """The files that may hold ``module``, of the ones the distribution lists."""
        base = module.replace(".", "/")
        candidates = [f"{base}/__init__.py", f"{base}.py"]
        if self.listed is None:
            return [
                path
                for each in candidates
                if os.path.isfile(path := os.path.join(self.root, *each.split("/")))
            ]
        return [
            os.path.join(self.root, *each.split("/"))
            for each in candidates
            if each in self.listed
        ]

    def load(self, target: str) -> Any:
        """The object that ``target`` (``"module:name"``) names in this package.

        Raises:
            PluginRefusedError: A part of the path is not the distribution's own file.
        """
        with _loading:
            if target not in self._loaded:
                self._loaded[target] = self._load(target)
            return self._loaded[target]

    def check_owner(self) -> None:
        """Refuse a package that another installed distribution has too.

        Reads the file list of everything installed, once for each package."""
        others = [p for p in _exposing(self.name) if p != self.provider]
        if others:
            raise PluginRefusedError(
                f"the package {self.name!r} belongs to {self.provider} and to "
                f"{', '.join(others)}, so its name does not say whose code would run"
            )

    def _load(self, target: str) -> Any:
        dotted, _, attribute = target.partition(":")
        parts = dotted.split(".")
        assert parts[0] == self.name, target
        modules = [".".join(parts[: i + 1]) for i in range(len(parts))]
        # All of them before the first one runs.
        for module in modules:
            if not self._files_of(module):
                raise PluginRefusedError(
                    f"{self.provider} names the module {module!r}, and its list of "
                    "installed files has no such module"
                )
        self.check_owner()
        loaded: ModuleType | None = None
        for module in modules:
            loaded = self._module(module, parent=loaded)
        try:
            return getattr(loaded, attribute)
        except AttributeError:
            raise PluginRefusedError(
                f"{self.provider} names {target!r}, and the module has no {attribute!r}"
            ) from None

    def _module(self, module: str, *, parent: ModuleType | None) -> ModuleType:
        """Import one part of a dotted path, its parent being imported already."""
        present = sys.modules.get(module)
        if present is not None:
            self._check_origin(module, getattr(present, "__spec__", None))
            return present
        spec = _find_spec(module, None if parent is None else parent.__path__)
        self._check_origin(module, spec)
        assert spec is not None and spec.loader is not None
        # This spec, and not the name again: a second lookup could find another file.
        made = importlib.util.module_from_spec(spec)
        sys.modules[module] = made
        try:
            spec.loader.exec_module(made)
        except BaseException:
            sys.modules.pop(module, None)
            raise
        # A module may put another object in its place, as ``import`` allows.
        made = sys.modules.get(module, made)
        if parent is not None:
            setattr(parent, module.rpartition(".")[2], made)
        return made

    def _check_origin(self, module: str, spec: object) -> None:
        origin = getattr(spec, "origin", None)
        if (
            isinstance(origin, str)
            and getattr(spec, "loader", None) is not None
            and any(_same_file(origin, own) for own in self._files_of(module))
        ):
            return
        found = f"it is found at {origin}" if origin else "nothing says where it is"
        raise PluginRefusedError(
            f"the module {module!r} would not come from {self.provider}: {found}"
        )


# One plugin module at a time. Python's own lock for a module is not public, so a thread
# that imports the same module by name meanwhile may see it half made, as with any use
# of ``module_from_spec``.
_loading = threading.RLock()


def _find_spec(module: str, path: Any) -> ModuleSpec | None:
    """Where the import system finds ``module``, without running anything: ``path`` is
    its parent's ``__path__``, or ``None`` for a top-level name. This is the search of
    ``import`` itself. ``importlib.util.find_spec`` imports the parents of a dotted name
    first."""
    for finder in tuple(sys.meta_path):
        find = getattr(finder, "find_spec", None)
        if find is not None and (spec := find(module, path, None)) is not None:
            return spec
    return None


def _same_file(one: str, other: str) -> bool:
    if os.path.normcase(one) == os.path.normcase(other):
        return True
    # A linked directory on ``sys.path``. A path inside a zip file is no file, and is
    # compared as text above.
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def find_plugins(only: str | None = None) -> tuple[FoundPlugin, ...]:
    """Every distribution with an ``archivey.plugins`` entry point, in the order of
    their names, or the one named ``only``. Reads the disk on every call."""
    points: dict[str, list[metadata.EntryPoint]] = {}
    for point in metadata.entry_points(group=ENTRY_POINT_GROUP):
        dist = point.dist
        if dist is None:
            continue
        points.setdefault(_normalized(dist.name), []).append(point)
    names = sorted(points) if only is None else [n for n in points if n == only]
    found = [_read(name, points[name]) for name in names]
    return tuple(_one_owner(found))


def _read(provider: str, points: list[metadata.EntryPoint]) -> FoundPlugin:
    dist = points[0].dist
    assert dist is not None
    version = str(dist.version)

    def bad(
        status: PluginStatus, reason: str, manifest: Manifest | None = None
    ) -> FoundPlugin:
        return FoundPlugin(provider, version, status, reason, manifest=manifest)

    if provider == CORE_PROVIDER:
        return bad("refused", "archivey's own formats are not a plugin's")
    if len(points) > 1:
        return bad("refused", f"it has {len(points)} {ENTRY_POINT_GROUP} entry points")
    name = points[0].value.strip()
    if not name.isidentifier():
        return bad(
            "refused",
            f"its entry point names {name!r}, which is not a top-level package",
        )
    if name == CORE_PROVIDER or name in sys.stdlib_module_names:
        return bad("refused", f"the package {name!r} is not its own")
    try:
        package = _package(dist, provider, name)
        data = _manifest_bytes(dist, package)
    except PluginRefusedError as exc:
        return bad("refused", str(exc))
    except OSError as exc:
        return bad("unreadable", f"its {MANIFEST_NAME} could not be read: {exc}")
    try:
        manifest = read_manifest(data, package=name)
    except ManifestError as exc:
        return bad("unreadable", f"its {MANIFEST_NAME} is wrong: {exc}")
    if not manifest.compatible:
        return bad(
            "incompatible",
            f"it needs version {manifest.api[0]}.{manifest.api[1]} of archivey's plugin "
            f"API, and this archivey has {API_VERSION[0]}.{API_VERSION[1]}",
            manifest,
        )
    return FoundPlugin(provider, version, "found", None, package, manifest)


def _one_owner(found: list[FoundPlugin]) -> Iterator[FoundPlugin]:
    """Refuse every plugin whose top-level package another plugin has too."""
    owners: dict[str, list[str]] = {}
    for each in found:
        if each.package is not None:
            owners.setdefault(each.package.name, []).append(each.provider)
    for each in found:
        if each.package is not None and len(owners[each.package.name]) > 1:
            others = [p for p in owners[each.package.name] if p != each.provider]
            yield FoundPlugin(
                each.provider,
                each.version,
                "refused",
                f"{', '.join(others)} has a package {each.package.name!r} too",
            )
        else:
            yield each


def _package(dist: metadata.Distribution, provider: str, name: str) -> PluginPackage:
    prefix = f"{name}/"
    listed = frozenset(
        path
        for each in dist.files or ()
        if (path := each.as_posix()).startswith(prefix) and ".." not in each.parts
    )
    if listed:
        return PluginPackage(provider, name, str(dist.locate_file("")), listed)
    for directory in _editable_directories(dist):
        if os.path.isdir(os.path.join(directory, name)):
            return PluginPackage(provider, name, directory, None)
    raise PluginRefusedError(
        f"its list of installed files has no package {name!r}, so nothing says which "
        "code is its own"
    )


def _editable_directories(dist: metadata.Distribution) -> list[str]:
    """The directories an editable install puts on ``sys.path``: the lines of its
    ``.pth`` file. None for another install."""
    try:
        editable = json.loads(dist.read_text("direct_url.json") or "{}")
        if editable["dir_info"]["editable"] is not True:
            return []
    except (ValueError, KeyError, TypeError):
        return []
    directories: list[str] = []
    for each in dist.files or ():
        if len(each.parts) != 1 or each.suffix != ".pth":
            continue
        try:
            text = each.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            line = line.strip()
            if line.startswith(("import ", "import\t")):
                raise PluginRefusedError(
                    f"it is an editable install whose {each} runs code, so nothing says "
                    "which files are its own. Install it in a mode that lists a "
                    "directory"
                )
            if line and not line.startswith("#"):
                directories.append(os.path.join(str(dist.locate_file("")), line))
    return directories


def _manifest_bytes(dist: metadata.Distribution, package: PluginPackage) -> bytes:
    path = f"{package.name}/{MANIFEST_NAME}"
    if package.listed is None:
        with open(os.path.join(package.root, package.name, MANIFEST_NAME), "rb") as f:
            return f.read(MAX_MANIFEST_BYTES + 1)
    if path not in package.listed:
        raise FileNotFoundError(f"its list of installed files has no {path}")
    # Through the distribution, which may be inside a zip file on ``sys.path``.
    located: Any = dist.locate_file(path)
    with located.open("rb") as f:
        return f.read(MAX_MANIFEST_BYTES + 1)


@functools.cache
def _exposing(package: str) -> tuple[str, ...]:
    """The distributions that install a top-level module or package ``package``.

    This reads the file list of everything installed, so it waits until a plugin's code
    is about to run, and is asked once for each package."""
    # In the text of ``RECORD``, which is a fraction of the time ``files`` takes.
    line = re.compile(
        rf'^"?{re.escape(package)}(?:/|\.py[cdw]?\b|\.so\b|\.[^/,]*\.(?:so|pyd)\b)',
        re.MULTILINE,
    )
    owners: dict[str, None] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if not isinstance(name, str):
            continue
        record = dist.read_text("RECORD")
        if record is None:
            # An older layout, which lists its top-level names.
            names: Iterable[str] = (dist.read_text("top_level.txt") or "").split()
            exposes = package in names
        else:
            exposes = line.search(record) is not None
            if not exposes and ".pth," in record:
                exposes = _exposes_by_pth(dist, package)
        if exposes:
            owners[_normalized(name)] = None
    return tuple(owners)


def _exposes_by_pth(dist: metadata.Distribution, package: str) -> bool:
    try:
        directories = _editable_directories(dist)
    except PluginRefusedError:
        return False
    return any(
        os.path.isdir(os.path.join(directory, package))
        or os.path.isfile(os.path.join(directory, f"{package}.py"))
        for directory in directories
    )
