# Choosing how to read

With no options, `open_archive` lets you read members in any order, with one member open at a time.
That suits most programs. Three options change it for the cases where the default is slow or not
enough: `streaming`, `seekable_members` and `concurrent_operations`. Opening an archive also applies a
few limits, such as how many members it may list, which [Archives you
trust](extracting.md#archives-you-trust) explains how to raise.

## Solid archives

A ZIP compresses each member on its own, so archivey can jump straight to any of them. A
`.tar.gz` compresses the whole archive as one stream, so reaching a member in the middle means
decompressing everything before it. Listing does that once. While it lists a `.tar.gz`, archivey
keeps a restart point about every MiB of decompressed data, so a member read afterwards starts at
most about 1 MiB before the member ([not under PyPy](install.md#pypy)). Past about 800 MiB the
points are spaced further apart, to keep their memory bounded. Other compressed TARs restart only
where the stream itself starts a new part (a new xz block, lzip member, zstd frame or bzip3 block).
Multi-threaded `xz` (`-T0`) writes a block about every 24 MiB at its default level, but most tools
write just one part, so there a read usually starts again from the beginning.
After listing a compressed TAR of up to 8 MiB, both compressed and decompressed, archivey keeps it
in memory until the reader closes, so its files of up to 1 MiB can be read in any order without
decompressing again. What it keeps counts toward `SpoolLimits.max_seek_bytes` (1 GiB by default):
past that limit, or with `SpoolLimits(max_seek_bytes=0)`, nothing is kept and a read may decompress
again. A TAR inside another archive is not kept.

An archive whose members are compressed together like this is called *solid*. Every
compressed TAR is solid, and so are most 7z archives, since 7-Zip creates solid archives by
default. RAR archives are solid only when created with that option. On a solid archive,
reading members by name can decompress the same data again and again. `stream_members`
decompresses it once. In most 7z archives, reading members in archive order is nearly as fast:
archivey keeps the decompressor where the last read stopped, and starts again only for a member
before that point ([exceptions](formats.md#7z)). A block of up to 8 MiB of small files is kept
decompressed instead, until you read from another block, so any order is fast within it. A 7z
archive written by 7-Zip with several threads, its default, also has restart points inside a large
block, so a read there starts at the last one before the member. archivey tells you when it
decompresses data again: on a solid 7z or RAR archive, the first open that decompresses data an
earlier open already decompressed records the diagnostic `SOLID_OPEN_REDECOMPRESSES`, once per
reader. Reading the same member twice counts only the data before it in the archive. The diagnostic
is in `reader.diagnostics` and logged at INFO on the `archivey.backends` logger, so the message
shows only if your application turns logging on. To make it an error instead, pass
`DiagnosticPolicy(raise_on={"solid_open_redecompresses"})`: every open that would decompress data
again then raises `DiagnosticRaisedError`.

If your code needs to know whether an archive is solid, `archive.cost` tells you before you read
anything. Its `access_cost` is `AccessCost.SOLID` when reaching a member means decompressing others
first, and `AccessCost.DIRECT` when a member can be reached directly. Its `listing_cost` says what
listing the members takes. It's `ListingCost.INDEXED` when the archive keeps a list of its members,
as ZIP and 7z do. It's `ListingCost.REQUIRES_SCANNING` when listing requires
jumping from one member's header to the next, as in a plain `.tar` or a RAR.
It's `ListingCost.REQUIRES_DECOMPRESSION` when the headers are inside compressed data, as in a
`.tar.gz`. Its `stream_capability` is `StreamCapability.SEEKABLE` when the source you opened can
seek, and `StreamCapability.FORWARD_ONLY` when it can only be read forward, as a pipe.
`archive.cost` is worked out once, when the archive opens. It describes what each kind of read
costs, but it never allows or refuses one: the options below do that.

## Reading once

!!! warning "A member can change until the loop ends"
    A `stream_members` loop gives you each member as soon as archivey reaches it, before it has
    read the rest of the archive. If a later member has the same name, `is_current` can stay `True`
    on the old one until the loop ends, and archivey then updates the object you hold. So wait for
    the end of the loop before you use `is_current` for something you can't take back, such as
    recording the member in a database. `extract_all` already waits.
    [Members that change later](#members-that-change-later) has an example.

```python
import sys

with archivey.open_pipe(sys.stdin.buffer) as archive:
    for member, stream in archive.stream_members():
        ...
```

`streaming=True` is a promise to read the archive once, from start to end. When set, `open`, `read`
and `members()` raise, so an out-of-order read fails right away instead of quietly costing time. If
you plan to read an archive in one pass, setting it catches that mistake, even on an ordinary file.

You get one pass, through `stream_members`, `for member in archive` or `extract_all`, and it is used
up even if you leave the loop early. On a format with an index, such as a ZIP's central directory, a
7z, RAR, ISO or CAB, the pass reads the whole index before its first member, as `members()` would,
so a loop you leave after the first member has still paid for it.

Inside a `stream_members` loop, `open`, `read` and `members()` raise even without `streaming=True`,
and with [`concurrent_operations=True`](#several-members-at-once) too, since the pass has the
archive to itself. Streams from the pass never seek.

A pass you leave with `break` ends at once on CPython. One your code still refers to,
such as one kept in a variable, holds the archive until you close it, so use it in a `with` block
when the loop can stop early: `with archive.stream_members() as members:` ends the pass at the end
of the block, and `with iter(archive) as members:` does the same for a loop over members. A pass or
member stream that nothing refers to any more never blocks the next call, on any Python: when a call
finds the archive held, archivey runs a garbage collection and tries once more before it raises.

### Decoding on several threads

A pass over a large archive can use more than one CPU core:

```python
config = archivey.ArchiveyConfig(decode_threads=4)
with archivey.open_archive("backup.7z", config=config) as archive:
    archive.extract_all("out/")
```

While your code handles one member, archivey decompresses the next parts of the archive on other
threads. Members still come one at a time, in the same order, with the same errors, and your
callbacks still run on your own thread. If reading the file fails for one of the threads, archivey
reads that part again itself, so you only see the error if it happens again. On four cores, a 7z
archive made with 7-Zip's defaults or a ZIP of large files reads about three times faster.

`decode_threads="auto"` uses one thread for each CPU your program may run on. In a container with a
CPU quota, such as `docker run --cpus`, give a number instead, because archivey can't see the quota.

A very large file in a ZIP reads through the rapidgzip accelerator instead, if you have it: it can
split one file over all the cores. You can leave both on.

It works for ZIP members of 1 MiB or more compressed with deflate, for 7z archives compressed with
LZMA2 alone, and for bzip2, xz and lzip data such as a `.tar.bz2`, up to three times faster on four
cores. An xz or lzip file has to be written in blocks for that, as `xz -T0` and `plzip` write it.
These three also use the threads when you read one member with `open()` or `read()`, or a file such
as `log.bz2` with `open_stream()`. Anything else reads as it does without it, including programs in
a 7z, encrypted members and pipes. ZIP members and 7z archives don't use the threads either when the
archive is a remote file or is inside another archive, but bzip2, xz and lzip data there does.
Deflated ZIP members don't use them either in a ZIP opened with `seekable_members=True` or
`use_rapidgzip="on"`.

The threads need up to about 128 MiB more memory for ZIP members and 7z archives, and as much again
for bzip2, xz and lzip data, plus one more decompressor and about 3 MiB for each thread. Those three
use no threads when you set `DecoderLimits.max_decoder_memory` below 96 MiB. If you only want some
of the members, choose them with `members=`, as names or a function: archivey then decompresses only
those ahead, and calls the function for all of them before the pass starts. In a 7z with symlinks,
archivey calls the function as it reaches each member instead, unless you called `members()` first.
A member it leaves out there, or one you skip inside your loop, may have been decompressed for
nothing.

### Members that change later

Archivey updates the members it gave you when it learns more. These fields can change after you
get a member, and [a ZIP from a pipe](#a-zip-from-a-pipe) fills in more when the loop ends:

- `is_current` becomes `False` on an old copy of a name when the loop reaches the end.
- `link_target_member` is set on a link when the loop reaches the end.
- `link_target` is `None` for a symlink whose target nothing has read yet, as with
  `ArchiveyConfig(read_link_targets=False)`. `archive.open(member)` reads it. An entry marked as a
  Windows link whose data turns out not to be one gets the `type` `FILE` then.
- `size` is `None` for a member whose size the archive doesn't record, such as a `.bz2` file's. A
  read from the start to the end fills it in.

```python
with archivey.open_pipe(sys.stdin.buffer) as archive:
    pending = []
    for member, stream in archive.stream_members():
        data = stream.read() if stream is not None else None
        pending.append((member, data))
    # The loop reached the end, so is_current and is_file are right on every member.
    for member, data in pending:
        if member.is_current and member.is_file:
            save_to_database(member, data)
```

If you leave the loop early, or it raises, the members you kept aren't updated. A listing that
stopped on damage can't know about a later copy in the part it lost:
`archive.members_report().error` says whether that happened, and it's `None` when the listing is
complete.

None of this is about the member's data. `member.verified` and `archive.verify_all()` say whether
that is intact.

A copy made with `member.replace(...)` isn't updated later, so copy a member after the loop.

### Reading from a pipe

A pipe, a socket or an HTTP response can be read only once, so open it with `archivey.open_pipe`,
as in the example above. `open_archive` raises `StreamNotSeekableError` for one. Detection has
already read the start of the stream by then, so open the source again for the retry, unless you
passed `format=`, which skips detection and leaves the stream unread. `open_pipe` reads the
archive in one pass, as `streaming=True` does, and reads it the way a pipe is read: from where
the source is to its end, without going back, even if the source can seek. So the same call gives
the same result on a pipe and on a file carrying the same bytes under the same name, and you can
test code meant for a pipe on a file.

If a read of the pipe itself fails, open the source again and start over. The failed read may have
taken some bytes with it, and archivey can't go back for them, so reading on raises
`ArchiveyUsageError`. The exception is a non-blocking pipe with nothing to read yet, one whose
`read` returns `None`. Archivey raises `BlockingIOError` for that. Nothing was taken, so you can
read again. That holds for a member's own `read`. If the loop over the members raises, for any
reason, the loop is over: calling `next()` on it again ends it without an error, and the members
after that point are missing.

What a pipe gives isn't always what a file gives, and that is why archivey doesn't switch to it on
its own. TAR, cpio, ar, deb, RPM and makeself archives and single compressed files can come from a
pipe. So can ZIP, with [less known about each member](#a-zip-from-a-pipe). RAR, 7z, ISO, SquashFS,
DMG, CAB, XAR, LHA, ARJ and Zoo archives and macOS installer packages need a file or another source
that can seek. [A temporary copy](#a-temporary-copy) lets `open_pipe` read those too. A set of
volumes needs a file as well, such as a TAR split into several parts, because a pipe carries one
stream: open the set with `open_archive`. `archivey.format_availability(format).required_source`
says which a format needs. [Reading from a pipe](formats.md#reading-from-a-pipe) lists what changes
for each format.

A compressed file or a compressed tar from a pipe that the sender keeps open is decompressed from
what has arrived. A short one can still wait at open, and a read past its last byte waits for the
sender to close the pipe ([Reading from a pipe](formats.md#reading-from-a-pipe) says
where).

Damaged compressed data can raise sooner from a pipe than from a file. From a file, a read with a
size that meets the damage first gives you every byte before it: archivey goes back and
decompresses that part again. (`read()` with no size raises and gives you nothing.) A pipe can't be
read twice, so the read that meets the damage raises, and up to 64 KiB before the damage can be
lost (none for gzip and other deflate data, [except under PyPy](install.md#pypy), or for bzip2).
bzip2 checks its data in blocks, usually about 900 kB of output each, and gives you none of a block
whose check fails, from a file or a pipe: the bytes you get end where that block starts. On a
compressed tar the decompressor reads ahead of the members, so damage near the start of a `.tar.xz`
from a pipe can make the open fail with no members listed, where the same bytes in a file list the
members before the damage first.

??? note "Why can't the others come from a pipe?"
    7z keeps its index at the end of the file, and nothing before it says where a member starts.
    Reading an ISO means jumping between places in it. RAR has a full header before each member,
    but archivey reads them all first, and then goes back for the data.

#### A ZIP from a pipe

**Test any code that uses `open_pipe` on a ZIP.** A ZIP can be read as it arrives, but it says only
at its end what its members are. Until then archivey doesn't guess: in the loop, asking a ZIP member
for its `type`, `is_file`, `is_dir`, `is_link`, `mode`, `comment` or another field that comes from
the index at the end raises `ArchiveyUsageError`. `extract_all` raises `StreamNotSeekableError`.
Code tested only on a TAR can break on a ZIP, and it breaks on every ZIP, so one test finds the
mistake.

`member.name`, `member.modified` and the member's data are there. So is `member.size`, unless the
ZIP was itself written to a pipe: then it's `None` until the loop moves on. `modified` can change
when the loop ends, because the index can hold a more exact time, or another one. At that point
archivey also fills in the members it gave you:

```python
import sys

import archivey

files = {}
with archivey.open_pipe(sys.stdin.buffer) as archive:
    read = []
    for member, stream in archive.stream_members():
        if stream is not None:
            read.append((member, stream.read()))
    archive.members_report().raise_for_failure()
    for member, data in read:
        if member.is_file and member.is_current:
            files[member.name] = data
```

This works on every format `open_pipe` reads. The check of `is_file` after the loop matters,
because **one mistake doesn't raise**. A symlink in a ZIP is stored as a small file that holds the
path it points to, and that's how the loop gives it to you. Code that uses only names and data would
save it as a file. After the loop, `member.is_link` is right and `member.link_target` usually holds
the path ([when it doesn't](formats.md#reading-from-a-pipe)).

If you need to know more in the loop, or want `extract_all`, pass `allow_temp_copy=True`. A ZIP is
then read from [a temporary copy](#a-temporary-copy), and its members are complete.

**Nothing the loop gives you is confirmed until it ends without an error.** The index can contradict
the loop, by leaving a member out or naming it differently, and then the loop ends with
`CorruptionError`. That matters most when a ZIP written to a pipe stores a member uncompressed, as
Python's `zipfile` does by default. The content of such a member can be made to look like its own
end with another member after it. The loop then gives you that false member, and fails only at the
end. So don't act on a member inside the loop if other people choose the content of the files. Wait
for the end, as the example does, or pass `allow_temp_copy=True`. [Reading from a
pipe](formats.md#reading-from-a-pipe) lists what else a copy avoids.

#### A temporary copy

With `allow_temp_copy=True`, `open_pipe` reads every format archivey can open, those from plugins
included:

```python
import sys

import archivey

with archivey.open_pipe(sys.stdin.buffer, allow_temp_copy=True) as archive:
    archive.extract_all("out")
```

A TAR is still read as it arrives. A ZIP, or an archive whose format needs to seek, is copied to a
temporary file first, so you get the first member only after the whole archive has arrived. The copy
goes to the system's temporary directory, which can be in memory on some systems, and is removed
when you close the reader. An archive that archivey doesn't recognise from its start is copied as
well, because a DMG, for example, has its marker at the end.

A DMG can also start like a `.bz2` or `.xz` file. So a single file compressed with bzip2 or xz is
copied too, but a `.tar.bz2` or `.tar.xz` is not. To read such a file as it arrives, name its
format: `format=ArchiveFormat.XZ`.

[`on_source_read`](#showing-progress) reports the reads of the pipe, so with a copy it runs only
while `open_pipe` makes it. The reads of the copy aren't reported. To stop an extraction after that,
raise an exception from `on_progress`, and to stop a loop, leave it.

An archive over 1 GiB raises `ResourceLimitError` and leaves no copy behind. To change the limit,
pass `config=ArchiveyConfig(spool_limits=SpoolLimits(max_bytes=...))`.

## Seeking inside a member

Some code needs to seek inside a member: a library that reads a ZIP stored inside the archive, a
Parquet reader, an image decoder. By default a member stream only moves forward, and `seek` raises.
With `seekable_members=True`, streams from `open` can seek, and an archive stored inside another one
opens from such a stream like from a file.

Moving backwards in compressed data can mean decompressing the member again from its start. Without
the accelerator below, that work waits for the next read: a seek that no read follows costs nothing,
and damage in the bytes a seek skips raises from the read after it, not from the seek.

If you install the `seekable` extra, archivey reads bzip2 data, and large DEFLATE data, through an
[accelerator](security.md#where-the-guarantees-stop) that marks places it can restart from as it
reads, and every seek resumes from the nearest marked place before its target. DEFLATE is the
compression in gzip files and in most ZIP members.

Without the extra, DEFLATE data resumes from the nearest place a read has passed: one of the places
archivey marks about every MiB, each holding about 40 KiB of memory, or in gzip a member start.
bzip2 data resumes from the start of the nearest block a read has passed, about every 900 kB of
output at the default level. A zstd file made of several frames, such as one in the Seekable
Zstandard format, always resumes from the nearest frame start. For a `bgzip` file or a Seekable
Zstandard file, archivey finds those starts without decompressing anything.

A forward seek keeps the checksum check when reaching the target means decoding the bytes in
between, which is the usual case in compressed data. A seek that can jump over those bytes instead,
as the accelerator can, gives the check up once you read on from there, until you seek back to a
point you had already read up to. A seek to or past the member's end keeps it either way. [Checks
after a seek](errors-and-diagnostics.md#checks-after-a-seek) lists the other seeks
that jump, and what is still checked after one.

After the first backward seek that has to decompress again, a stream over a compressed or encrypted
member keeps what it decompresses from then on: the first 8 MiB in memory, the rest in a temporary
file. Seeking back into those bytes again reads them and decompresses nothing. A stream you only
read forward keeps nothing, and neither does a member stored as-is in the archive file. A member
of a compressed TAR, such as a `.tar.gz`, is kept like a compressed member: a seek back in it
decompresses the archive itself again.

Everything the streams of one archive, and the archives you open inside it with `parent=`, keep
counts toward `SpoolLimits.max_seek_bytes` (1 GiB by default); a stream gives its share back and
removes its file when it closes. Once the allowance is spent, seeks decompress again as before, and
nothing raises. `SpoolLimits(max_seek_bytes=0)` turns the keeping off.

## Several members at once

By default only one member stream can be open at a time, and opening a second while the first is
still open raises. A thread pool that reads different members at once needs
`concurrent_operations=True`, which can't be combined with `streaming=True`. Each stream is opened the
same way `open` always opens one, so on a solid archive it may first decompress the members stored
before it. The streams share the source and take turns reading compressed data from it. On a ZIP, each
member is then decompressed on its own, so several of those can run at once. On a TAR, and on an
ISO, they share one file handle, so one read waits while another has it. Opening the archive once
per worker still reads the index each time, which these streams do not. The exception is a source
where each jump to a new position is costly, such as a member of another archive or a file read
over the network. There, streams that
take turns make the source jump back and forth, and each jump throws away what it had buffered.

With `concurrent_operations=True`, threads can also share the lookups: `open()`, `read()`, `get()`,
`members()`, `members_report()` and iteration can run at the same time, and if several need the
member list at once, one builds it while the others wait. Each member stream still belongs to one
thread. `stream_members()`, `extract_all()` and `verify_all()` work as they do without the flag: a
pass has the reader to itself, so while one runs, any of those calls and any other pass raises
`ArchiveyUsageError`, and a pass raises when it starts if another call is running or a stream from
`open()` is still open. `info`, `format`, `cost` and `members_report_if_available()` stay readable
beside a pass. Opening the archive once per thread is also safe, as long as each thread opens it
from its own path or file: one file object belongs to one reader.

Without `concurrent_operations=True` the reader and its open stream belong to one thread at a time.

`close()` marks the reader closed and returns, with or without the flag. It never waits for
another thread. A call still running on another thread raises `ArchiveyUsageError` at its next
check: the next chunk it reads, the next member of `extract_all()`, the next step of a
`stream_members()` loop. A member stream still open is closed at once, and a call on it raises
`ValueError`, as on a closed file, also a read already running. The archive file and any helper
process are released when `close()` returns if nothing was running, and otherwise when the last
running call returns, so join your threads before you delete the archive file. Calling `close()`
again does nothing.

`close()` is also how you stop a long `extract_all()` or `verify_all()`: call it from another
thread, or from your `on_progress` function, and the call raises `ArchiveyUsageError` at its next
member or chunk. Members already extracted stay; the one being written is removed.

The functions you give archivey, such as `on_diagnostic`, `on_progress`, a password provider, or a
`members=` or `filter=` function, run on the thread whose call to archivey needs them, before that
call returns. They may read `format`, `cost`, `diagnostics` and `members_report_if_available()`,
and `info`, which there gives the value it had before the call reached them. They may also call
`close()`. A call that reads the archive, such as `open()`, `read()`, `get()`, `members()`,
iteration or a pass, raises `ArchiveyUsageError`. When several
threads wait for the member list, the thread that builds it runs the functions that listing calls.
One case falls outside your calls: a member stream or a `stream_members()` pass that you don't close
is closed when Python frees it, on whatever thread Python frees it on, and a diagnostic that this
close reports reaches `on_diagnostic` on that thread. That is usually the thread that drops the last
reference to it, but for an object caught in a reference cycle it is the thread where the garbage
collector happens to run. Close streams and passes yourself, or use `with`, to keep every call on
your own threads. Archivey never calls your code from a thread it started.

## Showing progress

To show how far archivey has read the archive's own file, pass `on_source_read=` to `open_archive`
or `open_stream`. Archivey calls it with a `SourceProgress` as it reads: about once per MiB for a
file on disk or a stream, and for a URL around each range request
([Remote archives](remote.md#watching-the-requests)).

```python
import archivey

def show(progress: archivey.types.SourceProgress) -> None:
    if progress.nest_level == 0 and progress.size:
        print(f"{progress.position / progress.size:.0%} of {progress.name}")

with archivey.open_archive("backup.tar.xz", on_source_read=show) as archive:
    archive.extract_all("out")
```

Use it when the archive doesn't record its members' sizes in advance. A `.tar.xz` has no index,
so `ExtractionProgress.total_bytes_estimated` is `None` and `on_progress` can't give a
percentage, but a pass over its members reads the file from start to end. `position` is where the
latest read ended. It goes back when a format reads out of order: a ZIP reads its index at the
end first, and a `.tar.xz` reads its last bytes when it is opened, so the example's first line
says 100%. `bytes_read` counts every byte read, a part read twice included, so it can pass `size`.
It counts archivey's own reads, not the reads of your file object: the first bytes, which archivey
looks at to tell the format and then reads again, count twice even when the file gave them once.

The callback runs inside the read that called it, on your thread. To stop a slow read, raise an
exception there: the call to archivey that read raises it unchanged, and so does every later read
of the file, also in an `extract_all(on_problem="continue")`. An archive opened from a member with
`parent=` reports to the same callback with `nest_level` 1, so keep level 0 for the file you
opened. To log each part of the file archivey reads, pass `source_read_step=0` to the same call:
the callback then runs for every read, and `read_start` to `position` is the part of the file that
read took. For a RAR archive opened from a stream, archivey's own thread may copy the volumes to
`unrar`; you get only the latest of those reads, so the log has gaps there, though `bytes_read`
counts every byte. Without `on_source_read`, nothing is counted.

## The same result everywhere

With the `seekable` extra installed, archivey reads large DEFLATE data, and bzip2 data opened with
`seekable_members=True`, through the rapidgzip [accelerator](security.md#where-the-guarantees-stop),
which is faster on large files. It returns the same data and errors as the standard library and
tools such as 7-Zip and unzip, except for a few files built on purpose, which no known tool writes:
a ZIP or 7z member holding two DEFLATE streams under one CRC
([Where the guarantees stop](security.md#where-the-guarantees-stop)), a `.zz` file holding several
zlib streams under a last checksum that covers them all, read with `use_rapidgzip=ON`, and a `.gz`
whose second or later member sets a header flag bit the format reserves or, on macOS, has a
header checksum that does not match. For the first, the result
can also change with how many cores the machine has and with the platform. If your code must give
the same answer as other tools, on every machine, and you would rather it be slower than differ,
turn the accelerator off:

```python
config = archivey.ArchiveyConfig(use_rapidgzip=archivey.config.AcceleratorMode.OFF)
with archivey.open_archive("data.zip", config=config) as archive:
    ...
```

The standard library then decodes everything. A backward seek in bzip2 or DEFLATE data
decompresses again from the nearest place a read has passed (above), and a large gzip file, or a
large bzip2 file on disk, is read on one core.

## Why these aren't on by default

Seeking and reading several members at once are off by default, and `streaming=True` turns off
out-of-order reads. Each of these can be slow in some cases, and nothing in the calling code shows
it. Some seeks also skip the check for damage. With these defaults, the risky pattern raises instead
of running.

A ZIP can be read out of order at no cost, but a `.tar.gz` can't. If archivey raised only on the
`.tar.gz`, code tested on ZIPs would first fail in production. So archivey raises on every
format, and the mistake shows up during development.

## Summary

| If you want to | Open with | What it costs |
|---|---|---|
| Read a few members by name, or list and then read | nothing | Out-of-order reads can be slow on [solid archives](#solid-archives) |
| Read everything once | `streaming=True` | [One pass only](#reading-once); no reads by name |
| Read from a pipe | `open_pipe(source)` instead of `open_archive` | [TAR, cpio, ar, deb, RPM, makeself and single compressed files](#reading-from-a-pipe), ZIP with [less known about each member](#a-zip-from-a-pipe), and the rest with [a temporary copy](#a-temporary-copy); [some results differ from a file](formats.md#reading-from-a-pipe) |
| Seek inside a member | `seekable_members=True` | [A backward seek may decompress again](#seeking-inside-a-member), and a seek that [jumps over data](errors-and-diagnostics.md#checks-after-a-seek) stops the checksum check |
| Read members from several threads | `concurrent_operations=True` | [Slow on sources where each jump is costly](#several-members-at-once) |
| Get the same result as other tools, on every machine | `use_rapidgzip` set to `OFF` in `ArchiveyConfig` | [Large gzip and bzip2 reads are slower](#the-same-result-everywhere) |
