#!/usr/bin/env python3
"""Decide whether a review round runs, and write the comment that closes it.

A round starts when someone adds the ``review`` label to a pull request, and the round
takes the label off again as it starts, so the label can be added for the next one.
`.github/workflows/review-loop.yml` is the wiring; this is the part worth testing.
Stdlib only. The workflow collects the facts and this makes the decisions; the one
GitHub read here is `fetch_phase_rounds` (``gh api``), which `main` makes in decide
mode unless the input already carries ``phase_rounds``.

Two modes, each reading one JSON object on stdin and writing one on stdout.

**Decide** (the default)::

    {"labels": ["review", ...], "markers": ["<!-- archivey-review-round n=1 ... -->"],
     "head_sha": "abc...", "sender_type": "Bot", "sender_login": "claude[bot]",
     "label_since": "2026-09-23T01:00:00Z",
     "label_events": [{"at": "2026-09-23T01:00:00Z", "actor": "claude[bot]",
                       "app": "claude"}],
     "repository": "archivey-dev/archivey", "tier": "standard"}
    -> {"run": true, "round": 2, "final": false, "person": false, "reason": "...",
        "comment": "", "max_rounds": 5, "opus_pass": false, "opus_model": true}

``tier`` is the pull request's review tier (``python3 scripts/review/review_prep.py tier``),
empty when it could not be worked out. ``opus_pass`` says the round to run is the
Opus pass, the pull request's first Opus look: it drives the ``pass=opus`` marker, the
prompt paragraph and the Cursor request, not the model. ``opus_model`` is what
``--model`` reads: true for every round of a pull request whose tier is in
`OPUS_PASS_TIERS`, the Opus pass and the fix rounds after it.
``markers`` are the first lines of the workflow's own earlier comments on the pull
request (`ROUND_MARKER` and `ATTEMPT_MARKER`). They are the only state: which rounds ran,
what each one's verdict was, and which commits a review already failed on.
``label_events`` are the pull request's ``review`` labeled events, with the slug of
the app each was ``performed_via_github_app`` (empty for none), and ``label_since`` is
the pull request's ``updated_at`` in the webhook, which labelling bumps; see
`is_person`.

**Finish** (``--finish``)::

    {"round": 3, "final": false, "head_sha": "abc...", "live_head_sha": "def...",
     "repository": "...", "opus_pass": false,
     "verdict": {"verdict": "findings", "summary": "...", "question": ""},
     "shape": ["inline finding 123 has no `### K<n> ·` heading"]}
    -> {"verdict": "findings", "stop": false, "counted": true,
        "comment": "...", "reason": "...", "label": "changes-requested",
        "unlabel": ["approved", "approved-with-fixes", "needs-decision"],
        "approval": "remove"}

``verdict`` is the file the reviewing agent wrote, or ``null`` when it wrote none.
``head_sha`` is the commit the round checked out and read; ``live_head_sha`` is the
branch's head when the round closed, and when the two differ the comment says which
commits the review did not see.
The comment says what happened and what the implementer does next, and it carries
the marker that makes the round count. ``label`` is the outcome label the workflow puts
on, taking the ``unlabel`` ones off; see `OUTCOME_LABELS`. ``approval`` says whether
to put `APPROVAL_LABEL` on or take it off.

``shape`` lists what the round's posts missed of the posting shape
(`scripts/review/review_shape.py`); the comment lists it and the marker counts it.
``opus_pass`` says this round was the Opus review, which its marker records.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

#: The label that asks for a round. Adding it is the whole trigger.
REVIEW_LABEL = "review"

#: The label that keeps a pull request out of review for good. The review hub carries
#: it: its base is an orphan branch, so its diff is the whole repository, and one
#: `review` label there would review everything.
NO_REVIEW_LABEL = "no-review"

#: How many rounds an agent can ask for in one review phase before the pull request is
#: a person's.
#:
#: Five (davitf, 2026-09-21): the cap is the backstop that stops two agents going back
#: and forth on one pull request, not the mechanism that ends a review. A round whose
#: verdict does not ask to see the fix already says "no further round" (`VERDICT_STOPS`).
#: A phase starts with the pull request, after a finished proof pass and after each
#: second model's review (`phase_rounds`): each brings findings whose fixes need Opus
#: rounds of their own, and a cap over the whole pull request left those to the
#: maintainer (#2102; davitf, 2026-12-17: "this whole thing about needing to add review
#: manually is an unnecessary complication").
MAX_ROUNDS = 5

#: The round past which nothing runs, whoever asks.
#:
#: A person can buy rounds past `MAX_ROUNDS`, and telling a person from an agent rests
#: on one field GitHub records (`is_person`). This ceiling counts every round on the
#: pull request, whatever the phase, and keeps the bound if that field is ever misread
#: or the phases never end: three phases' worth (the Opus loop, the proof pass's fixes,
#: one second model's) plus `PERSON_SPARE_ROUNDS`, up from eight when the cap counted
#: the whole pull request.
MAX_FORCED_ROUNDS = 3 * MAX_ROUNDS + 3

#: The rounds under the ceiling that only a person's label runs: an agent is refused
#: once the pull request's rounds reach ``MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS``,
#: whatever the phase. The 2026-09-21 ruling set eight as five agent rounds plus
#: "three spare rounds" for a person; per-phase caps alone could spend them all.
PERSON_SPARE_ROUNDS = 3

#: How much older than the webhook's ``updated_at`` this run's labeled event may be.
#: The two are written by the same action and usually agree to the second. The
#: workflow's retry check spells the same number out; a test holds them together.
LABEL_EVENT_SKEW = timedelta(seconds=30)

#: The first line of the proof pass's closing comment (`proof-pass.yml`): a review
#: phase starts after it (`phase_rounds`).
PROOF_MARKER = "<!-- archivey-proof-pass sha="
#: The accounts whose comments are the workflows' own (REST spelling first).
WORKFLOW_AUTHORS = frozenset({"github-actions[bot]", "github-actions"})

#: The first line of a closing comment for a round that ran, and what the count counts.
#:
#: The workflow reads only comments by ``github-actions[bot]``, so a person quoting a
#: marker cannot change the count.
ROUND_MARKER = "<!-- archivey-review-round"

#: The first line of a closing comment for a review that stopped before its verdict.
#: Not a round, but the commit it failed on is remembered (see `decide`).
ATTEMPT_MARKER = "<!-- archivey-review-attempt"

_FIELD = re.compile(r"(\w+)=(\S+)")

#: How many of a round's posts missed the posting shape (`scripts/review/review_shape.py`).
#: On the round marker only when some did; `scripts/review/review_tally.py` counts them.
SHAPE_FIELD = "shape"

#: What a round's verdict says about whether another round is wanted.
#:
#: The reviewer decides this, per `code-review-skill` §4: a plain approval,
#: a conditional approval whose open findings have an obvious fix, and a comment all
#: mean "I do not need to see the result". Only "request changes" asks for another
#: look. In the two weeks to 2026-09-19 every 🔴 in this repository was raised in
#: round 1 or 2, and late rounds found almost only wording, so a round the reviewer
#: did not ask for is the back-and-forth the cap exists to bound.
#:
#: A verdict this does not recognise counts as `findings`: a reviewer whose verdict
#: cannot be read has not said it is finished, and the cap still bounds what that costs.
#:
#: This decides what the closing comment asks for, and nothing more. An agent's label
#: after a round that asked for none still runs: a nit or a maintainer question can
#: grow into a larger change that warrants a full review, and the implementer is
#: trusted to judge that (davitf, 2026-09-23).
VERDICT_STOPS = {
    # Nothing was found at all.
    "clean": True,
    # ✅ Approve, with nothing to fix beyond 💡/📚/🎉 annotations.
    "approved": True,
    # ✅ Approve conditional on the listed fixes: findings were posted, and the
    # reviewer does not need to see them fixed. They are still fixed; what ends
    # is the re-reading.
    "conditional": True,
    # 🔄 Request Changes: the next round is the implementer's to ask for.
    "findings": False,
    # A maintainer decision. Once it is answered and acted on, the implementer asks for
    # the next round; the workflow cannot tell an answered question from an open one.
    "decision": False,
}

#: The tiers whose pull requests Opus reviews: the first round that reaches a verdict on
#: a standard or deep pull request is the Opus pass (a full first look, recorded in its
#: marker), and every round after it, which re-reads the fixes, also runs on Opus. A
#: light pull request is Sonnet's throughout.
#:
#: Fix rounds on Opus too (davitf, 2026-11-11). A Sonnet fix round approved #1348's K1
#: fix, which recorded a failed solid open as decoded; a later Fable read found it
#: (#1393). Fix rounds read small diffs, so Opus costs less there than on a first look.
#:
#: Opus first (davitf, 2026-10-30). For a day Sonnet reviewed first and Opus read the
#: pull request once Sonnet approved. On the ten pull requests that ran that way,
#: Sonnet's first rounds raised 1 blocking and 7 important findings in about two
#: minutes each, and the Opus pass after them 4 blocking and about 30 important,
#: so Sonnet in front only delayed Opus by a round.
OPUS_PASS_TIERS = frozenset({"standard", "deep"})

#: The field the Opus round's marker carries, so later runs know it happened.
OPUS_PASS_FIELD = "pass=opus"

#: What an unreadable or unrecognised verdict is treated as. See `VERDICT_STOPS`.
DEFAULT_VERDICT = "findings"

#: The label a finished round leaves on the pull request, so its standing shows in the
#: pull request list. A round puts its own on and takes the others off.
#:
#: These only report. Nothing here reads them, and nothing may: a status label that
#: steered the rounds is what went wrong with the ``loop:round-N`` labels this workflow
#: replaced, and the round markers stay the only state (davitf asked for the labels,
#: 2026-09-23). A round that did not finish, or did not run, leaves them as they were,
#: and one left on after later pushes goes stale; the marker names the commit reviewed.
OUTCOME_LABELS = {
    "clean": "approved",
    "approved": "approved",
    "conditional": "approved-with-fixes",
    "findings": "changes-requested",
    "decision": "needs-decision",
}


#: The loop's approval, which the required `approvals` commit status reads
#: (`scripts/review/pr_dashboard.py`). Unlike the outcome labels it is state, but not
#: this workflow's: the gate still reads only the markers. A round that approves puts it
#: on and any other finished round takes it off; the implementer also takes it off
#: after a significant change (`address-review-findings` §7). The round marker names
#: the commit approved, which is the commit the reviewer was pinned to even when someone
#: pushed during the round: those commits came after the approval, as fixes pushed
#: after the round do, and the dashboard counts them (+N) without failing the status.
APPROVAL_LABEL = "ok:opus"
APPROVING_VERDICTS = frozenset({"clean", "approved", "conditional"})


def _footer(repository: str) -> str:
    # A relative link does not resolve from an issue comment, so spell the URL out.
    doc = f"https://github.com/{repository}/blob/main/dev-docs/review-loop.md"
    return (
        f"\n\n---\n_Posted by the [review workflow]({doc}). "
        "[Claude Code](https://claude.ai/code) wrote the review; "
        "this comment is bookkeeping._\n"
    )


# --- what the earlier comments say ----------------------------------------------------


@dataclass(frozen=True)
class History:
    #: Rounds that reached a verdict.
    rounds: int
    #: Commits a review stopped on before reaching a verdict.
    failed_shas: frozenset[str]
    #: The Opus round already ran on this pull request.
    opus_pass_done: bool = False
    #: The commit the last counted round read, and its verdict.
    last_sha: str = ""
    last_verdict: str = ""


def read_history(markers: object) -> History:
    """What the workflow's own earlier comments record, from their first lines."""
    rounds = 0
    failed: set[str] = set()
    opus = False
    last_sha = last_verdict = ""
    for line in markers if isinstance(markers, list) else []:
        if not isinstance(line, str):
            continue
        fields = dict(_FIELD.findall(line))
        if line.startswith(ROUND_MARKER + " "):
            rounds += 1
            opus = opus or fields.get("pass") == "opus"
            last_sha, last_verdict = fields.get("sha", ""), fields.get("verdict", "")
        elif line.startswith(ATTEMPT_MARKER + " ") and fields.get("sha"):
            failed.add(fields["sha"])
    return History(rounds, frozenset(failed), opus, last_sha, last_verdict)


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def label_event(event: dict) -> dict | None:
    """The labeled event this run is for, or None when it cannot be found.

    The latest ``review`` event on the pull request is not enough on its own: the
    events API can lag the webhook by a few seconds, and then the latest listed event
    is an earlier label, perhaps a person's click. So only an event by this run's
    sender, no older than the webhook's ``updated_at`` less `LABEL_EVENT_SKEW`, is
    taken. The workflow retries the fetch a few times before giving up.
    """
    since = _when(event.get("label_since"))
    if since is None:
        return None
    earliest = since - LABEL_EVENT_SKEW
    sender = event.get("sender_login")
    found = []
    for item in event.get("label_events") or []:
        if not isinstance(item, dict) or item.get("actor") != sender:
            continue
        at = _when(item.get("at"))
        if at is not None and at >= earliest:
            found.append((at, item))
    return max(found, key=lambda pair: pair[0])[1] if found else None


def is_person(event: dict) -> bool:
    """Did a person add the label, rather than an agent?

    ``sender.type`` alone is not enough. An agent working from a Claude Code project
    thread sometimes lands its label as ``davitf``, type ``User``: #384's events show
    one at 2026-09-21T01:57:37Z, with ``performed_via_github_app: claude``, while the
    same route landed as ``claude[bot]`` on #392 and #399. What separates the two is
    that app field, which is empty only when someone acted without an app, in GitHub's
    own interface. An event that cannot be found (`label_event`) counts as an agent:
    that can only refuse a person, and a second click fixes it.
    """
    found = label_event(event)
    return (
        event.get("sender_type") == "User"
        and found is not None
        and found.get("app") == ""
    )


# --- review phases -----------------------------------------------------------------------


def phase_rounds(comments: list[dict], reviews: list[dict]) -> int:
    """The rounds since the review phase began (`MAX_ROUNDS`): the loop's closing
    comments posted after the latest finished proof pass (its closing comment) and the
    latest second model's review (`pr_dashboard.parse_review` names one of
    `pr_dashboard.SECOND_MODELS`, from an account the dashboard trusts). REST shapes: comments carry
    ``created_at``, reviews ``submitted_at``."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pr_dashboard as dash

    def own(c: dict) -> bool:
        return ((c.get("user") or {}).get("login") or "") in WORKFLOW_AUTHORS

    starts = [
        c.get("created_at") or ""
        for c in comments
        if own(c) and (c.get("body") or "").startswith(PROOF_MARKER)
    ]
    for r in reviews:
        login = (r.get("user") or {}).get("login") or ""
        parsed = dash.parse_review(r.get("body") or "")
        if (
            login in dash.TRUSTED_REVIEWERS
            and parsed
            and parsed[0] in dash.SECOND_MODELS
        ):
            starts.append(r.get("submitted_at") or "")
    since = max(starts, default="")
    return sum(
        1
        for c in comments
        if own(c)
        and (c.get("body") or "").startswith(ROUND_MARKER + " ")
        and (c.get("created_at") or "") > since
    )


#: Seconds each `gh` read of the phase (all its pages; there are two, comments and
#: reviews) may take before the phase counts as unread.
PHASE_READ_TIMEOUT = 120


def fetch_phase_rounds(repo: str, pr: str) -> int | None:
    """`phase_rounds` from GitHub, or ``None`` when it cannot be read (the cap then
    counts every round, the safe side)."""

    def lines(path: str) -> list[dict]:
        out = subprocess.run(
            ["gh", "api", path, "--paginate", "--jq", ".[]"],
            check=True,
            capture_output=True,
            text=True,
            # Before the phase read the gate made no network call; a hung read must
            # not hold the step until the job's timeout.
            timeout=PHASE_READ_TIMEOUT,
        ).stdout
        # One object per "\n": `splitlines` would also cut at U+2028, U+2029 and
        # U+0085, which `gh --jq` leaves raw inside strings.
        return [json.loads(line) for line in out.split("\n") if line.strip()]

    try:
        return phase_rounds(
            lines(f"repos/{repo}/issues/{pr}/comments?per_page=100"),
            lines(f"repos/{repo}/pulls/{pr}/reviews?per_page=100"),
        )
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        ImportError,
    ):
        return None


# --- deciding whether a round runs ----------------------------------------------------


@dataclass(frozen=True)
class Decision:
    run: bool
    round: int
    reason: str
    #: The round about to run is the last one an agent can ask for.
    final: bool = False
    #: A person asked, so the agent-only refusals did not apply.
    person: bool = False
    #: What to post when no round runs and the reason is worth announcing, else empty.
    comment: str = ""
    #: The cap, so the workflow's prompt has one source for it.
    max_rounds: int = MAX_ROUNDS
    #: This round is the Opus pass, the first Opus look (`OPUS_PASS_TIERS`). It drives
    #: the ``pass=opus`` marker, the prompt paragraph and the Cursor request. It does
    #: not choose the model: ``--model`` reads `opus_model`.
    opus_pass: bool = False
    #: This round runs on Opus: every round of a standard or deep pull request, the
    #: Opus pass and the fix rounds after it (`OPUS_PASS_TIERS`).
    opus_model: bool = False


def decide(event: dict) -> Decision:
    """Should adding the label run a round now, and which round is it?"""
    labels = list(event.get("labels") or [])
    history = read_history(event.get("markers"))
    done = history.rounds
    nxt = done + 1
    # The rounds in this review phase (`phase_rounds`); the whole count when unknown.
    in_phase = event.get("phase_rounds")
    phase_nxt = (in_phase if isinstance(in_phase, int) else done) + 1
    person = is_person(event)
    footer = _footer(str(event.get("repository") or ""))
    label = f"`{REVIEW_LABEL}`"

    def refuse(reason: str, comment: str) -> Decision:
        return Decision(False, done, reason, person=person, comment=comment + footer)

    if REVIEW_LABEL not in labels:
        # The label was on the pull request when the event fired and is gone now: a
        # round that started meanwhile took it, or a person changed their mind. Either
        # way nobody is asking any more.
        return Decision(False, done, f"the {REVIEW_LABEL!r} label is no longer set")

    if NO_REVIEW_LABEL in labels:
        return refuse(
            f"{NO_REVIEW_LABEL!r} is set",
            f"**Not reviewed: this pull request carries `{NO_REVIEW_LABEL}`.** "
            "Nothing reviews it while that label is on.",
        )

    if nxt > MAX_FORCED_ROUNDS:
        return refuse(
            "the ceiling is spent",
            f"**Not reviewed: {MAX_FORCED_ROUNDS} rounds have run, which is the most "
            "this workflow runs on one pull request.** Review the rest by hand.",
        )

    if not person:
        if nxt > MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS:
            return refuse(
                "the agents' share of the ceiling is spent, and an agent asked",
                f"**Not reviewed: {done} rounds have run, and the last "
                f"{PERSON_SPARE_ROUNDS} under the ceiling of {MAX_FORCED_ROUNDS} are "
                "kept for a person.** This pull request needs a person now. A person "
                f"adding the {label} label still buys another round.",
            )
        if phase_nxt > MAX_ROUNDS:
            if isinstance(in_phase, int):
                reason = "round cap spent, and an agent asked"
                spent = (
                    f"all {MAX_ROUNDS} rounds an agent can ask for in this review "
                    "phase are spent; a proof pass or a second model's review starts "
                    "a new one"
                )
            else:
                reason = (
                    "round cap spent, and an agent asked; the phase could not be "
                    "read, so every round counted"
                )
                spent = f"all {MAX_ROUNDS} rounds an agent can ask for are spent"
            return refuse(
                reason,
                f"**Not reviewed: {spent}.** This pull request needs a person now. "
                f"A person adding the {label} label still buys another round.",
            )
        head_sha = str(event.get("head_sha") or "")
        if head_sha and head_sha in history.failed_shas:
            return refuse(
                "a review already failed at this commit, and an agent asked",
                "**Not retried: a review already stopped before its verdict at this "
                "commit.** Retrying the same commit usually fails the same way. If it "
                "stopped within seconds, the likely cause is that this branch's copy "
                "of the review workflow differs from `main`'s: merge `main` and add "
                f"the {label} label again. A person adding the label retries as is.",
            )
        if (
            head_sha
            and head_sha == history.last_sha
            and history.last_verdict != "decision"
        ):
            # Nothing new to read. After a decision a round at the same commit is
            # fair: the answer is new, even when it needed no code.
            return refuse(
                "nothing pushed since the last round, and an agent asked",
                f"**Not reviewed: round {done} already read this commit.** Push the "
                f"fixes first, then add the {label} label again. A person adding the "
                "label reviews it again as is.",
            )

    return Decision(
        True,
        nxt,
        "requested by a person" if person else "requested by an agent",
        final=phase_nxt >= MAX_ROUNDS or nxt >= MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS,
        person=person,
        opus_pass=event.get("tier") in OPUS_PASS_TIERS and not history.opus_pass_done,
        opus_model=event.get("tier") in OPUS_PASS_TIERS,
    )


# --- finishing a round -----------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """What the round's own verdict file says, once it has been made safe to act on."""

    verdict: str
    #: The reviewer does not need another round.
    stop: bool
    summary: str
    #: Only a `decision` carries one; anything else is dropped rather than shown.
    question: str
    reason: str


def read_verdict(payload: object) -> Verdict:
    """The reviewer's verdict file, normalised.

    The reviewing agent writes this file, so it is the one input that is prose rather
    than GitHub state. Every answer names what it read, so a spelling nobody expected
    shows up in the run summary instead of quietly becoming another round.
    """
    if not isinstance(payload, dict):
        return Verdict(
            DEFAULT_VERDICT, False, "", "", "the verdict file is not a JSON object"
        )

    raw = payload.get("verdict")
    name = raw.strip().lower() if isinstance(raw, str) else ""
    summary = payload.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    question = payload.get("question")

    if name not in VERDICT_STOPS:
        return Verdict(
            DEFAULT_VERDICT,
            False,
            summary,
            "",
            f"verdict {raw!r} is not one this loop knows; treating it as "
            f"{DEFAULT_VERDICT!r}",
        )

    return Verdict(
        name,
        VERDICT_STOPS[name],
        summary,
        # A question on any other verdict would read as though something waits on the
        # maintainer, on a pull request where nothing does.
        question.strip() if name == "decision" and isinstance(question, str) else "",
        f"verdict {name!r}",
    )


@dataclass(frozen=True)
class Finish:
    verdict: str
    stop: bool
    #: The comment carries `ROUND_MARKER`, so this round counts towards the cap.
    counted: bool
    comment: str
    reason: str
    #: The outcome label to put on (`OUTCOME_LABELS`), or empty to leave them alone.
    label: str = ""
    #: The other outcome labels, to take off when `label` goes on.
    unlabel: tuple[str, ...] = ()
    #: ``add`` or ``remove`` `APPROVAL_LABEL`, or empty to leave it alone.
    approval: str = ""


def finish(event: dict) -> Finish:
    """The comment that closes a round: what the review said and what happens next."""
    rnd = int(event.get("round") or 0)
    final = bool(event.get("final"))
    sha = str(event.get("head_sha") or "")
    footer = _footer(str(event.get("repository") or ""))
    label = f"`{REVIEW_LABEL}`"

    if event.get("verdict") is None:
        # Not a round: the review did not reach a verdict, and one that died early (one
        # on #352 did, 481 ms in) has not spent the reviewer's time. The attempt marker
        # records the commit, so an agent cannot retry it into a loop (`decide`).
        marker = f"{ATTEMPT_MARKER} n={rnd}{f' sha={sha}' if sha else ''} -->"
        return Finish(
            DEFAULT_VERDICT,
            False,
            False,
            f"{marker}\n\n**Round {rnd} did not finish.** The review stopped before it "
            "reached a verdict, so the round was not counted. If it stopped within "
            "seconds, the likely cause is that this branch's copy of the review "
            "workflow differs from `main`'s: merge `main`, then add the "
            f"{label} label again. An agent's retry at this same commit is refused; "
            "a person's is not." + footer,
            "no verdict file",
        )

    v = read_verdict(event.get("verdict"))
    summary = f" {v.summary}" if v.summary else ""
    opus_pass = bool(event.get("opus_pass"))
    live = str(event.get("live_head_sha") or "")
    unseen = (
        f"\n\n**Pushed during the round.** The review read `{sha[:8]}`; the branch is "
        f"now at `{live[:8]}`, and nothing reviewed the commits in between."
        + (
            " The approval still stands, for the commit the review read. If those "
            "commits are more than the review's fixes, take `ok:opus` off and add the "
            f"`{REVIEW_LABEL}` label again (`address-review-findings` §7)."
            if v.verdict in APPROVING_VERDICTS
            else ""
        )
        if sha and live and live != sha
        else ""
    )

    def again(sentence: str) -> str:
        """How another round starts, which the cap and the ceiling can change."""
        if rnd >= MAX_FORCED_ROUNDS:
            return (
                "This was the last round this workflow runs on this pull request, so "
                "review anything further by hand."
            )
        if rnd >= MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS:
            return (
                "No agent can ask for another round on this pull request: the last "
                f"{PERSON_SPARE_ROUNDS} under the ceiling are a person's, so "
                f"only a person adding the {label} label starts another."
            )
        if final:
            return (
                f"All {MAX_ROUNDS} rounds an agent can ask for in this review phase "
                f"are spent. A person adding the {label} label, a proof pass or a "
                "second model's review starts another."
            )
        return sentence

    if v.verdict == "decision":
        body = (
            f"**Round {rnd} stopped for a decision.**{summary}\n\n"
            f"**The question:** {v.question or 'see the review above.'}\n\n"
            "The options, and what each one costs, are in the review above. "
            + again(f"Once it is answered, add the {label} label again to carry on.")
        )
    elif v.verdict == "clean":
        body = (
            f"**Round {rnd} found nothing to fix.**{summary}\n\n"
            "An agent merges it once CI is green"
            + (
                " and a second model (Codex, Antigravity or Cursor) puts its `ok:` "
                "label on"
                if event.get("tier") == "deep"
                else ""
            )
            + ", unless the base branch's `review_prep.py tier` says the maintainer "
            "merges this one or the review lists a maintainer decision "
            "(`address-review-findings` §7)."
        )
    elif v.stop:
        # Not "the review approved it": this covers ✅ Approve and the conditional
        # approval, whose fixes are still outstanding (SKILL.md §4).
        body = (
            f"**Round {rnd}: the review does not need to see the result.**{summary}\n\n"
            "Work through any findings it posted with `address-review-findings`. No "
            "further round is needed. "
            + again(
                "If the fixes grow into a larger change that needs a fresh look, add "
                f"the {label} label again."
            )
        )
    elif rnd >= MAX_FORCED_ROUNDS:
        body = (
            f"**Round {rnd} posted findings, and that was the last round this workflow "
            f"runs on this pull request.**{summary}\n\n"
            "Work through them with `address-review-findings`, and review the result "
            "by hand."
        )
    elif rnd >= MAX_FORCED_ROUNDS - PERSON_SPARE_ROUNDS:
        body = (
            f"**Round {rnd} posted findings, and no agent can ask for another round on "
            f"this pull request.**{summary}\n\n"
            "Work through them with `address-review-findings`. The last "
            f"{PERSON_SPARE_ROUNDS} rounds under the ceiling are a person's: nothing "
            f"reviews the result unless a person adds the {label} label."
        )
    elif final:
        body = (
            f"**Round {rnd} posted findings, and that was the last round an agent can "
            f"ask for in this review phase.**{summary}\n\n"
            "Work through them with `address-review-findings`. Nothing reviews the "
            f"result until a person adds the {label} label, or a proof pass or a "
            "second model's review starts a new phase."
        )
    else:
        body = (
            f"**Round {rnd} posted findings and wants to see the fixes.**{summary}\n\n"
            "Work through them with `address-review-findings`, push, and then add the "
            f"{label} label again for round {rnd + 1}. Up to {MAX_ROUNDS} rounds run "
            "this way in each review phase."
        )

    # `null` (present but empty) is a check the close could not run.
    unchecked = "shape" in event and event["shape"] is None
    shape = [str(miss) for miss in event.get("shape") or []]
    misshapen = (
        "\n\n**Posting shape.** The review's posts miss the shape "
        "`code-review-skill` §3 and §6 ask for, which the fixes and the weekly tally "
        "read by. It is a reviewer defect, to fix in the skill or the prompt, not on "
        "this pull request, and it does not change the verdict:\n\n"
        + "\n".join(f"- {miss}" for miss in shape)
        if shape
        else "\n\n**Posting shape.** Not checked: the pull request's comments "
        "could not be read."
        if unchecked
        else ""
    )
    shape_field = (
        f" {SHAPE_FIELD}=skipped"
        if unchecked
        else f" {SHAPE_FIELD}={len(shape)}"
        if shape
        else ""
    )
    marker = (
        f"{ROUND_MARKER} n={rnd}{f' sha={sha}' if sha else ''} verdict={v.verdict}"
        f"{f' {OPUS_PASS_FIELD}' if opus_pass else ''}"
        f"{shape_field} -->"
    )
    outcome = OUTCOME_LABELS[v.verdict]
    return Finish(
        v.verdict,
        v.stop,
        True,
        f"{marker}\n\n{body}{unseen}{misshapen}{footer}",
        v.reason,
        outcome,
        tuple(sorted(o for o in set(OUTCOME_LABELS.values()) if o != outcome)),
        # A push during the round still gets the approval: it is of the commit the
        # marker names, and the commits after it count as made since (`APPROVAL_LABEL`).
        "add" if v.verdict in APPROVING_VERDICTS else "remove",
    )


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        payload = {"_error": str(exc)}

    if "--finish" in sys.argv[1:]:
        # Never an error exit: the findings are already on the pull request, and the
        # round still has to say so and take its label off.
        if "_error" in payload:
            answer = asdict(
                Finish(DEFAULT_VERDICT, False, False, "", payload["_error"])
            )
        else:
            answer = asdict(finish(payload))
    else:
        event = payload if isinstance(payload, dict) else {}
        repo, pr = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("PR")
        if "phase_rounds" not in event and repo and pr:
            event["phase_rounds"] = fetch_phase_rounds(repo, pr)
        answer = asdict(decide(event))

    json.dump(answer, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
