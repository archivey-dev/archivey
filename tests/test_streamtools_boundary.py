"""``streamtools`` imports nothing from the rest of archivey (its package docstring).

The one allowed import is the ``override`` shim. Concept leaks are a review matter;
this test holds the import half of the rule.
"""

from __future__ import annotations

import ast
from pathlib import Path

from archivey.internal.streams import streamtools

_ALLOWED = ("archivey.internal.overrides", "archivey.internal.streams.streamtools")


def _archivey_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level > 1:
            # ``from .. import x`` leaves the package.
            names.append("archivey." + "." * node.level + (node.module or ""))
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return [n for n in names if n == "archivey" or n.startswith("archivey.")]


def test_streamtools_imports_only_itself_and_the_override_shim() -> None:
    package = Path(streamtools.__file__).parent
    offenders = {
        f"{path.name}: {name}"
        for path in sorted(package.glob("*.py"))
        for name in _archivey_imports(path)
        if not any(name == a or name.startswith(a + ".") for a in _ALLOWED)
    }
    assert offenders == set()
