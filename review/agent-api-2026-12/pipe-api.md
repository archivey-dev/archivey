# Prototype a separate API for reading an archive as a pipe

**Brief for a new session · 12 December 2026 · discussion in PR #2055**

Start from current main. Read the repository instructions and check what has
landed from [#2054](https://github.com/archivey-dev/archivey/pull/2054) (finality)
and [#2058](https://github.com/archivey-dev/archivey/pull/2058) (help text).
Record the revision, installed extras and baseline results. Reproduce the two
examples below before changing the API. Deliver a small prototype on a separate
branch, a runnable consumer and a comparison of alternatives. Leave the existing
opener and released behaviour intact during the experiment.

## Proposed direction

Keep ordinary archive reading simple. Give callers who choose pipe semantics
an explicit `archivey.open_pipe(source)`. **Accept a seekable source and treat
it exactly as a pipe.** A developer must be able to exercise the production
path with a local file. Do not silently switch modes based on seekability.

This direction is proposed; the maintainer has not ruled on it. The session
explores distinct objects during the pass. The method name, exposed fields,
effects on other forward readers and migration timing are open. The names below
are candidates.

Four of eleven agents in the [independent trial](evaluation.md) hashed ZIP
symlinks as regular files. A local header can describe bytes that only the
central directory identifies as a link target. Read the [reproduction](streaming.md)
and run it on both kinds of source. A warning at the top of a docstring may
help. The stronger goal is for an incorrect program to fail on an ordinary
archive during development, before it ever encounters a symlink.

## First prototype

| Caller chooses | Reader surface | What the source can do |
| --- | --- | --- |
| `open_archive(source)` | Existing `ArchiveReader` | Seek, including indexed lookup where supported |
| `open_archive(source, streaming=True)` | Existing `ForwardArchiveReader` | The library can seek even though the caller gets one pass |
| `open_pipe(source)` | Proposed `PipeArchiveReader` | Read once from the current position, with pipe format restrictions |

Start with a small adapter over the existing pipe implementation. Reuse
[detection and opening](../../src/archivey/core.py), backend selection, parent
accounting, diagnostics and close behaviour. Expose only applicable options.
Omit `pipe`, `streaming`, `seekable_members` and `concurrent_operations`.
Preserve the current source ownership rules. Compare like for like, including
the same source name or explicit format, bytes and starting position.

**Try a distinct verb phrase, `stream_provisional_members()`.** A caller
copying `stream_members()` from a file example should get the repair at that
call, even for a TAR with one regular file. A shorter `stream_entries()` is
worth testing, though the difference between “entry” and “member” may be hard
to infer. `stream_once()` communicates cost but leaves uncertainty implicit.
Retain `stream_members()` as a comparison with identical provisional objects.
Keep one spelling on the eventual pipe reader. Avoid a permanent alias that
would let old code silently acquire new semantics.

- Require a context manager for the new pass. Yield a provisional observation
  and the current stream or None. Document when the stream expires. Preserve
  the ability to finish an interrupted listing where supported. Closing a pass
  cannot rewind input or settle facts that require the remainder.
- Start with a small object carrying `member_id` and an explicitly observed
  name. Distinguish observed hints from reliable fields. Do not expose ordinary
  `is_file`, `is_link`, `is_current` or a definitive mode when they are unknown.
  A nullable boolean is easily misread as false. Use a distinct static type
  and a real runtime object. A stale predicate should point to the final
  listing and explain how to retain a result by ID.
- Return ordinary members via `members_report()` after reconciliation. Preserve
  partial results and the report error. A completed pass can still leave
  unknown fields. Keep an observation's meaning stable after the pass.
- Audit every other route to a member. Include bare reader iteration, selectors,
  filter callbacks, peeks, extraction and verification. A predicate taking
  `ArchiveMember` cannot safely receive a provisional object. Demonstrate
  what is supported or deliberately omitted on the prototype. Do not create
  a shortcut that bypasses the distinction.
- Use composition or sibling types with a narrow shared protocol. Check
  `parent=`, context entry return types and generic helpers. A subtype
  promising ordinary members cannot substitute incompatible pass items.
  Use the same name for shared operations with the same contract.

## Use member_id for the join

[The data model](../../openspec/specs/archive-data-model/spec.md) pairs the
reader and `member_id` for source identity. Registration precedes delivery
under the [reading contract](../../openspec/specs/archive-reading/spec.md).
Use the public integer within **one reader**. There is no need for a second
`occurrence_id` unless a supported backend disproves the invariant. Verify that
every surviving occurrence keeps its ID and no ID is reused for another
occurrence. A name, report position or largest ID cannot identify the winner.

Reproduce the following with the existing `_Hand` fixture builder in
[tests/test_zip_pipe.py](../../tests/test_zip_pipe.py). Combine its unlisted
entry and reverse-directory cases. In physical order add `dup` with bytes
`first`, `omitted` with bytes `ignore`, and `dup` with bytes `second`.
Finish with `hand.directory(2, 0)`. Capture the integer **at yield time**,
read each stream and compare with the later report. These are local
observations on 6e9f2ff3, with the public API before the proposed split.

| Source | IDs seen in the pass | Report IDs in data order | Current dup |
| --- | --- | --- | --- |
| OS pipe with `pipe=True` | 0, 1, 2 | 0, 2 | 0, payload first |
| BytesIO with `pipe=True` | 0, 1, 2 | 0, 2 | 0, payload first |
| Ordinary indexed BytesIO | 0, 1 | 0, 1 | 0, payload first |

The directory omits a local entry and reverses the two copies. The report
drops ID 1 in pipe mode. The last directory entry wins, even though it came
first in data order. Iterate the report to decide what to publish. Keep
diagnostics about dropped observations. Never join across reopened readers.

## Consumer to make work

This is proposed syntax. The task is to return SHA-256 for each current regular
file after a successful listing. The program deliberately hashes candidate
payloads before it knows their type. It publishes no digest for a link.
Use a separate, explicit outcome if a winning payload is unavailable.

```python
import hashlib
import archivey

def index_current(source):
    digests = {}
    with archivey.open_pipe(source) as reader:
        with reader.stream_provisional_members() as entries:
            for entry, stream in entries:
                if stream is None:
                    continue
                digest = hashlib.sha256()
                while chunk := stream.read(65536):
                    digest.update(chunk)
                digests[entry.member_id] = digest.hexdigest()

        report = reader.members_report()
        report.raise_for_failure()
        rows = []
        for member in report.members:
            if not member.is_current or not member.is_file:
                continue
            if member.member_id not in digests:
                raise ValueError(f"Missing payload for {member.name!r}")
            rows.append((member.name, digests[member.member_id]))
        return rows
```

First run the algorithm with the two existing spellings
`open_archive(source, pipe=True)` and `stream_members()`. Verify it again on
the prototype. Check the assumption that type and current status are settled
for these fixtures. Extend the consumer to reject unresolved classification
if a successful listing can leave it open. Do not fall back to an older copy.
Listing success alone cannot certify archive integrity. See [integrity.md](integrity.md).
The example retains one digest per observed payload. Include the cost of hashing
bytes later discarded. A caller that must never process link bytes needs staging
or an indexed source. An immediate irreversible side effect cannot be corrected
by reconciling metadata later.

## Compare before deciding

1. Establish a baseline with the existing flags and the warning text from
   #2058. Record whether it actually includes that change.
2. Try `open_pipe()` with the existing method and ordinary members. This isolates
   discoverability of the opener.
3. Keep that spelling and change only the pass item type. Test a copied
   `member.is_file` loop under ty or Pyrefly and without type checking.
4. Change only the method name. Check whether a caller now finds the intended
   recipe faster, or merely guesses another name. Test a generic helper that
   previously accepted both modes. Prefer the distinct method if it prevents
   accidental substitution or measurably improves recovery.

Use the [evaluation protocol](evaluation.md) for any fresh-agent comparison.
Keep this brief and hidden fixtures out of the task prompt. With no trial,
report the executable comparisons and label usability claims as hypotheses.

| Hidden pair | Acceptance evidence |
| --- | --- |
| Real pipe and seekable input forced through the pipe opener | Same provisional observations, final rows, diagnostic codes and equivalent failures. Include a nonzero starting position, short reads and a format that requires seeking. |
| Simple ZIP and late symlink | Copied definitive predicate fails on the simple case. Correct code never publishes the link. |
| Reversed duplicates and omitted local record | The ID table above holds. No name-based overwrite, positional join or discarded entry escapes. |
| Complete TAR, cut payload and early exit | Report the gap, release the pass on break or exception, and preserve unresolved state. Check #2054 separately. |
| Streaming seekable ZIP and compressed TAR | Preserve existing indexed ZIP behaviour. Document which TAR fields remain provisional and what a second decode would cost. |

Instrument actual source reads and seeks. No index lookahead through a seekable
shortcut, automatic spooling or hidden second pass. Compare first payload,
first publishable row, peak memory, temporary bytes and full elapsed time.
Allow differences in OS buffering and timing. Require equivalent archive
semantics. A test double should detect attempts to use random access.

## Return to the maintainer

Bring the smallest diff, before/after consumer, exact checker and runtime
messages, test results, costs and one real use each restriction complicates.
Report which APIs still leak provisional facts. Decide separately whether a
shared provisional type should later cover other forward passes. Even a
seekable TAR can reveal a later duplicate.

If adopted, ship the new opener first. Keep the legacy flag's behaviour
during migration. Cover `pipe=True`, variables passed as flags, explicitly
false flags, CLI callers and old scripts with warnings hidden. Update recipes,
type annotations and the non-seekable source error together. Detection may
already have consumed bytes. Tell callers when they must reopen the source.
Agree on a removal release before deleting a flag. Keep contract changes and
implementation out of the discussion PR.
