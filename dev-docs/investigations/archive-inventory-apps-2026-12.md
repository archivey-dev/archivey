# Two archive-inventory apps built on 0.6.0 (2026-12)

In December 2026, two agents each built a small "archive inventory" command-line app on
the released archivey 0.6.0, using only its public API. The app listed and hashed every
member, recursed into nested archives and compared two inventories. The goal was to find
where a real consumer of the public API gets a plausible but wrong answer. The apps and
their write-ups are on two closed pull requests:

- [#2066](https://github.com/archivey-dev/archivey/pull/2066): `examples/archive-inventory/` and
  `review/archive-inventory-2026-12/` (summary, API findings, correctness, performance,
  proposed improvements, journal, benchmark data).
- [#2069](https://github.com/archivey-dev/archivey/pull/2069): the same paths, from a
  second agent working independently, plus `examples/api_prototypes.py` (adapters that
  try the proposed API shapes).

**Decision (maintainer, 2026-12-16):** no example app goes in the repository. An app in
the tree needs upkeep with every API change. The pull requests stay closed, and this
page is where they are referenced.

## What both found

Both apps reproduced the same consumer traps, independently:

1. A TAR cut between two members lists and reads without an exception. Only the
   `archive_eof_marker_missing` diagnostic shows it. `ARCHIVE_INTEGRITY_CODES` also holds
   name advisories, so it cannot serve as a "damaged or cut" check.
2. During a `pipe=True` pass, a ZIP symlink can show as a file until the central
   directory arrives. An app that hashes it then reports a symlink with a file hash.
3. `member_state_final` turned `True` on close or on an abandoned pass, without the
   member's details being settled.
4. Opening a nested archive takes four settings that nothing in the call suggests.
5. `str(exc)` embeds the archive's absolute path, so JSON output differs between
   machines. #2069 also hit names decoded with `surrogateescape`, which fail when JSON
   is encoded as UTF-8.

Performance: large members ran within about 1.3x of `zipfile` and `tarfile`. Many small
members were 4x to 4.5x slower, from per-member stream setup.

## Where the findings went

| Finding | Follow-up |
| --- | --- |
| 1 (cut TAR, integrity codes) | `DiagnosticCode.group` and `DiagnosticGroup.DAMAGE` (#2087); post-pass assessment proposal (#2071, open) |
| 2 (provisional pipe members) | Docs recipe "Hash an archive from a pipe" (#2079); part of the #2071 proposal; a separate provisional-member type is not decided |
| 3 (`member_state_final`) | Fixed in #2054 (0.7.0, breaking) |
| 4 (nested archives) | `reader.open_nested(member)` design (#2090) |
| 5 (`str(exc)`, surrogate names) | Docs use `e.message` and store `member.raw_name.hex()` beside a surrogate-escaped name in JSON (#2079, docs/opening.md); the library still decodes such names to surrogate-escaped text, and changing that is not decided |
| Small-member overhead | No follow-up opened from these apps |
