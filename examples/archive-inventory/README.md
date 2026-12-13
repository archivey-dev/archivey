# archive-inventory

Inventory and compare archives without extracting them to disk.

`archive-inventory` reads ZIP, TAR (`.tar`, `.tar.gz`, `.tar.bz2`, `.tar.xz`), 7z, RAR, single-file compressed streams, and local directories behind one CLI powered by [Archivey](https://github.com/archivey-dev/archivey). It produces deterministic, versioned JSON inventories and cross-format comparisons that stay honest when an archive is damaged, truncated, encrypted, or incomplete.

## Why use it

- **No extraction required**: Hash every regular file incrementally in 64 KiB chunks without unpacking payloads to a destination directory.
- **Cross-format comparison**: Compare a `.zip` against a `.tar.gz`, a `.7z`, a local directory, or a saved `.json` inventory from an earlier backup.
- **Honest completeness**: Never silently reports two archives as equivalent when a member failed to read, an archive was truncated, or an integrity diagnostic (such as a missing TAR end-of-archive marker) was recorded.
- **Reported vs. observed facts**: Separates what the archive header claims (`reported`) from what reading the bytes proved (`observed`), and distinguishes an independently computed SHA-256 from Archivey's archive-level checksum verification.
- **Explicit pipe and recursion policies**: Reads standard input directly via Archivey's pipe mode when supported, and stages to a temporary file only when you explicitly pass `--stage`.

## Five-minute demo

```bash
# Install in an isolated environment
cd examples/archive-inventory
uv venv && uv pip install -e ".[dev]"

# 1. Scan an archive to readable terminal output
archive-inventory scan release-v1.zip

# 2. Save a deterministic JSON inventory (identical bytes on any machine)
archive-inventory scan release-v1.zip --json --output v1.json

# 3. Compare a saved inventory against a newer release in a different format
archive-inventory compare v1.json release-v2.tar.gz

# 4. Scan directly from stdin without staging to disk
cat release-v1.zip | archive-inventory scan - --json

# 5. Recursively inventory nested archives up to depth 3
archive-inventory scan release-v1.zip --recursive --max-depth 3
```

## CLI reference

### `archive-inventory scan <source>`

- `<source>`: Path to an archive, a directory, or `-` for standard input.
- `--json`: Print deterministic JSON to stdout (progress goes to stderr).
- `--output, -o PATH`: Write deterministic JSON to `PATH`.
- `--view {all,logical}`: Display all duplicate occurrences (`all`, default) or only current members (`logical`). JSON always retains every occurrence.
- `--no-hash`: Skip reading file contents (marks inventory `partial` because file hashes are unavailable).
- `--streaming` / `--pipe`: Force Archivey `streaming=True` or `pipe=True` mode.
- `--stage`: Explicitly stage non-seekable input (such as stdin) to a `SpooledTemporaryFile` so seekable-only formats (like 7z) and `--recursive` work. Without `--stage`, non-seekable input is never copied to disk.
- `--recursive, -r` and `--max-depth N`: Recursively scan nested archives (default depth 3).
- `--password PASSWORD`: Password for encrypted archives.
- `--format FORMAT`: Override format detection.
- `--quiet, -q`: Suppress progress messages on stderr.

### `archive-inventory compare <left> <right>`

Each side may be a live archive, a directory, or a `.json` inventory file.

- `--mode {content,full}`:
  - `content` (default): Compares logical file contents (SHA-256), member types, link targets, and empty directories. Ignores container format, compression, timestamps, permissions, ownership, root `.` directory entries, and non-empty implicit directories.
  - `full`: Also compares metadata (`modified_utc` within `--timestamp-tolerance`, `mode`, `uid`, `gid`, `uname`, `gname`). Fields absent on one side are recorded as unavailable rather than changed by default.
- `--view {logical,all}`: Compare current versions (`logical`, default) or every duplicate occurrence (`all`).
- `--no-renames`: Disable SHA-256 rename detection for non-empty files.
- `--timestamp-tolerance SECONDS`: Tolerance for `modified_utc` in `--mode full` (default `2.0` for ZIP DOS 2-second precision).
- `--json` / `--output PATH`: Emit JSON comparison report.

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Complete scan, or complete comparison with `equivalent=true` |
| `1` | Complete comparison with differences found (`status="different"`) |
| `2` | Partial or incomplete scan, or incomplete/uncertain comparison (`status="incomplete"`) |
| `3` | Fatal error (could not open archive, invalid JSON, bad arguments) |

## Comparison semantics

- **Explicit vs. implicit directories**: In `content` mode, directories that have descendant entries (and root `.` entries common in TAR) are treated as implicit and normalized away. Empty directories are preserved and compared because they cannot be inferred from children.
- **Duplicate members**: JSON inventories always record every occurrence in order, with `is_current` and `is_current_final` populated after the pass completes. `logical` view selects `is_current=true`; `all` view keys occurrences by `(name, per_name_occurrence_index)`.
- **Renames**: Only non-empty regular files (`bytes_read > 0`) with identical observed SHA-256 hashes are paired as renames, so empty files (such as `__init__.py`) are never falsely paired.
- **Incomplete inputs**: If either inventory has `completeness.complete == false`, or any compared file lacks an observed SHA-256, `compare` reports `status="incomplete"`, `equivalent=false`, and exits with code `2`.

## JSON schema (`schema_version: "1.0"`)

Top-level keys:
- `schema_version`: `"1.0"`
- `archive`: Container format, stream format, solidity, encryption, reported member count, and Archivey's `listing_cost`, `access_cost`, and `stream_capability`.
- `completeness`: `status` (`"complete" | "partial" | "error"`), boolean flags (`complete`, `listing_complete`, `all_files_hashed`, `nested_complete`), optional `error`, and `limitations`.
- `summary`: Deterministic aggregate counts and `total_observed_bytes`.
- `entries`: Ordered list of occurrences. Each entry has:
  - `occurrence_index`, `name` (UTF-8 safe), optional `raw_name_b64` (lossless base64 when raw bytes differ from UTF-8), `member_type`, `is_current`, `is_current_final`.
  - `reported`: Header metadata (`size`, `compressed_size`, `modified_utc`, `mode`, `uid`, `gid`, `uname`, `gname`, `link_target`, `link_target_unrecorded`, `is_encrypted`, `is_sparse`, `compression`, `archive_hashes`, `comment`, `create_system`, `windows_attrs`, `name_encoding`).
  - `observed`: Facts from reading bytes (`read_status`, `bytes_read`, `sha256`, `verified`, `verifiable`, `archive_checksum_verified`, `error`).
  - `diagnostics`: Member-scoped diagnostics.
  - Optional `container_path` (list of `{member_name, occurrence_index}` steps for nested entries), `nested_status`, and `nested_inventory`.
- `diagnostics` and `diagnostics_dropped`: Archive-level diagnostics.

Sample outputs generated by `examples/generate_examples.py` are in `examples/`.

## Running tests and benchmarks

```bash
.venv/bin/pytest -v
.venv/bin/mypy src tests
.venv/bin/ruff check src tests examples benchmarks
.venv/bin/python benchmarks/bench.py
```
