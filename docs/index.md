# Archivey

Opening an archive in Python should be boring. Archivey lists, reads and extracts archives with one
simple API, whatever the format: ZIP, TAR, 7z, RAR, ISO, SquashFS, CPIO, ar, RPM, makeself, CAB,
XAR, macOS installer packages and disk images (`.dmg`), LHA, ARJ, Zoo and single compressed files.
By default, extraction refuses anything unsafe in the archive.

The [cheat sheet](cheat-sheet.md) has the main calls on one page, with the zipfile and tarfile
equivalents. [Why archivey](philosophy.md) says what it's for. Coding agents can read these docs as
Markdown, starting from [llms.txt](https://archivey-dev.github.io/archivey/llms.txt), or all in one
file from [llms-full.txt](https://archivey-dev.github.io/archivey/llms-full.txt).

## Install

Install the `archivey` package from PyPI with your usual tool (e.g. `uv add "archivey[recommended]"`
or `pip install "archivey[recommended]"`). Without `recommended`, archivey has no dependencies and
reads ZIP, TAR, 7z with its common compression methods, and the single compressed files
the standard library handles, such as gzip, bzip2 and xz. The extra adds ISO, RPM
and the other formats above that aren't in this list, lz4, Brotli, zstd on Python
3.13 and older, the rarer compression methods in 7z and ZIP, and AES decryption, which most
encrypted 7z and ZIP archives need.

RAR archives can be listed, and files stored in them without compression read, with nothing else
installed. To read compressed files, you also need RARLAB's `unrar` or `rar`, 6.0 or later, or
`unar` 1.10 or later, which handles fewer RAR archives. [Install](install.md) has the details.

## Open and list

```python
import archivey

with archivey.open_archive("photos.zip") as archive:
    for member in archive:
        print(member.name, member.size)
```

`open_archive` identifies the format from the file's contents, so the same code opens a `.7z`
or a `.tar.gz`. Each entry in the archive, whether a file, a directory or a link, is a
*member*, as in `zipfile` and `tarfile`. [`ArchiveMember`][archivey.ArchiveMember]
lists everything a member carries. [Opening an archive](opening.md) covers passwords, formats
and name encodings.

## Read a member

```python
with archivey.open_archive("photos.zip") as archive:
    data = archive.read("holiday/beach.jpg")
```

`read` returns the whole member as bytes. For a large member, `open` gives you a file object
to read in pieces:

```python
import shutil

with archivey.open_archive("photos.zip") as archive:
    with archive.open("holiday/video.mp4") as stream, open("video.mp4", "wb") as out:
        shutil.copyfileobj(stream, out)
```

`archive.get(name)` gives you the member with that name, or `None`.

`open` and `read` follow a link to another member of the archive and give you that member's
contents. They never follow it outside the archive: a link whose target isn't a member, such as one
pointing to `/etc/passwd` or to a file the archive doesn't hold, raises `LinkTargetNotFoundError`. A
directory has no contents to read, so they raise `ArchiveyUsageError`.

On some archives, reading a member means first decompressing the members stored before it, so
reading them out of order gets slow. [Solid archives](reading.md#solid-archives) explains when this
happens. The next section shows how to avoid it by reading them all in one pass.

## Read everything in one pass

```python
import hashlib

with archivey.open_archive("backup.tar.gz") as archive:
    for member, stream in archive.stream_members():
        if not member.is_file or stream is None:
            continue  # a directory or a link
        digest = hashlib.file_digest(stream, "sha256")  # reads in pieces
        print(member.name, digest.hexdigest())
```

`stream_members` goes through the archive in the order it is stored and gives you each member
with a stream of its contents. It reads each member once, so it is never slower than reading
them by name, and on some archives it is much faster. Directories and links come with `None` in
place of a stream, and each stream works only until the loop moves on. A directory entry that
hides data in the archive is the exception: it can come with a stream of those bytes, which is
why the loop tests `member.is_file`.

A member from the loop can still change: archivey updates it once it has read further, for example
when a later member with the same name replaces it. Wait for the end of the loop before you rely on
`member.is_current`. [Reading once](reading.md#reading-once) has the details.

## Extract

```python
with archivey.open_archive("download.zip") as archive:
    try:
        archive.extract_all("out/")
    except archivey.exceptions.FilterRejectionError as e:
        assert e.report is not None  # always set on the end-of-call error
        for result in e.report:
            if result.status is archivey.types.ExtractionStatus.BLOCKED:
                print("refused:", result.member.name, result.error)
```

`extract_all` writes every member under `out/`. By default it refuses anything that would land
outside that folder, such as `../` paths, absolute paths or links pointing out of it, and it
stops archives that expand to far more data than they hold. A refused member isn't written, and
the rest still extracts. Then the call raises `FilterRejectionError`, whose `report` lists what
was refused. Pass `on_problem="continue"` to get the report back without raising, or
`on_problem="stop"` to raise at the first one instead. [Extracting](extracting.md)
lists every protection and how to relax them for archives you trust, and also shows how to
extract only some files. [Security](security.md) covers what archivey relies on and where its
guarantees stop.

## When something goes wrong

Problems with the archive raise a subclass of `ArchiveyError`: `CorruptionError` for damaged
data, `EncryptionError` for a missing or wrong password, `PackageNotInstalledError` when a
format needs the extra. Archivey raises these the same way for every format, including where
the underlying library would stop quietly and hand back short data.
[Errors](errors-and-diagnostics.md) has the full list.

If archivey reads, lists or extracts an archive wrongly, please
[open a bug report](https://github.com/archivey-dev/archivey/issues/new/choose).

## From the command line

With [uv](https://docs.astral.sh/uv/), you can check an archive without installing anything for
good:

```bash
uvx archivey-cli photos.zip                  # list the members
uvx archivey-cli test photos.zip             # read everything and verify the checksums
uvx archivey-cli extract photos.zip -d out   # extract safely into out/
```

[Command line](cli.md) lists everything it can do.

## Building on archivey

Archivey can be the part of a larger tool that reads archives: `archivey list --json` serves scripts
in any language, and [fsspec](remote.md) users can open an archive's members as files. If archivey
doesn't know a format, a package can [add it](adding-a-format.md). That interface is experimental.

## What archivey doesn't do

- **Change an existing archive.** Archivey can't add, remove or replace members in one. It can
  [create ZIP and TAR archives and convert others into them](writing.md), which is experimental.
- **Check signatures.** Signed RPM, Debian and macOS installer packages, and code-signed Windows
  programs, are read without checking the signature. Use `rpm -K`, `debsig-verify`,
  `pkgutil --check-signature` or `signtool verify` for that.
- **Offer an async API.** The API is synchronous, and an async one is not planned before 1.0. In
  async code, run archivey calls in a worker thread, for example with `asyncio.to_thread`.
