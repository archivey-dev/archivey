# Which Archivey mistakes should fail on the first run?

**API review for circulation · 12 December 2026 · OpenAI Codex · baseline 5b2638df**

**Start with the [revised priorities and session guide](SUMMARY.md).** The
[independent trial](evaluation.md) changes the order of work. Sections 1–7
retain the reasoning and alternatives for review.

This brief departs from the [review layout](../README.md) so each proposal
can circulate with its evidence. Section 7 contains the experiment brief.
The rest records the maintainer's initial preferences and
proposes choices for review. The current
[reading contract](../../openspec/specs/archive-reading/spec.md)
still applies. Proposed spellings below are illustrative. This review covers correctness,
resource ownership, cost and upgrades. It excludes security.

A script that tests on a two-file ZIP should expose a programming mistake that would
otherwise appear only on a customer's backup. A genuine data problem may only become
known when reading that backup. The API should distinguish those two situations.

See [Where should a guarantee live?](contracts.md) for the documentation review and migration proposal.

## Initial directions and open decisions

| Question | Initial direction | What still needs a decision |
| --- | --- | --- |
| Who ends an exclusive pass? | Require a context manager. | How should a forward reader expose metadata-only iteration? |
| Can a verification level be a condition? | Reject implicit truth tests. | Keep the property name or rename it? |
| Can a caller ignore a failed verification? | Prefer a raising call and a separate report call. | How do existing report consumers migrate? |
| When can an indexer commit a row? | Make provisional data explicit. | Which fields must be settled before yielding, and what should that cost? |
| Which copy does a name identify? | Avoid a new exception triggered only by duplicates. | Keep string shorthand or require explicit current-name lookup? |
| Who closes a stream returned by `reader.open()`? | The caller owns it today. | Require entry before use or preserve direct file-like use? |

Start with [archive integrity](integrity.md), [provisional data](streaming.md)
and [nested search](nested.md). Test the proposals below on paired applications
before changing defaults. Keep changes to existing contracts separate.

## 1. Give an exclusive pass a visible lifetime

On CPython 3.11, saving the iterator changed what the same loop could do next.
With a seekable ZIP containing two files, I reproduced this with the current API.

```python
pending = reader.stream_members()
for member, stream in pending:
    break
reader.read("x")  # ArchiveyUsageError while pending is alive
```

An inline loop without a retained reference released the reader in the same trial.
Conversely, `member, stream = next(reader.stream_members())` can discard the pass
so quickly that the caller receives a closed stream. A traceback can extend the
lifetime. Python's iterator protocol has no notification for a caller's `break`.

**Proposed rule.** An exclusive pass returns a context manager. Only the value
returned by entering it is iterable. Advancing closes the previous borrowed stream.
Exiting closes the current stream and releases the reader, including on return,
break and exceptions. It neither verifies unread bytes nor restores a consumed pass.

```python
with reader.stream_members() as entries:
    for member, stream in entries:
        if member.is_file and stream is not None:
            preview = stream.read(128)
            break
# A random-access reader can now serve another request.
```

Give type checkers a context-manager-only return type. Reject direct iteration and
`next()` with a targeted message for untyped callers. Check both behaviours in tests.
Do not silently terminate a pass when another operation tries to use the reader.

Keep `for member in reader` on random-access readers. Their iterator holds no
exclusive pass between yields. On a forward reader, offer a scoped metadata pass
or use the same scoped stream pass with data ignored. The latter needs fewer names.
Check `iter(reader)`, `next()`, generator expressions, `islice` and retained
exceptions as well as ordinary loops. The [current MemberPass](../../src/archivey/reader.py)
and its explicit plain-loop guarantee need a migration.

### Should reader.open() also require with?

**My recommendation is to keep direct use for owned file objects for now.**
The distinction is who must stay alive. A pass owns the borrowed stream it yields.
An independent `reader.open(member)` returns the resource itself. A helper can
transfer that resource to another caller or register it with an `ExitStack`.
The reader must remain open in either case. Today a second live member stream
is refused by default, so forgetting to close the first can still break later code.

Use a simple `with reader.open(member) as source` for one stream. When the
caller manages several resources, an `ExitStack` can own their cleanup.

```python
from contextlib import ExitStack

import archivey

with ExitStack() as stack:
    reader = stack.enter_context(archivey.open_archive(path))
    source = stack.enter_context(reader.open(member_name))
    consume(source)
```

A context-only `open()` would still work with this example. It would break direct
handoffs such as returning a binary stream to a library that assumes responsibility
for closing it. Test that integration and a loop that leaks the previous stream.
If leaks are common, consider a scoped default plus a clearly named ownership
transfer operation. Evaluate `open_archive()` and `open_stream()` by the same rule.
Never suggest enabling concurrency as a remedy for an accidental leak.

## 2. Name the operation that still owns the reader

Tracking already exists. [Core](../../src/archivey/core.py) calls
[`capture_open_site()`](../../src/archivey/internal/open_site.py) at archive open.
[ReaderState](../../src/archivey/internal/reader_state.py) uses that filename and
line when it refuses a second stream. That points to the archive configuration.
It cannot identify the member stream or pass that currently occupies the reader.
A busy pass produced this message in the trial.

```text
Cannot call 'open': another reader operation ('stream_members') is already active.
```

Proposed message when the owner is known to be a suspended pass:

```text
Cannot open a member while the stream_members() pass entered at scan.py:42 is active.
Move the open call after the pass's with block.
For the current member, read the stream yielded by the loop.
```

Record the site at pass entry, or first advance for a legacy iterator. For an
independent stream, record the successful public open. Clear it on release and
on failed acquisition. Distinguish a suspended pass from an executing callback
or another thread. Omit the location if no reliable owner can be identified.
Keep only the filename and line. Never retain a frame or format a whole stack
on the success path.

Measure these costs separately. A direct call to the helper took about 0.9 µs
on this CPython 3.11 host (best of five batches of 100,000 calls). Real wrapper
depth adds work. Capture once per pass, never per yielded member. Benchmark
many small independent opens with and without tracking before choosing a default
for those. Include a wrapper helper and nested contexts in message tests.

## 3. Separate listing completeness, current entries and verified bytes

A ZIP with two files called `x` contains `one` and then `two`. Reading it as a
pipe produced the following observations on the first object.

| Point in the first pass | is_current | member_state_final |
| --- | --- | --- |
| First yield | True | False |
| Exit the pass after that yield | True | False |
| Finish the listing with members_report() | False | True |
| In a separate run, close the reader instead of finishing the listing | True | True |

The last row matters most. [The flag](../../src/archivey/types.py) describes whether
the object can still change. Closing the reader freezes what it knows. It cannot
establish that no later copy exists. A caller needs independent evidence that the
listing completed before treating a name as the winner.

This affects more than pipes and TAR. A `streaming=True` pass can yield before
listing completion in every format. A directory walk can do so too. Even after a
listing, a link target stored as data may remain unread, a Windows reparse entry
may change type, and an unknown size may require a complete read. A checksum can
cover a whole group. No single flag answers all of these questions.

### Listing damage and finality

**Target for 0.7.0.** In Q1 of [PR #2054](https://github.com/archivey-dev/archivey/pull/2054),
davi chose to keep members provisional on listing damage. That PR revises
[DR-8](../../dev-docs/design-rules.md) and the archive data model. At this
review's baseline the flag meant that fields would no longer change. The
new rule requires the reader to finish the work that settles those fields.

For members issued by a reader, require a complete listing before reporting
final state. If [MemberListReport.error](../../src/archivey/diagnostics.py)
is set, keep every member of that listing provisional permanently. A missing
record could have superseded the first `x`, even if the reader recovered
entries beyond the gap. Use the same rule even when a backend has a complete
index but reports an incomplete listing. Avoid publishing True and retracting it.

Test a truncated TAR, recovery across a gap and a cut ZIP pipe. Check the same
objects again after close. As controls, finish an interrupted pass successfully
via `members_report()`, and fail a checksum after a successful listing.
A successful listing lets settled members become final. Unresolved fields
still block finality. A content failure alone cannot undo settled metadata.

### Getting the best available metadata

**Listing recipe.** Document this for a caller who wants everything
the listing can establish and is willing to use partial results.

```python
import archivey

with archivey.open_archive(path) as reader:
    report = reader.members_report()
    if not report.ok:
        print("Incomplete listing:", report.error)
    for member in report.members:
        print(member.name, member.size, member.member_state_final)
```

Keep the report alongside the results. `report.ok` tells you whether the walk
completed without a listing error. A [missing TAR end marker](integrity.md) can
still leave uncertainty about the original contents. Under the proposed fix,
`member_state_final` tells you whether the individual member's metadata is
settled. A value of `False` can be permanent.
Do not poll the flag. On a forward-only reader, this call consumes the
remaining pass. If you need file bytes too, plan to read them during the pass.

**Regression test for #2054.** Reconcile what the recovered entries establish
even on damage. The baseline fails the finality assertion below. Test a TAR
with two copies of `x` followed by a file cut off mid-data. The second copy
supersedes the first, so the first should have `is_current=False`. Neither
copy is final. A missing third copy could still supersede the second.
Assert both the useful result and the remaining uncertainty after close.

**Separate proposal for metadata that requires file reads.** Consider
`reader.resolve_metadata()` as an alternative to starting with
`members_report()`. On a pipe, call it before consuming the pass. It would
resolve outstanding fields as it goes, including sizes that require a full
read and link targets stored as data. This can cost as much as decompressing
the entire archive. Respect configured limits, preserve results on recoverable
damage and report which fields remain unresolved and why. No amount of
reading recovered files can prove that a missing entry never existed.

Explore sharing reads with verification while keeping checksum results
separate from metadata completeness. Try the operation first. An alternative
is a per-member `pending_metadata` set of reasons for unresolved fields.
Before exposing those reasons, check whether callers need to distinguish a
listing they can finish, a permanent gap, an unread field and a failed read
beyond what the report can explain.

### Two independent choices for streaming

**Which entries?** Keep all occurrences by default. An inventory or recovery tool
would silently lose data if the library dropped earlier copies. Offer an explicit
current-only selection for a file browser. Decide winners over the complete listing
before filtering. A selector must never promote an earlier copy merely because the
current one failed its predicate. ZIP directory order can differ from data order.

**When are fields trustworthy?** Prototype the following split. Names are open.

| Operation | Promise | Cost |
| --- | --- | --- |
| `stream_members()` on a random-access reader | Settle name identity and current status before yielding. Expose unknown size and unresolved type explicitly. | Indexed ZIP can use its directory. Compressed TAR can require another decode. |
| `stream_once()` on a forward or random-access reader | Yield bytes immediately with a distinct provisional entry type. Omit the current flag until it is known. | One forward pass. The consumer must delay decisions that depend on later entries. |
| `manifest()` for inventory | Return a completed snapshot or raise. A report variant could preserve partial results. | Retain metadata and optional digests until completion. No need to retain every payload. |

Do not silently spool a pipe, repeat a costly solid decode or change the result
type according to the archive detected at runtime. A forward-only reader could
expose only the one-pass operation. For a random-access compressed TAR, measure
the extra listing cost before adopting the proposed default. If that cost is
unacceptable, keep one-pass streaming explicit in examples and give the
settled operation a distinct name. A promise to settle *every* field before
yielding would sometimes require reading the very bytes being requested.

### What a finalized inventory would do

Suppose an indexer wants the current version of each path and its SHA-256.
While reading, it records each digest and byte count against `member_id`
within that reader. See the [pipe prototype](pipe-api.md) for the join.
The indexer delays publication. At the end it checks the listing outcome,
reconciles the final names, types and winning occurrences,
and attaches the outcomes of any checks covering multiple entries. Only then
does it publish the requested rows. An unreadable winning entry stays a failure.
It must never fall back to the older readable copy without an explicit request.

This is one pass over the data with delayed output. A caller can store provisional
rows in a transaction for a large collection. A piped ZIP may reveal that apparent
file data was a link target. The final inventory must classify that observation
accordingly. If the caller instead needs the winning file's **bytes** immediately,
no algorithm can know that a later copy will not arrive. The choices are to stage
bytes, revisit the source, or let the consumer handle provisional output.

Prototype this as a recipe first. Test an interrupted walk, an unread member,
a piped link, duplicates and a failed group checksum. Keep completeness of the
listing separate from success of every requested digest.

## 4. Make the caller choose an occurrence or a name

For the same two-entry ZIP, these calls silently produced different results.

```python
[reader.read(m.name) for m in reader]  # [b"two", b"two"]
[reader.read(m) for m in reader]       # [b"one", b"two"]
```

**Avoid raising only when a duplicate is present.** The first
program would pass all development tests on ordinary archives and fail in production.

Instead, test making `read(member)` and `open(member)` take an entry object only.
Give name lookup a separate, explicit spelling such as `read_current(name)`
and `open_current(name)`, or reuse `get(name)` as the single lookup step and
handle its missing result. The same rule would apply to every archive. A type
checker could catch `read(m.name)` and an untyped caller would receive a migration
hint even on a one-file ZIP.

```text
read() needs an ArchiveMember. In a loop, pass member instead of member.name.
To read the current copy by name, use read_current(name).
```

Compare this against keeping the existing shorthand. A separate method still
allows deliberate current-name lookup in a loop. Measure whether clearer intent
prevents mistakes often enough to justify disrupting the common single-file call.
Cover selectors too. Requesting every match and looking up one current copy are
different jobs. Review missing names and incomplete listings explicitly.

## 5. Make verification hard to misread

First decide [what a successful check establishes](integrity.md). A missing TAR
end marker can leave both `ok` and `raise_for_failure()` looking successful. A
raising entry point alone would leave that case unchanged.

**Reject implicit truth tests on verification levels.** In a fresh unencrypted
ZIP, before any read, `member.verified` was `UNLOCKED` and
`bool(member.verified)` was true. The same applies to an unread member stream.
Follow the [existing report types](../../src/archivey/diagnostics.py) and raise
`TypeError` with a suggested comparison. Check implicit tests in `if`, `and`,
`or`, `any` and `all`. Preserve ordering. Consider `verification_level` if the
current adjective continues to suggest a boolean.

- For a checksum requirement, compare `member.verified >= Verification.CHECKSUM`.
- For a length requirement, compare against `Verification.LENGTH`.
- For success of all available checks, use the operation's outcome. Equality
  with `verifiable` alone also accepts `NONE == NONE`. A successful operation
  cannot promise a checksum on a format that stores none.
- For a group check, the end of one member can be too early. Closing a stream
  also does not prove that the caller read it to completion.

**Give checking and reporting separate entry points.** With a damaged ZIP,
`reader.verify_all()` returned normally with `report.ok == False`. A script
that discards the result can print success. Today the raising idiom is
`reader.verify_all().raise_for_failure()`.

| Proposed call | Result |
| --- | --- |
| `reader.verify_all()` | Run all checks and raise on failure, even when the caller ignores the return value. |
| `reader.verify_report()` | Return all member failures, any terminal structure error and diagnostics. |
| `reader.members()` and `reader.members_report()` | Existing precedent for strict and recovery-oriented calls. |

Reuse one implementation. Preserve the current failure ordering of
`raise_for_failure()` and the ability to inspect every failure. Returning the
report on success keeps existing successful callers working. A caller that
expects a failed report needs an explicit migration **before** the default
changes. Never run both operations to obtain that report on a one-pass source.

## 6. Make upgrades diagnose themselves

The [published compatibility policy](../../docs/how-it-is-built.md) allows
pre-1.0 changes in minor releases and keeps a removed or renamed name for one
more minor release with a warning. Verification levels are experimental.
Mark a changed result that cannot be phased in with **Breaking:** in the
changelog. Even where a warning is optional, explain the replacement.

1. Ship replacements first. Update the README, cheat sheet, recipes, type hints
   and CLI together. Put old and new calls side by side in the release notes.
2. Warn at the caller's line on legacy use, including ordinary successful input.
   Warn on bare pass iteration at first use, not when a pass is merely created.
   Give report consumers an unambiguous spelling before changing verification.
   Python cannot reliably detect whether the caller ignored a return value.
3. Test old scripts against the candidate with
   `pytest -W error::DeprecationWarning`. Also test with warnings hidden.
   A removed pattern should explain the replacement at the first invalid call.
   A change from returning a failed report to raising is especially easy to miss.
   Exercise it on a failing fixture during the transition.
4. If one name cannot support both meanings during migration, consider keeping
   the old meaning under a deprecated name and choosing a fresh name for the
   strict operation. Avoid guessing intent from the caller's stack.

## 7. Run the review as an experiment

Use the [repository review conventions](../README.md) and
[usage scenarios](../../dev-docs/scenarios.md). Give fresh coding agents the
installed package, its public docs and the task. Keep the implementation and
evaluation fixtures out of the prompt. Start with an ordinary archive. Then
run the unchanged program against the paired cases below. Repeat across models
and record the exact wheel, documentation version, model and prompt.

| Task | Second case | Evidence to collect |
| --- | --- | --- |
| Preview one file, then reuse the reader | Retain the iterator, break, return or raise in the loop | Stream closed and reader available at scope exit |
| Hand a file to a parser | Parser raises or takes ownership | Correct close order and useful owner location |
| Index all copies or only winners | Duplicate, reordered ZIP directory, interrupted listing | Exact rows, no silent replacement, no claim of completeness |
| Index a download | Piped ZIP link, compressed TAR, unknown size | No premature writes, no hidden second pass |
| Check an archive | Failed member, truncated listing, shared checksum, missing checksum | No false success or exaggerated level |
| Read a damaged member | Prefix read or partial recovery with a deferred error | Caller distinguishes recovered bytes from full success |
| Select and hash files | Typo, solid archive, optional decoder absent | Missing match explained, decode count and useful install advice |
| Upgrade an existing script | Old recipe, warnings hidden, type checking disabled | Error identifies the obsolete call and the repair |

Record silent wrong results separately from exceptions, type errors, first-run
success and success after one repair. Count extra decodes, bytes read and peak
memory for the performance-sensitive tasks. Include manual implementations as
controls. An extra line of Python is a good trade if it eliminates a silent wrong
answer. A new option that merely moves the same mistake elsewhere is not.

For each finding, submit the smallest plausible program, exact observed result,
why a caller would expect something else, the earliest point the library could
diagnose it, and a legitimate use that a proposed fix would complicate. Ask
reviewers to identify the most consequential counterexample to each proposal.
The observations above are local reproductions. See the
[independent trial and follow-up suite](evaluation.md) for the tasks that have
since been tried and the questions that remain open.
