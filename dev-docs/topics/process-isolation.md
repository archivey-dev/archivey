# Process isolation

**In one minute.** rapidgzip, the optional fast decoder for gzip and bzip2, can crash
the whole Python process on bad input. archivey runs it in a child process, so a crash
ends the child and the standard library reads on. It is the only decoder that runs that
way; `ProcessIsolation.NONE` turns it off. This page covers the setting, how the
children start, are reused and end, and what a caller sees when one dies. The guide's
[streams and codecs](../guide/06-streams-and-codecs.md#child-processes) and
[security](../guide/08-security.md) pages give the overview.

The setting is `ArchiveyConfig.process_isolation`, a `ProcessIsolation`.

Other pages own parts of this, and this page links them rather than repeating them:

- [`formats/gzip.md`](../formats/gzip.md) §2.3 owns the rapidgzip child's protocol, its
  memory cap, and the takeover by the standard library when the child fails.
  [`formats/bzip2.md`](../formats/bzip2.md) §2.3 owns the same for the bzip2 accelerator.
- [ADR 0023](../decisions/0023-pyppmd-in-process-from-1-3-3.md) and [ADR
  0024](../decisions/0024-bzip3-in-process-no-decoder-child.md) own why PPMd and bzip3
  decode in this process, and [`known-issues.md`](../known-issues.md) owns the upstream
  defects that make the rapidgzip child necessary.
- [`threat-model.md`](../threat-model.md) §"Errors are typed and honest" and §"A native
  decoder crash or MemoryError" own the guarantee and where it stops. The public version
  is [`docs/security.md`](../../docs/security.md#decoders-in-a-child-process).
- The measurements are in
  [`investigations/process-isolation-overhead.md`](../investigations/process-isolation-overhead.md).
  This page gives no performance numbers ([`formats/README.md`](../formats/README.md)).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rest of this page
describes how isolation works today and may change.

| Guarantee | Why |
| --- | --- |
| **The setting never changes what a read returns.** Both values give the same bytes and the same errors for the same data. Under `NONE`, the standard library decodes what rapidgzip would, and that differs from rapidgzip only for the shapes in [`docs/security.md`](../../docs/security.md) | A caller picks a value for safety or speed, and must not get another file with it |
| **rapidgzip never runs in the caller's process.** When no child can start, `AUTO` decodes with the standard library, with one warning, and `ON` raises `ResourceUnavailableError` | It can abort the process, and nothing in Python can catch that |
| **`NONE` starts no child process to decode**, so it never uses rapidgzip, and `use_rapidgzip=ON` with it is refused | Some programs may not start processes |
| **A child's crash costs the caller nothing.** The standard library takes over from where the child was, and its verdict counts. A child ended from outside raises `ResourceUnavailableError` (the out-of-memory killer) or `ReadError`, and neither says anything about the data | A caller may discard a damaged file. It must not discard a good one because a decoder died |
| **Children do not outlive the archive.** After `fork`, using a stream whose decoder is in a child raises `ArchiveyUsageError`, and closing it leaves the parent's child alone | Two processes talking to one child would mix up their data |
| **No setting limits how long a decoder runs, and a child is not a sandbox** | Said here so that nobody relies on it. A caller who needs a time limit runs archivey in a process of its own |

## At a glance

- **Two settings.** `KNOWN_CRASHES` (the default) lets rapidgzip (`use_rapidgzip`) run,
  in a child. Its DEFLATE decoder has been seen to crash; its bzip2 decoder is in the
  child as a precaution, because it comes from the same library. `NONE` starts no child,
  and rapidgzip is not used at all (`AUTO` falls back to the standard library, and `ON`
  is refused when the config is built).
- **The caller's process runs everything else**: zlib, bz2, lzma, zstd, lz4, brotli,
  inflate64, compress-utils, pyppmd, libbzip3 and archivey-speedups' kernels, a plugin's
  decoders, checksums, AES and ZipCrypto decryption, and the archive parsers.
- **Where no child can start** (a frozen application, no `sys.executable`, archivey
  imported from a zip, a refused spawn), rapidgzip under `AUTO` falls back to the
  standard library with one warning per process (§2.4).
- **What you might expect and will not find:**
  - A timeout. A decoder that loops in a child loops for ever, as it would in-process
    (threat model §"Accelerators on by default, and unbounded in time").
  - A sandbox. The child runs with the caller's user, filesystem and network. It is a
    crash boundary, not a privilege boundary.
  - The RAR helper program. `unrar` or `unar` runs as a separate process under every
    setting, `NONE` included; its exits are classified on their own
    ([`formats/rar.md`](../formats/rar.md) §2.3).
  - A setting that isolates every native decoder. 0.9.0 removed it (§5). A caller who
    wants that runs archivey in a process of its own.

## 1. Shape

- **The rule is observed crashes, not native code.** A decoder goes into a child
  because it has crashed the process on some input, and nothing at the
  Python level can avoid that state in every case. Being written in C or C++ is not a
  reason by itself: the standard library's decoders are native and stay in-process.
  rapidgzip's bzip2 decoder is the one precaution: it
  comes from the same library as the DEFLATE decoder
  ([`formats/bzip2.md`](../formats/bzip2.md) §6).
  `scripts/investigations/accelerator_crash_search.py`
  keeps checking both rapidgzip decoders, so the rule can be undone when upstream is
  fixed.
- **rapidgzip pulls its own input**, seeks it, and decodes ahead in threads, so its
  child (`codecs/rapidgzip_child.py`) is handed a source and serves a seekable decoded
  stream.
- **The child imports nothing from archivey.** It runs `rapidgzip_worker.py` under
  `python -P`, which imports only the decoder library. So a free-threaded parent never
  imports rapidgzip, which would turn the GIL back on. pyppmd, brotli and inflate64 do
  that in the parent, at the first stream that needs them (§6).

## 2. The machinery

### 2.1 When rapidgzip is used

`AcceleratorMode` decides, in `codecs/rapidgzip_select.py`; under `NONE` the answer is
always no. `AUTO` uses it only when all of these are true:

- the caller declared seeking (`seekable_members=True`, `open_stream(seekable=True)`),
  or, for the DEFLATE family, the read is a large sequential one that pays: on Linux or
  macOS, a compressed size known to be at least 16 MiB, and data that compresses 3:1 or
  less;
- the source is seekable and rapidgzip is installed;
- the compressed input is not known to be smaller than the gate
  (`RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE`, 16 MiB, for the DEFLATE family;
  `INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE`, 1 MiB, for bzip2);
- for the DEFLATE family, the decoded length can be checked.

The gate exists because of the child: a stream smaller than it does not pay back the
start of the process. gzip.md §2.3 has the full table, why declared seeking is the
signal, and why the sequential route stops at 3:1 and leaves out Windows.

### 2.2 The child

**Where its input comes from.** One of three ways, decided when the stream opens:

- **A path.** The child opens the file itself. This is a `.gz` or `.tar.gz` opened from
  a path.
- **A file range** (`OPEN_RANGE`, POSIX only). The source is a byte range of a regular
  file (`streamtools.slice.file_region`): a ZIP member, not encrypted, of an archive on
  disk. The child gets a copy of the archive's descriptor at spawn
  (`pass_fds`) and reads the range with `os.pread`, so no compressed byte crosses a pipe.
  The child's copy outlives the parent's handle, so the parent runs the source's checks
  before each call and raises what the read would have raised.
- **A stream.** Anything else: an encrypted member, a member of a nested archive, a
  `BytesIO`, any wrapper `file_region` does not know, every source on Windows, and every
  source under `enable_measurement` (the measuring wrapper must see each read). The child
  asks the parent for each read and seek, and the parent answers from the caller's
  stream, so the caller's own exception reaches the caller unchanged.

**Reuse within one open archive.** Children that read a file range are kept in a pool
(`RapidgzipChildPool`) that belongs to the archive's `ArchiveSource`. When a member's
stream closes cleanly, its child is `RESET` and the next member takes it. The pool's
children end when the archive closes or is collected, so no child outlives the archive.
That scope follows from the descriptor: a child holds the descriptor of one file from its
start, so it can serve only that file. A child is kept only:

- after a stream that raised nothing;
- for at most `MAX_STREAMS_PER_CHILD` streams: a fault that corrupts memory without
  crashing at once could surface on a later stream, and the bound limits how long such a
  state can live;
- where its memory peak can be reset (Linux), and the stream left less than a quarter of
  the memory cap resident, because the cap measures growth from the peak (gzip.md §2.3,
  "Memory"; `RESET` in `rapidgzip_worker.py`).

A path source or a stream source gets a new child each time.

**After `fork`.** The stream records the process that started its child. In any other
process a read, seek, tell or index query raises `ArchiveyUsageError`, and `close()`
drops the child without `RESET`, without returning it to the pool and without ending it.

**Interrupts.** A `KeyboardInterrupt` part-way through a request or reply leaves the
pipe out of step, and every later call on that stream raises `ArchiveyUsageError`. The
stream kills its child at once and waits for it (`RapidgzipChildStream._abandon`), also
when the interrupt lands after the reply, before the position is updated. The wait is
short, because the child was killed first.

The rule is the same for a decoder in this process, whose state an interrupt can leave
half written: it is never called again. `DecompressorStream` owns the seek points, so it
replaces such a decoder at the next read and decodes back to the position, when its
source can seek. On a pipe the bytes are gone, and every later read raises
`ArchiveyUsageError`. A decoder used without that stream (LZX, LZH) refuses too.

**When the child fails.** The parent does not raise at once. The standard library takes
over from the child's last resume point and gives the verdict it gives with the
accelerator off. gzip.md §2.3 has the cases.

### 2.3 How a child ended

`child_process.is_crash` sorts the exit. A native fault signal (SIGSEGV, SIGABRT,
SIGBUS, SIGILL, SIGFPE), its Windows status, or the C runtime's abort status 3 on
Windows is a crash. Anything else came from outside the decoder (`outside_death`):
`ResourceUnavailableError` for SIGKILL, most often the out-of-memory killer, else
`ReadError`. Both say that the data may be valid, and are marked (`mark_no_verdict`), so
the seek index is not dropped because of them. What the caller sees of each is in
gzip.md §2.3, with what crosses the boundary. A kept error is never the instance raised:
the traceback's frames would hold the stream, and with it a child, until a garbage
collection (`streams/kept_errors.py`).

### 2.4 When no child can start

`child_process.unavailable_reason` checks for a frozen application, an empty
`sys.executable` and a worker script that is not a file. A spawn can also fail (a process
cap, no temporary directory, too many open files). Under `AUTO` the standard library
decodes, with one warning per process on `archivey.streams`. Under `ON` the read raises
`ResourceUnavailableError`.

### 2.5 Libraries with a minimum version

PPMd decodes in this process, with archivey-speedups' Rust kernel when it can run
([`codec-kernels.md`](codec-kernels.md) §2.5) and with pyppmd otherwise. pyppmd before
1.3.3 could crash on damaged or crafted data, and bzip3 before 0.1.11 could return
uninitialized memory as file data. archivey uses neither: `codecs/deps.py` reads the
installed version, and an older one counts as absent, with a reason that names the
upgrade (`LazyOptional(minimum=)`).

When the system refuses a PPMd member's model (a container memory limit, `RLIMIT_AS`),
pyppmd raises `MemoryError`, and the member raises `ResourceUnavailableError`.

## 3. What it costs

The figures are in
[`investigations/process-isolation-overhead.md`](../investigations/process-isolation-overhead.md);
this section says what each cost comes from.

- **The default costs nothing off rapidgzip.** `KNOWN_CRASHES` and `NONE` time the same
  on every other path.
- **A start per child.** A new Python process plus the decoder library import. The pool
  exists to pay it once for many members. The rapidgzip gate under `AUTO` exists because
  a rapidgzip child pays it for each stream that is not a file range in an open archive.
- **A copy per byte.** The child copies its output back through a pipe, and its input
  too when the source is a stream. That cost grows with the output.
- **A round trip per request.** Small for large reads; it adds up over many small ones.
- **A tail decode at the end of a ZIP or 7z DEFLATE member read through rapidgzip.** ZIP
  and 7z set `refuse_input_after_end`. When rapidgzip's output ends, the parent decodes
  with zlib from the last point of rapidgzip's complete index (`_hands_over_at_end`, then
  `deflate_resume.stream_end`, in `zlib_codec.py`) to find where the DEFLATE stream ends
  and whether bytes follow it. That costs a decode of the tail, not of the member. Where
  the index has no point before the end, the check decodes from the start and costs a
  whole decode. `.gz` and `.tar.gz` do not pay it, and neither does a seek short of the
  end.
- **Memory.** A child holds a Python interpreter and decoded chunks, the chunks bounded
  by `DecoderLimits.max_decoder_memory`.

## 4. Sharp edges

**format**: inherent. **library**: upstream's. **archivey**: ours.

| What you see | Where | More |
| --- | --- | --- |
| A DEFLATE member that holds two streams, with a size and CRC that cover both, reads as both under rapidgzip and is `DataAfterEndError` without it | **library** / **archivey** | The end check starts from rapidgzip's last resume point (§3), which can sit in the second stream. A shorter second stream is refused either way; no known writer makes such a member. [`formats/zip.md`](../formats/zip.md) has the detail |
| A loop on crafted input in a child never ends | **library** | No timeout (§At a glance). Set the accelerators `OFF` for a latency budget |
| `use_rapidgzip=ON` with `process_isolation=NONE` raises `ArchiveyUsageError` when the config is built | **archivey** | rapidgzip runs only in a child (§At a glance) |
| A member stream used after `fork` raises `ArchiveyUsageError` | **archivey** | Its child belongs to the parent process (§2.2). Open the member again in the forked process. Closing the inherited stream there leaves the parent's child alone |
| Under PyPy, a reader that is never closed holds its decoders until a collection | **library** (PyPy) | Close readers; the readers already release the decoders they replace (`release_decoder`) |
| A rapidgzip child is not reused on macOS or Windows | **archivey** | Its memory peak cannot be reset there (§2.2). Windows has no file-range path at all |

## 5. Decisions

- **Isolate by observed crash, not by "native".** The bzip2 accelerator
  is a precaution (§1). Rejected: isolating every native decoder
  by default. The cost is large for the fast codecs, and the standard library's decoders
  have no known crash.
- **No setting isolates every native decoder** (maintainer, 2026-12-30;
  `ProcessIsolation.NATIVE_DECODERS`, deprecated in 0.8.0, went in 0.9.0). None of the
  decoders that only it isolated has a known crash, it made reads 1.05 to 6 times
  slower, and it gave every codec a second code path. Rejected: keeping it as a guard
  against a crash nobody has found, which reading in a process of your own also gives.
- **pyppmd in this process from 1.3.3** (ADR 0023, which reverses ADR 0022). Rejected:
  keeping the child for a defect that the oldest version archivey accepts does not have.
- **bzip3 in this process, and no child for any other library** ([ADR
  0024](../decisions/0024-bzip3-in-process-no-decoder-child.md), maintainer,
  2027-01-01). Until 0.8 a second kind of child ran one decoder object at a time.
  Rejected: keeping it for a library with no known crash, or for a plugin's.
- **`NONE` refuses `use_rapidgzip=ON`.** Rejected: rapidgzip in-process under `NONE`. Its
  abort on a truncated stream cannot be caught, and the setting would then mean "crash on
  a cut file".
- **rapidgzip children are reused within one open archive only** (§2.2). Rejected: a
  process-wide pool. The child holds one file's descriptor from its start, and a
  process-wide pool would keep that file open after the archive closes.
- **A kept error is never the instance raised** (§2.3). Rejected: raising the kept
  instance with `with_traceback(None)`, which bounds the traceback but still makes the
  cycle.
- **A file range, not a path, for a ZIP member.** The descriptor is passed at spawn, so a
  rename after the open cannot change what the child reads.

## 6. Open questions

- **Does rapidgzip still crash?** `scripts/investigations/accelerator_crash_search.py` answers it. A run
  with no crash over a new release would let the DEFLATE family come back in-process,
  and with it the bzip2 decoder, which is isolated only because the DEFLATE one is.
- **Where should brotli, inflate64 and pyppmd run on a free-threaded build?** Importing
  them turns the GIL back on. Today the default only defers the import until a stream
  needs them (`codecs/deps.py`, `LazyOptional`), and so it is for pyppmd. Running them
  in a child would keep it off, but archivey has no child for them any more (ADR 0024).

## 7. Verify

```bash
./scripts/test.sh tests/test_process_isolation.py tests/test_worker_scripts.py \
    tests/test_rapidgzip_file_range.py \
    tests/test_accelerator_truncation_abort.py tests/test_accelerator_takeover.py \
    tests/test_accelerator_memory_limit.py tests/test_error_translation.py
./scripts/test.sh --all-configs    # the configs without rapidgzip or pyppmd
```

The costs:

```bash
uv run --no-sync python scripts/investigations/bench_accelerator_reads.py   # reads through the rapidgzip child
uv run --no-sync python scripts/investigations/bench_rapidgzip_child.py     # the rapidgzip child against in-process
uv run --no-sync python scripts/investigations/bench_bzip2_child.py         # the same for bzip2
```

Whether the rapidgzip child is still needed: `scripts/investigations/accelerator_crash_search.py`.

## 8. References

- Decisions: [ADR 0024](../decisions/0024-bzip3-in-process-no-decoder-child.md) · [ADR
  0023](../decisions/0023-pyppmd-in-process-from-1-3-3.md), which supersedes [ADR
  0022](../decisions/0022-ppmd-always-in-a-child-process.md) · [ADR
  0008](../decisions/0008-single-accelerator-rapidgzip.md)
- Archived OpenSpec changes, under `openspec/changes/archive/`:
  `2026-10-20-native-decoder-process-isolation` (the setting) ·
  `2026-09-26-rapidgzip-deflate-child-process` (the rapidgzip child) ·
  `2026-10-02-rapidgzip-cut-stream-takeover` · `2026-09-26-ppmd-crash-isolation` ·
  `2026-09-26-ppmd-child-death-verdicts`
- Related pages: [`formats/gzip.md`](../formats/gzip.md) §2.3 ·
  [`formats/bzip2.md`](../formats/bzip2.md) §2.3 · [`formats/7z.md`](../formats/7z.md) ·
  [`formats/zip.md`](../formats/zip.md)
- Registers: [`known-issues.md`](../known-issues.md) §"rapidgzip accelerator: upstream
  defects", §"`pyppmd` before 1.3.3 crashes on damaged or crafted PPMd data", §"PyPy:
  rapidgzip, python-lz4, pyppmd and inflate64 misbehave" ·
  [`threat-model.md`](../threat-model.md)
- Investigations:
  [`process-isolation-overhead.md`](../investigations/process-isolation-overhead.md) ·
  [`rapidgzip-worker-deaths.md`](../investigations/rapidgzip-worker-deaths.md)
- User docs: [`docs/security.md`](../../docs/security.md#decoders-in-a-child-process) ·
  `docs/recipes.md`
- Code: `config.py` (`ProcessIsolation`, `AcceleratorMode`) ·
  `internal/streams/child_process.py` (spawn, exit classification) ·
  `codecs/rapidgzip_child.py`, `rapidgzip_worker.py`, `rapidgzip_select.py` ·
  `codecs/deps.py` (the minimum versions) · `streamtools/slice.py` (`file_region`)
