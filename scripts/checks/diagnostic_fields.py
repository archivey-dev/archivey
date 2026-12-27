#!/usr/bin/env python3
"""Write or check the table of diagnostic fields in ``docs/api.md``.

``diagnostic.context`` is a ``DiagnosticContext`` whose other fields depend on its
``kind``. The table lists them for each code, and its rows come from the code, so that a
new code or field shows up there. ``tests/test_diagnostic_contexts.py`` fails when the
table is stale.

Usage::

    python scripts/checks/diagnostic_fields.py --write   # rewrite the table
    python scripts/checks/diagnostic_fields.py           # exit 1 if it is stale
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import typing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "docs" / "api.md"
START = "<!-- diagnostic fields: written by scripts/checks/diagnostic_fields.py --write -->\n"
END = "<!-- end of diagnostic fields -->\n"

#: The fields every context answers, on ``DiagnosticContext`` itself.
SHARED = frozenset({"kind", "archive_name", "member_name", "member_id"})


def _type(annotation: object) -> str:
    """The type a reader of the table needs: a choice of strings is a ``str``."""
    if typing.get_origin(annotation) is typing.Literal:
        return "str"
    if isinstance(annotation, type) and not typing.get_args(annotation):
        return annotation.__name__
    parts = typing.get_args(annotation)
    if parts and typing.get_origin(annotation) is not tuple:
        shown = dict.fromkeys(
            "None" if part is type(None) else _type(part) for part in parts
        )
        return " or ".join(shown)
    return f"tuple of {_type(parts[0])}" if parts else str(annotation)


def table() -> str:
    """The table, one row per context kind, in the order of ``DiagnosticCode``."""
    from archivey.diagnostics import _CODE_CONTEXT_KINDS, DiagnosticCode
    from archivey.internal.diagnostic_contexts import CLASS_OF_KIND

    codes: dict[str, list[str]] = {}
    for code in DiagnosticCode:
        kinds = _CODE_CONTEXT_KINDS[code]
        for kind in (kinds,) if isinstance(kinds, str) else kinds:
            codes.setdefault(kind, []).append(code.name)
    lines = ["| Codes | `kind` | Other fields |", "| --- | --- | --- |"]
    for kind, names in codes.items():
        cls = typing.cast(type, CLASS_OF_KIND[kind])
        hints = typing.get_type_hints(cls)
        fields = [
            f"`{field.name}` ({_type(hints[field.name])})"
            for field in dataclasses.fields(typing.cast(typing.Any, cls))
            if field.name not in SHARED
        ]
        lines.append(
            f"| {', '.join(f'`{name}`' for name in names)} | `{kind}` "
            f"| {', '.join(fields)} |"
        )
    return "\n".join(lines) + "\n"


def page_with_table(page: str) -> str:
    """``page`` with a fresh table between the two markers."""
    before, rest = page.split(START)
    _, after = rest.split(END)
    return f"{before}{START}\n{table()}\n{END}{after}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    page = PAGE.read_text(encoding="utf-8")
    fresh = page_with_table(page)
    if fresh == page:
        return 0
    if args.write:
        PAGE.write_text(fresh, encoding="utf-8")
        return 0
    print(f"{PAGE} is stale: run scripts/checks/diagnostic_fields.py --write")
    return 1


if __name__ == "__main__":
    sys.exit(main())
