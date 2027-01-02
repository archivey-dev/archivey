"""Guard: a format reader uses only the listed part of ``BaseArchiveReader``.

``archivey.internal.backend_contract`` lists the private names of the base class a
reader subclass may override, call, set as a class flag, or read as state. This test
reads the source of every reader in ``src/`` and ``packages/`` and holds it to those
lists in both directions, so the lists stay the one true answer to "what of the base
class must I know to read a backend".

The check reads syntax, not live classes: it sees ``self.<name>`` and
``super().<name>`` inside a reader class, and the methods and class attributes the class
defines, and the same through the field of a class that does part of a reader's work
(``_PARTS``). A reader that reaches a base name some other way (``getattr``, another
variable bound to the reader) is not seen.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

import pytest

from archivey.internal import backend_contract

_REPO = Path(__file__).resolve().parent.parent
_BASE_FILE = _REPO / "src" / "archivey" / "internal" / "base_reader.py"
_BASE = "BaseArchiveReader"
# A class that does part of a reader's work, and the field it holds the reader in.
_PARTS = {"PluginNests": "_outer"}
_HOW = (
    "Either use a listed name, or add this one to "
    "archivey/internal/backend_contract.py with a line saying what it is for."
)


def _private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _source_files() -> Iterator[Path]:
    yield from sorted((_REPO / "src" / "archivey").rglob("*.py"))
    for package in sorted((_REPO / "packages").iterdir()):
        yield from sorted((package / "src").rglob("*.py"))


def _class_named(tree: ast.Module, name: str) -> ast.ClassDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == name
    )


def _base_names() -> tuple[set[str], set[str]]:
    """The base class's private methods, and its private attributes."""
    base = _class_named(ast.parse(_BASE_FILE.read_text(encoding="utf-8")), _BASE)
    methods = {
        node.name
        for node in base.body
        if isinstance(node, ast.FunctionDef) and _private(node.name)
    }
    attributes = set(_class_level_names(base))
    for node in ast.walk(base):
        if _on_self(node):
            attributes.add(node.attr)
    return methods, {name for name in attributes - methods if _private(name)}


def _class_level_names(cls: ast.ClassDef) -> Iterator[str]:
    """The names ``cls`` assigns in its own body."""
    for node in cls.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.Assign):
            targets = node.targets
        for target in targets:
            if isinstance(target, ast.Name):
                yield target.id


def _on_self(node: ast.AST) -> bool:
    """Whether ``node`` is ``self.<name>``."""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
    )


def _on_reader_of(part: str, node: ast.AST) -> bool:
    """Whether ``node`` is ``self.<field>.<name>``, ``field`` being where ``part``
    holds its reader."""
    return (
        isinstance(node, ast.Attribute)
        and _on_self(node.value)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == _PARTS[part]
    )


def _on_super(node: ast.AST) -> bool:
    """Whether ``node`` is ``super().<name>``."""
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "super"
    )


def _base_name_of(base: ast.expr) -> str:
    """``Base``, for a base written ``Base``, ``module.Base`` or ``Base[T]``."""
    if isinstance(base, ast.Subscript):
        base = base.value
    if isinstance(base, ast.Attribute):
        return base.attr
    return base.id if isinstance(base, ast.Name) else ""


def _part_classes() -> list[ast.ClassDef]:
    """The classes of :data:`_PARTS`."""
    return [
        node
        for path in _source_files()
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.ClassDef) and node.name in _PARTS
    ]


def _reader_classes() -> list[ast.ClassDef]:
    """Every class in the source that has ``BaseArchiveReader`` among its ancestors."""
    classes: list[ast.ClassDef] = []
    for path in _source_files():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ClassDef):
                classes.append(node)
    readers = {_BASE}
    grew = True
    while grew:
        grew = False
        for cls in classes:
            if cls.name not in readers and any(
                _base_name_of(base) in readers for base in cls.bases
            ):
                readers.add(cls.name)
                grew = True
    return [cls for cls in classes if cls.name in readers and cls.name != _BASE]


class _Uses:
    """What the readers use of the base class: each name, and the readers using it."""

    def __init__(self) -> None:
        methods, attributes = _base_names()
        self.base_methods = methods
        self.base_attributes = attributes
        self.overridden: dict[str, set[str]] = defaultdict(set)
        self.called: dict[str, set[str]] = defaultdict(set)
        self.flagged: dict[str, set[str]] = defaultdict(set)
        self.read: dict[str, set[str]] = defaultdict(set)
        self.assigned: dict[str, set[str]] = defaultdict(set)
        self.readers = _reader_classes()
        for cls in self.readers:
            self._scan(cls)
        self.parts = _part_classes()
        for cls in self.parts:
            for node in ast.walk(cls):
                if _on_reader_of(cls.name, node):
                    self._note_use(node, cls.name)

    def _scan(self, cls: ast.ClassDef) -> None:
        for node in cls.body:
            if isinstance(node, ast.FunctionDef) and node.name in self.base_methods:
                self.overridden[node.name].add(cls.name)
        for name in _class_level_names(cls):
            # ``_open_member = shared_impl`` replaces a base method as a ``def`` does.
            if name in self.base_methods:
                self.overridden[name].add(cls.name)
            elif name in self.base_attributes:
                self.flagged[name].add(cls.name)
        for node in ast.walk(cls):
            if _on_self(node) or _on_super(node):
                self._note_use(node, cls.name)

    def _note_use(self, node: ast.AST, user: str) -> None:
        assert isinstance(node, ast.Attribute)
        if node.attr in self.base_methods:
            self.called[node.attr].add(user)
        elif node.attr in self.base_attributes:
            self.read[node.attr].add(user)
            if isinstance(node.ctx, ast.Store):
                self.assigned[node.attr].add(user)


@pytest.fixture(scope="module")
def uses() -> _Uses:
    return _Uses()


def _unlisted(used: dict[str, set[str]], allowed: set[str]) -> dict[str, list[str]]:
    return {name: sorted(used[name]) for name in sorted(set(used) - allowed)}


def test_the_readers_are_found(uses: _Uses) -> None:
    """The scan sees the built-in readers and the plugin adapters."""
    names = {cls.name for cls in uses.readers}
    assert {"ZipReader", "TarReader", "RarReader", "SevenZipReader"} <= names
    assert {"IndexedReaderAdapter", "SequentialReaderAdapter"} <= names
    assert {cls.name for cls in uses.parts} == set(_PARTS)
    assert "PluginNests" in uses.read["_nest_level"]


def test_the_scan_sees_each_kind_of_use() -> None:
    """A reader using unlisted names in each way the scan knows is caught in each."""
    scan = _Uses()
    listed_methods = set(backend_contract.HOOKS) | set(backend_contract.HELPERS)
    listed_state = set(backend_contract.STATE) | set(backend_contract.FLAGS)
    by_def, by_assignment, call = sorted(scan.base_methods - listed_methods)[:3]
    flag, store = sorted(scan.base_attributes - listed_state)[:2]
    source = (
        "class Probe(BaseArchiveReader):\n"
        f"    {by_assignment} = None\n"
        f"    {flag} = True\n"
        f"    def {by_def}(self):\n"
        f"        self.{store} = self.{call}()\n"
    )
    probe = ast.parse(source).body[0]
    assert isinstance(probe, ast.ClassDef)
    scan._scan(probe)
    assert "Probe" in scan.overridden[by_def]
    assert "Probe" in scan.overridden[by_assignment]
    assert "Probe" in scan.called[call]
    assert "Probe" in scan.flagged[flag]
    assert "Probe" in scan.read[store]
    assert "Probe" in scan.assigned[store]


def test_a_reader_overrides_only_hooks(uses: _Uses) -> None:
    unlisted = _unlisted(uses.overridden, set(backend_contract.HOOKS))
    assert not unlisted, f"Readers override base methods that are not hooks. {_HOW}"


def test_a_reader_calls_only_helpers_and_hooks(uses: _Uses) -> None:
    allowed = set(backend_contract.HELPERS) | set(backend_contract.HOOKS)
    unlisted = _unlisted(uses.called, allowed)
    assert not unlisted, f"Readers call base methods that are not helpers. {_HOW}"


def test_a_reader_sets_only_listed_flags(uses: _Uses) -> None:
    unlisted = _unlisted(uses.flagged, set(backend_contract.FLAGS))
    assert not unlisted, f"Readers set base class attributes that are not flags. {_HOW}"


def test_a_reader_reads_only_listed_state(uses: _Uses) -> None:
    allowed = set(backend_contract.STATE) | set(backend_contract.FLAGS)
    unlisted = _unlisted(uses.read, allowed)
    assert not unlisted, f"Readers read base attributes that are not listed. {_HOW}"


def test_a_reader_assigns_only_settable_state(uses: _Uses) -> None:
    # A flag may also be set per instance, by a reader that learns it at open.
    allowed = backend_contract.SETTABLE_STATE | set(backend_contract.FLAGS)
    unlisted = _unlisted(uses.assigned, allowed)
    assert not unlisted, (
        "Readers assign base attributes that are not in SETTABLE_STATE. "
        "The base class owns the rest."
    )


def test_every_listed_name_is_used(uses: _Uses) -> None:
    """A listed name no reader uses comes off the list, so the list stays short."""
    unused = {
        "HOOKS": sorted(set(backend_contract.HOOKS) - set(uses.overridden)),
        "HELPERS": sorted(set(backend_contract.HELPERS) - set(uses.called)),
        "FLAGS": sorted(set(backend_contract.FLAGS) - set(uses.flagged)),
        "STATE": sorted(set(backend_contract.STATE) - set(uses.read)),
        "SETTABLE_STATE": sorted(backend_contract.SETTABLE_STATE - set(uses.assigned)),
    }
    assert not any(unused.values()), unused


def test_every_listed_name_is_the_base_classs(uses: _Uses) -> None:
    methods = set(backend_contract.HOOKS) | set(backend_contract.HELPERS)
    attributes = set(backend_contract.FLAGS) | set(backend_contract.STATE)
    assert methods <= uses.base_methods, sorted(methods - uses.base_methods)
    assert attributes <= uses.base_attributes, sorted(attributes - uses.base_attributes)
    assert backend_contract.SETTABLE_STATE <= set(backend_contract.STATE)


def test_each_name_is_on_one_list() -> None:
    lists = [
        set(backend_contract.HOOKS),
        set(backend_contract.HELPERS),
        set(backend_contract.FLAGS),
        set(backend_contract.STATE),
    ]
    assert sum(len(names) for names in lists) == len(set().union(*lists))


def _calls_of(name: str) -> list[tuple[str, str]]:
    """Where the source calls a method called ``name``: the class and the function."""
    found: list[tuple[str, str]] = []

    def visit(node: ast.AST, cls: str, function: str) -> None:
        if isinstance(node, ast.ClassDef):
            cls = node.name
        elif isinstance(node, ast.FunctionDef):
            function = node.name
        elif isinstance(node, ast.Attribute) and node.attr == name:
            found.append((cls, function))
        for child in ast.iter_child_nodes(node):
            visit(child, cls, function)

    for path in _source_files():
        visit(ast.parse(path.read_text(encoding="utf-8")), "", "")
    return found


def test_one_function_reads_small_members() -> None:
    """``_small_member_data`` moves the shared handle, and a reader opened without
    ``concurrent_operations`` has no lock on it. The live-stream gate, the limits and
    the scope of callbacks are the caller's part, so there is one caller. A new way to
    read a small member goes through that one."""
    assert _calls_of("_small_member_data") == [(_BASE, "_whole_small_member")]
