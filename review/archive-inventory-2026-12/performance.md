# Performance Evaluation

All measurements were collected on Linux (x86_64, CPython 3.11.18, `archivey==0.6.0`) using `examples/archive-inventory/benchmarks/bench.py` with `tracemalloc` enabled for peak Python heap tracking.

## Results summary

| Workload | Method | Scan (ms) | Hash (ms) | JSON (ms) | Peak (MiB) | Throughput (MiB/s) | Ratio vs. stdlib |
|---|---|---:|---:|---:|---:|---:|---:|
| `100_files_zip` (106 KiB) | stdlib `zipfile` | 30.2 | 0.4 | — | 0.89 | 3.4 | 1.00× |
| `100_files_zip` | `archivey.stream_members` | 80.5 | 0.5 | — | 0.25 | 1.3 | 2.67× |
| `100_files_zip` | `archive-inventory` | 103.2 | — | 30.4 | 0.87 | 1.0 | 3.42× |
| `100_files_tar_gz` (106 KiB) | stdlib `tarfile` | 20.5 | 0.3 | — | 0.17 | 5.0 | 1.00× |
| `100_files_tar_gz` | `archivey.stream_members` | 93.9 | 0.4 | — | 0.32 | 1.1 | 4.57× |
| `100_files_tar_gz` | `archive-inventory` | 118.8 | — | 28.4 | 0.98 | 0.9 | 5.79× |
| `10k_small_zip` (4.3 MiB) | stdlib `zipfile` | 1,912.1 | 18.9 | — | 6.15 | 2.2 | 1.00× |
| `10k_small_zip` | `archivey.stream_members` | 8,389.4 | 46.6 | — | 13.89 | 0.5 | **4.39×** |
| `10k_small_zip` | `archivey` `open()` loop | 8,659.9 | 25.8 | — | 13.95 | 0.5 | 4.53× |
| `10k_small_zip` | `archive-inventory` | 12,227.5 | — | 4,032.6 | 85.63 | 0.4 | 6.39× |
| `10k_small_tar_gz` (4.3 MiB) | stdlib `tarfile` | 2,038.3 | 20.0 | — | 4.69 | 2.1 | 1.00× |
| `10k_small_tar_gz` | `archivey.stream_members` | 9,224.2 | 29.7 | — | 12.16 | 0.5 | **4.53×** |
| `10k_small_tar_gz` | `archive-inventory` | 11,487.1 | — | 3,316.0 | 90.00 | 0.4 | 5.64× |
| `64MiB_large` baseline | direct `hashlib.sha256` | 202.8 | 202.8 | — | 0.00 | 315.5 | — |
| `64MiB_large_zip` (4×16 MiB) | stdlib `zipfile` | 303.1 | 199.7 | — | 0.30 | 211.2 | 1.00× |
| `64MiB_large_zip` | `archivey.stream_members` | 401.4 | 202.1 | — | 0.34 | 159.4 | **1.32×** |
| `64MiB_large_zip` | `archive-inventory` | 405.2 | — | 2.1 | 0.34 | 158.0 | 1.34× |
| `64MiB_large_tar_gz` (4×16 MiB) | stdlib `tarfile` | 367.1 | 202.8 | — | 0.38 | 174.3 | 1.00× |
| `64MiB_large_tar_gz` | `archivey.stream_members` | 493.7 | 203.0 | — | 4.63 | 129.6 | **1.34×** |
| `64MiB_large_tar_gz` | `archive-inventory` | 506.9 | — | 1.8 | 4.63 | 126.3 | 1.38× |
| `solid_7z_500` (1.1 MiB) | `archivey.stream_members` | **333.9** | 5.5 | — | **2.39** | 3.3 | **1.00×** |
| `solid_7z_500` | `archivey` `open()` loop | 1,416.1 | 5.6 | — | 6.95 | 0.8 | **4.24× slower** |
| `solid_7z_500` | `archive-inventory` | 429.4 | — | 160.2 | 4.48 | 2.5 | 1.29× |
| `1k_zip_seekable_vs_pipe` | `archive-inventory` (seekable) | 1,040.2 | — | 307.7 | 8.63 | 0.4 | 1.00× |
| `1k_zip_seekable_vs_pipe` | `archive-inventory` (pipe) | 1,889.7 | — | 321.8 | 10.28 | 0.2 | 1.82× |
| `nested_10x50` (500 inner) | `archive-inventory` (flat) | 15.1 | — | 3.7 | 0.10 | — | — |
| `nested_10x50` | `archive-inventory` (recursive) | 2,249.8 | — | 194.2 | 5.43 | — | — |

## Key takeaways

1. **Large-file streaming is already fast and memory-bounded.**  
   On 64 MiB of data, `archivey.stream_members()` runs at `159 MiB/s` (ZIP) and `130 MiB/s` (TAR.GZ), only `1.32×–1.34×` slower than stdlib, with `0.34 MiB` peak memory on ZIP (matching `zipfile`'s `0.30 MiB`). Application overhead on large files is negligible (`+3.8 ms`).

2. **Small-file per-member overhead is the primary library bottleneck (`4.4×–4.5×` slower than stdlib).**  
   On 10,000 small files, `archivey.stream_members()` averages `~839 µs/member` on ZIP (vs `191 µs` for `zipfile`) and `~922 µs/member` on TAR.GZ (vs `204 µs` for `tarfile`), while SHA-256 itself is `< 50 ms` (`< 0.6%` of runtime).

3. **Comparison with PR #2053 (`codex/archivey-workload-performance`).**  
   PR #2053 caches repeated DOS timestamps/attributes and defers CRC byte conversion, cutting 25k-file ZIP *listing* time by ~20% (`432 ms -> 344 ms`) and listing memory by ~19%, but full small-file *hashing* was ~2% slower (`1,844 ms -> 1,882 ms`). Our measurements confirm that for inventory/hashing applications, the dominant cost is **per-member stream setup, validation, and teardown inside `stream_members()`**, not central-directory listing.

4. **`stream_members()` is a major API win on solid archives.**  
   On a 500-file solid 7z archive, `stream_members()` is **4.24× faster** (`334 ms` vs `1,416 ms`) and uses **2.9× less memory** (`2.39 MiB` vs `6.95 MiB`) than iterating `reader.members()` with `reader.open()`.

5. **Application-side cost is separable and clear.**  
   On 10k files, `archive-inventory` adds `~3.8 s` building dataclasses and `~3.3–4.0 s` in `json.dumps(indent=2)` (peaking at `85–90 MiB` because `to_dict()` materializes all 10k nested dicts in memory). For 100k-file collections, streaming NDJSON output (after reconciliation) would remove the application's JSON peak memory without changing Archivey.

6. **Recursive scanning pays a second-pass penalty on plain files.**  
   Because `stream_members()` yields forward-only streams and locks the reader, `--recursive` must re-open each regular file via `reader.open(member)` + `detect_format()` after the pass. A lightweight prefix-sniffing helper on the first 4 KiB already read during hashing would skip non-archives without a second open.
