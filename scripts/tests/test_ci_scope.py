"""`scripts/ci/ci_scope.py` and the `scope` job in ci.yml that uses it.

A pull request or merge group that changes no library, library test, dependency or CI
path skips some jobs: the library legs of the pull request set on a pull request push,
the queue-only jobs in the merge queue. A wrong answer here either runs the whole
matrix for nothing or, worse, lets a library change into main without the legs only the
queue runs, so both the path rule and the wiring are pinned.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "ci_scope.py"
CI = ROOT / ".github" / "workflows" / "ci.yml"
QUEUE_ONLY = ("test-queue", "pypy")
#: The pull request set's library legs: a pull request push skips them when `scope`
#: says ``full=false``; the merge queue always runs them, except `NOT_QUEUED`.
PR_LIBRARY = (
    "test",
    "test-main",
    "test-pull-request",
    "free-threaded-concurrency",
    "format-packages",
    "benchmark",
)
#: The pull request leg that the merge queue leaves to the daily run.
NOT_QUEUED = "test-pull-request"
#: The output each queued leg sets in its last step, per job in the gate's `needs:`.
#: `scope` has none: when it never ran, every job runs.
LEG_RAN = {
    "lint": {"ran": "done"},
    "test": {"ran": "Linux"},
    "test-main": {"linux_ran": "Linux", "windows_ran": "Windows"},
    "free-threaded-concurrency": {"core_ran": "core", "extras_ran": "extras"},
    "format-packages": {"ran": "done"},
    "benchmark": {"ran": "done"},
    "test-queue": {"ran": "macOS"},
    "test-lowest": {"ran": "Linux"},
    "pypy": {"ran": "done"},
}
#: The jobs `scope` can skip in the merge queue.
SKIPPABLE = ("test-queue", "test-lowest", "pypy")
#: The ones of those that a stacked pull request skips.
NOT_STACKED = ("test-main", "test-pull-request", "free-threaded-concurrency")

_spec = importlib.util.spec_from_file_location("ci_scope", SCRIPT)
assert _spec and _spec.loader
scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scope)


@pytest.mark.parametrize(
    "paths",
    [
        ["src/archivey/formats/zip_reader.py"],
        ["docs/index.md", "src/archivey/__init__.py"],
        ["packages/archivey-cpio/src/archivey_cpio/reader.py"],
        ["tests/test_zip.py"],
        ["tests/conftest.py"],
        ["scripts/fixtures/gen_rar_fixtures.py"],
        ["scripts/fixtures/commons_compress/CcList.java"],
        ["pyproject.toml"],
        ["uv.lock"],
        [".github/workflows/ci.yml"],
        [".github/workflows/atheris-fuzz.yml"],
        ["scripts/setup-dev-env.sh"],
        ["scripts/ci/junit_failure_lines.py"],
        ["scripts/ci/ci_scope.py"],
        ["scripts/investigations/scan_archives.py"],
        ["scripts/checks/api_surface.py"],
        # Files outside the code that a library test or a skipped job reads.
        ["benchmarks/harness.py"],
        ["benchmarks/conftest.py"],
        ["docs/api.md"],
        ["dev-docs/api-surface.txt"],
        ["dev-docs/tar-minefield-results.md"],
        ["LICENSE"],
        [".github/workflows/publish.yml"],
        [".github/actions/apt-install/action.yml"],
        [".python-version"],
        [".gitattributes"],
        # A script in no folder yet, or in a new one, counts until it is sorted.
        ["scripts/new_tool.py"],
        ["scripts/newfolder/x.py"],
        # A name that only starts like a NOT_FULL folder.
        ["scripts/reviewer.py"],
        [],
    ],
)
def test_a_library_test_dependency_or_ci_change_runs_everything(
    paths: list[str],
) -> None:
    assert scope.needs_full(paths)


@pytest.mark.parametrize(
    "paths",
    [
        ["scripts/review/review_prep.py", "scripts/review/review_tally.py"],
        # A script with its tests: those run in the lint job, which every run has.
        ["scripts/review/review_prep.py", "scripts/tests/test_review_prep.py"],
        ["scripts/tests/test_ci_scope.py"],
        ["scripts/release/release.py", "scripts/docs/llmstxt_preprocess.py"],
        [".claude/skills/code-review-skill/SKILL.md", "AGENTS.md"],
        [".github/workflows/review-loop.yml"],
        ["dev-docs/review-eval/results.md"],
        # Read by pre-commit on a developer's machine, by no CI job.
        [".pre-commit-config.yaml"],
        [".github/workflows/pr-gate.yml"],
        # Read by the script tests, which the lint job runs on every push.
        ["review/problem-catalogue/catalogue.md"],
        # A name that only starts like a FULL path.
        ["src_notes.md", "pyproject.toml.bak"],
    ],
)
def test_other_changes_are_not_full_paths(paths: list[str]) -> None:
    assert not scope.needs_full(paths)


def test_every_doc_ci_re_includes_for_a_library_test_is_a_full_path() -> None:
    """ci.yml's path filter re-includes a doc file a test reads so a change to it starts
    the workflow. A library test's doc must also be on `FULL`, or that run skips the
    test that reads it."""
    spec = importlib.util.spec_from_file_location(
        "ci_doc_paths", Path(__file__).with_name("test_ci_doc_paths.py")
    )
    assert spec and spec.loader
    doc_paths = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doc_paths)
    library_docs = {
        path: reader
        for path, reader in doc_paths.TEST_READ.items()
        if (ROOT / "tests" / f"{reader}.py").exists()
    }
    assert "docs/api.md" in library_docs, "the scan found nothing"
    uncovered = sorted(p for p in library_docs if not scope.needs_full([p]))
    assert not uncovered, f"add these to FULL: {uncovered}"


def test_a_cut_off_diff_runs_everything() -> None:
    assert scope.needs_full(["AGENTS.md"], truncated=True)


def test_the_script_writes_a_github_output_line() -> None:
    def run(stdin: str, *args: str) -> str:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=stdin,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    assert run("AGENTS.md\n\n") == "full=false\ncore=false\nlowest=false\n"
    assert run("src/archivey/core.py\n") == "full=true\ncore=true\nlowest=false\n"
    assert run("AGENTS.md\nuv.lock\n") == "full=true\ncore=true\nlowest=true\n"
    assert run("AGENTS.md\n", "--truncated") == "full=true\ncore=true\nlowest=true\n"
    package = f"{scope.FORMAT_PACKAGES[0]}src/x.py\n"
    assert run(f"AGENTS.md\n{package}") == "full=true\ncore=false\nlowest=false\n"


def test_the_format_packages_are_the_ones_with_a_plugin_entry_point() -> None:
    found = {
        f"{path.parent.relative_to(ROOT).as_posix()}/"
        for path in (ROOT / "packages").glob("*/pyproject.toml")
        if '"archivey.plugins"' in path.read_text(encoding="utf-8")
    }
    assert found == set(scope.FORMAT_PACKAGES)


@pytest.mark.parametrize(
    "paths",
    [
        ["src/archivey/core.py"],
        ["packages/archivey-speedups/src/lib.rs"],
        ["packages/archivey-cli/pyproject.toml"],
        ["tests/rpm_builder.py"],
        ["uv.lock"],
        [],
    ],
)
def test_a_package_change_with_anything_else_runs_everything(paths: list[str]) -> None:
    assert scope.needs_core(
        [*paths, f"{scope.FORMAT_PACKAGES[0]}x.py"] if paths else []
    )


@pytest.mark.parametrize("paths", [["AGENTS.md"], ["scripts/review/review_prep.py"]])
def test_core_is_never_needed_when_full_is_not(paths: list[str]) -> None:
    assert not scope.needs_full(paths)
    assert not scope.needs_core(paths)


def test_the_full_paths_exist() -> None:
    for path in scope.FULL + scope.NOT_FULL:
        assert (ROOT / path).exists(), path


def test_every_script_the_workflows_run_is_a_full_path() -> None:
    """A script only a skipped job runs (PyPy's JUnit summary, the unar installers)
    would otherwise merge untested. `release.py` is only named in a comment, and
    `scripts/tests/` runs in the lint job, which no group skips."""
    named = set()
    for workflow in (CI, CI.with_name("atheris-fuzz.yml")):
        named |= set(re.findall(r"scripts/[\w./-]*[\w-]", workflow.read_text()))
    assert "scripts/ci/ci_scope.py" in named, "the scan found nothing"
    named -= {"scripts/release/release.py", "scripts/tests"}
    uncovered = sorted(
        n
        for n in named
        if not n.startswith("scripts/tests/") and not scope.needs_full([n])
    )
    assert not uncovered, f"move these out of the NOT_FULL folders: {uncovered}"


def test_every_local_action_the_workflows_use_is_a_full_path() -> None:
    """A composite action only a skipped job uses (the apt install) would otherwise
    first run in the merge queue."""
    used = set()
    for workflow in (CI, CI.with_name("atheris-fuzz.yml")):
        used |= set(re.findall(r"uses:\s*\./([\w./-]*[\w-])", workflow.read_text()))
    assert used, "the scan found nothing"
    assert not sorted(u for u in used if not scope.needs_full([u]))


#: Script paths a library test names only in prose, as a member name inside an
#: archive, or as a path it skips, so not a file the test reads.
_NAMED_NOT_READ = {
    "scripts/release/release.py",
    "scripts/py7zr",
    # tests/test_root_tiers.py: files its old-spelling scan skips.
    "scripts/docs/old_api_anchors.py",
    "scripts/tests/test_old_api_anchors.py",
}


_PART = r"""\s*/\s*["']([\w.-]+)["']"""
_JOIN = re.compile(r"""["']scripts["']((?:""" + _PART + r")+)")


def _script_paths(text: str) -> set[str]:
    """The ``scripts/...`` strings in ``text``, and each ``"scripts" / "a" / "b"`` join
    spelled out to its full path."""
    named = set(re.findall(r"scripts/[\w./-]*[\w-]", text))
    for join in _JOIN.finditer(text):
        named.add("/".join(["scripts", *re.findall(_PART, join[1])]))
    return named


def test_the_scan_spells_out_a_join_into_a_folder() -> None:
    """A join into a NOT_FULL folder must come out whole: its first part alone
    (``scripts/review``) has no trailing slash, so it would count as a full-run path."""
    text = 'SCRIPT = ROOT / "scripts" / "review" / "review_prep.py"\n'
    assert _script_paths(text) == {"scripts/review/review_prep.py"}
    assert not scope.needs_full(["scripts/review/review_prep.py"])


def test_every_script_a_library_test_reads_is_a_full_path() -> None:
    """A library test that reads or runs a script (a fixture generator, a scan it
    checks) must run on every leg when that script changes, or a script edit that breaks
    it on macOS or PyPy only would merge. The scan takes ``scripts/...`` strings and
    ``"scripts" / ...`` joins from every file under ``tests/``."""
    named: set[str] = set()
    joined: set[str] = set()
    for path in (ROOT / "tests").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        named |= _script_paths(text)
        joined |= _script_paths("".join(m[0] for m in _JOIN.finditer(text)))
    assert "scripts/fixtures/gen_rar_fixtures.py" in named, "the scan found nothing"
    assert "scripts/investigations/scan_archives.py" in joined, (
        "no join was spelled out"
    )
    uncovered = sorted(n for n in named - _NAMED_NOT_READ if not scope.needs_full([n]))
    assert not uncovered, f"move these out of the NOT_FULL folders: {uncovered}"


def test_script_tests_are_outside_full() -> None:
    """``scripts/tests/`` is not under ``tests/``, so changing a script test needs only
    the pull request set, which runs it in the lint job."""
    assert not scope.needs_full(["scripts/tests/test_review_prep.py"])
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    runs = [step.get("run", "") for step in jobs["lint"]["steps"]]
    assert any("pytest scripts/tests" in run for run in runs)
    assert "scope" not in _needs(jobs["lint"])


def _needs(job: dict) -> list[str]:
    """A job's `needs:`, which YAML gives as a string for one and a list for more."""
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def test_the_queue_only_jobs_wait_on_scope_and_run_when_it_did_not() -> None:
    """Each queue-only job needs `scope` and runs unless it said `full=false`, so a
    skipped scope (the daily run, a dispatch) or a failed one runs them. The lint job
    runs it with the dev group, which has PyYAML."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    assert jobs["scope"]["if"] == (
        "github.event_name == 'merge_group' || github.event_name == 'pull_request'"
    )
    for name in QUEUE_ONLY:
        job = jobs[name]
        assert _needs(job) == ["scope"], name
        assert "!cancelled()" in job["if"], name
        assert "needs.scope.outputs.core != 'false'" in job["if"], name
    assert jobs["scope"]["outputs"]["core"] == "${{ steps.scope.outputs.core }}"
    # The gate fails a group whose scope failed, and every queue-only job counts.
    assert {"scope", *QUEUE_ONLY} <= set(_needs(jobs["gate"]))
    # Besides those, only the pull request set's library legs wait on scope; lint,
    # which runs the script tests, starts at once.
    waiting = {n for n, j in jobs.items() if "scope" in _needs(j)}
    assert waiting - {"gate"} == {*QUEUE_ONLY, *PR_LIBRARY, "test-lowest"}


@pytest.mark.parametrize(
    "paths",
    [
        ["pyproject.toml"],
        ["uv.lock"],
        [".github/workflows/ci.yml"],
        [".python-version"],
    ],
)
def test_a_dependency_or_ci_change_runs_the_minimum_versions(paths: list[str]) -> None:
    assert scope.needs_lowest(paths)
    assert scope.needs_full(paths)


@pytest.mark.parametrize(
    "paths",
    [
        ["src/archivey/core.py"],
        ["tests/test_zip.py"],
        ["packages/archivey-cli/src/archivey_cli/main.py"],
        ["pyproject.toml.bak"],
    ],
)
def test_a_code_change_alone_skips_the_minimum_versions(paths: list[str]) -> None:
    assert not scope.needs_lowest(paths)


def test_an_unknown_diff_runs_the_minimum_versions() -> None:
    assert scope.needs_lowest([])
    assert scope.needs_lowest(["src/archivey/core.py"], truncated=True)


def test_every_minimum_versions_path_is_a_full_path() -> None:
    """So ``lowest=true`` never comes with ``full=false``."""
    for path in scope.DEPS:
        assert scope.needs_full([path]), path
        assert (ROOT / path).exists(), path


def test_the_minimum_versions_leg_runs_unless_scope_said_lowest_false() -> None:
    """`test-lowest` never runs on a pull request; in the merge queue it runs when
    `scope` found a dependency or CI path (or failed); the daily run and a dispatch
    skip `scope` and run it. The gate needs it, so a failure ejects the group."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    job = jobs["test-lowest"]
    assert _needs(job) == ["scope"]
    assert job["if"] == (
        "${{ !cancelled() && github.event_name != 'pull_request' "
        "&& needs.scope.outputs.lowest != 'false' }}"
    )
    assert "test-lowest" in _needs(jobs["gate"])
    assert jobs["scope"]["outputs"]["lowest"] == "${{ steps.scope.outputs.lowest }}"
    rows = job["strategy"]["matrix"]["include"]
    assert [row["install"] for row in rows] == ["all-lowest"]
    others = [
        row
        for name in (
            "test",
            "test-main",
            "test-pull-request",
            "test-queue",
            "test-daily",
        )
        for row in jobs[name]["strategy"]["matrix"]["include"]
    ]
    assert all(row["install"] != "all-lowest" for row in others)


def test_a_script_only_pull_request_skips_the_library_legs_only_there() -> None:
    """Each library leg of the pull request set runs unless it is a pull request push
    whose scope said `full=false`: the merge queue (but for `NOT_QUEUED`), the daily run
    and a dispatch run it, and so does a pull request whose scope failed or found library paths."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    expected = (
        "${{ !cancelled() && (github.event_name != 'pull_request' "
        "|| needs.scope.outputs.full != 'false') }}"
    )
    for name in PR_LIBRARY:
        job = jobs[name]
        assert _needs(job) == ["scope"], name
        if name not in NOT_STACKED:
            assert job["if"] == expected, name
        assert (name in _needs(jobs["gate"])) == (name != NOT_QUEUED), name
    env = next(
        step["env"] for step in jobs["scope"]["steps"] if step.get("id") == "scope"
    )
    assert "github.event.pull_request.base.sha" in env["BASE"]
    assert "github.event.pull_request.head.sha" in env["HEAD"]


def test_a_stacked_pull_request_runs_one_library_leg() -> None:
    """A pull request whose base is not main skips `NOT_STACKED`; one to main runs them
    when its scope says so. The merge queue (but for `NOT_QUEUED`), the daily run and a
    dispatch run them whatever the base, and the gate waits for the ones the queue
    runs."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    for name in NOT_STACKED:
        queue = "github.event_name != 'merge_group' && " if name == NOT_QUEUED else ""
        assert jobs[name]["if"] == (
            f"${{{{ !cancelled() && {queue}(github.event_name != 'pull_request' "
            "|| (needs.scope.outputs.full != 'false' "
            "&& github.event.pull_request.base.ref == 'main')) }}"
        ), name
        assert (name in _needs(jobs["gate"])) == (name != NOT_QUEUED), name
    rows = jobs["test"]["strategy"]["matrix"]["include"]
    assert [(r["os"], r["python-version"], r["install"]) for r in rows] == [
        ("ubuntu-latest", "3.15", "all")
    ]


def test_every_queued_leg_says_that_it_ran() -> None:
    """A leg that gets no runner can leave its job's result green (2026-12-22), so each
    one reports that it ran, and the gate asks for every report."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    assert set(_needs(jobs["gate"])) == {"scope", *LEG_RAN}
    for name, outputs in LEG_RAN.items():
        assert jobs[name]["outputs"] == {
            key: f"${{{{ steps.ran.outputs.{leg} }}}}" for key, leg in outputs.items()
        }, name
        # The last step, with no condition: a leg that failed or was cut off never
        # gets to it.
        last = jobs[name]["steps"][-1]
        assert last["id"] == "ran" and "if" not in last, name
        if name == "free-threaded-concurrency":
            line = "${{ matrix.install }}"
        else:
            line = "done" if "done" in outputs.values() else "$RUNNER_OS"
        assert last["run"] == f'echo "{line}=true" >> "$GITHUB_OUTPUT"', name
        if line == "$RUNNER_OS":
            # Windows runs a step in PowerShell unless it says otherwise, and there
            # neither variable is set.
            assert last["shell"] == "bash", name
    # One output per leg: two legs on one system would hide each other.
    for name in ("test", "test-main", "test-queue", "test-lowest"):
        rows = jobs[name]["strategy"]["matrix"]["include"]
        names = {"ubuntu": "Linux", "windows": "Windows", "macos": "macOS"}
        assert sorted(names[row["os"].split("-")[0]] for row in rows) == sorted(
            LEG_RAN[name].values()
        ), name


def test_the_gate_takes_a_machine_only_to_fail() -> None:
    """GitHub counts a skipped job as a passed required check. So the queue's gate is
    skipped when nothing failed, and does not wait for a runner (17 to 60 minutes on
    2026-12-23) to say so. `always()` is what makes GitHub evaluate the condition after
    a failed job: without it the gate would be skipped, and pass, exactly then."""
    yaml = pytest.importorskip("yaml")
    gate = yaml.safe_load(CI.read_text())["jobs"]["gate"]
    asks = [
        f"|| (needs.{job}.result != 'skipped' && needs.{job}.outputs.{key} != 'true')"
        if job in SKIPPABLE
        else f"|| needs.{job}.outputs.{key} != 'true'"
        for job, outputs in LEG_RAN.items()
        for key in outputs
    ]
    assert " ".join(gate["if"].split()) == (
        "${{ always() && github.event_name == 'merge_group' && ("
        "contains(needs.*.result, 'failure') "
        "|| contains(needs.*.result, 'cancelled') " + " ".join(asks) + ") }}"
    )
    # Once it runs, it always fails: the last step has no condition.
    last = gate["steps"][-1]
    assert "if" not in last
    assert last["run"].strip().endswith("exit 1")
    # The pull request's stand-in of the same name needs no machine either.
    pr_gate = yaml.safe_load((CI.parent / "pr-gate.yml").read_text())["jobs"]["gate"]
    assert (pr_gate["name"], pr_gate["if"]) == (gate["name"], False)


def test_the_queue_runs_each_free_threaded_python_and_install_once() -> None:
    """A pull request runs 3.13t both ways. The merge queue runs 3.13t core-only,
    the oldest free-threaded build, and 3.15t with extras. The daily run and a dispatch
    run all four."""
    yaml = pytest.importorskip("yaml")
    job = yaml.safe_load(CI.read_text())["jobs"]["free-threaded-concurrency"]
    include = job["strategy"]["matrix"]["include"]
    pull, queue, every = (
        [(leg["python"], leg["install"]) for leg in json.loads(text)]
        for text in re.findall(r"'(\[.*?\])'", include)
    )
    assert re.sub(r"'\[.*?\]'", "_", include) == (
        "${{ fromJSON(github.event_name == 'pull_request' && _ "
        "|| github.event_name == 'merge_group' && _ || _) }}"
    )
    assert pull == [("3.13t", "core"), ("3.13t", "extras")]
    assert queue == [("3.13t", "core"), ("3.15t", "extras")]
    assert sorted(every) == [
        (python, install)
        for python in ("3.13t", "3.15t")
        for install in ("core", "extras")
    ]


def test_the_daily_only_legs_run_on_the_daily_run_and_a_dispatch_only() -> None:
    """`test-daily` (the Pythons between min and max, macOS and Windows on every one but
    the max, core-only on the max and the prerelease) and the distribution unar packages
    never run on a pull request or in the merge queue, and the release gates still see
    them because they dispatch ci.yml.
    The gate does not wait on it: it would be skipped in every merge group anyway."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    for name in ("test-daily", "unar-distro-packages"):
        assert jobs[name]["if"] == (
            "${{ github.event_name == 'schedule' "
            "|| github.event_name == 'workflow_dispatch' }}"
        ), name
        assert not _needs(jobs[name]), name
        assert name not in _needs(jobs["gate"]), name

    def legs(name: str) -> set[tuple[str, str, str]]:
        return {
            (row["os"], row["python-version"], row["install"])
            for row in jobs[name]["strategy"]["matrix"]["include"]
        }

    daily = legs("test-daily")
    assert daily == {
        ("ubuntu-latest", "3.12", "all"),
        ("ubuntu-latest", "3.13", "all"),
        ("ubuntu-latest", "3.14", "all"),
        ("macos-latest", "3.11", "all"),
        ("macos-latest", "3.12", "all"),
        ("macos-latest", "3.13", "all"),
        ("macos-latest", "3.14", "all"),
        ("windows-latest", "3.11", "all"),
        ("windows-latest", "3.12", "all"),
        ("windows-latest", "3.13", "all"),
        ("windows-latest", "3.14", "all"),
        ("ubuntu-latest", "3.15", "core-only"),
        ("ubuntu-latest", "3.16", "core-only"),
    }
    queued = legs("test") | legs("test-main") | legs("test-queue")
    assert queued == {
        ("ubuntu-latest", "3.15", "all"),
        ("ubuntu-latest", "3.11", "core-only"),
        ("windows-latest", "3.15", "all"),
        ("macos-15-intel", "3.15", "all"),
    }
    assert not daily & queued
    # Only a prerelease leg may fail without failing the run.
    rows = jobs["test-daily"]["strategy"]["matrix"]["include"]
    assert [r["python-version"] for r in rows if r.get("prerelease")] == ["3.16"]
    assert jobs["test-daily"]["continue-on-error"] == (
        "${{ matrix.prerelease == true }}"
    )
    # Each platform keeps a leg in the queue.
    queued_os = {os for os, _, _ in queued}
    # macOS on Intel there: GitHub runs out of Apple silicon runners (2026-12-22).
    assert {"ubuntu-latest", "macos-15-intel", "windows-latest"} <= queued_os
    on = yaml.safe_load(CI.read_text())[True]
    assert "schedule" in on and "workflow_dispatch" in on
    # The release gate's dispatch is the legs' only run between daily runs.
    spec = importlib.util.spec_from_file_location(
        "release_script_gate", ROOT / "scripts" / "release" / "release.py"
    )
    assert spec and spec.loader
    release = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = release
    spec.loader.exec_module(release)
    assert "ci.yml" in release.RELEASE_GATE_WORKFLOWS


def test_the_newest_releases_legs_run_on_the_daily_run_and_a_dispatch_only() -> None:
    """`test-newest` installs every dependency at its newest allowed release instead of
    uv.lock's pin, so an upstream release that breaks a fresh install turns the daily
    run red. It never runs on a pull request or in the merge queue, where a release
    would eject pull requests that did not cause it, and no other leg ignores the
    lock this way."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    job = jobs["test-newest"]
    assert job["if"] == (
        "${{ github.event_name == 'schedule' "
        "|| github.event_name == 'workflow_dispatch' }}"
    )
    assert not _needs(job)
    assert "test-newest" not in _needs(jobs["gate"])
    rows = job["strategy"]["matrix"]["include"]
    assert {row["install"] for row in rows} == {"all-newest"}
    assert {row["python-version"] for row in rows} == {"3.11", "3.15"}
    others = [
        row
        for name in (
            "test",
            "test-main",
            "test-pull-request",
            "test-queue",
            "test-lowest",
            "test-daily",
        )
        for row in jobs[name]["strategy"]["matrix"]["include"]
    ]
    assert all(row["install"] != "all-newest" for row in others)
    # The leg shares the [all] steps, and its install step re-locks with --upgrade.
    steps = job["steps"]
    install = next(s for s in steps if s.get("if") == "matrix.install == 'all-newest'")
    assert "uv lock --upgrade" in install["run"]
    # Every [all] test step runs on it: a skipped step passes, so a leg whose test
    # steps listed only 'all' and 'all-lowest' would install and stay green.
    runs = [s for s in steps if s.get("name", "").startswith("Run ")]
    runs = [s for s in runs if "core-only" not in s["name"]]
    runs = [s for s in runs if s["if"] != "matrix.case_ignoring_disk"]
    assert len(runs) == 4, [s["name"] for s in runs]
    assert all(s["if"] == "startsWith(matrix.install, 'all')" for s in runs)
    # It runs releases nobody reviewed yet, so it saves no cache other jobs restore
    # and gets a read-only token.
    assert job["permissions"] == {"contents": "read"}
    setup_uv = next(s for s in steps if s.get("name") == "Install uv")
    assert setup_uv["with"]["enable-cache"] == "${{ matrix.install != 'all-newest' }}"
    caches = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache")]
    linux = [s for s in caches if "runner.os == 'Linux'" in s["if"]]
    assert linux and all("matrix.install != 'all-newest'" in s["if"] for s in linux)
    assert all(row["os"].startswith("ubuntu") for row in rows)


def test_one_pull_request_leg_tests_a_case_ignoring_disk() -> None:
    """The steps run on the row that sets `case_ignoring_disk`. A step whose condition is
    false passes, so a renamed or dropped key would stop these tests with nothing red."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]
    rows = [
        (name, row["os"], row["install"])
        for name in (
            "test",
            "test-main",
            "test-pull-request",
            "test-queue",
            "test-daily",
        )
        for row in jobs[name]["strategy"]["matrix"]["include"]
        if row.get("case_ignoring_disk")
    ]
    assert rows == [("test-pull-request", "ubuntu-24.04", "all")]
    make, run = (
        s
        for s in jobs["test-pull-request"]["steps"]
        if "case-ignoring" in s.get("name", "")
    )
    assert make["if"] == run["if"] == "matrix.case_ignoring_disk"
    # The last line of the make step: red when the disk keeps the two spellings apart.
    probe = f"test -e {run['env']['TMPDIR']}/probe/README"
    assert make["run"].rstrip().endswith(probe)
    assert "tests/test_extraction*.py" in run["run"]


def test_two_linux_legs_stay_on_the_older_lts_image() -> None:
    """Linux follows ubuntu-latest, except the 3.11 [all] leg that a pull request
    to main runs and the 3.11 [all-lowest] leg, which stay on ubuntu-24.04 so the older
    LTS image (compiler, libarchive, rpm) keeps a run."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]

    def rows(name: str) -> set[tuple[str, str, str]]:
        return {
            (row["os"], row["python-version"], row["install"])
            for row in jobs[name]["strategy"]["matrix"]["include"]
        }

    assert ("ubuntu-24.04", "3.11", "all") in rows("test-pull-request")
    assert ("ubuntu-24.04", "3.11", "all-lowest") in rows("test-lowest")
    for name in ("test-pull-request", "test-daily"):
        assert jobs[name]["runs-on"] == "${{ matrix.os }}", name


def test_the_queues_linux_jobs_wait_in_their_own_line() -> None:
    """Each `runs-on` name appears to have its own line at GitHub. Pull requests ask for
    ubuntu-latest, so every Linux job of a merge group asks for the same image by its
    own name and does not wait behind them. Check names keep saying ubuntu-latest."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(CI.read_text())["jobs"]
    queued = {name: jobs[name] for name in ("gate", *_needs(jobs["gate"]))}
    for file in ("docs-checks.yml", "approvals-merge-queue.yml"):
        queued |= yaml.safe_load((CI.parent / file).read_text())["jobs"]
    fixed = (
        "${{ github.event_name == 'merge_group' && 'ubuntu-26.04' || 'ubuntu-latest' }}"
    )
    by_leg = (
        "${{ github.event_name == 'merge_group' && matrix.os == 'ubuntu-latest' "
        "&& 'ubuntu-26.04' || matrix.os }}"
    )
    assert len(queued) > 12
    for name, job in queued.items():
        has_os = "os:" in yaml.safe_dump(job.get("strategy", {}))
        assert job["runs-on"] == (by_leg if has_os else fixed), name
