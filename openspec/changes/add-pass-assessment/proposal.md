## Why

Both inventory tools accepted a TAR cut between entries. After repair they
agreed on only four of ten diagnostic codes that could invalidate a listing.
A caller hashing a pipe needs this evidence before deciding whether an absent
path really disappeared. A second pass may be impossible.

## What Changes

- Propose a typed assessment after a member pass and on verification reports.
  Separate termination, listing completeness, format confidence, structural
  findings and content checks. Preserve the existing meaning of `ok`.
- Account for evidence even when the reader drops diagnostic messages.
  Reuse the checks the caller ran. Do no extra reading to improve an answer.
- Leave the pipe observation type, per-occurrence reconciliation and changes
  to `member_state_final` to separate decisions. This change supplies the
  evidence those APIs will need.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `archive-reading` — expose the outcome of a traversal and its checks.
- `diagnostics` — classify evidence by scope and retain the assessment
  independently of message retention.

## Impact

Draft for discussion. No implementation or change to shipped guarantees in
this PR. The eventual change touches public types, pass lifecycle, cached
listing diagnostics, verifier, backends, docs and tests. No extra dependency.
See the [consumer comparison](../../../review/inventory-comparison-2026-12/SUMMARY.md)
and [decisions for review](../../../review/inventory-comparison-2026-12/QUESTIONS.md).
