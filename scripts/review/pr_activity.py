#!/usr/bin/env python3
"""Mark a pull request as being worked on now, and by whom: a `working: <role>` label.

A session runs it when it starts and when it finishes its step on a pull request:

    python3 scripts/review/pr_activity.py start 1993 fixes
    python3 scripts/review/pr_activity.py finish 1993 fixes

The roles are the reviewers (`opus` for a review run by hand, `proof`, `codex`,
`antigravity`, `fable`) and `fixes` for the implementer working through findings.
The PR dashboard (`pr_dashboard.py`) shows each marker with its age in the Now column,
from when the label went on, and flags one older than its role allows
(`WORKING_STALE_HOURS` there) as a session that died without finishing. It also shows
the review loop's and the proof pass's own runs, which need no marker. A `working:
fixes` marker that is not stale makes the pull request's `next:` label `next: fixes`.

The marker is a courtesy to whoever reads the dashboard, so this script never stops a
session: with no `gh`, or when GitHub refuses, it says so on stderr and exits 0.

Stdlib only. Tested by `scripts/tests/test_pr_activity.py`.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from urllib.parse import quote

WORKING_PREFIX = "working: "
#: The roles a marker can name; `pr_dashboard.WORKING_STALE_HOURS` has the same keys.
ROLES = ("opus", "proof", "codex", "antigravity", "fable", "fixes")


def label(role: str) -> str:
    return f"{WORKING_PREFIX}{role}"


def command(action: str, repo: str, number: int, role: str) -> list[str]:
    if action == "start":
        return [
            "gh",
            "api",
            "--method",
            "POST",
            f"repos/{repo}/issues/{number}/labels",
            "-f",
            f"labels[]={label(role)}",
        ]
    return [
        "gh",
        "api",
        "--method",
        "DELETE",
        f"repos/{repo}/issues/{number}/labels/{quote(label(role), safe='')}",
    ]


def mark(action: str, repo: str, number: int, role: str) -> bool:
    """Put the marker on (``start``) or take it off (``finish``). False, with a line on
    stderr, when that could not be done."""
    if shutil.which("gh") is None:
        print(
            f"pr_activity: no gh here; #{number} keeps its markers as they are",
            file=sys.stderr,
        )
        return False
    try:
        subprocess.run(
            command(action, repo, number, role),
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        print(
            f"pr_activity: could not {action} {label(role)} on #{number}: {exc}",
            file=sys.stderr,
        )
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("action", choices=("start", "finish"))
    ap.add_argument("number", type=int, help="the pull request")
    ap.add_argument("role", choices=ROLES)
    ap.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "archivey-dev/archivey")
    )
    args = ap.parse_args(argv)
    if mark(args.action, args.repo, args.number, args.role):
        print(f"#{args.number}: {args.action} {label(args.role)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
