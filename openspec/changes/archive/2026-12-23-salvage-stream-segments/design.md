# Design — salvage, step 6: stream segments

> **2026-11-28:** the `salvage=` keyword this design names folded into
> `ArchiveyConfig(salvage=SalvageLimits())` (`None` is off); see the salvage-mode
> design, "The switch moved into the config". The delta specs use the config field.

The [salvage design](../../../dev-docs/investigations/salvage-design.md) holds the
maintainer's rulings of 2026-11-20 in its §0; "Q*n*" below is one of them. This change
builds on step 3 (`salvage-mode`): the `salvage=` switch, `SalvageLimits`,
`MEMBER_FOUND_BY_SCAN`, `ARCHIVE_REGION_SKIPPED` and the search driver with a step
parameter. It is design only; nothing in `src/` changes until its PRs.

**Updated 2026-12-01** after the maintainer's review of PR #1758, which kept the segment
model and bzip2 first and asked for the plan to be brought up to date first. Since the
first draft, steps 3, 4 and 5 have landed (TAR, CPIO and ar search; RAR search and
volumes; 7z repair and content members), and #1774 adds the two-pass TAR walk over a
codec. Nothing of this step is built yet. What changed in this draft:

- A failed candidate claims its bytes only when a structure corroborates its end; the
  search otherwise goes on one byte (bzip2: one bit) after it, and a structure target
  is trial-decoded too (§2).
- A size field of a failed unit (BGZF and mgzip ISIZE, the zstd seek table and frame
  content size, the lzip trailer) is a **hint**, not a known offset: the walk tries
  the header it predicts, and searches from the segment's start when that header
  fails (§4, §5). Only a size a check covers makes an offset known.
- The bytes a failed unit handed out before its check stay in the segment before it,
  and the lost size counts from there (§1, §4).
- The deltas are rebased on main: the salvage methods and fields that landed, v7
  headers wherever the TAR search runs aligned, and how segments fit #1774's two
  passes (§5.1, §8).
- New: each segment's own search cursor (§7), the open probe and a damaged first unit
  (§6, §10), the xz check type when the distance misleads (§3), what a caller does
  with a damaged `.tar.bz2` (§12), and what this step does not list (§13).

The maintainer ruled Open questions 2 to 5 in the review of 2026-11-30 and accepted the
recommendations on 1, 6 and 7 on 2026-12-01.

## Context

### Rulings this step implements

- **Recall first.** Every candidate that passes the codec's or the container's own
  check is used, flagged. Confirmation decides the flag, not whether it is listed.
- **Q2 add-only.** The first segment is the stream as the default decodes it, unchanged:
  same bytes, same error at the same place. Salvage only adds what comes after.
- **Q4 and §7.3.** Content without a header is a member flagged `MEMBER_NAME_UNKNOWN`. A
  later segment of a single-file stream is named `<stream name>.segment-<n>`.
- **Q5.** Bytes are never filled. A read stops at a hole and raises.
- **Q7.** Each byte is searched at most once per layer; cost is about size × layers.
  `max_search_bytes` is uncapped by default. Decoding limits apply unchanged.
- **Q9.** Salvage needs a seekable source and is on `open_archive()` only. A single-file
  `.gz` opened with `open_archive()` is the single-file reader.
- **Q11.** A DEFLATE restart inside a damaged gzip member is step 10, not this step.
- **Q18.** A member only salvage reaches has the `verifiable` level its own read can
  still reach (§9 of the design).
- **The compressed-TAR ruling.** Damage in the outer layer can change the decoded byte
  count, so the TAR search after an outer gap is unaligned (any byte offset) and
  realigns to 512 from the first header that passes. ustar, GNU and PAX headers are
  found by their magic. v7 headers are searched aligned only, at a proven phase; there
  they pass as anywhere else on main (step 3 takes v7 and ustar headers wherever its
  aligned search runs).
- **§14.** "One member per bzip2 or xz block" is rejected: segments split only where
  bytes are lost.

### How archivey decodes these codecs today

| Codec | Today | What salvage reuses |
| --- | --- | --- |
| bzip2 | `Bzip2BlockDecompressor` holds each block's output until its CRC passes, finds block markers at any bit (`find_markers`), and resumes at a block with a made-up stream header (`Bzip2BlockStart`, `combined=None` when the stream CRC is not known) | the finder, the resume, the held output |
| xz | `XzDecoder`: the index read backwards from the footer, `_XzBlockWalker` (block ends from LZMA2 chunk headers), `_XzBlockResume` (a block decoded behind a synthetic stream header) | the index, the walker, the resume |
| gzip | one stream over all members; rapidgzip when installed, with a stdlib takeover | the member decode |
| BGZF, mgzip | `bgzf_index.py` walks member sizes (`BC` / `MZ` subfields) without decoding | the walk |
| lzip | `lzip_decoder.py`: trailers walked backwards from the end (the "distributed index") | the trailer parse |
| zstd | `FramedDecoder` with one frame per stream; the Seekable Zstandard seek table (`zstd_seek_table.py`) | frame starts as resume points, the seek table |
| LZ4 | `lz4.frame` through `FramedDecoder`; legacy LZ4 blocks in `lz4_legacy.py` | frame starts |

Block and frame checks already raise compressed-TAR members to `CHECKSUM` as they pass
(`checked_spans.py`, `TarReader._refresh_member_levels`). A codec's decoder state cannot
be copied (bz2, lzma and zstd decoders): every restart decodes from a unit start.

## Decisions

### 1. The segment

A **segment** is a run of a compressed stream's units (blocks, members, frames) that
decode one after the other with no lost bytes between them. A stream splits into
segments only where bytes are lost (§14): an intact stream is one segment, however many
blocks it has.

```python
@dataclass(frozen=True)
class StreamSegment:                 # internal/streams/codecs/segments.py, internal
    number: int                      # 1 = the stream from its start; then 2, 3, ...
    compressed_start: int            # where its first unit starts in the codec's input
    start: object                    # the codec's resume token for that unit
    decoded_start: int | None        # its first byte's offset in the decoded stream;
                                     # None when the bytes lost before it have no known size
    every_unit_checked: bool         # each of its units in the stream it starts in
                                     # carries a data check
    sizes_stored: bool               # its first unit stores its decoded size
```

- Segment 1 is the default decode, accelerators included. Its bytes, its error and its
  seek points are the default's (Q2).
- Every byte of a unit that **passed** its check is determined. A unit that fails may
  have handed out a prefix before its check ran: only bzip2 holds a block's output
  until its CRC passes, while zlib, liblzma, zstd and lz4 hand bytes out as they
  decode. That prefix stays in the segment it was read in, as the default hands it out
  (Q2), and it is not determined. The **lost** decoded size before the next segment is
  the failed unit's decoded size minus that prefix (§4). The determined-bytes record
  that a DEFLATE restart needs is added by step 10, not here (DR-13).
- A segment is read through its own `DecompressorStream`, whose offsets count from the
  segment's first byte. Its seek points are its unit starts, and its `CheckedSpans` are
  in the same offsets. A seek inside a segment resumes at the nearest unit start at or
  before the target; nothing is copied.
- A later segment is decoded the way the default decodes from offset 0: it hands out
  what the codec hands out, and its read raises where the codec raises. A unit that
  fails ends the segment. The next segment starts at the next unit that passes. After
  segment 1, a unit archivey does not support counts as failed: a damaged header reads
  the same way. In segment 1 it ends the listing or the read as without salvage.

### 2. Finding the next segment

The segment driver (`internal/streams/codecs/segments.py`) runs when a segment's decode
raises a damage error (`CorruptionError` or `TruncatedError` from the codec, not a limit
error) at a unit whose compressed start `u` the decoder knows. It tries, in the order of
the design's S2:

1. **The codec's own structure** (S2.1, S2.2). When the stream stores where the next
   unit starts (the xz index, the zstd seek table, a BGZF or mgzip member size, an lzip
   trailer, an LZ4 block size), the driver goes there. The unit there must pass its
   header check (§3) and then a trial decode, as a found candidate does. When either
   fails, the jump is dropped: the driver searches from `u + 1`, and the bytes the
   jump would have stepped over are searched like any other (they were not examined
   before, so this stays within Q7). The same structure may give a hint of the lost
   unit's decoded size (§4).
   A size with no check (BSIZE, `MZ`, a zstd seek table entry) can be forged to land on
   a later unit, and the intact units between are then not listed: the region record
   covers them, though its reason, that no unit in it passes its check, is then not
   true. That needs a size that lands exactly on a unit that decodes whole, so damage
   alone does not do it, and whoever writes such a file can hide the units anyway.
   Searching the bytes jumped over would catch it, but would also spend
   `max_search_bytes` on every lost mgzip member (100 MB of input each by default) and
   find less within a budget.
2. **A search** (S2.3). The codec's finder scans forward from `u + 1` (the next bit for
   bzip2) for the first candidate whose header passes. The driver then trial-decodes
   the candidate's first unit to its end.
   - The unit ends and its check passes, or it has no check and its structure ends
     where it says (a zstd last block, an LZ4 end mark): the candidate starts the next
     segment.
   - The unit ends, but its check fails: it is a damaged unit, or a false start whose
     end came from damaged bytes. It claims its bytes only when a structure
     corroborates its end: a size field that lands on a header that passes (a BGZF
     BSIZE or an mgzip `MZ` size, an lzip member size, the compressed size an xz block
     header stores). Otherwise it claims nothing, and the search goes on at the
     candidate's start + 1 (the next bit for bzip2): an end computed from damaged data
     can overshoot a real unit start, and recall comes first.
   - The decode fails before the unit ends: a false start. It claims nothing, and the
     search goes on at the candidate's start + 1.
3. **Nothing found:** one `ARCHIVE_REGION_SKIPPED` from `u` to the end of the codec's
   input. The walk over the decoded stream ends, and the pass ends in the first error.

A segment's units claim their compressed bytes, so no search starts inside them. The
compressed range from `u` to the next segment's start is one `ARCHIVE_REGION_SKIPPED`,
`reason="undecodable"` (§8). The trial decode is decoded again when the segment is read,
since a decoder state cannot be kept or copied: a segment's first unit is decoded twice,
once by the trial and once by the read. Every other unit is decoded once per pass. The
first segment is never searched for: it starts at offset 0, as the default (except at a
lost start, §10).

### 3. Restart points per codec

| Codec | Unit | Finder and header check | Unit check | Structure step |
| --- | --- | --- | --- | --- |
| bzip2 | block | 48-bit block magic at any bit (`find_markers`) | block CRC-32 (output held until it passes) | none: block sizes are not stored |
| xz | block | LZMA2 filter flags `21 01 <dict ≤ 40>` at any byte, then the header that ends with them; header CRC-32 | the block check (CRC-32, CRC-64, SHA-256) and the sizes the header stores | the index (CRC-32) |
| xz | stream | stream magic and flags CRC-32 | as above | |
| gzip | member | `1f 8b 08`, reserved flag bits zero, the header CRC-16 when `FHCRC` is set | CRC-32 and ISIZE | none |
| BGZF | member | as gzip, with `FEXTRA` and a `BC` subfield of SLEN 2 | CRC-32 and ISIZE | BSIZE of the failed member |
| mgzip | member | as gzip, with an `MZ` subfield of SLEN 4 | CRC-32 and ISIZE | the `MZ` size of the failed member |
| lzip | member | `LZIP`, version 1, a coded dictionary size of 2¹² to 2²⁹ | CRC-32, data size, member size | the failed member's trailer |
| zstd | frame | magic `28 b5 2f fd`, reserved bit zero, a block chain that ends in a last block | XXH64 content checksum, when the frame has one | the seek table |
| LZ4 | frame | magic `04 22 4d 18`, version `01`, the header checksum byte | block checksums, the content checksum, when the frame has them | none |
| LZ4 | independent block | (inside a frame whose flags set block independence) | its block checksum, when the frame has them | the failed block's size field |

- **bzip2.** A resumed segment uses
  `Bzip2BlockStart(bit, 9, combined=None, unchecked_end=True)`: level 9 accepts every
  block size, and the block CRC is the check. A block right after a byte-aligned `BZh`
  header starts its segment at that header instead, decoded as a stream from its start,
  whose combined CRC is checked (a concatenated file's next stream). At the end of a
  resumed stream the combined CRC cannot be checked, since it folds in the lost blocks.
  The decode goes on into the next stream of a concatenated file (pbzip2), whose
  combined CRC is checked as usual. The output of a block whose CRC fails is dropped, as
  today.
- **xz block finder: any byte, not 4-byte steps.** LZMA2 is the last filter of every
  xz block liblzma writes or reads, so its three filter-flag bytes end the header's
  filter list. The header's size byte puts its end at the next 4-byte boundary after
  zero padding. The finder looks for `21 01`, checks the dictionary byte, tries each
  header start in the 40 bytes before it whose size byte fits, and runs the CRC-32 only
  then. It finds headers at any offset, so a gap whose length is not a multiple of 4
  does not hide them. Measured below: about 1 GB/s, against 18 MB/s for a CRC at every
  4-byte step, which also missed every block after a 65 539-byte gap (82 headers found
  of 164).
- **xz check type.** From the stream header; when the header is lost, from the footer's
  flags (CRC-32). When both are lost, the distance between the block's data end (with
  its padding) and the next block header found gives the order to try: 0, 4, 8 or 32
  bytes suggests None, CRC-32, CRC-64 or SHA-256. The distance alone is not evidence
  that the next header is adjacent (bytes may be lost between them), so the driver
  tries each type in that order, then the others, and takes the first whose check
  verifies. `Check=None` verifies nothing: it is taken only when the distance is 0 and
  the next header found passes its CRC-32, and the block's members stay at `LENGTH`
  (§9). When no type verifies, the unit has failed. The last block of a stream has no
  next header: its distance is to the index, when one is found, else unknown, and
  every type is tried. The block decodes behind a synthetic stream header, as
  `_XzBlockResume` does.
- **gzip.** A single-member `.gz` gains nothing in this step: there is no restart point
  inside a member before step 10. Multi-member files gain: concatenated `.gz` files,
  BGZF and mgzip. `pigz -i` writes one member, so it gains nothing.
- **zstd.** Blocks inside a frame share the window, so only frames are restart points.
  A single-frame `.zst` (the `zstd` default) gains nothing. Skippable frames are walked
  past and give no output.
- **LZ4.** The library names no failed block, so the blocks up to the last byte the
  frame handed out are passed over by their sizes, and the ones after are decoded until
  one fails. When the block after it fails too, the size stored for that one gives the
  next target, and so on to the first block that decodes: a size chain that holds is
  followed, not dropped. A frame without block independence (`lz4 -BD`) restarts only at
  the next frame. A broken size chain inside a frame restarts at the next frame too.
  Without block checksums, damage inside a block may decode without an error, and only
  the content checksum at the frame's end fails: the segment then does not split, and
  only the container search (§5) can go on.
- **Codecs without restart points** (§Not in this change): damage in the codec ends
  the decoded stream, as in step 3. The container's search (§5) still runs on the bytes
  decoded before it. A single-file stream of such a codec records `SALVAGE_UNAVAILABLE`.

### 4. When the decoded offset stays known

A segment's `decoded_start` is **known** only when the decoded size of every byte lost
before it (§1: the failed unit's size minus the prefix it handed out) comes from a field
a check covers. A size field that no check covers is a **hint**: it predicts where the
next header lies, and the walk tries that header first (§5), but the offset stays
unknown until a header there passes and is confirmed. An unchecked size is never
reported as an offset (DR-1: a wrong offset is a wrong value).

The failed unit's own trailer is the weakest case: it belongs to the unit that failed,
so it may itself be the damage. A BGZF BSIZE that lands on the next member header
proves where the member ends, not what its ISIZE says.

| Codec | Decoded size of the lost unit | After a gap |
| --- | --- | --- |
| xz, index intact | the index record (CRC-32) | known |
| xz, index lost | the failed block's header, when it passes its CRC-32, stores the uncompressed size, and its compressed size lands on the next block found (`xz -T` writes both sizes) | known, else unknown |
| bzip2 | not stored | unknown |
| gzip | ISIZE, but nothing confirms where the failed member ends | unknown |
| BGZF | ISIZE of the failed member (at most 64 KiB), when BSIZE lands on the next member header | hint |
| mgzip | ISIZE, when the `MZ` size lands on the next member header (ISIZE is modulo 2³², as `bgzf_index.py` notes) | hint |
| lzip | the trailer's data size, when its member size equals the distance from the failed member's start to the next member found | hint |
| zstd, seek table intact | the table's record (the table has no checksum; only the sum of the compressed sizes is checked) | hint; known when it equals the failed frame's `Frame_Content_Size` and that frame's header passes |
| zstd, no seek table | `Frame_Content_Size`, when the failed frame's header parses and its block chain ends exactly at the next frame found | hint |
| LZ4 independent block | the frame's content size, when it is stored and only this block of the frame is lost, but only after a decode of the rest of the frame to subtract it: not built, since the search needs no offset | unknown |
| LZ4 frame | the failed frame's content size, when stored and its block chain ends at the next frame | hint |

A hint becomes a known offset when the walk confirms the header it predicts: the TAR,
CPIO or ar header at the predicted offset passes, and the block after its data confirms
it as step 3 confirms a found member. Nothing the search would find comes before it in
the segment: a size too small by whole members points at a later member's header, and
going on there would skip the intact ones before it. So a hint never lists less than the
search does. An archive stored in the lost member's data has headers there too; the
search then runs, and lists them, as it does without a hint. The walk looks there once,
when it moves to the segment (`SalvageSegments.confirm_hint`), and before it searches:
from then on the segment is a known or an unknown one, and a header that passes with
nothing to confirm it is left for the search to list. The look decodes the first
member's data once, and the walk does not decode it again: the segments' stream keeps
both headers, so the walk reads them from memory (`SegmentedStream.remember`). After a
wrong hint, the walk decodes again what the look decoded, once: from the segment's first
byte to the hinted place, and past it at most the size that the header there declares.
The archive's own sizes say how far the look goes, so what it decodes counts against
`max_search_bytes`, and a look that would take more than is left is not made: the hint
stays a hint. After a wrong hint, the search examines those bytes again and counts them
again, so a wrong size can use up to half of what is left. Counting the look only when
it succeeds would let a hostile file make one free look after each damaged unit. Several
lost units in a row give a hint too, when the sizes of each lead to the next and the
last lands on the segment. Once a segment's offset is unknown, every later segment's
offset is unknown too: an offset counts from the start of the stream.

### 5. Container walks over segments

The container reader (TAR; CPIO and ar the same way) walks segment 1 as today. Where
segment 1 ends on codec damage, the walk is at some member, with the next header
expected at decoded offset `H`. The walk then moves to the next segment `s`, which
starts at decoded offset `S` (known or not).

**The phase.** A container's headers sit at a fixed step (TAR 512, CPIO `newc`/`crc` 4,
ar 2, CPIO `odc` 1) from the archive's start. The walk's **phase is proven** at a
position when:

- the layer is the file (step 3's search is unchanged), or
- the codec fixes each unit's decoded byte count before or when its bytes are handed out
  (**count-exact**: bzip2, whose output passes its block CRC first; xz, whose LZMA2
  chunk headers give each chunk's size), and either the segment's offset is known or the
  walk is on a chain that started at a header found earlier in the same segment that
  passes and is **confirmed** (the block after its data passes too, as step 3 confirms
  a found member). One header that passes its checksum and magic is strong, but a
  header inside a member's data passes as well, so the phase waits for the same
  confirmation the search uses, and lasts only for that header's chain.

DEFLATE (gzip, BGZF, mgzip), LZMA1 (lzip), zstd and LZ4 are not count-exact: a damaged
byte can change how many bytes come out before the unit's check fails at its end (the
salvage design's §3, point 5). In their layers the phase is never proven.

**The rules.**

| Situation | What the walk does |
| --- | --- |
| Offset known or hinted, and `H ≥ S` (the next header lies after the gap) | Go on at `H` as the normal walk; the header there must pass as any header. When it does not, search from `S`, the segment's first byte: the bytes from `S` to `H` were never searched, so this stays within Q7. A hinted offset becomes known when that header is confirmed (§4) |
| Offset known or hinted, and `H < S` (the header was in the lost bytes) | Search from `S` |
| Offset unknown | Search from the segment's first byte |
| Any search, phase proven | Step 3's search, at the container's step, at the proven phase |
| Any search, phase not proven | ustar/GNU/PAX magic at every byte offset, then the checksum; CPIO magic and ar's header end at every byte |
| A header found by an unaligned search | The walk goes on from it at the container's step (it realigns) for the chain it starts. When the walk falls back to a search, that search is unaligned again: a tar stored in a member at an offset that is not a multiple of 512 makes a chain of its own, and locking the segment to its phase would hide every outer header after it (davitf, D1 on #1916, 2026-12-03) |
| A size that points past the end of its segment's offsets | The chain ends where its segment ends, as a read of that segment past its bytes: only a search moves the walk to another segment. Otherwise a walk started over, which finds the next segment mounted already, would read the size into that segment and list what the first walk did not |
| v7 TAR headers | Searched only at a proven phase, where they pass as on main (step 3 takes v7 and ustar headers wherever its aligned search runs). An unaligned search takes only headers with magic: a v7 header has nothing to anchor on |

- Not-proven searches run in a DEFLATE, LZMA1, zstd or LZ4 layer at any damage the walk
  meets, not only after a codec gap: the codec reports a shifted byte count only at its
  check, after the walk has read past it. This is the ruling's case where the codec does
  not see the gap. Measured below (§Measurements, gzip): 1 035 → 1 235 members of 1 280.
- The step of a search is decided before it starts. No range is searched aligned and
  then again unaligned (Q7).
- A member whose data spans a gap is listed by whichever walk reached its header. Its
  read gives the bytes before the hole and raises (Q5). Nothing reads the bytes after
  the hole for it.
- A member found in segment `s` records `s` in its span (`TarSpan.segment`), and its
  data offset counts from the segment's start when the offset is unknown. Its read opens
  segment `s` at that offset.
- A member the walk reaches after a gap, without a search (first row), is flagged
  `MEMBER_FOUND_BY_SCAN` with `method="stream_segment"`. With a known offset, nothing is
  in `unchecked` and `decoded_offset_known=True`: its position follows from it. At a
  hinted offset it gets those only when its header is confirmed (§4). When it is not,
  the search finds it, and it is listed as a search find is: `"position"` in
  `unchecked`, `decoded_offset_known=False`, and `offset` counted from the segment's
  first byte. A member found by a search has `method="header_search"` and `"position"`
  in `unchecked`, as in step 3.
- A clean end (the end marker) found in a later segment ends the walk, as in step 3.
- **Extended headers across a gap.** A PAX `x`, GNU `L` or `K` record applies only to
  the header that follows it in the same segment. One that a gap separates from its
  member is dropped, as a chain that makes no member is today; the member after the gap
  is listed by its own header, with `"name"` in `unchecked` when that name field is
  full. A PAX `g` record follows #1774's rule: a global header the walk did not confirm
  changes nothing after it, and each search starts from the records in force where it
  starts (§5.1).

#### 5.1 Segments and the two-pass TAR walk

#1774 walks a TAR over a codec in two passes. Pass 1 reads the layer forward once and
records the found members' data it read past without searching as **gaps**. Pass 2
goes back once to the first gap and searches the gaps in order. A re-walk then decides
the held members again where a gap changed what the one pass would read. Segments fit
under it as follows:

- A segment is one more offset space in the codec layer. A pass-1 gap, the offsets
  pass 1 keeps to confirm from (its found headers, its listed members' headers, the
  clean end), and each `_Gap`'s state carry the segment they are in. A gap never spans
  two segments: the codec damage that ends a segment ends the gap before it there.
- Where today codec damage ends the TAR search (`_salvage_next` returns nothing on a
  `CorruptionError` from the codec), the walk moves to the next segment and goes on by
  the §5 rules.
- Pass 2's one rewind goes to the start of the first gap's segment unit, as the
  segment's read does for any seek (§1: a seek resumes at the nearest unit start at or
  before the target). The layer still decodes at most twice per segment, plus the trial
  decode of each later segment's first unit (§2).
- A question pass 2 asks about a position in another segment than its gap's is
  answered from what pass 1 kept for that segment.
- The re-walk stops at a segment's end, as it stops at the next gap's start.



### 6. Single-file streams: later segments as members

- **Member 1** is the default member, unchanged: same name, fields, bytes, diagnostics,
  and the same error where its decode stops.
- **Each later segment `n`** is one more member, `FILE`, named
  `<member 1's name>.segment-<n>`, `n` with at least four digits
  (`data.txt.segment-0002`). `n` is the segment's number: the stream's start is segment
  1, so the first added member is `0002`. The name is at the top level, as §7.3 gives it
  (Open question 1, ruled 2026-12-01). Main's `MEMBER_NAME_UNKNOWN` docstring
  says the name is under `__salvaged__/`, as 7z lists its content members; it changes
  to name both forms.
- Its `size` is known when the structure gives every unit's decoded size (xz index, lzip
  trailers, BGZF walk, zstd seek table), as it gives member 1's on main, and covers
  only the segment's own units: the failed unit's size fields are never used (§4).
  Otherwise it is `None` until a read reaches its end. It
  has no `mtime`: a later gzip member's `MTIME` and `FNAME` are not used, as for member
  1 (`format-single-file-compressors`).
- It carries **`MEMBER_NAME_UNKNOWN` only**, one salvage code per member, as step 5
  defines it: `SalvageScanContext` with `method="content"`, the value step 5 gave this
  code (Open question 6, ruled 2026-12-01), `segment=n`, `offset` (its first
  byte's decoded offset, or 0 with `decoded_offset_known=False`), and `unchecked`
  holding `"name"`, plus `"position"` when the offset is unknown. `segment` tells a
  stream segment from a 7z packed stream; the code–method table on main
  (`MEMBER_NAME_UNKNOWN: {"content"}`) stays as it is.
- **Listing stays lazy.** Opening decodes only what it decodes today: on a seekable
  source, `SingleFileReader._validate_at_open` decodes one byte so that a stream that
  is not the codec's raises at open. The probe stays. Under salvage, a probe that
  fails with a damage error at the first unit, with the codec's magic intact, does not
  raise: it starts the segment search (§10), and segment 1 holds no bytes. The
  iterator yields member 1 before any further decode. Asking for the next member
  decodes the stream to its first damage (reusing the decode of a read that got
  there), then finds the next segment. A pass (`stream_members()`) decodes each unit
  once, except the first unit of each later segment, which the trial decode (§2) also
  decodes; `members()` followed by reads decodes twice. On an intact stream,
  `members()` in salvage mode decodes the whole stream once to learn that there is no
  damage. So under `salvage=True` the single-file reader reports
  `ListingCost.REQUIRES_DECOMPRESSION`, not `INDEXED` ("exactly one member, always" no
  longer holds); `AccessCost.DIRECT` stays, since each segment member reads from its own
  segment. The `INDEXED` docstring example in `cost.py` changes in that PR.
- A segment's read ends where the codec ends it: at the end of the stream, or with the
  error of the unit that failed.

### 7. Searched once per layer

- **Layers.** The file is one layer; each decoded stream is one more. A `.tar.xz` has
  two. **Nested readers** follow main's rule since #1774, and Q9: the segment driver
  runs wherever the codec's input is seekable. A deb's tars on a plain file are read
  through a seekable view of the member, so segments run in a deb's `data.tar.xz`;
  their `segment` and `offset` count in the inner reader's codec layer, with the inner
  reader's own `SalvageState`. A nested reader built forward only (`streaming=True`
  over a member's stream) keeps main's behaviour: a TAR runs its one forward search,
  and codec damage ends its walk with no segments; CPIO and ar record
  `SALVAGE_UNAVAILABLE` with `reason="forward_only_reader"`.
- **Search cursors.** `SalvageState` keys its forward-only cursor by `(layer,
  volume_index)` today, and refuses to move one back, except through
  `revisiting(layer, start, stop)`, which #1774's pass 2 uses to search a gap and which
  restores the position afterwards (it writes the key `(layer, None)`). Each segment
  is its own offset space in its decoded layer, so the key gains the segment: `(layer,
  volume_index, segment)`, with `None` for a layer that has no segments, and
  `revisiting` takes the volume and the segment like the other position methods, since
  §5.1 puts gaps in several segments. The codec layer's cursor stays keyed as today.
  `searched_bytes`, the budget, stays shared across all of them.
- **Codec layer.** Per gap, one forward cursor over the compressed bytes, from `u + 1`.
  It never moves back. Bytes a structure step jumps over are not searched and not
  counted; when the target fails (§2), the search covers them from `u + 1`. Bytes the
  finder examines count once against `max_search_bytes`.
- **Trial decodes.** The input fed to a trial decode counts against `max_search_bytes`.
  A trial that passes is the next segment's first unit and claims it. A trial that
  fails feeds bytes that the finder then examines again after the candidate, so a byte
  counts once more for each trial fed it (Open question 2). The first call of a trial
  is fed a few KiB and each later one twice as much, so a candidate that fails in its
  first bytes charges little. Each candidate has passed a
  header check of at least 27 bits first (gzip; 32 to 48 bits for the others), so on
  real data a false trial is rare. Crafted input can plant a false header every few
  bytes, so two more steps keep the search linear (DR-9). A pure check of the unit's
  header past its magic (for bzip2: the start pointer, the byte map, the table and
  selector counts, the code lengths) refuses a candidate before a decoder is built.
  The work of the trials that fail (header-check reads, input fed, and 4 KiB for each
  decoder built, 64 KiB under `process_isolation`, whose child costs about 60 ms a
  decoder) stays within four times the bytes the finder examined, plus 1 MiB,
  with or without `max_search_bytes`; past that the search ends with a `search_limit`
  record. A trial that passes is outside this bound: its input is a real unit that no
  later search reads again.
  A structure step that tries several units (LZ4's blocks) charges each one that fails
  before it builds the next decoder. The bytes it passes over with them count as
  examined.
- **Decoded layer.** Segments do not overlap, and the container's search cursor in a
  segment only moves forward. Each decoded byte is searched at most once.
- **Decoding** is not searching: segment reads and trial decodes count against
  `DecoderLimits` and the ratio guard, never against `max_search_bytes`. Every decode a
  salvage listing does on its own (trial decodes, the single-file listing decode of §6,
  the TAR walk's decode of later segments) counts toward `max_decoded_bytes` and the
  archive-wide `max_ratio` as one running total over the listing, across segments and
  trials, not one count per trial. Only the per-member ratio check may run per segment.
  A segment's first unit is decoded twice, by its trial and by the read. The ratio is
  about what the archive holds, so it counts that unit once: a gzip member has no size
  bound, and counting it twice would refuse a file at half the caller's ratio.
  `max_decoded_bytes` caps the decode work of one listing, so it counts both decodes.
  The same holds for the good blocks of a failed LZ4 frame that the search decodes
  again to find the block that failed.
  So a crafted file of many small high-ratio units whose checks fail (94 bytes of bzip2
  decode to 44.8 MB) stops at `max_decoded_bytes`, uncapped `max_search_bytes` or not.
- When the budget runs out in either layer, step 3's rule applies: one
  `ARCHIVE_REGION_SKIPPED` with `length=None`, `reason="search_limit"`, nothing further,
  and the damage error names the limit. `max_search_bytes` stays uncapped by default
  (Q7); `docs/security.md` advises a cap for untrusted input in salvage mode.
- The retained diagnostics keep at most 256 records and count the rest
  (`dropped_count`), so the `search_limit` record can be dropped from
  `reader.diagnostics`. The tests read it through `on_diagnostic`, which sees every
  record; the error message names the limit either way.

### 8. Diagnostics

No new code: step 5 added `MEMBER_NAME_UNKNOWN`. The contexts on main keep every field
and value they have; this step only adds:

| Context | Change |
| --- | --- |
| `SalvageScanContext` | `method` (today `"header_search"`, `"held_link"`, `"header_repair"`, `"content"`, `"next_volume"`) adds `"stream_segment"`, for `MEMBER_FOUND_BY_SCAN` on a member the walk reached after a gap without a search (§5). New `segment: int \| None` (the segment the header or content is in, the stream's start being 1; `None` on a layer without segments) and `decoded_offset_known: bool = True` (when `False`, `offset` counts from the segment's first byte). `volume_index` stays |
| `RegionSkippedContext` | The same two fields. `reason` (today `"no_header"`, `"search_limit"`, `"report_limit"`) adds `"undecodable"`: compressed bytes from a unit that failed to the next unit that passed. `volume_index` stays |

The code–method table on main gains `"stream_segment"` for `MEMBER_FOUND_BY_SCAN`;
`MEMBER_NAME_UNKNOWN` keeps `{"content"}` (Open question 6).

- `layer` names the byte space `offset` and `length` count in, as in step 3: `"archive"`
  for the file, the codec's name (`"bzip2"`, `"xz"`, `"gzip"`, `"lzip"`, `"zstd"`,
  `"lz4"`) for bytes that codec decoded. A codec's own skipped range is in the layer of
  its input: `"archive"` for a `.tar.bz2`.
- `format` is the reader's format, as in step 3.
- The region records share `max_reported_regions` across layers.

### 9. Verification levels

Members of segment 1 keep the 2026-11-04 rule. For what only salvage reaches (Q18):

| Member | `verifiable` |
| --- | --- |
| `.segment-<n>`, every unit carries a data check (bzip2; xz with a check; gzip, BGZF, mgzip, lzip; zstd frames with checksums; LZ4 with block checksums, or whole frames with content checksums) | `CHECKSUM` |
| `.segment-<n>`, every unit stores its decoded size, not all carry a data check | `LENGTH` |
| `.segment-<n>`, otherwise | `UNLOCKED` (no length to check, §9 of the design) |
| TAR, CPIO or ar member in a later segment | the format's own level (`LENGTH` for TAR), raised to `CHECKSUM` when the segment's unit checks cover its bytes (the existing `_refresh_member_levels`, per segment) |

- A later segment cannot reach the stream's whole-stream check (bzip2's combined CRC,
  the xz index digest, a single gzip member's CRC across the gap). Its members are not
  failures of `verify_all()` for that reason alone; they fail when their own read fails.
- The caveat of `checked_spans.py` stays: a whole bzip2 block cut out exactly between
  two intact markers is no gap to the decoder, and a member across it rises with the
  next block's bytes. In segment 1 the combined CRC still catches it; in a later
  segment nothing does.

### 10. Lost start

Step 3's lost-start rule (Q14) reaches codecs here: with `salvage=True`, when detection
finds no format and `format=` or the extension (`.bz2`, `.tar.xz`, ...) names a codec
this step supports, the driver starts with the codec's finder at offset 0. Segment 1
then holds no bytes and has no member; `ARCHIVE_REGION_SKIPPED` covers the bytes before
the first unit found. A single-file stream lists `.segment-0002` onwards; a compressed
TAR walks every segment with an unknown offset. When nothing is found, the open raises
as it does today.

**A damaged first unit with its magic intact.** Detection finds the codec, and the
damage shows at the open probe (§6) or at the TAR walk's first step over the codec.
Under salvage neither raises: segment 1 holds the bytes the default hands out before the
damage (none, when the probe fails first), and the segment search starts after the
failed unit's start, as at any later damage. Without salvage, both raise as today.

Detection cannot see the TAR, CPIO or ar archive inside a first unit that does not
decode, and answers with the bare codec. A single-file reader would then list the rest
as one blob, where the same file with its start *gone* lists members. So in salvage
mode, when the detection probe of the decoded head meets damage and the extension names
one of those containers over the codec found, detection answers with that format
(`GUESS`, `detected_by="extension"`). A head that decodes, or that is cut short, keeps
today's answer. Damage that a unit's check finds only at its end can give a head of
wrong bytes that decodes; detection then keeps the bare codec, and `format=` names the
container. `detect_format(config=)` with the same config agrees; without salvage
`detect_format()` does not change.

### 11. Accelerators, isolation, limits

- Segment 1 decodes as the default does, rapidgzip and the bzip2 accelerator included.
- Later segments and trial decodes use the standard library decoders (and the pure
  `Bzip2BlockDecompressor`), never an accelerator: an accelerator decodes a whole stream
  from its start.
- `process_isolation` applies to them unchanged. Salvage feeds native decoders far more
  malformed input than the default; the fuzz harness gets a salvage entry point per
  codec (§10.1 of the design).
- `DecoderLimits` apply to every segment read and trial decode, and their totals run
  over the whole listing (§7): a trial's output counts toward `max_decoded_bytes` and
  the archive-wide ratio, where the segment it finds adds only what follows that
  output. A limit error inside a trial ends the segment search with that
  error, as any limit ends a listing; it is not a failed candidate. An intact
  single-file stream larger than `max_decoded_bytes` with `salvage=True` lists member 1,
  and `members_report()` then ends in the limit error, since the listing decodes the
  whole stream (§6).

### 12. What a caller does with a damaged `.tar.bz2`

Nothing new in the API: these are the calls a caller makes today, with what segments
change in their result. One end-to-end test covers each.

```python
with open_archive("backup.tar.bz2", salvage=True) as reader:
    report = reader.members_report()     # the members of every segment, then the error
    for member in report.members:
        ...                              # MEMBER_FOUND_BY_SCAN tells the found ones
    report.error                         # the default's damage error, or None
    with reader.open(member) as f:       # a member of segment 2 reads from segment 2
        f.read()
```

- `members_report()` returns the members of every segment and the damage error the
  default would raise. `members()` raises that error and returns nothing, as today: a
  caller who wants the salvaged list asks for the report.
- `reader.open(member)` reads a later segment's member from its own segment. A member
  whose data spans a gap reads to the hole and raises (Q5).
- `extract_all(on_error="keep_partial")` extracts the members of every segment. When
  the listing ends in damage, the call raises at the end, as today, and a note on the
  error names each partial file it kept, the member across a gap among them.
- `stream_members()` decodes each unit once, except each later segment's first unit
  (§6).

### 13. What this step does not list

- **Decoded bytes with no header after a gap, inside a container.** In a compressed
  TAR, the bytes from a segment's start to the first header the walk finds belong to a
  member whose header was lost. This step does not list them: there is no name, size
  or type to give them, and `reader.open` of a member across the gap stops at the hole
  (§5). 7z lists headerless content as `__salvaged__/7z-stream-NNNN.bin`
  (`method="content"`); a later step can list a segment's headerless start the same way
  (`__salvaged__/<layer>-segment-NNNN.bin`) (Open question 7, ruled 2026-12-01).
- **A single-file stream's later segments** are listed (§6): there the segment is the
  whole content, so nothing is lost by listing it raw.
- **Raw access to a segment's decoded bytes** through a public API, outside the
  listing: not in this step.

## Measurements

Prototypes in the session scratch directory, pure Python on Python 3.13, one run each,
on the session container. Corpus: a 21.8 MB GNU TAR of 160 members, one in four random
bytes (10-200 KB), the others word text, compressed with `bzip2 -9`,
`xz -T2 --block-size=128KiB`, `bgzip`, `gzip -9`. A member counts when its SHA-1 equals
the original's.

**Finder speeds.**

| Finder | Speed | False headers |
| --- | ---: | ---: |
| bzip2 block magic, archivey's `find_markers` (16 shifted patterns, `bytes.find`) | 131-133 MB/s | 0 in 4 MB random |
| xz block header, CRC-32 at every 4-byte step (the design's prototype) | 17.6 MB/s | 0 |
| xz block header, anchored on `21 01` at any byte (this design) | 1 146 MB/s random, 870 MB/s real | 0 |
| `bytes.find` of gzip, zstd, LZ4, lzip magic, and TAR `ustar` | 1 370-1 950 MB/s | 0 raw hits in 16 MB random |

The salvage design's §3 table gave 25 MB/s for the bzip2 finder and 7 MB/s for the xz
finder. Both are now far below the decode cost.

**Recovery** (members of 160 recovered by segments, then a TAR scan, unaligned in every
segment).

| Damage | `.tar.bz2` | `.tar.xz` (167 blocks) | BGZF |
| --- | ---: | ---: | ---: |
| none | 160 | 160 | 160 |
| 4 KiB zeroed at 30 % | 152 (38 in segment 1) | 157 | 158 (offset kept) |
| 65 539 bytes deleted at 50 % | 146 (71 in segment 1) | 157 | 157 (offset lost: 76 by an aligned walk) |
| two bytes flipped, 20 % and 60 % | 145 (24 in segment 1) | 158 | 158 (offset kept) |
| cut at 75 % | 111 (111) | 111 | |
| first 4 KiB deleted (lost start) | 153 | 157 | |

- bzip2 trial decodes fed 0.95-1.01 × the file: the trials are the segment decodes, with
  no false candidates. Each case took 0.6-0.9 s.
- The xz anchored finder found all 164 headers after the 65 539-byte gap; the 4-byte
  step found 82.
- BGZF: with the offset kept, an aligned walk from the known offset recovers as many as
  an unaligned search. After the odd-length gap it recovers 76, an unaligned search 157:
  the reason an offset is used only when a structure confirms it.

**gzip, one flipped byte, no restart** (8 runs, flips at seeded random offsets). zlib
decoded past the flip in every run before it raised. Step 3's aligned search over the
decoded bytes recovered 1 035 of 1 280 members; the unaligned search of §5 recovered
1 235. Two of the eight flips shifted the byte count (aligned 88 and 17, unaligned 155
and 150).

## Cost

- **Time on a damaged file:** the decode the default would do, plus, per gap, the finder
  over the lost compressed bytes (0.1-1.9 GB/s), one more decode of the next segment's
  first unit (bzip2 at most 900 KB of output, BGZF 64 KiB, an `xz -T` block about 3 ×
  the dictionary, a whole member or frame for gzip, mgzip, lzip and zstd), and the
  container's search over decoded bytes (`bytes.find` speed, then a checksum per hit).
- **Time on an intact file:** a compressed TAR costs nothing more (its walk decodes
  anyway). A single-file stream's `members()` decodes the stream once (§6).
- **Memory:** as the default: one decoder per open segment, bzip2's held block (at most
  46.6 MB), no copied decoder state.
- **Code:** about 2 000 lines and their tests, in nine PRs (`tasks.md`): the segment
  driver, the container walks, the single-file members, and one PR per codec family.

## Not in this change

- DEFLATE restart inside a damaged gzip, zlib or raw DEFLATE stream (step 10, Q11), and
  with it the determined-bytes record.
- LZMA1 (`.lzma`, raw LZMA), Brotli, PPMd, LZW (`.Z`): no restart point worth searching.
  LZMA2 dictionary resets in 7z folders are step 9.
- Framed codecs not listed in step 6: Snappy framed, bzip3, lzop, legacy LZ4, pbzx. They
  are block-resumable already and would fit the same driver (Open question 5).
- A combined-CRC check for bzip2 later segments from the stored block CRCs.
- Readable ranges after a hole (Q5, late step).

## Open questions

1. **Where do `.segment-<n>` members go? (ruled 2026-12-01: top level)** Q4 says content
   without a header goes under `__salvaged__/`; §7.3 lists `<stream name>.segment-<n>`
   without that prefix, and step 5 uses `__salvaged__/7z-stream-NNNN.bin`. **Recommend**
   the top level, beside member 1, as §7.3 shows: a single-file archive has one real
   member, so no name can collide, and an extraction puts the parts side by side, where
   a user joins them. With `__salvaged__/`, only the name in §6 changes.
2. **Trial decodes and "searched once". (settled 2026-11-30)** Every trial byte counts
   against `max_search_bytes`, with no separate cap, and `max_search_bytes` stays
   uncapped by default; `docs/security.md` advises a cap for untrusted input in salvage
   mode. A false candidate whose trial fails late feeds bytes the finder then examines
   again; real data has almost no false candidates (none in the measurements).
3. **(ruled 2026-11-30: yes)** **Unaligned search in non-count-exact layers at any
   damage, not only after a detected gap** (§5). This reads the ruling's "outer gap" as
   including a gap the codec does not report until its check. **Recommend** yes: same
   cost as the aligned search, and 1 035 → 1 235 of 1 280 in the gzip measurement.
4. **(ruled 2026-11-30: not used)** **LZ4's full-block convention.** The reference
   writer fills every block of a frame but the last, so a lost block's decoded size is
   usually the block maximum size, but the frame format does not require it.
   **Recommend** not using it: in an LZ4 layer the search is unaligned anyway, so it
   would gain only the offset in the diagnostics, and there a wrong value is the worst
   outcome (DR-1).
5. **(ruled 2026-11-30: deferred)** **The other framed codecs** (Snappy framed, bzip3,
   lzop, legacy LZ4, pbzx). **Recommend** a small follow-up change once this step's
   driver has landed, rather than adding them here; each needs only its finder and
   checks.
6. **The `method` of a segment member's `MEMBER_NAME_UNKNOWN` (ruled 2026-12-01:
   `"content"`).** Step 5 gave this code one method, `"content"` (content where no
   header names it), and the 7z design planned `"stream_segment"` for this step.
   **Recommend** `"content"`: a later segment of a single-file stream is exactly that,
   the new `segment` field tells it from a 7z packed stream, and the code–method table
   stays as it is. `"stream_segment"` stays the method of a TAR member the walk reaches
   after a gap (§5). Either way the docstring on main changes for the names (Open
   question 1).
7. **Headerless decoded bytes in a container (ruled 2026-12-01: not listed in this
   step).** A compressed TAR's bytes from a segment's start to its first header are not
   listed in this step (§13). **Recommend** stating that scope now and listing them
   later as `__salvaged__/<layer>-segment-NNNN.bin`, as 7z lists its headerless streams,
   if the salvage corpus shows content worth it. A public API for raw segment bytes is
   not planned.
