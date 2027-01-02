# Where should a guarantee live?

[API review](brief.md) · 12 December 2026 · Recommendation for discussion

Retire permanent OpenSpec capabilities in stages. Keep the design discussions
and the tests. Give each decision one place where a maintainer can review it
and change it. An agent should be able to tell who decided the rule, which
cases follow from it and how to check its implementation.

## What went wrong

The [September discussion](../../dev-docs/discussions/2026-09-specs-to-handbook-and-tests.md)
proposed thinning specs as contributors touched them. Counting whitespace-separated
words in tracked Markdown under `openspec/specs/` gives this comparison.

| Revision | Files | Words | Words in the 24 files present at both revisions |
| --- | ---: | ---: | ---: |
| e13ac4eb | 25 | 76,462 | 75,142 |
| 5b2638df | 37 | 261,045 | 236,801 |

All 24 grew. New features explain some growth. These counts measure reading
cost only. Moving every paragraph into the handbook would preserve that cost.
The ZIP page alone already exceeds 27,000 words.

Consider [member finality](brief.md#3-separate-listing-completeness-current-entries-and-verified-bytes).
On 10 October 2026 davi defined the flag in the
[ZIP design, section D][native-zip-reader/design.md]
as saying the member's state “will not change again”. See also
[DR-8](../../dev-docs/design-rules.md). Closing the reader prevented further
updates. Commit 71e8f09f and [tests/test_late_member_fields.py](../../tests/test_late_member_fields.py) (then `test_member_state_final.py`)
applied that ruling consistently.

A caller storing the first occurrence of a duplicate needs a stronger promise.
Closing early cannot establish that no later copy exists. In
[PR #2054](https://github.com/archivey-dev/archivey/pull/2054) davi chose to require resolution,
including after listing damage (Q1). The PR revises DR-8 and the data model
for 0.7.0. A migration must preserve the original ruling, the reason for the
change and the revision where the new contract takes effect. Tests alone
cannot tell a future contributor which question each version answered.

## 1. Stop adding parallel descriptions

Change contributor and agent instructions now. Leave existing specs binding
and finish active changes under their current rules. For new independent
capabilities, record the decision and rationale in the relevant handbook or
design rule. Put examples that distinguish implementations in executable tests.
Keep the public promise and a runnable example near the API users look up.
Use signatures from code. Keep a short design discussion when a choice spans PRs.

For example, a new damaged TAR fixture belongs in pytest. Changing the meaning
of finality still needs a delta to the existing reading contract. A new format
that obeys the current reader contract can start with a handbook and tests.
If it needs a new exception to the reader contract, review that delta explicitly.

## 2. Try one retirement with a bounded scope

Start with [ar](../../dev-docs/formats/ar.md). In the PR description, account
for each requirement and scenario with a link to a decision, test, or explicit
proposal to drop it. Check the 64 KiB structural limit against DR-9 and retain
its rationale. Use sections 6 and 8 for decisions and verification. Add missing
tests first. Bring unresolved choices to the maintainer. Keep the spec in force
until the maintainer accepts the transfer and the PR updates inbound references
and removes the live spec together. Keep runtime changes separate.

Give fresh agents the same tasks on both revisions. Ask them to find the
limit, justify it, identify the boundary test and propose a change. Record
wrong answers, missed guarantees, invented requirements and files read.
Require correct answers with traceable evidence before expanding. If the
handbook is hard to navigate, fix its entry points first.

## 3. Test the difficult cases before removing tooling

Repeat for a cross-format rule such as finality, one ZIP topic and a packaging
constraint. For finality, ask what happens on early close, a listing gap and
a later checksum failure. Use [the invariant register](../../dev-docs/invariants.md)
and its read(0) decision as a model for linking a ruling to executable checks.
For packaging, retain constraints that tests cannot fully express in prose.
Have a consumer solve the same public API question with only published docs
and types. Fix gaps there.

Retire validation and archive jobs only after the last live dependency and
active change are accounted for. Preserve archived designs, decision records,
fixtures and historical links. Check contributor scripts, CI and agent skills
before removing the CLI dependency.

[native-zip-reader/design.md]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-10-30-native-zip-reader/design.md
