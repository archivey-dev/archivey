# Errors and arguments

**In one minute.** An `ArchiveyError` is about the archive, or about something archivey
needs to read it. An `ArchiveyUsageError` is a mistake in the calling code, and is
deliberately not an `ArchiveyError`. A `PluginError` is a bug in a format or codec
plugin, and is neither. Disk and network errors keep their own type. The
guide's [errors and diagnostics](../guide/09-errors-and-diagnostics.md) page draws the
tree and says how a library's error is translated, [blind exception
handlers](exception-handlers.md) says when code may catch everything, and users read
[`docs/errors-and-diagnostics.md`](../../docs/errors-and-diagnostics.md). The docstrings
of `archivey/exceptions.py` say what each type means.

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows and the section
they link to by name are the contract. Rows also stated in `docs/` change only together
with it. Everything else on this page describes how it works today and may change. What
a *member* raises when it is damaged, encrypted or cut is on its format's page.

**What to catch**

| Guarantee | Why |
| --- | --- |
| A problem with the archive, a missing package or program, a limit and a diagnostic the policy raises on are all `ArchiveyError`s, and a mistake in the calling code is an `ArchiveyUsageError`, which is not | A program that skips bad archives with `except ArchiveyError` must not skip its own bugs |
| [**A bug in a plugin is a `PluginError`**](#a-plugins-bug), neither an `ArchiveyError` nor an `ArchiveyUsageError`. It names the plugin's class and the package that ships it | A program that skips bad archives must not skip a good one because of a broken plugin, and its user must know whom to tell |
| An error of the disk, the network or the caller's own source keeps its type: `FileNotFoundError` for a missing archive or volume, `PermissionError`, the `OSError` of a failed read, and a type archivey takes for damage when its own decoder raises it, such as `zlib.error`. So do `MemoryError` and `KeyboardInterrupt`. Opening a volume with no file descriptor left is the exception: it raises `ResourceUnavailableError`, with the `OSError` as its cause. The other exception is an `EOFError` from a source: it raises `TruncatedError`, from opening, listing and reading alike | A dropped connection reported as a damaged archive makes the caller throw away a good file. Files, pipes and sockets end with `b""`. What raises `EOFError` is a decompressor given as the source, such as `gzip.GzipFile`, whose own data was cut short |
| A public type exists only where a caller would act differently, and each stays under the parent it has | `except ReadError` keeps catching what it catches today |
| `CorruptionError` covers every kind of damage. `TruncatedError` under it is a best guess that the data was cut short | A caller may fetch the file again on a `TruncatedError`, and must catch the parent to handle damage at all, since a cut and damage can look the same |
| A recognised archive with a damaged, cut or encrypted header raises a `ReadError` type from `open_archive()` too. `OpenError` means that reading could not start: no known format, a source that cannot seek where the format needs it, or a volume that is not a regular file | The same damage is handled in one place, wherever it is found |
| An unknown method, codec or version number is `UnsupportedFeatureError`, also when no checksum covers the header it was read from and damage could be the real cause. The message then says so | The caller may look for another tool, and must be able to see why that could fail |
| `ResourceUnavailableError`, a `ResourceLimitError`, means the system ran short and no configured limit was passed | Raising a limit cannot help there, and running again with more memory can |
| `SourceChangedError` means a remote file changed while it was read. It is no damage | The caller opens it again |
| `PackageNotInstalledError.missing` names the missing package or program as data. It is empty only when a program is there but cannot start | A program can offer to install it without reading a message |
| An archive whose list of members is damaged never looks like a complete, shorter one: `members()` raises, iterating gives the members found and then raises, and `members_report()` returns both the members and the error | A short list looks exactly like a full one. A cut that leaves nothing wrong to see is a diagnostic instead (`docs/errors-and-diagnostics.md`, Damaged archives) |
| An empty file, or one that holds only the start of a signature, raises `TruncatedError` when its name or `format=` says ZIP, 7z or RAR. An empty file is the same for a TAR and the compressed formats | It is the usual result of a download that stopped at once, and "not a ZIP archive" would hide that |
| A limit on the listing raises from `members_report()` too | Nothing is damaged, and the caller chose where to stop |
| `DiagnosticRaisedError.diagnostic` is the diagnostic that was raised on, and it stops `extract_all()` whatever `on_problem` says | The caller asked for that code to stop the program |
| [**A failure on a guessed format says so.**](#a-guessed-format) `format_unconfirmed=True` when nothing but one guess said what the format is | "This may not be an archive at all" is another message to a user than "your archive is damaged" |

**What an error carries**

| Guarantee | Why |
| --- | --- |
| `archive_name`, `member_name`, `link_target` and `source_format` say what was being read, as far as archivey knows, and are the raw values | A program that acts on a member needs its real name |
| `message`, `str()`, `repr()` and `args[0]` of every archivey error have control characters escaped, so a member's name cannot move the cursor or fake a line, also in a traceback that Python prints itself. `raw_message` is the text without escaping | An error reaches a terminal by ways no program controls |
| When archivey translates a library's error, that error is the `__cause__` | It is what a bug report needs |
| An archivey error survives `pickle` and `copy` with its message and attributes. As for any Python exception, a pickle or a copy drops `__cause__` | Archives are often read in worker processes |

**Arguments**

| Guarantee | Why |
| --- | --- |
| A wrong argument raises at the call the caller wrote, before anything is written, and the message names the argument. It raises before anything is read too, unless the value can only be judged by looking at the source, such as a `format=` for a directory. The error is an `ArchiveyUsageError` that is also a `TypeError` for a wrong type, or a `ValueError` for a refused value | The mistake shows where it was made, and not in the middle of an extraction. Code that catches the builtin works |
| A call that is wrong only because of what the reader is doing (closed, in another mode, busy) raises a plain `ArchiveyUsageError`, neither a `TypeError` nor a `ValueError`. The work already running goes on, except that a `stream_members()` pass ends when `next()` is called while another thread is still in a call on the stream it gave | Nothing is wrong with the argument, and one mistaken call should not break the correct one |
| **A value that would switch a guard off unseen is refused**: `None` where the field is not optional, NaN or infinity, `True` for a number, `"false"` or `0` for a flag | The program would run without the limit it believes it set. `None` stays the way to switch off a limit that allows it |
| An option with named choices takes the choice or its name as a string, in any case, with `-` or `_`. A string that is no choice raises and lists the ones that are | Options often come from a config file or a command line. An unknown word must never fall through to a default such as "replace" |
| A single string where a collection is expected (`members="a.txt"`) raises | Python would read it as a list of letters, and the call would extract nothing without a word |
| An empty path raises, for a source and for a destination | It is usually an unset variable, and Python reads it as the current directory |
| What Python users expect keeps its type: `KeyError` for a name the archive does not have, `io.UnsupportedOperation` for a seek a stream cannot do, `ValueError` for a closed stream | Member streams and lookups work with code written for files and dictionaries |
| `ArchiveyUsageError.refused_member_type` is the member's type when `open()` or `read()` refused it because it is not a file | A caller can skip a directory without asking first or reading the message |

### A plugin's bug

`PluginError` is raised when a format or codec plugin breaks the interface of
`archivey.formats` while an archive is detected, opened, listed or read: a walk that
yields something else than a `MemberSpan`; a reader, listing, member data, metadata
record, decompressor or decompressed output of the wrong type; a `ReaderContext` call
where it may not be made. Not every value is checked: a decompressor's `eof` and
`needs_input`, and what `translate_exception()` returns, are used as they are.

- `plugin` is the name of the handler class, and `provider` the package that ships it,
  as `FormatInfo.provider` says it. Each is `None` when archivey does not know it, and
  the message ends with them. A codec's bug names the codec's handler, also when a format
  plugin's member uses that codec.
- No `translate_exception()` is asked about it, so a plugin cannot turn its own bug into
  a `CorruptionError`.
- The command line prints it as one line and exits with status 1.

These keep their own errors:

- a class that `register_format()` or `register_codec()` refuses, a call on a context
  that archivey did not build, and a call after the reader closed: `ArchiveyUsageError`;
- a negative size given to the walk's stream, and a value `StoredMetadata` cannot hold:
  `ValueError`, which `translate_exception()` may map, since the value may come from a
  damaged file;
- a stream that returns more than it was asked for: `ValueError`, since it may be the
  caller's own source;
- an exception that the plugin's own code raises: that exception, or what
  `translate_exception()` makes of it.

### A guessed format

The flag is set on a damage or limit error, at open or on a read, from `open_archive`
and `open_stream` alike, in two cases:

- a check of the contents suggested the format, and nothing else agreed with it (zlib,
  Brotli and `.lzma` data, which have no signature);
- only the file name gave the format, and the contents confirmed nothing, as for a file
  of zeros named `backup.gz`.

The type of the error stays the same, the message says that the format was not
confirmed, and a diagnostic is recorded: `PROBE_FORMAT_UNCONFIRMED` for the first case
and `EXTENSION_FORMAT_UNCONFIRMED` for the second. A policy that raises on that
diagnostic still gives the typed error, not a `DiagnosticRaisedError`. A format
confirmed by its signature, or by a file name that agrees with the contents check, never
sets the flag. The open itself is not refused, since the guess is often right.

## 1. How the flag is decided

The question is whether there was any evidence beside one guess, and not how strong the
guess was. So `DetectionConfidence` plays no part, and can be tuned without changing
which errors are marked. When the flag followed `GUESS`, 68 of 128 measured wrong
guesses went unmarked. What counts as agreement is the exact opposite of what raises
`FORMAT_EXTENSION_CONFLICT`, so one rule decides both (`_extension_corroborates`). A TAR
header found inside the decompressed start counts too, and so does a header that checks
itself. The [detection](detection.md) page has the steps.

A read stopped by a limit is marked as well. The `.lzma` guess can read four arbitrary
bytes as a dictionary size of gigabytes, and an unmarked refusal would advise raising
the limit for a file that was never an archive.

The message never says that nothing was read, because a read may already have given out
bytes when the decoder fails.

## 2. How messages are escaped

Escaping twice doubles the backslashes, so it happens once, when the error is built, and
everything put into a message goes in raw. The docstring of `ArchiveyError` lists the
helpers (`quoted()`, `exception_detail()`, `display_path()`), and
`tests/test_escaping.py` checks that code uses them. A log record is not escaped, so
`%r` is right there and wrong in an error.

## 3. How arguments are checked

`internal/arg_checks.py` refuses wrong types, `internal/enum_args.py` turns strings into
choices, and `ArchiveyConfig` and the `*Limits` types check their fields when they are
built. The code behind the boundary compares choices with `is`, so a string that got
past it would match nothing and take the last branch: for `overwrite` that is "replace".
This is why every public call converts first.

The values of these choices are public, since a caller may write them as strings: a
renamed value is a breaking change. Each choice type has a `Literal` alias
(`OverwritePolicyStr`) with every value and its dash form, so a type checker accepts
them and still catches a misspelling. Tests fail when an alias and its type disagree, or
when two choices would read as the same string. The command line converts through the
same helper.

## 4. Decisions

- **A string is accepted for a choice, and converted at the call** (maintainer,
  2026-09-20), for scripts and notebooks that no type checker sees. The price is that
  the values cannot be renamed. Rejected: refusing strings, and `Enum._missing_`, which
  does nothing for a value that never goes through the constructor.
- **Usage errors are outside the tree** (ADR
  [0012](../decisions/0012-usage-errors-outside-archiveyerror.md)), and the two private
  subclasses exist so that `except TypeError` works too
  ([DR-15](../design-rules.md#dr-15-usage-errors-are-for-what-the-types-cannot-rule-out)).
- **`TruncatedError` is a kind of `CorruptionError`.** From the bytes alone a decoder
  often cannot tell a cut from damage that decodes short.
- **One type for every refused member** (`FilterRejectionError`). A caller does the same
  for a path that escapes and for a device file, so the reason is in the message.
- **A file name that agrees keeps the flag off** (maintainer, 2026-09-25). The other
  design, where only the contents count, was looked at and not taken: a cut `x.br` would
  then be reported as "maybe not Brotli".

## 5. Verify

```bash
./scripts/test.sh tests/test_argument_boundary.py tests/test_error_context.py \
    tests/test_escaping.py tests/test_enum_arguments.py \
    tests/test_probe_provenance_unconfirmed.py tests/test_plugin_error.py
```
