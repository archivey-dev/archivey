#!/usr/bin/env python3
"""Keep one "PR dashboard" issue listing where every open pull request stands.

`.github/workflows/pr-dashboard.yml` runs this on pull request and comment events,
after each review-loop, risk-label or CI run, and every two hours as a backstop. It
reads all open pull requests with one GraphQL query (paged) and rewrites the body of the
open issue whose body carries `MARKER`, creating the issue when there is none. Pin it
once by hand.

One row per pull request:

- **Tier**: the `risk:` label `risk-label.yml` keeps (deep, standard or light).
- **Rounds**: the review loop's closing comments (`ROUND_MARKER`), the count the cap is
  counted in (`dev-docs/review-loop.md`).
- **Threads**: unresolved review threads.
- **Approvals**: the `ok:<model>` labels on the pull request, and how many commits
  came after each approval. Only the labels approve, so that the implementer can
  withdraw an approval by taking its label off after a significant change. The review
  loop puts `ok:opus` on with an approving round and takes it off with a failing one;
  this script does the same for the other models from their own reviews
  (`label_changes`). The commit count starts from the last approving round's SHA (for
  `ok:opus`), else the model's latest approving review's, else the label's time by
  commit date. Light and standard need `ok:opus`;
  deep also needs one of `SECOND_MODELS`, unless the maintainer put `WAIVER_LABEL` on
  or the implementer put `SWEEP_LABEL` on (`SWEPT_LABEL` once the sweep has read it),
  or the external-review gate put `GATE_LABEL` on (`external_gate.py`; it runs first,
  once per head, where a first read would be queued, and posts its decision as a
  comment; `gate_due`).
- **CI**, **conflict** or **behind** `main`, and **stacked on** (a base other than
  main). A pull request to main whose head ran only as a stacked one is pending until
  the macOS legs that run left out have passed (`mac_legs_owed`).
- **Maintainer**: what waits on the maintainer: a review requested from them, a
  `needs-decision` label, or a `merge: maintainer` pull request that is approved, green
  and mergeable.

Before that it puts each second model's `ok:` label on or takes it off from that model's
latest review (`label_changes`), so nobody adds those labels by hand. It also takes a
`READY_LABEL` (`cold-review: <model>`) off once it is stale: after a push, after that
model's review, once its `COLD_REVIEW_ROUNDS` are spent, or, on a recheck, when Opus had
not approved after the model's review and before the label went on
(`ready_label_removals`). It also takes one off a pull request that is not deep, and a
first-read one off a head not ready for it: no `ok:opus`, the proof pass not settled
or its threads open, a sweep, swept or waiver label, or a second model's `ok:`. It puts
a recheck `READY_LABEL` on once Opus has approved the fixes of the last second model's
findings (`recheck_label_additions`), so the recheck waits on nobody. The
"Cold review queue" section lists the pull requests that carry one, per model.

After the rows it keeps one `NEXT_PREFIX` label on each pull request, the step it
waits for next (`next_step`; `dev-docs/review-loop.md`, "The next-step label"), and
shows it in the Next column. When that step is an Opus round owed for fixes that have
sat still, it puts `review` on and runs the review loop (`start_owed_rounds`); when it
is a deep pull request's proof pass and the head has sat still, it puts `proof` on and
runs the proof pass (`start_owed_proofs`). When the step is the merge, it enables
squash auto-merge with the merge-queue App's token (``QUEUE_TOKEN``;
`enable_owed_auto_merge`); a `HOLD_LABEL` pull request gets ``hold`` instead and is
never queued; one already queued is taken out of the queue and its auto-merge turned
off, with the same token (`release_held`).

The Now column shows who is on each pull request: the `WORKING_PREFIX` markers
sessions put on with `pr_activity.py`, and the queued or running `WORKING_RUNS`
workflow runs, with their age; one past its role's `WORKING_STALE_HOURS` is flagged
and listed under "Stale markers".

It also keeps the `STATUS_CONTEXT` commit status on each head: success once the
labels cover what the tier needs and `HOLD_LABEL` is off (`approvals_status`), which
branch protection can require. It posts only when the status would change.

A title off the format of `pr_title.py` gets a failed `TITLE_CONTEXT` status, shows in
the Title column and holds the row at ``fixes`` once the reviews are done. One in the
merge queue stays there.

Stdlib only; GitHub is reached through ``gh``: one GraphQL query for the pull
requests, REST for each one's label, auto-merge and merge-queue events
(`label_events`), and the ``enablePullRequestAutoMerge`` mutation. ``--dry-run`` prints
the body and changes nothing. The parsing is in pure functions, tested by
`scripts/tests/test_pr_dashboard.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import external_gate
import pr_title

MARKER = "<!-- archivey-pr-dashboard -->"
TITLE = "PR dashboard"
MAINTAINER = "davitf"
ROUND_MARKER = "<!-- archivey-review-round"
#: GraphQL drops the `[bot]` suffix that REST shows.
WORKFLOW_AUTHORS = frozenset({"github-actions", "github-actions[bot]"})
APPROVING_ROUND = frozenset({"clean", "approved", "conditional"})
#: The models whose approval counts as the deep tier's second one (`review-loop.md`
#: §"Second-model reviews"). Others still show when they approve.
SECOND_MODELS = ("codex", "antigravity", "cursor")
#: The name a review's `**<Reviewer>**` line gives, to the short name used here.
REVIEWERS = {"claude code": "opus", "claude": "opus"}
#: Every model a review may name; a review naming another is ignored, so a body's text
#: never reaches the table.
KNOWN_MODELS = frozenset({"opus", "fable", *SECOND_MODELS})
#: Who posts second-model reviews: agents post through the maintainer's account, Cursor
#: as its own app. A review by anyone else is not an approval, since anyone can post a
#: COMMENT review on a public repository.
TRUSTED_REVIEWERS = frozenset({MAINTAINER, "cursor", "cursor[bot]"})
#: `pr-dashboard-signal.yml`'s job, always skipped: its run only starts this script and
#: says nothing about the code. One still queued would show the row as pending.
SIGNAL_CHECK = "Signal the PR dashboard"
#: Conclusions that say nothing about the code: a cancelled run is usually superseded.
NEUTRAL = frozenset({"CANCELLED", "SKIPPED", "NEUTRAL", "STALE"})
#: The macOS legs `speedups-publish.yml` and `python-distributions.yml` leave out of a
#: stacked pull request's run, by a leg of the same run that is always there with them.
#: On a pull request to main they are owed (`mac_legs_owed`).
MAC_LEGS = {
    "wheels / Windows x86_64": ("wheels / macOS arm64", "wheels / macOS x86_64"),
    "python.org 3.14 / Windows": ("python.org 3.11 / macOS",),
}
#: How many of a head's checks `QUERY` reads.
ROLLUP_LIMIT = 100
UPDATED_PREFIX = "_Updated "
#: GitHub's refusal once a commit holds its cap of statuses for one context. Nothing a
#: run can do changes it, so the status is left as it is.
STATUS_CAP = "maximum number of statuses"
#: The commit status this script keeps on each pull request's head, which branch
#: protection can require. `approvals_status` says what it reads.
STATUS_CONTEXT = "approvals"
#: The commit status that says a title is off the format (`title_change`). Posted only
#: for a bad title, and once more when the title is fixed; not a required check.
TITLE_CONTEXT = "PR title"
#: Put on a deep pull request by the maintainer when Opus alone is enough (a port, or a
#: public name the deep-reviewed plan already covers).
WAIVER_LABEL = "second-model: waived"
#: Put on a deep pull request by its implementer when the second model reads it at the
#: feature-end sweep instead of on its own: an opt-in feature still being built, or the
#: fix for a sweep's finding (`dev-docs/review-loop.md`, "Per pull request or at the
#: sweep"). Opus alone approves it for now.
SWEEP_LABEL = "second-model: sweep"
#: Replaces `SWEEP_LABEL` once the sweep has read the pull request (on its hub), so
#: an open pull request keeps the exemption and a label query lists only owed reads.
SWEPT_LABEL = "second-model: swept"
#: Put on by this script when `external_gate.py` decides a deep pull request needs no
#: second model's read (`gate_due`). It counts as the second approval, like
#: `WAIVER_LABEL`. Anyone who takes it off asks for the read, and it does not go back
#: on.
GATE_LABEL = "second-model: not needed"
#: The labels that excuse a deep pull request from a second model's per-PR read.
EXEMPT_LABELS = frozenset({WAIVER_LABEL, SWEEP_LABEL, SWEPT_LABEL, GATE_LABEL})
#: The label the PR dashboard puts on (the implementer, for Antigravity's first read)
#: when a pull request's head is ready for that model's cold round
#: (`dev-docs/review-loop.md`, "Second-model reviews");
#: `batch_cold_review.py` picks only pull requests that carry it.
READY_LABEL = "cold-review: {model}"
#: The models that read from `READY_LABEL`.
COLD_REVIEWERS = ("codex", "antigravity")
#: Automatic rounds per model: the first read and two rechecks. After them the label
#: comes off and the pull request waits on the maintainer (`batch_cold_review.py`'s
#: `MAX_ROUNDS`).
COLD_REVIEW_ROUNDS = 3
#: The proof pass's closing comment (`proof-pass.yml`), one per head it ran on. A pass
#: that did not finish posts `archivey-proof-pass-attempt` instead, which is no pass.
PROOF_MARKER = "<!-- archivey-proof-pass sha="
#: The prefix of the one label that says what a pull request waits for next
#: (`next_step`). The dashboard keeps it; nobody puts it on by hand.
NEXT_PREFIX = "next: "
#: Each next step, and the description its label carries in the repository.
NEXT_STEPS = {
    "opus": "An Opus round of the review loop: queued, or the implementer adds `review` "
    "(after fixes, the dashboard does once the head sits still)",
    "proof": "The proof pass: running, or the dashboard starts it once the head sits "
    "still",
    "cold-review": "A second model's first read: the dashboard queues Codex, unless a "
    "person took a ready label off",
    "codex": "Codex's cold read or recheck (`cold-review: codex`)",
    "antigravity": "Antigravity's cold read or recheck (`cold-review: antigravity`)",
    "fixes": "The implementer: fix findings, answer or resolve threads, or merge main",
    "ci": "CI: pending or red, or no `risk:` label yet (rerun the Risk label workflow, "
    "or set the label by hand on a fork's pull request)",
    "maintainer": "The maintainer: a decision, a review, spent rounds or the merge",
    "merge": "Approved and green: the dashboard queues it (`enable_owed_auto_merge`), "
    "or an agent enables auto-merge",
    "hold": "Approved and green, but held (`hold` label, e.g. for the next minor): "
    "merges once the maintainer takes the label off",
}
#: The label that holds an approved pull request back from the merge, e.g. for the next
#: minor release (davitf, 2026-12-17). Reviews still run; `next_step` gives ``hold``
#: instead of ``merge``, `approvals_status` fails (which keeps it out of the queue once
#: `approvals` is a required check on `main`), `auto_merge_owed` never queues it,
#: `release_held` takes a queued one out on the label's event (with the queue token),
#: and the queue's own `approvals` job (`approvals-merge-queue.yml`) fails a held one
#: when it builds the group. Without the queue token, a hold put on during the queue's
#: CI needs a manual dequeue.
HOLD_LABEL = "hold"
#: The prefix of the in-progress marker a session puts on with `pr_activity.py`.
WORKING_PREFIX = "working: "
#: Each marker's role, and how many hours it may stay on before the dashboard calls it
#: stale: a session that died without `pr_activity.py finish`. The review loop and the
#: proof pass time out within an hour; a cold read takes up to an hour or two; fixes
#: can take a working day.
WORKING_STALE_HOURS = {
    "opus": 2,
    "proof": 2,
    "codex": 3,
    "antigravity": 3,
    "fable": 3,
    "fixes": 8,
}
#: The workflows whose own runs show as working, by role, with no marker needed.
WORKING_RUNS = {"Review loop": "opus", "Proof pass": "proof"}
#: The words in a title that mark a pull request that never merges (sweep hubs, design
#: drafts), as `batch_cold_review.select_reason` reads them.
NEVER_MERGE = ("never merge", "do not merge")
#: The review loop's rounds an agent can ask for in one review phase; past them only a
#: person's `review` label runs one (`review_loop_gate.py`'s `MAX_ROUNDS`). A phase
#: starts after a finished proof pass and after each second model's review
#: (`_phase_rounds`).
LOOP_AGENT_ROUNDS = 5
#: The loop's rounds on a pull request past which an agent's label runs none, whatever
#: the phase: the ceiling less the rounds kept for a person (`review_loop_gate.py`'s
#: ``MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS``).
LOOP_AGENT_TOTAL = 15
#: How many reviews `QUERY` reads per pull request (the newest ones; its `last:`).
REVIEW_WINDOW = 100
#: The page size `label_events` reads the REST events in (the API's most).
EVENTS_PAGE = 100
#: Sorts after every ISO timestamp: when a label went on that is newer than anything.
NOW_SENTINEL = "~"

_FIELD = re.compile(r"(\w+)=(\S+)")
_REVIEW_HEAD = re.compile(
    r"^## Round \d+ · (?P<verdict>[^\n]*)\n+\*\*(?P<who>[^*\n]+)\*\*"
)


def ready_label(model: str) -> str:
    return READY_LABEL.format(model=model)


def parse_review(body: str) -> tuple[str, str] | None:
    """The reviewer and verdict a review-skill review body states, or ``None``."""
    m = _REVIEW_HEAD.match(body or "")
    if not m:
        return None
    who = m["who"].strip().lower()
    verdict = m["verdict"]
    if "Approve" in verdict:
        kind = "approve"
    elif "Request Changes" in verdict:
        kind = "changes"
    elif "decision" in verdict.lower():
        kind = "decision"
    else:
        kind = "other"
    return REVIEWERS.get(who, who), kind


@dataclass
class Working:
    """Someone on the pull request now: a `working:` marker or a running workflow."""

    role: str
    #: ``None`` when the label's event has not shown up yet: just put on.
    minutes: int | None
    stale: bool

    def cell(self) -> str:
        if self.minutes is None:
            age = "?"
        elif self.minutes < 60:
            age = f"{self.minutes}m"
        else:
            age = f"{self.minutes // 60}h"
        return f"{self.role} {age}{' ⚠' if self.stale else ''}"


def _minutes(since: str, now: str) -> int:
    try:
        start = datetime.fromisoformat(since)
        end = datetime.fromisoformat(now)
    except ValueError:
        return 0
    return max(0, int((end - start).total_seconds() // 60))


def _working(pr: dict, running: list[tuple[str, str]], now: str) -> list[Working]:
    """The markers on the pull request, then the workflow runs on it, oldest first."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    on = _label_times(pr, "LabeledEvent")
    found = [
        (n[len(WORKING_PREFIX) :], on.get(n, ""))
        for n in sorted(labels)
        if n.startswith(WORKING_PREFIX)
        and n[len(WORKING_PREFIX) :] in WORKING_STALE_HOURS
    ]
    out = []
    for role, since in [*found, *running]:
        minutes = _minutes(since, now) if since else None
        stale = minutes is not None and minutes >= 60 * WORKING_STALE_HOURS[role]
        out.append(Working(role, minutes, stale))
    return out


@dataclass
class Row:
    number: int
    title: str
    url: str
    draft: bool
    tier: str
    rounds: int
    review_in_flight: bool
    open_threads: int
    #: Model -> commits after its approval, or ``None`` when the approved commit is no
    #: longer in the pull request (a rebase or force push).
    approvals: dict[str, int | None]
    needed: list[str]
    ci: str
    conflict: bool
    behind: bool
    base: str
    head: str
    head_sha: str
    #: The `STATUS_CONTEXT` status on the head now, as ``(state, description)``.
    status: tuple[str, str] | None
    maintainer_merges: bool
    #: What is wrong with the title (`pr_title.title_problem`); ``None`` for a bot's
    #: pull request, whose title its tool writes.
    title_problem: str | None = None
    #: The state of the `TITLE_CONTEXT` status on the head now, as `status` has it.
    title_status: tuple[str, str] | None = None
    #: `HOLD_LABEL` is on.
    held: bool = False
    waits: list[str] = field(default_factory=list)
    stacked_on: str = ""
    #: A deep pull request whose second model reads it at the feature sweep.
    sweep: bool = False
    #: The models whose `READY_LABEL` is on: their cold round is queued.
    cold_ready: list[str] = field(default_factory=list)
    #: What the pull request waits for next, a key of `NEXT_STEPS` (`next_step`), or
    #: ``None`` for one that never merges.
    next: str | None = None
    #: Who is on it now (`Working`).
    working: list[Working] = field(default_factory=list)
    #: The loop's rounds in the current review phase (`_phase_rounds`), which the
    #: agent rounds (`LOOP_AGENT_ROUNDS`) count; ``None``: every round counts.
    phase_rounds: int | None = None
    #: `ci` is pending only because of `mac_legs_owed`.
    macs_owed: bool = False

    @property
    def agent_rounds_spent(self) -> bool:
        """The loop's agent rounds are spent, for this phase (`LOOP_AGENT_ROUNDS`) or in
        all (`LOOP_AGENT_TOTAL`): only a person's `review` label starts another
        (`review_loop_gate.py`, `MAX_ROUNDS` and `PERSON_SPARE_ROUNDS`)."""
        n = self.rounds if self.phase_rounds is None else self.phase_rounds
        return n >= LOOP_AGENT_ROUNDS or self.rounds >= LOOP_AGENT_TOTAL

    @property
    def missing(self) -> list[str]:
        """The approvals in `needed` that no `ok:` label covers. The one place that
        decides it, for the dashboard cell and the required status alike."""
        covered = {
            "opus": "opus" in self.approvals,
            "second model": any(m in self.approvals for m in SECOND_MODELS),
        }
        return [n for n in self.needed if not covered[n]]

    @property
    def tier_known(self) -> bool:
        """A `risk:` label names one of the three tiers. Without one, `needed` holds
        only what every tier needs, so a deep pull request would pass on Opus's
        approval alone (#2198 and #2243 merged that way)."""
        return self.tier in ("light", "standard", "deep")

    @property
    def approved(self) -> bool:
        return self.tier_known and not self.missing


def _nodes(obj: dict | None, key: str) -> list:
    return ((obj or {}).get(key) or {}).get("nodes") or []


def _login(item: dict) -> str:
    return ((item or {}).get("author") or {}).get("login", "")


def _commits_after_sha(commits: list[dict], sha: str) -> int | None:
    oids = [c["commit"]["oid"] for c in commits]
    for i, oid in enumerate(oids):
        if oid == sha or (len(sha) >= 7 and oid.startswith(sha)):
            return len(oids) - 1 - i
    return None


def _commits_after_time(commits: list[dict], at: str) -> int:
    return sum(1 for c in commits if c["commit"].get("committedDate", "") > at)


def _last_round(pr: dict) -> tuple[str, dict[str, str]] | None:
    """The loop's last round marker: ``(createdAt, fields)``, or ``None``."""
    rounds = []
    for c in _nodes(pr, "comments"):
        if _login(c) not in WORKFLOW_AUTHORS:
            continue
        line = (c.get("body") or "").split("\n", 1)[0]
        if line.startswith(ROUND_MARKER + " "):
            fields = dict(_FIELD.findall(line))
            if fields.get("n", "").isdigit():
                rounds.append((int(fields["n"]), c.get("createdAt") or "", fields))
    if not rounds:
        return None
    _, at, fields = max(rounds, key=lambda r: r[0])
    return at, fields


def _approves(fields: dict[str, str]) -> bool:
    return fields.get("verdict", "").rstrip("->") in APPROVING_ROUND


def _records(pr: dict) -> dict[str, tuple[str, str]]:
    """The approved commit each model's latest approval names: ``(kind, sha)``.

    For the loop, the last round's marker when its verdict approves; for another model,
    its latest review when it approves. The kind only says where the SHA came from."""
    records: dict[str, tuple[str, str]] = {}

    last = _last_round(pr)
    if last and _approves(last[1]) and last[1].get("sha"):
        records["opus"] = ("round", last[1]["sha"].rstrip("->"))

    latest: dict[str, tuple[str, str, str]] = {}
    for r in _nodes(pr, "reviews"):
        if _login(r) not in TRUSTED_REVIEWERS:
            continue
        parsed = parse_review(r.get("body") or "")
        # The loop's rounds are read above.
        if not parsed or parsed[0] == "opus" or parsed[0] not in KNOWN_MODELS:
            continue
        model, verdict = parsed
        at = r.get("submittedAt") or ""
        if model not in latest or at >= latest[model][0]:
            latest[model] = (at, verdict, ((r.get("commit") or {}).get("oid") or ""))
    for model, (_, verdict, sha) in latest.items():
        if verdict == "approve" and sha:
            records[model] = ("review", sha)
    return records


def _label_times(
    pr: dict, kind: str, skip_actors: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Label name -> when it last went on (``LabeledEvent``) or came off
    (``UnlabeledEvent``), leaving out events by `skip_actors` (read on removals
    only)."""
    times: dict[str, str] = {}
    for ev in _nodes(pr, "timelineItems"):
        if ev.get("__typename") != kind:
            continue
        if skip_actors and ((ev.get("actor") or {}).get("login") or "") in skip_actors:
            continue
        name = (ev.get("label") or {}).get("name", "")
        times[name] = max(times.get(name, ""), ev.get("createdAt") or "")
    return times


#: The models whose `ok:` label follows their own reviews (`label_changes`). The loop's
#: `ok:opus` is set by the gate when a round closes.
REVIEW_LABELLED = (*SECOND_MODELS, "fable")


def label_changes(pr: dict) -> list[tuple[str, str]]:
    """The `ok:<model>` labels to put on or take off, from each second model's latest
    review by a trusted author (`TRUSTED_REVIEWERS`).

    An approving review, conditional included, puts the label on; a later one that does
    not approve takes it off. The conditional's fixes come after it, and the dashboard
    shows how many commits did. A label put on or taken off after the review is
    someone's later decision, and the review does not undo it: the implementer takes a
    label off after a significant change (`address-review-findings` §7), and only the
    model's next approving review puts it back."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    on, off = _label_times(pr, "LabeledEvent"), _label_times(pr, "UnlabeledEvent")
    latest: dict[str, tuple[str, str]] = {}
    for r in _nodes(pr, "reviews"):
        if _login(r) not in TRUSTED_REVIEWERS:
            continue
        parsed = parse_review(r.get("body") or "")
        if not parsed or parsed[0] not in REVIEW_LABELLED:
            continue
        model, verdict = parsed
        at = r.get("submittedAt") or ""
        if model not in latest or at >= latest[model][0]:
            latest[model] = (at, verdict)
    changes = []
    for model in sorted(latest):
        at, verdict = latest[model]
        label = f"ok:{model}"
        # The labels list is current; the events may lag behind it. A label off
        # whose last visible event still puts it on was just taken off, and a label on
        # with no visible event was just put on: neither is undone.
        if verdict == "approve":
            if (
                label not in labels
                and at > off.get(label, "")
                and on.get(label, "") <= off.get(label, "")
            ):
                changes.append(("add", label))
        elif label in labels and at > on.get(label, NOW_SENTINEL):
            changes.append(("remove", label))
    return (
        changes
        + gate_label_removals(pr)
        + ready_label_removals(pr)
        + recheck_label_additions(pr)
        + first_read_label_additions(pr)
    )


def _cold_rounds(pr: dict) -> dict[str, list[tuple[str, str]]]:
    """Model -> its trusted reviews as ``(submittedAt, verdict)``, oldest first.

    Only the newest `REVIEW_WINDOW` reviews are fetched (every Opus round and every
    thread reply is one), so on a longer pull request an early round can be out of
    sight and the count low; `batch_cold_review.py` reads them all and still refuses a
    fourth round."""
    rounds: dict[str, list[tuple[str, str]]] = {}
    for r in _nodes(pr, "reviews"):
        if _login(r) not in TRUSTED_REVIEWERS:
            continue
        parsed = parse_review(r.get("body") or "")
        if parsed and parsed[0] in COLD_REVIEWERS:
            rounds.setdefault(parsed[0], []).append(
                (r.get("submittedAt") or "", parsed[1])
            )
    return {m: sorted(v) for m, v in rounds.items()}


def _opus_approved_at(pr: dict) -> str:
    """When the loop's last round was posted, if it approved (conditional included);
    else ``""``. By order, not commit, like `batch_cold_review.opus_approved_since`: a
    head that only adds a conditional approval's fixes needs no new round."""
    last = _last_round(pr)
    return last[0] if last and _approves(last[1]) else ""


def _phase_rounds(pr: dict) -> int:
    """The loop's rounds posted after the latest finished proof pass and the latest
    second model's review: the rounds of the current review phase, which the agent
    rounds count (#2102; `review_loop_gate.phase_rounds` is the gate's copy)."""
    proof = _proof_pass(pr)
    # Every second model starts a phase, Cursor included; `_latest_cold_review` keeps
    # to the `COLD_REVIEWERS` that the cold-review labels drive.
    second = [
        r.get("submittedAt") or ""
        for r in _nodes(pr, "reviews")
        if _login(r) in TRUSTED_REVIEWERS
        and (parsed := parse_review(r.get("body") or ""))
        and parsed[0] in SECOND_MODELS
    ]
    since = max([proof[0] if proof else "", *second])
    return sum(
        1
        for c in _nodes(pr, "comments")
        if _login(c) in WORKFLOW_AUTHORS
        and (c.get("body") or "").startswith(ROUND_MARKER + " ")
        and (c.get("createdAt") or "") > since
    )


def _proof_pass(pr: dict) -> tuple[str, str] | None:
    """The latest finished proof pass: ``(createdAt, sha)``, or ``None``."""
    passes = []
    for c in _nodes(pr, "comments"):
        if _login(c) not in WORKFLOW_AUTHORS:
            continue
        line = (c.get("body") or "").split("\n", 1)[0]
        if line.startswith(PROOF_MARKER):
            sha = dict(_FIELD.findall(line)).get("sha", "")
            passes.append((c.get("createdAt") or "", sha.rstrip("->")))
    return max(passes) if passes else None


def _is_head(pr: dict, sha: str) -> bool:
    head = pr.get("headRefOid") or ""
    return bool(sha) and bool(head) and (head == sha or head.startswith(sha))


def proof_settled(pr: dict) -> bool:
    """Whether no fixes of the proof pass wait for Opus: the pass read the head
    (nothing was pushed after it), or the loop approved after it. With the pass at the
    head its findings may still be open: callers check the threads."""
    proof = _proof_pass(pr)
    if proof is None:
        return False
    at, sha = proof
    return _is_head(pr, sha) or _opus_approved_at(pr) > at


def _first_read_unready(pr: dict, labels: set[str]) -> bool:
    """Whether a first-read `READY_LABEL` came too early (#1986 got `cold-review:
    codex` before its proof pass): `batch_cold_review.select_reason`'s guards, and on
    the proof pass stricter, since that script accepts any finished pass. Here the pass
    must be settled (`proof_settled`), and when it read the head, no thread may be open,
    since those are its findings not yet fixed."""
    proof = _proof_pass(pr)
    return (
        "ok:opus" not in labels
        or bool(labels & EXEMPT_LABELS)
        or any(f"ok:{m}" in labels for m in SECOND_MODELS)
        or not proof_settled(pr)
        or (
            proof is not None
            and _is_head(pr, proof[1])
            and any(not t.get("isResolved") for t in _nodes(pr, "reviewThreads"))
        )
    )


def ready_label_removals(pr: dict) -> list[tuple[str, str]]:
    """The `READY_LABEL`s to take off. The label says the head it went on with is
    ready for that model, so it comes off after a commit made since, after the model's
    review (`batch_cold_review.py` takes it off when it posts; this covers a review
    posted another way), and once the model's `COLD_REVIEW_ROUNDS` are spent.

    "Made since" is the commit's own date, not its push: a commit made before the label
    went on and pushed after it leaves the label on. What still guards that head is the
    batch script's checks (an Opus approval newer than the model's last review, a head
    not already reviewed).

    For a recheck (the model has reviewed before), the label also comes off unless the
    loop's last round approved (conditional included) after that review and before the
    label went on: the recheck label goes on only once Opus has approved the fixes.

    It also comes off a pull request that is not deep, and, for a first read, unless
    the head is ready for one (`_first_read_unready`): `ok:opus` on, the proof pass
    settled, and no sweep, waiver or second model's `ok:` label."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    on = _label_times(pr, "LabeledEvent")
    last_commit = max(
        (c["commit"].get("committedDate") or "" for c in _nodes(pr, "commits")),
        default="",
    )
    rounds = _cold_rounds(pr)
    tier = next((n for n in labels if n.startswith("risk: ")), "")
    changes = []
    for model in COLD_REVIEWERS:
        label = ready_label(model)
        if label not in labels:
            continue
        # No event for a label that is on: the events have not caught up with a label
        # put on seconds ago, so it is the newest.
        at = on.get(label, NOW_SENTINEL)
        own = rounds.get(model, [])
        approved = _opus_approved_at(pr)
        if (
            last_commit > at
            or any(t > at for t, _ in own)
            or len(own) >= COLD_REVIEW_ROUNDS
            or (own and not own[-1][0] < approved <= at)
            or (tier and tier != "risk: deep")
            or (not own and _first_read_unready(pr, labels))
        ):
            changes.append(("remove", label))
    return changes


def _conditional_fixes_pending(pr: dict) -> bool:
    """Whether the loop's last round approved with a condition and the head is still
    the commit it read: the conditional's fixes are not pushed yet.

    A condition can ask only for a PR-description edit, which moves no commit (#2147
    sat at `next: fixes` after one). So the fixes also count as done when the
    description was edited after the round was posted and no review thread is open:
    the implementer resolves a thread once its fix is in. A conditioned finding posted
    in the review body has no thread, so nothing here sees its fix: the responder skill
    has the implementer push code fixes before editing the description."""
    last = _last_round(pr)
    if (
        last is None
        or last[1].get("verdict", "").rstrip("->") != "conditional"
        or not _is_head(pr, last[1].get("sha", "").rstrip("->"))
    ):
        return False
    edited = pr.get("lastEditedAt") or ""
    return not (
        edited > last[0]
        and not any(not t.get("isResolved") for t in _nodes(pr, "reviewThreads"))
    )


def recheck_label_additions(pr: dict) -> list[tuple[str, str]]:
    """The recheck `READY_LABEL` to put on, so nobody has to: a recheck always goes to
    the model that read last, once Opus has approved the fixes of its findings (#2075
    waited at `next: antigravity` because nobody put the label on).

    It goes on when the pull request is deep, carries `ok:opus` and no `review` label
    (a queued round), and has no sweep, waiver or second model's `ok:` label; the model
    that reviewed last did not approve, has rounds left, and the loop's last round
    approved after that review. After a conditional approval it waits until the head
    has moved past the commit Opus read, so the model reads the conditional's fixes, or
    the description was edited after the round with no review thread open
    (`_conditional_fixes_pending`).

    A label a person took off after that approval stays off: that was their decision.
    The dashboard's own removals (a commit made after its label) do not count, so the
    label goes back on for the new head. The first read's label comes from
    `first_read_label_additions`."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    if (
        "risk: deep" not in labels
        or "ok:opus" not in labels
        or "review" in labels
        or labels & EXEMPT_LABELS
        or any(f"ok:{m}" in labels for m in SECOND_MODELS)
    ):
        return []
    latest = _latest_cold_review(pr)
    if latest is None:
        return []
    model, at, _ = latest
    label = ready_label(model)
    own = _cold_rounds(pr).get(model, [])
    approved = _opus_approved_at(pr)
    off = _label_times(pr, "UnlabeledEvent", skip_actors=WORKFLOW_AUTHORS)
    if (
        label in labels
        or not own
        or own[-1][1] == "approve"
        or len(own) >= COLD_REVIEW_ROUNDS
        or not approved > at
        or _conditional_fixes_pending(pr)
        or off.get(label, "") > approved
        # Taken off, but the events do not show the removal yet.
        or _label_times(pr, "LabeledEvent").get(label, "")
        > _label_times(pr, "UnlabeledEvent").get(label, "")
    ):
        return []
    return [("add", label)]


#: The model the dashboard queues a first read for. The implementer who wants
#: Antigravity instead (a pull request whose risk is mostly hostile input, which Codex
#: leaves out) puts `cold-review: antigravity` on first, or swaps the label.
FIRST_READ_MODEL = "codex"


def first_read_label_additions(pr: dict) -> list[tuple[str, str]]:
    """The first read's `READY_LABEL` to put on, so the queue fills by itself: on a head
    `ready_label_removals` would keep it on (deep, `ok:opus`, a settled proof pass with
    no open thread at its head, no sweep, waiver or second model's `ok:`), no `review`
    label, no second model's review yet, and no ready label on. It puts on
    `FIRST_READ_MODEL`'s.

    A ready label a person ever took off on this pull request means someone chose:
    nothing goes on. So does a label taken off whose removal the events do not show
    yet (its last visible event still puts it on)."""
    if not _first_read_due(pr):
        return []
    return [("add", ready_label(FIRST_READ_MODEL))]


def _first_read_due(pr: dict) -> bool:
    """The guards `first_read_label_additions` and `gate_due` share, so that the gate
    decides exactly where a first read would be queued."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    ready = {ready_label(m) for m in COLD_REVIEWERS}
    if (
        "risk: deep" not in labels
        or "review" in labels
        or labels & ready
        or _latest_cold_review(pr) is not None
        or _first_read_unready(pr, labels)
    ):
        return False
    on = _label_times(pr, "LabeledEvent")
    off_all = _label_times(pr, "UnlabeledEvent")
    off_person = _label_times(pr, "UnlabeledEvent", skip_actors=WORKFLOW_AUTHORS)
    return not any(
        off_person.get(r) or on.get(r, "") > off_all.get(r, "") for r in ready
    )


def _gate_decided_at_head(pr: dict) -> bool:
    """Whether `external_gate.py` already posted its decision for this head."""
    for c in _nodes(pr, "comments"):
        if _login(c) not in WORKFLOW_AUTHORS:
            continue
        marker = external_gate.read_marker(c.get("body") or "")
        if marker and _is_head(pr, marker[0]):
            return True
    return False


def gate_due(pr: dict) -> bool:
    """Whether `external_gate.py` decides this head now: the point where
    `first_read_label_additions` would queue a first read (deep, `ok:opus`, a settled
    proof pass with no open thread at its head, no exempting or second model's `ok:`
    label, no ready label, no second model's review yet, no `review` label, no ready
    label a person took off: `_first_read_due`), once per head. A `GATE_LABEL` a person
    took off means they asked for the read: the gate does not decide again, and the
    first read is queued as before."""
    off_person = _label_times(pr, "UnlabeledEvent", skip_actors=WORKFLOW_AUTHORS)
    return (
        _first_read_due(pr)
        and GATE_LABEL not in off_person
        and not _gate_decided_at_head(pr)
    )


def gate_label_removals(pr: dict) -> list[tuple[str, str]]:
    """`GATE_LABEL` comes off once `ok:opus` is off: the implementer took Opus's
    approval away after a significant change, so the gate decides again on the head
    Opus approves next."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    if GATE_LABEL in labels and "ok:opus" not in labels:
        return [("remove", GATE_LABEL)]
    return []


def apply_label_changes(pr: dict, changes: list[tuple[str, str]]) -> None:
    """Make the fetched data show `changes`, so this run's row and status use them."""
    nodes = pr.setdefault("labels", {}).setdefault("nodes", [])
    for action, label in changes:
        if action == "add":
            nodes.append({"name": label})
        else:
            nodes[:] = [n for n in nodes if n.get("name") != label]


def _approvals(pr: dict, commits: list[dict]) -> dict[str, int | None]:
    """Model -> commits made after its approval, for each `ok:<model>` label on."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    models = sorted(
        (n[3:] for n in labels if n.startswith("ok:") and n[3:] in KNOWN_MODELS),
        key=lambda m: (m != "opus", m),
    )
    records = _records(pr)
    label_times = {n[3:]: t for n, t in _label_times(pr, "LabeledEvent").items()}
    approvals: dict[str, int | None] = {}
    for model in models:
        if model in records:
            approvals[model] = _commits_after_sha(commits, records[model][1])
        elif model in label_times:
            approvals[model] = _commits_after_time(commits, label_times[model])
        else:
            approvals[model] = None
    return approvals


def _latest_results(rollup: dict | None) -> dict[str, str]:
    """Each check's latest result (failure, pending, success or neutral), this workflow's
    left out."""
    latest: dict[str, tuple[str, str]] = {}
    for c in _nodes(rollup, "contexts"):
        if c.get("__typename") == "StatusContext":
            name, at = c.get("context", ""), c.get("createdAt") or ""
            if name in (STATUS_CONTEXT, TITLE_CONTEXT):
                continue
            state = c.get("state") or ""
            result = {
                "SUCCESS": "success",
                "PENDING": "pending",
                "EXPECTED": "pending",
            }.get(state, "failure")
        else:
            # A run not started yet is the newest one; "~" sorts after any timestamp.
            name, at = c.get("name", ""), c.get("startedAt") or "~"
            if name == SIGNAL_CHECK:
                continue
            conclusion = c.get("conclusion")
            if c.get("status") != "COMPLETED" or not conclusion:
                result = "pending"
            elif conclusion in NEUTRAL:
                result = "neutral"
            elif conclusion == "SUCCESS":
                result = "success"
            else:
                result = "failure"
        if name not in latest or at >= latest[name][0]:
            latest[name] = (at, result)
    return {name: result for name, (_, result) in latest.items()}


def mac_legs_owed(rollup: dict | None) -> bool:
    """Whether the head has a run without its `MAC_LEGS`, or with one cancelled. That is
    a stacked pull request's run; once the base becomes main, a run with them starts
    (`edited`), and until it reports the older run's green checks are the only ones. Not
    decided on a head with more checks than `QUERY` reads: a macOS leg that ran could be
    among those left out, and the pull request would wait for good.

    Names alone decide, so a head can wait for legs that never come: when no run
    started, or when the new run found nothing to build on macOS (`main` already had the
    package's change). A push ends that wait, since the new head has only its own runs.
    The CI cell says "no macOS run" meanwhile."""
    if len(_nodes(rollup, "contexts")) >= ROLLUP_LIMIT:
        return False
    latest = _latest_results(rollup)
    return any(
        latest.get(leg, "neutral") != "neutral"
        and any(latest.get(mac, "neutral") == "neutral" for mac in macs)
        for leg, macs in MAC_LEGS.items()
    )


def ci_state(rollup: dict | None) -> str:
    """The head's CI: the latest run of each check, this workflow and neutral results
    left out. GitHub's own rollup state counts a cancelled run as a failure even when a
    later run of the same check passed."""
    results = set(_latest_results(rollup).values())
    for state in ("failure", "pending", "success"):
        if state in results:
            return state
    return "none"


def summarize(
    pr: dict, *, now: str | None = None, running: list[tuple[str, str]] | None = None
) -> Row:
    """One pull request's row, without the cross-PR `stacked_on`. `running` lists the
    `WORKING_RUNS` runs on it as ``(role, started)``; `now` defaults to the clock."""
    now = now or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    tier = next(
        (n.split(": ", 1)[1] for n in sorted(labels) if n.startswith("risk: ")), "?"
    )
    commits = _nodes(pr, "commits")
    rounds = sum(
        1
        for c in _nodes(pr, "comments")
        if _login(c) in WORKFLOW_AUTHORS
        and (c.get("body") or "").startswith(ROUND_MARKER + " ")
    )
    head = _nodes(pr, "headCommit")
    rollup = (head[0]["commit"].get("statusCheckRollup") if head else None) or {}
    deep = tier == "deep" and not labels & EXEMPT_LABELS
    needed = ["opus", "second model"] if deep else ["opus"]
    # The commit's own status for `STATUS_CONTEXT`: the rollup lists only its first
    # 100 contexts, and a head with more check runs hid it, so every run posted again
    # until GitHub's cap per commit refused (ce05041, 173 check runs, 12-06).
    statuses = (head[0]["commit"].get("status") if head else None) or {}
    own = statuses.get("context") or {}
    titled = statuses.get("title") or {}
    current = (
        (str(own.get("state") or "").lower(), own.get("description") or "")
        if own
        else next(
            (
                (str(c.get("state") or "").lower(), c.get("description") or "")
                for c in _nodes(rollup, "contexts")
                if c.get("__typename") == "StatusContext"
                and c.get("context") == STATUS_CONTEXT
            ),
            None,
        )
    )
    ci = ci_state(rollup)
    macs_owed = (
        ci == "success"
        and pr.get("baseRefName") == QUEUE_BRANCH
        and mac_legs_owed(rollup)
    )
    row = Row(
        number=pr["number"],
        title=pr.get("title", ""),
        url=pr.get("url", ""),
        draft=bool(pr.get("isDraft")),
        tier=tier,
        rounds=rounds,
        phase_rounds=_phase_rounds(pr),
        review_in_flight="review" in labels,
        open_threads=sum(
            1 for t in _nodes(pr, "reviewThreads") if not t.get("isResolved")
        ),
        approvals=_approvals(pr, commits),
        needed=needed,
        ci="pending" if macs_owed else ci,
        macs_owed=macs_owed,
        conflict=pr.get("mergeable") == "CONFLICTING"
        or pr.get("mergeStateStatus") == "DIRTY",
        behind=pr.get("mergeStateStatus") == "BEHIND",
        base=pr.get("baseRefName", ""),
        head=pr.get("headRefName", ""),
        head_sha=pr.get("headRefOid", ""),
        status=current,
        maintainer_merges="merge: maintainer" in labels,
        title_problem=None
        if (pr.get("author") or {}).get("__typename") == "Bot"
        else pr_title.title_problem(pr.get("title", "")),
        title_status=(
            str(titled.get("state") or "").lower(),
            titled.get("description") or "",
        )
        if titled
        else None,
        held=HOLD_LABEL in labels,
        sweep=tier == "deep" and SWEEP_LABEL in labels and WAIVER_LABEL not in labels,
        cold_ready=[m for m in COLD_REVIEWERS if ready_label(m) in labels],
    )
    requested = {
        (rr.get("requestedReviewer") or {}).get("login", "")
        for rr in _nodes(pr, "reviewRequests")
    }
    if "needs-decision" in labels:
        row.waits.append("decision")
    if MAINTAINER in requested:
        row.waits.append("review")
    if "second model" in row.missing and any(
        len(v) >= COLD_REVIEW_ROUNDS and v[-1][1] != "approve"
        for v in _cold_rounds(pr).values()
    ):
        row.waits.append("rounds")
    if (
        row.maintainer_merges
        and not row.held
        and row.approved
        and row.ci == "success"
        and not row.conflict
    ):
        row.waits.append("merge")
    row.working = _working(pr, running or [], now)
    row.next = next_step(pr, row)
    return row


def _fixes_or_opus(pr: dict, read_sha: str) -> str:
    """After a review that asked for changes: ``fixes`` while nothing has been pushed
    since it read `read_sha`, ``opus`` once something has (the fixes go through the
    loop next). A push of half the fixes shows ``opus`` too; the implementer's
    `working:` label says otherwise."""
    return "fixes" if _is_head(pr, read_sha) else "opus"


def _owed_round(pr: dict, row: Row, read_sha: str) -> str:
    """`_fixes_or_opus`, except that an Opus round past the loop's agent rounds of this
    review phase (`Row.agent_rounds_spent`) is ``maintainer``: the gate refuses an
    agent's round there, so only the maintainer's `review` label starts it. That holds
    for the fixes of a second model's findings too, whose recheck waits on that round
    (#2102), and for a proof pass's fixes (`next_step` checks those itself)."""
    step = _fixes_or_opus(pr, read_sha)
    if step == "opus" and row.agent_rounds_spent:
        return "maintainer"
    return step


def next_step(pr: dict, row: Row) -> str | None:
    """What the pull request waits for next, a key of `NEXT_STEPS`, from the order in
    `dev-docs/review-loop.md`: the Opus loop until it approves; for a deep pull request
    with no sweep or waiver label, the proof pass, its fixes approved, then a second
    model's cold read, its fixes approved and its recheck; then open threads, a title
    off the format, CI and the merge, or ``hold`` for a `HOLD_LABEL` pull request. What
    waits on the maintainer, and a conflict, come first; then a queued or running round
    or proof pass (`review` or `proof` label, a `WORKING_RUNS` run), and a `working:`
    marker that is not stale, which gives its role's step. ``None``
    for a draft or a pull request that never merges."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    title = row.title.lower()
    if row.draft or "no-review" in labels or any(w in title for w in NEVER_MERGE):
        return None
    if [w for w in row.waits if w != "merge"]:
        return "maintainer"
    if row.conflict:
        return "fixes"
    active = {w.role for w in row.working if not w.stale}
    if "review" in labels or "opus" in active:
        return "opus"
    if "proof" in labels or "proof" in active:
        return "proof"
    if "fixes" in active:
        return "fixes"
    for model in COLD_REVIEWERS:
        if model in active:
            return model
    if "opus" not in row.approvals:
        last = _last_round(pr)
        if last is None or _approves(last[1]):
            return "opus"
        return _owed_round(pr, row, last[1].get("sha", "").rstrip("->"))
    if "second model" in row.missing:
        proof = _proof_pass(pr)
        if proof is None:
            return "proof"
        if not proof_settled(pr):
            # The proof pass's fixes: an owed round, like `_owed_round`'s, but the
            # proof pass may have read the head with its fixes still to come.
            return "maintainer" if row.agent_rounds_spent else "opus"
        if row.open_threads and _is_head(pr, proof[1]):
            return "fixes"
        for model in row.cold_ready:
            return model
        latest = _latest_cold_review(pr)
        if latest is None:
            return "cold-review"
        model, at, sha = latest
        if _opus_approved_at(pr) > at:
            return "fixes" if _conditional_fixes_pending(pr) else model
        return _owed_round(pr, row, sha)
    if row.open_threads or row.title_problem:
        return "fixes"
    # An unknown tier waits for `risk-label.yml`, a workflow run like CI's.
    if row.ci in ("failure", "pending") or not row.tier_known:
        return "ci"
    if row.held:
        return "hold"
    return "maintainer" if row.maintainer_merges else "merge"


def _latest_cold_review(pr: dict) -> tuple[str, str, str] | None:
    """The newest trusted review by a `COLD_REVIEWERS` model: ``(model, submittedAt,
    commit)``."""
    latest = None
    for r in _nodes(pr, "reviews"):
        if _login(r) not in TRUSTED_REVIEWERS:
            continue
        parsed = parse_review(r.get("body") or "")
        if not parsed or parsed[0] not in COLD_REVIEWERS:
            continue
        at = r.get("submittedAt") or ""
        if latest is None or at >= latest[1]:
            latest = (parsed[0], at, (r.get("commit") or {}).get("oid") or "")
    return latest


def next_label_changes(pr: dict, row: Row) -> list[tuple[str, str]]:
    """The `NEXT_PREFIX` labels to take off and put on so that exactly the one for
    `row.next` is on (none for ``None``)."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    want = f"{NEXT_PREFIX}{row.next}" if row.next else None
    changes = [
        ("remove", n) for n in sorted(labels) if n.startswith(NEXT_PREFIX) and n != want
    ]
    if want and want not in labels:
        changes.append(("add", want))
    return changes


#: How old the last commit must be before the dashboard starts an owed Opus round or
#: proof pass (`_quiet_and_free`, for `review_round_owed` and `proof_pass_owed`): an
#: implementer may push fixes in several commits.
QUIET_MINUTES = 30
#: The review loop's workflow file, which `start_owed_rounds` asks GitHub to run.
REVIEW_WORKFLOW = "review-loop.yml"


def review_round_owed(pr: dict, row: Row, now: str) -> bool:
    """Whether the dashboard should start the Opus round the pull request waits for
    (#2084 sat at `next: opus` for eleven hours after its fixes, since nobody added
    `review`).

    The round is owed when the next step is ``opus``, a round has run before (the first
    is the implementer's call) and the head is not the commit it read, so fixes came
    after it. It waits while the head may still move: the last commit is less than
    `QUIET_MINUTES` old (by its commit date, not its push, so a session that tests for
    longer before pushing keeps its `working: fixes` marker on), or anyone is on it (a
    `working:` marker or a running round or proof pass that is not stale, as
    `next_step` reads them). The loop's agent rounds (`LOOP_AGENT_ROUNDS`) must not be
    spent, and a `review` label a person took off since the last round was their
    choice: nothing starts. The loop's own removal (it takes the label off as a round
    starts) does not count.

    It starts at most one round per head: a `review` label the dashboard put on after
    the last commit was its own start for this head, and whatever became of that round
    (refused, did not start, did not finish) is for the implementer or a person."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    last = _last_round(pr)
    if (
        row.next != "opus"
        or "review" in labels
        or last is None
        or _is_head(pr, last[1].get("sha", "").rstrip("->"))
        or row.agent_rounds_spent
        or not _quiet_and_free(pr, row, now)
        or _own_label_after(pr, "review", _last_commit_date(pr))
    ):
        return False
    off = _label_times(pr, "UnlabeledEvent", skip_actors=WORKFLOW_AUTHORS)
    return off.get("review", "") <= last[0]


def _start(repo: str, number: int, label: str, workflow: str) -> str | None:
    """Put `label` on and ask GitHub to run `workflow` for the pull request: ``None``,
    or the error. The label alone would start nothing: GitHub starts no workflow for an
    event made with a workflow's own token, except a ``workflow_dispatch``. The review
    loop's gate reads the label, so it is on before the run starts; for the proof pass
    the label only shows the queued run on the dashboard until the run takes it off."""
    try:
        _gh(
            "api",
            "--method",
            "POST",
            f"repos/{repo}/issues/{number}/labels",
            "-f",
            f"labels[]={label}",
        )
        _gh(
            "api",
            "--method",
            "POST",
            f"repos/{repo}/actions/workflows/{workflow}/dispatches",
            "-f",
            "ref=main",
            "-f",
            f"inputs[pr]={number}",
        )
    except subprocess.CalledProcessError as exc:
        # A label with no run behind it would read as a queued run forever.
        try:
            _gh(
                "api",
                "--method",
                "DELETE",
                f"repos/{repo}/issues/{number}/labels/{label}",
            )
        except subprocess.CalledProcessError:
            pass
        return str(exc)
    return None


def start_owed_rounds(
    repo: str, prs: list[dict], rows: list[Row], now: str
) -> tuple[list[int], list[str]]:
    """Start each owed round (`review_round_owed`): ``(started, errors)``. It puts
    `review` on and runs `REVIEW_WORKFLOW` (`_start`)."""
    started, errors = [], []
    for pr, row in zip(prs, rows, strict=True):
        if not review_round_owed(pr, row, now):
            continue
        error = _start(repo, pr["number"], "review", REVIEW_WORKFLOW)
        if error:
            errors.append(
                f"#{pr['number']}: could not start the owed Opus round: {error}"
            )
        else:
            started.append(pr["number"])
    return started, errors


#: The proof pass's workflow file, which `start_owed_proofs` asks GitHub to run.
PROOF_WORKFLOW = "proof-pass.yml"


def _quiet_and_free(pr: dict, row: Row, now: str) -> bool:
    """Whether the head has sat still: the last commit is `QUIET_MINUTES` old (by its
    commit date) and nobody is on the pull request (a `working:` marker or a running
    round or pass that is not stale)."""
    if any(not w.stale for w in row.working):
        return False
    last_commit = _last_commit_date(pr)
    return bool(last_commit) and _minutes(last_commit, now) >= QUIET_MINUTES


def _last_commit_date(pr: dict) -> str:
    return max(
        (c["commit"].get("committedDate") or "" for c in _nodes(pr, "commits")),
        default="",
    )


def _own_label_after(pr: dict, label: str, after: str) -> bool:
    """Whether the dashboard (a `WORKFLOW_AUTHORS` actor) put `label` on after
    `after`: its own start for this head."""
    return any(
        ev.get("__typename") == "LabeledEvent"
        and (ev.get("label") or {}).get("name") == label
        and ((ev.get("actor") or {}).get("login") or "") in WORKFLOW_AUTHORS
        and (ev.get("createdAt") or "") > after
        for ev in _nodes(pr, "timelineItems")
    )


def proof_pass_owed(pr: dict, row: Row, now: str) -> bool:
    """Whether the dashboard should start the proof pass a deep pull request waits for
    (2026-12-14: 19 deep pull requests sat at `next: proof` since no implementer added
    `proof`; maintainer, 2026-12-16: "the whole process should run automatically as
    much as possible").

    It is owed when the next step is ``proof``, the pull request is deep, no pass has
    finished (a pull request gets one) and `proof` is not on. It waits while the head
    may still move (`_quiet_and_free`). It starts at most one pass per head: a `proof`
    label the dashboard put on after the last commit was its own start, and whatever
    became of that run is for the implementer or a person. A `proof` label a person
    took off was their choice: nothing starts again. The workflow's own removal (it
    takes the label off as it starts) does not count."""
    labels = {lb["name"] for lb in _nodes(pr, "labels")}
    if (
        row.next != "proof"
        or "risk: deep" not in labels
        or "proof" in labels
        or _proof_pass(pr) is not None
        or not _quiet_and_free(pr, row, now)
        or _own_label_after(pr, "proof", _last_commit_date(pr))
    ):
        return False
    off = _label_times(pr, "UnlabeledEvent", skip_actors=WORKFLOW_AUTHORS)
    return "proof" not in off


def start_owed_proofs(
    repo: str, prs: list[dict], rows: list[Row], now: str
) -> tuple[list[int], list[str]]:
    """Start each owed proof pass (`proof_pass_owed`): ``(started, errors)``. It puts
    `proof` on and runs `PROOF_WORKFLOW` (`_start`)."""
    started, errors = [], []
    for pr, row in zip(prs, rows, strict=True):
        if not proof_pass_owed(pr, row, now):
            continue
        error = _start(repo, pr["number"], "proof", PROOF_WORKFLOW)
        if error:
            errors.append(
                f"#{pr['number']}: could not start the owed proof pass: {error}"
            )
        else:
            started.append(pr["number"])
    return started, errors


#: The branch GitHub's merge queue serves; a pull request into another is stacked.
QUEUE_BRANCH = "main"

ENABLE_AUTO_MERGE = """
mutation($pullRequestId: ID!, $head: GitObjectID!) {
  enablePullRequestAutoMerge(input: {
    pullRequestId: $pullRequestId, mergeMethod: SQUASH, expectedHeadOid: $head
  }) { clientMutationId }
}
"""


def head_arrived(pr: dict) -> str:
    """When the head reached GitHub: its first check suite's ``createdAt``, or ``""``
    when it has none. Not the commit's ``committedDate``: that is the committer's
    clock, which can be ahead, or behind by however long the commit waited to be
    pushed."""
    head = _nodes(pr, "headCommit")
    suites = (
        (head[0]["commit"].get("checkSuites") or {}).get("nodes") or [] if head else []
    )
    return min((t for s in suites if (t := s.get("createdAt"))), default="")


def auto_merge_owed(pr: dict, row: Row, own_login: str = "") -> bool:
    """Whether the dashboard should enable auto-merge: the pull request waits only for
    the merge (`next_step` gives ``merge``, so it is approved, green, not held and not
    the maintainer's), its base is `QUEUE_BRANCH`, auto-merge is off and it is not in
    the queue, and no auto-merge or queue event happened since the head reached GitHub
    (`head_arrived`), or since `HOLD_LABEL` last came off if that is later. That last
    rule makes it once per head: a person who turned auto-merge off, or a queue run
    that failed, is not overridden every cycle. Events by `own_login` (the merge-queue
    App) do not count: the dashboard's own enable, dequeue or disable is nobody saying
    no, and ``autoMergeRequest`` already says whether auto-merge is on now."""
    if row.next != "merge" or row.base != QUEUE_BRANCH:
        return False
    if pr.get("autoMergeRequest") or pr.get("isInMergeQueue"):
        return False
    arrived = head_arrived(pr)
    if not arrived:
        return False
    # The window opens when the head arrived, or later when `HOLD_LABEL` came off: a
    # hold put on after queueing takes the pull request out, and that removal must not
    # count once the hold is lifted.
    since = max(arrived, _label_times(pr, "UnlabeledEvent").get(HOLD_LABEL, ""))
    return not any(
        ev.get("__typename") == "AutoMergeEvent"
        and (ev.get("createdAt") or "") >= since
        and not (own_login and (ev.get("actor") or {}).get("login") == own_login)
        for ev in _nodes(pr, "timelineItems")
    )


def enable_owed_auto_merge(
    prs: list[dict], rows: list[Row], token: str, own_login: str = ""
) -> tuple[list[int], list[str]]:
    """Enable squash auto-merge on each pull request `auto_merge_owed` names, with
    `token`: ``(queued, errors)``. Nothing without a token. It must not be
    ``GITHUB_TOKEN``: a pull request queued with it gets no ``merge_group`` run, so the
    queue waits for checks that never start; the workflow passes a GitHub App's token.
    ``expectedHeadOid`` pins the head this run read, so a push in between is not
    queued unreviewed."""
    if not token:
        return [], []
    queued, errors = [], []
    for pr, row in zip(prs, rows, strict=True):
        if not auto_merge_owed(pr, row, own_login):
            continue
        try:
            _gh(
                "api",
                "graphql",
                "-f",
                f"query={ENABLE_AUTO_MERGE}",
                "-f",
                f"pullRequestId={pr.get('id', '')}",
                "-f",
                f"head={pr.get('headRefOid', '')}",
                token=token,
            )
        except subprocess.CalledProcessError as exc:
            errors.append(f"#{pr['number']}: could not enable auto-merge: {exc}")
        else:
            queued.append(pr["number"])
    return queued, errors


DEQUEUE = """
mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { clientMutationId } }
"""
DISABLE_AUTO_MERGE = """
mutation($id: ID!) {
  disablePullRequestAutoMerge(input: {pullRequestId: $id}) { clientMutationId }
}
"""


def release_owed(pr: dict, row: Row) -> bool:
    """Whether `release_held` has work on this pull request: it carries `HOLD_LABEL`
    and is in the merge queue or has auto-merge on."""
    return row.held and bool(pr.get("isInMergeQueue") or pr.get("autoMergeRequest"))


def release_held(
    prs: list[dict], rows: list[Row], token: str
) -> tuple[list[int], list[str]]:
    """Take each `HOLD_LABEL` pull request out of the merge queue and turn its
    auto-merge off, with `token`: ``(released, errors)``. The queue's own `approvals`
    job reads `hold` only when it builds the group, so a hold put on while the group's
    CI runs (half an hour or more) is caught here, on the label's own event. Nothing
    without a token: then a hold on a queued pull request needs a manual dequeue.
    Taking `hold` off later re-queues the head (`auto_merge_owed`). The two steps are
    independent and each is tried and reported on its own: a pull request that left the
    queue by itself makes the dequeue fail, and auto-merge must still go off. One step
    that worked counts the pull request as released."""
    if not token:
        return [], []
    released, errors = [], []
    for pr, row in zip(prs, rows, strict=True):
        if not release_owed(pr, row):
            continue
        steps = [
            (DEQUEUE, pr.get("isInMergeQueue"), "could not take it out of the queue"),
            (
                DISABLE_AUTO_MERGE,
                pr.get("autoMergeRequest"),
                "could not turn auto-merge off",
            ),
        ]
        done = []
        for query, due, failure in steps:
            if not due:
                continue
            try:
                _gh(
                    "api",
                    "graphql",
                    "-f",
                    f"query={query}",
                    "-f",
                    f"id={pr.get('id', '')}",
                    token=token,
                )
            except subprocess.CalledProcessError as exc:
                prefix = "dequeued, but" if DEQUEUE in done else "held, but"
                errors.append(f"#{pr['number']}: {prefix} {failure}: {exc}")
                continue
            done.append(query)
        if done:
            released.append(pr["number"])
    return released, errors


def approvals_status(row: Row) -> tuple[str, str]:
    """The `STATUS_CONTEXT` commit status: success once the `ok:` labels cover what the
    tier needs, which takes a `risk:` label (`Row.tier_known`). Commits made since an
    approval do not fail it: the implementer takes a label off after a significant
    change (`address-review-findings`)."""
    got = [m for m in row.approvals if m == "opus" or m in SECOND_MODELS]
    text = f"{_got_of_needed(row)} approvals"
    if got:
        text += ": " + ", ".join(got)
    if row.held:
        return "failure", f"{text}; held: take `{HOLD_LABEL}` off to merge"
    if row.approved:
        if row.sweep:
            text += "; second model at the feature sweep"
        return "success", text
    if not row.missing:
        text += "; no `risk:` label, so a second model may be needed"
        return "failure", text
    names = {
        "opus": "opus",
        "second model": ", ".join(SECOND_MODELS[:-1]) + " or " + SECOND_MODELS[-1],
    }
    return "failure", f"{text}; needs {' and '.join(names[n] for n in row.missing)}"


def _got_of_needed(row: Row) -> str:
    return f"{len(row.needed) - len(row.missing)}/{len(row.needed)}"


def status_change(row: Row) -> tuple[str, str] | None:
    """The status to post on the head, or ``None`` when it already says this."""
    want = approvals_status(row)
    return None if row.status == want else want


def title_change(row: Row) -> tuple[str, str] | None:
    """The `TITLE_CONTEXT` status to post on the head, or ``None``. A title that was
    never wrong gets no status."""
    if row.title_problem:
        want = ("failure", f"{row.title_problem} (CONTRIBUTING.md)")
    elif row.title_status:
        want = ("success", "The title fits the format")
    else:
        return None
    return None if row.title_status == want else want


def runs_by_pr(runs: list[dict], prs: list[dict]) -> dict[int, list[tuple[str, str]]]:
    """The `WORKING_RUNS` runs queued or running, per pull request: by the run's
    pull request list, else by its head branch, else by its `run-name` ("<workflow>
    #<n>"). A run the dashboard dispatched on `main` has no pull request and head
    branch `main`, so only its name ties it to the pull request (#2131 A1)."""
    by_head = {pr.get("headRefName", ""): pr["number"] for pr in prs}
    out: dict[int, list[tuple[str, str]]] = {}
    for run in runs:
        role = WORKING_RUNS.get(run.get("name", ""))
        if role is None or run.get("status") not in ("queued", "in_progress"):
            continue
        numbers = [p["number"] for p in run.get("pull_requests") or []]
        if not numbers and run.get("head_branch") in by_head:
            numbers = [by_head[run["head_branch"]]]
        if not numbers:
            title = run.get("display_title") or ""
            prefix = f"{run.get('name', '')} #"
            if title.startswith(prefix) and title[len(prefix) :].isdigit():
                numbers = [int(title[len(prefix) :])]
        since = run.get("run_started_at") or run.get("created_at") or ""
        for n in numbers:
            out.setdefault(n, []).append((role, since))
    return out


def summarize_all(
    prs: list[dict], *, runs: list[dict] | None = None, now: str | None = None
) -> list[Row]:
    running = runs_by_pr(runs or [], prs)
    rows = [summarize(pr, now=now, running=running.get(pr["number"], [])) for pr in prs]
    by_head = {r.head: r.number for r in rows}
    for r in rows:
        if r.base and r.base != "main":
            r.stacked_on = f"#{by_head[r.base]}" if r.base in by_head else f"`{r.base}`"
    return rows


_CI = {
    "success": "✅",
    "failure": "❌",
    "error": "❌",
    "pending": "⏳",
    "expected": "⏳",
}


def _approval_cell(row: Row) -> str:
    parts = []
    for model, since in row.approvals.items():
        if since is None:
            parts.append(f"{model} (rebased)")
        elif since:
            parts.append(f"{model} (+{since})")
        else:
            parts.append(model)
    cell = _got_of_needed(row)
    return f"{cell}: {', '.join(parts)}" if parts else cell


def _line(row: Row) -> str:
    title = row.title.replace("|", "\\|")
    if row.draft:
        title = f"_draft_ {title}"
    if row.title_problem:
        title += " ⚠ title format"
    state = []
    if row.conflict:
        state.append("conflict")
    if row.behind:
        state.append("behind")
    rounds = f"{row.rounds}{' +1' if row.review_in_flight else ''}"
    waits = ", ".join(row.waits) or ("merges" if row.maintainer_merges else "")
    cells = [
        f"[#{row.number}]({row.url})",
        title,
        f"`{row.next}`" if row.next else "",
        ", ".join(w.cell() for w in row.working),
        row.tier,
        rounds,
        str(row.open_threads or ""),
        _approval_cell(row),
        _CI.get(row.ci, row.ci) + (" no macOS run" if row.macs_owed else ""),
        ", ".join(state),
        row.stacked_on,
        waits,
    ]
    return "| " + " | ".join(cells) + " |"


_HEADER = (
    "| PR | Title | Next | Now | Tier | Rounds | Open threads | Approvals | CI | Merge "
    "| Stacked on | Maintainer |\n"
    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"
)


def _table(rows: list[Row]) -> str:
    if not rows:
        return "_None._"
    return _HEADER + "\n" + "\n".join(_line(r) for r in rows)


#: The prompt the maintainer pastes into Codex or Antigravity to review the next pull
#: request in `cold_review_queue`; the dashboard shows it under the queue.
PASTE_PROMPT = os.path.join(os.path.dirname(__file__), "cold_review_paste_prompt.md")


def cold_review_queue(rows: list[Row]) -> dict[str, list[Row]]:
    """Model -> the open pull requests carrying its `READY_LABEL`, oldest first: what
    `batch_cold_review.py --next` picks from (it applies the finer checks)."""
    return {
        m: sorted(
            (r for r in rows if not r.draft and m in r.cold_ready),
            key=lambda r: r.number,
        )
        for m in COLD_REVIEWERS
    }


def _queue_section(rows: list[Row]) -> str:
    queue = cold_review_queue(rows)
    lines = "\n".join(
        f"- **{m.capitalize()}** (`{ready_label(m)}`): "
        + (" ".join(f"[#{r.number}]({r.url})" for r in q) or "_none_")
        for m, q in queue.items()
    )
    total = len({r.number for q in queue.values() for r in q})
    try:
        with open(PASTE_PROMPT, encoding="utf-8") as f:
            prompt = f.read().strip()
    except OSError:
        prompt = "(scripts/review/cold_review_paste_prompt.md is missing)"
    return (
        f"## Cold review queue ({total})\n\n{lines}\n\n"
        "<details><summary>Prompt to paste into Codex or Antigravity: one pull request"
        " per new conversation</summary>\n\n"
        f"```text\n{prompt}\n```\n\n</details>\n\n"
    )


def render(rows: list[Row], updated: str) -> str:
    rows = sorted(rows, key=lambda r: (r.draft, -r.number))
    waiting = [r for r in rows if r.waits]
    rest = [r for r in rows if not r.waits]
    stale = [r for r in rows if any(w.stale for w in r.working)]
    stale_section = (
        f"## Stale markers ({len(stale)})\n\n"
        + "\n".join(
            f"- [#{r.number}]({r.url}): "
            + ", ".join(w.cell() for w in r.working if w.stale)
            for r in stale
        )
        + "\n\nThe session that put the marker on did not take it off: check on it,"
        " or take the label off.\n\n"
        if stale
        else ""
    )
    return (
        f"{MARKER}\n"
        f"{UPDATED_PREFIX}{updated} by `.github/workflows/pr-dashboard.yml`; "
        "edits here are overwritten._\n\n"
        f"## Waiting on the maintainer ({len(waiting)})\n\n{_table(waiting)}\n\n"
        f"{stale_section}"
        f"## Everything else ({len(rest)})\n\n{_table(rest)}\n\n"
        f"{_queue_section(rows)}"
        "<sub>Next: the `next:` label this run keeps on the pull request ("
        + "; ".join(f"`{k}`: {v}" for k, v in NEXT_STEPS.items())
        + "). Now: who is on it, from the `working:` labels `pr_activity.py` puts on "
        "and the review loop's and proof pass's runs, with how long ago it started; "
        "⚠ past the role's limit ("
        + ", ".join(f"{k} {v}h" for k, v in WORKING_STALE_HOURS.items())
        + "). "
        "Rounds: review-loop rounds run (+1 = `review` label on). Approvals: got/needed "
        "from the `ok:` labels, then who and (+N) commits since; deep needs Opus plus one of "
        f"{', '.join(SECOND_MODELS)} unless `{WAIVER_LABEL}`, `{SWEEP_LABEL}`, `{SWEPT_LABEL}` "
        f"or `{GATE_LABEL}` (`external_gate.py` found no need for the read). "
        "Maintainer: decision, review (requested from the maintainer), rounds (a second "
        f"model's {COLD_REVIEW_ROUNDS} automatic rounds spent without its approval), "
        "merge (`merge: maintainer`, approved, green), merges (the maintainer's to merge, "
        "not ready yet)."
        "</sub>\n"
    )


def same_content(old: str, new: str) -> bool:
    """Whether two bodies differ only in their update time."""

    def strip(text: str) -> str:
        return "\n".join(
            ln for ln in text.splitlines() if not ln.startswith(UPDATED_PREFIX)
        )

    return strip(old) == strip(new)


# --- GitHub --------------------------------------------------------------------------

QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 20, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        author { __typename }
        id number title url isDraft baseRefName headRefName headRefOid mergeable mergeStateStatus
        lastEditedAt autoMergeRequest { enabledAt } isInMergeQueue
        labels(first: 50) { nodes { name } }
        reviewRequests(first: 20) {
          nodes { requestedReviewer { ... on User { login } } }
        }
        reviewThreads(first: 100) { nodes { isResolved } }
        reviews(last: 100) { nodes { author { login } body submittedAt commit { oid } } }
        comments(last: 100) { nodes { author { login } body createdAt } }
        commits(last: 100) { nodes { commit { oid committedDate } } }
        headCommit: commits(last: 1) {
          nodes {
            commit {
              checkSuites(first: 20) { nodes { createdAt } }
              status {
                context(name: "approvals") { state description }
                title: context(name: "PR title") { state description }
              }
              statusCheckRollup {
                contexts(first: 100) {
                  nodes {
                    __typename
                    ... on CheckRun { name status conclusion startedAt }
                    ... on StatusContext { context state description createdAt }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _gh(*args: str, stdin: str | None = None, token: str | None = None) -> str:
    """Run `gh`; on failure its stderr is printed and kept on the exception. `token`
    replaces ``GH_TOKEN`` for this call."""
    env = {**os.environ, "GH_TOKEN": token} if token else None
    run = subprocess.run(
        ["gh", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if run.returncode:
        sys.stderr.write(run.stderr)
        raise subprocess.CalledProcessError(
            run.returncode, run.args, run.stdout, run.stderr
        )
    return run.stdout


def fetch(repo: str) -> list[dict]:
    owner, name = repo.split("/", 1)
    prs: list[dict] = []
    after: str | None = None
    while True:
        args = [
            "api",
            "graphql",
            "-f",
            f"query={QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        ]
        if after:
            args += ["-f", f"after={after}"]
        page = json.loads(_gh(*args))["data"]["repository"]["pullRequests"]
        prs += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    for pr in prs:
        pr["timelineItems"] = {"nodes": label_events(repo, pr["number"])}
    return prs


#: The REST issue events that say auto-merge or the merge queue acted on the pull
#: request; `label_events` keeps them as ``AutoMergeEvent`` (`auto_merge_owed`).
AUTO_MERGE_EVENTS = (
    "auto_merge_enabled",
    "auto_merge_disabled",
    "added_to_merge_queue",
    "removed_from_merge_queue",
)


def label_events(repo: str, number: int) -> list[dict]:
    """Every label event on the pull request, oldest first, from REST, in the shape the
    rules read (``timelineItems``): ``__typename``, ``createdAt``, ``label.name`` and
    ``actor.login``. Auto-merge and merge-queue events come along as
    ``AutoMergeEvent`` (`AUTO_MERGE_EVENTS`).

    Not from `QUERY`: on 2026-12-16 its ``timelineItems``, read for 20 pull requests a
    page, held none of #2122's 63 label events and 24 of #2098's 41, with
    ``filteredCount`` agreeing, so nothing showed they were missing. A missing event
    reads as a label just put on, so a stale `READY_LABEL` stayed on and
    `batch_cold_review.py`, which reads REST, refused it. Every page is read (a
    ``--paginate`` can stop after the first)."""
    kinds = {"labeled": "LabeledEvent", "unlabeled": "UnlabeledEvent"}
    kinds |= dict.fromkeys(AUTO_MERGE_EVENTS, "AutoMergeEvent")
    nodes: list[dict] = []
    page = 1
    while True:
        events = json.loads(
            _gh(
                "api",
                f"repos/{repo}/issues/{number}/events?per_page={EVENTS_PAGE}&page={page}",
            )
        )
        nodes += [
            {
                "__typename": kinds[ev["event"]],
                "createdAt": ev.get("created_at") or "",
                "label": {"name": (ev.get("label") or {}).get("name", "")},
                "actor": {"login": (ev.get("actor") or {}).get("login", "")},
            }
            for ev in events
            if ev.get("event") in kinds
        ]
        if len(events) < EVENTS_PAGE:
            return nodes
        page += 1


def find_issue(repo: str) -> dict | None:
    for page in range(1, 11):
        issues = json.loads(
            _gh(
                "api",
                f"repos/{repo}/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100&page={page}",
            )
        )
        for issue in issues:
            if MARKER in (issue.get("body") or ""):
                return issue
        if len(issues) < 100:
            return None
    return None


def write(repo: str, body: str) -> str:
    issue = find_issue(repo)
    payload = json.dumps({"title": TITLE, "body": body})
    if issue is None:
        out = json.loads(
            _gh(
                "api",
                "--method",
                "POST",
                f"repos/{repo}/issues",
                "--input",
                "-",
                stdin=payload,
            )
        )
        return f"created {out['html_url']}"
    if same_content(issue.get("body") or "", body):
        return f"unchanged {issue['html_url']}"
    _gh(
        "api",
        "--method",
        "PATCH",
        f"repos/{repo}/issues/{issue['number']}",
        "--input",
        "-",
        stdin=payload,
    )
    return f"updated {issue['html_url']}"


def sync_labels(
    repo: str, number: int, changes: list[tuple[str, str]]
) -> tuple[list[tuple[str, str]], list[str]]:
    """Put on or take off the labels `label_changes` named: ``(applied, errors)``.

    Every failure is reported. A failed removal still counts as applied (the label is
    most likely gone already, and leaving it out of this run's data is the cautious
    side); a failed addition is left out. One pull request's failure does not stop the
    others' rows and statuses."""
    applied, errors = [], []
    for action, label in changes:
        try:
            if action == "add":
                _gh(
                    "api",
                    "--method",
                    "POST",
                    f"repos/{repo}/issues/{number}/labels",
                    "-f",
                    f"labels[]={label}",
                )
            else:
                _gh(
                    "api",
                    "--method",
                    "DELETE",
                    f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}",
                )
        except subprocess.CalledProcessError as exc:
            errors.append(f"#{number}: could not {action} {label}: {exc}")
            if action == "add":
                continue
        applied.append((action, label))
    return applied, errors


def status_posts(rows: list[Row]) -> list[tuple[str, Row, tuple[str, str]]]:
    """The statuses to post: ``(context, row, (state, description))``, at most one of
    each context per head commit, and only where it would change.

    A status belongs to a commit, so pull requests that share a head (two sweep hubs on
    one branch) get one. Posting one per pull request flipped it every run until GitHub
    refused more statuses on that commit (12-06). The most cautious one decides: the
    lowest-numbered pull request that fails, else the lowest-numbered one, so no pull
    request's required check reads another's approval."""
    heads: dict[str, list[Row]] = {}
    for row in sorted(rows, key=lambda r: r.number):
        if row.head_sha:
            heads.setdefault(row.head_sha, []).append(row)
    out = []
    for group in heads.values():
        row = next((r for r in group if approvals_status(r)[0] != "success"), group[0])
        if (change := status_change(row)) is not None:
            out.append((STATUS_CONTEXT, row, change))
        row = next((r for r in group if r.title_problem), group[0])
        if (change := title_change(row)) is not None:
            out.append((TITLE_CONTEXT, row, change))
    return out


def post_statuses(
    repo: str, rows: list[Row], target_url: str
) -> tuple[list[str], list[str]]:
    """Post `status_posts`: ``(done, errors)``. One failure does not stop the others."""
    done, errors = [], []
    for context, row, change in status_posts(rows):
        state, description = change
        payload = {
            "state": state,
            "context": context,
            "description": description[:140],
            "target_url": target_url,
        }
        try:
            _gh(
                "api",
                "--method",
                "POST",
                f"repos/{repo}/statuses/{row.head_sha}",
                "--input",
                "-",
                stdin=json.dumps(payload),
            )
        except subprocess.CalledProcessError as exc:
            if STATUS_CAP in (exc.stderr or ""):
                # Not a failed run: no run can change it. But the required check now
                # disagrees with the dashboard, so say what was wanted, loudly.
                line = (
                    f"{context} #{row.number}: left at the old status; GitHub's status cap "
                    f"refused {state} ({description}); push a new head commit"
                )
                print(f"::warning::{line}", file=sys.stderr)
                done.append(line)
            else:
                errors.append(f"#{row.number}: could not set {context}: {exc}")
            continue
        done.append(f"{context} #{row.number}: {state} ({description})")
    return done, errors


def fetch_runs(repo: str) -> tuple[list[dict], str | None]:
    """The repository's queued and running workflow runs, and an error if reading
    them failed (the rows then show no runs)."""
    runs: list[dict] = []
    try:
        for state in ("in_progress", "queued"):
            out = _gh("api", f"repos/{repo}/actions/runs?status={state}&per_page=100")
            runs += json.loads(out).get("workflow_runs") or []
    except (subprocess.CalledProcessError, ValueError) as exc:
        return runs, f"could not read the workflow runs: {exc}"
    return runs, None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument(
        "--repo", default=os.environ.get("GITHUB_REPOSITORY", "archivey-dev/archivey")
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print the body, change nothing"
    )
    args = ap.parse_args(argv)
    prs = fetch(args.repo)
    labelled, errors = [], []
    for pr in prs:
        if not gate_due(pr):
            continue
        number = pr["number"]
        try:
            decision = external_gate.evaluate(args.repo, number)
        except (subprocess.CalledProcessError, ValueError, KeyError) as exc:
            errors.append(f"#{number}: the external-review gate failed: {exc}")
            continue
        body = external_gate.comment(decision, pr.get("headRefOid") or "")
        changes = [] if decision.needed else [("add", GATE_LABEL)]
        if args.dry_run:
            print(f"would comment on #{number}:\n{body}")
        else:
            try:
                _gh(
                    "api",
                    "--method",
                    "POST",
                    f"repos/{args.repo}/issues/{number}/comments",
                    "-f",
                    f"body={body}",
                )
            except subprocess.CalledProcessError as exc:
                errors.append(f"#{number}: could not post the gate's comment: {exc}")
                continue
            changes, failed = sync_labels(args.repo, number, changes)
            errors += failed
        pr.setdefault("comments", {}).setdefault("nodes", []).append(
            {"author": {"login": "github-actions"}, "body": body}
        )
        apply_label_changes(pr, changes)
        labelled += [f"#{number}: {a} {lb}" for a, lb in changes]
    for pr in prs:
        changes = label_changes(pr)
        if not changes:
            continue
        if not args.dry_run:
            changes, failed = sync_labels(args.repo, pr["number"], changes)
            errors += failed
        apply_label_changes(pr, changes)
        labelled += [f"#{pr['number']}: {a} {lb}" for a, lb in changes]
    runs, failed_runs = fetch_runs(args.repo)
    if failed_runs:
        errors.append(failed_runs)
    rows = summarize_all(prs, runs=runs)
    for pr, row in zip(prs, rows, strict=True):
        changes = next_label_changes(pr, row)
        if not changes:
            continue
        if not args.dry_run:
            changes, failed = sync_labels(args.repo, pr["number"], changes)
            errors += failed
        labelled += [f"#{pr['number']}: {a} {lb}" for a, lb in changes]
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.dry_run:
        owed = [
            r.number
            for p, r in zip(prs, rows, strict=True)
            if review_round_owed(p, r, now)
        ]
        labelled += [f"#{n}: start the owed Opus round" for n in owed]
        labelled += [
            f"#{r.number}: start the owed proof pass"
            for p, r in zip(prs, rows, strict=True)
            if proof_pass_owed(p, r, now)
        ]
    else:
        started, failed = start_owed_rounds(args.repo, prs, rows, now)
        errors += failed
        labelled += [f"#{n}: start the owed Opus round" for n in started]
        started, failed = start_owed_proofs(args.repo, prs, rows, now)
        errors += failed
        labelled += [f"#{n}: start the owed proof pass" for n in started]
    if args.dry_run:
        labelled += [
            f"#{r.number}: held, keep from merging (dequeue, auto-merge off)"
            for p, r in zip(prs, rows, strict=True)
            if release_owed(p, r)
        ]
        labelled += [
            f"#{r.number}: enable auto-merge"
            for p, r in zip(prs, rows, strict=True)
            if auto_merge_owed(p, r, os.environ.get("QUEUE_APP_LOGIN", ""))
        ]
    else:
        token = os.environ.get("QUEUE_TOKEN", "")
        released, failed = release_held(prs, rows, token)
        errors += failed
        labelled += [
            f"#{n}: held, kept from merging (dequeued or auto-merge off)"
            for n in released
        ]
        own = os.environ.get("QUEUE_APP_LOGIN", "")
        queued, failed = enable_owed_auto_merge(prs, rows, token, own)
        errors += failed
        labelled += [f"#{n}: enable auto-merge" for n in queued]
    body = render(rows, datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"))
    if args.dry_run:
        print(body)
        for line in labelled:
            print(f"would {line}")
        for context, row, change in status_posts(rows):
            print(f"would set {context} on #{row.number}: {change}")
        return 0
    result = write(args.repo, body)
    print(result)
    for line in labelled:
        print(f"- label {line}")
    posted, failed = post_statuses(args.repo, rows, result.split(" ", 1)[1])
    errors += failed
    for line in posted:
        print(f"- {line}")
    for line in errors:
        print(f"::error::{line}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
