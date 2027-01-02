# Reading a stream

**In one minute.** `reader.open()`, `stream_members()` and `open_stream()` all return an
`ArchiveStream`, a read-only binary file. One rule shapes it: **the read that reaches
the end tells you if the data is wrong**. `close()` never does, and a shorter read than
you asked for always means the end or an error on the next read. A loop that reads in
chunks gets the good bytes before the damage first, then the error, and the error stays
until a seek. The guide's [streams and codecs](../guide/06-streams-and-codecs.md) page
shows the layers, and users read
[`docs/errors-and-diagnostics.md`](../../docs/errors-and-diagnostics.md#damaged-archives).

Neighbouring pages: [`verification.md`](verification.md) has the levels a stream reports
and `verify()`, [`process-isolation.md`](process-isolation.md) where a decoder runs, and
[`seeking.md`](seeking.md) where a seek resumes and what it costs. Which streams may
seek, and how many may be open, is in [`reading-members.md`](reading-members.md).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rest of this page
describes how it is done today and may change.

### Reads and errors

| Guarantee | Why |
| --- | --- |
| **`read(n)` returns `n` bytes, unless the data ends or an error comes next.** `read(0)` returns `b""`, reads nothing and raises no data error | Python allows short reads anywhere, and code that parses a header with one `read(n)` breaks on them. Here a short read always means something |
| **A read that reaches the end runs the checks**: the declared length, and every digest the archive stores for the member that archivey can compute. The read that delivers the last declared byte counts, so `read(member.size)` is checked | The caller has to be told by a call that can still act on it, without making an extra one |
| **When a check fails, that read raises `CorruptionError` and returns none of its bytes.** So does one whose check cannot run because of damage after the data. Only `recover_partial_data=ALL` returns them, on a member stream from `open()` or `stream_members()`, and then the next read raises. For a stream whose length was not known, all bytes may have been returned already, and the next read raises | The last chunk is the last chance to stop. With no length, nothing says which chunk is the last |
| **A `read()` to the end returns all of the data or raises.** The exception is again `recover_partial_data=ALL` on a member stream from `open()` or `stream_members()`: `stream.read()` returns what it has, and only the next read raises, so keep reading until `b""` or an error. `reader.read()`, and a stream from `open_stream()`, raise at every level | `data = stream.read()` is how most code reads a member, and it looks at nothing else |
| **Data that ends early is delivered, then reported.** A sized read returns what there is, and the next read raises `TruncatedError` | The start of a cut file is worth having. Code that makes one sized read and stops has to compare the length |
| **Reading in chunks gives the bytes before damaged compressed data first, the same ones for every chunk size**, on a source that can seek and with no seek by an index before it. (A failed check is the row above: it withholds the last chunk, whatever its size.) On a pipe the decoder step that fails can lose up to 64 KiB of output. A damaged bzip2 block gives none of its own bytes, on a pipe or in a file; the blocks before it are delivered. `recover_partial_data=OFF` gives up this work, and never changes the error | How much of a damaged file can be saved must not depend on a buffer size. A pipe cannot be read twice |
| **The error stays.** After one of these errors every read that asks for bytes raises it again. A seek allows reading again, and the read that reaches the end raises again | A retry, or a seek back after a caught error, must not make a damaged member look complete |
| **`close()` never raises an error about the data.** It can raise one about closing, such as an `OSError`. A caller who stops early gets no verdict and no error | `close()` runs in `finally` and `with`, where an error would hide the one that matters |
| After a read that raised, `tell()` is the number of bytes the caller has received | A caller can note how far it got and go on from there |
| **After any call that raised, the next read returns the bytes at `tell()` or raises.** That covers an error from the caller's own source, a seek that failed and an interrupt such as Ctrl-C. It never returns bytes from another place, and never calls good data damaged. When it can go on, and when it refuses, is [below](#3-after-an-error-or-an-interrupt) | A program tries a network read again, or runs a notebook cell again. Going on past a gap without a word is the one answer it cannot use |
| **Damage and missing pieces raise archivey's own errors**, with the decoder's as `__cause__`: `CorruptionError`, `TruncatedError`, `UnsupportedFeatureError` for a valid feature archivey cannot decode, `ResourceLimitError` for a decoder over the memory limit, `PackageNotInstalledError` naming the package. An empty file opened as a compression format is `TruncatedError`, not an empty result (uuencode and Base64 are encodings, and an empty Base64 file is empty data) | One `except` serves every codec. "Damaged", "not supported" and "too big for my limits" lead to different actions |

### Data that does not fit its declaration

| Guarantee | Why |
| --- | --- |
| **A member never gives more bytes than its declared size.** One that decodes further raises `CorruptionError` | The declared size is what the caller, and the limits, planned for |
| **Bytes left over inside a member's compressed data are an error**, `CorruptionError` from the read that reaches the end. Where the format itself allows several pieces, such as Zstandard or LZ4 frames and xz streams, they count as one. The exception, for DEFLATE under rapidgzip, is in [`docs/security.md`](../../docs/security.md) | Hidden bytes can be a second payload that another tool shows. 7-Zip fails such a member too |
| Bytes after a compressed file's data are reported as `ARCHIVE_TRAILING_DATA`, and the data is returned | Nothing was misread, and real files are padded or appended to. `STRICT` raises on it |
| A stored digest that archivey cannot compute is reported as `DIGEST_UNVERIFIABLE`, and the data is returned unchecked | A check that silently did not run looks like one that passed |

### Seeks and the checks

| Guarantee | Why |
| --- | --- |
| **A seek inside the data decodes nothing. The next read does the work**, and raises what it meets on the way. `seek(0, SEEK_END)` has to find the size, so it may decode, and may raise | Libraries seek several times before they read. Paying for each seek would decode the same data again and again |
| **`seek(member.size)` and then `read(1)` tells whether a member is complete and correct**: `b""` when it is, the error when it is not | It is a common way to test a file, and must not pass a cut one |
| **The checksum survives seeks that skip nothing**: a seek back, a seek forward through data that has to be decoded anyway, and a seek to the end. A jump that skips bytes pauses it, and the length is still checked. A read from position 0 to the end always runs every check | Code that moves around in a member still learns that it is damaged. After a jump the skipped bytes were not looked at, and `verified` says so |
| The checksum covers the first pass over each byte. Bytes read again after a seek back are not checked again | Checking every pass would mean starting over from 0 |

### `open_stream()`

| Guarantee | Why |
| --- | --- |
| It returns a forward-only stream unless `seekable=True` | Seeking has a cost that most callers would pay for nothing |
| **A compressed TAR gives the TAR bytes**, detected or named with `format=` | It is what `gzip.open` does, and `open_archive` reads the result |
| Any other container raises `FormatDetectionError`, or `ArchiveyUsageError` when it was named with `format=` | There is no compression to remove, and returning the archive's own bytes would look like success |
| `stream.diagnostics` holds what the stream reported, with no reader | A caller with one compressed file still wants to know about trailing data |

## 1. The layers that make this true

- **`DecompressorStream`** is the one decode engine. A codec plugs in a `Decoder`, which
  never decides that a stream was cut: it arms the error at the end of its input
  (`pending_error`), and the stream raises it once the bytes before it are gone.
- **The member verifier** (`streams/verify.py`) sits above the decoder. It hashes from
  position 0 up to a frontier, the furthest point reads have reached without a gap. A
  read past a jump leaves the frontier where it was, and a seek back to it lets the hash
  go on. It asks the layer below where a seek would resume (`nearest_resume_offset`), to
  tell a gap that must be decoded from one that is jumped. A read past the end after a
  jump reads the gap and one byte beyond the declared size, so an over-long member is
  caught there too.
- **`ArchiveStreamImpl`** translates errors, keeps the first verdict and raises a fresh
  copy of it each time (`streams/kept_errors.py`). Keeping the raised instance would
  keep its traceback, and with it the stream and a decoder process, until a garbage
  collection.
- **One short read from below is the end.** Nothing at this level asks again, because
  that would pull a cut stream's error into the call that still has good bytes. The
  `ArchiveSource` supplies full reads from any caller's object ([the full-count
  rule](../guide/06-streams-and-codecs.md#the-full-count-rule)). [ADR
  0014](../decisions/0014-integrity-verdicts-from-reads-not-close.md) has the reasons
  and what was rejected.
- **`readline()` and iteration read in steps of 8 KiB** and keep what comes past the
  line (`_ahead`). `read()`, `tell()` and `seek()` count from the last byte the caller
  got. Damage or a failed check withholds the last step, as for a caller who reads in
  chunks: the steps before it come back as an unfinished line, and the next call raises.
  A line from a live pipe waits until its step is full.
- **A `read()` to the end of a member with a declared size loops in capped steps**, and
  does not pass `-1` down. The cap is what stops an over-long member from filling
  memory.

### Small files in one step

These layers cost several times the decode of a file of a few hundred bytes. So a small
file is decoded and checked once, as a whole, and every read is then served from memory.
A random-access ZIP, a TAR (a compressed one only when small), a folder on disk, and a
7z folder of files packed by LZMA2 or stored can do this. The backend's
`_small_member_data` reads the bytes and makes every check that the layers would make.
(On a compressed TAR of up to 8 MiB it returns bytes that the walk decoded and kept, and
decodes nothing: [tar.md](../formats/tar.md) §2.3.) It returns `None` on any doubt, and
then the layers read the file from the start. So it never raises for damage and never
reports anything: every diagnostic and every error about the data comes from the layers
above.

| Call | Largest file | Why |
|---|---|---|
| `read()` on the reader, or a first `read()` of the whole file in a pass | 1 MiB | The caller holds all of it anyway |
| `open()`, or any other first read in a pass | 64 KiB | The caller may want only the start, and decoding a larger file for that costs more than the layers do |

`_small_member_keep` changes the second limit. `open()` on a folder on disk hands out
the real file, so only the first row applies there. In a 7z folder of several files, and
in a compressed TAR, both limits are 1 MiB, because reading a part of one file saves
nothing.

The stream is the same `ArchiveStreamImpl` either way: what differs is its inner stream,
which is the checked bytes (`CheckedBytes`) or the layers above. Every stream of the
default pass starts with neither (`for_small_member`), whatever the format and the size,
and its first call decides, except those that leave it open: a read of no bytes,
`tell()`, `seekable()`, `size` and the others that only describe the stream. `verified`,
`verifiable`, `verify()` and any `seek()`, refused or not, take the layers above.
`open()` decides before it returns. With the bytes inside, no check of the data can fail
later, because every one ran before the bytes were kept. A closed stream, an overlapping
call, a call from a callback inside another call on the reader, a bad argument and a
source that the caller has closed are still refused. As the checks are done, the
member's `verified` level rises when the file is loaded, not when the caller reaches its
end. A file the step cannot read gives the stream the state of the member's lazy handle,
in one store, before any byte is out. Both happen under the stream's call claim, so no
other call sees a stream in between.

The step reads bytes that the caller may not have asked for, and the source can fail at
one of those. So an error of the source during `open()`, or during a read of a part, is
dropped and the layers take over: the stream reads no further than it is asked, and
raises the error if the caller gets that far and the source fails again. A source that
fails once and then reads gives the caller the bytes and no error. Three errors are
raised at once: one in a call that wants the whole file, one in a read that the ordinary
open makes too (of a small ZIP member, without `seekable_members=True`), and one of a
source that the caller has closed.

`_whole_small_member` is the only caller of the hook (a test holds it to that). It runs
inside a pass, which has the reader to itself, or under the claim of the reader's one
member stream (`_in_one_step`, for `read()` and `open()`): see
[concurrency](concurrency.md).

Readers whose streams carry more than those checks do not use the step
(`_reads_small_members_whole`): archives inside archives, a cap on decoded bytes,
`recover_partial_data=ALL` and excluded packages or methods. A file near a decode limit
does not use it either. A 7z folder of several files uses it when the folder and all its
files are small: the reader then keeps the folder's decoded data ([kept decoder
rules](../formats/7z.md#kept-decoder-rules), rule 6). The files of any other share the
folder's decoder and get the ordinary stream.

ZIP has a second, older shortcut for files of up to 64 KiB inside the ordinary open
(`_speculative_small_member`). It serves what does not take this one: a source at a URL,
an archive inside an archive, and a file whose local header the quick check leaves in
doubt (ZIP64 sizes, a Unicode path field). It runs after the ordinary check of that
header, so that such a file is not read twice: that costs time, and on a compressed
source a decode from the start. Both decode through `inflate_whole`.

One internal stream opts out of repeating its verdict: the codec stream under a
random-access compressed TAR (`repeat_verdict=False`). No caller reads it. The reader's
own views seek before each read, and repeating would drop the start of a cut member.

## 2. How the bytes before damage are found

A decoder call that fails gives no output, although it may have decoded most of its
input.

- **On a source that can seek**, the stream decodes again from the last seek point, down
  to one output byte per call at the failing place. So calls can be large (up to 1 MiB
  of output) and a clean read pays nothing.
- **On a pipe**, each call gets input up to the next 64 KiB boundary and asks for at
  most 64 KiB, which is the most that can be lost. gzip, zlib and DEFLATE lose nothing:
  the decoder keeps a copy of its state from a little earlier and replays from it. That
  needs `decompressobj.copy()`, so it is not done in a decoder process, nor on PyPy,
  where the copy leaks.
- **Decoders written here, and bzip3 and bzip2**, return what they decoded and raise
  from the next call. The bzip2 decoder feeds `bz2` one block at a time and hands a
  block out only after its CRC matched, because a damaged block comes out scrambled as a
  whole. The held block counts against `max_decoder_memory`.
- **`recover_partial_data`** turns the extra work off (`OFF`), or extends it to bytes
  that failed a check (`ALL`). A compressed TAR's own stream always recovers, so members
  before the damage read whole at every level. A resource limit, a raised diagnostic and
  an error from the caller's callback are raised at once at every level. The bytes that
  a read decoded past the ratio limit are gone, so every read raises the limit again
  until a seek, also where later input would bring the ratio down again.

## 3. After an error or an interrupt

**What an error means depends on where it started, not on its type.** The caller's own
file object can raise the `CorruptionError` or `StreamChecksumError` that archivey uses
for damage. The three cases need different answers:

| What happened | What the reader does |
| --- | --- |
| A read of the caller's source raised | It raises on this call. The position and the bytes already decoded stay, so the next read goes on. A listing starts over. Nothing is kept as damage |
| The data does not decode | It returns the bytes before the damage as `recover_partial_data` says, then raises, and raises again on later reads |
| A check failed, or damage kept it from running | The bytes that the check covers are withheld, or returned first at `ALL`. The error is raised again on later reads |

No layer has to tell the first case from the others. `ArchiveSource` raises an
`ArchiveyError` of the caller's source as a `SourceFailure`, which is an `OSError`, so
every layer does what it does for an `OSError` of the source. The public call that the
caller made raises the original again (`caller_stop.py`). An error that archivey itself
raised is damage, also when it comes through a wrapper that the caller wrote around a
member stream of another archive: the public calls mark each error they raise, and the
source checks the mark. Code below the source that finds a fault itself marks its own
error (`archiveys_own`): a remote object that changed, a volume that ended early.

**On a source that can seek**, the next read goes on, except after an interrupt under a
walk that only reads forward: the TAR walk with `streaming=True`, the walk of a pass
over a 7z folder or over the members that one `unrar` run gives, and the walk of a
format built on `ForwardStream` (CPIO, ar, plugin formats) on any source, a plain file
without `streaming=True` included (see below). After an error of the source, the next
feed first seeks to the first byte that the decoder was not given. A decoder that an
interrupt stopped is never called again, because nobody knows what it had done: the next
read decodes from the last seek point.

**On a pipe**, a read that raised may have taken bytes with it, and they cannot be asked
for again. So every later read that needs more of the pipe raises `ArchiveyUsageError`,
or the same error again when it was archivey's own, such as a nested archive that ends
early. Two cases go on: a pipe that had nothing ready (its `read` returned `None`, which
the caller sees as `BlockingIOError`), and a pipe that is archivey's own stream. A
`BlockingIOError` that the source itself raises is not the first case, since a buffer
over a pipe drops what it had gathered.

An interrupt counts as such a read when the layer it stopped cannot ask for the bytes
again. A walk that only reads forward is such a layer, whatever its source: the TAR walk
of a `stream_members()` pass or of a pipe, the walk over a 7z folder or over the members
that one `unrar` run gives (`SolidBlockReader`), and the walk of a format built on
`ForwardStream` (CPIO, ar and the other plugin formats). An interrupt that stops a read
or a skip of such a walk, in the walk or in any layer under it, makes every later read
of that walk raise `ArchiveyUsageError`. The walk does not ask the stream below where it
stands: a layer that lost bytes between its read and its count answers with a position
that looks right. An interrupt above the walk's read (in the member's own stream, in a
check over it) does not make the walk refuse: the member's own stream answers for the
bytes that were on their way (below). The same holds for the ratio
check over a member whose stream cannot say where it stands (a member of a pass over a
pipe), when the interrupt landed on a line of the check itself. An interrupt raised
inside that member stream's own read gave the check no bytes, so the stream below
answers for it. What the member's verifier does next depends on what it owes. With
nothing owed and no verdict given yet, it follows the stream below by asking where it
stands; over one that cannot say, an interrupt during a read makes every later read
raise `ArchiveyUsageError` until a seek places the stream. With bytes held for a retry,
a verdict kept for the next read, or the member's end already concluded, it does not
follow: its own count is the position. A whole `read()` that takes the data in steps
keeps every piece the stream below gave, also the one in flight when the interrupt
landed, and the next read returns them first. In those states an interrupt that lands
while any read asks the stream below for bytes, or after the bytes arrived and before
they were counted or handed back, is the exception: that stream may stand past the
count. The verifier then asks where it stands, and refuses as above if it moved or
cannot say. While a seek's read-through or a conclusion's restore is owed, the stream
below is known to be elsewhere and the retry seeks it first, so nothing is asked.

**The member's own stream has the last word.** `ArchiveStreamImpl` counts the bytes its
calls returned, and after an interrupt stopped a read, `tell()` and a relative seek go
by that count. The layers below may have counted bytes that never came out, or taken
bytes that they did not count, so a position they report is no proof. If the stream
below can seek, the next read, or a seek to any position, always seeks it, on a handle
of a pass too. If it cannot, the read raises `ArchiveyUsageError` when the stream below
stands elsewhere, and a layer that a forward-only walk reads through refuses for itself
once an interrupt stopped a read of it (`SolidBlockReader`, the TAR walk, and
`ForwardSource` under a ZIP from a pipe, whose next member would otherwise be looked for
at the wrong offset). That seek goes back, or nowhere, so it skips no byte that a check
needs: a stream read from its start keeps its run, and `verified` at the end is what it
would be without the interrupt. A read with no interrupt before it pays for one test of
a flag.

The count goes back to where the caller's own call began, whatever the call did inside:
`readlines()` drops the lines it had already taken, and a failed check that waits for
the next read (`recover_partial_data="all"`) keeps its error but not the position after
its bytes. A small file that is kept in memory gives the same bytes again.

The verifier's own checks hold through an interrupt too. A flag that says a check
ran stands only once that check's verdict was returned, or raised and kept: an
interrupt during the end-of-member check puts the flags back, and the next read runs
the check again and gives the verdict. The byte the check read past the declared size
is kept for that retry, so the same byte is judged; an interrupt that landed inside
that one read leaves it unknown, and every later read raises `ArchiveyUsageError`
until a seek places the stream. While that byte is kept or unknown, the stream below
stands past the caller, so `tell()` and a relative seek go by the verifier's own count
and not by the stream below. An error or a stop of the caller's that ends that one read
is not such an interrupt: the retry reads the byte again. An interrupt inside a
digest's update leaves hashers that may hold a part of a piece, so no digest of that
pass can be given: every later read raises `ArchiveyUsageError` until a seek to 0
starts them again.

The end check of a zlib stream that rapidgzip decodes (`use_rapidgzip="on"`) keeps a
position and an Adler-32 of its own, and takes its bytes from the decoder before it
counts them. After an interrupt it takes its position from the decoder, as the ratio
check does. Bytes that were taken and not summed then lie between the sum's frontier
and the position: the next read or seek reads them again before it goes on, so the
check at the end still covers the whole output and judges it as it would have. If the
decoder cannot say where it stands, every later read raises `ArchiveyUsageError`
until a seek places the stream; a failed read to the end does not end that refusal.

None of these refusals answers for a stop of the caller's own. An exception that the
caller's `on_source_read` callback raises is kept by the layer it passed through and
raised again by every later read, whatever its type: a `KeyboardInterrupt` raised there
is that stop, not an interrupt that landed between two lines, so no read goes on past
it and a refusal would hide it. The same holds for a member's open that such a stop
ended. The zlib end check follows the same rule: it does not take such a stop
for an interrupt, and when the stop ended the reading of a gap it could not get back
from, it keeps the stop and raises it again.

**Decoders that nothing restarts** (LZX and LZH in this process, and rapidgzip's) refuse
after an interrupt until the member is opened again, or a seek back restarts them.

**rapidgzip's position can be lost.** Its decoder runs in a child process and moves back
to where a failed read started. When it cannot, or when the caller's own source raised
during a read or a seek, its position no longer matches what the caller received. That
call raises its own error, and from then on `read`, `seek` and `tell()` raise
`ReadError` naming the cause. `close()` works, and opening the member again gives a
fresh stream. The alternative is to read on past a gap without saying so.

rapidgzip also cannot say whether a stream that gave no output was empty or broken, so
the first empty read of a bzip2 stream is decoded again by the standard library. Its
other checks are on [`gzip.md`](../formats/gzip.md) §2.3 and
[`bzip2.md`](../formats/bzip2.md) §2.3.

## 4. Decisions

- **Withhold the last chunk when the length is known, deliver it when it is not.**
  Holding every chunk back by one would cost every reader a copy to protect the few that
  have no length.
- **No option checks a member before handing out its bytes.** It would have to hold the
  whole member. A caller who needs that reads to memory or a temporary file first.
- **Codec libraries are called only from the codec layer**, never from a format parser,
  so these rules hold for every format. AES in core goes through one wrapper for the
  same reason. A reader built on the public interface asks for `cryptography` with
  `ReaderContext.require_library` and imports it itself.

## 5. Verify

```bash
./scripts/test.sh tests/test_codecs.py tests/test_decode_prefix.py tests/test_bzip2_blocks.py \
    tests/test_accelerator_corruption.py tests/test_invariants_reader_property.py
```

[`invariants.md`](../invariants.md) lists the rules that property tests hold (INV-4 to
INV-8).

## 6. References

- Code: `internal/streams/decompressor_stream.py` · `internal/streams/verify.py` ·
  `internal/streams/archive_stream.py` · `internal/streams/kept_errors.py` ·
  `internal/streams/codecs/`
- Rules:
  [DR-3](../design-rules.md#dr-3-hidden-bytes-are-errors-inside-a-member-warnings-outside-it),
  [DR-4](../design-rules.md#dr-4-unsupported-is-not-corrupt),
  [DR-4a](../design-rules.md#dr-4a-the-integrity-guarantee-is-for-a-start-to-end-read),
  [DR-5](../design-rules.md#dr-5-same-input-same-outcome)
