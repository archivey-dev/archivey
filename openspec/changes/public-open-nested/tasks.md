## 1. Rulings

- [ ] 1.1 davi rules Q1-Q5 (design.md §Open questions); update design.md with each
  ruling and its date

## 2. Tests first (red)

- [ ] 2.1 Test: `open_nested` on a ZIP-in-ZIP from an outer reader opened without
  `seekable_members` lists and reads the inner members
- [ ] 2.2 Test: three levels (ZIP in TAR in ZIP) with no `seekable_members` anywhere; a
  tenth level raises `UnsupportedFeatureError`
- [ ] 2.3 Test: nest totals hold through `open_nested` exactly as through `parent=`
  (members, ratio, `max_nest_decoded_bytes`)
- [ ] 2.4 Test: a non-archive member raises `FormatDetectionError`, copies nothing, and
  leaves the outer reader free for the next `open()`
- [ ] 2.5 Test: detection parity between the prefix and the copy for every fixture
  format
- [ ] 2.6 Test: closing the inner reader removes the copy and closes the member stream;
  an error during the inner open does the same
- [ ] 2.7 Test: `SpoolLimits(max_bytes=0)` falls back to a seekable member stream with
  the same members and bytes
- [ ] 2.8 Test: reverse-order reads of an inner ZIP in a bzip2 outer member decode the
  outer member once (count decoder output, not wall time)
- [ ] 2.9 Test: typing (`assert_type`) for both overloads; pyright and pyrefly accept
  the agent `find_deep` rewrite

## 3. Implementation

- [ ] 3.1 Shared open path in `core.py` that takes a source, a parent and a detection
  name hint; `open_archive` and `open_nested` both call it
- [ ] 3.2 `ArchiveReader.open_nested` in `reader.py` with the docstring (signature,
  ownership, errors, cost); implementation in `base_reader.py`
- [ ] 3.3 In-place test per reader ("member stream seeks without decoding again"), copy
  under `SpoolLimits`, fallback
- [ ] 3.4 Detection on the kept prefix, copy started from it
- [ ] 3.5 `scripts/api_surface.py` output updated

## 4. Docs and spec

- [ ] 4.1 `archive-reading` spec: requirement for `open_nested`, citing this change and
  the rulings
- [ ] 4.2 `docs/recipes.md` nested recipe, `docs/security.md` and `docs/gotchas.md`
  `parent=` paragraphs, `open_archive` docstring pointer
- [ ] 4.3 CHANGELOG `### Added` line
- [ ] 4.4 Agent-API harness: `find_deep` reference with `open_nested`; rerun the nested
  task with docs-only agents

## 5. Verify

- [ ] 5.1 `./scripts/check.sh`, `./scripts/test.sh --all-configs`
- [ ] 5.2 `openspec validate --strict public-open-nested`
