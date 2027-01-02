# Why archivey

Opening an archive in Python should be boring. It usually isn't: ZIP, TAR, 7z and RAR each need a
different library, with its own API and its own gotchas.

Archivey puts them behind one interface. You open the file, and the same few calls list it, read it
or extract it, whatever the format. The goal is a default library for archives: one you can use
without having to learn how each format works.

## Where it comes from

Archivey started as a way to index and deduplicate decades of messy backups. Some files had the
wrong extension, some were cut short or damaged, and some came from tools that wrote broken
archives. The job was to go through every file in every archive and hash it. On large solid 7z and
RAR archives that took too long, because the libraries used at the time decompressed the same data
again for each file.

That job explains several of its choices:

- **Reading comes before extracting.** You can list an archive, read one file or go through all of
  them without writing anything to disk.
- **The format comes from the contents.** The file's name is used only when the contents don't
  settle it.
- **Damaged archives are read as far as possible.** You get what comes before the damage, and then
  an error. In [salvage mode](cli.md#reading-a-damaged-archive), archivey also searches for more
  after it.
- **One pass decompresses an archive once.** Reading out of order can decompress the same data
  again, and archivey reports when that happens in a solid 7z or RAR.

## Who it's for

- **Programs that need the files.** `open_archive` and a loop, or `extract_all`, is enough for most
  of them.
- **Agents writing code.** A lot of code is now written by agents working from the docs. They need
  what people need: one way to do each thing, the same behavior in every format, and errors that say
  what to change. The docs are also available [as
  Markdown](https://archivey-dev.github.io/archivey/llms.txt).
- **Services that take archives from strangers.** An uploaded archive shouldn't be able to exhaust
  the server's memory or write outside the folder it's extracted to.
- **Tools built on archivey.** A backup tool, a file manager or a data pipeline can use it as the
  part that reads archives. A package can also [add a format](adding-a-format.md), which then opens
  with the same calls and goes through the same limits and extraction checks. The interface for that
  is experimental and may change.

## Principles

### Wrong data is worse than an error

If data is damaged or cut short, reading it to the end raises an error, rather than returning short
data as if it were complete. Some formats store nothing to check the data against, and there damage
can go unnoticed.

Metadata follows the same idea. When formats record the same thing, archivey puts it in the same
field, and when a format doesn't record it, the field is `None` rather than a guess. For example, a
TAR modification time is in UTC, so `modified` carries a time zone. A ZIP that has only the old DOS
time stores local time with no zone, so its `modified` has none.

### Safe defaults

By default, extraction writes only inside the folder you chose, and there are limits on how much an
archive can write and how much memory it can ask for. If you trust your archives, you can relax the
limits and the checks on names and permissions, but not the check that keeps extraction inside the
folder.

Archivey reads the structure of archives with its own Python code. A bug there can give a wrong
result, but it can't corrupt memory, as a bug in a C parser can. Most decompression does run in
native code. The decoders known to crash run in a separate process, and
[Security](security.md#where-the-guarantees-stop) lists the risks that remain. A format added by
another package runs that package's code, which you trust like any other dependency.

### Problems should show up early

It's better to find a problem while writing the code than months later, on a file you hadn't tried.
Seeking inside a compressed file can cost far more than it looks, so archivey refuses it until you
ask for it. Reading a solid archive out of order can be slow too, but refusing that would get in the
way of ordinary use, so it's allowed. [Choosing how to
read](reading.md#why-these-arent-on-by-default) explains the costs. When in doubt, the default is
the strict option, because it can be relaxed later without breaking anyone's code.

Things that are odd but not errors are recorded as [diagnostics](errors-and-diagnostics.md), which
your program can check.

### Few dependencies

`pip install archivey` installs no other packages, and reads ZIP, TAR and 7z with their usual
compression. [Everything else](install.md) is optional.

## What it doesn't do

- **Change archives in place.** It can [create ZIP, 7z and TAR archives and convert others
  into them](writing.md), which is new and experimental, but it can't edit an existing one.
- **Imitate other libraries.** There is a [migration guide](migrating.md) for `zipfile`, `tarfile`
  and others, but no compatibility layer.
- **Make backups.** A backup tool could use it to read archives.
- **Offer an async API.** None is planned before 1.0.

## Where it's going

Reading is close to complete, so expect fewer changes from here, and mostly fixes. Three parts are
still experimental: creating archives, the plugin interface, and [verifying a whole
archive](errors-and-diagnostics.md#what-has-been-checked). Which parts of the plugin interface
become stable has to be decided before 1.0. [Versioning](versioning.md) says what may change until
then, and the [ideas page](https://github.com/archivey-dev/archivey/blob/main/dev-docs/IDEAS.md)
lists what might come next.

The [design rules](https://github.com/archivey-dev/archivey/blob/main/dev-docs/design-rules.md) show
how these principles have been applied to specific questions.
