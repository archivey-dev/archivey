"""Assert no delta spec refers to "this change", and that the main specs stay gone.

An open change with `schema: library` still has delta specs. When it ships, its rules
are written on the handbook pages, where "this change" names nothing: the change has
moved to `openspec/changes/archive/`. So a delta states the rule as it stands, and the
reasoning behind it lives in the change's `design.md`.

Checked: `openspec/changes/<id>/specs/`. Not checked: `design.md`, `proposal.md` and
`tasks.md`, where "this change" is exactly the right phrase. New changes have no delta
specs (`schema: plan`), so this check goes away with the last open change that has them.

`openspec/specs/` was deleted when the handbook replaced it. An `openspec archive`
without `--skip-specs` writes it again, and then two texts would claim to be the
contract. So the check fails when the folder exists.

Also runnable by hand:

    uv run python scripts/checks/check_openspec_self_reference.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHANGES = ROOT / "openspec" / "changes"
SPECS = ROOT / "openspec" / "specs"

# "this change", "this change's", "This Change" — but not "this changes the…".
SELF_REF = re.compile(r"\bthis change(?:'s)?\b(?!s)", re.IGNORECASE)


def hits(path: Path) -> list[tuple[int, str]]:
    found = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if SELF_REF.search(line):
            found.append((lineno, line.strip()))
    return found


if SPECS.exists():
    sys.exit(
        "FAIL: openspec/specs/ exists. The handbook replaced it (openspec/project.md,\n"
        "'Where the specs went'). Archive a change with `openspec archive <change> --yes\n"
        "--skip-specs`, put its rules on the handbook page, and delete the folder."
    )

failures = [
    f"  {spec.relative_to(ROOT)}:{lineno}: {line}"
    for change in sorted(CHANGES.iterdir())
    if change.is_dir() and change.name != "archive"
    for spec in sorted((change / "specs").rglob("spec.md"))
    for lineno, line in hits(spec)
]

if failures:
    listing = "\n".join(failures)
    sys.exit(
        f'FAIL: {len(failures)} delta spec line(s) refer to "this change":\n\n'
        f"{listing}\n\n"
        f"The rule moves to a handbook page when the change ships, and there the phrase\n"
        f"names nothing. Prefer deleting the clause: it is usually an argument about what\n"
        f"the change moves. State the rule as it stands, and keep the reasoning in the\n"
        f"change's design.md."
    )

print('no delta spec refers to "this change"')
