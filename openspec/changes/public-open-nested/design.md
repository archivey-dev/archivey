# Design: public `ArchiveReader.open_nested`

## Context

What a caller writes today to open an archive found inside another (checked on main
`ca37057`; the agent solutions are in the project's agent-API evaluation folder):

```python
with archivey.open_archive(path, seekable_members=True) as outer:
    for member in outer.members():
        if not member.is_file:
            continue
        with outer.open(member) as stream:
            try:
                inner = archivey.open_archive(
                    stream, parent=outer, seekable_members=True
                )
            except archivey.FormatDetectionError:
                continue
            with inner:
                ...
```

What each part does and what happens without it:

| Part | Without it |
| -- | -- |
| outer `seekable_members=True` | `StreamNotSeekableError` from the inner open, for every format (checked with a ZIP and a TAR inside a ZIP) |
| inner `seekable_members=True` | the level below that one raises the same error |
| `parent=outer` | the inner reader starts its own nest: the totals of `docs/security.md` ("These limits hold for each reader") do not hold across levels |
| `with outer.open(member)` around the inner reader | `open_archive` docstring: "Keep each member stream open while the reader opened from it is in use" |
| `pipe=True` instead of `seekable_members` | works for ZIP and TAR, with pipe-mode ZIP rules (types settle at the central directory); 7z, ISO and RAR without `unrar` 7 raise |

Two things already settled that this design builds on:

- `open_archive(parent=)` and the nest totals: davi's rulings of 11-13/11-14
  (nest-scoped limits, PR 1541): a child keeps its own limits, joins the parent's nest,
  config is inherited when none is given, no parent inference.
- Keyword vs config (davi, 11-28): `open_archive` keywords describe how calling code
  uses the reader; `ArchiveyConfig` describes how archivey handles the archive. So
  `open_nested` takes the usage keywords and a `config`, and adds no config field.

`ReaderContext.open_nested` (`src/archivey/formats.py`) is a different thing: a plugin
calls it to list an inner archive's members as members of the outer archive (a `.deb`'s
`data.tar.xz`). It shares the outer reader's limits instead of opening a reader of its
own. This change does not touch it.

## Goals / Non-Goals

**Goals:** one call, right by default, that gives the same reader a careful caller
gets by hand; no cost trap from backward seeks on a compressed member; one object to
close.

**Non-goals:** a recursive walker; nesting inside a `stream_members()` pass (Q2);
changing the nest totals or their bounds (Q4); new config fields.

## Decisions

### D1. Shape

```python
class ArchiveReader:
    @overload
    def open_nested(
        self,
        member: str | ArchiveMember,
        *,
        format: ArchiveFormat | str | None = None,
        streaming: Literal[False] = False,
        seekable_members: bool = False,
        concurrent_operations: bool = False,
        password: PasswordInput = None,
        config: ArchiveyConfig | None = None,
        on_diagnostic: OnDiagnostic | None = None,
        on_source_read: OnSourceRead | None = None,
        source_read_step: int | None = None,
    ) -> ArchiveReader: ...
    @overload
    def open_nested(self, member, *, streaming: bool, ...) -> ForwardArchiveReader: ...
```

- `member` is taken as `open()` takes it: an object this reader yielded, or a name
  (`KeyError` when unknown). Links are followed as `open()` follows them.
- Keyword defaults and meanings are `open_archive`'s. `config=None` uses the parent's
  config, as `parent=` does today; a given config can tighten the nest totals, never
  loosen them.
- `parent=` is implied. `pipe=` is not offered: the source is seekable (D2), so
  pipe-mode rules would only lose information. `encoding=` is deprecated and goes in
  0.7.0.
- Only on `ArchiveReader`: `ForwardArchiveReader` has no `open()` either (Q2).
- The returned reader owns its source: closing it closes the member stream and removes
  any temporary file. One lifetime rule and one busy rule hold whatever source D2 picks
  (in place, kept copy, or fallback), so caller code that works on one member works on
  every member:
  - **Lifetime.** Closing the outer reader closes every reader `open_nested` returned
    from it; a later call on one raises `ArchiveyUsageError`. (On main, a `parent=`
    reader over an `open()` stream already raises "its source has been closed" here,
    while one over a caller's own temporary file keeps working; `open_nested` takes the
    first rule for every source.)
  - **Busy.** The inner reader counts as an open stream of the outer reader until it
    closes: without `concurrent_operations=True` on the outer reader, a second `open()`
    or `open_nested()` raises `ArchiveyUsageError`. Depth-first use (every agent's)
    never hits this.
- `streaming=True` reads from the same source as `streaming=False` (D2), so the inner
  reader sees what a file would show (no pipe-mode ZIP rules), at the same cost: an
  inner ZIP still reads its directory at the end first, so its member is kept whole;
  an inner TAR read in one pass decodes forward once. The docstring states the cost.

### D2. Where the inner reader's bytes come from (Q1, ruled 12-14)

davi (12-14): "I don't like spooling usually, but don't like redecompress either", and
asked to avoid spooling when seeking inside the member is cheap. The recommendation is
**copy as you go**, which davi chose on 12-14 (Q1 card):

- The inner reader reads the outer member in place, through a member stream that can
  seek. When the member's bytes are the archive's bytes (stored and not encrypted, a
  slice of a seekable source), nothing is written: seeking it costs no decoding.
  Every member that has to be decoded takes the path below, deflate included, though
  deflate keeps a seek index: measured, its reverse-order reads cost 10 times the copy.
  A rule without a threshold does not change when a decoder gains or loses seek points
  (davi asked 12-14 how "seeks cheaply" is defined; this is the answer proposed). The
  reader knows this per member; the public `CostReceipt` cannot answer it, since it
  describes the archive and `access_cost` says only whether reading member N decodes
  earlier members.
- Otherwise, every byte decoded from the member is also written, once, to a temporary
  file that keeps decoded ranges (not only a prefix). Seek points and the file divide
  the work (davi asked 12-14 whether the rule defeats seek points):
  - A forward seek uses a seek point the file itself carries (xz block index, BGZF,
    multi-frame zstd, bzip2 block starts) to skip without decoding; nothing is written
    for the skipped bytes.
  - A backward seek into a decoded range reads the file and decodes nothing.
  - A backward seek outside every kept range uses the nearest seek point, or decodes
    from the start when there is none.
  Points archivey records while decoding (deflate checkpoints, decoder snapshots) only
  ever serve backward seeks, so on a member stream that keeps a file they go unused
  while the file has room; they still serve when `SpoolLimits.max_bytes` is 0 or full,
  and for `open_stream`, which keeps no file. Nothing is decoded twice while there is
  room, and the disk used is only what was decoded. An inner ZIP reads its central
  directory at the end first; over a member with file-carried seek points it skips the
  middle, otherwise the whole member is decoded and kept.
- **Budget (one per nest).** The temporary files of a whole nest draw from one
  allowance: the outermost reader's `SpoolLimits.max_bytes` (1 GiB default), kept
  apart from each reader's own source-copy budget, so a nested copy never changes what
  an outer RAR's `unrar` copy may use. Writes reserve before they write
  (`SpoolBudget.try_reserve` of at most the room left), stop at the reservation without
  recording a refusal, and give the reservation back when the file is removed.
- **No room.** When a write finds no room (the member is larger than declared, or the
  nest's files fill the allowance), the file stops growing and the stream serves
  positions past it by decoding, so backward seeks past the kept part decode again
  from the start, as a solid RAR pass decodes a file-copy source again when the limit
  has no room. `open_nested` never raises for lack of spool room.
- **Charges.** Decoded bytes count toward the outer reader's `max_decoded_bytes`, the
  nest ratio and `max_nest_decoded_bytes` as any member read does: once per decode.
  Bytes served from the file are not decoded and count nothing; bytes decoded again
  after the file ran out of room count again, as every second decode does today.

Why: no disk when seeking is cheap, no second decode when it is not, and disk bounded
by the existing allowance for the whole nest.

Alternatives (on the Q1 card): copy the whole member up front (simple, one decode, but
spools before the caller reads anything and even when the caller reads one inner
member); never spool, decode again on every backward seek (no disk; measured below at
25 s and 62 s for reverse-order reads through bzip2 and LZMA, and 2 to 5 times one
decode in order). Rejected without a card: requiring `seekable_members=True` on the
outer reader (today's rule, which agents miss, with the same cost as never spooling);
a config field for "spool or not" (no caller has asked to choose, and `SpoolLimits`
already holds the bound).

### D3. Detection

- The inner archive is detected from its content, then from the member's base name, as
  a file on disk is, so the answer is the one a caller gets from the member extracted
  to a file. (On main a `.zz` member already opens through a seekable member stream,
  from its content; the name is passed so that every case matches the file, not to fix
  a known failure.)
- Detection reads the member through the same source D2 builds, so what it decodes is
  kept and not decoded again. It reads at most what it reads from a file (formats
  behind leading bytes are found within the first 2 MiB, `docs/recipes.md`). A member
  that is not an archive raises `FormatDetectionError`, its member stream is closed and
  any temporary file removed. A parity test checks that detection through `open_nested`
  gives the same answer as on the member extracted to a file, for every fixture format.
- `format=` skips detection, as in `open_archive`.

### D4. Errors

No new exception types. What raises, and when:

| Situation | Raises |
| -- | -- |
| unknown name / member from another reader / member with no data / outer closed or streaming | as `open()`: `KeyError` / `ArchiveyUsageError` |
| member is not an archive | `FormatDetectionError` |
| member data damaged, encrypted, unsupported method | as `open()` and its reads: `CorruptionError`, `EncryptionError`, `UnsupportedFeatureError` |
| inner archive damaged, encrypted, unsupported | as `open_archive` |
| nest totals, outer limits during the copy | `ResourceLimitError` |
| tenth archive in a chain | `UnsupportedFeatureError` (existing nest rule) |
| a second `open()` or `open_nested()` on an outer reader without `concurrent_operations` while an inner reader is open | `ArchiveyUsageError` |
| any call on an inner reader after its outer reader closed | `ArchiveyUsageError` |

An error raised while the inner reader opens closes the member stream, removes any
temporary file and gives its reservation back. Error context (`member_name`) names the
outer member for errors from the outer member's data and the inner member for errors
from inside, as `parent=` readers do today.

### D5. Limits

`open_nested` changes no limit. The inner reader gets exactly what `open_archive(...,
parent=self)` gets: its own per-reader limits, the nest's three totals from the
outermost config, the nine-archive chain. The `max_nest_decoded_bytes` overrun (a read
that crosses the cap can pass it by what the outer levels decode to fill that read; on
one thread a nest decodes at most about twice the cap) is the same with or without
`open_nested`, and smaller with a copy, since the copy is filled in reads that clamp to
the room left. Q4 asks whether to fix it first anyway.

### D6. Password (recommendation for Q3)

`password=None` means none, as for `open_archive`. The outer reader's password is not
tried on the inner archive: each wrong candidate costs a key derivation (up to 2^24
rounds per member for a crafted 7z), and an inner archive with the same password is a
caller's guess to make. A caller who wants it passes the same value.

## Measurements

Main `ca37057`, one core in a cloud container, inner ZIP of 300 deflated members (6.07
MB), stored in an outer ZIP as one member, compressed with the outer method below.
"seekable" = `open_archive(seekable_members=True)` outer, `open_archive(stream,
parent=)` inner; "copy" = member copied to a temporary file, then `open_archive(file,
parent=)`; "one decode" = reading the member stream once. Script in the PR description.

| Outer method | In order, seekable | In order, copy | Reverse, seekable | Reverse, copy | One decode |
| -- | -- | -- | -- | -- | -- |
| stored | 0.07 s | 0.05 s | 0.07 s | 0.05 s | 0.00 s |
| deflate | 0.14 s | 0.08 s | 0.83 s | 0.08 s | 0.03 s |
| bzip2 | 1.36 s | 0.63 s | 25.3 s | 0.56 s | 0.51 s |
| LZMA | 1.90 s | 0.46 s | 61.8 s | 0.48 s | 0.40 s |

Deflate keeps a seek index, so its backward seeks cost about 10 times a copy rather
than a full decode each; bzip2 and LZMA decode again from the start.

## Risks / Trade-offs

- Disk use without asking: only for members that cannot seek cheaply, only what was
  decoded, bounded for the whole nest by the outermost `SpoolLimits.max_bytes`,
  removed on close, and never a reason to raise. On `tmpfs` it is memory, as
  `SpoolLimits` says already.
- Two methods named `open_nested` with different meanings (`ArchiveReader` for callers,
  `ReaderContext` for plugins). Q5.
- A caller on a pass (`stream_members()`) still writes `open_archive(stream,
  parent=reader, pipe=True)` by hand until Q2's option B, if chosen.

## Open questions (davi rules, one at a time)

- **Q1. RULED 12-14 (davi, decision card): copy as you go (D2).**
- **Q1. Source of the inner reader's bytes.** A (recommended, D2): copy as you go,
  nothing written when the member seeks cheaply. B: copy the whole member up front.
  C: never spool, decode again on backward seeks. (Asked first on 12-14 as "copy up
  front / seekable stream / require `seekable_members`"; withdrawn after davi's
  comment and asked again with these three.)
- **Q2. Nesting inside a `stream_members()` pass.** A (recommended): not in this
  change; `open_nested` is on `ArchiveReader` outside a pass, and the docs keep
  `open_archive(stream, parent=reader, pipe=True)` for a pass. B: `open_nested` also
  takes the current member of a pass on any reader and returns a pipe-mode
  `ForwardArchiveReader` (7z, ISO and RAR without `unrar` 7 raise there). B gives one
  name for both, but on an `ArchiveReader` during a pass its return annotation would
  claim random access it does not have.
- **Q3. Password.** A (recommended, D6): not inherited. B: when `password=None`, try
  the outer reader's password candidates on the inner archive.
- **Q4. The nest-cap overrun.** A (recommended, D5): ship `open_nested` with the
  documented bound; the reserve-before-read fix stays its own work item. B: fix the
  overrun first, so a public nested helper holds the cap to one byte.
- **Q5. Name.** A (recommended): `open_nested`, the name the evaluation used and the
  same idea as `ReaderContext.open_nested` (an archive inside this one), on a different
  object. B: `open_inner_archive`, so the two never share a name.
