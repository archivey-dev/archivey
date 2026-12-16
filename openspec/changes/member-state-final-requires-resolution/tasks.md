## 1. Plan

- [x] 1.1 Audit every transition that clears `_listing_pending`, `_link_target_unread`
  or `_size_unread` and classify it (design.md §2)
- [x] 1.2 Q1: a listing that ends on damage leaves its members provisional (design.md
  §4; maintainer chose A, 2026-12-12)

## 2. Tests first

- [x] 2.1 Interrupted passes: left early (pass closed, reader open), reader closed,
  loop body raises (file and pipe), reader closed while a pass is suspended, a limit
  stops the pass; with and without duplicate names
- [x] 2.2 A random-access TAR pass left early, then `members_report()` settles the
  same member objects with the right `is_current`
- [x] 2.3 A truncated TAR listing (random access and a pipe pass) leaves its members
  provisional
- [x] 2.4 ZIP from a pipe: a member read in full before the directory, a pass left or a
  reader closed before the directory, a full pass
- [x] 2.5 Late sizes: `.gz` partially read then reader closed, streaming pass read and
  unread, macOS ZIP size after close, after a streaming pass, past the target cap, after
  a failed pass
- [x] 2.6 Data-stored link target never read, reader closed
- [x] 2.7 `replace()` copies: of a provisional member, of a final member, a field
  replaced, copies kept after the original settles, a copy of a size-pending member
- [x] 2.8 Each was red before the fix (old behaviour asserted `True`)

## 3. Implementation

- [x] 3.1 `_settle_listing` clears only `_listing_pending`; called only for a completed
  listing (`_publish_materialized` with no error, `_drop_listed`)
- [x] 3.2 Teardown and `_abandon_walk` no longer settle
- [x] 3.3 A failed link-target read keeps `_link_target_unread`
- [x] 3.4 `replace()` keeps the flags; extraction's filter copy drops its hand copy
- [x] 3.5 `open()` of a `replace()` copy opens the listed member it stands for, so
  per-member backend state (RAR's maps keyed by member object) is found and a late
  size fills the listed member (review K1: RAR raised `KeyError` on a copy, on main
  too)

## 4. Docs

- [x] 4.1 Specs edited in place (`archive-data-model`, `archive-reading`,
  `format-single-file-compressors`, `format-zip`, `format-rar`)
- [x] 4.2 Docstrings, `docs/reading.md` (new "Members that aren't final" with a
  database example and the three questions), gotchas, opening, index, formats
- [x] 4.3 Handbook pages (TAR, ZIP, 7z, ISO, vocabulary) and DR-8's record
- [x] 4.4 CHANGELOG `Unreleased`, **Breaking:**

## 5. Release

- [ ] 5.1 Merge for 0.7.0, not for a 0.6.x patch (maintainer, 2026-12-12)
- [ ] 5.2 Archive this change after merge
