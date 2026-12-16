# Archivey for agent-written code

12 December 2026 · Follow-up to [the API brief](brief.md) · Reader baseline 5b2638df

Give a new session the relevant row below and the linked document. Each investigation
should return a failing example, a proposed public contract, its cost, and one
legitimate use the change would make harder. Check the target revision first.
Only the damage rule below has maintainer agreement here. Proposed names, priorities
and examples do not change the shipped API.

**Pipe API session.** Give the next agent the [prototype brief](pipe-api.md).
It covers the proposed opener direction, reader-local identity and how to test
whether a separate pass name prevents mistakes.

## Where to start

| Priority | Give this question to the next session | Deliverable |
| --- | --- | --- |
| 1 | [Integrity](integrity.md) · Can a caller assess an archive before or after listing and get the same answer? | A decision table for evidence, coverage, policy and raising. Test cached listings first. |
| 2 | [Streaming](streaming.md) · Can a file indexer avoid publishing a symlink or an obsolete copy as a regular file? | Compare three interfaces on the same program. Keep the immediate finality fix separate. |
| 3 | [Nested archives](nested.md) · Can an inner search distinguish absence from an incomplete search? | Prototype one context manager and compare it with the existing recipe. |
| 4 | [Evaluation](evaluation.md) · Which mistakes survive the agent's own tests? | Preserve the baseline and add paired tasks for combinations of operations. |
| 5 | [Ownership and lookup](brief.md#1-give-an-exclusive-pass-a-visible-lifetime) · Can a caller stop early, reuse the reader and read the intended occurrence? | Test the proposed restrictions in sections 1, 2 and 4 before breaking working code. |
| 6 | [Upgrades](brief.md#6-make-upgrades-diagnose-themselves) · Does old code explain how to repair itself? | Run deprecated imports with warnings hidden and promoted to errors. Improve the first message an agent sees. |

**Decision by davi, Q1 of [PR #2054](https://github.com/archivey-dev/archivey/pull/2054).**
The proposed 0.7.0 change to DR-8 keeps every member of
a failed listing provisional. Close cannot settle unknown facts. Reconcile what can
be established. A failed content check alone cannot undo settled metadata.
[Section 3](brief.md#listing-damage-and-finality) gives the controls and
the recipe. Missing TAR end markers can produce a warning with no listing error.
The integrity decision must explicitly cover that separate case.

## Why the order changed

The independent trial found that agents usually discovered the right methods and
repaired loud mistakes quickly. All eight failed assertions came from plausible
answers. Four solutions misclassified piped ZIP links, one missed a questionable
TAR and one missed nested matches. Correct programs also showed friction. Six
assembled diagnostic code lists and eleven built their own nested traversal.
The strongest case for a library change is a wrong answer that ordinary fixtures
hide, or many callers independently reconstructing the same rule.

The earlier brief prioritized exclusive passes and stricter verification calls.
Those remain useful proposals. A raising call alone would still accept the TAR
under today's default policy. The trial supplies little evidence on retained
iterators, duplicate lookup or implicit verification truth tests. Test those
directly before imposing changes on every caller. Preserve the short public
guides, type information and actionable errors that already worked.

## Related sessions

- [Contract migration](contracts.md) and [Phase 1](https://github.com/archivey-dev/archivey/pull/2056)
  cover how a proposal becomes a documented guarantee. Keep observations,
  recommendations and decisions distinct. The first retirement pilot is ar.
- [Adoption](https://github.com/archivey-dev/archivey/pull/2051) asks whether people
  actually need the final inventory or a nested search. Agent task counts measure
  usability, not market demand.
- [ZIP workload prototype](https://github.com/archivey-dev/archivey/pull/2053)
  provides a comparison for the cost of settling metadata. A faster local listing
  says little about a full read from a pipe.
