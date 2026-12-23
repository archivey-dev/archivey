# archive-reading — salvage stream segments delta

## ADDED Requirements

### Requirement: Container walks cross stream segments and search at a proven phase only

In salvage mode, a container reader that walks a decoded stream whose input is
seekable (TAR, CPIO, ar, and a deb's tars on a plain file, read through a seekable
view) SHALL, where a segment ends on codec damage, go on with the
next segment (`compressed-streams`):

- when the segment's offset is known or hinted (`compressed-streams`) and the next
  expected header lies at or after the segment's start, the walk SHALL go on there as
  the normal walk; when the header there does not pass, or a hinted offset is not
  confirmed by it, it SHALL search from the segment's first byte;
- otherwise it SHALL search from the segment's first byte.

The **phase** (the container's header step from the archive's start: TAR 512, CPIO
`newc`/`crc` 4, ar 2, CPIO `odc` 1) SHALL count as proven on the file layer, and in a
decoded layer only when its codec fixes each unit's byte count before or when the bytes
are handed out (bzip2, xz) and either the segment's offset is known or a header found
earlier in the same segment passed and was confirmed. A search at a proven phase SHALL
step at the container's step. Any other search SHALL test every byte offset for headers
that carry magic, and the walk SHALL go on from the first header that passes at the
container's step. The step of a search SHALL be fixed before it starts, so no range is
searched twice. Each segment SHALL have its own search cursor. In a nested reader,
`segment` and `offset` SHALL count in the inner reader's codec layer. A nested reader
built forward only SHALL keep the behaviour without segments: a TAR's one forward
search, codec damage ending its walk; CPIO and ar recording `SALVAGE_UNAVAILABLE` with
`reason="forward_only_reader"`. A member found in a later segment SHALL be read from
that segment; a member whose data spans a gap SHALL read to the hole and raise.

#### Scenario: walks over segments

| Case | Expected |
| --- | --- |
| `.tar.xz`, index intact, one block damaged in the middle of a member's data | The next header after the gap read by the normal walk; that member's read raises at the hole |
| `.tar.bz2`, one block damaged | Unaligned search in segment 2; aligned from the first header found |
| `.cpio.gz` (concatenated members), one member damaged | CPIO magic searched at every byte in segment 2 |
| BGZF `.tar.gz`, the failed member's ISIZE wrong | The header at the predicted offset fails; the search runs from segment 2's first byte |
| `.tar.bz2`, damaged; `members_report()`, `open()` of a segment-2 member, `extract_all(on_error="keep_partial")` | The report lists every segment's members and the damage error; the member reads from segment 2; the extraction raises at the end with a note naming the partial files |
| A deb's `data.tar.bz2`, one block damaged, on a plain file | Segments run in the inner layer; `segment=2` counts there |
| The same deb with `streaming=True` | No segments; the inner TAR's one forward search; codec damage ends the walk |
