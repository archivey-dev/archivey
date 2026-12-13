# ZIP listing: shared attributes and deferred CRCs (2026-12)

What [PR #2070](https://github.com/archivey-dev/archivey/pull/2070) bought, measured end
to end on local archives, and how to repeat it. #2070 carries the prototype of
[PR #2053](https://github.com/archivey-dev/archivey/pull/2053) (2bfd02bd), which the
numbers below measure, and adds only how `_ZipHashes` copies and pickles, which a
listing does not run. The older profile of where listing time goes is
[`listing-speed.md`](listing-speed.md).

## The change

- Two process-wide `lru_cache(64)` caches share what many entries repeat: the DOS
  timestamp as a `datetime`, and the host, permissions and type that an entry's
  attributes give (`_member_typing`). Names, sizes and diagnostics stay per member.
- A member's stored CRC-32 is a small read-only `Mapping` (`_ZipHashes`) that makes the
  4 bytes on lookup, not a `dict` built for every member. Copies and pickles become a
  plain `dict`.
- The listing skips the sort permutation when the directory is already in data order.

## Results

Linux, CPython 3.11.18, f8911956 against 2bfd02bd. Medians of six alternating runs per
revision of [`benchmarks/archive_workloads.py`](../../benchmarks/archive_workloads.py).
Peak Python allocations came from separate tracemalloc runs.

| Workload | Base | This change |
| --- | ---: | ---: |
| List 25,000 deflated files of 512 bytes | 432 ms | 344 ms |
| Open and read one named file | 377 ms | 334 ms |
| Peak Python allocations while listing | 36.6 MiB | 29.7 MiB |
| Hash all 25,000 small files | 1,844 ms | 1,882 ms |
| Hash 64 files of 1 MiB | 116 ms | 117 ms |

The hashing difference did not repeat. A second run (`--repeat 3`, base and head
alternated twice) gave 1,909/1,926 ms on base and 1,910/1,915 ms on head: no
measurable hashing cost. Listing fell from about 346 to 305 ms there.

Instruction counts (valgrind, PYTHONHASHSEED=0, one pass) are steadier than wall time:

| Workload | Base | This change |
| --- | ---: | ---: |
| List 25,000 deflated files of 512 bytes | 3,288M | 2,986M (-9.2%) |
| Open and read one | 3,293M | 2,989M |
| List and get each CRC | 3,233M | 2,995M |
| Pipe list 25,000 files | 16,371M | 16,050M (-2%) |
| Hash all of a 2,000-file archive | 1,061M | 1,050M |

Without the deferred CRC, listing was 3,021M and peak memory 35.0 MiB: the caches and
the skipped permutation give most of the instruction saving, the deferred CRC most of
the memory saving. A 513-entry wheel saved about a millisecond. Full reads showed no
convincing change. Listing from a pipe costs about five times a file listing, so a
local result says nothing about pipes.

## How to repeat

Run the driver against each checkout's source tree with the same interpreter, extras
and local file. Choose a unique member.

```sh
PYTHONPATH=src python benchmarks/archive_workloads.py dataset.zip --member data.csv --repeat 6
```

A base that predates the driver needs a copy of it kept outside both trees. Confirm
the imported package path each time. Alternate revisions and keep the spread of the
samples. Each sample reopens the archive. The driver checks repeatability within a
run; compare the printed counts and fingerprints across revisions yourself. The peak
excludes native memory and the file cache. The driver hashes local files in iteration
order, so its digest sequence does not catch every metadata change: the ZIP tests and
the file/pipe parity tests are the correctness check.
