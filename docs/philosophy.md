# Why archivey

Opening an archive in Python should be boring. Today it depends on which kind you were handed:
`zipfile` for one, `tarfile` for another, a separate package for 7z or RAR, each with its own API
and its own ways to surprise you.

Archivey wants to be the library you reach for without thinking about it. You open the file,
whatever it is, and the same few calls list it, read it or extract it safely. Simple tasks stay
simple, and the details are there when you need them.

## Where it comes from

Archivey started with decades of messy backups that needed indexing and deduplicating. Some files
had the wrong extension, some were cut short or damaged, and some came from tools that wrote broken
archives. The job was to go through every file in every archive and hash it. With the libraries
around at the time that was hopeless on large archives, because reading one file from a 7z or RAR
often meant decompressing everything before it, again and again.

Much of what archivey does today goes back to that job:

- **The contents come first.** You can list an archive, read one file or go through all of them
  without extracting anything to disk. Extraction is there too, but it isn't the only way in.
- **The file decides its format, not its name.** Archivey looks at the contents, so a misnamed
  archive still opens.
- **Damaged archives still matter.** You get what can be read before the damage, and then an error
  that says what went wrong. In [salvage mode](cli.md#reading-a-damaged-archive), archivey also
  looks for more after it.
- **Nothing is decompressed twice behind your back.** One pass over an archive decompresses it once.
  When a read has to repeat work, archivey can tell you.

## Who it's for

**People who just want the files.** `open_archive` and a loop, or `extract_all`, is enough for most
programs, with no options to learn first.

**Agents writing code.** More and more code that opens archives is written by an agent working from
the docs. What helps an agent get it right the first time helps people too: one obvious way to do
each thing, the same behavior in every format, and errors that say what to change. The docs also
come as [Markdown for agents](https://archivey-dev.github.io/archivey/llms.txt).

**Services that take archives from strangers.** If anyone can upload a file to your server, one bad
archive shouldn't bring it down or write where it shouldn't.

**People building on top.** A backup tool, a file manager or a data pipeline can use archivey as the
part that understands archives. And if archivey doesn't know a format, you can [teach it
one](adding-a-format.md). A format from another package opens with the same calls as the built-in
ones and gets the same limits and extraction checks. Most of archivey's own less common formats are
packages built this way. This part is still experimental, so its API may change.

## What we care about

### A wrong answer is the worst failure

If data is damaged or cut short, reading it to the end raises an error. It never hands you short
data as if it were complete. When a format stores nothing to check the data against, archivey can't
know, and it doesn't pretend to.

The same goes for details. When formats record the same thing, archivey puts it in the same field.
When one doesn't record it, the field is `None`, not a guess. A TAR modification time is in UTC, so
`modified` carries a time zone. A ZIP that has only the old DOS time stores local time with no zone,
so its `modified` has none.

### Safe unless you say otherwise

Extraction never writes outside the folder you chose, and archivey limits how much an archive can
write and how much memory it can ask for. You don't have to turn this on. If you trust your archives
you can relax the limits and the checks on names and permissions, but not the check that keeps
extraction inside the folder.

Archivey's own code for reading the structure of an archive is all Python. Archive parsers written
in C have a long history of memory bugs set off by crafted files. A mistake in a Python parser can
give a wrong result, but it can't corrupt your program's memory. Decompression is different, because
most of it runs in native code. Decoders that are known to crash run in a separate process, and
[Security](security.md#where-the-guarantees-stop) lists the risks that are left. A format added by
another package is that package's code, and you trust it like any other dependency.

### No surprises

Problems should show up while you write your code, not months later on a file you hadn't tried.
Seeking inside a compressed file can quietly cost far more than it looks, so archivey refuses it
until you ask for it. Where refusing would get in the way of ordinary use, such as reading a solid
archive out of order, it's allowed, and [Choosing how to
read](reading.md#why-these-arent-on-by-default) explains the cost. A strict default can be relaxed
later without breaking anyone's code. A permissive one can't be tightened.

When something is odd but not wrong, archivey records it as a
[diagnostic](errors-and-diagnostics.md) your program can check, since a line in a log is easy to
miss.

### Small to install

`pip install archivey` brings no other packages, and reads ZIP, TAR and 7z with their usual
compression. [Everything else](install.md) is optional.

## What it won't be

- **An archive editor.** Archivey can't write archives yet. That may come, but reading comes first,
  and changing an archive in place isn't planned.
- **A copy of another library's API.** There is a [guide for switching](migrating.md) from
  `zipfile`, `tarfile` and others, but no compatibility layer.
- **A backup tool.** It can be a part of one.
- **Async, for now.** An async API isn't planned before 1.0.

## Where it's going

Reading is close to complete, so expect fewer changes from here, and more of them fixes than
features. The biggest open question is the plugin API: which parts of it to promise to keep. That
gets settled before 1.0. [Versioning](versioning.md) says what may change until then, and the [ideas
page](https://github.com/archivey-dev/archivey/blob/main/dev-docs/IDEAS.md) lists what might come
next.

If you want to see how these principles settle real cases, the [design
rules](https://github.com/archivey-dev/archivey/blob/main/dev-docs/design-rules.md) have them
question by question.
