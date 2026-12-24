"""publish.yml and speedups-publish.yml: which run reaches which index.

A PyPI upload cannot be taken back, so the ``if:`` of each publish job is evaluated
here for every kind of run, rather than compared as text. The evaluator knows only the
operators these expressions use and refuses any other token, so a later edit that
needs more is tested only once the evaluator learns it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


class Run(NamedTuple):
    event: str
    ref: str
    target: str  # "" when the run has no inputs


def _runs(tag: str) -> dict[str, Run]:
    return {
        "tag push": Run("push", f"refs/tags/{tag}", ""),
        "dispatch on a tag, testpypi": Run(
            "workflow_dispatch", f"refs/tags/{tag}", "testpypi"
        ),
        "dispatch on a tag, pypi": Run("workflow_dispatch", f"refs/tags/{tag}", "pypi"),
        "dispatch on main, testpypi": Run(
            "workflow_dispatch", "refs/heads/main", "testpypi"
        ),
        "dispatch on main, pypi": Run("workflow_dispatch", "refs/heads/main", "pypi"),
        "pull request": Run("pull_request", "refs/pull/1/merge", ""),
    }


# A tag that each workflow's push trigger matches.
CASES = {"publish.yml": "v1.2.3", "speedups-publish.yml": "speedups-v1.2.3"}

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'[^']*')|(?P<op>&&|\|\||==|\(|\)|,)"
    r"|(?P<name>startsWith|github\.repository|github\.event_name|github\.ref"
    r"|inputs\.target))"
)


def evaluate(expr: str, run: Run) -> bool:
    """``expr`` (a GitHub Actions ``if:``) for ``run`` in the canonical repository."""
    values = {
        "github.repository": repr("archivey-dev/archivey"),
        "github.event_name": repr(run.event),
        "github.ref": repr(run.ref),
        "inputs.target": repr(run.target),
    }
    out = []
    pos = 0
    expr = expr.strip()
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if m is None:
            raise AssertionError(f"unknown token in {expr!r} at {expr[pos:]!r}")
        pos = m.end()
        if m["str"]:
            out.append(repr(m["str"][1:-1]))
        elif m["op"]:
            out.append({"&&": " and ", "||": " or "}.get(m["op"], m["op"]))
        elif m["name"] == "startsWith":
            out.append("_starts")
        else:
            out.append(values[m["name"]])
    return bool(eval("".join(out), {"__builtins__": {}, "_starts": str.startswith}))


def _jobs(name: str) -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]


@pytest.mark.parametrize("workflow", sorted(CASES))
def test_pypi_only_from_a_tag_push_or_a_dispatch_with_target_pypi(
    workflow: str,
) -> None:
    jobs = _jobs(workflow)
    for label, run in _runs(CASES[workflow]).items():
        pypi = evaluate(jobs["pypi"]["if"], run)
        testpypi = evaluate(jobs["testpypi"]["if"], run)
        wanted = (run.event == "push") or (
            run.event == "workflow_dispatch" and run.target == "pypi"
        )
        assert pypi == wanted, (workflow, label)
        assert not (pypi and testpypi), (workflow, label)
        if run.event == "pull_request":
            assert not testpypi, (workflow, label)


def test_the_evaluator_refuses_what_it_does_not_know() -> None:
    with pytest.raises(AssertionError, match="unknown token"):
        evaluate("contains(github.ref, 'x')", _runs("v1")["tag push"])


def _codec_imports(path: Path) -> set[str]:
    """The ``streams/codecs`` modules a module imports, by file path."""
    found = re.findall(
        r"from archivey\.internal\.streams\.codecs\.(\w+) import", path.read_text()
    )
    return {f"src/archivey/internal/streams/codecs/{name}.py" for name in found}


# Process plumbing a decoder imports, not decoding: main CI's kernel tests cover it.
_NOT_DECODING = {
    f"src/archivey/internal/streams/codecs/{name}.py"
    for name in ("decoder_child", "decoder_worker", "isolated")
}


def test_speedups_runs_for_every_decoder_a_twin_wraps() -> None:
    """A change to a decoder a Python twin wraps runs the parity tests: every codec
    module a twin imports, and every codec module those import, is on
    speedups-publish.yml's pull_request paths."""
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((WORKFLOWS / "speedups-publish.yml").read_text())
    paths = set(workflow[True]["pull_request"]["paths"])
    twins = ROOT / "src" / "archivey" / "internal" / "kernels" / "python"
    wanted: set[str] = set()
    todo = [p for t in twins.glob("*.py") for p in _codec_imports(t)]
    while todo:
        module = todo.pop()
        if module not in wanted and module not in _NOT_DECODING:
            wanted.add(module)
            todo.extend(_codec_imports(ROOT / module))
    assert wanted, "the twins import no codec module: the pattern is stale"
    assert sorted(wanted - paths) == []


SPEEDUPS_WHEELS = [
    "manylinux x86_64",
    "manylinux aarch64",
    "musllinux x86_64",
    "musllinux aarch64",
    "macOS arm64",
    "macOS x86_64",
    "Windows x86_64",
    "Windows arm64",
]


def _scope(
    tmp_path: Path, event: str, changed: str | None, base: str
) -> dict[str, str]:
    """The ``scope`` job's outputs for a repository whose HEAD changes one file."""
    yaml = pytest.importorskip("yaml")
    if shutil.which("jq") is None or shutil.which("bash") is None:
        pytest.skip("the script needs bash and jq")
    jobs = yaml.safe_load((WORKFLOWS / "speedups-publish.yml").read_text())["jobs"]
    step = next(s for s in jobs["scope"]["steps"] if s.get("id") == "scope")

    def git(*args: str) -> None:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    if changed is not None:
        path = tmp_path / changed
        path.parent.mkdir(parents=True)
        path.write_text("x")
        git("add", "-A")
        git("commit", "-q", "-m", "change")
    output = tmp_path / "output"
    subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=tmp_path,
        check=True,
        env={
            **os.environ,
            **step["env"],
            "GITHUB_EVENT_NAME": event,
            "BASE_REF": base,
            "GITHUB_OUTPUT": str(output),
        },
    )
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


@pytest.mark.parametrize(
    ("event", "changed", "full"),
    [
        ("pull_request", "packages/archivey-speedups/src/lib.rs", True),
        ("pull_request", ".github/workflows/speedups-publish.yml", True),
        ("pull_request", "scripts/ci/speedups_test_installed.sh", True),
        ("pull_request", "src/archivey/internal/kernels/python/lzh.py", False),
        ("pull_request", "tests/test_cab.py", False),
        # Starts with the package's name, but is another folder.
        ("pull_request", "packages/archivey-speedups-extra/a.py", False),
        ("pull_request", None, True),  # no base commit to compare with
        ("push", "tests/test_cab.py", True),
        ("workflow_dispatch", "tests/test_cab.py", True),
    ],
)
def test_speedups_builds_every_wheel_unless_a_pull_request_cannot_change_one(
    tmp_path: Path, event: str, changed: str | None, full: bool
) -> None:
    """Runs the ``scope`` job's script on a repository whose HEAD changes one file. A
    release (a tag or a dispatch) builds every wheel whatever the last commit changed."""
    got = _scope(tmp_path, event, changed, "main")
    assert got["full"] == ("true" if full else "false")
    names = [leg["name"] for leg in json.loads(got["legs"])]
    assert names == (SPEEDUPS_WHEELS if full else SPEEDUPS_WHEELS[:1])


@pytest.mark.parametrize(
    ("event", "base", "macs"),
    [
        ("pull_request", "main", True),
        ("pull_request", "claude/lower", False),
        ("push", "", True),
        ("workflow_dispatch", "", True),
    ],
)
def test_speedups_leaves_the_macs_to_pull_requests_on_main(
    tmp_path: Path, event: str, base: str, macs: bool
) -> None:
    got = _scope(tmp_path, event, "packages/archivey-speedups/src/lib.rs", base)
    assert got["full"] == "true"
    names = [leg["name"] for leg in json.loads(got["legs"])]
    assert names == [n for n in SPEEDUPS_WHEELS if macs or "macOS" not in n]


# The event fields the retarget expressions below read, for each kind of run.
_EVENTS = {
    # name: (action, whether the base changed, the base now, does the run count)
    "push to a pull request": ("synchronize", False, "main", True),
    "opened": ("opened", False, "main", True),
    "push to a stacked pull request": ("synchronize", False, "lower", True),
    "base became main": ("edited", True, "main", True),
    "base became another branch": ("edited", True, "lower", False),
    "title or body edit": ("edited", False, "main", False),
    "title or body edit, stacked": ("edited", False, "lower", False),
    "tag push, dispatch or schedule": (None, False, None, True),
}


def _evaluate_event(expr: str, action: str | None, changed: bool, base: str | None):
    """`expr`, of ``==``, ``!=``, ``&&``, ``||`` over the three event fields."""
    for name, value in (
        ("github.event.pull_request.base.ref", base),
        ("github.event.changes.base", {} if changed else None),
        ("github.event.action", action),
    ):
        expr = expr.replace(name, f"({value!r})")
    expr = expr.replace("&&", " and ").replace("||", " or ").replace("null", "None")
    assert "github." not in expr, expr
    return bool(eval(expr, {"__builtins__": {}}))


@pytest.mark.parametrize("name", ["speedups-publish.yml", "python-distributions.yml"])
@pytest.mark.parametrize("event", sorted(_EVENTS))
def test_a_change_of_base_to_main_starts_a_run_and_a_text_edit_does_not(
    name: str, event: str
) -> None:
    """`edited` is sent for both. A text edit's run skips every job, and has a
    concurrency group of its own, or it would cancel the push's run."""
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    types = workflow[True]["pull_request"]["types"]
    assert types == ["opened", "reopened", "synchronize", "edited"]
    *fields, counts = _EVENTS[event]
    jobs = workflow["jobs"]
    roots = [job for job in jobs.values() if "needs" not in job]
    assert roots
    for job in roots:
        assert _evaluate_event(job["if"], *fields) == counts
    group = workflow["concurrency"]["group"]
    own = re.search(
        r"\$\{\{ (github\.event\.action .*) && format\('-edit-\{0\}', github\.run_id\)",
        group,
    )
    assert own, group
    assert _evaluate_event(own[1], *fields) != counts


@pytest.mark.parametrize("name", ["speedups-publish.yml", "python-distributions.yml"])
def test_a_skipped_job_does_not_take_a_real_check_s_name(name: str) -> None:
    """GitHub names a skipped job by the text of its `name`, expressions unread unless
    constant (seen on a trial pull request, 2026-12-24). A plain name would give a text
    edit's skipped job the name of the check that ran, and the newer, skipped one would
    hide a failure."""
    for key, job in _jobs(name).items():
        if key not in ("pypi", "testpypi", "published-files", "published-install"):
            assert re.search(r"\$\{\{ (matrix|github)\.", job["name"]), key


def test_speedups_jobs_follow_the_scope() -> None:
    """The wheels come from ``scope``, and what a pull request that cannot change a
    wheel skips is the Rust checks and the sdist (and `check`, which needs the sdist)."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load((WORKFLOWS / "speedups-publish.yml").read_text())["jobs"]
    include = jobs["wheels"]["strategy"]["matrix"]["include"]
    assert include == "${{ fromJSON(needs.scope.outputs.legs) }}"
    for name in ("rust-checks", "wheels", "sdist"):
        assert jobs[name]["needs"] == "scope"
    for name in ("rust-checks", "sdist"):
        assert jobs[name]["if"] == "needs.scope.outputs.full == 'true'"
    assert "if" not in jobs["wheels"]
    assert jobs["archivey-tests"]["needs"] == "wheels"
    assert "sdist" in jobs["check"]["needs"]
