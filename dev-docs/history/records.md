# What left the tree

Some finished work is no longer in the repository's files, only in its git history. This
page says what that is and where to read it. Nothing here is needed to change the library.

**Where:** commit [`c8dfe5be`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e)
of `main` (2027-01-01) has all of it. Links in this repository to a file that left go to
that commit. To run one of the scripts, check that commit out, because they import the
library as it was then:

```bash
git worktree add ../archivey-records c8dfe5be
```

## Investigation scripts

What each of these found is on a page in
[`dev-docs/investigations/`](../investigations/README.md), or in the archived design that
the row links.

| Under `scripts/investigations/` | What it was for |
| --- | --- |
| `codec_libraries/` | [cramjam and unpackio compared with archivey's codecs](../investigations/codec-libraries-cramjam-unpackio.md) |
| `snappy_compress_utils/`, `snappy_framing/` | [Snappy packages](../investigations/codec-libraries-snappy-compress-utils.md) and [who does the `.sz` framing](../investigations/snappy-framing-backends.md) |
| `lzo_compress_utils/` | [compress-utils or python-lzo](../investigations/lzo-compress-utils-vs-python-lzo.md) |
| `lzfse_package/` | [The `lzfse` package](../investigations/lzfse-package.md) |
| `libarchive_accelerator/` | [libarchive as an accelerator](../investigations/libarchive-accelerator.md) |
| `dual_accelerator_repro.py`, `macos_accelerator_debug.py` | [The rapidgzip crashes on macOS](../investigations/rapidgzip-upstream-report.md) |
| `dmg_corpus.py` | The DMG reader compared with 7-Zip on downloaded disk images ([design][dmg]) |
| `exploration/brotli_block_chain_survey.py` | [Brotli block shapes](../investigations/brotli-uncompressed-block-runs.md) |
| `exploration/rar_synthetic_probe.py` | Whether `unrar` reads a small RAR built around one member ([design][rar]) |
| `exploration/zipcrypto_codec_rejection.py` | How fast codecs refuse data decrypted with a wrong ZipCrypto password ([design][zip]) |
| `exploration/zipcrypto_compressibility_probe.py` | The limit for a test that guessed whether stored data was decrypted correctly; the test was dropped ([design][zip]) |

The scripts that stayed are run by a workflow or by tests, or are still the way to
measure something the handbook or the code quotes.

## Design documents and reviews

| Folder | What it holds |
| --- | --- |
| [`openspec/changes/archive/`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive) | The proposal, design and task list of each larger change up to December 2026: 274 folders, each named by its date and subject |
| [`review/archive/`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/review/archive) | The findings of 24 finished reviews; start at a review's `SUMMARY.md` |

**How to follow a citation.** Comments, tests and handbook pages still cite these files by
path, such as `openspec/changes/archive/2026-12-06-salvage-mode/design.md`. A path that
starts with `openspec/changes/archive/` or `review/archive/` is a path at `c8dfe5be`:

```bash
git show c8dfe5be:openspec/changes/archive/2026-12-06-salvage-mode/design.md
git grep -n "follow-size" c8dfe5be -- openspec review   # search them all
```

The old files are background. A rule that holds today, and the reason for it, is on the handbook
page of its format or topic ([`formats/`](../formats/README.md) lists them all). If the
two differ, the handbook is right.

The tool that made the design documents, OpenSpec, is no longer used.
[`CONTRIBUTING.md`](../../CONTRIBUTING.md#planning-larger-work) says how larger work is
planned now.

Two scripts in those folders made test files that the tests still read, so they moved to
`scripts/fixtures/` instead: `make-dmg-fixtures.sh` and `make_hostile_rar_fixtures.py`.

## Where the specs went

Until December 2026 the contract was a set of spec files, one folder for each name
below. Older documents, archived changes and reviews still use the names. Each now means
the Guarantees (or Rules) of these pages in [`dev-docs/topics/`](../topics/), and git has the
old text.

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

## Later additions

Work that finished after `c8dfe5be`, each with the last commit that has it. None yet.

[dmg]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-11-27-dmg-reader/design.md
[rar]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-11-27-rar-synthetic-archives/design.md
[zip]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-07-11-zip-multipassword-disambiguation/design.md
