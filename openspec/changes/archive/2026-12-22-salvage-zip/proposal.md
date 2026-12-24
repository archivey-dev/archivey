# Salvage mode for ZIP

## Why

ZIP is the one common format with no salvage search. The default already recovers most
damage: a lost directory or end record, shifted offsets, a damaged local signature. Two
things stay out of reach: members past damage in a ZIP with no usable directory, and
the local headers the directory of an intact ZIP leaves out. The maintainer ruled on both
on 2026-11-20 (`dev-docs/investigations/salvage-design.md` §0, Q2, Q12, Q14, Q16, Q17):
salvage lists every candidate that passes the format's own check, hidden content of
intact archives included, under a code of its own.

## What Changes

- `ArchiveyConfig(salvage=SalvageLimits())` on a ZIP searches the bytes that nothing
  listed accounts for, and adds the local headers it finds.
- New code `MEMBER_HIDDEN` and `SalvageScanContext.method="unlisted_header"`, for a member
  found in an archive the default reads whole.
- Default mode: a ZIP with no end record lists past a local header whose signature
  alone is damaged, as a read from a pipe does since salvage step 2. Before, the file read
  stopped its listing there.

Not here: listing the other variant when a directory entry and its local header disagree
(Q17), which is a second change.

## Capabilities

### Modified Capabilities

- `format-zip`, `archive-reading`, `diagnostics`, `cli`.

## Impact

- `src/archivey/internal/backends/zip/salvage.py` (new): the search, pure of the reader.
- `src/archivey/internal/backends/zip/reader.py`: what each member accounts for, and the
  found members in the listing and in reads.
