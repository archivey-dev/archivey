# Is Archivey fast enough for the application?

**Next performance session.** Reproduce the local ZIP measurements, then
choose the slowest user-visible operation in a real workload. Report absolute
time, share of application time, peak memory and output equivalence. Ask what
budget the application needs before choosing an architectural change.

## What the prototype bought

[PR #2053](https://github.com/archivey-dev/archivey/pull/2053) compared f8911956
with 2bfd02bd on Linux and CPython 3.11.18. Six alternating runs per revision
gave these medians. Peak Python allocations came from separate listing runs.

| Workload | Base | Prototype |
| --- | ---: | ---: |
| List 25,000 deflated files of 512 bytes | 432 ms | 344 ms |
| Open and read one named file | 377 ms | 334 ms |
| Peak Python allocations while listing | 36.6 MiB | 29.7 MiB |
| Hash all 25,000 small files | 1,844 ms | 1,882 ms |
| Hash 64 files of 1 MiB | 116 ms | 117 ms |

Sharing repeated timestamps and attributes, delaying CRC conversion and
avoiding an unnecessary ordering list helped metadata-heavy jobs. A 513-entry
wheel saved about a millisecond. Full reads showed no convincing improvement.
Do not infer a general speedup or a definite hash regression from these medians.

Run [the same driver](archive_workloads.py) against each checkout's source tree
using the same interpreter, extras and local file. Choose a unique member.

```sh
PYTHONPATH=src python benchmarks/archive_workloads.py dataset.zip --member data.csv --repeat 6
```

The base predates the driver. Keep a copy outside both trees and substitute
its path in the command. Confirm the imported package path each time. Alternate
revisions, record hardware, archive shape, compression, warm-up and cache state,
and retain sample dispersion. Each sample reopens the archive. The driver checks
repeatability within a run. Compare the printed counts and fingerprints across
revisions yourself. The peak excludes native memory and the file cache.

## Decide which work to avoid

| Application | Measure next | Prototype only if the cost dominates |
| --- | --- | --- |
| Archive browser | Time to first useful page, full listing, later metadata access and retained bytes per entry | Compact directory records with public objects created on demand |
| Dataset reader | Cold open and one lookup, repeated lookups on the same reader, seeks and remote bytes | Separate a compact name index from full object construction |
| Backup indexer | End-to-end hashes, per-entry overhead, decode count, memory and final output time | Fuse payload processing with minimal per-occurrence observations and delayed reconciliation |

Profile detection, directory parsing, member construction, opening streams,
decoding and application work separately. Compare with stdlib ZIP on identical
tasks and label differences in semantics. Include a direct decoder or copy
baseline for large files. A faster parser cannot save time spent hashing.
Prefer the smaller change when the whole application already meets its budget.

## Prove that the work was actually saved

- Compare repeated and unique timestamps, deep paths, many small files, a few
  large files, a real package and a real dataset. Force deferred attributes
  in a second pass. Measure both the cheap path and the total cost.
- Include compressed TAR and solid 7z for repeated decode costs. For a remote
  ZIP record requests and bytes. Report first result and final result separately.
- The driver hashes local files in iteration order. Its digest sequence cannot
  detect every metadata change. Add an independent oracle for occurrence,
  order, name, type, size, stored digests, diagnostics and read failures.
- The [API review](https://github.com/archivey-dev/archivey/pull/2055) found
  that piped ZIP links can initially look like files. Never extrapolate the
  local hash loop to pipes. Compare staging, a second pass where possible and
  deferred publication on a true pipe. Count temporary bytes and include an
  unreadable winner, duplicate names and an interrupted walk.
- Reject designs that hide a second decode, move a public error past the point
  a caller commits output, lose identity or change behaviour after reader close.
  Record the additional API complexity alongside measured gains.

Keep the benchmark, the bounded optimization and a future representation
change separately reviewable. A good result can be a decision to stop.
