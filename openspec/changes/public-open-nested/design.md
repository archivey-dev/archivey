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
  `open_nested` takes the usage keywords and a `config`, and adds no config field of
  its own; D2 adds one, `SpoolLimits.max_seek_bytes`, on the config side.

`ReaderContext.open_nested` (`src/archivey/formats.py`) is a different thing: a plugin
calls it to list an inner archive's members as members of the outer archive (a `.deb`'s
`data.tar.xz`). It shares the outer reader's limits instead of opening a reader of its
own. This change does not touch it.

## Goals / Non-Goals

**Goals:** one call, right by default, that gives the same reader a careful caller
gets by hand; no cost trap from backward seeks on a compressed member; one object to
close.

**Non-goals:** a recursive walker; nesting inside a `stream_members()` pass (Q2);
changing the nest totals or their bounds (Q4); config fields other than D2's
`SpoolLimits.max_seek_bytes`.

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
  (in place, keeping, or out of room), so caller code that works on one member works on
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
- `streaming=True` reads from the same kind of stream as `streaming=False` (D2), so the
  inner reader sees what a file would show (no pipe-mode ZIP rules), at the same cost:
  an inner ZIP still reads its directory at the end first, so its member is kept whole;
  an inner TAR read in one pass decodes forward once. The docstring states the cost.

### D2. Seekable member streams keep what they decode (Q1 and Q1b, ruled 12-14)

Rulings (davi, decision cards, 12-14): Q1 "copy as you go"; Q1b "fold in, Fable's
shape": the mechanism is how every `seekable_members=True` stream serves a seek, not an
`open_nested` special case, with its own `SpoolLimits` field. Background: davi said
"I don't like spooling usually, but don't like redecompress either", and asked how
"seeks cheaply" is defined and whether keeping decoded bytes defeats seek points; the
independent Fable opinion is in the project thread "Weigh seekable_members spool
options".

**One mechanism, two starting points.**

- A seekable member stream whose bytes are the archive's bytes (stored and not
  encrypted, a slice of a seekable source) is read in place and never writes: seeking
  it costs no decoding. That is the whole definition of "cheap": any member that has
  to be decoded uses the mechanism below, deflate included (measured: its seek index
  still costs 10 times a kept copy on reverse-order reads). The rule has no threshold,
  so it does not change when a decoder gains or loses seek points. The reader knows
  it per member; the public `CostReceipt` cannot, since it describes the archive.
- A stream from `open()` (`seekable_members=True`) keeps nothing until its first
  backward seek that would decode bytes it already decoded; from then on it keeps
  every range it decodes. A forward-only reader never writes: the fsspec filesystem
  opens every archive with `seekable_members=True` (`src/archivey/fsspec.py:638`), so
  keeping from the first byte would write every forward `cat` of a compressed member.
- The stream `open_nested` reads keeps from the first byte: the inner reader's use is
  random access by construction (an inner ZIP reads its end first).

**Serving a seek.** The stream holds a set of kept ranges in one temporary file, a few
parked decoders, and the seek points it knows.

- A position inside a kept range is read from the file; nothing is decoded.
- A position where a parked decoder stands, or a little ahead of one, continues that
  decoder. When the reader seeks away, the live decoder is parked instead of dropped,
  and a new one starts from the nearest seek point before the new position. No
  decoder state is copied (bz2, lzma and zstd decoders cannot be). Parked decoders are
  few (proposed: up to 4). The stream's live and parked decoders are live at the same
  time, so their declared working sets count together against `max_decoder_memory`,
  as a 7z folder's coders do (threat model, Decoder memory): a decoder is parked only
  while the sum stays under the cap, the least recently used is dropped first to make
  room, and all are dropped when the new decoder alone needs the whole cap.
- Otherwise the stream starts a decoder at the nearest seek point before the position:
  one the file carries (xz block index, BGZF, multi-frame zstd, bzip2 block starts),
  or one recorded while decoding (deflate checkpoints, decoder snapshots). Bytes it
  decodes that are already kept are not written again. Only with no point before the
  position does it decode from the start of the member.
- A forward seek past what is decoded uses a carried seek point to skip without
  decoding, and nothing is written for the skipped bytes.

Worked case (davi, 12-14): points every 1 MB; the reader reads 1.5-1.6 MB, goes
elsewhere, then seeks to 1.7 MB. 1.0-1.6 MB is kept, and the decoder that stopped at
1.6 MB was parked, so it continues to 1.7 MB and on; nothing is decoded twice. If that
decoder had been dropped from the parked set, the stream restarts at the 1.0 MB point
and decodes 1.0-1.6 MB again without writing it (bounded by the point spacing). The
stream never decodes ahead to the next point before leaving a region: that is work
the reader may never need, and where points are sparse it can reach the end of the
member.

**Budget.** A new field, `SpoolLimits.max_seek_bytes` (1 GiB default; `0` keeps nothing:
seeks use parked decoders and seek points, and decode again from the start when neither
covers the position, as today; nothing raises), apart from `max_bytes`, so turning one
off does not refuse the other (a RAR source copy stays allowed). One allowance covers a
whole nest: readers opened with `open_nested` or `parent=` draw from the outermost
reader's. Writes reserve before they write (`SpoolBudget.try_reserve` of at most the
room left), stop at the reservation without recording a refusal, and give the
reservation back when a stream closes and its file is removed. With no room the file
stops growing and seeks go through the parked decoders and seek points; nothing raises
for lack of room. The first 8 MiB of each stream's kept bytes stay in memory, as RAR
file-copy sources already do; those bytes count toward `max_seek_bytes` like the file's.

**Charges.** Decoded bytes count toward `max_decoded_bytes`, the nest ratio and
`max_nest_decoded_bytes` as any member read does: once per decode. Bytes read from the
file count nothing; bytes decoded again (after a dropped parked decoder, or with no
room) count again, as every second decode does today.

**Reporting.** No diagnostic for normal keeping. `STREAM_REWIND_REDECOMPRESSES` keeps
reporting a backward seek that decodes again, now only when nothing kept or parked
covers it, and its message names `max_seek_bytes` when room was the reason.

**Not in this change:** an accelerator index that already makes backward seeks cheap
(rapidgzip) could skip keeping; the implementation decides per accelerator, with a
measurement. A compressed TAR's random access decodes the archive stream, not one
member, and is untouched.

Alternatives considered: copy the whole member up front (spools before anything is
read); never keep, decode again on backward seeks (measured below: 25 s and 62 s for
reverse-order reads through bzip2 and LZMA); a separate keyword or a `seekable_members`
enum (off / spool / seek points / auto): both put a handling choice on the keyword
list, against the 11-28 keyword-vs-config rule, and the enum would break the bool;
decoding ahead to the next point when leaving a region (above).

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

`open_nested` changes no limit (the new `max_seek_bytes` is D2's, for every seekable
member stream). The inner reader gets exactly what `open_archive(...,
parent=self)` gets: its own per-reader limits, the nest's three totals from the
outermost config, the nine-archive chain. The `max_nest_decoded_bytes` overrun (a read
that crosses the cap can pass it by what the outer levels decode to fill that read; on
one thread a nest decodes at most about twice the cap) is the same with or without
`open_nested`. Q4 (ruled 12-15): ship with this bound; reserve-before-read stays its own
work item.

Why the overshoot has a ceiling (`NestDraws` in `internal/nesting.py`): every read asks
its decoder for at most the room left plus one byte, measured when the read starts, and
the first draw that takes the total past the cap raises. The only stale number is the
innermost read's size: it was measured before the outer levels decoded the bytes that
feed it. While they decode, the outer levels draw on the same account with fresh
numbers, so together they stop within one byte of the cap or raise first. Then the inner
read draws at most the room it measured, which is at most the cap. Example: cap 1 GB,
990 MB used, room 10 MB. The inner read asks for up to 10 MB; the outer bzip2 member
decodes up to 10 MB to feed it (total 1 GB); the inner read adds up to 10 MB (total
1.01 GB) and raises. Worst case: nothing used yet, so total at most cap + cap + 1, about
twice the cap, at any depth. Each other thread reading the nest at that moment can add
one read sized the same way.

### D6. Password (Q3, ruled 12-15)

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

- Disk use without asking, now for every `seekable_members=True` caller: only for
  members that need decoding, only after a backward seek that would decode again (from
  the first byte for `open_nested`), only what was decoded, first 8 MiB in memory,
  bounded for the whole nest by the outermost `SpoolLimits.max_seek_bytes`, removed on
  close, never a reason to raise. `max_seek_bytes=0` restores today's behaviour. On
  `tmpfs` it is memory, as `SpoolLimits` says already. A behaviour change for existing
  callers: a CHANGELOG line, `needs-minor`.
- Parked decoders hold memory: a stream's live and parked decoders together stay under
  `max_decoder_memory`, and their count is capped.
- Two methods named `open_nested` with different meanings (`ArchiveReader` for callers,
  `ReaderContext` for plugins). Accepted in Q5.
- A caller on a pass (`stream_members()`) still writes `open_archive(stream,
  parent=reader, pipe=True)` by hand (Q2, ruled: not in this change).

## Questions (all ruled)

- **Q1. RULED 12-14 (davi, decision card): copy as you go (D2).** First asked as
  "copy up front / seekable stream / require `seekable_members`", withdrawn after
  davi's comment, asked again as "copy as you go / whole copy up front / never spool".
- **Q1b. RULED 12-14 (davi, decision card): fold into `seekable_members=True`, Fable's
  shape (D2):** spool on demand for `open()`, from the first byte for `open_nested`,
  new `SpoolLimits.max_seek_bytes` (1 GiB, 0 = off), memory first. Parked decoders and
  "cheap = needs no decoding" are this design's, written after the card.
- **Q2. RULED 12-15 (davi, project chat): not in this change.** `open_nested` is on
  `ArchiveReader` outside a pass, and the docs keep `open_archive(stream, parent=reader,
  pipe=True)` for a pass. Rejected: `open_nested` also takes the current member of a pass
  and returns a pipe-mode `ForwardArchiveReader`; on an `ArchiveReader` during a pass its
  return annotation would claim random access it does not have.
- **Q3. RULED 12-15 (davi, project chat): not inherited (D6).** Rejected: when
  `password=None`, try the outer reader's password candidates on the inner archive.
- **Q4. RULED 12-15 (davi, project chat): ship with the documented bound (D5).** The
  reserve-before-read fix stays its own work item. Rejected: fix the overrun first.
- **Q5. RULED 12-15 (davi, project chat): `open_nested`**, the name the evaluation used
  and the same idea as `ReaderContext.open_nested` (an archive inside this one), on a
  different object. Rejected: `open_inner_archive`.
