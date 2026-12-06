"""``streamtools`` imports nothing from the rest of archivey (its package docstring).

The one allowed import is the ``override`` shim. Concept leaks are a review matter;
this test holds the import half of the rule.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

from archivey.internal.streams import streamtools

_PACKAGE = streamtools.__name__
_ALLOWED = ("archivey.internal.overrides", _PACKAGE)


def _module_package(path: Path, root: Path) -> str:
    """The package a module at ``path`` (under ``root``, the ``streamtools`` folder)
    resolves its relative imports against."""
    parts = path.relative_to(root).with_suffix("").parts[:-1]
    # A module's own name and an ``__init__`` both drop: either resolves against the
    # folder it sits in.
    return ".".join((_PACKAGE, *parts))


def _archivey_imports(path: Path, root: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = _module_package(path, root)
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            # Judged by where it lands: ``from .. import x`` stays inside the package
            # from a subpackage, and leaves it from the top level.
            relative = "." * node.level + (node.module or "")
            names.append(importlib.util.resolve_name(relative, package))
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return [n for n in names if n == "archivey" or n.startswith("archivey.")]


def _offenders(root: Path) -> set[str]:
    return {
        f"{path.relative_to(root).as_posix()}: {name}"
        for path in sorted(root.rglob("*.py"))
        for name in _archivey_imports(path, root)
        if not any(name == a or name.startswith(a + ".") for a in _ALLOWED)
    }


def test_streamtools_imports_only_itself_and_the_override_shim() -> None:
    assert _offenders(Path(streamtools.__file__).parent) == set()


def test_the_scan_reaches_subpackages_and_resolves_relative_imports(
    tmp_path: Path,
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "top.py").write_text("from ..callers_source import x\n")
    (sub / "inner.py").write_text(
        "from .. import base\n"
        "from ...kept_errors import KeptError\n"
        "import archivey.internal.streams.kept_errors\n"
    )
    assert _offenders(tmp_path) == {
        "top.py: archivey.internal.streams.callers_source",
        "sub/inner.py: archivey.internal.streams.kept_errors",
    }
