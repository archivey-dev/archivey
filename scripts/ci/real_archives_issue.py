#!/usr/bin/env python3
"""Put the differences `real_archives.py` found in one GitHub issue.

`.github/workflows/real-archives.yml` runs this after the daily check of new packages.
There is one open issue, titled `TITLE`. The first difference opens it. After that, a
comment is posted only for a difference whose source, file ending and kind the issue
does not name yet, so one cause that shows up every day is reported once. Nothing here
closes the issue: a green day only means that day's packages did not have it. Whoever
fixes or accepts the differences closes it, and the next one opens a new issue.

The names and messages come from archives nobody has looked at, and the issue is public.
Every such text goes in a code block, without the characters that could end the block,
so it cannot mention anybody, link anywhere or plant a marker. The file is read as data
only.

Stdlib only; GitHub is reached through the ``gh`` command.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

TITLE = "Real archives: archivey and the official tools disagree"
LABELS = ("source", "ending", "kind")
#: The hidden line that names the (source, ending, kind) triples of a report.
MARKER = "<!-- real-archives: {} -->"
_MARKER_RE = re.compile(r"^<!-- real-archives: (.*) -->$", re.MULTILINE)
#: Signatures reported in one body; the run's log has every finding.
MOST = 15
#: Logins ``gh`` reports for text the workflow's token posted.
BOT_LOGINS = frozenset({"github-actions", "app/github-actions", "github-actions[bot]"})


def plain(value: object, limit: int = 300) -> str:
    """Untrusted text as one line of printable ASCII that cannot end a code block."""
    text = str(value).encode("ascii", "backslashreplace").decode()
    text = re.sub(r"[^ -~]", " ", text).replace("`", "'")
    return text if len(text) <= limit else text[:limit] + "..."


def signature(finding: dict) -> str:
    # Only these characters, so a signature cannot end the marker's HTML comment.
    return " ".join(re.sub(r"[^\w.:]", "_", plain(finding[k], 80)) for k in LABELS)


def _is_bot(author: dict | None) -> bool:
    return ((author or {}).get("login") or "") in BOT_LOGINS


def reported(issue: dict) -> set[str]:
    """The signatures in the reports this workflow posted. Other people's text is ignored."""
    seen: set[str] = set()
    for text in [issue, *(issue.get("comments") or [])]:
        if _is_bot(text.get("author")):
            for found in _MARKER_RE.findall(text.get("body") or ""):
                seen.update(json.loads(found))
    return seen


def report(findings: list[dict], checked: int, run_url: str) -> str:
    # One finding for each signature, and the marker names only what is shown: a
    # signature that is cut is posted when a later run finds it again.
    first = {signature(f): f for f in reversed(findings)}
    shown = dict(sorted(first.items())[:MOST])
    lines = [f"{checked} new packages checked, {run_url}", ""]
    for name, finding in shown.items():
        where = plain(finding["url"])
        if "inside" in finding:
            where += " > " + plain(finding["inside"])
        lines += [
            f"**{name}** ({int(finding['count'])} in this archive)",
            "```text",
            where,
            "sha256 " + plain(finding["sha256"], 64),
            *(plain(detail) for detail in finding["details"][:3]),
            "```",
            "",
        ]
    if hidden := len(first) - len(shown):
        lines += [f"{hidden} more kinds of difference are in the run's log.", ""]
    return "\n".join([*lines, MARKER.format(json.dumps(list(shown)))])


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, stdout=subprocess.PIPE, text=True
    ).stdout


def main() -> int:
    result = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    findings = result["findings"]
    if not findings:
        print("no differences")
        return 0
    listed = json.loads(
        _gh(
            "issue",
            "list",
            "--state",
            "open",
            "--limit",
            "500",
            "--json",
            "number,title,author",
        )
    )
    # Anyone can open an issue with this title, so only the workflow's own one counts.
    number = next(
        (
            str(i["number"])
            for i in listed
            if i["title"] == TITLE and _is_bot(i.get("author"))
        ),
        None,
    )
    if number is not None:
        issue = json.loads(
            _gh("issue", "view", number, "--json", "author,body,comments")
        )
        seen = reported(issue)
        findings = [f for f in findings if signature(f) not in seen]
        if not findings:
            print(f"nothing that issue {number} does not name")
            return 0
    body = report(findings, int(result["checked"]), os.environ["RUN_URL"])
    if number is not None:
        _gh("issue", "comment", number, "--body", body)
        print(f"commented on issue {number}")
        return 0
    body = (
        "The daily check of newly published packages read these archives in another way "
        "than the\nformat's own tool did. dev-docs/maintenance.md, "
        '"The daily check of real archives found a difference",\nsays what to do. '
        f"Close this issue when that is done.\n\n{body}"
    )
    _gh(
        "issue",
        "create",
        "--title",
        TITLE,
        "--assignee",
        os.environ["ASSIGNEE"],
        "--body",
        body,
    )
    print("opened an issue")
    return 0


if __name__ == "__main__":
    sys.exit(main())
