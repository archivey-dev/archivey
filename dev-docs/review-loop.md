# The review loop

Steps 4–6 of the [pair workflow](pair-workflow.md) — implement, review, address — run
through one label. This page says what is wired up, what stops it, and what stays
manual.

## How it works

**Adding the `review` label to a pull request runs one review round.** The round takes
the label off as it starts, reviews, and posts one closing comment that says what the
review found and what happens next.

```text
implementer opens the pull request ──► adds `review`
                                          │
                        ┌─────────────────┘
                        ▼
             a Claude session that did not write the diff
             reviews it from zero (round N) and writes a verdict
                        │
      ┌─────────────────┼──────────────────────────┐
      ▼                 ▼                          ▼
 nothing to see    a 🔴, or a fix to re-read   a maintainer decision
 again: clean, or  the implementer fixes,      the question goes on the
 approved with     pushes, adds `review`       pull request; nobody adds
 nits to fix       again ─► round N+1          `review` until it is answered
 over to a human
```

| Hop | What does it | Where |
| --- | --- | --- |
| Implementation → review | The implementing agent adds `review` when its pull request is ready ([`address-linear-issue`](../.claude/skills/address-linear-issue/SKILL.md) §3). A person can add it at any time | GitHub label |
| Review → addressing | The review itself, plus the closing comment addressed to whoever holds the branch. A Claude Code session subscribed to the pull request's activity reads both | [`.github/workflows/review-loop.yml`](../.github/workflows/review-loop.yml) |
| Addressing → next review | The implementing agent adds `review` again, after pushing, when the closing comment asked to see the fixes ([`address-review-findings`](../.claude/skills/address-review-findings/SKILL.md) §7) | GitHub label |
| Any step → the maintainer | A plain-language question in the closing comment, with the options in the review | Same workflow |

Only someone with triage access can label a pull request, so the label is also the
permission check. A fork gets no round: its `pull_request` run has no secrets, and the
job is skipped before a runner starts. A pull request carrying `no-review` gets no round
either, whoever asks; the review hub carries it, because its diff is the whole
repository.

**Adding the label.** The `review` label exists in the repository, and has to: `gh pr edit
--add-label` refuses a label name it cannot find. From a shell,
`gh pr edit <number> --add-label review`. Through the GitHub MCP, whose `issue_write`
`update` *replaces* the whole label set, read the pull request's labels first and write
them back with `review` appended; passing `["review"]` alone removes every other label.

**If the label is still on the pull request a few minutes later, no round started.**
GitHub does not run `pull_request` workflows while a pull request has a merge conflict,
and a merge ref that still carries an older copy of this workflow may not listen for the
label. Adding a label that is already there raises no event, so every later request does
nothing too. Resolve the conflict or merge `main`, then remove the label and add it
again.

**A conflict is announced on the pull request.** Nothing fails when a conflict stops CI
and the review loop, so a watching agent would wait indefinitely for a result.
[`conflict-notice.yml`](../.github/workflows/conflict-notice.yml) runs whenever `main`
moves, and hourly. For each conflicted pull request it posts one comment per head commit,
which wakes the watching session, and takes the `review` label off with a comment saying
so, unless the label went on in the last 50 minutes and its round may still be
queued. Merge `main`, push, and add the label again if a round was waiting.
`scripts/review/conflict_notice.py` holds the rules.

**The outcome shows as a label.** A finished round leaves one label saying how it
ended, and takes off any other of the four:

| Verdict | Label |
| --- | --- |
| `clean`, `approved` | `approved` |
| `conditional` | `approved-with-fixes` |
| `findings` | `changes-requested` |
| `decision` | `needs-decision` |

These labels only report, so the pull request list shows where each one stands.
Nothing reads them: the rounds are counted from the closing comments below, because a
status label that steered the rounds is what went wrong with the `loop:round-N` labels
this replaced. A round that did not finish or did not run leaves the label as it was.
A label left on after later pushes is stale; the closing comment names the commit that
was reviewed. That commit is the head when the run starts, not when the label went on: a
round queued behind another can start minutes later, and the prompt pins the reviewer to
the commit the run checked out (#1930). `OUTCOME_LABELS` in the gate holds the mapping.

**Approvals are labels, and a required status reads them.** An approving round also
puts `ok:opus` on, and any other finished round takes it off (`APPROVAL_LABEL` in the
gate). A push during an approving round does not withhold it: the round marker names the
commit the reviewer read, and the commits pushed during the round count as made since
the approval, like fixes pushed after it. A second model's label, `ok:codex`,
`ok:antigravity`, `ok:cursor` or `ok:fable`, follows its latest review:
`pr-dashboard.yml` runs after each review (through `pr-dashboard-signal.yml`) and puts
the label on when that review approves, conditional included, or takes it off when it
does not. A label someone put on or took off after the review stays as they left it
(`label_changes` in the script; `code-review-skill` §6 "The approval label").
`pr-dashboard.yml` keeps an `approvals` commit status on each head: success once the
labels cover the tier (`approvals-merge-queue.yml` passes the same name on the merge
queue's commit), `ok:opus` for light and standard, plus one second model for deep unless
the maintainer put `second-model: waived` on it, the implementer put
`second-model: sweep` on it ("Per pull request or at the sweep" below), or the
dashboard's gate put `second-model: not needed` on it ("The external-review gate"
below). The implementer takes a label off after a significant change, so the approval
has to be given again (`address-review-findings` §7). Unlike the outcome labels, these
are state that the status reads; the gate still reads only the markers.

**The risk tier shows as a label too.** `risk-label.yml` labels every pull request
`risk: light`, `risk: standard` or `risk: deep` when it opens and again on each push,
from `python3 scripts/review/review_prep.py tier` (the review skill's §1 says what each tier
asks of a reviewer). It runs the base branch's copy of the script, so a pull request
cannot lower its own tier by editing the path lists. A `Review-Tier: deep (why)` trailer
in any of the pull request's commits raises it to deep, for a change whose risk the
paths do not show (skill §1). It only reports, like the outcome labels. A deep pull
request's rounds end with a security pass, and so do those of a pull request that
touches a release or review-loop file, or whose format or codec code the template's
`Security:` rules cover (skill §1). The same step adds `merge: maintainer` when the
script's `merge:` line names a decision of the maintainer's, and takes it off when a
push removes the last one. The script cannot see whether the maintainer has already
approved a public name or a config default. Once they have, an agent merges that pull
request with the label still on (`AGENTS.md` §Working with the maintainer). That label
reports too: a fork's pull request gets none, a cancelled run leaves it stale, and a
label can be removed by hand, so the merging agent runs the base branch's script itself
(`address-review-findings` §7). While a pull request has no `risk:` label, its
`approvals` status fails and the dashboard does not queue it, since nothing says whether
it needs a second model.

**Opus reviews standard and deep pull requests, first look and fixes; Sonnet reviews
light ones.** The round installs the project at the pull request's own lockfile (`uv
sync --frozen --group dev --extra all`, what `scripts/setup-dev-env.sh` installs), so
the reviewer can measure with the optional accelerators and codecs a change is about.
The first round that reaches a verdict on a `standard` or `deep` pull request runs
`claude-opus-5-5`: a full first look, and its closing comment's marker carries
`pass=opus`, which is how later rounds know it ran. The rounds after it, which re-read
the fixes, run `claude-opus-5-5` too. Every round of a `light` pull request runs
`claude-sonnet-5-5`. User docs (`docs/`, the README, the CHANGELOG, SECURITY.md) are
never light, so Opus reads them first
([DR-22b](design-rules.md#dr-22b-user-docs-are-written-and-reviewed-by-opus)). An Opus
round that dies before its verdict is not counted, so the next round is Opus again. The
tier comes from the base branch's `review_prep.py`, as for the risk label, before the
gate runs; a failure to compute it makes the round Sonnet's. `OPUS_PASS_TIERS` in the
gate holds the rule.

Why Opus re-reads fixes (davitf, 2026-11-11): a Sonnet fix round approved #1348's fix
for its K1 finding, and that fix recorded a failed solid open as decoded. A later Fable
read of the code found it (#1393). Fix rounds read small diffs, so Opus costs less there
than on a first look.

Why this order (davitf, 2026-10-30): for one day Sonnet reviewed first and Opus read the
pull request once Sonnet approved. On the ten pull requests that ran that way, Sonnet's
first rounds took about two minutes and raised 1 blocking and 7 important findings; the
Opus pass after them raised 4 blocking and about 30 important, nearly all fixed. Sonnet
in front only delayed Opus by a round. (Sonnet then re-read the fixes until 2026-11-11;
it did catch a regression one fix introduced, at about a twentieth of an Opus round's
cost.) Before that, Opus reviewed every round until 2026-10-29, and on the
[review-eval](review-eval/README.md) set Sonnet caught as many of the bugs the loop had
missed, at about an eighth of the cost; the day of live rounds showed that it reads far
less deeply on a first look.

The prompt every round gets is
[`.github/review-loop-prompt.md`](../.github/review-loop-prompt.md), filled in by
`scripts/review/review_loop_prompt.py`; both closes run `scripts/review/review_loop_close.sh`.

Each close also checks the round's posts against the shape `code-review-skill` §3 and
§6 ask for (`scripts/review/review_shape.py`): the `## Round <n> ·` heading and attribution
line, the collapsed `Measured this round` list, a `### K<n> ·` heading on every inline
finding and reply, the footer on every post, no tables outside a code fence, and no
GitHub API error pasted in. The closing comment lists any miss under **Posting
shape**, and the round marker carries their count (`shape=N`) for the weekly tally. A
miss is a reviewer defect to fix in the skill or the prompt; it never changes the
verdict or the next step. When the close cannot read the pull request's comments, it
says so instead and the marker carries `shape=skipped`, which the tally counts apart
from the rounds that passed.

The review step runs with `show_full_output` off, so its log shows only the start and
the totals; full output would print every tool result into a public log, and a result is
where a secret would show up. After the close, `scripts/review/review_loop_trace.py`
reads the action's execution file instead and writes the job summary: the main agent's
turns (the log's `num_turns` also counts subagents' turns), how many turns batched
several calls, each subagent with its model and what it did, the largest results the
main agent read, and any permission denial. It also uploads a `review-trace-*` artifact
for 30 days, one JSON line per turn and per tool call, with the model's own text and
tool inputs capped, known token shapes redacted, and no result text, for finding where a
round spends its turns. A round that the step timeout stopped, or that was cancelled,
leaves no execution file, so it has no summary and no trace.

## Counting rounds

Each finished round posts one closing comment from `github-actions[bot]` whose first line
is a `<!-- archivey-review-round n=N sha=… verdict=… -->` marker. The workflow reads
those first lines to number the next round. The verdict is there for whoever reads the
pull request's history, and nothing acts on it. No other round state exists, so nothing
can fall out of step with what actually ran:

- A review that stops before writing its verdict posts "did not finish" with an
  `<!-- archivey-review-attempt … -->` marker instead. It is not a round, but the commit
  is remembered: an agent's retry at the same commit is refused, because a failure that
  repeats every time (the workflow-file mismatch below) would otherwise loop. A new
  commit or a person's label retries.
- A comment that quotes a marker changes nothing, because only the workflow's own
  comments are read.
- If the workflow fails before deciding, it says so on the pull request, and nothing is
  counted.
- Nothing ever runs without a fresh label, so a failed step cannot make a round
  repeat by itself.
- An agent's label at the commit the last round already read is refused, unless that
  round stopped for a decision: with nothing pushed there is nothing new to read, and
  the answer to a decision is new even when it needed no code. A person's label reviews
  it again as is.

## Who is asking

The round cap and the retry guard apply to agents only. A person is a `User` sender whose
`review` labeled event has no `performed_via_github_app`; an event that cannot be found
counts as an agent. `is_person` in
[`scripts/review/review_loop_gate.py`](../scripts/review/review_loop_gate.py) holds the rule and the
evidence for it.

## Stopping it

- **The verdict decides whether another round is asked for.** The reviewer writes one of
  five verdicts. `clean`, `approved` and `conditional` mean it does not need to see the
  result: `approved` is a plain "✅ Approve", and `conditional` is "✅ Approve,
  conditional on the listed fixes", given when no 🔴 stands and every 🟡 fix is
  behaviour-neutral or a local behaviour fix the reviewer wrote out exactly (🟢 fixes
  never count against it). The findings are still posted in
  full and still fixed, but the closing comment does not ask for another round.
  `findings` (🔄 Request Changes) asks for one, and is the verdict whenever a 🟡's fix
  touches locking, teardown, shared state, a loop's end condition or a repeated pattern
  (`code-review-skill` §4). There is no "💬 Comment" verdict
  ([`code-review-skill`](../.claude/skills/code-review-skill/SKILL.md) §4).
  `decision` stops until the maintainer answers. `VERDICT_STOPS` in
  [`scripts/review/review_loop_gate.py`](../scripts/review/review_loop_gate.py) holds the mapping.
- **The verdict advises; it does not refuse.** After a verdict that needs no other
  round, an agent's label still runs one. A nit or a maintainer question sometimes grows
  into a larger change that warrants a full review, and the implementer is trusted to
  judge that (davitf, 2026-09-23). The implementer **must** add the label again when a
  fix made under a conditional approval turned out not to be the local change the
  reviewer wrote: it grew past one function, or reached locking, close or teardown,
  shared state, an index or a loop's end condition that the reviewer's fix did not name
  (davitf, 2026-11-25). The reviewer's own written change, in the one function it named,
  needs no new round, even in a close. The cap below still bounds it.
- **Five rounds an agent can ask for in each review phase, then a person.** A phase
  starts with the pull request, after a finished proof pass and after each second
  model's review, since each brings findings whose fixes need Opus rounds of their own
  (#2102 spent its five across all three; davitf, 2026-12-17). Past `MAX_ROUNDS` in a
  phase an agent's label is refused, with a comment saying so, and a person's label
  still runs a round. Agents also stop at fifteen rounds in all, whatever the phase,
  so the last `PERSON_SPARE_ROUNDS` (three) are a person's, as the 2026-09-21 ruling
  kept them. Past `MAX_FORCED_ROUNDS` (eighteen, counting every phase) nothing runs, so
  the bound holds even if the person check were ever misread. The cap is the
  backstop against two agents going back and forth, not the mechanism: on the rounds
  recorded in full (#380: nine findings, then three, then two; #389: five, three, two)
  the verdict stopped both at round 3.
- **A decision.** If block 3 of the review holds a packet
  ([pair-workflow §Decision packet](pair-workflow.md#decision-packet-canonical-escalate-form)),
  the verdict is `decision` and the closing comment carries the question. Once it is
  answered, the implementer acts on the answer and adds `review` to carry on. For an
  approval that the review lists as "not opened from here", the answer is an agent's
  reply that it read the approval at its source (`code-review-skill` §3, block 3). The
  workflow cannot tell an answered question from an open one, so waiting for the answer
  is the implementer's job.
- **To stop a pull request from being reviewed**, do not label it, or add `no-review`
  to keep it out for good. Nothing else starts a round.

## Second-model reviews

Deep-tier pull requests also need an approving review from a second model (Codex, Cursor
or Antigravity) before merge (`AGENTS.md`). Codex and Antigravity run by hand, outside
the label loop, and so does Cursor when it has quota. The order below comes from a pass over every
multi-model PR in the week to 2026-11-25 (evidence, with the PR list behind each count:
[`review-eval/multi-model-2026-11-25.md`](review-eval/multi-model-2026-11-25.md)).

1. **Opus first.** Run the label loop until Opus approves.
2. **Then one proof pass.** The PR dashboard adds the `proof` label and runs
   `.github/workflows/proof-pass.yml` once the head has sat still (the `next: proof` row
   below); the implementer may add the label sooner.
   A cold Opus session writes the change's invariants as theorems, from its callers'
   promises, the threat model's defended properties and what the base code kept, and
   runs a script for each claim it cannot prove from the code. What a script shows comes
   back as `P<n>` threads. Fix them as any finding, run the label loop until Opus
   approves the fixes, and go on. One pass per pull request; it is not an approval. On
   2026-12-03 the pass caught 9 of 12 bugs that Codex or Antigravity had found after
   Opus approved, including #1889's metadata-cap read that took a Codex round to find,
   at about $2.20 a pull request ([`review-eval/results.md`](review-eval/results.md)).
   It saves the second models' scarce credit for what it misses.
3. **Then the gate, and one second model, cold.** The dashboard's external-review gate
   decides whether this pull request needs the read ("The external-review gate"
   below). When it does, one of Codex, Antigravity or Cursor (Codex when it
   has quota; the maintainer's rule of 2026-11-28) reads the whole pull request cold, at
   the commit Opus approved. The first cold read is where it pays off: on 6 of 8
   implementation PRs Codex found a real bug that Opus had approved past. Codex declines
   security work, so its prompt leaves security out; a pull request whose risk is mostly
   hostile input goes to Antigravity.
4. **The implementer fixes everything it found**, and fixes the class, not the instance
   ([`address-review-findings`](../.claude/skills/address-review-findings/SKILL.md) §2).
5. **Opus reviews the fixes** in the label loop until it approves again. About 20 of the
   findings after round 1 were bugs that an earlier fix or merge introduced; an Opus fix
   round catches those sooner and cheaper than another external round.
6. **One external recheck**, by the same model, if it had blocking findings. Do not
   alternate models round by round.
7. **At most two external rechecks per model.** After that, a finding that still turns
   up goes to the maintainer as a decision or a follow-up issue, not another round.

The implementer asks for steps 3 and 6 with a label, not a message to the maintainer
("The ready label" below), so the second model's rounds run without waiting on anyone.

### Per pull request or at the sweep

A second model's cold read on every deep pull request costs more quota than there is,
and since the proof pass (step 2) it finds less: Opus and the proof caught 9 of the 12
bugs the second models had found. What is left matters most where a bug is hard to undo.
So from 2026-12-04 (maintainer's ruling) a deep pull request gets its own cold read only
when it changes:

- **the public API or a protocol** a plugin implements: `dev-docs/api-surface.txt`, an
  `archivey-speedups` `.pyi`, a codec or plugin interface, manifest loading;
- **a shared layer that every format or every caller goes through**, used by default:
  the base reader, the format adapter, extraction, stream close, the default ZIP or TAR
  path (`DEEP_CORE` and `DEEP_SECURITY` in `review_prep.py`), or a refactor of one.

Everything else deep waits for a sweep. Once its proof pass is done, its implementer
puts `second-model: sweep` on it, and the `approvals` status then passes on `ok:opus`.
The status does not check for the proof pass; the implementer does, before the label
goes on. The two cases:

- **a feature still being built** that callers opt into, such as salvage mode or a new
  format plugin, whose pull requests touch no shared layer above. When the feature is
  complete, one second-model sweep reads all of it, as the 12-03 ZIP and extraction
  sweeps did (hub pull requests that never merge, one inline comment per finding).
- **the fix for a finding from a second-model sweep**, red first, with no public API
  change. That sweep's model rechecks the fixes together, in one batch, by pull request
  number after they merge or with `batch_cold_review.py` before.

Say which, and which sweep owes the read, in the pull request body's Risk line. When
unsure, it gets its own read. The maintainer can still waive one (`second-model:
waived`).

**The label is the list of reads still owed**, on open and merged pull requests alike:

    gh api -X GET search/issues -f q='repo:archivey-dev/archivey is:pr label:"second-model: sweep"'

The sweep's hub pull request lists every pull request it covers. When the sweep has
read one (its findings posted on the hub, or its batch recheck posted on the pull
request), whoever runs the sweep takes the label off that pull request, merged or not,
and puts `second-model: swept` on it. So a query for the label shows only the reads
still owed, and nothing drops out of sight because it merged. `second-model: swept`
passes the `approvals` status the same way, so a pull request still open keeps its
exemption, and `--auto` skips it. The thread that owns the
feature starts its sweep when the feature's last pull request merges; the thread that
fixed a sweep's findings asks for the batch recheck when its last fix merges.

### The external-review gate

The maintainer kept Codex and Antigravity on 2026-12-16, because their first cold read
still finds real bugs, but asked for a step that judges, per pull request, whether that
read is worth its credit. A study of every pull request from #1650 to #2139 with an
external review (123 code pull requests, 634 findings; evidence and method in
[`review-eval/external-gate-2026-12-16.md`](review-eval/external-gate-2026-12-16.md))
found that the deep tier does not predict a payoff (57% of deep pull requests had a
real bug on the first read, 69% of the rest), but these do:

- **size:** 300 or more changed non-test lines under `src/` or `packages/`, counted
  across the series (below): 82% had a bug, against 33% under it;
- **Opus's own rounds:** 3 or more distinct 🔴/🟡 findings: 92%, against 35%;
- **the proof pass:** any pass that asked for changes: 73%, against 30% for a clean one;
- **concurrency:** a title about close, locks, threads, races, cancellation or
  finalizers, the reader-state and hand-off modules, or added lines that use
  `threading`, a lock, an event or `weakref.finalize`;
- **a risky area:** a file under `DEEP_SECURITY`, extraction or remote sources. The
  study grouped pull requests under a wider list (also streams and codecs, backends,
  Rust kernels, the plugin and format surface, salvage, the CLI); the 6 small pull
  requests outside that list had no bug. The gate uses the narrower list, so it skips
  more: the two bugs it loses (#2016, bzip2 stream code; #2081, the makeself port and
  stream crypto) are both outside it and inside the wider one. Widening the list to
  the study's would keep them and skip fewer pull requests; that is the maintainer's
  call (`external_gate.py` is in `MAINTAINER_FILES`).

A `Review-Tier: deep` trailer raises the tier, but it is not a signal here: a small
trailer pull request outside the risky areas can still skip the read. Of the 14 the
back-test skips, 5 carry the trailer (#2031, #2033, #2034, #2035, #2043), none of them
with a first-read bug.

`scripts/review/external_gate.py` checks these on a deep pull request that would get
its own read, at the point where the dashboard would queue the first read (after Opus
approves and the proof pass is done). Any one signal means the read is needed, and the
dashboard queues it as before. With none, the dashboard puts `second-model: not
needed` on it, which passes the `approvals` status with `ok:opus`, except on one pull
request in five (by number), which gets the read anyway as an audit of the gate. Either
way the dashboard posts a comment that names the signals and the head it judged, once
per head. Back-tested on the 123 pull requests, the gate skips 14 and keeps 200 of the
202 real bugs; the two it loses were 🟡. The thread that owns the gate re-checks it
against the audited pull requests once a month.

`second-model: not needed` is the dashboard's to put on. A person who wants the read
takes it off, and the dashboard does not put it back on that pull request. It comes
off with `ok:opus` when a significant change takes that off, and the gate judges the
new head.

**Nobody shapes a pull request to dodge the gate** (maintainer, 2026-12-16). Do not
split a change, trim it, move code into tests, or re-title it so that it lands under a
signal; do not soften a proof-pass or review prompt, merge findings into fewer ids, or
lower a severity so that Opus's count stays under three. Split a pull request because
its parts are separate changes, or to keep a risky area apart from a simple one; that
is fine, and the risky part keeps its read. The gate is built so that dodging does not
pay: it adds the size of the whole series (the open stack above and below, pull
requests merged from the same branch in the 14 days before, and pull requests the body
links that opened within 3 days); its Opus and proof signals come from the reviewers'
own comments, counted over every round, so a later clean round does not clear an
earlier finding; and the audit reads one skipped pull request in five. A reviewer that
sees a pull request shaped to dodge the gate raises it as a 🟡.

### The ready label

`cold-review: codex` and `cold-review: antigravity` say "this head is ready for that
model's round". The PR dashboard puts one on by itself; the implementer can choose
another (`address-review-findings` §7):

- **for the first read (step 3)**, once Opus has approved and the proof pass's findings
  are fixed and approved, on a deep pull request that gets its own read (not
  `second-model: sweep`). The PR dashboard puts `cold-review: codex` on by itself
  (`first_read_label_additions`) once the head is ready and no ready label is on. When
  the risk is mostly hostile input, the implementer puts `cold-review: antigravity` on
  first, or swaps the label. A ready label a person took off stops the dashboard from
  adding one again: then the implementer puts it on.
  On a pull request left to the sweep, put `second-model: sweep` on as soon as the proof
  pass finishes; a `cold-review: codex` the dashboard already put on then comes off;
- **for a recheck (step 6)**, once that model's findings are fixed and Opus has approved
  the fixes: the same model's label again, never before that approval. The PR
  dashboard puts it on by itself (`recheck_label_additions`): on a deep pull request
  with `ok:opus`, no queued round and no sweep, waiver or second model's `ok:`, when
  the model that reviewed last asked for changes, has rounds left, and the loop's last
  round approved after that review (after a conditional approval, once the head has
  moved past the commit Opus read, so the model reads the conditional's fixes, or when
  the condition was only a PR-description edit: the description edited after the round
  and no review thread open). A recheck label a person takes off after that approval
  stays off; one the dashboard took off itself after a later commit goes back on. The
  dashboard also takes a recheck label off unless the loop's last round approved
  (conditional included) after the model's review and before the label went on.

`batch_cold_review.py` (below) reviews only pull requests that carry the model's label,
and takes the label off when it posts the review. The PR dashboard takes it off too
when it goes stale: after a push (a commit made after the label went on), after that
model's review, and once the model has posted three rounds, the first read and two
rechecks (step 7). A pull request whose second model has spent its three rounds without
approving shows `rounds` in the dashboard's Maintainer column: the maintainer decides.
A fourth round runs by number (`$cold-review 1917`, or `batch_cold_review.py codex
1917`), not through the label, which the dashboard and the script both refuse after
three rounds.

The dashboard also takes a first-read label off a head that is not ready for one, with
the checks `batch_cold_review.py` applies before it picks a pull request, and stricter
on the proof pass: the label stays only on a deep pull request with `ok:opus`, no sweep,
waiver or second model's `ok:` label, and a settled proof pass (Opus approved after it,
or it read the head and none of its threads is open). #1986 got `cold-review: codex`
before its proof pass; that label now comes off on the next run.

### The next-step label

Each open pull request carries one `next:` label that says what it waits for. The PR
dashboard works it out on every run, from the rules on this page, and keeps exactly
one on; nobody puts one on by hand. Drafts, sweep hubs and design drafts (titles with
"never merge" or "do not merge", or the `no-review` label) carry none.

| Label | Waits for |
| --- | --- |
| `next: maintainer` | a decision, a review requested from the maintainer, a second model's spent rounds, the loop's agent rounds of the current review phase (or 15 in all) spent with an Opus round owed (before its approval, or for the fixes of a proof pass or of a second model's findings), or a `merge: maintainer` pull request that is ready |
| `next: fixes` | the implementer: a conflict with `main`, a review's findings with nothing pushed since it, or, on an approved head, threads left open or a title off the format (`CONTRIBUTING.md` §Pull request titles) |
| `next: opus` | an Opus round: `review` is on, a round or a `working: opus` review is running, or the implementer adds `review` (no round yet, fixes pushed since the last one, or `ok:opus` taken off). When fixes came after the last round, the last commit is 30 minutes old (by commit date: a session still testing keeps its `working: fixes` marker on), nobody is on it and agent rounds are left, the dashboard adds `review` itself and runs the loop, once per head, unless a person took `review` off since that round |
| `next: proof` | the proof pass of a deep pull request that gets its own cold read: `proof` is on, or the dashboard adds it and runs the pass once the last commit is 30 minutes old and nobody is on it, once per head, unless a person took `proof` off (the implementer may add it sooner) |
| `next: cold-review` | the first cold read: the dashboard puts `cold-review: codex` on in the same run, unless a person took a ready label off (then the implementer puts one on) |
| `next: codex`, `next: antigravity` | that model's read: it is running (`working:` marker), or its ready label is on (for a recheck, the dashboard puts it on once Opus has approved the fixes and a conditional's fixes are pushed, or the description edited with no thread open; until then, `next: fixes`) |
| `next: ci` | CI, pending or red, on an approved head; when the dashboard's CI cell says "no macOS run", the head ran only as a stacked pull request: if no run with the macOS jobs starts, push (merge `main` in) |
| `next: merge` | the merge queue: the dashboard enables squash auto-merge with the merge-queue App's token (once per head; not on a stacked pull request, and not again after a person turned it off or a queue run failed), or an agent does |
| `next: hold` | the maintainer taking `hold` off: approved and green, held back on purpose (for the next minor, say). Nothing queues it and the `approvals` status fails while it is on. Put on a queued pull request, the dashboard's run on that label event takes it out of the queue (`release_held`, with the merge-queue App's token; without it, dequeue by hand), and the queue's own `approvals` job fails a held pull request whenever it builds a group. Those two `approvals` failures stop a merge only while `approvals` is a required check in the `main` ruleset (not yet, 2026-12-17); until then the dashboard alone enforces the hold, so never enable auto-merge on a held pull request by hand. Once the label comes off, the dashboard queues the head again |

The checks run in that order, first match wins: the maintainer, a conflict, a queued
or running round or pass, a `working:` marker that is not stale (its role's step), the
Opus loop, then for a deep pull request without `second-model:
sweep`, `swept` or `waived` the proof pass, its fixes and the second model, then open
threads, CI and the merge. "Nothing pushed since" compares the head with the commit the
review or pass read, so a push of half the fixes already shows `next: opus`.
`next_step` in `scripts/review/pr_dashboard.py` holds the rules.

### Who is on it now

A session marks the pull request it is working on with a `working: <role>` label, put
on and taken off by `scripts/review/pr_activity.py start|finish <PR> <role>`. The roles
are `fixes` for the implementer (`address-review-findings` §1 and §7), and `opus`,
`proof`, `codex`, `antigravity` and `fable` for a reviewer working outside the
workflows (`code-review-skill` §6). `batch_cold_review.py` puts its model's marker on
in `--next` and takes it off in `--post`, and around each review in a batch. The review
loop's and the proof pass's own runs need no marker: the dashboard reads the queued and
running runs of those two workflows.

The dashboard's Now column shows each one with how long ago it started. A marker older
than its role's limit (2 hours for `opus` and `proof`, 3 for a second model, 8 for
`fixes`) gets ⚠ and a line under "Stale markers": the session most likely ended without
taking it off, so check on it or take the label off. A `working: fixes` marker that is
not stale keeps the `next:` label at `next: fixes`, even after a push of half the
fixes. The script never stops a session: with no `gh`, or when GitHub refuses, it says
so and exits 0.

### Running them in a batch

**From the PR dashboard.** Its "Cold review queue" section lists, per model, the pull
requests that carry its ready label, and under it the prompt to paste
([`scripts/review/cold_review_paste_prompt.md`](../scripts/review/cold_review_paste_prompt.md)).
Paste it into a new Codex or Antigravity conversation: the agent runs
`batch_cold_review.py --next`, which checks out the next pull request in a new worktree
and prints the review instructions, reviews it, and runs `--post`, which posts the
review in the shape the dashboard reads. One pull request per conversation, so each
starts clean; paste it again in a new conversation for the next. Where the agent has no
`gh`, `--next` reads GitHub without signing in (60 requests an hour, about 16 per
review) and `--post` prints the review instead. It counts only when posted from the
maintainer's account, as every second-model review does, so the agent posts it only if
its GitHub tool posts as that account, and otherwise hands it to the maintainer. One
conversation per model at a time on one checkout: `--next` refuses while a job is open.

**As a skill.** [`.agents/skills/cold-review/`](../.agents/skills/cold-review/SKILL.md)
holds the same steps for Codex and Antigravity, which both load skills from
`.agents/skills/`: in Codex type `$cold-review`, in Antigravity ask for "the cold
review". Say `list` to see the queue and choose, give pull request numbers, say `all`
for the whole queue, or nothing for the next one. `$cold-review all`, run on a schedule
where the app can schedule a prompt, works through the labelled pull requests with
nobody choosing them.

**Rechecks come back to the same conversation where the app allows it.** After posting,
the conversation runs `batch_cold_review.py codex --status <PR>` (`ready`, `wait` or
`stop`) and, unless it says `stop`, schedules an hourly follow-up in itself: a task
inside the chat in the Codex app or on ChatGPT web, the `schedule` tool (`/schedule`)
in Antigravity. Some Codex sessions cannot attach a task to the current chat
(openai/codex issue 28650); Codex then makes a standalone scheduled task with the same
prompt, which starts a new chat each hour. That works because the script hands any
conversation the model's earlier findings and the commit it last read. Each follow-up
runs `--status` again and rechecks when the ready label is back, through
`--next --only-ready`, which checks again before it checks anything out. Both apply the
dashboard's rule, with the same clock (the loop's closing comment) and waiting while
either time is missing: for a recheck, the latest Opus round approved after the model's
review, and the label went on after that approval. It stops watching on `stop` (merged,
closed, approved, sweep or waiver label, no longer deep, or three rounds spent) or after
three days of `wait`. The Codex CLI and IDE extension cannot schedule anything; there
the recheck runs by number later. Codex's GitHub event triggers are not used: they start
a new conversation per event, and run only on ChatGPT web and mobile.

**From a terminal** where the Codex CLI or the Antigravity CLI is signed in, the same
script runs many pull requests in one command, one after another:

    python3 scripts/review/batch_cold_review.py codex --auto --dry-run   # what it would pick
    python3 scripts/review/batch_cold_review.py codex --auto
    python3 scripts/review/batch_cold_review.py antigravity 1906 1917

A recheck (step 6) is not cold: the script gives the model its own earlier findings,
asks it to mark each fixed, open or moot, and to review the changes since the commit it
last read (the whole diff again after a rebase). The review lists the earlier findings
and its scope starts at that commit.

Each pull request gets its own git worktree at its head and a new non-interactive agent
process (`codex exec --ephemeral`, `agy -p`), so no review sees another's context. The
agent reads
[`scripts/review/cold_review_prompt.md`](../scripts/review/cold_review_prompt.md) and
writes its findings to a file; the script posts the review, with one inline comment per
finding, in the shape the PR dashboard reads, so the `ok:` label follows. A run that
fails, usually a spent quota, stops the batch; the reviews already posted stay, and the
same command run later skips them, since each review names the model and commit it read.
`--auto` picks the pull requests that carry the model's ready label, oldest first. It
still checks what the label promises, and skips a pull request without an Opus approval
newer than the model's last review, a proof pass, or `ok:opus`, with a second model's
`ok:` label or `second-model: sweep`, with a `review` or `needs-decision` label, or with
three rounds by this model.

The agent runs the pull request's tests on the maintainer's machine, with their
signed-in `gh` and keys in reach, and Antigravity runs without permission prompts. So
the script runs only pull requests whose head is in this repository, which only people
with write access can push to, never one from a fork.

Do not ask for an external review of code whose design still waits on a maintainer
decision: reviews of code that was later cut or redesigned were the largest waste that
week.

## Bots must be named

`anthropics/claude-code-action` refuses a bot-initiated run unless the bot is in
`allowed_bots`; the workflow names `claude` and `cursor`, with and without `[bot]`, and
says why next to the list. `.github/workflows/claude.yml`, the general `@claude`
assistant, answers only people.

## What stays manual

- **Merging.** Nothing here merges, approves, or pushes to `main`. An agent merges a PR
  by hand once its reviews approve and CI is green, unless it is one of the few the
  maintainer merges, or makes a change users would notice that the maintainer has not
  approved yet (`AGENTS.md` §Working with the maintainer). Every review thread must
  be resolved first ([`address-review-findings`](../.claude/skills/address-review-findings/SKILL.md) §7).
- **The review's own judgement.** `code-review-skill` runs with `Read`, `Grep`, `Glob`,
  `Bash` and `WebFetch`. It reports; it does not edit.
- **Reaching the maintainer.** The workflow puts the question on the pull request.
  Carrying it into the project chat, in plain language and one at a time, is a separate
  hop and not GitHub's to make.
- **Measuring the reviewer.** After changing the review skill, the prompt
  (`.github/review-loop-prompt.md`) or the model, rerun the bugs the loop missed ([`review-eval/`](review-eval/README.md))
  and add the score to its results.
- **Counting what it found.** `review-tally.yml` runs `scripts/review/review_tally.py` each
  Monday over the week's merged pull requests: rounds per pull request, findings by
  severity and by who raised them (the Opus pass or a later round), each finding's
  disposition, findings an earlier fix caused, and rounds whose posts missed the posting
  shape. The report is the run's job summary.
  Run the script by hand for any window (`--since`, `--pr`).

## Setup

The workflow reads the `CLAUDE_CODE_OAUTH_TOKEN` repository secret (`claude setup-token`,
then Settings → Secrets and variables → Actions). The `review` and `no-review` labels and
the four outcome labels must exist: `gh pr edit` cannot create a missing one. So must
the three `risk:` labels.

## Known rough edges

- **It cannot review a change to its own workflow file.** `anthropics/claude-code-action`
  refuses to run when the calling workflow differs from the copy on the default branch,
  and a `pull_request` run uses the pull request's copy. Such a round ends "did not
  finish", uncounted, and an agent's retry at the same commit is refused. Running on
  `pull_request_target` instead would use `main`'s copy; it is untried with the action,
  GitHub blocks that trigger on public repositories since 2026-12-02 unless an Actions
  event policy allows it, and it would hand secrets to a run that checks out the pull
  request's code, so it is not done here. A change to `review-loop.yml` needs a review
  from a Claude Code session that did not write it, run by hand, so keep the workflow
  edit small and separable. Observed on #379 (2026-09-20).
- **The review reads its own previous rounds from the pull request**, not from a
  handoff. Stable finding IDs make that work
  ([`code-review-skill` §6](../.claude/skills/code-review-skill/SKILL.md)),
  so renumbering between rounds breaks the status bullets the next round opens with.
  Each round is a fresh session with no memory of the last one, which is deliberate: a
  reviewer that remembers proposing a fix is a poor judge of that fix. Keeping one warm
  session across rounds was considered and rejected (davitf, 2026-09-19).
- **The pull request under review supplies its own gate and prompt.** The tier is read
  from the base branch, but `review_loop_gate.py` (which tiers get the Opus round),
  `review_loop_close.sh`, the prompt template and its renderer, and the review skill all
  come from the pull request's checkout. So a pull request can edit the rules its own
  review runs under, and `claude-code-action` does not refuse it as it does an edited
  workflow file. Instead, those files get the security pass with the pull request's
  author as the attacker (`review_prep.py` `PROCESS_FILES`), and the gate's own
  (`review_loop_gate.py`, `review_loop_close.sh`, `review_prep.py`, `review-loop.yml`,
  `risk-label.yml`) are reviewed under the pull request's own copy. The tier and the
  merge line come from the base branch's script (the merging agent runs that copy,
  `address-review-findings` §7), so the pull request cannot lower its own tier or
  change who merges it. Since 2026-11-22 these files are standard, not deep, and since
  2026-12-16 an agent merges them, the gate's own files and the prose that states the
  merge rule included, after the Opus pass and its security pass (davitf: "let's
  change it so you can merge everything unless it's something I actually care
  about"). A change to a workflow's permissions, secrets or triggers still goes to the
  maintainer.
- **The workflow asks no second model.** One of Codex and Antigravity is asked by hand,
  after the Opus loop and the proof pass, with `batch_cold_review.py` ("Second-model
  reviews" above). Until 2026-11-25 the workflow posted an `@cursoragent` request at
  every Opus round of a deep pull request. That reviewed heads still in the Opus loop,
  and once Cursor ran out of spend each request only drew an out-of-spend reply. The
  `CURSOR_TRIGGER_TOKEN` secret is no longer used.

## What this replaced

Until 2026-09-23 a scheduled scan started rounds and kept their state in `loop:*` labels.
The old workflow, its gate and the Linear hop are in the repository history.
