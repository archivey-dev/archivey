# Decisions for the maintainer

1. **What makes absence meaningful?** Recommend complete logical listing
   under the selected format. Surface format uncertainty and physical
   omissions separately. A strict backup policy can reject either.
2. **Where should evidence live?** Recommend one immutable assessment on
   the completed pass and on verification reports. Keep operation success
   and caller acceptance policy separate. See the [design](../../openspec/changes/add-pass-assessment/design.md).
3. **What should a pipe expose?** Trial `open_pipe` on both real pipes and
   seekable inputs forced through the same path. Compare keeping
   `stream_members` with `stream_provisional_members` using the same narrow
   observation type. Measure misuse and discoverability separately.
   TAR currentness can also change on a seekable forward walk.
4. **What should reconciliation retain?** Prefer an optional join over
   reader-local IDs, preserving omissions and uncertainty. Measure cost
   before retaining another collection for every pass.

## Shared acceptance cases

Give a fresh agent the fixture inputs and intended job. Keep expected results
outside its initial prompt. Freeze its first working commit. Normalize each
tool's output through a small adapter. Derive expectations from fixture bytes
and directory order independently of Archivey. Separate observable facts
from product choices such as whether to accept unindexed data.

| Case | What the harness should check |
|---|---|
| Missing TAR marker vs empty named TAR vs explicit format | No confident absence on a cut. Only format evidence changes with the hint on the valid empty input |
| ZIP link, cut directory, omitted link | No confirmed file digest for any of the three. Retain byte observations when available |
| Reordered duplicates plus omitted record | Directory winner survives. No reliance on ID ordering or contiguity |
| Successful member hash then bad shared trailer | Keep recovered digest and report failed shared check |
| Invalid bytes vs literal question mark, two invalid spellings | Distinct before and after JSON round trip. No map overwrite |
| Directory and file sharing a normalized key | Preserve both or flag ambiguity |
| Nested success then outer failure | Child evidence cannot certify the parent |
| Early break, close, later listing | Earlier assessment remains partial. No finality inferred from close |
| Zero retained messages, repeated verification, unrelated concurrent read | Same relevant classification, no duplicated or foreign events |
| Invalid pipe predicates and unsupported reader operations | Static rejection on ordinary inputs and actionable runtime error |

For the proposed API, repeat with both consumers' private code lists removed.
Count wrong answers, rejected ordinary inputs, missing observations, extra
reads and application-specific format branches. Include a successful typed
consumer beside each negative test. Record library version and checker
version. A failure to import the example must never count as a successful
negative test.
