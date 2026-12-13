## ADDED Requirements

### Requirement: Evidence from a completed operation

A reader-produced `MemberPass` and a `VerifyReport` returned by `verify_all()`
SHALL expose a read-only `assessment: ArchiveAssessment`. The assessment
SHALL describe the operation and the listing evidence it used. Reading it
SHALL perform no I/O, start no verification and leave reader state unchanged.
Existing exceptions, `VerifyReport.ok` and `raise_for_failure()` keep their
current meaning. The assessment SHALL reject truth testing with `TypeError`.

#### Scenario: Lifetime of a pass

- **WHEN** a caller requests the assessment
- **THEN** the pass state determines availability and the end reason.

| Event | Result |
|---|---|
| Not started or paused, including a bare break with a live reference | Access raises `ArchiveyUsageError` with instructions to exhaust or close the pass |
| Normal exhaustion | `end=EXHAUSTED` even if a member error was caught and traversal continued |
| Closed before exhaustion, including context exit after a caller exception | `end=STOPPED`, no implicit drain to improve the assessment |
| Traversal terminates with an exception | `end=FAILED`, original exception propagates |
| Repeated close, later listing or reader close after termination | Same immutable evidence as at termination |

A rejected reentrant close leaves an active pass active. For a returned
verification report, a stopped walk maps to `FAILED` and a completed walk
to `EXHAUSTED`, including a completed walk with individual failures.

#### Scenario: Scope of content checks

- **WHEN** the operation ends
- **THEN** it reports all observed check outcomes, including failures the caller handled.

`assessment.checks` SHALL be a frozen set of applicable outcomes for payloads
in the operation's selection. Multiple outcomes can coexist. A shared check
contributes once by its outcome. A listing-only operation has an empty set.

| Observation | Outcome included |
|---|---|
| Stored content checksum checked successfully | `PASSED` |
| Stored content checksum mismatched | `FAILED` |
| Complete read with no applicable stored content checksum | `UNAVAILABLE` |
| Selected content skipped, partial, unsupported or awaiting a shared check | `UNCHECKED` |

A read error SHALL remain visible as `content_error=True` even when caught
by the caller during the pass. Absence of an applicable checksum alone is
not a read error. With an incomplete listing these outcomes make no claim
about undiscovered members. Checks from unrelated reads SHALL be excluded.
