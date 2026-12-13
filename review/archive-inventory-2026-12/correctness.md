# Correctness Evaluation

## Snapshot vs. Demanding Test Suite

The first working implementation was committed at `97546d6` after passing all 7 ordinary tests (`tests/test_ordinary.py`), `mypy --strict`, and `ruff`. We then ran 24 demanding tests (`tests/test_demanding.py`) comparing `archive-inventory` against independent oracles (`zip`, `tar`, `7z`, local directories, raw USTAR headers, data-descriptor pipes, truncated archives, corrupted CRCs, encrypted archives, multi-level nesting).

### Mistakes that survived ordinary development (`97546d6`)

| # | Defect | Failure mode | How caught | Fix & regression test |
|---|---|---|---|---|
| 1 | **Piped ZIP symlink hashed as a regular file** | Silent incorrect output (`member_type="symlink"` with `read_status="ok"` and SHA-256 of target path) | Reproducing PR #2055's piped ZIP symlink fixture | Reconcile against `members_report()` by `member_id`; discard provisional hash when settled `not m.is_file`. (`test_piped_zip_symlink_matches_seekable_without_spurious_hash`) |
| 2 | **Cleanly-cut TAR reported `complete=True`** | Silent false-complete & false-equivalent comparison | Reproducing PR #2055's missing-EOF TAR fixture | Check physical completeness diagnostic codes (`archive_eof_marker_missing`, etc.). (`test_tar_cut_cleanly_between_entries_is_not_reported_complete`) |
| 3 | **Lone surrogates in non-UTF-8 TAR names crashed UTF-8 JSON** | Unexpected `UnicodeEncodeError: surrogates not allowed` when writing JSON | Demanding USTAR raw Latin-1 fixture (`caf\xe9.txt`) | Sanitize lone surrogates to U+FFFD for JSON/text while preserving exact bytes in `raw_name_b64`. (`test_non_utf8_tar_member_name_serializes_as_valid_utf8_json`) |
| 4 | **Machine-specific path leaked in `ErrorRecord.message`** | Non-deterministic JSON across directories (`(archive='/tmp/...')`) | Cross-path error determinism test | Use `ArchiveyError.message` instead of `str(exc)`. (`test_error_inventory_json_is_deterministic_across_paths`) |
| 5 | **Implicit root `.` directory in TAR** | False diff (`added=('.',)` comparing `dir` vs `tar -czf .`) | Independent `dir`/`zip`/`tar`/`7z` oracle test | Normalize away root `.` directory in `content` comparison mode while preserving non-root empty directories. (`test_cross_format_directory_zip_tar_7z_oracle`) |
| 6 | **`MissingComponent` dataclass repr in JSON** | Ugly/brittle JSON string in `missing_components` | Encrypted 7z without `cryptography` | Format `m.name.value` (handling `OptionalLibrary | str`) + `m.install_hint`. (`test_encrypted_7z_reports_encryption_and_missing_optional_dep`) |
| 7 | **`ARCHIVE_INTEGRITY_CODES` false-flagged valid empty TAR** | Valid empty TAR marked `partial` due to `extension_format_unconfirmed` | `test_empty_zip_and_empty_tar` immediately after adding `ARCHIVE_INTEGRITY_CODES` check | Filter to physical completeness diagnostic codes only. (`test_empty_zip_and_empty_tar`) |

### Test coverage matrix (31 passing tests)

| Area | Verified cases |
|---|---|
| Formats | Local directory, ZIP, TAR, TAR.GZ, 7z (normal & solid), `.gz`, `.bz2`, `.xz`, Python `.whl` |
| Contents | Empty ZIP/TAR, empty files, empty directories, multi-file trees |
| Identity | Duplicate names in TAR and ZIP across random-access, `streaming=True`, and `pipe=True` |
| Metadata | Missing sizes (single-file `.gz`/`.bz2`/`.xz`, data-descriptor ZIP over pipe), 2s ZIP DOS vs 1s TAR timestamp precision, permissions, non-UTF-8 `surrogateescape` names |
| Links | Symlinks (ZIP, TAR, 7z, piped ZIP) and hardlinks (TAR); link target change detection |
| Sources | Local paths, seekable `BytesIO`, non-seekable `NonSeekableStream` (pipe), explicit `--stage` for 7z over pipe |
| Recovery | Corrupted CRC-32 member preserving good siblings, truncated `.tar.gz` prefix recovery, cleanly-cut TAR missing EOF marker, ZipCrypto encrypted ZIP (none/wrong/right password), AES 7z missing `cryptography` |
| Nesting | 3-level `ZIP -> TAR.GZ -> ZIP`, plain files mixed with archives, `max_depth_reached`, corrupt nested ZIP (`detected_unreadable`), duplicate nested `inner.zip` occurrences |
| Comparison | Cross-format equivalence (`dir == zip == tar.gz == 7z`), added/removed/changed/renamed detection, empty files not falsely paired as renames, incomplete inventory never claims `equivalent` |
| Lifetime | CLI exit codes (`0`/`1`/`2`/`3`), JSON round-trip determinism |
