# Archivey: Overall Assessment and Next Priorities (2026-12-11)

*Reviewed `main` at `b8d1855` (`0.6.1.dev0`, after `v0.6.0`). Scope: overall project
assessment and top three priorities after the `plugin-platform` split. Security issues
were excluded by request.*

## Overall Assessment

Archivey at `0.6.0` (2,041 PRs, 191,918 lines across 281 files in `src/archivey/`,
301,261 lines across 475 files in `tests/`) is unusually disciplined for a pre-1.0
Python library, with a few clear tensions that matter now that the plugin split is
underway.

### What is working well

- **Contract and data model:** One uniform reader/stream model, explicit `None` and
  sentinels instead of silent guesses, structured diagnostics (`DiagnosticCode` and
  `DiagnosticPolicy`), and an explicit cost/streaming model. These are hard to retrofit,
  and the design holds together.
- **Verification machinery:** Cross-format declarative corpus, oracle cross-checks
  (`py7zr`, `rarfile`, `pycdlib`, `libarchive-c`, `dpp-py`, and `libyal` kept strictly
  in `dev`), Hypothesis property tests, structural benchmark gates on PRs, drift-guarded
  nightly wall benchmarks, and dual type-checking (`pyrefly` and `ty` with `@override`
  enforced).
- **Documentation honesty:** [`docs/how-it-is-built.md`](../docs/how-it-is-built.md),
  [`docs/gotchas.md`](../docs/gotchas.md), [`docs/cheat-sheet.md`](../docs/cheat-sheet.md),
  and `llms.txt` are clear and realistic about trade-offs.
- **Direction of `plugin-platform`:** Splitting non-core formats into separate packages
  and replacing eager imports with a manifest directly solves a real problem. On `main`
  today, `import archivey` loads 235 `archivey.*` modules (356 total, ~2 s cold).

### Where the friction is

- **Core file sprawl:** Splitting out non-core formats trims the edges, but the core
  spine itself has grown into massive single files:
  - `src/archivey/internal/base_reader.py`: 6,496 lines
  - `src/archivey/internal/backends/rar/reader.py`: 6,131 lines
  - `src/archivey/internal/extraction.py`: 5,783 lines
  - `src/archivey/internal/format_adapter.py`: 4,658 lines
  - `src/archivey/internal/backends/zip/reader.py`: 4,426 lines
  - `src/archivey/internal/backends/tar/parser.py` + `reader.py`: 8,006 lines combined
- **Per-member speed on common formats:** Streaming decompression is already near stdlib
  (`gzip_read_all` 1.06×, `tarbz2_read_all_accel_off` 1.11× in
  [`benchmarks/RESULTS.md`](../benchmarks/RESULTS.md)), but per-member and listing paths
  lag badly: `zip_open_list` is **11.05×** `zipfile`, `rar_open_list` is **11.85×**
  `rarfile`, `tar_read_all` is **3.22×** `tarfile`, `zip_extract` is **2.82×**, and
  `zip_read_all` is **2.45×**.
- **Breadth vs. adoption:** The library reads DMG/APFS/HFS+, SquashFS, CAB, LHA, ARJ,
  and ships salvage mode and Rust speedups, yet it still cannot write a ZIP or TAR, has
  no `pathlib`-style `ArchivePath`, and has no `--json` CLI output. Breaking cleanups
  have also landed back-to-back (`0.6.0`, and `plugin-platform` for `0.7.0`);
  [`VISION.md`](../VISION.md) notes that 1.0 needs real external usage first, which
  requires pausing churn and shipping a surface users can standardize on.
- **Unfiled upstream workarounds:** [`dev-docs/known-issues.md`](../dev-docs/known-issues.md)
  carries ~500 lines of workarounds for upstream bugs (`rapidgzip` Bugs 3, 4, and 5;
  PyPy's `rzlib.inflateCopy` leak) where minimal reproductions already exist—and for
  `rapidgzip` Bug 4, the exact C++ fix—but none are filed upstream yet.

## Top 3 Priorities Next

Assuming `plugin-platform` (and the remaining open salvage and speedups tasks) are
wrapping up:

### 1. Cut per-member and listing overhead (lazy `ArchiveMember` + hot-path slimming)

*In [`dev-docs/IDEAS.md`](../dev-docs/IDEAS.md) (§Performance), not started.*

Once `plugin-platform` removes the eager import cost, the 3–12× slowdown on
`zip_open_list`, `rar_open_list`, `tar_open_list`, `tar_read_all`, and `zip_extract`
will be the first flaw any user sees when benchmarking archivey against `zipfile` or
`tarfile`. It also directly hits the founding use case (indexing large archives with
tens of thousands of entries) and per-member memory (~1 KB per 7z member).

- **Why before 1.0:** Making `ArchiveMember` derive expensive or optional fields lazily
  (or keeping compact internal records and materializing `ArchiveMember` fields on
  demand) touches the core data model and reader contract. Doing it before 1.0 avoids
  breaking `ArchiveMember` internals or plugin assumptions later.
- **Scope:** Profile and cut per-member allocation in ZIP, TAR, 7z, and RAR listing and
  streaming, and finish wiring the `archivey-speedups` hook
  ([`openspec/changes/rust-codecs-package/tasks.md`](../openspec/changes/rust-codecs-package/tasks.md)
  §2–3) so pure-Python codecs stop being outliers.

### 2. Ship minimal archive writing: ZIP and (compressed) TAR + streaming conversion

*In [`dev-docs/investigations/archive-writing-design.md`](../dev-docs/investigations/archive-writing-design.md),
currently deferred to post-1.0—worth pulling forward.*

"It can't create or change archives yet" (line 6 of [`README.md`](../README.md)) is the
single biggest adoption blocker for a library aiming to replace `zipfile` and `tarfile`
as the default. Most real Python code that touches archives needs both reading and
writing—creating a `.zip` or `.tar.zst`, repacking, or converting formats.

- **Keep it narrow:** Only `archivey.create()` for **ZIP** (with data-descriptor
  streaming) and **TAR** (plain plus `.gz`, `.bz2`, `.xz`, and `.zst`), `add_file` /
  `add_bytes` / `add_stream` / `add_members(reader)` for bounded-memory conversion, and
  reproducible output (`SOURCE_DATE_EPOCH` and stable ordering). Skip 7z/RAR writing and
  in-place editing.
- **Why before 1.0:** Writing will pressure-test `ArchiveMember`,
  `CompressionAlgorithm`, and the new open format names from `plugin-platform` from the
  other direction. Finding a read-only assumption in the data model *after* 1.0 is
  painful; finding it in `0.7` or `0.8` is cheap.

### 3. Decompose the 4k–6.5k-line core monoliths

*Not in [`dev-docs/IDEAS.md`](../dev-docs/IDEAS.md).*

Splitting non-core formats into separate packages cleans up the boundary, but the five
largest files in `src/archivey/internal/` still total **27,500 lines**
(`base_reader.py`, `backends/rar/reader.py`, `extraction.py`, `format_adapter.py`, and
`backends/zip/reader.py`). In a codebase maintained by one person plus AI agents,
6,000-line modules are a direct tax on every edit, review, and bug hunt: context windows
fill with unrelated code, subtle state interactions hide across thousands of lines, and
helpers get duplicated.

- **Concrete splits:**
  - `extraction.py` → destination planning and name rewriting, collision/overwrite
    handling, link creation, and the extraction loop/reporting.
  - `base_reader.py` → pass/stream orchestration, member indexing and lookup, and
    lifecycle/concurrency state.
  - `format_adapter.py` → split plugin-facing context and hooks from internal adapter
    glue (pairs naturally with finalizing `plugin-platform`).
  - `rar/reader.py` and `zip/reader.py` → separate header/index parsing, multi-volume
    and spanning logic, and member streaming.

## Smaller high-leverage wins

- **`ArchivePath` (`pathlib`-like API)** and **CLI `--json` + uniform `-` stdin:** Both
  are small, self-contained, and make archivey more ergonomic for everyday scripts,
  pipelines, and coding agents.
- **File the ready upstream bug reports** (`rapidgzip` Bug 4 and Bug 5, PyPy's
  `rzlib.inflateCopy` leak) so there is a path to retiring those workarounds instead of
  carrying them indefinitely.
- **Pause new formats after the split and aim for a stable 1.0:** Format breadth is
  already ahead of every pure-Python competitor. Real-world user feedback on a stable
  API is now worth more than format #21.
