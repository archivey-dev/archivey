# `review/` — deep-review briefs & findings

External deep reviews of the codebase: each is commissioned with a **brief** (the
scoped prompt handed to a fresh model) and produces **findings** (SUMMARY + theme
files + QUESTIONS). Each review in flight has one directory here, with at least a
`brief.md` that says what it covers. Findings land beside the brief as the review runs.

A review is finished when every actionable finding is fixed, or deferred on purpose. Then:

1. Write each decision that it led to on the handbook page of its topic.
2. Delete its directory, and add a row to
   [`records.md`](../dev-docs/history/records.md#later-additions) with the last commit
   that has it.

The reviews finished before 2027 are in git history too: `records.md` names the commit.
Before you review an area again, read the `SUMMARY.md` of the finished review there, so
the budget is not spent re-litigating settled ground. Work that a review leaves over is
tracked internally, not in this directory.

Two directories stay at the top level without being a review in flight:

- `sweep/` holds the conventions for the whole-codebase reading pass
  ([`sweep/README.md`](sweep/README.md)).
- `problem-catalogue/` is a reference: 146 problems any archive library has to solve,
  stated without archivey's answers
  ([`SUMMARY.md`](problem-catalogue/SUMMARY.md)). Two tests check that every
  entry has its four fields and that fields 1 to 3 name nothing of archivey's.

## Conventions every brief inherits

Briefs reference this section instead of repeating it.

- **Baseline first.** Capture a green baseline before hunting and record it (tests
  passed/skipped, coverage, `pyrefly`, `ty`, `ruff`). Briefs are the exception to
  the review skill's no-re-run default (`SKILL.md` §6) — no CI run to inherit. The
  `openspec` CLI comes from `scripts/setup-dev-env.sh`; to install it by hand, see
  `CONTRIBUTING.md` §OpenSpec changes.
- **Three dependency configs.** Behaviour changes by both presence and version of
  optional libs. Exact commands in `CONTRIBUTING.md` → "Before pushing": `[all]`,
  `[all-lowest]` (`--resolution lowest-direct`), and zero-dep `[core-only]`. Say
  which config a finding reproduces in.
- **VISION is the tie-breaker.** Rank findings against its two load-bearing claims:
  (1) safe by default (extraction cannot be zip-slipped, symlink-escaped or
  decompression-bombed unless the caller opts out), (2) memory-safe parsing of hostile
  input (no native-code parser attack surface). A finding that undercuts one of them
  outranks a same-severity one that doesn't. VISION's other priorities (one uniform
  interface, honest cost signals, damaged input, the perf bands, which it calls
  aspirational) still count, below those two.
- **Error contract** (`CONTRIBUTING.md`): raw library/`OSError`s crossing the
  boundary are translated to the `ArchiveyError` tree; unrecognized exceptions
  propagate raw (no catch-all); `ArchiveyUsageError` sits deliberately outside the
  tree.
- **Deliverable shape** (as the finished reviews have it): a `SUMMARY.md` (headline +
  top-findings table with severity/where/status), theme files, a `QUESTIONS.md` for
  maintainer decisions, and a "**what is actually fine**" section. Findings traced
  from code (`file:line`), behaviour-focused (a fix-worthy finding names the
  concrete input/state that triggers it), with a runnable repro where practical.
  **Pause and ask** rather than silently resolving a spec/design discrepancy
  (`CONTRIBUTING.md` §Working with the contract); a design question no spec covers goes
  through `dev-docs/design-rules.md` first.

## Provenance notes

- The only artifacts from a completed review are what got committed here — there are
  no chat transcripts to consult. Cite the `brief.md` / findings and the OpenSpec
  `design.md` files by path and commit.
- The security round's briefs recorded which earlier findings were already **closed**
  (#104 dedupe digests, #100 benchmark gate, #109 name safety, #82/#83 listing
  limits) and two conclusions a later refactor **overturned** (the "don't touch
  `SegmentedDecompressorStream`" verdict, collapsed in #96; the "7z parser is clean"
  verdict, restructured in #93). Future briefs should keep doing this — a re-review
  that resurfaces settled ground wastes budget.
