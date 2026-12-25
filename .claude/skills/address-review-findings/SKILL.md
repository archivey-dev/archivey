---
name: address-review-findings
description: |
  Work through review feedback on an archivey pull request: read all four channels
  (top-level, inline threads, formal reviews, CI), verify each finding before acting,
  fix what you agree with, and surface disagreements and maintainer decisions one at a
  time with full context. The counterpart to `code-review-skill` — that one produces
  findings, this one dispositions them.
  Use when: addressing review comments, responding to a PR review, "the reviewer said…",
    working through review findings, fixing CI failures on a PR, replying to review
    feedback, handling a code review, or when the user invokes /address-review-findings
    (Cursor: /address-review).
allowed-tools:
  - Read
  - Grep
  - Glob
  - Edit
  - Write
  - Bash
  - AskUserQuestion
---

# Addressing review findings

A separate agent reviewed this PR (`code-review-skill`) and posted findings. Your job is
to give **every** finding an explicit disposition — fixed, disproven, split into its own
PR, or escalated — and to leave the PR in a state where the maintainer can see at a glance
what happened to each one.

**The two failure modes this skill exists to prevent:**

1. **Silent dropping.** A finding you neither fixed nor answered is worse than one you
   argued with. The reviewer over-reports on purpose (`code-review-skill` `SKILL.md` §2); the filter is a
   disposition, not silence.
2. **Credulous fixing.** Taking a reviewer at face value and "fixing" something that was
   never broken. Automated reviewers produce false positives here regularly. Verify
   first, then act.

**Arrived here without being asked?** If you are reacting to a PR event on autopilot
rather than to a person, read `.claude/skills/steward/SKILL.md` alongside this file. It is
a router, not a second process — it carries the autonomy boundary (what you may fix and
push without asking, and what stops for a human) that this skill does not state.

---

## Anti-patterns (read these first)

They sit at the top because the compound-engineering plugin reports that a long session
may keep only the start of a skill (not measured here). Each names the section it comes
from.

- Reading only the top-level comment and missing the inline threads, or the reverse (§1).
- Treating a maintainer's inline question as a finding to be closed rather than answered
  (§1 "Who actually said this").
- "Fixed in `a1b2c3d`" with no statement of what was wrong or how it was verified (§7).
- Fixing a false positive to make a comment go away (§3).
- Batching every open decision into one wall of numbered questions (§6).
- Getting a decision from the maintainer in chat and never posting it, so the PR still shows
  an open question and the implementor re-opens it (§6 "A settled decision is not settled
  until it is on the PR").
- Writing a settled maintainer decision as if it were the reviewer's suggestion — or your
  own un-ruled preference as if it were settled (§6).
- Pushing after `ruff` without `pyrefly` / `ty` / `pytest` (§5).
- Marking a change complete and leaving it unarchived, or checking the last box early to
  look finished (§5).
- Claiming a finding "does not reproduce" without showing what you ran (§3).

---

## 1. Gather everything (all four channels)

**Mark the pull request first.** Run
`python3 scripts/review/pr_activity.py start <PR> fixes` before you read anything, and
`python3 scripts/review/pr_activity.py finish <PR> fixes` as the last step of §7, after
the push and the labels, or when you stop for a maintainer decision. The PR dashboard
shows `working: fixes` with its age, so the maintainer and other threads can see that
someone is on it, and flags it after 8 hours as left behind. The script never fails; if
it cannot set the marker it says so and you go on.

Review feedback on this repo arrives on **four separate channels**, and it is normal for
a PR to have findings on all four. Reading only the top-level comment is the most common
way to miss half the review.

| Channel | How to fetch | What lives there |
|---|---|---|
| Top-level comments | `pull_request_read` `method: get_comments` | The three-block review body or the round's closing comment; bot reviewers; prior replies |
| Inline review threads | `pull_request_read` `method: get_review_comments` | Per-`file:line` findings and the maintainer's own questions. Carries `is_resolved` / `is_outdated` |
| Formal reviews | `pull_request_read` `method: get_reviews` | Approve / Request-changes verdicts and review bodies |
| CI | `pull_request_read` `method: get_check_runs`, then `get_job_logs` for failures | Gate failures, which are findings too |

Fetch all four before touching code. A finding fixed in isolation often turns out to be
one face of something a second channel described differently.

### Who actually said this

**Attribution is not obvious in this repo, and getting it wrong wastes the maintainer's
time.** Agents commit and comment through the maintainer's account, so a comment authored
by `davitf` may be from the maintainer *or* from an agent. Distinguish by content:

- **Agent-authored** — from a bot login (`…[bot]`), or carries an agent attribution
  footer: a trailing rule and an italic line naming the tool, such as
  `_Generated by [Claude Code](https://claude.ai/code)_`.
- **Maintainer-authored** — a `davitf` comment with **no** agent footer. These are almost
  always inline threads asking a question about a specific line, and they carry the most
  weight: they are the human actually asking.

A maintainer question is not a finding to be dispositioned away. It is a question — answer
it directly, and if the honest answer is "you're right, I had the mechanism wrong", say
that.

### CI failures are findings

Treat a red check exactly like a 🔴 finding: reproduce, diagnose, fix, verify. Do **not**
re-run a job hoping it passes unless it died before any test body ran (checkout, install,
lost runner). Never skip, disable, or `xfail` a test to get green.

---

## 2. Build the ledger before you fix anything

Write down every finding from every channel with an ID before making a single edit. Use
the reviewer's IDs where they gave them; otherwise number them yourself and say which
channel each came from.

For each one, the disposition is exactly one of:

| Disposition | Meaning | Where it ends up |
|---|---|---|
| **Fix** | You agree; it is in scope | Code change + a reply |
| **Disproven** | You traced it; the code is correct | A reply with the trace — and see below |
| **Escalate** | Needs a human call | §6, one at a time |
| **Split** | Real, but too big to fix in place — **never available for a 🟢 nit** | Its own PR, linked from your reply. Anything still left after that is tracked internally — not parked in the repo or in `dev-docs/IDEAS.md` |

**A 🟢 nit has no deferred disposition.** In this repo a nit is *small*, not *optional*:
it is fixed on this PR, or the maintainer waives it explicitly and you record that waiver
as theirs (§6). "Leave it for a follow-up" is not something you may choose — nobody comes
back for it and the next agent starts with no memory of this round. The reviewer's side of
this rule is [`code-review-skill` §4 Verdicts](../code-review-skill/SKILL.md);
they match deliberately, and where you think a nit really is out of scope, that is an
escalation (§6), not a disposition.

**Scope, when the finding is a pre-existing bug.** If it lives in the mechanism this PR
already edits and the fix is proportionate, fix it here — that is a standing ruling
([`design-rules.md`](../../../dev-docs/design-rules.md) DR-23), not a scope question to
re-ask. What is genuinely out of scope is a *sweep*: the same mistake across files this
PR does not touch, or a rename rippling through many pages. Split that
into its own PR.

**A disproven finding is rarely nothing.** The review skill's routing rule runs in this
direction too: if a careful reviewer read this code and concluded it was broken, ask why.
Usually the answer is that the code is not self-documenting, which makes it 🟡 doc-debt —
a comment or an assertion that encodes the invariant, not a shrug. "Later" with no PR
and no tracked item is just dropping it slowly.

**Answer with the rule's own condition before adding a case.** When a finding asks a
comment, rule or bound to cover one more case (a reviewer asks "what about pipes?" of
"seeks are best-effort on non-seekable sources"), and the condition the text states
already covers that case, the reply quotes the condition and the text stays as it is.
When a second finding lands on the same block, rewrite the block as the condition behind
its cases ("formats with a central directory", not "ZIP, 7z and ISO") rather than adding
one more case. A list of cases grows by one finding per round; in
another project's review loop one block took 24 findings over 9 rounds this way.

**Fix the class, not the instance — in code too.** When a finding shows one input that
breaks an invariant (a stale path after one alias, a lock skipped on one error path),
find the one guard that makes every such input impossible and fix that, with a test for
the class. A point fix invites the next reviewer to find the next variant: in the week
to 2026-11-25
([evidence](../../../dev-docs/review-eval/multi-model-2026-11-25.md)), #1715 took four
Codex rounds of narrower variants of one finding, and #1833, #1757 and #1767 each had a
fix reopened the same way. If no single guard exists, say so in the reply and fix the
remaining cases here, or, for a 🟡/🔴, Split them into their own PR or escalate (§6).

To find the class, do these steps before you write the fix, and again on your own fix
before you push it (step 6 is for your own fix only). The examples are from #1839, where
`ArchiveyFileSystem.close()` must drop its garbage-collection finalizer once the
reader's teardown is complete:

1. **Write the invariant as one sentence** — the rule the finding broke, not the input
   that broke it ("the finalizer is registered exactly while teardown may still need a
   close", not "close during a read leaks").
2. **List every place where that sentence can stop being true** — every path that runs
   the event (in #1839: teardown runs from `close()`, from the end of the last running
   read, and from the end of an iteration pass; the docstrings often list them), and
   every other format, codec or shared path with the same code
   ([DR-0](../../../dev-docs/design-rules.md#dr-0-fix-the-class-not-the-instance)). Fix
   all of them, or fix where they meet.
3. **For each check in the code you are fixing, ask "what if the event lands just after
   it?"** A check followed by an act is not atomic: name what happens when another
   thread, or a callback, changes the state between the two.
4. **List what the code you replace guaranteed.** Removing a branch or an `except` arm
   also removes the case it covered; keep that case, or say in the reply why it is gone.
5. **Fix where the condition is decided, not with a stand-in at the caller.** A check
   that approximates the real event ("this call's close finished" for "teardown
   completed", "same context object" for "the collector raised it") misses the next
   path; hook the event itself, or give the code that decides a callback to run at that
   point.
6. **When your fix adds a mechanism, check its invariant on many inputs before you
   push.** A new hold, give-way, mark, hook or cutoff changes paths the finding never
   reached. Make each rule it touches into a check the code can run: a spy at the point
   where the rule must hold ("every passing metadata claim fits in what is left of the
   cap"), or a property of the result ("a limited listing is the start of the
   unlimited one"). Check two kinds of rule this way, over generated inputs and limits,
   not only the finding's one input. The step-1 sentence must fail on the head before
   your fix; if it does not, the check does not test the finding. Each guarantee from
   step 4 that the new mechanism touches (a cap, an order) passes there, so break it on
   purpose (remove the bound, skip the check) and watch the check fail.

On #1839, Codex rounds 3 and 4 each reopened a fix built on a stand-in check
(steps 2 and 5), and a self-audit with these steps found one more (step 4) before
the next round. On #1889, the fix for Codex's C9 let held members give way to the
budget of a header the second pass parses. The finding's test passed, but two rounds
later Codex found that the fix let a read go past the metadata cap (C12, blocking)
and missed a second kind of charge (C15). The cap was a step-4 guarantee: the code
before C9's fix kept it. A spy on every claim, run over 900 generated archives and caps
(step 6), finds that bug on the head with the C9 fix in seconds.

**On a deep PR, a proof pass comes before the second models.** Once the loop approves,
the PR dashboard adds the `proof` label and runs the pass when the head has sat still
for 30 minutes (add it yourself to start sooner). Work through its `P<n>` threads like
any finding, and run the loop until Opus approves those fixes (`dev-docs/review-loop.md`
§Second-model reviews, step 2).

**After a second model's review, Opus checks your fixes first.** Fix everything from the
Codex or Antigravity round, then run the `review` label loop until Opus approves the
fixes, and only then ask that model for its recheck (`dev-docs/review-loop.md`
§Second-model reviews) by putting its ready label back on (§7).

---

## 3. Verify before you act

Reproduce the finding before you fix it, and re-derive the reviewer's reasoning rather
than trusting the summary. It changes outcomes: a "missing test" finding is often a test
in a file the reviewer never opened (answer with evidence, not a duplicate test); a real
finding is often **narrower and sharper** than described, and reproducing it gives a
better fix and test; and a fix for the reported symptom can leave the *cause* alive in a
second place.

**A safety finding needs evidence to be disproven.** A finding on path escape, bomb or
resource limits, parser bounds on hostile input or the exception contract is disproven
only by a cited `file:line`, test or commit that refutes it, not by a trace in prose.
Without that it stays open: fix it, or escalate it (§6). A wrong "disproven" here ships the
bug the library exists to prevent, so it costs more than a needless fix.

When a finding is real, ask what **class** it belongs to. If an ad-hoc audit found it, the
audit is the deliverable: convert it into a standing test so the claim is checked every
run rather than resting on a sweep nobody repeats. Several of this repo's static guards in
`tests/test_escaping.py` exist for exactly that reason.

---

## 4. Fix

Standard repo rules apply — they are not relaxed because the change is review-driven:

- **Red–green for every bug fix.** Failing repro first, then the fix. Then verify the test
  actually pins the bug by reverting the fix and watching it fail. A guardrail test that
  passes against the unfixed code is worse than no test; that has happened here, when a
  test used a TAR for a bug only reachable on backends with an upfront index.
- **The same proof for any guard you add.** A property test, inventory test, static guard
  or new assertion is done only once you have broken the thing it names and watched it
  fail — and your reply says which mutation you applied
  (`CONTRIBUTING.md` §Testing standards). This repo has shipped a property test that
  passed a `return block_start` mutant and an inventory test that passed vacuously; both
  reported coverage that did not exist.
- **Fix the cause, not the symptom, and look one backend over.** If the same mistake
  could exist elsewhere, look there in the same change: the other backends, the streaming
  and random-access paths, and every caller of the function you changed. Say in your
  reply which sites you checked — "the same pattern one backend or one call over" is
  one of the commonest finding shapes here.
- **Check every "every", "all", "never", "always" and "only" you write.** A comment,
  docstring, handbook line or PR description with one of those words is a claim about
  every path, and the path you were looking at is one of them. Check it against the axes
  this repo's claims keep failing on — the seven backends (ZIP, 7z, RAR, TAR, ISO,
  directory, single-file compressors), streaming vs random access, seekable vs
  non-seekable sources, detection probes vs the reader, and Python 3.11 — or narrow the
  sentence to what you checked ("the LZMA dictionary is capped" while detection probes
  ran uncapped).
- **Contract moves ⇒ the handbook page and docs move with it**, in the same PR. If a fix
  contradicts a handbook guarantee, a rule in a remaining spec, the threat model, or a
  published doc, that is a §6 escalation, not a silent divergence.
- **Clean-as-you-go.** Leave touched code in the shape it should have. A deliberate
  shortcut needs a recorded, justified decision.
- **Consistency across documents.** When you change a claim, grep for every place that
  states it — the proposal, `design.md`, `tasks.md`, the threat model, handbook tables.
  Fixing only the copy the finding named leaves the source of it.
- **Re-read the comments around every hunk before you push.** The largest finding category
  in this repo's reviews is comments that no longer match the code: one naming a call site
  the change deleted, one explaining a case the change made unreachable, one carrying
  history ("previously", "the old implementation", "this change", a PR number, an OpenSpec
  change name, a work-batch name like `Parcel B`),
  or one claiming a bound the code does not guarantee. The rule is
  `CONTRIBUTING.md` §Coding standards; the point here is that it is cheapest to catch in
  the files you just edited, and it is the reviewer's job only because it is wording, which
  no checker can judge.

---

## 5. Gates before pushing

Run the real gate, not a subset — `./scripts/check.sh --fix` and `./scripts/test.sh`, plus
`--all-configs` when extras or versions matter. Pushing after `ruff` alone is this repo's
most common self-inflicted CI failure. The gate is `AGENTS.md` §Every task and
`CONTRIBUTING.md` §"Before pushing…"; check new tests against `CONTRIBUTING.md`
§"Cross-platform traps" (CI runs Windows and macOS). If this PR finishes an OpenSpec
change, archive it here (`CONTRIBUTING.md` §"Archiving an OpenSpec change"), or leave the
trailing task unchecked while the design is still moving and say so in your reply.

### Before the `review` label: `scripts/review/review_prep.py`

Run it before you add the label, and again before every re-label:

```bash
uv run python scripts/review/review_prep.py                        # sweep + width vs origin/main
uv run python scripts/review/review_prep.py --base <reviewed-sha>  # a round's fixes only
uv run python scripts/review/review_prep.py red-on-base tests/test_x.py::test_new ...
```

`red-on-base` needs the project environment for pytest and stops if it cannot import it;
the other two run under any Python.

- **sweep** lists doc, spec, handbook and skill lines that still name a `src/` class,
  function or constant this branch removed or renamed, a `src/` module it moved or
  deleted, or an exception type a file stopped raising (only in docs that also name the
  enclosing function). It only reports: read each hit and fix the ones that describe
  current behaviour. This is the mechanical half of "when you change a claim, grep for
  every place that states it" (§4), which the reviews showed prose alone does not get
  done.
- **width** fails on an added line far wider than its file, the mark of a paragraph
  edited in place and not rewrapped. Rewrap the paragraph, not just the line.
- **red-on-base** runs the named tests against `src/` at the merge base. Paste its table
  into the PR body wherever the body says a test fails on `main`; a test listed as
  "passes" does not pin the change, and a collection error proves only an import.

**A round's fixes are a new diff and get the same treatment.** Almost every finding after
round 1 is caused by the previous round's fix — a claim the fix moved and did not
propagate, a gap narrowed rather than closed, a comment edited and left stale. So before
you add the label again, and equally before you stop after an approving verdict, run
`review_prep.py --base <the sha the round reviewed>`, re-read that fix-diff the way a
reviewer would, and update the PR body in the same push so it no longer describes round 1.
That includes the **For dummies** section at its top: when a fix changes what the PR does
or who notices, rewrite it too.

**A conditional approval covers the fixes the reviewer wrote, not the ones you made.**
Add the `review` label again after the push, instead of stopping
(`dev-docs/review-loop.md` §Stopping it), when a fix went past the change the reviewer
spelled out: it grew past one function, or it reached locking, close or teardown, shared
state, an index or a loop's end condition that the reviewer's fix did not name. A fix
that is the reviewer's own written change, in the one function it named, needs no new
round, even when that function is a close.

### Before the `review` label: write down what the round taught

Run each 📚 `[learning]` note and each disproven finding whose answer took real
tracing through the lessons test in `CONTRIBUTING.md` §"Where does a new doc go?".
A lesson that passes goes into its home in this PR, before you run `review_prep.py`
above, so its sweep covers the new text. Record the outcome in the round's reply (§7),
one line per note or finding: `Lesson: <path §section>` or `Lesson: none (<reason>)`.
A 📚 note that stays only in a PR comment is not read again.

---

## 6. Surface disagreements and decisions — one at a time

This is the part that most needs care, because the maintainer is deciding **without having
read the diff, the review, or the surrounding docs**, and does not know the identifiers.

**Most findings need no question.** A call that `AGENTS.md` §Decide or ask makes yours
(a fix the design rules settle, a cross-format choice, internal design, docs wording),
you make: fix it, and record it in the PR body's **Decisions (agent)** section with its
reason. Ask only for the kinds that section keeps for the maintainer.

**One question per turn.** Ask the maintainer with the host's question tool
(`AskUserQuestion`, or the thread's decision card) if there is one, and in plain text
otherwise. Resolve it, then raise the next one.
Do not batch a numbered list of five decisions — that pushes the reconstruction work back
onto the person you are asking.

**Escalate when**, and only when:

- You **disagree** with a finding and the disagreement is substantive (not "I traced it and
  it's fine" — that is a disproven finding, §2, and belongs in a reply).
- The fix requires a **product or contract call** that no rule in
  [`dev-docs/design-rules.md`](../../../dev-docs/design-rules.md) settles: a VISION
  trade-off, a guarantee that would have to change, a public-API shape, a threat-model
  residual moving between "closed" and "accepted".
- Two authoritative sources **conflict** (handbook or remaining spec vs docs vs code),
  which is the standing pause-and-ask rule.
- The fix is **out of proportion** to the PR and you want a scope ruling.
- The fix makes an operation **significantly more expensive** at run time to cover a
  corner case: for example, re-decoding a whole member, an extra pass over the archive,
  or holding much more in memory (maintainer, 2026-11-03). Measure the cost, and ask
  before you push it.

**Do not escalate** routine implementation choices, anything the handbook or the design
rules already settle, or questions manufactured to look thorough.

### Decision packet (required escalate shape)

Each escalation must be decidable on its own, cold. Use the **canonical** six-field packet
in [`dev-docs/pair-workflow.md`](../../../dev-docs/pair-workflow.md) §Decision packet —
do not invent a parallel wording here. Expand every identifier; measure before asking;
optionally note what you already dispositioned so the decision stays scoped.

The test: could the maintainer answer without opening the PR? If not, it is not ready.

**Do not** paste the reviewer’s full finding list into the escalation. That list belongs on
the PR for the implementor. The maintainer only receives packets for real human calls.

### A settled decision is not settled until it is on the PR

An escalation ends when the answer is **on the PR**, not when the maintainer answers you in
chat. Once every packet you raised has been decided, post the round — findings and
decisions together — before you consider the round closed. Never hold the write-up back
waiting for a decision that has already been made.

**Name the decider.** A settled call must be visibly the maintainer’s:

> **Maintainer decision (davitf, [r3988422276](https://github.com/archivey-dev/archivey/pull/326#discussion_r3988422276)):**
> raise rather than clamp — dropping consumed bytes desynchronizes the stream. `ValueError`,
> since `streamtools` cannot raise `ArchiveyUsageError`.

The attribution is the load-bearing half, not politeness. The implementor cannot tell a
settled call from a reviewer’s preference by reading the text, and anything that reads as
an opinion gets re-litigated next round — or quietly skipped. Link the comment or packet
the decision came from where one exists. "We decided" and "it was decided" both read as the
reviewer; write who decided.

The same applies in reverse: a recommendation the maintainer has **not** ruled on stays
marked as the reviewer’s, however confident it is. Do not promote your own preference to
"decided" because nobody objected.

Never leave a settled decision only in the chat transcript. A fresh container has no memory
of earlier sessions (`CLAUDE.md`); the PR and the repo are the durable record, and the next
agent starts cold.

---

## 7. Reply on the PR

Once the round is done, the PR should record what happened to every finding.

- **Reply in the thread the finding came from.** An inline finding gets an inline reply.
  A top-level review gets a top-level reply listing one bullet per finding, keyed by the
  reviewer's own numbering. **Bullets, not a table** — same rule and same reason as the
  reviewer's side ([`code-review-skill` §3](../code-review-skill/SKILL.md)):
  the maintainer reads these on a phone. Keep each bullet to a line; anything longer is a
  reply on that finding's own thread, where whoever cares is already looking.
- **Resolve the threads you actually resolved** (`resolve_review_thread`). Leave open the
  ones that are still open — including anything escalated in §6 and not yet decided. A
  wall of stale unresolved threads is how a later round loses track of what was settled.
  An open thread also blocks the merge. The `main-rules` ruleset requires conversation
  resolution (maintainer, 2026-10-27), so every unresolved review thread blocks, whatever
  its tier and whoever wrote it: a 💡, 📚 or 🎉 annotation, a disproven finding, and an
  outdated thread too. Each one gets its reply. Resolve what you fixed, the annotations,
  a split-off once its PR or issue is linked, and anything the maintainer settled on the
  thread, with the GitHub connector tool or, in a session without it, with `gh api`
  ("Without the connector tools" below). Everything else, a disproven, not reproduced or
  won't-fix finding included, stays open for the maintainer to read and resolve
  (maintainer, 2026-11-03: a false finding can hint at another problem); name each one
  in your summary. If a merge is refused with every thread resolved, check that the
  ruleset still has that requirement.
- **Say what you did not do, and why.** Split-off and disproven findings get a line each.
- **Attribute every settled decision to the maintainer** (§6). A bullet decided by a human
  is tagged `maintainer decision` where the others carry `important` or `nit`, so the
  implementor can see at a glance which ones are not open to argument.
- **Report gates honestly.** Say which legs you ran and what they returned. If you skipped
  a leg, say that instead of implying it passed.
- **Lead with what changed**, not with a recap of the review the maintainer already has.
- **Open every posted comment with a header, then the attribution line.** The heading says
  what the reader is looking at before they read anything; the line says an agent wrote it.
  Same rule as the reviewer's side
  ([`code-review-skill` §6](../code-review-skill/SKILL.md) "Open every
  comment with a header"), with the round's outcome in place of a verdict:

  ```
  ## Round 2 · 7 fixed, 1 disproven, 1 for davitf

  **Claude Code** · `address-review-findings` · dispositions on `3060ac51`
  ```

  A reply on one finding's thread is headed by that finding instead —
  `### K6 · fixed in \`5afdbb5\``.

- **End every comment, reply and review body with the attribution footer** of the tool
  you run in, written by you; the current posting paths append nothing (`AGENTS.md`
  §Review workflow). The header's attribution line names the same tool and the model,
  or `model not stated` when nothing tells you (`code-review-skill` §6).

Reply once per round, not once per fix.

**Then ask for the next round, if the review asked to see the fixes.** The round's
closing comment says which: when it asks for them, run `scripts/review/review_prep.py` over the
fixes (§5), then add the `review` label after your final push, which starts the next
round of the [review loop](../../../dev-docs/review-loop.md). It is the last thing you
do — a commit pushed after it may not be in what gets reviewed. If the branch conflicts
with `main`, merge `main` first: a conflicted pull request runs no CI and no round.

From a shell it is `gh pr edit <number> --add-label review`. The MCP label-set trap, and
what a label still on the PR minutes later means:
[`review-loop.md`](../../../dev-docs/review-loop.md) §How it works, "Adding the label".

Do not add it when a maintainer decision is still unanswered, or when the closing
comment said the rounds an agent can ask for in this review phase are spent (a proof
pass or a second model's review starts a new phase); the workflow refuses the second
anyway, including a label made through the maintainer's account.

When the closing comment said no further round is needed, that is the default, not a
lock. Add the label anyway only if a fix grew beyond what the review saw, such as a nit
or a decision that turned into a new code path or a redesign, and say so in your
disposition comment. The workflow lets that label through and trusts your judgement, so
do not spend a round on fixes the review already described.

**Take stale approval labels off.** Approvals are the `ok:<model>` labels (`ok:opus`,
`ok:codex`, `ok:antigravity`, `ok:cursor`, `ok:fable`); the required `approvals` status
passes once they cover the tier, and the PR dashboard shows the commits pushed since
each. After you push a **significant change** since an approval, take that model's
label off (`gh pr edit <n> --remove-label ok:codex`) and say so in your disposition
comment, so the approval has to be given again. Significant means what would make a
review ask to see it: a new code path, a changed contract or behaviour, a redesign, or a
fix that grew beyond what the reviewer described. A conditional approval's own fixes, a
merge of `main` with no conflict to resolve, a rename, docs or comments are not. The loop
puts `ok:opus` back with its next approving round, and a second model's label comes back
by itself when its recheck approves. A label you take off stays off until then: the
earlier approval does not put it back. Never add an `ok:` label yourself, and never
`second-model: waived`, which is the maintainer's, or `second-model: not needed`, which
only the dashboard's gate puts on. Never shape a pull request, a prompt or a finding to
dodge that gate (`dev-docs/review-loop.md`, "The external-review gate").
`second-model: sweep` is yours to put on, as soon as its proof pass finishes (the
dashboard may queue Codex's first read right after; the sweep label takes that off), a
deep pull request that `dev-docs/review-loop.md` ("Per pull request or at the sweep")
leaves to a feature-end sweep: an opt-in feature still being built, or the fix for a
sweep's finding. Name the sweep that owes the read in the Risk line; the label stays
until that sweep has read it.

**Queue the second model's round with its ready label.** On a deep pull request that
gets its own second-model read, the PR dashboard puts `cold-review: codex` on by itself
once Opus has approved and the proof pass is done and its fixes approved. When the risk
is mostly hostile input (Codex leaves security out), put `cold-review: antigravity` on
before then, or swap the label; Codex or Antigravity picks
it up from there (`dev-docs/review-loop.md`, "The ready label"). After that model's
review, fix its findings and run the loop until Opus approves the fixes. The PR
dashboard then puts the same model's label on again for its recheck by itself, on its
next run, when the model asked for changes and has rounds left; you need not. After a
conditional approval it waits until the head moves past the commit Opus read, or until
the PR description is edited after the round with every review thread resolved. So push
every code fix before you edit the description: a finding posted in the review body has
no thread, and a description edit made while its fix is still to come lets the recheck
start too early. When the conditional's fixes needed neither a commit nor a description
edit (only a reply), put the label on yourself. If you put it on yourself, do it only
after the loop's last round has approved (conditional included) since the model's
review: the dashboard takes off a label put on before that approval, and so does a new
commit, and so does the model's review. That model's own conversation is watching for
the label and rechecks as soon as it sees it. After three rounds of that model the
dashboard puts nothing on: it shows `rounds`, and the maintainer decides. A recheck
label you take off after Opus approved stays off.

**After an approving verdict with CI green**, turn on squash auto-merge
(`enable_pr_auto_merge`, the connector tool, or its `gh api` call below; never
`gh pr merge`) for a PR whose reviews approved (on standard and deep, after the Opus
pass approves; on deep, after a second model's review approves too), unless it is one of
the few the maintainer merges. Decide with the tier script as the pull request's base
branch has it (the same ref `risk-label.yml` uses), never the pull request's copy, and
never from the labels alone (a label can be removed, and a fork's pull request gets
none):

```bash
base=main  # the pull request's base branch
git fetch origin "$base"
git show "origin/$base:scripts/review/review_prep.py" > scripts/review/.review_prep_base.py
python3 scripts/review/.review_prep_base.py --base "origin/$base" tier
rm scripts/review/.review_prep_base.py
```

When that prints "merge: the maintainer merges this one", or the review's maintainer
decisions block names a decision `AGENTS.md` §Decide or ask keeps for the maintainer,
look at each decision listed (`AGENTS.md` §Working with the maintainer, "Pull
requests"):

- **A public name, a config default, a behaviour change or a reversed ruling the
  maintainer already approved**, in a message, on a decision card or in a plan they
  accepted: an agent merges (maintainer, 2026-12-22). Read the approval itself and check
  that it covers what the pull request changes; the pull request's own word is not
  enough. Name it in the PR body's Decisions section with its date and place. If a round
  listed the change as "approved, not opened from here", or stopped for a decision that
  the approval answers, reply on the PR: what was approved, when and where, that you
  read it there, and that it covers the change. Then add the `review` label again. If
  you cannot open it either, or it does not cover the change, ask (§6).
- **The same without an approval:** ask for one (§6), and wait.
- **Anything else listed**, such as a release file or a workflow's permissions: the
  maintainer merges.

The dashboard does not queue a pull request labelled `merge: maintainer`, so for the
first case turn on auto-merge yourself. An agent merges everything not listed, deep PRs
and review-rule edits included. Any verdict leaves threads open, a conditional approval
most of all: fix the conditioned findings, reply on every thread the review opened, and
resolve each one you fixed, or the merge queue will not take the PR (the rule is in the
list above). A thread you cannot resolve yet, such as an escalated question or a finding
you disproved, did not reproduce or will not fix (the maintainer reads and resolves
those), keeps the PR out of the queue until it is answered, which is the intent:
auto-merge stays pending until then.

**Without the connector tools**, resolve threads and turn on auto-merge with `gh api`
(maintainer, 2026-12-24). In a Claude Code cloud session the calls are these; the first
lists the threads with their comment ids:

```bash
gh api repos/archivey-dev/archivey/pulls/<PR>/ccr/review_threads
gh api -X POST repos/archivey-dev/archivey/pulls/<PR>/ccr/comments/<comment id>/resolve
gh api -X PUT repos/archivey-dev/archivey/pulls/<PR>/ccr/auto_merge -f merge_method=squash
```

Those `ccr` paths exist only behind that session's proxy; anywhere else they answer 404.
Any other session (Codex, Cursor, a GitHub Actions job) uses GitHub's GraphQL API, which
the cloud session's proxy refuses in turn. The first call lists the thread ids:

```bash
gh api graphql -F n=<PR> -f query='query($n: Int!) {
  repository(owner: "archivey-dev", name: "archivey") { pullRequest(number: $n) {
    id reviewThreads(first: 100) { nodes {
      id isResolved path comments(first: 1) { nodes { body } } } } } } }'
gh api graphql -f id=<thread id> -f query='mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }'
gh api graphql -f id=<pull request id> -f query='mutation($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) {
    pullRequest { number } } }'
```

What you may resolve, and which pull requests you may queue, does not change with the
tool.
