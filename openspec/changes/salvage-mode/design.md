# Design — salvage mode (step 3)

The salvage design is
[`dev-docs/investigations/salvage-design.md`](../../../dev-docs/investigations/salvage-design.md)
(its §0 holds the maintainer's rulings of 2026-11-20, Q1–Q18). This page carries the
rulings this step needs and decides what they left open. "Q*n*" below is a ruling of
that design.

## Rulings this step implements

- **Q1** `salvage: bool = False` on `open_archive()` only; CLI `--salvage`.
- **Q2 add-only.** `salvage=True` never changes or drops a member the default lists. It
  only adds members, each flagged. (Hidden content of intact archives is a later step.)
- **Q3** the pass still ends in the damage error.
- **Q7** `SalvageLimits`, uncapped by default; each byte searched at most once per
  layer; the region count caps the diagnostics, not the walk; decoding limits apply
  unchanged.
- **Q8** `ARCHIVE_REGION_SKIPPED`, one per skipped range, salvage only.
- **Q9** salvage needs a seekable source; `streaming=True` raises at open.
- **Q10** a format without salvage reads as the default and records
  `SALVAGE_UNAVAILABLE`.
- **Q12 / Q16 recall first.** Every candidate that passes the format's own check is
  listed. A confirmed one claims its region; an unconfirmed one is listed with
  `confirmed=False` and the search goes on inside it.
- **Q14** lost start: when detection fails, `format=` or the extension picks the format.
- **Q6** CLI salvage extraction uses `OnError.KEEP_PARTIAL` (PR #1715).

## Decisions

1. **The keyword's shape.** `salvage: bool = False` on both `open_archive` overloads.
   `salvage=True, streaming=True` raises `ArchiveyUsageError` before the source is
   touched: "salvage needs random access to a seekable file; save the stream to a file
   first". Random access already refuses a non-seekable source at open, so no second
   check is needed. `stream_members()`, `extract_all()` and `verify_all()` on a
   random-access reader work as usual. A nested archive archivey opens itself
   (`ReaderContext.open_nested`: a deb's `data.tar`, a `.pkg` payload, a makeself
   payload) inherits the flag; `open_archive(parent=...)` takes it as given by the
   caller. An RPM's CPIO payload is not a nested reader: the RPM
   reader parses it itself, under its own salvage state.

2. **`SalvageLimits`.**

   ```python
   @dataclass(frozen=True)
   class SalvageLimits:
       max_search_bytes: int | None = None   # bytes a walk's searches examine, all layers
       max_reported_regions: int = 1_000     # ARCHIVE_REGION_SKIPPED records per reader
   ```

   `ArchiveyConfig.salvage_limits: SalvageLimits = SalvageLimits()`. When the search
   budget runs out, the search stops where it is: one `ARCHIVE_REGION_SKIPPED` with
   `length=None` and `reason="search_limit"`, nothing after it is listed, and the pass
   ends in the damage error, whose message adds that the search limit stopped salvage.
   Past `max_reported_regions`, the walk goes on and records one last
   `ARCHIVE_REGION_SKIPPED` with `reason="report_limit"` counting the rest (the
   `_MAX_DAMAGED_SERVICE_HEADERS` pattern).

3. **Diagnostics.** No new field on `ArchiveMember` (design §7.2).

   | Code | Context | When | Integrity code |
   | --- | --- | --- | --- |
   | `MEMBER_FOUND_BY_SCAN` | `SalvageScanContext` | once per member, at listing | no |
   | `ARCHIVE_REGION_SKIPPED` | `RegionSkippedContext` | once per skipped range, at listing | no |
   | `SALVAGE_UNAVAILABLE` | `SalvageUnavailableContext` | once, at open | no |

   ```python
   SalvageScanContext(kind="salvage_scan", archive_name, member_name, member_id,
                      format, method, offset, confirmed, unchecked)
   RegionSkippedContext(kind="region_skipped", archive_name, format, layer,
                        offset, length, reason)
   SalvageUnavailableContext(kind="salvage_unavailable", archive_name, format, reason)
   ```

   - `method`: `"header_search"` in this step, and `"held_link"` for a CPIO
     `newc`/`crc` hard link the walk read before the damage and held for data no link
     before the damage carried (the CPIO and ar notes below). Later: `"second_copy"`,
     `"stream_segment"`, `"content"`.
   - `offset`: where the member's header starts in its layer.
   - `confirmed`: the header after the member's data passes its check too (or is the
     format's clean end). Q16.
   - `unchecked`: the fields no check covers. Always `("position",)`: nothing says the
     member belongs at this level (a nested archive's header passes too, Q12). TAR adds
     `"name"` when the found header has no long-name record before it and its name
     field is full (a long name may have been in the lost region).
   - `layer`: `"archive"` for the file; a codec name (`"gzip"`, ...) for a decoded
     stream.
   - `reason`: `"no_header"` (a range with no header that passes), `"search_limit"`,
     `"report_limit"`.
   - Default delivery: warning for `MEMBER_FOUND_BY_SCAN` and `ARCHIVE_REGION_SKIPPED`,
     info for `SALVAGE_UNAVAILABLE`. None is in `ARCHIVE_INTEGRITY_CODES`, so `STRICT`
     does not stop a salvage listing (design §8). The damage still raises at the end.
   - `MEMBER_NAME_UNKNOWN` and `MEMBER_HIDDEN` land with the first step that emits them
     (DR-13).

4. **The search driver** (`internal/salvage.py`). One forward loop, owned by archivey:

   ```text
   walk stops at damage D (default rules, follow-size included, already failed)
     search from D: finder(window, start, stop) -> first candidate in [start, stop) | None
       none in the layer      -> REGION_SKIPPED(D, end-D), walk ends
       candidate at C         -> REGION_SKIPPED(D, C-D) when C > D
                                 parse it as the walk parses any header
                                 list it, MEMBER_FOUND_BY_SCAN(confirmed=?)
                                 confirmed   -> walk resumes after its data (normal walk)
                                 unconfirmed -> search resumes at C + step (inside its data)
   ```

   - The driver reads the layer forward in windows (1 MiB, with an overlap of the
     format's longest header so a header across a window edge is found once): through
     the backend's seekable view, or through a nested reader's forward-only stream. It
     counts every byte it examines against `max_search_bytes`, and never examines a
     byte twice in one layer of a walk: the search position only moves forward.
   - A confirmed member resumes the **normal** walk after it, so the default rules
     (follow-size, the end marker, every check) apply again from there, and a later
     damage starts a new search.
   - The first damage error is kept and raised at the end of the pass, as today. A
     search that finds nothing changes nothing about it.
   - The format supplies
     `find_header(window: bytes, start: int, stop: int) -> int | None`, pure on bytes:
     the first candidate offset at or after `start` and before `stop` where a header
     passes the format's own check. It examines no offset at or after `stop`. This is
     also the shape of the later plugin hook (design §7.7).

5. **Add-only, by construction.** The search starts only where the default walk stopped,
   so every default member comes first, unchanged, with the same diagnostics. The test
   for every format: for each damaged fixture, the default listing is a prefix of the
   salvage listing, member by member (name, sizes, offsets, data), and the default's
   diagnostics are a subset.

6. **TAR.**
   - **Where the search starts:** where the default walk ends on damage: a header that
     fails its checksum and that step 2 cannot follow, a block that is not a header
     (`_end_at_non_header`), a chain that does not confirm. The search starts at the
     damaged block. Not after a clean end (two zero blocks, then zeros or EOF): that is
     an intact end, and what follows it is hidden content (later step).
   - **What passes:** a 512-byte block whose checksum passes and whose magic is
     `ustar\0` or `ustar  \0` (POSIX, GNU, PAX), searched at **every 512-byte block**
     relative to the archive start. A v7 header (no magic) passes too, at 512-byte
     blocks, when its checksum field is octal text in range and its five number fields
     are octal numbers (below). The checksum is a byte sum (≈2⁻¹⁷); the magic adds 48
     bits.
   - **Unaligned search** (any byte offset) runs only on a layer whose offsets are not
     known after a gap (stream segments, step 6). In this step every layer keeps its
     offsets, so the search is aligned. The driver takes the step as a parameter.
   - **Extended headers:** the walk parses a found PAX `x`/`g` or GNU `L`/`K` header and
     its chain as it parses any; the long name applies to the header after it. A found
     plain header whose name field is full and has no record before it gets `"name"` in
     `unchecked`.
   - **Confirmed:** the block after the found member's data (its chain's last header
     included) is a header that passes the search's checks (either kind), or the clean
     end. Otherwise unconfirmed; the search resumes at the next block after the found
     member header (its data is searched; its chain is not).
   - **Compressed TAR** (`.tar.gz` etc.): the search runs on the decoded stream, which
     the reader reads forward; a random-access TAR reader over a decoded stream already
     seeks forward by decoding. Damage in the codec itself stops the decode as today
     (stream segments are step 6).
   - Members after a found member are walked by the normal walk, so PAX globals, GNU
     sparse and every check apply.

7. **CPIO.** The search runs at the format's alignment (`newc`/`crc`: 4 bytes; `odc`:
   1 byte) for the variant the archive showed before the damage (the first header's
   variant; at a lost start, any of the three). A candidate passes when its magic
   matches, every field parses (hex or octal digits only), `namesize` is in 1..64 KiB,
   and the name ends with its NUL at `namesize`. `TRAILER!!!` found by the search ends
   the walk as an intact trailer does. Confirmed: the header after its data passes the
   same check, or is the trailer. The `crc` variant's data sum checks the data on read,
   as today.

8. **ar.** The search runs at 2-byte alignment. A candidate passes when its 60-byte
   header ends in `` `\n ``, the size and mode fields parse, and the date, uid and gid
   fields hold digits or spaces only. A found member whose name is a GNU `/123` long
   name whose table was lost keeps the raw `/123` name with `"name"` in `unchecked`; a
   found `//` table applies to the members after it. Confirmed: the header after its
   data (2-byte padded) passes, or the archive ends there.

9. **Lost start (Q14).** In `open_archive`, with `salvage=True`, when detection finds
   no format: the explicit `format=` (already honoured) or else the format the file
   name's extension names picks the reader, which then opens in "search from 0" mode:
   the first header is found by the search, not required at offset 0. The member found
   first is flagged like any found member, and `ARCHIVE_REGION_SKIPPED` covers the
   bytes before it. When the search finds no header, the open raises the error it
   raises today. Readers without salvage support raise as today. A compound extension
   (`.tar.gz`) whose outer codec is not detected either needs stream segments (step 6).
   `detect_format()` does not change.

10. **Formats without support.** Every backend declares `supports_salvage` (default
    `False`). `salvage=True` on one that does not records `SALVAGE_UNAVAILABLE` at open
    and reads exactly as the default. Plugins: unavailable until the `find_header` hook
    (step 11).

11. **CLI.** `--salvage` on `list`, `test`, `extract`, `info` (global or per verb, as
    reserved). `extract --salvage` uses `OnError.KEEP_PARTIAL` (the CLI already
    continues past a failed member). `list` marks a member with
    `MEMBER_FOUND_BY_SCAN` (a `found by search` note in the long listing and a column in
    JSON). The exit code is the damage error's, as today. Lands after PR #1715.

12. **Security note.** `docs/security.md`: salvage is a parser differential by design;
    never use `salvage=True` to decide what an archive holds or whether it is safe.
    Extraction safety is unchanged.

## The switch moved into the config (2026-11-28)

The maintainer ruled on 2026-11-28 that the `salvage=` keyword folds into
`ArchiveyConfig(salvage: SalvageLimits | None = None)`: `None` is off, and the field
replaces `salvage_limits`. Salvage says how archivey handles the archive, so it belongs
in the config (the keyword-versus-config rule). It was never released, so nothing is
deprecated. Q1 above and the `salvage=True` spellings in this document predate the
ruling. The specs use the config field. A `parent=` reader with no `config=` takes its
parent's config, salvage included. The refusal of `streaming=True` and `pipe=True` (Q9)
covers that inherited salvage too (maintainer, 2026-12-06: salvage and pipes stay
mutually exclusive for every caller open); only archivey's own nested readers search
forward.

## Notes from the switch PR

Choices the decisions above left open, made while building PR 1:

- **The backend flag** is `ReadBackend.SUPPORTS_SALVAGE`, upper case like the other
  backend flags (`SUPPORTS_PASSWORD`), not `supports_salvage`.
- **How the flag reaches a reader.** The opener wraps the backend's `open_read` in
  `requesting_salvage(...)`, and `BaseArchiveReader.__init__` takes the request, as
  `parent=` is taken (`nesting.joining`). `open_archive` and `ReaderContext.open_nested`
  are the two openers; no `open_read` signature changed. A reader reads
  `self._salvage_mode` (`SalvageState`): `.enabled`, `.limits`.
- **Nested readers** are built forward-only (`streaming=True` over the member's stream),
  except a deb's tars on a plain file, which the TAR PR's second step reads with random
  access (see "the two-pass rule" below). One search reads forward, so it can run there.
  Going back after it, into the data of an unconfirmed member, is the format's call: TAR
  holds up to 4 MiB of it, and CPIO and ar on a forward-only reader record
  `SALVAGE_UNAVAILABLE` with `reason="forward_only_reader"` (a format with no search at
  all records `reason="no_salvage_search"`).
- **Walks.** The reader's `SalvageState` holds the listing walk's budget, records and
  layer positions. A listing walk started over calls `restart()`. Another walk from
  the start (to reach a member's data, possibly beside the listing walk) searches with
  a `QuietSalvageState` of its own: the same cap, from zero, recording nothing, so it
  finds the same members and leaves the reader's state as it is.
- **One `SALVAGE_UNAVAILABLE` per reader**: a `.deb` opened with `salvage=True` records
  it for the package and for each inner tar while TAR has no search.
- **The budget** counts `step` bytes per candidate position examined (fewer at a
  layer's end). With `max_search_bytes=0` nothing is read or examined.
- **The `search_limit` record** has the `offset` where the stopped search started.
  **The `report_limit` record** has the `offset` of the first range not reported and
  `length=None`; its message gives the count, since the context has no count field. A
  format calls `SalvageState.finish()` at the end of its walk to record it, and
  `SalvageState.restart()` when its listing walk starts over.

## Notes from the TAR PR

Choices made while building PR 2, where decisions 6 and 9 left them open:

- **Every added member is flagged.** The archive-reading delta says each member the
  default does not list carries `MEMBER_FOUND_BY_SCAN`. So a member the normal walk
  reaches after a confirmed found member is flagged too, with `offset` at its own chain
  and `confirmed` from the block after its data. Only a member the search found starts
  a search inside its data when it is unconfirmed; a walked member's next damage starts
  a search where that damage is, as for any walk.
- **The default's zero-block end starts no search**, even when non-zero bytes follow the
  marker. The default reads that end without an error, and the archive-reading delta
  says such an archive reads the same with `salvage=True` in this step. A run of zero
  blocks from a header's start (4 KiB zeroed at a header) therefore looks like an intact
  end with hidden content after it, which is step 5b. GNU tar stops there too ("A lone
  zero block"), unless `--ignore-zeros`. Past the default's damage, a zero-block end
  that is not the clean end (a nested tar's marker, with the outer members after it)
  does start a search.
- **The search takes v7 and ustar headers everywhere** (davi, 2026-11-26). A block with
  no magic passes wherever the search runs, a lost start included, whatever the walk
  listed before, when it is a plausible v7 header: its checksum field is octal text in
  a spelling writers use (an optional NUL, spaces or zeros, digits, then a NUL or a
  space; never base-256) with a value from 0o400 to 0o377000, its mode, uid, gid, size
  and mtime fields are octal numbers with at least one digit, and its checksum matches.
  A found member is unconfirmed unless the block after its data passes the same checks
  (either kind) or is the clean end. To keep the cost near the ustar search, the
  search first marks the blocks whose eight checksum bytes are all digits, NULs or
  spaces with at least one digit, with one strided slice per byte over the window, and
  checks only those (measured 2026-11-26: 1.07x the ustar-only search on random data,
  1.03x on Python source, 1.18x on digit-heavy text; no false find in 240 MiB of
  searched member data). This replaces the v7 rule of 2026-11-09, which took a v7
  block only when every header listed before it was v7.
- **A found chain is provisional until its member is confirmed.** One rule covers every
  walk (a file, a codec stream, a deb's forward-only `data.tar`, a `stream_members()`
  pass): a found chain whose member is not confirmed changes nothing that outlives it.
  The search's start puts back what the chain changed (the PAX global records), and a
  confirmation keeps it. A member is confirmed only when the block after its data passes
  the search's own checks, or is the clean end. A member a forward-only walk trusts
  (below) is confirmed when the walk reads that block, on the same checks. The two-pass
  walk keeps the rule: a gap is a search the first pass defers, so it
  keeps the state that search would start from (before an unconfirmed member's chain),
  and pass 2 starts each gap from it; the re-walk after a gap carries a re-read chain's
  records to the next held member only when that member is confirmed or the walk reached
  it. So a found `g` header counts for later members only once its member is confirmed
  (davi, 2026-11-26). The `g` header still applies to its own unconfirmed member, and
  that member's `MEMBER_FOUND_BY_SCAN` message says so. This departs from GNU tar on
  purpose: GNU tar `--ignore-zeros` applies such a header to later members, but a chain
  with no confirmed member is noise. A `g` header the walk itself reaches applies to
  later members as in GNU tar.
- **A found chain hits a limit only for what the archive can hold.** A found header's
  numbers may be noise. When a charge against `max_metadata_bytes` fails for data a
  found header claims (an extended header's data, a PAX 1.0 sparse map's entry count)
  and the walk knows the archive cannot hold that data (a file shorter than the claim,
  or a map that does not fit its member's data area), the chain makes no member and is
  passed over like any found header whose chain does not parse: the search goes on at
  the block after it. When the archive holds it, or the walk cannot tell without
  reading it (a codec stream, a forward-only walk), it stays a `ResourceLimitError`,
  as in the default walk.
- **A found header whose chain makes no member** (it does not parse, or it raises
  `CorruptionError`) is passed over: the search goes on at the block after it. **An
  unconfirmed found member's next search starts after its member header**, not
  inside its chain, so that a member with extended headers before it is listed once.
  Past the default's end, `CorruptionError` inside a walked chain ends that chain as a
  rejected header does, and the search starts at the chain. Damage in the codec stream
  during a search ends the walk; the pass ends in the default's error.
- **The damage error's message** adds that salvage searched past it, and names the
  search limit when it stopped the search. Its code and context are the default's.
- **Lost start in core is a flag, not a format choice.** Detection already falls back
  to the name's extension (`detected_by="extension"`), and `format=` skips detection, so
  both already pick the reader. Core sets `SalvageRequest.lost_start` /
  `SalvageState.lost_start` (`core._start_may_be_lost`: salvage requested and the
  format came from `format=` or the extension), for a format whose search depends on
  it (CPIO's variant). TAR does not read it: a first header that does not parse is
  damage at offset 0 under salvage, whatever the detection said, and the search runs at
  open, so a file with no header still fails at open.
- **A forward-only walk** (a nested reader such as a makeself payload's TAR) reads
  through a window that, from the first search on, keeps the last 4 MiB (the pipe span)
  it read, so the search inside an unconfirmed member's data reads that data again and
  the walk goes back to the found header. Bytes it read past and no longer keeps (the
  damaged block itself, data read further than the span) read as zeros, which never
  pass. Every random-access walk (a plain file, a codec stream, a deb's tar on a plain
  file) reads through the same window from the first search on, and follows the
  two-pass rule below.
- **Confirmation on a random-access walk: the two-pass rule** (maintainer ruling,
  2026-11-22, project thread, for codec streams; extended to every random-access walk on
  2026-11-26: "simpler and less expensive in general"). A codec stream (`.tar.gz`,
  `.tar.xz`, ...) seeks back by decoding again from a restart point, so a salvage walk
  there makes two passes, not one restart per found member. A plain file could seek back
  for each found member, but walks the same two passes, so a plain tar and the same tar
  compressed list the same members by construction, and one path is tested instead of
  two. On a plain file the window (`_FileWindow`) holds the same offsets a codec's
  window holds, so the walk makes the same moves, but it reads only the bytes a look or
  a search asks for, with a seek: pass 1 does not read the data it passes, and pass 2
  seeks back to the first gap. Measured on three test shapes, a plain salvage listing
  reads 0.04, 0.48 and 1.1 times the file (the last one's second pass checks the 10 MB
  of a member it looks through, which the one pass skipped), where the one pass read
  0.00 to 0.06 times it. A flood of found headers costs about one read of the file, not
  one per header: 2000 of them read 1.0 times the file, 20000 read 6.3 times it (the one
  pass 18 times, the same tar gzipped 1.4 times; review K1 on PR 1889). "The one pass"
  below is the walk that seeks back to each found member at once, which the two passes
  reproduce except for the limit named below:
  - **Pass 1** reads the layer forward once. It trusts each found member's size and
    looks for a header where the size points; reading forward always reaches that
    block, so the look costs nothing, and the walk reads it through its window,
    which keeps the last 4 MiB before it. When the block confirms the member, the
    walk goes on from there. When it does not, the search goes on from the first
    byte the window still keeps, and the found member's data before that byte is a
    gap: pass 1 records it and does not search it.
  - **Pass 2** runs once pass 1 has ended, when pass 1 recorded a gap. It goes back to
    the first gap (one restart of the decode) and reads forward, searching only inside
    the gaps, in order, each search bounded by its gap's end. A member found there is
    checked as in pass 1 while the block after its data is inside the gap or within 4
    MiB; a block past the gap and the hold is not decoded to: it confirms the member
    when pass 1's searches found a header at that offset (a chain that made no member
    included), or the zeros pass 1 read to the stream's end make it the clean end. A
    look inside the gap that passes more than 4 MiB of a member's data checks each block
    it passes with the search's own check and stops at the first that passes: the member
    is then not confirmed, and the search goes on from that header, so no byte of the
    gap goes unsearched (review round 6 of PR 1774, K13/K14). A search pass 2 would need
    behind where it stands searches the 4 MiB window it keeps (option (b) of PR 1768),
    never a third pass. **Limit:** a header inside a real member's data, more than 4 MiB
    before its end and inside a gap, is listed (recall first), where the one pass skips
    it with the member confirmed; since every walk is two-pass, a plain tar lists it
    too, as the same tar compressed does. The look's checks count against
    `max_search_bytes` on every walk: a plain file seeks past those bytes otherwise, and
    a codec stream counts them the same so the two list the same (review C2 on #1889;
    before, K17 left them out because a codec decodes them anyway). The look examines
    each byte of the claim it passes once, and the search after a hit examines again at
    most the 4 MiB before it (round 7, K17). Where the cap runs out inside the look, the
    search stops there with its `search_limit` record, and the member is not
    confirmed. Pass 1 keeps the offset of each header its searches find
    past its first gap, for pass 2 to confirm from, and charges each to
    `max_metadata_bytes` (round 7, K16).
  - **The listing** keeps archive order: the members pass 1 lists after its first
    gap are held until pass 2 has searched the gaps, then listed with pass 2's in
    order of their offsets. Each byte is searched once per layer: a gap is a range
    pass 1's search position stepped over without examining it, and pass 2 searches
    it under `SalvageState.revisiting`. A held member counts against the listing
    limits from when it is held (`ListingLimitTracker.hold`, at least the metadata its
    member keeps). Where a `ResourceLimitError` stops pass 1 while it holds members (a
    listing limit on a held member or on a found header's offset, below, or a decoder's
    archive-wide ratio refusal, after which pass 2 decodes only offsets the guard
    already judged and a read past the refused one raises again), the members first in
    archive order win, as in a one-pass walk: pass 1 stops there, and pass 2 still lists
    what it finds in the gaps before it, dropping what pass 1 keeps furthest in the
    archive to make room for each (a held member, or the offset of a header its search
    found, `_drop_furthest`); the listing then ends in the limit's error (review C4, K5,
    K7, C15 on #1889). A header pass 2 parses is held to what is left of
    `max_metadata_bytes`, everything pass 1 keeps counted: where its extended header or
    sparse map does not fit, what pass 1 keeps past the header is dropped, furthest
    first, before those bytes are read, so the total never passes the cap (review C12).
    A member whose data ends at or past the first dropped offset, and that nothing else
    confirms, ends the listing before it, in the limit's error: a dropped offset may
    have confirmed it (review K13). A refusal in pass 2 that dropping cannot make room
    for ends it as in pass 1, and nothing past where pass 2 stood is listed (review C9,
    K9). Only a refusal of the reader's own shared limits is recovered from: the listing
    limits, the decoder bomb guard, the nest totals, a member's header budget (review
    K14). Each of these is stamped where it is raised with the refusal stamp of the
    reader whose limits refused (`callback_scope.own_refusal`;
    `NestDraws.refusal_stamp`, also for a nest total that reader's draw crossed). A
    reader archivey opens inside another (`open_nested`) shares its outer reader's
    token, as the outer levels refuse on its behalf while it reads (their
    `max_decoded_bytes` count, the nest totals their member stream draws; review K19); a
    reader the caller joins with `open_archive(parent=)` has its own. A recovery point
    takes only a refusal stamped with its own reader's token (`is_own_refusal`). Any
    other exception, whatever its type and whatever path it took, leaves the read at
    once: a `ResourceLimitError` the caller's code or a plugin made, a limit a codec
    raises itself, and a real refusal of another reader, of another nest or of the same
    one (a reader the caller opened with `open_archive(parent=)`), that a callback, a
    logging handler or record factory, the caller's stream, a volume list or an fsspec
    file system passes on (review C11, C13, C18, C21, C23, C24, C27). Nothing depends on
    marking each place where archivey calls the caller's code. An exception that leaves
    a caller's callback (`on_diagnostic`, a password, progress or extraction callback)
    is marked too and never recovered from, even a refusal of the reader's own limits,
    because an exception out of a callback stops the operation (review C25). A shallow
    `copy.copy` of a refusal keeps the stamp; a pickled or deep-copied one does not
    (review C26). The two passes' own bookkeeping takes room under the cap too: each
    found offset counts 64 bytes and each held member its estimate at hold time. Under a
    tight `max_metadata_bytes` (about 1 KiB or less), a listing can therefore end in the
    limit's error a few members sooner than one pass would: in a sweep of 1,200 capped
    listings (300 generated archives, caps 16 to 1,200 bytes), 46 listed fewer members
    than the one-pass walk on `main`. The listing is still a prefix of the uncapped one
    and ends in the limit's error. The maintainer accepted this trade-off on 2026-12-02
    (#1889) over making the bookkeeping give way to members entirely. The search after a
    header the look found does not count the bytes the look counted (review C8). Where
    `max_search_bytes` stops a search, nothing past that offset is listed, a member pass
    1 held there included, as the `search_limit` record says (review C1 on #1889). Pass
    2 starts each gap with the state a search from its start has in a one-pass walk (the
    PAX global records), kept with the gap: a global header pass 1 read later applies
    only to what follows it.
  - **The re-walk after a gap** (maintainer ruling, review round 4 of PR 1774, K10;
    round 5, K12). Pass 2 learns two things pass 1 could not know, and both change how
    the one pass reads the held members. A global header inside a gap reaches only pass
    2, so the held members were parsed with older records. And a member pass 2 confirms
    may end where the one pass goes on: the held members before that end are inside its
    data and dropped, and the chain there is reached, not found by a search, so it is
    not provisional (a `g` header in it applies to later members, and a member pass 1
    found there is listed as reached). The re-walk decides the held members again, in
    order, from that point, with the same check the passes use (`_check_found`), each
    found chain provisional as in pass 1. A member it confirms makes the next chain
    reached in turn; when the one pass would reach a chain pass 1 passed over as noise,
    the re-walk reads it, so a `g` header in it applies. It stops at the first held
    member that it reaches in the state pass 1 read it in (the same records, and reached
    or found as there), or at the next gap's start, whose search then starts from the
    records the re-walk ended with. It reads forward from where pass 2 stands, so it
    decodes nothing a second time, and the layer still decodes at most twice. Its bytes
    are outside every gap, so a look through a member's claim stops only at an offset
    where pass 1 found a header, not at any block that passes the search's check: a
    header inside a member's data that the one pass skipped does not decide that member
    (round 7, K15). **Limits:** the re-walk stops, and pass 1's later members keep its
    decisions, when a chain no longer makes a member, when a reached chain makes a
    member pass 1 did not list, when it starts before what the window keeps, or when a
    confirmed end lies past the next gap's start. A header pass 1 read as data inside a
    member that is now confirmed is not looked at again, and the re-walk records no new
    gap. With the search taking v7 and ustar headers everywhere, pass 1's searches no
    longer depend on what pass 2 lists in a gap: 2000 generated ustar archives, 500
    all-v7 and 500 mixed ones list the same plain and gzipped (2026-11-26; 13 of the 500
    mixed ones differed under the v7 rule).
  - Total decode: two passes over the layer, whatever the member count (about
    1.1 to 2 times the compressed size on the test shapes: 40 found members that
    each claim 6 MiB, 20 that claim 12 MiB, 300 dense ones that claim 16 MiB). This
    replaces the per-look budget of PR 1768 (`_far_look_allowed` / `_far_spent`,
    review round 3, K5/K7). The look past the hold reads forward to the block
    (`_Window.skip_to`) and stops at the stream's end: a seek past the end counted
    as decoded bytes, and the ratio guard stopped a listing whose found member
    claimed 8 MiB past the end.
- **A reached member that nothing confirms.** A member the walk reaches after a
  found one is treated as a found member that nothing confirms, and the search goes
  inside its data, when its size points past the archive's end as far as the walk
  knows it (a file's size, or where a read of the stream came back short), or when
  the block at its claimed end is not a header (round 2 of PR 1774; the same on the
  base PR: `a, m0, liar` lost the members inside the liar's claim). The walk does
  not step to where its size points. In the second pass, a reached member that what
  pass 1 listed does not confirm is searched inside too. A search from an offset at
  or past the end finds nothing. A forward-only walk trusts a reached member's size
  past the hold as it trusts a found one's. The default walk does not change: this
  applies only past the default end.
- **How the window moves forward on a codec stream** (round 2 of PR 1774, K5/K6). Past
  what it holds, the window seeks the codec only when a restart point lies between where
  the stream stands and the offset (`RestartPoints.jumps`, answered by
  `_DecodeThroughSkips` from the decoder's own `nearest_resume_offset`): the seek then
  skips decoding the bytes in between and keeps none of them. Otherwise a seek would
  decode those bytes anyway, so the window reads through and keeps the 4 MiB hold,
  counting the bytes it already held: a move a little past them, or past the stream's
  end, keeps those it held (review A1 on PR 1774; it dropped them, so pass 2 lost
  members inside the hold). An indexed codec records its gaps as any codec does: pass 1
  no longer seeks back to a gap when the restart point before it is near
  (`TarWalker.rewind_cheap`, removed 2026-12-02 with the two-pass rule for every walk),
  and pass 2's moves between gaps jump restart points where it can. Either move stops at
  the stream's end: `_DecodeThroughSkips.seek` reads to the restart point's offset or
  through, and returns where the stream ended rather than seeking past it, since a seek
  past the end counts bytes no decoder produced and the ratio guard refuses them. The
  default walk uses the same handle, so a `.tar.gz` whose last size points past the end
  now ends in `TruncatedError`, as the plain tar does, where it raised the ratio error
  before. A read right after a seek that comes back empty says the stream ends at or
  before that offset (`_Window.ended_by`). The decoder reads a file's own index (a BGZF
  scan, a Seekable Zstandard seek table) only on declared seek demand, and the plain
  resume query does not build it, so in a TAR walk the restart points ahead are the ones
  a decode already found: in pass 2, after pass 1 decoded the layer. The default walk
  asks the same question, so neither walk jumps more than base did.
- **A deb's tars on a plain file** read with random access. A deb opened with random
  access hands its control and data tars to `open_nested` as `take()` streams, and
  `open_nested` reads each through a seekable view of the file in its place
  (`_view_of_taken`, internal: the public `take()` stream stays forward-only, and a
  plugin reader's take gets the same view), and the inner reader is built without
  `streaming=True`. The view is taken only when the file holds the bytes the ar header
  gives; a tar cut short is read through `take()`, which raises `TruncatedError` at the
  cut. A plain data.tar then confirms as the plain `.tar` does, so a deb's data.tar
  lists exactly what the same tar lists: every random-access walk follows the two-pass
  rule. The inner reader's limits are the outer one's as before: its listing tracker
  charges outward, its decoders share `max_decoder_memory` (`_nested_config`), its codec
  stages charge `max_decoded_bytes`. The outer walk resumes after the view's bytes by
  its own position (`_end_take` skips them), not by where the inner reader left the
  file. `_end_take` closes the view, and so does `_nested_spans` after the inner reader
  closes (review A2 on PR 1774). The outer walk no longer drains such a member's data:
  the inner reader reads it by offset when asked, as a `data_on_demand` reader's
  (`_NestedData.on_demand`). So a plain data.tar's stored bytes are no longer drawn from
  `max_decoded_bytes` during the listing, as for the same plain `.tar`. A forward-only
  walk keeps the 4 MiB hold (option (b)): a deb read with `streaming=True` or nested in
  another reader, a makeself payload (its bytes are hashed as they pass, so a view does
  not fit cheaply), a pkg payload. Such a walk trusts a found member's size past the
  span, as GNU tar reads a pipe: it is listed unconfirmed, its data reads in full
  through the walk, and the walk goes on from where the size points. When the block
  there does not confirm it, or the stream ends before it, the search goes back inside
  the member's data from the first byte the walk's window still keeps. So a real member
  bigger than the span reads whole and a tar stored in it is not listed, and a size that
  lies by more than the span loses the members whose headers are in all but the last 4
  MiB of the read. The clean-end check reads each byte once per walk: an end more than
  the 1 MiB scan away answers without a read, and the zeros before the end are scanned
  once.
- **An unconfirmed found member's data, on a forward-only walk,** when the block
  after it is within the span and does not confirm it, is read from the window
  without moving the walk, and ends quietly where the stream ends: its size is not
  trusted. A deb's pass drains each member's data, so a
  lying size no longer runs the walk into the stream's end, and the bytes it hands
  out count once against `max_decoded_bytes`, however many found members cover them.

## Notes from the CPIO and ar PR

Choices made while building PR 3, and where it departs from the decisions above:

- **Every member past the damage is flagged**, not only the one the search found: the
  ones walked on from a found member are not in the default listing either (the
  archive-reading delta: each added member carries `MEMBER_FOUND_BY_SCAN`). Each one
  is checked as a found one is, so a member whose next header fails is unconfirmed,
  and the search goes on inside its data (decision 4 resumed the normal walk; the
  next header's failure would start a search there anyway, after the member's data).
- **How a sequential reader reaches the driver.** `walk_salvage(context, stream)`
  (`internal.salvage`, the one place a reader reads the adapter's internal
  `ReaderContext._salvage` hook) gives a `WalkSalvage` for the layer the walk reads:
  `search()`, `read_at()`, `seek()` (moves the walk's `ForwardStream` back to the
  found header), `holds()`, `found()` and `ending()` (finish, and the damage error,
  its message noting the search limit when that stopped the search). The CPIO and ar
  readers import `HeaderSearch`, `WalkSalvage` and `walk_salvage` from
  `internal.salvage` until the plugin hook (step 11); `tests/public_names.py` allows
  those three names.
- **Where the flag is set.** Core registers ar, CPIO and deb from its format table
  (`internal/format_table.py`, #1853), so `HandlerEntry(salvage=True)` declares
  `SUPPORTS_SALVAGE` for them, beside the other data a handler cannot declare yet.
- **Forward-only layers do not search.** The walk moves back to the header the search
  found, which a reader built `streaming=True` over a member's data cannot do. A CPIO
  or ar reader inside another archive (a `.pkg` payload) records
  `SALVAGE_UNAVAILABLE`, saying it reads forward only, and reads as the default. A
  random-access `.cpio.gz` searches its decoded stream (`layer="gzip"`).
- **A member past the damage whose data runs past the layer's end is not listed**,
  found or walked on to: reading it would end the pass in `TruncatedError` instead of
  the first damage. A default member whose size runs past the end still ends the pass
  there, as the default does. A probe for that check, or for a confirmation, that
  reaches damage in a codec stream (a `.cpio.gz` whose gzip data is damaged) reads
  that damage as the layer's end. The search itself still stops with the codec error.
- **Only a header the walk counts changes what the walk carries forward.** A header
  counts when the default walk reads it whole or, past the damage, when the header
  after it confirms it. Any other header (a candidate the search passes over, a header
  that fails after it is read, a found or walked-on header nothing confirms) is listed
  when it passes, flagged, and changes nothing else. Each reader decides this in one
  place in its walk, and its header parsing changes no state. The state it covers:
  CPIO's variant and the alignment of later searches (kept per walk, so a walk started
  over decides them again) and its hard-link groups (such a header never becomes a
  group's file, whose name and data the links take, and releases no held link); ar's
  alignment, its long-name and symbol tables (passed over before they are charged
  against `max_metadata_bytes` or read; the search goes on inside them) and the
  dialect the archive info reports; a deb's control tar (its fields, its md5sums, and
  whether a later confirmed control tar is still read; the deb note bounds the
  unconfirmed ones). A member that is not listed records no diagnostic.
- **Every member the walk has read is listed at every end of the pass, and each one
  the default does not list is flagged** (Q2): at a trailer, and where the pass ends
  in the damage error with no trailer. CPIO links still held for data are listed as
  empty files there, as at a trailer. A `newc`/`crc` link held from before the damage
  is listed by salvage only when the walk gets past the damage first: at the damage
  end, at a trailer the search finds, or released to a data link found past the
  damage. It is flagged `MEMBER_FOUND_BY_SCAN` with `method="held_link"`, unconfirmed
  when the header after it is the damage (maintainer ruling, 2026-11-26: "List them,
  flagged").
- **Many candidates cost about one pass over a decoded layer**, not one each: a
  probe of a data end or of the next header reads forward only past what earlier
  probes read, and stops at the end once one reached it; each `search_forward` call
  starts with a 4 KiB window and doubles it up to 1 MiB, so a search started again
  just after an unconfirmed member reads what it needs (a TAR walk's search starts with
  the full 1 MiB window, served again from the window's memory: a codec window's buffer,
  or on a plain file the last few slices `_FileSpan` read (`_FILE_SLICES`), so a flood
  of found headers reads the file a few times, not once per header, review K1 on PR
  1889; it keeps no slice longer than a search window or a look's step, and none it
  moved past, review C5); and the skip past that member's data waits for the walk's next
  read (`ForwardStream._skip_later`), which the move back to search on drops.
- **CPIO damage at the first header**: its magic still names the variant (detection
  needed it), so the search runs for that variant. Binary CPIO has no search.
- **Lost start (reader side).** `SalvageRequest.lost_start` / `SalvageState.lost_start`
  (`requesting_salvage(..., lost_start=True)`, the TAR PR's shape). With it, a CPIO
  whose first header fails searches all three ASCII magics at every byte until a
  header counts (rule above), which sets the variant and the alignment of later
  `newc`/`crc` searches. An ar whose magic is missing searches from 0 at **every
  byte** (not 2: the bytes lost may be odd), then at 2-byte steps from the first
  header that counts.
- **deb.** A damaged ar header after `debian-binary` starts the ar search; a found
  `control.tar*` or `data.tar*` is read as the walk reads one, each inner member
  flagged with the ar header's offset. A found header with another name is passed
  over. Damage to `debian-binary`'s own header is not searched: detection needs it.
  The deb reader uses the ar reader's search and confirmation: the two ship in one
  plugin package (`archivey-package-formats`), so the public-names check lets deb
  import ar's names (`SAME_PACKAGE`).
  At most one control tar that nothing confirms is listed, and a confirmed one is
  still read after it: a later unconfirmed one may lie inside the data of the one
  listed and list the same members again, so the listing would grow with the square
  of the package's size (review round 9, K14). Only one data tar is listed (the walk
  ends there), and a confirmed control tar ends the search for one.
- **ar** after damage takes a second `//` table (the later one names what follows),
  and a `/123` whose offset is past the table keeps its raw name like a lost table.

## Verification

Q18: a member found by a search has the `verifiable` level its own read can reach. For
TAR, CPIO (`newc`/`odc`) and ar that is `LENGTH`, as for any member of those formats;
CPIO `crc` is `CHECKSUM` as today. Nothing changes in this step.

## PRs

1. **Switch** (davi merges, public API): keyword, usage check, `SalvageLimits`, the
   three codes and contexts, backend flag, `SALVAGE_UNAVAILABLE`, the driver with unit
   tests on synthetic finders, security note.
2. **TAR** (stacked on 1): search, confirmation, lost start through `format=` /
   extension.
3. **CPIO and ar** (stacked on 1).
4. **CLI** (stacked on 1, after #1715).

## Later steps

Each its own OpenSpec change, in this order (design §11, with the 2026-11-20 rulings):

| Step | Change | Notes |
| --- | --- | --- |
| 4 | RAR CRC search, lost start, later volumes | CRC-32 (RAR5) confirms; RAR 1.5-4 CRC16 unconfirmed unless the next passes (Q16) |
| 5 | 7z: start-header repair (measure 7-Zip first, Q15); cut or lost end header as unnamed content | adds `MEMBER_NAME_UNKNOWN`, `__salvaged__/` names (Q4) |
| 5b | Hidden content of intact archives | adds `MEMBER_HIDDEN`; ZIP entries outside the central directory, TAR after the end marker, unclaimed regions, directory/link data (Q2) |
| 6 | Stream segments: bzip2, xz, multi-member gzip/BGZF, lzip, zstd, lz4; unaligned TAR on segments | `layer` = codec |
| 8 | ISO second trees, earlier sessions, path tables (Q17); RPM digests | native ISO reader only |
| 9 | 7z LZMA2 reset parts, CAB block skip, SquashFS inode walk, XAR heap | |
| 10 | DEFLATE restart (measure first, rapidgzip, Q11) | dropped if no gain |
| 11 | Plugin `find_header` hook | |
| late | Readable-ranges API (Q5) | when a caller needs it |
