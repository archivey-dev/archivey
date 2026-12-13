## ADDED Requirements

### Requirement: Scoped assessment of listing and integrity

`ArchiveAssessment` SHALL distinguish `listing`, `format_unconfirmed`,
`unlisted_data_observed`, `integrity` and `integrity_issues`. The last is
a frozen set of relevant diagnostic codes. Existing report errors and
content outcomes carry evidence that has no diagnostic code. Assessment
SHALL use opening evidence relevant to the chosen format, the listing
used by the operation, and the operation's own events and outcomes.

#### Scenario: Membership under the selected format

| Evidence | Listing | Independent evidence |
|---|---|---|
| Valid empty TAR selected by extension alone | `COMPLETE` | `format_unconfirmed=True` |
| TAR ends between members without required end marker | `UNCERTAIN` | `SUSPECT` and marker code |
| A listing error or known skipped header leaves a gap | `INCOMPLETE` | Preserve cause even when recovery continues |
| Stopped before a full listing is established | `INCOMPLETE` | No inference of corruption from stopping |
| Complete ZIP directory omits a physical record seen on a pipe | `COMPLETE` | `unlisted_data_observed=True` and `SUSPECT` |
| Fully established index, later payload checksum mismatch | `COMPLETE` | `DAMAGED` and failed content check |

A complete listing covers logical members under the selected format.
A filter does not establish completeness by itself. Known gaps take
precedence over uncertainty. No observed omission makes no claim about
physical records outside the scope of an indexed read.

#### Scenario: Combine evidence without losing coverage

The first matching row determines `integrity`. Other fields SHALL retain
all applicable evidence.

| Condition | Integrity |
|---|---|
| Confirmed corruption including a failed stored checksum | `DAMAGED` |
| Structural suspicion including missing marker or observed unlisted data | `SUSPECT` |
| Incomplete listing, interrupted operation, content error without proven corruption, unconfirmed format or unchecked selected content | `INDETERMINATE` |
| Otherwise | `CLEAN` for the scope inspected |

`CLEAN` does not assert that any checksum existed. An unsupported feature
alone SHALL NOT imply damage.

#### Scenario: Retention and call order

The same relevant events SHALL produce the same classification with zero
retained messages, with ignored but counted diagnostics, and with a cached
listing instead of a fresh listing. Reuse SHALL NOT re-emit events. An
unrelated concurrent read or another operation's payload failure SHALL NOT
alter the result.
