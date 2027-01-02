"""`scripts/review/review_prep.py`, the checks an implementer runs before adding the `review` label.

The diff parsing runs on a real ``git diff`` from a scratch repository; the reports are pure
functions over text and are tested on it directly. The pytest call in ``red-on-base`` is
not run here.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "review" / "review_prep.py"

_spec = importlib.util.spec_from_file_location("review_prep", SCRIPT)
assert _spec is not None and _spec.loader is not None
prep = importlib.util.module_from_spec(_spec)
# `scripts/` is not a package; `@dataclass` looks its module up by name while executing.
sys.modules["review_prep"] = prep
_spec.loader.exec_module(prep)
_gate_spec = importlib.util.spec_from_file_location(
    "review_loop_gate", ROOT / "scripts" / "review" / "review_loop_gate.py"
)
assert _gate_spec is not None and _gate_spec.loader is not None
gate = importlib.util.module_from_spec(_gate_spec)
sys.modules.setdefault("review_loop_gate", gate)
_gate_spec.loader.exec_module(gate)

BEFORE = {
    "src/archivey/a.py": """\
class Reader:
    def open_member(self):
        if short:
            raise TruncatedError("short")
        return 1


class OldName:
    pass


def other():
    return 2
""",
    "src/archivey/gone.py": """\
MAX_THING = 4


def helper():
    raise ValueError("x")
""",
    "src/archivey/old_mod.py": "".join(f"LINE_{i} = {i}\n" for i in range(20)),
    "docs/x.md": "one\ntwo\nthree\n",
}
AFTER = {
    "src/archivey/a.py": BEFORE["src/archivey/a.py"]
    .replace("TruncatedError", "CorruptionError")
    .replace("OldName", "NewName")
    .replace("return 2", "x = 1\n    return 2"),
    "src/archivey/sub/new_mod.py": BEFORE["src/archivey/old_mod.py"],
    "docs/x.md": "one\ntwo\nthree\nnew line\n",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)


@pytest.fixture(scope="module")
def diff(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A real ``git diff -U0`` under this repo's `.gitattributes`, not a hand-written one:
    the hunk header the raise filter keys on is whatever git emits here."""
    repo = tmp_path_factory.mktemp("repo")
    _git(repo, "init", "-q")
    shutil.copy(ROOT / ".gitattributes", repo / ".gitattributes")
    _write(repo, BEFORE)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    for path in BEFORE:
        (repo / path).unlink()
    _write(repo, AFTER)
    _git(repo, "add", "-A")
    return _git(repo, "diff", "-U0", "-M", "--cached")


def test_parse_diff_keeps_line_numbers_deletions_and_renames(diff: str) -> None:
    files = {f.path: f for f in prep.parse_diff(diff)}
    assert set(files) == {
        "src/archivey/a.py",
        "src/archivey/gone.py",
        "src/archivey/sub/new_mod.py",
        "docs/x.md",
    }
    assert files["docs/x.md"].added == [(4, "new line")]
    assert (13, "    x = 1") in files["src/archivey/a.py"].added
    # Deleting a module is the commonest way a name disappears; its lines must count.
    gone = files["src/archivey/gone.py"]
    assert gone.deleted and gone.removed[0][1] == "MAX_THING = 4"
    # A pure rename has no hunks at all.
    moved = files["src/archivey/sub/new_mod.py"]
    assert moved.renamed_from == "src/archivey/old_mod.py" and not moved.removed


def test_moved_claims_finds_removed_names_dropped_raises_and_modules(diff: str) -> None:
    moved = prep.moved_claims(prep.parse_diff(diff))
    names = {m.old for m in moved if m.kind == "name"}
    assert names == {"OldName", "MAX_THING", "helper"}
    raises = {(m.old, m.near) for m in moved if m.kind == "raise"}
    # The method, not the class: needs `*.py diff=python` in `.gitattributes`.
    assert ("TruncatedError", "open_member") in raises
    modules = {(m.old, m.where) for m in moved if m.kind == "module"}
    assert modules == {
        ("archivey.old_mod", "moved to src/archivey/sub/new_mod.py"),
        ("archivey/old_mod.py", "moved to src/archivey/sub/new_mod.py"),
        ("archivey.gone", "deleted"),
        ("archivey/gone.py", "deleted"),
    }


def test_a_type_still_raised_elsewhere_in_the_file_has_not_stopped(diff: str) -> None:
    head = {"src/archivey/a.py": "def f():\n    raise TruncatedError('other site')\n"}
    moved = prep.moved_claims(prep.parse_diff(diff), head.get)
    assert "TruncatedError" not in {m.old for m in moved if m.kind == "raise"}


def test_a_name_defined_again_is_not_moved(diff: str) -> None:
    diff = diff.replace("+class NewName:", "+class OldName(Base):")
    names = {
        m.old for m in prep.moved_claims(prep.parse_diff(diff)) if m.kind == "name"
    }
    assert "OldName" not in names


def test_sweep_reports_a_doc_still_naming_a_removed_name(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    page = tmp_path / "dev-docs" / "topics" / "x.md"
    page.parent.mkdir(parents=True)
    page.write_text("The reader uses `OldName`.\nUnrelated OldNamed line.\n")
    report = prep.sweep([prep.Moved("name", "OldName", "src/a.py")], [page])
    assert report[0].startswith("`OldName` is no longer defined")
    assert report[1:] == ["    dev-docs/topics/x.md:1: The reader uses `OldName`."]


def test_sweep_only_reports_a_raise_where_the_doc_names_the_function(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    near = tmp_path / "near.md"
    near.write_text("`open_member` raises `TruncatedError` on a short read.\n")
    far = tmp_path / "far.md"
    far.write_text("Everything else raises `TruncatedError`.\n")
    moved = [prep.Moved("raise", "TruncatedError", "src/a.py", "open_member")]
    report = prep.sweep(moved, [near, far])
    assert [line for line in report if line.startswith("    ")] == [
        "    near.md:1: `open_member` raises `TruncatedError` on a short read."
    ]


def test_width_is_the_line_width_check(monkeypatch) -> None:
    head = "Intro.\n" + "p " * 60 + "\n```\n" + "c" * 148 + "\n```\n"
    monkeypatch.setattr(prep, "base_text", lambda rev, path: head)
    # Line 2 is prose over 100; line 4 is inside a fence. Python is ruff's, not this.
    diff = prep.FileDiff("docs/x.md", added=[(2, "p " * 60), (4, "c" * 148)])
    source = prep.FileDiff("src/archivey/x.py", added=[(7, "# " + "c" * 120)])
    assert prep.width([diff, source]) == ["docs/x.md:2: 120 columns > 100"]


def test_outcome_names_what_a_non_red_run_means() -> None:
    assert prep._outcome(0, "") == "passes"
    assert prep._outcome(1, "F\n1 failed in 0.12s\n") == "fails"
    # Exit 1 is also `python -m pytest` with no pytest installed: not a failure.
    assert prep._outcome(1, "/usr/bin/python3: No module named pytest").startswith(
        "errors at collection"
    )
    assert prep._outcome(1, "").startswith("did not run")
    assert (
        prep._outcome(4, "ERROR: not found: tests/x.py::nope")
        == "not found (check the id)"
    )
    imported = "E   ImportError: cannot import name 'thing' from 'archivey.x'"
    assert prep._outcome(2, imported).startswith("errors at collection: ImportError")


def test_tier_is_light_only_when_every_path_is_maintainer_prose_or_tests() -> None:
    light = prep.tier(["dev-docs/x.md", "tests/test_x.py", "mkdocs.yml", "NOTES.md"])
    assert (light.name, light.api_changed, light.api_paths) == ("light", False, [])
    # A change is the plan that code follows, and a nested `.md` outside the light
    # folders is not prose.
    assert (
        prep.tier(["dev-docs/x.md", "openspec/changes/x/design.md"]).name == "standard"
    )
    # User docs get the Opus round, so they are standard.
    for user_docs in ("docs/extracting.md", "README.md", "CHANGELOG.md", "SECURITY.md"):
        assert prep.tier([user_docs]).name == "standard", user_docs
    assert prep.tier(["src/archivey/core.py", "tests/test_x.py"]).name == "standard"
    # The scripts' own tests are tests too; the script they test is not.
    assert prep.tier(["scripts/tests/test_review_shape.py"]).name == "light"
    assert prep.tier(["scripts/review/conflict_notice.py"]).name == "standard"
    assert prep.tier([]).name == "standard"
    # Gates and contracts inside the light folders are taken back out.
    for gate in ("tests/conftest.py", "dev-docs/threat-model.md"):
        assert prep.tier([gate]).name == "standard", gate
    # So are an agent's own instructions, wherever they live.
    for instructions in (
        "AGENTS.md",
        ".claude/skills/steward/SKILL.md",
        ".cursor/x.md",
    ):
        assert prep.tier([instructions]).name == "standard", instructions


def test_tier_path_lists_name_paths_that_exist() -> None:
    # A renamed file would stop matching and quietly drop its pull requests to standard.
    for entry in (
        prep.DEEP_SECURITY
        + prep.DEEP_CORE
        + prep.PROCESS_FILES
        + prep.NEW_PARSER_DIRS
        + (prep.API_SURFACE, prep.SPEEDUPS_API)
        + prep.NOT_LIGHT
        + tuple(prep.MAINTAINER_FILES)
    ):
        path = ROOT / entry
        assert path.is_dir() if entry.endswith("/") else path.is_file(), entry
    assert (ROOT / prep.WORKFLOWS).is_dir()
    assert (ROOT / prep.THREAT_MODEL).is_file()
    assert (ROOT / prep.CONFIG).is_file()


def test_required_checks_are_job_names_in_the_workflows() -> None:
    names = {
        line.strip().removeprefix("name: ")
        for wf in (ROOT / prep.WORKFLOWS).glob("*.yml")
        for line in wf.read_text().splitlines()
        if line.strip().startswith("name: ")
    }
    for check in prep.REQUIRED_CHECKS:
        assert check in names, check


def test_the_review_rules_are_standard_with_the_pass_and_an_agent_merges_them() -> None:
    """A pull request is reviewed under its own copy of these. They are not deep
    (maintainer, 2026-11-22): every one gets the security pass with the pull request's
    author as the attacker. Since 2026-12-16 an agent merges them, the merge gate's own
    files included (maintainer: "let's change it so you can merge everything unless
    it's something I actually care about")."""
    for rules in (
        ".github/review-loop-prompt.md",
        ".claude/skills/code-review-skill/SKILL.md",
        "scripts/review/review_shape.py",
        ".github/workflows/ci.yml",
        "scripts/review/review_loop_gate.py",
        "scripts/review/review_loop_close.sh",
        "scripts/review/review_prep.py",
        ".github/workflows/review-loop.yml",
        ".github/workflows/risk-label.yml",
    ):
        t = prep.tier([rules])
        assert (t.name, t.process) == ("standard", [rules]), rules
        assert "security pass: yes" in prep.tier_report(t), rules
        assert prep.maintainer_decisions([prep.FileDiff(rules)]) == [], rules


def test_the_release_path_goes_to_the_maintainer() -> None:
    for release in (
        "scripts/release/release.py",
        ".github/workflows/publish.yml",
        ".github/workflows/speedups-publish.yml",
    ):
        assert prep.maintainer_decisions([prep.FileDiff(release)]) == [
            f"touches the release path: {release}"
        ], release


def test_an_edit_to_the_merge_rule_is_an_agent_merge() -> None:
    """The prose the merging agent follows is reviewed like any other process file; the
    tier and the merge line still come from the base branch's script, so a pull request
    cannot change the rule it merges under."""
    for path in (
        "AGENTS.md",
        ".claude/skills/address-review-findings/SKILL.md",
        "dev-docs/review-loop.md",
        "dev-docs/design-rules.md",
    ):
        rewrite = _diff(
            path, added=["Merge once CI is green."], removed=["Run the script."]
        )
        assert prep.maintainer_decisions([rewrite]) == [], path
    assert prep.tier(["dev-docs/review-loop.md"]).name == "standard"


def test_tier_is_deep_on_a_change_to_a_shared_layers_code() -> None:
    safety = prep.tier(["src/archivey/internal/extraction.py", "docs/x.md"])
    assert safety.name == "deep"
    assert safety.reasons == ["shared layer: src/archivey/internal/extraction.py"]
    assert prep.tier(["src/archivey/internal/external/unar.py"]).name == "deep"
    core = prep.tier(["src/archivey/internal/streams/verify.py"])
    assert prep.tier_report(core)[:2] == [
        "tier: deep",
        "  deep: shared layer: src/archivey/internal/streams/verify.py",
    ]
    # A docstring or a comment alone does not count.
    docs_only = prep.tier(["src/archivey/config.py"], code_changed=lambda p: False)
    assert docs_only.name == "standard"
    # A directory entry matches by prefix, a file entry only exactly.
    assert prep.tier(["src/archivey/paths.pyi"]).name == "standard"


def test_code_changed_ignores_docstrings_and_comments() -> None:
    before = 'def f():\n    """Old."""\n    return 1  # one\n'
    assert not prep._code_changed(before, 'def f():\n    """New."""\n    return 1\n')
    assert not prep._code_changed(before, "def f():\n    return 1\n")
    assert prep._code_changed(before, 'def f():\n    """Old."""\n    return 2\n')
    # A string that is not the first statement is code.
    assert prep._code_changed("x = 1\n", 'x = 1\n"s"\n')
    assert prep._code_changed(None, "x = 1\n")
    assert prep._code_changed("x = (\n", "x = 1\n")
    # A type-checker or lint directive is not a plain comment.
    plain = "def f() -> int:\n    return g()\n"
    for directive in (
        "# pyrefly: ignore[bad-return]",
        "# type: ignore",
        "# noqa: E501",
    ):
        assert prep._code_changed(plain, plain.replace("g()", f"g()  {directive}"))
    assert not prep._code_changed(
        plain.replace("g()", "g()  # ty: ignore"),
        plain.replace("g()", "g()  #  ty: ignore"),
    )


def test_a_commit_trailer_raises_the_tier_and_nothing_lowers_it() -> None:
    # The trailer values `tier_trailer_values` returns, one per line.
    assert prep.raised_tiers("deep (resumable state)\n\nDeep\n") == [
        "resumable state",
        "",
    ]
    assert prep.raised_tiers("standard\n") == []
    # Only one pair around the whole reason is unwrapped.
    assert prep.raised_tiers(
        "deep (a) and (b)\ndeep (nested (parens))\ndeep (why) extra\ndeep (open\n"
    ) == ["(a) and (b)", "nested (parens)", "(why) extra", "(open"]
    t = prep.tier(["src/archivey/core.py"], raised=["resumable state"])
    assert (t.name, t.reasons) == ("deep", ["raised in a commit: resumable state"])
    assert prep.tier(["dev-docs/x.md"], raised=[""]).reasons == [
        "raised in a commit: (no reason given)"
    ]


def test_the_merge_line_names_the_maintainers_decisions() -> None:
    t = prep.tier(["scripts/release/release.py"])
    t.maintainer = ["touches the release path: scripts/release/release.py"]
    # AGENTS.md, the risk-label workflow and the PR template quote the first line.
    assert prep.tier_report(t)[-2:] == [
        "merge: the maintainer merges this one",
        "  maintainer decision: touches the release path: scripts/release/release.py",
    ]
    # With no decision, the line names what must approve first: the Opus pass runs on
    # the tiers review_loop_gate.py lists, and Codex or Cursor on deep alone.
    assert gate.OPUS_PASS_TIERS == {"standard", "deep"}
    for paths, line in (
        (
            ["src/archivey/internal/extraction.py"],
            "the Opus pass and a Codex or Cursor review approve",
        ),
        ([".github/workflows/ci.yml"], "the Opus pass approves"),
        (["src/archivey/core.py"], "the Opus pass approves"),
        (["dev-docs/x.md"], "the review approves"),
        (["docs/x.md"], "the Opus pass approves"),
    ):
        assert prep.tier_report(prep.tier(paths))[-1] == (
            f"merge: an agent merges once {line} and CI is green"
        ), paths


def _diff(path: str, added: list[str] = (), removed: list[str] = ()) -> prep.FileDiff:
    return prep.FileDiff(
        path,
        added=[(n, t) for n, t in enumerate(added, 1)],
        removed=[("", t) for t in removed],
    )


def test_maintainer_decisions_in_the_api_surface() -> None:
    api = _diff(
        prep.API_SURFACE,
        added=[
            "class archivey.types.AbortOn(StrEnum, Flag)",  # same name: not a removal
            "class archivey.NewThing",
            "init archivey.NewThing(x: int) -> None",  # not top level by kind
            "method archivey.types.AbortOn.helper(self) -> None",  # not top level
            "module archivey.extras",
            "cli-verb verify",
            # A widened type and a new optional parameter take nothing away.
            "method archivey.R.open(self, name: str | bytes, *, mode: str = 'r') -> X",
            # A removed parameter, a narrowed choice, a renamed wire string do.
            "method archivey.R.get(self, name: str) -> X",
            # Moving a positional parameter, or putting a new one before it, breaks a
            # positional call; a new keyword-only one does not.
            "method archivey.R.swap(self, b: int, a: int) -> X",
            "method archivey.R.ins(self, new: int, a: int) -> X",
            "method archivey.R.kw(self, a: int, *, new: int = 0) -> X",
            "cli-option extract --overwrite [action=Store choices={error, rename}]",
            "value archivey.types.AbortOn.BLOCKED_MEMBER = 'blocked'",
            "alias archivey.AbortOnStr = Literal['blocked']",
        ],
        removed=[
            "class archivey.types.AbortOn(StrEnum)",
            "field archivey.Member.size: int",
            "# a comment",
            "method archivey.R.open(self, name: str) -> X",
            "method archivey.R.get(self, name: str, default: X | None = None) -> X",
            "method archivey.R.swap(self, a: int, b: int) -> X",
            "method archivey.R.ins(self, a: int) -> X",
            "method archivey.R.kw(self, a: int) -> X",
            "cli-option extract --overwrite [action=Store choices={error, rename, skip}]",
            "value archivey.types.AbortOn.BLOCKED_MEMBER = 'blocked_member'",
            "alias archivey.AbortOnStr = Literal['blocked_member']",
        ],
    )
    assert prep.maintainer_decisions([api]) == [
        "removes or renames a public name: field archivey.Member.size",
        "removes a public value: alias archivey.AbortOnStr blocked_member",
        "removes a public value: cli-option extract --overwrite skip",
        "removes a parameter: method archivey.R.get default",
        "reorders positional parameters: method archivey.R.ins",
        "reorders positional parameters: method archivey.R.swap",
        "removes a public value: value archivey.types.AbortOn.BLOCKED_MEMBER 'blocked_member'",
        "adds a top-level name: class archivey.NewThing",
        "adds a top-level name: cli-verb verify",
        "adds a top-level name: module archivey.extras",
    ]


def test_maintainer_decisions_in_config_workflows_and_decisions() -> None:
    config = _diff(
        prep.CONFIG,
        added=[
            "    max_ratio: float | None = _InheritedFloat(600.0)",
            "    # max_x = 1",
        ],
        removed=["    max_ratio: float | None = _InheritedFloat(800.0)"],
    )
    assert prep.maintainer_decisions([config]) == [
        f"changes a default in {prep.CONFIG}: max_ratio"
    ]
    # A changed annotation keeps the default; a method's parameter is not a field.
    retyped = _diff(
        prep.CONFIG,
        added=[
            "    max_ratio: int | None = 800.0",
            "        input_size: int | None = 5,",
        ],
        removed=[
            "    max_ratio: float | None = 800.0",
            "        input_size: int | None = None,",
        ],
    )
    assert prep.maintainer_decisions([retyped]) == []
    new_field = _diff(prep.CONFIG, added=["    max_depth: int | None = 4"])
    assert prep.maintainer_decisions([new_field]) == [
        f"changes a default in {prep.CONFIG}: max_depth"
    ]
    wf = ".github/workflows/ci.yml"
    assert prep.maintainer_decisions([_diff(wf, added=["      - run: make"])]) == []
    # Fields of the github context nobody outside chooses stay quiet.
    fixed = "      - run: echo ${{ github.sha }} ${{ github.repository }} ${{ github.run_id }}"
    assert prep.maintainer_decisions([_diff(wf, added=[fixed])]) == []
    for line in (
        "      contents: write",
        "permissions:",
        "      TOKEN: ${{ secrets.X }}",
        "  pull_request_target:",
        "  workflow_run:",
        "  issue_comment:",
        '          echo "${{ github.event.pull_request.title }}"',
        "          git checkout ${{ github.head_ref }}",
        '          echo "${{ github.ref_name }}"',
        "          echo \"${{ github['event'].pull_request.title }}\"",
        "          echo ${{github.actor}}",
        "          gh api -H 'x: ${{ github.token }}'",
        "    secrets: inherit",
        "  pull_request_review:",
        "  pull_request_review_comment:",
        '          echo "${{ toJSON(github.event.pull_request.title) }}"',
    ):
        assert prep.maintainer_decisions([_diff(wf, added=[line])]) == [
            f"changes a workflow's permissions, secrets or triggers: {wf}"
        ], line
    # An action new to the repository's workflows; a version bump or one already run
    # elsewhere is not.
    step = "      - uses: some/action@v1"
    assert prep.maintainer_decisions([_diff(wf, added=[step])]) == [
        f"adds an action: some/action ({wf})"
    ]
    bump = _diff(wf, added=[step], removed=["      - uses: some/action@v0"])
    assert prep.maintainer_decisions([bump]) == []
    assert (
        prep.maintainer_decisions(
            [_diff(wf, added=[step])], known_actions={"some/action"}
        )
        == []
    )
    # A local action or reusable workflow is new code too, and may take secrets.
    assert prep.maintainer_decisions([_diff(wf, added=["      - uses: ./local"])]) == [
        f"adds an action: ./local ({wf})"
    ]
    # A new workflow file is a decision whatever it holds: without a permissions key
    # its job gets the repository's default token.
    new_wf = ".github/workflows/new.yml"
    assert prep.maintainer_decisions([_diff(new_wf)], added=[new_wf]) == [
        f"adds a workflow: {new_wf}"
    ]
    assert prep.maintainer_decisions([_diff(wf, removed=["    name: CI gate"])]) == [
        f"changes a required check: CI gate ({wf})"
    ]
    # A new architecture decision record is reviewed and merged like any design doc
    # (maintainer, 2026-12-16).
    adr = "dev-docs/decisions/0042-x.md"
    assert prep.maintainer_decisions([_diff(adr)], added=[adr]) == []
    assert (
        prep.maintainer_decisions([_diff("scripts/x.py")], added=["scripts/x.py"]) == []
    )


THREAT_BASE = (
    "## 3. Defended properties\n"
    "### Stays inside\none\n"
    "### Bounded\none\ntwo\nthree\n"
    "## 4. Accepted non-guarantees\n"
    "### No CPU bound\n"
)


def test_maintainer_decisions_in_dependencies() -> None:
    pytest.importorskip("tomllib")
    before = '[project]\ndependencies = []\n[project.optional-dependencies]\na = ["Py_PPMd>=1"]\n'
    after = (
        '[project]\ndependencies = ["new-dep"]\n'
        '[project.optional-dependencies]\na = ["py-ppmd>=2", "lz4"]\n'
    )
    assert prep.maintainer_decisions([], pyprojects=(before, after)) == [
        "adds a runtime dependency: new-dep",
        "adds a runtime dependency: lz4 (a)",
    ]
    # A file that does not parse, or a requirement that is not a string, costs the
    # dependency check, not the whole report.
    for bad in ("not = = toml\n", "[project]\ndependencies = [1]\n"):
        (found,) = prep.maintainer_decisions([], pyprojects=(before, bad))
        assert found.startswith(
            "pyproject.toml changed: check its dependencies by hand ("
        )


def test_maintainer_decisions_in_the_threat_model() -> None:
    new = (
        THREAT_BASE.replace("### Stays inside\none\n", "").replace(
            "two\nthree\n", "two\nthree\nfour\n"
        )
        + "### X\n"
    )
    assert prep.maintainer_decisions([], threat_models=(THREAT_BASE, new)) == [
        "drops or renames a defended property: Stays inside",
        "accepts a new non-guarantee: X",
    ]
    # A property emptied under its heading is cut down; a rewrap or a new defence is not.
    cut = THREAT_BASE.replace("two\nthree\n", "")
    assert prep.maintainer_decisions([], threat_models=(THREAT_BASE, cut)) == [
        "cuts down a defended property: Bounded (3 -> 1 lines)"
    ]
    # More than a third, in integers: 9 lines kept at 6 is a rewrap, at 5 a cut.
    nine = (
        "## 3. Defended properties\n### P\n"
        + "x\n" * 9
        + "## 4. Accepted non-guarantees\n"
    )
    six, five = nine.replace("x\n" * 9, "x\n" * 6), nine.replace("x\n" * 9, "x\n" * 5)
    assert prep.maintainer_decisions([], threat_models=(nine, six)) == []
    assert prep.maintainer_decisions([], threat_models=(nine, five)) == [
        "cuts down a defended property: P (9 -> 5 lines)"
    ]
    longer = THREAT_BASE.replace("one\ntwo", "one, now longer\ntwo\nmore")
    assert prep.maintainer_decisions([], threat_models=(THREAT_BASE, longer)) == []
    # A renumbered section is not twelve dropped properties; a renamed one is reported.
    renumbered = THREAT_BASE.replace("## 3.", "## 4.").replace("## 4. Acc", "## 5. Acc")
    assert prep.maintainer_decisions([], threat_models=(THREAT_BASE, renumbered)) == []
    renamed = THREAT_BASE.replace("Defended properties", "Properties")
    assert prep.maintainer_decisions([], threat_models=(THREAT_BASE, renamed)) == [
        f"renames or drops a section of {prep.THREAT_MODEL}"
    ]


def test_the_threat_model_has_the_sections_the_check_reads() -> None:
    sections = prep._threat_sections((ROOT / prep.THREAT_MODEL).read_text())
    assert sections.get(prep._DEFENDED) and sections.get(prep._ACCEPTED)


def test_review_tier_reads_adds_renames_and_texts_from_git(
    tmp_path: Path, monkeypatch
) -> None:
    """The git wiring: a renamed parser is no new parser whatever ``diff.renames``
    says, an added one is, and the before and after texts come from the merge base and
    the head in that order (swap them and a dropped property reads as a new one)."""
    pytest.importorskip("tomllib")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "diff.renames", "false")
    backends = "src/archivey/internal/backends"
    body = "\n".join(f"line {i}" for i in range(40)) + "\n"
    pyproject = '[project]\ndependencies = ["a"]\n'
    _write(
        tmp_path,
        {
            f"{backends}/zip_parser.py": body,
            "src/archivey/config.py": '"""Old."""\nX = 1\n',
            prep.THREAT_MODEL: THREAT_BASE,
            "pyproject.toml": pyproject,
            ".github/workflows/ci.yml": "jobs:\n  - uses: actions/checkout@v4\n",
        },
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    _git(tmp_path, "checkout", "-qb", "pr")
    _git(tmp_path, "mv", f"{backends}/zip_parser.py", f"{backends}/zip2_parser.py")
    _write(
        tmp_path,
        {
            f"{backends}/cab_reader.py": "new\n",
            "src/archivey/config.py": '"""New."""\nX = 1  # one\n',
            "dev-docs/decisions/0099-x.md": "adr\n",
            prep.THREAT_MODEL: THREAT_BASE.replace("### Stays inside\none\n", "")
            + "### X\n",
            "pyproject.toml": pyproject.replace('"a"', '"a", "b"'),
            ".github/workflows/docs.yml": "jobs:\n  - uses: actions/checkout@v5\n",
        },
    )
    _git(tmp_path, "add", "-A")
    # A body line that starts with the key is prose, not a trailer.
    _git(
        tmp_path,
        "commit",
        "-qm",
        "pr\n\nReview-Tier: deep is how you raise it.\nMore prose.\n\n"
        "Review-Tier: deep (a test)",
    )
    # main moves on after the fork: the "before" texts must not come from its tip.
    _git(tmp_path, "checkout", "-q", "main")
    _write(tmp_path, {"pyproject.toml": pyproject.replace('"a"', '"a", "b"')})
    _git(tmp_path, "commit", "-qam", "main moves")
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    t = prep.review_tier("main", "pr")
    assert t.new_parsers == [f"{backends}/cab_reader.py"]
    # The docstring-only edit of config.py is not a reason; the trailer is.
    assert t.reasons == [
        f"new reader, parser, codec or kernel: {backends}/cab_reader.py",
        "raised in a commit: a test",
    ]
    assert t.maintainer == [
        "drops or renames a defended property: Stays inside",
        "accepts a new non-guarantee: X",
        "adds a workflow: .github/workflows/docs.yml",
        "adds a runtime dependency: b",
    ]
    assert f"{backends}/zip_parser.py" in prep.changed_paths("main", "pr")


def test_a_new_parser_codec_or_kernel_file_is_deep() -> None:
    for new in (
        "src/archivey/internal/backends/cab_reader.py",
        "packages/archivey-speedups/src/kernels/lzfse.rs",
    ):
        t = prep.tier([new, "tests/test_cab.py"], added=[new, "tests/test_cab.py"])
        assert (t.name, t.new_parsers) == ("deep", [new])
        report = prep.tier_report(t)
        i = report.index("security pass: yes")
        assert report[i + 1] == f"  new reader, parser, codec or kernel file: {new}"
    # Editing one is standard, and the pass is up to the Risk line's rules.
    edited = prep.tier(["src/archivey/internal/streams/codecs/lzo.py"])
    assert (edited.name, edited.new_parsers) == ("standard", [])
    assert any(
        line.startswith("security pass: per the Risk line")
        for line in prep.tier_report(edited)
    )


def test_tier_is_deep_on_a_public_api_change() -> None:
    t = prep.tier(["src/archivey/core.py", "dev-docs/api-surface.txt"])
    assert (t.name, t.api_changed) == ("deep", True)
    assert "public API: changed (dev-docs/api-surface.txt)" in prep.tier_report(t)
    stub = "packages/archivey-speedups/python/archivey_speedups/lzx.pyi"
    codecs = prep.tier([stub, "packages/archivey-speedups/src/lib.rs"])
    assert codecs.reasons == [f"public API: {stub}"]
    # The package's Python code alone is not its API.
    assert (
        prep.tier(["packages/archivey-speedups/python/archivey_speedups/lzx.py"]).name
        == "standard"
    )


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/review-loop.yml",
        ".github/workflows/risk-label.yml",
        ".claude/skills/address-review-findings/SKILL.md",
    ],
)
def test_the_base_copy_runs_at_the_depth_it_came_from(path: str) -> None:
    """The script finds the repository from its own path (``parents[2]`` under
    ``scripts/review/``), so a copy of the base's script written one folder up would
    run git outside the checkout and every tier would come out empty."""
    text = (ROOT / path).read_text(encoding="utf-8")
    shows = re.findall(
        r'git show "origin/\$(?:BASE|base):([\w./-]+)" > "?([^"\s]+)', text
    )
    assert shows, "no base copy found"
    for source, dest in shows:
        if dest == "$base_prep":
            dest = re.findall(
                r"base_prep=(\S+)\n\s*git show \S+:" + re.escape(source), text
            )[0]
        assert Path(dest).parent == Path(source).parent, (source, dest)


def test_the_moved_script_finds_the_repository_only_from_its_own_folder(
    tmp_path: Path,
) -> None:
    """The red-green pair behind the depth rule above."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, {"README.md": "x\n"})
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    for rel in ("scripts/review/.review_prep_base.py", "scripts/.review_prep_base.py"):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SCRIPT, dest)

    def run(rel: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, rel, "--base", "main", "tier"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    assert "tier: " in run("scripts/review/.review_prep_base.py").stdout
    assert run("scripts/.review_prep_base.py").returncode != 0


_SURFACE_BEFORE = """\
# header
module archivey
class archivey.Thing()
field archivey.Thing.size: int
module archivey.formats
class archivey.formats.Magic(NamedTuple)
field archivey.formats.Magic.data: bytes
function archivey.formats.register_format(handler) -> None
"""


def test_the_surface_count_names_each_module_whose_public_names_changed() -> None:
    """The tier report says how many public names a module had and has, so a pull
    request that grows ``archivey.formats`` shows by how much ("28 to 31")."""
    after = _SURFACE_BEFORE + (
        "function archivey.formats.str_retained_bytes(value: str) -> int\n"
        "method archivey.formats.Magic.extra(self) -> None\n"
    )
    assert prep.public_name_counts(_SURFACE_BEFORE) == {
        "archivey": 1,
        "archivey.formats": 2,
    }
    assert prep.surface_count_lines(_SURFACE_BEFORE, after) == [
        "  archivey.formats: 2 to 3 public names"
    ]
    assert prep.surface_count_lines(_SURFACE_BEFORE, _SURFACE_BEFORE) == []
    # A module the base lacks counts from 0.
    assert prep.surface_count_lines(None, _SURFACE_BEFORE) == [
        "  archivey: 0 to 1 public names",
        "  archivey.formats: 0 to 2 public names",
    ]
    t = prep.tier([prep.API_SURFACE])
    t.surface_counts = prep.surface_count_lines(_SURFACE_BEFORE, after)
    report = prep.tier_report(t)
    at = report.index(f"public API: changed ({prep.API_SURFACE})")
    assert report[at + 1] == "  archivey.formats: 2 to 3 public names"


def test_a_trailer_paragraph_before_the_attribution_lines_still_raises_the_tier() -> (
    None
):
    """#1985: the session put its attribution lines in their own paragraph after the
    `Review-Tier` one, so git's trailer parser (last paragraph only) missed it and the
    risk label fell to standard on the next push. A paragraph made only of
    `Key: value` lines counts wherever it is; a key line sharing its paragraph with
    prose does not."""
    messages = (
        "ZIP: one plan\n\nBody text.\n\n"
        "Review-Tier: deep (password confirmation)\n\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>\n"
        "Claude-Session: https://claude.ai/code/x\n"
        "\0"
        "pr\n\nReview-Tier: deep is how you raise it.\nMore prose.\n\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>\n"
        "\0"
        "Review-Tier: deep (subject lines are not trailers)\n"
        "\0"
    )
    assert prep.tier_trailer_values(messages) == "deep (password confirmation)\n"
    assert prep.raised_tiers(prep.tier_trailer_values(messages)) == [
        "password confirmation"
    ]


def test_folded_and_spaced_tier_trailers_follow_git_s_grammar() -> None:
    """Git folds a long trailer onto lines that start with whitespace, and allows
    `Key:value` and `Key :value`; each still raises the tier, with the folded reason
    joined. A one-line paragraph that starts with the key counts (the safe side: an
    extra deep review); a key line in a paragraph with prose does not."""
    folded = (
        "s\n\nBody.\n\nReview-Tier: deep (password confirmation shared by the\n"
        " file and pipe readers)\nCo-Authored-By: C <x@y>\n\0"
    )
    assert prep.raised_tiers(prep.tier_trailer_values(folded)) == [
        "password confirmation shared by the file and pipe readers"
    ]
    for line in (
        "Review-Tier:deep (x)",
        "Review-Tier :deep (x)",
        "review-tier: deep (x)",
    ):
        message = f"s\n\nBody.\n\n{line}\nCo-Authored-By: C <x@y>\n\0"
        assert prep.raised_tiers(prep.tier_trailer_values(message)) == ["x"], line
    one_line = "s\n\nReview-Tier: deep is how you raise it.\n\nMore prose here.\n\0"
    assert prep.raised_tiers(prep.tier_trailer_values(one_line)) == [
        "is how you raise it."
    ]


def test_a_job_dropped_from_a_gate_s_needs_goes_to_the_maintainer() -> None:
    """K1 on #2130: shrinking `CI gate`'s `needs:` weakens a required check without
    naming it, so the required-check rule missed it."""
    wf = ".github/workflows/ci.yml"
    shrunk = _diff(
        wf,
        added=["    needs: [scope, lint]"],
        removed=["    needs: [scope, lint, test, pypy]"],
    )
    assert prep.maintainer_decisions([shrunk]) == [
        f"drops a job from a needs list: pypy, test ({wf})"
    ]
    # Adding a job, or reordering, drops nothing.
    grown = _diff(
        wf,
        added=["    needs: [lint, scope, test]"],
        removed=["    needs: [scope, lint]"],
    )
    assert prep.maintainer_decisions([grown]) == []
    single = _diff(wf, added=["    needs: [scope, lint]"], removed=["    needs: scope"])
    assert prep.maintainer_decisions([single]) == []


def test_a_diff_with_bytes_that_are_not_utf8_still_parses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(prep, "ROOT", tmp_path)
    _git(tmp_path, "init", "-q")
    (tmp_path / "short.dat").write_bytes(b"\x1f\x9d\x90 no NUL byte\n")
    _git(tmp_path, "add", "-A")
    files = prep.parse_diff(prep.git("diff", "-U0", "--cached"))
    assert [f.path for f in files] == ["short.dat"]
