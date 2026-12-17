"""The review workflow's gate, exercised without GitHub.

`scripts/review/review_loop_gate.py` decides whether adding the `review` label runs a round,
counts the round, and writes the comment that closes it. Everything it needs arrives as
JSON, so the cases that matter — the round cap, a person buying a round past it, a
review that died, a verdict nobody expected — are testable here instead of by labelling
a pull request and watching what happens.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "review_loop_gate.py"
WORKFLOW = ROOT / ".github" / "workflows" / "review-loop.yml"

_spec = importlib.util.spec_from_file_location("review_loop_gate", SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
# `scripts/` is not a package, so the module is loaded by path. It has to be in
# `sys.modules` before it executes: `@dataclass` looks its own module up by name.
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)

REPO = "archivey-dev/archivey"
SHA = "a" * 40
# A head pushed after the round read `SHA`.
LATER = "b" * 40


def rounds(*verdicts: str, sha: str = "b" * 40) -> list[str]:
    """The first lines of closing comments for rounds that ended in these verdicts."""
    return [
        f"{gate.ROUND_MARKER} n={n} sha={sha} verdict={v} -->"
        for n, v in enumerate(verdicts, start=1)
    ]


def decide(**overrides) -> gate.Decision:
    """An agent labelling a pull request that has had no round yet."""
    base = {
        "labels": [gate.REVIEW_LABEL],
        "markers": [],
        "head_sha": SHA,
        "sender_type": "Bot",
        "sender_login": "claude[bot]",
        "label_since": NOW,
        "label_events": [labeled("claude[bot]", "claude")],
        "repository": REPO,
    }
    return gate.decide(base | overrides)


#: When this run's label was added, as the webhook's ``updated_at`` says.
NOW = "2026-09-23T01:40:00Z"


def labeled(actor: str, app: str, at: str = NOW) -> dict:
    """One ``review`` labeled event, as the workflow extracts it."""
    return {"at": at, "actor": actor, "app": app}


#: What a person clicking the label in GitHub's own interface looks like.
PERSON = {
    "sender_type": "User",
    "sender_login": "davitf",
    "label_events": [labeled("davitf", "")],
}


def finish(verdict: object, **overrides) -> gate.Finish:
    base = {
        "round": 2,
        "final": False,
        "head_sha": SHA,
        "repository": REPO,
        "verdict": verdict,
    }
    return gate.finish(base | overrides)


def verdict_file(**overrides) -> dict:
    return {
        "verdict": "findings",
        "summary": "Two nits left.",
        "question": "",
    } | overrides


# --- deciding whether a round runs ----------------------------------------------------


def test_the_label_runs_the_next_round() -> None:
    first = decide()
    assert first.run
    assert first.round == 1
    assert not first.final

    third = decide(markers=rounds("findings", "findings"))
    assert third.run
    assert third.round == 3


def test_a_label_that_has_come_off_again_runs_nothing() -> None:
    """A round that started meanwhile took the label, or a person changed their mind.

    The workflow reads the labels when the run starts, not from the event, so a request
    queued behind a round that already served it is dropped here.
    """
    answer = decide(labels=["documentation"])
    assert not answer.run
    assert not answer.comment


def test_the_last_round_an_agent_can_ask_for_says_so() -> None:
    answer = decide(markers=rounds(*["findings"] * (gate.MAX_ROUNDS - 1)))
    assert answer.run
    assert answer.round == gate.MAX_ROUNDS
    assert answer.final


def test_an_agent_cannot_ask_for_a_round_past_the_cap() -> None:
    """The cap is what stops two agents going back and forth on one pull request."""
    answer = decide(markers=rounds(*["findings"] * gate.MAX_ROUNDS))
    assert not answer.run
    assert answer.round == gate.MAX_ROUNDS
    # The refusal is announced, because nothing else on the pull request would say why
    # the label came off without a review.
    assert "needs a person" in answer.comment
    assert f"`{gate.REVIEW_LABEL}`" in answer.comment
    # It is bookkeeping, so it carries no marker and does not count as anything.
    assert "archivey-review-" not in answer.comment


@pytest.mark.parametrize(
    "who",
    [
        {"sender_type": "Bot", "label_events": [labeled("claude[bot]", "")]},
        # An agent acting through the maintainer's account: #384 recorded exactly this.
        {
            "sender_login": "davitf",
            "sender_type": "User",
            "label_events": [labeled("davitf", "claude")],
        },
        # The event could not be found, so nobody can say it was a person.
        {"sender_login": "davitf", "sender_type": "User", "label_events": []},
        {"sender_login": "davitf", "sender_type": "User", "label_events": None},
        {
            "sender_login": "davitf",
            "sender_type": None,
            "label_events": [labeled("davitf", "")],
        },
        # The events API had not listed this run's event yet, and the latest one it
        # did list was the maintainer's own click, a while ago.
        {
            "sender_login": "davitf",
            "sender_type": "User",
            "label_events": [labeled("davitf", "", at="2026-09-23T01:20:00Z")],
        },
        # Someone else's click is not this run's event.
        {
            "sender_login": "davitf",
            "sender_type": "User",
            "label_events": [labeled("someone", "")],
        },
        {
            "sender_login": "davitf",
            "sender_type": "User",
            "label_since": "",
            "label_events": [labeled("davitf", "")],
        },
    ],
    ids=[
        "bot",
        "user-via-app",
        "user-no-event",
        "user-events-none",
        "no-sender",
        "stale-person-event",
        "other-actor",
        "no-since",
    ],
)
def test_only_a_person_buys_a_round_past_the_cap(who: dict) -> None:
    past_cap = rounds(*["findings"] * (gate.MAX_ROUNDS + 1))
    refused = decide(markers=past_cap, **who)
    assert not refused.run
    assert not refused.person

    person = decide(markers=past_cap, **PERSON)
    assert person.run
    assert person.person
    assert person.final
    assert person.round == gate.MAX_ROUNDS + 2


def test_the_latest_matching_event_decides_and_skew_is_allowed() -> None:
    """A click a few seconds before ``updated_at`` still counts; the newest one wins."""
    slightly_early = "2026-09-23T01:39:45Z"
    events = [labeled("davitf", "", at=slightly_early)]
    assert decide(**(PERSON | {"label_events": events})).person
    events.append(labeled("davitf", "claude", at="2026-09-23T01:40:02Z"))
    assert not decide(**(PERSON | {"label_events": events})).person


def test_the_workflow_retries_with_the_gates_skew() -> None:
    step = (ROOT / ".github/workflows/review-loop.yml").read_text(encoding="utf-8")
    seconds = int(gate.LABEL_EVENT_SKEW.total_seconds())
    assert f"($since | fromdateiso8601) - {seconds})" in step


def test_nothing_runs_past_the_ceiling_whoever_asks() -> None:
    """A misread person check must not remove the bound altogether."""
    answer = decide(markers=rounds(*["findings"] * gate.MAX_FORCED_ROUNDS), **PERSON)
    assert not answer.run
    assert "most this workflow runs" in answer.comment


@pytest.mark.parametrize(
    "verdict", ["clean", "approved", "findings", "decision", "not-a-verdict"]
)
def test_an_agent_can_ask_for_another_round_whatever_the_verdict(verdict: str) -> None:
    """The verdict advises; the implementer judges when a change has grown enough to need
    another look (davitf, 2026-09-23). Only the cap bounds an agent's rounds."""
    assert decide(markers=rounds("findings", verdict)).run


def test_an_agent_cannot_retry_a_commit_a_review_already_failed_on() -> None:
    """A failure that repeats every time would otherwise loop without end.

    `claude-code-action` skips when the branch's copy of the workflow differs from
    `main`'s, so retrying the same commit fails the same way, and each closing comment
    asks for another retry.
    """
    failed = [f"{gate.ATTEMPT_MARKER} n=1 sha={SHA} -->"]
    refused = decide(markers=failed)
    assert not refused.run
    assert "merge `main`" in refused.comment

    # A new commit, or a person, retries.
    assert decide(markers=failed, head_sha="c" * 40).run
    assert decide(markers=failed, **PERSON).run
    # A failed attempt is not a round.
    assert decide(markers=failed, head_sha="c" * 40).round == 1


def test_no_review_keeps_a_pull_request_out_whoever_asks() -> None:
    """The review hub's diff is the whole repository; one label must not review it."""
    labels = [gate.REVIEW_LABEL, gate.NO_REVIEW_LABEL]
    for who in [{}, PERSON]:
        answer = decide(labels=labels, **who)
        assert not answer.run
        assert f"`{gate.NO_REVIEW_LABEL}`" in answer.comment


@pytest.mark.parametrize("value", [None, "", "three", 4, [1, None, "<!-- other -->"]])
def test_markers_that_cannot_be_read_count_for_nothing(value: object) -> None:
    assert decide(markers=value).round == 1


# --- the verdict a round ends with ---------------------------------------------------


def test_a_review_that_does_not_ask_to_see_the_fix_ends_the_rounds() -> None:
    assert gate.read_verdict(verdict_file(verdict="clean")).stop
    assert gate.read_verdict(verdict_file(verdict="approved")).stop
    assert gate.read_verdict(verdict_file(verdict="conditional")).stop
    assert not gate.read_verdict(verdict_file(verdict="findings")).stop
    assert not gate.read_verdict(verdict_file(verdict="decision")).stop


def test_a_verdict_nobody_expected_still_gets_an_answer() -> None:
    """The verdict is prose an agent wrote, so nothing may fall through silently."""
    for payload in ["approve", "APPROVED?", "", None, 3]:
        answer = gate.read_verdict({"verdict": payload})
        assert answer.verdict == gate.DEFAULT_VERDICT, payload
        assert not answer.stop, payload
        assert "not one this loop knows" in answer.reason, payload

    for payload in [[], "unreadable", None]:
        answer = gate.read_verdict(payload)
        assert answer.verdict == gate.DEFAULT_VERDICT
        assert "not a JSON object" in answer.reason

    # Spelling and spacing are the reviewer's, not a contract.
    assert gate.read_verdict({"verdict": "  Approved\n"}).verdict == "approved"


def test_a_question_belongs_to_a_decision_and_to_nothing_else() -> None:
    assert gate.read_verdict(verdict_file(verdict="decision", question="Q?")).question
    for name in ["clean", "approved", "conditional", "findings"]:
        assert not gate.read_verdict(verdict_file(verdict=name, question="Q?")).question


# --- the comment that closes a round ---------------------------------------------------


def test_a_review_that_did_not_finish_is_not_counted() -> None:
    """No verdict file means the review died, and a round that died is free to retry."""
    answer = finish(None)
    assert not answer.counted
    assert gate.ROUND_MARKER not in answer.comment
    assert "did not finish" in answer.comment
    # It records the commit, which is what stops an agent retrying it forever.
    first_line = answer.comment.splitlines()[0]
    assert first_line == f"{gate.ATTEMPT_MARKER} n=2 sha={SHA} -->"
    assert gate.read_history([first_line]).failed_shas == {SHA}
    assert f"`{gate.REVIEW_LABEL}`" in answer.comment
    # The outcome label stays whatever the last finished round left.
    assert (answer.label, answer.unlabel) == ("", ())
    assert answer.approval == ""


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("clean", "approved"),
        ("approved", "approved"),
        ("conditional", "approved-with-fixes"),
        ("findings", "changes-requested"),
        ("decision", "needs-decision"),
    ],
)
def test_every_verdict_leaves_one_outcome_label(name: str, label: str) -> None:
    answer = finish(verdict_file(verdict=name, question="Q?"))
    assert answer.label == label
    assert set(answer.unlabel) == set(gate.OUTCOME_LABELS.values()) - {label}


@pytest.mark.parametrize(
    ("name", "approval"),
    [
        ("clean", "add"),
        ("approved", "add"),
        ("conditional", "add"),
        ("findings", "remove"),
        ("decision", "remove"),
    ],
)
def test_a_round_puts_the_approval_label_on_or_takes_it_off(
    name: str, approval: str
) -> None:
    """`ok:opus` is the loop's approval for the `approvals` status
    (`scripts/review/pr_dashboard.py`); a round that does not approve withdraws it."""
    answer = finish(verdict_file(verdict=name, question="Q?"))
    assert answer.approval == approval
    assert gate.APPROVAL_LABEL == "ok:opus"


@pytest.mark.parametrize("name", ["clean", "approved", "conditional"])
def test_a_push_during_an_approving_round_still_puts_the_approval_on(name: str) -> None:
    """The reviewer read the pinned commit the marker names, so the approval is of that
    commit; a push during the round is a commit made since it, like a fix pushed after
    the round closed, which the dashboard counts (+N) and the `approvals` status does
    not fail on. The implementer usually pushes a conditional approval's fixes as soon
    as the findings post, before the round's close: withholding the label there left
    #2004 and #1975 (round 3) without `ok:opus`."""
    answer = finish(verdict_file(verdict=name), live_head_sha=LATER)
    assert "Pushed during the round" in answer.comment
    assert answer.approval == "add"
    # The label stays, so the comment says when to take it off (review K1).
    assert "take `ok:opus` off" in answer.comment
    assert "`address-review-findings` §7" in answer.comment
    assert finish(verdict_file(verdict=name), live_head_sha=SHA).approval == "add"


def test_every_verdict_has_an_outcome_label() -> None:
    assert gate.OUTCOME_LABELS.keys() == gate.VERDICT_STOPS.keys()
    assert gate.OUTCOME_LABELS[gate.DEFAULT_VERDICT] == "changes-requested"


@pytest.mark.parametrize("present", sorted(set(gate.OUTCOME_LABELS.values())))
def test_the_gate_never_reads_an_outcome_label(present: str) -> None:
    """The labels only report; the round markers stay the only state."""
    for history in [[], rounds("findings"), rounds(*["findings"] * gate.MAX_ROUNDS)]:
        for who in [{}, PERSON]:
            bare = decide(markers=history, **who)
            labelled = decide(
                markers=history, labels=[gate.REVIEW_LABEL, present], **who
            )
            assert bare == labelled


@pytest.mark.parametrize(
    "name", ["clean", "approved", "conditional", "findings", "decision"]
)
def test_every_finished_round_counts_and_records_what_it_read(name: str) -> None:
    answer = finish(verdict_file(verdict=name, question="Fix here or file it?"))
    assert answer.counted
    assert answer.verdict == name
    # The marker is the first line, because the workflow counts `startswith`.
    first_line = answer.comment.splitlines()[0]
    assert first_line == f"{gate.ROUND_MARKER} n=2 sha={SHA} verdict={name} -->"
    # What the gate reads back is what this wrote.
    history = gate.read_history([first_line])
    assert history.rounds == 1
    assert "Two nits left." in answer.comment
    assert (
        "https://github.com/archivey-dev/archivey/blob/main/dev-docs/review-loop.md"
        in (answer.comment)
    )


def test_a_push_during_the_round_is_named_in_the_closing_comment() -> None:
    later = "f" * 40
    answer = finish(verdict_file(verdict="findings"), live_head_sha=later)
    # The marker keeps the commit that was read: the fix-diff base and the retry guard
    # key on it.
    assert f"sha={SHA}" in answer.comment.splitlines()[0]
    assert f"`{SHA[:8]}`" in answer.comment
    assert f"`{later[:8]}`" in answer.comment
    # A round that does not approve takes the label off anyway: nothing to say.
    assert "take `ok:opus` off" not in answer.comment
    unmoved = finish(verdict_file(verdict="findings"), live_head_sha=SHA)
    assert "Pushed during the round" not in unmoved.comment
    assert "Pushed during the round" not in finish(verdict_file()).comment


def test_a_garbled_verdict_file_still_counts() -> None:
    """The findings were posted; only the verdict could not be read."""
    answer = finish("unreadable")
    assert answer.counted
    assert answer.verdict == gate.DEFAULT_VERDICT
    assert "round 3" in answer.comment


def test_findings_ask_for_the_label_back_for_the_next_round() -> None:
    answer = finish(verdict_file(verdict="findings"))
    assert not answer.stop
    assert "add the `review` label again for round 3" in answer.comment


def test_the_last_round_does_not_ask_an_agent_for_another() -> None:
    """A comment that asks for a round the cap will refuse wakes a runner to say no."""
    answer = finish(verdict_file(verdict="findings"), round=5, final=True)
    assert "again for round" not in answer.comment
    assert "until a person adds" in answer.comment


@pytest.mark.parametrize("name", ["findings", "approved", "decision"])
def test_the_ceiling_round_does_not_offer_another(name: str) -> None:
    """At the ceiling nothing runs again, so no comment may say a label would."""
    answer = finish(
        verdict_file(verdict=name, question="Q?"),
        round=gate.MAX_FORCED_ROUNDS,
        final=True,
    )
    assert "last round this workflow runs" in answer.comment
    assert "label again" not in answer.comment
    assert "a person adds" not in answer.comment
    assert "person adding" not in answer.comment


@pytest.mark.parametrize("name", ["approved", "decision"])
def test_past_the_cap_only_a_person_starts_another(name: str) -> None:
    answer = finish(
        verdict_file(verdict=name, question="Q?"), round=gate.MAX_ROUNDS, final=True
    )
    assert "in this review phase are spent" in answer.comment
    assert "A person adding the `review` label, a proof pass" in answer.comment
    assert "label again" not in answer.comment


def test_a_round_that_does_not_need_another_look_says_so() -> None:
    approved = finish(verdict_file(verdict="approved"))
    assert approved.stop
    assert "No further round is needed" in approved.comment
    assert "again for round" not in approved.comment
    assert "grow into a larger change" in approved.comment

    clean = finish(verdict_file(verdict="clean"))
    assert "An agent merges it once CI is green" in clean.comment
    assert "the maintainer merges this one" in clean.comment


def test_a_decision_carries_its_question() -> None:
    answer = finish(verdict_file(verdict="decision", question="Fix here or file it?"))
    assert "**The question:** Fix here or file it?" in answer.comment
    assert "Once it is answered, add the `review` label again" in answer.comment


def test_posting_shape_misses_are_listed_and_counted() -> None:
    """A miss is reported, and counted on the marker, but never changes the verdict."""
    misses = ["the review body has a table", "inline finding 9 has no heading"]
    shaped = finish(verdict_file(verdict="conditional"), shape=misses)
    plain = finish(verdict_file(verdict="conditional"))
    first = shaped.comment.splitlines()[0]
    assert " shape=2 " in first
    assert "shape=" not in plain.comment.splitlines()[0]
    assert "**Posting shape.**" in shaped.comment
    assert "a reviewer defect" in shaped.comment
    assert all(f"- {miss}" in shaped.comment for miss in misses)
    assert (shaped.verdict, shaped.stop, shaped.label) == (
        plain.verdict,
        plain.stop,
        plain.label,
    )
    # The count on the marker leaves the history `decide` reads unchanged.
    history = gate.read_history([first])
    assert history == gate.read_history([plain.comment.splitlines()[0]])


# --- the Opus round -------------------------------------------------------------------


def opus_pass_marker(n: int) -> str:
    return f"{gate.ROUND_MARKER} n={n} sha={SHA} verdict=findings {gate.OPUS_PASS_FIELD} -->"


@pytest.mark.parametrize("tier", sorted(gate.OPUS_PASS_TIERS))
def test_a_standard_or_deep_pull_request_opens_with_the_opus_round(tier: str) -> None:
    assert decide(tier=tier).opus_pass
    # Until one reaches a verdict: a round that died is not counted, so Opus again.
    assert decide(
        tier=tier, markers=[f"{gate.ATTEMPT_MARKER} n=1 sha={LATER} -->"]
    ).opus_pass


@pytest.mark.parametrize("tier", ["light", "", None, "unexpected"])
def test_a_light_or_untiered_pull_request_is_sonnet_s_throughout(
    tier: str | None,
) -> None:
    assert not decide(tier=tier).opus_pass
    assert not decide(tier=tier).opus_model
    assert not decide(tier=tier, markers=rounds("conditional")).opus_model


@pytest.mark.parametrize("tier", sorted(gate.OPUS_PASS_TIERS))
def test_rounds_after_the_opus_round_re_read_with_opus(tier: str) -> None:
    done = [opus_pass_marker(1)]
    assert gate.read_history(done).opus_pass_done
    # A fix round on a new commit: not the Opus pass again, but still Opus's model
    # (davitf, 2026-11-11).
    fix_round = decide(tier=tier, markers=done, head_sha=LATER)
    assert fix_round.run
    assert not fix_round.opus_pass
    assert fix_round.opus_model
    assert decide(tier=tier).opus_model
    # Rounds that ran before it, under the old order or a lower tier, do not count.
    earlier = rounds("conditional")
    assert not gate.read_history(earlier).opus_pass_done
    assert decide(tier=tier, markers=earlier).opus_pass


def test_the_opus_round_marks_itself_and_ends_like_any_round() -> None:
    answer = finish(verdict_file(verdict="conditional"), opus_pass=True)
    first = answer.comment.splitlines()[0]
    assert first.endswith(f"verdict=conditional {gate.OPUS_PASS_FIELD} -->")
    assert answer.counted and answer.stop
    assert answer.label == "approved-with-fixes"
    assert "No further round is needed" in answer.comment
    history = gate.read_history([first])
    assert history.rounds == 1 and history.opus_pass_done
    ordinary = finish(verdict_file(verdict="conditional"))
    assert gate.OPUS_PASS_FIELD not in ordinary.comment.splitlines()[0]


# --- an agent's label with nothing new to read -----------------------------------------


def test_an_agent_cannot_rerun_the_commit_the_last_round_read() -> None:
    same = rounds("findings", sha=SHA)
    refused = decide(markers=same)
    assert not refused.run
    assert "round 1 already read this commit" in refused.comment
    # A push, a person, or an answered decision each make a round worth running.
    assert decide(markers=rounds("findings", sha=LATER)).run
    assert decide(markers=same, **PERSON).run
    assert decide(markers=rounds("decision", sha=SHA)).run
    # Only the last round counts: an earlier one at this commit is history.
    later = f"{gate.ROUND_MARKER} n=2 sha={LATER} verdict=findings -->"
    assert decide(markers=[*same, later]).run


# --- the command line the workflow calls ----------------------------------------------


def _run(stdin: str, *args: str) -> dict:
    result = subprocess.run(  # fixed argv
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_decide_mode_writes_the_keys_the_workflow_reads() -> None:
    payload = _run(json.dumps({"labels": ["review"], "markers": []}))
    for key in [
        "run",
        "round",
        "final",
        "person",
        "max_rounds",
        "comment",
        "opus_pass",
        "opus_model",
    ]:
        assert key in payload, key
    assert payload["run"] is True


def test_finish_mode_writes_the_keys_the_workflow_reads() -> None:
    payload = _run(json.dumps({"round": 1, "verdict": verdict_file()}), "--finish")
    assert payload.keys() == {
        "verdict",
        "stop",
        "counted",
        "comment",
        "reason",
        "label",
        "unlabel",
        "approval",
    }


def test_neither_mode_fails_on_input_it_cannot_parse() -> None:
    """By the time `--finish` runs, the findings are on the pull request already."""
    assert _run("{not json", "--finish")["comment"] == ""
    assert _run("{not json")["run"] is False


# --- what the workflow has to keep in step with the gate ------------------------------


def test_the_workflow_counts_the_marker_the_gate_writes() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    prefix = "<!-- archivey-review-"
    assert gate.ROUND_MARKER.startswith(prefix)
    assert gate.ATTEMPT_MARKER.startswith(prefix)
    assert f'startswith("{prefix}")' in text
    # Only the workflow's own comments count, so quoting the marker changes nothing.
    assert 'select(.user.login == "github-actions[bot]")' in text


def test_the_workflow_listens_for_the_gate_s_label() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert f"github.event.label.name == '{gate.REVIEW_LABEL}'" in text
    assert f"/labels/{gate.REVIEW_LABEL}" in text


def test_the_label_comes_off_before_the_review_runs() -> None:
    """A request made during a round must queue a new round, not be deleted by this one.

    Adding a label that is already present raises no event, so the label has to be off
    for the next request to exist at all — and taking it off at the end would delete a
    request made while the review ran.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.index("- name: Take the label off") < text.index(
        "- name: Claude review"
    )
    step = text[text.index("- name: Take the label off") :]
    assert step.splitlines()[1].strip() == "if: always()"


#: `run: |` blocks in the workflow are indented ten spaces.
_BLOCK_INDENT = " " * 10


#: The shell both close steps run; the workflow's steps only call it.
CLOSE_SCRIPT = ROOT / "scripts" / "review" / "review_loop_close.sh"


def _close_step(name: str = "Close the round") -> str:
    if name == "Close the round":
        return CLOSE_SCRIPT.read_text(encoding="utf-8")
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if f"- name: {name}" in line)
    body = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    out = []
    for line in lines[body + 1 :]:
        if line.strip() and not line.startswith(_BLOCK_INDENT):
            break
        out.append(line[len(_BLOCK_INDENT) :])
    return "\n".join(out)


# The step runs only on `ubuntu-latest`. Under Git Bash on Windows the substituted
# paths are backslashed and unquoted in the step, so bash would read a different path
# than the one the test wrote — a failure of the harness, not of the step.
@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest")
@pytest.mark.parametrize(
    ("verdict_text", "counted", "label"),
    [
        (None, False, ""),
        (json.dumps(verdict_file(verdict="conditional")), True, "approved-with-fixes"),
        ("this is not json", True, "changes-requested"),
        ("[1, 2]", True, "changes-requested"),
    ],
    ids=["missing", "conditional", "garbled", "not-an-object"],
)
@pytest.mark.parametrize("listing_fails", [False, True], ids=["listed", "unlisted"])
@pytest.mark.parametrize("live", [LATER, SHA], ids=["pushed", "unmoved"])
def test_the_close_step_runs_as_written(
    tmp_path: Path,
    verdict_text: str | None,
    counted: bool,
    label: str,
    listing_fails: bool,
    live: str,
) -> None:
    """Run the step's own shell, with `gh` stubbed, against each shape of verdict file."""
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if bash is None or jq is None:  # pragma: no cover - minimal runners
        pytest.skip("needs bash and jq")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    # The label listing answers with `labels.txt`, the live head with a commit the
    # round did not read; every call is logged.
    stub.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
        f'case "$*" in *"labels[].name"*) cat {tmp_path}/labels.txt'
        f"{' && exit 1' if listing_fails else ''} ;;\n"
        f"  *headRefOid*) echo {live} ;; esac\n",
        encoding="utf-8",
    )
    # Every outcome label but the first other is on, so the step must skip that one.
    others = sorted(set(gate.OUTCOME_LABELS.values()) - {label})
    present = [label, *others[1:]]
    (tmp_path / "labels.txt").write_text("\n".join(["review", *present]) + "\n")
    stub.chmod(0o755)

    work = tmp_path / "work"
    work.mkdir()
    if verdict_text is not None:
        (work / "loop-verdict.json").write_text(verdict_text, encoding="utf-8")

    script = _close_step().replace("/tmp/", f"{work}/")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ROUND": "2",
        "FINAL": "false",
        "HEAD_SHA": SHA,
        "PR": "7",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
        "TIER": "light",
    }
    subprocess.run([bash, "-c", script], cwd=ROOT, env=env, check=True)

    result = json.loads((work / "finish.json").read_text(encoding="utf-8"))
    assert result["counted"] is counted
    calls = (tmp_path / "gh.log").read_text(encoding="utf-8")
    assert "pr comment 7" in calls
    posted = (work / "comment.md").read_text(encoding="utf-8")
    assert posted.startswith(gate.ROUND_MARKER) is counted
    # The live head reaches the gate under the name it reads; a round that never
    # finished reviewed nothing, so it has no push to name.
    assert (f"now at `{LATER[:8]}`" in posted) is (counted and live == LATER)

    # One outcome label on, the other three off; none touched when nothing counted.
    added = [line for line in calls.splitlines() if "--method POST" in line]
    removed = [line for line in calls.splitlines() if "--method DELETE" in line]
    if label:
        # An approving round puts the approval label on, also when the branch moved
        # during the round: the approval is of the commit the marker names.
        approves = label.startswith("approved")
        assert result["approval"] == ("add" if approves else "remove")
        assert added == [
            (
                f"api --method POST repos/{REPO}/issues/7/labels "
                f"-f labels[]={label} --silent"
            ),
            *(
                [
                    (
                        f"api --method POST repos/{REPO}/issues/7/labels "
                        f"-f labels[]={gate.APPROVAL_LABEL} --silent"
                    )
                ]
                if approves
                else []
            ),
        ]
        deleted = sorted(line.split("/labels/")[1].split()[0] for line in removed)
        # A failed listing tries every other outcome label rather than none. A round
        # that does not approve also takes the approval label off.
        expected = others if listing_fails else others[1:]
        if not approves:
            expected = sorted([*expected, gate.APPROVAL_LABEL])
        assert deleted == expected
    else:
        assert added == removed == []


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest")
@pytest.mark.parametrize("comment", ["", "Not a round: the label is not on."])
def test_a_refused_round_posts_only_a_comment_it_has(
    tmp_path: Path, comment: str
) -> None:
    """An empty gate comment posts nothing: `gh` refuses a blank body and fails the job."""
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if bash is None or jq is None:  # pragma: no cover - minimal runners
        pytest.skip("needs bash and jq")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n', encoding="utf-8")
    stub.chmod(0o755)
    (tmp_path / "gate.json").write_text(json.dumps({"run": False, "comment": comment}))

    script = _close_step("Say why no round runs").replace("/tmp/", f"{tmp_path}/")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PR": "7",
        "GITHUB_REPOSITORY": REPO,
    }
    subprocess.run([bash, "-c", script], cwd=ROOT, env=env, check=True)
    log = tmp_path / "gh.log"
    assert log.exists() is bool(comment)


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest")
@pytest.mark.parametrize(
    ("pass_", "verdict"),
    [("", "clean"), ("opus", "clean"), ("opus", None)],
    ids=["sonnet", "opus", "opus-died"],
)
def test_the_close_script_marks_the_opus_round(
    tmp_path: Path, pass_: str, verdict: str | None
) -> None:
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if bash is None or jq is None:  # pragma: no cover - minimal runners
        pytest.skip("needs bash and jq")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n', encoding="utf-8")
    stub.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    if verdict is not None:
        (work / "loop-verdict.json").write_text(
            json.dumps(verdict_file(verdict=verdict)), encoding="utf-8"
        )

    script = _close_step().replace("/tmp/", f"{work}/")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ROUND": "1",
        "FINAL": "false",
        "HEAD_SHA": SHA,
        "PR": "7",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "PASS": pass_,
    }
    subprocess.run([bash, "-c", script], cwd=ROOT, env=env, check=True)
    first = (work / "comment.md").read_text(encoding="utf-8").splitlines()[0]
    assert " n=1 " in first, first
    if verdict is None:
        assert first.startswith(gate.ATTEMPT_MARKER)
    else:
        assert ("pass=opus" in first) is bool(pass_)
    # The close consumes the verdict file, so no later step can close a round with it.
    assert not (work / "loop-verdict.json").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest")
def test_the_close_script_checks_the_posting_shape(tmp_path: Path) -> None:
    """The close fetches the round's posts and hands what they miss to the gate."""
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if bash is None or jq is None:  # pragma: no cover - minimal runners
        pytest.skip("needs bash and jq")
    review = {
        "id": 1,
        "user": {"login": "claude[bot]"},
        "submitted_at": "2026-10-30T11:00:00Z",
        # Headed and attributed, but with no Measured list and no footer.
        "body": "## Round 2 · ✅ Approve\n\n**Claude Code** · `code-review-skill`\n",
    }
    pages = tmp_path / "reviews.json"
    pages.write_text(json.dumps([[review]]), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
        f'case "$*" in *"pulls/7/reviews"*) cat {pages} ;;\n'
        '  *"--slurp"*) echo "[[]]" ;; esac\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    (work / "loop-verdict.json").write_text(
        json.dumps(verdict_file(verdict="approved")), encoding="utf-8"
    )
    script = _close_step().replace("/tmp/", f"{work}/")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ROUND": "2",
        "FINAL": "false",
        "HEAD_SHA": SHA,
        "PR": "7",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
        "TIER": "light",
    }
    subprocess.run([bash, "-c", script], cwd=ROOT, env=env, check=True)
    posted = (work / "comment.md").read_text(encoding="utf-8")
    assert " shape=2 " in posted.splitlines()[0]
    assert "- the review body has no collapsed `Measured this round` list" in posted
    assert "- the review body does not end with the attribution footer" in posted


@pytest.mark.skipif(sys.platform == "win32", reason="the step runs on ubuntu-latest")
def test_a_failed_fetch_is_no_posting_shape_miss(tmp_path: Path) -> None:
    """Empty lists from a failed call would read as a round that posted nothing, so
    the check is skipped, and the skip is named rather than read as a pass."""
    bash, jq = shutil.which("bash"), shutil.which("jq")
    if bash is None or jq is None:  # pragma: no cover - minimal runners
        pytest.skip("needs bash and jq")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "gh"
    stub.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
        # A failure after some output: a later page, say, or an error body.
        'case "$*" in *"pulls/7/reviews"*) echo "[[]]"; exit 1 ;;\n'
        '  *"--slurp"*) echo "[[]]" ;; esac\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    (work / "loop-verdict.json").write_text(
        json.dumps(verdict_file(verdict="approved")), encoding="utf-8"
    )
    script = _close_step().replace("/tmp/", f"{work}/")
    env = os.environ | {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ROUND": "2",
        "FINAL": "false",
        "HEAD_SHA": SHA,
        "PR": "7",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
        "TIER": "light",
    }
    subprocess.run([bash, "-c", script], cwd=ROOT, env=env, check=True)
    posted = (work / "comment.md").read_text(encoding="utf-8")
    assert " shape=skipped " in posted.splitlines()[0]
    assert "**Posting shape.** Not checked" in posted
    assert "- " not in posted.split("**Posting shape.**", 1)[1]
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "Posting shape: not checked" in summary


def _step(name: str) -> str:
    """One step of the workflow, from its `- name:` line to the next step's."""
    text = WORKFLOW.read_text(encoding="utf-8")
    step = text[text.index(f"- name: {name}") :]
    nxt = step.find("\n      - name:", 1)
    return step if nxt == -1 else step[:nxt]


def test_the_round_reads_the_head_when_it_starts_not_when_it_was_labelled() -> None:
    """A round queued behind another (the concurrency group) starts minutes after its
    label, and the event still carries the head from when the label went on. On #1930
    round 4 recorded `d75a3208` from its event while the reviewer read `b153c4cd`,
    pushed while the round waited, and the close called that a push during the round
    and withheld `ok:opus`. So the run reads the live head first, checks out that
    commit, and gives the same one to the gate, the prompt and the close."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "github.event.pull_request.head.sha" not in text
    head = _step("Read the head")
    assert 'gh api "repos/$GITHUB_REPOSITORY/pulls/$PR" > /tmp/pull.json' in head
    assert 'sha="$(jq -r .head.sha /tmp/pull.json)"' in head
    assert text.index("- name: Read the head") < text.index(
        "- name: Check out the head"
    )
    checkout = _step("Check out the head")
    assert "uses: actions/checkout@v4" in checkout
    assert "ref: ${{ steps.head.outputs.sha }}" in checkout
    reviewed = "${{ steps.head.outputs.sha }}"
    assert f"REVIEWED_SHA: {reviewed}" in _step("Decide whether to run")
    assert f"HEAD_SHA: {reviewed}" in _step("Write the prompt")
    assert "HEAD_SHA: ${{ steps.gate.outputs.head_sha }}" in _step("Close the round")
    # A failure to read or check it out still says the round did not start: any
    # step before the gate whose failure skips it (K1 on #1934).
    say = _step("Say the round did not start")
    assert "if: failure() && steps.gate.outcome != 'success'" in say


def test_the_round_s_model_follows_the_gate() -> None:
    """The gate names the Opus pass and the model; the prompt, the model and the close
    follow it."""
    gate_says = "steps.gate.outputs.opus_pass == 'true'"
    assert f"PASS: ${{{{ {gate_says} && 'opus' || '' }}}}" in _step("Close the round")
    assert f"PASS: ${{{{ {gate_says} && 'opus' || '' }}}}" in _step("Write the prompt")
    model_says = "steps.gate.outputs.opus_model == 'true'"
    assert (
        f"--model ${{{{ {model_says} && 'claude-opus-5-5' || 'claude-sonnet-5-5' }}}}"
        in _step("Claude review")
    )
    assert 'echo "opus_model=' in _step("Decide whether to run")
    assert "run: bash scripts/review/review_loop_close.sh" in _step("Close the round")
    # The review has a timeout of its own, inside the job's.
    assert "timeout-minutes:" in _step("Claude review")


def test_the_gate_gets_the_tier_and_a_failed_tier_only_makes_it_sonnet() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.index("- name: Find the risk tier") < text.index(
        "- name: Decide whether to run"
    )
    tier = _step("Find the risk tier")
    assert "continue-on-error: true" in tier
    assert "if:" not in tier
    decide_step = _step("Decide whether to run")
    assert "TIER: ${{ steps.tier.outputs.tier }}" in decide_step
    assert "tier: $tier" in decide_step
    # Nothing is left of the pass that followed an approval in the same run.
    for gone in ("opus_pass_next", "opus-after"):
        assert gone not in text, gone


def test_the_workflow_asks_no_second_model() -> None:
    # Second models review by hand after Opus approves, all on one head
    # (dev-docs/review-loop.md "Second-model reviews"). A request posted at each
    # Opus round reviewed a head still in the Opus loop, and Cursor is out of spend.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "cursoragent" not in text
    assert "CURSOR_TRIGGER_TOKEN" not in text


def test_the_reviewer_may_send_subagents_and_is_told_to_batch() -> None:
    assert "--allowedTools Read,Grep,Glob,WebFetch,Bash,Task,Agent" in _step(
        "Claude review"
    )
    prompt = (ROOT / ".github" / "review-loop-prompt.md").read_text(encoding="utf-8")
    assert "Send independent tool calls together in one turn" in prompt
    assert '`model: "sonnet"`' in prompt
    # The pull request's tree cannot swap in its own `Explore`.
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "rm -rf .claude/agents" in _step("Use only the built-in subagents")
    assert workflow.index("- name: Use only the built-in subagents") < workflow.index(
        "- name: Claude review"
    )
    # The eval's copy of the paragraph keeps the same guards on a subagent's answer.
    eval_script = (ROOT / "scripts" / "review" / "review_eval.py").read_text(
        encoding="utf-8"
    )
    for text in (" ".join(prompt.split()), " ".join(eval_script.split())):
        assert '`subagent_type: "Explore"`' in text
        assert "Read yourself the diff and its immediate surroundings" in text
        assert "Read yourself, too, the review's own instructions and contracts" in text
        assert "Re-read the lines a finding cites before you file it" in text
        assert "not to confirm a suspicion" in text
        assert "on every subagent call" in text


def test_the_close_script_uses_the_gate_s_approval_label() -> None:
    close = Path(__file__).resolve().parents[1] / "review" / "review_loop_close.sh"
    assert f'approval_label="{gate.APPROVAL_LABEL}"' in close.read_text(
        encoding="utf-8"
    )


def test_a_dispatched_round_reads_the_pull_request_from_the_api() -> None:
    """The PR dashboard starts an owed round by `workflow_dispatch` (a label its token
    puts on starts no workflow). That event carries no pull request, so the number
    comes from the input, and the base, the label's time and the fork check from the
    API."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "  workflow_dispatch:\n    inputs:\n      pr:" in text
    assert "PR: ${{ github.event.pull_request.number || inputs.pr }}" in text
    assert "github.event_name == 'workflow_dispatch' ||" in text
    head = _step("Read the head")
    assert '.head.repo.full_name /tmp/pull.json)" != "$GITHUB_REPOSITORY"' in head
    assert "exit 1" in head
    assert "BASE: ${{ steps.head.outputs.base }}" in _step("Find the risk tier")
    assert "LABEL_SINCE: ${{ steps.head.outputs.since }}" in _step(
        "Decide whether to run"
    )
    # Every other read of the event's pull request falls back to the input.
    for line in text.splitlines():
        if "github.event.pull_request." in line and "inputs.pr" not in line:
            assert line.strip().startswith(
                ("EVENT_", "(github.event.label", "github.event.pull_request.head.repo")
            ), line


# --- the cap counts per review phase -----------------------------------------------------


def test_the_agent_cap_counts_rounds_since_the_phase_began() -> None:
    """2026-12-17: #2102 spent its five agent rounds across the Opus loop, the proof
    pass's fixes and a second model's findings, so only the maintainer's label could
    start the round that re-read the last fixes. The cap now counts the rounds since
    the latest proof pass or second-model review."""
    spent = rounds(*["findings"] * gate.MAX_ROUNDS)
    # Five rounds, then a proof pass: two rounds into the new phase.
    answer = decide(markers=spent, phase_rounds=2)
    assert answer.run and answer.round == gate.MAX_ROUNDS + 1 and not answer.final
    # The phase's own five are spent: an agent is refused.
    refused = decide(markers=spent, phase_rounds=gate.MAX_ROUNDS)
    assert not refused.run and "needs a person" in refused.comment
    assert "in this review phase" in refused.comment
    # The last round of a phase says so.
    last = decide(markers=spent, phase_rounds=gate.MAX_ROUNDS - 1)
    assert last.run and last.final
    # Without the phase count (it could not be read), the whole count stands, and the
    # refusal does not name a phase start that may never have happened.
    unread = decide(markers=spent)
    assert not unread.run and "needs a person" in unread.comment
    assert "in this review phase" not in unread.comment
    assert "every round counted" in unread.reason


def test_agents_leave_the_spare_rounds_to_a_person() -> None:
    """The 2026-09-21 ruling kept three rounds past the agents' for a person. With a
    cap per phase, agents could otherwise spend the whole ceiling."""
    used = gate.MAX_FORCED_ROUNDS - gate.PERSON_SPARE_ROUNDS
    markers = rounds(*["findings"] * used)
    refused = decide(markers=markers, phase_rounds=0)
    assert not refused.run and "needs a person" in refused.comment
    person = decide(markers=markers, phase_rounds=0, **PERSON)
    assert person.run
    # The agent round just before the spare ones is the agents' last.
    last = decide(markers=rounds(*["findings"] * (used - 1)), phase_rounds=0)
    assert last.run and last.final
    # Its closing comment does not promise a new phase.
    for name in ("findings", "approved", "decision"):
        for n in (used, used + 1):
            answer = finish(
                verdict_file(verdict=name, question="Q?"), round=n, final=True
            )
            assert "on this pull request" in answer.comment
            assert "last round an agent" not in answer.comment
            assert "starts a new" not in answer.comment
            assert "proof pass" not in answer.comment


def test_the_dashboard_counts_the_same_agent_rounds() -> None:
    sys.path.insert(0, str(Path(gate.__file__).resolve().parent))
    import pr_dashboard as dash

    assert dash.LOOP_AGENT_ROUNDS == gate.MAX_ROUNDS
    assert dash.LOOP_AGENT_TOTAL == gate.MAX_FORCED_ROUNDS - gate.PERSON_SPARE_ROUNDS


def test_the_ceiling_still_counts_every_round() -> None:
    answer = decide(
        markers=rounds(*["findings"] * gate.MAX_FORCED_ROUNDS), phase_rounds=0
    )
    assert not answer.run and "most this workflow runs" in answer.comment


def _comment(body: str, at: str, login: str = "github-actions[bot]") -> dict:
    return {"user": {"login": login}, "body": body, "created_at": at}


def _review(model: str, at: str, login: str = "davitf") -> dict:
    return {
        "user": {"login": login},
        "body": f"## Round 1 · ✅ Approve\n\n**{model}** · model not stated",
        "submitted_at": at,
    }


def test_a_proof_pass_or_a_second_model_s_review_starts_a_phase() -> None:
    round_ = f"{gate.ROUND_MARKER} n=1 sha={SHA} verdict=findings -->"
    comments = [
        _comment(round_, "2026-12-01T01:00:00Z"),
        _comment(round_, "2026-12-01T02:00:00Z"),
        _comment(
            f"{gate.PROOF_MARKER}{SHA} -->\n**Proof pass finished**",
            "2026-12-01T03:00:00Z",
        ),
        _comment(round_, "2026-12-01T04:00:00Z"),
        # A person quoting a marker is not one.
        _comment(round_, "2026-12-01T04:30:00Z", login="someone"),
    ]
    assert gate.phase_rounds(comments, []) == 1
    reviews = [_review("Codex", "2026-12-01T05:00:00Z")]
    assert gate.phase_rounds(comments, reviews) == 0
    # An Opus review, or one from an untrusted account, starts nothing.
    assert (
        gate.phase_rounds(comments, [_review("Claude Code", "2026-12-01T05:00:00Z")])
        == 1
    )
    assert (
        gate.phase_rounds(comments, [_review("Codex", "2026-12-01T05:00:00Z", "x")])
        == 1
    )
    # Cursor is a second model too (`SECOND_MODELS`), from its bot account.
    cursor = _review("Cursor", "2026-12-01T03:30:00Z", "cursor[bot]")
    assert gate.phase_rounds(comments, [cursor]) == 1
    assert gate.phase_rounds(comments[:2] + comments[3:4], [cursor]) == 1
    # No phase start: every round counts.
    assert gate.phase_rounds(comments[:2], []) == 2


def test_a_hung_phase_read_counts_every_round(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `gh` read that hangs must not hold the gate until the job's timeout: it is
    cut off and counts as unread (``None``), so every round counts."""
    seen = {}

    def hang(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout") or 0)

    monkeypatch.setattr(gate.subprocess, "run", hang)
    assert gate.fetch_phase_rounds(REPO, "7") is None
    assert seen["timeout"]


def test_a_unicode_line_separator_in_a_body_does_not_break_the_phase_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`gh --jq '.[]'` writes U+2028, U+2029 and U+0085 raw inside JSON strings, one
    object per ``\\n``-ended line; `str.splitlines` also splits on them, which made
    any such comment drop the phase read (every round counted)."""
    round_ = f"{gate.ROUND_MARKER} n=1 sha={SHA} verdict=findings -->"
    comments = [
        _comment("quoted \u2028 text \u2029 and \x85 more", "2026-12-01T00:30:00Z"),
        _comment(round_, "2026-12-01T01:00:00Z"),
    ]

    def gh(args, **kwargs):
        rows = comments if "/comments" in args[2] else []
        out = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(gate.subprocess, "run", gh)
    assert gate.fetch_phase_rounds(REPO, "7") == 1
