# Remote archives (fsspec)

**In one minute.** Two features share this page. `open_archive`, `open_stream` and
`detect_format` take an `fsspec.core.OpenFile`, and archivey then reads the archive by
range requests it plans itself, so listing a ZIP on S3 costs two requests and not a
download. And `archivey.fsspec.ArchiveyFileSystem` shows any archive as a read-only
fsspec file system, so pandas can open `archivey://data.csv::s3://bucket/set.7z`. The
first is `internal/remote.py`, the second `fsspec.py`. The guide's
[pipes and files](../guide/07-pipes-and-files.md) page shows where a remote source sits
beside the others, and [`docs/remote.md`](../../docs/remote.md) is the user's page.

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows and the rules
they link to by name are the contract. Rows also stated in `docs/remote.md` change only
together with that page. Everything else here describes how it works today and may
change.

**Reading a remote archive**

| Guarantee | Why |
| --- | --- |
| Archivey reads an `OpenFile` only as ranges of its file system: it never opens it as a file, never lists a folder, and never asks for another object. An `OpenFile` with `compression=` is the exception: fsspec decompresses it, and archivey reads that stream | The caller decides what is contacted, and pays for each request. A second cache under archivey's own would fetch bytes nobody asked for |
| **The answer is the local one.** An archive read through an `OpenFile` detects, lists and reads as the same bytes on disk do, with one exception: a `.xz` or `.lz` file whose size takes more than one look at its end (several streams or members, long padding) lists with `size` `None` | Moving an archive to a store must not change what a program sees. The exception saves one backward step per stream at every open (§3) |
| The fetched bytes one reader holds are bounded by a fixed amount, whatever the size of the archive, the number of volumes or the number of open member streams. More streams cost more requests, not more memory | A server can open an archive a user names without its memory following the archive (DR-9a) |
| `ArchiveyConfig.max_read_through` decides which gaps are read through and which start a new request; `0` fetches only what the reads need | Requests and bytes trade against each other differently on each store, so the caller sets the rate |
| A ZIP whose index fits in the last 64 KiB lists in two requests, and reading a member that fits in one fetch (8 MiB) takes one more | This is why someone passes an `OpenFile` instead of downloading. Other formats get the ceilings in §1, which are held but not promised |

**The `OpenFile` itself**

| Guarantee | Why |
| --- | --- |
| A string is a path on disk, whatever it contains. Only an `OpenFile` is fetched, and fsspec is not imported for anything else | A user's file name must not make a program fetch something |
| Its `mode` must be `"rb"`, or `ArchiveyUsageError` is raised before anything is read | An archive is bytes |
| With a `compression`, archivey opens the archive that the decompressed bytes hold, and says once in the log that this reads no ranges. A volume list and `open_stream()` refuse it | The caller asked fsspec to decompress. `open_stream()` would be handed data that is already decoded |
| `size` comes from the file system at open. `archive_name` and archivey's own messages leave out a password in the URL, and over HTTP the query too, since it can hold a signature. An I/O error of the file system reaches the caller as it is, and can name the whole URL | Names end up in logs. Changing another library's error would hide what happened |
| Closing the reader closes what archivey opened, and not the file system | The caller may use it for more |

**An object replaced while it is read**

| Guarantee | Why |
| --- | --- |
| A change archivey can see raises `SourceChangedError`, a `ReadError` that is not a `CorruptionError` | The archive is not damaged: opening it again reads the new file, so a caller retries instead of reporting a bad file |
| Once seen, the change ends every later read of that source the same way, and detection, the open and a walk over the members never end with another answer or error in its place | A half-old, half-new listing is worse than an error, and a handler for damage must not hide the cause |
| When nothing would show a replacement of the same length, the reader records `SOURCE_CHANGE_UNDETECTABLE` at open. `DiagnosticPolicy.STRICT` does not refuse on it | Silence would read as "checked". It describes the store and not the archive, and refusing would make `STRICT` useless on most object stores |
| What counts as a change: [What archivey compares](#what-archivey-compares) | Servers name one file differently, so a stricter rule would refuse unchanged files |

**Archives in several volumes**

| Guarantee | Why |
| --- | --- |
| One `OpenFile` is one file. Archivey never searches for its sibling volumes, whatever `discover_volumes` says; a list of `OpenFile` objects opens a set, checked by name as a list of paths is | Listing a remote folder may need a permission the caller lacks, may not exist (HTTP), and has no bound on its cost. The caller knows the parts |
| A lone part that needs the others raises, and the message says to pass the parts as a list | The caller learns the remedy, since archivey will not look for it |

**`ArchiveyFileSystem`**

| Guarantee | Why |
| --- | --- |
| **The tree is what `extract_all(policy=...)` writes into an empty folder**, under the same names. A member that extraction would refuse is absent, with a `MEMBER_PATH_REFUSED` diagnostic on `fs.reader.diagnostics`. The class docstring lists what is not modelled | The same archive gives one result (DR-5), and code that copies what a file system lists must not be led outside its folder |
| It is read-only: a write method or a write mode raises `NotImplementedError`. A missing path raises `FileNotFoundError`, a directory opened as a file `IsADirectoryError`, and archivey's own errors pass through unchanged | Libraries written against fsspec catch these |
| `open` gives a stream that can seek, and several members can be open and read from several threads | pyarrow seeks to a Parquet footer first, and dask reads partitions side by side |
| `info()` has `name`, `size` (`None` when not declared), `type`, `mtime` when known, and `member`; a link has `islink` and `destination`. A symlink is listed as what it reaches among the written paths, and one that reaches nothing as `"other"` | fsspec's callers branch on `type` and `size`, and `member` gives the rest without a second lookup |
| `walk`, `find` and `glob` list a symlink to a directory and do not enter it | A link can lead back above itself, and `os.walk` does the same |
| Archivey opens the archive once per instance. `close()`, the end of a `with` block, or the collection of an instance with no open streams closes the reader; `close()` never waits for another thread, and after it listing and opening raise `ArchiveyUsageError` | Opening thousands of `archivey://` URLs in one process must not keep thousands of readers |
| An instance built from a URL, a path or an `OpenFile` pickles and reopens the archive; one built from a file object raises `TypeError` when pickled | dask sends file systems to its workers |
| A string `fo` is a URL and reaches whatever protocol it names, unlike a string given to `open_archive` | That is what an fsspec protocol is for. The caller has to know, so the threat model and `docs/remote.md` say it |

### What archivey compares

- **A short answer.** A fetch that returns fewer bytes than its range, inside the size
  seen at open, is a change. One that returns more is an `OSError`: the file system
  ignores ranges, which says nothing about the object.
- **Over HTTP, the size** an answer names, against the size at open.
- **Over HTTP, the `ETag` and `Last-Modified`** of an answer, against the first ones
  from the same address. It is a change only when every one that both answers have
  differs, because mirrors give one file different `ETag` values. A weak `ETag` counts
  as the strong one.
- **Redirects.** The address is the one after redirects, without its query. The first
  answers from 32 addresses are kept, and answers from later ones are not compared. Each
  address is compared with itself, so an answer from a new address
  has nothing to be compared with. Any redirect up to the open records
  `SOURCE_CHANGE_UNDETECTABLE`.
- **On S3 (`s3fs`), the `ETag`** of every answer, against the one seen at open. An
  answer with another one is refused before its body is read. The comparison is
  archivey's own rather than an `If-Match` header, which some stores that speak S3
  ignore. A store that sends no `ETag` offers only the short answer.
- **On Google Cloud Storage (`gcsfs` 2026.7 and later), the generation**, the number the
  store gives each write. Each request names the one seen at open. In a bucket that
  keeps old versions the read then goes on from the old object, whole; elsewhere the
  store answers "not found", which is a change (or a deletion: the two look the same).
  Older `gcsfs` releases ignore the name, so there only the short answer is left.
- **The version seen at open is the store's own answer** on both, not one from a folder
  listing the file system kept. An object replaced between the listing and the open is
  not a change during the read. It costs no request more than asking for the size does,
  except where that listing would have answered.
- **Other stores**, Azure included, offer only the short answer. `adlfs` has no way to
  ask for a version or to see the one an answer came from.
- **An `OpenFile` with `compression=`** is not compared at all, and says so.

What stays undetected is an accepted risk, in
[`threat-model.md`](../threat-model.md) "A remote object replaced at the same length is
not detected".

## 1. How a fetch is chosen

`RangeSource` answers reads from windows of fetched bytes, and decides each fetch:

| Case | What is fetched |
| --- | --- |
| The first two reads of a run | What they ask for, at least 64 KiB |
| From the third read in sequence | Double the last fetch, up to 8 MiB |
| A forward gap within `max_read_through` | The gap too: the run goes on |
| A backward jump, or a longer forward one | A new run, at the minimum fetch |
| A read that ends just before a window placed by its end | The bytes before that window, doubling, so a walk toward the start fetches each byte about once |
| A new run that the end of the object would cut short | It starts earlier, so it still holds the minimum fetch |
| A span the backend or a plugin's `MemberData.ranges` names | The span, in one request up to the maximum fetch |

All sources of one reader share a 32 MiB pool. When more runs are active than fit at the
maximum fetch, the maximum shrinks; when more are active than fit at the minimum, each
further run reads exactly what it is asked for and keeps nothing. A hint changes how
bytes are fetched and never which bytes a read returns, and it does nothing on a local
source. ZIP and 7z hint the index they open, and ZIP, 7z and ISO hint each member's
span. The RAR walk is not hinted: a hint at each header cost one request per header.

The remote benchmark (`benchmarks/remote.py`) holds each case to a committed baseline of
requests and bytes. `tests/test_remote_benchmark.py` also holds every planner case to a
ceiling that follows from its format, where `F` is the maximum fetch:

| Archive | List | List and read one member |
| --- | --- | --- |
| ZIP, its index within the last 64 KiB and the member within `F` | 2 requests | 3 requests |
| 7z, solid | 2 requests | the bytes up to the member's end, plus `F` |
| TAR | the archive's size plus `F` | the same |
| Compressed TAR | the archive's size plus `F` | twice that, because a second decode starts at a restart point |

A `.xz`, `.gz` or disk image larger than the first fetch costs one more request, for its
tail. The tail of a `.xz` that is only padding is not scanned.

## 2. How the tree is built

`_Tree` places members one by one, as extraction does into an empty folder: the policy's
name transform gives the path, and only files and links claim the policy's collision
key. Paths are nodes and not strings, so a name nested thousands deep costs memory in
proportion to its length, not to its square. Each link's walk is kept and done again
only when a member makes a name it had found missing. A symlink target over 4096 bytes
is refused before it is walked. On Windows the tree drops a trailing dot or space and
reads `\` as a separator, as extraction does there.

`close()` leaves a listing another thread is building to end with the closed error. An
interrupted `close()` leaves the reader to the next one, or to collection.

## 3. Decisions

- **Archivey takes an `OpenFile`, not a URL.** A program that passes a user's file name
  to `open_archive` cannot be made to fetch something (maintainer, 2026-10-09).
- **A planner of its own on `cat_file`, not one of fsspec's caches.** Measured on eight
  archive kinds, every cache was wrong for some: the default fetched more than the whole
  file to list a TAR, and small blocks made hundreds of requests. None of them can take
  a hint. The measurements are in `design.md` of the archived `fsspec-integration`
  change.
- **Tail reads run on a remote source** (maintainer, 2026-11-08). Skipping them saved a
  request and gave another answer for the same bytes: a disk image detected as bzip2, a
  `.xz` with no size.
- **A file of several compressed streams lists without its size** (maintainer,
  2026-11-08), because finding it takes one step per stream and a file of many tiny
  streams would pay at every open. A seek still builds the index.
- **No sibling search** (maintainer, 2026-11-11). Reopen if a store gives a cheap,
  bounded way to find the parts that needs no extra permission.
- **Whole-archive passes are not batched** (maintainer, 2026-11-11). Doubling fetches
  already read a pass in few requests.
- **`cachable = False`.** fsspec's instance cache keeps every instance until it is
  cleared, so each archive opened by URL would keep its reader for the life of the
  process.
- **The tree is the extraction view, not the member list.** A list with `../x` in it, or
  with two entries that one disk name holds, invites the copy loop that writes outside
  its folder. `fs.reader` lists every member.

## 4. Verify

```bash
./scripts/test.sh tests/test_remote_source.py tests/test_remote_volumes.py \
    tests/test_http_changed_object.py tests/test_remote_benchmark.py \
    tests/test_fsspec_filesystem.py
```

The `fsspec-consumers.yml` job, a release gate, runs the file system's tests with
pandas, pyarrow and dask installed.

## 5. References

- User docs: [`docs/remote.md`](../../docs/remote.md)
- Design and measurements:
  `openspec/changes/archive/2026-11-21-fsspec-integration/design.md`
- Threat model: the two remote non-guarantees and the `archivey://` trust boundary in
  [`threat-model.md`](../threat-model.md)
- Code: `internal/remote.py` (planner, `OpenFile` handling), `internal/_http_range.py`
  (HTTP answers), `fsspec.py` (the file system)
