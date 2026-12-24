# member-state-final-requires-resolution — closing the reader no longer certifies metadata

**Status:** Implemented in the same PR. No spec deltas: the PR edits
`archive-data-model`, `archive-reading`, `format-single-file-compressors`, `format-zip`
and `format-rar` in place. The maintainer decided the contract change on 2026-12-12,
for 0.7.0 (not before: it changes public behaviour). A listing that ends on damage
leaves its members provisional (maintainer, 2026-12-12; design.md §4, Q1).

**Why it matters:** callers use `member.member_state_final` as "this metadata is safe to
store". Today closing the reader makes every member `True`, because a closed reader
updates nothing. A caller who leaves a TAR pass after the first member, closes the
reader and checks the flag reads `True` on a member whose `is_current` a later copy of
its name would have turned `False`. A ZIP read from a pipe and closed before its
directory leaves a symlink typed `FILE`, also reading `True`.

**What it does:**

- `True` now means archivey completed every resolution the member waited on: its
  listing (links resolved, walk at the archive's end without damage), its data-stored
  link target, its late size.
- Anything that only stops a resolution leaves the member `False`, for good if nothing
  completes it: closing the reader, a pass left early or abandoned by an exception, a
  pass that fails or hits a limit, a link-target read that fails, the end of a
  streaming pass for a size no read counted.
- A `replace()` copy keeps its member's flags instead of clearing them.
- A listing that ends on damage leaves its members `False` (Q1, maintainer).

**Cost:** none measurable. No new field, no new reference from a member, no extra read
or seek; four assignments and one keyword argument are removed.
