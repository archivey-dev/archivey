# Release checklist

Maintainer runbook for cutting a versioned release (`vX.Y.Z`). Work top to bottom;
check boxes in the PR that prepares the release (or keep a local copy).

Package version is the static `[project].version` in `pyproject.toml` (not derived
from the git tag). Six more packages are published from the same tag and repeat it:
`packages/archivey-cli/pyproject.toml` in its `version` and its
`archivey[recommended]==` pin, and `packages/archivey-compressors/pyproject.toml`,
`packages/archivey-disk-images/pyproject.toml`,
`packages/archivey-dmg/pyproject.toml`,
`packages/archivey-legacy-formats/pyproject.toml` and
`packages/archivey-package-formats/pyproject.toml` in their `version` and their
`archivey~=` requirement, which archivey's extras mirror.
`tests/test_cli_companion_package.py` and `tests/test_format_packages.py` fail if they
disagree, and `publish.yml` fails if the tag and a packaged version disagree.

---

## 0. Preconditions

- [ ] Default branch green (CI + recent nightly wall job not in unexplained fail).
- [ ] No open “must land before this tag” items in the internal tracker or the
      in-flight OpenSpec changes you intended for this version. The 2026-07-28
      debt-ledger pay-list is closed
      (`review/archive/2026-07-28-debt-ledger/SUMMARY.md`).
- [ ] Nothing in the one-time publishing setup changed since the last release (a new
      package or a renamed workflow needs its own; see the header of `publish.yml`).
      Do a TestPyPI dry run first (§6).
- [ ] The archivey-speedups version that `pyproject.toml` requires
      (`archivey-speedups>=`, in two extras) has the kernel revisions in
      `MIN_REVISIONS` (`src/archivey/internal/kernels/_select.py`). If one was raised
      since that version, release archivey-speedups first (below) and raise the
      requirement. Otherwise every user who already has the package loses that kernel
      without a word.
- [ ] First release of a new package only: you own its name on PyPI and TestPyPI since
      before `main` asked for the package (a placeholder upload; a "pending publisher"
      reserves no name), and each has a trusted publisher (the top of `publish.yml`
      lists the fields). The upload of archivey waits for it.
      Once the placeholder is up, no pending publisher for it is left at
      <https://pypi.org/manage/account/publishing/>. PyPI looks at those first. When it
      finds one for a project that exists, it refuses the upload and deletes the entry
      (0.7.0's first run), so re-running the failed job works.

---

## 1. Gather user-visible changes (CHANGELOG)

Pull requests may add or edit lines under `## [Unreleased]`, merged into the structure
below (CONTRIBUTING.md §Cutting a release). They leave the shared **Fixed** line alone:
a plain bug fix needs no line. The release PR does the final pass: add what the merged
pull requests left out, merge lines on the same topic, drop what is not user-facing, and
fix the order and wording. What goes in it:

- one line per new feature and per public API change, counting a renamed or removed
  `archivey` verb or option and a changed exit code (**Added** / **Changed** /
  **Deprecated** / **Removed**); a line that makes callers change their code starts
  with `**Breaking:**`. That covers a behaviour change that can't be shimmed, and a
  removal that skipped the warning release under DR-12a's reopen clause;
- in a minor release only, a name deprecated in the previous minor release is removed
  now, with a **Removed** line. A patch release removes nothing (DR-12a);
- one line per new or changed name that is experimental (`EXPERIMENTAL` in
  `scripts/checks/api_surface.py`), under **Experimental**, after **Added**: they are
  outside the stability policy, so they stay apart from the lines it covers;
- one line per security fix (**Security**);
- one line summarizing all other bug fixes (**Fixed**), unless a fix changes behavior
  users rely on, which then gets its own line.
- in every release, patch releases included, a **Performance** section after
  **Fixed**: the peer wall ratios measured in §2, with the run's date and commit, the
  changes against the previous release, and a link to `benchmarks/RESULTS.md`. A bug
  fix can cost speed as well as save it. `release.py start` refuses an entry without
  the section (a pre-release is not checked).

Never list a change to something added in the same release: nobody used the earlier
version, so the **Added** line describes the final behaviour.

Internal refactors, review docs and chore work stay out.

Keep the entry short enough to read in one go: about 1,000 words, and no more than 1,500
for a release as large as 0.7.0. Put the breaking changes together in one section, and
several removed names in a table of old and new. Leave out a detail that the docs
already have.

Write the lines in the user docs voice
([`write-user-docs`](../.claude/skills/write-user-docs/SKILL.md) §Voice). In particular,
the library does the reading: "archivey reads ar archives" or "ZIP Shrink members are
supported", not "ar archives read".

Previous release tag: `PREV=$(git describe --tags --abbrev=0 2>/dev/null || true)`
(0.2.0, the first release, has its entry written already under
`## [0.2.0] - Unreleased`: a feature summary rather than a change list. Re-read it
against the current API and leave `[Unreleased]` empty; `release.py start 0.2.0` puts
the date in that heading.)

- [ ] List commits / merged PRs since `PREV`:

  ```bash
  git log --first-parent --oneline "${PREV:-$(git rev-list --max-parents=0 HEAD)}..HEAD"
  # Optional PR-oriented view (GitHub CLI):
  gh pr list --state merged --base main --search "merged:>$(git log -1 --format=%cI "$PREV" 2>/dev/null || echo 2020-01-01)" --limit 100
  ```

- [ ] Run `uv run python scripts/release/release.py notes`. Its last line says whether this can
  be a patch release, from the public API at `PREV` against `HEAD`
  (`scripts/checks/api_surface.py`) and the merged pull requests labelled `needs-minor`. A `+`
  line it prints is an **Added** item, a `-` line is **Removed**, and a `-` and `+` pair
  for the same name is **Changed** (or **Deprecated**, or a **Breaking:** line).

- [ ] Finish the entry under `## [Unreleased]`. `release.py start` (§6) moves it under
  a dated `## [X.Y.Z]` heading and writes the compare links.

---

## 2. Performance numbers for the CHANGELOG

Goal: a short, honest table (or bullet list) of peer wall ratios **for this
release**, plus a note vs the **previous release** when one exists. Absolute
VISION bands stay informational; do not claim CI hard-fails on ≤1.3×.

Every release runs this section, patch releases included: a bug fix can make an
operation slower, and the comparison against the previous tag is how that shows.

- [ ] **Preferred:** start `benchmark-compare.yml` (Actions, "Run workflow") on the
      release PR's branch with `baseline_ref` set to the previous tag. It runs both
      refs' harnesses alternately on one runner and writes the comparison table to
      the job summary, which removes most of the runner noise that the steps below
      have. Use the steps below when that cannot run, or for a quick local check. If
      `benchmarks/fixtures.py` changed since the previous tag, the two sides read
      different archives: push a branch with the previous tag plus this `benchmarks/`
      folder, and give that branch as `baseline_ref`.
- [ ] On a quiet machine (or after pulling the latest successful
      `benchmark-wall-realistic` artifact), measure current `main`:

  ```bash
  uv sync --group dev --extra all
  uv run --no-sync python -m benchmarks.harness \
    --mode full --scale realistic --warmup \
    --json-out /tmp/archivey-wall-current.json \
    --text-out /tmp/archivey-wall-current.md
  ```

- [ ] **Vs previous release** (skip on first release): check out the previous
      tag in a worktree or second clone, run the same harness command to
      `/tmp/archivey-wall-prev.json`, then compare overlapping `wall_ratio`
      cases (higher = slower vs peer):

  ```bash
  # Example: previous tag v0.2.0
  git worktree add /tmp/archivey-prev v0.2.0
  # If benchmarks/fixtures.py changed since that tag, both sides must read the new
  # archives; the drift check below does not notice different ones:
  #   cp benchmarks/*.py /tmp/archivey-prev/benchmarks/
  ( cd /tmp/archivey-prev && uv sync --group dev --extra all && \
    uv run --no-sync python -m benchmarks.harness \
      --mode full --scale realistic --warmup \
      --json-out /tmp/archivey-wall-prev.json \
      --text-out /tmp/archivey-wall-prev.md )
  # Drift helper against the previous JSON: the nightly's two ratio gates, with
  # the 1 ms time floor off. The floor absorbs night-to-night timer noise; both
  # runs here are on one host in one session, so a sub-millisecond listing case
  # that drifts is a real change and must be reported.
  uv run --no-sync python -m benchmarks.harness \
    --mode full --scale realistic --warmup \
    --wall-drift-baseline /tmp/archivey-wall-prev.json \
    --wall-drift-min-extra-ms 0 \
    --json-out /tmp/archivey-wall-current.json \
    --text-out /tmp/archivey-wall-current.md
  ```

  Alternatively download the nightly artifact that corresponds to the previous
  tag’s era if you trust that host more than a local rerun — record which host /
  artifact you used.

- [ ] Paste a compact summary into the CHANGELOG entry (and refresh
      the speed targets in `benchmarks/RESULTS.md` if numbers moved materially).
      Note measurement host / core count (see `benchmarks/RESULTS.md`).
- [ ] Confirm PR structural gate still passes:

  ```bash
  uv run --no-sync python -m benchmarks.harness --mode structural --scale ci
  ```

---

## 3. Docs and claims

- [ ] End-user docs still match behavior: `install.md`, `opening.md`, `reading.md`,
      `extracting.md`, `security.md`, `errors-and-diagnostics.md`, `cli.md`,
      `formats.md`, `migrating.md`, `api.md`, `philosophy.md`.
- [ ] `docs/philosophy.md` still states what the project wants to provide, and
      `README.md` / `docs/` claim only what ships.
- [ ] `dev-docs/threat-model.md` §5 open design gaps: either closed, consciously
      deferred with wording, or called out in SECURITY or the user docs; each §4
      accepted non-guarantee still has its public line in `docs/security.md`.
- [ ] `dev-docs/known-issues.md` not contradicting shipped decisions (fixed
      entries deleted).
- [ ] MkDocs builds clean:

  ```bash
  uv run --group docs mkdocs build --strict
  ```

- [ ] README install / quickstart / doc links still accurate.
- [ ] First release: migration notes if promising a path from
      `zipfile`/`tarfile`/`shutil.unpack_archive`/`patool` (`docs/migrating.md`).

---

## 4. Security and packaging

- [x] `SECURITY.md` present with a disclosure path (required before any public
      “safe extraction” marketing).
- [ ] `pyproject.toml` metadata: name, description, classifiers, URLs, extras ↔
      capabilities ([`packaging.md`](topics/packaging.md)).
- [ ] Free-threading / platform support statement matches CI: the `3.13t` job runs
      the full suite on the zero-dep core, then again with the GIL-safe
      `[free-threaded]` extra (`docs/install.md`).
- [ ] Optional: OSS-Fuzz onboarding status noted (may trail the first tag).

---

## 5. Quality gate (all three configs, every time)

All three dependency configs, with no judgement call. The before-pushing gate in
`CONTRIBUTING.md` is scoped to what a change can reach, so an author may legitimately
run one leg and let CI cover the rest. A release is not a change: what is being tagged
is the whole library in each configuration a user can install it in, so the legs a
particular diff could not reach are exactly the ones nobody has run lately.

```bash
# 1. Current [all]
uv sync --group dev --extra all && uv run --no-sync pytest -n auto

# 2. Lowest direct
uv sync --group dev --extra all --resolution lowest-direct && uv run --no-sync pytest -n auto

# 3. Core-only
uv sync --no-dev && uv run --no-sync python tests/check_zero_dep_core.py \
  && uv run --no-sync --with pytest --with pytest-timeout --with pytest-cov \
     --with pytest-xdist pytest tests/ -q -n auto

# Restore everyday env
uv sync --group dev --extra all
```

Also:

- [ ] `uv run --no-sync ruff check` + `ruff format --check` over
      `src/ tests/ scripts/ benchmarks/`
- [ ] `uv run --no-sync pyrefly check` and `uv run --no-sync ty check`
- [ ] `openspec validate --all`
- [ ] Spot-check: `unrar` / `p7zip-full` present if you are asserting RAR data /
      encrypted-ZIP fixture coverage in this release’s story

---

## 6. Version bump and tag

`scripts/release/release.py` does the mechanical steps. Run each command from a clean,
up-to-date `main`, with your own `gh` login; `--dry-run` before a command prints what it
would do. A patch release is §1 to §5 and these four commands.

1. `uv run python scripts/release/release.py notes` lists the merged pull requests since the last
   tag. Write the entry under `## [Unreleased]` from it (§1). This can be its own small
   PR, or an agent can write it.
2. `uv run python scripts/release/release.py start X.Y.Z` sets `X.Y.Z` in the pyproject
   file of each package (and in what they require of each other), refreshes `uv.lock`,
   moves the `[Unreleased]` text under a dated `## [X.Y.Z]` heading with its compare
   links, opens the release PR from `release/vX.Y.Z`, and starts the TestPyPI dry run on
   that branch (Actions → Publish). It also starts each release gate workflow on that
   branch. These jobs do not run in full on every change, so a regression that only they
   catch could otherwise ship. `RELEASE_GATE_WORKFLOWS` in `scripts/release/release.py`
   is the one list of them. `start` refuses an empty `[Unreleased]`.
3. When CI, the TestPyPI run and the release gates are green, merge the release PR. Then
   `uv run python scripts/release/release.py tag X.Y.Z` checks that each gate's newest run on the
   release PR's last commit is green. If one is missing, still running or red, it refuses
   and prints the command that starts it. A commit pushed to the release PR after `start`
   needs new gate runs. If the release PR's branch was deleted on merge, the refusal also
   prints the `git push` that restores it at the gated commit, so the gates can run there
   again. `tag` then creates the GitHub Release `vX.Y.Z` on the release PR's merge
   commit, so a PR merged after it is not in the release. A PR merged into `main` while
   the release PR was open is in it, though, and only `ci.yml` has seen it: when one
   touches what the gates test, merge `main` into the release branch and rerun the gates
   before merging. Its body is the
   CHANGELOG section, and it is marked as a pre-release for `a`/`b`/`rc` versions. The
   tag starts `publish.yml`, which publishes to PyPI after the `pypi` environment
   approval. Agent sessions cannot do this step (their GitHub access refuses tag pushes
   and has no tool that creates a release), so it is yours. The tag `gh release create`
   makes is lightweight; `publish.yml` and `git describe --tags` need only the ref, so an
   annotated tag is not required. For a release PR that `start` did not open, pass its
   branch with `--branch`, and start each gate on that branch yourself first.
4. Confirm `archivey`, `archivey-compressors`, `archivey-disk-images`, `archivey-dmg`,
   `archivey-legacy-formats`, `archivey-package-formats` and `archivey-cli` are on PyPI
   at `X.Y.Z`, and that each file shows provenance (an attestation) on its PyPI page.
   The upload action skips the attestation with only a warning when Trusted Publishing
   is not in use.

---

## 7. Post-release

- [ ] `uv run python scripts/release/release.py finish` opens a PR that sets `main` to the next
      `.dev0` (`X.Y.(Z+1).dev0`, or the next pre-release's `.dev0` after an `rc`), so
      installs from `main` stay distinguishable from the tag. Pass a version to
      choose another one (`finish 0.3.0.dev0`).
- [ ] If docs site is Pages-published, confirm the workflow ran on the tag /
      default branch as configured.
- [ ] Announce as you prefer (not required by the tooling).

---

## archivey-speedups releases

archivey-speedups (`packages/archivey-speedups`) has its own version, its own changelog
and its own tags, `speedups-vX.Y.Z`. `publish.yml` runs on `v*` and does not match them;
`speedups-publish.yml` does. It builds the abi3 wheel and the free-threaded wheels on
every platform, tests each one against archivey from the same commit, builds the sdist,
and uploads through Trusted Publishing.

One-time setup (the project does not exist on PyPI before the first upload): add a
pending publisher for project `archivey-speedups`, repository `archivey-dev/archivey`,
workflow `speedups-publish.yml`, on PyPI with environment `pypi` and on TestPyPI with
environment `testpypi`.

1. A release PR sets `[package].version` in `packages/archivey-speedups/Cargo.toml`
   (the only version: `pyproject.toml` reads it), moves the package `CHANGELOG.md`'s
   `Unreleased` text under the version, and raises any changed kernel revisions.
2. Before merging it, run the TestPyPI dry run from its branch: Actions →
   archivey-speedups wheels → Run workflow, target `testpypi`. A TestPyPI filename can
   never be uploaded again either, so a second dry run of the same version uploads
   nothing new. Run "Rust dependencies" and "Atheris fuzz" from the branch too, and wait
   until both are green. After the upload, the run checks that TestPyPI lists every file
   it built and installs `archivey-speedups` by name from TestPyPI on every platform and
   runs the package's tests (jobs "files on the index" and "install from the index").
3. After the merge, create the GitHub Release on the merge commit with tag
   `speedups-vX.Y.Z`, and untick "Set as latest release" so the repository's latest
   release stays archivey's. The tag starts `speedups-publish.yml`, which checks the tag
   against `Cargo.toml` and publishes to PyPI after the `pypi` environment approval.
4. The same two jobs check PyPI after the upload. Confirm each file there has
   provenance (an attestation).

Release when a kernel is added, its revision changes or it gets much faster, when a new
Python version or platform gets a wheel, or for a security fix.

---

## Quick command cheat sheet

| Step | Command |
| --- | --- |
| Commits since last tag | `git log --first-parent --oneline "$(git describe --tags --abbrev=0)"..HEAD` |
| Structural bench | `uv run --no-sync python -m benchmarks.harness --mode structural --scale ci` |
| Realistic wall + JSON | `uv run --no-sync python -m benchmarks.harness --mode full --scale realistic --warmup --json-out /tmp/wall.json --text-out /tmp/wall.md` |
| Docs | `uv run --group docs mkdocs build --strict` |
| Build only | `uv build`, and `uv build packages/<name> --out-dir dist` for `archivey-compressors`, `archivey-disk-images`, `archivey-dmg`, `archivey-legacy-formats`, `archivey-package-formats` and `archivey-cli` (all seven publish), then inspect `dist/` |
| Release steps | `uv run python scripts/release/release.py --help` |
| Version source | `pyproject.toml` → `[project].version` (copied in each `packages/*/pyproject.toml` it is published with) |
