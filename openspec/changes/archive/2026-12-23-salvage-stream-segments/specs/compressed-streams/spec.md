# compressed-streams — salvage stream segments delta

## ADDED Requirements

### Requirement: Salvage mode splits a damaged compressed stream into segments

In salvage mode, a compressed stream whose decode raises a damage error at one of
its units (a bzip2 block, an xz block or stream, a gzip, BGZF, mgzip or lzip member, a
zstd frame, an LZ4 frame or independent block) SHALL go on at the next unit that passes.
A **segment** SHALL be a run of units that decode one after the other with no lost bytes
between them. A stream SHALL split into segments only where bytes are lost; an intact
stream SHALL be one segment.

Segment 1 SHALL be the default decode, unchanged: the same bytes, seek points and error,
including the bytes a failed unit handed out before its check. The next segment's first
unit SHALL be found first from the codec's own structure (the xz index, the zstd seek
table, the BGZF or mgzip member size, the lzip trailer, the LZ4 block size), and else by
a forward search from the byte (bzip2: the bit) after the failed unit's start for a unit
whose header passes the codec's header check. Either way the first unit SHALL then
decode to its end and pass its check (or, without a check, end where its structure
says). When a structure target fails its header check or that decode, the search SHALL
run from the byte after the failed unit's start, over the bytes the jump would have
stepped over. (An LZ4 block that fails still gives the size to the block after it: the
search runs only once no block of the frame passes or a size is not one a writer
stores.) A candidate whose unit ends but fails its check SHALL claim its bytes only
when a size field lands on a header that passes (a BGZF BSIZE, an mgzip `MZ` size, an
lzip member size, an xz block header's compressed size); otherwise it, and a candidate
whose decode fails before its unit ends, SHALL claim nothing, and the search SHALL go on
at the byte (bzip2: the bit) after the candidate's start. No search SHALL start inside a
unit of a segment.

A later segment SHALL be decoded as the default decodes from offset 0, with standard
library decoders (never an accelerator), and SHALL hand out and raise what its codec
hands out and raises. Its offsets SHALL count from its first byte; its seek points SHALL
be its unit starts. `DecoderLimits` and `process_isolation` SHALL apply to it and to
each trial decode. Every decode a salvage listing does on its own (trial decodes, later
segments, the single-file listing decode) SHALL count toward `max_decoded_bytes` and the
archive-wide ratio as one running total over the listing, not one count per trial. The
first unit of a segment, which its trial and its read both decode, SHALL count once
toward the archive-wide ratio and twice toward `max_decoded_bytes`. The same SHALL hold
for the good blocks of a failed LZ4 frame that the search decodes again. A limit error
inside a trial decode SHALL end the segment search with that error; it SHALL NOT count
as a failed candidate.

#### Scenario: segments

| Case | Expected |
| --- | --- |
| Intact multi-block `.tar.bz2`, salvage on | One segment; same bytes as the default |
| `.tar.bz2` with a 4 KiB zeroed region | Segment 1 ends before the damaged block; segment 2 starts at the next block whose CRC passes |
| False bzip2 block magic inside a block's data, after damage | Its trial decode fails; the search goes on at the next bit |
| BGZF whose failed member's BSIZE points at a damaged member header | The jump is dropped; the search runs from the byte after the failed member's start |
| A damaged gzip member in a concatenated `.gz`, its end not corroborated | It claims nothing; the next member header inside its bytes is found |
| Single-block `.xz`, single-frame `.zst` or single-member `.gz`, damaged | No later segment; reads as the default |
| salvage off | No segment driver runs |
| Crafted `.bz2` of many small high-ratio blocks whose CRCs fail | The trials' output adds up; the listing stops at `max_decoded_bytes` and the error names it |

### Requirement: Each codec restarts at its own units, by its own checks

The finders and checks SHALL be:

| Codec | Unit | Header check | Unit check |
| --- | --- | --- | --- |
| bzip2 | block | 48-bit block magic at any bit offset | block CRC-32, before any of its output is handed out |
| xz | block | LZMA2 filter flags `21 01` with a dictionary byte ≤ 40, at any byte offset, ending a header whose size byte fits and whose CRC-32 passes | the block check and the sizes its header stores |
| xz | stream | stream magic and flags CRC-32 | as above |
| gzip | member | `1f 8b 08`, reserved flag bits zero, header CRC-16 when `FHCRC` is set | CRC-32 and ISIZE |
| BGZF / mgzip | member | as gzip, with a `BC` (SLEN 2) / `MZ` (SLEN 4) subfield | CRC-32 and ISIZE |
| lzip | member | `LZIP`, version 1, coded dictionary size 2¹² to 2²⁹ | CRC-32, data size, member size |
| zstd | frame | magic, reserved bit zero, a block chain ending in a last block | content checksum, when present |
| LZ4 | frame | magic, version `01`, header checksum byte | block and content checksums, when present |
| LZ4 | independent block | inside a frame with block independence | block checksum, when present |

A resumed bzip2 decode SHALL take the level of the last stream header seen, or 9, and
SHALL NOT check a combined stream CRC that folds in blocks before its start. The xz
check type SHALL come from the stream header, else the stream footer. When both are
lost, the distance from the block's data end to the next block header (0, 4, 8 or 32
bytes: None, CRC-32, CRC-64, SHA-256) SHALL only order the types tried, and the first
type whose check verifies SHALL be taken; `Check=None` SHALL be taken only at a distance
of 0 with the next header passing its CRC-32. When no type verifies, the unit has
failed. zstd skippable frames SHALL be passed over.
In a segment after the first, a unit that asks for what archivey does not support SHALL
end the segment as a damaged unit does: a damaged header reads the same way. (DR-4,
"unsupported is not corrupt", covers a valid file; past damage, a header that reads as
unsupported is more likely damaged.)

#### Scenario: restart points

| Case | Expected |
| --- | --- |
| `.tar.xz` from `xz -T2 --block-size=128KiB`, 65 539 bytes deleted mid-file | Every block header after the gap found; segment 2 starts at the first whose block decodes |
| `.xz` whose stream header is lost | Check type from the footer |
| `.xz` with header and footer lost, `Check=None` | Distance 0 and the next header passes: `Check=None`; the block's members stay at `LENGTH` |
| `.xz` with header and footer lost, bytes deleted before the next block header | The distance suggests a wrong type; the type whose check verifies is taken, or the unit fails |
| Last block of an `.xz` with header and footer lost | Every check type tried; no next header needed |
| BGZF with one damaged member | Segment 2 starts at the next member, by its BSIZE |
| Concatenated `.gz` with a damaged middle member | Segment 2 starts at the next member header |
| LZ4 frame with independent blocks and block checksums, one block damaged | Segment 2 starts at the next block, by the size chain |
| LZ4 frame with linked blocks (`-BD`), one block damaged | Segment 2 starts at the next frame, if any |

### Requirement: A segment's decoded offset is known only when a check covers the lost size

The **lost** decoded size before a later segment SHALL be the failed unit's decoded size
minus the prefix it handed out. A later segment's decoded offset SHALL be known only
when every lost size comes from a field a check covers: the xz index (CRC-32), or an xz
block header that passes its CRC-32 and whose compressed size lands on the next block. A
size field no check covers (a BGZF or mgzip ISIZE, an lzip trailer's data size, a zstd
seek-table entry or `Frame_Content_Size`, an LZ4 content size) SHALL be a hint: the
container walk SHALL try the header it predicts first, and the offset SHALL become known
only when that header passes and is confirmed, and a search at every byte finds no
header before it in the segment. A zstd seek-table entry that equals the failed frame's
`Frame_Content_Size` from a header that passes SHALL count as known. Otherwise, and for
every segment after a segment with an unknown offset, the offset SHALL be unknown, and
no unchecked size SHALL be reported as an offset.

#### Scenario: decoded offsets

| Case | Expected |
| --- | --- |
| `.tar.xz`, index intact, one block damaged | Segment 2's offset known |
| `.tar.bz2`, one block damaged | Unknown |
| BGZF, a 4 KiB zeroed region inside one member | Hinted; known once the TAR header at the predicted offset passes and is confirmed |
| BGZF, the failed member's ISIZE damaged | The header at the predicted offset fails; the walk searches from the segment's start; the offset stays unknown |
| BGZF, the ISIZE of the failed member too small by whole archive members | Another member's header is at the predicted offset; the search finds the ones before it, and lists them; unknown |
| BGZF, an odd-length gap across a member header | Unknown |
| Concatenated `.gz`, one member damaged | Unknown |
| `.gz` damaged in its last 64 KiB, zlib handed out a prefix | The prefix stays in segment 1; the lost size excludes it |

### Requirement: Segment searches are counted once per layer

The codec finder SHALL scan each gap's compressed bytes forward once, and each byte it
examines SHALL count once against `max_search_bytes`, which SHALL stay uncapped by
default. Each segment SHALL have its own forward search cursor in its decoded layer
(keyed by layer, volume and segment), and the budget SHALL be shared by all cursors. The
input fed to each trial decode SHALL also count. Bytes a structure step jumps over SHALL
NOT count. Decoding a segment SHALL NOT count against `max_search_bytes`, except what
the walk decodes ahead to confirm a hinted offset: that SHALL count, and the walk SHALL
NOT look ahead further than the budget left allows; the offset then stays unconfirmed.
When the header is not at the hinted offset, the search that follows examines those
bytes again, and they SHALL count again. When the budget runs out, step 3's
`search_limit` rule SHALL apply. With any `max_search_bytes`, `None` included, the
search SHALL also stop under that rule when the work of its trial decodes that failed
exceeds four times the bytes the finder examined plus 1 MiB; the record's message SHALL
name that bound. Each lost compressed range SHALL be one `ARCHIVE_REGION_SKIPPED` with
`reason="undecodable"`, in the layer of the codec's input.

#### Scenario: search accounting

| Case | Expected |
| --- | --- |
| `.tar.bz2` with one damaged block, `max_search_bytes=0` | Segment 1 only; one `search_limit` record, seen through `on_diagnostic`; the damage error names the limit |
| BGZF `.tar.gz` with a damaged block, whose member before it declares a size past `max_search_bytes` | The hinted offset is not looked at; the search runs from the segment's first byte within the budget |
| `.tar.bz2` with two damaged blocks | The TAR search in segment 3 starts at its offset 0 although segment 2's cursor is further on |
| `.tar.xz` with the index intact | No byte searched; the index gives the next block |
| `.tar.bz2` with one damaged block | One `ARCHIVE_REGION_SKIPPED(layer="archive", reason="undecodable")` |
| Crafted false block headers after a damaged block, default limits | One `search_limit` record whose message names the trial-work bound |

### Requirement: Salvage finds a compressed stream whose start is lost

In salvage mode, when detection finds no format and `format=` or the source name's
extension names a codec of this requirement's list, the codec's finder SHALL run from
offset 0. Segment 1 SHALL hold no bytes; `ARCHIVE_REGION_SKIPPED` SHALL cover the bytes
before the first unit found, and every later segment's offset SHALL be unknown. When no
unit is found, the open SHALL raise as it does without salvage.

When detection finds the codec but its first unit is damaged, the open probe and the
first step of a container walk SHALL NOT raise in salvage mode: segment 1 SHALL hold
what the default hands out before the damage, and the segment search SHALL start after
the failed unit's start. When detection's decode of the stream's first bytes fails on
that damage, and the extension names a TAR, CPIO or ar archive over the codec found,
detection SHALL answer, in salvage mode only, with the format the extension names.

#### Scenario: lost start of a compressed stream

| Case | Expected |
| --- | --- |
| `.tar.bz2` with its first 4 KiB deleted | TAR members from the first block found on, flagged |
| `.xz` with its first 4 KiB deleted | `data.segment-0002` and later members |
| Same file renamed `.bin`, no `format=` | Raises as today |
| `.bz2` whose first block is damaged, magic intact | Opens; `data` holds no bytes; `data.segment-0002` from the next block |
| `.tar.bz2` whose first block is damaged, no `format=` | TAR members of the later blocks |
| The same, salvage off | Raises at open as today |
