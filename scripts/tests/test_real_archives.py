"""The daily check of real archives, without the network or archivey.

`scripts/investigations/real_archives.py` compares what archivey says with a tree the
official tool extracted, and `scripts/ci/real_archives_issue.py` reports it. The cases
pinned here are the ones that would make it silent or noisy: a difference the comparison
misses, one accepted for too much, and one posted twice.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
ISSUE_SCRIPT = ROOT / "scripts" / "ci" / "real_archives_issue.py"


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


real = _load(ROOT / "scripts" / "investigations" / "real_archives.py")
issue = _load(ISSUE_SCRIPT)


def kinds(ours: dict, theirs: dict) -> list[str]:
    return [kind for kind, _ in real.differences(ours, theirs, "tar")]


def test_equal_trees_and_unlisted_parents_are_not_differences() -> None:
    ours = {"a/b/f": ("file", 1, "x"), "l": ("symlink", "f")}
    assert kinds(ours, {**ours, "a": ("dir",), "a/b": ("dir",)}) == []


@pytest.mark.parametrize(
    ("ours", "theirs", "expected"),
    [
        ({}, {"f": ("file", 1, "x")}, "missing"),
        ({}, {"empty": ("dir",)}, "missing"),
        ({"f": ("file", 1, "x")}, {}, "extra"),
        ({"f": ("file", 1, "x")}, {"f": ("symlink", "x")}, "kind"),
        ({"f": ("symlink", "a")}, {"f": ("symlink", "b")}, "link"),
        ({"f": ("file", 1, "x")}, {"f": ("file", 1, "y")}, "content"),
        ({"f": ("file", 1, "x")}, {"f": ("file", 2, "x")}, "content"),
    ],
)
def test_each_kind_of_difference(ours: dict, theirs: dict, expected: str) -> None:
    assert kinds(ours, theirs) == [expected]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://x/a.conda", ".conda"),
        ("https://x/a-1.pkg.tar.zst", ".tar.zst"),
        ("https://x/A.ZIP?b=.rpm", ".zip"),
        ("https://x/setup.exe", None),
    ],
)
def test_ending(url: str, expected: str | None) -> None:
    assert real.ending(url) == expected


def test_only_https_is_fetched() -> None:
    with pytest.raises(ValueError, match="not https"):
        real._get("file:///etc/passwd")


def test_a_known_entry_accepts_only_what_it_names() -> None:
    known = [{"kind": "extra", "source": "npm", "detail": "^docs/", "reason": "r"}]
    assert real.is_known(known, "npm", ".tgz", "extra", "docs/a: ...")
    assert not real.is_known(known, "npm", ".tgz", "extra", "src/a: ...")
    assert not real.is_known(known, "pypi", ".tgz", "extra", "docs/a: ...")
    assert not real.is_known(known, "npm", ".tgz", "missing", "docs/a: ...")


def test_the_known_file_uses_only_the_documented_keys() -> None:
    entries = tomllib.loads(real.KNOWN.read_text(encoding="utf-8"))["known"]
    for entry in entries:
        assert {"kind", "reason"} <= set(entry)
        assert set(entry) <= {"kind", "source", "ending", "detail", "reason"}


def finding(**changes: object) -> dict:
    return {
        "source": "npm", "ending": ".tgz", "kind": "content", "count": 1,
        "url": "https://x/a.tgz", "sha256": "0" * 64, "details": ["f: 1 bytes"], **changes,
    }  # fmt: skip


def bot(body: str) -> dict:
    return {"author": {"login": "github-actions"}, "body": body}


def test_archive_text_stays_in_its_code_block() -> None:
    marker = "<!-- real-archives: [] -->"
    body = issue.report(
        [finding(details=[f"a\n```\n@someone {marker}"], kind="x -->\n@someone")],
        1,
        "run",
    )
    fences = [line for line in body.splitlines() if line.startswith("```")]
    assert fences == ["```text", "```"]
    inside = body.split("```text\n")[1].split("\n```")[0]
    assert body.count("@") == inside.count("@") == 1
    assert issue.reported(bot(body)) == {
        issue.signature(finding(kind="x -->\n@someone"))
    }


def test_reports_by_other_people_are_ignored() -> None:
    body = issue.report([finding()], 1, "run")
    planted = {"author": {"login": "someone"}, "body": body}
    assert issue.reported({**bot("nothing"), "comments": [planted]}) == set()
    assert issue.reported({**bot("nothing"), "comments": [bot(body)]}) == {
        "npm .tgz content"
    }


def test_a_difference_that_is_not_shown_is_not_marked_as_reported() -> None:
    many = [finding(kind=f"k{n:02}") for n in range(issue.MOST + 1)]
    body = issue.report([many[0], *many], 1, "run")
    left_out = issue.signature(many[-1])
    assert left_out not in body
    assert "\n1 more kinds" in body
    assert issue.reported(bot(body)) == {issue.signature(f) for f in many[:-1]}


@pytest.mark.parametrize(
    ("read", "runs"),
    [
        ({"tree": {}, "damage": [], "skipped": "ResourceLimitError"}, False),
        ({"tree": {"f": ("file", real.MAX_EXTRACTED + 1, "x")}, "damage": []}, False),
        ({"tree": {}, "damage": []}, True),
    ],
)
def test_the_tool_runs_only_on_what_archivey_read_within_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict, runs: bool
) -> None:
    ran = []
    monkeypatch.setattr(real, "_read_in_child", lambda path, cwd, pipe: read)
    monkeypatch.setattr(real, "_extract", lambda path, into: ran.append(path))
    findings, _ = real.check_one(tmp_path / "a.tgz", tmp_path / "work")
    assert findings == []
    assert bool(ran) is runs


@pytest.mark.skipif(sys.platform == "win32", reason="the stub gh is a shell script")
@pytest.mark.parametrize(
    ("findings", "opened_by", "expected"),
    [
        ([], None, []),
        ([finding()], None, ["create"]),
        ([finding()], "someone", ["create"]),
        ([finding()], "github-actions", []),
        ([finding(), finding(kind="link")], "app/github-actions", ["comment"]),
    ],
)
def test_main_posts_a_difference_once(
    tmp_path: Path, findings: list[dict], opened_by: str | None, expected: list[str]
) -> None:
    author = {"login": opened_by}
    listed = (
        [{"number": 7, "title": issue.TITLE, "author": author}] if opened_by else []
    )
    (tmp_path / "list").write_text(json.dumps(listed))
    (tmp_path / "view").write_text(json.dumps(bot(issue.report([finding()], 1, "run"))))
    stub = tmp_path / "gh"
    stub.write_text(
        '#!/bin/sh\ncase "$2" in list|view) cat "$STUB/$2";; *) echo "$2" >> "$STUB/log";; esac\n'
    )
    stub.chmod(0o755)
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"checked": 60, "findings": findings}))
    subprocess.run(
        [sys.executable, str(ISSUE_SCRIPT), str(result)],
        check=True,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "STUB": str(tmp_path), "RUN_URL": "run", "ASSIGNEE": "someone",
        },
    )  # fmt: skip
    log = tmp_path / "log"
    assert (log.read_text().split() if log.exists() else []) == expected
