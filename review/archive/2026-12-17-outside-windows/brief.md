# Windows behavior on a real machine

Commissioned 2026-12-15 against `main` at `cdc47ce2`.

Windows CI runs the test suite on GitHub's `windows-latest` runner. That covers the
normal paths. This review runs the Windows-specific cases on one real machine and
compares each result with the user docs (`docs/extracting.md`, `docs/security.md`,
`docs/cli.md`, `docs/install.md`) and the code those cases name.

The cases are long paths, names Windows refuses, case and 8.3 collisions, read-only
and locked files, links, Ctrl-C and a killed decoder process, the
`archivey-speedups` wheel, and timestamps. The machine, the baseline counts, and
every result are in [`SUMMARY.md`](SUMMARY.md).

The library is unchanged. A finding here is a report, not a fix.
