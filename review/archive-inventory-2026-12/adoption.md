# Adoption Assessment: `archive-inventory`

## Who would actually use it

1. **Backup and archival maintainers**: Verifying that a `.tar.gz` or `.7z` backup migrated from an older `.zip` contains the exact same files—without unpacking gigabytes to disk—and storing deterministic JSON manifests alongside backups.
2. **Release engineers and security/compliance teams**: Diffing two software releases or Python wheels/sdists across packaging formats (`compare v1.zip v2.tar.gz`), including renamed files and nested archives, with machine-readable JSON and CI-friendly exit codes (`0`/`1`/`2`/`3`).
3. **Data engineers**: Hashing and inventorying compressed dataset tarballs directly from download pipes (`curl ... | archive-inventory scan - --json`) without double disk space.

## Existing tools and how `archive-inventory` differs

- **`diffoscope`**: Deep, recursive binary/source diffing (fantastic for reproducible builds), but heavy (many system dependencies), slow on large collections, and oriented toward human diff output rather than deterministic JSON manifests or saved-inventory comparison.
- **`zipinfo` / `tar -tvf` / `7z l` + custom shell scripts**: Format-specific output formats, no cross-format normalization (explicit vs. implicit directories, root `.`, timestamp precision), no built-in SHA-256 content hashing without extraction, and easy to silently ignore truncation or partial read failures.
- **Python `zipfile` + `tarfile` scripts**: Cannot read 7z/RAR/single-file streams without pulling in several inconsistent third-party libraries, and lack Archivey's unified `stream_members()`, solid-archive streaming, per-member error isolation, and archive-checksum verification.

## What `archive-inventory` demonstrates about Archivey

- **Zero-dependency core**: `archive-inventory` has only one runtime dependency (`archivey>=0.6.0`), yet transparently inventories local directories, ZIP, TAR, TAR.GZ, TAR.BZ2, TAR.XZ, 7z (including solid 7z), and `.gz`/`.bz2`/`.xz` single-file streams.
- **Honesty under failure**: Demonstrates Archivey's per-member error isolation, `verified`/`verifiable` checksum tracking, and diagnostic reporting—features standard library tools make painful to assemble.

## Packaging recommendation

**Keep in `examples/archive-inventory` first; revisit standalone PyPI publication after Archivey 1.0.**

- **Why not bake into Archivey's built-in CLI**: Archivey's CLI (`list|test|extract|info`) should stay lean and low-level. Comparison semantics (implicit directories, rename matching, timestamp tolerance, versioned inventory JSON schema) belong in an application layer.
- **Why not publish to PyPI immediately**: Publishing a standalone package creates a second release/support surface before Archivey's 1.0 API (`open_pipe`, `IntegrityAssessment`, stabilized `verified`) settles. As a self-contained `examples/archive-inventory` package, it is immediately runnable, easy to extract into its own repository later, and directly useful in Archivey's docs and demos.

## Compelling five-minute demonstration

1. Create or pick a directory tree, package it as `backup.zip` and `backup.tar.gz`.
2. Run `archive-inventory compare backup.zip backup.tar.gz` -> exits `0` (`equivalent=True`), showing cross-format normalization (ignoring compression, timestamps, and root `.`).
3. Modify one file, rename another, and repackage as `backup-v2.7z`; run `archive-inventory scan backup.zip -o v1.json` then `archive-inventory compare v1.json backup-v2.7z` -> exits `1`, cleanly showing `content_changed` and `renamed` without extracting either archive.
4. Corrupt one byte in a ZIP member and run `archive-inventory scan broken.zip` -> exits `2` (`partial`), preserving hashes of all undamaged files while refusing to report equivalence.
5. Pipe a ZIP through stdin: `cat backup.zip | archive-inventory scan - --json` -> produces the same logical inventory without touching disk.
