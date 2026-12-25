"""The pull request title rule (`CONTRIBUTING.md` §"Pull request titles")."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "pr_title.py"

_spec = importlib.util.spec_from_file_location("pr_title", SCRIPT)
assert _spec is not None and _spec.loader is not None
pr_title = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pr_title
_spec.loader.exec_module(pr_title)


@pytest.mark.parametrize(
    "title",
    [
        "[fix] ISO: read a damaged UDF directory",
        "[fix] CAB, XAR, CPIO: report trailing bytes",
        "[feature!] Plugins: name who ships each format",
        "[ci] Merge queue: run 11 jobs instead of 19",
        "[fix] macOS packages: list one: the nested kind",
        "[docs] Conversion: design draft (do not merge)",
        "[release] 0.7.0",
        "[release] Start 0.7.1.dev0 after 0.7.0",
    ],
)
def test_a_title_in_the_format_passes(title: str) -> None:
    assert pr_title.title_problem(title) is None
    assert pr_title.main([title]) == 0


@pytest.mark.parametrize(
    ("title", "says"),
    [
        ("", "Start the title"),
        ("ISO: read a damaged UDF directory", "Start the title"),
        ("fix(iso): read a damaged UDF directory", "Start the title"),
        ("[fix]ISO: read a damaged UDF directory", "Start the title"),
        ("[bug] ISO: read a damaged UDF directory", "not a type"),
        ("[a type nobody has ever heard of] ISO: read it", "not a type"),
        ("[Fix] ISO: read a damaged UDF directory", "not a type"),
        ("[fix] Read a damaged UDF directory", "Name the area"),
        ("[fix] ISO: ", "Name the area"),
        ("[fix] ISO, TAR, ZIP, RAR: refuse a bad name", "at most 3"),
        ("[fix] ISO,TAR,ZIP,RAR: refuse a bad name", "at most 3"),
        ("[fix] ISO, : refuse a bad name", "1 to 3 words"),
        ("[fix] Reading a damaged directory now works: UDF", "1 to 3 words"),
        ("[release] ", "Start the title"),
        ("[release] Release script: write new titles", "with the version"),
    ],
)
def test_any_other_title_says_what_to_change(title: str, says: str) -> None:
    problem = pr_title.title_problem(title)
    assert problem is not None and says in problem
    # The dashboard adds " (CONTRIBUTING.md)". A description GitHub cuts at 140
    # characters would never match, and the status would be posted on every run.
    assert len(problem) <= 120
    assert pr_title.main([title]) == 1


def test_contributing_lists_the_same_types() -> None:
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    section = text.split("## Pull request titles\n", 1)[1].split("\n## ", 1)[0]
    assert tuple(re.findall(r"^\| `(\w+)` \|", section, re.MULTILINE)) == pr_title.TYPES
