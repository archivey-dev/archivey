"""The batch cold-review script's pure parts, exercised without GitHub or an agent.

`scripts/review/batch_cold_review.py` picks deep pull requests, runs one agent per pull
request, and posts each result in the shape `pr_dashboard.py` reads. These tests pin
the picking, the inline anchors, and that the dashboard reads the posted review.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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

HEAD = "a" * 40
BASE = "b" * 40
CODEX = batch.REVIEWERS["codex"]
PROOF = {"body": "## Proof pass · ✅ Approve\n**Claude Code** · Opus"}


def pr(*labels: str, draft: bool = False, title: str = "Fix a thing") -> dict:
    return {
        "number": 7,
        "title": title,
        "draft": draft,
        "labels": [{"name": n} for n in labels],
        "head": {"sha": HEAD},
    }


def test_a_ready_deep_pull_request_is_picked():
    assert batch.select_reason(pr("risk: deep", "ok:opus"), [PROOF], "codex") is None


def test_what_auto_leaves_out():
    ready = ("risk: deep", "ok:opus")
    cases = {
        "draft": (pr(*ready, draft=True), [PROOF]),
        "never merges": (pr(*ready, title="Sweep hub (never merge)"), [PROOF]),
        "not deep": (pr("risk: standard", "ok:opus"), [PROOF]),
        "second model waived": (pr(*ready, "second-model: waived"), [PROOF]),
        "already has ok:antigravity": (pr(*ready, "ok:antigravity"), [PROOF]),
        "labelled review": (pr(*ready, "review"), [PROOF]),
        "no ok:opus yet": (pr("risk: deep"), [PROOF]),
        "no proof pass yet": (pr(*ready), []),
    }
    for want, (p, reviews) in cases.items():
        assert batch.select_reason(p, reviews, "codex") == want


def test_a_review_of_the_same_head_by_the_same_model_is_skipped():
    marker = {"body": "x\n" + batch.MARKER.format(model="codex", sha=HEAD)}
    p = pr("risk: deep", "ok:opus")
    assert (
        batch.select_reason(p, [PROOF, marker], "codex")
        == "codex already reviewed this head"
    )
    assert batch.select_reason(p, [PROOF, marker], "antigravity") is None
    older = {"body": batch.MARKER.format(model="codex", sha=BASE)}
    assert batch.select_reason(p, [PROOF, older], "codex") is None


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
        "## Round 1 · ✅ Approve, conditional on C1\n\n**Codex** · GPT-6, high"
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


def test_the_prompt_fills_in():
    text = batch.PROMPT.read_text().format(
        number=7,
        title="t",
        head=HEAD,
        base=BASE,
        result_path=batch.RESULT_PATH,
        scope_note="",
    )
    assert HEAD in text and batch.RESULT_PATH in text and '"verdict"' in text
