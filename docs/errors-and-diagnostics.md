# Errors and diagnostics

Archivey tells you about problems in two ways. An exception means it couldn't give you a correct
answer, so it stopped. A diagnostic means the answer is correct, but something along the way is
worth knowing, such as a password that wasn't needed or a timestamp that was invalid and is
`None`.

## Exceptions

```python
try:
    with archivey.open_archive("maybe.7z") as archive:
        archive.extract_all("out/")
except archivey.ArchiveyError as e:
    print("Could not extract:", e)
```

Every problem with the archive, or with something archivey needs in order to read it, raises a
subclass of `ArchiveyError`. These are the ones you're most likely to handle:

| Exception | Raised when |
|---|---|
| `CorruptionError` | The archive's data is damaged. Its subclass `TruncatedError` means the data seems to end early, most often because a download stopped, so fetching the file again or resuming the download may help. That's a best guess from the bytes, so catch `CorruptionError` to handle both |
| `EncryptionError` | A password is needed and none was given, or none of the ones given works |
| `FormatDetectionError` | The file isn't in a format archivey recognizes |
| `UnsupportedFeatureError` | The format is recognized, but this archive uses something archivey can't handle, such as an unknown compression method |
| `PackageNotInstalledError` | The archive needs an optional package or program that isn't installed. The message names it, and `missing` lists it as data |
| `ResourceLimitError` | The archive went over one of the [limits](security.md#hardening). Its subclass `ResourceUnavailableError` means the system ran short instead, for example the out-of-memory killer ended a decoder, so raising a limit won't help |

The [reference][archivey.ArchiveyError] lists the rest, such as `ReadError`, the parent of
the first two.

Damage can look like something else, and then the exception names what it looks like. In an
encrypted member, a format with no reliable password check can't tell damaged data from a wrong
password, so it raises `EncryptionError`. That's the case for 7z, for RAR 4 and older, and for the
old ZIP encryption, whose check is a single byte. WinZip AES and RAR 5 check the password on its
own, so damage there raises `CorruptionError`. A damaged header field that nothing else checks, such
as a ZIP entry's compression method, can look like a feature archivey doesn't support and raise
`UnsupportedFeatureError`. Either way, you can't use the file.

If reading fails and the format was only a guess, the exception has `format_unconfirmed=True`. That
happens when nothing in the file confirmed its format, so archivey went by the file name, or when
the format has no reliable signature and only a check of the contents suggested it, as for zlib or
Brotli data. The file may not be in that format at all, such as a file of zeros named `backup.gz`,
rather than a damaged one.

Errors that aren't about the archive also pass through as themselves. A missing file raises
`FileNotFoundError`, and a disk or permission error while reading or writing raises `OSError`, so
catch `OSError` next to `ArchiveyError` if your program cares about both.

If you pass your own stream to archivey, an exception that the stream raises while archivey reads it
also comes through as itself, whatever its type, so `except ArchiveyError` doesn't catch it. There
are two exceptions. `EOFError` becomes `TruncatedError`: streams such as `gzip.GzipFile` raise it
when their own data is cut short. And if you close the stream before you are done with the archive,
the next read from the archive raises `ArchiveyUsageError`.

Any other exception type from inside archivey is a bug, and we'd like to hear about it.

??? note "Why not turn every error into an `ArchiveyError`?"
    Archivey translates the library errors it knows about, such as those for damaged data, a wrong
    password or a source that can't seek, and lets any other error through unchanged. Converting
    every error would let a single `except ArchiveyError` handle everything, but it would hide the
    cases nobody has looked at yet. A library failing in a way we didn't know
    about, or a bug in archivey itself, would look like a damaged archive. You might discard a good
    file, and we would never hear about the problem. When the unknown error comes through as itself,
    it gets noticed and reported, and we can then translate it properly.

Exception messages are safe to print. Control characters from the archive, such as a member name
built to move the terminal cursor, are escaped in the message. Attributes like `e.member_name` keep
the raw value. `str(e)` ends with what archivey knows of the archive's path, the member's name and
the format, as in `... (archive='upload.zip', member='a.txt', format=ZIP)`, and `e.message` is the
text before them. Use `e.message` when you show those names yourself or keep paths out of a log.

### Mistakes in the calling code

Mistakes in the calling code raise `ArchiveyUsageError`, which isn't an `ArchiveyError`, so a
catch-all for archive problems never hides a bug. The ones you're most likely to meet are:

- calling `members()`, `open()` or `read()` on a reader opened with `streaming=True`;
- opening a second member stream while another is still open, without `concurrent_operations=True`;
- calling `open()` or `read()` on a directory;
- giving an option a value it doesn't know, such as `policy="strictt"`. The error names the
  accepted values.

[Choosing how to read](reading.md) explains the first two. A source that isn't a path or a file
object raises an `ArchiveyUsageError` that is also a `TypeError`, and asking for a member name the
archive doesn't have raises `KeyError`, as a dictionary would.

### Bugs in a plugin

A format or codec plugin that breaks archivey's plugin interface raises
`archivey.exceptions.PluginError`. The archive may be fine and so may your code, so it is
neither an `ArchiveyError` nor an `ArchiveyUsageError`. Report it to the package that ships the
plugin: the message ends with its name, which is also in `e.provider`, and `e.plugin` is the name
of the plugin's class. An error in the plugin's own code, such as an `AttributeError`, reaches you
as it is.

## Damaged archives

### Damage in the list of members

`members()` raises if the archive is damaged partway through its list of members, and gives you
nothing. Iterating over the reader, or over `stream_members()`, gives you the members before the
damage, then raises. On a ZIP whose central directory is damaged partway, you also get the members
after the damage, found from the header in front of each one's data, before the exception.
`members_report()` gives you both at once:

```python
with archivey.open_archive("damaged.tar") as archive:
    report = archive.members_report()
    for member in report:
        print(member.name)
    if not report.ok:
        print("The list stops early:", report.error)
```

The members in the report can be opened, and after damage `get()`, `open()` and `read()` still
find them by name. The exception is a failed checksum over the whole compressed archive, such as
the gzip trailer of a `.tar.gz`: it covers the files that were listed, so those three calls raise
it for every name. To take the bytes anyway, open a member from the report.

When the listing of a TAR, CPIO or ar inside a compressed stream (`.tar.xz`, `.cpio.gz`) ends on
other damage before the end of that stream, a file found by name before the damage still reads,
but its bytes came out of a stream whose checksum was never reached. The first such lookup reports
`DIGEST_UNVERIFIABLE`. `STRICT` refuses that report, on every lookup by name. Nothing is reported
when the listing reached the end of the compressed stream and its checksum passed, as it does for
a TAR that was cut short and then compressed.

`report.ok` is `True` when the list is complete, and `report.raise_for_failure()` raises the
error that stopped it. Test `ok`, not the report itself: `if report:` always raises `TypeError`. As
a sequence, its truth would only say whether it is empty, and a list of members cut short is not.

??? note "Why does `members()` raise if the archive is damaged?"
    It returns a list, and a shorter list looks just like a complete one, so code that only looks at
    the list would carry on as if the archive ended there. Iterating hands you each member as it's
    found, so the exception at the end still tells you the rest is missing.

A TAR archive cut between two members, or inside a member's header, has nothing left that looks
wrong, so it is listed as a complete, shorter archive with no error. Only the diagnostic
`ARCHIVE_EOF_MARKER_MISSING` shows it, and
[`DiagnosticPolicy.STRICT`](#raising-or-quieting-a-diagnostic) turns it into an exception.

If the signature of one ZIP member's header is damaged, reading that member fails, and the other
members can still be read.

When the header of a RAR member is damaged, archivey does what `unrar` does: it takes the
position of the next header from the damaged one, and goes on if the header there is intact. You
get every member, the damaged one included, and then the exception. The damaged member's data is
still checked against its checksum, but its name, times and other fields could be wrong, so each
read of it records `MEMBER_HEADER_DAMAGED`. Under `STRICT`, reading that member raises and the
other members can still be read.

TAR works the same way. When a TAR header fails its checksum but still has the `ustar` magic,
archivey takes the damaged member's size from it and goes on if the header at that position is
intact (or if it is the end of the archive). The damaged member is listed and records
`MEMBER_HEADER_DAMAGED` on each read. A TAR member has no checksum, so nothing checks its data:
only its size is confirmed, by the intact header after it. From a pipe, or with `streaming=True`,
archivey can look ahead only 4 MiB, so if the damaged member is larger, the list stops there. To
get the rest, save the pipe to a file, or open the file without `streaming=True`.

LHA works the same way. When an LHA header fails its checksum, archivey takes the member's size
from it and goes on if the header at that position is intact, or if the archive ends there. The
damaged member is listed and records `MEMBER_HEADER_DAMAGED` on each read, and its data is still
checked against its CRC-16. ARJ does the same, with a CRC-32.

A SquashFS image stores each file's details in its own place, so when some of them are damaged,
archivey leaves those files out, lists the rest, and then raises an exception that names the first
one it left out. When a folder's details are damaged, everything inside it is left out too.

### Damage in a member's data

Where the format stores a checksum for each member, reading a member from start to end checks it,
and the read that reaches the end raises if the data is damaged. If you stop early, nothing is
checked. A loop that reads in chunks gets every byte that could be read before the error, but those
bytes may be wrong too, since archivey can't tell where the damage starts. Some archives store
nothing to check a single member against, so damage there can go unnoticed:

- A TAR member has no checksum of its own, and the checksum of a `.tar.gz` covers the whole file
  rather than one member.
- ISO images and Brotli, `.Z` and `.lzma` files have no checksums at all.
- `.xz`, `.zst` and `.lz4` files have one only if the program that wrote them added it.

When archivey can't check a member that you'd expect to be checked, such as a 7z member encrypted
without a CRC, it records the diagnostic `DIGEST_UNVERIFIABLE`, which `STRICT` also turns into an
exception.

A damaged member doesn't always raise before its end. Depending on the compression method, damaged
data can decode to wrong bytes with no error, and only the checksum at the end catches it. A member
stored without compression never notices damage on its own.

A cut-off member can also end early without an error. `stream.read(member.size)` then returns fewer
bytes than the member should hold, and the next read raises `TruncatedError`. So code that reads a
member in one call and then stops should check the length it got, or call `read()` once more.

When a read with a size meets damaged compressed data in a file, it first gives you every byte
before the damage, and the next read raises. To find those bytes, archivey decompresses that part
of the member a second time. If you throw a damaged member away anyway, set
`ArchiveyConfig(recover_partial_data=PartialDataRecovery.OFF)` to skip that work: the read that
meets the damage then raises sooner, and some of the bytes just before the damage, at most one
internal step's worth, are lost. Formats whose decoder already returns those bytes at no extra cost
(`.Z`, lzop, bzip3 and the old ZIP methods) still return them. The error is the same at every level.
A compressed tar in a file still gives you every member that ends before the damage, at every level.
bzip2 is the exception: it decompresses whole blocks of about 900 kB, so one damaged byte fails
every member with data in that block, and a small `.tar.bz2` is often a single block.

A pipe can't be read twice, so there archivey can't decompress a second time. A `.tar.gz` and the
formats just named still give you every member that ends before the damage. With xz, zstd and the
other compressions, the decoder step that meets the damage loses its output, up to 64 KiB of
decompressed data, so a member that ends in that stretch before the damage can fail too, or the
pass can raise before it reaches that member. bzip2 loses its whole block, as in a file. The same
holds for an RPM's compressed payload. Under PyPy, a `.tar.gz` from a pipe can lose that stretch
too (see [PyPy](install.md#pypy)).

A member whose data is damaged doesn't end a `stream_members()` loop. Its own read raises, and the
loop goes on to the next member, so one pass can find every damaged member in the archive. In a
solid archive the members after the damage in the same solid block fail too, each from its own
read, and with random access `open()` itself can raise for them. The loop raises and stops early
only when the damage is to the archive's structure, such as a TAR cut off inside a member, so that
archivey can't find the next member.

By default, the read that fails a checksum or size check, such as the read that reaches the end of a
ZIP member whose data does not match its CRC, raises and returns none of its own bytes. To get every
byte of such a member and still hear that it failed, set
`ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)`. The read whose check fails then
returns its bytes, and the next read raises the same error. Keep reading until a read returns `b""`
or raises: a single `read()` of the whole member returns its bytes without raising, and
`member.verified` stays below `CHECKSUM`. Extraction with `on_problem="keep_partial"` reads this
way whatever the config says.

No option makes archivey check a member before handing you its bytes. If you must never use
unchecked data, read the whole member into memory or a temporary file first, and use it only once
the read has finished without an error.

### What has been checked

A member tells you what has been checked so far. `member.verified` is a `Verification` level,
and `member.verifiable` is the most a read from the start to the end can reach if the archive
isn't damaged. Every member has a `verifiable` from the listing, but treat it as provisional
until a stream of the member opens its data: it can settle then, lower or higher. Above `NONE`,
`member.verified == member.verifiable` means every check the member carries has passed; at `NONE`
nothing was proved, not even that the data is complete. A read
that proves more raises them on the member in place. A member stream reports the same two values
as its member, whether or not it has started reading, and an `open_stream()` stream, which has no
member, reports its own.

!!! warning "Experimental"
    `Verification`, `verified`, `verifiable`, `stream.verify()`, `reader.verify_all()` and the
    `VerifyReport` it returns are experimental and outside the
    [stability policy](versioning.md): any release, a patch
    release included, may change or remove them, their levels, names or meaning. The checks
    themselves are not experimental: a read that fails one raises as before, whatever level
    the stream reports.

| Level | What has been checked |
|---|---|
| `NONE` | The member is encrypted and its password isn't confirmed: not yet, or only by a check that a wrong password can pass by chance |
| `UNLOCKED` | The member isn't encrypted, or its password passed a reliable check. A member with no data of its own, such as a link or a directory, stops here |
| `LENGTH` | A read reached the end, and the length and the end of the data were as expected |
| `CHECKSUM` | A checksum stored with the data matched every byte |

The levels are ordered, so you can compare them:

```python
with archive.open(member) as stream:
    data = stream.read()
    if stream.verified < stream.verifiable:
        ...  # a check this member carries didn't run
```

A member with no checksum of its own, such as a TAR, ISO or `.lzma` member, stops at
`LENGTH`. A gzip, bzip2, lzip or zlib file reaches `CHECKSUM` from its own checksum when it's
read from the start with no seek in between. An `.xz`, `.zst` or `.lz4` file carries a check
per stream or frame only if the program that wrote it added one. It reaches `CHECKSUM` when every
stream or frame in it carries one, read the same way; one without a check keeps the whole file at
`LENGTH`. Each stream or frame says whether it carries a check only in its own header, so the
file's `verifiable` is `CHECKSUM` until a read finds one without a check, and then becomes
`LENGTH`.

An encrypted member whose password was accepted only on a weak check, such as the one-byte check of
old ZIP encryption, also depends on a read to the end. Its `stream.verified` stays `NONE` until its checksum
matches. If you close its stream before the end, or seek past bytes without reading them, archivey
logs `ENCRYPTED_MEMBER_UNVERIFIED`, since the bytes you read may come from a wrong password.
Encrypted ZIP members are the exception for seeks: their check holds across them.

A 7z archive can compress several files together in one folder and store one checksum for the
whole folder and none for each file. Each of those files has `verifiable` at `CHECKSUM`, but
stops at `LENGTH` when you read it alone, `stream.verify()` included. They all reach `CHECKSUM`
once a read of the whole folder, in order from its start, matches the folder's checksum. A
`stream_members()` pass that reaches the end of the folder does that, and so does `verify_all()`,
which reads such a folder again until its checksum has matched, also after
`seekable_members=True` reads of each file. If the folder's checksum does not match, a read of the folder's last file raises
`CorruptionError` once it reaches that file's end, even when that file's own bytes are intact, and
`verify_all()` returns each file that checksum covers with that error. A file with a checksum of
its own is left to it: when the last file's own checksum fails, its read raises that error
instead. The covered files stay at the level their own reads reached. Damage that stops the
decode before the folder's end means the checksum can't run at all: the files before the damage
stay at `LENGTH` below their `CHECKSUM`, and `verify_all()` returns them too. In an encrypted 7z
folder, a file whose checksum matches also confirms the password for the other files of that folder, though
not for other folders, which can use another password. A file you read before that confirmation
keeps the level it had; calling `verify_all()` again reads it once more.

### Checks after a seek

If you opened the archive with `seekable_members=True` (see [Choosing how to read](reading.md)),
most seeks keep the checksum check: a seek back, a seek to or past the end, and a seek forward that
the next read has to decode its way through anyway. Bytes you read again after a seek back aren't
checked a second time. A seek forward that jumps over bytes without decoding them, and lands before
the end, stops the checksum check once you read on from there. That happens in a member stored
without compression, through the `seekable` accelerator when it has a restart point between
what you've read and where you seek to, and in a `bgzip` file or a Seekable Zstandard file, which
list their restart points up front. The blocks or frames jumped over are never decompressed, so
their own checksums aren't checked either. Seeking back to a point you had already read up to brings
it back. The length is still checked after a jump, and damage the decompressor itself notices still
raises. Once a read has raised, a later read that reaches the end raises the same error, even after
a seek, so seeking back can't hand you the damaged member as if it were complete.

After seeks, `stream.verified` shows whether the checksum still ran. If it's below
`stream.verifiable` once you've read to the end, a seek back to the start and a read to the end
runs every check.

### One checksum over many files

A compressed TAR, CPIO or ar archive, such as a `.tar.gz`, `.cpio.xz` or `.a.bz2`, has one
checksum for the whole compressed stream, checked at its end. Its files have `verifiable` at
`CHECKSUM`, and a file you read to its end is at `LENGTH` until then. Once something reads the
archive to its end and that checksum matches, every file in it reaches `CHECKSUM`, whether or not
you read it: listing the archive does that, and so does a `stream_members()` pass that runs to the
end. Two kinds of file reach it only through a read of their own: a sparse TAR file, whose holes are
not stored bytes, and a file in a CPIO of the `crc` variant, which has a checksum of its own that
can fail when the other one passes. When the read to the archive's end finds the
stream carries no checksum (an `.xz` written with no check), the `verifiable` of the files in it
falls to `LENGTH`, since no read can do better; a file that an earlier stream's checks already
covered keeps `CHECKSUM` (below). Damage never lowers it: when the checksum fails, or the
archive is cut or damaged before it, the files stay below `CHECKSUM` and `verify_all()` returns
them.

A `.tar.bz2` or `.tar.bz3` archive also has a checksum for each block it is compressed in, and so
does a `.tar.xz` written in several blocks, as `xz` does when it compresses with more than one
thread. A `.tar.gz`, `.tar.zst` or `.tar.lz4` made of several parts that each have a checksum, as
`bgzip` and `pzstd` write, works the same way, and so do compressed CPIO and ar archives
(`.cpio.xz`, `.a.bz2`). A file reaches `CHECKSUM` as soon as every block its data lies in has passed
its check, without waiting for the end of the archive. That needs a decompressor that says which
blocks passed. The accelerator for gzip and bzip2 doesn't, so when it decompresses the archive, no
file reaches `CHECKSUM` before the end of the archive, as above. Under `AUTO`, it can be used for a
`.tar.bz2` file on disk of 1 MiB or more, or a `.tar.gz` of 16 MiB or more, and `use_rapidgzip`
turns it on or off. If a later block is damaged, the files in the earlier blocks keep `CHECKSUM`,
except, in a `.tar.xz`, the files that end in the block right before the damage: an xz block counts
as checked only once the decompressor is past its end. `verify_all()` still returns the files that
kept `CHECKSUM`, because without the check at the end of the archive a block can be missing. A file
that spans a block cut out whole has passed every block check with the wrong bytes.

Only bzip2 and xz have a check at the end that finds a missing block. Nothing in a `.tar.gz`,
`.tar.zst` or `.tar.lz4` of several parts says how many there should be. The same goes for bzip2
and xz files joined into one, as `pbzip2` writes: each has its own check at its end. When a whole
part is missing and what is left is still a valid archive, every check passes.

### Checking without keeping the bytes

To check a member without keeping its bytes, call `stream.verify()`. It runs every check a read
to the end runs, throws the bytes away, and returns `stream.verified`. What it does to the
stream depends on whether the stream can seek. A member stream can seek only when the archive
was opened with `seekable_members=True` (see
[Seeking inside a member](reading.md#seeking-inside-a-member)), and an `open_stream()` stream
only with `seekable=True`. So by default, `verify()` consumes the stream:

- **A stream that can seek** is left as it was. `verify()` reads what the check needs, from the
  start again if a seek kept an earlier read from covering every byte, then goes back to where
  the stream was, so the next `read()` returns the same bytes. Going back to the middle of a
  compressed member decodes it again up to that point, so that call can cost two decodes.
- **A stream that can't seek**, such as one from `reader.open()` by default, `stream_members()`
  or a pipe, can't go back. `verify()` reads it to the end, unless the member is already at the
  level it aims for, and a later `read()` raises `ArchiveyUsageError` either way. If you need the bytes too, read them instead: the
  read runs the same checks.

`stream.verify()` aims for `verifiable`. When the member has reached it already, for example
after `verify_all()`, it reads nothing. `stream.verify(password_only=True)` stops as soon as the
password is confirmed: at once for a member that isn't encrypted or whose password passed a
reliable check. A member whose password passed only a weak check, such as ZipCrypto's one-byte
check, is confirmed only by its checksum, so that call reads the whole member. A failed check
raises what the read would raise:

```python
with archive.open(member) as stream:  # can't seek by default: verify() consumes it
    if stream.verify() < stream.verifiable:
        ...  # a check this member carries didn't run
```

To check every member, call `reader.verify_all()`. It reads each member as `verify()` does and
keeps going when one fails. It returns a `VerifyReport`, whose `ok` is `True` only when every
check passed and nothing else suggests that the archive is damaged or incomplete:

```python
report = reader.verify_all()
if not report.ok:
    for member, error in report.failures:   # each member that failed, with its error
        print(member.name, error)
    if report.structure_error:              # damage that stopped the walk through the archive
        print(report.structure_error)
    for sign in report.damage:              # signs of damage that failed no check
        print(sign.message)
# Or, to raise the first problem instead:
reader.verify_all().raise_for_failure()
```

Afterwards every member that didn't fail has `verified == verifiable`. A member it had no
password for is a failure with its `EncryptionError`; a second call reads the failed members
again and asks the password input again.

Damage that stops archivey finding the next member, such as a ZIP cut inside its list of members,
ends `verify_all()` without raising. It's `report.structure_error`, the same error as
`members_report().error`, and the members after it were never checked. When a checksum over the
whole compressed archive fails, such as the gzip trailer of a `.tar.gz`, every file is a failure
with that error. The checksum may cover only some of the files, as in a concatenated `.tar.gz` or
a `.tar.zst` of several frames, and nothing says which ones, so archivey reports them all rather
than pass a damaged file. On a streaming reader `verify_all()` is the one pass, and
`members_report()` returns what it listed without reading again.

`report.diagnostics` holds the diagnostics from listing the archive, whether you listed it before
the call or not, and those recorded while checking the members. Other earlier ones, such as those
from detecting the format or reading a member, stay in `reader.diagnostics`.

### Damaged or possibly incomplete

Some damage fails no check. A TAR cut exactly between two members lists as a shorter archive whose
members all pass, and only the diagnostic `ARCHIVE_EOF_MARKER_MISSING` shows the cut. Each
diagnostic code has a `group` that says what it tells you, and the codes in
`DiagnosticGroup.DAMAGE` say that the listing may be incomplete or a member's data or fields may be
wrong or unchecked. `report.damage` has the first diagnostic of each such code found since the
archive was opened, and `report.ok` is `False` when there is any.

A sign of damage isn't proof. Extra bytes after the end of an archive are one too, and some writers
leave out the end marker of a TAR, and then the whole archive is there but `ok` is `False`. To
accept those archives, ignore the code when you open them:

```python
from archivey import ArchiveyConfig, DiagnosticPolicy
from archivey.diagnostics import DiagnosticCode

config = ArchiveyConfig(
    diagnostic_policy=DiagnosticPolicy(ignore=[DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING])
)
with archivey.open_archive("old.tar", config=config) as reader:
    whole = reader.verify_all().ok
```

Diagnostics of other groups don't change `ok`: a name that displays as a different one is in
`DiagnosticGroup.NAMES`, since the archive isn't damaged, though `DiagnosticPolicy.STRICT` refuses
it. The [reference][archivey.diagnostics.DiagnosticGroup] lists the groups. A code that your
[policy](#raising-or-quieting-a-diagnostic) raises on stops `verify_all()` with
`DiagnosticRaisedError`.

If you read the members in a `stream_members()` loop instead of calling `verify_all()`, look for a
sign of damage yourself once the loop ends:

```python
from archivey.diagnostics import DiagnosticGroup

damaged = any(code.group is DiagnosticGroup.DAMAGE for code in reader.diagnostics.counts)
```

A member whose data fails its check raises from its read there and leaves no diagnostic, so treat
an error from the loop as damage too.

[Damaged members](extracting.md#damaged-members) covers what extraction does.

## Diagnostics

Each diagnostic, such as one for a name with characters that make it display as a different one,
has a `code` to check for, a `message` meant for people, and a `context` with details such as the
member's name, kept raw as in `e.member_name`. Archivey keeps them in a few places, depending on
what you called:

| After | Read them from |
|---|---|
| Opening, and anything on the reader | `archive.diagnostics`: everything since the archive was opened |
| `archive.open(member)` | `stream.diagnostics`: that one read |
| `extract_all` | `report.diagnostics`: that one call |
| `members_report()` | `report.diagnostics`: that one listing |
| Any listing | `member.diagnostics`: the ones about that member |

To find the diagnostics about a member, read `member.diagnostics`, or compare `context.member_name`
with `member.name`. Don't search the messages for the name: a message from a format plugin, such
as the CPIO, RPM, ISO, CAB and XAR readers, can quote a member's name as the archive stores it,
such as `'./dev'` for the member listed as `dev`.

All but the last are summaries: `counts` has an exact count for each code, and `retained` keeps the
records themselves. An archive keeps at most 256 records by default, counting those attached to
members, and `max_retained_diagnostic_references` in `ArchiveyConfig` changes that; it is a setting
that [any release may change](versioning.md#what-counts-as-the-public-api). The first record
of each `DAMAGE` code is kept on top of that limit, for `report.damage`, unless the policy ignores
the code.

??? note "Why a cap?"
    A crafted archive can have a problem in each of a million members, and a record for each would
    take memory that the listing limits don't count. `counts` stays exact either way.

Each diagnostic is also logged as a warning on a logger under `archivey`, such as
`archivey.normalization`, so a script that calls `logging.basicConfig()` prints a line for each. To
handle them as they happen instead, pass a function as `on_diagnostic=` to `open_archive`,
`open_stream` or `detect_format`. Archivey calls it with each [`Diagnostic`][archivey.Diagnostic]
as it's recorded, the same record the summaries keep. An exception it raises stops the operation
and reaches your code. An archive opened from a member with `parent=` reports to the same
function unless you pass it one of its own.

Eight codes are logged at INFO rather than as a warning, because they don't report a problem with
the archive:

- `STREAM_REWIND_REDECOMPRESSES` and `SOLID_OPEN_REDECOMPRESSES` report how your code reads the
  archive: seeking back in a compressed stream, or opening members of a solid 7z or RAR archive out
  of order, so the same data is decompressed again.
- `SEEK_TABLE_THINNED` says a compressed file's seek index grew past what archivey keeps, in
  entries or in a plugin codec's block states, so a seek may decompress further. The index is
  intact.
- `MEMBER_NAME_DUPLICATE` and `MEMBER_READERS_DISAGREE` report shapes that ordinary archives have
  and that other tools read differently, such as two members with one name. They matter when you
  compare archivey with another reader.
- `SOURCE_CHANGE_UNDETECTABLE` is recorded each time you open a remote archive and archivey can't
  tell whether the file is replaced while it reads.
- `MEMBER_METADATA_DROPPED` says what the format you write to can't hold.
- `SALVAGE_UNAVAILABLE` says how archivey took your salvage request, not what the archive holds.

`logging.basicConfig()` and the `archivey` command without `-v` show only warnings, so these print
nothing there. They are still counted in `reader.diagnostics`, passed to `on_diagnostic`, and
raised by a policy that names them. To see their log lines, set the `archivey` logger to INFO.

## Raising or quieting a diagnostic

```python
config = archivey.ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
```

With `DiagnosticPolicy.STRICT`, the diagnostics that say the archive itself is unusual, such as a
name that displays as a different one, raise `DiagnosticRaisedError` from the call that found them.
The ones about your own arguments, such as an unused password, and a few others, such as an empty
archive, are only recorded as before. The [reference][archivey.diagnostics.ARCHIVE_INTEGRITY_CODES]
lists which codes raise. `DiagnosticPolicy.PEDANTIC` raises on every code, including codes a later
release adds.

```python
config = archivey.ArchiveyConfig(
    diagnostic_policy=archivey.DiagnosticPolicy(
        ignore={archivey.DiagnosticCode.PASSWORD_ARGUMENT_UNUSED},
    ),
)
```

A policy is two sets of codes. A code in `ignore` is no longer logged, passed to the callback or
kept, but `counts` still counts it. A code in `raise_on` raises. Every other code is recorded as
before. To change a preset, build a policy from the same set: `STRICT` is
`DiagnosticPolicy(raise_on=archivey.diagnostics.ARCHIVE_INTEGRITY_CODES)`, so
`raise_on=archivey.diagnostics.ARCHIVE_INTEGRITY_CODES - {archivey.DiagnosticCode.ARCHIVE_TRAILING_DATA}`
is `STRICT` without that one code. The [reference][archivey.DiagnosticCode] lists every code.
