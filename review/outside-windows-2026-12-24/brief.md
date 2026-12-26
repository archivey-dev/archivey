# Windows behavior before 0.7.0

Commissioned 2026-12-24. Packages were `0.7.0.dev2` from TestPyPI, judged against
`docs/` at `01882986`. `main` was `29d54752`. Pull requests 2248 and 2239 were
tested at the commits named in the summary.

The six parts, in order:

1. Install the TestPyPI packages, including the split packages, the CLI, an
   upgrade from 0.6.2, Python 3.11 and 3.15, and a PyInstaller freeze.
2. Use those packages on archives made by Windows tools, and on the fixtures.
   Check encodings, file release, concurrent reads, Ctrl-C and a killed UnRAR.
3. Recheck the seven findings in
   `review/outside-windows-2026-12-15/SUMMARY.md`, then run the extraction tests.
4. Check pull requests 2248 and 2239, including unusual destination spellings
   and whether a dry run matches the real run.
5. Time the speed cases and the RAR copy threshold.
6. Loop `tests/test_rar_forward.py` on Python 3.15 for 30 minutes.

A finding is a result that differs from the docs, hangs, leaves files behind,
writes outside the destination, or returns wrong bytes. An observation is a
result the docs do not cover.

The library is unchanged. A finding here is a report, not a fix. The machine
and every result are in [`SUMMARY.md`](SUMMARY.md).
