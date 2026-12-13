# Archivey 0.6.0 Public API Findings

Each finding below follows the 9-point evidence format from the evaluation brief. All findings were encountered while building `examples/archive-inventory` against PyPI `archivey==0.6.0`.

---

## Finding 1: Provisional `ArchiveMember` fields mutate in place during `stream_members()` (especially on `pipe=True`)

1. **Goal**: Build a single-pass inventory that records `member_type`, `is_current`, `size`, `hashes`, `verified`, and observed SHA-256 for every entry, producing equivalent inventories for seekable and piped sources.
2. **Expected API**: Either immutable settled members, or a distinct type for provisional pipe entries that prevents reading unsettled fields like `is_file` and `is_current`.
3. **Initial code**: Deferred constructing `EntryRecord` until after `stream_members()` finished, *but* checked `if not member.is_file:` inside the `stream_members()` loop to decide whether to hash `stream`, and iterated `pending` instead of reconciling against `reader.members_report()`.
4. **What happened (reproduced)**:
   - On a piped ZIP symlink, `member.is_file` was `True` during `stream_members()`, so `scanner.py` hashed the symlink target bytes (`b"target.txt"`). After the pass, Archivey updated `member.type` to `SYMLINK`, and our code emitted a `symlink` entry with `read_status="ok"` and a SHA-256 hash—diverging from seekable ZIP (`read_status="not_applicable"`, `sha256=None`).
   - On a piped TAR with duplicate names, both occurrences had `is_current=True, member_state_final=False` during the loop; occurrence 0 flipped to `is_current=False` only after loop exit.
   - On a piped data-descriptor ZIP (flag bit 3), `member.size` was `None` and `member.hashes` was `{}` before `stream.read()`, mutating to `2100` and `{CRC32: ...}` only after reading to EOF.
   - On `TAR.GZ`, `member.verified` rose from `LENGTH` to `CHECKSUM` only after the entire gzip stream finished.
5. **How caught**: Duplicate TAR and data-descriptor ZIP were caught by reading the `member_state_final` docstring and writing demanding tests; the piped ZIP symlink bug **survived our entire initial implementation and demanding suite** until we checked PR #2055's symlink fixture and reproduced it on our own `scanner.py`.
6. **Correct implementation**: Hash any yielded stream during `stream_members()`, store results keyed by `member.member_id`, call `reader.members_report()` after the pass, and discard provisional hashes if the settled `member.is_file` is `False`.
7. **Application code required**: ~50 lines of deferred staging (`_PendingEntry`), `pending_by_id` reconciliation, and post-pass finalization.
8. **Suggested Archivey change**: Separate `open_pipe()` returning a reader whose pass yields `ProvisionalMember` (exposing only `member_id`, `observed_name`, `observed_size`—not `is_file` or `is_current`).
9. **Costs**: Additive API (zero breaking change while `pipe=True` is deprecated); zero runtime memory/pass overhead; prevents an entire class of silent bugs statically and at runtime.

---

## Finding 2: `ARCHIVE_INTEGRITY_CODES` mixes physical truncation with naming/extension advisories

1. **Goal**: Refuse to mark an archive inventory `complete=True` (or two archives `equivalent=True`) when physical truncation or structural damage occurred, even if Archivey emitted a diagnostic instead of raising.
2. **Expected API**: A reader/report integrity verdict (`CLEAN` / `SUSPECT` / `DAMAGED`), or a `DiagnosticCode` set containing only physical integrity/truncation codes.
3. **Initial code**: First checked only `report.error` and exceptions; then checked `code in archivey.diagnostics.ARCHIVE_INTEGRITY_CODES`.
4. **What happened (reproduced)**:
   - Without checking diagnostics, a TAR cut cleanly between two entries (`first.txt`, `second.txt`) emitted `archive_eof_marker_missing` with `error=None`, and `archive-inventory` silently reported `complete=True`.
   - With `ARCHIVE_INTEGRITY_CODES`, a completely valid empty TAR (`tarfile.open("empty.tar", "w")`) failed `complete=True` because Archivey emits `extension_format_unconfirmed` (which is inside `ARCHIVE_INTEGRITY_CODES`, alongside `member_name_normalized`, `member_name_bidi_control`, and `member_timestamp_invalid`).
5. **How caught**: Cut-TAR bug survived our initial implementation until testing PR #2055's reproduction; `ARCHIVE_INTEGRITY_CODES` false-positive was caught immediately by our `test_empty_zip_and_empty_tar` test.
6. **Correct implementation**: Hand-picked a 6-code subset (`archive_eof_marker_missing`, `archive_structure_inconsistent`, `archive_unlisted_data`, `member_header_damaged`, `member_header_record_skipped`, `scan_entry_vanished`).
7. **Application code required**: ~15 lines of brittle string-matched diagnostic code filtering that will drift as Archivey adds new codes.
8. **Suggested Archivey change**: Provide a first-class `IntegrityAssessment` (`CLEAN` / `SUSPECT` / `DAMAGED` / `INDETERMINATE`) on readers/reports, and split physical-damage codes from advisory/naming codes.
9. **Costs**: Low complexity, zero performance overhead, eliminates every caller hand-picking `DiagnosticCode` subsets.

---

## Finding 3: Non-UTF-8 member names contain lone UTF-16 surrogates (`surrogateescape`) that crash UTF-8 JSON

1. **Goal**: Serialize every archive inventory to valid UTF-8 JSON without crashing on legacy or malformed filenames.
2. **Expected API**: Either valid Unicode scalar strings in `member.name` (with raw bytes in `raw_name`), or a documented public helper to produce UTF-8-safe display strings.
3. **Initial code**: Passed `member.name` directly into `EntryRecord` and serialized via `json.dumps(..., ensure_ascii=False)` + UTF-8 file write.
4. **What happened (reproduced)**: On a USTAR archive with a raw Latin-1 byte (`caf\xe9.txt`), Archivey set `member.name = 'caf\udce9.txt'` (`name_encoding='surrogateescape'`). Writing the JSON as UTF-8 crashed with `UnicodeEncodeError: 'utf-8' codec can't encode character '\udce9': surrogates not allowed`.
5. **How caught**: Survived ordinary tests and strict `mypy`; caught only by our demanding non-UTF-8 TAR fixture.
6. **Correct implementation**: Added `_sanitize_text()` replacing lone surrogates with U+FFFD on all string fields (`name`, `link_target`, `uname`, `gname`, `comment`, error/diagnostic messages) while preserving lossless bytes in `raw_name_b64`.
7. **Application code required**: ~12 lines plus defensive wrapping on 10 field sites.
8. **Suggested Archivey change**: Document the `surrogateescape` UTF-8/JSON hazard prominently on `ArchiveMember.name` and expose a `safe_name` / `display_name` helper (or `archivey.diagnostics.format_path_name` if intended for this) so JSON/logging consumers don't crash.
9. **Costs**: Trivial helper; preserves lossless `surrogateescape` round-tripping on POSIX filesystems while protecting JSON/terminal consumers.

---

## Finding 4: `str(ArchiveyError)` appends machine-specific paths; `MissingComponent` lacks a clean `str()`

1. **Goal**: Emit deterministic JSON error records that are byte-identical regardless of where the file sits on disk, and readable `missing_components` lists when optional dependencies are absent.
2. **Expected API**: `str(exc)` or a clearly documented `.message` field free of machine paths; `str(missing_component)` returning a readable label.
3. **Initial code**: Used `str(exc)` and `str(m)` for `PackageNotInstalledError.missing`.
4. **What happened (reproduced)**:
   - `str(exc)` appended `(archive='/tmp/pytest-.../garbage.bin', format=...)`, breaking JSON determinism across directories.
   - `str(m)` dumped `MissingComponent(name=<OptionalLibrary.CRYPTOGRAPHY: 'cryptography'>, install_hint='pip install archivey[recommended]', ...)`.
5. **How caught**: Caught by our encrypted-7z test (without `cryptography` installed) and our cross-path determinism test.
6. **Correct implementation**: Used `exc.message` for `ArchiveyError`, and formatted `m.name.value` (handling `OptionalLibrary | str`!) + `m.install_hint`.
7. **Application code required**: ~15 lines.
8. **Suggested Archivey change**: Document `exc.message` vs `str(exc)` in the `ArchiveyError` docstring, and add a clean `__str__` to `MissingComponent`.
9. **Costs**: Negligible; backward-compatible (unless tests assert on `str(MissingComponent)` repr).

---

## Finding 5: Nested archive traversal requires ~45 lines of careful stream/seek/error plumbing

1. **Goal**: Optionally scan nested archives (`--recursive --max-depth N`) while distinguishing ordinary files from recognized-but-unreadable nested archives.
2. **Expected API**: A context manager like `with reader.open_nested(member) as child:` that owns the backing stream, wires `parent=reader`, and separates "not an archive" from real errors.
3. **Initial code**: Opened `reader` with `seekable_members=True` (only when `depth < max_depth`), finished `stream_members()` to release the reader lock, then for each non-empty file called `parent_reader.open(member)`, ran `detect_format(child_stream)` catching only `FormatDetectionError`, called `child_stream.seek(0)`, and called `open_archive(child_stream, parent=parent_reader, ...)`.
4. **What happened (observation)**: Works cleanly once wired right, and `ArchiveReader.open(member)` correctly distinguishes duplicate nested archive occurrences! However:
   - `stream_members()` yields non-seekable streams even when `seekable_members=True`, AND holds an exclusive lock on the reader, forcing a **second pass** over every regular file in the outer archive when `recursive=True`.
   - Catching `OpenError` would silently swallow `StreamNotSeekableError` alongside `FormatDetectionError`; callers must know to catch only `FormatDetectionError`.
5. **How caught**: Caught during design by reading `open_archive` and `stream_members` docstrings.
6. **Correct implementation**: 45-line `_try_scan_nested()` helper.
7. **Application code required**: ~45 lines.
8. **Suggested Archivey change**: Add `reader.open_nested(member)` context manager (with `parent=` wiring and stream ownership), and consider a fast prefix-sniffing check so recursive scanners don't re-open every plain `.txt`/`.py` file.
9. **Costs**: Small additive API; avoids a whole class of premature-close and swallowed-`StreamNotSeekableError` bugs.

---

## Finding 6: `verified` / `verifiable` are marked `Experimental` despite being essential for archival tools

1. **Goal**: Distinguish "our tool computed SHA-256 of the bytes it read" from "Archivey verified the archive's own checksum (ZIP CRC-32, 7z folder CRC, gzip trailer CRC)".
2. **Expected API**: Stable public properties on `ArchiveMember` / `ArchiveStream`.
3. **What happened (observation)**: `member.verified` and `member.verifiable` (and `Verification` enum) work remarkably well—including rising to `CHECKSUM` on solid 7z and `TAR.GZ` once the full pass completes—but carry `Experimental: any release, a patch included, may change or remove this property`.
4. **Suggested Archivey change**: Stabilize `verified`, `verifiable`, and `Verification` before 1.0.

---

## Finding 7: Scattered type exports & minor enum inconsistencies

- **Submodule hunting**: `ForwardArchiveReader` and `ArchiveReader` are top-level in `archivey`, while `MemberPass` and `ArchiveStream` are only in `archivey.reader`, `FormatInfo` in `archivey.detection`, `CostReceipt`/`StreamCapability` in `archivey.cost`, and `MemberListReport`/`DiagnosticSummary` in `archivey.diagnostics` (`archivey.DiagnosticSummary` emits a `DeprecationWarning`).
- **`CreateSystem` is an `IntEnum`** (so `.value` is `int`, unlike `ContainerFormat`/`StreamFormat`/`MemberType`/`HashAlgorithm` whose `.value` is `str`), caught immediately by `mypy --strict`.
- **`MissingComponent.name`** is `OptionalLibrary | str`, caught immediately by `mypy --strict`.

---

## What works particularly well (preserve for 1.0)

- **Unified `open_archive()` + `stream_members()`**: One 30-line loop transparently handled directories, ZIP, TAR, TAR.GZ, TAR.BZ2, TAR.XZ, 7z (normal and solid), and single-file `.gz`/`.bz2`/`.xz` streams.
- **Solid 7z streaming**: `stream_members()` gave a `4.24×` speedup over `reader.open()` with bounded memory (`2.39 MiB`).
- **Per-member error isolation**: A corrupted CRC-32 member or encrypted ZIP member raised on `stream.read()` without aborting the rest of the archive, making partial-result preservation natural.
- **`ArchiveReader.open(member)` identity**: Passing an `ArchiveMember` object opens the exact duplicate occurrence (verified with two `inner.zip` entries containing different payloads).
- **`CostReceipt` orthogonality**: Separating `listing_cost`, `access_cost`, and `stream_capability` made reporting archive access characteristics clean and accurate.
- **Strict type annotations**: `mypy --strict` caught `CreateSystem` being `IntEnum` and `MissingComponent.name` being `OptionalLibrary | str` immediately before runtime.
- **`parent=` nested accounting**: Passing `parent=parent_reader` worked seamlessly across multi-level nesting (`ZIP -> TAR.GZ -> ZIP`).
