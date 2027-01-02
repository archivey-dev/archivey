# Find the first repeat users

Archivey already solves a problem worth showing people. A backup indexer can
process ZIP, compressed TAR and solid 7z through the same loop, without unpacking
them first. On solid archives the loop can save a decompression per file. Lead
with that example now. It works on 0.6.0.

## Assessment

The strongest design choice is the single pass over members. It gives callers
a practical answer to a question that a common file interface alone cannot
answer. How much work does it take to reach the next file? Cost reporting,
partial listings and explicit verification make that answer useful even when
the archive is remote or damaged. Keep the small default installation and make
the recommended installation easy to find after the package split.

The hardest part for an application author is deciding when a result is final.
For example, a ZIP read from a pipe may reveal only at the end that an entry was
a link. A later entry can reuse an earlier name. The [reading guide](../../docs/reading.md)
explains this well, but every indexer has to translate it into database writes.
A short example that handles those cases is worth more than another format in
the opening paragraph of the README.

The cross-format tests, reference implementations, seek counts and checks for
repeated decompression are strong reasons to build on the library. The main
maintenance cost is the interaction between reader lifetime, late metadata,
recovery and optional backends. Keep new public concepts to a minimum. The
[November review](https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/review/archive/2026-12-04-direction/assessment.md) covered the cleanup.
After the split, judge changes by the code a caller can delete.

The planning docs need a short update. For example, [VISION](../../VISION.md)
still describes searching past damage as future work. The [0.6.0 release
notes](../../CHANGELOG.md) describe which formats already do it (TAR, CPIO, ar,
RAR and 7z; the ZIP local-header walk is still open). The review skill's
`reference/code-pr.md` repeats the old claim ("salvage mode is not built").
Separate shipped work from the remaining cases before using the ideas list to
pick projects.

## Three investments, in order

### 1. Produce a useful inventory in one pass

Start with a runnable Python recipe. Then implement the reserved CLI verb
`archivey hash` and a machine-readable output option shared with `list`.
Today `list --digests` reports stored values. In a local trial the ZIP showed
CRC32, and `hash` exited with status 2. A backup owner who wants comparable
SHA-256 values across ZIP and TAR still has to write a read loop.

Use archive order and an occurrence number so duplicate names survive. Record
the algorithm and whether the value was stored or computed. Only publish a
computed digest after a successful complete read. Keep the good results if a
later file fails. Report the failure and whether the inventory is complete.
Test with duplicate names, a piped ZIP whose metadata changes, a damaged final
member and a solid archive. For incremental output, decide how consumers learn
about late corrections before promising a stable schema.

Let two consumers try the output before adding a Python result type. A backup
indexer needs stable identity and an archive browser needs fast metadata. Their
feedback should decide how much they share. Leave deduplication to the caller.

### 2. Measure time to useful results and reduce repeated work

On Linux with CPython 3.11.18 at 75d8c3d4 I generated stored ZIPs with
`zipfile.writestr`, names like `folder/0000001.txt` and three bytes per file.
Each trial opened a local path, obtained the full listing, checked its length
and closed the reader. These are medians of four runs per implementation.
A separate fifth run measured peak Python allocations with tracemalloc.

| Entries | zipfile | Archivey | Peak MiB, zipfile / Archivey |
| --- | ---: | ---: | ---: |
| 1,000 | 2.1 ms | 12.5 ms | 0.60 / 1.35 |
| 25,000 | 57 ms | 361 ms | 15.1 / 35.2 |

This isolates per-entry overhead. The two libraries deliver different metadata
and checks. In a separate 10,000-entry in-memory profile, ZIP member conversion
and its callees took about 46% of elapsed time. That figure is approximate:
its method (profiler, call and source) was not recorded. Even eliminating all
of it would leave more than half the cost. See also the [release benchmarks](../../benchmarks/RESULTS.md).

Measure three jobs before redesigning the reader. Time a browser opening a
large listing, a dataset reader fetching one known file and an indexer hashing
every file. Vary file count independently of total bytes. Record latency,
peak memory and bytes fetched or decoded. Compare Archivey before and after
with identical results. Use the standard library as a reference for the cost
of the simpler operation. A saving of 300 ms matters if it recurs on every
lookup. It may disappear in a minute of decoding.

### 3. Exercise upgrades with small downstream applications

Turn the [usage scenarios](../../dev-docs/scenarios.md) into standalone examples
that use the public API. Keep a copy of each working version. Run it unchanged
against the previous wheel and the candidate in fresh environments. Start with
the indexer and a piped dataset reader. Compare output, warnings and failures.
Include bare and recommended installs as formats move out of core.

The API snapshot catches changed signatures. A working program also reveals
when a previously valid sequence of calls changes meaning. The 0.6.0 changes
to pipe handling and extraction after a member failure are good test cases.
For intentional differences, provide the smallest migration and explain it.
Use repeat users' upgrade experiences to decide when the API is ready for 1.0.

## How to reach those users now

The [follow-up trials](field-trials.md), written after the agent evaluation,
replace this experiment. Their nested search takes the place of the migration
example below, which stays an option for package authors.

Run a small experiment before building the first feature. Pick one task per
audience and give each a page that works from a clean install.

1. **Backup owners.** Publish “Hash every file in a ZIP, TAR or solid 7z
   without extracting it”. Provide a tiny reproducible example, a sample
   inventory, and a comparison with repeatedly opening members by name.
   Link it from PyPI and the README. Offer the walkthrough in a Python
   project showcase or a data preservation community where project posts
   are welcome. Disclose authorship.
2. **Data engineers.** Publish “Read one CSV inside a remote ZIP with pandas”.
   Show the existing fsspec integration and the actual request count. Include
   a compressed TAR example that explains when a full download is cheaper.
   Submit the worked example to a Python newsletter. Ask maintainers of a
   relevant integration whether a tested example would help their users.
3. **Python package authors.** Offer a short migration example where a
   project already maintains separate ZIP and TAR loops. Start with a real
   request for help or a public discussion inviting alternatives. Show the
   resulting code and name the cases where staying with the standard library
   is simpler.

Give readers one specific question. “What was the first thing you had to
change to run this on your own collection?” Ask for format, approximate member
count, operation and elapsed time. No archive upload is needed.

After two weeks, count independent runs, repeat uses and concrete blockers.
If few people visit, change the channel or headline. If people visit but
cannot run the example, fix installation or the example. If several people
complete it and hit the same missing capability, prioritize that capability.
These are proposed experiments. No outreach or user study has taken place.

Defer writing, a broader async API and more niche formats until a real
workload makes the case. Revisit a persisted index if repeat remote lookups
show that the same archive is being scanned on every open.
