"""``WalkStream``, the stream a TAR walk reads (``tar/walk_stream.py``)."""

from __future__ import annotations

import ast
from pathlib import Path

from archivey.internal.backends import tar
from archivey.internal.backends.tar.walk_stream import WalkStream

# What a salvage walk of a segmented stream sets once, when it starts.
_SET_BY_THE_READER = {"spaces"}


def _assignments_outside(tree: ast.AST, owner: str) -> list[ast.Attribute]:
    """Every attribute ``tree`` assigns or deletes outside the class ``owner``."""
    found: list[ast.Attribute] = []
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef) and node.name == owner:
            continue
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load):
            found.append(node)
        found += _assignments_outside(node, owner)
    return found


def test_only_the_walk_stream_says_where_the_stream_stands() -> None:
    """The position, the held block and the window change together, and a walk that
    repaired one of them by hand could leave the others behind. So only
    ``WalkStream`` assigns them; the walker calls a method that says what happened.
    The fields with a name other classes use too count only on a walker's ``io``."""
    state = set(WalkStream.__slots__) - _SET_BY_THE_READER
    shared = {"size", "stream", "hold", "_restarts"}
    wrong = []
    for path in sorted(Path(tar.__file__).parent.glob("*.py")):
        for target in _assignments_outside(ast.parse(path.read_text()), "WalkStream"):
            on_io = ast.unparse(target.value).split(".")[-1] in ("io", "_io")
            if target.attr in state and (on_io or target.attr not in shared):
                wrong.append(f"{path.name}:{target.lineno}: {ast.unparse(target)}")
    assert wrong == []
