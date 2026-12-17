"""The external-review gate's decision, exercised without GitHub.

`scripts/review/external_gate.py` decides whether a deep pull request still needs a
second model's cold read once Opus and the proof pass are done. Every rule is pinned
here, including the ones that keep a split, stacked or follow-up pull request from
getting under the size line.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "external_gate.py"

_spec = importlib.util.spec_from_file_location("external_gate", SCRIPT)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)

#: A PR number the audit does not pick.
N = 2031


def f(name: str, lines: int, patch: str = "") -> dict:
    return {"filename": name, "additions": lines, "deletions": 0, "patch": patch}


def opus(
    n: int, sev: str = "🟡", reply: bool = False, login: str = "claude[bot]"
) -> dict:
    return {
        "user": {"login": login},
        "in_reply_to_id": 1 if reply else None,
        "body": f"### K{n} · {sev} `[important]` · `CONFIRMED`\n\ntext",
    }


SMALL = [f("src/archivey/internal/streams/archive_stream.py", 120)]


def test_a_small_plain_change_needs_no_read() -> None:
    d = gate.decide(N, "Pass: one hook", SMALL, [], [])
    assert not d.needed and not d.audit
    assert d.lines == 120


def test_tests_docs_and_stubs_do_not_count_toward_the_size() -> None:
    files = [
        *SMALL,
        f("tests/test_x.py", 900),
        f("packages/archivey-speedups/tests/test_k.py", 900),
        f("docs/guide.md", 900),
        f("src/archivey/README.md", 900),
        f("packages/archivey-speedups/python/archivey_speedups/__init__.pyi", 900),
    ]
    assert gate.code_lines(files) == 120
    assert not gate.decide(N, "t", files, [], []).needed


def test_size_at_the_line_needs_the_read() -> None:
    d = gate.decide(N, "t", [f("src/archivey/internal/backends/x.py", 300)], [], [])
    assert d.needed and "size: 300" in d.reasons[0]
    assert not gate.decide(N, "t", [f("src/a.py", 299)], [], []).needed


def test_a_series_counts_as_one_change() -> None:
    """Splitting 400 lines into two pull requests of 200 does not get either one under
    the line: the series' lines count together."""
    d = gate.decide(N, "t", [f("src/a.py", 200)], [], [], series={2030: 200})
    assert d.needed
    assert "with #2030" in d.reasons[0]


def test_opus_findings_count_only_opus_s_own_blocking_or_important_ones() -> None:
    comments = [
        opus(1),
        opus(2, "🔴"),
        opus(3),
        opus(3),  # the same finding twice
    ]
    assert gate.opus_findings(comments) == 3
    assert gate.decide(N, "t", SMALL, comments, []).needed
    # Nits, replies, other authors and proof findings do not count.
    other = [
        opus(1),
        opus(2),
        opus(4, "🟢"),
        opus(5, reply=True),
        opus(6, login="davitf"),
        {"user": {"login": "claude[bot]"}, "body": "### P1 · 🔴 `[blocking]`"},
    ]
    assert gate.opus_findings(other) == 2
    assert not gate.decide(N, "t", SMALL, other, []).needed


def test_any_proof_pass_that_asked_for_changes_needs_the_read() -> None:
    """A later clean pass does not take it back."""
    asked = {
        "user": {"login": "claude[bot]"},
        "body": "## Proof pass · 🔄 Request Changes",
    }
    clean = {"user": {"login": "claude[bot]"}, "body": "## Proof pass · ✅ No findings"}
    assert gate.decide(N, "t", SMALL, [], [asked, clean]).needed
    assert not gate.decide(N, "t", SMALL, [], [clean]).needed
    # Only Opus's own pass counts.
    forged = {**asked, "user": {"login": "someone"}}
    assert not gate.decide(N, "t", SMALL, [], [forged]).needed


def test_concurrency_work_needs_the_read() -> None:
    assert gate.decide(N, "fsspec: close() returns at once", SMALL, [], []).needed
    assert gate.decide(
        N, "t", [f("src/archivey/internal/reader_state.py", 5)], [], []
    ).needed
    lock = f("src/archivey/internal/cache.py", 5, "@@\n+        self._lock = RLock()\n")
    d = gate.decide(N, "t", [lock], [], [])
    assert d.needed and "RLock()" in d.reasons[0]
    # A lock in a test or a removed line does not count.
    removed = f("src/a.py", 5, "@@\n-        self._lock = RLock()\n")
    in_test = f("tests/test_a.py", 5, "@@\n+    threading.Thread(target=x)\n")
    assert not gate.decide(N, "t", [removed, in_test], [], []).needed


def test_risky_areas_need_the_read_whatever_the_size() -> None:
    for path in (
        "src/archivey/internal/bomb_tracker.py",
        "src/archivey/internal/extraction.py",
        "src/archivey/internal/placements.py",
        "src/archivey/fsspec.py",
        "src/archivey/internal/remote.py",
    ):
        d = gate.decide(N, "t", [f(path, 3)], [], [])
        assert d.needed, path
    assert not gate.decide(N, "t", [f("tests/test_extraction.py", 3)], [], []).needed


def test_one_pull_request_in_five_is_audited() -> None:
    d = gate.decide(2030, "t", SMALL, [], [])
    assert d.needed and d.audit
    assert not gate.decide(2031, "t", SMALL, [], []).needed


def test_the_comment_carries_the_head_and_the_decision() -> None:
    no = gate.decide(N, "t", SMALL, [], [])
    text = gate.comment(no, "a" * 40)
    assert gate.read_marker(text) == ("a" * 40, "not-needed")
    assert "second-model: not needed" in text
    yes = gate.decide(N, "t", [f("src/a.py", 400)], [], [])
    assert gate.read_marker(gate.comment(yes, "b" * 40)) == ("b" * 40, "needed")
    assert gate.read_marker("a plain comment") is None


def pr(
    number: int,
    base: str,
    head: str,
    created: str = "2026-12-10T00:00:00Z",
    merged: str | None = None,
) -> dict:
    return {
        "number": number,
        "base": {"ref": base},
        "head": {"ref": head},
        "created_at": created,
        "merged_at": merged,
    }


def test_the_series_takes_the_whole_open_stack() -> None:
    bottom = pr(1, "main", "a")
    middle = pr(2, "a", "b")
    top = pr(3, "b", "c")
    other = pr(4, "main", "z")
    opened = [bottom, middle, top, other]
    assert gate.linked_series(middle, opened, [], []) == [1, 3]
    assert gate.linked_series(bottom, opened, [], []) == [2, 3]
    assert gate.linked_series(other, opened, [], []) == []


def test_the_series_takes_recent_merges_from_the_same_branch() -> None:
    """A thread's branch restarts under the same name after each merge, so a change
    split into consecutive pull requests from one branch still counts as one."""
    me = pr(10, "main", "claude/t", created="2026-12-15T00:00:00Z")
    recent = pr(9, "main", "claude/t", merged="2026-12-10T00:00:00Z")
    old = pr(8, "main", "claude/t", merged="2026-11-20T00:00:00Z")
    closed = pr(7, "main", "claude/t")
    assert gate.linked_series(me, [me], [recent, old, closed], []) == [9]


def test_the_series_takes_linked_pull_requests_opened_close_by() -> None:
    me = pr(10, "main", "x", created="2026-12-15T00:00:00Z")
    sibling = pr(11, "main", "y", created="2026-12-16T12:00:00Z")
    earlier = pr(
        5, "main", "w", created="2026-12-13T00:00:00Z", merged="2026-12-14T00:00:00Z"
    )
    long_ago = pr(3, "main", "v", created="2026-11-01T00:00:00Z")
    assert gate.linked_series(me, [], [], [sibling, earlier, long_ago]) == [5, 11]
    assert gate.linked_numbers("Part 2 of #2093, after #2072; see owner/x#12") == [
        2072,
        2093,
    ]
