"""Assert no finished OpenSpec change is left unarchived.

`openspec/changes/` lists the work that is still open, so a finished change belongs in
its archive. The last task of a change is the archive itself, after the rules the change
moved are on their handbook pages.

A change is "finished" here on the same terms `openspec list` uses to print
`✓ Complete`: its `tasks.md` has at least one checkbox and every one of them is `[x]`.
Anything else — `[ ]`, or the `[~]` partial marker used in a couple of archived changes —
counts as outstanding, so this errs toward staying quiet.

Runs on pull requests as well as on `main`. The rule it enforces is therefore
**archive in the PR that finishes the change**, which is usually the same PR that
proposed and implemented it. A change that is genuinely still in motion — design moving
under review, or an archive deliberately batched with a sibling change — leaves its
trailing task unchecked and this stays quiet. Checking the last box is the claim that the
work is done; archiving is what makes that claim true.

Also runnable by hand:

    uv run python scripts/checks/check_openspec_archived.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGES = Path(__file__).resolve().parents[2] / "openspec" / "changes"

# `- [x] 1.1 …`, at any indent. The archived corpus also uses `- [~]` for partially-done
# work, which this deliberately does not treat as done.
CHECKBOX = re.compile(r"^\s*- \[(.)\]", re.MULTILINE)

finished: list[str] = []
# Git keeps no empty folder, so `openspec/changes/` is there only while a change is
# open.
for change in sorted(CHANGES.glob("*")):
    # `archive/`, when there is one, holds finished changes; everything else is in
    # flight.
    if not change.is_dir() or change.name == "archive":
        continue

    tasks = change / "tasks.md"
    if not tasks.is_file():
        # A change can legitimately exist before its tasks are written; nothing to judge.
        continue

    marks = CHECKBOX.findall(tasks.read_text(encoding="utf-8"))
    if marks and all(mark in "xX" for mark in marks):
        finished.append(f"{change.name} ({len(marks)} tasks, all complete)")

if finished:
    listing = "\n".join(f"  - {name}" for name in finished)
    sys.exit(
        f"FAIL: {len(finished)} finished OpenSpec change(s) are still unarchived:\n\n"
        f"{listing}\n\n"
        f"Check that the rules each one changed are on their handbook pages, then archive\n"
        f"it *in this branch*:\n\n"
        f'  npm install -g --prefix "$HOME/.local" @fission-ai/openspec\n'
        f"  openspec archive <change> --yes --skip-specs\n\n"
        f"Archiving belongs in the PR that finishes the change, not in a follow-up.\n\n"
        f"If a change is complete but should NOT be archived yet — the design is still\n"
        f"moving under review, or the archive is deliberately batched with a sibling\n"
        f"change — leave its trailing task unchecked rather than checking it off early.\n"
        f"An unchecked box is an honest 'not done yet'; a checked one is a claim that\n"
        f"the work is done."
    )

print("no finished OpenSpec change is left unarchived")
