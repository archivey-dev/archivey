# Evidence behind the recommendations

## Two policies hidden in application code

Compare [#2066 scan.py](https://github.com/archivey-dev/archivey/blob/3943a16693fbce8461ef5bb7bdc862909dca3f29/examples/archive-inventory/src/archive_inventory/scan.py)
with [#2069 scanner.py](https://github.com/archivey-dev/archivey/blob/c607a3d3b0729345ddf330daeb85de8d642cef93/examples/archive-inventory/src/archive_inventory/scanner.py#L515).
These sets lower listing confidence in the revised tools.

| Codes | #2066 | #2069 |
|---|---|---|
| `archive_eof_marker_missing`, `archive_structure_inconsistent`, `member_header_damaged`, `member_header_record_skipped` | Yes | Yes |
| `archive_unread_session`, `extension_format_unconfirmed`, `member_header_ambiguous`, `member_local_header_differs` | Yes | No |
| `archive_unlisted_data`, `scan_entry_vanished` | No | Yes |

A caller cannot anticipate new diagnostic codes. A fixed union would also
conflate several questions. Passing `format="tar"` changed #2066's verdict
on the same valid empty TAR to complete. The unconfirmed extension concerns
format selection. The missing end marker concerns possible missing members.
The ZIP omission concerns physical coverage even when every indexed member
is known. A successful hash establishes the digest of the returned bytes.
A shared gzip checksum can fail later. None of these facts subsumes the others.

[#2059](https://github.com/archivey-dev/archivey/pull/2059) preserves listing
diagnostics across verification call order. A caller hashing a pipe still
needs evidence from that pass. Changing the default to raise on failed
verification alone leaves a warning-only TAR untouched.

## Preserve identity through serialization

In #2069, [the encoder](https://github.com/archivey-dev/archivey/blob/c607a3d3b0729345ddf330daeb85de8d642cef93/examples/archive-inventory/src/archive_inventory/scanner.py#L68)
uses UTF-8 encoding with `errors="replace"`. A surrogate escape becomes
a literal question mark. [Comparison](https://github.com/archivey-dev/archivey/blob/c607a3d3b0729345ddf330daeb85de8d642cef93/examples/archive-inventory/src/archive_inventory/compare.py#L195)
keys its map by that string. Keeping raw bytes elsewhere cannot repair
a key that the comparison never consults. Two entries can even collide
within one map.

Keep lossless logical names for matching, display strings for printing and
raw bytes with their encoding when available. For a Python round trip,
`ensure_ascii=True` escapes surrogate code points. Other JSON consumers
can reject lone surrogates. For interchange define a tagged, reversible
representation for undecodable names and test comparisons after import.
Raw bytes alone cannot establish cross-format identity when encodings differ.
Treat normalized key collisions as ambiguous. A reader-local occurrence ID
cannot identify a path across two archives.

For deterministic errors use structured fields such as exception class,
`exc.message` and missing component names where available. #2069 found
that `str(exc)` can append local archive paths. Keep contextual text for
people and test saved results under different parent directories.

## Check the misuse, too

The [#2069 prototype](https://github.com/archivey-dev/archivey/blob/c607a3d3b0729345ddf330daeb85de8d642cef93/examples/archive-inventory/examples/api_prototypes.py#L48)
raises a useful runtime exception through `__getattr__`. Its return type
`object` permits truth testing of undeclared attributes in mypy. The
[#2066 observation](https://github.com/archivey-dev/archivey/blob/3943a16693fbce8461ef5bb7bdc862909dca3f29/examples/archive-inventory/experiments/pipe_api.py)
omits the fallback. Strict mypy rejected both predicates there. Test the
actual misuse under ty and Pyrefly before committing to a type. An opener
rename alone leaves the original member predicates intact.

Keep observed bytes keyed by `member_id` within one reader. Join both sets,
including report-only rows. A record can be confirmed and superseded, absent
from a complete index, or still unresolved after failure. Largest ID, physical
order and directory order are different concepts. Never infer a winner by
sorting IDs. #2066's `type_known` admits unindexed rows while its experimental
adapter withholds their file digests. #2069 enumerates only the report on
success and falls back to pending observations on traversal failure.

## Performance

The [#2066 measurements](https://github.com/archivey-dev/archivey/blob/3943a16693fbce8461ef5bb7bdc862909dca3f29/review/archive-inventory-2026-12/performance.md)
use fresh processes and three interleaved repetitions. At 100,000 ZIP entries
the full tool took 7.95 s and 406 MiB peak RSS. The matched #2053 comparison
saved about 31.5 MiB. This includes the application's retained rows. At
10,000 small TAR.GZ entries prelisting raised time from 579 to 814 ms.
For ZIP the pipe reached the first internal hash sooner but completed later
than staging the input. Keep one-pass access and make staging explicit.

[#2069](https://github.com/archivey-dev/archivey/blob/c607a3d3b0729345ddf330daeb85de8d642cef93/examples/archive-inventory/benchmarks/bench.py#L92)
times scans with allocation tracing enabled. Repeating its 10,000 × 448-byte
fixtures on Python 3.12.14 gave the following traversal and hash times.

| Input | tracemalloc | Archivey ms | stdlib ms | Ratio |
|---|---|---:|---:|---:|
| ZIP | off | 906 | 274 | 3.30 |
| ZIP | on | 5798 | 1443 | 4.02 |
| TAR.GZ | off | 2181 | 629 | 3.47 |
| TAR.GZ | on | 7314 | 1674 | 4.37 |

Untraced medians of three alternating runs, one traced sample each on a
shared host. This illustrates instrumentation cost. The PRs also differ in
payloads, interpreter, hash chunks and output. Peak traced heap and peak RSS
measure different things. Repeat the reported 4.24× solid 7z advantage over
repeated `open()` without tracing before quoting it publicly.

Profile listing, stream setup, decoding, checks, teardown, consumer joins
and serialization separately. Record time to first useful result, peak RSS,
source reads and matching output fingerprints. A low hash cost alone cannot
localize the remaining time. For nested inputs compare #2066's bounded spool
with #2069's indexed reopen and explicit whole-input staging. Include
redecoding and explain what a skipped child means.
