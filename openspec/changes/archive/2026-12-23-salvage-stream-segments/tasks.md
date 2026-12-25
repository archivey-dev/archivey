# Tasks — salvage, step 6: stream segments

Each PR lands after #1774 (the two-pass TAR walk); steps 3, 4 and 5 have landed. PRs 2
to 9 stack on PR 1. Every PR's tests include the add-only check: for each damaged
fixture, the default listing is a prefix of the salvage listing, member by member (name,
sizes, data), and its diagnostics a subset.

## 0. Design

- [x] 0.1 Rulings carried from the salvage design §0 (2026-11-20).
- [x] 0.2 Finder speeds and recovery measured for bzip2, xz, BGZF and gzip (design
  §Measurements).
- [x] 0.3 Maintainer review of this change (PR #1758, 2026-11-30): plan updated
  2026-12-01.
- [x] 0.4 Maintainer answers to every Open question: 2 to 5 in the review of
  2026-11-30, 1, 6 and 7 on 2026-12-01 (the recommendations).

## 1. Segment driver and bzip2 (PR 1, the maintainer merges: public context fields)

- [x] 1.1 `internal/streams/codecs/segments.py`: `StreamSegment`, the finder protocol
  (find, header check, trial decode), the driver loop, claimed units, region records
  with `reason="undecodable"`. The structure step and the lost decoded size come with
  the first codec that has them (xz, PR 4; see 1.4a).
- [x] 1.2 Accounting: one forward cursor per gap, finder bytes and trial input counted
  against `max_search_bytes`, `search_limit` record. `SalvageState` cursors keyed by
  `(layer, volume_index, segment)`, and `revisiting` takes the volume and segment;
  `searched_bytes` shared. Trial decodes and every salvage decode count toward one
  running `max_decoded_bytes` and archive-wide ratio total; a limit error in a trial
  ends the search with it. Tests read the `search_limit` record through
  `on_diagnostic`; a crafted many-blocks `.bz2` stops at `max_decoded_bytes`. PR 1
  gives the driver a `draw` for the listing's tally and tests that a limit there ends
  the search; the callers (PR 2, PR 3) pass the listing's tally and test the crafted
  file end to end.
- [x] 1.3 `SalvageScanContext` and `RegionSkippedContext`: `segment`,
  `decoded_offset_known`, `method="stream_segment"` (for `MEMBER_FOUND_BY_SCAN`),
  `reason="undecodable"`; the code–method table; the `MEMBER_NAME_UNKNOWN` docstring's
  names (Open question 1); catalogue and API surface listing. Every value on main stays.
- [x] 1.4 bzip2: `find_markers` as the finder, `Bzip2BlockStart(combined=None,
  unchecked_end=True)` resume, end of a resumed stream, concatenated streams. A
  candidate that fails claims nothing; the search goes on at the next bit. The level:
  a block right after a `BZh` header starts its segment at that header and decodes as
  a stream from its start (its combined CRC checked); any other block decodes as level
  9, which accepts every block size. The decoder names the bit of the block that
  failed (`DecompressorStream.damaged_unit_bit`), where the search starts.
- [x] 1.4a Driver rules every codec uses: a structure target is trial-decoded, and on
  failure the search runs from `u + 1` (`StructuredCodec.jump`); a size no check covers
  is a hint, never a known offset (`StructuredCodec.decoded_start`). Done in PR 4 with
  xz. Not built: a failed candidate claiming its bytes when its size field lands on a
  header that passes. Claiming only saves search time, and the xz finder's CRC-32 makes
  false candidates inside a damaged block rare; recall is unchanged without it. The lost
  size's prefix rule is met by `decoded_start` being the failed unit's start plus its
  whole stored size, in the stream's offsets: the prefix it handed out stays in the
  segment it was read in.
- [x] 1.5 Segment streams: offsets from the segment's start, unit starts as seek points,
  per-segment `CheckedSpans`; standard-library decoders only; `process_isolation`.
- [x] 1.6 Tests: damage matrix on a generated `.bz2` (zeroed 4 KiB, odd-length gap, byte
  flips, cut, lost start); a crafted file with false block magic inside block data.

## 2. Container walks over segments (PR 2)

PR 2 builds the TAR walk over bzip2's segments. The rules that need a codec bzip2 is
not (a known or hinted offset, a layer that is not count-exact) and the CPIO and ar
walks come in PR 2b, with a codec to test them on. After xz's segments (PR 4) merged,
the TAR walk takes them too (`segment_codec`), with every later segment's offset still
treated as unknown until PR 2b.

- [x] 2.1 TAR: move to the next segment on codec damage, where `_salvage_next` now ends
  the search (`SegmentedStream`: one offset space, each later segment from an origin
  of its own). Unknown offset: search from the segment start at every byte offset for
  a header with magic, realign at a header that makes a member, for its chain.
  **Known or hinted offset** (go on at `H`, search from the segment start when the
  header there fails; a hint becomes known when that header is confirmed): known
  offsets done in PR 2b (xz's index, and the failed block's sizes when the index is
  lost: the segment counts in decoded offsets at a proven phase, and the walk goes on
  at `H` when `H ≥ S`, flagging that member `"stream_segment"`). Hinted offsets: BGZF,
  mgzip, lzip, zstd and LZ4 (tasks 5 to 8), confirmed as the walk moves to the segment.
- [x] 2.1a #1774's two passes over segments: gaps, `known`, `clean_end` and
  `clean_span` in the walk's one offset space, so per segment; pass 2 revisits a gap
  in its segment's search position, and its rewind is a seek in that segment; the
  re-walk and pass 2's searches stop at a segment's end (codec damage ends them as on
  main).
- [x] 2.1b Extended headers across a gap: `x`/`L`/`K` records dropped (the walk
  resumes at the found header); `g` by #1774's rule.
- [x] 2.2 The phase rule for layers that are not count-exact (DEFLATE, LZMA1, zstd,
  LZ4): unaligned search at any damage in such a layer, plus v7 TAR headers at block
  starts (built with PR 5). In bzip2's segments
  the phase is that of the header that started the chain the walk is on (2.1); every
  search in a later segment is unaligned, so v7 headers there are found only by
  walking to them.
- [x] 2.3 A member's segment comes from its offset in the walk's offset space
  (`SegmentedStream.segment_at`; no `TarSpan` field needed); member reads from their
  segment; a member across a gap reads to the hole and raises.
- [x] 2.4 Verification: per-segment checked spans raise members; later-segment members
  are not failures of `verify_all()` for the whole-stream check alone.
- [x] 2.5 CPIO and ar: the same phase rule with their steps. PR 2b: the format API's
  walk reads the outer codec's layer through the segments
  (`internal.salvage_segments`, shared with TAR); `WalkSalvage.search` goes on in the
  next segment at codec damage, searching a segment of unknown offset at every byte
  (`HeaderSearch.unaligned`) and one of known offset at the step, and goes on at the
  expected header past the lost bytes (`"stream_segment"`).
- [x] 2.6 Tests on `.tar.bz2` (PR 1's codec); a deb's `data.tar.bz2` on a plain file
  (segments run). **PR 2b**: a decoded gzip layer with a byte flip that shifts the
  count; the deb read forward only (no segments, one search); the GNU tar
  oracle.
- [x] 2.7 End-to-end caller tests on a damaged `.tar.bz2` (design §12):
  `members_report()`, `members()` raising, `open()` of a segment-2 member and of a
  member across the gap, `extract_all(on_problem="keep_partial")` and its note; also
  a damaged first block named by `format=` (design §10).
- [x] 2.8 Hinted offsets, in a PR after the codecs' own: a stored size is a hint of the
  lost size, never a known offset alone. BGZF and mgzip (ISIZE, when the member size
  lands on the next header), lzip (the failed member's trailer, when its member size
  equals the distance) and zstd (`Frame_Content_Size`). Not LZ4: see 8.2. Tests
  include a member at a hinted offset whose header is not confirmed (`"position"` in
  `unchecked`).

## 3. Single-file segment members (PR 3)

- [x] 3.1 `<name>.segment-<n>` members, four digits at least, from 0002; `size` from
  the structure or `None`; no `mtime`.
- [x] 3.2 `MEMBER_NAME_UNKNOWN`: `method="content"` (Open question 6), `segment`,
  `unchecked`.
- [x] 3.3 Lazy listing: the one-byte open probe stays; under salvage a damaged first
  unit starts the segment search instead of raising; member 1 before any further
  decode; the next member after decoding to the damage; one decode per
  `stream_members()` pass, except each later segment's first unit.
  `ListingCost.REQUIRES_DECOMPRESSION` under salvage (`AccessCost.DIRECT` stays), and
  the `INDEXED` docstring example in `cost.py`.
- [x] 3.4 `verifiable`: `CHECKSUM` / `LENGTH` / `UNLOCKED` by the segment's units.
- [x] 3.5 Lost start of a compressed stream through `format=` or the extension.
- [x] 3.6 Tests: `.bz2` damage matrix through `open_archive`; intact stream in salvage
  mode equals the default; CLI `list --salvage` shows the segment members.

## 4. xz (PR 4)

- [x] 4.1 Structure step from the index (CRC-32), known offsets: the block after the
  failed one, or the next stream's header after a stream's last block; an index block
  at a found segment's start gives its offset too.
- [x] 4.2 Anchored block-header finder at any byte; header CRC-32; stream headers as
  restart points.
- [x] 4.3 Check type from the stream header or the index's footer, or else each type
  tried in the order the distance to the next block header (or index) suggests, then
  the file's first stream header's type, the first that verifies taken; `Check=None`
  only at distance 0; decode behind a synthetic stream header, closed by an index made
  for the one block, so a pass proves where the block ends (`decode_one_block`).
  Segments read through `_XzSegmentResume`, which stops liblzma at the index and goes
  on past the footer into later streams.
- [x] 4.4 Lost block size from its header's sizes, confirmed by the next block.
  `DecompressorStream.damaged_unit_offset` gives the failed block's decoded start;
  callers pass it as `find_next_segment(failed_decoded=...)`.
- [x] 4.5 Tests (`tests/test_salvage_segments_xz.py`): multi-block fixtures with each
  damage kind, index intact and index lost, sizes stored and not; `xz -T2
  --block-size=128KiB` (skips without `xz`); each check type, `Check=None` included; a
  region deleted before the next block header; a damaged last block; a damaged index;
  a single-block `.xz` gains nothing.
- The failed unit: `XzDecoder.damaged_unit_bit` from the blocks walked ahead of
  liblzma. liblzma can raise before handing out a block's last byte, so the walked
  blocks it did not hand out past are decoded alone, in order, and the first that
  fails is named.

## 5. gzip, BGZF, mgzip (PR 5)

- [x] 5.1 Member finder and header check (`FHCRC` when set); member CRC-32 and ISIZE.
- [x] 5.2 BGZF `BC` and mgzip `MZ` structure steps. For every codec that
  gives one, with 2.6's test of an unconfirmed one: ISIZE as a hint of the lost size
  when the member size lands on the next header, never a known offset alone.
- [x] 5.3 Segment 1 through rapidgzip unchanged; later segments through zlib.
- [x] 5.4 Tests: concatenated `.gz`, `bgzip` and mgzip fixtures; single-member `.gz`
  gains nothing.

## 6. lzip (PR 6)

- [x] 6.1 Member finder; trailer check. A hint of the lost size from the
  failed member's trailer when its member size equals the distance.
- [x] 6.2 Tests: multi-member `.lz` (generated with archivey's writer or committed
  fixtures; `lzip` is not installed in the container).

## 7. zstd (PR 7)

- [x] 7.1 Frame finder and header checks; skippable frames.
- [x] 7.2 Seek table as the structure step; its entries and
  `Frame_Content_Size` are hints, known only when the entry equals the failed frame's
  `Frame_Content_Size`.
- [x] 7.3 Tests: multi-frame and seekable fixtures; single-frame gains nothing.

## 8. LZ4 (PR 8)

- [x] 8.1 Frame finder and header checksum byte.
- [x] 8.2 Independent blocks: the size chain as the structure step, `lz4.block` decode,
  block checksums. Not built: the content size for one lost block, which
  takes a decode of the rest of the frame. The blocks are
  decoded by `lz4.frame` behind a made-up frame header, not by `lz4.block`: the library
  then checks the block checksums.
- [x] 8.3 Tests: independent and linked blocks, with and without block checksums; skip
  without the `lz4` package.

## 9. Docs and close (PR 9)

- [x] 9.1 `docs/cli.md`, "Reading a damaged archive": the codec table, what gains and
  what does not (single-block xz, single-frame zstd, single-member gzip).
- [x] 9.2 `docs/security.md`: set `max_search_bytes` for untrusted input in salvage
  mode.
- [x] 9.3 Fuzz harness: a salvage entry point per codec
  (`tests/atheris_fuzz/salvage.py`).
- [x] 9.4 Sync specs, archive the change.
