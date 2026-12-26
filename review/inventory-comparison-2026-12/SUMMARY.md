# What two inventory tools teach us about Archivey

Keep [#2066](https://github.com/archivey-dev/archivey/pull/2066) as the starting
point for the example. Bring over the strongest fixtures and features from
[#2069](https://github.com/archivey-dev/archivey/pull/2069). Both PRs write to
the same paths. Preserve the two evaluations before consolidating the code.

The most consequential result came from accepting a backup as complete.
Both first attempts trusted successful iteration over a TAR cut exactly
between files. Both authors then wrote their own rules to interpret warnings.
They agreed on only four of the ten codes in the union of their lists.

## Observed results

These are the [same probes](reproduce.md) on four commits. A digest in this
table means one exposed as file content. A consumer may legitimately retain
a digest of observed bytes without claiming they belong to a regular file.

| Fixture | #2066 first | #2066 revised | #2069 first | #2069 revised |
|---|---|---|---|---|
| TAR cut after a padded entry | Complete | Incomplete | Complete | Partial |
| Valid empty file named empty.tar | Complete | Incomplete | Complete | Complete |
| Piped ZIP symlink | Link, no digest | Link, no digest | Link with digest | Link, no digest |
| Same ZIP cut before directory | File digests | Withheld | File digests | File digests |
| Directory omits the link | Observation lost | Unindexed, file digest | Ordinary file | Observation lost, partial |
| Two distinct TAR names, equal bytes of content | Different | Different | Different in memory | Equivalent |

Both revised tools report the cut ZIP as incomplete overall. A program
consuming individual records can still mistake a link target for file
contents. The omitted link case combines two otherwise independent tests.
Once the directory omits that record, the reader cannot establish its type
from that directory. The fixture author knows the intended type.

## Findings and disposition

| Priority | Evidence | Follow-up |
|---|---|---|
| High | Both tools need private warning lists | [Draft the pass assessment](../../openspec/changes/add-pass-assessment/proposal.md) and remove both lists in a trial |
| High | #2069 can declare distinct paths equivalent | Fix name identity before reusing its comparison code |
| High | Both tools can assign a file hash to an observation without authoritative type | Test a distinct pipe observation and a reconciliation result together |
| High | #2069's runtime hint lets a bad loop pass strict mypy | Add negative typing tests before selecting a public design |
| Medium | Nested traversal depends on source and storage policy | Keep both recipes and measure decode and staging costs |
| Medium | Small members cost more than hashing alone explains | Profile untraced runs separately from allocation measurements |

These are recommendations. [Evidence and trade-offs](findings.md) distinguish
consumer defects, library design gaps and unresolved policy choices.

## What is actually fine

Both tools could build an inventory with the released API. The reader-local
`member_id` already lets consumers join observations to listing rows.
#2066 handled reversed ZIP duplicate order on its first attempt. Its author
also used the public docs to avoid publishing a normal piped link's digest.
The other author found that pitfall independently. Keep the docs and test
the stronger type. This trial gives little evidence about mandatory context
management for random access or changing name-based lookup defaults.

## What to keep

- From #2066 keep bounded staging of individual nested members, late
  publication, separate physical observations, validation of saved inventories
  and repeated end-to-end measurements. Fix the unindexed type assumption.
- From #2069 take separate reported metadata and read outcomes, opt-in input
  staging, directory inputs, logical and duplicate views, exclusion of empty
  files from rename guesses, empty TAR and encoding fixtures, and the solid
  7z comparison. Verify the source of a field before calling it reported.
  A raw stream's size may first become known through reading.
- Keep the example installable. Demonstrate comparing backups after repacking
  and how a partial scan changes the answer. Defer independent publication
  until saved inventories have a tested compatibility policy.

Run [the shared acceptance cases](QUESTIONS.md) before adding another
consumer. Keep initial failures even after the examples improve.
