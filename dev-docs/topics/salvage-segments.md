# Salvage past damage in a compressed stream

**In one minute.** Many compressed streams are rows of units that decode on their own:
bzip2 blocks, xz blocks, gzip members, zstd frames. By default the first unit that fails
ends the reading. In salvage mode (`ArchiveyConfig(salvage=SalvageLimits())`) archivey
looks for the next unit that decodes and goes on there. Each run of units with no lost
bytes between them is a **segment**; the start of the stream is segment 1. A TAR, CPIO
or ar archive inside goes on listing its members in the next segment, and a single file
such as `data.txt.bz2` lists each later segment as a member of its own
([Segment rules](../formats/single-file.md#segment-rules)). What salvage mode does in
every format is on [`salvage.md`](salvage.md).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Everything else on this page describes how it works today and may change.

| Guarantee | Why |
| --- | --- |
| Segment 1 is the default decode: the same bytes and the same error, with what a unit handed out before its check failed. An intact stream is one segment | Turning salvage on must never lose something that the default gives |
| A later segment starts only at a unit that decoded to its end and passed its check. A unit that stores no check has to end where its structure says | A few bytes that look like a header are common inside compressed data, and noise must not be listed as content |
| Each lost range is one `ARCHIVE_REGION_SKIPPED` with `reason="undecodable"`, counted in the bytes of the compressed input | It tells how much was lost, and where |
| A TAR, CPIO or ar walk that damage in the codec stops goes on in the next segment. It goes on at the next header when that header's place is known or confirmed, and otherwise searches from the segment's first byte | The files after the damage are what the caller is after |
| Where a hole or a miscounting codec leaves the header step unproven, the search tries every byte and takes only a header with a magic. A TAR's v7 header, which has none, is taken only at a proven step | A hole can shift what follows by any number of bytes. Without a magic to look for, a search at every byte would list noise as files |
| **An offset is given as known only when something confirms it.** A size that no check covers never becomes an offset by itself. A member whose place is not known has `decoded_offset_known=False`, an `offset` counted from its segment's first byte, and `"position"` in `unchecked` | A damaged size field would otherwise give a wrong place that looks certain |
| A member whose data spans a hole reads up to it and raises | Bytes from both sides joined together would look like a whole file |
| A header (PAX `x`, GNU `L` or `K`) that a hole separates from its member is dropped, and the member is listed by its own header | The records could belong to a member that was lost |
| A PAX `g` header that the walk found but did not confirm changes nothing for the members after it | One false header would rewrite the metadata of every later file |
| `max_search_bytes` counts the compressed bytes searched, what the trial decodes are fed, and what a walk decodes ahead to confirm an offset. With or without that limit, trial decodes that keep failing stop the search. Either way one `ARCHIVE_REGION_SKIPPED` says `search_limit`. A byte counts once, except where the look ahead does not confirm the offset: the search then examines those bytes again and counts them again, so such a look can use up to half of what is left | A crafted file must not cost far more than its size |
| What salvage decodes on its own counts toward `max_decoded_bytes` and the archive-wide ratio, and a limit error ends the search with that error | The limits hold for salvaged data too |
| When the start of the stream is lost or its first unit is damaged, the format from `format=`, or from the extension of the file's name, is searched for from the first byte. When nothing is found, the open fails as it does without salvage | The start is what detection looks at |

A nested archive that is read forward only has no segments: damage in the codec ends its
walk, after a TAR's one forward search.

## 1. Where each codec starts again

| Codec | Unit | What finds it | What it must pass |
| --- | --- | --- | --- |
| bzip2 | block | the 48-bit magic, at any bit | block CRC-32 |
| xz | block, stream | the index, else a header whose CRC-32 passes | the block's check, and the sizes its header stores |
| gzip, BGZF, mgzip | member | the size a BGZF or mgzip member stores, else the header | CRC-32 and ISIZE |
| lzip | member | the trailer's member size, else the header | CRC-32, data size, member size |
| zstd | frame | the seek table, else the header | content checksum, when present |
| LZ4 | frame, independent block | the size of each block, else the frame header with its checksum byte | block and content checksums, when present |

The structure is tried first. When the unit it points at does not pass, the search runs
from just after the start of the unit that failed, over the bytes the jump would have
passed. A unit that asks for what archivey does not support counts as damaged in a later
segment, since a damaged header reads the same. In the first segment it is still
`UnsupportedFeatureError` (DR-4). The format pages have the details:
[bzip2](../formats/bzip2.md), [xz](../formats/xz.md), [gzip](../formats/gzip.md), [zstd
and LZ4](../formats/zstd-lz4.md).

A stream written as one unit has nowhere to start again: `gzip`, `pigz`, the `zstd`
tool, and `xz` with one block.

## 2. Where a walk goes on

A TAR, CPIO or ar walk knows where its next header should be. What it does in a later
segment depends on what is known about the segment's place in the decoded stream:

1. **Known.** The xz index gives it, an xz block header does whose size lands on the
   next block, or a zstd seek table that agrees with the lost frames' own headers. The
   walk goes on at the next header. Such a member has `method="stream_segment"`.
2. **Hinted.** Another stored size (a BGZF or mgzip ISIZE, an lzip or zstd or LZ4 size)
   gives a place that nothing checks. The walk takes it when the expected header stands
   there, another header or the end mark follows it, and a search finds no header before
   it in the segment (`SalvageSegments.confirm_hint`).
3. **Unknown.** The walk searches from the segment's first byte.

After a hole of unknown size a header can stand at any byte, so that search tries every
byte until a header passes, and then goes on in the format's own steps. The same search
is used at any damage in a codec that hands bytes out before it checks them (gzip, lzip,
zstd, LZ4), because damage there can change how many bytes come out. bzip2 and xz give a
unit's bytes only when their count is right, so inside a segment whose place is proven
they are searched at the format's step. A search at every byte takes only headers with a
magic: a v7 TAR header has none, and is accepted only at a proven step.

## 3. Decisions

- **A stored size is a hint, never an offset.** An ISIZE that is too small by exactly
  some members points at a real header, and taking it would skip intact members. So the
  search for a header before the hinted place comes first.
- **The first unit of a segment decodes twice**, once as the trial and once when it is
  read. It counts once toward the archive-wide ratio and twice toward
  `max_decoded_bytes`: the ratio is about the archive, the other limit about work.
- **Failed trials have a bound of their own**: four times the bytes searched and 1 MiB.
  `max_search_bytes` has no default, and thousands of false headers would otherwise each
  cost a decode.

The full design is in
[`salvage-stream-segments`][salvage-stream-segments/design.md].

## 4. Verify

```bash
./scripts/test.sh tests/test_salvage_segments.py tests/test_salvage_segments_xz.py \
    tests/test_salvage_segments_gzip.py tests/test_salvage_segments_whole_unit.py \
    tests/test_salvage_segments_hints.py tests/test_tar_salvage_segments.py \
    tests/test_single_file_salvage.py \
    packages/archivey-package-formats/tests/test_salvage_cpio_ar_segments.py
```

The `salvage_<codec>` fuzz targets ([`fuzzing.md`](../fuzzing.md)) read a damaged stream
with salvage off and on, and fail when salvage changes a member the default gives.

[salvage-stream-segments/design.md]: https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/openspec/changes/archive/2026-12-23-salvage-stream-segments/design.md
