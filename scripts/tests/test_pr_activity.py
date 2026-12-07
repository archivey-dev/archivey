"""The in-progress marker sessions put on a pull request, exercised without GitHub.

`scripts/review/pr_activity.py start|finish <PR> <role>` puts a `working: <role>` label
on or takes it off, so the PR dashboard can show who is on a pull request now and flag
a marker left behind by a session that died."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "pr_activity.py"

_spec = importlib.util.spec_from_file_location("pr_activity", SCRIPT)
assert _spec is not None and _spec.loader is not None
act = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = act
_spec.loader.exec_module(act)


def recorder(monkeypatch, fail: bool = False) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(cmd, **kw):
        calls.append(cmd)
        if fail:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(act.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(act.subprocess, "run", run)
    return calls


def test_start_puts_the_role_label_on(monkeypatch) -> None:
    calls = recorder(monkeypatch)
    assert act.main(["start", "1993", "fixes", "--repo", "o/r"]) == 0
    assert calls == [
        [
            "gh",
            "api",
            "--method",
            "POST",
            "repos/o/r/issues/1993/labels",
            "-f",
            "labels[]=working: fixes",
        ]
    ]


def test_finish_takes_it_off_quoted(monkeypatch) -> None:
    calls = recorder(monkeypatch)
    assert act.main(["finish", "1993", "codex", "--repo", "o/r"]) == 0
    assert calls == [
        [
            "gh",
            "api",
            "--method",
            "DELETE",
            "repos/o/r/issues/1993/labels/working%3A%20codex",
        ]
    ]


def test_an_unknown_role_is_refused() -> None:
    try:
        act.main(["start", "1", "nobody"])
    except SystemExit as e:
        assert e.code == 2
    else:
        raise AssertionError("argparse should refuse the role")


def test_a_failure_or_a_missing_gh_never_stops_the_session(monkeypatch, capsys) -> None:
    """The marker is a courtesy: a session must go on working when it cannot set it."""
    recorder(monkeypatch, fail=True)
    assert act.main(["start", "7", "opus", "--repo", "o/r"]) == 0
    assert "could not" in capsys.readouterr().err
    monkeypatch.setattr(act.shutil, "which", lambda name: None)
    assert act.main(["finish", "7", "opus", "--repo", "o/r"]) == 0
    assert "no gh" in capsys.readouterr().err


def test_the_roles_match_the_dashboard() -> None:
    spec = importlib.util.spec_from_file_location(
        "pr_dashboard_for_roles", ROOT / "scripts" / "review" / "pr_dashboard.py"
    )
    assert spec is not None and spec.loader is not None
    dash = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = dash
    spec.loader.exec_module(dash)
    assert set(act.ROLES) == set(dash.WORKING_STALE_HOURS)
    assert act.WORKING_PREFIX == dash.WORKING_PREFIX
