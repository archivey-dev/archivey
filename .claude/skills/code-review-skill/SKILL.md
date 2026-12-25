---
name: code-review-skill
description: |
  Archivey's review skill: how to review a pull request, a fix round, an OpenSpec
  proposal, a whole-file sweep or a commissioned deep review, and how to post the result.
  Use when: reviewing an archivey pull request or its fixes, reviewing an OpenSpec
    proposal or design doc, sweeping files, a commissioned `review/` brief, a review-loop
    round, or when the user invokes /code-review-skill. Not the builtin /code-review or
    /security-review; this skill reports findings and edits nothing.
allowed-tools:
  - Read
  - Grep
  - Glob
  - Bash      # reproduce a finding or check a runtime claim — not to re-run the gates (§6)
  - WebFetch  # look up current docs and best practices
  - Task      # subagents for reading outside the diff (§How to spend turns; model per host)
---

# Code Review Skill

This file holds what every review in this repo needs: how to report, the output shape,
verdicts, severity, and how to post. What to *do* depends on what you are reviewing, and
each kind has its own doc (§1). Read this file, then the one doc §1 names for what you
are reviewing, plus `CONTRIBUTING.md` on a first look. Nothing else is required reading.

> Started as a Python-only subset of
> [awesome-skills/code-review-skill](https://github.com/awesome-skills/code-review-skill)
> (MIT). The repo's own rules outgrew it and now live here; the upstream-derived guides
> remain as optional reference (§1), under the original `LICENSE`.

**Invoke it by name: `/code-review-skill`.** A bare `/code-review` is a *builtin* skill —
different output shape, and it will edit code. (Cursor's
[`.cursor/commands/code-review.md`](../../../.cursor/commands/code-review.md) routes
`/code-review` here.)

**Repo default — report findings, edit nothing** unless the user asks. Output is markdown
prose in the three-block shape (§3), never a host-specific findings tool.

## Stop rules

A short form of six §6 sections, kept at the top because the compound-engineering plugin
reports that a long session may keep only the start of a skill (not measured here). Where
this list and §6 disagree, §6 wins; edit both together.

- Edit nothing unless the user asks; otherwise the implementer fixes (§6 "Do not fix while
  reviewing").
- Do not re-run the gates or re-measure what an earlier round recorded; run a command
  only to reproduce or check a claim, and say what you ran. A commissioned `review/` brief
  overrides this: record a baseline first (§6 "Do not re-run the gates",
  `reference/deep-reviews.md` §1).
- Never add the `review` label; your verdict says whether another round is wanted (§6 "The
  `review` label is a command").
- Submit with `event: COMMENT` and carry the verdict in the text; GitHub refuses an
  approval on your own PR (§6 "You cannot post a GitHub approval").
- End every review body, inline comment and reply with the attribution footer (§6
  "Attribution footer").
- **Post the review to the pull request yourself**: inline comments first, then the body
  (§6, opening paragraph). A review that exists only in your chat answer is not done,
  whatever host you run in. Posting is not editing, so "edit nothing" does not stop it.
  Say in your answer what you posted, with the review's link.

## How to spend turns

Each tool call that ends a turn re-sends the whole context, and a review's cost is mostly
that: the eval reviews of 2026-10-30 made one call per turn, and re-reading the cached
context was about half the bill. Two habits cut it without reading less. Stated in
the loop's prompt, they cut the cost of a first look on five recent pull requests by
about a fifth; important findings held and fewer nits came back, in one run of each
arm (`dev-docs/review-eval/results.md`):

- **Batch.** When the next calls do not depend on each other's output (the diff stat, a
  grep, two files, the tier command), send them in one turn. One call per turn only
  when its output decides the next call.
- **Read the immediate surroundings yourself; delegate the wider search.** Read
  yourself the diff, the immediate surroundings of each change (the rest of each
  changed function and its docstring, the helpers in the same file it calls, the code
  next to it that a new helper may duplicate, the tests of a touched function), the
  lines a finding cites, and the review's own instructions and contracts (this skill,
  the §1 reference doc, `CONTRIBUTING.md`, the deep-tier docs, what pass 2 opens).
  Send the wider searches to subagents (the `Task` tool, called `Agent` in newer
  versions), on Sonnet in Claude Code and on Composer 2.5 or later in Cursor: callers across
  the tree, sibling formats and codecs, shared state in other modules, history.
  `reference/code-pr.md` §Reading outside the diff says how.

## 1. What are you reviewing?

| Reviewing | Read | Why it is separate |
|---|---|---|
| A code PR, first look (round 1, or a reviewer new to the PR) | [`reference/code-pr.md`](reference/code-pr.md) | Two passes — code cold, then context — and the archivey checklists |
| A code PR again, after fixes (round 2 on) | [`reference/fix-round.md`](reference/fix-round.md) | Scope is the fix-diff, not the PR: almost every finding after round 1 comes from the previous round's fix |
| An OpenSpec proposal or `design.md` | [`reference/reviewing-proposals.md`](reference/reviewing-proposals.md) | No code tree to read cold, so values first |
| Whole files rather than a diff (a sweep batch) | [`reference/whole-file-sweep.md`](reference/whole-file-sweep.md) | One `SWEPT` marker per file, findings or not |
| A commissioned `review/` brief | [`reference/deep-reviews.md`](reference/deep-reviews.md) | A different deliverable and a baseline you record yourself |

**Also read [`CONTRIBUTING.md`](../../../CONTRIBUTING.md) at the start of a first look.**
It holds the coding and testing rules; `code-pr.md` says which of them PRs here break and
does not restate them.

### How deep: the tier

What a pull request changes sets how deep the review goes, not its author or its size.
Run `python3 scripts/review/review_prep.py tier` first: it is stdlib only, so it needs
no project environment, and it compares against `origin/main`. It prints the tier, what
decided it, and whether the public API changed. The path lists, and why each path is on
its list, live in that script.

- **Light** — every changed path is maintainer prose, tests or benchmarks. An agent's
  instructions and contracts are never light (skills, commands, `AGENTS.md`,
  `CONTRIBUTING.md`, the design rules, the threat model, the API surface), and neither
  are the gates among the tests and benchmarks, or the user docs (`docs/`, the README,
  the CHANGELOG, SECURITY.md), which get the Opus round (design rules DR-22b). Read the
  diff and the files it touches. Open `CONTRIBUTING.md`, the handbook and the domain
  checklist only for what a change reaches into. Finding
  discipline does not change: what you find is still reported and labeled. The verdict
  is 🔄 only for a 🔴 (§4), so a light PR ends in one round otherwise.
- **Standard** — the review this skill and its reference docs describe, unchanged. A
  standard PR can still get the security pass (below, under Deep).
- **Deep** — a change whose bugs a second model should look for: it moves the public API
  (archivey's surface, or archivey-speedups' type stubs), adds a reader, parser, codec
  or native kernel file, changes the code (not only docstrings or comments) of a layer
  every format goes through (`DEEP_SECURITY`, `DEEP_CORE`), or carries a
  `Review-Tier: deep` trailer in one of its commits. The trailer is for what paths
  cannot show: a change to the architecture, a non-straightforward change, or tricky
  code (concurrency, crypto, resumable state, limits). It can raise the tier and nothing
  lowers it. It does not by itself keep the second model's read: the external-review
  gate can still skip a small trailer pull request outside its risky areas
  (`dev-docs/review-loop.md`, "The external-review gate"). A standard pull request that
  you think should be deep is a 🟢 that asks for the trailer, like a wrong tier line.
  Workflows, the release script and the review loop's files are not deep on their own:
  they are standard with the security pass. A deep pull request needs a Codex, Cursor or
  Antigravity review that approves, after the Opus pass, before it merges (maintainer,
  2026-11-22; Antigravity added 2026-11-24), shown by its `ok:<model>` label (§6 "The
  approval label"), unless the maintainer put `second-model: waived` on it, or the
  implementer put `second-model: sweep` on it because a feature-end sweep owes the read
  (`dev-docs/review-loop.md`, "Per pull request or at the sweep"), or the dashboard's
  gate put `second-model: not needed` on it ("The external-review gate"). Check that
  label against that section's rule: a change to the public API or a shared layer keeps
  its own read, and a wrong label is a 🟡. A pull request split, trimmed or re-titled to
  dodge the gate is a 🟡 too, and so is a severity you would lower only to keep it under
  the gate's count. This tier is not a commissioned deep review: `deep-reviews.md` does
  not apply. Everything in Standard, plus
  [`threat-model.md`](../../../dev-docs/threat-model.md) and
  [`security-review-guide.md`](reference/security-review-guide.md), and the security
  pass below. On a fix round, trace every fix outward (`fix-round.md`), not only the
  ones that moved a contract.

  **Every round on a deep pull request ends with a security pass**, done after the rest
  of the review and reported on its own. Safe handling of hostile input is what the deep
  paths carry, so it gets its own attention rather than whatever is left after the
  general review (maintainer, 2026-10-30). Format code reads hostile bytes too, so a
  pull request of any tier gets the pass when the script prints `security pass: yes`
  (deep, or a release or review-loop file), when its Risk section's `Security:` line
  says yes, or when the change meets one of that line's rules in
  `.github/pull_request_template.md` whatever the line says (maintainer, 2026-10-31).
  The line can be raised, never lowered: run the pass, and a "no" on a change the rules
  cover is 🟢, like a wrong tier line. The script's two lists set the attacker:

  - *A library path* (`DEEP_SECURITY`, `DEEP_CORE`, and format or codec code the rules
    above cover): the attacker controls the archive or the directory source. Take each
    defended property in `threat-model.md` §3 the path carries, or, where §3 names none
    for it, the guarantee every library path carries: writes stay inside the
    destination, resources stay bounded, and archive-supplied input reaches a command
    line or a terminal only as inert text. Try to break it with a crafted name, size,
    offset, link target or member order, a truncated or concatenated stream, or a
    hostile directory source. Build each attempt and its destination in a fresh
    temporary directory outside the checkout. Run it under the library configuration the
    pull request ships (the defaults, unless the diff changes them), never a tighter
    one; keep a bomb that works cheap from outside the library instead: a small fixture,
    a `timeout`, a capped `ulimit -v`. Where a `tests/test_cve_regressions*.py` case
    sits near the change, read it for the shape of a known attack and take its result
    from CI, or say CI has none yet. A pull request below deep that gets the pass also
    reads `threat-model.md` for it.
  - *The release's and the review loop's own files* (`PROCESS_FILES`: workflows, the
    release script, the loop's prompt and scripts, this skill): the attacker is whoever
    can open a pull request or write its title, body, branch name, label or a comment.
    Try whether that text can reach a `run:` line, a token with more scope than the job
    needs, a step that runs the pull request's code with secrets, shared CI state the
    job's token does not scope (the Actions cache, artifacts other jobs restore), or an
    agent that it steers into a command, a token or a write it should not make.

  Running an attempt checks a claim; it is not a re-run of the gates (§6). Report one
  `Security pass:` line per property or file (§3): what you tried and what happened. A
  finding that breaks a §3 property or the library guarantee starts at 🔴, and comes
  down only with a measured reason the input cannot reach the code or the harm is
  bounded, said in the finding. A finding on the loop's or the release's files is rated
  on its impact like any other, with the reason stated. A fix round runs the pass over
  what its fixes changed and what they reach (`fix-round.md` §Check what each fix
  reaches), and writes lines for those alone. A reviewer new to the
  pull request after an earlier pass reads its lines and runs its own on whatever they
  left untried or did not trace through.

The Snapshot line names the tier. Check the PR body's Risk section against the script: a
public API change the body does not declare is 🟡, and a wrong tier line is 🟢.

**Authoritative sources — open when a finding touches them:**
[`VISION.md`](../../../VISION.md) (product tie-breaker),
the Guarantees of the [handbook pages](../../../dev-docs/formats/README.md) (the
contract, revisable when wrong), and `openspec/specs/` for the rules not moved there
yet, [`dev-docs/design-rules.md`](../../../dev-docs/design-rules.md) (the maintainer's
recurring rulings, written as rules — check one before calling something a maintainer
decision), [`dev-docs/threat-model.md`](../../../dev-docs/threat-model.md) (the security
design: trust boundaries and open design gaps),
[`review/README.md`](../../../review/README.md) (deep-review conventions; open reviews
are the top level of `review/`).

**Lessons already written down — read for every format the change touches:** its
handbook page in [`dev-docs/formats/`](../../../dev-docs/formats/) (§5 Sharp edges,
§6 Decisions) and [`dev-docs/known-issues.md`](../../../dev-docs/known-issues.md). A
change that repeats a recorded trap, or contradicts a recorded decision without saying
so, is a finding.

**Optional guides**, archivey-scoped — open one only when a finding needs it:
[Architecture](reference/architecture-review-guide.md) ·
[Performance](reference/performance-review-guide.md) ·
[Security](reference/security-review-guide.md) ·
[Common bugs](reference/common-bugs-checklist.md) ·
[Error handling](reference/cross-cutting/error-handling-principles.md) ·
[Concurrency](reference/cross-cutting/async-concurrency-patterns.md).
The fill-in report form is [`assets/pr-review-template.md`](assets/pr-review-template.md).

## 2. Finding discipline

Archivey reviews optimize for **maximum code quality with a human maintainer as the
filter** — not for an automated gate minimizing false positives. So **over-report on
existence, be rigorous on labeling.** Raise the concern; never suppress a real one
because you're unsure. The discipline is honest labeling, not silence.

The two-axis + reclassification model below is richer than any host's findings schema,
which is why the output is prose. Posting to a PR → §6.

### Two axes: severity ≠ confidence

Rate every finding on both axes so the maintainer reads **severity × confidence** and
decides:

- **Severity** — impact *if the finding is real*: 🔴 `[blocking]` / 🟡 `[important]` /
  🟢 `[nit]` (plus 💡 / 📚 / 🎉 non-blocking). Mapping for this repo: §5.
- **Confidence** — `CONFIRMED` (you traced the actual failing path: definitions, callers,
  guards) / `PLAUSIBLE` (real risk, not fully traced or no repro built) / `DISPROVEN` (you
  traced it and the code is correct — **route it, don't delete it**).

Low confidence lowers the *confidence tag*, never the decision to report: a
🔴 `PLAUSIBLE` finding is still reported.

**`CONFIRMED` means quoted:** the finding quotes the lines that fail, from the reviewed
HEAD. An absence found only by grep ("nothing calls this", "no backend sets it") is
`PLAUSIBLE` at most, because the lazy `__getattr__` exports in `archivey/__init__.py` and
`BackendRegistry` lookups hide uses from a grep. Say what you searched.

### Verification routes findings; it never silently culls them

After the code + context passes, re-trace each candidate against the actual path —
definitions, callers, guards — rather than pattern-matching. Tracing changes the tag and
may *reclassify* — it does not delete real concerns. When a finding comes back `DISPROVEN`,
ask *"why did I, reading carefully, think this was broken?"*:

- A careful reader could reasonably have misread it → the code isn't self-documenting.
  Re-file as 🟡 **clarity / doc-debt** (`code-pr.md`'s documentation-debt rule) — a comment,
  clearer name, or an `assert` that encodes the invariant.
- Tracing revealed a genuine but non-obvious invariant → 💡 / 📚: suggest the comment or
  assertion that would have made it obvious.
- A careless misread ordinary attention would have avoided → drop it; a 🟢 nit is fair if
  it still cost real review effort.

Only a careless self-misread is ever dropped. Everything else becomes a (possibly smaller)
finding.

### Failure scenario: requested, not gating

Name a concrete trigger where you can — input / archive / state → wrong result, crash, or
contract violation. `CONFIRMED` + repro ⇒ flag it as a **red–green regression-test
candidate** (CONTRIBUTING wants red–green for bug fixes; `code-pr.md` §Testing). Can't
build one → the finding still stands, tagged `PLAUSIBLE` / needs-repro. A missing repro
lowers confidence, never existence.

### Keep findings disciplined (inside block 2)

Over-reporting fails only when it is *unlabeled*. Hold the noise down by discipline, not
suppression:

- **Dedupe by root cause** — one finding per cause; cite one site, list the rest.
- **Rank** by severity, then confidence within a tier.
- Briefing (block 1) stays thin and carries the index; detail lives in each finding's own
  thread (block 2); decisions (block 3) stay only what needs you.

### Report the class, not only the instance

A finding that names one input invites a point fix, and the next round then finds the
next variant: on #1839, Codex rounds 3 and 4 each reopened a fix that covered only the
path the finding showed. So for every 🔴 and 🟡 you mark `CONFIRMED`, look for the class
before you post, and put what you found in the same finding:

1. **The invariant**, in one sentence: the rule the code broke, not the input that broke
   it.
2. **Where else it can break**, and what you found there: every other path that runs the
   same event (the docstrings often list them), the same code in other formats, codecs
   and shared paths
   ([DR-0](../../../dev-docs/design-rules.md#dr-0-fix-the-class-not-the-instance)), and
   the window just after each check on the same state (another thread, a callback). Send
   the wide searches to subagents (§How to spend turns). Each other site you confirm
   goes into this finding's list of sites, not into a finding of its own (one finding
   per cause, above); a site you checked and found safe is named as checked.
3. **The guard that fixes the class**: where the condition is decided, not a stand-in
   check at the caller that approximates it. If you see no single guard, say so.

Put these under a **Class:** line in the finding. A 🟢 needs none of this, except a
`caller-misuse` 🟢, which still names its one guard (§5). A finding whose class is the
one site you cite needs only "Class: this site only" and what you checked. The
implementer runs the same steps on the fix (`address-review-findings` §2), so this is a
second chance at the same search, not a replacement for it.

## 3. Output shape — three blocks (required)

Three blocks, and **they do not all go in the same place.** Blocks 1 and 3 are the review
body; block 2 is the inline threads, one per finding (§6). The body is therefore a
summary with an index, and the detail sits on the line it concerns, where it can be
replied to and resolved (maintainer decision, davitf, 2026-09-21).

The maintainer often has **not** read the diff: design the body for that reader, and the
thread for the implementor. [`assets/pr-review-template.md`](assets/pr-review-template.md)
is the fill-in form.

**Every posted comment opens with a header carrying the round and the verdict** — review
body, inline finding and reply alike. Exact shapes: §6 "Open every comment with a header".

**No tables in anything you post.** They wrap into unreadable columns on a phone, which is
where the maintainer reads them. Bullets instead, one per row. This is about *posted*
comments: the tables in this file and in the rest of the repo are unaffected.

**Brevity fence.** Short form applies only to how blocks 1 and 3 are *presented*. It must
not reduce review depth (the full passes in the review type's doc, and the values check
where the change moves a contract; same tracing and checklists), finding discipline
(over-report on existence; severity × confidence), the specificity of a finding **in its
thread**, or real pause-and-ask items in block 3 — when unsure whether something needs a
human call, include it and label confidence. If block 1 is short because the analysis was
thin, that is a failed review, not compliance with this shape.

#### 1. Maintainer briefing (read this first)

For the maintainer skimming without the code open. Half a screen unless the change is huge.

- **What this change is** — 2–4 sentences: intent, main files/areas touched, behaviour
  delta, in plain language. Assume no familiarity with the PR or the OpenSpec change name.
  **Once per PR, not once per reviewer.** Write it only if no review on this PR carries one
  yet, whoever wrote that one; any later review opens with the status bullets over the
  existing IDs (`fix-round.md`) instead. The one exception is a rework that made the
  earlier description wrong: then give one line on what changed. (Fix-diff scope stays
  per *reviewer*: a reviewer new to the PR reads `main...HEAD`.)
- **Findings** — the index, and the only list of findings in the body. One bullet each,
  ranked by severity then confidence, including 🟢 and 💡: ID, severity, confidence, reach
  (on a 🔴 or 🟡), the gist in one sentence, the location, and a link to the thread.
  Nothing else. The full finding is in the thread, and a body that repeats it is the
  length problem this shape exists to fix. **Post the inline comments first, then the
  body**, because a review submitted in one call creates both at once and the body would
  have no URLs to link to (`POST .../pulls/{n}/comments` returns each comment's
  `html_url`, and §6 records that a review body cannot be edited afterwards through the
  MCP tools). A finding whose thread URL you genuinely cannot get is listed with its
  `file:line` alone rather than held back.
- **Snapshot** — one line: size (approx. lines / small|medium|large), the tier (§1), who
  merges (the script's `merge:` line), the scope you reviewed, and gates (CI status,
  §6). The verdict is already in the header, so the Snapshot does not restate it.
- **Security pass** — every round that gets the pass (§1): one short line per property or
  file, `Security pass: <property or file>: <what you tried> → <what happened>`, with the
  finding ID where it found one. A fix round's lines cover what its fixes change and
  reach.
- **Pass 1 (cold)** — first look at a code PR only: one line naming what the code alone did
  not explain before you opened the PR body or the design, each with its finding ID, or
  `nothing`. It makes the cold read checkable; the rule and why it exists are in
  [`code-pr.md`](reference/code-pr.md) §Pass 1.
- **What's fine** (optional, 1–3 bullets) — load-bearing things that looked correct, so the
  briefing isn't only negatives. Put it inside the collapsed block (§6) rather than in the
  running text.

Zero findings worth action? Say so here and keep blocks 2–3 minimal (`None.`).

#### 2. Implementor handoff (goes on the PR)

For whoever fixes or replies. **This block is not text in the review body — it is the
inline threads**, one per finding, anchored on the line it concerns (§6). The body carries
only the index from block 1.

Write each thread to be read months later by someone who has only that thread in front of
them: the finding's own header (§6), then what is wrong, why it matters, the fix
direction, and the trigger. No "as above" / "see the briefing" / "see K3" — a thread that
points at another comment is unreadable the moment someone opens it from a notification.

**A finding with no location stays in the body**, under the index and in full, still with
its ID: process, missing coverage, contract drift across documents. Those are the exception
and they are usually few; when they are not, the body grows and that is correct.

Standing alone is about surviving that split, not about being carried elsewhere: the PR is
the only destination, and nothing here is written for anyone to take away (the rule is under
block 3 below).

**Evidence, not prose.** Each finding carries severity, confidence, location (`file:line`),
what's wrong, why it matters, fix direction, and a trigger / repro note where possible
(`CONFIRMED` + trigger ⇒ red–green candidate, `CONTRIBUTING.md` §Testing standards). A 🔴
or 🟡 marked `CONFIRMED` also carries a **Class:** line (§2 Report the class). Don't
restate the diff, narrate your process, or pad with transitions. Terse is not thin:
cutting evidence to look brief violates the brevity fence, cutting prose does not.

Every finding gets a thread, 🟢 nits and 💡 suggestions included. Ranking happens in the
index; a thread is ranked by where it sits in the file.

#### 3. Maintainer decisions (your attention)

**Only** items that need a human call — this block is the maintainer UI; block 2 is worker
mail for whoever addresses the PR. Use the canonical decision packet in
[`dev-docs/pair-workflow.md`](../../../dev-docs/pair-workflow.md) §Decision packet —
same six fields, same cold-start test. Do not invent a shorter parallel list. List here
what needs the maintainer's approval and the tier script cannot see: a behaviour or
default change users would see, a public concept no merged plan settled, a reversed
ruling of theirs, a weakened defence the threat model still claims, a weakened gate (a
job dropped from `CI gate`'s `needs:`), or any other call `AGENTS.md` §Decide or ask
keeps for the maintainer. A new internal subsystem, a refactor, a process or review-rule
change is not one: an agent merges those. **A public name, a config default, a behaviour
change users would notice or a reversed ruling that the maintainer has already approved
is not one either** (maintainer, 2026-12-22), once the approval has been read at its
source and covers the change. You read it when it is a comment or review of theirs on
GitHub with no agent header or footer (`address-review-findings` §1, "Who actually said
this"), or a plan merged in the repo; name it in block 1. An approval in a chat or on a
card you cannot open: list the change here in one line instead of the six fields, as
"approved on <date> in <place>, not opened from here: can an agent that can open it
confirm on the PR that it covers <change>?" The verdict is `decision`, so the PR stops,
and that is its question. The maintainer has nothing to answer when an agent does: an
agent that can open the approval reads it and replies on the PR
(`address-review-findings` §7), and the next round accepts that reply. A weakened
defence, a weakened gate and everything else `AGENTS.md` has the maintainer merge stay
here even when approved. Put a question here only when `AGENTS.md` §Decide or ask keeps
it for the maintainer; any other call goes in block 2 with your recommendation, for the
implementer to make and record. Routine "please add a test for X" fixes belong in
block 2. Nothing to decide → `None.` Do not invent filler questions, and do not drop a
real decision gap to keep the section empty.

Posting for a split implementor/maintainer workflow: blocks 1–2 go on the PR; if you also
chat with the maintainer, send **block 3 packets only** unless they ask for the full
handoff.

**The posted review is the whole handoff — do not also write a prompt for the implementing
agent.** No “paste this into a fresh agent” brief, no prompt file, no second copy of the
findings in chat or in a scratch document. The implementing agent runs
[`address-review-findings`](../address-review-findings/SKILL.md) and reads the PR
threads itself, so the copy is redundant on the day it is written and wrong a round later,
when a thread has been replied to and the copy has not. Block 2 stands alone so that it
survives being **split across PR threads** — not so the maintainer has something to carry
to a worker. A fix direction too long for a thread still belongs in the thread.

**A decision the maintainer already settled is no longer a block 3 item.** Move it into
block 2 where the implementor works, marked as theirs and not yours:

> **Maintainer decision (davitf): fix, do not defer.** Nits on this PR are to be closed,
> not carried.

Re-raising a settled call sends the implementor back to the maintainer for an answer that
exists; leaving it unmarked lets it read as reviewer preference, which gets argued with or
skipped. Name the decider and link the comment or packet where there is one. A
recommendation the maintainer has **not** ruled on stays yours, however confident — do not
promote your own preference to "decided" because nobody objected.

**Do not hold the review waiting on a decision that has already been made.** Once every
block 3 packet is settled, the review goes on the PR: a settled decision that lives only
in a chat transcript is lost. The responder's counterpart is
[`address-review-findings`](../address-review-findings/SKILL.md) §6.

Reviewing an OpenSpec proposal (`reviewing-proposals.md`) uses the same three blocks: "what
this change is" summarizes the proposal's intent, and block 2 is the handoff for whoever
revises the proposal or implements it later.

## 4. Verdicts and the round budget

### Verdicts — what each one commits to

The header's verdict is a claim about whether the PR is ready to merge **as it stands**,
so use these meanings and no others:

- **✅ Approve** — nothing left to change. Every finding is `DISPROVEN`, already fixed in a
  later commit, or a 💡 / 📚 / 🎉 annotation that carries no action.
- **✅ Approve, conditional on the listed fixes** — no 🔴 stands, and every remaining 🟡
  fix is either behaviour-neutral (a docstring, a comment, a handbook or doc line, the
  PR body, a test, a name, a line wrap) or a **local behaviour fix**: you can write the
  exact change ("raise `X` instead of `Y` at line N", "add `if x is None: raise …`"),
  it stays inside one function, and none of the 🔄 triggers below applies. Any 🟢
  qualifies. Say which IDs the approval is conditioned on, in the heading itself.
  This is the one verdict that approves with work outstanding; the conditioned findings
  are still posted in full (block 2, inline threads, IDs) — approving is not shorthand
  for dropping them.
- **🔄 Request Changes** — a 🔴 stands, or a 🟡's fix changes what code does and is not a
  local behaviour fix: it touches locking, close or teardown, shared state or an index,
  or a loop's end condition; the same pattern exists at other call sites; or you cannot
  spell out the exact change. A 🟢 never makes the verdict 🔄, whatever its fix touches:
  that is the one exception, and it is what the reach rule and the round budget below
  rely on. On #1834, #1783 and #1782 every fix that caused a later finding was of one of
  these kinds, while single-function guards and error swaps caused none. Fixes that
  change behaviour are where later rounds' findings come from: about 20 of the findings
  after round 1 in the week to 2026-11-25 were caused by an earlier fix or merge
  (`dev-docs/review-eval/multi-model-2026-11-25.md`). On a light PR (§1), only a 🔴.
- **⏸️ Maintainer decision needed** — block 3 is not empty (§3).

There is no 💬 Comment verdict (removed 2026-11-25). It meant "act on these, I do not
need to look", which is the conditional approval when no 🟡 fix changes behaviour,
and 🔄 when one does. Rounds that used it (#1728, #1782) let behaviour fixes land
without a re-read.

**A finding's reach does not set the verdict by itself.** Tag every 🔴 / 🟡 with what
reaches it (§5 "Reach"). A `caller-misuse` finding whose worst outcome is a clean
`ArchiveyError`, or the wrong `ArchiveyError` subclass, is 🟢: it is fixed on this PR,
so by the 🔄 rule above it never makes the verdict 🔄 alone.

**"Only nits left" is not a reason to merge.** In this repo a 🟢 nit is *small*, not
*optional*: it gets fixed before merge, on this PR. "Leave it for a follow-up" is not an
available disposition — nobody comes back for it, and the next agent has no memory of this
round (`CLAUDE.md`). So never write "good to merge, only nits remain": either the nits are
fixed, or the verdict is the conditional approval above, which keeps them on the
implementor's list. Only the maintainer waives a nit, explicitly; when they do, record it
per the settled-decision rule in block 3.

The 💡 / 📚 / 🎉 tiers are the genuinely optional ones — they propose or teach and do not
ask for a change. Their threads still need a reply and a resolution before the merge, as
every open thread does (`address-review-findings` §7).

### Round budget — from round 3, nits do not hold the PR

**From the third round on, if only 🟢 nits remain open, the verdict is
"✅ Approve, conditional on the listed fixes" and you stop reviewing.** Do not open a
fourth round to confirm wording changes you already described. Whether it then merges
follows `AGENTS.md` §Working with the maintainer: an agent merges it once the reviews
approve and CI is green, unless it needs the maintainer's approval or merge. This
bounds re-reading, not merging.

This is not a relaxation of the nit rule — the conditioned findings are still posted in
full and still fixed. It is a bound on *re-reading*: late rounds find almost only 🟢
wording, and part of that is churn an earlier fix on the same PR created.

A round 3+ that finds a 🔴 or a 🟡 is a normal round — say so and keep going. The budget
binds only the case where the remainder is nits.

**Under the automated loop the verdict is what stops the loop**, not a suggestion it
weighs — and unlike the budget above it, that is not a round-3 rule: a conditional
approval at round 1 ends the loop at round 1. The round's verdict file maps 🔄 Request
Changes to a closing comment that asks for another round, and the two "I do not need
to see the result" verdicts — a plain approval and the conditional approval above —
to one that asks for none, whatever rounds the cap has left
([`dev-docs/review-loop.md`](../../../dev-docs/review-loop.md) §Stopping it). So the
verdict line is a decision about spending another review, and writing 🔄 to keep a round
in hand spends one on wording you have already described.

## 5. Severity

🔴 `[blocking]` must fix · 🟡 `[important]` should fix, discuss if you disagree ·
🟢 `[nit]` small, but still fixed on this PR — *small*, not *optional*.
Non-blocking annotations: 💡 `[suggestion]` · 📚 `[learning]` · 🎉 `[praise]`.
Pair each finding with a confidence tag — `CONFIRMED` / `PLAUSIBLE` / `DISPROVEN` (§2).

| Label | Archivey examples |
|-------|-------------------|
| 🔴 `[blocking]` | Path escape on default extract; catch-all exception translation; core grows a hard dep; unjustified type suppressions; silent solid O(n²) on a common API; deliberate new debt with no recorded decision; public contract change left undocumented *and* undiscussed |
| 🟡 `[important]` | Dishonest cost signal; format parity hole without docs; missing red-green test for a bugfix; threat-model gap touched but unaddressed; CLI forced to import `internal/`; code contorted to match a questionable guarantee without raising a revision; non-obvious logic that only makes sense after reading OpenSpec/`design.md`/long PR prose (pass-1 doc debt, `code-pr.md`) |
| 🟢 `[nit]` | Naming, comment polish, non-user-facing refactor suggestions — *small*, not *optional*: still fixed on this PR (§4) |
| 💡 / 📚 / 🎉 | Alternatives, teaching notes, praise — non-blocking |

When unsure whether something is 🔴 vs 🟡: **does it undercut a VISION claim or the
error/safety contract?** If yes → 🔴.

### Reach: who can trigger it

Every 🔴 and 🟡 names its reach after the confidence tag, in the inline heading
(`` ### K3 · 🟡 `[important]` · `CONFIRMED` · reach: `normal-use` ``, §6) and in the
index line (§3 block 1). Put the trigger first in the finding.

- **`hostile-bytes`** — an archive's bytes trigger it. Always counts in full: this is
  the threat model, however unusual the bytes.
- **`normal-use`** — ordinary calls, threads used as the docs allow, real file-likes,
  real platforms and filesystems.
- **`caller-misuse`** — only the caller's own code doing something the docs do not
  invite: a callback (password provider, `on_progress`, `on_source_read`, a filter, a
  logging handler) that re-enters the reader or closes its streams; a retry after the
  caller's own callback raised; `__index__` objects or wrong types passed to a kernel;
  garbage-collector timing; a platform corner stacked on `TRUSTED` (8.3 names plus hard
  links).

A `caller-misuse` finding is 🟡 only when its outcome is a hang, deadlock, crash, bare
`AssertionError`, data loss or a write outside the destination; otherwise 🟢 (§4). Say
what one guard would make the whole class impossible, not only your example (§2 Report
the class): a second `caller-misuse` finding of the same class asks for that guard, not
another case (`address-review-findings` §2).

## 6. Posting the review to a pull request

**When you review a pull request, you post the review to it yourself**, in every host
(Claude Code, Codex, Cursor, Antigravity or any other), without being asked again. Then
the implementing agent works through it (`.claude/skills/address-review-findings/`).
Your chat answer is a short pointer to what you posted, not the review. Only a review
the user asked for in chat, of something that is not a pull request, stays in chat. If
posting fails, say so and give the error. Do not paste the review into chat in its place
(Codex did this on 2026-11-24/25 until told to post).

**Mark the review in progress** when you review a pull request outside the review-loop
and proof-pass workflows, whose runs the PR dashboard already shows: run
`python3 scripts/review/pr_activity.py start <PR> <role>` before you start and
`python3 scripts/review/pr_activity.py finish <PR> <role>` once the review is posted,
with your role: `opus`, `fable`, `codex` or `antigravity`. `batch_cold_review.py`
`--next` and `--post` do it for Codex and Antigravity. The dashboard shows the marker
with its age and flags one left on past its limit.

That handoff is the reason for the rules below: a review that reads well in a terminal but
cannot be dispositioned finding-by-finding costs the next round more than it saved.

Six of these sections have a short form in §Stop rules at the top of this file; change
both together.

### Stable IDs, one thread per finding

- **Give every block-2 finding a stable ID and keep it across re-reviews** — a re-review
  of `F3` says `F3`, not `2`. The responder's status list and the maintainer's memory
  both key on them; renumbering between rounds silently breaks both.
- **Prefix the ID with your own initial** (`K1`, `K2`, … from Claude Code) rather than a
  bare `F`, so IDs from different reviewers on one PR never collide. Keep counting up
  across your own rounds on that PR — `K7` follows `K6` even in a later round.
- **Post each block-2 finding that has a `file:line` as an inline review comment** anchored
  there, not buried in one long top-level wall. Inline findings can be replied to and
  resolved individually, which is what makes the state of a round visible later.
- **Post blocks 1 and 3 as the review body** (or a top-level comment): the maintainer
  briefing and the decisions are about the change as a whole and have no line to anchor to.
  The body's finding list is the **index only** — one bullet per finding, linking to its
  thread (§3). Do not also paste the findings into it.
- Findings without a location — process, missing coverage, contract drift across documents
  — stay in the top-level body, still with IDs, and there they are written in full.

Where the host cannot post inline comments, one top-level comment is acceptable, but the
IDs are not optional.

### Open every comment with a header

A footer is only visible once the reader reaches the end, and a comment that opens with
prose gives the reader nothing to decide from until they have read it. So **every** posted
comment — review body, inline finding, reply — opens with a markdown heading, then one
attribution line.

The heading answers "do I care about this one?" before anything else. On the review body
it carries the **round and the verdict**; on a finding it carries the ID, severity and
confidence, which are that finding's verdict. Maintainer decision (davitf, 2026-09-21).

**Review body:**

```
## Round 2 · 🔄 Request Changes

**Claude Code** · Opus 5.5 · `code-review-skill` · `3060ac51` · scope `9f21ab4..3060ac51`
```

Conditional approval names what it is conditioned on in the heading itself:
`## Round 3 · ✅ Approve, conditional on K7, K9`.

**Inline finding:**

```
### K6 · 🟡 `[important]` · `CONFIRMED` · reach: `normal-use`

**Claude Code** · Opus 5.5 · `code-review-skill` · round 2 · `3060ac51`
```

**Reply on a thread:**

```
### K6 · still open

**Claude Code** · Opus 5.5 · `code-review-skill` · round 3 · `f65b6d05`
```

Use `## ` in a review body and `### ` in an inline comment or reply. The level is what
keeps the raw markdown readable, and it nests a finding's heading under the body's.

Agents post through the maintainer's account, so the avatar says `davitf` on most
threads; the header is what makes them scannable. The attribution line names the tool
you run in, like the footer, and the model behind it: `**<tool>** · <model> · ...`. Every
host names its model, Codex and Antigravity included, so the maintainer can compare
reviewers later. Give the name your session or the user tells you, with the effort or
mode when you know it (`GPT 6.2 Sol, medium`). When nothing tells you, write
`model not stated` in that slot rather than guess a name.
The examples above say **Claude Code**; a Cursor review says **Cursor**. The model goes
here, not in the footer, because the footer line is matched verbatim by the posting
tools. Keep the attribution to one line; the detail belongs under it.

### Do not re-run the gates — or re-measure what a previous round recorded

The implementer and CI already ran `check.sh` / `test.sh`. A review does **not**
re-run ruff, pyrefly, ty, or the test suite. Glance at CI in logistics (`code-pr.md`) only
enough to know whether failures are in-scope. The Snapshot "gates if known" line
is that status — not a claim you re-ran them.

Run a command only when the review itself needs a result CI cannot give:
reproducing a suspected bug, checking a runtime claim, confirming a "does not
reproduce." When you do, say exactly what you ran. A "does not reproduce" with
no command is still a copied claim.

**The same rule applies to your own earlier rounds.** Rebuilding a fixture, re-timing a
bomb, re-running a mutant, or re-deriving an offset that a previous round already
established is the largest measured waste in this loop.

So **close every review body with a `Measured this round` list** — one line per command,
with its result. **It is written for the next round, not for the maintainer, so collapse
it**, along with the other next-round material: "What's fine", and the outward-trace note.
GitHub renders `<details>` as a one-line disclosure triangle, so the data survives at no
cost to the reader who does not want it:

```
<details><summary>Measured this round · what's fine · outward trace</summary>

- `pytest tests/test_sevenzip_bcj2.py -q` → 63 passed

</details>
```

The blank lines inside the block are required — GitHub does not render markdown flush
against the tags. Nothing a decision depends on goes in here: findings, the verdict and
block 3 stay in the open text.

The next round inherits that list and re-runs only what the new HEAD invalidates. When
you do re-run something, say what changed to make it necessary. An empty list is a
perfectly good answer and should be written as `None.`

**CI not posted** (unpushed, or still running): the Snapshot line says
`gates: CI pending`. Don't infer a result, don't stand in for CI — ask the author
to push.

**Exception — commissioned `review/` briefs** (`deep-reviews.md`): baseline first still
holds. No CI run to inherit, and the skip count is itself evidence.

### You cannot post a GitHub approval — expected, not news

Agents here post through the maintainer's own account, and GitHub refuses
`event: APPROVE` on your own pull request:

```
422 Unprocessable Entity — Can not approve your own pull request
```

This is the normal, permanent state of this repo's review loop, not a failure to report.
So:

- **Submit the review with `event: COMMENT`** (`pull_request_review_write`, method
  `submit_pending`). `REQUEST_CHANGES` is rejected on your own PR for the same reason —
  `COMMENT` is the only event that goes through.
- **Carry the verdict in the text**, where the header already puts it. The
  briefing's `✅ Approve` / `✅ Approve conditional on K4, C5` / `🔄 Request Changes` is the
  review's actual conclusion; the green check in GitHub's UI is not available to say it.
- **Do not narrate the limitation** to the maintainer as a discovery each round, and do not
  retry `APPROVE` to see if it works this time. If it is worth a line at all, it is one
  clause in the handoff ("verdict in text; GitHub blocks self-approval"), not a paragraph.
- A human approval, where the repo's checks require one, is still the maintainer's to give.
  Nothing you post substitutes for it.

### The approval label

An approval counts only through its `ok:<model>` label, which the required `approvals`
status reads (`scripts/review/pr_dashboard.py`). Nobody adds these by hand. The review
loop puts `ok:opus` on and takes it off when a round closes. **A second-model review
(Codex, Antigravity, Cursor, Fable)** sets its own label through the PR dashboard
workflow, within a minute of being submitted: a verdict that approves, conditional
included, puts `ok:<model>` on, and one that does not takes it off. Fable's label shows
on the dashboard but does not count toward the deep tier yet.

For that to work, the review must be one the workflow can read:

- **Submitted from the maintainer's account** (where agents post) or as Cursor's app.
  A review by anyone else sets no label.
- **Headed the §6 way**, with the verdict on the first line and your model's name in
  bold on the attribution line: `## Round 2 · ✅ Approve` and then `**Codex** · …`. The
  workflow reads the model from that bold name and the commit from the review itself,
  and the dashboard counts the commits pushed after it.
- **Pinned to the commit you read.** Pass it as `commit_id` to
  `POST /repos/{owner}/{repo}/pulls/{number}/reviews`, or as `commitID` when you create
  the pending review through MCP. Commits pushed after it then show on the dashboard as
  commits since the approval.

Do not add or remove an `ok:` label yourself.

### Attribution footer

Every review body, inline comment and reply ends with the attribution footer, written by
you, naming the tool you run in: `\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_`
in Claude Code, `\n\n---\n_Generated by [Cursor](https://cursor.com)_` in Cursor, and the
same shape naming itself in any other agent. Never sign as a tool you are not. Do not
count on the posting path to add it: the current paths append nothing, and a review body
posted without it cannot be edited afterwards through the MCP tools. The rule and why:
`AGENTS.md` §Review workflow.

### The `review` label is a command

Adding the `review` label to a pull request starts a review round
([`review-loop.md`](../../../dev-docs/review-loop.md)). A reviewer never adds it: whether
another round is wanted is what your verdict says, and the implementer acts on it.

### Name the responder skill in the review body

End block 3 with a one-line pointer to the responder skill:

```
Addressing these: `.claude/skills/address-review-findings/SKILL.md`.
```

A session reacting to the review as a PR *event* never invokes a skill nobody named, so
this line is the only thing in the PR that says which process applies.

### Do not fix while reviewing

`/code-review-skill` reports; it does not edit (the repo default above). Leaving the fix to
the implementing agent is what keeps the review a second opinion rather than a self-graded
one.
