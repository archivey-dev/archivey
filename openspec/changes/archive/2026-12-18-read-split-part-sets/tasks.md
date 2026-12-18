## 1. Reader

- [x] 1.1 `volumes.py`: a fourth naming scheme, split parts `name.EXT.partN`; discovery, explicit-list checks and the lone-part refusal treat it like the numbered scheme; a split set is read under its base name
- [x] 1.2 `core.py`: a named byte-slice set (numbered or split) is read in any format; other joined sources only as 7z, RAR or ZIP
- [x] 1.3 `source.py`, `rar/spool.py`: a byte-slice set has no volume paths, and the RAR reader reads it as one file
- [x] 1.4 TAR, single-file and plugin readers report `is_multivolume` for a joined set

## 2. Tests

- [x] 2.1 `tests/test_split_parts.py`: sets cut by GNU `split` and by hand, TAR/gzip/zlib/ZIP/RAR/7z, from any part and as a list, gaps, lone parts, mixed lists
- [x] 2.2 `tests/test_remote_volumes.py`: a list of `OpenFile` parts; `tests/test_property_safety.py`: the scheme stays disjoint

## 3. Docs

- [x] 3.1 `docs/opening.md`, `CHANGELOG.md`, the vocabulary and life-of-an-open guide pages

## 4. Archive

- [x] 4.1 `openspec validate read-split-part-sets`, then `openspec archive read-split-part-sets --yes`
