# Documentation content review: how it ended

**Closed 2026-12-24 as superseded.** Its first pass checked the claims of the user guide
as it stood in August 2026 ([`claims.md`](claims.md), [`scope.md`](scope.md)). The guide
was then rewritten page by page for 0.2.0, so the pages the later passes were to fix
(`opening-and-listing.md`, `access-and-cost.md` and others) no longer exist. The brief's
definition of done was not worked through line by line, and the page-by-page findings in
`claims.md` describe pages that are gone.

What the first pass left as questions in [`QUESTIONS.md`](QUESTIONS.md), checked against
`main` at `29d5475`:

| Question | Now |
| --- | --- |
| Q1: detect self-extracting archives, or retract the spec | Detected. `docs/formats.md` "Self-extracting archives" has the user's view |
| Q2: the sticky bit under `"standard"` | Spec and code agree: stripped, like setuid and setgid |
| Q3: a member of another reader raises `ValueError` or `ArchiveyUsageError` | Both: the error raised is an `ArchiveyUsageError` that is also a `ValueError` |
| Q4: say when a RAR read copies the archive to a temporary file | `CostReceipt.notes` says it, and so does `docs/formats.md` "RAR" |
| Q5: exception types missing from the API page | The API page lists the public exception types |

A new accuracy check of the user docs should start from today's pages, not from here.
