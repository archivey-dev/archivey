# Proposed improvements

## Existing work

I opened these proposals only after the application and its independent
assessment were working. I read `SUMMARY.md`, `brief.md`, `streaming.md`,
`pipe-api.md`, `integrity.md` and `nested.md` in #2055 at
`d909eb1f2e2b0fa5289e0053393a0be25c9665d7`. GitHub showed this status
on 2026-12-12.

| Change | Status | What remains for this application |
| --- | --- | --- |
| [#2053](https://github.com/archivey-dev/archivey/pull/2053) | Open | End-to-end test shows whether lower ZIP memory offsets added time |
| [#2054](https://github.com/archivey-dev/archivey/pull/2054) | Open | Required baseline for trusting finality after close or listing damage |
| [#2055](https://github.com/archivey-dev/archivey/pull/2055) | Open | Consumer prototypes test the pipe, integrity and nested proposals |
| [#2058](https://github.com/archivey-dev/archivey/pull/2058) | Merged | Keep its docs. The release test still shows why types or results matter |
| [#2059](https://github.com/archivey-dev/archivey/pull/2059) | Merged during evaluation | Equalizes diagnostic evidence across verification call order. A hash pass still needs the evidence without another check |
| [#2064](https://github.com/archivey-dev/archivey/pull/2064) | Open | Keep documented ZIP ordering. Expose omissions and unresolved state clearly |

## 1. Classify structure and integrity on the pass that already ran

Adopt the distinction in `integrity.md`, with a result available after
`stream_members()`. Report what ran, what looks suspect, whether damage was
established, and what could not be checked. Expose the resulting typed evidence
on the normal path where the application consumes it. Retain `ok` as the
operation outcome during migration. The application must be able to preserve
the good prefix of a suspicious TAR without certifying absent paths.

The [assessment sketch](../../examples/archive-inventory/experiments/integrity_api.py)
makes a clean TAR and the warning-only cut classify differently without more
reads. It derives its evidence from the current JSON and does not implement
library scoping or suppression semantics. On 0.6.0, the diagnostic stays only
in cumulative reader diagnostics after listing first. I repeated both call
orders at main commit `c3fce22e` after #2059 merged. Both verification reports
contained the diagnostic and returned `ok=True`. The API should also preserve
simultaneous damage and
unknown coverage. A one-word enum without reasons cannot capture that case.

Typing a result improves discoverability for callers who receive it, but code
that checks only `ok` will still compile. Put the comparison decision in a
named recipe and update status-oriented examples. An implementation can
classify at record time and share existing event retention, avoiding more
read passes. A listing-only consumer should still be able to request just
listing evidence.

## 2. Offer a separate pipe opener with provisional observation objects

The [pipe adapter](../../examples/archive-inventory/experiments/pipe_api.py)
wraps `open_archive(source, pipe=True)`. It exposes a context-managed
`stream_provisional_members()` yielding immutable values with only ID and
observed name. `reconcile()` returns terminal classifications for the
observations and a listing outcome. It adds no reads or staging. The app
still retains one digest per observation and delays publication. Production
implementation should also return per-row evidence, report-only rows and
shared verification outcomes.

The experiments demonstrate three different behaviors.

| Consumer | Ordinary ZIP | Late symlink or cut index |
| --- | --- | --- |
| Current loop tests `member.is_file` while reading | Runs and produces a file hash | Publishes the symlink target as a file hash |
| Only rename the opener and retain the ordinary type | Same contract as current API | Preserves the mistake |
| Use the proposed distinct observation and verb | Mypy flags the predicate. Runtime access raises `AttributeError` on this ordinary fixture | Correct recipe withholds the link hash and leaves a cut index unconfirmed |

For a static check, the test contains an expected `attr-defined` diagnostic
under `mypy --warn-unused-ignores src experiments`. Temporarily removing the
ignore reproduces the diagnostic. The adapter keeps its API deliberately
narrow. Existing selectors and bare iteration would need a decision before
they could accept observations. A shared replay-free reader protocol would
preserve generic progress and diagnostic consumers, and should support
`parent=` and context ownership.

The named opener communicates source capabilities. The observation type
prevents the demonstrated mistake. The verb signals which recipe to use.
The test measures code behavior and typing. It does not measure whether a
fresh agent discovers the verb sooner, how much observation allocation costs
on large pipes, or the ergonomics of migrating selectors. Keep legacy pipe
calls during the experiment. Do not require context management for every
indexed single-file read or rename name-based lookup solely for this tool.
Occurrence-based `stream_members()` already avoids both problems here.

## 3. Extend finality work with a reconciliation receipt

Build on #2054 and #2064. An inventory needs to know whether a yielded record
is confirmed in the index, superseded, unindexed, or still unconfirmed. The
app's public-API join already works by ID. The smallest improvement can
provide a post-pass outcome that preserves the indexed and unindexed sets
and any unresolved member facts. It would simplify the application and
document the source-dependent result without claiming identical physical
visibility on all inputs. Retain indexed `members_report()` for users who
only want the namespace. Do not retain payloads for reconciliation.

Avoid extending this change to make final metadata a mandatory precondition
for every stream. The benchmark's prelist path measures the added delay on
compressed TAR. The forward pass is valuable because it can keep making
progress without a second decode. A separate finalized snapshot operation
or an example recipe can serve consumers who choose its cost.

## Nested helper and other deferred changes

The [nested adapter](../../examples/archive-inventory/experiments/nested_api.py)
reduces indexed ownership to a context manager with the explicit member and
parent. A two-level ZIP test induced an exception and then read from the
outer reader again. That proves cleanup and repeated use on the indexed
source. It adds no temporary file, but the child may seek and cause
redecodes, and the outer reader must have opted into seekable members. The
one-pass application still needs a bounded spool for 7z children. A helper
that silently chooses between a direct pipe and staging would couple output
to the input source and obscure cost.

Defer a broad `resolve_metadata()` call for this app. It needs bytes for
hashing, and a separate resolution pass can consume or duplicate the useful
read. Prefer metadata provenance where a real dependency justifies it.
Defer a boolean `try_open_nested()` because a detection miss, unsearched
prefix, unsupported decoder and damaged child imply different outcomes.
Start with the indexed ownership helper and a forward recipe. An
app-specific tree walker can remain in this package.

The tests compare existing and hypothetical code against the same fixtures.
No fresh-agent discovery trial was run. The application continues to use
only released public APIs. None of the adapters modifies Archivey.

Changing `verify_all()` to raise by default can catch an ignored result on
a corrupt archive. The warning-only TAR still accepts the existing
`raise_for_failure()` call. Prioritize classifying its outcome before changing
the default. Rejecting boolean coercion of a verification level could catch
a different mistake. This application already uses explicit levels and could
keep that source code if boolean coercion changed.
