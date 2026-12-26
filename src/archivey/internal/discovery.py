"""Which installed packages ship archivey plugins, and the code of theirs that runs
(``openspec/changes/archive/2026-12-26-plugin-platform`` design.md §3).

:func:`find_plugins` is passive. It lists the ``archivey.plugins`` entry points without
loading them, and reads each package's ``archivey-manifest.toml`` as a file of the
distribution the entry point belongs to. It imports and runs nothing of any package.

:meth:`PluginPackage.load` is the one place where a manifest's text becomes code. The
import system finds a module by name on ``sys.path`` and knows nothing of
distributions, so a policy that allows ``archivey-zoo`` would also run whatever else
answers to its module names. ``load`` therefore ties each module it executes to a file
of that distribution: one distribution alone may expose the top-level name, and each
part of a dotted path is executed from a spec whose origin is the listed file. The
import system runs that spec (:class:`_OwnFilesOnly`), so its lock for each module
holds against a thread that imports the plugin by name meanwhile.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import json
import os
import re
import sys
import threading
import zipfile
import zlib
from collections.abc import Generator, Iterable, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import Any, Literal

from archivey.internal.caller_stop import add_plugin_package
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


class _DamagedListError(Exception):
    """The distribution's list of installed files does not parse."""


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
            PluginRefusedError: A part of the path is not the distribution's own file, or
                the module has no such name.
            Exception: Whatever a module raises while it runs, unchanged. Nothing is kept
                then, so a later call tries again.
        """
        if target not in self._loaded:
            self._loaded.setdefault(target, self._load(target))
        return self._loaded[target]

    def origin(self, target: str) -> str | None:
        """The file of the module that ``target`` (``"module:name"``) names, when the
        module is this package's own, or ``None`` when it is another package's (a
        library's).

        Raises:
            PluginRefusedError: The module is under this package's name and not among
                its files.
        """
        module = target.partition(":")[0]
        if module.partition(".")[0] != self.name:
            return None
        self.check_owner()
        files = self._files_of(module)
        if not files:
            raise PluginRefusedError(
                f"{self.provider} names the module {module!r}, and its list of "
                "installed files has no such module"
            )
        return files[0]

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
        add_plugin_package(os.path.join(self.root, self.name))
        loaded: ModuleType | None = None
        with _own_files_only(self, modules) as checked:
            # One part at a time: a part that the program imported from elsewhere is
            # refused before the next one runs. The finder goes in front again for each,
            # as a part may have put one of its own there.
            for module in modules:
                _put_finder_first()
                loaded = importlib.import_module(module)
                if module not in checked:
                    self._check_origin(module, getattr(loaded, "__spec__", None))
        try:
            return getattr(loaded, attribute)
        except AttributeError:
            raise PluginRefusedError(
                f"{self.provider} names {target!r}, and the module has no {attribute!r}"
            ) from None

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


class _OwnFilesOnly:
    """A finder in front of the others, which gives a plugin's module its spec only when
    the spec's origin is the plugin's own file.

    It answers in a thread that is inside :func:`_own_files_only`, and for the modules
    named there, and finds nothing otherwise. The import system asks it while it holds
    its lock for the module, and runs the very spec it gets."""

    def __init__(self) -> None:
        self._thread = threading.local()

    @contextlib.contextmanager
    def loading(
        self, package: PluginPackage, modules: list[str]
    ) -> Generator[set[str], None, None]:
        outer = getattr(self._thread, "asked", None)
        checked: set[str] = set()
        self._thread.asked = (package, modules, checked)
        try:
            yield checked
        finally:
            self._thread.asked = outer

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None = None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        asked = getattr(self._thread, "asked", None)
        if asked is None or fullname not in asked[1]:
            return None
        package, _, checked = asked
        spec = None
        for finder in tuple(sys.meta_path):
            find = None if finder is self else getattr(finder, "find_spec", None)
            if find is not None and (spec := find(fullname, path, target)) is not None:
                break
        package._check_origin(fullname, spec)
        checked.add(fullname)
        return spec


_finder = _OwnFilesOnly()
_placing = threading.Lock()


@contextlib.contextmanager
def _own_files_only(
    package: PluginPackage, modules: list[str]
) -> Generator[set[str], None, None]:
    """Within this, an import of ``modules`` in this thread runs files of ``package`` or
    raises :class:`PluginRefusedError`. Gives the set of those found that way: a module
    imported before is not in it."""
    with _finder.loading(package, modules) as checked:
        yield checked


def _put_finder_first() -> None:
    """A finder that another thread, or the module being imported, puts in front after
    this, during the import itself, is asked first. The module it gives is then refused
    only after it ran."""
    # An earlier copy stays in the list, where it is never asked first. Another thread
    # may be going through the list for an import of its own, and would skip a finder if
    # one were taken out.
    with _placing:
        if not sys.meta_path or sys.meta_path[0] is not _finder:
            sys.meta_path.insert(0, _finder)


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


def _field(dist: metadata.Distribution, field: str) -> str | None:
    """A field of the distribution's ``METADATA``, or ``None`` when a broken or
    hand-made one lacks it. ``dist.name`` and ``dist.version`` give ``None`` or raise
    then, by Python version."""
    try:
        if field not in dist.metadata:
            return None
        value: object = dist.metadata[field]
    except (KeyError, OSError, ValueError):
        return None
    return value if isinstance(value, str) else None


def find_plugins(only: str | None = None) -> tuple[FoundPlugin, ...]:
    """Every distribution with an ``archivey.plugins`` entry point, in the order of
    their names, or the one named ``only``. Reads the disk on every call.

    One whose metadata has no name is left out: ``providers=`` could not name it."""
    points: dict[str, list[metadata.EntryPoint]] = {}
    for point in _entry_points():
        name = None if point.dist is None else _field(point.dist, "Name")
        if name is not None:
            points.setdefault(_normalized(name), []).append(point)
    names = (
        sorted(points)
        if only is None
        else [n for n in points if n == _normalized(only)]
    )
    return tuple(_one_owner(_read(name, points[name]), points) for name in names)


def _entry_points() -> Iterable[metadata.EntryPoint]:
    # Any installed package's ``entry_points.txt`` can raise there, with whatever its
    # parser meets, and hide everyone's. They are read one by one then, which is slower:
    # it reads each package's name too.
    with contextlib.suppress(Exception):
        return metadata.entry_points(group=ENTRY_POINT_GROUP)
    points: list[metadata.EntryPoint] = []
    seen: set[str] = set()
    for dist in metadata.distributions():
        name = _field(dist, "Name")
        # The first on ``sys.path`` hides a later one, as it does in ``entry_points``.
        if name is None or _normalized(name) in seen:
            continue
        seen.add(_normalized(name))
        with contextlib.suppress(Exception):
            points += [p for p in dist.entry_points if p.group == ENTRY_POINT_GROUP]
    return points


def _read(provider: str, points: list[metadata.EntryPoint]) -> FoundPlugin:
    dist = points[0].dist
    assert dist is not None
    version = _field(dist, "Version") or "unknown"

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
    except PluginRefusedError as exc:
        return bad("refused", str(exc))
    except _DamagedListError as exc:
        return bad("unreadable", f"its list of installed files is damaged: {exc}")
    try:
        data = _manifest_bytes(dist, package)
    except (OSError, LookupError, ValueError, zipfile.BadZipFile, zlib.error) as exc:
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


def _one_owner(
    found: FoundPlugin, points: dict[str, list[metadata.EntryPoint]]
) -> FoundPlugin:
    """``found``, refused when another plugin has its top-level package too.

    ``points`` are those of every plugin, so the outcome is the same when the caller
    asks for one, and when the other's manifest is wrong."""
    if found.status == "refused":
        return found
    name = points[found.provider][0].value.strip()
    others = [
        provider
        for provider, theirs in sorted(points.items())
        if provider != found.provider
        and any(
            re.split(r"[.: \t]", each.value.strip(), maxsplit=1)[0] == name
            and each.dist is not None
            and _exposes(each.dist, name)
            for each in theirs
        )
    ]
    if not others:
        return found
    return FoundPlugin(
        found.provider,
        found.version,
        "refused",
        f"{', '.join(others)} has a package {name!r} too",
        manifest=found.manifest,
    )


def _files(dist: metadata.Distribution) -> list[metadata.PackagePath]:
    try:
        return list(dist.files or ())
    except Exception as exc:
        # Only the parser runs here, and it raises whatever a damaged list makes it
        # meet: ValueError, TypeError, csv.Error.
        raise _DamagedListError(str(exc)) from exc


def _package(dist: metadata.Distribution, provider: str, name: str) -> PluginPackage:
    prefix = f"{name}/"
    listed = frozenset(
        path
        for each in _files(dist)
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
        editable = json.loads(_text(dist, "direct_url.json") or "{}")
        if editable["dir_info"]["editable"] is not True:
            return []
    except (ValueError, KeyError, TypeError):
        return []
    directories: list[str] = []
    for each in _files(dist):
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
    owners: dict[str, None] = {}
    for dist in metadata.distributions():
        name = _field(dist, "Name")
        if name is not None and _exposes(dist, package):
            owners[_normalized(name)] = None
    return tuple(owners)


def _text(dist: metadata.Distribution, name: str) -> str | None:
    """A file of ``dist``'s metadata, with a replacement character for each byte that is
    not UTF-8, or ``None`` when it is missing or cannot be read."""
    try:
        return dist.read_text(name)
    except UnicodeDecodeError as exc:
        # It holds the bytes read, which nothing public gives otherwise.
        return exc.object.decode("utf-8", "replace")
    except (OSError, ValueError):
        return None


def _exposes(dist: metadata.Distribution, package: str) -> bool:
    """Whether ``dist`` installs a top-level module or package ``package``.

    An editable install that runs an import hook lists no directory, so it does not
    count here, nor does a list that cannot be read: one package's damage stops no
    other's plugin. The check of each module's origin covers both."""
    record = _text(dist, "RECORD")
    if record is None:
        # An older layout, which lists its top-level names.
        names: Iterable[str] = (_text(dist, "top_level.txt") or "").split()
        return package in names
    # In the text of ``RECORD``, which is a fraction of the time ``files`` takes.
    # A module's suffix ends the path, so that a backup of one (``x.py.bak``) is none.
    module = r'(?:\.py[cdw]?|\.so|\.[^/,]*\.(?:so|pyd))(?=[",\r]|$)'
    line = rf'^"?{re.escape(package)}(?:/|{module})'
    if re.search(line, record, re.MULTILINE | re.ASCII):
        return True
    # Without the comma after it: a file name with a comma in it is in quotes.
    return ".pth" in record and _exposes_by_pth(dist, package)


def _exposes_by_pth(dist: metadata.Distribution, package: str) -> bool:
    try:
        directories = _editable_directories(dist)
    except (PluginRefusedError, _DamagedListError):
        return False
    return any(
        os.path.isdir(os.path.join(directory, package))
        or os.path.isfile(os.path.join(directory, f"{package}.py"))
        for directory in directories
    )
