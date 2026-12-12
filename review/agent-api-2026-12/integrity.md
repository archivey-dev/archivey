# Can an archive pass verification and still look incomplete?

**Question for the next session.** Design one operation that answers whether an
upload shows signs of damage, even if the caller listed it first. Start with the
reproduction below. Return a table of classifications, a migration proposal and
tests for both call orders. The four labels are candidates. Only `ok` of the
three fields below exists on [VerifyReport](../../src/archivey/diagnostics.py).

## Three questions a caller could ask

| Field | Question | TAR missing its end marker under the default policy |
| --- | --- | --- |
| `report.ok` today | Did the walk finish with no recorded member failure or terminal structure error? | `True`. The walk finished and the available member checks passed. |
| `report.integrity` proposed | What does the available evidence say about this archive? | `SUSPECT`. A writer may have omitted the marker, or later entries may be missing. |
| `report.integrity_issues` proposed | What evidence explains that assessment? | One missing-marker finding with code `ARCHIVE_EOF_MARKER_MISSING` and archive scope. |

The last two are a summary and its supporting facts. A UI could show the summary
and expand the reasons. An application should never need to maintain a list of
format-specific codes to get that summary. An alternative spelling is one
assessment object with `status` and `issues`. Test whether that reads more clearly.
Keep a single source for both. Expose member identity or offsets when available.

| Proposed assessment | Meaning | Example | Existing operation outcome |
| --- | --- | --- | --- |
| `CLEAN` | Requested assessment completed with no evidence of damage | Intact TAR with its trailer | `ok=True` even though TAR lacks a checksum for each payload |
| `SUSPECT` | Evidence suggests possible damage or missing data | TAR ends between entries without a marker | `ok=True` by default |
| `DAMAGED` | Positive evidence of damage | Truncated member data or confirmed bad CRC on an unencrypted file | `ok=False` when reported |
| `INDETERMINATE` | The assessment could not be completed | A required decoder was unavailable | May raise before a report exists. Decide which failures should yield an assessment. |

A clean result cannot promise that the archive contains every file the writer
intended. A caller requiring a checksum for every file must inspect coverage too.
`MemberListReport.ok` answers a narrower question about the walk. A final member
can belong to a suspect archive.

## Reproduction on 0.6.1.dev0

The independent 0.6.0 trial found one false acceptance in eleven solutions.
Six solutions chose their own code lists. The following local experiment
isolates a second problem with reading only the latest operation's diagnostics.

```python
import io
import tarfile
import archivey

data = io.BytesIO()
with tarfile.open(fileobj=data, mode="w") as tar:
    for name in ("first", "second"):
        entry = tarfile.TarInfo(name)
        entry.size = 1
        tar.addfile(entry, io.BytesIO(b"x"))

cut = data.getvalue()[:1024]  # one header and one padded payload
for list_first in (False, True):
    with archivey.open_archive(io.BytesIO(cut)) as reader:
        if list_first:
            listing = reader.members_report()
            print(listing.ok, listing[0].member_state_final)
        result = reader.verify_all()
        result.raise_for_failure()
        print(list_first, result.ok, result.diagnostics.counts, reader.diagnostics.counts)
```

| Order | Verification ok | Missing-marker count in verification | Count on reader |
| --- | --- | ---: | ---: |
| Verify immediately | True | 1 | 1 |
| List, then verify | True | 0 | 1 |

The preliminary listing also returned True for both printed flags. The reader
cached the listing. The verification report describes diagnostics emitted during
that call. Counting only those diagnostics changes the answer with call order.
Calling `raise_for_failure()` accepted both runs. The existing
[diagnostic policy](../../docs/errors-and-diagnostics.md) can escalate a warning
to an exception before a report returns. Strict policy may also escalate findings
irrelevant to damage.

## Decisions to bring back

1. **What counts?** Map each relevant diagnostic to evidence, scope and certainty.
   Include a harmless advisory as a negative control. A code group that includes
   unusual names cannot by itself classify physical damage. Distinguish missing
   evidence from evidence of loss.
2. **What survives caching?** Carry relevant facts with the listing and checks.
   Reuse them without replaying a pipe, double counting, or importing unrelated
   reader history. Compare fresh, prelisted and repeated checks where supported.
   Test suppressed diagnostics, strict policy and a failure raised before a
   report exists. Decide whether collection settings may affect assessment.
3. **What if several things happen?** Try a known bad member followed by an
   unreadable one. Preserve the proven damage and the coverage gap together.
   Test a shared checksum, a skipped member, an unsupported check, a wrong
   password and a listing that stops mid-member. Never equate inability to
   verify with proven corruption.
4. **Which call should an agent reach for?** Compare keeping today's operation
   result plus a named assessment with changing the default success criterion.
   A second field helps only if callers find it. Test a caller that ignores
   the result, one that checks only `ok`, and one that wants all failures.
   Specify the raising counterpart, compatibility period and default treatment
   of suspicion. [The earlier proposal](brief.md#5-make-verification-hard-to-misread)
   separates checking from reporting and addresses truthy verification levels.
   Neither change alone resolves the missing-marker case.

Success means a caller can apply one documented policy without handpicked codes,
get the same assessment for equivalent evidence and explain the result.
