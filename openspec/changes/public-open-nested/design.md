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
- The returned reader owns its source. Closing it closes the member stream or the
  temporary copy. Closing the outer reader closes the member streams it opened (`open()`
  today), so an inner reader read in place raises `ArchiveyUsageError` ("its source has
  been closed") once its parent closes, as a `parent=` reader over `open()` does today
  (checked on main). A reader over a temporary copy keeps working after its parent
  closes; the nest totals still hold for it, as for a `parent=` reader today.
- While the inner reader holds the member stream, the outer reader counts it as an
  open stream: without `concurrent_operations=True` on the outer reader, a second
  `open()` or `open_nested()` raises `ArchiveyUsageError` until the inner reader
  closes. Depth-first use (every agent's) never hits this. With a temporary copy the
  member stream is closed once copied, so the outer reader is free again.

### D2. Where the inner reader's bytes come from (recommendation for Q1)

The outer member is read once, front to back, into a temporary file, and the inner
reader opens the file. Exceptions:

- A member archivey can serve as a seekable slice of a seekable source (a stored,
  unencrypted member of ZIP, TAR, ISO, CPIO, ar, a directory member) is read in place,
  with no copy. The test is "the member stream seeks without decoding again", known to
  the reader, not a format list.
- The copy counts against the outer reader's `SpoolLimits.max_bytes` (1 GiB default),
  the existing allowance for "what a reader writes to temporary storage". When the
  copy has no room, `open_nested` falls back to a seekable member stream (slow
  backward seeks, no disk), as a solid RAR pass decodes a file-copy source again when
  the limit has no room to keep it. It never raises for lack of spool room.
- The copy's bytes count as decoded by the outer reader (`max_decoded_bytes`, the nest
  ratio, `max_nest_decoded_bytes`) when they are copied, as in the docs recipe today:
  a nested archive cannot use more than what is left.

Why: the inner reader then behaves exactly as if the member were extracted to a file
and opened with `parent=`, which is the contract the docs already describe, and the
cost is one decode of the outer member whatever order the inner members are read in.

Rejected: always a seekable member stream (no disk, but the measured 24 to 61 s
reverse-order reads below, and a 3 to 5 times cost in order for bzip2 and LZMA);
requiring `seekable_members=True` on the outer reader (today's rule, the one agents
miss, with the same cost); a new config field for "copy or not" (no caller has asked to
choose, and `SpoolLimits` already holds the bound).

### D3. Detection

- The inner archive is detected from its content, then from the member's base name, as
  a file on disk is, so the answer is the one a caller gets from the member extracted
  to a file. (On main a `.zz` member already opens through a seekable member stream,
  from its content; the name is passed so that every case matches the file, not to fix
  a known failure.)
- Detection runs on the member's first bytes before any copy: a member that is not an
  archive raises `FormatDetectionError` without being copied, and its member stream is
  closed. Detection reads at most what it reads from a file (formats behind leading
  bytes are found within the first 2 MiB, `docs/recipes.md`). The implementation keeps
  those bytes and the copy starts with them, so nothing is decoded twice. A parity test
  checks that this gives the same answer as detection on the copy, for every format in
  the fixtures.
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
| a second open on an outer reader without `concurrent_operations` while the inner holds the member stream | `ArchiveyUsageError` |

An error raised while the inner reader opens closes the member stream and removes the
copy. Error context (`member_name`) names the outer member for errors from the outer
member's data and the inner member for errors from inside, as `parent=` readers do
today.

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
MB), stored in an outer ZIP as one member. "seekable" = `open_archive(seekable_members=
True)` outer, `open_archive(stream, parent=)` inner; "copy" = member copied to a
temporary file, then `open_archive(file, parent=)`.

| Outer method | In order, seekable | In order, copy | Reverse order, seekable | Reverse order, copy | One decode of the member |
| -- | -- | -- | -- | -- | -- |
| stored | 0.06 s | 0.05 s | | | |
| deflate | 0.13 s | 0.08 s | 0.79 s | 0.07 s | |
| bzip2 | 1.28 s | | 24.5 s | 0.57 s | 0.59 s |
| LZMA | 2.13 s | | 61.0 s | 0.42 s | 0.43 s |

The scripts are in the PR description. Deflate keeps a seek index, so its backward
seeks are cheap; bzip2 and LZMA decode again from the start.

## Risks / Trade-offs

- Disk use without asking: bounded by `SpoolLimits.max_bytes`, removed on close, falls
  back instead of failing. On `tmpfs` it is memory, as `SpoolLimits` says already.
- Two methods named `open_nested` with different meanings (`ArchiveReader` for callers,
  `ReaderContext` for plugins). Q5.
- A caller on a pass (`stream_members()`) still writes `open_archive(stream,
  parent=reader, pipe=True)` by hand until Q2's option B, if chosen.

## Open questions (davi rules, one at a time)

- **Q1. Source of the inner reader's bytes.** A (recommended, D2): copy to a temporary
  file under `SpoolLimits`, read stored members in place, fall back to a seekable
  stream without room. B: always a seekable member stream, no disk. C: require
  `seekable_members=True` on the outer reader and use its stream (today's behaviour,
  one call shorter).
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
