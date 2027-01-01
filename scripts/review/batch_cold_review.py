#!/usr/bin/env python3
"""Run cold second-model reviews on several pull requests, one after another.

The maintainer runs this on their own machine, where the Codex CLI (`codex`) or the
Antigravity CLI (`agy`) is signed in:

    python3 scripts/review/batch_cold_review.py codex --auto
    python3 scripts/review/batch_cold_review.py antigravity 1917 1920
    python3 scripts/review/batch_cold_review.py codex --auto --dry-run   # list only

Inside a Codex or Antigravity conversation, with no CLI to start, the agent runs the
two halves itself: `--next` checks out the next pull request and prints the prompt,
and `--post` posts the result. `cold_review_paste_prompt.md` is what the maintainer
pastes, and the PR dashboard shows it under its "Cold review queue".
`--status N` then tells the conversation (or scheduled task) watching pull request N
whether its recheck is `ready` (the ready label is back), to `wait` for, or over
(`stop`), so it can watch for the label and recheck itself
(`.agents/skills/cold-review/SKILL.md`).

Each pull request gets a clean slate: its own detached git worktree at the head commit,
and a new non-interactive agent process (`codex exec --ephemeral`, `agy -p`), so
nothing carries over from the review before it. The agent reads `cold_review_prompt.md`
and writes its findings as JSON into the worktree; it posts nothing. This script then
posts one review per pull request from the maintainer's `gh` account, in the shape the
PR dashboard reads (`code-review-skill` §6, "The approval label"): the verdict on the
first line, the model in bold on the next, pinned to the reviewed commit, one inline
comment per finding. The dashboard then puts the model's `ok:` label on or takes it
off; this script only takes its own `READY_LABEL` off.

Pull requests run in sequence, and each review is posted as soon as it is done. When an
agent run fails (usually a spent quota), the batch stops there; the reviews already
posted stay, and running the same command again later skips them, because every review
carries a `MARKER` naming the model and the commit it read.

`--auto` and `--next` pick the pull requests that carry the model's `READY_LABEL`
(`cold-review: codex`, `cold-review: antigravity`), which the PR dashboard puts on (the
implementer, for Antigravity's first read) when the head is ready for that model's round
(`address-review-findings` §7). As guards (`select_reason`): open and not a draft,
`risk: deep`, `ok:opus` on, the latest Opus round approving and newer than the model's
last review (for a recheck, the label put on after that approval), the proof pass done,
no second model's `ok:` label yet, no `second-model: waived`, `not needed` or sweep
label, nothing that says the code is still moving (`review` label, `needs-decision`),
and fewer than `MAX_ROUNDS` rounds by this model. Oldest first, so a stack's base goes
before its children.

Stdlib only; GitHub is reached through ``gh api`` (REST). The pure parts are tested by
`scripts/tests/test_batch_cold_review.py`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPO = "archivey-dev/archivey"
HERE = Path(__file__).resolve().parent
PROMPT = HERE / "cold_review_prompt.md"
#: Put in every review body this script posts. A later run skips a pull request whose
#: reviews already carry it for the same model and head.
MARKER = "<!-- archivey-cold-review model={model} sha={sha} -->"
_MARKER_RE = re.compile(r"<!-- archivey-cold-review model=(\S+) sha=([0-9a-f]{40}) -->")
#: Where the agent writes its result, relative to the worktree.
RESULT_PATH = ".cold-review/result.json"

#: Accounts whose reviews count: the maintainer's (where agents and the second models
#: post), the review loop's app, and Cursor's. REST shows bots with `[bot]`. Anyone can
#: post a review on a public pull request, so a heading alone proves nothing.
TRUSTED_AUTHORS = frozenset({"davitf", "claude[bot]", "cursor[bot]"})
SECOND_MODEL_LABELS = ("ok:codex", "ok:antigravity", "ok:cursor")
WAIVER_LABEL = "second-model: waived"
#: The second model reads this pull request at its feature's sweep instead.
SWEEP_LABEL = "second-model: sweep"
#: The sweep has read it already.
SWEPT_LABEL = "second-model: swept"
#: The PR dashboard's external-review gate decided this head needs no second model's
#: read (`external_gate.py`).
GATE_LABEL = "second-model: not needed"
#: Labels that say the code is still moving or waits on the maintainer.
NOT_READY_LABELS = ("review", "needs-decision", "no-review")
PROOF_HEADING = "## Proof pass"
_OPUS_APPROVING_ROUND = re.compile(r"^## Round \d+ · ✅[^\n]*\n+\*\*Claude Code\*\*")
_OPUS_ROUND = re.compile(r"^## Round \d+ · [^\n]*\n+\*\*Claude Code\*\*")
#: A model's first cold read and the two rechecks `dev-docs/review-loop.md` allows.
MAX_ROUNDS = 3
#: The label the PR dashboard puts on (the implementer, for Antigravity's first read)
#: when a pull request's head is ready for this model's round (`address-review-findings`
#: §7). `--auto` picks only pull requests that carry it; posting the review takes it
#: off, and the PR dashboard takes it off after a push, after the model's review, or
#: once its `MAX_ROUNDS` are spent.
READY_LABEL = "cold-review: {model}"


def ready_label(model: str) -> str:
    return READY_LABEL.format(model=model)


#: `git diff` in the shape `diff_anchors` parses and GitHub shows, whatever the
#: user's git config says (prefixes, colour, an external diff tool, context lines).
DIFF_ARGS = (
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "-U3",
    "--find-renames",
)

SEVERITY = {
    "blocking": ("🔴", "blocking"),
    "important": ("🟡", "important"),
    "nit": ("🟢", "nit"),
}
REACHES = ("hostile-bytes", "normal-use", "caller-misuse", "fix-introduced")
VERDICTS = ("approve", "approve_conditional", "request_changes")


@dataclass(frozen=True)
class Reviewer:
    key: str  # the `ok:` label's model name
    name: str  # the bold name on the attribution line, which the dashboard reads
    prefix: str  # finding IDs: C1, C2... or A1, A2...
    footer: str
    #: Added to the prompt. Codex declines security work, so its scope leaves it out.
    scope_note: str


REVIEWERS = {
    "codex": Reviewer(
        key="codex",
        name="Codex",
        prefix="C",
        footer="_Generated by [Codex](https://openai.com/codex/)_",
        scope_note=(
            "Leave security out of scope: do not look for exploits or attack scenarios."
            " Wrong results, hangs and wrong errors on damaged input stay in scope."
        ),
    ),
    "antigravity": Reviewer(
        key="antigravity",
        name="Antigravity",
        prefix="A",
        footer="_Generated by [Antigravity](https://antigravity.google/)_",
        scope_note=(
            "Also look for unsafe handling of hostile archives: resource use an"
            " attacker controls, paths that leave the destination, and limits a crafted"
            " input can get past (`dev-docs/threat-model.md`)."
        ),
    ),
}


# --- GitHub -------------------------------------------------------------------------


def gh_json(path: str, *args: str) -> object:
    """A GitHub REST GET. Through `gh` when it is installed; otherwise unauthenticated
    over HTTPS (the repository is public), so an agent with no `gh` can still pick and
    check out a pull request, at GitHub's limit of 60 unauthenticated requests an hour.
    Posting needs `gh` (`publish`)."""
    if shutil.which("gh") is None:
        url = path if path.startswith("https://") else f"https://api.github.com/{path}"
        request = urllib.request.Request(
            url, headers={"Accept": "application/vnd.github+json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.URLError as e:  # HTTPError included
            raise SystemExit(
                f"GitHub read failed without gh ({e}); unauthenticated reads are"
                " limited to 60 an hour (about 16 per review): try later or use gh"
            ) from e
    out = subprocess.run(
        ["gh", "api", path, *args], check=True, capture_output=True, text=True
    ).stdout
    return json.loads(out) if out.strip() else None


def gh_pages(path: str) -> list:
    """Every item of a paged REST list (``--paginate`` can stop after one page)."""
    items: list = []
    sep = "&" if "?" in path else "?"
    for page in range(1, 50):
        batch = gh_json(f"{path}{sep}per_page=100&page={page}")
        if not isinstance(batch, list) or not batch:
            break
        items += batch
        if len(batch) < 100:
            break
    return items


# --- Selection ----------------------------------------------------------------------


def trusted(reviews: list[dict]) -> list[dict]:
    """The reviews by `TRUSTED_AUTHORS`; every check below reads only these."""
    return [r for r in reviews if (r.get("user") or {}).get("login") in TRUSTED_AUTHORS]


def already_reviewed(reviews: list[dict], model: str, head: str) -> bool:
    """Whether a review by this script already covers `model` at `head`."""
    for r in reviews:
        for m, sha in _MARKER_RE.findall(r.get("body") or ""):
            if m == model and sha == head:
                return True
    return False


def fork_reason(pr: dict) -> str | None:
    """Why this pull request's code must not run here, or ``None``.

    The agent runs the pull request's tests on the maintainer's machine, with their
    signed-in `gh` and keys in reach, so only a head pushed to this repository, by
    someone with write access, may run."""
    repo = (pr["head"].get("repo") or {}).get("full_name")
    if repo == REPO:
        return None
    return f"head is in {repo or 'a deleted fork'}, not {REPO}"


def opus_approved_at(reviews: list[dict]) -> str:
    """When the loop's latest Opus round was posted, if it approved (conditional
    included); else ``""``. For a recheck's label, `select_reason` uses the loop's
    closing comment instead (`closing_round_at`), as the PR dashboard does."""
    rounds = sorted(
        (r.get("submitted_at") or "", r.get("body") or "")
        for r in reviews
        if _OPUS_ROUND.match(r.get("body") or "")
    )
    if not rounds or not _OPUS_APPROVING_ROUND.match(rounds[-1][1]):
        return ""
    return rounds[-1][0]


def own_last_review_at(reviews: list[dict], reviewer: Reviewer) -> str:
    own = re.compile(rf"^## Round \d+ · [^\n]*\n+\*\*{reviewer.name}\*\*")
    return max(
        (
            r.get("submitted_at") or ""
            for r in reviews
            if own.match(r.get("body") or "")
        ),
        default="",
    )


def opus_approved_since(reviews: list[dict], reviewer: Reviewer) -> bool:
    """Whether the loop's latest Opus round approved, after this model's latest review.

    After a second model's findings the fixes go through the Opus loop before its
    recheck (`dev-docs/review-loop.md`, step 5), and `ok:opus` stays on through a push
    of fixes until the next round closes, so the label alone does not show it. A head
    that only adds a conditional approval's fixes needs no new round, so the check is
    by order, not by commit."""
    approved = opus_approved_at(reviews)
    return bool(approved) and approved > own_last_review_at(reviews, reviewer)


#: The review loop's closing comment (`review_loop_gate.py`), which the PR dashboard
#: reads for when Opus approved. GraphQL drops the `[bot]` that REST shows.
ROUND_MARKER = "<!-- archivey-review-round "
WORKFLOW_AUTHORS = frozenset({"github-actions[bot]", "github-actions"})
APPROVING_ROUND = frozenset({"clean", "approved", "conditional"})
_FIELD = re.compile(r"(\w+)=(\S+)")


def closing_round_at(comments: list[dict]) -> str:
    """When the loop's last round closed, if it approved (conditional included); else
    ``""``. The same marker and rule as the PR dashboard's `_opus_approved_at`, so the
    watcher and the dashboard accept the same recheck labels."""
    rounds = []
    for c in comments:
        if (c.get("user") or {}).get("login") not in WORKFLOW_AUTHORS:
            continue
        line = (c.get("body") or "").split("\n", 1)[0]
        if line.startswith(ROUND_MARKER):
            fields = dict(_FIELD.findall(line))
            if fields.get("n", "").isdigit():
                rounds.append((int(fields["n"]), c.get("created_at") or "", fields))
    if not rounds:
        return ""
    _, at, fields = max(rounds, key=lambda r: r[0])
    return at if fields.get("verdict", "").rstrip("->") in APPROVING_ROUND else ""


def recheck_times(number: int, model: str) -> tuple[str, str]:
    """``(label_at, closed_at)`` for `select_reason`, read from GitHub."""
    comments = gh_pages(f"repos/{REPO}/issues/{number}/comments")
    return ready_label_time(number, model), closing_round_at(comments)


def ready_label_time(number: int, model: str) -> str:
    """When the model's `READY_LABEL` last went on, from the issue's events."""
    label = ready_label(model)
    return max(
        (
            ev.get("created_at") or ""
            for ev in gh_pages(f"repos/{REPO}/issues/{number}/events")
            if ev.get("event") == "labeled"
            and (ev.get("label") or {}).get("name") == label
        ),
        default="",
    )


def select_reason(
    pr: dict,
    reviews: list[dict],
    model: str,
    label_at: str | None = None,
    closed_at: str | None = None,
) -> str | None:
    """Why `--auto` leaves this pull request out, or ``None`` to review it.

    For a recheck, `label_at` (when the ready label went on) and `closed_at` (when the
    loop's approving round closed, `closing_round_at`) apply the PR dashboard's rule:
    the round closed after the model's review, and the label went on after that. A
    time read and found missing (``""``) waits. ``None`` means not read (unit tests,
    and the review's own time stands in for `closed_at`)."""
    if reason := fork_reason(pr):
        return reason
    labels = {lb["name"] for lb in pr.get("labels", [])}
    title = pr.get("title") or ""
    if pr.get("draft"):
        return "draft"
    if "never merge" in title.lower() or "do not merge" in title.lower():
        return "never merges"
    if "risk: deep" not in labels:
        return "not deep"
    if ready_label(model) not in labels:
        return f"no {ready_label(model)} label"
    if WAIVER_LABEL in labels:
        return "second model waived"
    if GATE_LABEL in labels:
        return "second model not needed"
    if SWEEP_LABEL in labels:
        return "left to the feature sweep"
    if SWEPT_LABEL in labels:
        return "already read at the sweep"
    if found := labels & set(SECOND_MODEL_LABELS):
        return f"already has {', '.join(sorted(found))}"
    if found := labels & set(NOT_READY_LABELS):
        return f"labelled {', '.join(sorted(found))}"
    if "ok:opus" not in labels:
        return "no ok:opus yet"
    if not opus_approved_since(reviews, REVIEWERS[model]):
        return f"Opus has not approved since {model}'s last review"
    own_at = own_last_review_at(reviews, REVIEWERS[model])
    if own_at:
        approved = opus_approved_at(reviews) if closed_at is None else closed_at
        if not approved or approved <= own_at:
            return f"Opus has not approved since {model}'s last review"
        if label_at == "":
            return f"cannot tell when {ready_label(model)} went on"
        if label_at is not None and label_at < approved:
            return f"{ready_label(model)} went on before Opus approved"
    if not any((r.get("body") or "").startswith(PROOF_HEADING) for r in reviews):
        return "no proof pass yet"
    if already_reviewed(reviews, model, pr["head"]["sha"]):
        return f"{model} already reviewed this head"
    if round_number(reviews, REVIEWERS[model]) > MAX_ROUNDS:
        return f"{model} rechecks spent; the maintainer decides"
    return None


def watch_state(
    pr: dict,
    reviews: list[dict],
    model: str,
    label_at: str | None = None,
    closed_at: str | None = None,
) -> tuple[str, str]:
    """`--status`: what a conversation that posted this model's review does next.

    ``ready``: the ready label is back and the head is ready for the recheck. ``wait``:
    not yet (the implementer is still fixing, or Opus has not approved the fixes).
    ``stop``: no more rounds of this model will be picked, so stop watching.
    """
    if pr.get("state", "open") != "open":
        return "stop", "merged" if pr.get("merged_at") else "closed"
    labels = {lb["name"] for lb in pr.get("labels", [])}
    if reason := fork_reason(pr):
        return "stop", reason
    if round_number(reviews, REVIEWERS[model]) > MAX_ROUNDS:
        return "stop", f"{model} rechecks spent; the maintainer decides"
    if WAIVER_LABEL in labels:
        return "stop", "second model waived"
    if GATE_LABEL in labels:
        return "stop", "second model not needed"
    if SWEEP_LABEL in labels:
        return "stop", "left to the feature sweep"
    if SWEPT_LABEL in labels:
        return "stop", "already read at the sweep"
    if found := labels & set(SECOND_MODEL_LABELS):
        return "stop", f"already has {', '.join(sorted(found))}"
    if reason := select_reason(pr, reviews, model, label_at, closed_at):
        # These do not clear up by waiting for the label.
        return ("stop" if reason in ("not deep", "never merges") else "wait"), reason
    return "ready", f"round {round_number(reviews, REVIEWERS[model])} of {MAX_ROUNDS}"


def status(reviewer: Reviewer, prs: list[int]) -> int:
    """Print `#N: ready|wait|stop: reason` per pull request."""
    for number in prs:
        pr = gh_json(f"repos/{REPO}/pulls/{number}")
        assert isinstance(pr, dict)
        reviews = trusted(gh_pages(f"repos/{REPO}/pulls/{number}/reviews"))
        state, reason = watch_state(
            pr, reviews, reviewer.key, *recheck_times(number, reviewer.key)
        )
        print(f"#{number}: {state}: {reason}")
    return 0


# --- Diff anchors -------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def diff_anchors(diff: str) -> dict[str, set[int]]:
    """File -> the new-side lines a `git diff` shows (added or context): the lines a
    review comment can anchor at on the RIGHT side."""
    anchors: dict[str, set[int]] = {}
    path: str | None = None
    line = 0
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            path = None
        elif raw.startswith("+++ "):
            target = raw[4:]
            path = target[2:] if target.startswith("b/") else None
            if path is not None:
                anchors.setdefault(path, set())
        elif raw.startswith("@@"):
            m = _HUNK_RE.match(raw)
            line = int(m.group(1)) if m else 0
        elif path is None or raw.startswith(("---", "\\")):
            continue
        elif raw.startswith(("+", " ")):
            anchors[path].add(line)
            line += 1
        # A "-" line takes no new-side line.
    return anchors


# --- The review ---------------------------------------------------------------------


class BadResultError(Exception):
    """The agent's result file does not have the shape the prompt asks for."""


def validate(result: object) -> dict:
    """The agent's JSON, checked; raises BadResultError naming what is wrong."""
    if not isinstance(result, dict):
        raise BadResultError("result is not a JSON object")
    if result.get("verdict") not in VERDICTS:
        raise BadResultError(f"verdict must be one of {VERDICTS}")
    findings = result.get("findings")
    if not isinstance(findings, list):
        raise BadResultError("findings must be a list")
    for i, f in enumerate(findings, 1):
        if not isinstance(f, dict):
            raise BadResultError(f"finding {i} is not an object")
        if f.get("severity") not in SEVERITY:
            raise BadResultError(
                f"finding {i}: severity must be one of {list(SEVERITY)}"
            )
        for key in ("title", "body"):
            if not isinstance(f.get(key), str) or not f[key].strip():
                raise BadResultError(f"finding {i}: {key} is missing")
    return result


def verdict_of(result: dict, ids: list[str]) -> str:
    """The heading's verdict. A blocking finding always requests changes."""
    findings = result["findings"]
    verdict = result["verdict"]
    if any(f["severity"] == "blocking" for f in findings):
        verdict = "request_changes"
    if verdict == "request_changes":
        return "🔄 Request Changes"
    # Plain Approve means nothing is left to change (`code-review-skill` §4); a nit is
    # small, not optional.
    if not findings:
        return "✅ Approve"
    return f"✅ Approve, conditional on {', '.join(ids[: len(findings)])}"


def next_ids(prefix: str, existing_bodies: list[str], count: int) -> list[str]:
    """Finding IDs after the highest one with this prefix already on the pull request."""
    used = [
        int(n)
        for body in existing_bodies
        for n in re.findall(rf"^#+ {prefix}(\d+) ·", body or "", re.MULTILINE)
    ]
    start = max(used, default=0) + 1
    return [f"{prefix}{start + i}" for i in range(count)]


def round_number(reviews: list[dict], reviewer: Reviewer) -> int:
    pattern = re.compile(rf"^## Round \d+ · [^\n]*\n+\*\*{reviewer.name}\*\*")
    return 1 + sum(1 for r in reviews if pattern.match(r.get("body") or ""))


def build_review(
    result: dict,
    reviewer: Reviewer,
    *,
    head: str,
    base: str,
    anchors: dict[str, set[int]],
    ids: list[str],
    round_no: int,
    model_override: str | None = None,
    since: str = "",
) -> dict:
    """The body of `POST /pulls/{n}/reviews`: event COMMENT (agents post from the
    maintainer's account, which cannot approve its own pull request), pinned to `head`."""
    model = model_override or (result.get("model") or "").strip() or "model not stated"
    short = head[:8]
    attribution = (
        f"**{reviewer.name}** · {model} · cold review · round {round_no} · `{short}`"
    )
    comments, index, unanchored = [], [], []
    for fid, f in zip(ids, result["findings"]):
        emoji, word = SEVERITY[f["severity"]]
        reach = f.get("reach") if f.get("reach") in REACHES else "normal-use"
        confidence = (
            f.get("confidence")
            if f.get("confidence") in ("CONFIRMED", "PLAUSIBLE")
            else "PLAUSIBLE"
        )
        heading = f"{fid} · {emoji} `[{word}]` · `{confidence}` · reach: `{reach}`"
        text = f"**{f['title'].strip()}**\n\n{f['body'].strip()}"
        if (f.get("fix") or "").strip():
            text += f"\n\n**Fix.** {f['fix'].strip()}"
        path, line = f.get("path") or "", f.get("line") or 0
        index.append(f"- **{fid}** {emoji} {f['title'].strip()}")
        if isinstance(line, int) and line in anchors.get(path, ()):
            comments.append(
                {
                    "path": path,
                    "line": line,
                    "side": "RIGHT",
                    "body": f"### {heading}\n\n{attribution}\n\n{text}\n\n---\n{reviewer.footer}",
                }
            )
        else:
            where = f"`{path}:{line}`" if path else "no file given"
            unanchored.append(
                f"### {heading}\n\n_At {where}, outside the diff._\n\n{text}"
            )
    body = [
        f"## Round {round_no} · {verdict_of(result, ids)}",
        "",
        f"{attribution} · scope `{(since or base)[:8]}..{short}`",
        "",
        (result.get("summary") or "").strip(),
    ]
    earlier = [
        e for e in result.get("earlier") or [] if isinstance(e, dict) and e.get("id")
    ]
    if earlier:
        body += ["", "**Earlier findings.**", ""]
        body += [
            f"- **{e['id']}** {e.get('status') or 'unchecked'}: {(e.get('note') or '').strip()}"
            for e in earlier
        ]
    if index:
        body += ["", *index]
    if unanchored:
        body += ["", "\n\n".join(unanchored)]
    body += [
        "",
        MARKER.format(model=reviewer.key, sha=head),
        "",
        "---",
        reviewer.footer,
    ]
    return {
        "commit_id": head,
        "event": "COMMENT",
        "body": "\n".join(body),
        "comments": comments,
    }


def inline_into_body(review: dict) -> dict:
    """The same review with its inline comments moved into the body, above the marker."""
    if not review["comments"]:
        return review
    moved = [
        f"_At `{c['path']}:{c['line']}`:_\n\n{c['body'].rsplit(chr(10) + '---' + chr(10), 1)[0]}"
        for c in review["comments"]
    ]
    head, sep, tail = review["body"].partition("\n<!-- archivey-cold-review ")
    body = "\n\n".join([head.rstrip(), *moved]) + "\n" + sep + tail
    return {**review, "body": body, "comments": []}


def is_anchor_error(stderr: str) -> bool:
    """Whether GitHub refused the review for an inline comment's line (the one refusal
    a body-only retry fixes), not for credentials, the network or the commit."""
    if "422" not in stderr or "commit_sha" in stderr:
        return False
    return bool(
        re.search(r"\bline\b|\bposition\b|part of the diff", stderr, re.IGNORECASE)
    )


def planted_result(work: Path) -> Path | None:
    """The result file, if the checked-out tree already has one. The script must read
    back only what this run's agent wrote, so a pull request carrying the file is not
    run at all."""
    path = work / RESULT_PATH
    return path if path.exists() else None


def remove_ready_label(number: int, reviewer: Reviewer) -> None:
    """Take the model's `READY_LABEL` off once its review is posted. A failure (the
    label already gone) is fine: the PR dashboard takes it off too."""
    label = urllib.parse.quote(ready_label(reviewer.key), safe="")
    subprocess.run(
        [
            "gh",
            "api",
            "--method",
            "DELETE",
            f"repos/{REPO}/issues/{number}/labels/{label}",
        ],
        check=False,
        capture_output=True,
        text=True,
    )


#: Puts the `working: <model>` marker the PR dashboard shows on and off.
PR_ACTIVITY = Path(__file__).with_name("pr_activity.py")


def mark_activity(action: str, number: int, role: str) -> None:
    """`pr_activity.py start|finish`: the dashboard shows the review as in progress
    while the marker is on. It never fails the run; with no `gh` it only says so."""
    subprocess.run(
        [sys.executable, str(PR_ACTIVITY), action, str(number), role, "--repo", REPO],
        check=False,
        stdout=subprocess.DEVNULL,
    )


def post_review(number: int, review: dict) -> None:
    subprocess.run(
        [
            "gh",
            "api",
            "-X",
            "POST",
            f"repos/{REPO}/pulls/{number}/reviews",
            "--input",
            "-",
        ],
        input=json.dumps(review),
        check=True,
        text=True,
        capture_output=True,
    )


# --- Running one review ---------------------------------------------------------------


def git(*args: str, cwd: Path | None = None) -> str:
    """Run git. A diff can hold bytes outside UTF-8: git prints a short binary file as text."""
    return subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
    ).stdout


def agent_command(
    reviewer: Reviewer, prompt: str, args: argparse.Namespace
) -> list[str]:
    if reviewer.key == "codex":
        cmd = ["codex", "exec", "--ephemeral", "--skip-git-repo-check"]
        cmd += args.agent_arg or [
            "--sandbox",
            "workspace-write",
            "-c",
            "sandbox_workspace_write.network_access=true",
        ]
        if args.model:
            cmd += ["--model", args.model]
        return [*cmd, "-"]  # the prompt comes on stdin
    cmd = ["agy", "-p", prompt, "--output-format", "json"]
    cmd += args.agent_arg or ["--dangerously-skip-permissions"]
    if args.model:
        cmd += ["--model", args.model]
    return cmd


@dataclass
class Job:
    """One pull request checked out for review: what `prepare` sets up and `publish`
    needs. `--next` saves it as JSON so that `--post`, a separate run, can finish."""

    number: int
    title: str
    head: str
    base: str
    root: str
    work: str
    #: On a recheck: the commit this model last reviewed, when the head still contains
    #: it (empty after a rebase), and the text of its earlier findings.
    since: str = ""
    earlier: str = ""


def _finding_blocks(text: str, reviewer: Reviewer) -> list[str]:
    """The `### <prefix><n> ·` finding sections in a review body or comment, each
    without the attribution footer and the marker."""
    blocks = re.split(rf"(?m)^(?=### {reviewer.prefix}\d+ ·)", text)
    out = []
    for block in blocks[1:]:
        block = block.split("\n---\n", 1)[0]
        block = _MARKER_RE.sub("", block).strip()
        out.append(block)
    return out


def own_history(
    reviews: list[dict], comments: list[dict], reviewer: Reviewer
) -> tuple[str, str]:
    """This model's last reviewed commit and its earlier findings' text, or
    ``("", "")`` when it has not reviewed the pull request yet."""
    own = re.compile(rf"^## Round \d+ · [^\n]*\n+\*\*{reviewer.name}\*\*")
    mine = [r for r in reviews if own.match(r.get("body") or "")]
    if not mine:
        return "", ""
    last = max(mine, key=lambda r: r.get("submitted_at") or "")
    blocks = []
    for c in comments:
        body = c.get("body") or ""
        if f"**{reviewer.name}**" in body:
            blocks += _finding_blocks(body, reviewer)
    for r in mine:
        blocks += _finding_blocks(r.get("body") or "", reviewer)
    return last.get("commit_id") or "", "\n\n".join(blocks)


def prepare(
    number: int, reviewer: Reviewer, workdir: str | None, *, only_ready: bool = False
) -> tuple[Job | None, str]:
    """Check the pull request out into a new worktree, or say why it is skipped.

    `only_ready` (`--only-ready`, a watcher's scheduled recheck): skip it unless
    `watch_state` says ``ready`` now. Without it a number is reviewed as asked, which is
    how the maintainer runs a fourth round."""
    pr = gh_json(f"repos/{REPO}/pulls/{number}")
    assert isinstance(pr, dict)
    head = pr["head"]["sha"]
    if reason := fork_reason(pr):
        return None, f"{reason}; skipped, since the agent would run its code here"
    reviews = trusted(gh_pages(f"repos/{REPO}/pulls/{number}/reviews"))
    if only_ready:
        state, reason = watch_state(
            pr, reviews, reviewer.key, *recheck_times(number, reviewer.key)
        )
        if state != "ready":
            return None, f"{state}: {reason}; skipped"
    if already_reviewed(reviews, reviewer.key, head):
        return None, f"{reviewer.key} already reviewed {head[:8]}, skipped"
    root = Path(git("rev-parse", "--show-toplevel").strip())
    git("fetch", "-q", "origin", pr["base"]["ref"], f"pull/{number}/head", cwd=root)
    base = git("merge-base", f"origin/{pr['base']['ref']}", head, cwd=root).strip()
    work = Path(tempfile.mkdtemp(prefix=f"cold-{reviewer.key}-{number}-", dir=workdir))
    git("worktree", "add", "-q", "--detach", str(work), head, cwd=root)
    if planted := planted_result(work):
        git("worktree", "remove", "--force", str(work), cwd=root)
        return None, f"the pull request's tree already has {planted}; skipped"
    comments = gh_pages(f"repos/{REPO}/pulls/{number}/comments")
    since, earlier = own_history(reviews, comments, reviewer)
    if (
        since
        and subprocess.run(  # a rebase dropped it: read the whole diff again
            ["git", "merge-base", "--is-ancestor", since, head], cwd=root, check=False
        ).returncode
    ):
        since = ""
    job = Job(number, pr["title"], head, base, str(root), str(work), since, earlier)
    kind = "rechecking" if earlier or since else "reviewing"
    return job, f"{reviewer.name} {kind} {head[:8]} in {work}"


RECHECK_NOTE = """
This is a recheck: you reviewed this pull request before. Your earlier findings:

{earlier}

First check each of them against `{head}`, and report it in `earlier` (below) as
`fixed`, `open` (still wrong) or `moot` (the code it was about is gone, or it was wrong).
Then review {scope}, reading the code around it as needed. Do not review again
unchanged code you already read. Number any new finding after your earlier ones.
"""


def recheck_note(job: Job) -> str:
    if not (job.since or job.earlier):
        return ""
    scope = (
        f"what changed since your last review: `git diff {job.since} {job.head}`"
        if job.since
        else "the whole diff above again, since the branch was rebased"
    )
    return RECHECK_NOTE.format(
        earlier=job.earlier or "(none were posted)", head=job.head, scope=scope
    )


def prompt_for(job: Job, reviewer: Reviewer, result_path: str, where: str) -> str:
    return PROMPT.read_text().format(
        recheck=recheck_note(job),
        number=job.number,
        title=job.title,
        head=job.head,
        base=job.base,
        result_path=result_path,
        scope_note=reviewer.scope_note,
        where=where,
    )


def publish(
    job: Job, reviewer: Reviewer, result: dict, model: str | None, no_post: bool
) -> None:
    """Post the review (or, with `no_post`, print it) and remove the worktree.

    Two runs in different checkouts can both prepare the same head, since the job file
    only keeps runs in one checkout apart: say, a cold review in the clone's review
    checkout and a run in a second clone. So this checks again, just before it posts,
    that no review of this model covers the head, and otherwise drops the result
    without spending a round or touching the label. Two runs posting within the same
    few seconds can still both post; that window is accepted."""
    root = Path(job.root)
    reviews = trusted(gh_pages(f"repos/{REPO}/pulls/{job.number}/reviews"))
    if already_reviewed(reviews, reviewer.key, job.head):
        print(
            f"#{job.number}: {reviewer.key} already reviewed {job.head[:8]} in another"
            " run; this result was not posted"
        )
        git("worktree", "remove", "--force", job.work, cwd=root)
        return
    diff = git(*DIFF_ARGS, job.base, job.head, cwd=root)
    comments = gh_pages(f"repos/{REPO}/pulls/{job.number}/comments")
    ids = next_ids(
        reviewer.prefix,
        [c.get("body") or "" for c in comments]
        + [r.get("body") or "" for r in reviews],
        len(result["findings"]),
    )
    review = build_review(
        result,
        reviewer,
        head=job.head,
        base=job.base,
        anchors=diff_anchors(diff),
        ids=ids,
        round_no=round_number(reviews, reviewer),
        model_override=model,
        since=job.since,
    )
    if no_post:
        print(json.dumps(review, indent=2, ensure_ascii=False))
        print(
            f"#{job.number}: not posted. The review counts only when it is posted from"
            " the maintainer's GitHub account (davitf). If your GitHub tool posts as"
            " that account, submit the JSON above as a review of the pull request"
            f" (POST repos/{REPO}/pulls/{job.number}/reviews, event COMMENT, pinned to"
            " commit_id, the body and inline comments exactly as given; if GitHub"
            " refuses a comment's line, move that comment into the body). If it posts"
            " as any other account, do not post: give the JSON to the maintainer.",
            file=sys.stderr,
        )
    else:
        try:
            post_review(job.number, review)
        except subprocess.CalledProcessError as e:
            # GitHub refuses the whole review when one anchor is off its diff (422).
            # Post it again with every finding in the body rather than lose it.
            if not is_anchor_error(e.stderr or ""):
                raise
            print(f"#{job.number}: inline post refused ({e.stderr.strip()[:200]})")
            post_review(job.number, inline_into_body(review))
        print(f"#{job.number}: posted {review['body'].splitlines()[0]}")
        remove_ready_label(job.number, reviewer)
    git("worktree", "remove", "--force", job.work, cwd=root)


def read_result(path: Path) -> dict:
    try:
        return validate(json.loads(path.read_text()))
    except (OSError, json.JSONDecodeError) as e:
        raise BadResultError(str(e)) from e


def review_one(number: int, reviewer: Reviewer, args: argparse.Namespace) -> bool:
    """Review one pull request. False when the agent run failed (the batch stops)."""
    job, note = prepare(number, reviewer, args.workdir)
    print(f"#{number}: {note}", flush=True)
    if job is None:
        return True
    mark_activity("start", number, reviewer.key)
    try:
        return _run_and_publish(job, reviewer, args)
    finally:
        mark_activity("finish", number, reviewer.key)


def _run_and_publish(job: Job, reviewer: Reviewer, args: argparse.Namespace) -> bool:
    number = job.number
    work = Path(job.work)
    prompt = prompt_for(job, reviewer, RESULT_PATH, "You are in")
    cmd = agent_command(reviewer, prompt, args)
    log = work.parent / f"{work.name}.log"
    try:
        with log.open("w") as out:
            run = subprocess.run(
                cmd,
                check=False,
                cwd=work,
                input=prompt if reviewer.key == "codex" else None,
                stdout=out,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=args.timeout * 60,
            )
        ok = run.returncode == 0
    except subprocess.TimeoutExpired:
        ok = False
    result_file = work / RESULT_PATH
    if not ok or not result_file.exists():
        print(f"#{number}: the agent run failed or wrote no result; log: {log}")
        print(f"  the worktree stays for a look: {work}")
        return False
    try:
        result = read_result(result_file)
    except BadResultError as e:
        print(f"#{number}: bad result ({e}); file: {result_file}")
        return False
    publish(job, reviewer, result, args.model, args.no_post)
    return True


# --- In-agent mode: the agent runs these two steps itself ------------------------------


def state_path(root: Path, reviewer: Reviewer) -> Path:
    """Where `--next` leaves the job for `--post`: in the review checkout, outside the
    pull request's tree, so the pull request cannot plant it."""
    return root / ".cold-review" / f"{reviewer.key}-job.json"


def open_job_note(root: Path, reviewer: Reviewer) -> str | None:
    """Why `--next` must not start another job: one is open for this model. The job
    file names one pull request, so a second `--next` would orphan the first worktree
    and send the first review's `--post` to the second pull request."""
    state = state_path(root, reviewer)
    if not state.exists():
        return None
    job = json.loads(state.read_text() or "{}")
    if "number" not in job:
        minutes = int(time.time() - job.get("started", 0)) // 60
        if minutes >= STALE_RESERVATION_MINUTES:
            return (
                f"a --next reserved the job slot here {minutes} minutes ago and never"
                f" finished: the reservation is stale, probably left by a killed run;"
                f" remove {state} to free it"
            )
        return f"another --next is still starting here ({state}): try again later"
    return (
        f"#{job['number']} is still open in {job['work']}: finish it with --post, or"
        f" remove that worktree and {state} to drop it"
    )


#: A reservation older than this was left by a `--next` that was killed while
#: preparing: `prepare()` takes seconds, never minutes.
STALE_RESERVATION_MINUTES = 15


def reserve_job(root: Path, reviewer: Reviewer) -> bool:
    """Take this model's job slot in `root`, or say it is taken. Creating the file is
    the reservation, done before `prepare()` spends seconds on the network, so two
    overlapping starts in one checkout (a scheduled recheck and a manual run) cannot
    both pass `open_job_note` and overwrite each other's job."""
    state = state_path(root, reviewer)
    state.parent.mkdir(exist_ok=True)
    try:
        with state.open("x") as f:
            f.write(json.dumps({"started": int(time.time())}))
    except FileExistsError:
        return False
    return True


def next_job(
    reviewer: Reviewer, prs: list[int], workdir: str | None, only_ready: bool = False
) -> int:
    """`--next`: check out the first pull request that needs this model and print the
    review prompt, with the `--post` command to run at the end."""
    root = Path(git("rev-parse", "--show-toplevel").strip())
    if not reserve_job(root, reviewer):
        note = open_job_note(root, reviewer)  # None if the holder freed it meanwhile
        print(
            note or "another --next held the job slot a moment ago: try again",
            file=sys.stderr,
        )
        return 2
    state = state_path(root, reviewer)
    job = None
    try:
        for number in prs or auto_select(reviewer.key, quiet=True):
            job, note = prepare(number, reviewer, workdir, only_ready=only_ready)
            if job is not None:
                break
            print(f"#{number}: {note}", file=sys.stderr)
    except BaseException:
        state.unlink(missing_ok=True)
        raise
    if job is None:
        state.unlink(missing_ok=True)
        print("nothing to review")
        return 0
    result = state.with_name(f"{reviewer.key}-result-{job.number}.json")
    result.unlink(missing_ok=True)
    state.write_text(json.dumps(job.__dict__))
    mark_activity("start", job.number, reviewer.key)
    where = f"Work in `{job.work}`, which is"
    print(prompt_for(job, reviewer, str(result), where))
    print(
        "\nWhen the result file is written, go back to the review checkout"
        f" (`{root}`) and run:\n\n"
        f"    python3 scripts/review/batch_cold_review.py {reviewer.key} --post"
        "\n\nIt checks the file and posts the review on the pull request.",
    )
    return 0


def post_job(reviewer: Reviewer, model: str | None, no_post: bool) -> int:
    """`--post`: post the result of the job `--next` started."""
    root = Path(git("rev-parse", "--show-toplevel").strip())
    state = state_path(root, reviewer)
    if not state.exists():
        print(f"no job: run --next first ({state} is missing)", file=sys.stderr)
        return 2
    saved = json.loads(state.read_text() or "{}")
    if "number" not in saved:
        print(f"no job yet: a --next is still starting ({state})", file=sys.stderr)
        return 2
    job = Job(**saved)
    result_file = state.with_name(f"{reviewer.key}-result-{job.number}.json")
    try:
        result = read_result(result_file)
    except BadResultError as e:
        print(
            f"#{job.number}: bad result ({e}); fix {result_file} and run --post again"
        )
        return 1
    # With no `gh` here, print the review for the agent to post with its own GitHub
    # tool.
    publish(job, reviewer, result, model, no_post or shutil.which("gh") is None)
    state.unlink()
    mark_activity("finish", job.number, reviewer.key)
    return 0


def _say_skipped(pr: dict, reason: str) -> None:
    """Quiet (`--next`) still says why a pull request that carries the ready label is
    skipped: otherwise the run only prints "nothing to review"."""
    print(f"#{pr['number']}: {reason} · {pr['title'][:70]}", file=sys.stderr)


def auto_select(model: str, *, quiet: bool = False) -> list[int]:
    pulls = gh_pages(f"repos/{REPO}/pulls?state=open")
    picked = []
    for pr in sorted(pulls, key=lambda p: p["number"]):
        labels = {lb["name"] for lb in pr.get("labels", [])}
        # Read reviews only for pull requests the labels leave in.
        if ready_label(model) not in labels or pr.get("draft"):
            reason = "draft" if pr.get("draft") else f"no {ready_label(model)} label"
            if not quiet:
                print(f"#{pr['number']}: {reason} · {pr['title'][:70]}")
            elif ready_label(model) in labels:
                _say_skipped(pr, reason)
            continue
        reviews = trusted(gh_pages(f"repos/{REPO}/pulls/{pr['number']}/reviews"))
        reason = select_reason(pr, reviews, model, *recheck_times(pr["number"], model))
        if not quiet:
            print(f"#{pr['number']}: {reason or 'to review'} · {pr['title'][:70]}")
        elif reason is not None:
            _say_skipped(pr, reason)
        if reason is None:
            picked.append(pr["number"])
    return picked


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("reviewer", choices=sorted(REVIEWERS))
    ap.add_argument("prs", nargs="*", type=int, help="pull request numbers, in order")
    ap.add_argument(
        "--auto", action="store_true", help="pick the pull requests (see above)"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="list what would run, run nothing"
    )
    ap.add_argument(
        "--no-post", action="store_true", help="write each review to a file instead"
    )
    ap.add_argument(
        "--keep-going", action="store_true", help="go on after a failed run"
    )
    ap.add_argument("--max", type=int, default=0, help="review at most this many")
    ap.add_argument(
        "--model", help="model for the CLI's --model; also named on the review"
    )
    ap.add_argument("--timeout", type=int, default=90, help="minutes per pull request")
    ap.add_argument(
        "--agent-arg",
        action="append",
        help="replace the default sandbox/permission flags (repeat per argument)",
    )
    ap.add_argument(
        "--workdir", help="where worktrees go (default: the system temp dir)"
    )
    ap.add_argument(
        "--next",
        action="store_true",
        help="inside an agent: check out the next pull request and print its prompt",
    )
    ap.add_argument(
        "--post",
        action="store_true",
        help="inside an agent: post the result of the review --next started",
    )
    ap.add_argument(
        "--only-ready",
        action="store_true",
        help="with --next: skip a pull request that --status would not call ready",
    )
    ap.add_argument(
        "--status",
        nargs="+",
        type=int,
        metavar="PR",
        help="after posting: is the recheck of these pull requests ready, waiting or over",
    )
    args = ap.parse_args(argv)
    reviewer = REVIEWERS[args.reviewer]
    if args.status:
        return status(reviewer, args.status)
    if args.next:
        return next_job(reviewer, list(args.prs), args.workdir, args.only_ready)
    if args.post:
        return post_job(reviewer, args.model, args.no_post)
    if (
        shutil.which("codex" if reviewer.key == "codex" else "agy") is None
        and not args.dry_run
    ):
        print(
            f"{'codex' if reviewer.key == 'codex' else 'agy'} is not on PATH",
            file=sys.stderr,
        )
        return 2
    prs = list(args.prs)
    if args.auto:
        prs += [n for n in auto_select(reviewer.key) if n not in prs]
    if args.max:
        prs = prs[: args.max]
    if not prs:
        print("nothing to review")
        return 0
    print(f"{reviewer.name} will review, in order: {' '.join(f'#{n}' for n in prs)}")
    if args.dry_run:
        return 0
    failed = []
    for number in prs:
        try:
            done = review_one(number, reviewer, args)
        except subprocess.CalledProcessError as e:
            err = (e.stderr or "").strip()[:300]
            print(f"#{number}: {' '.join(map(str, e.cmd[:3]))} failed: {err}")
            done = False
        if not done:
            failed.append(number)
            if not args.keep_going:
                rest = prs[prs.index(number) + 1 :]
                print(
                    f"stopped; not started: {' '.join(f'#{n}' for n in rest) or 'none'}"
                )
                print("run the same command again later; finished reviews are skipped")
                return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
