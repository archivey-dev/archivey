## Context

[Two consumers](../../../review/inventory-comparison-2026-12/findings.md)
reconstructed different policies from the same release. This proposal
asks for a decision on the smallest shared result that eliminates their
diagnostic lists. All new names and mappings are provisional.

## Goals / Non-Goals

A caller should be able to retain a recovered prefix, decide whether an
absence claim is justified and explain an incomplete check. A listing,
a pass over selected payloads and full verification answer different
questions. Keep selection explicit in the calling code.

This draft leaves `MemberListReport`, the shape of yielded objects,
`member_state_final`, duplicate selection, context manager enforcement
and verification defaults unchanged. It does not certify file identity
on a pipe. A later reconciliation proposal should address that separately.

## Investigations

- [#2059](https://github.com/archivey-dev/archivey/pull/2059) already combines
  listing and verification diagnostics once. A successful verification
  can carry a missing-marker warning. Raising on `ok=False` misses it.
- [#2066](https://github.com/archivey-dev/archivey/pull/2066) measured
  579 to 814 ms when prelisting 10,000 small TAR.GZ entries. A post-pass
  result avoids another decode. A pipe cannot generally replay the source.
- [#2069](https://github.com/archivey-dev/archivey/pull/2069) separated
  empty TAR detection uncertainty from structural damage. Its sketch
  classified every report error as damage. DR-4 rules that out for an
  unsupported feature. DR-4a limits what a partial read can establish.
- DR-2 and DR-3 support keeping recovered bytes and distinguishing hidden
  data outside members from a broken payload. The proposed grades for
  advisories still need maintainer approval.

## Decisions

### 1. Put immutable evidence on the operation

Proposed consumer code for a strict backup tool that requests every payload
and permits formats without stored content checksums follows. The hashing
function consumes to EOF and keeps byte observations keyed by reader-local
ID. Publication still needs final membership and type reconciliation.

```python
with reader.stream_members() as traversal:
    for member, stream in traversal:
        if stream is not None:
            observe_bytes(member.member_id, stream)

a = traversal.assessment
can_compare = (
    a.end is PassEnd.EXHAUSTED
    and a.listing is ListingState.COMPLETE
    and a.integrity is Integrity.CLEAN
    and not a.content_error
    and CheckOutcome.UNCHECKED not in a.checks
)
```

This example assumes normal exit. On an exception keep the original
exception, and inspect the terminated traversal for partial results.
A listing-only tool may accept a complete namespace despite a later CRC
failure. A tool requiring stored checks must also reject `UNAVAILABLE`
and handle a selection with no payloads. Neither the summary nor a
computed SHA-256 establishes which occurrence won.

For `report = reader.verify_all()`, keep `report.ok` as the existing
operation answer. Use `report.assessment.integrity` for the overall grade,
`integrity_issues` for contributing code values, `checks` for coverage
and `report.failures` plus `structure_error` for concrete failures.
A bad shared trailer and an unchecked later payload can coexist. This
avoids a new truthy result and a second competing `ok`.

### 2. Collect evidence where Archivey learns it

Start with the lifecycle in `internal/member_pass.py` and `reader.py`.
Distinguish generator exhaustion, explicit close before first advance,
failure in advancement and an exception raised by the loop body. A bare
break cannot be detected until the caller closes or exhausts the iterator.
Keep the existing executing-pass guard. A close that terminates the pass
with a cleanup error records failure and propagates it.

Attach read outcomes to the owning pass, including reads between calls to
`next`. Use existing stream scopes and a listing summary cached alongside
the listing. A reader-wide counter difference includes unrelated emissions.
The verification diagnostic summary already has a defined scope. Keep it
unchanged and carry format evidence separately from the opening decision.

Classify each diagnostic at its source or in an exhaustive registry with
an explicit neutral category. Use phase and context where one code has
multiple meanings. Record facts before message eviction. Ensure that
policy escalation still raises, and that an event suppressed before
emission cannot be inferred from an empty retained tuple. Test every
code's classification when new codes are introduced.

### 3. Bound the cost

Use flags for outcomes and a set bounded by the diagnostic vocabulary.
Finalize shared checks at their existing completion point. Distinguish
pending checks from permanently skipped content so a successful late
checksum can clear pending status. Reuse existing group accounting.
Do not store streams, exception tracebacks, payloads or another list of
members on the assessment. Prototype against solid 7z and a gzip wrapper
before committing to an implementation. Measure allocations separately
from wall time.

## Risks / Trade-offs

A scope-relative `CLEAN` can be overread. Test a listing-only caller and
a backup tool with no initial briefing. If either treats it as proof of
payload checks, reconsider the name or remove the summary grade.
Adding an abstract property or a required dataclass argument can break
external implementations or constructed reports. Preserve existing
construction with an explicit unknown assessment for legacy instances,
and test that it cannot imply success. Publish the new surface as
experimental pending compatibility review.

## Open Questions

- Should a complete indexed namespace with unlisted physical bytes be
  suspect by default? The draft exposes both facts even if the grade changes.
- Is a set of check outcomes sufficient, or does a real consumer need
  counts by scope? Shared checks make a denominator ambiguous.
- Should a later revision expose the listing subset on `MemberListReport`
  for callers that never create a pass? Keep that separate from deciding
  the names of the pipe opener and observation type.
