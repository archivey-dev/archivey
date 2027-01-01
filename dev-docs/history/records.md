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

[dmg]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-11-27-dmg-reader/design.md
[rar]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-11-27-rar-synthetic-archives/design.md
[zip]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-07-11-zip-multipassword-disambiguation/design.md
