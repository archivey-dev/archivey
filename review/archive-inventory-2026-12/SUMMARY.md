# Archive Inventory Evaluation — Summary

**Evaluated version:** `archivey==0.6.0` (installed from PyPI in an isolated `.venv`)  
**Application:** `examples/archive-inventory` (standalone Python CLI, zero extra runtime dependencies, 31 tests, strict `mypy` and `ruff` clean)  
**Method:** Built the first working implementation (`97546d6`) strictly as an external consumer using only public signatures, docstrings, and PyPI `0.6.0`, before running demanding oracle tests, performance benchmarks, and finally comparing against PR #2055 and PR #2053.

---

## Five most important findings about Archivey

1. **Provisional member state during `stream_members()` causes silent misclassifications on pipes (reproduced).**  
   During a `pipe=True` pass, `ArchiveMember` yields mutable objects whose `type`, `is_current`, `size`, `hashes`, and `verified` change in place later. In our own independent implementation—even *after* deferring entry construction until after `stream_members()`—a piped ZIP symlink arrived with `is_file=True`, was hashed as a regular file, and was emitted as a `symlink` carrying a spurious SHA-256 of its target path. Fixing this required reconciling against `reader.members_report()` keyed by `member_id` and discarding provisional hashes for settled non-files.

2. **Physical truncation vs. advisory diagnostics cannot be separated using `ARCHIVE_INTEGRITY_CODES` (reproduced).**  
   A TAR archive cut cleanly between entries (missing its EOF zero blocks) raises no exception and sets `members_report().error = None`, emitting only `archive_eof_marker_missing`. Our first implementation reported it `complete=True` and would claim it `equivalent=True` to a smaller archive. When we checked `ARCHIVE_INTEGRITY_CODES` to catch this, a completely valid empty TAR failed because `ARCHIVE_INTEGRITY_CODES` mixes physical truncation codes with `extension_format_unconfirmed` and naming advisories (`member_name_normalized`, `member_timestamp_invalid`). Every consumer must currently hand-pick its own subset of `DiagnosticCode` values.

3. **Non-UTF-8 member names carry lone UTF-16 surrogates (`surrogateescape`) that crash UTF-8 JSON output (reproduced).**  
   Archivey decodes non-UTF-8 TAR headers with `surrogateescape` (e.g. `'caf\udce9.txt'`). `json.dumps(..., ensure_ascii=False)` succeeds, then `.encode("utf-8")` / `Path.write_text(..., encoding="utf-8")` / `print()` crashes with `UnicodeEncodeError: surrogates not allowed`. This survived all ordinary tests and strict `mypy`, surfacing only on a raw Latin-1 USTAR fixture.

4. **`str(ArchiveyError)` embeds absolute filesystem paths, and `MissingComponent` lacks a clean display form (reproduced).**  
   `str(exc)` appends `(archive='/tmp/.../file.bin', format=...)`, breaking deterministic JSON inventories across machines and directories. Using `exc.message` fixes it, but nothing in the exception's top-level signature or common Python idioms warns callers away from `str(exc)`. Similarly, `PackageNotInstalledError.missing` items print as raw dataclass reprs under `str()`.

5. **Per-member overhead dominates small-file workloads (4.4×–4.5× slower than stdlib), while large-file streaming and solid 7z are strong (measured).**  
   On 4 × 16 MiB (64 MiB) files, `archivey.stream_members()` is within **1.32×–1.34×** of stdlib `zipfile`/`tarfile` with bounded memory (`0.34 MiB` on ZIP). On solid 7z (500 files), `stream_members()` is **4.24× faster** than `reader.open()` (`334 ms` vs `1,416 ms`). On 10,000 small files, however, `stream_members()` takes **8,389 ms** on ZIP vs `zipfile`'s **1,912 ms** (`4.39×`), and **9,224 ms** on TAR.GZ vs `tarfile`'s **2,038 ms** (`4.53×`), where SHA-256 itself is `< 50 ms`.

---

## Three highest-value improvements before 1.0

1. **Add a single-call integrity assessment (`CLEAN` / `SUSPECT` / `DAMAGED` / `INDETERMINATE`) and stabilize `verified`/`verifiable` (currently marked `Experimental`).**  
   Eliminates hand-picked `DiagnosticCode` lists, catches cleanly-cut TARs without false-flagging valid empty TARs, and lets archival/backup tools rely on archive-checksum verification without depending on an experimental property.
2. **Separate the pipe opener (`open_pipe()`) with a distinct `ProvisionalMember` type for pipe passes.**  
   Our executable adapter (`examples/api_prototypes.py`) confirms that removing `is_file`, `is_link`, `is_current`, and `mode` from the yielded pipe object catches the exact piped-ZIP-symlink and duplicate-current bugs statically (under `mypy`) and at runtime on the simplest fixture—with zero extra passes or memory.
3. **Add a context-managed nested helper (`reader.open_nested(member)`) and reduce per-member `stream_members()` overhead.**  
   `open_nested()` removes ~40 lines of error-prone stream ownership, `seek(0)`, `parent=`, and `FormatDetectionError` vs `StreamNotSeekableError` plumbing. On performance, reducing per-member stream setup/teardown cost in `stream_members()` will deliver far greater end-to-end gains for inventory/hashing workloads than central-directory listing caches alone (PR #2053 saved 20% on listing but was 2% slower on full small-file hashing).

---

## Previously proposed API changes to deprioritize or refine

- **Deprioritize raising on access to provisional fields of `ArchiveMember` (PR #2055 `streaming.md` Alternative 1).**  
  Our application shows why: an inventory tool *needs* `member.name`, `member.size`, and `member.member_id` while iterating, and raising dynamically on `member.is_file` gives no static type-checker feedback. A distinct `ProvisionalMember` type (Alternative 2) is strictly better.
- **Deprioritize a library-wide recursive walker (`walk_nested`) before 1.0.**  
  Different applications want very different recursion policies (depth limits, byte budgets, whether to hash outer archives, whether to stage pipes, how to represent `container_path`). A small `open_nested(member)` primitive is high-value; a full walker is premature.
- **Refine `ARCHIVE_INTEGRITY_CODES` rather than expanding it.**  
  Grouping `extension_format_unconfirmed` and `member_name_normalized` with `archive_eof_marker_missing` makes the constant unsafe as a completeness check. Split physical-integrity codes from advisory/naming codes.

---

## Concise performance assessment

- **Large files (64 MiB):** Fast and memory-bounded (`159 MiB/s` ZIP, `130 MiB/s` TAR.GZ; `1.32×–1.34×` of stdlib; `0.34 MiB` peak memory on ZIP).
- **Solid 7z (500 files):** `stream_members()` (`334 ms`, `2.39 MiB`) is `4.24×` faster than `reader.open()` (`1,416 ms`).
- **10,000 small files:** Per-member stream overhead is the clear bottleneck (`~839 µs/member` on ZIP vs `191 µs` for `zipfile`; `~922 µs/member` on TAR.GZ vs `204 µs` for `tarfile`). Application JSON formatting (`json.dumps(indent=2)` on 10k entries) adds another `3.3–4.0 s` and `85–90 MiB` peak memory in `archive-inventory`, which is purely application-side and easily reduced with streaming NDJSON.
- **Nested recursion:** Re-opening every regular file via `reader.open(member)` + `detect_format()` forces a second pass on non-archive files. A prefix-sniffing helper would avoid unnecessary re-opens.

---

## Is `archive-inventory` useful enough to publish?

**Yes — as a flagship example app first, with a clear path to a standalone package.**  
Cross-format, no-extraction, completeness-honest comparison (`compare old.zip new.tar.gz`, `compare backup.json live.7z`, `cat backup.zip | archive-inventory scan -`) is genuinely painful to build with Python's standard library alone (`zipfile` + `tarfile` + external 7z/RAR tools + manual normalization + pipe handling). Keeping it in `examples/archive-inventory` initially avoids premature maintenance burden while serving as a compelling 5-minute demonstration of Archivey's unified API.

---

## Remaining limitations and untested assumptions

- **RAR & optional backends:** `unrar` and `cryptography` were not installed in the isolated evaluation `.venv` (testing missing-dependency reporting on AES 7z, and ZipCrypto on ZIP, rather than RAR5/AES decryption throughput).
- **100,000-file scale:** Benchmarked up to 10,000 small files; 100,000-file memory and streaming NDJSON output were not benchmarked.
- **Windows / macOS quirks:** Developed and tested on Linux; Windows-illegal paths and NTFS junctions were not exercised on Windows.
- **Direct PR #2053 execution:** Compared against PR #2053's published benchmark numbers rather than installing PR #2053 into the isolated venv, since PR #2053 targets listing memory and explicitly reported no speedup (+2% time) on full small-file hashing.
