# Archivey — Project Context

> Background for the changes in `openspec/changes/`. What archivey promises is on the
> handbook pages (`dev-docs/formats/README.md` lists them), in the user docs (`docs/`)
> and in the tests. Decision rationales are under `dev-docs/decisions/`, and old prose
> (`SPEC` / `ARCHITECTURE` / `COMPARISON`) under `dev-docs/history/`.

## What this is

Archivey is a Python library for reading, streaming, and safely extracting
archives through a single, uniformly-typed interface. Archives (ZIP, TAR, 7z, RAR),
disk images (ISO, DMG, SquashFS), packages (deb, RPM, macOS `.pkg`), single compressed
files and plain directories all open as the same reader. `docs/formats.md` has the full
list, with what each format needs installed.

## Design authority

When a format quirk cannot be cleanly mapped to the unified model, the library
surfaces the inconsistency as an explicit, documented field value (`None` or an
`Unknown` sentinel) — never as a silent guess, default, or exception.

## OpenSpec authoring

A change has a proposal, a design, tasks and a one-minute brief, and no specs: the
default schema is `plan` (`openspec/config.yaml`, `openspec/schemas/plan/README.md`).
The pull request that ships the work edits the handbook page, the user docs and the
tests. `design.md` is where hard technical work lives: investigations, rejected
alternatives and module layout. A short stub is enough for a trivial change.
`CONTRIBUTING.md` §"OpenSpec changes" has the commands.

## Target environment

| Item | Constraint |
|------|------------|
| Python version | 3.11+ |
| Core dependencies | None (stdlib only) |
| Optional extras | `[recommended]`, `[seekable]`, `[free-threaded]` and `[all]`, named for what they add, not for a format (member codecs are shared across containers), plus `[bzip3]`, whose library is in none of them. Compressed RAR data needs an outside program, `unrar` or `unar`, which no extra can supply (see `dev-docs/topics/packaging.md`) |
| OS support | Linux, macOS, Windows |
| Thread safety | One thread at a time by default. A reader opened with `concurrent_operations=True` takes member opens and reads from many threads; a pass over the archive still has the reader to itself, and `close()` never waits for another thread (see `dev-docs/topics/concurrency.md`). CI runs the concurrency tests on free-threaded CPython |
| Concurrency model | Synchronous API only (async is deferred, ADR 0005) |

## Where the specs went

Until December 2026 the contract was a set of spec files, one folder for each name
below. Older documents, archived changes and reviews still use the names. Each now means
the Guarantees (or Rules) of these pages in `dev-docs/topics/`, and git has the old
text.

| Old name | Pages |
|----------|-------|
| `archive-reading` | `reading-members.md`, `passwords.md`, `volumes.md`, `nested-archives.md`, `limits.md`, `salvage.md`, `member-model.md` §2 (guessed names) |
| `archive-data-model` | `member-model.md` |
| `access-mode-and-cost` | `access-modes.md` |
| `safe-extraction` | `extraction.md` |
| `format-detection`, `detection-cost` | `detection.md`, `prefixed-archives.md` |
| `backend-registry`, `format-manifest` | `format-support.md`, `plugin-packages.md` |
| `format-plugins` | `plugin-interface.md` |
| `compressed-streams`, `seekable-decompressor-streams` | `member-streams.md`, `seeking.md`, `verification.md`, `process-isolation.md` |
| `reader-concurrency` | `concurrency.md` |
| `diagnostics` | `diagnostics.md` |
| `error-handling` | `errors.md` |
| `logging` | `logging.md` |
| `fsspec-integration` | `remote-archives.md` |
| `cli` | `cli.md` |
| `packaging-and-extras` | `packaging.md` |
| `testing-contract` | `testing.md` |
| `documentation` | `docs-site.md` |
| `format-<name>` | `dev-docs/formats/<name>.md`; `format-single-file-compressors` is `single-file.md` and the page of each codec |

**7z and RAR are read by archivey's own parsers**, not by `py7zr` or `rarfile`, which
serve only as test oracles (`dev-docs/topics/testing.md`). 7z reading needs nothing
beyond the standard library for the common codecs; PPMd, Deflate64 and AES come from the
`[recommended]` extra. RAR headers are parsed natively and the outside program decodes
only the compressed data. ADRs 0001 and 0002 have the reasons.

## Deferred / out of scope (v1)

These are **decided** deferrals (a conscious "not for v1"):

- In-place archive modification (append/update).
- Encryption write for 7z/RAR.
- Native sparse-file extraction (detected and flagged, extracted dense).
- NTFS junction recreation on non-Windows.
- Async API.

Multi-volume **joining** is **no longer deferred**: a split set reads as one logical
archive (RAR volume stitching; 7z volume concatenation). See
`dev-docs/topics/volumes.md`, and the RAR and 7z handbook pages.

For looser, speculative "might do later" ideas see `dev-docs/IDEAS.md`.
