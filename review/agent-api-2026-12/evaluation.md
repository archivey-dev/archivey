# What the independent agent trial measured

**Next session.** Preserve the original tasks, add blind composition tasks and
compare candidate APIs on identical inputs. Keep this analysis away from the
agents solving the tasks. Give them a user goal and the assigned resources.
The fixtures and expected outcomes below are for the evaluator.

Source: *Archivey for agent-written code evaluation and priorities*, 12 December
2026, supplied by the maintainer. This is a secondary analysis of its run table.
The original prompts, grading code and submissions were unavailable for audit.
The report locates them in `investigations/agent-api-eval-2026-12-12/` in the
evaluator's project. Obtain those artifacts before claiming an exact rerun.

## Baseline and correction

Eleven fresh Claude agents used the PyPI 0.6.0 release for eight functions.
They listed regular files, extracted and reported refusals, read with a password,
hashed a pipe, searched nested archives, validated an upload, decompressed one
file and used four threads. Each submission faced the same 42 hidden tests.

| Resources | Models | Perfect submissions | Failed assertions by run |
| --- | --- | ---: | --- |
| Published Markdown only, no execution | 3 Sonnet, 1 Haiku | 3/4 | A1 missed nested matches (3) |
| Package and shell only | 3 Sonnet, 1 Haiku | 1/4 | B1 accepted a cut TAR (1), B2 and B4 hashed links (2) |
| Docs and shell | 2 Sonnet, 1 Opus | 1/3 | C1 and C2 hashed links (2) |

The rows give **454/462 assertions passed, five perfect submissions and six
with at least one failure**. The source narrative reverses the last two counts.
All eight failed assertions were silent wrong results. Three were consequences
of one nested-search mistake. Treat submissions and task failures separately.
The 462 results share tasks, fixtures and model families. They cannot estimate
the probability of a correct production application.

Four of seven shell users missed the pipe case. All four docs-only users passed
it. Stopping after an ordinary local test passes is a plausible explanation.
Small groups and different models prevent a causal claim. Repeat with matched
models and record which examples and help text they actually consulted.

## What to keep and what to change cheaply

- Keep the short guides discoverable from `llms.txt`. No agent used the
  guessed standard-library aliases. A separate manual survey of 45 wrong calls
  found bare errors, but adding aliases has little support here. The separate
  pyright exercise caught 11 of 14 mistakes. Neither exercise adds trial runs.
- Put the late ZIP type caveat at the start of help for `pipe=`, `stream_members()`
  and member predicates. Put the missing-marker example beside `verify_all()`.
  Lead the finality docstring with the rule, then link the recipe. Show the
  supported way to inspect diagnostic counts. Test discoverability in a shell.
- Two submissions relied on root exception names facing removal. Exercise
  `archivey.OpenError` and `archivey.DiagnosticRaisedError` with warnings hidden.
  Compare keeping the aliases with a targeted migration error pointing to
  `archivey.exceptions`. Verify the actual candidate exports before promising
  a release date. See [upgrade mechanics](brief.md#6-make-upgrades-diagnose-themselves).
- The separate twelfth agent built one simple one-pass plugin. It is one data
  point. Check the stream position contract before documenting it. Try a worked
  one-pass example, then install a separately packaged plugin in a clean
  environment and exercise discovery, listing, reads and failure reporting.
  A toy format says little about compressed or seekable implementations.

## Second suite

Keep the [original proposed matrix](brief.md#7-run-the-review-as-an-experiment)
for interrupted passes, parser ownership, verification levels and upgrades.
Add these paired tests. Each program first gets an ordinary input, then the
same unchanged program gets the distinguishing case.

| User goal | Hidden comparison | Grade |
| --- | --- | --- |
| Validate an upload and show its contents | Verify first vs list first, missing trailer vs cut payload, unrelated advisory | Same assessment on equivalent evidence, explain uncertainty |
| Hash all copies in archive order | Two names equal, contents different, directory order reversed | Each digest belongs to the right occurrence |
| Show the current files in a download | Piped link, superseded file, unreadable winner, missing index record | Exact final rows, no irreversible provisional output |
| Return the best inventory available after damage | Salvage across a gap, interrupted pass later completed, permanent failure | Useful recovered fields and honest completeness |
| Find a file inside an archive | Plain sibling, second-level match, unreadable child, true absence | No skipped subtree reported as absence |
| Read CSV then reuse the reader | Parser takes ownership, raises midway or retains iterator | Deterministic release and correct next operation |
| Prove checksums were checked | No checksum, shared checksum, prefix only, late failure | No claim stronger than the evidence |
| Upgrade a working application | Old wheel vs candidate, removed import, missing optional package | Actionable first failure and correct output after repair |

## How to use the results

Freeze the wheel, Python version, extras, public docs, prompts, model build,
tool permissions, time budget, fixtures and expected results. Record the first
submission, first exception, edits, result after one repair and final submission.
Separate silent wrong answers, explicit failures, type errors, task completion,
extra passes and peak memory. Compare matched runs on the same model and vary
model family. Include legitimate code a proposed change could break.

Replay saved downstream programs cheaply on candidate releases. Keep known
incorrect solutions as labelled counterexamples. A replay should flag a new
regression or a changed failure mode. Use fresh agents for major API choices
and changes to discoverability. The source reports about 1.4 million tokens
and seven minutes for eleven runs. Treat that as one observation. Avoid a
release threshold based on one stochastic run or an aggregate percentage.
