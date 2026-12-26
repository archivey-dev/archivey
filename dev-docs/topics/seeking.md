# Seeking in compressed streams

**In one minute.** Most compression formats can only be decoded from the start, so a
seek back means decoding again. Archivey keeps *seek points*, places where a decoder can
restart, and finds them three ways: from an index the file carries (xz, lzip, BGZF,
Seekable Zstandard), from what a read has already passed, or from the optional
`rapidgzip` accelerator. All of it is off until the caller asks to seek, a wrong index
costs time and not the file, and an expensive seek is reported. The engine is
`internal/streams/decompressor_stream.py`. The guide's [streams and
codecs](../guide/06-streams-and-codecs.md) page shows where it sits, and users read
[`docs/reading.md`](../../docs/reading.md#seeking-inside-a-member) and
[`docs/formats.md`](../../docs/formats.md#seeking-in-compressed-files).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows and the rules
they link to by name are the contract. Rows also stated in `docs/` change only together
with it. Which streams can seek at all (`seekable_members=True`,
`open_stream(seekable=True)`) is in [`reading-members.md`](reading-members.md), under
"Reading data".

| Guarantee | Why |
| --- | --- |
| **A seek changes the cost of a read, not its answer.** After any seek, a read returns the bytes that decoding from the start gives at that offset, and damage it decodes through raises the same error. Two exceptions: [an index that lies](#an-index-that-lies), and the crafted shapes `docs/security.md` lists for the accelerator | Code that seeks (a Parquet reader, a nested ZIP) must not see another file than code that reads forward |
| **Nothing is prepared for seeks nobody asked for.** Without the option, a stream keeps no seek points and takes no restart points from the file's own index. The one exception is the stream under a compressed TAR, or under another format read as one run of data, opened for random access: it keeps the points a decode passes (§1), and still reads no index | A plain read pays nothing for a feature it does not use, and a crafted index cannot change the bytes it returns |
| **Where a seek back resumes** is what `docs/formats.md` lists per format: near the target always, near it only when the file was written in pieces, or the start | This decides whether seeking is usable at all for a file, and a caller can only control it by how the file is written |
| **A bad index never makes a readable file unreadable.** When it cannot be read, or a decode contradicts it, archivey reports `SEEK_INDEX_DEGRADED`, stops using it, and still returns the right bytes for that same call | The data is intact and only the shortcut is wrong. The report is in `DiagnosticPolicy.STRICT`, for a caller who wants to refuse such a file |
| **An index can be any size.** Past a fixed number of points archivey keeps a spaced subset, reports `SEEK_TABLE_THINNED`, and seeks decode further | A file of many tiny blocks must neither fill memory nor be refused |
| **An expensive seek back is reported**, whatever the format or decoder: `STREAM_REWIND_REDECOMPRESSES` when about 1 MiB or more of decoded data has to be decoded again. It is recorded once per stream, and a policy that raises on it raises on every such seek | A loop of such seeks turns a linear job into a quadratic one and nothing else shows it. A report per seek would flood, and a tripwire that works once is no tripwire |
| After a policy raised on any of these reports, the stream still reads correctly from where `tell()` says | The caller may choose to go on |

**The accelerator** (`ArchiveyConfig.use_rapidgzip`)

| Guarantee | Why |
| --- | --- |
| `OFF` never uses it. `ON` uses it for every stream it can read, and raises when it cannot run: not installed, a source that cannot seek, no child process. A source it would take for another format goes to the standard library ([gzip §2.3](../formats/gzip.md#23-member-data)). `AUTO`, the default, uses it where it is expected to pay and falls back to the standard library | `OFF` gives one result on every machine. `ON` is for a caller who depends on the speed, so falling back silently would hide the loss. When exactly `AUTO` chooses it may change, because it follows measurements |
| **It gives the bytes and errors of the standard library**, for a cut or damaged stream too, with the exceptions `docs/security.md` lists | Installing an extra must not change what a file contains |
| It cannot crash or fill the caller's process. It runs in a child process, `DecoderLimits.max_decoder_memory` caps its memory, and when it dies on the data or passes the cap the standard library reads on from the same position | It is C++ that has aborted on damaged input, and its memory follows what the data decodes to |

### An index that lies

An index can be consistent with itself and still be wrong. A forward read catches it. A
*cold* seek, one that jumps over data nothing has decoded yet, goes where the index
says, and can return bytes from the wrong place with no error, as the reference tools
do. Checking it would mean decoding from the start, which is what the index is there to
avoid. Accepted: [`threat-model.md`](../threat-model.md) O17. One lie is not believed:
an index whose sizes add up to 0 does not make offset 0 the end, so a read there
decodes.

`docs/errors-and-diagnostics.md` says which checksums still run after a seek, and
`ArchiveStream.verified` tells a program.

## 1. Which points a stream keeps

The table of points per codec is on
[`single-file.md`](../formats/single-file.md#23-member-data), with the engine that keeps
them. Three kinds of stream use it differently:

| Stream | Points a decode passes | The file's own index | Accelerator under `AUTO` |
| --- | --- | --- | --- |
| Seeking was asked for | Kept | Read, at the first forward seek past the known points, seek to the end or size query | When the input is large enough |
| The codec stream of a compressed TAR or other sequential container, opened for random access | Kept, because the reader itself seeks back for each member | Not read, so a crafted index cannot change a default read | Only for a large read that pays |
| Any other | None | Not read | Only for a large read that pays |

A reader can also say where it will seek (`expect_seek_to`, through
`resume.tell_expected_seek`). A decoder that can save its state anywhere, zlib's, then
keeps a point there; any other stream ignores the call
([`gzip.md`](../formats/gzip.md#23-member-data)). The TAR walk says so for each member.

The single-file reader still peeks at an xz or lzip index for `member.size`, whatever
was asked for ([`xz.md`](../formats/xz.md#22-open-and-list)).

A size query on a stream reads an index only where that is cheap. The BGZF walk reads
the whole file, so it runs for a seek and not for a size query, and until then the size
is `None`.

## 2. How an index is found to be wrong

Points from an index are marked. The index is dropped, with every point and size it
gave, when any of these holds:

- a decoded point and an index point name the same compressed offset with different
  output offsets;
- a decode reaches the end with another total;
- a decoder that resumed at an index point fails on the data before it gives any output.

The last one cannot tell a wrong index from damage at an honest point. So damage there
costs a decode of the prefix before its `CorruptionError`. An `OSError`, a `MemoryError`
or a child process ended from outside says nothing about the data and leaves the index.

An xz point also carries where its stream's blocks end and the size the index declares,
and a decode resumed there that disagrees raises `CorruptionError`.

## 3. What each part lives with

| Part | Page |
| --- | --- |
| Point kinds per codec, the caps, the rewind threshold and its message | [`single-file.md`](../formats/single-file.md#23-member-data) |
| gzip members, BGZF, mgzip, zlib snapshots, the DEFLATE accelerator, its takeover and end checks | [`gzip.md`](../formats/gzip.md#23-member-data) |
| bzip2 blocks and the bzip2 accelerator | [`bzip2.md`](../formats/bzip2.md#23-member-data) |
| xz blocks and streams, lzip members | [`xz.md`](../formats/xz.md#23-member-data) |
| zstd frames and seek table, LZ4 frames and legacy blocks | [`zstd-lz4.md`](../formats/zstd-lz4.md#23-member-data) |
| bzip3 blocks | [`bzip3.md`](../formats/bzip3.md#21-seeking) |
| `.Z` CLEAR codes, and what a cut `.Z` shows | [`unix-compress.md`](../formats/unix-compress.md#23-member-data) |
| Child processes | [`process-isolation.md`](process-isolation.md) |

## 4. Decisions

- **Seek support is asked for, not guessed.** An index build or an accelerator costs
  time that a forward read never earns back.
- **The rewind report measures discarded progress, in absolute bytes.** A rule relative
  to the jump would be quietest where the cost is highest: from the end of a 1 GB
  single-block `.xz`, a jump back of 100 MB decodes 900 MB.
- **The report does not depend on the codec's name.** A format that can carry an index
  often does not: `xz` writes one block by default.
- **One accelerator library.** `rapidgzip` serves gzip and bzip2, because loading it
  beside `indexed_bzip2` corrupts the heap on macOS
  ([ADR 0008](../decisions/0008-single-accelerator-rapidgzip.md)).
- **A compressed TAR keeps points without being asked** (maintainer, 2026-11-10):
  reading members by name after a listing seeks back every time.
- **The reader says where it will seek; layers do not share their points**
  (maintainer, 2026-12-25). Only the reader knows that seeks land on member starts,
  and a blindly placed point cost 60% to 90% of opening a small tar.gz member. The
  call is a hint about cost: it moves points and changes no byte or error, so the
  guarantees above need no new row. Saving every layer's state at one place was
  measured and not built: the layers under the top decoder add 0 to 0.5 ms to a seek,
  the bzip2, xz and zstd decoders cannot save their state at a chosen place, and about
  30 wrapper classes would pass the call down. A decoder that restarts only at its own
  blocks could use the same call to choose which block starts to keep. Not built: those
  points are a few numbers each.

## 5. Verify

```bash
./scripts/test.sh tests/test_seekable_streams.py tests/test_bgzf_seek.py \
    tests/test_zstd_seekable.py packages/archivey-compressors/tests/test_bzip3_seek.py \
    tests/test_bzip2_blocks.py
```

Each format page's Verify section lists its own tests.
