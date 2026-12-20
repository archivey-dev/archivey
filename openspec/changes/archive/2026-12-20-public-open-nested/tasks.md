## 1. Rulings

- [x] 1.1 davi rules Q1-Q5 (Q1, Q1b ruled 12-14; Q2-Q5 ruled 12-15) (design.md §Questions);
  update design.md with each ruling and its date

## 2. Tests first (red)

- [x] 2.1 Test: `open_nested` on a ZIP-in-ZIP from an outer reader opened without
  `seekable_members` lists and reads the inner members
- [x] 2.2 Test: three levels (ZIP in TAR in ZIP) with no `seekable_members` anywhere; a
  tenth level raises `UnsupportedFeatureError`
- [x] 2.3 Test: nest totals hold through `open_nested` exactly as through `parent=`
  (members, ratio, `max_nest_decoded_bytes`)
- [x] 2.4 Test: a non-archive member raises `FormatDetectionError`, leaves no temporary
  file, and leaves the outer reader free for the next `open()`
- [x] 2.5 Test: detection parity between `open_nested` and the member extracted to a
  file, for every fixture format
- [x] 2.6 Test: closing the inner reader removes its temporary file and gives back its
  reservation; an error during the inner open does the same
- [x] 2.7 Test: one close-order test (outer closed, then an inner call) and one busy
  test (second `open()` while an inner reader is open), each over a stored member, a
  deflated member, and `SpoolLimits(max_seek_bytes=0)`: same outcome in every mode
- [x] 2.8 Test: reverse-order reads of an inner ZIP in a bzip2 outer member decode the
  outer member once (count decoder output, not wall time); a stored member writes no
  temporary file
- [x] 2.9 Test: typing (`assert_type`) for both overloads; pyright and pyrefly accept
  the agent `find_deep` rewrite
- [x] 2.10 Test: a member whose declared size is smaller than its data fills the nest
  allowance; the inner reader still reads it (decoding again past the kept part), and
  a later outer read that needs its own spool (a RAR from a stream) still works
  (`max_bytes` is a separate allowance; the RAR copy is checked in 2.15)
- [x] 2.11 Test: `streaming=True` gives the same members and types as `streaming=False`
  for a ZIP-in-ZIP, and an inner TAR in a pass is decoded once
- [x] 2.12 Test: two sibling inner readers (outer with `concurrent_operations=True`)
  share one nest allowance
- [x] 2.13 Test: an `open()` stream read forward only writes nothing; the first backward
  seek that would decode again starts keeping; a second visit reads the file
- [~] 2.14 Dropped with parked decoders (davi 12-20, decision card; tracked internally).
  Test: davi's worked case (points every 1 MB; read 1.5-1.6, seek away, seek to 1.7):
  the parked decoder continues, nothing decoded twice; with the parked set full, restart
  from the 1.0 MB point and no bytes written twice
- [x] 2.15 Test: `max_seek_bytes=0` gives today's behaviour and still allows a RAR
  source copy under `max_bytes`

- [~] 2.16 Dropped with parked decoders (davi 12-20). Test: a member with a large
  declared dictionary read with reverse-order seeks: the summed declared memory of the
  stream's live and parked decoders never passes `max_decoder_memory`

## 3. Implementation

- [x] 3.1 Shared open path in `core.py` that takes a source, a parent and a detection
  name hint; `open_archive` and `open_nested` both call it. Done as `open_nested`
  calling `open_archive(source, parent=self)`: the member stream carries the member's
  name, which detection already reads as the hint (2.5)
- [x] 3.2 `ArchiveReader.open_nested` in `reader.py` with the docstring (signature,
  ownership, errors, cost); implementation in `base_reader.py`
- [x] 3.3 Kept-range member stream for `seekable_members=True` (D2): per-member "needs
  no decoding" flag, kept ranges in one file (first 8 MiB in memory), parked decoders
  (up to 4, LRU), seek points first; keep on demand for `open()`, from byte 0 for
  `open_nested`. Kept ranges, seek points and keep-on-demand done
  (`internal/streams/kept_ranges.py`); parked decoders dropped (davi 12-20)
- [x] 3.3a `SpoolLimits.max_seek_bytes` (1 GiB, 0 = off), one allowance per nest
  (reserve, stop without recording a refusal, release on close)
- [x] 3.4 Detection through the same source, so detected bytes are kept
- [x] 3.5 `scripts/api_surface.py` output updated

## 4. Docs and spec

- [x] 4.1 `archive-reading` spec: requirement for `open_nested`, citing this change and
  the rulings
- [x] 4.2 `docs/recipes.md` nested recipe, `docs/security.md` and `docs/gotchas.md`
  `parent=` paragraphs, `open_archive` docstring pointer
- [x] 4.2a User docs (`open_archive` docstring opt-ins list, `docs/reading.md` seeking
  section, `SpoolLimits` docstrings): `seekable_members=True` means the code will seek,
  and a backward seek in a member that needs decoding may keep decoded bytes in
  temporary storage (memory first, then disk, up to `max_seek_bytes`, removed on
  close); `max_seek_bytes=0` never keeps and seeks decode again as before (davi 12-14)
- [x] 4.3 CHANGELOG lines: `### Added` (`open_nested`, `max_seek_bytes`) and the
  `seekable_members` behaviour change; `needs-minor` label
- [~] 4.4 Agent-API harness: `find_deep` reference with `open_nested` is in the typing
  sample of `tests/test_public_api.py`. The docs-only agent rerun was not run: the docs
  pages carry the recipe, and the typed reference checks it

## 5. Verify

- [x] 5.1 `./scripts/check.sh`, `./scripts/test.sh --all-configs`: the gates and the
  full test matrix passed in CI on the code PRs, #2148 and #2167, before they merged
- [~] 5.2 `openspec validate --strict public-open-nested`: not run; the change has no
  deltas to validate, since the requirement was written into
  `openspec/specs/archive-reading/spec.md` directly (4.1)
- [x] 5.3 `openspec archive public-open-nested --yes` in the implementation PR, as its
  last task (CONTRIBUTING §Archiving an OpenSpec change)
