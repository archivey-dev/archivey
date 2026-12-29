"""Assert that the main specs stay gone.

`openspec/specs/` was deleted when the handbook replaced it. An `openspec archive`
without `--skip-specs` writes it again, and then two texts would claim to be the
contract. So the check fails when the folder exists. A change with delta specs of its
own fails too: its rules belong on the handbook pages (`schema: plan` has none).

Also runnable by hand:

    uv run python scripts/checks/check_openspec_self_reference.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHANGES = ROOT / "openspec" / "changes"
SPECS = ROOT / "openspec" / "specs"

if SPECS.exists():
    sys.exit(
        "FAIL: openspec/specs/ exists. The handbook replaced it (openspec/project.md,\n"
        "'Where the specs went'). Archive a change with `openspec archive <change> --yes\n"
        "--skip-specs`, put its rules on the handbook page, and delete the folder."
    )

deltas = [
    f"  {spec.relative_to(ROOT)}"
    for change in sorted(CHANGES.iterdir())
    if change.is_dir() and change.name != "archive"
    for spec in sorted((change / "specs").rglob("spec.md"))
]

if deltas:
    listing = "\n".join(deltas)
    sys.exit(
        f"FAIL: an open change has delta specs:\n\n{listing}\n\n"
        "Nothing applies them. Name the rules in the change's proposal, and write them\n"
        "on the handbook page."
    )

print("no spec files: the handbook has the rules")
