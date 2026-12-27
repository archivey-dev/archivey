# Recipes

Each recipe on this page is a complete script for one common job. The first group is for data
pipelines that download and unpack datasets. The second is for servers that check archives
uploaded by users. The pages they link to explain the options in full.

## Data pipelines

### Download a dataset and extract it

This replaces `tarfile.extractall`, `shutil.unpack_archive` and helpers such as torchvision's
`download_and_extract_archive`:

```python
import hashlib
import shutil
import urllib.request

import archivey

URL = "https://example.com/dataset.tar.gz"
# The checksum published with the dataset
SHA256 = "0000000000000000000000000000000000000000000000000000000000000000"

with urllib.request.urlopen(URL) as response, open("dataset.tar.gz", "wb") as f:
    shutil.copyfileobj(response, f)

with open("dataset.tar.gz", "rb") as f:
    if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
        raise RuntimeError("dataset.tar.gz does not match its published checksum")

with archivey.open_archive("dataset.tar.gz") as archive:
    report = archive.extract_all(
        "data/",
        overwrite="replace",
        on_problem="stop",
    )

extracted = [r for r in report if r.status is archivey.types.ExtractionStatus.EXTRACTED]
print(len(extracted), "members extracted")
```

The same code works for a ZIP, 7z or RAR download, because `open_archive` identifies the format
from the file's contents. `overwrite="replace"` lets the script run again over an earlier run's
files. Without it, the first file that's already there stops the extraction. With
`on_problem="stop"`, a member that would land outside `data/`, such as `../evil.txt`, or a damaged
one, stops the extraction with an exception. Without it, that member is skipped, the rest are
extracted, and the call then raises its error, whose `report` lists the member as
`ExtractionStatus.BLOCKED` or `FAILED`. [Extracting](extracting.md#options) explains both options.

By default, an extraction raises `ResourceLimitError` once it has written 2 GiB or 262,144 entries,
or when data expands more than 800 times. A sparse TAR member, such as a disk image, can expand
that much on its own, and so can a large zero-filled file in any format. Reading a member raises it
past 800 times too, and listing an archive raises it past 262,144 members, past 64 MiB of text kept
for names, comments and link targets, or when a compressed tar expands more than 800 times. A larger
dataset from a source you trust needs higher limits:

```python
import archivey

config = archivey.ArchiveyConfig(
    listing_limits=archivey.config.ListingLimits.UNLIMITED,
    decoder_limits=archivey.config.DecoderLimits(max_ratio=None),
)

with archivey.open_archive("dataset.tar.gz", config=config) as archive:
    archive.extract_all("data/", limits=archivey.config.ExtractionLimits.UNLIMITED)
```

`ExtractionLimits.UNLIMITED` turns off the byte and entry caps of extraction,
`DecoderLimits(max_ratio=None)` the expansion check for reads, listing and extraction, and
`ListingLimits.UNLIMITED` all three listing limits. Listing still costs about 1.5 KiB of memory per
member. To keep some protection, raise single fields instead, such as
`ListingLimits(max_members=5_000_000, max_metadata_bytes=2**30)`, which keeps the 4 GiB cap on what
a listing decodes.
[Hardening](security.md#hardening) lists each limit with its default and what it costs.

### Extract while downloading

An HTTP response can't seek, so it opens with `pipe=True`. Nothing is saved apart from the
extracted files:

```python
import urllib.request

import archivey

URL = "https://example.com/dataset.tar.gz"

with urllib.request.urlopen(URL) as response:
    with archivey.open_archive(response, pipe=True) as archive:
        archive.extract_all("data/", overwrite="replace")
```

This works for TAR, ZIP, cpio, ar, deb, RPM and makeself archives and single compressed files. A RAR
archive in one volume works too when RARLAB `unrar` 7.00 or later is installed. 7z, ISO, SquashFS,
DMG, CAB, XAR, LHA and ARJ archives and macOS installer packages need a source that can seek, so for
them `open_archive` raises `StreamNotSeekableError`, and the download needs to be saved first, as in
the previous recipe.

If the download stops partway, the call raises `TruncatedError` or another `CorruptionError`. From
a TAR, the members written before then stay in `data/`. A ZIP keeps its index at the end, so its
members are put in place only once the whole download has arrived, and a download that stops
earlier leaves nothing in `data/`. [Reading from a pipe](reading.md#reading-from-a-pipe) has the
details.

### Read members without extracting

A member stream is a binary file object, so `json`, `csv` and most other readers take it as is:

```python
import csv
import io
import json

import archivey

with archivey.open_archive("dataset.zip") as archive:
    with archive.open("data/meta.json") as stream:
        meta = json.load(stream)
    with archive.open("data/train.csv") as stream:
        text = io.TextIOWrapper(stream, encoding="utf-8", newline="")
        rows = list(csv.DictReader(text))

print(meta, len(rows))
```

If you use pandas, `read_csv` takes the stream the same way:

```python
import archivey
import pandas as pd

with archivey.open_archive("dataset.zip") as archive:
    with archive.open("data/train.csv") as stream:
        df = pd.read_csv(stream)

print(df.shape)
```

Member streams don't seek by default. A reader that needs to seek, such as one for Parquet files,
needs `seekable_members=True` ([Seeking inside a member](reading.md#seeking-inside-a-member)). On
a solid 7z archive or a `.tar.bz2`, opening members one by one decompresses the data before each of
them again. On a `.tar.gz` it goes back only to a restart point near each member
([Solid archives](reading.md#solid-archives)). The next recipe avoids both.

### Read every member of a large archive once

```python
import csv
import io

import archivey


def is_csv(member):
    return member.name.endswith(".csv")


row_counts = {}
with archivey.open_archive("dataset.tar.gz", streaming=True) as archive:
    for member, stream in archive.stream_members(is_csv):
        if not member.is_file or stream is None:
            continue
        text = io.TextIOWrapper(stream, encoding="utf-8", newline="")
        row_counts[member.name] = sum(1 for _ in csv.reader(text))

print(row_counts)
```

`stream_members` decompresses the archive once, from start to end, and gives you each member with
a stream of its contents. The function passed to it chooses the members, and the others are skipped
without being handed to you. Each stream works only until the loop moves on. With `pipe=True` in
place of `streaming=True`, the same loop also reads from an HTTP response, as in [Extract while
downloading](#extract-while-downloading), but a ZIP member's type can still change after the loop
hands it to you: the next recipe checks it after the loop. [Read everything in one
pass](index.md#read-everything-in-one-pass) explains the loop.

### Hash an archive from a pipe

```python
import hashlib
import sys

import archivey

hashes = {}
with archivey.open_archive(sys.stdin.buffer, pipe=True) as archive:
    for member, stream in archive.stream_members():
        if stream is None:
            continue
        digest = hashlib.sha256()
        while chunk := stream.read(2**20):
            digest.update(chunk)
        hashes[id(member)] = digest.hexdigest()
    report = archive.members_report()
    report.raise_for_failure()

for member in report.members:
    if member.is_file and member.is_current:
        digest = hashes.get(id(member))
        if digest is None:
            print("not hashed:", member.name, file=sys.stderr)
            continue
        print(digest, member.name)
```

The loop hashes every member that has a stream, and the listing after it decides which hashes to
keep. A ZIP from a pipe gives you each member with what the short header in front of it says, so a
symlink looks like a file until the loop reaches the index at the end of the archive
([Reading from a pipe](reading.md#reading-from-a-pipe)). `members_report()` after the loop returns
the settled listing, and the same member objects the loop gave you, now updated. Checking
`is_file` there skips the symlinks, and `is_current` skips an earlier copy of a name that a later
member replaces. A member the index doesn't list is left out of `report.members` too, so its hash
is never printed. A crafted ZIP can also hand over a member as a directory, with no data, and then
list it as a file in the index: the script names it on stderr instead of printing a hash.
`raise_for_failure()` raises if the archive was cut off or damaged, so the
script doesn't print a partial list as if it were the whole archive.

## Checking uploaded archives

An archive uploaded by a user can be built to harm the server that opens it. The recipes in this
group read uploads with lower limits than the defaults, run decoders in child processes, and treat
anything unusual as a reason to refuse the upload. [Security](security.md) explains what archivey
protects against and where that stops.

### List, hash and test an upload

```python
import hashlib

import archivey

CONFIG = archivey.ArchiveyConfig.UNTRUSTED
MAX_TOTAL_BYTES = 1 * 2**30


class UploadTooLarge(Exception):
    pass


def scan_upload(path):
    entries = []
    total = 0
    with archivey.open_archive(path, streaming=True, config=CONFIG) as archive:
        for member, stream in archive.stream_members():
            sha256 = None
            if member.is_file and stream is not None:
                digest = hashlib.sha256()
                while chunk := stream.read(2**20):
                    total += len(chunk)
                    if total > MAX_TOTAL_BYTES:
                        raise UploadTooLarge(path)
                    digest.update(chunk)
                sha256 = digest.hexdigest()
            entries.append((member.name, member.type.value, member.size, sha256))
    return entries


for entry in scan_upload("upload.zip"):
    print(entry)
```

Reading each member to its end also tests it: where the format stores a checksum, the read that
reaches the end raises if the data is damaged. No password is given, so an encrypted member raises
`EncryptionError`.

`ArchiveyConfig.UNTRUSTED` holds the settings for files you didn't make. Each one does one job:

- `formats=FormatPolicy.COMMON` opens only the formats people commonly upload, so the code that
  runs on an upload is the code most used and tested.
- `listing_limits` caps how many members the archive may list (10,000), how much text their names,
  comments and link targets may take (4 MiB), and how much a listing may decode before you read
  anything.
- `decoder_limits` caps the memory the archive can ask a decoder for (256 MiB, enough for every
  7-Zip preset) and the password-hashing work it can ask for (2^24 rounds). Lower them to what one
  upload may use on your server.
- `extraction_limits` caps what one `extract_all` writes: 500 MiB and 10,000 entries.
- `ProcessIsolation.NATIVE_DECODERS` runs every native decoder, such as zlib, bz2 and lzma, in a
  child process, so a crash in one raises `CorruptionError` for that member instead of ending your
  server. AES decryption and checksums still run in your process. Reading a large stream is about
  1.05 to 6 times slower depending on the compression, and each member with its own decoder adds
  about 1 ms (2 ms for PPMd), which is most of the cost for an archive of many small members
  ([Decoders in a child process](security.md#decoders-in-a-child-process)).
- `DiagnosticPolicy.STRICT` raises `DiagnosticRaisedError` when the archive itself is unusual, such
  as a name that displays as a different one, bytes after the end of the archive, or a TAR that ends
  without its end marker
  ([Raising or quieting a diagnostic](errors-and-diagnostics.md#raising-or-quieting-a-diagnostic)).
- `use_rapidgzip="off"` decodes gzip and bzip2 with the standard library, so the result does not
  depend on the machine ([The same result everywhere](reading.md#the-same-result-everywhere)).

To change one of them, start from the preset:
`dataclasses.replace(archivey.ArchiveyConfig.UNTRUSTED, decoder_limits=...)`.

The preset guards against what is in the archive, not against other users of your machine. RAR
data may go to `unar`, which receives the password on its command line, where other users of the
machine can see it. On a shared machine, also pass
`format_options=[RarOptions(decompressor=RarDecompressor.UNRAR)]`, both from `archivey.config`
([Hardening](security.md#hardening)).

`max_extracted_bytes` and `max_entries` cover only what `extract_all` writes, so a loop that reads
member data keeps its own count of bytes. `max_ratio` holds the reads too, so a member that expands
past it raises `ResourceLimitError` from the read.
[Where the guarantees stop](security.md#where-the-guarantees-stop) says which limits apply to a
read, and [Hardening](security.md#hardening) lists every limit.

### Refuse an upload with a reason

Every problem with the archive raises a subclass of `ArchiveyError`. A server can turn each one into
a reason for the user. `CONFIG` and the byte count are the ones from the previous recipe:

```python
import zipfile

import archivey

CONFIG = archivey.ArchiveyConfig.UNTRUSTED
MAX_TOTAL_BYTES = 1 * 2**30


class UploadTooLarge(Exception):
    pass


def check_upload(path):
    total = 0
    try:
        with archivey.open_archive(path, streaming=True, config=CONFIG) as archive:
            for member, stream in archive.stream_members():
                if stream is not None:
                    while chunk := stream.read(2**20):
                        total += len(chunk)
                        if total > MAX_TOTAL_BYTES:
                            raise UploadTooLarge(path)
    except UploadTooLarge:
        return "the archive is too large"
    except archivey.FormatDetectionError:
        return "not an archive"
    except archivey.EncryptionError:
        return "encrypted archives are not accepted"
    except archivey.CorruptionError:
        return "the archive is damaged"
    except archivey.exceptions.ResourceUnavailableError:
        return "the server is short of memory; try again later"
    except archivey.ResourceLimitError:
        return "the archive is too large"
    except archivey.exceptions.DiagnosticRaisedError as e:
        return f"the archive looks unusual ({e.diagnostic.code.value})"
    except archivey.UnsupportedFeatureError:
        return "the archive uses a feature that is not supported"
    except archivey.ArchiveyError:
        return "the archive could not be read"
    return "accepted"


with zipfile.ZipFile("upload.zip", "w") as zf:
    zf.writestr("report.txt", "hello")
print(check_upload("upload.zip"))

with open("damaged.zip", "wb") as f:
    f.write(open("upload.zip", "rb").read()[:-30])
print(check_upload("damaged.zip"))
```

What each exception means for an upload:

- **`FormatDetectionError`**: the file isn't in a format archivey reads.
- **`EncryptionError`**: a member needs a password. 7z archives and old ZIP encryption can't tell
  damage from a wrong password, so damage in an encrypted member raises this too.
- **`CorruptionError`**, with its subclass `TruncatedError`: the data is damaged or ends early.
- **`ResourceLimitError`**: the archive went over a limit. Its subclass `ResourceUnavailableError`
  means the machine ran short instead: a decoder's child process was killed from outside, most
  often by the out-of-memory killer, or no child process could start. Retrying with more memory
  may work; raising a limit won't.
- **`DiagnosticRaisedError`**: `DiagnosticPolicy.STRICT` raised a diagnostic. `e.diagnostic.code`
  says which one.
- **`UnsupportedFeatureError`**: the format is recognized, but the archive uses something archivey
  can't handle, such as an unknown compression method. A damaged header can look like this.
- **`PackageNotInstalledError`**: reading the archive needs an optional package or program that
  your server doesn't have, such as `unrar`. That's worth logging as your problem, not the user's.

Some errors aren't about the archive, so `except archivey.ArchiveyError` doesn't catch them.
`ArchiveyUsageError` means a mistake in the calling code, `OSError` a problem with your own disk,
and `MemoryError` that your process ran out of memory. Any other exception type from inside archivey
is a bug. [Errors and diagnostics](errors-and-diagnostics.md#exceptions) has the full hierarchy.

### Stop a scan that takes too long

The limits cap bytes, entries and password-hashing work, not time. For a hard time limit, run the
scan in a worker process and kill it when the time runs out:

```python
import multiprocessing
import zipfile

import archivey

CONFIG = archivey.ArchiveyConfig.UNTRUSTED


def list_upload(path):
    with archivey.open_archive(path, streaming=True, config=CONFIG) as archive:
        return [member.name for member in archive]


def list_with_timeout(path, seconds):
    with multiprocessing.get_context("spawn").Pool(1) as pool:
        return pool.apply_async(list_upload, (path,)).get(timeout=seconds)


if __name__ == "__main__":
    with zipfile.ZipFile("upload.zip", "w") as zf:
        zf.writestr("report.txt", "hello")
    try:
        print(list_with_timeout("upload.zip", 30))
    except multiprocessing.TimeoutError:
        print("the scan took too long")
```

Leaving the `with` block terminates the worker, also when the time ran out in the middle of a
decoder. An `ArchiveyError` raised in the worker reaches the caller with its details, since
archivey's exceptions can be pickled. The worker can be any function, such as `scan_upload` from
the first recipe in this group, as long as it's defined at the top level of a module.

If you only need to know whether the archive passed, and not data from it, the command line in a
subprocess with a timeout is simpler. [Where the guarantees stop](security.md#where-the-guarantees-stop)
shows it.

### Extract an upload

Extract into a private staging folder next to the destination, and move it into place only when
the whole extraction succeeded. Whatever goes wrong, the destination never holds part of an upload.
`extract_all(dest, on_problem="discard")` does this in one call, with your system's usual
permissions on the new folder ([Extracting](extracting.md)). This version keeps the folder readable
by its owner only:

```python
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import archivey

CONFIG = archivey.ArchiveyConfig.UNTRUSTED


def remove_staging(staging):
    """Delete ``staging``, read-only files too: Windows refuses to delete those. A link
    is deleted, never followed."""

    def make_writable_and_retry(function, path, error):
        if function not in (os.unlink, os.rmdir) or os.path.islink(path):
            raise error if isinstance(error, BaseException) else error[1]
        os.chmod(path, stat.S_IWRITE)
        function(path)

    if sys.version_info >= (3, 12):
        shutil.rmtree(staging, onexc=make_writable_and_retry)
    else:
        shutil.rmtree(staging, onerror=make_writable_and_retry)


def extract_upload(upload, dest):
    """Extract ``upload`` into ``dest``, a folder that must not hold anything yet, and
    return the paths written, under ``dest``."""
    dest = Path(dest)
    staging = Path(tempfile.mkdtemp(prefix=".upload-", dir=dest.parent))
    try:
        with archivey.open_archive(upload, config=CONFIG) as archive:
            report = archive.extract_all(staging, on_problem="stop")
        written = [r.path.relative_to(staging) for r in report if r.path is not None]
        staging.rename(dest)
    except BaseException as error:
        try:
            remove_staging(staging)
        except Exception as cleanup:  # the extraction's error stays the one raised
            error.add_note(f"The staging folder {staging} was not removed: {cleanup!r}")
        raise
    return [dest / path for path in written]
```

`CONFIG` is the one from [List, hash and test an upload](#list-hash-and-test-an-upload). The
default `policy="strict"` refuses or rewrites every kind of unsafe member archivey knows of, and
`on_problem="stop"` turns the first refused or damaged member into an exception. So does a member
whose name lands on a file already written under another spelling (`a.txt` and `A.txt`), because
`overwrite` stays `"error"`. A name stored twice is not one: the later copy replaces the earlier,
as tar does. On any exception, including a limit, the staging folder and everything in it are
deleted, read-only files too. If the cleanup fails anyway, the extraction's error is still the one
raised, with a note naming the folder left behind: have something remove that folder later, such as
a job that clears old `.upload-` folders. The staging folder is in the destination's parent, so
the final `rename` doesn't copy anything. It fails if `dest` is a file or a folder with anything in
it. An empty folder at `dest` is replaced on Linux and macOS, and refused
on Windows. The function returns the paths it wrote, under `dest`: the report's own paths name the
staging folder, which is gone by then. `dest` keeps the staging folder's permissions, readable by
its owner only. On Windows that needs Python 3.11.10, 3.12.4 or later; earlier versions give the
staging folder the parent's permissions, so keep `dest.parent` private there. [What each
policy does with unusual members](extracting.md#what-each-policy-does-with-unusual-members) lists
the cases.

### Archives inside the upload

The limits apply to each archive separately. A small upload can hold archives that each expand up
to the limit, and those can hold more. The simplest choice is to refuse an upload that contains an
archive. `detect_format` tells whether a member is one, when it's given the whole member, and
`always_probe_content=True` in `CONFIG` makes it also try decoding the start of the member:

```python
import dataclasses
import io
import tempfile
import zipfile

import archivey

CONFIG = dataclasses.replace(
    archivey.ArchiveyConfig.UNTRUSTED, always_probe_content=True
)
MAX_TOTAL_BYTES = 1 * 2**30


def contains_archive(path):
    total = 0
    with archivey.open_archive(path, streaming=True, config=CONFIG) as archive:
        for member, stream in archive.stream_members():
            if not member.is_file or stream is None:
                continue
            with tempfile.TemporaryFile() as copy:
                while chunk := stream.read(2**20):
                    total += len(chunk)
                    if total > MAX_TOTAL_BYTES:
                        raise RuntimeError("the upload expands too much")
                    copy.write(chunk)
                copy.seek(0)
                try:
                    archivey.detect_format(copy, config=CONFIG)
                except archivey.FormatDetectionError:
                    continue
                return True
    return False


inner = io.BytesIO()
with zipfile.ZipFile(inner, "w") as zf:
    zf.writestr("payload.txt", "x" * 1000)
with zipfile.ZipFile("upload.zip", "w") as zf:
    zf.writestr("report.txt", "hello")
    zf.writestr("more.zip", inner.getvalue())

print(contains_archive("upload.zip"))
```

The member is copied to a temporary file because its first bytes aren't always enough. An ISO keeps
its signature 32 KiB into the file, and a ZIP, 7z or RAR can sit behind a program or any other
leading bytes, so the archive may start far into the member. A check of the first few KiB alone
is only a fast first filter, and a member it lets through still needs the full check.

zlib, Brotli and `.lzma` data start with nothing that identifies them, and the copy has no file name
to go by. Without `always_probe_content=True`, `detect_format` misses them, though `open_archive`
reads the same bytes saved under a name ending in `.zz`, `.br` or `.lzma`. With it, the occasional
file that only happens to decode as one of them also counts as an archive, which errs on the side
of refusing.

Even so, the check finds only what archivey recognizes. A ZIP, 7z or RAR behind leading bytes is
found only within the first 2 MiB (from a pipe read directly, only within the bytes detection has
already read; this recipe copies the member to a file first); `unzip` finds a ZIP from its end,
however far in it starts.

A compressed file such as `notes.txt.gz` or `data.zz` counts as an archive here, since it can expand
as much as one. So do Office documents, JAR files and wheels, which are ZIP archives.

If you need to look inside, open each member with `open_nested`, and refuse the upload when
archives are nested more deeply than you allow. The inner reader joins the upload's nest, so the
levels count against the upload's totals together: its members, its ratio, and the decoded bytes
you allow for one upload:

```python
import dataclasses
import io
import zipfile

import archivey

UNTRUSTED = archivey.ArchiveyConfig.UNTRUSTED
CONFIG = dataclasses.replace(
    UNTRUSTED,
    decoder_limits=dataclasses.replace(
        UNTRUSTED.decoder_limits,
        # All levels of one upload together.
        max_nest_decoded_bytes=100 * 2**20,
    ),
    always_probe_content=True,
)
# Archives up to 2 levels inside the upload are scanned. A third level is refused.
MAX_DEPTH = 2


def scan(archive, depth=0):
    names = []
    for member in archive.members():
        names.append("  " * depth + member.name)
        if not member.is_file:
            continue
        try:
            inner = archive.open_nested(member)
        except archivey.FormatDetectionError:
            continue
        with inner:
            if depth + 1 > MAX_DEPTH:
                raise RuntimeError("archives are nested too deeply")
            names += scan(inner, depth + 1)
    return names


inner = io.BytesIO()
with zipfile.ZipFile(inner, "w") as zf:
    zf.writestr("payload.txt", "x" * 1000)
with zipfile.ZipFile("upload.zip", "w") as zf:
    zf.writestr("report.txt", "hello")
    zf.writestr("more.zip", inner.getvalue())

with archivey.open_archive("upload.zip", config=CONFIG) as upload:
    print("\n".join(scan(upload)))
```

Going over a total raises `ResourceLimitError`. `open_nested` reads the member where it is, with no
copy up front, and an inner 7z, RAR or ISO archive opens too. With no `config`, the inner reader
takes the upload's, `always_probe_content` included. Detection goes by the member's bytes and its
name, as `open_archive` does for a file, so a member named `data.br` opens as Brotli. When the inner
archive seeks back in a member that has to be decoded, a member of a `.tar.gz` included, the decoded
bytes are kept so they aren't decoded again: in memory first, then in a temporary file, up to
`SpoolLimits.max_seek_bytes` for the whole upload, and removed when the inner reader closes. Past
that allowance, a seek back decodes the member again. The upload itself is opened without
`streaming=True`: a streaming reader has no `open_nested`.

### Pin the code that reads uploads

Which packages and programs read a file depends on what's installed: a PPMd 7z member is decoded
by `archivey-speedups` when it is installed, else by `pyppmd`, and a RAR member by whichever `unrar`
comes first on `PATH`. On a server, you can fix that set in the config, and check after each upload
that nothing outside it ran:

```python
import zipfile

import archivey
from archivey.types import OptionalLibrary as L

PINNED = archivey.ArchiveyConfig(
    formats=archivey.FormatPolicy(
        # The optional packages archivey may use. Any other one stays off, even one
        # that a later archivey release starts using. zstd counts as one, even on
        # Python 3.14 where it's in the standard library.
        only_libraries={L.CRYPTOGRAPHY, L.BACKPORTS_ZSTD, L.COMPRESSION_ZSTD},
        # No plugin's code: archivey's own formats only.
        providers={"archivey"},
    ),
    # The one RAR program to run. PATH isn't searched.
    format_options=[archivey.config.RarOptions(unrar_path="/usr/bin/unrar")],
    process_isolation=archivey.config.ProcessIsolation.NATIVE_DECODERS,
)
ALLOWED = {"archivey", "cryptography", "backports.zstd", "compression.zstd", "unrar"}


def read_all(path):
    with archivey.open_archive(path, config=PINNED) as archive:
        for member, stream in archive.stream_members():
            if stream is not None:
                stream.read()
        used = archive.backends_used
    unexpected = [use for use in used if use.name not in ALLOWED]
    if unexpected:
        raise RuntimeError(f"archivey ran code outside the pinned set: {unexpected}")
    return used


with zipfile.ZipFile("pinned.zip", "w", zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("a.txt", "hello")

for use in read_all("pinned.zip"):
    print(use)
```

It prints `BackendUse(kind='reader', name='archivey', used_for='ZIP', path=None)`: the ZIP was
read by archivey's own reader, with the standard library's `zlib`, which isn't listed. A RAR
compressed member adds `BackendUse(kind='program', name='unrar', used_for='RAR',
path='/usr/bin/unrar')`.

A member that needs a package left out of `only_libraries=` raises `PackageNotInstalledError` when
it's read. The error's `missing` lists the package, and that entry's `reason` says the config turned
it off. A 7z with a PPMd member fails this way, and the archive's other members can still be read.
zstd is listed as two optional packages, `backports.zstd` before Python 3.14 and the standard
library's `compression.zstd` from 3.14 on, so the config names both to keep zstd ZIP members and
`.tar.zst` files readable. `RarOptions(unrar_path=)` must be an absolute path, and a program there
that isn't RARLAB's, or is older than 6.0, is refused as a missing one is. `format_availability(fmt,
config=PINNED)` tells you before any upload arrives which formats this setup can read.

`backends_used` grows as members are read, so check it after the last read. It lists each reader,
optional package and program once, in the order each was first used. It doesn't list the standard
library's `zlib`, `bz2` and `lzma`, which can't be turned off, or decoding done only to detect the
format. It's experimental: a later release may add a kind or change what a name holds.
