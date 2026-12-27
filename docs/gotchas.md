# Gotchas

Code that runs fine on the first test archive can still go wrong with archivey. These are the cases
that are easy to miss. Each one says what to do, what happens otherwise, and links to the page with
the details.

## Opening and closing

**Open an archive in a `with` block.** The block closes the archive's file when it ends, even after
an exception.

```python
with archivey.open_archive("photos.zip") as archive:
    ...
```

Otherwise the file stays open until you call `close()` or the reader is garbage collected, and
nothing warns you. On Windows an open file can't be deleted or replaced.

When you pass a file object you opened yourself, closing the archive leaves that file open, so
close it with its own `with`:

```python
with open("photos.zip", "rb") as f, archivey.open_archive(f) as archive:
    ...
```

**Read what you need inside the `with` block.** Once the archive is closed, `members()`, `open()`
and `read()` raise `ArchiveyUsageError`, and a stream you opened from it raises `ValueError: I/O
operation on closed file`.

## Reading

**Read each `stream_members` stream inside the loop.** Each stream works only until the loop moves
on. A stream kept in a list and read after the loop raises `ArchiveyUsageError`. Without
`streaming=True`, `archive.open(member)` opens a member again later. [Reading
once](reading.md#reading-once)

**Put a `stream_members()` loop that can stop early in a `with` block.**

```python
with archive.stream_members() as members:
    for member, stream in members:
        ...
```

The pass ends when the block ends, even after an exception. Without the block, a pass ends when
nothing refers to it any more. That usually happens as soon as the loop ends, but not when your code
still holds it, such as a pass stored in a variable and left with `break`. Until then the pass holds
the archive, and `open()`, `read()` and a new pass raise `ArchiveyUsageError`. `with iter(archive)
as members:` does the same for a loop over members. [Reading once](reading.md#reading-once)

**Check `member.member_state_final` before acting on a streamed member.** A `stream_members` loop
gives you each member before archivey has read the rest of the archive. For a ZIP from a pipe, a
symlink is listed as a file and permissions are missing until the loop reaches the ZIP's index at
the end. When names repeat, `is_current` can stay `True` on an old copy until the loop ends. Wait
for the flag before you do something you can't take back with a member, such as uploading it or
saving it to a database. `extract_all` already waits.

After a loop that runs to its end, every member is final, with two exceptions. A symlink's target
stays unread under `ArchiveyConfig(read_link_targets=False)`. Without `streaming=True`, a member
whose size the archive doesn't record, such as a `.bz2` file's, keeps `size=None` until something
reads it to its end. To settle them, `archive.verify_all()` reads every member to its end, which
fills in those sizes, and `archive.open(member)` on a symlink reads its target. A loop you leave
early, one that raises, or one that stops on damage settles nothing, and closing the archive
doesn't either: those members stay `False` for good.
[Members that aren't final](reading.md#members-that-arent-final)

**Read a solid archive with `stream_members()`.** In a `.tar.xz` or most 7z archives, members are
compressed together, so reaching a member means decompressing the data before it. `stream_members()`
decompresses it once. Reading members by name can decompress the same data many times, which is slow
on a large archive. In most 7z archives, reading them in archive order avoids that, unless you open
with `seekable_members=True`. A `.tar.gz` is cheaper to read by name, because archivey keeps a
restart point about every MiB while it lists one ([not under PyPy](install.md#pypy)). On a solid 7z
or RAR archive, archivey records `SOLID_OPEN_REDECOMPRESSES` the first time it decompresses data
again. [Solid archives](reading.md#solid-archives)

**Open with `streaming=True` when you process each member once.** It's a promise to read the
archive once, from start to end. `open()`, `read()` and `members()` then raise, so a read out of
order fails during development, instead of quietly decompressing data again in production. It
works on any file. You get one pass, through `stream_members()`, `for member in archive` or
`extract_all`, and it is used up even if you leave the loop with `break`. [Reading
once](reading.md#reading-once)

**Use `open_pipe` for a pipe, a socket or an HTTP response.** `open_archive` raises
`StreamNotSeekableError` for a source that can't seek, because a pipe gives different results from
a file for some formats: a ZIP's symlinks and permissions, for example, arrive only at its end.
[Reading from a pipe](formats.md#reading-from-a-pipe)

**Pass an `ArchiveMember` to pick one copy of a repeated name.** An archive can hold several
members with the same name. `get`, `open` and `read` with a name use the current version, almost
always the last one. `members()` lists every copy, and `is_current` is `True` only on the current
one. [Members with the same name](opening.md#members-with-the-same-name)

## Extracting

**Write files with `extract_all`, not from `member.name`.** A name comes from the archive as it
is, so it can be absolute, such as `/etc/passwd`, or climb out of the destination with `..`, and
two members can have the same name. `extract_all` keeps every file inside the destination and
handles these cases. Code that writes files itself has to check the names itself. [What each
policy does with unusual members](extracting.md#what-each-policy-does-with-unusual-members)

**Catch errors around `extract_all`, and decide what to do with what's already written.** When
the extraction gets a folder of its own, removing that folder on an error removes only what it
wrote:

```python
import os
import shutil

os.mkdir("out")  # raises if "out" exists, so the folder holds only this extraction
try:
    with archivey.open_archive("download.zip") as archive:
        archive.extract_all("out/")
except archivey.ArchiveyError:
    shutil.rmtree("out")
    raise
```

A damaged member raises `CorruptionError`. By default the extraction writes the other members
first, then raises it with the full report as its `report` attribute. The damaged member doesn't
leave a partial file. `on_problem="stop"` raises at the damaged member instead,
`on_problem="continue"` returns the report with the failures in it, and
`on_problem="keep_partial"` also keeps what each damaged file holds.
[Damaged members](extracting.md#damaged-members)

## Errors

**Catch the other exceptions you care about next to `ArchiveyError`.** `ArchiveyError` covers every
problem with the archive, but not every exception archivey raises. `open` and `read` with a name the
archive doesn't have raise `KeyError` (`get` returns `None`), a mistake in the calling code raises
`ArchiveyUsageError`, a missing file or a disk error raises `OSError`, and running out of memory
raises `MemoryError`. [Exceptions](errors-and-diagnostics.md#exceptions)

**Look at `archive.diagnostics`, or make diagnostics raise.** Some problems don't raise. A TAR cut
off exactly between two members, for example, still lists the members before the cut and records
`ARCHIVE_EOF_MARKER_MISSING`, which makes `verify_all().ok` false. Diagnostics are kept in
`archive.diagnostics`, and most are logged as warnings. `DiagnosticPolicy.STRICT` makes them raise.
[Diagnostics](errors-and-diagnostics.md#diagnostics)

## Limits

**Read members of an untrusted archive in pieces.** `stream.read(n)` holds about `n` bytes
however large the member is. `read()` with no size returns the whole member as bytes in memory.
If you do want the whole member, say how large it may be: `archive.read(name, max_bytes=10_000_000)`
raises `ResourceLimitError` for a larger one, and never returns part of it. Every read refuses a
member that decodes to more than 800 times its compressed size, but without `max_bytes` a large
member below that ratio is read whole. `member.size` gives the size in advance, though some
formats leave it unset. [Where the guarantees stop](security.md#where-the-guarantees-stop)

**Open an archive found inside another with `open_nested` or `parent=`.**
`outer.open_nested(member)` opens the member as an archive in the outer reader's nest. For a copy
you made yourself, pass the reader it came from, as in `open_archive(copy, parent=outer)`. Either
way, every level counts against one set of totals: one `max_members`, `max_ratio` times the
outermost archive's size, and `max_nest_decoded_bytes` if you set it. A reader opened without
`parent=` shares nothing with any other reader, so one config can serve every request.
`open_nested` needs no `seekable_members=True` at any level. To open a member stream with
`open_archive(outer.open(member), parent=outer)` instead, pass `seekable_members=True` at every
level whose members you open as archives: a child doesn't take it from its parent.
[Hardening](security.md#hardening)
