# When can a caller publish a file result?

For the separate opener experiment, start with the [pipe API brief](pipe-api.md).
It includes the proposed interface and an observed ID mapping for a ZIP with
an unlisted local entry and two copies of one name.

**Next session.** Compare the same indexer on a local ZIP, a ZIP pipe and a
compressed TAR. Ask for one SHA-256 per current regular file. Return the exact
rows, when they become visible, what the caller must retain, and the number of
passes. Public names below are proposals. Keep the immediate bug fix separate.

## A program that looks correct on an ordinary ZIP

Four of eleven solutions in the independent 0.6.0 trial hashed a piped link as
a file. Two had the docs. This local reproduction uses a ZIP with one symlink.

```python
import io
import stat
import zipfile
import archivey

source = io.BytesIO()
with zipfile.ZipFile(source, "w") as z:
    entry = zipfile.ZipInfo("alias")
    entry.create_system = 3
    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    z.writestr(entry, b"target")
source.seek(0)
with archivey.open_archive(source, pipe=True) as reader:
    with reader.stream_members() as entries:
        for member, stream in entries:
            assert stream is not None
            print(member.is_file, member.member_state_final, stream.read())
    print(member.is_file, member.is_link, member.member_state_final)
```

On 0.6.1.dev0 the first line was `True False b'target'`. The second was
`False True True`. The central directory supplies the type late. A caller that
already emitted a file row cannot retract it by updating the member object.
Skipping all provisional entries also loses genuine files. A TAR entry may have
a known type while a later duplicate can still change its current status.

## Three alternatives to compare

| Design | What a caller learns | Hard case to demonstrate |
| --- | --- | --- |
| Raise on access to a specifically unresolved field | The exception can name the field, explain the dependency and point to a usable recipe | Reading the type may be the very reason to consume the bytes. An exception alone gives no way to finish. Keep known fields usable. |
| Yield a distinct provisional type | Type checking and discovery can expose only reliable facts, plus an occurrence handle | Show how to associate the eventual result with a prior payload even when names or order change. |
| Settle identity and type by default where feasible, with an explicit one-pass operation | Common indexed inputs support ordinary file code. The one-pass operation could use the provisional type. | Measure a second TAR decode and the cost of data-backed link targets. Some sources cannot offer the settled operation without staging. |

Prototype the third with the second for one-pass callers. Do not promise settled
size before reading bytes that establish it. Do not silently buffer the source.
Test how an ordinary script fails on a simple fixture before it sees a real pipe.
Distinguish selecting current entries from settling their metadata. An all-copies
inventory is useful. A current-only view must choose the winner before filtering.

## Keep a pipe path if the application benefits

A download fed directly to an indexer, a command pipeline and a large producer
without a rewindable source are plausible users. Their prevalence is unknown.
Compare direct streaming with explicitly copying to a seekable temporary file.
Measure first usable result, time to final output, peak memory, temporary bytes,
input reads and redecodes. A pipe can save storage while still delaying output
until EOF. If a caller needs the winning payload immediately, require a choice
between staging, rereading and accepting provisional output. A digest can wait
in memory or a transaction without retaining every payload.

## Current fix and acceptance cases

For reader-issued members, davi chose the following rule in Q1 of
[PR #2054](https://github.com/archivey-dev/archivey/pull/2054), which revises DR-8.
A terminal listing error
keeps all recovered entries provisional, including salvage across a gap and a
backend with an apparently complete index. Never set True then retract it.
Close alone establishes nothing. A successfully resumed listing can settle
outstanding entries. Keep unresolved sizes and unread link targets provisional.
A later content failure alone cannot undo established metadata. Check detached
copies separately so copying cannot silently manufacture a claim of completeness.

- Run the [best available metadata recipe](brief.md#getting-the-best-available-metadata)
  on a clean source, a cut member and a warning-only TAR. Distinguish listing
  errors from [integrity evidence](integrity.md). Do not poll a permanent False.
- Retain the original objects across break, exception, pass exit, resume and
  reader close. Check two duplicate names followed by a cut payload. Reconcile
  the first occurrence even though neither can be final.
- Compare a pipe with indexed access on the same bytes. Include a link, a
  directory reordered against data order, a local entry omitted from the index,
  an unreadable winner and a late group failure. Compare rows and failures,
  including whether any provisional rows escaped before a terminal error.
- Keep [full metadata resolution](brief.md#getting-the-best-available-metadata)
  a separate experiment. Test whether a named operation can recover more than
  listing alone before exposing a public taxonomy of reasons.

The [inventory design](brief.md#what-a-finalized-inventory-would-do)
covers delayed publication. An inventory, a verification report and an iterator
over immediate bytes answer different questions.
