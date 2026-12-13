# Evaluation of Proposed API Improvements (PR #2055)

After completing our independent implementation and initial evaluation, we read PR #2055 (`review/agent-api-2026-12/{SUMMARY,brief,streaming,pipe-api,integrity,nested}.md`) and built executable adapters in `examples/archive-inventory/examples/api_prototypes.py` to test the three most consequential proposals directly against our failure cases.

---

## 1. Separate `open_pipe()` + `ProvisionalMember` (PR #2055 `pipe-api.md` & `streaming.md`)

**Verdict: Strongly supported by our evidence.**

- **Demonstrated mistake prevented**: Our own independent `scanner.py`—despite reading `member_state_final` and deferring entry construction until after `stream_members()`—still checked `if not member.is_file:` inside the loop and hashed a piped ZIP symlink's target bytes.
- **How `ProvisionalMember` fixes it**: In `examples/api_prototypes.py`, `ProvisionalMember` exposes only `member_id`, `observed_name`, and `observed_size`. Accessing `entry.is_file` or `entry.is_current` fails **statically** under `mypy --strict` AND raises a descriptive `AttributeError` at runtime on the simplest archive (even a 1-file ZIP with no symlinks!), immediately pointing the developer to reconcile via `reader.members_report()` keyed by `member_id`.
- **Assessment**:
  - Prevents demonstrated mistake: **Yes** (both piped ZIP symlinks and premature `is_current` reads).
  - Improves static typing: **Yes** (`ProvisionalMember` vs `ArchiveMember`).
  - Reduces application complexity: **Neutral to slightly better** (reconciliation is still needed for delayed publication, but the contract is explicit rather than hidden in a docstring).
  - Extra passes/memory/temp storage: **Zero**.
  - Impact on common seekable code: **Zero** (`open_archive(path)` stays unchanged).
- **Challenge to PR #2055**: Deprioritize Alternative 1 from `streaming.md` (raising dynamically on unsettled fields of `ArchiveMember`). An inventory tool needs `member_id` and `observed_name` during the pass, and dynamic exceptions on `ArchiveMember` give no static type-checker protection.

---

## 2. First-class `IntegrityAssessment` (`CLEAN` / `SUSPECT` / `DAMAGED` / `INDETERMINATE`) (PR #2055 `integrity.md`)

**Verdict: Highest-value improvement before 1.0.**

- **Demonstrated mistake prevented**: Our first implementation reported a cleanly-cut TAR (missing EOF zero blocks) as `complete=True`. When we then tried using `ARCHIVE_INTEGRITY_CODES`, a valid empty TAR failed `complete=True` because `ARCHIVE_INTEGRITY_CODES` includes `extension_format_unconfirmed` alongside `archive_eof_marker_missing`.
- **How `IntegrityAssessment` fixes it**: In `examples/api_prototypes.py`, `assess_integrity(reader, report)` returns `CLEAN`, `SUSPECT` (with reasons like `('archive_eof_marker_missing',)`), or `DAMAGED` in one call—no hand-picked `DiagnosticCode` set, no call-order sensitivity (unlike reading `verify_all().diagnostics` after a cached listing).
- **Assessment**:
  - Prevents demonstrated mistake: **Yes** (both false-clean on cut TARs and false-dirty on valid empty TARs).
  - Reduces application complexity: **Yes** (removes brittle code-list maintenance).
  - Extra passes/memory/temp storage: **Zero**.
  - Pair with stabilizing `member.verified` / `member.verifiable` (removing the `Experimental` warning before 1.0).

---

## 3. Context-managed `reader.open_nested(member)` (PR #2055 `nested.md`)

**Verdict: High-value additive helper; do not build a full recursive walker yet.**

- **Friction addressed**: Our `_try_scan_nested()` took ~45 lines to manage stream opening, `FormatDetectionError`-only catching (without swallowing `StreamNotSeekableError`), `stream.seek(0)`, `parent=parent_reader`, and stream closing.
- **How `open_nested()` helps**: In `examples/api_prototypes.py`, `with open_nested(reader, member) as child:` reduces recursive traversal to ~6 lines, guarantees reverse-order cleanup, preserves `parent=` accounting, and lets real errors (`CorruptionError`, `StreamNotSeekableError`, `PackageNotInstalledError`) propagate cleanly while returning `None` only on `FormatDetectionError`.
- **Challenge to PR #2055**: Agree with `nested.md` that a library-wide `walk_nested()` is premature before 1.0, because applications disagree on depth limits, byte budgets, whether to hash outer archives, and how to represent nested paths. However, a small **prefix-sniffing helper** (e.g. "could these first 4 KiB + filename be an archive?") would eliminate the second-pass penalty we measured on recursive scans of archives full of plain files.

---

## 4. Additional gaps found independently (not highlighted in PR #2055)

1. **`surrogateescape` UTF-8/JSON hazard**: Non-UTF-8 TAR names put lone UTF-16 surrogates in `member.name`, crashing UTF-8 JSON writers. Document clearly and provide a UTF-8-safe display helper.
2. **Deterministic error messages**: Document `ArchiveyError.message` vs `str(exc)` (which appends machine paths), and give `MissingComponent` a clean `__str__`.
3. **Per-member `stream_members()` overhead**: 10k-file workloads are `4.4×–4.5×` slower than stdlib; optimizing per-member stream lifecycle matters more for full-archive tools than listing-only caches (PR #2053).
