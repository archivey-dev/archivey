# Parallel extraction and a parallel pass

> **Status (2026-12-24):** exploration. Nothing here is built or approved. It measures
> what threads could buy, and compares four shapes for the API. It follows the "Parallel
> extraction" entry in [`IDEAS.md`](../IDEAS.md) and
> [`parallel-reader.md`](parallel-reader.md) §5, which left the speed question open.

## Summary

- **Worth having for big data, not for many small files.** On 4 cores, big ZIP members
  and 7z archives extract 2.4 to 3 times faster. A ZIP of 8 KB files gains nothing from
  threads under the GIL, and gets almost three times slower when every worker runs
  Python code.
- **The pass can stay as it is.** Worker threads decode the next blocks ahead into a
  bounded buffer, and the caller's loop, `extract_all` and `verify_all` consume them in
  archive order. The prototype wrote byte-identical files and changed no extraction
  code.
- **An ordinary 7-Zip archive can be split too.** 7-Zip writes one big solid block by
  default, but its LZMA2 data restarts every 64 MB or so. Finding the restarts takes
  about 1 ms, and each piece decodes on its own.
- **Those restarts also help without threads.** Reading the last file of such an archive
  took 5.9 s. Decoding from the last restart takes 1.35 s.
- **Async needs no new code.** `asyncio.to_thread` around each step of the pass works
  today.

## What was measured

A cloud container: 4 cores of a 2.1 GHz Xeon, local disk, page cache warm. CPython
3.14.6 unless a table says otherwise. Best of two runs, wall seconds, no other load. The
data is Python source and shared libraries, 250 MB unpacked (62 MB for the 8 KB files),
with a compression ratio of about 2.5 to 4. These are single-machine figures: read them
as ratios.

### Upper bound: one reader per worker

The members are divided among N readers of the same file, and each reader runs
`extract_all(members=...)` into the same folder. This uses only today's public API.

| Archive | 1 thread, GIL | 4 threads, GIL | 4 threads, no GIL (3.14t) | 4 processes (`fork`) |
| --- | --- | --- | --- | --- |
| ZIP, 16 members of 16 MB | 1.40 | 0.51 | 0.48 | not run |
| ZIP, 1,000 members of 256 KB | 2.26 | 2.00 | 0.81 | 0.72 |
| ZIP, 8,000 members of 8 KB | 4.32 | **11.80** | 2.00 | 1.70 |
| 7z, 8 solid blocks of 32 MB | 5.89 \* | 2.12 \* | 1.37 | 1.31 |

\* These two figures are from Python 3.11, not 3.14.

One thread on 3.14t took 1.52, 2.23, 3.78 and 5.12 s. With the `forkserver` start
method, the default on Linux since Python 3.14, the processes took 0.86, 1.86 and 1.46
s.

A small member costs about 0.5 ms of Python and almost no decoding. Threads then compete
for the GIL, which every small read, open and close gives up and has to win back.
Free-threaded Python and processes do not have this problem.

### An ordered pass with look-ahead

One reader and one pass. N worker threads open the next units (a ZIP member, a 7z block)
and decode them into a buffer shared by all workers. The pass takes each unit when it
reaches it. Checksums, limits, name checks and file writes stay on the caller's thread.

| Archive | 1 thread, GIL | 2 workers | 4 workers | 4 workers, 3.14t |
| --- | --- | --- | --- | --- |
| ZIP, 16 MB members, extract | 1.41 | 0.69 | 0.47 | 0.51 |
| ZIP, 256 KB members, extract | 2.28 | 1.69 | 2.09 | 0.91 |
| ZIP, 8 KB members, extract | 4.21 | not run | 4.89 | 4.15 |
| 7z, 32 MB blocks, extract | 5.07 | 2.46 | 2.07 | 1.77 |
| 7z, 32 MB blocks, SHA-256 each member | 4.58 | not run | 1.68 | 1.55 |

With one thread, 3.14t took 1.47, 2.46, 4.83, 5.03 and 4.58 s.

The buffer decides the gain when units are large. A worker that fills the buffer waits
until the pass reaches its unit. Hashing the 7z with 4 workers, by buffer size:

| Buffer | 8 MB | 16 MB | 32 MB | 64 MB | 128 MB |
| --- | --- | --- | --- | --- | --- |
| Seconds (4.58 with one thread) | 3.67 | 3.20 | 2.36 | 1.45 | 1.34 |

The unit being read always gets room, so a full buffer cannot deadlock the pass. The
buffer size was also the most that was held, give or take one 1 MB chunk.

### Splitting one solid 7z block

LZMA2 is a chain of chunks whose headers hold their packed and unpacked sizes. A chunk
that resets the dictionary depends on nothing before it, so it starts an independent
segment. Multi-threaded 7-Zip, the default, writes such resets, here every four times
the dictionary size. A larger dictionary gives fewer, larger segments, which need a
larger buffer. One-thread 7-Zip writes none ([`salvage-design.md`](salvage-design.md)
uses the same fact for damaged archives).

| 250 MB in one solid block | Segments | 1 thread | 4 workers, 64 MB buffer | 4 workers, 128 MB | `7z -mmt4` | py7zr 1.1.4 |
| --- | --- | --- | --- | --- | --- | --- |
| `7z a` with no options | 4 | 5.05 | 2.77 | 2.02 | 1.59 | 6.44 |
| 8 MB dictionary, 4 threads | 8 | 5.07 | 2.10 | 1.99 | not run | not run |
| 8 MB dictionary, 1 thread | 1 | no gain possible | | | | |

On the archive with 8 separate blocks, 7-Zip itself gains nothing (5.87 s with 4
threads, 5.97 s with one), and py7zr takes 2.21 s. The look-ahead pass covers both
cases.

`.tar.xz` has the same shape. `xz -T4` wrote 11 independent blocks for 250 MB, which
decode in 1.92 s on 4 threads against 6.30 s on one (decoding only, no TAR). An `.xz`
file with one block cannot be split.

### One worker for a stream that cannot be split

A single background thread that decodes a `.tar.gz` while the caller writes files: 2.04
s against 2.64 s (Python 3.11). rapidgzip, which archivey already supports, gives 1.94
s, and 1.40 s against 2.22 s when the caller only hashes. For a one-block `.tar.xz` the
background thread gives 7.31 s against 7.93 s, because the decoder is nearly all of the
time. This is not worth a feature of its own.

### Not measured

RAR (no `rar` program here to write test archives). `unrar` already runs as a separate
process beside the pass. A solid RAR has one unit, and non-solid ones could run several
`unrar` processes. Also not measured: network sources, hard disks, Windows and macOS.

## Shapes for the API

### A. Look-ahead inside the existing passes (recommended)

One opt-in setting, for example `ArchiveyConfig(decode_threads=4)`, with a byte limit
beside the other limits. `stream_members()`, `extract_all()` and `verify_all()` keep
their order, their results and their errors.

- The caller's code does not change, and callbacks stay on the caller's thread.
- A decode error is kept and raised where the pass reaches that data.
- It costs memory: the buffer, plus one decoder per worker. An LZMA decoder needs its
  dictionary, so four workers on a 64 MB dictionary hold 256 MB more.
- Work is wasted when the loop stops early or does not read a member it asked for.

### B. A push interface, as in py7zr

py7zr starts one thread per 7z block and calls the caller's writer objects from those
threads. No buffer is needed, and the caller's own work runs in parallel too. But the
caller gets writes from several threads in no fixed order, has to keep partial state per
member, and an error arrives after other members have been written. py7zr also gains
nothing on a default 7-Zip archive, which has one block. The case where B wins is a slow
consumer of large members. A caller with small members can read each one from A and hand
the bytes to a pool.

### C. Extraction that writes in parallel

Each worker writes its members to temporary files in the destination, and the
coordinator renames them into place in archive order. The pass for a ZIP from a pipe
already stages files that way. It needs no memory buffer, so very large units gain in
full. It also puts bomb counting, disk-full errors and cleanup on several threads, in
the most security-sensitive code of the library. Look-ahead already gets most of the
gain, so this waits for evidence.

### D. Processes

The only way to speed up many small files on today's Python: 4.32 s to 1.70 s. Links,
name collisions and limits span members, so the results of the parts would have to be
reconciled. It needs a path, not a stream. A caller who knows the archive can do this
today by opening the file once per process. Free-threaded Python gives a similar gain
with no such split.

### Async

ADR 0005 keeps the API synchronous, and nothing here changes its reasons: decoders
block. An event loop can already drive a pass one step at a time:

```python
passing = archive.stream_members()
done = object()
while (item := await asyncio.to_thread(next, passing, done)) is not done:
    member, stream = item
    while stream and (chunk := await asyncio.to_thread(stream.read, 1 << 20)):
        await send(chunk)
```

With the 7z above, the event loop was never delayed by more than 7 ms (the pass took 7.9
s on Python 3.11, against about 6 s for a plain loop that also hashes). With A, the same
loop would get the look-ahead too.

## What A has to settle before it is built

1. **Which units are coming.** Workers must know the selection ahead. A name collection
   is known. A predicate runs once per member as the pass reaches it, and calling it
   earlier is visible to the caller, so a predicate either turns look-ahead off or is
   documented.
2. **Passwords.** A worker must not call a password provider. An encrypted unit waits
   for the pass until its password is known.
3. **Limits.** Decoded bytes are counted toward the ratio limits below the member
   stream, so on the worker's thread. Those tallies need a lock or have to move to the
   consumer. Look-ahead decodes at most the buffer past what the caller accepted.
4. **Decoder memory.** `max_decoder_memory` is per decoder today. N workers multiply it.
5. **Small members.** Members under a size threshold decode inline under the GIL. Even
   at 256 KB, 4 workers were slower than 2, so the threshold is probably near 1 MB.
6. **Diagnostics and `on_source_read`.** Both can fire from a decode, so from a worker.
   They have to be queued and delivered with the unit.
7. **Closing.** `close()` returns without waiting for another thread (the November 2026
   rule). It must stop workers the library started, and the last one out releases the
   file.
8. **Child-process decoders** (PPMd, Deflate64, rapidgzip) would each start a child per
   worker. Leave them out at first.

## Suggested order

1. **Start `open()` and `read()` in a solid 7z at the nearest LZMA2 restart.** No
   threads and no new API, and it finds the segments that step 2 needs. Blocks with a
   filter in front (BCJ for programs, Delta) need their filter state checked first.
2. **Look-ahead (A) for 7z**, by block and by segment, opt-in.
3. **The same for large ZIP members and multi-block `.xz`.**
4. **Off by default** until it has been through a release. Turning it on by default
   changes memory use for everyone, so that is a separate decision.
