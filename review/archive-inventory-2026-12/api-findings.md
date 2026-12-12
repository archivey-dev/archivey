# API findings from an external consumer

All release findings on this page were reproduced on Archivey 0.6.0 unless
marked as a documentation observation or a proposal. The
[journal](journal.md) records the order in which they surfaced.

## 1. Listing success did not establish completeness

**Goal and expectation.** Publish the recovered files, and compare identical
only after establishing membership. I expected a pass that completed without
an error to establish the list. I set `listing = "complete"` after the loop
and copied diagnostic counts into JSON separately.

**Result and detection.** A TAR cut exactly after one padded file completed the
pass. The app reported `complete`, and its logic would compare that snapshot
as identical to itself. The unusual fixture caught it. The release's public
diagnostics already contained `ARCHIVE_EOF_MARKER_MISSING`. The installed
`verify_all()` also returned `ok=True`. If I first called `members_report()`,
the missing-marker diagnostic disappeared from that verification call's
report. It remained in cumulative reader diagnostics in both orders.

**Correction and cost.** Preserve bytes that reached EOF, gate membership on
the report and cumulative diagnostics, and carry uncertainty into comparison.
The app now maintains eight structural diagnostic names plus outcome checks.
Strict diagnostic policy can stop a pass at the first advisory, which conflicts
with showing the recovered entries and includes advisories beyond structural
damage.

**Library change.** Provide structure and integrity evidence after the pass the
caller already used. Keep operation success and checksum coverage separate.
An additive result preserves `ok` for existing callers. Classifying events as
they are recorded avoids rereads. The main complexity is agreeing on evidence
scope and on the meaning of a missing marker.

## 2. A forward pass exposes usable bytes before it establishes their identity

**Goal and expectation.** Hash files once and publish the right type and
metadata. I expected `is_file` on an `ArchiveMember` to describe the bytes I was
reading. The published documentation showed why that fails, so the first app
saved digests by ID and serialized metadata late. A direct control later ran
the natural `if member.is_file: hash(stream)` loop. It silently indexed the
target spelling of a ZIP symlink as file content on a pipe. The same fixture
through a seekable source gave the final link. Type checking accepted the
original loop.

**Correction and cost.** Record an observation by `member_id`, then inspect
the cached listing and the terminal outcome. Late conversion also corrects
the name of a directory stored without a slash. After a cut ZIP index, the
app can retain returned byte counts without assigning an unconfirmed file
hash. A separate lifetime experiment also exposes a release defect. Closing
an interrupted reader flipped its first duplicate from provisional to final
without settling which copy won.

**Library change.** A typed pipe observation with no definitive file or current
predicate makes the mistake visible even on a one-file fixture. A library
transition can preserve the existing flag and offer the new opener alongside
it. The new reader needs a shared parent protocol and a policy for callbacks
that currently accept ordinary members. Creating observation objects adds an
allocation per yield. It cannot remove delayed publication or reverse a side
effect based on provisional data.

## 3. Physical observations and logical membership need separate outcomes

**Goal and expectation.** Keep all occurrences and expose a current view. I
expected the cached listing to cover everything yielded. The initial app
looked up each completed report row in a dictionary of prior reads.

**Result and detection.** A hand-edited central directory omitted a physical
local record. A ZIP pipe yielded that record, and the final report dropped
it. The observation disappeared from the first JSON implementation. Indexed
access never yielded it. A second ZIP fixture reordered two duplicates in
the central directory. The earlier physical copy correctly won in both modes.
Selecting the latest row or largest ID would select the wrong copy.

**Correction and cost.** Keep both sets and join them by the documented
reader-scoped integer ID, with about 20 lines to merge and label occurrences.
Whole-archive order and the apparent name at yield cannot serve as join keys.
One digest per observed occurrence is enough.

**Library change.** Offer an optional reconciliation receipt for observations
that did not survive the index. A consumer that only needs indexed membership
can continue using the existing report. Retaining an unindexed receipt costs
one small record for each omitted observation. The indexed path cannot recover
an unreferenced record without a scan, so asking indexed calls to promise all
physical encounters would have a separate performance cost.

## 4. Hash completion, stored checksum and verification answer different questions

**Goal and expectation.** Name what a SHA-256 proves and indicate which archive
checks passed. A ZIP supplies a stored CRC, and I expected a reader's CRC to
be a field I could inspect. `hashes` is a map, while actual checking is exposed
by the experimental `verified` and `verifiable` levels.

**Result and detection.** A bad stored ZIP CRC prevented publishing its hash
and did not stop scanning the next member. A damaged gzip trailer left an
earlier TAR member's complete computed hash in the recovery output. The
compressed wrapper's checksum was still unconfirmed. The app reads the
verification levels after the pass so a shared checksum can upgrade earlier
members. A valid plain TAR can have completed hashes and no stored file
checksum. EOF and size belong to read outcome even in that case.

**Correction and cost.** Store bytes read, SHA-256, reported digest map, and the
two levels as independent fields. A digest below an expected archive checksum
contributes to incomplete status. This takes about 20 lines across capture,
serialization and comparison. Calling `verify_all()` after a one-pass scan
would either consume data the app needs or require a separate supported path.

**Library change.** Expose a typed receipt after the pass with evaluated
checks, scope and unknown coverage. An additive companion to experimental
levels avoids breaking scripts. A receipt must account for shared checks and
avoid implying that an unchecked read is corruption.

## 5. Nested one-pass readers need an explicit storage policy

**Goal and expectation.** Inspect children without rereading the parent or
silently discarding a recognized failure. I first looked for a reader method
that opens a member as an archive and keeps the backing stream alive. Public
docs instead give a recipe that passes `parent=` and stages member streams.
In one-pass traversal, the current stream is forward-only on every format.

**Correction and cost.** The optional recursive path writes bounded candidate
bytes into a seekable spool, preserving the member name for extension hints.
It reads and hashes the outer stream once, attaches any child result to the
occurrence, and closes the child before its spool. The independent two-level
test worked on seekable and pipe ZIP sources. The app uses about 65 lines for
capture, source adaptation and policy. Limit handling has to distinguish a
format detection miss from a recognized child that cannot be read.

**Library change.** Provide the smallest context-manager helper for indexed
occurrences, with a separate forward recipe that exposes stage-or-pipe choices.
An indexed helper would shorten the lifetime code. It still needs configured
seekability at each level and can repeat decoding when a child seeks. An
implicit forward spool would hide I/O and storage policy from callers.

## Other observations

- **Detection.** Empty plain TAR bytes have no identifier. Named and unnamed
  sources differ, and an empty TAR.GZ looks like standalone gzip by default.
  An explicit hint solves the demonstrated case. A new conclusive auto-answer
  would need more evidence than an all-zero payload. Give the user an explicit
  hint, especially when a name was lost in transit.
- **Metadata provenance.** BZIP2 populated a previously unknown raw stream
  size after a read. The app had to save the before-and-after evidence. Stable
  field-level provenance would benefit inventory apps but costs per-field
  metadata for consumers that only want sizes. Start with size and time
  provenance before a generic pending-field taxonomy.
- **Compression methods.** The first ZIP smoke test raised `AttributeError`
  after I wrote `method.name.lower()`. `CompressionMethod` is a record rather
  than an enum. The public reference identified `method.algo.value`. This is a
  type-checking and documentation example gap, with little reason to change the
  type. The same record supports codec parameters and filter chains.
- **Keep these APIs.** Context-managed ownership, typed expected exceptions,
  the cheap cached listing peek, normalized and raw names, the explicit
  forward reader annotation, reader-scoped member identity, diagnostic
  counts, and explicit `parent=` all solved real problems. Passing actual
  occurrences through `stream_members()` saved format-specific lookup,
  decompression scheduling, and manual link parsing.
- **Human and agent adoption.** The installed types catch unavailable random
  access methods on the forward reader and distinguish expected input failures
  from usage errors. They cannot guarantee that a yielded mutable member's
  fields are final. A human can discover the caveat in the docs. A coding agent
  copying the ordinary loop can get a plausible answer until a hidden fixture
  runs. The separate-type experiment tests that exact behavioral difference.
  It does not establish whether a fresh developer would discover the new API.
