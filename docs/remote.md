# Remote archives

Archivey can read an archive that lives on S3, Google Cloud Storage, Azure, an HTTP server that
answers range requests, or any other store that [fsspec](https://filesystem-spec.readthedocs.io/)
reaches, without downloading it first. Listing a ZIP or a 7z archive, or reading a member of a
ZIP, then fetches little more than the bytes it needs. Reading a member of a solid archive, as
most 7z archives are, also fetches the members before it ([What reading costs](#what-reading-costs)).

```python
import fsspec
import archivey

with archivey.open_archive(fsspec.open("s3://bucket/dataset.zip", anon=True)) as archive:
    for member in archive:
        print(member.name, member.size)
    data = archive.read("labels.csv")
```

`fsspec.open(url, **options)` returns an `OpenFile`: a description of the file, with the file
system that holds it and its path, which nothing has opened yet. Pass it to `open_archive`,
`open_stream` or `detect_format` as is, without a `with` block around it. Unless the `OpenFile`
has a `compression` ([below](#what-archivey-takes-from-an-openfile)), archivey never opens it as a
file. It asks the file system for the object's size once, at open, and then reads the bytes it
needs as ranges, which most stores serve as one request each. It doesn't list the folder that
holds the file or look for other files beside it, even when the name is one that a part of a
split archive could have ([Archives in several volumes](#archives-in-several-volumes)).

Archivey doesn't depend on fsspec, and no extra installs it. The package for your store, such as
`s3fs`, `gcsfs` or `adlfs`, installs it; HTTP needs `fsspec` and `aiohttp`. The URL and its
options (a region, credentials, `anon=True`) go to `fsspec.open` as they would anywhere else. Archivey reads
them from nowhere else: a string passed to `open_archive` is always a local path, so a URL there
raises `FileNotFoundError` and fetches nothing. A program that passes file names from its users to
`open_archive` can't be made to fetch a URL.

The `archivey` command takes the same URLs in place of a path, as in
`archivey list s3://bucket/dataset.zip` ([Command line](cli.md#reading-from-a-url)).

## An archive as a file system

Archivey also adds an fsspec protocol, `archivey`, that shows the members of an archive as files.
Chained to the archive's own URL with `::`, it reaches one member, so a library that takes fsspec
URLs, such as pandas, reads straight from inside the archive:

```python
import pandas as pd

labels = pd.read_csv("archivey://data/labels.csv::s3://bucket/dataset.zip")
```

fsspec finds the protocol once archivey is installed, with no `import archivey`. The same file
system is a class you can create yourself, to list the archive or open several members from one
open:

```python
import fsspec
from archivey.fsspec import ArchiveyFileSystem

with ArchiveyFileSystem(fsspec.open("s3://bucket/dataset.zip", anon=True)) as fs:
    print(fs.find(""))                  # every file extraction would write
    with fs.open("data/labels.csv") as f:
        header = f.readline()
```

The archive can be an `OpenFile`, a URL, a local path or a binary file object, and `format`,
`password`, `config` and `on_diagnostic` are those of `open_archive`, so a chained URL's options
can carry each of them. The file system opens the archive once and reads
it as the rest of this page describes. `fs.reader` is that `ArchiveReader`, and closing the file
system, or leaving its `with` block, closes it. The file system is read-only: `fs.open` in a
write or append mode raises `NotImplementedError`, while `"r"` opens a member as text. A member
opened either way can seek.

The files listed are the ones `extract_all` would write into an empty folder, under the same
names, in all but a few edge cases. `policy=` (default `"strict"`) is the extraction policy that
decides this, and a member that extraction would refuse is left out. A member named
`../notes.txt` isn't listed under any policy, and of `Readme` and `README` only the first is
listed under `"strict"` and `"standard"`, which treat them as the same name. Each member left out
logs a warning and adds a `MEMBER_PATH_REFUSED` diagnostic to `fs.reader.diagnostics`. [What
each policy does with unusual members](extracting.md#what-each-policy-does-with-unusual-members)
says which members those are, and the [API reference](api.md#fsspec-file-system) says how
symlinks and hard links are listed and which edge cases the tree doesn't model.

??? note "Why not list every member, as `archive.members()` does?"
    A file system invites code that copies what it lists to disk by those names, with
    `fs.get` or a loop of its own. If the list held `../notes.txt`, or both `Readme` and
    `README` on a disk that doesn't tell them apart, that code would write outside its folder
    or overwrite one file with the other. Listing what extraction writes keeps those names out
    of the tree. The reader in `fs.reader` still lists every member.

Unlike `open_archive`, the file system takes a string as a URL, so it reaches whatever protocol
the string names. fsspec splits a URL at each `::`, so a member name from a user, if formatted
into an `archivey://` URL, can name another file to open as the archive, even a local one. A
name passed to `fs.open` is only a path inside the archive: `fs.open("x::file:///etc/passwd")`
raises `FileNotFoundError`.

## What reading costs

Each request to a remote store takes time before the first byte comes back, so archivey tries to
make few requests and keep each one close to what it needs. How few depends on the format,
because some formats keep an index and others have to be walked from the start
([Formats](formats.md)):

- **A ZIP is listed in two requests**: one for the start of the file, to recognise the format, and
  one for the index at its end. Reading a member is one more request, for that member's bytes.
  7z is similar.
- **A TAR has no index**, so listing it reads each member's header, which sits just before that
  member's data. With small members, archivey fetches the data in between too, in a few large
  requests, rather than one small request per header (the next section has the setting for
  this).
- **A solid archive** has to be decompressed from the start of a block to reach a member in it,
  so reading a member near its end fetches everything before it
  ([Solid archives](reading.md#solid-archives)). Compressed TARs are solid this way, but
  listing one keeps restart points, so a read after the listing fetches only from the nearest
  point before the member. A `.tar.gz` has one about every MiB of the decompressed TAR, further
  apart once the TAR passes about 800 MiB, and a `.tar.xz` written in several blocks has one per
  block. Other compressed TARs restart only where the stream starts a
  new part, and most have just one, so a read there fetches the stream again from its start.
- **A pass over every member**, with `stream_members()` or `extract_all()`, reads the archive
  from start to end. Archivey makes each request larger as the reads stay in order, up to 8 MiB,
  so a 40 MB ZIP is read in fewer than ten requests.

The fetched bytes are held in memory only until the reads move on, and never more than 32 MiB
for one reader, whatever the number of member streams open at once. Past that, more streams cost
more requests, not more memory.

Archivey learns the size at open and reads by range, so a source opened this way can seek:
`pipe=True` isn't needed, and ZIP, 7z, RAR, ISO and the other formats that need a seekable
source all work. [Choosing how to read](reading.md) applies unchanged. Reading in one pass, in
archive order, is still the cheapest way to read many members.

### Gaps between reads

`ArchiveyConfig.max_read_through` sets how far ahead a read may land and still continue the
current request, in bytes. A read at most that far past the end of the last fetch fetches the
gap too, and one further away starts a new request:

```python
ArchiveyConfig(max_read_through=1024 * 1024)  # default: read through gaps up to 1 MiB
ArchiveyConfig(max_read_through=0)            # fetch only the bytes each read needs
```

The default sits just under the point where fetching the gap costs about as much time as a new
request, on a typical object store. It matters most when listing an archive with no index. On a
40 MB TAR of 200 KB files, the default lists it in 12 requests that fetch the whole file, and
`max_read_through=0` lists it in about 200 requests that fetch 1.6 MB. A larger value suits a
store where each request is slow and bytes are cheap, and a smaller one a store that charges for
the bytes.

### Watching the requests

`on_source_read` ([Showing progress](reading.md#showing-progress)) reports a URL's requests. It is
called before each request, with `request_done` false and `request_received` 0, and after it, with
`request_done` true. Over HTTP it is also called about once per MiB while a large answer comes
in. `requests` counts the requests so far, and `request_start` and `request_end` give the range
the current one asks for:

```python
def show(progress: archivey.types.SourceProgress) -> None:
    if progress.request_done:
        print(f"request {progress.requests}: {progress.request_received} bytes")

with archivey.open_archive(fsspec.open("s3://bucket/data.zip"), on_source_read=show) as archive:
    archive.members()
```

The callback runs on your thread, so raising an exception there stops the read. Over HTTP it also
runs between two reads of an answer, which stops a slow download partway. On other stores, such as
S3, the request in progress finishes first, and the exception stops the read before the next one.
The [command-line tool](cli.md) uses the callback to show a status line.

## What archivey takes from an `OpenFile`

An `OpenFile` carries some options that change the bytes it would give if it were opened.
Archivey reads ranges straight from the file system, so it can't apply them on the way. It
refuses or works around each one rather than drop it silently:

- **`mode`** must be `"rb"`, which is fsspec's default. Any other mode raises
  `ArchiveyUsageError`, which is also a `ValueError`.
- **`compression`** set to a codec, or `"infer"` on a name that ends in a compressed extension,
  makes fsspec decompress the file as it is read. Archivey then opens the `OpenFile`, reads
  fsspec's decompressed stream instead of ranges, and logs a warning. That works, but every seek
  back decompresses again from the start. If you leave `compression` unset, archivey decompresses
  the file itself and reads it by range. A `.tar.gz` lists the same either way, while
  `data.csv.gz` opens as an archive with one member, `data.csv`
  ([Single compressed files](opening.md#single-compressed-files)). `open_stream` refuses an
  `OpenFile` with a `compression`, because it decompresses the data itself and would be handed
  bytes already decompressed. A list of volumes refuses one too.
- **`encoding`, `errors` and `newline`** have no meaning for bytes, and fsspec ignores them in
  `"rb"` mode too, so archivey ignores them.

??? note "Why not pass a file opened with `fsspec.open(...).open()` or `fs.open(path)`?"
    That works too: archivey reads it like any other binary file object, through the cache that
    file was opened with, and leaves it open when the reader closes. But its cache decides what
    each request fetches, without knowing what archivey will read next: depending on the cache,
    listing a ZIP may fetch the whole file, or make a request for each small read. Given the
    `OpenFile`, archivey knows where the index is and how far each member's data runs, and asks
    for those bytes directly.

## Archives in several volumes

A 7z or RAR archive split into several files, or a ZIP split by 7-Zip (`.zip.001`,
`.zip.002`, …), opens from a list of `OpenFile` objects, one per part, in order:

```python
parts = [fsspec.open(f"s3://bucket/backup.7z.{n:03d}") for n in (1, 2, 3)]
with archivey.open_archive(parts) as archive:
    ...
```

`fsspec.open_files("s3://bucket/backup.7z.*")` builds that list from a pattern, if the store
lets you list the folder.

Unlike a local path ([What you can open](opening.md#what-you-can-open)), a single `OpenFile`
never makes archivey look for the other parts, whatever `ArchiveyConfig.discover_volumes` says:
archivey lists no folder and asks for no other file. If the part you pass turns out to need the
others, such as `backup.7z.001` or a RAR first volume whose header says more follow, opening it
or listing its members raises an error that says to pass the parts as a list. A `.rar` or
`.exe` that is a complete archive opens as usual. With `discover_volumes=False`, a numbered part
such as `backup.7z.001` is read alone, as a local one is: the error is whatever its format
reports for a cut archive, without that advice.

??? note "Why not find the other parts, as for a local path?"
    Listing a remote folder is unreliable. On S3 it depends on a permission that reading a file
    doesn't need, and many HTTP servers have no index page, or one archivey would have to parse
    from HTML. Nothing would bound what the search costs on a large folder either, and it would
    run for every `.rar` or `.exe` opened. You know which parts there are, so a list is both
    cheaper and certain.

## RAR archives

Compressed RAR members are decoded by the `unrar` program ([RAR](formats.md#rar)), which reads a
local file. For each read, archivey fetches the member's packed bytes and writes them to a temporary
file for `unrar`, so reading one member of a large RAR archive doesn't download the rest. A pass
with `stream_members()` or `extract_all()` copies several small members at a time. A solid RAR
archive needs the members before the one read, as in any solid archive. The [RAR
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/rar.md) say
what each temporary file holds.

`SpoolLimits.max_bytes` (default 1 GiB) caps each copy. With `unrar` 7.00 or later, a member that
doesn't fit is written a piece at a time instead, so it still reads. With an older `unrar`, a member
whose packed bytes pass the limit, or in a solid archive the part of the stream up to that member,
raises `ResourceLimitError`, and raising the limit lets archivey read it.

## If the remote file changes

An object can be replaced while archivey reads it, such as a file uploaded again under the same
name in the middle of a long extraction. Later requests then return bytes of another file, while
archivey still reads them as the archive it opened.

If the new file is shorter, a request past its end comes back short, and archivey raises
`SourceChangedError`, a `ReadError`. It isn't damage, so it isn't a `CorruptionError`: opening the
archive again reads the new file. Over HTTP, an answer that names the file's size and names a size
other than the one seen at open raises `SourceChangedError` too, so a longer file is usually caught
there. Most HTTP servers also send an `ETag` or a `Last-Modified` header with each answer. When both
differ from the first ones, or the only one sent does, archivey raises `SourceChangedError`, so it
catches a new file of the same length too. If the server redirects to another address, archivey may
have nothing to compare, and a new file can be missed. On Amazon S3 (`s3fs`) and Google Cloud
Storage (`gcsfs` 2026.7 or later), archivey notes the file's version when it opens it and checks
every request against it, so a new file raises `SourceChangedError` whatever its length, except that
a Cloud Storage bucket that keeps old versions goes on serving the one you opened. Without those
headers, and on other stores, nothing in the requests shows a new file of the same length, and on
other stores neither does a longer one. Members with a checksum are still checked as they're read,
so changed bytes there most often raise `CorruptionError`, but bytes with no checksum, such as an
index, may be read from the new file with no error.

Archivey says at open that it can't tell, with the diagnostic `SOURCE_CHANGE_UNDETECTABLE`. Its
context names the store's protocol and why the reads aren't guarded. It is advisory: it describes
how the archive arrives, not the archive, so `DiagnosticPolicy.STRICT` doesn't turn it into an error
([Diagnostics](errors-and-diagnostics.md#diagnostics)). If you need the guarantee, read from a
store or a URL that can't change under you, such as an object version, or copy the file before
opening it.

## Credentials in URLs

A URL can carry a secret: a `user:password@` part, or the signature in the query of a signed
HTTP URL. Wherever archivey turns the URL into text itself, in the archive's name, its own error
messages, the `SOURCE_CHANGE_UNDETECTABLE` diagnostic and its log warnings, it removes the
`user:password@` part and, for `http` and `https`, the query and the fragment. For other
protocols the query stays, because there a `?` can be part of the object's name, as in an S3 key.
The requests still use the URL as given.

Errors that fsspec, or the library behind it such as `aiohttp`, raise themselves pass through
archivey unchanged, so a missing object's `FileNotFoundError` or an HTTP 401 can carry the full
URL, credentials included. Don't log those errors as they are. Remove the credentials first, or
keep them out of the URL by passing them as options to `fsspec.open`, where your store's library
accepts them.

When the store itself can't be read by range, the error is archivey's own and a plain `OSError`,
not an `ArchiveyError`: a file system that gives no size for the file, one that answers a range
request with more bytes than were asked for, or one that keeps answering with fewer.
