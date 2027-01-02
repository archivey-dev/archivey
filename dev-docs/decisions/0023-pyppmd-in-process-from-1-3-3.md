# 0023 — pyppmd decodes in the caller's process, from version 1.3.3

- **Status:** accepted
- **Date:** 2026-12-30 (davi); built for 0.9.0
- **Supersedes:** [0022](0022-ppmd-always-in-a-child-process.md)
- **Provenance:** `dev-docs/known-issues.md` §"`pyppmd` before 1.3.3 crashes on damaged
  or crafted PPMd data"

## Context

ADR 0022 put every PPMd member in a child process, because pyppmd could kill the process
on damaged or crafted data and nothing in Python could prevent it. It named what would
reopen it: a pyppmd release with the fix.

pyppmd 1.3.2 fixes the crashes archivey had seen (GHSA-rhhf-rggw-xcx8,
GHSA-56q7-p87j-g8vc, GHSA-292h-wr4f-7p88, GHSA-8pqq-65h4-fmhg), and 1.3.3 an abort when
the output buffer grows. Measured against 1.3.3 on 2026-12-20, on Linux:

- No crash in 7,200 generated damaged and edge-case decodes. The first 1,200 of them
  crashed 1.3.1 in 22 of their 60 batches.
- valgrind reports nothing on a decoder freed while it waits for input.
- A model the system refuses to allocate is `MemoryError`, where 1.3.1 aborted.

Two other things changed since 0022. archivey-speedups decodes PPMd in Rust, in the
caller's process, and `archivey[recommended]` installs it in place of pyppmd wherever it
has a wheel, so the child protected few installs. And the child was not free: about 1.4
to 2 ms for each member, a second code path, a public limit
(`DecoderLimits.max_ppmd_held_input`) and a stress workflow.

## Decision

pyppmd decodes in the caller's process, and archivey does not use a version older than
1.3.3 (`deps.PYPPMD_MINIMUM`). It reads the installed version when it first asks whether
pyppmd is there. An older one counts as not installed: a PPMd member then raises
`PackageNotInstalledError`, whose message names the installed version and the upgrade.

The check is at run time because the floor in `[recommended]` is not enough. Someone who
installed pyppmd by itself keeps the version they have.

A version that cannot be read counts as new enough. A frozen application carries the
package without its metadata, and refusing PPMd there would break a working program.

`max_ppmd_held_input` goes with the child: a member is fed to pyppmd in pieces, whatever
its size.

## Consequences

- A PPMd member reads where no child process can start.
- A crash in pyppmd that nobody has found yet ends the caller's process, as for zlib or
  lzma. A caller who cannot accept that reads the archive in a process of their own.
- On a free-threaded build, the first PPMd member pyppmd decodes turns the GIL back on
  for the process, as brotli and inflate64 do. archivey-speedups does not.
- `ppmd_child.py`, the PPMd stress workflow and its script are gone. CI runs
  `tests/test_ppmd_raw_streams.py` with no allowance for a crash at exit, and
  `tests/test_ppmd_hostile_input.py` decodes random, damaged and cut members.

## What would reopen it

- **A crash in pyppmd 1.3.3 or later** on input an archive can carry. Raise
  `PYPPMD_MINIMUM` past it when a fixed release exists; otherwise a child again.
