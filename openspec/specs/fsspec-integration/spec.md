# fsspec-integration Specification

## Purpose

Reading archives through fsspec: a remote source is read in planned, bounded requests,
and `ArchiveyFileSystem` shows an archive as a read-only fsspec file system.

## Requirements

### Requirement: Remote sources are read through a bounded fetch planner

For an `fsspec.core.OpenFile` source (`archive-reading`), the `ArchiveSource` SHALL read
every byte through the file system's range reads (`cat_file`, or `cat_ranges` for
batched fetches), with fsspec's own file cache unused, and SHALL decide each fetch's
start and length itself:

| Rule | Behaviour |
| --- | --- |
| Sequential run | The first two reads of a run fetch what they ask for, and at least a fixed minimum fetch size (64 KiB). From the third read that continues the last fetch, each fetch doubles, up to a fixed maximum fetch size |
| Short forward gap | A forward seek no longer than `ArchiveyConfig.max_read_through` (default 1 MiB; `archive-reading` §"Explicit configuration object") continues the run instead of starting a new request |
| Jump | A backward seek, or a longer forward one, starts a new run at the minimum fetch size, except as the next row says |
| Step back | A read that ends before the start of a window placed by its end, by at most that window's size and at most `max_read_through`, (the run at the end, or an earlier step back) fetches the bytes before that window, ending where it starts, and doubles as a sequential run does. A walk toward the start of the object (one step per stream or member) fetches each byte about once, in about as many requests as a forward read of the same bytes |
| Run at the end | A new run that the end of the object would cut short starts earlier, so its fetch still holds the minimum fetch size and ends at the end |
| Backend range hint | A span the backend declares it will read next is fetched in one request, up to the maximum fetch size, then continued as a run |
| Known spans of a whole-archive pass | Merged across gaps of at most `max_read_through`, and fetched with `cat_ranges` in groups whose total is at most the pass's maximum fetch; the next group is fetched once the previous one is consumed |

The fetched bytes one reader holds SHALL be bounded by a fixed constant that depends
neither on the archive nor on the number of volumes or open member streams: every source
the reader opens SHALL share one pool, and when more sequential runs are active than the
pool holds at the maximum fetch, the maximum fetch SHALL shrink so the pool bound holds.
When more runs are active than the pool holds at the minimum fetch, each further run
SHALL read unbuffered, one fetch of exactly the requested bytes per read with nothing
kept, until a window frees, so the bound holds at any number of streams. No byte SHALL
reach the reader except through those range reads: the planner opens no file object.
Hints SHALL change only how bytes are fetched, never which bytes a read returns, and
SHALL do nothing on a local source. The source facts are those of `archive-reading`
§"The source facts of an OpenFile".

The ZIP and 7z backends SHALL hint the index they read at open, and the ZIP, 7z and ISO
backends SHALL hint each member's stored span before reading it. A format plugin SHALL
be able to name the spans a member's stream reads in `MemberData.ranges`, which archivey
SHALL pass to the source as hints when `open_member` returns and which do nothing on a
local source. A remote source SHALL keep several pending hints, so members read side by
side each keep their own. The RAR listing walk SHALL NOT be hinted: it reads through by
the planner's rules.

#### Scenario: ceilings that follow from the format

Range requests exclude the size request. `F` is the maximum fetch in effect for the run.
The remote benchmark axis (`testing-contract`) holds each gated case to its committed
baseline, and `tests/test_remote_benchmark.py` checks every planner case in that
baseline against its row here, gated or not. Counts not listed are held by the baseline.

| Archive | List | List and read one member |
| --- | --- | --- |
| ZIP, central directory within the last 64 KiB and the member within `F` | ≤ 2 requests | ≤ 3 requests |
| 7z, non-solid, header and member each within `F` | ≤ 2 requests | ≤ 3 requests |
| 7z, solid | ≤ 2 requests | bytes fetched ≤ (member end − folder start) + `F` |
| ISO, member within `F` | baseline | list + 1 request |
| RAR5, TAR | bytes fetched ≤ archive size + `F` | the same; a compressed RAR member also spools the archive |
| Compressed TAR (random access) | bytes fetched ≤ archive size + `F` | the listing's bytes, plus a second decode from the nearest restart point at or before the member: bytes fetched ≤ 2 × (archive size + `F`) |
| A single-stream `.xz`, a `.gz` or a UDIF image larger than the first fetch | The tail reads add 1 request | the same |
| A `.xz` whose last 64 KiB are stream padding | `size` is `None` and the padding is not scanned: the head, the tail once, and the bounded look past the stream (bytes fetched ≤ 1 MiB plus the head and tail windows), whatever the padding's length | the same |
| A multi-stream `.xz` or a multi-member `.lz` | ≤ 2 requests, whatever the stream count; the member's `size` is `None` (maintainer ruling, 2026-11-08) | read from the start: about one request per planner fetch. A seek: bytes fetched ≤ 2 × archive size + `F` for the index walk |

#### Scenario: concurrent streams share the pool

| Case | Expected |
| --- | --- |
| Eight threads read eight members of one remote ZIP | Each read returns its member's bytes; the pool bound holds; each fetch is at most pool / 8 |
| More concurrent member streams than the pool holds at the minimum fetch | Each read returns its member's bytes; the pool bound holds; the streams past the limit fetch once per read |
| `extract_all()` over a remote non-solid ZIP far larger than the pool | Fetched bytes held at any time stay within the pool bound |
| A remote 7z in 50 volumes read end to end | The pool bound holds for the reader, not per volume |

### Requirement: A changed remote object is caught or reported

When the source's file system can pin a version of the object, the planner SHALL pin the
version seen at open. Over HTTP, the planner SHALL compare the `ETag` (a weak tag as the
strong one) and `Last-Modified` of each answer with the first ones from the same
address, after redirects and without the query, and SHALL raise `SourceChangedError`
when every one that both answers have differs. It SHALL remember the first answers of
at most 32 addresses, and answers from later ones are not compared. A redirect can lead
the next request to an address with nothing to compare against, so the comparison counts
as possible only when every answer up to the open named a version and came from the
address asked for. When neither is possible, the reader
SHALL record `SOURCE_CHANGE_UNDETECTABLE` (`diagnostics`) at open, saying that a
replacement of the same length cannot be detected, nor a longer one on a store whose
answers name no size, and the planner SHALL raise on each fetch that returns fewer bytes
than the range it asked for, inside the size read at open. A fetch that returns more
bytes than it asked for SHALL raise `OSError`: the file system ignores range requests,
which is not a change of the object. A file system for which archivey does not implement
version pinning or this comparison SHALL be treated as offering neither. A change that
is detected SHALL raise; it MUST NOT return bytes of the new object as bytes of the
archive. Once detected, every later read of the source SHALL raise it again, and
detection, the open and a walk over the members SHALL end with `SourceChangedError`
rather than an answer or another error, even where a handler for damage to the archive
caught the first one and recorded a diagnostic for it. An `OpenFile` read through
fsspec's decompressing file (`compression=`) is not checked for a change at all; the
reader SHALL record `SOURCE_CHANGE_UNDETECTABLE` for it, naming that file in the reason.

#### Scenario: changed object

| Case | Expected |
| --- | --- |
| Versioned store, object replaced mid-read | Reads continue from the pinned version |
| HTTP with `ETag` or `Last-Modified`, object replaced mid-read at the same length | The next fetch raises `SourceChangedError`; no `SOURCE_CHANGE_UNDETECTABLE` at open |
| HTTP, another `ETag` with the same `Last-Modified`, or an answer from another mirror | Reads continue: servers of one file can name it differently |
| HTTP server that redirects, to one address or to a new one each time | `SOURCE_CHANGE_UNDETECTABLE` at open; answers from an address seen before are still compared |
| The answer that gives the size names a version with no redirect, and later answers name none or are redirected | No `SOURCE_CHANGE_UNDETECTABLE`: it is decided from the size answer, before any data is read. An answer that names a version is compared with the earlier ones from its address |
| No version, no `ETag`, no `Last-Modified` | `SOURCE_CHANGE_UNDETECTABLE` at open; a shorter object raises `SourceChangedError` on the next fetch past its end; a longer one raises it over HTTP when an answer names the new size (`Content-Range`, `Content-Length`), and is not detected on a store whose answers name no size |
| A file system that ignores ranges and returns the whole object | `OSError` on the first fetch, not `SourceChangedError` |
| `DiagnosticPolicy.STRICT`, no version, no `ETag`, no `Last-Modified` | Opens; the diagnostic is collected, not raised |
| A shorter object while detection probes, or while TAR scans past its end marker | The call raises `SourceChangedError`; it does not return another format or end with only a diagnostic |
| `OpenFile` with `compression=` | `SOURCE_CHANGE_UNDETECTABLE` at open, its reason naming fsspec's decompressing file |

### Requirement: Multi-volume sets over fsspec are passed as a list

A single `OpenFile` source SHALL NOT be searched for sibling volumes, whatever
`ArchiveyConfig.discover_volumes` says: archivey SHALL NOT list its directory and SHALL
NOT ask the file system about any other file (davi, 2026-11-11). A multi-volume set
SHALL be opened from a sequence of `OpenFile` objects, each read as its own `OpenFile`
source and held to the same name checks as a sequence of paths. When a lone `OpenFile`
is refused as one part of a set, the message SHALL say to pass the volume parts as a
list of `OpenFile` objects.

#### Scenario: fsspec volume sets

| Case | Expected |
| --- | --- |
| `memory://d/x.7z.001` with `x.7z.002`, `x.7z.003` beside it | `TruncatedError` "found part 1 only" before any byte is read, naming the list remedy; no `ls` |
| The same with `discover_volumes=False` | Read alone, as a local part is; no `ls` |
| `memory://d/q.part1.rar` (or `q.rar`) with its later volumes beside it | Members of volume 1 listed, then `TruncatedError` (volume 2 missing) naming the list remedy; no `ls` |
| `memory://d/q.part2.rar` or `q.r00` alone | `UnsupportedFeatureError` "Need first volume", naming the list remedy |
| `[fsspec.open(u1), fsspec.open(u2), fsspec.open(u3)]` of one set | One reader over all three; no `ls` |
| The same list with part 2 left out | `TruncatedError` naming the missing part, as for paths |
| A complete RAR or ZIP named `x.rar`, `x.part1.rar` or `x.exe`, with `x.r00` beside it | Opens alone, with no volume diagnostic; no `ls` |

### Requirement: ArchiveyFileSystem exposes an archive as a read-only fsspec file system

`archivey.fsspec.ArchiveyFileSystem` SHALL subclass
`fsspec.archive.AbstractArchiveFileSystem` with protocol `archivey`:

```python
ArchiveyFileSystem(
    fo: str | os.PathLike | fsspec.core.OpenFile | BinaryIO,
    *,
    target_protocol: str | None = None,
    target_options: dict | None = None,
    format: ArchiveFormat | str | None = None,
    password: PasswordInput = None,
    encoding: str | None = None,
    config: ArchiveyConfig | None = None,
    policy: ExtractionPolicy | ExtractionPolicyStr = ExtractionPolicy.STRICT,
    **kwargs,
)
```

A `str` `fo` SHALL be opened with `fsspec.open(fo, protocol=target_protocol,
**(target_options or {}))`, so chained URLs (`archivey://m::s3://b/a.7z`) work. The
archive SHALL be opened once per instance, with `seekable_members=True` and
`concurrent_operations=True`. The reader SHALL be available as `fs.reader`. Unlike a
`str` passed to `open_archive()`, a `str` `fo` reaches whatever protocol it names.

The class SHALL set `cachable = False`, and the instance SHALL own its reader:
`close()`, and leaving `with ArchiveyFileSystem(...)`, SHALL close it, and collecting an
instance with no open member streams SHALL close it too. After `close()`, listing and
opening SHALL raise `ArchiveyUsageError`, also when the tree was listed before the
close. `close()` SHALL NOT wait for another thread: not for a first listing that is
building the tree (that listing raises the closed error, and the file system keeps no
tree), and not for a call on `fs.reader` (`reader-concurrency`, reader close). A listing
after `close()` raises at once, also while a build from before the close is still
running. A build overtaken by the close reports at most the one refusal it was already
making; the listing still raises the closed error, also under a policy that raises on
`MEMBER_PATH_REFUSED`. An interrupted `close()` leaves the reader to the next `close()`,
or to collection. A member stream still open raises the closed-file `ValueError` on its
next read.

The tree SHALL be the name view of `extract_all(dest, policy=policy)`: each path SHALL
be the relative path that policy's name transform gives the member, a duplicate name
SHALL show its current entry (`ArchiveMember.is_current`), and directories implied by
member paths SHALL exist. A member the policy refuses SHALL be absent, with the refusal
recorded on `fs.reader.diagnostics`, and so SHALL a member extraction does not write
because of the members before it: a name that collides by the policy's collision key
(the first member keeps it), a path under a file, a hard link to a refused member, a
symlink that loops or leads out through another link, and a symlink whose target is over
4096 bytes (`symlink()` refuses it on Linux, after the parents are made, which stay). A
member under one of the archive's own symlinks SHALL be listed where extraction writes
it, through the link, and SHALL be absent when the link leads to no directory. Paths
SHALL compare as on a case-sensitive disk, with only files and links colliding by the
policy's collision key. On Windows the tree SHALL drop a trailing dot or space from each
name segment and symlink target, and SHALL read a `\` in either as a separator, as
extraction writes them there. Behaviour that depends on a destination (`overwrite=`,
existing files, other names its file system cannot hold, a disk that folds case, a link
Windows keeps because it collapses `..` first), a link a later member makes lead out,
and `filter=` are outside the tree. A hard link to a symlink SHALL be listed as that
symlink, with its target read from the hard link's own directory, as extraction writes
it.

| Operation | Behaviour |
| --- | --- |
| `info(path)` | `name`, `size` (declared size, or `None`), `type` (`"file"`, `"directory"` or `"other"`), `mtime` (POSIX seconds) when known, and `member` (the `ArchiveMember`) |
| `ls`, `find`, `glob`, `walk` | From the tree above; no member data read |
| `open(path, "rb")` | A seekable member stream; backward seeks MAY re-decode (loud-slow-rewind) |
| A symlink that resolves to a written path | Its target text resolved among the written paths, as the destination resolves it once every member is written. Listed as that path's type with `islink: True` and `destination`; opens what is written there. A name extraction did not write is not reached, even when a member was stored under it |
| A symlink that resolves to nothing written | Listed as `"other"`; `open` raises `FileNotFoundError` |
| A path through a symlink to a directory | `ls` lists the directory's entries under the link's name, and `info` and `open` reach them (`s/f` under `s -> d` is `d/f`). `walk`, `find` and `glob` list the link and do not descend into it, as `os.walk` does |
| A hard link to a file | Listed as the file, with `islink: True`; opens its source |
| A hard link with no file listed before it as its source | Absent, as extraction does not make it; a hard link to a symlink is listed as that symlink |
| Missing path | `FileNotFoundError` |
| `open` on a directory | `IsADirectoryError` |
| Any write method, or a mode other than `"rb"` | `NotImplementedError` |
| A damaged member | archivey's own error from `read()`, unchanged |

An instance SHALL pickle as its constructor arguments and reopen the archive when
unpickled, when `fo` is a `str`, `PathLike` or `OpenFile` and the archivey arguments
pickle. A file-object `fo` SHALL raise `TypeError` on pickling, naming the reason.

#### Scenario: fsspec consumers

| Case | Expected |
| --- | --- |
| `pandas.read_csv("archivey://d/t.csv::memory://a.7z")` | Same frame as from the extracted file |
| `pyarrow.parquet.read_table` on a member through the file system | Same table as from the extracted file |
| A ZIP with members `a/../../x`, `/etc/y` and `a/b` twice, default `policy` (`STRICT`) | Tree holds `a/b` (current entry); `a/../../x` and `/etc/y` absent, each with a diagnostic |
| The same ZIP, `policy="standard"` | Tree also holds `etc/y` |
| 1 000 distinct `archivey://m::memory://a{n}.zip` URLs opened and every reference dropped | No reader stays open |
| `pickle.loads(pickle.dumps(fs))` with a URL `fo` | A working file system over the same archive |
| Two threads read two members at once | Both read their members' bytes |
| A TAR with one name 8000 components deep, listed | The tree's memory grows with the name's length, not with its square: under 32 MB |
| A symlink whose target is 60 000 `./` components | Absent, with a diagnostic, and refused before its target is walked |
| 2000 names under a link and 2000 links through it, the link's walk 2400 components long, kept or ending on a missing name or a file | The link's walk is done again only after a member makes a name it found missing, not once per path through it |
| `fs.ls("")`, then `fs.close()`, then `fs.ls("")` | `ArchiveyUsageError` |
