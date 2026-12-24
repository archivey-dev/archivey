"""The PR dashboard's rows, exercised without GitHub.

`scripts/review/pr_dashboard.py` turns the GraphQL data for each open pull request into
one row of the pinned "PR dashboard" issue. The workflow only fetches and writes; every
judgement (tier, rounds, approvals, what waits on the maintainer) is pinned here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "pr_dashboard.py"

_spec = importlib.util.spec_from_file_location("pr_dashboard", SCRIPT)
assert _spec is not None and _spec.loader is not None
dash = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dash
_spec.loader.exec_module(dash)

SHAS = [f"{i:x}" * 40 for i in range(1, 6)]  # five commits, oldest first


def marker(n: int, sha: str, verdict: str) -> dict:
    return {
        "author": {"login": "github-actions"},
        "body": f"<!-- archivey-review-round n={n} sha={sha} verdict={verdict} -->\nRound {n}",
    }


def review(
    model: str,
    verdict: str,
    sha: str,
    at: str = "2026-11-29T10:00:00Z",
    author: str = "davitf",
) -> dict:
    return {
        "author": {"login": author},
        "body": f"## Round 1 · {verdict}\n\n**{model}** · GPT-6 · `code-review-skill`\n\nText",
        "commit": {"oid": sha},
        "submittedAt": at,
    }


def check(
    name: str,
    *,
    conclusion: str | None = "SUCCESS",
    status: str = "COMPLETED",
    at: str = "2026-11-29T10:00:00Z",
) -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "startedAt": at,
    }


def node(
    number: int = 100,
    *,
    labels: tuple[str, ...] = (),
    base: str = "main",
    head: str = "feature",
    comments: list[dict] | None = None,
    reviews: list[dict] | None = None,
    threads: tuple[bool, ...] = (),
    requested: tuple[str, ...] = (),
    ci: str | None = "SUCCESS",
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    commits: list[str] | None = None,
    labeled: list[tuple[str, ...]] | None = None,
    unlabeled: list[tuple[str, ...]] | None = None,
    draft: bool = False,
    checks: list[dict] | None = None,
    tiered: bool = True,
) -> dict:
    """A pull request as the query returns it. It gets `risk: standard` unless `labels`
    names a tier or `tiered` is off (`risk-label.yml` has not labelled it)."""
    commits = SHAS if commits is None else commits
    if tiered and not any(n.startswith("risk: ") for n in labels):
        labels = (*labels, "risk: standard")
    return {
        "number": number,
        "title": f"[fix] ZIP: PR {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "isDraft": draft,
        "baseRefName": base,
        "headRefName": head,
        "headRefOid": commits[-1] if commits else "",
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "reviewRequests": {
            "nodes": [{"requestedReviewer": {"login": r}} for r in requested]
        },
        "reviewThreads": {"nodes": [{"isResolved": r} for r in threads]},
        "reviews": {"nodes": reviews or []},
        "comments": {"nodes": comments or []},
        "commits": {
            "nodes": [
                {"commit": {"oid": s, "committedDate": f"2026-11-2{i}T00:00:00Z"}}
                for i, s in enumerate(commits)
            ]
        },
        "headCommit": {
            "nodes": [
                {
                    "commit": {
                        "checkSuites": {
                            "nodes": [
                                {"createdAt": f"2026-11-2{len(commits) - 1}T00:00:00Z"}
                            ]
                            if commits
                            else []
                        },
                        "statusCheckRollup": {
                            "contexts": {
                                "nodes": checks
                                if checks is not None
                                else [check("tests", conclusion=ci)]
                            }
                        }
                        if ci or checks
                        else None,
                    }
                }
            ]
        },
        "timelineItems": {
            "nodes": [
                {
                    "__typename": "LabeledEvent",
                    "createdAt": e[1],
                    "label": {"name": e[0]},
                    "actor": {"login": e[2] if len(e) > 2 else "davitf"},
                }
                for e in labeled or []
            ]
            + [
                {
                    "__typename": "UnlabeledEvent",
                    "createdAt": u[1],
                    "label": {"name": u[0]},
                    "actor": {"login": u[2] if len(u) > 2 else "davitf"},
                }
                for u in unlabeled or []
            ]
        },
    }


# --- parsing review headers ----------------------------------------------------------


def test_parse_review_reads_model_and_verdict() -> None:
    body = "## Round 2 · 🔄 Request Changes\n\n**Codex** · GPT-6 · `x`"
    assert dash.parse_review(body) == ("codex", "changes")
    body = (
        "## Round 4 · ✅ Approve, conditional on K12\n\n**Claude Code** · claude-opus"
    )
    assert dash.parse_review(body) == ("opus", "approve")
    body = "## Round 1 · ⏸️ Maintainer decision needed\n\n**Antigravity** · `x`"
    assert dash.parse_review(body) == ("antigravity", "decision")


def test_parse_review_ignores_other_bodies() -> None:
    assert dash.parse_review("") is None
    assert dash.parse_review("Looks fine to me") is None
    assert dash.parse_review("## Round 1 · ✅ Approve\n\nno reviewer line") is None


# --- tier and rounds -----------------------------------------------------------------


def test_tier_comes_from_the_risk_label() -> None:
    assert dash.summarize(node(labels=("risk: deep",))).tier == "deep"
    assert dash.summarize(node(labels=("risk: light",))).tier == "light"
    assert dash.summarize(node(tiered=False)).tier == "?"


def test_rounds_count_the_round_markers() -> None:
    comments = [
        marker(1, SHAS[0], "findings"),
        {"author": {"login": "someone"}, "body": "<!-- archivey-review-round n=9 -->"},
        marker(2, SHAS[1], "approved"),
    ]
    assert dash.summarize(node(comments=comments)).rounds == 2


def test_open_threads_count_the_unresolved_ones() -> None:
    assert dash.summarize(node(threads=(True, False, False))).open_threads == 2


# --- approvals -----------------------------------------------------------------------


def approval(model: str, sha: str, author: str = "davitf") -> dict:
    return {
        "author": {"login": author},
        "body": f"<!-- archivey-approval model={model} sha={sha} -->\nApproved.",
    }


def test_only_ok_labels_approve() -> None:
    # An approving round or review without its label is not an approval: the label is
    # what the implementer takes off after a significant change.
    comments = [marker(1, SHAS[4], "clean")]
    reviews = [review("Codex", "✅ Approve", SHAS[4])]
    row = dash.summarize(node(comments=comments, reviews=reviews))
    assert row.approvals == {}
    assert not row.approved


def test_opus_label_counts_commits_since_the_last_approving_round() -> None:
    comments = [marker(1, SHAS[0], "findings"), marker(2, SHAS[2], "conditional")]
    row = dash.summarize(node(labels=("ok:opus",), comments=comments))
    assert row.approvals == {"opus": 2}
    assert row.needed == ["opus"]
    assert row.approved


def test_second_model_label_counts_from_its_approving_review() -> None:
    reviews = [
        review("Codex", "✅ Approve", SHAS[1], "2026-11-29T09:00:00Z"),
        review("Codex", "✅ Approve", SHAS[3], "2026-11-29T11:00:00Z"),
        review("Codex", "✅ Approve", SHAS[4], author="someone"),  # not trusted
    ]
    row = dash.summarize(
        node(
            labels=("risk: deep", "ok:opus", "ok:codex"),
            comments=[marker(1, SHAS[4], "clean")],
            reviews=reviews,
        )
    )
    assert row.needed == ["opus", "second model"]
    assert row.approvals == {"opus": 0, "codex": 1}
    assert row.approved


def test_an_old_approval_comment_does_not_override_the_latest_review() -> None:
    """Approval comments are gone: the review records its own commit."""
    comments = [approval("codex", SHAS[0])]
    reviews = [review("Codex", "✅ Approve", SHAS[4])]
    row = dash.summarize(node(labels=("ok:codex",), comments=comments, reviews=reviews))
    assert row.approvals == {"codex": 0}


def test_without_a_record_commits_count_from_the_label_time() -> None:
    # The label went on between the third and fourth commits.
    row = dash.summarize(
        node(
            labels=("risk: deep", "ok:opus", "ok:antigravity"),
            labeled=[
                ("ok:opus", "2026-11-22T12:00:00Z"),
                ("ok:antigravity", "2026-11-24T12:00:00Z"),
            ],
        )
    )
    assert row.approvals == {"opus": 2, "antigravity": 0}
    assert row.approved


def test_approval_on_a_commit_no_longer_in_the_pr_counts_as_unknown() -> None:
    row = dash.summarize(
        node(labels=("ok:opus",), comments=[marker(1, "f" * 40, "approved")])
    )
    assert row.approvals == {"opus": None}


def test_deep_needs_a_second_model_or_the_maintainer_s_waiver() -> None:
    row = dash.summarize(node(labels=("risk: deep", "ok:opus", "ok:fable")))
    assert row.needed == ["opus", "second model"]
    assert not row.approved  # Fable is on trial and does not count yet
    row = dash.summarize(node(labels=("risk: deep", "ok:opus", dash.WAIVER_LABEL)))
    assert row.needed == ["opus"]
    assert row.approved


def test_a_deep_pull_request_left_to_the_feature_sweep_needs_opus_only() -> None:
    row = dash.summarize(node(labels=("risk: deep", "ok:opus", dash.SWEEP_LABEL)))
    assert row.needed == ["opus"]
    assert row.approved
    state, text = dash.approvals_status(row)
    assert state == "success"
    assert "second model at the feature sweep" in text


def test_a_pull_request_the_sweep_has_read_needs_opus_only() -> None:
    row = dash.summarize(node(labels=("risk: deep", "ok:opus", dash.SWEPT_LABEL)))
    assert row.needed == ["opus"]
    assert row.approved


def test_unknown_ok_labels_are_ignored() -> None:
    row = dash.summarize(node(labels=("ok:opus", "ok:someone | x")))
    assert row.approvals == {"opus": None}


# --- approval labels from second-model reviews ----------------------------------------


def test_an_approving_review_puts_its_model_s_label_on() -> None:
    reviews = [review("Codex", "✅ Approve", SHAS[2])]
    assert dash.label_changes(node(reviews=reviews)) == [("add", "ok:codex")]
    # Conditional approvals count: the fixes they ask for come after them, and the
    # dashboard shows how many commits did.
    reviews = [review("Antigravity", "✅ Approve, conditional on C1", SHAS[2])]
    assert dash.label_changes(node(reviews=reviews)) == [("add", "ok:antigravity")]
    # Already on: nothing to do.
    reviews = [review("Codex", "✅ Approve", SHAS[2])]
    assert dash.label_changes(node(labels=("ok:codex",), reviews=reviews)) == []


def test_a_later_review_that_does_not_approve_takes_the_label_off() -> None:
    reviews = [
        review("Codex", "✅ Approve", SHAS[1], "2026-11-29T09:00:00Z"),
        review("Codex", "🔄 Request Changes", SHAS[3], "2026-11-29T11:00:00Z"),
    ]
    got = node(
        labels=("ok:codex",),
        reviews=reviews,
        labeled=[("ok:codex", "2026-11-29T09:30:00Z")],
    )
    assert dash.label_changes(got) == [("remove", "ok:codex")]
    # Not on: nothing to take off.
    assert dash.label_changes(node(reviews=reviews)) == []


def test_a_label_put_on_after_the_review_is_left_alone() -> None:
    reviews = [review("Codex", "🔄 Request Changes", SHAS[1], "2026-11-29T09:00:00Z")]
    later = node(
        labels=("ok:codex",),
        reviews=reviews,
        labeled=[("ok:codex", "2026-11-29T12:00:00Z")],
    )
    assert dash.label_changes(later) == []


def test_a_label_taken_off_after_the_approval_stays_off() -> None:
    """The implementer took it off after a significant change; the old approval must
    not put it back. The model's next approving review does."""
    reviews = [review("Codex", "✅ Approve", SHAS[1], "2026-11-29T09:00:00Z")]
    removed = node(reviews=reviews, unlabeled=[("ok:codex", "2026-11-29T12:00:00Z")])
    assert dash.label_changes(removed) == []
    reviews.append(review("Codex", "✅ Approve", SHAS[4], "2026-11-29T13:00:00Z"))
    removed = node(reviews=reviews, unlabeled=[("ok:codex", "2026-11-29T12:00:00Z")])
    assert dash.label_changes(removed) == [("add", "ok:codex")]


def test_many_label_events_do_not_hide_the_approval() -> None:
    """Every label event is read, so however many there are, an approval with no
    removal after it puts its label on."""
    reviews = [review("Codex", "✅ Approve", SHAS[1], "2026-11-29T09:00:00Z")]
    busy = [("review", f"2026-11-29T1{i % 10}:00:00Z") for i in range(150)]
    assert dash.label_changes(node(reviews=reviews, labeled=busy)) == [
        ("add", "ok:codex")
    ]


def test_only_trusted_reviews_of_second_models_set_labels() -> None:
    spoof = [review("Codex", "✅ Approve", SHAS[1], author="someone")]
    assert dash.label_changes(node(reviews=spoof)) == []
    # The loop's own rounds set `ok:opus` in the gate, not here.
    opus = [review("Claude Code", "✅ Approve", SHAS[1])]
    assert dash.label_changes(node(reviews=opus)) == []
    fable = [review("Fable", "✅ Approve", SHAS[1])]
    assert dash.label_changes(node(reviews=fable)) == [("add", "ok:fable")]


def test_applied_changes_feed_the_row_and_status() -> None:
    pr = node(
        labels=("risk: deep", "ok:opus"),
        reviews=[review("Codex", "✅ Approve", SHAS[4])],
    )
    dash.apply_label_changes(pr, dash.label_changes(pr))
    row = dash.summarize(pr)
    assert row.approvals == {"opus": None, "codex": 0}
    assert dash.approvals_status(row)[0] == "success"


# --- the approvals status --------------------------------------------------------------


def test_approvals_status_follows_the_labels() -> None:
    row = dash.summarize(node(labels=("risk: deep", "ok:opus")))
    assert dash.approvals_status(row) == (
        "failure",
        "1/2 approvals: opus; needs codex, antigravity or cursor",
    )
    row = dash.summarize(node(labels=("risk: deep", "ok:opus", "ok:codex")))
    assert dash.approvals_status(row) == ("success", "2/2 approvals: opus, codex")
    row = dash.summarize(node())
    assert dash.approvals_status(row) == ("failure", "0/1 approvals; needs opus")


def test_an_unknown_tier_is_not_approved() -> None:
    """Without a `risk:` label nothing says whether a second model must read the pull
    request. #2198 and #2243 were deep, lost their label run to a description edit, and
    merged on Opus's approval alone."""
    pr = node(labels=("ok:opus",), tiered=False)
    row = dash.summarize(pr)
    assert not row.approved
    assert dash.approvals_status(row) == (
        "failure",
        "1/1 approvals: opus; no `risk:` label, so a second model may be needed",
    )
    assert row.next == "ci"
    assert not dash.auto_merge_owed(pr, row)
    # A label set by hand with a typo names no tier either.
    row = dash.summarize(node(labels=("ok:opus", "risk: Deep")))
    assert not row.approved
    # Before Opus approves, the review is still the next step.
    row = dash.summarize(node(tiered=False))
    assert row.next == "opus"
    assert dash.approvals_status(row)[1].startswith("0/1 approvals; needs opus")


def test_status_is_posted_only_when_it_changes() -> None:
    current = {
        "__typename": "StatusContext",
        "context": "approvals",
        "state": "FAILURE",
        "description": "0/1 approvals; needs opus",
        "createdAt": "2026-11-29T10:00:00Z",
    }
    row = dash.summarize(node(checks=[check("tests"), current]))
    assert dash.status_change(row) is None
    row = dash.summarize(node(labels=("ok:opus",), checks=[check("tests"), current]))
    assert dash.status_change(row) == ("success", "1/1 approvals: opus")
    row = dash.summarize(node(checks=[check("tests")]))
    assert dash.status_change(row) == ("failure", "0/1 approvals; needs opus")


def test_ci_leaves_out_the_approvals_status() -> None:
    current = {
        "__typename": "StatusContext",
        "context": "approvals",
        "state": "FAILURE",
        "description": "x",
        "createdAt": "2026-11-29T10:00:00Z",
    }
    assert dash.summarize(node(checks=[check("tests"), current])).ci == "success"


# --- the title's format ----------------------------------------------------------------


def _titled(title: str, *, status: tuple[str, str] | None = None, **kw) -> dict:
    pr = node(labels=("risk: standard", "ok:opus"), **kw)
    pr["title"] = title
    if status:
        pr["headCommit"]["nodes"][0]["commit"]["status"] = {
            "title": {"state": status[0].upper(), "description": status[1]}
        }
    return pr


def test_a_title_off_the_format_fails_its_own_status_and_waits_for_a_fix() -> None:
    row = dash.summarize(_titled("Read a damaged UDF directory"))
    assert row.next == "fixes"
    assert "⚠ title format" in dash._line(row)
    posts = {n: c for n, _, c in dash.status_posts([row])}
    assert posts["PR title"][0] == "failure"
    assert "[type] Area: what changes" in posts["PR title"][1]
    # The approvals do not depend on it, and its status is not the code's CI.
    assert posts["approvals"][0] == "success"
    failed = {
        "__typename": "StatusContext",
        "context": "PR title",
        "state": "FAILURE",
        "createdAt": "2026-11-29T10:00:00Z",
    }
    pr = _titled("x", checks=[check("tests"), failed])
    assert dash.summarize(pr).ci == "success"
    # Posted once, not on every run.
    row = dash.summarize(_titled("Read a file", status=posts["PR title"]))
    assert dash.title_change(row) is None


def test_a_fixed_title_clears_its_status_and_a_good_one_gets_none() -> None:
    good = "[fix] ISO: read a damaged UDF directory"
    row = dash.summarize(_titled(good, status=("failure", "Start the title with x")))
    assert row.next == "merge"
    change = dash.title_change(row)
    assert change is not None and change[0] == "success"
    assert dash.title_change(dash.summarize(_titled(good, status=change))) is None
    assert dash.title_change(dash.summarize(_titled(good))) is None


def test_a_bot_s_title_is_its_tool_s() -> None:
    pr = _titled("Bump pyo3 from 0.29 to 0.30")
    pr["author"] = {"__typename": "Bot"}
    row = dash.summarize(pr)
    assert row.title_problem is None and row.next == "merge"


def test_the_query_reads_what_the_title_check_needs() -> None:
    assert "author { __typename }" in dash.QUERY
    assert f'title: context(name: "{dash.TITLE_CONTEXT}")' in dash.QUERY


# --- CI, mergeability, stacking ------------------------------------------------------


def test_ci_and_merge_state() -> None:
    row = dash.summarize(
        node(ci="FAILURE", mergeable="CONFLICTING", merge_state="DIRTY")
    )
    assert (row.ci, row.conflict, row.behind) == ("failure", True, False)
    row = dash.summarize(node(ci=None, merge_state="BEHIND"))
    assert (row.ci, row.conflict, row.behind) == ("none", False, True)


def test_the_signal_takes_no_machine() -> None:
    """The signal's job is always skipped: its run still finishes and starts the
    dashboard. While it ran a step, it asked for a machine on every pull request event,
    1,107 times by 15:15 UTC on 2026-12-23, in line with the merge queue's jobs."""
    yaml = pytest.importorskip("yaml")
    workflows = ROOT / ".github" / "workflows"
    signal = yaml.safe_load((workflows / "pr-dashboard-signal.yml").read_text())
    assert [job["if"] for job in signal["jobs"].values()] == [False]
    dashboard = yaml.safe_load((workflows / "pr-dashboard.yml").read_text())
    trigger = dashboard[True]["workflow_run"]
    assert signal["name"] in trigger["workflows"]
    assert trigger["types"] == ["completed"]
    # No condition on the finished run's conclusion, which is "skipped" now.
    assert "workflow_run.conclusion" not in dashboard["jobs"]["dashboard"]["if"]


def test_ci_keeps_the_latest_run_of_each_check_and_ignores_the_signal() -> None:
    checks = [
        check("lint", conclusion="CANCELLED", at="2026-11-29T09:00:00Z"),
        check("lint", conclusion="SUCCESS", at="2026-11-29T10:00:00Z"),
        check("tests", conclusion="SKIPPED"),
        check("Signal the PR dashboard", conclusion=None, status="IN_PROGRESS"),
        {"__typename": "StatusContext", "context": "ext", "state": "SUCCESS"},
    ]
    assert dash.summarize(node(checks=checks)).ci == "success"
    checks[1] = check("lint", conclusion="FAILURE", at="2026-11-29T10:00:00Z")
    assert dash.summarize(node(checks=checks)).ci == "failure"
    checks[1] = check("lint", conclusion=None, status="QUEUED")
    assert dash.summarize(node(checks=checks)).ci == "pending"
    # A queued re-run has no start time yet and still replaces the failed run.
    rerun = [
        check("lint", conclusion="FAILURE"),
        {**check("lint", conclusion=None, status="QUEUED"), "startedAt": None},
    ]
    assert dash.summarize(node(checks=rerun)).ci == "pending"
    only_neutral = [check("lint", conclusion="CANCELLED")]
    assert dash.summarize(node(checks=only_neutral)).ci == "none"


WHEEL_LEGS = (
    "wheels / macOS arm64",
    "wheels / macOS x86_64",
    "wheels / Windows x86_64",
)
PYTHON_LEGS = ("python.org 3.11 / macOS", "python.org 3.14 / Windows")


@pytest.mark.parametrize("legs", [WHEEL_LEGS, PYTHON_LEGS])
def test_mac_legs_a_stacked_run_left_out_are_owed_once_the_base_is_main(
    legs: tuple[str, ...],
) -> None:
    """A stacked pull request's run has no macOS legs. When its base becomes main, the
    head keeps that run's green checks until the new run's macOS legs report, so they
    alone must not read as green."""
    macs = [n for n in legs if "macOS" in n]
    rest = [check(n) for n in legs if n not in macs]
    assert dash.summarize(node(checks=rest)).ci == "pending"
    assert dash.summarize(node(checks=rest, base="lower")).ci == "success"
    assert dash.summarize(node(checks=rest + [check(n) for n in macs])).ci == "success"
    # Each leg that did not report is owed, and a cancelled one never ran.
    for mac in macs:
        others = rest + [check(n) for n in macs if n != mac]
        assert dash.summarize(node(checks=others)).ci == "pending"
        cancelled = [*others, check(mac, conclusion="CANCELLED")]
        assert dash.summarize(node(checks=cancelled)).ci == "pending"
        failed = [*others, check(mac, conclusion="FAILURE")]
        assert dash.summarize(node(checks=failed)).ci == "failure"


def test_owed_mac_legs_keep_a_pull_request_out_of_the_queue() -> None:
    ok = {
        "labels": ("risk: light", "ok:opus"),
        "comments": [marker(1, SHAS[-1], "approved")],
    }
    stacked = [check(n) for n in WHEEL_LEGS if "macOS" not in n]
    pr = node(**ok, checks=stacked)
    assert dash.next_step(pr, dash.summarize(pr)) == "ci"
    assert not dash.auto_merge_owed(pr, dash.summarize(pr))
    assert "| ⏳ no macOS run |" in dash.render([dash.summarize(pr)], "now")
    pr = node(**ok, checks=[check(n) for n in WHEEL_LEGS])
    assert "no macOS run" not in dash.render([dash.summarize(pr)], "now")
    assert dash.auto_merge_owed(pr, dash.summarize(pr))


def test_mac_legs_are_not_owed_when_the_rollup_may_leave_some_out() -> None:
    """The query reads 100 checks. On a head with more, a macOS leg can be missing from
    the answer although it ran, which would hold the pull request for good."""
    checks = [check("wheels / Windows x86_64")]
    checks += [check(f"other {i}") for i in range(dash.ROLLUP_LIMIT - 1)]
    assert dash.summarize(node(checks=checks)).ci == "success"
    assert dash.summarize(node(checks=checks[:-1])).ci == "pending"
    assert f"contexts(first: {dash.ROLLUP_LIMIT})" in dash.QUERY


def test_the_mac_legs_are_named_as_the_workflows_name_them() -> None:
    text = "".join(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        for name in ("speedups-publish.yml", "python-distributions.yml")
    )
    assert "name: wheels / ${{ matrix.name }}" in text
    for leg, macs in dash.MAC_LEGS.items():
        for name in (leg, *macs):
            assert f'"{name.removeprefix("wheels / ")}"' in text, name


def test_stacked_on_names_the_base_pr() -> None:
    rows = dash.summarize_all(
        [node(1, head="base-branch"), node(2, base="base-branch"), node(3, base="gone")]
    )
    stacked = {r.number: r.stacked_on for r in rows}
    assert stacked == {1: "", 2: "#1", 3: "`gone`"}


# --- waiting on the maintainer -------------------------------------------------------


def test_waits_on_the_maintainer_for_a_review_request_or_a_decision() -> None:
    assert dash.summarize(node(requested=("davitf",))).waits == ["review"]
    assert dash.summarize(node(labels=("needs-decision",))).waits == ["decision"]
    assert dash.summarize(node(requested=("someone",))).waits == []


def test_maintainer_merge_waits_only_once_ready() -> None:
    ready = node(
        labels=("merge: maintainer", "ok:opus"), comments=[marker(1, SHAS[4], "clean")]
    )
    assert dash.summarize(ready).waits == ["merge"]
    red = node(
        labels=("merge: maintainer", "ok:opus"),
        comments=[marker(1, SHAS[4], "clean")],
        ci="FAILURE",
    )
    assert dash.summarize(red).waits == []
    assert dash.summarize(red).maintainer_merges


# --- rendering -----------------------------------------------------------------------


def test_render_puts_maintainer_rows_first_and_escapes_titles() -> None:
    a = node(1, requested=("davitf",))
    a["title"] = "Fix | pipes"
    b = node(2, draft=True)
    text = dash.render(dash.summarize_all([b, a]), "2026-11-30 10:00 UTC")
    assert dash.MARKER in text
    assert (
        text.index("Waiting on the maintainer")
        < text.index("#1")
        < text.index("Everything else")
    )
    assert text.index("Everything else") < text.index("#2")
    assert "Fix \\| pipes" in text
    assert "draft" in text


def test_same_content_ignores_the_timestamp() -> None:
    rows = dash.summarize_all([node(1)])
    old = dash.render(rows, "2026-11-30 10:00 UTC")
    new = dash.render(rows, "2026-11-30 10:30 UTC")
    assert old != new
    assert dash.same_content(old, new)
    assert not dash.same_content(old, dash.render(dash.summarize_all([node(2)]), "x"))


def test_label_sync_failures_do_not_stop_the_run(monkeypatch) -> None:
    """Both failures are reported; a failed removal counts as applied, a failed add not."""
    import subprocess

    def failing(*args: str, stdin: str | None = None) -> str:
        raise subprocess.CalledProcessError(1, ["gh", *args])

    monkeypatch.setattr(dash, "_gh", failing)
    applied, errors = dash.sync_labels(
        "o/r", 7, [("remove", "ok:codex"), ("add", "ok:antigravity")]
    )
    assert applied == [("remove", "ok:codex")]
    assert len(errors) == 2
    assert "remove ok:codex" in errors[0] and "add ok:antigravity" in errors[1]


def test_the_review_window_matches_the_query() -> None:
    assert f"reviews(last: {dash.REVIEW_WINDOW})" in dash.QUERY


def test_label_events_come_from_rest_every_page(monkeypatch) -> None:
    """2026-12-16: on #2122 the GraphQL query (20 pull requests a page) returned none of
    its 63 label events, and on #2098 24 of 41, `filteredCount` agreeing; the same query
    5 a page returned them all. With the stale label's event missing, the dashboard took
    `cold-review: codex` for one just put on and kept it, and the Codex script refused
    it. So the events come from REST, every page, for each pull request."""
    assert "timelineItems" not in dash.QUERY
    pr = {"number": 7, "title": "x"}
    graphql = {
        "data": {
            "repository": {
                "pullRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [pr],
                }
            }
        }
    }
    churn = [
        {
            "event": "labeled",
            "created_at": "2026-12-16T00:00:00Z",
            "label": {"name": f"next: {i}"},
            "actor": {"login": "github-actions[bot]"},
        }
        for i in range(dash.EVENTS_PAGE)
    ]
    last = [
        {"event": "commented", "created_at": "2026-12-16T00:30:00Z"},
        {
            "event": "unlabeled",
            "created_at": "2026-12-16T01:00:00Z",
            "label": {"name": "cold-review: codex"},
            "actor": {"login": "davitf"},
        },
    ]
    pages = {1: churn, 2: last}
    calls = []

    def gh(*args: str, stdin: str | None = None) -> str:
        calls.append(args)
        if args[1] == "graphql":
            return json.dumps(graphql)
        assert args[1].startswith("repos/o/r/issues/7/events?")
        return json.dumps(pages[int(args[1].rsplit("page=", 1)[1])])

    monkeypatch.setattr(dash, "_gh", gh)
    (got,) = dash.fetch("o/r")
    events = got["timelineItems"]["nodes"]
    assert len(events) == dash.EVENTS_PAGE + 1
    assert events[-1] == {
        "__typename": "UnlabeledEvent",
        "createdAt": "2026-12-16T01:00:00Z",
        "label": {"name": "cold-review: codex"},
        "actor": {"login": "davitf"},
    }
    assert len(calls) == 3


CODEX_READY = "cold-review: codex"
AG_READY = "cold-review: antigravity"


def test_the_cold_review_queue_lists_each_model_s_labelled_prs() -> None:
    codex = node(1, labels=("risk: deep", "ok:opus", CODEX_READY))
    both = node(2, labels=("risk: deep", "ok:opus", CODEX_READY, AG_READY))
    unlabelled = node(3, labels=("risk: deep", "ok:opus"))
    rows = dash.summarize_all([codex, both, unlabelled])
    queue = dash.cold_review_queue(rows)
    assert {m: [r.number for r in q] for m, q in queue.items()} == {
        "codex": [1, 2],
        "antigravity": [2],
    }
    text = dash.render(rows, "x")
    assert "## Cold review queue (2)" in text
    assert "batch_cold_review.py" in text  # the paste prompt


def test_a_push_after_the_ready_label_takes_it_off() -> None:
    """The label means "this head is ready": a commit after it went on (the node's
    commits are dated 11-20 to 11-24) makes it stale."""
    stale = node(labels=(CODEX_READY,), labeled=[(CODEX_READY, "2026-11-23T12:00:00Z")])
    assert dash.label_changes(stale) == [("remove", CODEX_READY)]
    fresh = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[4])],
        labeled=[(CODEX_READY, "2026-11-25T00:00:00Z")],
    )
    assert dash.label_changes(fresh) == []


def test_a_ready_label_whose_event_is_not_visible_yet_stays() -> None:
    """2026-12-14: `cold-review: codex` put on 2089, 2091, 2094, 2095 and 2097 came off
    within a minute, three times, with no reason a rebuild from REST data could find.
    A label the labels list shows but whose `LabeledEvent` the timeline does not (yet)
    show is new, not stale, so it stays.

    That was the GraphQL query leaving events out (see
    `test_label_events_come_from_rest_every_page`); the events now come whole from
    REST, which can still lag a second behind the labels list."""
    ready = {
        "labels": ("risk: deep", "ok:opus", CODEX_READY),
        "comments": [OPUS_OK, proof_marker(SHAS[4])],
    }
    assert dash.label_changes(node(**ready)) == []
    # However many events, a missing one is a new one: no window hides an old one.
    churn = [(f"next: {i}", "2026-11-19T00:00:00Z") for i in range(150)]
    assert dash.label_changes(node(**ready, labeled=churn)) == []


def test_the_dashboard_queues_a_ready_first_read_for_codex() -> None:
    """2026-12-14: nine pull requests sat at `next: cold-review` and neither model's
    queue showed them, since nobody put a first-read label on."""
    ready = {
        "labels": ("risk: deep", "ok:opus"),
        "comments": [OPUS_OK, proof_marker(SHAS[4])],
    }
    assert dash.label_changes(node(**ready)) == [("add", CODEX_READY)]
    # Not ready: no proof pass, or a round queued, or not deep.
    assert dash.label_changes(node(labels=ready["labels"], comments=[OPUS_OK])) == []
    queued = {**ready, "labels": ("risk: deep", "ok:opus", "review")}
    assert dash.label_changes(node(**queued)) == []
    standard = {**ready, "labels": ("risk: standard", "ok:opus")}
    assert dash.label_changes(node(**standard)) == []
    # The implementer chose Antigravity: left alone.
    ag = {**ready, "labels": ("risk: deep", "ok:opus", AG_READY)}
    assert dash.label_changes(node(**ag)) == []
    # A person took a ready label off: their choice stands.
    taken = node(**ready, unlabeled=[(CODEX_READY, "2026-11-26T00:00:00Z")])
    assert dash.label_changes(taken) == []
    # Taken off, the removal not visible yet (K3 on #2115; fails if the
    # `on > off_all` guard is dropped).
    lag = node(**ready, labeled=[(CODEX_READY, "2026-11-26T00:00:00Z")])
    assert dash.label_changes(lag) == []
    # Every event is read, so many of them hide no removal.
    churn = [(f"next: {i}", "2026-11-26T00:00:00Z") for i in range(150)]
    assert dash.label_changes(node(**ready, labeled=churn)) == [("add", CODEX_READY)]
    # The dashboard's own removal does not count as a choice.
    own = node(
        **ready,
        labeled=[(CODEX_READY, "2026-11-25T01:00:00Z")],
        unlabeled=[(CODEX_READY, "2026-11-25T02:00:00Z", "github-actions")],
    )
    assert dash.label_changes(own) == [("add", CODEX_READY)]
    # Already read by a second model: the recheck rule decides, not this one.
    read = node(
        **ready,
        reviews=[
            review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-26T00:00:00Z")
        ],
    )
    assert ("add", CODEX_READY) not in dash.label_changes(read)


def test_a_removal_not_visible_yet_is_not_undone() -> None:
    """K1 on #2112: the mirror case, a label just taken off whose `UnlabeledEvent` the
    timeline does not show yet. Neither the approval's `ok:` label nor an owed recheck
    label goes back on."""
    ok = node(
        reviews=[review("Codex", "✅ Approve", SHAS[4], "2026-11-29T00:00:00Z")],
        labeled=[("ok:codex", "2026-11-29T00:01:00Z")],
    )
    assert dash.label_changes(ok) == []
    owed = _owed(labeled=[(CODEX_READY, "2026-11-27T01:00:00Z")])
    assert dash.label_changes(owed) == []
    # An `ok:` label just put on, its event not visible yet, stays on.
    fresh = node(
        labels=("ok:codex",),
        reviews=[
            review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-29T00:00:00Z")
        ],
    )
    assert dash.label_changes(fresh) == []
    # The stale `ok:` label comes off after a later review that does not approve,
    # however many events come before it.
    churn = [(f"next: {i}", "2026-11-28T00:00:00Z") for i in range(150)]
    stale = node(
        labels=("ok:codex",),
        reviews=[
            review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-29T00:00:00Z")
        ],
        labeled=[*churn, ("ok:codex", "2026-11-28T12:00:00Z")],
    )
    assert dash.label_changes(stale) == [("remove", "ok:codex")]


def test_the_model_s_review_after_the_ready_label_takes_it_off() -> None:
    """Backstop for a review posted without `gh`, where the script cannot take it off."""
    reviews = [review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-26T00:00:00Z")]
    done = node(
        labels=(CODEX_READY,),
        reviews=reviews,
        labeled=[(CODEX_READY, "2026-11-25T00:00:00Z")],
    )
    assert dash.label_changes(done) == [("remove", CODEX_READY)]
    # Another model's review leaves it on.
    reviews = [
        review("Antigravity", "🔄 Request Changes", SHAS[4], "2026-11-26T00:00:00Z")
    ]
    other = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[4])],
        reviews=reviews,
        labeled=[(CODEX_READY, "2026-11-25T00:00:00Z")],
    )
    assert dash.label_changes(other) == []


def test_after_three_rounds_the_label_comes_off_and_the_maintainer_decides() -> None:
    rounds = [
        review("Codex", "🔄 Request Changes", SHAS[4], f"2026-11-2{n}T00:00:00Z")
        for n in (1, 2, 3)
    ]
    spent = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        reviews=rounds,
        labeled=[(CODEX_READY, "2026-11-25T00:00:00Z")],
    )
    assert dash.label_changes(spent) == [("remove", CODEX_READY)]
    row = dash.summarize(node(labels=("risk: deep", "ok:opus"), reviews=rounds))
    assert "rounds" in row.waits
    # Two rounds: one recheck is still automatic.
    row = dash.summarize(node(labels=("risk: deep", "ok:opus"), reviews=rounds[:2]))
    assert "rounds" not in row.waits


def test_a_label_with_a_space_is_quoted_in_the_removal_path(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(dash, "_gh", lambda *a, stdin=None: calls.append(a) or "")
    dash.sync_labels("o/r", 7, [("remove", CODEX_READY)])
    assert calls == [
        (
            "api",
            "--method",
            "DELETE",
            "repos/o/r/issues/7/labels/cold-review%3A%20codex",
        )
    ]


def _recheck(*, approved_at: str | None, sha: str = SHAS[4], label_at: str) -> dict:
    """Codex reviewed on 11-26; its findings were fixed in the last commit (dated
    11-24 by the fixture, as an amended commit can be). The label went on at
    `label_at`."""
    comments = []
    if approved_at is not None:
        comments.append({**marker(3, sha, "approved"), "createdAt": approved_at})
    return node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        reviews=[
            review("Codex", "🔄 Request Changes", SHAS[3], "2026-11-26T00:00:00Z")
        ],
        comments=comments,
        labeled=[(CODEX_READY, label_at)],
    )


def test_a_recheck_label_put_on_after_opus_re_approved_stays() -> None:
    pr = _recheck(approved_at="2026-11-27T00:00:00Z", label_at="2026-11-27T01:00:00Z")
    assert dash.label_changes(pr) == []


def test_a_recheck_label_put_on_before_opus_re_approved_comes_off() -> None:
    """The maintainer's rule: the recheck label goes on only once Opus has approved
    the fixes. Put on earlier, it comes off, and the implementer puts it on again."""
    early = _recheck(
        approved_at="2026-11-27T02:00:00Z", label_at="2026-11-27T01:00:00Z"
    )
    assert dash.label_changes(early) == [("remove", CODEX_READY)]
    # No Opus round since the model's review at all.
    none = _recheck(approved_at=None, label_at="2026-11-27T01:00:00Z")
    assert dash.label_changes(none) == [("remove", CODEX_READY)]
    # Only an approval from before the model's review.
    old = _recheck(approved_at="2026-11-25T12:00:00Z", label_at="2026-11-27T01:00:00Z")
    assert dash.label_changes(old) == [("remove", CODEX_READY)]


def test_a_conditional_approval_s_fixes_need_no_new_round_before_the_recheck() -> None:
    """A conditional verdict on an older commit, its fixes pushed as the head: the loop
    needs no new round, so the label put on after the fixes stays, as
    `batch_cold_review.opus_approved_since` (order, not commit) also accepts."""
    pr = _recheck(
        approved_at="2026-11-27T00:00:00Z", sha=SHAS[3], label_at="2026-11-27T01:00:00Z"
    )
    pr["comments"]["nodes"][0]["body"] = pr["comments"]["nodes"][0]["body"].replace(
        "verdict=approved", "verdict=conditional"
    )
    assert dash.label_changes(pr) == []


def _owed(**kw) -> dict:
    """Codex reviewed SHAS[3] on 11-26 with findings; the fixes are the head, and Opus
    approved them on 11-27. Nobody has put the recheck label on yet (#2075)."""
    args: dict = {
        "labels": ("risk: deep", "ok:opus"),
        "reviews": [
            review("Codex", "🔄 Request Changes", SHAS[3], "2026-11-26T00:00:00Z")
        ],
        "comments": [opus_round(3, SHAS[4], "approved", "2026-11-27T00:00:00Z")],
    }
    args.update(kw)
    return node(**args)


def test_the_dashboard_puts_an_owed_recheck_label_on() -> None:
    """Once Opus has approved the fixes of a second model's findings, the recheck goes
    to the same model, so the dashboard puts its label on rather than wait for the
    implementer. The label it puts on survives its own next run."""
    pr = _owed()
    assert dash.label_changes(pr) == [("add", CODEX_READY)]
    after = _owed(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        labeled=[(CODEX_READY, "2026-11-27T01:00:00Z")],
    )
    assert dash.label_changes(after) == []


def test_no_recheck_label_before_opus_approves_the_fixes() -> None:
    # Opus has not approved since the model's review.
    old = opus_round(2, SHAS[3], "approved", "2026-11-25T00:00:00Z")
    assert dash.label_changes(_owed(comments=[old])) == []
    # A round is queued.
    assert dash.label_changes(_owed(labels=("risk: deep", "ok:opus", "review"))) == []
    # Opus approval taken off after a significant change.
    assert dash.label_changes(_owed(labels=("risk: deep",))) == []


def test_no_recheck_label_when_none_is_owed() -> None:
    # The model approved: nothing to recheck.
    ok = [review("Codex", "✅ Approve", SHAS[3], "2026-11-26T00:00:00Z")]
    assert ("add", CODEX_READY) not in dash.label_changes(_owed(reviews=ok))
    # Three rounds spent: the maintainer decides.
    spent = [
        review("Codex", "🔄 Request Changes", SHAS[3], f"2026-11-2{n}T00:00:00Z")
        for n in (4, 5, 6)
    ]
    assert dash.label_changes(_owed(reviews=spent)) == []
    # Not deep, or waived, swept or left to a sweep.
    assert dash.label_changes(_owed(labels=("risk: standard", "ok:opus"))) == []
    for extra in (dash.WAIVER_LABEL, dash.SWEEP_LABEL, dash.SWEPT_LABEL):
        assert dash.label_changes(_owed(labels=("risk: deep", "ok:opus", extra))) == []
    # No second model has read it: the first read's model is the implementer's choice.
    assert dash.label_changes(_owed(reviews=[])) == []
    # Someone took the label off after Opus approved: that decision stands.
    taken = _owed(unlabeled=[(CODEX_READY, "2026-11-27T02:00:00Z")])
    assert dash.label_changes(taken) == []


def test_the_dashboard_s_own_removal_does_not_block_the_recheck_label() -> None:
    """K1 on #2108: Opus approves with a condition, the implementer pushes its fixes.
    The dashboard waits for them, and when a commit still lands after its label, its
    own stale-commit removal is no one's decision: the label goes back on."""
    cond = opus_round(3, SHAS[3], "conditional", "2026-11-27T00:00:00Z")
    # The conditional's fixes are not pushed yet: the head is still what Opus read.
    waiting = _owed(comments=[cond], commits=SHAS[:4])
    assert dash.label_changes(waiting) == []
    # ... and the next step says so (K3): the implementer, not the model.
    proof = proof_marker(SHAS[1], "2026-11-21T12:00:00Z")
    pending = _owed(comments=[proof, cond], commits=SHAS[:4])
    assert dash.summarize_all([pending])[0].next == "fixes"
    assert dash.summarize_all([_owed(comments=[proof, cond])])[0].next == "codex"
    # Pushed (the head moved past what Opus read): the label goes on.
    assert dash.label_changes(_owed(comments=[cond])) == [("add", CODEX_READY)]
    # The dashboard took it off after a later commit: it goes back on.
    own = _owed(
        comments=[cond],
        labeled=[(CODEX_READY, "2026-11-27T01:00:00Z")],
        unlabeled=[(CODEX_READY, "2026-11-27T02:05:00Z", "github-actions")],
    )
    assert dash.label_changes(own) == [("add", CODEX_READY)]


def test_a_description_only_condition_counts_as_done_once_edited() -> None:
    """#2147: Opus's only condition was a PR-description edit, which moves no commit,
    so the head stayed the commit Opus read and the PR sat at `next: fixes`. A
    description edited after the round, with no review thread open, is the fix."""
    cond = opus_round(3, SHAS[3], "conditional", "2026-11-27T00:00:00Z")
    proof = proof_marker(SHAS[1], "2026-11-21T12:00:00Z")

    def pending(**kw) -> dict:
        return _owed(comments=[proof, cond], commits=SHAS[:4], **kw)

    edited = pending()
    edited["lastEditedAt"] = "2026-11-27T01:00:00Z"
    assert dash.summarize_all([edited])[0].next == "codex"
    assert dash.label_changes(edited) == [("add", CODEX_READY)]
    # Edited before the round: not the conditional's fix.
    early = pending()
    early["lastEditedAt"] = "2026-11-26T12:00:00Z"
    assert dash.summarize_all([early])[0].next == "fixes"
    assert dash.label_changes(early) == []
    # Edited, but a review thread is still open: some fix is still to come.
    open_thread = pending(threads=(True, False))
    open_thread["lastEditedAt"] = "2026-11-27T01:00:00Z"
    assert dash.label_changes(open_thread) == []
    assert dash.summarize_all([open_thread])[0].next == "fixes"


def test_the_query_reads_when_the_description_was_edited() -> None:
    assert "lastEditedAt" in dash.QUERY


def test_many_label_events_do_not_stop_the_recheck_label() -> None:
    """Every label event is read (`test_label_events_come_from_rest_every_page`), so
    many of them hide no person's removal: the owed label goes on."""
    churn = [(f"next: {i}", "2026-11-28T00:00:00Z") for i in range(150)]
    assert dash.label_changes(_owed(labeled=churn)) == [("add", CODEX_READY)]


def test_the_recheck_label_goes_to_the_model_that_read_last() -> None:
    reviews = [
        review("Antigravity", "🔄 Request Changes", SHAS[2], "2026-11-25T12:00:00Z"),
        review("Codex", "🔄 Request Changes", SHAS[3], "2026-11-26T00:00:00Z"),
    ]
    assert dash.label_changes(_owed(reviews=reviews)) == [("add", CODEX_READY)]


def test_the_query_reads_when_each_round_marker_was_posted() -> None:
    assert (
        "comments(last: 100) { nodes { author { login } body createdAt } }"
        in dash.QUERY
    )


# --- the ready label's prerequisites ---------------------------------------------------


def proof_marker(sha: str, at: str = "2026-11-25T06:00:00Z") -> dict:
    """The proof-pass workflow's closing comment (`proof-pass.yml`)."""
    return {
        "author": {"login": "github-actions"},
        "body": f"<!-- archivey-proof-pass sha={sha} -->\n**Proof pass finished**",
        "createdAt": at,
    }


def opus_round(n: int, sha: str, verdict: str, at: str) -> dict:
    return {**marker(n, sha, verdict), "createdAt": at}


#: Opus approved the head on 11-25, after the last commit (dated 11-24 by `node`).
OPUS_OK = opus_round(1, SHAS[4], "approved", "2026-11-25T00:00:00Z")


def test_a_first_read_label_before_the_proof_pass_comes_off() -> None:
    """#1986: `cold-review: codex` went on after Opus approved and before the proof
    pass, so Codex would have read code the proof pass had not checked."""
    early = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK],
        labeled=[(CODEX_READY, "2026-11-25T01:00:00Z")],
    )
    assert dash.label_changes(early) == [("remove", CODEX_READY)]
    # A pass that did not finish is not a pass.
    attempt = {
        "author": {"login": "github-actions"},
        "body": f"<!-- archivey-proof-pass-attempt sha={SHAS[4]} -->\nDid not finish",
        "createdAt": "2026-11-25T00:30:00Z",
    }
    early["comments"]["nodes"].append(attempt)
    assert dash.label_changes(early) == [("remove", CODEX_READY)]


def test_a_first_read_label_after_a_clean_proof_pass_stays() -> None:
    """Nothing pushed since the proof pass read the head: it found nothing to fix."""
    ready = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[4])],
        labeled=[(CODEX_READY, "2026-11-25T07:00:00Z")],
    )
    assert dash.label_changes(ready) == []
    # The pass read the head and left a thread open: its findings are not fixed yet.
    unfixed = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[4])],
        labeled=[(CODEX_READY, "2026-11-25T07:00:00Z")],
        threads=(False,),
    )
    assert dash.label_changes(unfixed) == [("remove", CODEX_READY)]


def test_proof_fixes_need_opus_s_approval_before_the_first_read() -> None:
    """The proof pass read SHAS[3]; its fixes are SHAS[4]. Only an Opus approval after
    the pass settles them."""
    unsettled = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[3], "2026-11-25T06:00:00Z")],
        labeled=[(CODEX_READY, "2026-11-25T07:00:00Z")],
    )
    assert dash.label_changes(unsettled) == [("remove", CODEX_READY)]
    settled = node(
        labels=("risk: deep", "ok:opus", CODEX_READY),
        comments=[
            OPUS_OK,
            proof_marker(SHAS[3], "2026-11-25T06:00:00Z"),
            opus_round(2, SHAS[4], "approved", "2026-11-25T08:00:00Z"),
        ],
        labeled=[(CODEX_READY, "2026-11-25T09:00:00Z")],
    )
    assert dash.label_changes(settled) == []


def test_a_ready_label_without_ok_opus_or_on_a_sweep_pr_comes_off() -> None:
    """The same guards `batch_cold_review.select_reason` applies before it picks one."""
    base = {
        "comments": [OPUS_OK, proof_marker(SHAS[4])],
        "labeled": [(CODEX_READY, "2026-11-25T07:00:00Z")],
    }
    for labels in [
        ("risk: deep", CODEX_READY),
        ("risk: deep", "ok:opus", dash.SWEEP_LABEL, CODEX_READY),
        ("risk: deep", "ok:opus", dash.SWEPT_LABEL, CODEX_READY),
        ("risk: deep", "ok:opus", dash.WAIVER_LABEL, CODEX_READY),
        ("risk: deep", "ok:opus", "ok:antigravity", CODEX_READY),
        ("risk: standard", "ok:opus", CODEX_READY),
    ]:
        assert dash.label_changes(node(labels=labels, **base)) == [
            ("remove", CODEX_READY)
        ], labels


# --- the next step -------------------------------------------------------------------


def next_of(**kw) -> str | None:
    return dash.summarize(node(**kw)).next


def test_next_is_opus_until_the_loop_approves() -> None:
    # No round yet: the implementer adds `review`.
    assert next_of(labels=("risk: standard",)) == "opus"
    # A round is queued.
    assert next_of(labels=("risk: standard", "review")) == "opus"
    # The last round asked for changes and nothing was pushed since: fixing.
    findings = opus_round(1, SHAS[4], "findings", "2026-11-25T00:00:00Z")
    assert next_of(labels=("risk: standard",), comments=[findings]) == "fixes"
    # Fixes pushed since the round read SHAS[3]: the next round.
    findings = opus_round(1, SHAS[3], "findings", "2026-11-25T00:00:00Z")
    assert next_of(labels=("risk: standard",), comments=[findings]) == "opus"
    # The implementer took `ok:opus` off after a significant change.
    assert next_of(labels=("risk: standard",), comments=[OPUS_OK]) == "opus"
    # The gate refuses an agent's round past its cap: the maintainer decides.
    spent = [
        opus_round(n, SHAS[3], "findings", f"2026-11-25T0{n}:00:00Z")
        for n in range(1, 6)
    ]
    assert next_of(labels=("risk: standard",), comments=spent) == "maintainer"
    assert next_of(labels=("risk: standard",), comments=spent[:4]) == "opus"


def test_next_on_a_deep_pr_goes_proof_then_a_second_model() -> None:
    deep = ("risk: deep", "ok:opus")
    assert next_of(labels=deep, comments=[OPUS_OK]) == "proof"
    assert next_of(labels=(*deep, "proof"), comments=[OPUS_OK]) == "proof"
    # The proof pass read SHAS[3] and its fixes were pushed: Opus reads them.
    unsettled = [OPUS_OK, proof_marker(SHAS[3])]
    assert next_of(labels=deep, comments=unsettled) == "opus"
    # Five rounds before the proof pass belong to the last phase: Opus reads the fixes.
    # Once the agents' share of the ceiling is spent, only the maintainer's `review`
    # starts it.
    used = [
        opus_round(n, SHAS[2], "approved", f"2026-11-24T{n:02d}:00:00Z")
        for n in range(1, dash.LOOP_AGENT_TOTAL + 1)
    ]
    five = used[: dash.LOOP_AGENT_ROUNDS]
    assert next_of(labels=deep, comments=[*five, proof_marker(SHAS[3])]) == "opus"
    assert next_of(labels=deep, comments=[*used, proof_marker(SHAS[3])]) == (
        "maintainer"
    )
    assert next_of(labels=deep, comments=[*used[:-1], proof_marker(SHAS[3])]) == "opus"
    # The proof pass read the head and nothing has been pushed: with its threads open
    # the implementer is fixing them; with none, the first cold read is next.
    clean = [OPUS_OK, proof_marker(SHAS[4])]
    assert next_of(labels=deep, comments=clean, threads=(False,)) == "fixes"
    assert next_of(labels=deep, comments=clean, threads=(True,)) == "cold-review"
    assert next_of(labels=(*deep, CODEX_READY), comments=clean) == "codex"
    assert next_of(labels=(*deep, AG_READY), comments=clean) == "antigravity"
    # Left to the sweep or waived: Opus is enough.
    assert next_of(labels=(*deep, dash.SWEEP_LABEL), comments=[OPUS_OK]) == "merge"


def test_next_after_a_second_model_s_findings() -> None:
    deep = ("risk: deep", "ok:opus")
    codex = review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-26T00:00:00Z")
    proof = proof_marker(SHAS[4])
    # Nothing pushed since Codex read the head: fixing.
    assert next_of(labels=deep, comments=[OPUS_OK, proof], reviews=[codex]) == "fixes"
    # Codex read SHAS[3], fixes pushed, Opus has not approved them yet.
    codex3 = review("Codex", "🔄 Request Changes", SHAS[3], "2026-11-26T00:00:00Z")
    assert next_of(labels=deep, comments=[OPUS_OK, proof], reviews=[codex3]) == "opus"
    # Opus approved the fixes: Codex's recheck.
    again = opus_round(2, SHAS[4], "approved", "2026-11-27T00:00:00Z")
    assert (
        next_of(labels=deep, comments=[OPUS_OK, proof, again], reviews=[codex3])
        == "codex"
    )
    # Three rounds spent: the maintainer decides.
    spent = [
        review("Codex", "🔄 Request Changes", SHAS[4], f"2026-11-2{n}T00:00:00Z")
        for n in (6, 7, 8)
    ]
    assert next_of(labels=deep, comments=[OPUS_OK, proof], reviews=spent) == (
        "maintainer"
    )
    # Fixes pushed after Codex read SHAS[3], but the loop's agent rounds are spent:
    # only the maintainer's `review` label runs the Opus round the recheck waits on
    # (#2102 sat at `next: opus` with nothing able to start it).
    # (Per review phase: five rounds before Codex's review do not spend it; the
    # agents' share of the ceiling does.)
    used = [
        opus_round(n, SHAS[2], "approved", f"2026-11-24T{n:02d}:00:00Z")
        for n in range(1, dash.LOOP_AGENT_TOTAL + 1)
    ]
    five = used[: dash.LOOP_AGENT_ROUNDS]
    assert next_of(labels=deep, comments=[*five, proof], reviews=[codex3]) == "opus"
    assert (
        next_of(labels=deep, comments=[*used, proof], reviews=[codex3]) == "maintainer"
    )
    assert (
        next_of(labels=deep, comments=[*used[:-1], proof], reviews=[codex3]) == "opus"
    )


def test_next_once_approved_is_ci_then_merge() -> None:
    ok = {"labels": ("risk: standard", "ok:opus"), "comments": [OPUS_OK]}
    assert next_of(**ok) == "merge"
    assert next_of(**ok, ci="FAILURE") == "ci"
    assert next_of(**ok, ci="PENDING") == "ci"
    # Threads left open block the merge: the implementer resolves or answers them.
    assert next_of(**ok, threads=(False,)) == "fixes"
    maintainer = {
        "labels": ("risk: standard", "ok:opus", "merge: maintainer"),
        "comments": [OPUS_OK],
    }
    assert next_of(**maintainer) == "maintainer"


def test_next_puts_the_maintainer_and_conflicts_first() -> None:
    assert next_of(labels=("risk: standard", "needs-decision")) == "maintainer"
    assert next_of(labels=("risk: standard",), requested=("davitf",)) == "maintainer"
    assert next_of(labels=("risk: standard", "review"), mergeable="CONFLICTING") == (
        "fixes"
    )


def test_drafts_hubs_and_never_merge_prs_get_no_next_step() -> None:
    assert next_of(draft=True) is None
    assert next_of(labels=("no-review",)) is None
    pr = node()
    pr["title"] = "Sweep hub (never merge)"
    assert dash.summarize(pr).next is None


def test_next_label_changes_keep_exactly_one_next_label() -> None:
    pr = node(labels=("risk: standard", "next: proof", "next: ci"))
    row = dash.summarize(pr)
    assert row.next == "opus"
    assert dash.next_label_changes(pr, row) == [
        ("remove", "next: ci"),
        ("remove", "next: proof"),
        ("add", "next: opus"),
    ]
    pr = node(labels=("risk: standard", "next: opus"))
    assert dash.next_label_changes(pr, dash.summarize(pr)) == []
    draft = node(labels=("next: opus",), draft=True)
    assert dash.next_label_changes(draft, dash.summarize(draft)) == [
        ("remove", "next: opus")
    ]


def test_every_next_step_has_a_label_description() -> None:
    for step in (
        "opus",
        "proof",
        "cold-review",
        "codex",
        "antigravity",
        "fixes",
        "ci",
        "maintainer",
        "merge",
    ):
        assert step in dash.NEXT_STEPS


def test_render_shows_the_next_step() -> None:
    text = dash.render(dash.summarize_all([node(1, labels=("risk: standard",))]), "x")
    assert "| Next |" in text
    assert "`opus`" in text


# --- who is on it now ------------------------------------------------------------------

NOW = "2026-11-25T12:00:00Z"


def test_a_working_label_shows_its_role_and_age() -> None:
    pr = node(
        labels=("risk: standard", "working: fixes"),
        labeled=[("working: fixes", "2026-11-25T11:20:00Z")],
    )
    row = dash.summarize(pr, now=NOW)
    assert [(w.role, w.minutes, w.stale) for w in row.working] == [("fixes", 40, False)]
    assert "fixes 40m" in dash._line(row)


def test_a_marker_older_than_its_role_allows_is_stale() -> None:
    pr = node(
        labels=("risk: deep", "working: codex"),
        labeled=[("working: codex", "2026-11-25T08:00:00Z")],
    )
    row = dash.summarize(pr, now=NOW)
    assert row.working[0].stale
    text = dash.render([row], "x")
    assert "codex 4h ⚠" in text
    assert "## Stale markers (1)" in text


def test_a_fixes_marker_makes_the_next_step_fixes() -> None:
    """A push of half the fixes shows `opus` by commits alone; the marker says the
    implementer is still on it."""
    half = opus_round(1, SHAS[3], "findings", "2026-11-25T00:00:00Z")
    pr = node(
        labels=("risk: standard", "working: fixes"),
        comments=[half],
        labeled=[("working: fixes", "2026-11-25T11:00:00Z")],
    )
    assert dash.summarize(pr, now=NOW).next == "fixes"
    # A stale marker no longer speaks for anyone.
    pr = node(
        labels=("risk: standard", "working: fixes"),
        comments=[half],
        labeled=[("working: fixes", "2026-11-24T00:00:00Z")],
    )
    assert dash.summarize(pr, now=NOW).next == "opus"


def test_a_running_review_loop_or_proof_pass_shows_as_working() -> None:
    runs = [
        {
            "name": "Review loop",
            "status": "in_progress",
            "pull_requests": [{"number": 100}],
            "run_started_at": "2026-11-25T11:50:00Z",
        },
        {
            "name": "Proof pass",
            "status": "queued",
            "pull_requests": [],
            "head_branch": "other",
            "run_started_at": "2026-11-25T11:55:00Z",
        },
        {
            "name": "CI",
            "status": "in_progress",
            "pull_requests": [{"number": 100}],
            "run_started_at": "2026-11-25T11:00:00Z",
        },
    ]
    a = node(100, labels=("risk: standard",))
    b = node(101, labels=("risk: deep", "ok:opus"), head="other")
    rows = dash.summarize_all([a, b], runs=runs, now=NOW)
    assert [(w.role, w.minutes) for w in rows[0].working] == [("opus", 10)]
    assert [(w.role, w.minutes) for w in rows[1].working] == [("proof", 5)]
    assert rows[0].next == "opus"
    assert rows[1].next == "proof"


# --- posting the approvals status --------------------------------------------------------


def test_two_prs_on_one_head_post_one_status(monkeypatch) -> None:
    """#1896 and #1899 share their head commit. Each wanted a different `approvals`
    status, so every run posted both, until GitHub refused more statuses on that commit
    and the run crashed before the pull requests after them got theirs (12-06)."""
    posted: list[tuple[str, str]] = []

    def gh(*args: str, stdin: str | None = None) -> str:
        posted.append((args[3], stdin or ""))
        return ""

    monkeypatch.setattr(dash, "_gh", gh)
    a = node(1, labels=("ok:opus",))
    b = node(2)  # same commits, so the same head SHA, and no approval
    rows = dash.summarize_all([a, b])
    _, errors = dash.post_statuses("o/r", rows, "https://x")
    assert len(posted) == 1 and errors == []
    # The most cautious one decides: no pull request borrows another's approval.
    assert '"failure"' in posted[0][1]
    # Both approved: success, from the lower number.
    both = dash.summarize_all(
        [node(1, labels=("ok:opus",)), node(2, labels=("ok:opus",))]
    )
    assert [(n, r.number, c) for n, r, c in dash.status_posts(both)] == [
        ("approvals", 1, ("success", "1/1 approvals: opus"))
    ]


def test_the_dry_run_names_one_status_per_head(monkeypatch, capsys) -> None:
    prs = [node(1, labels=("ok:opus",)), node(2)]
    monkeypatch.setattr(dash, "fetch", lambda repo: prs)
    monkeypatch.setattr(dash, "fetch_runs", lambda repo: ([], None))
    assert dash.main(["--dry-run", "--repo", "o/r"]) == 0
    out = capsys.readouterr().out
    assert out.count("would set approvals") == 1


def test_a_refused_status_does_not_stop_the_others(monkeypatch) -> None:
    import subprocess

    calls: list[str] = []

    def gh(*args: str, stdin: str | None = None) -> str:
        calls.append(args[3])
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, ["gh", *args])
        return ""

    monkeypatch.setattr(dash, "_gh", gh)
    rows = dash.summarize_all([node(1, commits=[SHAS[0]]), node(2, commits=[SHAS[1]])])
    done, errors = dash.post_statuses("o/r", rows, "https://x")
    assert len(calls) == 2
    assert len(done) == 1 and len(errors) == 1


def test_a_marker_without_its_label_event_shows_an_unknown_age() -> None:
    """A marker whose event has not shown up yet was just put on: not stale, its age
    unknown, not "0m"."""
    row = dash.summarize(node(labels=("risk: standard", "working: fixes")), now=NOW)
    assert [(w.role, w.minutes, w.stale) for w in row.working] == [
        ("fixes", None, False)
    ]
    assert "fixes ?" in dash._line(row) and "⚠" not in dash._line(row)


def test_the_current_status_is_read_past_the_rollup_s_first_contexts() -> None:
    """ce05041 (#1896/#1899) has 173 check runs, so `approvals` was past the rollup's
    first 100 contexts: every run saw no status, posted one, and hit GitHub's cap of
    statuses per commit. The commit's own `status.context(name:)` names it."""
    checks = [check(f"job {i}") for i in range(100)]
    pr = node(checks=checks)
    pr["headCommit"]["nodes"][0]["commit"]["status"] = {
        "context": {"state": "FAILURE", "description": "0/1 approvals; needs opus"}
    }
    row = dash.summarize(pr)
    assert row.status == ("failure", "0/1 approvals; needs opus")
    assert dash.status_change(row) is None
    assert 'context(name: "approvals") { state description }' in dash.QUERY


def test_a_commit_at_github_s_status_cap_is_left_as_it_is(monkeypatch, capsys) -> None:
    """GitHub refuses more statuses on a commit past its cap; nothing this run can do
    changes that, so it is a note, not a failed run."""
    import subprocess

    def gh(*args: str, stdin: str | None = None) -> str:
        raise subprocess.CalledProcessError(
            1,
            ["gh", *args],
            stderr="gh: Validation failed: This SHA and context has reached the "
            "maximum number of statuses. (Validation Failed)",
        )

    monkeypatch.setattr(dash, "_gh", gh)
    done, errors = dash.post_statuses("o/r", dash.summarize_all([node(1)]), "x")
    assert errors == []
    assert len(done) == 1 and "status cap" in done[0]
    # The line says what the run wanted and that a new head commit is the way out,
    # since the required check now disagrees with the dashboard.
    assert "failure (0/1 approvals; needs opus)" in done[0]
    assert "push a new head commit" in done[0]
    assert "::warning::" in capsys.readouterr().err


# --- the external-review gate (`external_gate.py`) ------------------------------------


def gate_comment(sha: str, decision: str) -> dict:
    return {
        "author": {"login": "github-actions"},
        "body": f"<!-- archivey-external-gate sha={sha} decision={decision} -->\nx",
        "createdAt": "2026-11-25T07:00:00Z",
    }


def test_the_gate_decides_where_a_first_read_would_be_queued() -> None:
    """The gate runs once per head, at the point a first read would be queued, and a
    `second-model: not needed` label a person took off means they asked for the read."""
    ready = {
        "labels": ("risk: deep", "ok:opus"),
        "comments": [OPUS_OK, proof_marker(SHAS[4])],
    }
    assert dash.gate_due(node(**ready))
    # Not yet: no proof pass, a round queued, not deep, already read by Codex.
    assert not dash.gate_due(node(labels=ready["labels"], comments=[OPUS_OK]))
    assert not dash.gate_due(
        node(**{**ready, "labels": ("risk: deep", "ok:opus", "review")})
    )
    assert not dash.gate_due(node(**{**ready, "labels": ("risk: standard", "ok:opus")}))
    read = node(
        **ready,
        reviews=[
            review("Codex", "🔄 Request Changes", SHAS[4], "2026-11-26T00:00:00Z")
        ],
    )
    assert not dash.gate_due(read)
    # Once per head: a decision at the head stands; one at an older head does not.
    decided = {
        **ready,
        "comments": [*ready["comments"], gate_comment(SHAS[4], "needed")],
    }
    assert not dash.gate_due(node(**decided))
    older = {**ready, "comments": [*ready["comments"], gate_comment(SHAS[3], "needed")]}
    assert dash.gate_due(node(**older))
    # A person took the gate's label off: the read is owed, the gate stays out.
    asked = node(**ready, unlabeled=[(dash.GATE_LABEL, "2026-11-26T00:00:00Z")])
    assert not dash.gate_due(asked)
    assert dash.label_changes(asked) == [("add", CODEX_READY)]
    # Its own removal (after Opus's approval went away) is not such a choice.
    own = node(
        **ready,
        unlabeled=[(dash.GATE_LABEL, "2026-11-26T00:00:00Z", "github-actions")],
    )
    assert dash.gate_due(own)
    # A person took the first read's ready label off (to hold the read): the gate does
    # not decide either, so the held pull request does not become mergeable.
    held = node(**ready, unlabeled=[(CODEX_READY, "2026-11-26T00:00:00Z")])
    assert dash.first_read_label_additions(held) == []
    assert not dash.gate_due(held)


def test_the_gate_s_label_counts_as_the_second_approval() -> None:
    """With `second-model: not needed`, a deep pull request needs Opus alone, no first
    read is queued, and an early ready label comes off."""
    gated = node(
        labels=("risk: deep", "ok:opus", dash.GATE_LABEL),
        comments=[OPUS_OK, proof_marker(SHAS[4]), gate_comment(SHAS[4], "not-needed")],
    )
    row = dash.summarize(gated)
    assert row.needed == ["opus"]
    assert row.approved
    assert dash.label_changes(gated) == []
    assert row.next == "merge"
    early = node(
        labels=("risk: deep", "ok:opus", dash.GATE_LABEL, CODEX_READY),
        comments=[OPUS_OK, proof_marker(SHAS[4])],
        labeled=[(CODEX_READY, "2026-11-25T07:00:00Z")],
    )
    assert dash.label_changes(early) == [("remove", CODEX_READY)]


def test_the_gate_s_label_comes_off_with_opus_s_approval() -> None:
    """The implementer takes `ok:opus` off after a significant change; the gate then
    decides again on the head Opus approves next."""
    withdrawn = node(labels=("risk: deep", dash.GATE_LABEL))
    assert ("remove", dash.GATE_LABEL) in dash.label_changes(withdrawn)
    kept = node(labels=("risk: deep", "ok:opus", dash.GATE_LABEL))
    assert ("remove", dash.GATE_LABEL) not in dash.label_changes(kept)


def _run_gate(monkeypatch, decision, *, fail_post: bool = False) -> tuple[list, list]:
    """Run `main` on one pull request at the gate, with `evaluate` returning
    `decision` (or raising it, when it is an exception), and record the comments posted
    and the label changes asked for."""
    import subprocess

    pr = node(
        labels=("risk: deep", "ok:opus"), comments=[OPUS_OK, proof_marker(SHAS[4])]
    )
    posted: list[str] = []
    labelled: list[tuple[str, str]] = []

    def evaluate(repo: str, number: int):
        if isinstance(decision, Exception):
            raise decision
        return decision

    def gh(*args: str, stdin: str | None = None) -> str:
        if fail_post:
            raise subprocess.CalledProcessError(1, ["gh", *args])
        posted.append(args[-1])
        return ""

    def sync(repo: str, number: int, changes):
        labelled.extend(changes)
        return changes, []

    monkeypatch.setattr(dash, "fetch", lambda repo: [pr])
    monkeypatch.setattr(dash, "fetch_runs", lambda repo: ([], None))
    monkeypatch.setattr(dash.external_gate, "evaluate", evaluate)
    monkeypatch.setattr(dash, "_gh", gh)
    monkeypatch.setattr(dash, "sync_labels", sync)
    monkeypatch.setattr(dash, "write", lambda repo, body: "updated https://x")
    monkeypatch.setattr(dash, "post_statuses", lambda *a: ([], []))
    dash.main(["--repo", "o/r"])
    return posted, labelled


def test_main_posts_the_gate_s_decision_then_labels_or_queues_the_read(
    monkeypatch,
) -> None:
    gate = dash.external_gate
    # Not needed: one comment, the gate's label, and no Codex read in the same run.
    posted, labelled = _run_gate(monkeypatch, gate.Decision(needed=False))
    assert len(posted) == 1 and "decision=not-needed" in posted[0]
    assert ("add", dash.GATE_LABEL) in labelled
    assert ("add", CODEX_READY) not in labelled
    # Needed: one comment, no gate label, and the read is queued in the same run.
    posted, labelled = _run_gate(
        monkeypatch, gate.Decision(needed=True, reasons=["size"])
    )
    assert len(posted) == 1 and "decision=needed" in posted[0]
    assert ("add", dash.GATE_LABEL) not in labelled
    assert ("add", CODEX_READY) in labelled


def test_a_failed_gate_falls_back_to_the_read(monkeypatch) -> None:
    """When the gate cannot decide or cannot post, the pull request gets the read: the
    safe direction."""
    gate = dash.external_gate
    posted, labelled = _run_gate(monkeypatch, ValueError("no files"))
    assert posted == [] and ("add", dash.GATE_LABEL) not in labelled
    assert ("add", CODEX_READY) in labelled
    posted, labelled = _run_gate(
        monkeypatch, gate.Decision(needed=False), fail_post=True
    )
    assert ("add", dash.GATE_LABEL) not in labelled
    assert ("add", CODEX_READY) in labelled


#: A day after the node's last commit (dated 2026-11-24).
QUIET = "2026-11-25T12:00:00Z"


def _round_owed(**kw) -> dict:
    """Round 1 asked for changes at `SHAS[3]`; the fixes are `SHAS[4]`."""
    fields = {
        "labels": ("risk: standard",),
        "comments": [
            {**marker(1, SHAS[3], "changes"), "createdAt": "2026-11-23T12:00:00Z"}
        ],
    }
    fields.update(kw)
    return node(**fields)


def _owed_now(pr: dict, now: str = QUIET) -> bool:
    return dash.review_round_owed(pr, dash.summarize(pr, now=now), now)


def test_the_dashboard_starts_an_owed_opus_round() -> None:
    """2026-12-16: on #2084 a fix round's commits set `next: opus` at 02:57Z, and no
    round ran until the maintainer added `review` by hand at 14:01Z."""
    pr = _round_owed()
    assert dash.summarize(pr, now=QUIET).next == "opus"
    assert _owed_now(pr)


def test_no_owed_round_while_the_head_may_still_move() -> None:
    # Pushed minutes ago: the implementer may push more.
    assert not _owed_now(_round_owed(), now="2026-11-24T00:10:00Z")
    # Someone is on it.
    working = _round_owed(
        labels=("risk: standard", "working: fixes"),
        labeled=[("working: fixes", "2026-11-25T11:00:00Z")],
    )
    assert not _owed_now(working)


def test_no_owed_round_when_none_is_owed() -> None:
    # Already queued.
    assert not _owed_now(_round_owed(labels=("risk: standard", "review")))
    # No round yet: the first one is the implementer's call.
    assert not _owed_now(_round_owed(comments=[]))
    # Nothing pushed since the round read the head.
    assert not _owed_now(_round_owed(commits=SHAS[:4]))
    # Approved, and `ok:opus` on.
    approved = _round_owed(
        labels=("risk: standard", "ok:opus"),
        comments=[{**marker(1, SHAS[4], "clean"), "createdAt": "2026-11-24T12:00:00Z"}],
    )
    assert not _owed_now(approved)


def test_no_owed_round_past_the_agent_rounds() -> None:
    rounds = [
        {**marker(n, SHAS[3], "changes"), "createdAt": f"2026-11-23T1{n}:00:00Z"}
        for n in range(1, dash.LOOP_AGENT_ROUNDS + 1)
    ]
    assert not _owed_now(_round_owed(comments=rounds))


def test_a_person_s_removal_of_review_stops_the_owed_round() -> None:
    taken = _round_owed(
        labeled=[("review", "2026-11-24T13:00:00Z")],
        unlabeled=[("review", "2026-11-24T13:01:00Z")],
    )
    assert not _owed_now(taken)
    # The loop takes its own label off as a round starts: that is no choice.
    own = _round_owed(
        labeled=[("review", "2026-11-23T11:00:00Z")],
        unlabeled=[("review", "2026-11-23T11:01:00Z", "github-actions[bot]")],
    )
    assert _owed_now(own)


def test_starting_an_owed_round_labels_and_dispatches(monkeypatch) -> None:
    """A label put on with the workflow's own token starts no workflow, so the dashboard
    also asks for a run of the review loop (`workflow_dispatch` is GitHub's exception)."""
    calls = []
    monkeypatch.setattr(dash, "_gh", lambda *a, stdin=None: calls.append(a) or "{}")
    pr = _round_owed()
    started, errors = dash.start_owed_rounds(
        "o/r", [pr], dash.summarize_all([pr], now=QUIET), QUIET
    )
    assert started == [100] and errors == []
    assert calls == [
        (
            "api",
            "--method",
            "POST",
            "repos/o/r/issues/100/labels",
            "-f",
            "labels[]=review",
        ),
        (
            "api",
            "--method",
            "POST",
            f"repos/o/r/actions/workflows/{dash.REVIEW_WORKFLOW}/dispatches",
            "-f",
            "ref=main",
            "-f",
            "inputs[pr]=100",
        ),
    ]


def test_the_dashboard_starts_at_most_one_round_per_head() -> None:
    """K1 on #2129: a round the dashboard started that did not finish, or never
    started, leaves `next: opus` and no `review` label; starting again would only meet
    the gate's refusal, every cycle. Its own `review` label after the last commit marks
    the head as already tried."""
    tried = _round_owed(
        comments=[
            {**marker(1, SHAS[3], "changes"), "createdAt": "2026-11-23T12:00:00Z"},
            {
                "author": {"login": "github-actions"},
                "body": f"<!-- archivey-review-attempt n=2 sha={SHAS[4]} -->",
                "createdAt": "2026-11-24T01:00:00Z",
            },
        ],
        labeled=[("review", "2026-11-24T00:40:00Z", "github-actions[bot]")],
        unlabeled=[("review", "2026-11-24T00:41:00Z", "github-actions[bot]")],
    )
    assert dash.summarize(tried, now=QUIET).next == "opus"
    assert not _owed_now(tried)
    # Its label for an older head does not count.
    older = _round_owed(
        labeled=[("review", "2026-11-23T11:00:00Z", "github-actions[bot]")],
        unlabeled=[("review", "2026-11-23T11:01:00Z", "github-actions[bot]")],
    )
    assert _owed_now(older)


def test_a_stale_working_marker_does_not_hold_the_owed_round() -> None:
    """K2 on #2129: a session that died leaves its marker on; `next_step` already reads
    a stale one as nobody working."""
    stale = _round_owed(
        labels=("risk: standard", "working: fixes"),
        labeled=[("working: fixes", "2026-11-24T00:30:00Z")],
    )
    assert _owed_now(stale)


# --- the owed proof pass -----------------------------------------------------------------


def _proof_owed(**kw) -> dict:
    """A deep pull request whose Opus loop approved the head (`OPUS_OK`), with no
    proof pass yet."""
    fields = {"labels": ("risk: deep", "ok:opus"), "comments": [OPUS_OK]}
    fields.update(kw)
    return node(**fields)


def _proof_owed_now(pr: dict, now: str = QUIET) -> bool:
    return dash.proof_pass_owed(pr, dash.summarize(pr, now=now), now)


def test_the_dashboard_starts_an_owed_proof_pass() -> None:
    """2026-12-14: 19 deep pull requests sat at `next: proof` because no implementer
    added `proof`; the maintainer asked (2026-12-16) that the process run by itself."""
    pr = _proof_owed()
    assert dash.summarize(pr, now=QUIET).next == "proof"
    assert _proof_owed_now(pr)


def test_no_owed_proof_pass_when_none_is_owed() -> None:
    # Already queued.
    assert not _proof_owed_now(_proof_owed(labels=("risk: deep", "ok:opus", "proof")))
    # A pass already ran: a pull request gets one.
    assert not _proof_owed_now(_proof_owed(comments=[OPUS_OK, proof_marker(SHAS[4])]))
    # Not deep: no proof pass.
    assert not _proof_owed_now(_proof_owed(labels=("risk: standard", "ok:opus")))
    # Opus has not approved yet.
    assert not _proof_owed_now(_proof_owed(labels=("risk: deep",), comments=[]))


def test_no_owed_proof_pass_while_the_head_may_still_move() -> None:
    assert not _proof_owed_now(_proof_owed(), now="2026-11-24T00:10:00Z")
    working = _proof_owed(
        labels=("risk: deep", "ok:opus", "working: fixes"),
        labeled=[("working: fixes", "2026-11-25T11:00:00Z")],
    )
    assert not _proof_owed_now(working)


def test_the_dashboard_starts_at_most_one_proof_pass_per_head() -> None:
    """Its own `proof` label after the last commit marks the head as tried: a pass that
    did not finish is for the implementer or a person, not a retry every cycle."""
    tried = _proof_owed(
        labeled=[("proof", "2026-11-25T01:00:00Z", "github-actions[bot]")],
        unlabeled=[("proof", "2026-11-25T01:01:00Z", "github-actions[bot]")],
    )
    assert not _proof_owed_now(tried)


def test_a_person_s_removal_of_proof_stops_the_owed_pass() -> None:
    taken = _proof_owed(
        labeled=[("proof", "2026-11-25T01:00:00Z")],
        unlabeled=[("proof", "2026-11-25T01:01:00Z")],
    )
    assert not _proof_owed_now(taken)


def test_starting_an_owed_proof_pass_labels_and_dispatches(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(dash, "_gh", lambda *a, stdin=None: calls.append(a) or "{}")
    pr = _proof_owed()
    started, errors = dash.start_owed_proofs(
        "o/r", [pr], dash.summarize_all([pr], now=QUIET), QUIET
    )
    assert started == [100] and errors == []
    assert calls == [
        (
            "api",
            "--method",
            "POST",
            "repos/o/r/issues/100/labels",
            "-f",
            "labels[]=proof",
        ),
        (
            "api",
            "--method",
            "POST",
            f"repos/o/r/actions/workflows/{dash.PROOF_WORKFLOW}/dispatches",
            "-f",
            "ref=main",
            "-f",
            "inputs[pr]=100",
        ),
    ]


def test_the_proof_pass_runs_when_dispatched() -> None:
    """The label the dashboard puts on starts nothing, so the workflow takes a
    `workflow_dispatch` with the pull request's number, reads the head and base from the
    API, refuses a fork's pull request, and lets the dashboard's bot start the session."""
    text = (ROOT / ".github/workflows/proof-pass.yml").read_text(encoding="utf-8")
    assert "  workflow_dispatch:\n    inputs:\n      pr:" in text
    assert "PR: ${{ github.event.pull_request.number || inputs.pr }}" in text
    assert "github.event_name == 'workflow_dispatch' ||" in text
    assert ".head.repo.full_name" in text and "exit 1" in text
    assert "github-actions[bot]" in text.split("allowed_bots:")[1].splitlines()[0]
    # K1 on #2131: another label's run in the same group would cancel a queued pass.
    assert (
        "group: proof-pass-${{ github.event.pull_request.number || inputs.pr }}"
        "-${{ github.event.label.name || 'proof' }}" in text
    )
    for line in text.splitlines():
        if "github.event.pull_request." in line and "inputs.pr" not in line:
            assert line.strip().startswith(
                ("EVENT_", "github.event.pull_request.head.repo")
            ), line


def test_a_dispatched_run_is_matched_by_its_run_name() -> None:
    """A1 on #2131: a `workflow_dispatch` run on `main` has no pull request and head
    branch `main`, so once its label comes off the dashboard lost it. Both dispatched
    workflows name the pull request in `run-name`, which GitHub returns as
    `display_title`."""
    pr = node(100)
    run = {
        "name": "Proof pass",
        "display_title": "Proof pass #100",
        "status": "in_progress",
        "head_branch": "main",
        "pull_requests": [],
        "run_started_at": "2026-11-25T00:00:00Z",
    }
    assert dash.runs_by_pr([run], [pr]) == {100: [("proof", "2026-11-25T00:00:00Z")]}
    # A label run's title is the pull request's title: no number is read from it.
    titled = {**run, "display_title": "Fix #7 crash", "head_branch": "feature"}
    assert dash.runs_by_pr([titled], [pr]) == {100: [("proof", "2026-11-25T00:00:00Z")]}
    for wf, prefix in (
        ("proof-pass.yml", "Proof pass"),
        ("review-loop.yml", "Review loop"),
    ):
        text = (ROOT / ".github/workflows" / wf).read_text(encoding="utf-8")
        assert (
            f'run-name: "{prefix} #${{{{ github.event.pull_request.number || inputs.pr }}}}"'
            in text
        ), wf


# --- the loop's agent rounds count per review phase ------------------------------------


def test_agent_rounds_count_since_the_last_proof_pass_or_second_model() -> None:
    """2026-12-17, #2102: five Opus rounds across the loop, the proof pass's fixes and a
    second model's findings spent the agent rounds, so the dashboard sent the next round
    to the maintainer. Like the gate (`review_loop_gate.phase_rounds`), it now counts
    the rounds since the latest proof pass or second-model review."""
    early = [
        opus_round(n, SHAS[1], "findings", f"2026-11-22T0{n}:00:00Z")
        for n in range(1, dash.LOOP_AGENT_ROUNDS + 1)
    ]
    proof = proof_marker(SHAS[2], at="2026-11-22T10:00:00Z")
    # After the proof pass, one round asked for changes at SHAS[3]; SHAS[4] has the
    # fixes and has sat still.
    later = opus_round(6, SHAS[3], "findings", "2026-11-23T12:00:00Z")
    pr = node(labels=("risk: deep",), comments=[*early, proof, later])
    row = dash.summarize(pr, now=QUIET)
    assert (row.rounds, row.phase_rounds) == (6, 1)
    assert row.next == "opus"
    assert dash.review_round_owed(pr, row, QUIET)
    # A second model's review starts a phase too.
    codex = review("codex", "changes", SHAS[3], at="2026-11-23T13:00:00Z")
    assert (
        dash.summarize(node(comments=[*early, later], reviews=[codex])).phase_rounds
        == 0
    )
    # Cursor's cold read too: it is one of `SECOND_MODELS`.
    cursor = review(
        "Cursor", "changes", SHAS[3], at="2026-11-23T13:00:00Z", author="cursor[bot]"
    )
    assert (
        dash.summarize(node(comments=[*early, later], reviews=[cursor])).phase_rounds
        == 0
    )
    # Past the agents' share of the ceiling, every phase is spent.
    many = dash.summarize(node(comments=[*early, later], reviews=[codex]))
    assert not many.agent_rounds_spent
    many.rounds = dash.LOOP_AGENT_TOTAL
    assert many.agent_rounds_spent
    # Without either, every round counts and the maintainer's label is the way on.
    spent = node(labels=("risk: deep",), comments=[*early, later])
    assert dash.summarize(spent, now=QUIET).next == "maintainer"


# --- held pull requests and the auto-queue -----------------------------------------------


def test_a_held_pull_request_is_never_ready_to_merge() -> None:
    """The maintainer, 2026-12-17: "we have to be careful not to merge PRs we're
    intentionally holding back, e.g. for the next minor". Reviews still run on a held
    pull request; only the merge waits, and the `approvals` status fails (which keeps
    the queue shut once `approvals` is a required check)."""
    ok = {"labels": ("risk: standard", "ok:opus"), "comments": [OPUS_OK]}
    assert next_of(**ok) == "merge"
    held = {**ok, "labels": (*ok["labels"], dash.HOLD_LABEL)}
    assert next_of(**held) == "hold"
    row = dash.summarize(node(**held))
    state, text = dash.approvals_status(row)
    assert state == "failure" and dash.HOLD_LABEL in text
    # Before approval the hold changes nothing: the next step is still the review's.
    assert next_of(labels=("risk: standard", dash.HOLD_LABEL)) == "opus"


def _queue_owed(**kw) -> bool:
    fields = {"labels": ("risk: standard", "ok:opus"), "comments": [OPUS_OK]}
    fields.update(kw)
    pr = node(**fields)
    return dash.auto_merge_owed(pr, dash.summarize(pr))


def test_the_dashboard_queues_a_pull_request_an_agent_may_merge() -> None:
    assert _queue_owed()


def test_the_dashboard_queues_nothing_it_may_not() -> None:
    base = ("risk: standard", "ok:opus")
    # Held, the maintainer's merge, or not yet approved.
    assert not _queue_owed(labels=(*base, dash.HOLD_LABEL))
    assert not _queue_owed(labels=(*base, "merge: maintainer"))
    assert not _queue_owed(labels=("risk: standard",), comments=[])
    # Stacked: GitHub queues only pull requests into `main`.
    assert not _queue_owed(base="claude/other")
    # Already queued.
    pr = node(labels=base, comments=[OPUS_OK])
    pr["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    assert not dash.auto_merge_owed(pr, dash.summarize(pr))


def test_the_dashboard_queues_a_head_at_most_once() -> None:
    """Any auto-merge or queue event since the head's last commit marks it as tried: a
    person who turned auto-merge off, or a queue run that failed, is not overridden
    every 30 minutes."""
    pr = node(labels=("risk: standard", "ok:opus"), comments=[OPUS_OK])
    pr["timelineItems"]["nodes"].append(
        {
            "__typename": "AutoMergeEvent",
            "createdAt": "2026-11-25T01:00:00Z",
            "label": {"name": ""},
            "actor": {"login": "davitf"},
        }
    )
    assert not dash.auto_merge_owed(pr, dash.summarize(pr))
    # An event before the last commit is about an older head.
    pr["timelineItems"]["nodes"][-1]["createdAt"] = "2026-11-23T01:00:00Z"
    assert dash.auto_merge_owed(pr, dash.summarize(pr))


def test_queueing_uses_the_queue_token_and_pins_the_head(monkeypatch) -> None:
    calls = []

    def gh(*args, stdin=None, token=None):
        calls.append((args, token))
        return "{}"

    monkeypatch.setattr(dash, "_gh", gh)
    pr = node(labels=("risk: standard", "ok:opus"), comments=[OPUS_OK])
    pr["id"] = "PR_node"
    rows = dash.summarize_all([pr])
    assert dash.enable_owed_auto_merge([pr], rows, "") == ([], [])
    assert calls == []
    queued, errors = dash.enable_owed_auto_merge([pr], rows, "app-token")
    assert (queued, errors) == ([100], [])
    ((args, token),) = calls
    assert token == "app-token"
    text = " ".join(args)
    assert "enablePullRequestAutoMerge" in text and "SQUASH" in text
    assert "pullRequestId=PR_node" in args and f"head={SHAS[-1]}" in args


def test_the_auto_merge_events_are_read_with_the_label_events(monkeypatch) -> None:
    page = [
        {
            "event": "labeled",
            "created_at": "t1",
            "label": {"name": "x"},
            "actor": {"login": "a"},
        },
        {"event": "auto_merge_enabled", "created_at": "t2", "actor": {"login": "b"}},
        {
            "event": "removed_from_merge_queue",
            "created_at": "t3",
            "actor": {"login": "c"},
        },
        {"event": "commented", "created_at": "t4", "actor": {"login": "d"}},
    ]
    monkeypatch.setattr(dash, "_gh", lambda *a, **k: json.dumps(page))
    kinds = [e["__typename"] for e in dash.label_events("o/r", 1)]
    assert kinds == ["LabeledEvent", "AutoMergeEvent", "AutoMergeEvent"]


def _queue_check(
    tmp_path: Path, head_ref: str, labels: list[str], fail: bool = False
) -> int:
    """Run the merge-queue `approvals` job's script, under ``bash -e`` as the runner
    does, with a stub `gh` that answers the pull request's labels (or fails)."""
    text = (ROOT / ".github/workflows/approvals-merge-queue.yml").read_text("utf-8")
    script = text.split("        run: |\n", 1)[1]
    script = "\n".join(line.removeprefix("          ") for line in script.splitlines())
    stub = tmp_path / "gh"
    body = (
        "echo 'HTTP 502' >&2\nexit 1\n"
        if fail
        else "".join(f"echo {n}\n" for n in labels)
    )
    stub.write_text("#!/bin/sh\n" + body)
    stub.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HEAD_REF": head_ref,
        "REPO": "o/r",
    }
    return subprocess.run(["bash", "-e", "-c", script], env=env, check=False).returncode


@pytest.mark.skipif(sys.platform == "win32", reason="runs the job's bash script")
def test_the_merge_queue_refuses_a_held_pull_request(tmp_path: Path) -> None:
    """K1 on #2142: `hold` put on after a pull request entered the queue must still stop
    the merge, so the queue's own `approvals` check reads the label."""
    ref = "refs/heads/gh-readonly-queue/main/pr-2142-" + "a" * 40
    assert _queue_check(tmp_path, ref, ["risk: deep", "ok:opus"]) == 0
    assert _queue_check(tmp_path, ref, ["ok:opus", dash.HOLD_LABEL]) != 0
    # A ref it cannot read is a failure, not a pass; so is a label read that fails.
    assert _queue_check(tmp_path, "refs/heads/elsewhere", []) != 0
    assert _queue_check(tmp_path, ref, [dash.HOLD_LABEL], fail=True) != 0


def test_taking_hold_off_lets_the_dashboard_queue_the_head_again() -> None:
    """K1 on #2142: the hold took the pull request out of the queue (an auto-merge
    event after the last commit); once `hold` comes off, that head is owed again."""
    pr = node(
        labels=("risk: standard", "ok:opus"),
        comments=[OPUS_OK],
        labeled=[(dash.HOLD_LABEL, "2026-11-25T01:10:00Z")],
        unlabeled=[(dash.HOLD_LABEL, "2026-11-25T02:00:00Z")],
    )
    for at in ("2026-11-25T01:00:00Z", "2026-11-25T01:20:00Z"):
        pr["timelineItems"]["nodes"].append(
            {
                "__typename": "AutoMergeEvent",
                "createdAt": at,
                "label": {"name": ""},
                "actor": {"login": "github-merge-queue[bot]"},
            }
        )
    assert dash.auto_merge_owed(pr, dash.summarize(pr))


def test_putting_hold_on_takes_a_queued_pull_request_out(monkeypatch) -> None:
    """K4 on #2142: the queue's `approvals` job reads `hold` once, when the group is
    built, so a hold put on during the queue's CI must take the pull request out."""
    calls = []

    def gh(*args, stdin=None, token=None):
        calls.append((" ".join(args), token))
        return "{}"

    monkeypatch.setattr(dash, "_gh", gh)
    held = node(
        labels=("risk: standard", "ok:opus", dash.HOLD_LABEL), comments=[OPUS_OK]
    )
    held["id"] = "PR_held"
    held["isInMergeQueue"] = True
    held["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    free = node(101, labels=("risk: standard", "ok:opus"), comments=[OPUS_OK])
    free["id"] = "PR_free"
    free["isInMergeQueue"] = True
    free["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    prs = [held, free]
    rows = dash.summarize_all(prs)
    assert dash.release_held(prs, rows, "") == ([], [])
    assert calls == []
    released, errors = dash.release_held(prs, rows, "app-token")
    assert (released, errors) == ([100], [])
    texts = [c for c, _ in calls]
    assert all(t == "app-token" for _, t in calls)
    assert any("dequeuePullRequest" in c and "id=PR_held" in c for c in texts)
    assert any("disablePullRequestAutoMerge" in c for c in texts)
    assert not any("PR_free" in c for c in texts)


def test_a_failed_auto_merge_turn_off_still_counts_the_dequeue(monkeypatch) -> None:
    """K9 on #2142: each step of taking a held pull request out is reported on its own,
    so a dequeue that worked is not reported as a failure of the whole release."""

    def gh(*args, stdin=None, token=None):
        if any("disablePullRequestAutoMerge" in a for a in args):
            raise subprocess.CalledProcessError(1, "gh")
        return "{}"

    monkeypatch.setattr(dash, "_gh", gh)
    held = node(
        labels=("risk: standard", "ok:opus", dash.HOLD_LABEL), comments=[OPUS_OK]
    )
    held["id"] = "PR_held"
    held["isInMergeQueue"] = True
    held["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    prs = [held]
    released, errors = dash.release_held(prs, dash.summarize_all(prs), "app-token")
    assert released == [100]
    assert len(errors) == 1
    assert errors[0].startswith("#100: dequeued, but could not turn auto-merge off")


def test_release_owed_names_what_a_dry_run_would_take_out() -> None:
    """K8 on #2142: `release_owed` is the one test `release_held` and the dry run share."""
    held = node(
        labels=("risk: standard", "ok:opus", dash.HOLD_LABEL), comments=[OPUS_OK]
    )
    held["isInMergeQueue"] = True
    idle = node(101, labels=("risk: standard", dash.HOLD_LABEL), comments=[OPUS_OK])
    free = node(102, labels=("risk: standard", "ok:opus"), comments=[OPUS_OK])
    free["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    owed = [
        p["number"]
        for p in (held, idle, free)
        if dash.release_owed(p, dash.summarize(p))
    ]
    assert owed == [100]


def _auto_merge_event(at: str, actor: str) -> dict:
    return {
        "__typename": "AutoMergeEvent",
        "createdAt": at,
        "label": {"name": ""},
        "actor": {"login": actor},
    }


def test_the_queue_window_opens_when_the_head_reached_github() -> None:
    """P3 on #2142: the commit's own date is the committer's clock, not when the head
    was pushed, so the window opens at the head's first check suite."""
    fields = {"labels": ("risk: standard", "ok:opus"), "comments": [OPUS_OK]}
    # Committed 10:00, a queue run of the old head failed at 10:20, pushed 10:40.
    pr = node(**fields)
    pr["commits"]["nodes"][-1]["commit"]["committedDate"] = "2026-11-25T10:00:00Z"
    suites = pr["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"]
    suites[:] = [{"createdAt": "2026-11-25T10:40:00Z"}]
    pr["timelineItems"]["nodes"].append(
        _auto_merge_event("2026-11-25T10:20:00Z", "github-merge-queue[bot]")
    )
    assert dash.auto_merge_owed(pr, dash.summarize(pr))
    # The committer's clock runs a day ahead; a person turned auto-merge off since.
    pr = node(**fields)
    pr["commits"]["nodes"][-1]["commit"]["committedDate"] = "2026-12-18T00:00:00Z"
    suites = pr["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"]
    suites[:] = [{"createdAt": "2026-11-25T10:00:00Z"}]
    pr["timelineItems"]["nodes"].append(
        _auto_merge_event("2026-11-25T12:00:00Z", "davitf")
    )
    assert not dash.auto_merge_owed(pr, dash.summarize(pr))
    # No check suite: when the head arrived is unknown, so nothing is queued.
    pr = node(**fields)
    pr["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"] = []
    assert not dash.auto_merge_owed(pr, dash.summarize(pr))


def test_the_dashboards_own_queue_events_do_not_block_a_requeue() -> None:
    """P2 on #2142: `hold` came off before the run that saw it landed its dequeue. The
    App's own dequeue and disable are not a person or the queue saying no."""
    pr = node(
        labels=("risk: standard", "ok:opus"),
        comments=[OPUS_OK],
        labeled=[(dash.HOLD_LABEL, "2026-11-25T12:00:00Z")],
        unlabeled=[(dash.HOLD_LABEL, "2026-11-25T12:00:40Z")],
    )
    for at in ("2026-11-25T11:00:00Z", "2026-11-25T12:01:10Z", "2026-11-25T12:01:11Z"):
        pr["timelineItems"]["nodes"].append(
            _auto_merge_event(at, "archivey-queue[bot]")
        )
    row = dash.summarize(pr)
    assert not dash.auto_merge_owed(pr, row)
    assert dash.auto_merge_owed(pr, row, own_login="archivey-queue[bot]")
    # Someone else's event still counts.
    pr["timelineItems"]["nodes"].append(
        _auto_merge_event("2026-11-25T12:02:00Z", "github-merge-queue[bot]")
    )
    assert not dash.auto_merge_owed(pr, row, own_login="archivey-queue[bot]")


def test_a_failed_dequeue_still_turns_auto_merge_off(monkeypatch) -> None:
    """A1 on #2142: the two release steps are independent. A held pull request that
    left the queue on its own makes the dequeue fail; auto-merge must still go off."""
    calls = []

    def gh(*args, stdin=None, token=None):
        calls.append(" ".join(args))
        if any("dequeuePullRequest" in a for a in args):
            raise subprocess.CalledProcessError(1, "gh")
        return "{}"

    monkeypatch.setattr(dash, "_gh", gh)
    held = node(
        labels=("risk: standard", "ok:opus", dash.HOLD_LABEL), comments=[OPUS_OK]
    )
    held["id"] = "PR_held"
    held["isInMergeQueue"] = True
    held["autoMergeRequest"] = {"enabledAt": "2026-11-25T00:00:00Z"}
    prs = [held]
    released, errors = dash.release_held(prs, dash.summarize_all(prs), "app-token")
    assert any("disablePullRequestAutoMerge" in c for c in calls)
    assert released == [100]
    assert len(errors) == 1
    assert errors[0].startswith("#100: held, but could not take it out of the queue")


def test_a_pull_request_in_the_queue_is_not_queued_again() -> None:
    """A2 on #2142: in the queue with no auto-merge request, after the App's own
    events only, the head is already queued."""
    pr = node(labels=("risk: standard", "ok:opus"), comments=[OPUS_OK])
    pr["isInMergeQueue"] = True
    pr["timelineItems"]["nodes"].append(
        _auto_merge_event("2026-11-25T01:00:00Z", "archivey-queue[bot]")
    )
    assert not dash.auto_merge_owed(
        pr, dash.summarize(pr), own_login="archivey-queue[bot]"
    )


def test_a_held_maintainer_pull_request_does_not_wait_on_the_merge() -> None:
    """A3 on #2142: held means nobody merges it yet, not even the maintainer."""
    labels = ("risk: standard", "ok:opus", "merge: maintainer", dash.HOLD_LABEL)
    row = dash.summarize(node(labels=labels, comments=[OPUS_OK]))
    assert row.next == "hold"
    assert "merge" not in row.waits


def test_a_check_suite_without_a_time_is_skipped() -> None:
    """A4 on #2142: one suite with no ``createdAt`` must not hide the others."""
    pr = node()
    pr["headCommit"]["nodes"][0]["commit"]["checkSuites"]["nodes"] = [
        {"createdAt": None},
        {"createdAt": "2026-11-25T10:00:00Z"},
    ]
    assert dash.head_arrived(pr) == "2026-11-25T10:00:00Z"
