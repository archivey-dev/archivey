# Public `ArchiveReader.open_nested(member)`

## Why

Opening an archive stored inside another is the one task every agent in the 12-12
agent-API evaluation (11 of 11) and both example apps (open PRs 2066 and 2069) wrote by
hand. The correct hand-written version needs four things that nothing in the call
shape tells the caller:

1. `seekable_members=True` on the outer reader, or the member stream raises
   `StreamNotSeekableError` for a ZIP inside a ZIP (checked on main `ca37057`).
2. `seekable_members=True` again on every inner reader that will open a level below it
   (`open_archive` docstring: "The child does not take `seekable_members` from its
   parent").
3. `parent=outer`, or the inner reader starts a nest of its own and the nest totals
   (members, ratio, `max_nest_decoded_bytes`) do not hold.
4. The member stream kept open for as long as the inner reader is used.

One agent of eleven got this wrong in a way the hidden tests caught; most of the
others wrote the same 15-line helper. The docs recipe for nested uploads
(`docs/recipes.md`, "Archives inside the upload") copies each member to a temporary file
by hand.

There is also a cost trap in the hand-written version. A seekable member stream goes
back by decoding again from the start. An inner ZIP read through one decodes its outer
member several times: measured on main, a 6 MB inner ZIP inside a bzip2 or LZMA outer
member took 1.4 s and 1.9 s to read in order (one decode: 0.5 s and 0.4 s), and 25 s
and 62 s to read in reverse order, against about 0.5 s through a temporary copy
(design.md §Measurements).

## What Changes

- New method `ArchiveReader.open_nested(member, *, ...)`: opens the archive stored in
  `member` and returns a reader that has joined this reader's nest, as
  `open_archive(..., parent=self)` does today. The returned reader owns what it reads
  from, so the caller closes one thing.
- The outer reader needs no `seekable_members=True`. The member is read in place; a
  member that needs decoding keeps what it decodes in a temporary file, so nothing is
  decoded twice (design.md D2, Q1 ruled 12-14).
- **Every `seekable_members=True` stream gets the same mechanism** (Q1b ruled 12-14):
  it keeps nothing until its first backward seek that would decode again, then keeps
  decoded ranges; seek points, a few parked decoders and the kept ranges serve seeks.
  New field `SpoolLimits.max_seek_bytes` (1 GiB, 0 = today's behaviour), one allowance
  per nest.
- Detection sees the member's name, as it sees a file's name, so the inner archive is
  detected as it would be from the member extracted to a file.
- Keywords mirror `open_archive`'s usage keywords (`format`, `streaming`,
  `seekable_members`, `concurrent_operations`, `password`, `config`, `on_diagnostic`,
  `on_source_read`, `source_read_step`). `parent=`, `pipe=` and the deprecated
  `encoding=` are not offered.
- Errors are `open_archive`'s and `open()`'s, unchanged: `FormatDetectionError` for a
  member that is not an archive, `UnsupportedFeatureError` past the nine-archive chain,
  `ResourceLimitError` for the nest totals.
- Docs: `docs/recipes.md` nested recipe, `docs/security.md` and `docs/gotchas.md`
  `parent=` paragraphs, and the `open_archive` docstring point to `open_nested`.
  `open_archive(parent=)` stays as it is: it is how a caller nests a stream archivey
  did not open (a pass stream, a download).

Not breaking in API; a behaviour change for `seekable_members=True` (may write temporary
files), so `needs-minor`. New public names: one method, one config field (davi merges).
Release note: **Added** plus the behaviour line.
Target: 0.7.0.

Out of scope: a nested open inside a `stream_members()` pass (Q2); the
`max_nest_decoded_bytes` overrun (tracked internally, Q4); recursive helpers such as a
`walk_nested()`; any change to `ReaderContext.open_nested`, the plugin-side method that
lists an inner archive as members of the outer one.

## Capabilities

### Modified Capabilities

- `archive-reading`: the reader gains `open_nested`. The requirement is written into
  the spec in the implementation PR, after the open questions are ruled (OpenSpec
  changes no longer need spec deltas).

## Impact

- `src/archivey/reader.py` (`ArchiveReader.open_nested` and its docstring),
  `src/archivey/internal/base_reader.py` (implementation), `src/archivey/core.py`
  (shared open path, a detection name hint).
- `scripts/api_surface.py` output: one new method.
- Docs pages above; the agent-API harness (`find_deep` reference) gains an
  `open_nested` version.
