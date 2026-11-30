"""The PR dashboard's rows, exercised without GitHub.

`scripts/review/pr_dashboard.py` turns the GraphQL data for each open pull request into
one row of the pinned "PR dashboard" issue. The workflow only fetches and writes; every
judgement (tier, rounds, approvals, what waits on the maintainer) is pinned here.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
    model: str, verdict: str, sha: str, at: str = "2026-11-29T10:00:00Z"
) -> dict:
    return {
        "author": {"login": "davitf"},
        "body": f"## Round 1 · {verdict}\n\n**{model}** · GPT-6 · `code-review-skill`\n\nText",
        "commit": {"oid": sha},
        "submittedAt": at,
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
    labeled: list[tuple[str, str]] | None = None,
    draft: bool = False,
) -> dict:
    commits = SHAS if commits is None else commits
    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "isDraft": draft,
        "baseRefName": base,
        "headRefName": head,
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
            "nodes": [{"commit": {"statusCheckRollup": {"state": ci} if ci else None}}]
        },
        "timelineItems": {
            "nodes": [
                {"createdAt": at, "label": {"name": n}} for n, at in labeled or []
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
    assert dash.summarize(node()).tier == "?"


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


def test_opus_approval_comes_from_the_last_round_and_counts_later_commits() -> None:
    comments = [marker(1, SHAS[0], "findings"), marker(2, SHAS[2], "conditional")]
    row = dash.summarize(node(comments=comments))
    assert row.approvals == {"opus": 2}
    assert row.needed == ["opus"]
    assert row.approved


def test_a_later_failing_round_withdraws_the_opus_approval() -> None:
    comments = [marker(1, SHAS[0], "approved"), marker(2, SHAS[2], "findings")]
    row = dash.summarize(node(comments=comments))
    assert row.approvals == {}
    assert not row.approved


def test_deep_needs_a_second_model_from_its_latest_review() -> None:
    comments = [marker(1, SHAS[4], "clean")]
    reviews = [
        review("Codex", "🔄 Request Changes", SHAS[0], "2026-11-29T09:00:00Z"),
        review("Codex", "✅ Approve", SHAS[3], "2026-11-29T11:00:00Z"),
    ]
    row = dash.summarize(
        node(labels=("risk: deep",), comments=comments, reviews=reviews)
    )
    assert row.needed == ["opus", "second model"]
    assert row.approvals == {"opus": 0, "codex": 1}
    assert row.approved

    reviews.reverse()  # latest Codex review now requests changes
    for r, at in zip(reviews, ("2026-11-29T09:00:00Z", "2026-11-29T11:00:00Z")):
        r["submittedAt"] = at
    row = dash.summarize(
        node(labels=("risk: deep",), comments=comments, reviews=reviews)
    )
    assert row.approvals == {"opus": 0}
    assert not row.approved


def test_ok_labels_count_as_approval_with_commits_after_the_label() -> None:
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
    row = dash.summarize(node(comments=[marker(1, "f" * 40, "approved")]))
    assert row.approvals == {"opus": None}


# --- CI, mergeability, stacking ------------------------------------------------------


def test_ci_and_merge_state() -> None:
    row = dash.summarize(
        node(ci="FAILURE", mergeable="CONFLICTING", merge_state="DIRTY")
    )
    assert (row.ci, row.conflict, row.behind) == ("failure", True, False)
    row = dash.summarize(node(ci=None, merge_state="BEHIND"))
    assert (row.ci, row.conflict, row.behind) == ("none", False, True)


def test_stacked_on_names_the_base_pr() -> None:
    rows = dash.summarize_all(
        [node(1, head="base-branch"), node(2, base="base-branch"), node(3, base="gone")]
    )
    stacked = {r.number: r.stacked_on for r in rows}
    assert stacked == {1: "", 2: "#1", 3: "`gone`"}


# --- waiting on the maintainer -------------------------------------------------------


def test_waits_on_davi_for_a_review_request_or_a_decision() -> None:
    assert dash.summarize(node(requested=("davitf",))).waits == ["review"]
    assert dash.summarize(node(labels=("needs-decision",))).waits == ["decision"]
    assert dash.summarize(node(requested=("someone",))).waits == []


def test_maintainer_merge_waits_only_once_ready() -> None:
    ready = node(labels=("merge: maintainer",), comments=[marker(1, SHAS[4], "clean")])
    assert dash.summarize(ready).waits == ["merge"]
    red = node(
        labels=("merge: maintainer",),
        comments=[marker(1, SHAS[4], "clean")],
        ci="FAILURE",
    )
    assert dash.summarize(red).waits == []
    assert dash.summarize(red).davi_merges


# --- rendering -----------------------------------------------------------------------


def test_render_puts_davi_rows_first_and_escapes_titles() -> None:
    a = node(1, requested=("davitf",))
    a["title"] = "Fix | pipes"
    b = node(2, draft=True)
    text = dash.render(dash.summarize_all([b, a]), "2026-11-30 10:00 UTC")
    assert dash.MARKER in text
    assert (
        text.index("Waiting on davi") < text.index("#1") < text.index("Everything else")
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
