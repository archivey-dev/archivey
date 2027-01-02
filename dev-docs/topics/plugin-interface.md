# Readers and codecs written against `archivey.formats`

**In one minute.** `archivey.formats` lets a program or a package add an archive format
or a compression format, or replace one of archivey's readers for a call. The plugin
parses, and archivey does everything a caller sees: names, limits, checks, passwords,
extraction. The interface is experimental: any release may change it. What a plugin has
to do, and what each call does, is in [the guide](../../docs/adding-a-format.md) and in
the docstrings of `src/archivey/formats.py`. This page has what the
program that uses a plugin may rely on, and how archivey's side works. How an installed
package is found is on a page of its own, [`plugin-packages.md`](plugin-packages.md).

## Guarantees

**For the program that uses a plugin**

| Guarantee | Why |
| --- | --- |
| A format or codec that was added works in the same calls as a built-in one: `open_archive`, `open_stream` (a codec), `detect_format`, `format_availability`, the format lists, `format=` and the command line | The program needs no second way to read |
| **A plugin never takes a file that archivey recognises by an exact signature.** Its signature or probe counts only when nothing of archivey's matched with the same or more confidence. A file that archivey knows only by weaker evidence can go to a plugin whose signature matches: an old TAR without the `ustar` mark, an archive found by the scan behind other data, a file known by its extension. Its names and extensions may not be taken, and a probe that raises counts as no match, except for `MemoryError` and `OSError`. One thing does change: a `.gz` or other compressed file that holds a format of the plugin is then that format, not one compressed file | One plugin must not break reading for the whole program |
| Names are normalized and checked, limits are applied, and links and extraction are handled as for a built-in format. Member data is held to the size and the checksums that the plugin gives | The rules that keep a hostile archive harmless must not depend on who wrote the reader |
| **A plugin's own code is trusted.** It runs in the caller's process, and no limit of archivey covers what its parser does by itself. `FormatPolicy(providers=)` chooses whose code runs | archivey can check only what it is handed |
| `password=` works as for a built-in format: the same order of passwords, the same errors, and one prompt for each part. A plugin that takes no passwords is named in a `PASSWORD_ARGUMENT_UNUSED` report when a password is given. A callback given as `password=` is not called, and not reported | The user is asked in the same way, whoever wrote the reader |
| An archive read inside another by `open_nested` has no limits of its own. Its members, memory and decoded bytes count with those of the archive that the caller opened, its reports go to that archive's reader, and it may be at most 8 levels below the outermost one | Nesting must not be a way around a limit |
| `FormatPolicy(replace=)` changes one call. A handler class is checked when the policy is built. A package given by name is looked up when a file of the format is opened, and one that cannot read it raises `PackageNotInstalledError` and never falls back. Detection stays archivey's own | A replacement is something the caller asked for by name |
| `format_info.provider` says who ships the reader, and it is `None` for a plugin that was registered without a name. For a replaced format it stays that of the reader used without `replace=`, which for ZIP is archivey's | A program can show it, or decide on it |

**For the author of a plugin**

| Guarantee | Why |
| --- | --- |
| archivey calls a reader from one thread at a time, and never closes it or its stream while one of its calls runs. `translate_exception()` is the exception: it is called without the lock | A reader needs no locks |
| A plugin that breaks the interface while an archive is read raises `PluginError`, which names the plugin and its package ([the few exceptions](errors.md#a-plugins-bug)). A class that cannot be registered raises `ArchiveyUsageError`. A mistake does not look like a damaged archive, except when two decodes of a codec report different blocks: that is `CorruptionError`, because a false index in the file looks the same | The author finds it, and a user is not told that a good file is bad |
| Any call may happen again: a member is opened again for a seek back, and a walk is started again to reach a member. The same answer is expected each time, and archivey refuses another where it can see it (a different member, checksum list or block) | A seek or a second read must not return other bytes |
| What a reader charges with `charge_listing_decoded()` counts toward `max_decoded_bytes` with the first listing, also when it decodes at open. During a member read it does nothing, since archivey counts that output itself | A reader that unpacks its index must be held to the same limit as one that lists it plainly |
| `archivey.testing` has checks for a reader that need no test framework, no network and no private name: damaged and cut archives, pipes, short reads, closing early, detection, and writing outside the destination. They raise `AssertionError` with the place of the problem | An author cannot know the rules above without trying them. archivey's own format packages run the same checks |
| A reader whose handler sets `uses_encoding` gets the codec that the caller named in `ReaderContext.encoding`. That is `None` when the caller named none, and also when they asked for a guess (`"auto"`). `decode_name_and_encoding()` applies either | There is no codec to name before the guess is made. A reader that uses the method guesses with no code of its own |

## 1. One adapter, two shapes

`internal/plugin_registration.py` turns a handler into a `ReadBackend`, and
`internal/format_adapter.py` turns its reader into a `BaseArchiveReader`.
`IndexedReaderAdapter` and `SequentialReaderAdapter` are the two
shapes. `internal/codec_adapter.py` does the same for a `CodecHandler`. Most of the
readers in archivey that are not ZIP, TAR, 7z or RAR go through the same adapter, so a
gap in the interface shows up in archivey first. [The guided
tour](../guide/05-formats-and-plugins.md) has the overview.

Containers and streams share one set of names, because `FormatPolicy` holds both in one
set. A name is taken too when it differs only in case, or in `-` for `_`, or when it is
the name of a constant (`seven_z`).

**A sequential format in random access.** Stored data needs no second walk, because the
adapter knows where each member's data starts. Decoded data (`MemberSpan.data`) does.
The walk that reached a member is kept idle, and carries on when the next member is
further on. With `data_on_demand`, the listing comes from a header, a stream that nobody
read is closed instead of drained, and a second walk repeats none of the reports. The
adapter reads the flag after the walk's first step, so a reader can set it on itself
once it has read the header, as the RPM reader does for old packages.

## 2. An archive inside the archive

The rules of `open_nested` are in its docstring. What it does not say:

- **Two ways to be inside.** A reader opened with `open_archive(..., parent=)` keeps its
  own limits and draws only from the totals of the nest. One made by `open_nested`
  shares everything, because every level runs at once. Both count toward the depth
  (`internal/nesting.py`).
- **Member numbers.** The inner reader numbers its members from the outer listing's
  next one. This is why every span has to be yielded, in order.
- **Going back.** On a source that can seek, the data of `take()` is read through a view
  of the source. The idle walk can then open an earlier member of the inner archive
  that it is in, without starting again.
- **From an indexed reader.** `open_member` calls `open_nested` over the same bytes, and
  gets the one span that is being opened. archivey reads the inner archive up to it and
  reports nothing twice. The walk is kept when the member's stream is closed. A pass in
  order reads each inner archive once.
- **Borders.** `under=` and `keep_out=` are checked in `internal/nested_borders.py`. A
  name is compared in the form that any extraction policy or file system could give it,
  and symlinks are followed by their text and through the inner archive's own links.
  With `keep_out=`, each step costs one against `max_members`, so a chain of links
  cannot make the check slow. With `under=` alone no target is followed, because a
  member below any symlink is refused already.

## 3. Passwords

A plugin never sees `password=`. It hands over a `NeedsPassword`, and
`internal/plugin_passwords.py` runs it through the loop that the built-in readers use.

- **Order.** First the password that last unlocked something in this archive, then those
  given, then the callback. A password becomes that first one when it was `CONFIRMED`,
  or when there was no other to choose from.
- **What `CONFIRMED` takes.** Evidence as strong as a CRC-32 over four bytes. The first
  confirmed password ends the search, so a weaker check that says `CONFIRMED` would
  hide the right password behind a wrong one. The magic of gzip in a decrypted block is
  not enough, and neither is a CRC-32 over three bytes.
- **What is locked during the callback.** The adapter lets go of the lock around the
  plugin's calls while the caller's callback runs, so the callback may take as long as
  a person does, and other members can be read. The lock that orders a listing stays
  held. A call that would wait for that listing raises when it comes from the callback
  and waits when it comes from another thread ([`concurrency.md`](concurrency.md)).
- **No call is repeated for a password.** `open_member` runs once and its `then` once,
  however many passwords are tried. What was tried is kept with the request.
- **Opening again.** The password that won is kept for each request, by the call that
  made the request and its place in that call. A stream that is opened again for a seek
  first tries the password *it* was read with, even when another open has since found a
  different one, and it never asks the caller. Two open streams of one member can have
  different passwords after a weak check, and neither may change its bytes. An idle walk
  is used for it only when it was unlocked with the same passwords.
- **A new open** lets an unconfirmed password compete with the others again, because a
  better one may have been confirmed since.
- **The verdict stays with the data.** Two streams of a member can have two verdicts.
  Under `INCONCLUSIVE`, only a checksum that archivey computes becomes the "wrong
  password or damaged" error. A `CorruptionError` that the plugin's own stream raises
  and a source that ends early stay what they are.

## 4. Codecs

- **Seek points.** The points a decoder reports, those of `seek_index` and those of
  `further_stream_restarts` go into the one seek table that archivey's own codecs use,
  with its caps ([`seeking.md`](seeking.md)). An index is taken one block at a time,
  so that a file of millions of tiny blocks costs no more memory than the caps. An
  index with a block at or past the end of the data is dropped and reported, because a
  plugin may copy an offset from a damaged header; archivey's own indexes cannot give
  one.
- **Why a block's state is limited to 256 bytes of plain values.** It is kept for each
  block, compared between decodes, and sent to a decoder child. The charge is fixed and
  at least what CPython uses.
- **What archivey lends is given back.** A decoder child behind `speedup()`,
  `core_decompressor()` or `native()` returns when the stream closes, or the reader for
  a reader's own `speedup()`. It also returns when `decompressor()` or the reader's
  `open` raises. Each decompressor has a list of its own, so two that compare equal are
  not mixed up.
- **A library that is found but broken** is remembered for each place it can run in, the
  caller's process or a decoder child, because it can fail in one and work in the other.
- **What a call says about a ZIP member**: its method number and flags.
- **A probe that decodes** is charged to detection's budget before the read. A
  `ResourceLimitError` from its `ProbeContext` means "cannot tell"
  ([detection](detection.md)).
- **A call built by hand**, in a plugin's own tests, works with default settings: it
  records no usage, and what needs an open archive is refused or does nothing, as each
  docstring says.

## 5. Decisions

All are the maintainer's, from October to December 2026.

- **A plugin is a small class that archivey calls, not a subclass of its own reader.**
  Rejected: making `BaseArchiveReader` public. Every internal hook would become a
  promise, and a plugin that overrides one could break a guarantee without an error.
- **The password loop is archivey's.** Rejected: giving the plugin the candidates. Who
  is asked, how often, and which password goes first would be each plugin's job.
- **archivey builds every stream.** A codec gives a decoder, and may tell where it can
  start again. Rejected: a public hook that returns a whole stream, since a plugin could
  then leave out the limits and the checks at the end.
- **No cipher functions.** A reader asks for `cryptography` with `require_library()` and
  uses it directly. Rejected: a name in archivey for each cipher, where the next format
  would need another.
- **One `NativeError` for every native library**, the same in the caller's process and
  from a child. Rejected: the library's own exception in one and a stand-in in the
  other, and a subclass for each codec, which the child would have to know.
- **A package's native code shares the pool of decoder children with archivey's own.**
  Rejected: a pool for each library, which starts more processes. An installed package
  already runs in the caller's process, so it protects nothing more.
- **`speedup()` is for `archivey-speedups` only.** Most of its functions are no
  decoders (checksums, block functions), and each has a revision that archivey checks.
  Other native code goes through `native()`.
- **A codec reports what a file's header stores as a record**, and archivey decodes the
  name and fills the member. Rejected: a hook that writes the member, since names would
  then be decoded by more than one rule.
- **A plugin has no diagnostic codes of its own.** The codes name problems that any
  format can have, and any reader may report them. It can change when a format needs
  one.
- **Options of a format are one typed object in `format_options=`.** Rejected: a mapping
  of names and values, where a typing mistake shows late.

## 6. Where the tests are

`test_format_api*.py` and `test_codec_api*.py`, one file for each area of the interface.
`test_open_nested.py`, `test_nested_archives.py` and `test_nested_random_access.py` have
the nests. `test_plugin_modules_use_public_api.py` checks that the readers that will
leave archivey import public names only.
