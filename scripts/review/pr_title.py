#!/usr/bin/env python3
"""Check a pull request title against ``[type] Area: what changes``.

`CONTRIBUTING.md` §"Pull request titles" is the rule, and says what each type and area
means. The PR dashboard (`pr_dashboard.py`) runs `title_problem` on every open pull
request and reports a bad title. By hand, before opening one:

    python3 scripts/review/pr_title.py "[fix] ISO: read a damaged UDF directory"

It prints what is wrong and exits 1, or prints nothing and exits 0. Stdlib only.
"""

from __future__ import annotations

import re
import sys

#: What kind of change it is. None of them decides whether a release is a patch or a
#: minor: `CONTRIBUTING.md` §"Cutting a release" says what does.
TYPES = (
    "fix",
    "feature",
    "speed",
    "cleanup",
    "move",
    "docs",
    "test",
    "ci",
    "deps",
    "release",
)
#: The areas a title names at most, and the words in each. A sentence with a colon in it
#: is not an area.
MAX_AREAS = 3
MAX_AREA_WORDS = 3

_TYPE = re.compile(r"\[([^\]]*)\] (?=\S)")


def title_problem(title: str) -> str | None:
    """What is wrong with the title, in one line, or ``None`` when it fits."""
    m = _TYPE.match(title)
    if m is None:
        return "Start the title with `[type] Area: what changes`"
    kind = m[1].removesuffix("!")
    if kind not in TYPES:
        return f"`[{m[1][:20]}]` is not a type; use one of {', '.join(TYPES)}"
    if kind == "release":
        # It names the version, not an area. A change to the release script is `ci`.
        if re.match(r"(Start )?\d+\.\d", title[m.end() :]):
            return None
        return "Follow `[release]` with the version: `[release] 0.7.0`"
    areas, colon, what = title[m.end() :].partition(": ")
    if not colon or not what.strip():
        return (
            f"Name the area and a colon after the type: `[{m[1]}] Area: what changes`"
        )
    names = areas.split(",")
    if len(names) > MAX_AREAS:
        return f"Name at most {MAX_AREAS} areas, or `Formats` for more"
    if not all(0 < len(name.split()) <= MAX_AREA_WORDS for name in names):
        return f"Name each area in 1 to {MAX_AREA_WORDS} words before the first colon"
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print('usage: pr_title.py "<title>"', file=sys.stderr)
        return 2
    problem = title_problem(argv[0])
    if problem:
        print(problem)
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
