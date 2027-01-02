# Maintenance runbook

How to keep archivey healthy with little time and a small AI budget. Each section starts
from something that happened and gives the smallest useful action. Most of them fit one
short agent session; a few need only you.

The default answer to most events is "wait and batch". A red scheduled job, a dependency
warning or a new feature request can usually wait for the next patch release. Two things
cannot wait: a security report, and a bug that writes wrong data or writes outside the
destination without an error.

## Cost of each recurring job

GitHub Actions minutes are free on a public repository. So most jobs cost only
attention: a red run is something to read. Three workflows start a Claude session, and
those use the AI plan's quota.

| Workflow | When it runs | Uses AI quota | What a red run means |
| --- | --- | --- | --- |
| `review-loop.yml` | each time the `review` label is added, or when the PR dashboard runs it for an owed round (`start_owed_rounds`) | **yes**, one session per round: Opus for every round of a standard or deep PR, Sonnet for a light one; up to 5 rounds an agent can ask for in each review phase (a new one after a proof pass or a second model's review), 15 in all for agents and 18 with a person's three ([Review loop](review-loop.md)) | the review itself failed to post; re-add the label once |
| `proof-pass.yml` | each time the `proof` label is added, or when the PR dashboard runs it for an owed pass (`start_owed_proofs`) (once per head, deep PRs after Opus approves) | **yes**, one Opus session ([Review loop](review-loop.md) §Second-model reviews) | the pass did not finish; its closing comment says so, re-add the label once |
| `risk-label.yml` | each PR opened, pushed or retargeted (same-repository branches only) | no | the tier script failed; the `risk:` label stays as it was ([Review loop](review-loop.md)) |
| `claude.yml` | an `@claude` mention by a person on an issue or PR | **yes**, one session per mention | nothing, unless you asked for something |
| `ci.yml` | each PR push (except documentation-only PRs) with a reduced set of jobs (only the lint job when the PR changes no path on `FULL` in `scripts/ci/ci_scope.py`; only lint, Linux 3.15, the benchmark job and the format packages when the PR is stacked on another PR's branch), on each merge-queue group with the queue's set (lint, Linux 3.15, 3.11 core-only, Windows, macOS, free-threaded 3.13t core-only and 3.15t with extras, PyPy with extras, the benchmark job, the format packages; macOS and PyPy only when the group changes a path on `FULL`: the library, its tests and the files they read, dependencies, CI, other than a format package), and with every job daily on `main` (the README badge) and on a dispatched run; not on pushes to `main`, since the queue already tested each commit there; its `CI gate` job is the queue's required check, which runs only to fail and is skipped, so passed, when every job passed; the minimum-versions leg runs in the queue only for a group that changes a dependency file or `ci.yml`, and Linux 3.12–3.14, macOS and Windows 3.11–3.14, 3.15 core-only, the 3.16 prerelease, 3.15t core-only, the distribution unar packages and PyPy's core-only suite run only on the daily and dispatched runs | no | see [CI is red](#ci-is-red-on-main-or-on-a-pr); it also holds a release until a dispatched run is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `docs-checks.yml` | each PR, each merge-queue group and each push to `main` | no | a docs build, OpenSpec, tracker-URL or line-width gate broke |
| `pr-gate.yml` | each PR | no | never red: its one job is always skipped, which reports `CI gate` as passed so any PR can join the merge queue, where the real `CI gate` in `ci.yml` runs |
| `docs-deploy.yml` | each push to `main` | no | the Pages deploy failed; the site keeps the previous version |
| `ppmd-native-stress.yml` | weekly (Wednesday 05:29 UTC), on demand, and after a merge to `main` that changes the PPMd code, its child process, its tests or the dependency pins; never on a PR (dispatch it on the branch instead) | no | not a required check; see [Known issues](known-issues.md), pyppmd sections |
| `fsspec-consumers.yml` | on demand, and after a merge to `main` that changes the fsspec file system, the remote source, their tests or the dependency pins; never on a PR | no | the `archivey://` tests failed with pandas, pyarrow or dask installed (their latest releases), or one of those tests skipped; not a required check; it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `atheris-fuzz.yml` | on demand | no | a fuzz target found an input; see [A fuzz job found a crash](#a-fuzz-job-found-a-crash); it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `benchmark-wall.yml` | on demand | no | a case got slower than on the last measured commit; see [The benchmark went red](#the-benchmark-went-red) |
| `benchmark-compare.yml` | on demand only (baseline ref, candidate ref, rounds) | no | a side wrote no harness JSON; timings only report, for release notes ([release checklist](release-checklist.md)) |
| `accelerator-crash-search.yml` | on demand, and a 60-second run after a merge to `main` that changes the lockfile, the script or the workflow | no | a new rapidgzip crash signature; it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `accelerator-fuzz-soak.yml` | on demand, and a 60-second run after a merge to `main` that changes the workflow | no | accelerated and plain decode disagree; it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `python-distributions.yml` | on demand, and on a pull request that changes it or its printer script (without macOS while the pull request is stacked on another) | no | a test failed on a python.org, Ubuntu 22.04, Fedora or conda-forge Python, usually through the liblzma, zlib or bzip2 that Python links (the job prints their versions where the build exposes them, and OpenSSL's); it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `rapidgzip-resume-stress.yml` | on demand | no | the rapidgzip child process stalled or lost a worker; it also holds a release until it is green on the release PR ([release gate](release-checklist.md#6-version-bump-and-tag)) |
| `heap-corruption-soak.yml` | on demand, and on PRs that change it | no | a whole-suite pass died (exit 128 or more, or a `Fatal Python error`); see [Known issues](known-issues.md), "Intermittent Linux full-suite heap corruption" |
| `scheduled-failure-alert.yml` | each time a watched workflow finishes a scheduled or post-merge (`push`) run on `main` | no | its own script failed. A failed scheduled run, or a failed post-merge run of a workflow that runs after a merge to `main`, opens one issue per workflow, assigned to the maintainer; each later failure comments on it and the next green one closes it. Each failure report lists the failed jobs (none when the run started no jobs or its jobs could not be read) and marks as **new** the ones the previous report did not name (`scripts/ci/scheduled_failure_alert.py`). A run red only because jobs never got a runner (cancelled before any step) changes nothing, unless the workflow's previous scheduled or post-merge run lost a job the same way; then it reports and names the lost jobs. GitHub's own failure email goes only to whoever last edited the cron line, which is often the merge-queue bot |
| `conflict-notice.yml` | each push to `main` | no | its own script failed; it only comments on PRs |
| `pr-dashboard.yml` | comment events, after each pull request event (none while the PR has a merge conflict) or review (through `pr-dashboard-signal.yml`), review-loop, risk-label or CI run, and every two hours | no | its own script failed; it only rewrites the pinned "PR dashboard" issue, whose `Updated` line then goes stale, second models' `ok:` labels and the `approvals` status on PR heads, which then stay as they were (`scripts/review/pr_dashboard.py`) |
| `pr-dashboard-signal.yml` | each pull request event (none while the PR has a merge conflict) and each review submitted on a PR | no | nothing to check: its one job is always skipped, so it takes no machine, and its end starts `pr-dashboard.yml` through `workflow_run` |
| `approvals-merge-queue.yml` | each merge-queue entry | no, until the maintainer makes `approvals` required | nothing to check: it only passes the `approvals` name on the queue's commit, because the labels were checked on the pull request before it entered |
| `rapidgzip-truncation-sweep.yml`, `writer-timestamps.yml` | on demand (the sweep also after a merge to `main` that changes it); never on a PR | no | investigation probes; ignore unless you are working on them |
| `dmg-macos.yml` | on demand, and after a merge to `main` that changes the DMG code, its test writer or the check; never on a PR (dispatch it on the branch instead) | no | an image from `tests/dmg_build.py` failed `hdiutil verify`, `fsck_hfs -n` or its mount check, or archivey's listing of a fresh `hdiutil create` image differs from the mounted volume; the table is the run's job summary ([DMG](formats/dmg.md) §8); not a required check and not a release gate |
| `xar-oracle.yml` | on demand only | no | an investigation probe: compares archivey's XAR reads with Apple's `xar` and bsdtar on macOS ([XAR](formats/xar.md) §3); ignore unless you are working on XAR |
| `real-archives.yml` | daily (05:11 UTC) and on demand; never on a PR | no | the check itself broke, or half its sources or more could not be reached. A difference between archivey and an official tool does not turn it red: it goes in one issue, see [The daily check of real archives found a difference](#the-daily-check-of-real-archives-found-a-difference); not a release gate |
| `publish.yml` | a `v*` tag, or on demand | no | see [Release checklist](release-checklist.md) §6 |
| `speedups-publish.yml` | a `speedups-v*` tag, on demand, and on a pull request that changes `packages/archivey-speedups/` or the workflow; a pull request that changes only a Python twin, a decoder a twin wraps or a test of them builds and tests the Linux x86_64 wheel alone, and one stacked on another pull request leaves out the macOS wheels until its base becomes `main` | no | a wheel failed to build or failed the package's tests on one platform, or the sdist or its metadata check failed, or after an upload a file is missing from the index or a wheel installed from it fails; a tag or dispatch publishes archivey-speedups (see [Release checklist](release-checklist.md#archivey-speedups-releases)) |
| `rust-dependencies.yml` | weekly (Monday 05:11 UTC), on demand, and on a pull request that changes archivey-speedups' crates, its `deny.toml` or the check | no | a crate that archivey-speedups is built from has a security advisory or is unmaintained, its version was withdrawn, or it has a licence that `packages/archivey-speedups/deny.toml` does not list. Update the crate; if it cannot be updated and the problem does not reach us, add it to `ignore` in `deny.toml` with the reason |

Only `ci.yml` tests `main` on a schedule (daily), so that a new release of a dependency
that breaks a fresh install shows up the next morning. The other test workflows run
before each release, because `release.py` dispatches its gates on the release pull
request; some also run after a merge that touches their code. The maintainer thinned the
schedules in 2027-01 (ruled 2026-12-30), because a daily red run against other projects'
newest releases asks for attention nobody has between releases. The cost: such a break
is found at the next release instead of the next day. Put a schedule back when a release
finds more of them than it can fix.

GitHub turns schedules off in a public repository after 60 days without activity. To
start them again, open the workflow's page under Actions and enable it.

At the lower budget, review rounds are the cost to control. The implementing agent adds
the `review` label when its PR is ready ([Review loop](review-loop.md)). To refuse a round
on a docs, test or CI PR, add `no-review` to it: a PR with that label gets no round,
whoever asks. Then read the diff yourself.

## CI is red on main or on a PR

1. Open the failed job and read the first error, not the last one.
2. Decide which of these it is:
   - **The PR's own change.** Fix it in the PR.
   - **A flaky test** (passes on re-run, fails in code the PR does not touch). Re-run the
     job once. If it fails again on another PR in the same week, record it in the internal
     tracker and let it wait for a batch. Do not skip or quarantine the test to get green.
   - **A dependency changed** (a new release of a library, a runner image, a Python
     build). Check whether `main` fails the same way: read the latest daily `ci.yml` run on
     `main`, or dispatch one (`gh workflow run ci.yml --ref main`). If it does, see
     [A dependency broke](#a-dependency-broke-or-stopped-shipping-wheels).
   - **The `3.16` prerelease leg** (allowed to fail). Read it, but it blocks nothing; see
     [A new CPython](#a-new-cpython-release).
   - **`CI gate` failed and no job did** (merge queue only; its step "Every leg ran", or
     "Every job passed" when a job shows as cancelled). If a job shows as cancelled with
     no steps, GitHub had no machine for it, and nothing in the PR caused that: add the
     PR to the queue again. If the job ran out of time, read its log.
3. For an agent: "CI failed on PR N in archivey-dev/archivey. Read the failed job log, decide
   whether the PR caused it, and fix it or say why not. Follow `.claude/skills/steward`."

## A fuzz job found a crash

Atheris writes the crashing input as an artifact of the run.

1. Download the artifact. Reproduce it locally: [`fuzzing.md`](fuzzing.md) shows how to
   run one target on one input.
2. If the failure is a Python exception that escapes as something other than an
   `ArchiveyError`, it is an archivey bug: add the input as a regression test and fix
   it. This is a normal small PR.
3. If it is a native crash inside a dependency (rapidgzip, pyppmd, inflate64, brotli,
   lz4, zstd), first check [Known issues](known-issues.md). A known signature needs
   nothing. A new one is an archivey bug, not a vulnerability: [`SECURITY.md`](../SECURITY.md)
   §Scope lists a crash inside an in-process native decoder as a documented limit. Record
   the signature in Known issues and report it upstream. If the crash is in a decoder
   that runs in the caller's process, the usual fix is to run that decoder in the child
   process too (`ProcessIsolation.NATIVE_DECODERS`, `internal/streams/codecs/isolated.py`).
   Use [A security report arrives](#a-security-report-arrives) only when the crash goes
   further than `SECURITY.md` §Scope says, for example memory corruption that the input
   can steer.

## The daily check of real archives found a difference

`real-archives.yml` reads about 60 packages published that day with archivey and with
each format's own tool. New kinds of difference go in one issue, "Real archives:
archivey and the official tools disagree". A kind the open issue already names is not
posted again, so the issue does not grow while it waits. It never closes by itself.

1. Reproduce a line with its address:
   `uv run python scripts/investigations/real_archives.py check URL`. A package can
   disappear from its server; the `sha256` tells whether you have the same file.
   This unpacks the archive with the official tool in a temporary folder. When archivey
   fails with an error, only 2 GB a file and 180 seconds limit what the tool writes.
2. If archivey is wrong, fix it, with a small archive made in the test.
3. If archivey is right, or the difference is a choice, add an entry with the reason to
   `scripts/investigations/real_archives_known.toml`. Make it as narrow as the cause.
4. Close the issue. The next difference opens a new one.

A source that stops answering does not turn the run red while most others answer. The
log of the run has the number of archives from each source.

## The benchmark went red

`benchmark-wall.yml` fails when a case is slower than on the commit the last run
measured, or a case exceeds the 13x sanity ceiling by at least 1 ms. Both commits run
on the same runner in the same job, three times each, so a runner's speed does not
move the comparison; the job summary has the table.

1. Compare the failing case against the merges between the two commits named in the
   summary. If nothing in that code path changed, rerun the job once: the two commits
   alternate again on another runner. The failing run's commit becomes the next run's
   baseline. To make a later `main` the baseline instead, start the workflow with
   `skip_drift`, which measures `main` alone.
2. If a merge did change it, decide whether the cost is worth what the merge bought.
   Most of the time it is; write one line in the next CHANGELOG entry.

## A dependency broke or stopped shipping wheels

The core has no dependencies. Every optional package is behind an extra, and archivey
raises `PackageNotInstalledError` (naming what to install) when a member or format needs
one that is absent. So at **run time** a missing package makes some members unreadable,
or, for a few formats, the whole archive (see the table).

The serious case is at **install time**: if one package in `[recommended]` has no wheel
for a new Python and its source build fails, then `pip install archivey[recommended]`
fails for everyone on that Python. The fast fix for that case is an environment marker
that leaves the package out on the Python that has no wheel, for example
`"pyppmd>=1.3.3,<2; python_version < '3.16'"`, in a patch release. The members it decodes
then raise `PackageNotInstalledError` on that Python until the package catches up. The
same PR updates the other places that list `[recommended]`: the table in
`docs/install.md`, and `docs/formats.md` where it says what `[recommended]` reads. The
CHANGELOG entry gets a line for it.

What to do per package if its upstream stops for good:

| Package | Extra | Used for | Users see, if it is absent | If upstream stops |
| --- | --- | --- | --- | --- |
| `archivey-speedups` | recommended, where it has a wheel; free-threaded from 3.14 | PPMd and Brotli, and faster LZO, Snappy, LZX, LZH and more | PPMd and Brotli need `pyppmd` and `brotli`; the rest decodes in Python | It is ours (`packages/archivey-speedups`), with its own releases. A new free-threaded Python needs a wheel of its own (`speedups-publish.yml`) |
| `pyppmd` | recommended, where archivey-speedups has no wheel | PPMd in 7z and ZIP, where archivey-speedups does not decode it; runs in a child process (known native crashes) | PPMd members raise `PackageNotInstalledError` without archivey-speedups | Leave it out of `[recommended]` on the Pythons it has no wheel for. PPMd is rare; no replacement needed |
| `inflate64` | recommended | Deflate64 in ZIP (Windows Explorer writes it for files over 2 GiB) | Deflate64 members raise `PackageNotInstalledError` | Same marker fix. A pure-Python Deflate64 decoder is possible but slow; only if users ask |
| `backports.zstd` | recommended, Python < 3.14 | Zstandard on 3.11 to 3.13 | zstd members raise on those Pythons | Nothing: 3.14+ has `compression.zstd` in the stdlib, and 3.13 reaches end of life in 2029 |
| `brotli` | recommended, where archivey-speedups has no wheel | Brotli single files and 7z Brotli, where archivey-speedups does not decode them | Brotli members raise `PackageNotInstalledError` without archivey-speedups | Marker fix; `brotlicffi` has the same API and could replace it |
| `lz4` | recommended | LZ4 single files and 7z LZ4 | LZ4 members raise | Marker fix |
| `archivey-package-formats` | recommended, free-threaded | RPM, Debian and macOS installer packages, ar, CPIO, XAR, CAB, makeself | opening one raises `PackageNotInstalledError` | It is ours (`packages/`), released with archivey |
| `archivey-legacy-formats` | recommended, free-threaded | LHA, ARJ, Zoo, `.Z`, and Shrink, Reduce, Implode and DCL Implode in ZIP | reading one raises `PackageNotInstalledError` | It is ours (`packages/`), released with archivey |
| `archivey-disk-images` | recommended, free-threaded | ISO 9660, UDF and CD images, SquashFS | opening one raises `PackageNotInstalledError` | It is ours (`packages/`), released with archivey |
| `archivey-dmg` | recommended, free-threaded | Apple disk images (`.dmg`) | opening one raises `PackageNotInstalledError` | It is ours (`packages/`), released with archivey |
| `archivey-compressors` | recommended, bzip3, free-threaded | LZ4, mozlz4, Brotli, lzop, LZO, bzip3 and Snappy, alone and inside 7z and SquashFS | reading one raises `PackageNotInstalledError` | It is ours (`packages/`), released with archivey |
| `cryptography` | recommended | AES for 7z, RAR and WinZip AES | AES-encrypted members raise; a header-encrypted RAR or 7z cannot be opened at all; ZipCrypto still works (pure Python) | Very unlikely to stop. If it did: `pycryptodome` covers AES-CBC and AES-CTR |
| `google-crc32c` | none (dev group) | the CRC-32C of Snappy (`.sz`) chunks; under `NATIVE_DECODERS` in the Snappy child process | nothing breaks: `crc32c` if installed, else archivey-speedups, else archivey's Python CRC (about 20 MB/s) | Nothing to do; `crc32c` (LGPL-2.1+) has the same use and wider wheels |
| `tqdm` | recommended | CLI progress bars | no progress bars | Drop it; the CLI already works without it |
| `compress-utils` | none (dev group) | Snappy blocks, and LZO1X without archivey-speedups | nothing breaks: archivey-speedups, else Python, decodes both | Nothing to do. `python-lzo` (GPL, no Linux wheels) was the accelerator before it, and stays a test oracle |
| `rapidgzip` | seekable (not in recommended) | faster gzip, zlib, DEFLATE and bzip2 with random access; runs in a child process | nothing breaks: archivey uses the stdlib decoders and seeks get slower | Remove the accelerator, or leave the extra in place and let it go stale. Nothing depends on it for correctness |
| `unrar` (external program) | none | compressed RAR members | `PackageNotInstalledError` naming `unrar` (or `unar`) | `unar` is the fallback backend. RAR listing and stored members do not need either program |

When a new major version of one of these breaks a test, pin below it with a comment
(`brotli>=1.2.0,<2`) in a patch release, then lift the pin when there is time.

## A new CPython release

- **A new alpha or beta** (for example 3.16a1): nothing to do. When the `uv` toolchain
  offers it, change the prerelease leg in `ci.yml` to the new version.
- **A release candidate**: the prerelease leg should be on it already. Read the leg once.
  Failures there are usually a dependency without a wheel yet; see above.
- **A final release**: in one small PR, drop `prerelease: true` from the prerelease rows
  in `ci.yml` (the test matrix leg, and a `free-threaded-concurrency` `3.Xt` leg if there
  is one; that job needs `continue-on-error: ${{ matrix.prerelease == true }}` back while
  it has a prerelease row, as it had for 3.15t), add
  the `Programming Language :: Python :: 3.X` classifier to the root `pyproject.toml`
  (the `archivey-cli` package has no per-version classifiers), and move the "max Python"
  legs (macOS, Windows, core-only, `ubuntu-latest / py3.X / all` in `test`) to the new
  version.
- **A Python reaches end of life** (3.11 in October 2027): drop it in a minor release,
  not a patch release. Move the "min Python" legs and the `all-lowest` leg to the next
  version, raise `requires-python` in both `pyproject.toml` files, and update
  `.python-version`.

## unrar or unar changes

- CI builds RARLAB unrar from source at a pinned version
  (`scripts/ci/install-rarlab-unrar.sh`, `UNRAR_VERSION`). A new unrar release changes
  nothing until you bump that pin. Bump it when convenient, and read
  `tests/` failures that mention unrar's output format: archivey parses unrar's listing
  and error text.
- The `unar-distro-packages` job in `ci.yml` runs the unar packaged by Debian stable,
  Debian unstable and Fedora, on the daily run only. When a distribution updates unar
  and that job goes red, check the two unar entries in [Known issues](known-issues.md)
  first: a fixed upstream bug changes the `expect:` value, not the code.

## A security report arrives

[`SECURITY.md`](../SECURITY.md) is the public policy. The steps:

1. Reports come in through GitHub private vulnerability reporting, which opens a draft
   advisory only you and the reporter can see. Reply within a few days, even if only to
   say you have it.
2. Reproduce it. For an agent, start a session on a **private fork** or in the advisory's
   temporary private fork (the advisory page has a button for it), never in a public PR:
   "Reproduce the vulnerability described in this report against main. Write a failing
   test and the smallest fix. Do not push to a public branch."
3. Fix it in the advisory's private fork, then merge, release a patch version
   ([Release checklist](release-checklist.md)), and publish the advisory. Ask GitHub to
   assign a CVE from the advisory page; GitHub is the CNA, so there is no separate
   request.
4. Write one **Security** line in the CHANGELOG entry.

A native decoder crash is a documented limit, not a vulnerability (`SECURITY.md` §Scope,
and [A fuzz job found a crash](#a-fuzz-job-found-a-crash) for what to do). A report about
one gets a link to [Known issues](known-issues.md), unless it goes further than that
limit.

## A stranger files an issue

1. Label it within a week (bug, feature request, question, or upstream problem). A label
   is enough of an answer at first.
2. For a bug, ask for what the bug-report form asks for if it is missing (version,
   `archivey info`, Python, OS, the archive or how to make it). Without a file that
   reproduces it, most archive bugs cannot be fixed.
3. For a bug with a file: "Reproduce GitHub issue N in archivey-dev/archivey, add the archive
   (or a generated equivalent) as a test fixture, and fix it in a draft PR." Follow
   `.claude/skills/address-linear-issue` for the shape of the work.
4. For a feature request, point at [`IDEAS.md`](IDEAS.md). If it is already there, add
   the issue link to that idea; demand from users is what ranks ideas now.
5. Close an issue you will not act on with a sentence that says why. An open issue
   with no answer for months looks worse than a closed one.

## A patch release

See [Release checklist](release-checklist.md). It says which steps a patch release can
skip.

## Where the rest lives

- [Known issues](known-issues.md): upstream bugs archivey works around, and what to
  check when one gets fixed.
- [Fuzzing](fuzzing.md): running and deepening the fuzz targets.
- [Review loop](review-loop.md): what the `review` label does and what it costs.
- [`AGENTS.md`](../AGENTS.md): the rules an agent session follows here.
