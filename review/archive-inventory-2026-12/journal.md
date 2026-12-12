# Development journal

## External-consumer phase

- PyPI JSON identified 0.6.0. The installed module was imported in isolated
  mode from the task venv. Consulted public Opening, Reading, Errors and
  Diagnostics, API reference and nested recipe sections. Repository sources,
  internal tests and prior reviews were deferred.
- Ordinary ZIP smoke test immediately rejected my assumption that
  CompressionMethod has the other archive enums' .name attribute. Recorded
  traceback before correcting using the public type reference. Static analysis
  was run after the first smoke attempt.
- Read the duplicate and provisional-state contracts before implementing the
  pass. Kept member identities across the loop, took a cached listing after
  completion and held back JSON until that point. I did not initially know
  whether cached listing and yielded occurrences would always agree.
- Designed hash completion as repeated bounded reads through EOF, rather than a
  single read of reported size, based on the documented truncation behavior.
  Kept Archivey's experimental verification levels separate from SHA-256.

## First working snapshot and first unusual cases

The ordinary implementation passed independent ZIP/TAR.GZ file hashes and
content equality and mypy, then was preserved at
`cf1e52c420f37f8b22e8feecda19e5aa724f1133` in the standalone scratch history.
Against that snapshot, seven harder tests passed and two failed:

1. A TAR cut exactly after its first padded member emitted
   `ARCHIVE_EOF_MARKER_MISSING` and still returned a successful forward loop.
   The app saved the diagnostic without acting on it, marked the prefix
   complete, and would compare it identical to itself. Preserve the recovered
   hash but gate membership and the overall result on structural diagnostics.
2. An explicit nonempty ZIP directory caused a false difference against its
   implicit TAR equivalent. This was the app's collection model.

A separate constructed ZIP omitted one physically present local record from
its central directory. On a pipe, the pass yielded it and retained its
payload, but the final cached listing dropped it. The first app only emitted
the cached listing and lost the observed occurrence (on a file Archivey did
not yield it at all). Keep both the final listing and the forward observations
and distinguish their membership. Both seekable and pipe correctly matched
the central-directory winner for deliberately reversed duplicate ZIP rows.
Both ZIP pipe link/type fixups worked because metadata was serialized late.

## Independent assessment before repository inspection

- Empty ZIP works by signature. Empty TAR has only zero blocks: unnamed
  seekable and pipe sources failed detection, a named file opened with an
  unconfirmed-extension diagnostic, and empty compressed TAR detected as raw
  gzip even with a filename. An explicit `format=` hint correctly inventories
  both forms, including from pipes. A naive "complete gzip" result here is
  correct for the detected bytes but can misrepresent user intent.
- A named, seekable member spool and `parent=` enabled TAR.GZ, ZIP, and 7z
  recursion on the same hash traversal. `stream_members()` streams cannot
  seek, even when the outer source can, so recursion intentionally stages
  bounded candidate bytes and hashes remaining bytes if a cap is hit.
- BZIP2 established a missing raw-stream size after EOF. Serialization must
  distinguish the final Archivey value from header provenance. The API has
  no unified origin field for this size transition.
- The incomplete comparison now treats absent membership as uncertain after
  structural failure. It can retain a confirmed TAR payload hash while
  suppressing a provisional ZIP pipe file digest until type is established.
- Reversed ZIP duplicate order, late ZIP symlink/directory metadata, CRC
  failure followed by a good ZIP member, gzip late CRC failure, TAR
  hardlinks, missing password, empty files, nested limit handling and
  interrupted traversal have independent fixtures. No library source or
  earlier review was used to build these cases.
