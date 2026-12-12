# Inventory and comparison JSON v1

The [inventory schema](src/archive_inventory/inventory.schema.json) uses JSON
Schema Draft 2020-12 and ships with the package. Comparison validates saved
inventories against that schema. The version covers the app's record shape and
semantics. Archivey diagnostic names, error class names, format names and codec
names are open-ended identifiers.

## Inventory

- `kind` is `archive-inventory`. `status` describes the requested operation as
  `complete`, `incomplete`, `failed` to open, or `interrupted`.
  `listing` independently describes how much membership was established.
  Structural advisories can make a successful library listing incomplete.
- `format.container` and `format.stream` are Archivey's detected format pair.
  The second field is the compression wrapping the whole archive, such as
  `gzip` on a TAR.GZ or `uncompressed` on a ZIP. Per-member compression chains
  appear in `metadata.compression`. A failed open can leave `format` null.
- `members` follows pass order, with any report-only recovery rows appended.
  `occurrence` is a zero-based index in this inventory. It is not a persistent
  library identifier. `raw_name_hex` preserves raw name bytes where exposed.
  `listing_state` is `listed` when reconciled with the complete listing,
  `unindexed` for observations omitted by the index, and `unconfirmed` when the
  listing is incomplete. For an unconfirmed row, `current` is null. Unindexed
  rows have `current: false`. Recovered metadata can be provisional.
- `metadata` holds Archivey's view of the archive metadata. Sizes are bytes.
  `size_source` describes a reported, read-inferred, unavailable or provisional
  size. The app identifies read-inferred sizes for raw compressed streams when
  size was unknown at yield. Other metadata is the reader's interpretation of
  the archive and may be normalized or derived by the reader. `modified` uses
  ISO 8601 with an offset only when the archive provided enough information.
  `mode` is a decimal integer containing Unix permission bits. Stored checksums
  use lowercase algorithm identifiers and hex bytes. Their presence is not
  evidence that verification succeeded.
- `content` reports bytes returned to the app, SHA-256 when a regular file reached
  EOF, and two independent Archivey verification levels. Both levels use the
  names `none`, `unlocked`, `length` and `checksum`. The stronger check may cover a
  single member, a compressed group or an entire stream. A completed hash on a
  recovered member can exist alongside incomplete archive-wide verification.
  Failure or an unconfirmed ZIP pipe file type can suppress a SHA-256.
- `diagnostics` records Archivey's aggregate code counts on the inventory and
  retained diagnostic codes on each member. The library can limit the number
  attached to members. `issues` records operational failures by stage and code,
  with missing component names or detection uncertainty where available.
- Nesting uses an embedded `nested.inventory` object. The unambiguous address of
  a child is the sequence of parent occurrence indexes followed by its own
  index. A filename containing a slash or any apparent delimiter is still a
  single archive-level name. `nested.status` records an ordinary detection miss,
  a scan attempt, a failed recognized child, a depth or size limit, or
  uncertainty. A child recognized but skipped for a limit includes its detected
  format when available. Format detection is bounded by Archivey and can miss formats it
  cannot recognize. `recursive_depth` stores the remaining depth at that level.

The document carries no command line, local source path, wall-clock scan time or
process IDs. Member names, archive-stored timestamps and diagnostic counts are
still input-dependent. A raw compressed stream's synthetic member name can depend
on the supplied basename. An intact seekable input and pipe can agree completely.
Source-dependent metadata, diagnostics and physically visible unindexed records
can make their documents differ even when the current views agree.

## Comparison

`kind` is `archive-comparison`. `status` is `identical`, `different` or
`incomplete`. An unusable side is also identified in `left_status` or
`right_status`. `content_only` identifies which comparison policy was used.

Entries are sorted by logical name. `changes` can contain `added`, `removed`,
`content`, `type`, `link_target`, or `metadata`. When none of those applies, it
contains either `uncertain` or `unchanged`. The `metadata` and `uncertain`
arrays give the affected field names. An entry can contain both a known change
and an uncertainty. `possible_renames` lists old and new paths for unique
equal-digest pairs among the added and removed regular files.
