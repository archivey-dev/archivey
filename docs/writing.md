# Creating archives

`archivey.writing` creates ZIP, 7z and TAR archives, converts other archives into them, and
compresses single files. It's experimental: any release may change it.

## Packing files and folders

```python
from archivey.writing import create_archive

with create_archive("backup.tar.gz") as archive:
    archive.add_path("docs")
    archive.add_path("notes.txt", name="old/notes.txt")
```

`add_path` adds a file, or a folder with everything in it. The name in the archive is the last part
of the path unless you give `name`, and `name=""` puts a folder's contents at the top of the
archive. A symlink is stored as a link, not followed.

`filter` gets each member before it's added. It returns the member, a changed copy, or `None` to
leave it out. When it leaves out a folder, nothing inside the folder is read:

```python
def keep(member):
    if member.name.endswith(("/.git/", ".pyc")):
        return None
    return member

with create_archive("project.zip") as archive:
    archive.add_path("project", filter=keep)
```

A file that can't be read stops the call with its error. With `on_problem="continue"` the file is
left out and [reported](#what-was-left-out) instead. If a file gets shorter while it's being read,
the archive can't be finished, whichever you choose. If it grows, as a log does, the archive holds
the size it had when the folder was listed, and that is reported too.

## Adding data from your code

```python
with create_archive("report.zip") as archive:
    archive.add_bytes("summary.txt", b"All good\n")
    with open("data.bin", "rb") as f:
        archive.add_stream("data.bin", f)
```

A TAR stores each file's size before its data, so for a TAR `add_stream` also needs `size`. A ZIP
or a 7z doesn't need it.

Folders, links, and files with an owner or several times go through `add_member`, which takes an
[`ArchiveMember`][archivey.ArchiveMember]:

```python
from archivey import ArchiveMember, MemberType

with create_archive("links.tar") as archive:
    archive.add_bytes("v2/app", b"...")
    archive.add_member(
        ArchiveMember(type=MemberType.SYMLINK, name="current", link_target="v2")
    )
```

A TAR stores each file's user and group from disk, so one you publish shows your login name.
`archive.add_path("project", owners=False)` leaves them out. A 7z has no place for them.

Names use `/` on every system. An absolute name, a name with a `..` part, or one that is already in
the archive raises `ArchiveyUsageError`.

## Converting an archive

```python
import archivey

with (
    archivey.open_archive("old.7z") as reader,
    create_archive("new.tar.zst") as archive,
):
    archive.add_members(reader)
```

`add_members` takes any archive archivey can read, except a ZIP opened with `open_pipe`, unless it
was opened with `allow_temp_copy=True`. It takes `members` and `filter`, which work as in
[`extract_all`](extracting.md#extracting-all-or-some-members). Names are kept exactly as they are.
An unsafe or repeated one is [reported](#what-was-left-out).

`on_problem="continue"` leaves out a member that can't be read, as it does for a file. Damage in a
member of more than 1 MiB shows only after part of it was written, and then the new archive can't be
finished. To convert the rest of a damaged archive, read it once first, and then write the members
that could be read whole:

```python
from archivey.config import ArchiveyConfig, SalvageLimits
from archivey.exceptions import ArchiveyError, CorruptionError

whole = set()
with archivey.open_archive("damaged.zip", config=ArchiveyConfig(salvage=SalvageLimits())) as reader:
    try:
        for member, stream in reader.stream_members():
            try:
                while stream is not None and stream.read(1 << 20):
                    pass
            except ArchiveyError as error:
                print(f"left out {member.name}: {error}")
            else:
                whole.add(member.member_id)
    except CorruptionError as error:
        print(error)  # the damage, after every member that salvage found
    with create_archive("rescued.tar.gz") as archive:
        try:
            archive.add_members(
                reader,
                members=lambda member: member.member_id in whole,
                on_problem="continue",
            )
        except CorruptionError:
            pass  # the same damage again
```

In a `.tar.gz`, or any archive compressed as a whole, a member past the damage can be read to its
end and still have wrong contents. `archivey convert --salvage` also leaves those out
([command line](cli.md#making-a-new-archive-from-a-damaged-one)).

If the new archive replaces the one you read, with `overwrite="replace"`, a member that can't be
read or that the new format can't hold always stops the call, whatever `on_problem` says: leaving it
out would lose its only copy. What `members` or `filter` leaves out is up to you. An archive opened
with `salvage` in its config can't be written over at all, because salvage can miss data. Neither
can one that seems cut short or that holds data it does not list. For a nested archive, both rules
hold for the archives around it too. After any error of such a call the new archive can't be
finished: closing it, or leaving the `with` block, raises `ArchiveyUsageError`, and the old archive
stays as it was.

If the archive is cut short or its list of members is damaged, `add_members` raises, whatever
`on_problem` says. Let that error leave the `with` block, so that no shorter archive is left behind.
Only with `salvage` and `on_problem="continue"`, as above, does it first add all that can be found.

It stops with `ResourceLimitError` once the members hold more than 2 GiB together, as `extract_all`
does. For a larger archive from a source you trust, give a higher limit:

```python
from archivey.config import ExtractionLimits

archive.add_members(reader, limits=ExtractionLimits(max_extracted_bytes=50 * 2**30))
```

## Formats and compression

The format comes from the file name, or from the second argument, which a stream needs:

| Format | Names | Compression |
|---|---|---|
| ZIP | `.zip` | `compression=` is `"deflate"` (default), `"stored"`, `"bzip2"`, `"lzma"` or `"zstd"`, for the whole archive or for one member. Older tools read only the first two |
| 7z | `.7z` | `compression=` is `"lzma2"` (default) or `"stored"`, for the whole archive or for one member |
| TAR | `.tar`, `.tar.gz`, `.tar.bz2`, `.tar.xz`, `.tar.zst` | Part of the format |

`level` is `"fast"`, `"default"`, `"max"` or the method's own number.

A 7z is about as small as a `.tar.xz`, because it too compresses files together, and its members can
be listed without reading the whole file. It does so in blocks: to read one file, a tool first
decompresses what comes before it in its block. A block holds up to 32 MiB at the default level, and
`block_size` changes that: smaller blocks make reading one file faster, and the archive larger. A
file with another `compression` or `level` than the one before it starts a new block. So does one
from `add_stream` without `size`, because it may not fit in the current block. A stored file is
always on its own. Use `"stored"` for files that don't compress, such as photos or videos:

```python
with create_archive("album.7z", block_size=4 * 2**20) as archive:
    archive.add_bytes("notes.txt", b"Summer\n")
    with open("photo.jpg", "rb") as photo:
        archive.add_stream("photo.jpg", photo, compression="stored")
```

The last step of writing a 7z is to fill in its first bytes. That works at a path, or in a stream
that can seek, such as a file you opened with `"wb"`. A pipe can't, so it raises
`StreamNotSeekableError` before anything is written. Python's `GzipFile` says it can seek but
can't go back: it raises the same error, after the first 32 bytes are written.

`reproducible=True` gives the same bytes for the same files on another machine. Every member gets
one fixed time, no owner and plain permissions. A different version of the compression library can
still change the bytes.

## If something goes wrong

At a path, the archive is written to a temporary file next to it, and appears only when the `with`
block ends normally. If an exception leaves the block, the temporary file is removed, and what was
at the path before is still there. An archive that already exists is replaced only with
`overwrite="replace"`.

A stream can't be taken back, so there archivey ends the output in a way that makes tools refuse it,
rather than leaving an archive that looks complete with members missing. That works as long as the
stream still accepts data.

## What was left out

Some things don't fit in every format, such as a hard link in a ZIP or a 7z, or a socket in a TAR.
Archivey writes what it can and records the rest in `archive.diagnostics`:

```python
with create_archive("home.zip") as archive:
    archive.add_path("home", on_problem="continue")

for diagnostic in archive.diagnostics.retained:
    print(diagnostic.message)
```

| Code | What it says |
|---|---|
| `MEMBER_NOT_WRITTEN` | A member isn't in the archive: it couldn't be read, or the format can't hold it |
| `MEMBER_SOURCE_GREW` | A file grew after it was listed, and only its first part is in the archive |
| `MEMBER_METADATA_DROPPED` | A member's data is there, but some of its details aren't |
| `MEMBER_NAME_UNSAFE` | A converted member kept an absolute name, or one with a `..` part. Here a `\` counts as a separator, as it does on Windows |
| `MEMBER_NAME_DUPLICATE` | A converted member has a name that is already in the archive |

A 7z holds no owners. That's reported once, for the first member that has one. Where a member has
both a creation time and a `ctime`, only the first is stored, without a report. It can't hold a name
with a `\` in it either, because tools would read that as a folder, so such a member is an error.

A ZIP loses two more details, which aren't reported because nearly every file has them: the names of
a file's owner, where it keeps the numbers, and `ctime`, which no tool can restore. `add_path`
stores neither `ctime` nor the time a file was last read, in any format.

To refuse any of them instead, pass a config whose
[policy](errors-and-diagnostics.md) raises on it:

```python
from archivey import ArchiveyConfig
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy

lossless = ArchiveyConfig(
    diagnostic_policy=DiagnosticPolicy(raise_on={DiagnosticCode.MEMBER_METADATA_DROPPED})
)
with create_archive("exact.tar", config=lossless) as archive:
    archive.add_path("docs")
```

## Compressing a single file

`create_stream` returns a stream that compresses what you write to it, as gzip, bzip2, xz or zstd:

```python
import shutil
from archivey.writing import create_stream

with open("log.txt", "rb") as source, create_stream("log.txt.gz") as out:
    shutil.copyfileobj(source, out)
```

A compressed file normally has to be read from its start to reach something in the middle. With
`block_size`, the data is compressed in separate blocks, and a reader that supports it can start at
the one it needs. Any tool still reads the file as usual. Smaller blocks make jumps cheaper and the
file larger. bzip2 doesn't take it, because it always compresses in blocks:

```python
with create_stream("log.txt.zst", block_size=2**20) as out:
    ...
```

`create_archive` takes `block_size` for a compressed TAR. It helps when you read several members of
a TAR you have already listed. The listing itself still reads the whole file.

## What it can't write yet

Archivey doesn't write RAR or ISO archives, encrypt anything, or add to an archive that already
exists.
