"""Tests for `scripts/review/review_loop_prompt.py`, which writes each review round's prompt."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "review_loop_prompt.py"

_spec = importlib.util.spec_from_file_location("review_loop_prompt", SCRIPT)
assert _spec is not None and _spec.loader is not None
prompt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prompt)

ENV = {
    "PR": "7",
    "GITHUB_REPOSITORY": "archivey-dev/archivey",
    "ROUND": "2",
    "MAX_ROUNDS": "5",
    "PASS": "",
    "HEAD_SHA": "b153c4cd7f0e2a5b9c3d1e8f6a4b2c0d9e7f5a3b",
}


def test_an_ordinary_round_fills_every_placeholder() -> None:
    text, rnd = prompt.render(ENV)
    assert rnd == 2
    for name in ("PR", "REPOSITORY", "ROUND", "MAX_ROUNDS", "PASS", "HEAD_SHA"):
        assert "{" + name + "}" not in text
    assert "archivey-dev/archivey" in text
    assert "Opus" not in text
    # The editors' header stays out of the reviewer's prompt.
    assert not text.startswith("<!--")


def test_the_opus_round_as_the_first_is_an_ordinary_first_look() -> None:
    text, rnd = prompt.render(ENV | {"ROUND": "1", "PASS": "opus"})
    assert rnd == 1
    assert "Opus" not in text


def test_an_opus_round_after_other_rounds_reads_past_them() -> None:
    text, rnd = prompt.render(ENV | {"PASS": "opus"})
    assert rnd == 2
    assert "one review by Opus" in text
    assert "Number your findings on from the" in text


def test_the_output_is_one_multiline_value_and_one_plain_one() -> None:
    out = subprocess.run(
        [sys.executable, str(SCRIPT)],
        # The whole environment: Python on Windows does not start without SYSTEMROOT.
        env=os.environ | ENV,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    head, _, rest = out.partition("\n")
    assert head.startswith("prompt<<EOF_")
    delimiter = head.removeprefix("prompt<<")
    body, _, tail = rest.partition(f"\n{delimiter}\n")
    assert delimiter not in body
    assert tail == "round=2\n"


def test_the_prompt_keeps_subagents_in_the_foreground() -> None:
    # The headless process exits when the model stops calling tools. A background
    # subagent, the default in newer Claude Code, then never reports, and the round
    # ends with no verdict.
    text, _ = prompt.render(ENV)
    assert "`run_in_background: false`" in text
    assert "Never end a turn to wait for a subagent" in text
    assert "on every subagent call" in text


def test_the_prompt_pins_the_commit_the_round_checked_out() -> None:
    # The round records this commit, and the close compares the live head with it. A
    # reviewer that read a later push instead would approve a commit the round does
    # not name (#1930, round 4).
    text, _ = prompt.render(ENV)
    assert f"Review commit `{ENV['HEAD_SHA']}`" in text
    assert "`commit_id`" in text


def test_the_round_budget_is_per_review_phase() -> None:
    """The gate counts the agents' rounds per review phase (`review_loop_gate.py`
    `phase_rounds`), so round 7 can be the first of a new phase: the prompt must not
    read as past a cap of five for the whole pull request."""
    text, rnd = prompt.render(ENV | {"ROUND": "7"})
    assert rnd == 7
    assert "at most 5 rounds in each review phase" in " ".join(text.split())
