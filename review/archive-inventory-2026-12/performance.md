# Performance

The full app completed a 64-file ZIP in 7.7 ms and a 36 MiB ZIP in 37 ms on
this host. The cost changes with entry count. At 10,000 tiny ZIP members,
Archivey's reduced projection took 529 ms versus 92 ms with `zipfile`.
The full inventory took 680 ms and used 78 MiB peak RSS. At 100,000 members,
the full operation took 7.95 s and used 406 MiB. Reducing per-entry work and
full-inventory serialization offers more for that workload than faster SHA-256.

## Method

Linux x86-64, AMD EPYC 9V45 host, CPython 3.12.14, Archivey 0.6.0 with no optional
accelerators used by the measured formats. Each sample was one fresh process. The timer started
after imports and included opening, traversal, hashing, and incremental JSON
serialization to the null device. Fixture generation, startup imports, and
filesystem persistence were outside the timer. Cache state was warm after
the first accesses and was not reset. Table entries are medians of three
interleaved repetitions. This is a shared virtual host. Treat small
differences as inconclusive. [Raw measurements](benchmark-results.jsonl)

The reduced projection emits the same sorted name/size/SHA-256 results as
the stdlib and raw file baselines on the paired fixtures. The inputs have
ordinary, unique file names. The projection comparison excludes the
application's format-specific metadata, recovery semantics, checksum
evidence and logical diff logic. `zipfile` verifies ZIP CRCs during reads.
The `tarfile` comparator reads a forward stream with its default buffer and
does not promise the same integrity coverage. A trial with a 1 MiB
`tarfile` input buffer distorted per-entry timings for small members.
All modes use the same 1 MiB payload hash chunks and SHA-256. RSS is the whole
process high-water mark, including the interpreter and imports.

The source byte counter is Archivey's last reported cumulative root read.
Callbacks are sampled and can miss a final increment. A higher count can
reflect read-ahead and scanning as well as repeated decompression. The first
hash is internal and may be provisional. Final inventory output starts
after reconciliation. Only the prelist mode timed a separate listing phase.

## Results

| Workload | Full inventory | Archivey projection | Independent projection | Full peak RSS |
| --- | ---: | ---: | ---: | ---: |
| 64 × 32-byte files, ZIP | 7.7 ms | 5.5 ms | 1.1 ms, zipfile | 43 MiB |
| 64 × 32-byte files, TAR.GZ | 9.0 ms | 7.1 ms | 1.5 ms, tarfile | 43 MiB |
| 10,000 × 32-byte files, ZIP | 680 ms | 529 ms | 92 ms, zipfile | 78 MiB |
| 10,000 × 32-byte files, TAR.GZ | 789 ms | 579 ms | 203 ms, tarfile | 73 MiB |
| 100,000 short files, ZIP | 7.95 s | — | 954 ms, zipfile | 406 MiB |
| Three × 12 MiB files, ZIP | 37 ms | 37 ms | 40 ms, zipfile | 46 MiB |
| Three × 12 MiB files, TAR.GZ | 38 ms | 39 ms | 35 ms, tarfile | 47 MiB |
| 10,000 × 32-byte files, solid 7z, one block | 676 ms | 470 ms | — | 80 MiB |
| 128 small nested TAR.GZ files in ZIP | 343 ms with recursion | — | 12 ms with recursion off | 46 MiB |

Direct disk file traversal and hashing took 263 ms for the 10,000-file
tree and 23 ms for the three large files. Walking directories and opening
individual files is included. In separate instrumented samples, SHA-256
update calls took 1.8 ms on 10,000 tiny ZIP members and 17.3 ms on 36 MiB.
Those timing hooks were disabled for the matrix. Full JSON serialization
took 141 ms for the 10,000-member ZIP and 1.42 s at 100,000. The matching
reduced projections use less memory because they omit the full metadata
document. Peak RSS includes Archivey's retained member metadata and the
app's result. It does not imply that payloads were retained.

A complete CLI comparison of the 10,000-file ZIP and TAR.GZ took 1.57 s
using live sources and 2.77 s using saved JSON (three runs, JSON output to
the null device, process startup included). Saved-input time includes full
schema validation and parsing for both inputs. This build pays for validating
third-party documents even when the files came from the app itself.

## Source and traversal choices

| Operation | Open | First internal hash | Complete JSON | App staging |
| --- | ---: | ---: | ---: | ---: |
| Seekable 10,000-file ZIP | 1.5 ms | 73 ms | 680 ms | 0 |
| Same ZIP through a real OS pipe | 3.2 ms | 3.9 ms | 1.56 s | 0 |
| Same OS pipe copied to a temporary file first, benchmark only | 8.5 ms | 78 ms | 701 ms | 1,418,545 bytes |

The pipe gets payloads sooner because it need not parse a central directory
before its first hash. Both routes produce the same file projection. The
direct pipe waits longer for the final inventory. Spooling buys time at the
cost of complete-input storage and delayed consumption. Median peak RSS was
82 MiB on the pipe and 78 MiB with staging. Small recursive members in the
nested run fit in memory and used no disk spool. The application can also
spill up to its per-member bound on larger nested candidates.

For the 10,000-file compressed TAR projection, prelisting took 264 ms before
the first hash and increased total time from 579 to 814 ms. Sampled source
bytes increased from 489,015 to 912,490. With 36 MiB of files, prelisting took
21 ms and increased total time from 39 to 54 ms. Source bytes almost doubled,
from 37.8 to 75.6 MB. The one-pass recipe is the more useful default for this
consumer. A blanket promise to settle every field before delivering bytes
would make this workload more expensive.

## ZIP prototype #2053

I loaded the base and head sources into the same interpreter, with the same
dependency environment and application driver, using `PYTHONPATH`. The
application used the same public calls in both. Result hashes matched within
and across revisions. The raw measurements preserve all three runs per pair.

| Full operation | Base 4fe3d590 | Head 82c296ed | Peak RSS, base → head |
| --- | ---: | ---: | ---: |
| 10,000 small ZIP members | 702 ms | 659 ms | 78.2 → 75.4 MiB |
| 100,000 small ZIP members | 7.73 s | 7.52 s | 405.8 → 374.3 MiB |

The 100,000-member run saved about 31.5 MiB, or 8% of whole-process peak RSS.
The earlier round under concurrent test load gave inconsistent latency
changes. The lower memory result held under both conditions. Focus follow-up
on memory and per-entry hot paths. The result gives no basis for a general
speed claim. These are scan benchmarks, so a separate tool focused on
listing can show a larger proportional benefit.
[Prototype PR #2053](https://github.com/archivey-dev/archivey/pull/2053)

## Reproduce

Run from the application directory on Linux after installation.

```sh
python examples/make_fixtures.py /tmp/archive-bench \
  --scale 10000 --large-mib 12 --hundred-thousand
(cd /tmp/archive-bench/small-10000-raw && \
  7z a -t7z -mmt=1 -ms=on ../solid.7z data)
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip archivey
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip projection
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip zipfile
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip pipe
python benchmarks/measure.py /tmp/archive-bench/small-10000.zip pipe-staged
python benchmarks/measure.py /tmp/archive-bench/small-10000.tar.gz prelist
```

The script prints one JSON line for each sample, including a projection
fingerprint. Rare codecs, CPU allocation profiles, remote I/O, sustained
multi-archive throughput and alternate platforms were outside this run.
