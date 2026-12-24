# Archivey v2 — Agent Guide

**This file is canonical for agents.** `CLAUDE.md` is a pointer to it plus a few
Claude Code–specific environment notes. Each rule has one home; this file holds what every
session needs and points at the rest.

## Every task

1. **Check the environment.** `scripts/setup-dev-env.sh` runs at session start and ends
   with a verification block. If `unrar` or `7z` is missing, about a hundred tests skip
   quietly while the suite stays green — read those last lines (§Session setup).
2. **Run the gates with the scripts**, not hand-assembled commands:
   `./scripts/check.sh --fix` (seconds, every fast gate), `./scripts/test.sh` (minutes),
   `./scripts/test.sh --all-configs` when the change can reach an optional library, and
   `uv run python scripts/review/review_prep.py` before each review round.
   [`CONTRIBUTING.md`](CONTRIBUTING.md) §Getting started says when each applies.
3. **Coding and testing rules** are in `CONTRIBUTING.md`. **Design questions** go through
   [`dev-docs/design-rules.md`](dev-docs/design-rules.md) first — its index lists every
   rule in one line each. Most calls are yours to make and record (§Decide or ask); ask
   the maintainer only for the few that section keeps for them.
4. **Get the PR reviewed.** Open it with a title in the form `[type] Area: what changes`
   (`CONTRIBUTING.md` §Pull request titles; a check fails any other), push, then add the
   `review` label as the last action; a separate Claude session reviews it
   ([`dev-docs/review-loop.md`](dev-docs/review-loop.md)). Work through the findings
   with `address-review-findings`, push, and add the label again when the review asked
   to see the fixes. Do not review your own diff or spawn a reviewer.
   An agent merges the PR once its reviews approve and CI is green, unless it is one of
   the few the maintainer keeps (§Working with the maintainer).
5. **Public-repo rules.** No internal-tracker URLs or keys anywhere in the repo, PR text or
   commits — write "tracked internally". End every comment and review you post with the
   agent attribution footer (§Review workflow). A `CHANGELOG.md` line goes under
   `## [Unreleased]`, merged into a line on the same topic when one exists; a plain bug
   fix needs no line (CONTRIBUTING.md §Cutting a release).

## What this repo is

This repo (`archivey`) is the clean-slate **v2** of the Archivey archive library: read,
stream, and safely extract ZIP / TAR / RAR / 7z / ISO / SquashFS / CPIO / ar / RPM / makeself / CAB / XAR / LHA / ARJ /
directory / single-file-compressed archives behind one uniform interface. The previous
v1 tree is [`davitf/archivey-old`](https://github.com/davitf/archivey-old).

It is a **pure Python library** — no server and no web UI. It does ship a CLI
(`archivey list|test|extract|info`, `openspec/specs/cli/spec.md`), but "running the
application" normally means exercising the library API:
`archivey.open_archive(path)` / `reader.extract_all(dest)` plus the detection
helpers (`detect_format`, `format_availability`, `list_supported_formats`).
All backends ship: ZIP, TAR, **7z**, **RAR**, directory, and
single-file-compressed (gz/bz2/xz/lzip/LZMA Alone/zstd/zlib). RPM, ar, deb,
CPIO, XAR, macOS packages, CAB and makeself ship in `packages/archivey-package-formats`,
ISO and SquashFS in `packages/archivey-disk-images`, DMG in `packages/archivey-dmg`,
LHA, ARJ, `.Z` and the old ZIP methods in `packages/archivey-legacy-formats`, and LZ4,
mozlz4, Brotli, lzop, bzip3 and Snappy in `packages/archivey-compressors`;
`[recommended]` installs all five.

7z and RAR are read with **native** parsers, not `py7zr` / `rarfile`, which are test
oracles only; RAR member data goes through an external `unrar` (or `unar`). ADRs 0001 and
0002 and the format pages ([`dev-docs/formats/`](dev-docs/formats/README.md)) have the
detail. Python 3.11+, zero-dependency core (ADR 0011), sync-only API (ADR 0005), `uv` for
tooling, type-checked with Pyrefly and ty.

## Where things live

- [`dev-docs/index.md`](dev-docs/index.md) — the map of maintainer docs, and of what lives
  outside `dev-docs/` (VISION, `docs/`, OpenSpec, `review/`).
- [`dev-docs/code-map.md`](dev-docs/code-map.md) — where in the source to make a change,
  and §"Where the answers live": which doc answers which kind of question.
- [`dev-docs/pair-workflow.md`](dev-docs/pair-workflow.md) — the everyday loop and the
  decision packet; [`dev-docs/formats/README.md`](dev-docs/formats/README.md) — the
  handbook pages.
- **The contract is the handbook and the tests**: the Guarantees of the format and topic
  pages, the promises in `docs/`, and the tests that check them. `openspec/specs/` holds
  only the rules that have not moved to a page yet. Committed work is the open changes
  under `openspec/changes/`. `dev-docs/IDEAS.md` is the public ideas page (not
  commitments). Open issues and deferred findings are tracked internally.
- When the handbook, `docs/`, the tests or a remaining spec disagree with each other,
  **pause and surface the discrepancy to the maintainer** rather than silently picking a
  winner.
- A new case under an existing rule gets a test, not a new row; if it shows a missing
  guarantee, settle the decision first. Every guarantee a PR adds cites its basis: a
  maintainer ruling, an earlier PR, a design note, or the rule or DR that implies it.
  Behaviour seen only in code or tests is an observation, not a decision. See
  CONTRIBUTING §"Working with the contract".

## Writing English (unslop + ASD-STE100)

**Standing rule for every agent session.** Two skills shape prose here. They cut
different things, and where both apply, both run:

- [`unslop`](.claude/skills/unslop/SKILL.md) cuts **AI tells** — puffery,
  throat-clearing, decorative ornaments, vague claims. It applies to maintainer-facing
  prose: chat replies, decision packets, PR comments, thin briefs.
- [`asd-ste100`](.claude/skills/asd-ste100/SKILL.md) cuts **ambiguity** — sentences a
  reader can parse two ways. It applies to every piece of English an agent writes here:
  chat with the maintainer, user-visible text (exception messages, CLI output, and
  `docs/`, the README and the release's CHANGELOG entry, where
  [`write-user-docs`](.claude/skills/write-user-docs/SKILL.md) ranks it below being true
  and sounding like a person),
  pull request titles and descriptions, review and inline comments, commit messages, and
  code comments in `src/` and `tests/`.

User docs prose, a new page or a one-sentence fix, follows the voice and the Diátaxis
mode table in [`write-user-docs`](.claude/skills/write-user-docs/SKILL.md), which puts
"sounds like a person" above STE.

**Advice, not a gate** (maintainer decision, 2026-09-22). A semicolon or a long sentence
is not a defect, and a review must not report one as a finding. Improve the prose in a
file you are already editing and leave the rest alone. Which mode to pick, what the rules
never override (a hedge, a quotation, `CONTRIBUTING.md` on comments) and how to read a
clean `ste-lint.py` run: [`dev-docs/writing-english.md`](dev-docs/writing-english.md).

## Session setup (`unrar`, `7z`, `openspec`, deps)

`scripts/setup-dev-env.sh` provisions everything: the `unrar` and `7z` system
binaries, the `openspec` CLI, `uv sync --group dev --extra all`, and the
format-on-commit git hook. It runs automatically — Claude Code web sessions via
the `SessionStart` hook (`.claude/hooks/session-start.sh`), Cursor Cloud via
`.cursor/install.sh`. Both call the same script so they cannot drift. Run it by
hand after a manual clone; it is idempotent.

**Do not skip this.** RAR data tests and the benchmark gate's `rar_*` cases *skip*
when `unrar` is absent, and encrypted-ZIP fixtures skip without `7z` — quietly. A
container missing them runs about a hundred fewer tests while still reporting all-green,
and `--update-baselines` refuses to run there. The script ends by printing what is
missing; read that line.

- **`unar`** backs `tests/test_rar_unar.py`. The setup script installs Ubuntu's package,
  which archivey refuses (it drops some RAR5 members;
  [`known-issues.md`](dev-docs/known-issues.md)), so those tests skip and the
  verification block prints `REFUSED unar`. To run them, build 1.10.8 with
  `scripts/ci/install-unar-from-source.sh --dest ~/.local/bin`.
- **`openspec`** installs to `~/.local/bin`; the manual recipe and the common commands
  are in `CONTRIBUTING.md` §OpenSpec changes.
- **Gates from a `git worktree`** work unchanged; the one trap (an empty `.venv` that
  makes the type checkers report every optional import missing) is in
  `CONTRIBUTING.md` §Getting started. If a gate cannot be run for environment reasons,
  say it was not run.
- **Cross-platform traps** (encodings, Windows-illegal names, path separators, case
  folding) are in `CONTRIBUTING.md` §Cross-platform traps. CI runs Windows and macOS;
  you develop on Linux.
- Rare tasks have their own page: the v1 reference repo `archivey-dev`
  ([`dev-docs/archivey-dev.md`](dev-docs/archivey-dev.md)), Atheris fuzzing
  ([`dev-docs/fuzzing.md`](dev-docs/fuzzing.md)), releases
  ([`dev-docs/release-checklist.md`](dev-docs/release-checklist.md)), and maintenance
  events such as a red scheduled job, a broken dependency, a security report or a new
  issue ([`dev-docs/maintenance.md`](dev-docs/maintenance.md)).

## Review workflow (two agents, two skills)

PR review here is a **handoff between two agents**, and each half has a skill.

**Each rule has one home, and the other places link to it.** Restating a rule in five
files is what produced duplicate findings and a defect fixed twice. The split is by
*reader*:

| Reader | Reads | Holds |
|--------|-------|-------|
| Implementer | `CONTRIBUTING.md` | Every coding and testing rule — typing, exceptions, comments, config bounds, red–green, the three-config gate |
| Implementer | `address-review-findings/SKILL.md` | How a finding gets dispositioned |
| Reviewer | `CONTRIBUTING.md` + `code-review-skill/SKILL.md` | Review-only: finding discipline, output shape, verdicts, severity, posting. It routes to one doc per kind of review — `code-pr.md` (two passes, what to check, citing CONTRIBUTING rather than repeating it), `fix-round.md`, `whole-file-sweep.md` |
| Reviewer, sometimes | `code-review-skill/reference/reviewing-proposals.md`, `…/deep-reviews.md` | Opened only for what they name — a proposal, a commissioned `review/` brief. A contract-moving code PR opens the first for its values check alone |
| Autopilot | `steward/SKILL.md` | Only where this repo differs from a generic watcher |

`SKILL.md`, `.cursor/commands/*.md` and this section are **entrypoints**. An entrypoint
routes: it names a concern and points at the file the rule lives in, and it may bind
host-specific facts. It does **not** restate the rule, because the restatement is the copy
that drifts. Adding a rule means editing one file — if you find yourself editing a second,
the rule is in the wrong place.

1. **A separate agent reviews** the PR with `code-review-skill`, in a session the
   [review loop](dev-docs/review-loop.md) starts when the `review` label is added. It
   posts the full findings to the PR; the maintainer gets decision packets only.
2. **The implementing agent works through them** with `address-review-findings`
   (Cursor: `/address-review`). Every finding gets an explicit disposition — fixed,
   disproven, escalated, or split into its own PR when it is too big to fix in place.
   Nits are fixed, not deferred. Nothing is dropped silently.
3. **An agent may pick the review up without being asked.** A Claude Code session
   subscribed to PR activity reads `.claude/skills/steward/SKILL.md` before it acts on a
   CI or review event; `steward` routes to `address-review-findings` and records where it
   may push autonomously. Why the two skills stay separate, and why the `steward`
   directory must not be renamed: ADR
   [0018](dev-docs/decisions/0018-review-and-address-stay-separate-skills.md).
4. **Linear issues** use `.claude/skills/address-linear-issue/SKILL.md` (Cursor:
   `/address-linear-issue`): read the ticket, fix it, open the PR, add the `review` label.
   Same two skills, sequenced; the loop is the second opinion.
5. **Never shape a pull request to dodge a review.** The dashboard's external-review
   gate decides which deep pull requests skip the Codex/Antigravity read. Do not split,
   trim, re-title or reword a change, a prompt or a finding to land under it; split by
   area or concern only (`dev-docs/review-loop.md`, "The external-review gate").

**Nothing from the internal tracker goes into PR text or repo files.** This repository is
public; the tracker is not. Three rules, and the check that enforces one of them; all
are about the *internal tracker* only:

- **Never** an internal-tracker URL, anywhere — PR title or body, review or inline
  comment, commit message, or a file in the repo.
- **Not** an internal-tracker key (the `TEAM-123` shape) in a PR title or body, a review
  or inline comment, a commit message, or a file in the repo. Write "tracked internally"
  instead: the reader cannot open the ticket, so the key is dead weight to them and it
  publishes the internal layout.
- `scripts/checks/check_tracker_urls.py` (in `check.sh` and CI) enforces the URL rule for
  tracked files only. Keys, PR text, comments and commit messages are on you.
- **GitHub `#nnn` is the public record and is always fine** — in PR text, commits,
  comments and repo files alike. This rule does not touch it.

Work is tracked internally (maintainer decision, 2026-10-09: open issues and the review
backlog moved out of the repo; `dev-docs/IDEAS.md` stays as the public ideas page). A
file in the repo says "tracked internally" where it needs to say that work remains, and
carries the reasoning itself. A finding is not parked in the repo: fix it in the PR, or
open its own PR when it is too big to fix in place; a design point's reasoning goes on
the format handbook page (§6). Put the PR URL on the tracker item, never the reverse.

**Agents post through the maintainer's GitHub account**, unless the host has its own bot
identity (`cursor[bot]`, `qodo-code-review[bot]`). So a comment from the `davitf` login
carrying an agent attribution footer — `_Generated by [Claude Code](https://claude.ai/code)_`
in Claude Code sessions, the equivalent elsewhere — is an agent; the same login *without*
one is the human. End every comment and review you post with the footer of the tool you
run in, written by you: `\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_`
from Claude Code, `\n\n---\n_Generated by [Cursor](https://cursor.com)_` from Cursor, the
same shape naming itself from any other agent. Never sign as a tool you are not, and
never leave the footer out on the hope that a tool adds it: the current paths append
nothing, and two footers on a body are better than none. The model goes on the
comment's header line, not in the footer, and `model not stated` when nothing tells you
(`code-review-skill` §6 "Open every comment with a header"). Read inline threads
carefully: the maintainer's own questions arrive that way and carry more weight than an
automated finding.

## Working with the maintainer

The maintainer decides; agents settle everything a rule or the code can settle. Design
questions go through [`dev-docs/design-rules.md`](dev-docs/design-rules.md) first. This
section is how to work and how to ask.

**Decide or ask.** The maintainer took the agent's recommendation on about 85% of some
120 decisions put to them, and 27 of 28 decision cards (an analysis of the rulings from
2026-09 to 2026-12; maintainer, 2026-12-16: "I agree with almost all recommendations").
So most calls are yours. Make them, and list each in the PR body's **Decisions (agent)**
section with a one-line reason; the maintainer may reverse one in review.
- **Yours:** a bug fix or behaviour the design rules and the maintainer's principles
  settle, the stricter option for a shape only a crafted archive produces included;
  a cross-format choice where the official tools agree or are silent (make every format
  behave the same); internal design, refactors and where code lives (the better end
  state wins, unless it costs speed); PR mechanics (splits, tier, tests, follow-ups,
  closing a superseded PR); docs wording; the details inside a design already ruled.
  When unsure whether to keep a promise a handbook row or a remaining spec makes, keep
  it.
- **Lean the way the maintainer does:** remove a mechanism rather than keep two; one
  behaviour across formats over matching each format's own tool; no up-front or
  common-path cost (pick the lazy or bounded variant); the stricter option for crafted
  shapes, in every policy; check real archives before claiming nobody writes a shape;
  reuse an existing option before adding one.
- **Still the maintainer's**, one decision packet each, the recommendation first and a
  "remove it" option where one fits: a public name or API shape (one mechanism or two);
  a user-visible default, limit values included; the official tool against consistency
  when they split on real, well-made archives; a change that makes a common operation
  noticeably slower or adds up-front cost; scope (new features or formats beyond the
  ask, holds, what a release contains); dropping a reviewer or gate from the review
  process; reversing one of their earlier rulings (it needs a new argument, ADR 0019);
  accepting a residual risk in the threat model; releases, secrets, permissions and
  workflow triggers.
- **When to ask:** only when the maintainer has said they are free. Until then keep
  working on the recommended option where it can be undone, and batch the questions.

**Before asking.**
- Check the finding against current `main` and measure rather than assert. Several
  questions have been withdrawn because the finding behind them was stale.
- Search the design rules, the handbook page and the ADRs. If a rule settles it, act,
  and name the rule in the PR.
- Ask yourself the questions in design-rules §"Questions to ask yourself first",
  especially "does this affect other formats?" and "what does the official tool do?".

**How to ask.** One decision packet at a time, in the shape of
[`dev-docs/pair-workflow.md`](dev-docs/pair-workflow.md) §Decision packet, which also
holds what every packet adds on top of its fields. The full finding list stays on the PR.

**Recording a ruling.** A ruling comes from a maintainer message, review or an option
picked on a decision card. Write it in your own words, not as a quote. Keep the decider,
date and place, and add the reasons and what would reopen it, because a bare citation
does not let anyone re-evaluate or accept the ruling later. Put format-specific rulings
on the handbook page, and general ones in `dev-docs/design-rules.md`.

**Pull requests.**
- Split work by context: one concern per PR, and a separate PR per fix in a batch. A
  bundle of "simple" fixes grew a long tail of reviews once (PR 532).
- A test harness PR waits for the fixes it needs.
- An agent merges every PR once its reviews approve and CI is green, deep ones,
  review-rule and merge-rule edits included (maintainer, 2026-12-16: "let's change it so
  you can merge everything unless it's something I actually care about"). On standard
  and deep that approval includes the Opus pass, and on deep a second model's review too
  (maintainer, 2026-11-22). The exceptions are of two kinds:
  - **Approved first, then an agent merges:** a public name removed or a top-level one
    added (`design-rules.md` DR-12a), a config default, a behaviour change users would
    notice, and a ruling of theirs reversed. The maintainer approves the change itself,
    in a message, on a decision card or in a plan they accepted. After that an agent
    merges the PR like any other (maintainer, 2026-12-22). The PR body's Decisions
    section says which approval it is, with its date and place, and an agent reads the
    approval itself, not only that line, before the PR can merge: the review when it can
    open it, otherwise the agent that addresses the review, which says so in a reply. An
    approval covers what it named: ask again about anything the PR changes beyond it.
    With no approval yet, the PR waits for one.
  - **The maintainer merges:** a release, what a workflow may do (its permissions,
    secrets, triggers or actions, a new workflow, a required check or a job dropped from
    a `needs:` list), which PRs skip the external review, a defended property dropped or
    cut down, a non-guarantee accepted, and a new runtime dependency.

  The tier command's `merge:` line names those of both kinds that a script can see, run
  from the base branch's copy as `address-review-findings` §7 shows ("merge: the
  maintainer merges this one"). It cannot see an approval, so for the first kind the
  approval outranks the line and the `merge: maintainer` label. The review lists what a
  script cannot see (a behaviour change, a reversed ruling) in its maintainer decisions
  block, unless it is approved and the approval was read. Size alone is not a reason: a
  large diff merges like any other.
- `main` refuses a merge while any review thread is open, so every thread needs its
  reply and its resolution first (`address-review-findings` §7). Standing rule from the
  maintainer (2026-11-03): an agent resolves each thread whose finding it fixed, right
  after its "Fixed in" reply, and turns on squash auto-merge for a PR an agent may merge
  (above) once its review approves and CI is green (the PR dashboard also does this
  at `next: merge`), never on a PR labelled `hold`, which waits for a later release
  until the maintainer takes the label off. Use the GitHub connector tools
  (`resolve_review_thread`, `enable_pr_auto_merge`); a session without them does these
  two steps with `gh api` (maintainer, 2026-12-24). `address-review-findings` §7 has the
  calls, one set for a Claude Code cloud session and one for any other; what may be
  resolved or merged is the same. The agent resolves what it fixed, the 💡/📚/🎉
  annotations, a split-off once its PR or issue is linked, and anything the maintainer
  settled on the thread. Everything else, a finding answered as disproven, not
  reproduced or won't-fix included, stays open: list it for the maintainer, who reads
  those and resolves them (a false finding can hint at another problem). A fix that
  makes an operation significantly more expensive to cover a corner
  case (re-decoding a whole member, an extra pass, much more memory) pauses for the
  maintainer first (`address-review-findings` §6).
- The PR body is the record of a piece of work. Do not commit working plans to the repo.
- Every PR body an agent writes follows `.github/pull_request_template.md` and opens
  with its **For dummies** section (the release script's scripted PRs aside): what the
  thing is, the bug or gap with a concrete example, what the change does, and who
  notices, in plain words for a reader who has not seen the code (maintainer,
  2026-11-19). The template's comment says what goes in it. Keep it true as the PR
  changes, like the rest of the body.
- A PR may add or edit `CHANGELOG.md` lines under `## [Unreleased]` when they fit its
  sections: merge into an existing line on the same topic and keep the list short and
  user-facing. A plain bug fix needs no line; the release counts those in the shared
  **Fixed** line, which PRs leave alone. The release PR does
  the final pass (CONTRIBUTING.md §Cutting a release).

**Outside the repo.** Upstream bug reports are drafted by agents and filed by the
maintainer. Repository settings, publishing and the PyPI name are the maintainer's.
