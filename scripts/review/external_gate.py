#!/usr/bin/env python3
"""Decide whether a deep pull request still needs a second model's cold read.

The PR dashboard (`pr_dashboard.py`) runs this once per head, when a deep pull request
is ready for its first external read: Opus has approved, and the proof pass has run
and its fixes are approved. Before this gate, every deep pull request got a Codex or
Antigravity read. Most of the time that read found a real bug. On small, plain changes
it rarely did, so this gate saves the read there (the evidence is in
`dev-docs/review-eval/external-gate-2026-12-16.md`).

The read is **needed** when any of these holds:

1. **Size.** The change and the changes it belongs with add up to `CODE_LINES` or more
   lines of non-test code. "Belongs with" is `series`: the open pull requests stacked
   under or on top of it, earlier pull requests from the same branch merged in the last
   `SERIES_DAYS` days, and pull requests it links by number that were opened within
   `SIBLING_DAYS` days of it. Splitting a change into parts does not get any part
   under the line.
2. **Opus kept finding things.** Opus's review rounds raised `OPUS_FINDINGS` or more
   blocking or important findings, counted on the reviewer's own inline comments.
3. **The proof pass asked for changes**, at any head.
4. **Concurrency.** The title is about closing, locks, threads, races, cancelling or
   finalizers, or the code takes locks, starts threads or registers finalizers.
5. **Risky area.** The non-test code touches the safety files
   (`review_prep.DEEP_SECURITY`), extraction to disk, or remote sources and fsspec.

Otherwise it is **not needed**, except that every `AUDIT_EVERY`-th pull request (by
number) gets the read anyway, so we keep measuring what the gate misses.

Every signal can only add a read: none of them lets a pull request skip one that
another signal asks for. Signals 2 and 3 come from the reviewers' sessions, not from
the implementer. The rule against gaming the gate (splitting or trimming a pull request,
or rewording a finding, to get under it) is in `AGENTS.md` §Review.

    python3 scripts/review/external_gate.py --pr 2122          # print the decision

Stdlib only; GitHub is reached through ``gh api`` (REST). The judgement is in pure
functions, tested by `scripts/tests/test_external_gate.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from review_prep import DEEP_SECURITY

#: Non-test code lines (added plus deleted) at which the read is needed. On 123
#: externally read pull requests (2026-11-18 to 12-16), 53 of the 65 at or over it had a
#: real bug found, against 19 of the 58 under it.
CODE_LINES = 300
#: Blocking or important Opus findings at which the read is needed: 47 of 51 such pull
#: requests had a real bug found by the external read too.
OPUS_FINDINGS = 3
#: One pull request in this many (by number) is read even when the gate says no.
AUDIT_EVERY = 5
#: How far back a merged pull request from the same branch still counts as part of the
#: same series.
SERIES_DAYS = 14
#: A pull request linked by number counts toward the size when it was opened this close
#: to the one the gate reads.
SIBLING_DAYS = 3

#: The comment this gate posts, one per head.
MARKER = "<!-- archivey-external-gate"

#: Code: what counts toward `CODE_LINES`.
CODE_PREFIXES = ("src/", "packages/")
NOT_CODE_SUFFIXES = (".md", ".txt", ".toml", ".lock", ".json", ".pyi")

#: The risky areas of signal 5. A path is in an area if it matches.
RISKY_AREAS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "extraction to disk",
        re.compile(r"extraction|file_copy_pass|link_watch|placements|dry_run"),
    ),
    ("remote sources and fsspec", re.compile(r"fsspec|internal/remote\.py")),
)

_CONCURRENCY_TITLE = re.compile(
    r"\b(close|closes|closed|lock|locks|thread|threads|race|races|concurren\w*|"
    r"cancel\w*|finaliz\w*)\b",
    re.IGNORECASE,
)
_CONCURRENCY_PATHS = re.compile(r"reader_state\.py|callback_scope\.py|walk_handoff\.py")
_CONCURRENCY_CODE = re.compile(
    r"\bthreading\.|\b(R?Lock|Condition|Semaphore|Event)\(|weakref\.finalize|"
    r"\bThread\("
)
#: An Opus finding's inline heading: `### K3 · 🔴` or `### K3 · 🟡`.
_OPUS_FINDING = re.compile(r"\A#{2,4} (K\d+) · (🔴|🟡)")
#: The pass the proof workflow posts (`proof-pass-prompt.md`).
_PROOF_CHANGES = re.compile(r"\A## Proof pass · 🔄")
_LINKED = re.compile(r"(?<![\w/])#(\d{3,6})\b")
OPUS_AUTHORS = frozenset({"claude[bot]", "claude"})


@dataclass
class Decision:
    needed: bool
    #: Read only because of `AUDIT_EVERY`.
    audit: bool = False
    reasons: list[str] = field(default_factory=list)
    #: The pull requests whose lines counted toward the size, besides this one.
    series: list[int] = field(default_factory=list)
    lines: int = 0

    @property
    def label(self) -> str:
        return "needed" if self.needed else "not-needed"


def is_code(path: str) -> bool:
    return (
        path.startswith(CODE_PREFIXES)
        and "/tests/" not in path
        and not path.endswith(NOT_CODE_SUFFIXES)
    )


def code_lines(files: list[dict]) -> int:
    """Added plus deleted lines of non-test code (REST `pulls/<n>/files` entries)."""
    return sum(
        int(f.get("additions") or 0) + int(f.get("deletions") or 0)
        for f in files
        if is_code(f.get("filename") or "")
    )


def risky_paths(files: list[dict]) -> list[tuple[str, str]]:
    """``(area, path)`` for each non-test code path in a risky area."""
    hits = []
    for f in files:
        path = f.get("filename") or ""
        if not is_code(path):
            continue
        if any(path.startswith(p) for p in DEEP_SECURITY):
            hits.append(("safety files", path))
            continue
        for area, pattern in RISKY_AREAS:
            if pattern.search(path):
                hits.append((area, path))
                break
    return hits


def _added_lines(patch: str) -> list[str]:
    return [
        line[1:]
        for line in (patch or "").splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


def concurrency(title: str, files: list[dict]) -> str | None:
    """Why the change is concurrency work, or ``None``."""
    if m := _CONCURRENCY_TITLE.search(title or ""):
        return f"the title is about `{m.group(0)}`"
    for f in files:
        path = f.get("filename") or ""
        if not is_code(path):
            continue
        if _CONCURRENCY_PATHS.search(path):
            return f"it changes `{path}`"
        for line in _added_lines(f.get("patch") or ""):
            if _CONCURRENCY_CODE.search(line):
                return f"`{path}` adds `{line.strip()[:60]}`"
    return None


def opus_findings(review_comments: list[dict]) -> int:
    """Distinct blocking or important findings in Opus's own inline comments (REST
    `pulls/<n>/comments`). Replies, other authors and proof findings do not count."""
    ids = set()
    for c in review_comments:
        if c.get("in_reply_to_id"):
            continue
        if ((c.get("user") or {}).get("login") or "") not in OPUS_AUTHORS:
            continue
        if m := _OPUS_FINDING.match((c.get("body") or "").lstrip()):
            ids.add(m.group(1))
    return len(ids)


def proof_asked_changes(reviews: list[dict]) -> bool:
    """Whether any proof pass on the pull request asked for changes (REST
    `pulls/<n>/reviews`), at any head: a later pass cannot take it back."""
    return any(
        ((r.get("user") or {}).get("login") or "") in OPUS_AUTHORS
        and _PROOF_CHANGES.match(r.get("body") or "")
        for r in reviews
    )


def decide(
    number: int,
    title: str,
    files: list[dict],
    review_comments: list[dict],
    reviews: list[dict],
    series: dict[int, int] | None = None,
) -> Decision:
    """The decision for one pull request. `series` maps each pull request that belongs
    with this one (`linked_series`) to its non-test code lines."""
    series = series or {}
    own = code_lines(files)
    lines = own + sum(series.values())
    reasons = []
    if lines >= CODE_LINES:
        where = f" with #{', #'.join(str(n) for n in sorted(series))}" if series else ""
        reasons.append(
            f"size: {lines} lines of non-test code{where} (the line is {CODE_LINES})"
        )
    found = opus_findings(review_comments)
    if found >= OPUS_FINDINGS:
        reasons.append(f"Opus raised {found} blocking or important findings")
    if proof_asked_changes(reviews):
        reasons.append("the proof pass asked for changes")
    if why := concurrency(title, files):
        reasons.append(f"concurrency: {why}")
    risky = risky_paths(files)
    for area in dict.fromkeys(a for a, _ in risky):
        paths = [p for a, p in risky if a == area]
        more = f" and {len(paths) - 1} more" if len(paths) > 1 else ""
        reasons.append(f"{area}: `{paths[0]}`{more}")
    if reasons:
        return Decision(True, reasons=reasons, series=sorted(series), lines=lines)
    if number % AUDIT_EVERY == 0:
        return Decision(
            True,
            audit=True,
            reasons=[f"audit: one pull request in {AUDIT_EVERY} is read anyway"],
            series=sorted(series),
            lines=lines,
        )
    return Decision(False, series=sorted(series), lines=lines)


def comment(decision: Decision, head: str) -> str:
    """The comment the dashboard posts for the decision at `head`."""
    first = f"{MARKER} sha={head} decision={decision.label} -->"
    if decision.needed and not decision.audit:
        text = (
            f"**External review: needed** at `{head[:8]}`. A second model reads this "
            "pull request because:\n\n" + "\n".join(f"- {r}" for r in decision.reasons)
        )
    elif decision.audit:
        text = (
            f"**External review: audit** at `{head[:8]}`. Nothing here asks for a "
            f"second model's read, but one pull request in {AUDIT_EVERY} gets one "
            "anyway, to measure what the gate misses."
        )
    else:
        series = (
            f", counted with #{', #'.join(str(n) for n in decision.series)}"
            if decision.series
            else ""
        )
        text = (
            f"**External review: not needed** at `{head[:8]}`. {decision.lines} lines "
            f"of non-test code{series}, under {CODE_LINES}; Opus raised fewer than "
            f"{OPUS_FINDINGS} blocking or important findings; the proof pass asked for "
            "no changes; no concurrency work; no safety, extraction or remote-source "
            "code. The dashboard puts on `second-model: not needed`, which counts as "
            "the second approval. To ask for the read anyway, take that label off."
        )
    return f"{first}\n{text}\n\nThe rule and its evidence: `scripts/review/external_gate.py`."


def read_marker(body: str) -> tuple[str, str] | None:
    """``(sha, decision)`` from a gate comment's first line, or ``None``."""
    line = (body or "").split("\n", 1)[0]
    if not line.startswith(MARKER):
        return None
    fields = dict(re.findall(r"(\w+)=([\w-]+?)(?=\s|-->|$)", line))
    return fields.get("sha", ""), fields.get("decision", "")


# --- GitHub ------------------------------------------------------------------------


def _gh(path: str) -> object:
    run = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, check=False
    )
    if run.returncode:
        sys.stderr.write(run.stderr)
        raise subprocess.CalledProcessError(
            run.returncode, run.args, run.stdout, run.stderr
        )
    return json.loads(run.stdout)


def _pages(path: str) -> list[dict]:
    """Every page (a ``--paginate`` can stop after the first)."""
    out: list[dict] = []
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        batch = _gh(f"{path}{sep}per_page=100&page={page}")
        assert isinstance(batch, list)
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp or "1970-01-01T00:00:00Z")


def linked_series(
    pr: dict, open_prs: list[dict], merged_same_branch: list[dict], linked: list[dict]
) -> list[int]:
    """The pull requests whose lines count with `pr`'s (REST shapes: ``number``,
    ``base.ref``, ``head.ref``, ``created_at``, ``merged_at``).

    - The open stack: the pull request whose head is `pr`'s base, and so on down, and
      every open pull request stacked on `pr`, and so on up.
    - `merged_same_branch`: pull requests from `pr`'s head branch merged within
      `SERIES_DAYS` days before `pr` was opened (a thread's branch restarts under the
      same name after each merge).
    - `linked`: pull requests `pr`'s body links by number, opened within `SIBLING_DAYS`
      days of it, either way.
    """
    number = pr["number"]
    by_head = {p["head"]["ref"]: p for p in open_prs}
    found: set[int] = set()
    base = pr["base"]["ref"]
    while base in by_head and by_head[base]["number"] not in found | {number}:
        found.add(by_head[base]["number"])
        base = by_head[base]["base"]["ref"]
    tops = [pr["head"]["ref"]]
    while tops:
        ref = tops.pop()
        for p in open_prs:
            if p["base"]["ref"] == ref and p["number"] not in found | {number}:
                found.add(p["number"])
                tops.append(p["head"]["ref"])
    opened = _when(pr.get("created_at") or "")
    for p in merged_same_branch:
        merged = p.get("merged_at")
        if (
            merged
            and p["number"] != number
            and timedelta(0) <= opened - _when(merged) <= timedelta(days=SERIES_DAYS)
        ):
            found.add(p["number"])
    for p in linked:
        if p["number"] != number and abs(
            _when(p.get("created_at") or "") - opened
        ) <= timedelta(days=SIBLING_DAYS):
            found.add(p["number"])
    return sorted(found)


def linked_numbers(body: str) -> list[int]:
    return sorted({int(n) for n in _LINKED.findall(body or "")})


def evaluate(repo: str, number: int) -> Decision:
    """Read pull request `number` and its series from GitHub, and decide."""
    base = f"repos/{repo}"
    pr = _gh(f"{base}/pulls/{number}")
    assert isinstance(pr, dict)
    open_prs = _pages(f"{base}/pulls?state=open")
    owner = repo.split("/", 1)[0]
    merged_same = [
        p
        for p in _pages(f"{base}/pulls?state=closed&head={owner}:{pr['head']['ref']}")
        if p.get("merged_at")
    ]
    linked = []
    for n in linked_numbers(pr.get("body") or ""):
        if n == number:
            continue
        try:
            other = _gh(f"{base}/pulls/{n}")
        except subprocess.CalledProcessError:
            continue  # an issue, not a pull request
        if isinstance(other, dict) and "head" in other:
            linked.append(other)
    series = {
        n: code_lines(_pages(f"{base}/pulls/{n}/files"))
        for n in linked_series(pr, open_prs, merged_same, linked)
    }
    return decide(
        number,
        pr.get("title") or "",
        _pages(f"{base}/pulls/{number}/files"),
        _pages(f"{base}/pulls/{number}/comments"),
        _pages(f"{base}/pulls/{number}/reviews"),
        series,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "archivey-dev/archivey")
    )
    ap.add_argument("--pr", type=int, required=True)
    args = ap.parse_args(argv)
    decision = evaluate(args.repo, args.pr)
    print(comment(decision, "0" * 40).split("\n", 1)[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
