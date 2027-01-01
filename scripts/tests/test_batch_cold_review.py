"""The batch cold-review script's pure parts, exercised without GitHub or an agent.

`scripts/review/batch_cold_review.py` picks deep pull requests, runs one agent per pull
request, and posts each result in the shape `pr_dashboard.py` reads. These tests pin
the picking, the inline anchors, and that the dashboard reads the posted review.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / "review" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


batch = _load("batch_cold_review")
dash = _load("pr_dashboard")


@pytest.fixture(autouse=True)
def _no_activity_marks(monkeypatch) -> None:
    """No test puts a real `working:` label on: `mark_activity` runs `gh`."""
    monkeypatch.setattr(batch, "mark_activity", lambda *a: None)


HEAD = "a" * 40
BASE = "b" * 40
CODEX = batch.REVIEWERS["codex"]
PROOF = {
    "body": "## Proof pass · ✅ Approve\n**Claude Code** · Opus",
    "submitted_at": "2026-12-01T02:00:00Z",
}
OPUS = {
    "body": "## Round 2 · ✅ Approve\n\n**Claude Code** · Opus 5.5",
    "submitted_at": "2026-12-01T03:00:00Z",
}
READY = [PROOF, OPUS]
#: Round 1 and the two rechecks review-loop.md allows, each before Opus's approval.
CODEX_ROUNDS = [
    {
        "body": f"## Round {n} · 🔄 Request Changes\n\n**Codex** · GPT-6",
        "submitted_at": f"2026-11-2{n}T00:00:00Z",
    }
    for n in (1, 2, 3)
]
CODEX_LATER = {**CODEX_ROUNDS[0], "submitted_at": "2026-12-01T04:00:00Z"}


def pr(*labels: str, draft: bool = False, title: str = "Fix a thing") -> dict:
    return {
        "number": 7,
        "title": title,
        "draft": draft,
        "labels": [{"name": n} for n in labels],
        "head": {"sha": HEAD, "repo": {"full_name": "archivey-dev/archivey"}},
    }


LABEL = "cold-review: codex"


def test_a_ready_deep_pull_request_is_picked():
    p = pr("risk: deep", "ok:opus", LABEL)
    assert batch.select_reason(p, READY, "codex") is None


def test_only_a_pull_request_with_the_model_s_ready_label_is_picked():
    """The implementer puts `cold-review: <model>` on once Opus approved; without it
    nothing is picked, and one model's label does not pick the other."""
    assert (
        batch.select_reason(pr("risk: deep", "ok:opus"), READY, "codex")
        == "no cold-review: codex label"
    )
    p = pr("risk: deep", "ok:opus", "cold-review: antigravity")
    assert batch.select_reason(p, READY, "codex") == "no cold-review: codex label"
    assert batch.select_reason(p, READY, "antigravity") is None


def test_posting_takes_the_ready_label_off(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(batch.subprocess, "run", run)
    batch.remove_ready_label(7, CODEX)
    assert calls == [
        [
            "gh",
            "api",
            "--method",
            "DELETE",
            "repos/archivey-dev/archivey/issues/7/labels/cold-review%3A%20codex",
        ]
    ]


def test_the_round_cap_matches_the_dashboard_s():
    assert batch.MAX_ROUNDS == dash.COLD_REVIEW_ROUNDS == 3
    assert batch.ready_label("antigravity") == dash.ready_label("antigravity")


def test_what_auto_leaves_out():
    ready = ("risk: deep", "ok:opus", LABEL)
    cases = {
        "draft": (pr(*ready, draft=True), READY),
        "never merges": (pr(*ready, title="Sweep hub (never merge)"), READY),
        "not deep": (pr("risk: standard", "ok:opus", LABEL), READY),
        "second model waived": (pr(*ready, "second-model: waived"), READY),
        "second model not needed": (pr(*ready, "second-model: not needed"), READY),
        "left to the feature sweep": (pr(*ready, "second-model: sweep"), READY),
        "already read at the sweep": (pr(*ready, "second-model: swept"), READY),
        "already has ok:antigravity": (pr(*ready, "ok:antigravity"), READY),
        "labelled review": (pr(*ready, "review"), READY),
        "no ok:opus yet": (pr("risk: deep", LABEL), READY),
        "no proof pass yet": (pr(*ready), [OPUS]),
        # Codex's findings were fixed, but no Opus round has approved the fixes yet:
        # ok:opus stays on through the push until the next round closes.
        "Opus has not approved since codex's last review": (
            pr(*ready),
            [*READY, CODEX_LATER],
        ),
        "codex rechecks spent; the maintainer decides": (
            pr(*ready),
            [*READY, *CODEX_ROUNDS],
        ),
    }
    for want, (p, reviews) in cases.items():
        assert batch.select_reason(p, reviews, "codex") == want


def test_a_review_of_the_same_head_by_the_same_model_is_skipped():
    marker = {"body": "x\n" + batch.MARKER.format(model="codex", sha=HEAD)}
    p = pr("risk: deep", "ok:opus", LABEL, "cold-review: antigravity")
    assert (
        batch.select_reason(p, [*READY, marker], "codex")
        == "codex already reviewed this head"
    )
    assert batch.select_reason(p, [*READY, marker], "antigravity") is None
    older = {"body": batch.MARKER.format(model="codex", sha=BASE)}
    assert batch.select_reason(p, [*READY, older], "codex") is None


DIFF = """\
diff --git a/src/x.py b/src/x.py
index 1..2 100644
--- a/src/x.py
+++ b/src/x.py
@@ -10,4 +10,5 @@ def f():
     keep = 1
-    old = 2
+    new = 2
+    more = 3
     tail = 4
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-x = 1
"""


def test_anchors_are_the_new_side_lines_the_diff_shows():
    assert batch.diff_anchors(DIFF) == {"src/x.py": {10, 11, 12, 13}}


def result(*findings: dict, verdict: str = "approve_conditional") -> dict:
    return batch.validate(
        {
            "model": "GPT-6, high",
            "verdict": verdict,
            "summary": "It works.",
            "findings": list(findings),
        }
    )


def finding(severity: str, line: int, path: str = "src/x.py") -> dict:
    return {
        "severity": severity,
        "confidence": "CONFIRMED",
        "reach": "normal-use",
        "title": f"{severity} thing",
        "path": path,
        "line": line,
        "body": "Trigger: ...",
        "fix": "Do this.",
    }


def build(res: dict, ids: list[str]) -> dict:
    return batch.build_review(
        res,
        CODEX,
        head=HEAD,
        base=BASE,
        anchors=batch.diff_anchors(DIFF),
        ids=ids,
        round_no=1,
    )


def test_the_dashboard_reads_the_posted_review_as_this_model_s_verdict():
    review = build(result(finding("important", 11), finding("nit", 99)), ["C1", "C2"])
    assert review["body"].startswith(
        "## Round 1 · ✅ Approve, conditional on C1, C2\n\n**Codex** · GPT-6, high"
    )
    assert dash.parse_review(review["body"]) == ("codex", "approve")
    assert review["commit_id"] == HEAD and review["event"] == "COMMENT"


def test_a_finding_off_the_diff_goes_in_the_body():
    review = build(result(finding("important", 11), finding("nit", 99)), ["C1", "C2"])
    assert [(c["path"], c["line"]) for c in review["comments"]] == [("src/x.py", 11)]
    assert review["comments"][0]["body"].startswith(
        "### C1 · 🟡 `[important]` · `CONFIRMED`"
    )
    assert "### C2 · 🟢 `[nit]`" in review["body"]
    assert "outside the diff" in review["body"]


def test_a_blocking_finding_requests_changes_whatever_the_agent_said():
    review = build(result(finding("blocking", 11), verdict="approve"), ["C1"])
    assert dash.parse_review(review["body"]) == ("codex", "changes")


def test_moving_inline_comments_into_the_body_keeps_the_marker_last():
    review = batch.inline_into_body(build(result(finding("important", 11)), ["C1"]))
    assert review["comments"] == []
    body = review["body"]
    assert body.index("### C1") < body.index("<!-- archivey-cold-review")
    assert batch.already_reviewed([review], "codex", HEAD)


def test_ids_continue_after_the_last_one_on_the_pull_request():
    bodies = ["### C1 · 🟡 x", "### C3 · 🟢 y", "### K9 · 🔴 z"]
    assert batch.next_ids("C", bodies, 2) == ["C4", "C5"]
    assert batch.next_ids("A", bodies, 1) == ["A1"]


def test_the_round_counts_this_model_s_earlier_reviews_only():
    reviews = [
        {"body": "## Round 1 · 🔄 Request Changes\n\n**Codex** · GPT-6"},
        {"body": "## Round 2 · ✅ Approve\n\n**Claude Code** · Opus"},
    ]
    assert batch.round_number(reviews, CODEX) == 2


JOB = batch.Job(7, "t", HEAD, BASE, "/repo", "/tmp/cold-codex-7-x")


def test_the_prompt_fills_in():
    text = batch.prompt_for(JOB, CODEX, batch.RESULT_PATH, "You are in")
    assert text.startswith("Do a cold code review of pull request #7")
    assert "You are in a fresh checkout" in text
    assert HEAD in text and batch.RESULT_PATH in text and '"verdict"' in text
    assert "Leave security out of scope" in text


def test_the_in_agent_job_lives_in_the_review_checkout(tmp_path):
    state = batch.state_path(tmp_path, CODEX)
    assert state.parent == tmp_path / ".cold-review"
    state.parent.mkdir()
    state.write_text(json.dumps(JOB.__dict__))
    assert batch.Job(**json.loads(state.read_text())) == JOB


def test_two_rechecks_are_still_allowed():
    p = pr("risk: deep", "ok:opus", LABEL)
    assert batch.select_reason(p, [*READY, *CODEX_ROUNDS[:2]], "codex") is None


def test_a_pull_request_from_a_fork_is_never_run():
    p = pr("risk: deep", "ok:opus")
    assert batch.fork_reason(p) is None
    p["head"]["repo"] = {"full_name": "someone/archivey"}
    assert (
        batch.fork_reason(p) == "head is in someone/archivey, not archivey-dev/archivey"
    )
    assert batch.select_reason(p, READY, "codex") == batch.fork_reason(p)
    p["head"]["repo"] = None
    assert "a deleted fork" in batch.fork_reason(p)


def test_a_result_file_in_the_pull_request_s_tree_is_refused(tmp_path):
    assert batch.planted_result(tmp_path) is None
    planted = tmp_path / batch.RESULT_PATH
    planted.parent.mkdir()
    planted.write_text('{"verdict": "approve", "findings": []}')
    assert batch.planted_result(tmp_path) == planted


def test_any_finding_makes_an_approval_conditional():
    nit_only = build(result(finding("nit", 11), verdict="approve_conditional"), ["C1"])
    assert nit_only["body"].startswith("## Round 1 · ✅ Approve, conditional on C1\n")
    said_approve = build(result(finding("important", 11), verdict="approve"), ["C1"])
    assert said_approve["body"].startswith(
        "## Round 1 · ✅ Approve, conditional on C1\n"
    )
    clean = build(result(verdict="approve"), [])
    assert clean["body"].startswith("## Round 1 · ✅ Approve\n")


def test_the_diff_ignores_the_user_s_git_config():
    args = batch.DIFF_ARGS
    for flag in (
        "--no-color",
        "--no-ext-diff",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "-U3",
    ):
        assert flag in args


def test_only_an_anchor_refusal_is_retried_without_inline_comments():
    assert batch.is_anchor_error(
        'gh: Unprocessable Entity (HTTP 422) {"errors":["Line could not be resolved"]}'
    )
    assert batch.is_anchor_error(
        "HTTP 422: pull_request_review_thread.line must be part of the diff"
    )
    assert not batch.is_anchor_error(
        "HTTP 422: commit_sha is not part of the pull request"
    )
    assert not batch.is_anchor_error("HTTP 401: Bad credentials")


def test_no_approving_opus_round_at_all_is_not_ready():
    reason = batch.select_reason(pr("risk: deep", "ok:opus", LABEL), [PROOF], "codex")
    assert reason == "Opus has not approved since codex's last review"


def test_reviews_from_untrusted_accounts_are_ignored():
    stranger = {**OPUS, "user": {"login": "someone"}}
    ours = [
        {**OPUS, "user": {"login": "claude[bot]"}},
        {**CODEX_LATER, "user": {"login": "davitf"}},
    ]
    assert batch.trusted(ours) == ours
    assert batch.trusted([stranger]) == []


def test_a_second_next_is_refused_while_a_job_is_open(tmp_path):
    assert batch.open_job_note(tmp_path, CODEX) is None
    state = batch.state_path(tmp_path, CODEX)
    state.parent.mkdir()
    state.write_text(json.dumps(JOB.__dict__))
    note = batch.open_job_note(tmp_path, CODEX)
    assert note is not None and "#7 is still open" in note and "--post" in note
    assert batch.open_job_note(tmp_path, batch.REVIEWERS["antigravity"]) is None


def test_a_failed_read_without_gh_ends_with_a_message(monkeypatch):
    def refuse(*_a, **_k):
        raise urllib.error.HTTPError("u", 403, "rate limit exceeded", {}, None)

    monkeypatch.setattr(batch.shutil, "which", lambda _n: None)
    monkeypatch.setattr(batch.urllib.request, "urlopen", refuse)
    with pytest.raises(SystemExit, match="60 an hour"):
        batch.gh_json("repos/x/y/pulls/1")


PREV = "c" * 40
OWN_ROUND = {
    "body": "## Round 1 · 🔄 Request Changes\n\n**Codex** · GPT-6 · cold review\n\n"
    "### C2 · 🟢 `[nit]` · `PLAUSIBLE` · reach: `normal-use`\n\n_At `x.py:3`, outside"
    " the diff._\n\n**t2**\n\nb\n\n" + batch.MARKER.format(model="codex", sha=PREV),
    "commit_id": PREV,
    "submitted_at": "2026-12-01T01:00:00Z",
    "user": {"login": "davitf"},
}
OWN_COMMENT = {
    "body": "### C1 · 🟡 `[important]` · `CONFIRMED` · reach: `normal-use`\n\n"
    "**Codex** · GPT-6 · cold review · round 1 · `cccccccc`\n\n**t1**\n\nbody one\n\n"
    "---\n_Generated by [Codex](https://openai.com/codex/)_"
}
OTHER_COMMENT = {"body": "### K1 · 🟡 x\n\n**Claude Code** · Opus"}


def test_a_recheck_gets_its_own_earlier_findings_and_the_last_reviewed_commit():
    since, earlier = batch.own_history(
        [OWN_ROUND, OPUS], [OWN_COMMENT, OTHER_COMMENT], CODEX
    )
    assert since == PREV
    assert "C1" in earlier and "body one" in earlier and "C2" in earlier
    assert "K1" not in earlier and "Generated by" not in earlier
    assert batch.own_history([OPUS], [OTHER_COMMENT], CODEX) == ("", "")


def test_the_recheck_prompt_scopes_to_the_changes_since():
    job = batch.Job(7, "t", HEAD, BASE, "/r", "/w", since=PREV, earlier="### C1 · x")
    text = batch.prompt_for(job, CODEX, batch.RESULT_PATH, "You are in")
    assert f"git diff {PREV} {HEAD}" in text and "### C1 · x" in text
    first = batch.prompt_for(JOB, CODEX, batch.RESULT_PATH, "You are in")
    assert "This is a recheck" not in first


def test_a_recheck_review_lists_earlier_findings_and_its_scope():
    res = result(verdict="approve")
    res["earlier"] = [{"id": "C1", "status": "fixed", "note": "in abc"}]
    review = batch.build_review(
        res, CODEX, head=HEAD, base=BASE, since=PREV, anchors={}, ids=[], round_no=2
    )
    assert f"scope `{PREV[:8]}..{HEAD[:8]}`" in review["body"]
    assert "- **C1** fixed: in abc" in review["body"]
    assert dash.parse_review(review["body"]) == ("codex", "approve")


# --- Watching for the recheck --------------------------------------------------------


def opened(*labels: str, state: str = "open", merged: bool = False) -> dict:
    p = pr(*labels)
    p["state"] = state
    p["merged_at"] = "2026-12-02T00:00:00Z" if merged else None
    return p


def test_the_watch_waits_while_the_ready_label_is_off():
    """After the model's review the label is off until the implementer has fixed the
    findings and Opus has approved the fixes: the conversation keeps waiting."""
    p = opened("risk: deep", "ok:opus")
    assert batch.watch_state(p, [*READY, CODEX_ROUNDS[0]], "codex") == (
        "wait",
        "no cold-review: codex label",
    )


def test_the_watch_waits_while_the_fixes_are_still_moving():
    p = opened("risk: deep", "ok:opus", LABEL, "review")
    assert batch.watch_state(p, READY, "codex") == ("wait", "labelled review")


def test_the_watch_says_ready_when_the_label_is_back():
    p = opened("risk: deep", "ok:opus", LABEL)
    reviews = [CODEX_ROUNDS[0], *READY]
    assert batch.watch_state(p, reviews, "codex") == ("ready", "round 2 of 3")


def test_the_watch_stops_once_the_rounds_are_spent():
    """Even with the label back: the fourth round is the maintainer's call."""
    p = opened("risk: deep", "ok:opus", LABEL)
    assert batch.watch_state(p, [*CODEX_ROUNDS, *READY], "codex") == (
        "stop",
        "codex rechecks spent; the maintainer decides",
    )


def test_the_watch_stops_when_the_pull_request_is_merged_or_closed():
    ready = ("risk: deep", "ok:opus", LABEL)
    assert batch.watch_state(
        opened(*ready, state="closed", merged=True), READY, "codex"
    ) == (
        "stop",
        "merged",
    )
    assert batch.watch_state(opened(*ready, state="closed"), READY, "codex") == (
        "stop",
        "closed",
    )


def test_the_watch_stops_when_no_more_rounds_of_this_model_are_wanted():
    base = ("risk: deep", "ok:opus")
    for label, want in {
        "ok:codex": "already has ok:codex",
        "ok:antigravity": "already has ok:antigravity",
        "second-model: waived": "second model waived",
        "second-model: not needed": "second model not needed",
        "second-model: sweep": "left to the feature sweep",
        "second-model: swept": "already read at the sweep",
    }.items():
        assert batch.watch_state(opened(*base, label), READY, "codex") == ("stop", want)


def test_status_prints_one_line_per_pull_request(monkeypatch, capsys):
    p = opened("risk: deep", "ok:opus", LABEL)
    monkeypatch.setattr(batch, "gh_json", lambda path: p)
    monkeypatch.setattr(
        batch, "gh_pages", lambda path: [{**OPUS, "user": {"login": "davitf"}}]
    )
    assert batch.main(["codex", "--status", "7"]) == 0
    assert capsys.readouterr().out == "#7: wait: no proof pass yet\n"


def test_the_watch_stops_when_the_pull_request_leaves_the_cold_review_path():
    """Not deep any more, or marked never to merge: waiting will not bring a recheck."""
    assert batch.watch_state(
        opened("risk: standard", "ok:opus", LABEL), READY, "codex"
    ) == (
        "stop",
        "not deep",
    )
    p = opened("risk: deep", "ok:opus", LABEL)
    p["title"] = "Sweep hub (never merge)"
    assert batch.watch_state(p, READY, "codex") == ("stop", "never merges")


# --- The watcher agrees with the dashboard (Codex cold review) ----------------------

#: Codex's first round, before the Opus approval at 12-01T03:00 (`OPUS`).
RECHECK = [CODEX_ROUNDS[0], *READY]


def test_a_recheck_label_put_on_before_opus_approved_is_not_ready():
    """The dashboard takes such a label off; until it does, the watcher must not
    recheck either."""
    p = opened("risk: deep", "ok:opus", LABEL)
    early = "2026-12-01T02:30:00Z"
    want = "cold-review: codex went on before Opus approved"
    assert batch.select_reason(p, RECHECK, "codex", label_at=early) == want
    assert batch.watch_state(p, RECHECK, "codex", label_at=early) == ("wait", want)
    late = "2026-12-01T03:30:00Z"
    assert batch.select_reason(p, RECHECK, "codex", label_at=late) is None
    assert batch.watch_state(p, RECHECK, "codex", label_at=late)[0] == "ready"


def test_a_first_read_label_has_no_approval_order_rule():
    p = opened("risk: deep", "ok:opus", LABEL)
    assert (
        batch.select_reason(p, READY, "codex", label_at="2026-11-01T00:00:00Z") is None
    )


def test_a_later_opus_round_that_does_not_approve_makes_the_recheck_wait():
    later = {
        "body": "## Round 3 · 🔄 Request Changes\n\n**Claude Code** · Opus 5.5",
        "submitted_at": "2026-12-01T05:00:00Z",
    }
    p = opened("risk: deep", "ok:opus", LABEL)
    assert (
        batch.select_reason(
            p, [*RECHECK, later], "codex", label_at="2026-12-01T06:00:00Z"
        )
        == "Opus has not approved since codex's last review"
    )


def test_the_watch_stops_on_a_downgrade_with_the_label_already_off():
    p = opened("risk: standard", "ok:opus")
    assert batch.select_reason(p, READY, "codex") == "not deep"
    assert batch.watch_state(p, RECHECK, "codex") == ("stop", "not deep")


def test_a_scheduled_recheck_checks_again_when_it_prepares(monkeypatch):
    """`--next --only-ready N` refuses a pull request `--status` would not call ready,
    before it checks anything out."""
    p = opened("risk: deep", "ok:opus", LABEL)
    p["base"] = {"ref": "main"}
    events = [
        {
            "event": "labeled",
            "label": {"name": LABEL},
            "created_at": "2026-12-01T02:30:00Z",
        }
    ]
    monkeypatch.setattr(batch, "gh_json", lambda path: p)
    monkeypatch.setattr(
        batch,
        "gh_pages",
        lambda path: (
            events
            if "/events" in path
            else [closing(2, "conditional", CLOSED)]
            if "/comments" in path
            else [{**r, "user": {"login": "davitf"}} for r in RECHECK]
        ),
    )

    def no_git(*args, **kwargs):
        raise AssertionError("checked out a pull request that is not ready")

    monkeypatch.setattr(batch, "git", no_git)
    job, note = batch.prepare(7, CODEX, None, only_ready=True)
    assert job is None
    assert note == "wait: cold-review: codex went on before Opus approved; skipped"


# --- Codex recheck: the dashboard's clock, not the review's -------------------------


def closing(n: int, verdict: str, at: str, login: str = "github-actions[bot]") -> dict:
    return {
        "user": {"login": login},
        "body": f"<!-- archivey-review-round n={n} sha={HEAD} verdict={verdict} -->\n\nRound",
        "created_at": at,
    }


#: The Opus review is at 03:00:00 (`OPUS`); the loop's closing comment comes later.
CLOSED = "2026-12-01T03:00:07Z"


def test_the_closing_comment_time_is_read_like_the_dashboard_reads_it():
    comments = [
        closing(1, "changes", "2026-11-30T00:00:00Z"),
        closing(2, "conditional", CLOSED),
    ]
    assert batch.closing_round_at(comments) == CLOSED
    # The latest round decides; one that does not approve gives no time.
    assert (
        batch.closing_round_at(
            [*comments, closing(3, "changes", "2026-12-01T05:00:00Z")]
        )
        == ""
    )
    # Anyone can comment: only the workflow's markers count.
    assert (
        batch.closing_round_at([closing(2, "approved", CLOSED, login="someone")]) == ""
    )
    # Same answer as the dashboard on the same comments.
    nodes = [
        {
            "author": {"login": "github-actions"},
            "body": c["body"],
            "createdAt": c["created_at"],
        }
        for c in comments
    ]
    assert dash._opus_approved_at({"comments": {"nodes": nodes}}) == CLOSED


def test_a_label_between_the_opus_review_and_its_closing_comment_is_not_ready():
    p = opened("risk: deep", "ok:opus", LABEL)
    between = "2026-12-01T03:00:03Z"
    want = "cold-review: codex went on before Opus approved"
    assert (
        batch.select_reason(p, RECHECK, "codex", label_at=between, closed_at=CLOSED)
        == want
    )
    assert batch.watch_state(p, RECHECK, "codex", between, CLOSED) == ("wait", want)
    after = "2026-12-01T03:00:30Z"
    assert batch.watch_state(p, RECHECK, "codex", after, CLOSED)[0] == "ready"


def test_a_recheck_waits_while_either_time_is_missing():
    p = opened("risk: deep", "ok:opus", LABEL)
    assert batch.watch_state(p, RECHECK, "codex", "", CLOSED) == (
        "wait",
        "cannot tell when cold-review: codex went on",
    )
    assert batch.watch_state(p, RECHECK, "codex", "2026-12-01T04:00:00Z", "") == (
        "wait",
        "Opus has not approved since codex's last review",
    )


def test_posting_skips_a_head_another_run_already_reviewed(monkeypatch, capsys):
    """Two runs in different checkouts (say, the clone's review checkout and a second
    clone) can both prepare the same head. The one that posts second must not spend
    another round on it, nor touch the label."""
    marker = {
        "user": {"login": "davitf"},
        "body": "## Round 1\n" + batch.MARKER.format(model="codex", sha=HEAD),
        "submitted_at": "2026-12-01T05:00:00Z",
    }
    monkeypatch.setattr(
        batch, "gh_pages", lambda path: [marker] if "/reviews" in path else []
    )
    calls: list[tuple] = []
    monkeypatch.setattr(batch, "git", lambda *a, **k: calls.append(a) or "")

    def refuse(*a, **k):
        raise AssertionError("posted or relabelled a head this model already reviewed")

    monkeypatch.setattr(batch, "post_review", refuse)
    monkeypatch.setattr(batch, "remove_ready_label", refuse)
    job = batch.Job(number=7, title="t", head=HEAD, base=BASE, root="/r", work="/r/w")
    result = {"verdict": "approve", "summary": "s", "findings": []}
    batch.publish(job, CODEX, result, None, False)
    assert "already reviewed" in capsys.readouterr().out
    assert calls == [("worktree", "remove", "--force", "/r/w")]


def test_two_overlapping_starts_in_one_checkout_give_one_job(
    tmp_path, monkeypatch, capsys
):
    """A scheduled `--next` and a manual one can start in the same checkout within the
    seconds `prepare()` spends on the network. The first to start owns the job slot;
    the other is refused before it prepares anything."""
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    inner: list[int] = []

    def prepare(number, reviewer, workdir, only_ready=False):
        if number == 7:  # the second start arrives while the first is still preparing
            inner.append(batch.next_job(CODEX, [8], None))
        job = batch.Job(number, "t", HEAD, BASE, str(tmp_path), f"/w/{number}")
        return job, "ok"

    monkeypatch.setattr(batch, "prepare", prepare)
    monkeypatch.setattr(batch, "prompt_for", lambda *a: "prompt")
    assert batch.next_job(CODEX, [7], None) == 0
    assert inner == [2]
    saved = json.loads(batch.state_path(tmp_path, CODEX).read_text())
    assert saved["number"] == 7


def test_a_start_that_finds_nothing_frees_the_job_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(batch, "prepare", lambda *a, **k: (None, "skipped"))
    assert batch.next_job(CODEX, [7], None) == 0
    assert not batch.state_path(tmp_path, CODEX).exists()
    assert batch.open_job_note(tmp_path, CODEX) is None


def test_a_reservation_left_by_a_killed_start_says_it_is_stale(tmp_path, monkeypatch):
    """A `--next` killed during `prepare()` leaves its reservation behind. The note a
    later start prints must say how old it is, and call it stale after 15 minutes,
    so a person (or the hourly watch) can tell it apart from a start still running."""
    monkeypatch.setattr(batch.time, "time", lambda: 1_000_000.0)
    assert batch.reserve_job(tmp_path, CODEX)
    fresh = batch.open_job_note(tmp_path, CODEX)
    assert fresh is not None and "still starting" in fresh and "stale" not in fresh
    monkeypatch.setattr(batch.time, "time", lambda: 1_000_000.0 + 16 * 60)
    old = batch.open_job_note(tmp_path, CODEX)
    assert old is not None and "stale" in old and "16 minutes" in old


def test_a_refused_start_never_prints_none(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(batch, "reserve_job", lambda *a: False)  # freed in between
    assert batch.next_job(CODEX, [7], None) == 2
    assert "None" not in capsys.readouterr().err


# --- the in-progress marker ------------------------------------------------------------


@pytest.fixture
def marks(monkeypatch) -> list[tuple[str, int, str]]:
    calls: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        batch, "mark_activity", lambda action, n, role: calls.append((action, n, role))
    )
    return calls


def test_next_marks_the_pull_request_it_checked_out(tmp_path, monkeypatch, marks):
    """The PR dashboard shows `working: codex` while the conversation reviews it."""
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    job = batch.Job(7, "t", HEAD, BASE, str(tmp_path), "/w/7")
    monkeypatch.setattr(batch, "prepare", lambda *a, **k: (job, "ok"))
    monkeypatch.setattr(batch, "prompt_for", lambda *a: "prompt")
    assert batch.next_job(CODEX, [7], None) == 0
    assert marks == [("start", 7, "codex")]


def test_a_start_that_finds_nothing_marks_nothing(tmp_path, monkeypatch, marks):
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(batch, "prepare", lambda *a, **k: (None, "skipped"))
    assert batch.next_job(CODEX, [7], None) == 0
    assert marks == []


def test_post_takes_the_marker_off(tmp_path, monkeypatch, marks):
    monkeypatch.setattr(batch, "git", lambda *a, **k: str(tmp_path))
    state = batch.state_path(tmp_path, CODEX)
    state.parent.mkdir()
    job = batch.Job(7, "t", HEAD, BASE, str(tmp_path), "/w/7")
    state.write_text(json.dumps(job.__dict__))
    result = {"verdict": "approve", "summary": "s", "findings": []}
    state.with_name("codex-result-7.json").write_text(json.dumps(result))
    monkeypatch.setattr(batch, "publish", lambda *a, **k: None)
    assert batch.post_job(CODEX, None, False) == 0
    assert marks == [("finish", 7, "codex")]


def test_next_says_why_a_labelled_pull_request_was_skipped(monkeypatch, capsys):
    """`--next` picks quietly, but a pull request that carries the ready label and is
    still skipped says why on stderr; one without the label stays silent."""
    labelled = {**pr("risk: deep", "ok:opus", LABEL), "number": 7}
    other = {**pr("risk: deep", "ok:opus"), "number": 8}
    draft = {**pr("risk: deep", LABEL, draft=True, title="Draft"), "number": 9}
    reviews = [{**OPUS, "user": {"login": "davitf"}}]

    def pages(path: str) -> list:
        if path.endswith("pulls?state=open"):
            return [labelled, other, draft]
        return reviews

    monkeypatch.setattr(batch, "gh_pages", pages)
    monkeypatch.setattr(batch, "recheck_times", lambda number, model: ("", ""))
    assert batch.auto_select("codex", quiet=True) == []
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "#7: no proof pass yet · Fix a thing\n#9: draft · Draft\n"


def test_a_diff_with_bytes_that_are_not_utf8_is_read(tmp_path: Path) -> None:
    batch.git("init", "-q", cwd=tmp_path)
    (tmp_path / "short.dat").write_bytes(b"\x1f\x9d\x90 no NUL byte\n")
    batch.git("add", "-A", cwd=tmp_path)
    assert "no NUL byte" in batch.git("diff", "--cached", cwd=tmp_path)
