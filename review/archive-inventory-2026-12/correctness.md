# Correctness and coverage

## Baseline and failures

The first PR commit (5cbeb41e) preserves an independently working ZIP versus
TAR.GZ scan and comparison. The fixtures came from Python's standard library.
The standalone parentless snapshot was `cf1e52c420f37f8b22e8feecda19e5aa724f1133`.
Before that snapshot, an ordinary ZIP exposed the incorrect assumption about
the compression type. The later unusual fixtures established these differences.

| Case | First implementation | Regression outcome |
| --- | --- | --- |
| TAR cut between entries | Silently accepted missing end marker | Keeps hash, marks membership incomplete |
| Explicit versus implicit populated directory | False difference | Content-only match, with empty directories still distinct |
| Unindexed local ZIP record | Silently dropped observation after pipe completed | Keeps forensic row and excludes it from current view |
| Reversed ZIP directory duplicates | Correct by reader identity and late current selection | Both modes choose physically earlier current copy |
| Piped ZIP link and unslashed directory | Correct by late serialization | Final names, modes, link target and regular-file hashes match |
| Cut ZIP pipe index | Could describe a provisional local record as a file | Keeps observation and byte count with unknown membership and no file SHA |
| Catching format detection on empty inputs | Unnamed TAR refused and empty TAR.GZ looked like raw gzip | Explicit format hint disambiguates |
| Gzip trailer checksum failure | Loop marked incomplete | A recovered hash and incomplete integrity stay visible together |

## Independent comparisons

The app tests build ZIP, plain TAR, TAR.GZ, BZIP2 and optional 7z and ar fixtures.
Expected regular-file hashes come from fixture bytes. Test cases include
empty files and archives, 2,000 small TAR files, one 6 MiB file, mode and
fractional timestamps, TAR links, a ZIP with an unknown compression method,
an encrypted ZIP, truncated members, interrupted input, repeated use, and
nested archive failures and limits. An OS-backed pipe exercises the installed
entry point. The experiments exercise closing a nested child after an
exception and access to a provisional item on an ordinary ZIP.

I downloaded these Click 8.3.0 artifacts from PyPI and compared the complete
name-to-hash maps against independent `zipfile` and `tarfile` reads. The files
are separate distributions with different layouts.

| Publication | Regular files matched | SHA-256 of downloaded archive |
| --- | ---: | --- |
| `click-8.3.0-py3-none-any.whl` | 22 | `9b9f285302c6e3064f4330c05f05b81945b2a39544279343e6e7c5f27a9baddc` |
| `click-8.3.0.tar.gz` | 90 | `e7b8232224eba16f4ebe410c25ced9f7875cb5f3263ffc93cc3e8da705e229c4` |

After repository inspection I also matched the four regular files in
`tests/fixtures/corpus/rar/basic.rar` against `unrar lt` and `unrar p`. The
directory listing had to be filtered by type because `unrar p subdir` prints
its descendants. With RARLAB binaries removed from PATH, `compressed.rar`
retained its listing and reported two missing `unrar` component failures.
Stored `basic.rar` remained readable. The application does not rely on those
fixtures. [Click release files](https://pypi.org/project/click/8.3.0/#files)

## Repository checks

The fast repository gate and review preparation passed. The focused ZIP,
ZIP pipe, TAR and API-surface gate passed 1,041 tests and skipped eight. The
full suite was stopped after failures in unchanged extraction behavior.
Isolated reruns reproduced two failures. The long-path test recorded zero
calls, and the CLI hoist test retained an existing directory's mode of
0700 where its assertion expected 0750. The optional dependency matrix
was not run. All application and experiment tests ran separately against
the released package.

## Limits

The 32 app and experiment tests passed on Linux under Python 3.11 and 3.12.
A separately installed wheel scanned and compared the Click wheel. RAR coverage
was seekable only. Unexercised paths include multipart archives,
RAR pipes, symlinks with unavailable targets in multiple formats, CPIO, ISO,
legacy encodings, extended attributes, encrypted archives with a supplied
password, nonblocking input, and cross-platform filesystem behavior.
Comparison uses recorded hardlink targets and does not compare hardlink
topology through duplicate target occurrences. Nested comparison hashes the
containing file. It does not flatten the child inventory or ignore changes in
the nested archive's own packaging. Nested detection under a size cap cannot
establish absence in an unsearched tail.
