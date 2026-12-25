# Archive Reading

## Purpose

Uniform interface for opening and reading archives. `ArchiveReader` presents ZIP,
TAR, RAR, 7z, ISO, directories, and single-file compressed streams with consistent
metadata, iteration, and data-access semantics.

This spec is the **caller-facing** `ArchiveReader` surface. Cross-cutting
machinery lives elsewhere:

| Concern | Spec |
| --- | --- |
| `streaming` legality × method table, cost receipts | `access-mode-and-cost` |
| Diagnostic values, retention budget, watermarks | `diagnostics` |
| Detection → reader diagnostic handoff | `format-detection` |
| `MemberStreams.CONCURRENT`, ownership, free-threaded opens | `dev-docs/topics/concurrency.md` |
| Extraction filters / bomb limits | `safe-extraction` |

## Requirements

### Requirement: Opening an archive for reading

The system SHALL expose:

```python
archivey.open_archive(
    source: str | Path | BinaryIO | Sequence[str | Path | BinaryIO],
    *,
    format: ArchiveFormat | None = None,
    streaming: bool = False,
    pipe: bool = False,
    seekable_members: bool = False,
    concurrent_operations: bool = False,
    password: PasswordInput = None,
    encoding: str | None = None,
    config: ArchiveyConfig | None = None,
    parent: ForwardArchiveReader | None = None,
) -> ArchiveReader  # ForwardArchiveReader when streaming or pipe may be True; see below
```

The return type SHALL follow the access mode, through three `typing.overload`
signatures: `streaming` and `pipe` both `False` (the defaults, or the literal `False`)
return `ArchiveReader`; `streaming=True`, `pipe=True` (whatever `streaming` says, since
`pipe=True` implies it), or a `bool` for either whose value is not known statically
return `ForwardArchiveReader`. `ForwardArchiveReader` is the public ABC that
declares every reader method except `members()`, `get()`, `open()` and `read()`, the
four a streaming reader refuses; `ArchiveReader` subclasses it and adds those four.
The distinction SHALL be static only: every reader returned at run time is an
`ArchiveReader` instance, and a streaming reader still raises `ArchiveyUsageError`
from the four methods.

`tests/test_public_api.py` checks each case under both type checkers the project uses
(ty and Pyrefly).

`source`, multi-volume ordering, `streaming`, password candidates/providers, encoding,
configuration precedence, and backend selection retain their existing contracts.
`parent` names the reader, open or closed, whose archive this one was read from; the new
reader then joins that reader's nest (see "A reader opened inside another joins its
nest" and "Limits apply per nest"). `format=None` auto-detects; an explicit format
bypasses detection.

**An explicit argument the resolved backend cannot act on is handled by its
*intent*, and the rule SHALL be applied to every such argument:**

> **Refuse** when the argument is an **assertion about this archive**. **Permit, and
> record a diagnostic**, when it is a **resource offered for use if needed.**

| Argument | Intent | Behaviour when the backend cannot act on it |
| --- | --- | --- |
| `format=` | assertion — "I claim this is a ZIP" | refuse when it cannot hold (see the directory rule below) |
| `password=` | resource — a keyring | permit in **every** form; `PASSWORD_ARGUMENT_UNUSED` for a concrete value, none for a provider |
| `encoding=` | resource — a hint for name decoding | permit; `ENCODING_ARGUMENT_UNUSED` |
| `parent=` | assertion — "this archive was read from that reader" | not backend-specific: every reader joins the nest; a `parent` that is not an archivey reader is refused |

`password=` on a format with no encryption SHALL NOT raise, in any of its forms — a
single value, an ordered sequence, and a provider callable SHALL open identically
(accepted, never consulted). A single value or a sequence records one diagnostic; a
provider callable records none, because it offers a password only if asked. A *wrong*
password on an *encrypted* archive is unaffected and still raises. Each backend SHALL
declare whether it consumes `encoding` (`ReadBackend.USES_ENCODING`) the same way it
declares `ReadBackend.SUPPORTS_PASSWORD`, so the check is central rather than
per-backend silence.

A **directory path** resolves to `ArchiveFormat.DIRECTORY`. An explicit `format=`
naming anything else SHALL raise `ArchiveyUsageError` rather than being discarded:
silently overruling it returns a reader over the directory tree to a caller who
asserted a different format, so every read downstream succeeds on the wrong data.
`format=ArchiveFormat.DIRECTORY` and `format=None` both remain valid. The mirror
conflict, a `format=` with a `DIRECTORY` container on a stream or on a path that exists
and is not a directory, SHALL raise the same `ArchiveyUsageError`. A path the
operating system cannot stat SHALL raise the OS's own error (`FileNotFoundError`,
`NotADirectoryError`, …), the same class it raises under every other `format=`. This
is the assertion half of the rule above, not a special case.

**Diagnostics at open (observable):** On success, advisory events from automatic
detection (if any) appear in this reader's cumulative `diagnostics` for its
lifetime and are not duplicated. Explicit `format=` skips detection, so open
adds no detection diagnostics. Unused-argument diagnostics are emitted before the
reader is returned, so they are readable without listing anything. If open raises,
no reader is returned.

Handoff mechanics (one shared collector/budget, no copy/re-seed): see
`format-detection` and `diagnostics`.

#### Scenario: open matrix

- **WHEN** `open_archive` is called as each row says
- **THEN** it behaves as the row's Expected column says

| Case | Expected |
| --- | --- |
| Auto-detect succeeds | Detection events visible on `reader.diagnostics`; not duplicated |
| `format=ArchiveFormat.ZIP` succeeds | No detection diagnostics from open |
| Open raises | No reader returned |
| `password="secret"` | Returned reader uses that password for encrypted members |
| `password=` a value or a sequence, format with no encryption | Opens; `PASSWORD_ARGUMENT_UNUSED`; no raise |
| `password=` a provider callable, format with no encryption | Opens; no diagnostic; provider never called |
| `encoding=` on a backend that decodes names another way | Opens; `ENCODING_ARGUMENT_UNUSED`; names unchanged |
| Directory path, no `format=` | Opens as `DIRECTORY` |
| Directory path, `format=ArchiveFormat.DIRECTORY` | Opens as `DIRECTORY` |
| Directory path, `format=ArchiveFormat.ZIP` | `ArchiveyUsageError`, naming the path and the requested format |
| File path or stream, `format=ArchiveFormat.DIRECTORY` or an unnamed pair such as `(DIRECTORY, GZIP)` | `ArchiveyUsageError`, naming the source and the requested format |
| Path that does not exist, `format=ArchiveFormat.DIRECTORY` | `FileNotFoundError`, as under `format=ArchiveFormat.ZIP` or `None`; not `ArchiveyUsageError` |
| Path under a file (`a.txt/sub`), `format=ArchiveFormat.DIRECTORY` | The OS's own error, the class it raises under `format=ArchiveFormat.ZIP` or `None` (`NotADirectoryError` on POSIX, `FileNotFoundError` on Windows) |

### Requirement: Declared stream and concurrency capabilities

`open_archive()` SHALL accept two keyword-only booleans, both defaulting to `False`:

- `concurrent_operations=True` — random-access operations may overlap: any number of
  member streams may be open simultaneously, and lookup calls may run from several
  threads. A pass (`stream_members()`, `extract_all()`, `verify_all()`) still has the
  reader to itself in both modes (full contract: `dev-docs/topics/concurrency.md`)
- `seekable_members=True` — every member stream from random `open()` is seekable;
  `stream_members()` yields stay forward-only (below)

The system SHALL NOT expose a flag-enum parameter for this purpose. `open_stream` SHALL
keep its `seekable: bool` parameter, and both entry points SHALL use the same `seekable`
vocabulary for the same concept; concurrency has no meaning for a single standalone
stream, so `open_stream` MUST NOT gain a concurrency parameter.

The `MemberStreams` flag type is the internal representation the booleans map to at
the entry point. It SHALL stay importable from `archivey.types` for backends and tests
and SHALL NOT be re-exported from `archivey` or listed on the API page. It is no longer
an input to `open_archive`. It is NOT required to appear on `CostReceipt` or in
diagnostics — neither carries it, and no requirement SHALL claim otherwise. No public
reader attribute SHALL expose the declared capabilities; the two booleans on
`open_archive` are the whole contract.

**Default (neither declared), every format including directory:** at most one live member
data stream per reader; streams are forward-only. "Live" spans `open()` →
stream `close()`/context exit (not EOF, not GC). A second overlapping `open()`
SHALL raise `ArchiveyUsageError` at the later call and leave the first stream
untouched/readable — the gate never resolves contention by closing a held stream.
The refusal SHALL happen before the member is opened: a refused `open()` SHALL NOT
construct a member data stream, spawn a helper process, or read member data.
(This is a rule about *contention*, not lifetime: `reader.close()` does close
member streams — see "Context-manager and close lifecycle".) Every member
stream (random `open()` and `stream_members()` yields) SHALL report
`seekable() is False`; `seek()` SHALL raise `io.UnsupportedOperation`; `tell()`
SHALL work. Sequential `open → read → close → open next` is unaffected.

With `seekable_members=True`, every file member stream from random `open()` SHALL
report `seekable() is True` and `seek()` SHALL work, including a backward seek
that returns the same bytes. The cost MAY be a full re-decode from the member
start (loud-slow-rewind).

Such a stream over a member that needs decoding (encrypted, listed with a compression
method other than `STORED`, 7z folder members included, or a slice of a decoded archive
stream, as a member of a compressed TAR is) SHALL keep nothing until its
first seek to before the furthest offset it has decoded, and SHALL keep every range it
decodes from then on, the first 8 MiB in memory and the rest in one temporary file, so a
later seek into kept bytes decodes nothing and `STREAM_REWIND_REDECOMPRESSES` reports
only a seek that decodes again. Kept bytes SHALL be charged before they are written to
one allowance per nest, `SpoolLimits.max_seek_bytes` of the outermost reader (a child's
config may lower it), and given back when the stream closes, which removes the file. A
charge the allowance cannot cover, or a temporary file that cannot be written, SHALL
stop the keeping without raising; `max_seek_bytes=0` keeps nothing. A member of a
compressed TAR is listed `STORED`, but a seek back in it decodes the archive stream
again, so it SHALL be kept like a compressed member.
Basis: change `public-open-nested`, design D2 (maintainer rulings 2026-12-14, Q1 "copy
as you go" and Q1b "fold into `seekable_members=True`").

A `stream_members()` handle SHALL report `seekable() is False` and its `seek()` SHALL
raise `io.UnsupportedOperation`, regardless of `seekable_members` and of `streaming`,
on every format including directory and single-file; `tell()` SHALL work. The pass is a
single-pass decode and owns the position: a seek would decode again behind the
iterator's back, and on a solid or piped member it cannot be done at all. The rule is
uniform so that callers cannot come to rely on a handle that seeks on some formats
only. A caller that needs to seek opens the member with random `open()` under
`seekable_members=True`.

`ArchiveyUsageError`'s message SHALL name the parameter a caller would pass to
allow the operation (`concurrent_operations=True`), not an internal type.

`open_archive()` SHALL capture the caller stack once; `ArchiveyUsageError`
SHALL include that `file:line`. Full stack is retained on the reader for
diagnostics (no config knob). Capabilities are per-archive intent only — no
`ArchiveyConfig` equivalent, no per-`open()` flag. Access cost never determines
legality; the cost receipt describes expense.

**Internal ops exempt:** `extract_all()` (incl. hardlink recovery), symlink-target
reads, password confirmation, and other library-internal opens run under internal
scopes and need no declared capability.

**Out of gate scope:** non-overlapping open *order* on solid archives (each
re-decode from block start) stays under `AccessCost` / `solid_block_count` /
`stream_members()` steer. Docs for the capability booleans SHALL state this.

#### Scenario: capability gate matrix

| Case | Expected |
| --- | --- |
| Overlapping second `open()` without `concurrent_operations` (ZIP/TAR/ISO/single-file/dir) | `ArchiveyUsageError` at later `open()` with open_archive `file:line`; first stream remains readable |
| Refused second `open()` without `concurrent_operations` | Raises before the member is opened — no member stream constructed, no helper process spawned, no member data read |
| Non-overlapping open/read/close loop, no capabilities declared | All opens succeed |
| Stream without `seekable_members` (incl. real directory file) | `seekable()` false; `seek()` → `io.UnsupportedOperation`; `tell()` + forward reads OK |
| Same member via random `open()` with `seekable_members=True` | `seekable()` true; backward seek rereads; loud-slow-rewind when there is no index/accelerator |
| That stream, compressed member, read forward only | Keeps nothing, writes no temporary file |
| That stream, seek back, per format | ZIP deflate, 7z LZMA/LZMA2, a `.tar.gz` member keep; ZIP stored, 7z copy keep nothing |
| That stream, second visit to a range after a seek back | Read from the kept bytes; decodes nothing; no rewind report |
| That stream, `SpoolLimits(max_seek_bytes=0)` or the nest's allowance spent | Every backward seek decodes again, as before; nothing raises; the rewind report names `max_seek_bytes` when room was the reason |
| `stream_members()` handle with `seekable_members=True`, `streaming=False` or `True`, file source, every format | `seekable()` false; `seek()` → `io.UnsupportedOperation`; `tell()` + forward reads OK |
| `extract_all()` with nothing declared | Completes; internal opens ungated |
| `open_archive(p, member_streams=...)` | `TypeError` — the parameter no longer exists |
| Seek before the start of a random `open()` stream with `seekable_members=True`, or of an `open_stream(seekable=True)` one | Relative (`SEEK_CUR` / `SEEK_END`) underflow clamps to 0, as `io.BytesIO`; negative `SEEK_SET` or unknown `whence` → `ValueError`, never a translated archive error; a non-integer offset or `whence` (`seek(1.5)`) → `TypeError` with `io.BytesIO`'s message, before the stream moves. Directory member: relative underflow is the OS file's `OSError` |
| Seek back from the end (`seek(-n, SEEK_END)`) of a member with a declared size | Counts from the declared size, where the reads end, also when damaged data decodes to another length (DR-5; `compressed-streams`: a read stops at the declared size) |
| Seek after a read or a seek that raised | Reads from the new position, up to the damage; the error comes again from the read that reaches it. A seek that raised at a limit: until the next seek, every read raises the limit again, or the member's content error if a read already raised one (`compressed-streams`: a seek re-decodes from the nearest seek point) |
| `read(n)` on any member stream with a size that is neither an integer nor `None` (`read(1.5)`, `read("3")`), or an integer outside the `Py_ssize_t` range (`read(2**70)`) | `TypeError`, or `OverflowError` for the out-of-range integer, with `io.BytesIO`'s message, before anything is read; later reads return the member's bytes, never a translated archive error. `read(None)` reads to EOF |

### Requirement: Multi-volume and multi-source input

`open_archive()` SHALL accept a multi-volume archive either way and present one
logical `ArchiveReader`:

- **Single path in a volume set** (e.g. `name.7z.001`, `name.exe.001`,
  `name.tar.gz.part01`, `name.part1.rar`, `name.part1.sfx`, `name.rar` + `name.r00`…,
  `name.arj` + `name.a01`… (`dev-docs/formats/arj.md`, Volume rules), the
  cabinets a CAB header names (`dev-docs/formats/cab.md`, Set rules), or
  an old-scheme SFX first volume `name.exe` / `name.sfx` + `name.r00`): discover
  siblings in natural order. When two files carry the same part number in different zero
  padding (`q.part2.rar` and `q.part02.rar`, `x.7z.002` and `x.7z.0002`, `x.tar.part2`
  and `x.tar.part02`), or in different case on a case-sensitive filesystem
  (`Q.PART2.RAR`), discovery SHALL take one of them, as unrar and 7-Zip do by keeping
  the spelling and padding of the name opened (widened once the number outgrows the
  padding): the name opened, then the one padded like that predicted name, then the
  predicted name as spelled, then one spelling the base as opened, then (RAR) a `.rar`
  over an `.exe` / `.sfx`, then the lowest name — never directory listing order
- **Stub-only SFX** (`name.exe` / `name.sfx` with no archive magic) beside
  exactly one of `name.exe.001`, `name.7z.001`, `name.zip.001`: open that
  first volume's set, including when `format=` is set. Two of those names
  SHALL raise `UnsupportedFeatureError`. A stub that itself contains archive
  magic SHALL open as that archive (no redirect). If `format=` names a
  different container than the sibling, raise `ArchiveyUsageError`.
- **Explicit ordered `source` sequence**: use that order as volumes

A part found by discovery (a sibling, or the set a stub leads to) that is a symbolic
link SHALL raise `OpenError` naming it: archivey does not follow a link it found on
its own. The path the caller named and its directory may be links, and a sequence
that names a link reads it. `ArchiveyConfig(discover_volumes=False)` SHALL turn
discovery off for `open_archive()` and `detect_format()` alike: a path is read as
the one file it names, a stub does not lead to its set, the RAR reader does not
look for volumes beside the path either, and a lone numbered part is not refused as
a set with parts missing. The link check runs once, at discovery; a part swapped for
a link afterwards is not caught.

#### Scenario: discovery matrix

| Case | Expected |
| --- | --- |
| `x.zip.001` beside `x.zip.002`, a symlink to another file | `OpenError` naming `x.zip.002`; the same two passed as a list read |
| A set in a directory reached through a symlink | Read as before |
| `tinyvol.part1.rar` with `discover_volumes=False` | `TruncatedError` (volume 2 is missing); the set passed as a list reads |
| A stub `vol.exe` beside `vol.zip.001` with `discover_volumes=False` | `FormatDetectionError` from `open_archive()` and `detect_format()` |
| A stub `vol.exe` beside `vol.zip.001`, a symlink | `OpenError` naming `vol.zip.001` |
| `l.zip.001`, a symlink the caller named, beside a regular `l.zip.002` | Read as before |
| `x.zip.001` with `discover_volumes=False`, `x.zip.002` beside it | Read alone as the start of the ZIP that was cut, not "part 2 missing" |
| `x.zip.002` with `discover_volumes=False` | Refused by its name as a ZIP split segment with nothing opened |
| `x.7z.001` with `discover_volumes=False`, `x.7z.002` beside it | Opened alone; the 7z reader refuses what it finds (`TruncatedError`), not "part 2 missing" |

Joining depends on the naming scheme. Numbered parts (`name.EXT.NNN`, three digits or
more, `EXT` one of `7z` / `zip` / `exe`) and split parts (`name.EXT.partN`, any
`EXT`, one digit or more, the marker ending the name: what `split
--numeric-suffixes=1 … name.EXT.part` and download sites write) are byte slices of
one file: they SHALL be concatenated, and the result SHALL be read as the file it
is, in any format, with `ArchiveInfo.is_multivolume = True`. A RAR file cut that way
is one RAR file, not RAR volumes. A split set SHALL be read under its base name
(`lean.tar.gz` for `lean.tar.gz.part01` …), so detection by extension and a
single-file member's name see the file that was cut; a numbered set keeps its first
part's name. A GNU tar multi-volume set (`tar -M`), as a list or by split-part
names, SHALL be read as the one archive GNU tar wrote: every volume after the first
opens with an optional `V` label and an `M` continuation header, which SHALL be
dropped. Where nothing runs on into a volume, GNU tar may write no `M` header: the
volume then starts with the end of the archive, with a member's own header, or inside
the header chain of a member with no data. When the members are listed, each `M`
header strictly inside a member SHALL be checked against it: inside a member with
data, it names the member (cut to 100 bytes); in the member's data, its offset and
size add up to the member's size and its size is the bytes left from there; among
the member's headers, its offset is 0. For a sparse member the offset counts logical
bytes and the size stored ones, so before its data the offset is its logical size less
its stored size instead of 0. A volume with no `M` header SHALL join on a member
boundary, inside the header chain of a member with no data, or in the end of the
archive; an unlabelled volume whose `M` header falls on a member boundary SHALL give
offset 0, or that sparse offset; an `M` header with the sparse offset at, or inside the
header chain of, a member with no data SHALL be the one of the next member with data (or
of a sparse member that is all hole before it), by its name, its size and its offset. GNU
tar names a member with data in one `M` header only: a later volume that opens at that
member's own header or among its headers SHALL also join with no `M` header, or with one
that names the member after it. A volume join among headers that do not parse SHALL
raise `TruncatedError`. A list with no
`M` header and no label anywhere whose joins fail is no GNU set (a plain TAR cut by
`split`), and SHALL raise `UnsupportedFeatureError`. A first volume that starts with an
`M` header, a check that fails, a `V` label whose volume number ("LABEL Volume N") is
not the volume's place in the set, and a last volume after which the archive has no
end-of-archive marker SHALL raise `TruncatedError` naming the volume. A missing volume
that both started and ended on a member boundary leaves the bytes around the gap whole,
so it is not seen unless the volumes are labelled; GNU tar does not see it either. Nor
is one that started inside the header chain of a member with no data, whose `M` header
names a later member, nor one after which only members with no data follow. A member
with data SHALL raise `TruncatedError` when a volume with no `M` header opens in its
data, or, unless an earlier `M` header named the member, at its header or among its
headers (in a list with no `M` header and no label anywhere it SHALL raise
`UnsupportedFeatureError`); a set in GNU
tar's POSIX format (`g` headers with `GNU.volume.*` records) SHALL raise
`UnsupportedFeatureError`. Any other list of two or more sources that are not named
parts of one byte-slice set SHALL be read only as a multi-volume format (7z, RAR, ZIP,
ARJ, CAB), and any other detected format SHALL raise `UnsupportedFeatureError`, since
nothing says the sources are one file. RAR parses self-describing volumes in order and
stitches boundary-spanning members. Incomplete/out-of-order sets SHALL raise
`UnsupportedFeatureError` or a truncated/corrupt error — never a partial result
presented as complete. A RAR set with volumes missing (first, middle or last) lists the
members the volumes present hold and then raises `TruncatedError`, the channel a cut
file uses (RAR's handbook page, "Missing volume rules").

An explicitly passed sequence gets no discovery, so it SHALL be required to name the
parts of one archive, and a sequence mixing two sets SHALL raise
`ArchiveyUsageError` naming both. Part numbers alone cannot detect this —
`alpha.zip.001` and `beta.zip.002` are a valid `1, 2` — and the result would be
bytes belonging to neither archive. All four volume naming schemes SHALL be covered,
by three rules:

- parts carrying a number SHALL all be in the same scheme, the parts of one set being
  all named the same way;
- within that scheme their bases SHALL agree, compared case-insensitively against the
  base that scheme reads;
- a name carrying no part number but shaped like a first volume (`<base>.rar` /
  `.exe` / `.sfx`) SHALL be required to share its stem with the old-scheme parts
  present (any name ending in one non-digit and two digits, the shape discovery
  walks: `.r00` … `.r99`, `.s00` … and on),
  and SHALL be refused beside parts of another scheme — except that an `.exe` /
  `.sfx` beside a numbered set is the 7-Zip stub, whose name is not derived from
  theirs, and is allowed.

A `<base>.partN.rar` names both a `.partN` part and an old-scheme first volume based
on `<base>.partN`, so it SHALL be read as the latter when the sequence carries
old-scheme parts on that base, which is the reading discovery produces from those
names.

A sequence in which no name carries a part number SHALL NOT be subject to these rules,
nothing in it saying that any of the names is a volume.

The check is on names only: parts of one set in different directories remain valid, an
item whose name matches none of the above is passed through in the position given (and
suspends the completeness check for that sequence), an unrelated item whose extension
is one non-digit and two digits (`readme.p12`) SHALL count as an old-scheme part, the
name alone not separating it from `beta.s00`, and a sequence containing an open
stream is not checked, a stream having no name to compare. Completeness (numbered
`1..N` with no gaps, or `0..N-1` for a split set that has a part 0, as `split -d`
numbers it) applies to the numbered and split schemes only, RAR volumes being
self-describing. A split set numbered from 0 with its part 0 missing cannot be told by
name from a set numbered from 1, so it is joined and fails when read
(`CorruptionError`), not as truncated. Missing last parts cannot be told by name
either, since `1..k` is complete numbering for any `k`: the joined file ends early.
Where its format shows the cut (a stream or member cut short, a missing directory),
reading it SHALL raise `TruncatedError`. A format whose valid prefix is a whole file,
such as gzip cut between concatenated members, cannot show it, and reads short.
For a TAR, whose walk would otherwise warn of a missing end-of-archive marker, the
walk of a joined byte-slice set that ends with no marker SHALL raise `TruncatedError`
naming the last part; members listed before it stay readable.

With discovery on, a lone first part (`.001`, `.part1`, or `.part0` as `split -d`
numbers) SHALL be read as the start of the file that was cut (maintainer ruling,
2026-12-20): the members it holds are listed, and reading past its end raises as for
any archive cut there, such as `TruncatedError` from a TAR walk with no end-of-archive
marker (naming the part), a ZIP with no central directory or a cut gzip stream. A
format whose index is at the end (7z) fails at open. A file merely named like a first
part then reads with no error. A lone later part, with discovery on and no sibling
found, SHALL raise `TruncatedError` naming the missing parts before anything is read:
a numbered part unless `format=` names a format other than ZIP or 7z, a split part
unless `format=` names any format, which is then honoured and the one file read as
that format. With discovery off a part is read as the one file it is, under its own
name. A lone remote (`OpenFile`) part, never searched, is refused the same way even
when it is the first, with the advice to pass the parts as a list.

#### Scenario: volume input matrix

| Case | Expected |
| --- | --- |
| `open_archive("disc.7z.001")` with siblings present | One reader for the whole set |
| `open_archive("vol.zip.001")` (or `.tar.gz.part01`) with no siblings | Read as the start of the cut file: its whole members listed, then `TruncatedError` where it ends; a whole archive under the name reads with no error |
| `open_archive("vol.7z.003")` (or `.zip.002` / `.tar.gz.part05`) with no siblings | `TruncatedError` names the missing parts |
| `open_archive("lean.tar.gz.part05")` beside `.part01` … `.part14` | One `TAR_GZ` reader over the joined bytes, read as `lean.tar.gz`; same from a list of the parts, local or `OpenFile` |
| `open_archive("x.tar.gz.part1", format=TAR_GZ)` with no siblings | The one file read as `TAR_GZ` |
| `open_archive("x.rar.part1")` beside `x.rar.part2`, or `x.exe.001` + `.002` cut from a RAR SFX | One RAR archive, not a RAR volume set |
| `open_archive([BytesIO(...), BytesIO(...)])` holding a cut `.tar.gz` | `UnsupportedFeatureError`: unnamed sources are not known to be one file |
| `open_archive([v1.tar, v2.tar, v3.tar])` written by `tar -c -M -f v1.tar -f v2.tar -f v3.tar` (or `x.tar.part1` … by name) | One `TAR` reader over the archive GNU tar wrote, `is_multivolume = True` |
| The same set missing `v2.tar`, or with `v1.tar` or `v3.tar` missing | `TruncatedError` naming the volume where the gap shows: at open for the first or last, when the members are listed for one in the middle |
| `open_archive([a.tar, b.tar])`, two whole archives | `UnsupportedFeatureError`: `b.tar` continues nothing; at open when `a.tar` has fewer than 16 members, otherwise when the members are listed (`extract_all` writes `a.tar`'s files first) |
| `open_archive("q.part1.rar")` (or `x.7z.001`) beside its set and a stray `q.part02.rar` (`x.7z.0002`) | The set `q.part1`, `q.part2`, `q.part3`; the stray is not read |
| `open_archive("archive.exe")` with `archive.r00` siblings | One logical RAR archive; `.exe` / `.sfx` is volume 1 |
| `open_archive("vol.exe")` with a stub-only exe and `vol.exe.001` / `vol.7z.001` / `vol.zip.001` | One reader for that set |
| `open_archive("vol.exe", format=ZIP)` with a stub-only exe and a zip first volume | One reader for that set |
| `open_archive("vol.exe", format=SEVEN_Z)` beside a zip first volume | `ArchiveyUsageError` |
| `open_archive("vol.exe", format=ZIP)` with embedded ZIP SFX and a sibling volume | Opens the stub; no redirect |
| `open_archive("vol.exe")` with two of those first-volume names | `UnsupportedFeatureError` |
| `open_archive([vol1, vol2, vol3])` in order | One archive in that order |
| `open_archive([alpha.zip.001, beta.zip.002])` | `ArchiveyUsageError` naming both bases |
| `open_archive([alpha.part1.rar, beta.part2.rar])`, or `[alpha.rar, beta.r00]`, or `[alpha.tar.part1, beta.tar.part2]` | `ArchiveyUsageError` naming both bases |
| `open_archive([x.zip.001, x.zip.part2])` | `ArchiveyUsageError`: two schemes |
| `open_archive([alpha.rar, alpha.r00, …, alpha.r99, beta.s00])` | `ArchiveyUsageError` naming both bases; the old scheme is checked past `.r99` |
| `open_archive([alpha.rar, alpha.r00, readme.p12])`, or `[alpha.zip.001, alpha.zip.002, notes.e01]` | `ArchiveyUsageError`: the stray has the old-scheme part shape |
| `open_archive([alpha.rar, alpha.r00, readme.bak])` | Joins in that order; `readme.bak` matches no scheme and is passed through |
| `open_archive([movie.part1.rar, movie.part2.rar, readme.rar])`, or `[alpha.zip.001, beta.part1.rar]` | `ArchiveyUsageError`: two sets |
| `open_archive([stub.exe, vol.7z.001, vol.7z.002])` | One archive in that order; the stub is not a second set |
| `open_archive([Show.part1.rar, Show.part1.r00, Show.part1.r01])` | One archive in that order; volume 1 of the old-scheme set |
| `open_archive([Show.part1.rar, Show.part2.rar, Show.part1.r00])` | `ArchiveyUsageError`: two sets |
| `open_archive([alpha.rar, beta.rar])` | One stream over both; no part number, so no set to check |
| `open_archive([a/alpha.zip.001, b/alpha.zip.002])` across directories | One archive in that order |
| Missing volume | Raise at open or first dependent read; no partial member list presented as complete |
| RAR set missing a volume (first, middle or last) | Members in the volumes present listed, from any of them, then `TruncatedError`; a member with data in a missing volume raises `TruncatedError` when read |

### Requirement: Archive metadata access

The system SHALL expose read-only:

```python
@property
def info(self) -> ArchiveInfo: ...

@property
def cost(self) -> CostReceipt: ...

@property
def format(self) -> ArchiveFormat: ...

@property
def format_info(self) -> FormatInfo | None: ...
```

`info` is format/version/solid/member count/comment/encryption/multivolume/cost.
`cost` is listing/access/stream capability/solid block count. `format` is the
`(container, stream)` pair. `format_info` is the `FormatInfo` from the detection
`open_archive` ran, kept rather than repeated, so it equals what `detect_format`
reports for the same source; it is `None` when `format=` was passed (no detection
ran), and a directory reports the same fixed `DIRECTORY` / `CERTAIN` / `"directory"`
answer `detect_format` gives.

#### Scenario: metadata after open

| Case | Expected |
| --- | --- |
| Successful open | `ar.info`, `ar.cost`, `ar.format`, `ar.format_info` available immediately without extra I/O |
| Opened with `format=` | `ar.format_info is None` |
| Opened by detection | `ar.format_info == detect_format(source)`, without a second detection |

### Requirement: MemberListReport surfaces partial listings with terminal errors

The system SHALL expose an immutable listing report and a materializing accessor
that always returns both recovered members and any terminal archive-level error:

```python
@dataclass(frozen=True)
class MemberListReport:
    members: tuple[ArchiveMember, ...]
    error: ArchiveyError | None
    diagnostics: DiagnosticSummary

def members_report(self) -> MemberListReport: ...
```

`members_report()` SHALL recover every member the backend can list before a
terminal archive-level failure, put them in `members` (archive order), set
`error` to that failure or `None` when the listing is complete, and attach a
point-in-time `diagnostics` snapshot for the operation. It MUST NOT raise for
terminal archive-level listing errors covered by this requirement (those belong
on `error`). Open-time failures and `ResourceLimitError` from `ListingLimits`
SHALL still raise (limits are not the damage story).

`error is None` SHALL mean the listing is complete. Callers MUST treat a
non-`None` `error` as an incomplete listing even when `members` is non-empty.
The report SHALL iterate, index, and size as its `members` sequence (same
ergonomics as `ExtractionReport` vs its results). Testing its truth SHALL raise
`TypeError`, as for `ExtractionReport` and `VerifyReport`: a sequence's truth is
whether it is empty, and an incomplete listing with members would read as success.
`ok` SHALL be `error is None`, and `raise_for_failure()` SHALL raise `error` when it
is set and do nothing otherwise.

Members in the report SHALL be identity-stamped for this reader (`member in
reader`) so `open(member)` works for recovered `FILE` members. An incomplete
report (`error` set) MUST NOT be treated as a successful complete materialization:
subsequent `members()` / `get(name)` MUST still raise the terminal error rather
than return a silent partial list.
`members_report_if_available()` SHALL return a `MemberListReport | None`: the stored
report when one exists without scanning — complete (`error is None`) **or**
incomplete (`error` set) from a prior pass — or the upfront index as a complete
report for backends that carry one; `None` only when nothing is materialized and a
scan would be required. Returning an incomplete report to a caller MUST NOT change
the complete-or-raise behaviour of `members()` / `get(name)`; the report self-labels
via `error` and those methods still raise.

`members_report_if_available()` SHALL give the same answer before a pass and at any
point during it: the report published when the pass started, or `None`. Inside a pass
it reads nothing and takes no token (`dev-docs/topics/concurrency.md`,
"Passes"). After a pass that reached its end it returns the full report: every member
(`error is None`), or, on a damaged archive, the members before the damage with the
`error`. After a pass left part-way (a `break`) it returns what it returned before the
pass: the full report on a format with an upfront index, `None` on one without (TAR, a
ZIP with no central directory, a directory). A streaming pass stopped by a listing limit
leaves `None`. So that the answer does not depend on when the loop asks, every streaming
pass over a format with an upfront index reads the whole index when it starts, before
its first member, as `members()` would (maintainer, 2026-11-24).

On `streaming=True`, `members_report()` MAY start or finish the single forward
pass and thereby consume it; it still returns a report instead of raising on
terminal archive-level listing errors. It is the streaming reader's listing
method: a caller that needs complete-or-raise there raises `report.error` itself.

`members_report()` returns, rather than raises, only terminal archive damage found
while listing (`CorruptionError`, including `TruncatedError`). Every other failure
SHALL raise: `ResourceLimitError` from `ListingLimits`, `ArchiveyUsageError` on
misuse (closed reader, an overlapping call), and any other error the listing hits
(`EncryptionError`, `DiagnosticRaisedError`, the `ReadError` of a pass that failed
earlier, an I/O error).

#### Scenario: members_report / MemberListReport matrix

| Case | Expected |
| --- | --- |
| Clean archive | `error is None`; `members` is the full fully-resolved list |
| TAR rejected mid/final header after prefix (Option F) | `members` = recoverable prefix; `error` is `CorruptionError`; report stored incomplete |
| Absent/short TAR trailer with `ARCHIVE_EOF_MARKER_MISSING` set to `RAISE` | `DiagnosticRaisedError` raised: the caller's policy firing, not listing damage, so it is not carried on `error` |
| `members_report()` then `members()` on same RA reader after incomplete | `members()` raises the terminal error (not a partial list) |
| `open(report.members[i])` for a recovered FILE after incomplete | Succeeds by identity |
| `get(name)` after incomplete | Raises terminal error / does not pretend completeness |
| `members_report_if_available()` after incomplete pass already ran | Returns the incomplete report (prefix + `error`); count is a floor |
| `members_report_if_available()` with no materialization and no upfront index | `None` |
| `ListingLimits.max_members` exceeded during `members_report` | `ResourceLimitError` raised (not soft-returned on `error`) |
| Streaming `members_report` after recoverable prefix + terminal error | Report with prefix + error; pass consumed |
| `bool(report)` / `if report:` | `TypeError` naming `ok`; `report.ok` is `error is None`; `report.raise_for_failure()` raises `error` |

### Requirement: Sequential in-order iteration

```python
def __iter__(self) -> MemberPass[ArchiveMember]: ...   # sequential, in-order
def members(self) -> list[ArchiveMember]: ...          # materialize (RA only)
def members_report(self) -> MemberListReport: ...         # prefix + error report
def members_report_if_available(self) -> MemberListReport | None: ...  # report peek
```

`__iter__` SHALL return a `MemberPass` of members (see "Streaming member access" for
what closing one does). On a streaming reader it is the reader's one pass and holds the
reader while paused, as a `stream_members()` pass does. On a random-access reader it
holds nothing between members, so `for m in reader: reader.open(m)` works.

`__iter__` MUST yield in archive order without loading all members into a
*caller-visible* complete cache before the first yield when a terminal
archive-level error will follow a recoverable prefix. In **random-access** and
**streaming**, after yielding every recovered member, a terminal archive-level
listing error SHALL propagate (yield-then-raise). In **random-access**,
`members()` MAY scan formats without a central directory; after **successful
complete** materialization, later `__iter__` calls MUST use the cache. In
**streaming**, no cache-replay: `__iter__` is part of the single forward pass (see
`access-mode-and-cost`).

`members()` SHALL remain **complete-or-raise**: it returns a fully-resolved
`list[ArchiveMember]` only when the listing completes; on a terminal
archive-level listing error it SHALL raise that error and MUST NOT return a
partial list. Prefer `members_report()` when both the prefix and the error are
required.

`members_report()` SHALL carry the fully-resolved members (`link_target_member`
filled where the target exists, incl. forward-pointing and last-wins symlinks)
when complete. In RA its members are the ones `members()` returns. On
`streaming=True` it returns the stored report if the pass already ended, else
**finishes that pass** (from start or draining an interrupted one), resolves
links, and returns the report. It is the only listing method that runs after an
iteration method has started; running it consumes/finishes the pass. There is no
separate complete-or-raise list method for a streaming reader: the caller raises
`report.error`, or iterates `stream_members()` and ignores the streams.

A live forward pass leaves forward-pointing symlinks unresolved at yield time.
Completing a pass **successfully** via `__iter__`, `stream_members`,
`extract_all`, or `members_report` SHALL store a complete `MemberListReport`
(`error is None`) finalized in place on already-yielded objects so
`members_report_if_available()` returns it. An abandoned pass (early `break`, no
`members_report()`) SHALL NOT finalize. A pass that ends in a terminal
archive-level listing error after a prefix SHALL store an incomplete report
(`error` set) — never a complete one (see `MemberListReport` requirement).

No `__len__` / `__getitem__` (not a collection; protocols are probed implicitly —
`list(reader)` probes `__len__` for preallocation). `len(ar)` → Python `TypeError`
in every mode; use `len(ar.members())`, `ar.info.member_count`, or count while
iterating. `list(ar)` just iterates (and may raise after yielding a prefix).

`members_report_if_available()` is a report peek: it returns the stored
`MemberListReport` (complete or incomplete) when one exists without scanning, or
the upfront index as a complete report for backends that carry one, else `None`.
It never scans, reads member data, or starts/consumes the forward pass — an
incomplete report is only returned when a prior pass already stored it, so the
never-scan promise holds. Report members may have unresolved links when targets
live in member data (see `access-mode-and-cost`); link resolution is independent
of `error` (completeness).

With `streaming=True`, `members()` / `get()` / `open()` / `read()` SHALL raise
`ArchiveyUsageError` uniformly. Only one forward pass
(`__iter__`/`stream_members` or one `extract_all`) is allowed, with
`members_report()` to finish/return it and `members_report_if_available()`
anytime.
Canonical access-mode × method table: `access-mode-and-cost`.

#### Scenario: iteration / access-mode matrix

| Method / action | `streaming=False` | `streaming=True` |
| --- | --- | --- |
| `__iter__` | Yields in order; after successful complete materialization, from cache; terminal archive error → yield prefix then raise | Single-use forward pass; terminal archive error → yield prefix then raise; second `__iter__`/`stream_members`/`extract_all` → `ArchiveyUsageError` |
| `members()` | Full scan if needed; complete list or raise (no partial return) | `ArchiveyUsageError` |
| `members_report()` | Returns `MemberListReport` (prefix + `error`) on terminal archive damage; raises on limits and usage errors | Same; may consume the pass |
| `members_report()` after early `break` | n/a | Drains remainder; report (prefix + `error` on terminal damage); pass consumed |
| `members_report_if_available()` after completed **successful** pass | Complete report (`error is None`) if indexed/cached | Complete report (not `None`); forward-link finalization visible on yielded objects |
| `members_report_if_available()` after incomplete (error) pass already ran | Incomplete report (prefix + `error`) | Incomplete report (prefix + `error`) |
| `members_report_if_available()` after abandoned pass / before any materialization | `None` (unless upfront index) | `None` |
| `len(ar)` | `TypeError` | `TypeError` |
| `list(ar)` | Iterates (may raise after prefix) | Iterates (consumes the single pass; may raise after prefix) |

### Requirement: Listing resource limits

The system SHALL define frozen `ListingLimits` and apply them from the reader's
open `ArchiveyConfig.listing_limits` when registering members into a
materialized or resolved member list (`members()`, `members_report()`, and any
path that materializes via `_materialize_members` / equivalent). There is no
per-call listing-limits override.

```python
@dataclass(frozen=True)
class ListingLimits:
    max_members: int | None = 262_144
    max_metadata_bytes: int | None = 64 * 2**20  # 64 MiB
    max_decoded_bytes: int | None = 4 * 2**30  # 4 GiB
    UNLIMITED: ClassVar["ListingLimits"]
```

`None` on a field disables that guard. `ListingLimits.UNLIMITED` disables all three.
Crossing any guard SHALL raise `ResourceLimitError` naming the knob and
limit. Format-local parser bounds (e.g. 7z header-size checks) MAY still raise
at parse/open for nonsensical or hostile headers and are complementary, not a
substitute. ZIP, 7z, RAR and ISO apply `listing_limits.max_members` at parse
(`format-zip`, 7z's handbook page, `format-rar`, `format-iso`); `None` disables that
bound. Other formats that build an internal member table during `open_archive()`
MAY still allocate up to their own parser ceilings before spine `ListingLimits`
are evaluated as the reader lists members. Being indexed is not the same as
applying `max_members` at parse.

**Every listing call enforces them:** `members()`, `members_report()`,
`stream_members()`, `for member in reader` and `extract_all()` SHALL apply
`ListingLimits` in both access modes, and SHALL raise the same
`ResourceLimitError` on the same archive. A pass that lists as it goes (every
streaming reader, and a random-access TAR) yields the members registered within
the limits and raises at the member that crosses one, before yielding it and
before parsing further headers; it publishes no listing, so
`members_report_if_available()` returns `None` after it. A random-access reader
that lists the whole archive before the first yield (ZIP, directory, 7z, RAR,
ISO) raises before the first yield. On any random-access reader, TAR included,
`for member in reader` lists the whole archive first, unlike `stream_members()`.
On a random-access reader a later listing call walks again and raises the same
error; so does `members_report_if_available()` on a reader with an upfront
index (ZIP from a seekable source, 7z, RAR, ISO, single-file).
An archive with more members than the limits allow is read only by raising
them; `ListingLimits.UNLIMITED` streams any archive, and the reader then keeps
every member until it closes. Formats that apply `max_members` at parse (ZIP,
7z, RAR and ISO) fail at `open_archive` instead (ZIP, when its end record
understates the count, as the directory walk passes the limit). A ZIP read from a
non-seekable source has no directory to read at open: its forward pass charges
`max_members` on the local headers as it yields members, and again on the directory
entries it reads after the last member (`format-zip`).

`max_decoded_bytes` SHALL cap the bytes one listing pass decodes on its own: a
compressed TAR's (or cpio's, or another `decompress()` layer's)
stream as the walk reads headers and skips member data, the start of each compressed
member a streaming ZIP pass decodes as it passes over it (up to the link-target cap
and a reparse prefix), a solid folder decoded up to the symlinks whose targets the
listing reads, the first header a reader parses at open, a 7z header stored
compressed, decoded at open, and what a format's reader charges at open. Each
reader's listing SHALL count from zero, and so SHALL a walk started over after a
failure. A reader that `ReaderContext.open_nested` builds SHALL also charge what its
listing decodes to the enclosing listing while that listing runs, so one listing pass of
the outermost archive decodes at most `max_decoded_bytes` across all its levels (a
`.pkg`'s payloads, a `.deb`'s tars). An inner reader's walk outside the enclosing
listing (reading a nested member again) SHALL count on its own. Bytes a caller reads
from a member SHALL NOT count, whether between walk steps or on another thread. The step
that crosses the cap SHALL decode at most one byte past it and raise
`ResourceLimitError` naming `max_decoded_bytes`; a 7z header that does not fit SHALL be
refused before it is decoded. Detection's decoding is held by `DetectionBudget`, not by
this cap.

#### Scenario: listing a .tar.gz past the decode cap

- **GIVEN** `ListingLimits(max_decoded_bytes=100_000)` and a `.tar.gz` of three
  100 000-byte members
- **WHEN** `members()` runs, or a streaming `stream_members()` pass skips every member
- **THEN** it raises `ResourceLimitError` naming `max_decoded_bytes=100000`
- **AND** a streaming pass that reads every member instead counts only the headers,
  and lists under a cap of 50 000

#### Scenario: listing-limits matrix

| Case | Expected |
| --- | --- |
| Default config, archive with ≤262_144 members and metadata under 64 MiB | `members()` / `members_report()` succeed |
| Registered member count would exceed `max_members` | `ResourceLimitError` before/at that registration, or at `open_archive` on formats that apply `max_members` at parse (`format-zip`, 7z's handbook page, `format-rar`, `format-iso`); no full cache published |
| Cumulative retained metadata would exceed `max_metadata_bytes` | `ResourceLimitError` naming `max_metadata_bytes`, at `open_archive` on 7z and RAR, which weigh the names their headers hold at parse ("Listing metadata-byte accounting", `format-rar`) |
| RAR archive whose compressed RAR 1.5-4 comments, each weighed by the larger of its declared size and its packed bytes, total more than `max_metadata_bytes` | `ResourceLimitError` naming `max_metadata_bytes` at `open_archive` (`format-rar`) |
| `ListingLimits.UNLIMITED` | Count, metadata and decoded-bytes guards disabled |
| `stream_members()` / `for member in reader` / `streaming=True` over an archive that would fail `members()` under defaults | The same `ResourceLimitError` `members()` raises: at `open_archive` on formats that apply `max_members` at parse (ZIP, 7z, RAR and ISO; ZIP also as its directory is walked; together with 7z's and RAR's weighing of the names and comments their headers hold against `max_metadata_bytes` (RAR's compressed comments by declared or packed size, whichever is larger) and ISO's weighing of the directory records, UDF directories, UDF File Entries and UDF Indirect Entries it parses against `max_metadata_bytes` and its count of UDF names (the UDF tree, parsed whole at open whether listed or not) against `max_members`); otherwise during the pass, as the next rows say |
| `extract_all` path that materializes members first | Same listing caps as `members()` before extraction bomb guards |
| `extract_all` on a streaming reader, or on a random-access TAR | Same caps, checked as members arrive in the one pass: `ResourceLimitError` at the member that crosses a cap, before it is written |
| `stream_members()` on a streaming reader or a random-access TAR, past a cap | Yields the members within the caps, then raises `ResourceLimitError` at the member that crosses one, without parsing the headers after it; `members_report_if_available()` then returns `None` |
| `stream_members()` on another random-access reader, or random-access `for member in reader`, past a cap | `ResourceLimitError` before the first yield |
| `members()` / `members_report()` on a random-access reader after such a pass | The same `ResourceLimitError` |

### Requirement: Listing metadata-byte accounting

The system SHALL measure `max_metadata_bytes` as a **safety-oriented weight** of
retained string/bytes fields accumulated as members are registered, plus
archive-level `ArchiveInfo.comment` once when known. Exact UTF-8 encoding of
every field is not required — the cap exists to bound metadata bombs, not to
mirror an allocator — but the weight MUST NOT under-count UTF-8 size:

- `str` fields `name`, `comment`, `link_target`, `uname`, `gname`: a cheap
  upper bound on UTF-8 length — `len(s)` when `s` is ASCII, otherwise
  `4 * len(s)` (UTF-8 is at most 4 bytes per code point). Implementations MAY
  use a stricter exact encode; they MUST NOT use a measure that can be smaller
  than UTF-8 (plain `len(s)` on non-ASCII would under-count a Unicode name bomb).
- `raw_name`: `len(raw_name)` when not `None` (stored archive bytes; already exact)
- `extra`: lengths of `str` / `bytes` values under the same rules; for a one-level
  `dict` value, its `str` / `bytes` keys and values (archive-sized text such as TAR's
  PAX keywords) with 96 bytes more for each such entry, and 72 bytes for each entry
  whose key is not text (a ZIP extra field's tag in `zip.extra_fields`). The archive
  sets how many entries there are, and each keeps objects that outweigh a short key
  and value many times. Top-level `extra` keys are format-defined literals and are not
  counted
- Exclude: `_raw` (apart from a TAR sparse map, below), `hashes`, diagnostics, Python
  object overhead

A field filled in after its member was registered SHALL be weighed when it is filled
in, under the same enforcement as registration. The case that exists is a symlink
target stored as member data (ZIP, 7z, RAR3/4), which is read only once every member is
registered: a target resolved while materializing `members()` / `members_report()` SHALL
count toward `max_metadata_bytes` before that list is published.

A field that is expanded before any member is registered MAY be weighed by the size
its header declares, before it is expanded, when expanding it is itself the cost to
bound. The case that exists is RAR 1.5-4 compressed comments, each decoded by a
separate `unrar` process: `format-rar` sums their declared unpacked sizes (or their
packed bytes, which the listing holds until the decode, where those are larger) at
`open_archive` and refuses the archive before decoding any. That check is separate
from the running total above; the decoded comments are weighed again at registration.

A format whose parser builds the whole member table before any member is registered
(7z and RAR) SHALL also weigh the text that table holds against `max_metadata_bytes`
at parse, so that `open_archive` raises before the table is kept, as it does for
`max_members`: each stored name (as `name` and as `raw_name`), a RAR5 link target held
in the header, the owner's user and group names (the RAR5 owner record, the RAR 1.5-4
`UOW` header), and the member and archive comments. The parse weight SHALL use the
rules above on the stored values: the stored name stands for the normalized `name`,
and a raw name not yet encoded counts one byte per character for UTF-8, two for
UTF-16, never more than its encoded size. An archive whose names normalization leaves
unchanged therefore opens under any cap its listing fits; the RAR compressed comments
count by declared or packed size, whichever is larger, as above. Registration still
weighs every member as usual.

A TAR sparse member's map is retained on `_raw` (the member's data is read through it),
and the archive sizes it: a few kilobytes of compressed PAX sparse 1.0 map hold millions
of entries. It SHALL be weighed at registration, 24 bytes per entry. The parser builds
the whole map before the member can be registered, so the map SHALL also be weighed
while it is parsed, from its entry count (a PAX sparse 1.0 map's count line, a 0.1
map's commas, a 0.0 map's offset records) before its entries are parsed, or as each
old GNU extension block adds entries: a map weighing more than its member has left
SHALL raise `ResourceLimitError` naming `max_metadata_bytes` in any walk.

A TAR extended header (PAX `x` / `g`, GNU long name or link name) is read whole by the
parser before any member is registered, so its declared size SHALL be weighed first: one
that declares more than is left of `max_metadata_bytes`, in any walk (`stream_members()`
and `streaming=True` included), SHALL raise `ResourceLimitError` naming
`max_metadata_bytes` without reading its data. The headers ahead of one member form a
chain the parser holds whole until the member is built, so each header of the chain, and
the member's sparse map, SHALL be weighed against what the headers before it in the
chain left, not against the member's whole share. Each distinct keyword of a PAX
header SHALL also be weighed 256 bytes as the header is parsed, before anything is kept
for it; a keyword repeated in one header SHALL NOT be weighed again (a PAX sparse 0.0
map repeats two keywords once per fragment). A member with PAX records of its own gets
a copy of the global records in force, so that copy SHALL be weighed 96 bytes per
global record before it is made. Either weight crossing what the chain left SHALL
raise `ResourceLimitError` naming `max_metadata_bytes` in any walk.

#### Scenario: metadata accounting matrix

| Case | Expected |
| --- | --- |
| Member with long `name` + `raw_name` | Both weights count |
| Huge `ArchiveInfo.comment` alone | Counts toward the budget once |
| `extra` holds opaque non-str/bytes object | Not counted, and neither is its top-level key |
| `extra` holds a dict with a long key (PAX keyword) | The key counts, like its value |
| `extra["tar.pax_headers"]` holds many short keywords with empty values | Each entry counts 96 bytes plus its key and value, so the budget bounds them |
| `extra["zip.extra_fields"]` holds many empty fields | Each entry counts 72 bytes, so the budget bounds them |
| ASCII-only name | Weight equals `len(name)` (exact UTF-8) |
| Non-ASCII / surrogateescape name | Weight ≥ UTF-8-with-surrogateescape byte length (upper-bound OK) |
| Symlink target read from member data after registration | Weighed when read; over the cap → `ResourceLimitError` naming `max_metadata_bytes` |
| RAR compressed comments whose declared (or larger packed) sizes sum past the cap | Refused at `open_archive` before any is decoded (`format-rar`) |
| TAR chain of extended headers ahead of one member, each under the cap, together over it | `ResourceLimitError` naming `max_metadata_bytes` in any walk, before the member is built |
| TAR sparse map whose entries weigh more than the member has left | `ResourceLimitError` naming `max_metadata_bytes` in any walk, before its entries are parsed |
| TAR PAX header of many distinct short keywords, its bytes under what is left | `ResourceLimitError` naming `max_metadata_bytes` in any walk, before the member is built |
| TAR PAX global header of many records, then members that each have a PAX record of their own | `ResourceLimitError` naming `max_metadata_bytes` in any walk, before the copy that crosses the cap is made |

### Requirement: Name lookup and member identity

No `__getitem__` (duplicates break mapping; dunders are probed implicitly).
`open()`/`read()` accept a name and raise `KeyError` when absent.

```python
def get(self, name: str, default=None) -> ArchiveMember | None: ...
def __contains__(self, member: ArchiveMember) -> bool: ...  # identity, O(1), any mode
```

`get()` looks up by normalized name; duplicates → the **current** copy (`is_current`,
the sequential extraction winner): the last listed, except where a format's index
decides otherwise (ZIP: the Guarantees section of `dev-docs/formats/zip.md`). On
`streaming=True` SHALL raise `ArchiveyUsageError` regardless of loaded index. A `name`
that is not a `str` (a `bytes` name, an `ArchiveMember`) SHALL raise
`ArchiveyUsageError`: answering `default` for it would report a member that exists as
absent. `open()` refuses a `bytes` name the same way; it accepts an `ArchiveMember`,
which `get()` does not, because `get()` looks up by name. For a no-scan peek use
`members_report_if_available()`.

`member in reader` is identity membership (yielded by this reader), O(1), any mode.
Non-`ArchiveMember` (notably a name string) SHALL raise `TypeError` pointing to
`get()`. `__contains__` MUST exist — without it, `in` falls back to `__iter__` and
would consume a streaming pass.

#### Scenario: lookup / membership matrix

| Case | Expected |
| --- | --- |
| `get` existing name | That `ArchiveMember` |
| `get` missing | `default` / `None`; `open`/`read` of missing name → `KeyError` |
| `get` on `streaming=True` | `ArchiveyUsageError` |
| `get(b"file.txt")`, `get(0)`, `get(member)` | `ArchiveyUsageError`; never `default`, never `unhashable type` |
| `member in ar` (yielded by `ar`) | `True`; foreign member → `False`; no scan |
| `"file.txt" in ar` | `TypeError` → use `get()`; never iterate |

### Requirement: Reading member data

`ArchiveStream` SHALL implement `BinaryIO`, remain caller-closed, and expose an
immutable operation-filtered diagnostic snapshot:

```python
class ArchiveStream(BinaryIO):
    @property
    def diagnostics(self) -> DiagnosticSummary: ...
    @property
    def name(self) -> str: ...  # member streams only; else AttributeError

def read(self, member: str | ArchiveMember) -> bytes: ...
def open(self, member: str | ArchiveMember) -> ArchiveStream: ...
```

A stream from `open()` or `stream_members()` SHALL have `name` equal to the member's
`name`, as `zipfile`'s `ZipExtFile` does, so `open_archive(reader.open(member))` matches
the member's extension during detection (`format-detection`: a probe-only format runs its
probe only for a matching name). It is a member name, not a filesystem path. A stream with
no member (`open_stream`) SHALL raise `AttributeError` for `name`, as `io.BytesIO` does.

Unknown name → `KeyError`; foreign `ArchiveMember` → `ValueError`. `read()`
materializes the full payload without extraction bomb checks (small trusted
members). `open()` streams in bounded chunks. Full reads verify supported digests;
streaming verification raises `CorruptionError` only on the terminal read after
valid chunks; `read()` raises without returning bytes.

After symlink/hardlink following, if the **resolved** member is
`DIRECTORY`, `ANTI`, or `OTHER`, `open()` / `read()` SHALL raise
`ArchiveyUsageError` with `refused_member_type` set to that member's type, so a caller
can tell this refusal from other usage errors without reading the message. Every other
usage error SHALL leave `refused_member_type` `None`. They MUST NOT return empty
bytes, and MUST NOT leak raw `IsADirectoryError` or format `CorruptionError` for
directory paths. A link whose
target is missing SHALL still raise `LinkTargetNotFoundError` (`ArchiveyError`).

A `replace()` copy SHALL open as the listed member it was made from: the type refusals
and link following judge the copy, and then the read uses the listed member's data; the
stream's `name` and the errors the read raises name the listed member, and a late field
the read fills (`size`) goes on the listed member, never on the copy
(`dev-docs/topics/member-model.md`).

**Diagnostics (observable):** A reader-owned stream's `diagnostics` shows only
that open operation's events; the same events also appear on the reader's
cumulative snapshot without being retained twice. A standalone `ArchiveStream`
(not owned by a reader) has its own lifetime summary. Retention/budget rules:
`diagnostics`.

#### Scenario: read / open matrix

| Case | Expected |
| --- | --- |
| `open("data.bin")` succeeds | `ArchiveStream` as `BinaryIO`; `stream.diagnostics` = that operation only |
| `open("dir/inner.zz").name` | `"dir/inner.zz"`; `open_archive` on it detects `ZLIB` by name and probe |
| `open_stream(src).name` | `AttributeError` |
| Reader-owned stream emits rewind diagnostic | Visible on stream and reader snapshots; retained once |
| `read("readme.txt")` | Full uncompressed `bytes` |
| `open(member)` from a different reader | `ValueError` |
| `open`/`read` directory (ZIP/TAR/ISO/directory/7z) | `ArchiveyUsageError`, `refused_member_type == DIRECTORY` |
| `open`/`read` `MemberType.ANTI` or `OTHER` | `ArchiveyUsageError`, `refused_member_type` is that type |
| `open`/`read` a symlink that resolves to a directory | `ArchiveyUsageError`, `refused_member_type == DIRECTORY` |
| Symlink resolves to a file | Follow succeeds; returns file stream/bytes |
| Symlink target missing in archive | `LinkTargetNotFoundError` |
| `read(member.replace(name="other.txt"))` | The listed member's bytes; a read error names the listed member, not `other.txt` |

### Requirement: stream_members yields a stream for exactly the members open() reads

`stream_members` SHALL pair every non-file member (`DIRECTORY`, `SYMLINK`, `HARDLINK`,
`OTHER`, `ANTI`) with `stream is None` (no empty `ArchiveStream`), with one exception: a
`DIRECTORY` whose header declares data (a non-zero `size`, reported with
`MEMBER_DATA_IGNORED`) SHALL be paired with a stream when its size is known as
the pass reaches it, which holds in every format and both access modes but one: a ZIP
directory whose local header defers its sizes to a data descriptor (bit 3, which every
writer to a pipe sets), read as a pipe (`pipe=True`), is paired with `None`,
since its data has gone past before the descriptor says it is data (the ZIP handbook
page, Pipe rule 10). That stream SHALL deliver the bytes `open()` delivers for the
directory, under the same checks (the stored digest, `DIGEST_UNVERIFIABLE` where there
is none), and SHALL raise on its first read what `open()` raises for it (RAR:
`UnsupportedFeatureError` for compressed or encrypted directory data). For every
directory but that ZIP one, the pass and `open()` SHALL agree: a stream where `open()`
reads, `None` where it refuses.

#### Scenario: non-file stream matrix

| Case | Expected |
| --- | --- |
| Directory member declaring no data | Stream `None` |
| ZIP directory written with a data descriptor (bit 3) declaring 12 bytes, under `pipe=True`, whether or not the source can seek | Stream `None`; `MEMBER_DATA_IGNORED` when the central directory arrives, its message saying the pass yields no stream for it; from a seekable source without `pipe=True`, the row below |
| Directory member declaring 12 bytes (ZIP, RAR, an old-style TAR `d/`), opened in random access or a one-pass read, `pipe=True` included (a ZIP's under `pipe=True` only when bit 3 is clear: the row above covers bit 3) | A stream; `read()` returns the 12 bytes `open()` returns, and raises the `CorruptionError` `open()` raises when they fail the CRC-32 |
| TAR `DIRTYPE` header with a size the walk cannot tell from the trailer | Stream `None` (no `size`; `open()` refuses it) |
| `MemberType.ANTI` | Stream `None` |

### Requirement: Bounded-memory sequential streaming via stream_members

```python
def stream_members(
    self,
    members: MemberSelector | None = None,
    *,
    file_copy_streams: bool = True,
) -> MemberPass[tuple[ArchiveMember, ArchiveStream | None]]: ...
```

Yields `(member, stream)` in archive order with bounded memory. Solid blocks
decompress progressively (never buffered whole); peak = decoder working set + one
in-flight chunk. Non-file members yield `None`, except a directory that declares data
(see "stream_members yields a stream for exactly the members open() reads").

`file_copy_streams=False` SHALL also yield `None` for a `FILE` member that the archive
stores as a copy of an earlier member (`extra["is_file_copy"]`; only RAR5 has them), and
the pass SHALL keep nothing for such copies. The copy's bytes and digests are
those of its source, `link_target_member`. The default yields the copy's bytes. A value
that is not a `bool` SHALL raise `ArchiveyUsageError` at the call.

`members` is a selector (names/identities or predicate), not a transform. Streams
are lazy: unselected/unread members are not opened/decompressed and do not request
passwords. Yields the original mutable `ArchiveMember` so late-bound fields stay
visible. A yielded stream whose deferred open fails on its first read (a wrong password,
an unsupported method) SHALL raise that error again on every later read, as a content
verdict is raised again (same type and arguments, first raise as its cause), and SHALL
NOT try the open again.

Symlink targets stored as member data (ZIP, 7z, RAR3/4) are the one exception, and only
while `read_link_targets` is `True` (see "Link targets stored as member data are read
only when configured"). A pass that finalizes then reads every such target, selected or
not, so the complete report matches random access. That read MAY decompress data the
caller did not select and MAY consult the password provider. On 7z it decodes the link's
folder up to the link, within the budget of the "Link target rules" on 7z's handbook
page (`dev-docs/formats/7z.md`). With `read_link_targets=False` the promise holds
without exception.

Yielded streams are iterator-owned and valid only until advance: the iterator SHALL
close/invalidate the previous stream before the next yield. MUST NOT retain a
growing decompressed-block cache until reader close. On solid archives, random
`open()` may re-decode from block start; the cost is silent, and callers are
directed to `stream_members()` by `reader.cost.access_cost` and by the `open()` /
`read()` docstrings rather than by a runtime warning.

A member's data error (a digest mismatch, a corrupt or cut-short compressed stream) SHALL
be raised from that member's stream read and SHALL NOT end the pass, whether or not the
caller read that stream: the pass SHALL yield the members after it whenever the walk of
the archive's structure can reach them, and SHALL end without raising. Members after the
damage in the same solid block fail too, each from its own read, as `7z t` and `unrar t`
fail them; a later solid block reads cleanly. Random `open()` / `read()` give each member
the same outcome; on a solid block `open()` decodes from the block start, or from where
a 7z reader's last read of the block stopped, up to the member, so the error MAY be
raised from `open()` instead of the first read. A format that stores
no member checksum (ISO, TAR) returns damaged bytes with no error. Of the damage cases,
only damage to the archive's structure that stops the walk makes the pass itself raise
(DR-2): a TAR cut inside a member, a compressed TAR whose stream fails, a ZIP read from a
pipe whose local-header walk loses its place. The members after that point are not
yielded; resyncing past such damage is out of scope. (The pass also raises for reasons
other than damage, such as `ListingLimits` or a diagnostic set to raise.)

A `stream_members()` invocation is an exclusive one-pass/data-path operation in
both modes, with or without `concurrent_operations=True`. It SHALL NOT overlap random
`open()`, `read()`, `get()`, `members()`, iteration, another pass or extraction: the
later op SHALL raise `ArchiveyUsageError` and leave the active pass/stream valid, and
the pass SHALL raise when it starts if a stream from `open()` is still open
(`dev-docs/topics/concurrency.md`, "Passes"). An `extract_all()` owner MAY
invoke it as a child pass and MAY read/close the yielded child stream.

Reader close is never refused (`dev-docs/topics/concurrency.md`,
"Closing"). While the pass is suspended at a yield (the caller holds the iterator and is
not inside a `next()` call), `close()` and `with`-exit close the reader, as
`zipfile.ZipFile.close()` does with member handles open, in this order: the backend's
pass is wound down (its last yielded stream closed, then its pass-scoped resources
such as a solid block or an `unrar` pipe released), then any other member stream still
open is closed, and only then is the archive torn down. Resuming that iterator SHALL
raise `ArchiveyUsageError` (maintainer's ruling, 2026-10-10). A pass that is executing
(inside `next()`, e.g. a selector, or on another thread) stops at its next checkpoint
and raises `ArchiveyUsageError`; its wind-down and the teardown run after it.

The returned `MemberPass` SHALL be an iterator of `(member, stream)` pairs that also has
`close()` and works as a context manager whose exit calls `close()`. Closing a pass
SHALL end it at once, as closing a generator does: the last yielded stream is closed and
the pass releases the reader. Closing does not give a streaming reader a second pass:
`__iter__`, `stream_members()` and `extract_all()` still raise, and `members_report()`
finishes the interrupted walk. Closing an ended or closed pass SHALL do nothing, and
advancing a closed pass SHALL end the iteration. Closing a pass that is executing
(another thread inside `next()`, or a selector closing its own pass) SHALL raise
`ArchiveyUsageError` and leave the pass running; a
`ValueError` the pass itself raises on close SHALL reach the caller unchanged. A plain
`for` loop over a pass SHALL behave as before.

#### Scenario: stream_members matrix

| Case | Expected |
| --- | --- |
| Yielded file stream emits diagnostic before advance | Stream + reader snapshots share one retained occurrence |
| Selector excludes member / stream unread | No open/decompress; no data-path diagnostic. With `read_link_targets=True`, a data-stored symlink target is still read at finalization (see the exception above) |
| Solid archive | Progressive decode; peak = decompressor state + one chunk |
| `stream_members(lambda m: m.name.endswith(".txt"))` | Only `.txt`; unselected never opened, except data-stored symlink targets when `read_link_targets=True`; original mutable members |
| Fully read stream, then inspect member | Late-bound fields (e.g. size/CRC) visible on same object |
| Advance after one yield | Prior stream closed/invalidated first |
| Random `open()` during active pass | `ArchiveyUsageError`, in both modes; pass remains usable |
| Close/abandon partial generator | Current stream closed; pass ownership released once |
| `reader.close()` / `with`-exit while the pass is suspended at a yield | Reader closed; yielded stream closed; next `next()` → `ArchiveyUsageError`; a body exception propagates unchanged |
| `reader.close()` while the pass is executing (another thread inside `next()`) | `close()` returns; the pass raises `ArchiveyUsageError` at its next checkpoint; teardown after it |
| Random `open()` into solid block | Decode from the block start, from a restart point inside a 7z block, or on from a 7z reader's kept decoder, + skip; an open that decodes data again → `SOLID_OPEN_REDECOMPRESSES` (`diagnostics`) |
| Unencrypted solid 7z, selector excludes a symlink, pass to the end (default config), either access mode | The link's target is resolved; its folder is decoded up to the link once |
| Pass to the end without `members()`, either access mode, over a ZIP, 7z, RAR4 or RAR5 holding symlinks (default config) | Each yielded symlink ends with the same `link_target` a `members()` call would set, unset where that read cannot produce one |
| Encrypted solid 7z `[a.txt, link, b.txt]`, `read_link_targets=False`, `stream_members(lambda m: False)` to the end | Nothing decoded; provider never consulted; `link_target` unset; no `SYMLINK_TARGET_UNAVAILABLE` |
| `stream_members(file_copy_streams=False)`, RAR5 file copy | The copy is yielded with stream `None`; its source with its bytes |
| `stream_members(file_copy_streams=0)` | `ArchiveyUsageError` at the call |
| One member's data damaged, non-solid ZIP (from a file or a pipe), 7z or RAR, either mode, its stream read or not | That member's read raises `CorruptionError`; every later member is yielded and reads correctly; the pass ends without raising |
| Same, solid 7z with one folder or solid RAR | The damaged member and the later ones in its block raise from their reads; the pass ends without raising |
| Same, solid 7z with two folders, damage in the first | Only the damaged member raises; the second folder reads correctly |
| Same, ISO or plain TAR | No error; the damaged bytes are returned; later members read correctly |
| Archive structure damaged (TAR cut inside a member, compressed TAR stream fails, pipe ZIP local header lost) | Members before the damage yielded; then the pass raises and ends |

### Requirement: Transparent link following

`open()` / `read()` SHALL follow symlinks and hardlinks through shared reader
logic; `open()` SHALL keep returning `ArchiveStream` after following.

**Hardlinks (positional):** most recent matching target **strictly before** the
link (TAR/RAR5 model). A link whose only such member comes later has no target.
Modes SHALL agree on hardlink resolution for the same archive.

**Symlinks:** RA → the current matching target (the last overall, except where
`get()` says otherwise); streaming → latest seen so far
(forward stays `link_target_member is None`). Forward-visibility difference is
inherent to a single pass.

**Target-name resolution:** hardlink targets are archive-root relative and in
the member-name namespace: `.` and empty segments are dropped and `..` is
**retained**, exactly as `normalize_member_name` treats a name, so `a/../b` names
the member stored as `a/../b` and never the member `b`. Every format, built-in or
plugin, SHALL list a hardlink's `link_target` in that normalized form, so it equals
the `name` of the member it links to (`./b` lists as `b`, in TAR as in CPIO). A
hardlink target that ends in `/` SHALL keep the `/`: it names a directory and SHALL
NOT resolve to a non-directory member of the same name. A target that names only the
archive root (`./`, `/`, `//`) lists as `.`, as a root-only member name does, and
names no member. A symlink's `link_target` SHALL stay as stored; to look it up, the
target is a filesystem path that joins to the link's directory first, and `..` is
collapsed.
A hardlink target's leading `/` is kept, as in a member name, so `/a` names the member
stored as `/a` (`tar -P` writes both), and so is a `..` that climbs out of the root:
`../a` names the member stored as `../a` (extraction refuses that member, and every
link to it; `safe-extraction`). Absolute and `..`-escaping symlink targets stay
unresolved (`None`; open → `LinkTargetNotFoundError`); the escape test runs on the
collapsed form. A RAR file copy's source lookup keeps that escape test for its
hardlink-style target (RAR's handbook page, "File copy rules"). A target without a final
`/` is looked up under its bare and its `/`-suffixed spelling, since a directory's name
ends in `/`.

Follow chains recursively; detect cycles by **member id** (not name); no arbitrary
depth limit. Missing target and cycle → `LinkTargetNotFoundError` (a `ReadError`).
Its `reason` (`LinkTargetNotFoundReason`) SHALL say why: `NOT_RECORDED` when the
archive records no target for the link (`ArchiveMember.link_target_unrecorded`),
`UNREADABLE` when it records one this read could not produce, and `UNRESOLVED` when the
target is known but following it reaches no member that holds data (no such member,
one the link may not use, or a cycle). Extraction raises the same type and reasons for
a link it fails.
Terminal fully-dereferenced target (when known) is `member.link_target_member`
(see `dev-docs/topics/member-model.md`). Diagnostics for a linked open cover follow +
read of that one `open()` operation.

#### Scenario: link resolution matrix

| Case | Expected |
| --- | --- |
| Valid chain to file data | One `ArchiveStream`; diagnostics cover follow + read of that open |
| Hardlink → earlier file | Stream yields that file's data |
| Missing target | `LinkTargetNotFoundError`, `reason == UNRESOLVED` |
| Chain revisits member id | `LinkTargetNotFoundError` (a `ReadError`), `reason == UNRESOLVED`; no infinite recursion |
| Link the archive records no target for | `LinkTargetNotFoundError`, `reason == NOT_RECORDED`; `member.link_target_unrecorded` |
| Link whose stored target the reader reported out of reach (encrypted, compressed, over the length limit) | `LinkTargetNotFoundError`, `reason == UNREADABLE`; a damaged or undecodable target raises its own error instead |
| Symlink → file in archive | Stream yields target file data |
| Symlink `dir/link` → `file` / `./file` | Lookup `dir/file`, not root-relative `file` |
| Hardlink → `a/../b`, archive holds both `a/../b` and `b` | Resolves to the `a/../b` member; never `b` |
| Symlink `dir/link` → `../file` | Lookup `file` |
| Absolute / `..`-escaping symlink | `link_target_member is None`; open → `LinkTargetNotFoundError` |
| Hardlink `/b` → `/a`, archive holds `/a` | Resolves to the `/a` member |
| Hardlink → `../a` or `/../a`, archive holds a member of that name | Resolves to that member |
| Duplicate names, hardlink | Most recent occurrence strictly before the link |
| Duplicate names, symlink (RA) | The current occurrence (the last overall, except as for `get()`) |
| Hardlink source only later | No target in either mode, in every format (`LinkTargetNotFoundError`): a hardlink refers to an earlier member, as `tar(1)` and `unrar` treat it |
| Two distinct same-named members on one chain | Not a cycle (id-based tracking) |

### Requirement: Context-manager and close lifecycle

The reader SHALL implement `__enter__` / `__exit__` / `close()`. `close()` SHALL
be idempotent.

**Caller observables:**

- Exiting `with open_archive(...)` closes the reader.
- After reader close, every new reader operation or property (including
  `__enter__`, iteration/listing/lookup, metadata/cost, `open`/`read`,
  `stream_members`, extraction) SHALL raise `ArchiveyUsageError`. Repeated
  `close()` / `__exit__` are no-ops.
- `close()` SHALL mark the reader closed and return, in both modes, without
  waiting for or raising because of a call running on another thread
  (`dev-docs/topics/concurrency.md`, "Closing"). A call already
  running stops at its next checkpoint with `ArchiveyUsageError`.
- `close()` SHALL close every member stream still open on that reader, in the
  order they were opened: each reports `closed` at once, and the inner close runs
  when no call is running. A member stream SHALL NOT outlive its reader: a call on
  one afterwards raises as it would for any closed stream, also a read that was
  already running. This matches `tarfile.TarFile.close()`; `zipfile.ZipFile.close()`
  leaves a member handle readable.
- Each stream close releases that stream's lease, so backend teardown still runs
  once, after the last stream closes — the source is never torn down underneath
  a stream still reading through it.
- A member-stream close failure SHALL NOT prevent the remaining streams from
  being closed; a single failure propagates, several surface as a
  `BaseExceptionGroup`.
- Archivey SHALL never close a caller-supplied `BinaryIO`. If the caller closes
  it early, a later operation raises `ArchiveyUsageError` for the closed source;
  concurrent external close with I/O is unsupported.
- `__exit__` always calls `close()`. Close failure propagates on normal exit;
  during body-exception unwind the body exception remains via normal chaining.
- A `stream_members()` or streaming-iteration pass suspended at a yield does not
  block `close()`: the reader closes and resuming that iterator raises
  `ArchiveyUsageError` (maintainer's ruling, 2026-10-10; see the
  `stream_members()` requirement). So a `with` block whose body kept such an
  iterator alive exits cleanly, and a body exception is never replaced by a
  close-time usage error.

**From a callback.** `close()` from a callback of the reader's own call
(`on_progress`, `on_diagnostic`, a password provider, `on_source_read`, `filter=`) is
allowed and is the way to cancel that call: the call stops at the checkpoint after the
callback returns and raises `ArchiveyUsageError`. A member stream's own `close()` from
such a callback raises `ArchiveyUsageError`.

A `StopIteration` that `on_source_read`, `on_diagnostic` or a password provider raises
SHALL reach the caller as a `RuntimeError` whose cause it is: raised out of a member
iterator, it would end the caller's loop as if there were no more members (DR-1: such an
end is silent loss; the shape follows PEP 479). `on_progress` and `filter=` are left
out: only extraction calls them, and it is no iterator.

Lease/token/teardown once-guards and dual-failure `ExceptionGroup` rules:
`dev-docs/topics/concurrency.md`.

#### Scenario: lifecycle matrix

| Case | Expected |
| --- | --- |
| Open stream, then close reader (no concurrent I/O) | New reader ops → `ArchiveyUsageError`; the stream is closed by that `close()`; backend released after it |
| Idle open stream + `reader.close()` | Close succeeds and closes the stream; a later read raises; `stream.close()` is a no-op |
| Several open streams + `reader.close()` | All are closed; teardown runs once, after the last |
| `close()` while a pass or worker executes | Returns; the call raises `ArchiveyUsageError` at its next checkpoint; teardown after it |
| `close()` while a pass is suspended at a yield | Reader closed; yielded stream closed; resuming the pass → `ArchiveyUsageError` |
| Stream dropped without close | Its finalizer closes it, which releases its lease; nothing the reader or the stream holds may keep it alive |
| Caller-supplied `BinaryIO`, all closed | Library does not call `close()` on that source |
| `open_archive()` context exits | Reader closed; any member stream still open is closed with it, then the backend is released |
| Op after reader close | `ArchiveyUsageError` |

### Requirement: Password candidates and provider

`password` SHALL accept a single `str | bytes`, an **ordered sequence**, and/or a
**provider** `PasswordProvider = Callable[[PasswordRequest], str | bytes | None]`:

```python
@dataclass(frozen=True)
class PasswordRequest:
    member: ArchiveMember | None  # None for archive-level (header) decryption
    attempt: int                  # 1 on first ask for this unit; increments on each later ask
```

Per encrypted unit (member / 7z folder / archive header), try in order: per-archive
**known-good** list (successes this open, most recent first), then remaining sequence
candidates, then provider repeatedly until `None`. Successful passwords SHALL join
known-good for the rest of the operation so a provider is consulted once per *new*
password rather than once per member. A provider answer that already failed for the
unit SHALL NOT be decrypted again; the provider SHALL be asked again, with the next
`attempt`. An answer the provider already gave for the unit SHALL NOT be decrypted
again either, and the provider SHALL be asked again; after three such answers in a row
the provider SHALL be treated as having no more answers, the same as `None`. A new
answer resets that count. Exhaustion (or provider `None`) →
`EncryptionError`. No per-call password on `open()`/`read()`.

An exception the provider raises SHALL end the public call that needed the password
and reach the caller unchanged, whatever its type, `EncryptionError` included. It
SHALL NOT count as archive damage, as one member's failure or as an unreadable link
target, also when extraction continues past a failed member. A random-access reader
stays usable, and a later call that needs the password asks the provider again.

**Concurrent use (observable):** After materialization, workers MAY open
differently encrypted members concurrently; known-good promotions are shared;
provider callbacks are serialized, and a worker that needs the provider while
another worker's call runs waits for it. Reentry from inside a provider into a
password-requiring operation on the same reader raises `ArchiveyUsageError` where
it can be recognized; which reentry that is, and what a provider that blocks on a
helper thread gets, is in `dev-docs/topics/concurrency.md`.

#### Scenario: password matrix

| Case | Expected |
| --- | --- |
| `password=[pw_a, pw_b]`, members use different passwords, one streaming pass | Each unit matches; pass completes without RA |
| Provider + unknown password needed | Called with that member's `PasswordRequest`; success → known-good; later same-pw members skip provider |
| Provider password fails, consulted again | New request has incremented `attempt` |
| Provider answers with a password that already failed for this unit (known-good from an earlier unit, or a listed candidate) | Not decrypted again; provider asked again with incremented `attempt` |
| Provider gives a wrong answer, then the same answer again, then the right one | Second answer not decrypted; provider asked a third time; unit opens |
| Provider re-types each wrong answer once (`a, a, b, b, c, c, right`) | Repeats never reach three in a row; each wrong answer decrypted once; unit opens |
| Provider returns the same wrong answer on every call | Four calls, one decrypt; then treated as `None`: `EncryptionError` for that unit |
| Provider returns `None` | `EncryptionError` for that unit |
| Provider raises (`EOFError` from a cancelled prompt, its own `CorruptionError`), in any of listing, `open`/`read`, a streaming pass, `verify_all`, `extract_all` that continues past failures | The call raises that exception itself; no member is reported damaged, failed or unreadable |
| Header-encrypted archive, provider only | Request with `member is None` |
| Concurrent opens of different encrypted units (post-materialization) | Each decrypts correctly; promotions shared without races |
| Two workers need the provider at once | Second waits for the first call; neither raises |
| Provider starts another password op on same reader, same thread | Nested op → `ArchiveyUsageError` |

### Requirement: Confirm candidates when a weak check permits retries

When a format's password check can admit wrong values, a candidate SHALL NOT be
accepted or added to known-good on that weak check alone if another distinct
candidate may be tried.

**Confirmation is a rejection filter, not a proof.** Its job is to stop a wrong
candidate from shadowing a correct one; the authoritative digest still runs on the
caller's own stream. Confirmation SHALL therefore be bounded, and SHALL obey "Bounded
implicit temporary storage" — no plaintext buffering proportional to unit size, and no
decode work proportional to unit size where a cheaper signal decides the same question.

A confirmation step SHALL yield one of three verdicts:

| Verdict | Meaning |
| --- | --- |
| `REJECTED` | this candidate is wrong; try the next |
| `CONFIRMED` | a signal of at least 2⁻³² strength matched; accept |
| `INCONCLUSIVE` | the candidate survived its budget without reaching a deciding signal |

The budget has **two** halves, and a spec that names only the first does not bound the
work. The plaintext half is `PASSWORD_CONFIRM_PREFIX_BYTES` (64 KiB of decoded output):
not one byte, and not `DetectionBudget.max_prefix_bytes`, since confirm measures
decompressed output where detection measures source peeks. The compressed half is a cap
on how much input may be consumed to produce that output, and it SHALL be stated too.

A block-transform codec emits nothing until it has consumed a whole block, so an
output-only bound does not constrain it: decoding 64 KiB of output from a bzip2 stream
consumes 905 KB of input (13.8× the bound), against 1.1× for LZMA2. The inner-TAR
content probe already carries a cap sized for exactly this
(`_INNER_TAR_MAX_PROBE_BYTES`, 1 MiB, chosen for bzip2's worst-case block), and confirm
SHALL use a bound of that shape rather than re-derive one.

Backends SHALL apply the strongest signal reachable, in this order:

1. **Cheap key check** — an O(1) test that confirms the *key* without decoding payload
   data. Confirms only at ≥ 2⁻³²; SHALL NOT reject on its own where a format permits
   writers to vary the bytes it inspects. Where the bytes are padding, which the format
   gives no value, and another candidate may be tried, it SHALL run after rungs 2 and 3,
   and only for a candidate they left `INCONCLUSIVE`: a crafted archive can make a wrong
   candidate pass it.
2. **Integrity anchor** — a stored checksum over a decodable prefix of the unit. The
   **earliest sufficient** anchor SHALL be used, and a plan SHALL stop once
   checksum-verified bytes reach 4; a shorter verified prefix carries less than 32 bits
   and SHALL NOT terminate the plan on its own. If that anchor sits **inside** the
   budget, decode to it and stop. If it sits **past** the budget: a chain with a
   rejecting codec SHALL NOT walk it (rung 3 settles a wrong key without reading the
   unit); a chain with no rejecting codec SHALL walk it anyway (nothing else can tell a
   wrong key from a right one).
3. **Codec rejection** — a chain *rejects* iff it contains a decompressor measured to
   fail on random input. Surviving a bounded prefix yields `INCONCLUSIVE`, not
   `CONFIRMED`. Filters (Delta, BCJ) never reject. A codec not yet measured is treated
   as non-rejecting until a test says otherwise.

**When no digest exists anywhere in the unit**, the backend SHALL NOT invent an
unbounded decode to discover that. A rejecting chain uses the prefix (`INCONCLUSIVE` on
survive); a non-rejecting chain stops at the budget and the caller's read-time digest is
authoritative. Candidate ambiguity does not change this: an unbounded multi-candidate
pass exists to find whose output matches a stored checksum, and there is none to match.

**When a digest exists but sits past the budget**, rung 2 governs, and the unbounded
pass a non-rejecting chain runs there is per candidate when the set is ambiguous.

**Resolving several candidates.** A `CONFIRMED` candidate SHALL be accepted at once, and
no later candidate SHALL be probed for that unit. A `REJECTED` candidate SHALL be
skipped. An `INCONCLUSIVE` candidate SHALL NOT be accepted while static candidates
remain to probe: every remaining static candidate SHALL be probed with the same bounded
plan. Then:

- one survivor SHALL be accepted, `INCONCLUSIVE`, when no provider can be asked for the
  unit, or when the unit has no full check (it is read once, or a plugin gave no
  `full_check`): the provider is then not asked first. When a provider can be asked and
  there is a full check, the survivor SHALL run it as several do, and a `REJECTED`
  result SHALL lead to the provider: the survivor may be a known-good
  password from another unit, and the provider may hold this unit's own. With no
  provider, a lone survivor means every other static candidate was rejected, so the
  read's own check reports a wrong one and the unit is decoded once;
- several survivors SHALL each, in candidate order, run the **full check**: the plan
  that walks to the unit's end anchor whatever the codec. The first survivor it confirms
  SHALL be accepted. When the unit has no anchor to walk to, the first survivor SHALL be
  accepted, `INCONCLUSIVE`. When the full check rejects every survivor, the provider, if
  any, SHALL be consulted as if no static candidate had survived;
- provider answers SHALL NOT be gathered this way: the provider stays lazy, and is
  asked one answer at a time. An `INCONCLUSIVE` answer SHALL run the full check first
  when the unit has one, and a `REJECTED` result SHALL lead to the next provider call;
  the first answer that neither the bounded plan nor the full check rejects SHALL be
  accepted. The rule is the same for the built-in readers and for a format plugin's
  `NeedsPassword` request (`format-plugins`).

**A unit read once** (a ZIP member from a pipe) has no second walk for the full check.
There the backend SHALL run each candidate's bounded plan on a kept prefix of the unit's
input, at most `PASSWORD_CONFIRM_MAX_INPUT_BYTES` and its encryption header, replayed to
the accepted candidate. A plan that would walk past the kept prefix ends there
`INCONCLUSIVE`. Several survivors SHALL NOT run the full check: the first SHALL be
accepted, `INCONCLUSIVE`, and its read-time digest decides, as for one candidate. This
is a choice that MAY change: spooling the whole unit would allow the full check.

The full check is proportional to the unit's size, and it SHALL run only for candidates
that survived the bounded plan when more than one did, for a lone survivor while a
provider can still be asked for the unit, and for an `INCONCLUSIVE` provider answer.

A `CONFIRMED` candidate SHALL be added to known-good. An `INCONCLUSIVE` candidate
SHALL be added to known-good only when the candidate set is unambiguous. The
candidate loop remains `_PasswordCandidates.attempt`; confirmation supplies the
bounded probe and the full check. A format plugin's `NeedsPassword` request SHALL run
through the same loop, which also tries the request's saved winner first, leaves the
provider out of a replacement open, and lets go of the plugin's guards around each
provider call. A second driver SHALL NOT be introduced.

Accepting an `INCONCLUSIVE` candidate SHALL emit `ENCRYPTED_MEMBER_UNVERIFIED` if the
caller then abandons the member's stream before its declared digest is reached.

After confirmation, backend MAY re-open/re-decode the accepted candidate for the
caller's stream. Returned stream SHALL keep ordinary read-time integrity checking.

"Another candidate may be tried" includes ≥2 distinct known-good/static values and
a provider that can return another answer. Provider stays lazy (no advance
enumeration). Duplicates are not distinct. Provider-raised `EncryptionError` is
provider failure — propagate unchanged, not as candidate exhaustion.

If confirmation fails and candidates are exhausted, report the irreducible ambiguity
(wrong password **or** corrupt unit). This holds whenever at least one candidate was
rejected only by the unit's data checksum (the full check), even when other candidates
were rejected earlier by a stronger check: rejecting a different key is no evidence
against the one the checksum rejected. MAY use `EncryptionError`. SHALL NOT return an
unvalidated candidate. A single distinct static candidate MAY keep the format's normal
lazy streaming path.

#### Scenario: weak-check confirmation matrix

| Case | Expected |
| --- | --- |
| Wrong candidate passes weak check first of two | Reject via confirmation; stream from correct candidate |
| Large member, many candidates, at most one survives the bounded plan | Confirmation bounded — not proportional to member size |
| Rejecting codec, CRC past budget, two candidates survive the prefix | Each survivor in order walks to the CRC; the one it matches wins and joins known-good |
| Rejecting codec, CRC past budget, the right candidate after a wrong one | Wrong one `REJECTED` or settled by the full check; the right one is served |
| First candidate `CONFIRMED` | Later candidates are not probed |
| Provider answer fails confirmation | Request next answer without pre-enumerating; accept only after confirm |
| Anchor reachable within budget | Decode to the anchor only, never past it |
| Unit carries both an early per-item checksum and a whole-unit checksum | The earlier one decides |
| Checksum-verified prefix shorter than 4 bytes | Plan continues to the next anchor |
| Rejecting codec, CRC past budget | Prefix only; wrong key `REJECTED`; survivor `INCONCLUSIVE` |
| Block-transform codec (bzip2), 64 KiB output requested | Input consumed stays within the compressed cap, not 64 KiB |
| Non-rejecting codec, CRC past budget | Walk to the CRC |
| Unit read once, two candidates survive the kept prefix | First survivor read, `INCONCLUSIVE`; its digest at the end decides |
| Unit read once, non-rejecting codec, CRC past the kept prefix | No walk; survivor `INCONCLUSIVE` |
| Rejecting codec, no digest at all | Prefix; survivor `INCONCLUSIVE`; no unbounded decode |
| Non-rejecting codec, no digest, one distinct candidate | Stop at budget; caller's digest is authoritative |
| Non-rejecting codec, no digest, several candidates | First candidate; `DIGEST_UNVERIFIABLE`; no unbounded decode |
| Non-rejecting codec, CRC at end, several candidates | Unbounded pass; the matching checksum wins |
| Cheap key check matches for one candidate at full strength | `CONFIRMED` with no payload decode |
| Cheap key check matches no candidate | Ladder continues with every candidate; no candidate dropped |
| `INCONCLUSIVE` accepted, another candidate may still be tried | Not added to known-good |
| Confirmation fails, then provider raises `EncryptionError` | Provider exception propagates unchanged |
| All candidates fail confirmation | Ambiguity message; no candidate bytes returned |
| One distinct static value (incl. duplicates) | No eager consume for disambiguation; ordinary read-time errors |

### Requirement: Bounded implicit temporary storage

Reader ops SHALL NOT consume memory or temp storage proportional to member/archive
size as an implicit side effect of open/read/validate/password-confirm. Silently
spooling plaintext to a temp file is forbidden. A per-format strategy that
inherently needs proportional temp storage (e.g. `format-rar`'s documented copy of
a non-path archive source to disk, so `unrar` can seek it) is allowed only when
declared in that format's capability spec, and a strategy that copies the archive
source SHALL be bounded by `ArchiveyConfig.spool_limits`. A declared strategy that keeps
decoded member data to spare a decode it would otherwise repeat (`format-rar`: a solid
pass keeping the sources of file copies) SHALL keep it in memory only up to a constant
the format spec states, and SHALL charge anything written to temporary storage to the
same `spool_limits` budget. Such a keep is optional: when the budget has no room it SHALL
be declined, the read SHALL fall back to decoding again, and nothing SHALL be refused.
Caller's own buffering of a returned stream is unrestricted. This requirement does not
reach extraction output: the member data `extract_all` stages in the destination for a
ZIP read from a non-seekable source (`safe-extraction`) is output of the extraction,
bounded by `ExtractionLimits`, not by `spool_limits`.

#### Scenario: bounded storage matrix

| Case | Expected |
| --- | --- |
| Encrypted member, many candidates | Confirmation temp use bounded by a constant |
| Backend can only serve via materialization | Strategy declared in format spec, not adopted silently |
| Declared copy of the archive source | Bounded by `SpoolLimits.max_bytes`; over it, `ResourceLimitError` |
| Declared keep of decoded member data, over the memory constant | Written within `SpoolLimits.max_bytes`; with no room left, not kept and decoded again; never `ResourceLimitError` |

### Requirement: Explicit configuration object

The system SHALL define these complete frozen schemas:

```python
@dataclass(frozen=True)
class ExtractionLimits:
    max_extracted_bytes: int | None = 2 * 2**30
    max_ratio: float | None = <unset>  # deprecated: DecoderLimits.max_ratio
    ratio_activation_threshold: int = <unset>  # deprecated
    max_entries: int | None = 262_144
    live_ratio_activation_threshold: int = <unset>  # deprecated
    UNLIMITED: ClassVar["ExtractionLimits"]

@dataclass(frozen=True)
class ListingLimits:
    max_members: int | None = 262_144
    max_metadata_bytes: int | None = 64 * 2**20
    max_decoded_bytes: int | None = 4 * 2**30
    UNLIMITED: ClassVar["ListingLimits"]

@dataclass(frozen=True)
class DecoderLimits:
    max_decoder_memory: int | None = 2 * 2**30
    max_key_derivation_rounds: int | None = 2**25
    max_ppmd_held_input: int | None = 16 * 2**20
    max_ratio: float | None = 800.0
    ratio_activation_threshold: int = 5 * 2**20
    live_ratio_activation_threshold: int = 256 * 2**20
    max_nest_decoded_bytes: int | None = None
    UNLIMITED: ClassVar["DecoderLimits"]

@dataclass(frozen=True)
class SpoolLimits:
    max_bytes: int | None = 2**30
    UNLIMITED: ClassVar["SpoolLimits"]

class ProcessIsolation(Enum):
    KNOWN_CRASHES = "known_crashes"
    NATIVE_DECODERS = "native_decoders"
    NONE = "none"

@dataclass(frozen=True)
class ArchiveyConfig:
    UNTRUSTED: ClassVar["ArchiveyConfig"]
    use_rapidgzip: AcceleratorMode = AcceleratorMode.AUTO
    use_indexed_bzip2: AcceleratorMode | None = None  # deprecated in 0.6.0
    process_isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES
    zip_unflagged_fallback_encoding: str | None = None  # deprecated: fallback_encoding
    read_link_targets: bool = True
    extraction_limits: ExtractionLimits = ExtractionLimits()
    listing_limits: ListingLimits = ListingLimits()
    decoder_limits: DecoderLimits = DecoderLimits()
    spool_limits: SpoolLimits = SpoolLimits()
    detection_budget: DetectionBudget = BALANCED_BUDGET
    always_probe_content: bool = False
    diagnostic_policy: DiagnosticPolicy = DiagnosticPolicy()
    max_retained_diagnostic_references: int = 256
    on_diagnostic: Callable[[Diagnostic], None] | None = None  # deprecated
    max_read_through: int = 2**20
    format_options: Sequence[object] = ()  # stored as a tuple
    fallback_encoding: str | None = None
    decode_threads: int | Literal["auto"] = 1

@dataclass(frozen=True)
class RarOptions:
    decompressor: RarDecompressor = RarDecompressor.AUTO
    unrar_path: str | None = None
    unar_path: str | None = None
```

`format_options` SHALL hold at most one object of each class, and only frozen
dataclass instances that are not other archivey config classes or subclasses of
`RarOptions`; a second object of one class, or anything else, SHALL raise
`ArchiveyUsageError` at construction. A format's reader SHALL read its settings from the
object of its class, or from the class's defaults when there is none
(`ReaderContext.options(cls)` for a plugin). Option fields SHALL hold plain values only:
text, numbers, booleans, a named choice or a path, or `None`; a field holding anything
else SHALL raise `ArchiveyUsageError` at construction. The deprecated fields
`rar_decompressor`, `unrar_path` and `unar_path`
(0.6.0, removed in 0.7.0) SHALL default to unset; a caller who sets one SHALL get a
`DeprecationWarning` at their line, its value SHALL move into its options object in
`format_options`, and the field SHALL read back as unset, so a `dataclasses.replace` copy
keeps the setting only through `format_options`.
Setting one beside an options object of its class SHALL keep that object when it holds
the same value in each field the caller set, and SHALL raise `ArchiveyUsageError` when
one differs.

`fallback_encoding` SHALL name the codec for a member name that declares no encoding its
bytes fit and whose bytes are not valid UTF-8, in every format that reads it (ZIP, TAR,
ISO, RAR 1.5-4 and the formats whose readers decode names with
`ReaderContext.decode_name_and_encoding`); `None` SHALL keep each format's own fallback,
and `"auto"` SHALL guess the codec ("Guess an undeclared name encoding on request"). An
unknown or text-only codec SHALL raise `ArchiveyUsageError` at construction. A reader
opened with `open_archive(parent=)` and no `config=` uses its parent's config, so it
SHALL use the same fallback. The deprecated `zip_unflagged_fallback_encoding` (0.6.0,
removed in 0.7.0) SHALL warn at the caller's line, move its value into
`fallback_encoding` and read back as unset; beside a different `fallback_encoding` it
SHALL raise `ArchiveyUsageError`. The deprecated `open_archive(encoding=)` and
`ArchiveyFileSystem(encoding=)` SHALL warn at the caller's line and replace
`fallback_encoding` for that call.

`max_retained_diagnostic_references` SHALL be non-negative. `max_read_through` is the
longest forward gap, in bytes, that a remote fetch planner reads through rather than
starting a new request (`fsspec-integration`); `0` SHALL mean that only the bytes a read
needs are fetched. It SHALL be an `int` and non-negative, checked when the config is
built as the limit fields are: a `bool`, a float, `None` or a negative value SHALL raise
`ArchiveyUsageError`. It has no effect on a source that is not an `fsspec` `OpenFile`.

`decode_threads` SHALL be an `int` of at least 1, checked the same way, or `"auto"`: one
for each CPU the process may run on. Above 1, a pass (`stream_members()`,
`extract_all()`, `verify_all()`) MAY decode independent parts of the archive ahead of
itself on that many threads. The members, their order, their bytes, the errors and the
diagnostics SHALL be those of a pass without them, and every callback SHALL run on the
thread that reads the pass. A `members=` predicate MAY be asked about members before the
pass reaches them, still once for each and in archive order. The rules are on the
handbook page (`dev-docs/topics/decode-ahead.md`).

Policy/default/override mappings and the dataclasses SHALL be defensively immutable.
`config=None` → immutable library default. No mutable global/context-local diagnostic
policy or callback.

A reader carries its open config, all of it, for its lifetime. Reader methods SHALL NOT
take a `config=`: `extract_all(limits=...)` is the one per-call override, and it
replaces only the extraction limits for that call. The limits apply per reader except
where "Limits apply per nest" sums them over a nest: `max_nest_decoded_bytes`
(`safe-extraction`, "A nest's decoded bytes are held to one total"), `max_members` and
`max_ratio` also hold the nest to one total, read from the outermost reader's config.
`decoder_limits` SHALL bound the working memory a codec allocates on the strength of a
number the archive declares, and SHALL be enforced before that allocation is made.
`max_key_derivation_rounds` SHALL bound the total password-to-key hashing rounds one
reader runs, counted as the archive declares them (RAR5 `2**kdf_count` PBKDF2 rounds
plus the `+16`/`+32` offsets, 7z `2**NumCyclesPower`, RAR3 its fixed `2**18`), summed
over the derivations that actually run: a key the reader already derived for the same
password, salt and cost SHALL cost nothing, and every candidate password tried SHALL
count. The check SHALL run before the derivation that would cross the cap, and SHALL
raise `ResourceLimitError`, which SHALL NOT be treated as a wrong password by candidate
iteration. Under `process_isolation=KNOWN_CRASHES` (the default) and `NATIVE_DECODERS`,
every PPMd member that `pyppmd` decodes (`archivey-speedups` is not installed, or cannot
run) SHALL decode in a child process (`compressed-streams`, "Native decoders run where
process_isolation puts them"), where a crash of the native decoder (a fault signal such
as SIGSEGV, or the Windows status for the same fault) SHALL surface as
`CorruptionError`. A child killed by SIGKILL, or one that dies allocating the member's
model, SHALL raise `ResourceUnavailableError`, as SHALL a member where no child process
can be started. A child that ends any other way (another signal, a plain exit status)
SHALL raise `ReadError`, which is not a verdict on the data. `max_ppmd_held_input` SHALL
bound the compressed bytes of one PPMd member the process holds to hand to pyppmd whole,
in the child or, under `process_isolation=NONE`, in-process; a larger member, and one
whose size is known only once it has been read (a ZIP member with bit 3 set, read from a
non-seekable source), SHALL be fed to pyppmd in pieces. `None` SHALL hold every member
whose size is known. `process_isolation` SHALL be converted from the member or its name
at construction, as the accelerator fields are. `process_isolation=NONE` together with
`use_rapidgzip=ON` (or the deprecated `use_indexed_bzip2=ON`) SHALL raise
`ArchiveyUsageError` (also a `ValueError`) at construction: rapidgzip runs only in a
child process. Per-call `limits` still beat `config.extraction_limits`, then
reader/library default. Other per-call operational args stay outside `ArchiveyConfig`.
`detection_budget` SHALL bound what format detection spends, for `detect_format` and for
every detection `open_archive` and `open_stream` run (see `detection.md`): the
auto-detection itself, and under `format=` the stub-volume check and the rescan that
confirms an empty listing. It is annotated as a `DetectionBudget`, like the accelerator
fields beside it: a preset member or its name is converted at construction, so the field
always holds a budget. `always_probe_content` SHALL decide whether `detect_format` and
`open_archive` run every content probe or only the probe of the format the source's
extension names (`format-detection`); `open_stream` SHALL run every probe whatever it
holds. Like the other switches it SHALL be a real `bool`. `spool_limits` SHALL bound the
bytes one reader writes to temporary storage as a copy of its source (today,
`format-rar`'s copy of a stream source for `unrar`), totalled across a volume set and
across attempts: a copy refused once SHALL stay refused for that reader without writing
again. The same limit SHALL bound the decoded member data a declared strategy keeps on
disk (today, `format-rar`'s kept file-copy sources in a solid pass), counted while the
data is on disk: kept data SHALL count from its first written byte until it is deleted,
and SHALL NOT count after that. A keep over the limit SHALL be declined, not refused:
the read falls back to decoding again. `None` SHALL disable the guard;
`SpoolLimits.UNLIMITED` sets it to `None`. A copy over the limit SHALL raise
`ResourceLimitError`, naming `SpoolLimits.max_bytes`, before any byte is written when
the size is known, and otherwise before the written total passes the limit, with the
partial copy removed. A path source that is read in place is not copied and SHALL NOT be
refused by it; a path source that has to be copied (`format-rar`: a prefixed archive
read with `unar`, or explicit volume files that cannot be linked side by side) is
bounded like a stream source. `read_link_targets` SHALL decide whether the reader reads,
on its own, a symlink target the format stores as member data (see "Link targets stored
as member data are read only when configured"); like `listing_limits`, it holds for the
reader's lifetime.

`on_diagnostic` runs synchronously after count/retention/logging updates. Snapshot
reads from a callback are allowed; `info` there answers the last published snapshot.
`close()` of the reader is allowed and stops the emitting call. Starting another
operation on the same emitting reader/stream SHALL be rejected: the reader's operation
gate raises `ArchiveyUsageError`, and a re-entrant call that gets as far as emitting a
diagnostic of its own raises `ArchiveyUsageError` from the collector; other readers OK.
Callbacks hold no Archivey collector/reader/stream/backend/registry lock
(`diagnostics` / `dev-docs/topics/concurrency.md`).

`ArchiveyConfig.UNTRUSTED` SHALL be the default config with these fields changed, and
no others: `formats=FormatPolicy.COMMON`, `diagnostic_policy=DiagnosticPolicy.STRICT`,
`process_isolation=NATIVE_DECODERS`, `ListingLimits(max_members=10_000,
max_metadata_bytes=4 MiB)`, `DecoderLimits(max_decoder_memory=256 MiB,
max_key_derivation_rounds=2**24)`, `ExtractionLimits(max_extracted_bytes=500 MiB,
max_entries=10_000)` and `use_rapidgzip=OFF`. A caller adjusts it with
`dataclasses.replace`, which SHALL NOT warn.

#### Scenario: config matrix

- **WHEN** a call is made as each row says
- **THEN** it behaves as the row's Expected column says

| Case | Expected |
| --- | --- |
| `ArchiveyConfig()` | AUTO accelerators; documented extraction, listing and spool defaults (spool 1 GiB); COLLECT; budget 256; no callback |
| `open_archive(..., config=ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=100)))` then `extract_all(dest)` | 100:1 per-member ratio enforced (`safe-extraction`), and on member reads |
| `ExtractionLimits(max_ratio=100)` | `TypeError`: `ExtractionLimits` holds no ratio field; `decoder_limits` holds them |
| Reader opened with `listing_limits=ListingLimits(max_members=10)` | Listing caps stay at 10 for the reader lifetime; `extract_all()` has no `config=` to change them |
| `detect_format(BytesIO(zlib_bytes))`, then with `always_probe_content=True` | `FormatDetectionError`, then `ZLIB` / `content_probe` |
| Reader opened with `read_link_targets=False` | No data-stored link target is read by listing or a pass for the reader lifetime |
| Header-encrypted RAR5 set of four parts, one encryption record repeated, `max_key_derivation_rounds` one round short of key + PswCheck | `ResourceLimitError` at `open_archive`; at exactly key + PswCheck the set lists |
| 7z PPMd member of 200 KB compressed, no child process possible | `ResourceUnavailableError` on the first read, naming `process_isolation` |
| Same member; the child crashes / is killed by SIGKILL / by SIGTERM | `CorruptionError` / `ResourceUnavailableError` / `ReadError`, not `CorruptionError` |
| Same member, `process_isolation=NONE`, `max_ppmd_held_input=1024` / default | In-process, fed in pieces / held and decoded whole |
| Valid 7z PPMd member of 8 MiB (one random 1 MiB block, 8 times), default config | Held, decoded whole in a child, read in full |
| Same member, `max_ppmd_held_input` of 1 MiB, in a child or with `process_isolation=NONE` | Fed in pieces, read in full |
| `ArchiveyConfig(process_isolation="none")` | Holds `ProcessIsolation.NONE` |
| `ArchiveyConfig(process_isolation=ProcessIsolation.NONE, use_rapidgzip=AcceleratorMode.ON)` | `ArchiveyUsageError` at construction |
| Password list `["wrong", right]`, budget covering only the right candidate's derivations | `ResourceLimitError`, not `EncryptionError`; the list does not continue |

### Requirement: Guess an undeclared name encoding on request

`ArchiveyConfig(fallback_encoding="auto")` SHALL guess, for each archive, the legacy
code page of the member names that a caller-named codec would decode. It SHALL be
opt-in: with any other setting no name is guessed. Whatever outranks a caller-named
codec (a declared encoding, a valid UTF-8 name, a ZIP Unicode Path field) SHALL outrank
the guess, and so SHALL the Joliet name of an ISO Rock Ridge record.

The evidence SHALL be the stored bytes of the archive's member names, and of the link
targets stored beside them, and nothing else, taken in an order the archive's bytes fix:
the listing order, or the order the format stores them where a reader needs every name
before it lists one (CAB). The answer for a name SHALL depend only on that name and
those before it in that order, never on what the caller asks for or when. So a pipe and
a file SHALL give the same names (except in a ZIP whose local and central headers
disagree on a name's bytes or UTF-8 flag, where each read guesses from the header it
reads), a `max_members` limit SHALL NOT change a name, and a second walk SHALL give the
names the first gave. Until the evidence settles a codec, a name SHALL decode as with
`fallback_encoding=None`, and so SHALL a name the settled codec cannot decode, except
that a multi-byte character cut at the end of a name leaves its byte as a lone
surrogate. The evidence kept SHALL be bounded, however many names the archive holds. The
stored name of a ZIP member that a Unicode Path field names SHALL still count as
evidence, since a pipe may meet the field last. A RAR 1.5-4 header that fails its CRC
SHALL be neither evidence nor guessed.

A guessed name SHALL be reported as a name decoded by a caller-named codec is:
`name_encoding` and `MEMBER_NAME_FALLBACK_ENCODING` name the guessed codec, and
`raw_name` holds the stored bytes. Text that is not a member name or link target (a
comment, a user or group name, an ISO volume identifier) SHALL decode as with
`fallback_encoding=None`. `ReaderContext.encoding` SHALL be `None` under `"auto"`. An
archive opened with `open_archive(parent=)` and no `config=` SHALL make its own guess,
from its own names.

#### Scenario: guessed names matrix

| Case (`fallback_encoding="auto"` unless said) | Expected |
| --- | --- |
| ZIP, TAR, RAR 1.5-4, ISO or CAB with Japanese names stored as cp932 | The Japanese names; `name_encoding == "cp932"`; one `MEMBER_NAME_FALLBACK_ENCODING` each |
| The same, `fallback_encoding=None` | Each format's own fallback, as before |
| `caf\xe9.txt` alone | Too little to settle it: cp437 in ZIP, `caf\udce9.txt` in TAR |
| A folder with a two-character name, then files that settle the codec | The folder keeps the format's fallback; the files are guessed; the same from a pipe |
| A ZIP with a Unicode Path field for its first name in the central directory only, then a short name | The short name is guessed alike from a pipe and from a file |
| A RAR 1.5-4 header with a bad CRC before undamaged ones | The undamaged names are guessed without it |
| cp1252 settled, then a name with the byte `0x81`, which cp1252 leaves undefined | The format's fallback for that name, wherever the byte is |
| A `.deb` whose data files and `md5sums` name them in cp932 | Each file has its MD5, as with `fallback_encoding="cp932"` |
| A name whose cp949 bytes are also valid UTF-8, among cp949 names | Read as UTF-8 |
| UTF-8 names, one of them cut inside a character | No guess |
| A ZIP comment stored as cp932 beside cp932 names | cp437, whether read before or after the listing |
| A TAR symlink before the member it names | Its target decodes as the member's name does |
| An ISO with Latin-1 Rock Ridge names and a Joliet tree that lines up | The Joliet names |

### Requirement: Reader-lifetime cumulative diagnostic snapshots

Every successfully created `ArchiveReader` SHALL expose:

```python
@property
def diagnostics(self) -> DiagnosticSummary: ...
```

Each access SHALL return a fresh immutable cumulative snapshot. Counts SHALL
include automatic-detection events that led to this reader (if any) plus every
subsequent open/list/read/stream/extract event it owns. Previously returned
snapshots SHALL not change. A stream returned by the reader SHALL expose an
operation-filtered `diagnostics` view of the same lifetime — not a separately
retained copy of the aggregate.

Value shape, retention budget, watermarks, and attachment rules: `diagnostics`.

#### Scenario: diagnostics matrix

| Case | Expected |
| --- | --- |
| Detection conflict + scan + rewind diagnostics | Later `reader.diagnostics` has exact cumulative counts in emission order; earlier snapshot unchanged |
| Two streams emit different diagnostics | Each stream sees only its op; reader sees both |
| Callback reads `diagnostics` then `reader.read(...)` | Snapshot OK (incl. current event); reentry → `ArchiveyUsageError` naming the callback |

### Requirement: Collection form of MemberSelector

`MemberSelector` SHALL accept a predicate or any `Iterable[str | ArchiveMember]`,
normalized to a predicate at the API boundary. The boundary SHALL read the iterable
exactly once, so a generator selects the same members as the equivalent list:

- `str` matches **every** member with that normalized name (duplicates all match;
  extraction keeps sequential last-wins-on-disk)
- A `str` entry SHALL match the stored name exactly. A directory member's normalized
  name carries a trailing `/`, so `"dir"` does not select `dir/`. `get(name)` and
  `open(name)` match the same way. The missing `/` is reported like any other
  unmatched entry.
- `ArchiveMember` matches by **identity** (the reader that listed it + `member_id`;
  members are unhashable → id set, never member set)
- String and member entries MAY mix

A collection entry that matches no member SHALL be reported as
`MEMBER_SELECTOR_UNMATCHED` (`diagnostics`), once for each entry, after every member
has been offered to the selector:

- `stream_members()` reports at the end of a pass that reached the last member. A pass
  that the caller stops early SHALL NOT report, because a later member could match.
- `extract_all()` reports before it writes any member when the member list is available
  without a scan, and otherwise at the end of the pass. A ZIP read from a non-seekable
  source has its member list once its central directory has been read, before any
  member is placed (`safe-extraction`), so it reports then, as the first case does.
  Under a `RAISE` disposition the first case refuses the call before the destination
  is created. In the second case the members already written stay on disk and
  `DiagnosticRaisedError` replaces the report.
- When the member list ends in terminal damage, `extract_all()` SHALL NOT report: an
  entry could match a member past the damage that was never listed. The call raises
  the listing's own error after writing the prefix (`safe-extraction`), so under a
  `RAISE` disposition the caller sees that error, not `DiagnosticRaisedError`.
- Under a `RAISE` disposition, `stream_members()` yields every selected member and
  then raises `DiagnosticRaisedError` from the iterator.
- A predicate selector SHALL NOT be reported.

`extract_all()` over a ZIP read from a non-seekable source SHALL make the selection
again at the end of the pass, on what each member became once the central directory
was read (its name, where a DOS host makes `\` a separator, and its type). During the
pass a `str` entry SHALL match every name a member can end with (with `\` as a
separator or not, with or without a folder's trailing `/`), so the data of any member
it may select is staged while the stream holds it (`safe-extraction`); at the end it
selects for good, what it no longer takes is not placed and gets no result, and no
entry counts as matched before then. A member a predicate left out during the pass
SHALL be asked about again at the end; taken then, it is placed when it needs no bytes
the stream has passed (a link, a folder, an empty file) and otherwise fails with
`ExtractionError`. A predicate is therefore called twice for every member, and reads
`member_state_final` as `False` on the first call. The `filter` SHALL NOT run during
the pass: it is called once per member, at placement, on the member as the pass left
it, whose `member_state_final` is `True` unless the pass ended on damage or something
else the member waits on (an unread size) is still pending
(`dev-docs/topics/member-model.md`).

#### Scenario: selector matrix

| Case | Expected |
| --- | --- |
| `stream_members(members=["a.txt"])` with two `a.txt` | Both yielded, archive order |
| Specific `ArchiveMember` among duplicates | Only that identity |
| `members=["dir"]` on an archive holding `dir/` | Nothing selected; `MEMBER_SELECTOR_UNMATCHED` for `dir`, naming `dir/` |
| `members=["x/"]` on an archive holding only the file `x` | Nothing selected; one `MEMBER_SELECTOR_UNMATCHED` for `x/` |
| `members=["a.txt", "typo.txt", "typo.txt"]`, pass to the end | `a.txt` selected; one `MEMBER_SELECTOR_UNMATCHED` for `typo.txt` |
| Same selector, caller breaks after the first member | No `MEMBER_SELECTOR_UNMATCHED` |
| `ArchiveMember` from another reader | Nothing selected; `MEMBER_SELECTOR_UNMATCHED` with `entry_kind="member"` |
| `extract_all(members=["typo.txt"])` on ZIP with `MEMBER_SELECTOR_UNMATCHED` set to `RAISE` | `DiagnosticRaisedError` before any member is written |
| `extract_all(members=["docs/r.txt"])` on a ZIP from a pipe whose DOS-host entry stores `docs\r.txt` | `docs/r.txt` extracted, as from a file; `members=["docs\\r.txt"]` selects nothing, as from a file |
| `extract_all(filter=...)` taking only names under `docs/`, the same archive from a pipe | `docs/r.txt` extracted, as from a file: the filter sees only the final name |
| `extract_all(members=["a.txt", "typo.txt"])` on TAR with the code set to `RAISE` | `a.txt` written, then `DiagnosticRaisedError`; no report |
| The same call on a ZIP from a pipe | `DiagnosticRaisedError` before any member is placed, as from a file; nothing of the run in the destination |
| `extract_all(members=["typo.txt", "a.txt"])` on a listing that ends in damage after `a.txt`, code set to `RAISE` | `a.txt` written, then the listing's error; no `MEMBER_SELECTOR_UNMATCHED` |

### Requirement: Honour detection payload_offset at open

When `detect_format` returns `payload_offset > 0`, `open_archive` (auto-detect
path) SHALL open the archive at that byte offset by either (a) passing an
explicit start-offset argument into `backend.open_read`, or (b) handing the
backend a bounded offset view / slice whose byte 0 *is* the payload. A bare
`seek` on a shared handle is **not** sufficient: backends that perform absolute
seeks (notably 7z’s `read_signature_and_next_header`, which `seek(0)`s then
seeks to `_SIGNATURE_HEADER_SIZE + next_header_offset`) discard caller
positioning. The system SHALL NOT copy the remainder of the source to a
temporary file solely to strip an SFX stub.

When detection also reports `payload_end` (`format-detection`: the start of a PE's
Authenticode certificate table), `open_archive` SHALL pass it the same way, and the
backend SHALL behave as if handed a view of `[payload_offset, payload_end)`: it reads
nothing at or past the end and treats the bytes there as identified, not as part of the
archive or data after it. A backend SHALL NOT read before its start offset to find an end
for itself. A backend that hands the file to an external program (`unrar`) applies the end
to its own checks only.

An explicit `format=` that bypasses detection retains each backend’s own
start-offset / SFX rules (the RAR and 7z handbook pages). For a backend whose format
can carry a stub (RAR, 7z, ZIP), on a seekable source, `open_archive` SHALL read the
source's first 4096 bytes and, when they are a PE whose layout parses, SHALL pass the
payload end derived from them with the PE layout helper detection uses. A volume set is
read as its joined bytes, as detection reads it, so the last part's table ends the join.
The same read applies when detection ran but did not judge a prefix (`prefixed` is
`False`), such as a format taken from the name with the scan off: only a prefixed
detection answer carries an end of its own. Detection reads
the layout from the same 4096 bytes whatever `max_prefix_bytes` says. So a forced
`format=` and auto-detect open the same region and list the same members: what an archive
holds SHALL NOT depend on whether its format was named. No backend derives an end itself.
A non-seekable source gets no end either way, since its size is unknown and the table
cannot be placed.

#### Scenario: payload_offset hand-off

| Case | Expected |
| --- | --- |
| Auto-detect SFX RAR/7z/ZIP with `payload_offset == N` | Backend opens via start-offset arg or offset view; real members listed |
| `payload_offset == 0` | Unchanged open-at-current-position behaviour |
| Explicit `format=` | Detection skipped; backend SFX/start-offset rules apply |
| Bare seek only (no start-offset / no offset view) | Insufficient for 7z; MUST NOT be the sole hand-off mechanism |
| Auto-detect, signed PE SFX, `payload_end == E` | Backend reads nothing at or past `E`; the certificate raises no `ARCHIVE_TRAILING_DATA` |
| Forced `format=` on the same signed SFX (RAR, 7z, or ZIP from a seekable source) | `open_archive` passes the same `E`, read from the same headers; same listing, same diagnostics |
| Auto-detect with `max_prefix_bytes` below 4096 | Detection still reads the layout from the first 4096 bytes and reports the same `E` |
| The same SFX from a non-seekable stream, auto-detect or forced | No `E`: the certificate is reported as trailing data, the same both ways |
| Forced `format=ZIP` on the IRPF installer under `DiagnosticPolicy.STRICT` | Opens, as auto-detect does: the certificate is past `E` |
| Forced `format=ZIP` on a signed SFX whose certificate holds a second whole ZIP, its offsets counted from its own start or from the start of the file | The archive before `E` is listed, as auto-detect lists it; the ZIP inside the certificate is not |
| Signed PE split into `signed.zip.001` / `.002`, a second ZIP planted in the certificate table, forced `format=ZIP` | The end read from the joined set's headers; the ZIP before it is listed, as auto-detect lists it |
| Signed PE named `signed.zip`, detected from its name with `max_scan_bytes=0` | The end read from the headers at open; the ZIP before it is listed, not one planted in the certificate table |
| No `payload_end` (unsigned, non-PE, or total size unknown) | Unchanged: the archive is read to the end of the source |

### Requirement: Bounded symlink-target reads from member data

A backend that reads a symlink's target from the member's data (ZIP, 7z, RAR3/4)
SHALL bound that read. For a plain target, a member whose declared size is over
`MAX_LINK_TARGET_BYTES` (4096) SHALL NOT be opened for its target at all, and any other
read SHALL ask for at most 4096 + 1 bytes. A Windows reparse buffer is bounded
differently, by its own header, as the paragraph after next says.

A target longer than 4096 bytes SHALL be treated as corrupt or malicious: `link_target`
SHALL stay unset, and `SYMLINK_TARGET_UNAVAILABLE` SHALL be emitted with
`reason="target_too_long"`. The target SHALL NOT be truncated. The member keeps its
link type, and since the archive does record a target, extraction SHALL fail that
member (`LinkTargetNotFoundError`) rather than report `LINK_TARGET_UNAVAILABLE`.
`SYMLINK_TARGET_UNAVAILABLE` is in `ARCHIVE_INTEGRITY_CODES`, so
`DiagnosticPolicy.STRICT` refuses the archive.

For a RAR3/4 stored target, a declared size that differs from the packed size is damage
rather than an oversized target: it SHALL be refused before the cap is consulted, and is
reported as the damaged-target requirement says (`reason="target_data_damaged"`), not as
`target_too_long`.

A Windows reparse buffer stored as member data SHALL be read as far as its own header
declares: the 8-byte header, then the payload length its 16-bit `ReparseDataLength`
states (plus one byte, so a member that is exactly one buffer reaches end of stream and
is verified). A header whose tag is not a symlink or a junction declares nothing to
read. The buffer SHALL NOT be refused for its size, because a member flagged as a
reparse point may turn out to hold ordinary file content. The target parsed from a
buffer SHALL be held to the same 4096-byte cap, measured in UTF-8.

Data that runs on past the buffer its header declares (the byte after it exists) SHALL
NOT be read as a link buffer, since Windows returns exactly the header and
`ReparseDataLength` bytes. The member SHALL be treated as data that is not a link
buffer: a file-shaped member is re-typed to a `FILE` holding that data, with
`SYMLINK_TARGET_UNAVAILABLE(reason="reparse_data_unrecognized")`, and its checksum is
checked when it is read; a directory-shaped member stays a link with no target, with the
same reason. A read that ends one byte past the buffer and fails its check is damage
instead (`reason="target_data_damaged"`). This holds for ZIP and 7z, and for a ZIP read
from a pipe. The pipe pass gives the same answer when its own decode finds a failed
check after that byte, and it knows the member's size from the directory even when it
kept no part of a buffer over its bound. When `max_metadata_bytes` makes the pass drop
the data it keeps for link targets, it keeps whether that data is no buffer as the file
read reads it, and gives the same answer, except for an encrypted member nobody read,
whose dropped ciphertext it does not decrypt: that member stays a link with no target
(`reason="target_data_dropped"`).

A member whose data outruns a declared size under the cap is corrupt, not over-long:
where the backend verifies data against the declared size (ZIP always, 7z whenever
checksums are verified), the read SHALL fail with `CorruptionError` on reaching that
size, as for any other member, and the cap does not decide the outcome.

Targets stored in a header (TAR `linkname`, RAR5 redirection records, Rock Ridge) are
outside this requirement: the header parser has already allocated them, and
§"Listing metadata-byte accounting" weighs them at registration.

#### Scenario: symlink-target cap matrix

| Case | Expected |
| --- | --- |
| Data-stored target of exactly 4096 bytes | `link_target` set, no diagnostic |
| Data-stored target of 4097 bytes | `link_target is None`; `SYMLINK_TARGET_UNAVAILABLE`, `reason="target_too_long"` |
| Compressed target declaring 64 MiB | Refused without decoding any of it |
| ZIP target whose data outruns a declared size under the cap | `CorruptionError` naming the declared size; nothing past it decoded |
| No declared size, data longer than the cap | Read stops at 4097 bytes; refused as over-long |
| Over-long target under `DiagnosticPolicy.STRICT` | Listing raises `DiagnosticRaisedError` |
| Over-long target, `extract_all(on_error=CONTINUE)` | That link `FAILED` with `LinkTargetNotFoundError`; other members extract |
| Reparse buffer whose target is over 4096 UTF-8 bytes | Refused as over-long |
| Reparse buffer followed by more data | Only the declared buffer and one byte are read; a file-shaped member is a `FILE` with `reason="reparse_data_unrecognized"`, and a read of it checks its CRC; a directory-shaped one stays a link with no target, with the same reason |
| Reparse-flagged member whose data is not a buffer, any size | A file-shaped member is re-typed to its fallback with all its content readable; a directory-shaped one stays a link with no target; while listing, only the header, the payload it declares and one byte are read (the header and one byte when its tag is no link's) |

### Requirement: Each member is listed once per reader

A reader SHALL build one `ArchiveMember` object per archive member and hand out that same
object from every listing method and pass: `members_report_if_available()`,
`members_report()`, `members()`, `get()`, `__iter__`, `stream_members()` and
`extract_all()`. Each member SHALL be registered (its `member_id` and its reader's
identity stamped, its presentation checks run and its listing-limit accounting done)
exactly once, before any of those methods returns or yields it. Typing-time and
presentation diagnostics for a member SHALL therefore be emitted once per reader,
whichever methods are called and in whatever order, so `DiagnosticSummary.counts` stays
exact. A typing-time diagnostic's context SHALL carry, as `member_id`, the id the member
is registered with, on every backend.

A backend's member walk SHALL run at most once per reader when it completes. A walk that
fails before completing, without terminal archive damage, MAY be repeated on the next
call only in random-access mode, and only when none of its members was handed out.
A repeated walk SHALL replay the typing-time diagnostics of the positions the failed walk
reached rather than emit them again. Until the walk ends it SHALL keep, for a member it
has built, only the codes of those diagnostics, and a full `Diagnostic` only for the
member being typed. That record is not a library-retained reference and uses none of the
`max_retained_diagnostic_references` budget. A streaming walk, which is never repeated,
SHALL keep none.

#### Scenario: listing identity matrix

| Case | Expected |
| --- | --- |
| `members_report_if_available()` then `members()` (ZIP, ISO, 7z, RAR) | Same objects, in the same order |
| `extract_all()` on an upfront-index archive | The backend walks its index once |
| `stream_members()` on a fresh 7z or solid RAR (either mode) | Every yielded member has `member_id` set; `member in reader` is true |
| ZIP or ISO member whose name is normalized, listed by `extract_all()` | `MEMBER_NAME_NORMALIZED` counted once for that member |
| Member name with a bidi control, peeked then materialized | `MEMBER_NAME_BIDI_CONTROL` counted once and attached to the object the caller holds |
| Typing-time diagnostic on ZIP, 7z, RAR, ISO | Context `member_id` equals the member's `member_id` |
| Random-access walk interrupted by `ResourceLimitError` / `KeyboardInterrupt`, then retried | Retry walks again; ids and objects are consistent with a single walk |
| Streaming pass whose walk fails without terminal damage | Later listing calls raise; the partial prefix is never published as complete |

### Requirement: Last-entry-wins is stamped once, when the member walk ends

Last-entry-wins `is_current` SHALL be stamped once per reader, when the member walk ends.
The walk ends when it completes or when it stops on terminal archive damage
(`CorruptionError` / `TruncatedError`). On terminal damage the stamp SHALL cover the
recovered prefix that the incomplete report holds. Every member yielded or returned after
that point SHALL carry its final value. A ZIP read from a file whose directory lists two
copies of a name out of data order is the exception: it SHALL set `is_current` before the
first member is listed, from the directory (the Guarantees section of
`dev-docs/formats/zip.md`).

#### Scenario: is_current stamping matrix

| Case | Expected |
| --- | --- |
| Streaming `extract_all()` over a ZIP holding `a.txt` twice | `SUPERSEDED`, then `EXTRACTED`, as in random access (today it raises `ExtractionError`) |
| Streaming pass over a truncated TAR holding `a.txt` twice before the damage, then `members_report()` | Incomplete report; the first `a.txt` reads `is_current=False` |

### Requirement: A streaming pass finalizes on its own cursor

Completing the member walk SHALL NOT by itself finalize a streaming pass. The pass
finalizes when its own consumer passes the last member. A peek that drains the walk
followed by an abandoned pass SHALL run no link finalization: it resolves no links and
publishes no complete report. A ZIP or 7z pass under `read_link_targets` reads a
symlink's data as it passes that member, so that a reparse point whose data is not a
link buffer is yielded as a file with its content; an abandoned pass may already have
read link data for the members it passed. ISO targets are in the headers, so an ISO
pass reads no link data.

#### Scenario: pass finalization matrix

| Case | Expected |
| --- | --- |
| Streaming ZIP: peek inside the `stream_members()` loop, then `break` | No complete report published; link targets read only for symlinks the pass already yielded |

### Requirement: Link targets stored as member data are read only when configured

`ArchiveyConfig` SHALL carry `read_link_targets: bool = True`. Like `listing_limits`, it
is fixed for the reader's lifetime: the reader's own config is the only one it reads.
It governs every symlink whose target the format stores as member data rather than in
the header (ZIP, 7z, RAR3/4), in both access modes.

- `True`: the reader reads such a target the way the format reads member data. On ZIP and
  7z this includes decompression and the full password sequence, provider included. A
  target it cannot read stays unset with `SYMLINK_TARGET_UNAVAILABLE`. RAR3/4 reads only
  stored, unencrypted, single-volume bytes, as before.
  When `extract_all` accepts a link whose target is still unread (a streaming pass
  reaches a ZIP or 7z link before the pass finalizes), it SHALL read that target before
  writing the link, as under `False` below, rather than failing it as a link with no
  target.
- `False`: the reader SHALL NOT read member data for a link target as a side effect of
  listing (the peek, `members()`, `members_report()`, `get()`, `__iter__`) or of a pass
  advancing (`stream_members()`, including the child pass `extract_all` drives). Such a
  link keeps `link_target=None`, no `SYMLINK_TARGET_UNAVAILABLE` is emitted for it, and
  the skipped read is not recorded as an attempt. This covers RAR3/4 stored targets too,
  although that read needs no decompression or password. Under `False`, a `link_target`
  set by listing then means exactly that the header carries it, whatever the compression
  method.
  Header-carried targets (RAR5, TAR, ISO) are unaffected.
- Under `False` the reader SHALL read a link's target only when the caller asks for that
  member:
  - `extract_all` SHALL call its `members` selector and its `filter` on the link, with
    `link_target=None`, before reading the target, and SHALL read it only for a link both
    accept. Once the target is read, it SHALL call its `filter` again on the link, now
    with the target, so a filter that rewrites targets gives the same outcome as under
    `True`. A target it cannot read fails that member as one whose target the archive
    carries but the reader cannot reach, under `OnError`.
  - `open()` / `read()` on a link SHALL follow it as "Transparent link following"
    requires, reading its target first.

  Such a read SHALL fill `link_target` in place on the member, like any late-bound field,
  and a filled target SHALL NOT be read again. A report taken afterwards therefore shows
  targets for the links read this way and `None` for the rest. `False` is a promise about
  what the reader reads on its own, not about what a member ends up holding.
- A reparse-flagged member whose data is no reparse buffer is re-typed to a file, as
  listing would type it, except a directory-shaped entry: that one stays a link with no
  target and gets no stream, because `open()` refuses a directory anyway. The two
  bullets below re-type only the members this allows.
- Under either setting, a read made for extraction, in a pass that has not yet read
  the member's data, can show that the member is not a link: a reparse-flagged member
  whose data is no reparse buffer. `extract_all` SHALL then re-type it as above, call
  its `filter` again on the re-typed member, and write it as a file. In random access
  it opens the member for its content. A streaming pass has already passed that
  content, so it SHALL fail the member under `OnError`; it SHALL NOT report it as a
  link with no target.
- Exception to the bullet above: a ZIP or 7z `stream_members()` pass under
  `read_link_targets=True` reads a reparse-flagged member's data when it reaches the
  member, in either access mode, so the pass has read that data before extraction sees
  the member. When that data is no reparse buffer, the pass SHALL re-type the member
  there, as above, and yield it with a stream of its whole content. It SHALL NOT yield
  it as a link with no stream and re-type it after: a streaming pass, or a 7z folder
  decoder, cannot go back, so that content would be lost with no error. `extract_all` over such a pass
  therefore writes the member as a file in both access modes.

#### Scenario: link-target setting matrix

| Case | Expected |
| --- | --- |
| ZIP with an encrypted symlink, default config, no password, provider supplied | Provider consulted; when it has no right password, `link_target` unset with `SYMLINK_TARGET_UNAVAILABLE` |
| Same archive, `read_link_targets=False`, `members()` | No member data read; provider not consulted; `link_target` unset; no diagnostic |
| Same archive, `read_link_targets=False`, password supplied, `extract_all()` | The filter sees the link with `link_target=None`, then the target is read, the filter sees the link again with its target, and the link is written |
| Same archive, `read_link_targets=False`, filter rejects members with `link_target is None` | The target is never read; provider not consulted; the link is not written |
| Same archive, `read_link_targets=False`, no password, `extract_all()` | The symlink member fails under `OnError`, as a locked target |
| RAR5 symlink, `read_link_targets=False` | `link_target` set from the header |
| RAR4 stored symlink, `read_link_targets=False`, `members()` | `link_target=None`; no member data read |
| ZIP with two symlinks, `read_link_targets=False`, `extract_all(members=["link-a"])`, then `members()` | `link-a` has its target; `link-b` has `link_target=None` |
| ZIP symlink, `read_link_targets=False`, password supplied, `reader.open("link")` | The target is read, then the link is followed |
| Streaming `extract_all()` over a ZIP symlink, default config | The target is read before the link is written; the link is extracted |
| ZIP member flagged as a reparse point whose data is no reparse buffer, `read_link_targets=False`, `extract_all()` | The filter sees it as a link, then again as a file; random access writes its content; a streaming pass fails it under `OnError` |
| ZIP member flagged as a reparse point whose data is no reparse buffer, default config, `stream_members()` in either access mode | Yielded as `FILE` with a stream of all its content |
| 7z member flagged as a reparse point whose data is no reparse buffer, default config, `stream_members()` in either access mode | Yielded as `FILE` with a stream of all its content; the next member in the folder reads correctly |
| Same 7z archive, default config, streaming `extract_all()` | Written as a file |
| Same 7z archive, `read_link_targets=False`, `stream_members()` | Yielded as `SYMLINK` with no stream, as `members()` lists it; not re-typed later |

### Requirement: A damaged data-stored link target leaves the listing intact

When a backend reads a symlink's target from the member's data and that read raises
`CorruptionError` or `TruncatedError` (a CRC or HMAC mismatch, a decompressor failure,
data past the declared size, data the file cuts short), link finalization SHALL NOT
raise it. ZIP and 7z verify that read like any member read. RAR3/4 reads the target
bytes straight out of the archive, after refusing a header whose declared size differs
from its packed size, and holds them to the member's data CRC32. The link SHALL stay
listed with its type and `link_target` unset, the other links SHALL still be resolved,
and `SYMLINK_TARGET_UNAVAILABLE` SHALL be emitted with `reason="target_data_damaged"` and a
message naming the fault. The member SHALL NOT be memoized as resolved: opening the link,
following it, or extracting it SHALL read the target again and raise the fault itself,
and extraction SHALL record that link as a per-member failure. `SYMLINK_TARGET_UNAVAILABLE`
is in `ARCHIVE_INTEGRITY_CODES`, so `DiagnosticPolicy.STRICT` refuses the archive.
This holds in random access and at the end of a streaming pass alike. A
`stream_members()` pass reads the target when it reaches the link, in every format that
stores it as data (ZIP, 7z, RAR3/4 solid or not; in ZIP and 7z the same read also
re-types a reparse point before handing it out). It SHALL report the damage there, before it yields the link, and link finalization SHALL
NOT report it again. A pass the caller leaves early, or one a later
member stops, therefore still reports every damaged target it read, and
`DiagnosticPolicy.STRICT` refuses the pass at that link.

#### Scenario: damaged link target matrix

| Case | Expected |
| --- | --- |
| ZIP symlink whose stored data fails its CRC, `members()` | Every member listed; link `link_target is None`; `SYMLINK_TARGET_UNAVAILABLE`, `reason="target_data_damaged"` |
| Same, `open()` on the link | `CorruptionError` |
| Same, `extract_all(on_error=CONTINUE)` | Link `FAILED` with `CorruptionError`; other members extract |
| Same, `DiagnosticPolicy.STRICT` | Listing raises `DiagnosticRaisedError` |
| ZIP, 7z or solid RAR3/4 damaged symlink, `stream_members()` in either access mode, left at the link | `SYMLINK_TARGET_UNAVAILABLE`, `reason="target_data_damaged"`, once |
| Same, `DiagnosticPolicy.STRICT` | The pass raises `DiagnosticRaisedError` before it yields the link |
| Same, the pass run to the end | Reported once |
| ZIP, streaming `extract_all(on_error=CONTINUE)` | Link `FAILED` with `CorruptionError`; reported once |
| WinZip AES symlink with a failing HMAC, one password or several | Listed targetless with `reason="target_data_damaged"` |
| 7z symlink whose data fails its CRC | Listed targetless with `reason="target_data_damaged"` |
| ZIP symlink whose data outruns its declared size | Listed targetless; the message names the declared size |
| RAR3/4 stored symlink whose data fails its CRC32 | Listed targetless with `reason="target_data_damaged"` |
| RAR3/4 stored symlink whose declared size differs from its packed size, either way | Listed targetless with `reason="target_data_damaged"`; nothing is read past the packed data |

### Requirement: An undecodable data-stored link target leaves the listing intact

When a backend reads a symlink's target from the member's data and that read raises
`UnsupportedFeatureError` (a compression method, variant or flag this reader does not
decode, such as an unknown ZIP method, ZIP general-purpose bit 5, or an LZMA coder with
`lc + lp` over 4) or `PackageNotInstalledError` (an optional library the member's data
needs is not installed: a codec, or `cryptography` for WinZip AES), the link SHALL be
handled as the damaged-target requirement says, with one difference:
`SYMLINK_TARGET_UNAVAILABLE` SHALL carry `reason="target_data_unsupported"` for the first
and `reason="package_not_installed"` for the second. Every other member SHALL stay
listed, `link_target` SHALL be unset, and opening, following or extracting the link SHALL
raise the same error the read raised. This holds in `members()`, in `stream_members()` in
either access mode, and in `extract_all()`. `SYMLINK_TARGET_UNAVAILABLE` is in
`ARCHIVE_INTEGRITY_CODES`, so `DiagnosticPolicy.STRICT` SHALL refuse the archive in both
cases, even an intact archive whose only fault is a missing library, as it already does
for `reason="password_required"`: strict means every member can be vouched for, and this
install cannot vouch for that link.

A read that raises `ResourceUnavailableError` (the system gave it no descriptor, memory
or process slot, for example to start `unrar`) SHALL be handled the same way, with
`reason="resource_unavailable"`: the shortage says nothing about the archive, so it costs
that link its target and not the listing, and opening the link SHALL read it again.

#### Scenario: undecodable link target matrix

| Case | Expected |
| --- | --- |
| ZIP symlink with an unknown compression method, or bit 5 set, `members()` | Every member listed; link `link_target is None`; `reason="target_data_unsupported"` |
| Same, `open()` on the link | `UnsupportedFeatureError` |
| Same, `extract_all(on_error=CONTINUE)` in either access mode | Link `FAILED` with `UnsupportedFeatureError`; other members extract |
| Same, `DiagnosticPolicy.STRICT` | Listing raises `DiagnosticRaisedError` |
| 7z symlink in an LZMA `lc=8` folder, `members()` or `stream_members()` | Every member listed; `reason="target_data_unsupported"` |
| ZIP Zstandard, ZIP WinZip AES or 7z PPMd symlink with the library it needs absent | Every member listed; `reason="package_not_installed"`; `open()` raises `PackageNotInstalledError` |
| Same, `extract_all(on_error=CONTINUE)` | Link `FAILED` with `PackageNotInstalledError`; other members extract |
| Same, `DiagnosticPolicy.STRICT` | Listing raises `DiagnosticRaisedError`, though the archive is intact |
| Any symlink whose target read raises `ResourceUnavailableError` | Every member listed; `reason="resource_unavailable"`; `open()` reads again and raises `ResourceUnavailableError` while the shortage lasts |

### Requirement: Streams and passes come from archivey

`ArchiveStream` and `MemberPass` SHALL stay public types for annotations and
`isinstance`, as base classes with no public constructor: every stream and pass
archivey hands out SHALL be an instance of an internal subclass, so how one is built
can change in any release. Calling either base directly, or a subclass that leaves an
abstract method unimplemented, SHALL raise
`TypeError` naming where to get one.

#### Scenario: construction matrix

| Call | Result |
|---|---|
| `ArchiveStream(open_fn, translate=…)` | `TypeError` naming `ArchiveReader.open()` |
| `MemberPass(generator)` | `TypeError` naming `stream_members()` |
| A subclass of either that implements every abstract method | Builds as written |
| `reader.open()`, `reader.read()`, `stream_members()`, iterating a reader, `open_stream()` | No `DeprecationWarning` |

#### Scenario: internal subclasses

`isinstance(stream, ArchiveStream)` and `isinstance(members, MemberPass)` hold for
everything archivey hands out. The subclasses' names and constructors are not public
API.

#### Scenario: no published constructor

`dev-docs/api-surface.txt` lists no `init` line for `archivey.ArchiveStream` or
`archivey.reader.MemberPass`.

### Requirement: verify_all checks every member and keeps going

Every reader SHALL have `verify_all()`, which reads every listed member to the end,
does not stop at a member's failure, and returns a `VerifyReport`. Its `failures` SHALL
be a tuple of `(member, error)` pairs, one for each member whose read raised an
`ArchiveyError`; an empty tuple SHALL mean no member failed. Its `structure_error`
SHALL be the damage that stopped the walk through the archive (the same error as
`members_report().error`), or `None`. Its `diagnostics` SHALL be the diagnostics the
listing emitted, whether the listing ran before the call or during it on the call's
thread, and the ones the call emitted on its own thread, each counted once. The
listing's diagnostics include what the format's reader emitted while `open_archive`
built it. They do not include what the check `open_archive` runs after the build
emitted when it read member data (a single-file reader decodes a byte of its member).
Detection's findings and the notices about unused arguments stay on `reader.diagnostics`
only, as does listing work another thread runs while the call is in progress. So the
same archive gives the same listing diagnostics whatever ran before the call. A member
read before the call is not part of the listing: the call skips a member an earlier read
already verified, so what that read emitted (a `.gz` file's trailing data) is in the
report only when the call reads the member again. Its `ok` SHALL be `True` exactly when
`failures` is empty and `structure_error` is `None`; diagnostics SHALL NOT affect `ok`.
Its `raise_for_failure()` SHALL raise `structure_error` when set, else the first
failure's error, and do nothing when `ok`. The report SHALL NOT be a sequence, so a
truth test of it cannot stand in for `ok`. A member whose password the password input
did not supply SHALL be a failure, returned with its `EncryptionError`. A per-member
limit (a decode ratio breach) SHALL be a member failure.

`verify_all()` SHALL NOT raise a member's failure. It SHALL raise only:
`ArchiveyUsageError` (a closed reader, a call during an active pass, or, on a
streaming-only reader, any call after a pass has started, its own included); the
`ResourceLimitError` that `members_report()` raises when the listing exceeds
`ListingLimits`; an error the caller's diagnostic policy escalates; and errors that
are not `ArchiveyError` (`OSError`, `KeyboardInterrupt`). Damage that stops the listing
SHALL NOT raise: `verify_all()` stops there, and the report's `structure_error` holds
it, as `members_report().error` does.
A failed checksum over the archive's whole compressed stream (a `.tar.gz` trailer) that
ends the listing or the pass SHALL make every listed file a failure, returned with that
error, whether or not the listing ran before the call.

After `verify_all()` returns, every listed member that is not among its failures SHALL
have `verified == verifiable`, checks that span members included. On a random-access
reader it SHALL NOT touch streams the caller holds. A second call SHALL re-read the
members whose `verified` is below their `verifiable`, the earlier failures, and the
members whose `verifiable` is `NONE`; it MAY skip any other member. On a
streaming-only reader, `members_report()` after `verify_all()` SHALL return the report
of that same pass without reading again.

Archive-level damage and findings are reported by the report's `structure_error` and
`diagnostics` (and by `members_report()` and `reader.diagnostics`), never as a
verification level.

#### Scenario: verify_all matrix

"Returns" a member means the member is in the report's `failures`.

| Case | Expected |
| --- | --- |
| Intact ZIP | `failures` is `()`, `structure_error` is `None`, `ok` is `True`; every member `verified == verifiable` |
| ZIP cut inside its central directory | `failures` is `()`; `structure_error` is a `TruncatedError`; `ok` is `False`; `raise_for_failure()` raises it |
| ZIP with one member whose CRC fails | returns that member with `CorruptionError`; the other members at `CHECKSUM` |
| Encrypted ZIP, no password given | returns each encrypted member with `EncryptionError` |
| Second call after a password provider now supplies the password | re-reads only the members that failed; returns `()` |
| `.tar.gz` with a matching trailer | returns `()`; every member at `CHECKSUM` |
| `.tar.gz` whose trailer CRC fails, with or without `members()` first | returns every file with `CorruptionError`; so does a second call |
| TAR cut inside the member listing | `failures` holds the failures before the cut; `structure_error` (and `members_report().error`) is a `TruncatedError` |
| TAR with no end-of-archive blocks | `ok` is `True`; `reader.diagnostics` holds `ARCHIVE_EOF_MARKER_MISSING` (raises only when the policy escalates it) |
| Same, with `members()`, `members_report()` or `verify_all()` called first | the report's `diagnostics` hold `ARCHIVE_EOF_MARKER_MISSING` once, as when nothing ran first |
| ZIP with bytes after its end of central directory, listed at open | the report's `diagnostics` hold `ARCHIVE_TRAILING_DATA` |
| `.gz` with bytes after its gzip member, the member read to its end before the call | the report's `diagnostics` do not hold `ARCHIVE_TRAILING_DATA`; `reader.diagnostics` does |
| 7z AES folder with no CRC, truncated | returns the member with `TruncatedError`, on a first and a second call |
| Streaming-only reader, second call | raises `ArchiveyUsageError` |
| Streaming-only reader, call after `stream_members()` has started | raises `ArchiveyUsageError` |
| Streaming-only reader, `members_report()` after `verify_all()` | returns the cached report; reads nothing |
| Random-access reader with a caller stream open at position 100 | the caller's stream stays at position 100 |

### Requirement: An archive stored as a program resource

A PE program can hold an archive as one of its resources, inside its resource section,
with other resources, other sections and a certificate table after it (Squirrel's setup
program holds its ZIP this way). For a backend whose format can carry a stub (ZIP, 7z,
RAR, CAB), on a seekable source of known size, `open_archive` SHALL let the backend
learn the file extents of the resources of a PE program at the start of the source, read
from its headers and the start of its resource directory, whether the format was
detected or named. For an archive whose end lies in a resource's data, the ZIP, 7z, RAR
(lone archive) and CAB readers SHALL NOT report `ARCHIVE_TRAILING_DATA` for what lies
between that resource's end and the end of the program's last section, nor for its
certificate table. A non-zero byte after the archive and before that resource's end
SHALL be reported as before, and so SHALL one after the program, before or after a
certificate table that ends within the file. An archive whose end lies in no resource
SHALL be reported as before, except a cabinet that ends after every resource and inside
the resource section, which is treated as one in a resource that ends with it. The
extents SHALL be read only when a reader has found a non-zero byte after its archive, at
most 4096 header bytes and 64 KiB of resource tables, and they SHALL NOT change what the
archive lists. LHA and ARJ are not covered and report as before.

#### Scenario: archive stored as a program resource

| Case | Default policy | `STRICT` |
| --- | --- | --- |
| ZIP, 7z, RAR or CAB filling one resource, other resources and `.reloc` after it, detected or forced | Nothing reported | Opens |
| The same, signed | Nothing reported | Opens |
| Zero padding after the archive inside its resource | Nothing reported | Opens |
| The same, signed or not, with non-zero bytes after the program | `ARCHIVE_TRAILING_DATA`, measured from the archive's end | Refused |
| Non-zero bytes after the archive inside its resource | `ARCHIVE_TRAILING_DATA`, measured from the archive's end | Refused |
| Archive appended in the overlay of a program that has resources, bytes after it | `ARCHIVE_TRAILING_DATA` | Refused |
| GitHub Desktop's Squirrel installer | `ZIP` at 169 888, 5 members, nothing reported | Opens |
| No trailing bytes | The resource table is not read | Opens |

### Requirement: A reader opened inside another joins its nest

A nest SHALL be an archive's reader and every reader opened inside it: by
`ReaderContext.open_nested`, by `open_archive(..., parent=reader)` or by
`ArchiveReader.open_nested` at any depth. With
`parent=` and no `config`, the reader SHALL use its parent's config. `parent` SHALL be
an archivey reader, open or closed, else `ArchiveyUsageError`. A nest SHALL hold at most
nine archives in a chain, the outermost included, both kinds of nesting counted: opening
the tenth SHALL raise `UnsupportedFeatureError`. Closing a parent SHALL NOT close the
readers opened inside it. A reader opened with `parent=` SHALL run its own name checks
(`MEMBER_NAME_DUPLICATE`, names with NUL), since no outer listing lists its members. A
reader opened on the same thread while `open_archive(..., parent=)` runs (by a password
provider or an `on_diagnostic` callback) SHALL NOT join the nest.

#### Scenario: joining a nest

- **WHEN** a reader is opened as each row says
- **THEN** it joins the nest, or is refused, as the row's Expected column says

| Case | Expected |
| --- | --- |
| `outer` opened with `ListingLimits(max_members=2)`, inner of 3 members opened with `parent=outer` and no `config` | The inner listing raises `ResourceLimitError` naming `max_members=2`: the parent's config applies |
| `parent=` with a `config` whose only difference is `diagnostic_policy` | Its own policy; the nest's totals |
| `parent=` an object that is not an archivey reader | `ArchiveyUsageError` naming `parent` |
| `parent=outer` after `outer` was closed (extract, then recurse) | Opens; in `outer`'s nest |
| Ten archives chained with `parent=` | The tenth open raises `UnsupportedFeatureError`; the ninth opens |
| `parent=` child whose archive holds the same name twice | `MEMBER_NAME_DUPLICATE` on the child's diagnostics |
| `ListingLimits(max_members=5)`, outer of 3 members, listed, then closed; inner of 3 opened with `parent=outer` | The inner listing raises `ResourceLimitError` naming `max_members=5` |

### Requirement: A member opens as an archive in its reader's nest

`ArchiveReader.open_nested(member, ...)` SHALL open the member as an archive with the
reader as its parent: the same outcome, limits, totals and detection (the member's bytes
and its name) as `open_archive(stream, parent=reader, ...)` over that member's data,
taking the same keyword arguments except `parent`, `pipe` and `encoding`. It SHALL NOT
need `seekable_members=True` on the reader or on any reader of the chain: its source
SHALL seek, keeping what it decodes for seeking from the member's first byte under the
nest's `SpoolLimits.max_seek_bytes` allowance, and SHALL keep nothing for a member
stored as-is in the archive file (a member of a compressed TAR is kept). With the
allowance spent, a backward seek SHALL decode the member again and nothing SHALL raise.
The password SHALL NOT pass from the outer reader to the inner one. The returned reader
SHALL own its source: closing it SHALL close the member stream and give back its kept
bytes, and an error during the open SHALL do the same. While it is open it SHALL count
as an open member stream of the outer reader (the busy rule of `concurrent_operations`).
Closing the outer reader SHALL close every reader `open_nested` returned from it, giving
back their kept bytes, and a later call on one SHALL raise `ArchiveyUsageError`. A
streaming reader SHALL refuse it with `ArchiveyUsageError`. Basis: change
`public-open-nested` (maintainer rulings 2026-12-14 Q1/Q1b, 2026-12-15 Q3 password not
inherited and Q5 name, 2026-12-16 Q2 no pass support and Q4).

#### Scenario: opening a member as an archive

- **WHEN** `open_nested` is called as each row says
- **THEN** the outcome is the row's Expected column

| Case | Expected |
| --- | --- |
| ZIP in a ZIP member (stored, deflated, bzip2), outer opened without `seekable_members` | Lists and reads the inner members |
| ZIP in TAR in ZIP, no `seekable_members` anywhere | Reads; a tenth level raises `UnsupportedFeatureError` |
| A member that is no archive | `FormatDetectionError`; nothing kept; the outer reader takes the next `open()` |
| Reverse-order reads of an inner ZIP in a bzip2 member | The member is decoded once |
| Inner reader open, then `outer.open(other)` without `concurrent_operations` | `ArchiveyUsageError` |
| Outer closed, then an inner read | `ArchiveyUsageError` |
| Outer opened with a password, `open_nested` without one, encrypted inner member | `EncryptionError` on the inner read |
| `streaming=True` inner | Same members as `streaming=False` |

### Requirement: Limits apply per nest

Every reader of a nest SHALL keep the limits it would have as a top-level reader opened
with its own config, except where `ReaderContext.open_nested` shares them today
(`max_metadata_bytes` through the outermost tracker, `max_decoder_memory` less what the
open outer levels declared, `max_ratio` against the outermost archive). On top, an
account owned by the outermost reader SHALL hold three totals for the whole nest, every
level counted, closed ones included. Each draw SHALL be held to the stricter of the
outermost reader's config and the drawing reader's own config; a child config can
tighten a nest total, never loosen it:

- **Members.** Each member a `parent=` reader registers SHALL count against
  `max_members`, once per reader however often it lists. A member that an `open_nested`
  reader yields SHALL count once, as the outer listing's member. A member a reader holds
  back before listing it (a cpio or RPM hard-link set) SHALL be drawn when it is held.
  Crossing the total SHALL raise `ResourceLimitError` naming `max_members` and the nest;
  the refused member SHALL NOT be counted.
- **Ratio.** Each reader opened as the outermost or with `parent=` SHALL add the most it
  has decoded of its archive in one pass (the largest of its container stream's decoded
  position, its member read tally and its largest single extraction), and only that
  number's growth: reading again, or extracting after reading, SHALL add nothing. A
  reader `open_nested` builds SHALL add nothing; its bytes are in its outer reader's
  number. The sum SHALL be held to `max_ratio` times the outermost archive's trusted
  size, once it passes `ratio_activation_threshold` (the lower of the outermost reader's
  and the drawing reader's, since a higher floor would loosen the total), and crossing
  it SHALL raise the always-stop `ResourceLimitError` naming `max_ratio` and the nest. A
  nest of one SHALL never be refused by this total where the reader's own ratio rules
  pass. An outermost reader with no trusted size (a `DIRECTORY`, a stream of unknown
  length) SHALL leave this total off.
- **Decoded bytes.** `DecoderLimits.max_nest_decoded_bytes` (`safe-extraction`).

`ListingLimits.max_decoded_bytes`, `max_ppmd_held_input`
and `ExtractionLimits` SHALL stay per pass, decoder and call.

#### Scenario: nest limit matrix

- **WHEN** an inner archive is read as each row says
- **THEN** the limits hold as the row's Expected column says

| Case | Expected |
| --- | --- |
| Stored ZIP of 2.17 MB holding a 15 428-byte `.tar.xz` of 100 MiB of zeros; inner opened with `parent=outer` from a temporary-file copy; defaults | An inner read raises the always-stop `ResourceLimitError` naming `max_ratio` after about 11.5 MiB, at the same point as when opened without `parent=` |
| `max_ratio=100`; outer ZIP of 1 MiB whose deflated members are inner `.tar.gz` archives at 90:1, together 90 MiB; each inner, decoding 90:1, opened with `parent=outer` from a copy | Every inner archive is within its own ratio; a read raises `ResourceLimitError` naming `max_ratio` and the nest (always-stop) once the nest's sum passes 100 MiB, plus at most one read |
| The same, each inner opened with a config whose `ratio_activation_threshold` is far above the root's | Refused as in the row above: the nest ratio's floor is the lower of the two |
| The same inner archive, outer opened from a directory | Inner held to its own ratio only; no nest ratio |
| `ListingLimits(max_members=5)`, outer of 3 members, listed; inner opened with `parent=` holding 3 | The inner listing raises `ResourceLimitError` naming `max_members=5` at its third member |
| The same, inner opened without `parent=` | Lists all 3: a separate nest |
| The same, inner listed twice | The second listing counts nothing more |
| `max_decoder_memory=256 MiB`, outer `.tar.xz` with a 200 MiB dictionary listed, inner `.7z` copied to a file needing 200 MiB opened with `parent=` | Opens and reads; its decoder memory is its own |
| Child config with `ListingLimits(max_members=10)`, root default, root listed 5 members; child of 8 | The child's listing raises naming `max_members=10` at its sixth member: the child's stricter value holds its draws on the nest |
| Child config with `ListingLimits.UNLIMITED`, root `max_members=5`, root listed 3; child of 3 | The child's listing raises naming `max_members=5`: a child cannot loosen a nest total |
| Default config, honest `.tar.gz` past the activation floor at about 500:1, listed, every member read, then extracted twice | No refusal: a nest of one is held only to its own rules |
| Default config, honest `.deb` whose `data.tar.gz` is at about 500:1, read once with `stream_members()` | No refusal: the `open_nested` reader adds nothing to the nest's sum |
| Default config, one member of an honest `.tar.gz` past the floor at 500:1 read 1000 times | No refusal: re-reads add nothing |
| `ExtractionLimits(max_extracted_bytes=N)`, outer and inner each extracted | Each `extract_all` call is held to N on its own |

### Requirement: An fsspec OpenFile is an archive source

`open_archive()`, `open_stream()` and `detect_format()` SHALL accept an
`fsspec.core.OpenFile` (the unentered object `fsspec.open(url, **options)` returns) as
`source`, and `open_archive()` SHALL also accept it as an item of a volume sequence. All
three SHALL read it through the remote fetch planner (`fsspec-integration`), from the
`OpenFile`'s `fs` and `path`, and SHALL NOT enter it. A `str` or `PathLike` source SHALL
stay a local path whatever it contains, and the `OpenFile` check SHALL run only when
`fsspec` is already imported.

#### Scenario: OpenFile source matrix

| Case | Expected |
| --- | --- |
| `open_archive(fsspec.open("memory://a.zip"))` | Opens; `reader.close()` releases the planner's buffers |
| `detect_format(of)` and `open_archive(of).format_info` | Equal, as for any other source |
| `open_stream(fsspec.open("memory://a.gz"))` | Opens the single compressed stream |
| `open_archive(["s3://…/a.7z.001", …])` as strings | Treated as local paths; `FileNotFoundError`, no request |
| `open_archive([fsspec.open(u1), fsspec.open(u2)])` | Opens as an explicit volume list |
| `open_archive(fs.open("a.zip"))`, an already-open fsspec file | Read as any seekable `BinaryIO`, through the caller's object; not closed by the reader |
| `import archivey; archivey.open_archive(path)` without fsspec imported | `fsspec` is not in `sys.modules` afterwards |

### Requirement: How archivey honours the OpenFile fields

An `OpenFile` whose `mode` is not `"rb"` SHALL be refused with an `ArchiveyUsageError`
that is a `ValueError`, naming the mode, before any range is read. An `OpenFile` whose
`compression` is not `None` after fsspec resolves it SHALL be read through fsspec's
decompressing stream, as `of.open()` builds it but without entering `of`. archivey
opened that stream and the file system's file under it, and SHALL close both when the
source closes, the open fails or detection ends, with one WARNING on the
`archivey.streams` logger saying it reads no ranges; for a codec archivey decodes
itself, the warning SHALL say that `compression=None` reads by range. Its `compression`
SHALL NOT become a `format=`: the archive is what the decompressed bytes hold. In a
volume sequence, and in `open_stream()`, which reads a compressed stream and would get
the decoded bytes, an `OpenFile` with a `compression` SHALL be refused with an
`ArchiveyUsageError` before any read. A `FormatDetectionError` from a compressed
`OpenFile` SHALL carry a note that the bytes were decoded by fsspec and that
`compression=None` reads the compressed file itself. Its `encoding`, `errors` and
`newline` SHALL be ignored, as binary mode ignores them.

#### Scenario: OpenFile fields

| Case | Expected |
| --- | --- |
| `fsspec.open("memory://x.zip.gz", compression="infer")` | Opens the ZIP inside; one WARNING suggesting `compression=None`; closing the reader closes fsspec's stream |
| `[fsspec.open("memory://a.7z.001", compression="gzip"), ...]` | `ArchiveyUsageError` naming the compression; no read |
| `open_stream(fsspec.open("memory://y.txt.gz", compression="infer"))` | `ArchiveyUsageError` naming `compression='gzip'` and `compression=None`; no read |
| `open_archive(fsspec.open("memory://y.txt.gz", compression="infer"))` | `FormatDetectionError` with a note naming fsspec's `compression='gzip'` |
| `fsspec.open("memory://x.zip.gz")` | Opens the gzip stream (single-file reader with one member) |
| `fsspec.open("memory://x.zip", mode="rt")` | `ArchiveyUsageError` naming the mode |

### Requirement: The source facts of an OpenFile

The `ArchiveSource` built from an `OpenFile` SHALL settle its facts once, at open:

| Fact | Value |
| --- | --- |
| `size` | `fs.size(path)`, as a fact: it clamps reads as a path's `stat` size does |
| `size_hint` | The same value |
| `path`, `volume_paths` | `None` |
| `name` | `of.path`, without the `user:password@` of a URL and, for `http`/`https`, without the query and fragment |
| `seek_is_expensive` | `True` |
| A seek to the tail | Decodes nothing (`nearest_resume_offset(target)` is `target`) and costs one range request |

The reads that look at the end of a source (detection's UDIF trailer and PE tail
probe, the xz index, the lzip trailer, the gzip ISIZE) SHALL run on an `OpenFile`
source as they run on a path, so the same bytes give the same detected format and the
same member facts, with one exception (maintainer ruling, 2026-11-08: lazy for
multi-stream files, remote only). For a `.xz` or `.lz` file on an `OpenFile` source,
the open SHALL read only the last stream's footer and index (the last member's
trailer). If that read shows an earlier stream or member, the open SHALL NOT walk the
rest: the member's `size` SHALL be `None`, and the facts the walk fills (the lzip
combined CRC) SHALL be absent. A path source SHALL keep the full walk. A seek in the
member SHALL still work, walking the index when it needs it. A `.xz` on an `OpenFile`
source whose last 64 KiB are all zeros (stream padding) SHALL be treated the same way,
without scanning back over the padding.

A backend that needs a local path SHALL treat the source as any non-path stream (RAR's
spool under `SpoolLimits`). Closing the reader SHALL NOT close the `OpenFile`'s file
system.

#### Scenario: OpenFile facts

| Case | Expected |
| --- | --- |
| `detect_format(fsspec.open("memory://d/data.tar.zst"))` | The name `d/data.tar.zst` drives the name-keyed checks as a path's name does |
| `OpenFile` path `https://u:pw@host/a.zip?X-Amz-Signature=…` | `archive_name` and archivey's own messages, diagnostics and logs show `https://host/a.zip`; every fetch uses the path as given. An I/O error the file system raises propagates unchanged (DR-15a) and can carry the URL as given |
| Object grows after open | Reads stop at the open-time size; detecting the change is the planner's (`fsspec-integration`) |
| RAR, compressed member, `OpenFile` source | The archive is spooled under `SpoolLimits`, with the existing cost note |
| A bzip2 stream that ends in a UDIF `koly` block | `DMG`, as from a path |
| A single-stream `.xz` or `.lz` file | The member's `size` from the stream index (the trailer), as from a path |
| A multi-stream `.xz` or multi-member `.lz` file | `size` is `None`, in the same requests whatever the stream count; from a path, the size |
| A seek in that member, with `seekable_members=True` | The right bytes; the index walk runs then |
| A `.gz` file | `extra["gzip.isize"]` from the trailer, as from a path |

### Requirement: Reading the archive's file reports progress

The `on_source_read=` callback of `open_archive()` and `open_stream()` SHALL, when
given, be called with a `SourceProgress` as the call reads the archive's own file,
detection included. A reader opened with `parent=` and no `on_source_read=` SHALL
report to its parent's.

For a source read by range requests (an `fsspec.core.OpenFile`, alone or in a volume
list) it SHALL be called once before each request, with `request_received == 0` and
`request_done` false, and once after the request returns, with `request_done` true. Over
HTTP it SHALL also be called as the answer comes in, about once per MiB of it, with
`request_received` the bytes so far and `request_done` false. A request sent again (an
ignored range, a short answer continued) counts as a request. `bytes_read` is then the
bytes those requests returned, the current one's so far included.

For any other source it SHALL be called at least once per `source_read_step` bytes
taken from the source (1 MiB by default), and the request fields SHALL be `None`.
`read_start` SHALL be where the latest read started, so `read_start` to `position` is
that read's range. With `source_read_step=0` it SHALL be called for every read, so
those ranges are every read of the file. `bytes_read` counts every byte taken from the
source, rereads included, so it may pass `size`.

It SHALL run on the thread that read (as every caller function does). A read on a thread
archivey started (the RAR volume feeder) SHALL NOT call it: the latest such report SHALL
be kept and delivered on the caller's next read of the archive or of the member being
read. Reports in between are merged, so `requests` may skip numbers and a request may
lack its pair of calls; the once-before, once-after rule and the calls as an HTTP answer
comes in apply to requests sent from a caller's thread. What a decoder process had read
ahead when its member stream closed SHALL be reported with the next read of the archive,
if there is one. Bytes that an external program (`unrar`) or the RAR backend reads from
volume paths directly are outside this requirement. An exception it raises SHALL
propagate out of the read that called it, unchanged; every later read of the file SHALL
raise it again, bytes served from a cache or a replay included, and an extraction or
verification that goes on past a member's error SHALL stop on it instead. A reader
opened with `parent=` SHALL report to the callback its call passes, or else to its
parent's, with or without a `config=` of its own, with `nest_level` one more than its
parent's; a member stream opened without `parent=` is a source of its own and
SHALL report at `nest_level` 0. A split set found beside a stub, and the track files of
a `.cue` sheet, SHALL report as the file they stand in for. `position` and `read_start`
SHALL count from the start of the file, also when a stream is opened where the caller
left it. In a volume list that mixes local parts and URLs, the local parts SHALL report
their reads and the URLs their requests, each byte once. With `on_source_read` unset, no
reporting work SHALL be done beyond checking that it is unset.

#### Scenario: a local file read start to end

- **WHEN** `on_source_read` is set and a 10 MiB `.xz` file is read start to end through
  `open_stream()`
- **THEN** the callback runs about ten times, `bytes_read` never decreases, and the last
  call has `position` at the end of the file (`bytes_read` may pass the size: the tail
  is read first and again at the end)

#### Scenario: every read of a local file

- **WHEN** `on_source_read` is set with `source_read_step=0` and every member of a ZIP
  is read
- **THEN** each call's `read_start` to `position` is one read, the lengths add up to
  `bytes_read`, and together they cover the directory and every member's data

#### Scenario: a nested reader

- **WHEN** `on_source_read` is set and an archive is opened from a member with
  `open_archive(member, parent=outer)` and no `on_source_read=`
- **THEN** the outer file's reads report at `nest_level` 0 and the nested reader's
  reads report to the same callback at `nest_level` 1

#### Scenario: a URL source

- **WHEN** `on_source_read` is set and an archive is listed from an `OpenFile`
- **THEN** every request gives one call before it and one after it, and the last call's
  `requests` and `bytes_read` equal the request count and bytes fetched

#### Scenario: a large HTTP answer

- **WHEN** `on_source_read` is set and one HTTP request returns several MiB
- **THEN** the callback runs about once per MiB while the answer comes in, on the
  caller's thread, with `request_received` growing and `request_done` false

#### Scenario: the callback raises

- **WHEN** the callback raises `KeyboardInterrupt` or any other exception
- **THEN** the call into archivey that read raises that exception, also under
  `extract_all(on_problem="continue")`

### Requirement: The RAR glob concatenation switch is gone

`ArchiveyConfig` SHALL have no `rar_allow_glob_member_concatenation` field: it changed
no read since 0.4.0, which deprecated it, and 0.6.0 removes it. No RAR read refuses a
member for a name whose mask selects other members.

#### Scenario: removed field

| Case | Expected |
| --- | --- |
| `ArchiveyConfig(rar_allow_glob_member_concatenation=True)` | `TypeError` naming the field |

### Requirement: Salvage mode is opt-in, add-only and needs a seekable source

`ArchiveyConfig` SHALL take `salvage: SalvageLimits | None = None`; a `SalvageLimits`
turns salvage mode on under its caps, and `None` leaves it off, where nothing SHALL
change. `open_archive()` SHALL have no `salvage` keyword, and `open_stream()` SHALL not
read the field. A reader opened with `parent=` and no `config=` SHALL salvage as its
parent's config says.

`open_archive(streaming=True)` or `pipe=True` with a config that turns salvage on, the
caller's own or, with no `config=`, the one inherited from `parent=`, SHALL raise
`ArchiveyUsageError` before the source is read; the message SHALL say that salvage needs
a seekable file. On a random-access reader, `members()`, `stream_members()`,
`extract_all()` and `verify_all()` SHALL all see the salvage listing.

In salvage mode the reader SHALL list every member the default lists, in the same
order, with the same fields, data and diagnostics (`is_current` excepted, which an added
copy of the same name MAY change), and MAY list more members after
damage that the default cannot cross. Each added member SHALL carry
`MEMBER_FOUND_BY_SCAN` (or another salvage code a format defines, such as
`MEMBER_NAME_UNKNOWN`). Added members SHALL be listed
in archive order, between the default's members where their bytes are. The pass SHALL
still end in the error that ends the default pass. In an archive the default reads
without error, a format whose archives have an index (ZIP) MAY add the members the index
leaves out, each with `MEMBER_HIDDEN` in place of `MEMBER_FOUND_BY_SCAN`; the pass SHALL
raise nothing for them, and the archive SHALL otherwise read the same in salvage mode.

A nested reader archivey opens itself SHALL inherit its parent's `salvage`; a format
whose search cannot run on such a forward-only reader SHALL record `SALVAGE_UNAVAILABLE`
there, with `reason="forward_only_reader"`, and read as the default. A format without
salvage support SHALL read as the default and record `SALVAGE_UNAVAILABLE` once at open,
with `reason="no_salvage_search"`.

#### Scenario: the switch

| Case | Expected |
| --- | --- |
| `open_archive(path, streaming=True, config=ArchiveyConfig(salvage=SalvageLimits()))` | `ArchiveyUsageError`, source not read |
| `open_archive(stream, streaming=True, parent=salvaging_reader)` | `ArchiveyUsageError`, source not read |
| Intact TAR, salvage on | Same members, bytes and diagnostics as with salvage off |
| Damaged TAR, salvage on, `members()` | The default's members first, unchanged, then the found ones, each with `MEMBER_FOUND_BY_SCAN`; then the default's error |
| ZIP with a member its directory leaves out, salvage on | The default's members and that one, with `MEMBER_HIDDEN`; nothing raised |
| RPM, salvage on | One `SALVAGE_UNAVAILABLE`; listing as the default |

### Requirement: Salvage searches are bounded by SalvageLimits

`SalvageLimits` (`ArchiveyConfig.salvage`) SHALL be frozen, with
`max_search_bytes: int | None = None` and `max_reported_regions: int = 1000`. Every byte
a salvage search examines SHALL count against `max_search_bytes`, for all layers of one
walk, and a walk's searches SHALL examine each byte of a layer at most once, except the
bytes that a look ahead to confirm an offset examined: when it does not confirm the
offset, a search examines and counts them again
(`dev-docs/topics/salvage-segments.md`). A walk started again from the start to reach
member data SHALL count from zero against the same cap and record nothing. When the
budget runs out, the search SHALL stop, record `ARCHIVE_REGION_SKIPPED` with `length=None` and
`reason="search_limit"`, list nothing further, and the pass SHALL end in the damage
error, whose message names the limit. `max_reported_regions` SHALL cap the
`ARCHIVE_REGION_SKIPPED` records, not the walk: past it, one last record with
`reason="report_limit"` SHALL count the rest. The `search_limit` and `report_limit`
records SHALL NOT count against `max_reported_regions`. Decoding and extraction limits
SHALL apply to salvaged members unchanged.

#### Scenario: search limits

| Case | Expected |
| --- | --- |
| Damaged TAR, `max_search_bytes=0` | No member past the damage; one `ARCHIVE_REGION_SKIPPED(reason="search_limit")`; the damage error names the limit |
| 2 000 damaged regions, default limits | Every reachable member listed; 1 000 region records plus one `report_limit` record |

### Requirement: Salvage opens a format whose start is lost

In salvage mode, when detection finds no format, the format SHALL be the explicit
`format=` or, without one, the format the source name's extension names. A reader with
salvage support SHALL then find its first header by the salvage search from offset 0,
list what it finds flagged, and cover the bytes before it with `ARCHIVE_REGION_SKIPPED`.
When the search finds no header the open SHALL raise as it does without salvage.
`detect_format()` SHALL NOT change.

#### Scenario: lost start

| Case | Expected |
| --- | --- |
| `.tar` with its first 4 KiB deleted, salvage on | Members after the first intact header, flagged; `ARCHIVE_REGION_SKIPPED` from 0 |
| Same file renamed `.bin`, salvage on | Raises as today |
| Same `.bin`, salvage on, `format="tar"` | As for `.tar` |
| Same `.tar`, salvage off | Raises as today |
