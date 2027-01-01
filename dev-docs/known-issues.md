# Known issues

This page lists only live archivey defects and live upstream bugs that archivey works
around. Each entry is short: symptom, affected versions, what archivey does, what remains,
upstream status, and a link to the evidence. A fixed archivey defect is deleted in the PR
that fixes it; the regression test and git history keep the record. Measurements, root
causes and rejected fixes live in [`investigations/`](investigations/), the standing rule a
mitigation imposes lives on the format handbook page ([`formats/`](formats/)), and by-design
behaviour lives in the handbook's sharp-edges tables and, when users hit it, in
the user docs ([`docs/formats.md`](../docs/formats.md) for format behaviour).

## `tell()` after an interrupt can count bytes that never came out (open)

**Symptom.** A program catches a Ctrl-C that stopped a read of a member and reads on.
When the interrupt landed on a line of a layer that had its bytes from the layer below
and had not returned them, `tell()` counts those bytes, and the next read starts after
them. The bytes returned are the ones at `tell()`, but a caller that joins what its
reads returned has a hole. All formats, with and without threads. In a ZIP pass, about
120 of the 280 lines that run under a read do this.

**What archivey does.** `AheadStream` puts its own count back. No other layer does.

**What remains.** The caller has to add up the bytes its reads returned and compare the
sum with `tell()`. `ArchiveStreamImpl` has such a count (`_delivered`), but it adds a
read's bytes before the `return`, where an interrupt can still land. So a fix there has
to put the count back when the read raises, before it compares.

## MacPaw `unar` / XADMaster: RAR5 solid after an empty entry is silent-wrong (open)

**Symptom.** On a RAR5 solid archive, `unar` fails on a member with data that comes after
an empty file or a directory, on stdout and on extract-to-disk. Selecting only the later
member does not help. Debian's 1.10.1 SIGSEGVs and loses output it had buffered for
earlier members; the XADMaster 1.10.8 lineage (the local build and Homebrew's bottle)
exits 0 with empty output. RAR4 is unaffected.

**What archivey does.** `unar` is the second RAR data program (used under `auto` when no
RARLAB program is found, or with `RarOptions(decompressor="unar")`).
`internal/backends/rar/unar.py` refuses, from the native listing, every RAR5 solid
member with data that follows an empty file, a directory or a junction (other links are
measured harmless), and names only the readable members to `unar`, so it never reaches
the crash. The same module handles the six other `unar` failures found on the fixtures:
it refuses RAR 1.5 compression, encrypted RAR 2.x to 4.x data (and compressed members
after it in the same solid stream), non-ASCII passwords, header-encrypted RAR5 volume
sets and prefixed volume sets, copies a prefixed single archive from where the RAR
starts, and names stream volumes under the set's own scheme. Pinned by
`tests/test_rar_unar.py`, which CI's macOS leg runs against the Homebrew
bottle.

**What remains.** The gate is built from measured shapes, and ANTI members and
packed-nonzero empty entries are untested, so a shape could slip past it. The per-member size and digest check
is the net.

**Upstream.** Not filed with XADMaster.

**Evidence.** [`alternative-rar-decompressors.md`](investigations/alternative-rar-decompressors.md)
§2026-09-26 measurements. Handbook: [`formats/rar.md`](formats/rar.md) §3.

## Debian/Ubuntu `unar` 1.10.1: some compressed RAR5 members come out empty (open)

**Symptom.** `unar` 1.10.1 (Debian and Ubuntu's package) writes nothing for a compressed
RAR5 member when a Huffman lookup near its end peeks past the last packed byte, solid or
not, and exits 0; under `-o -` stderr is empty too. About 1–6% of `-m3` members measured
do this. In a solid run over several entries, later members are lost as well, or come
out as stale window bytes, so the bytes found where the dropped member should be belong
to something else. Debian's 1.10.8 packages before 1.10.8+ds1-10 do the same (see Cause).

**What archivey does.** `find_unar` runs each `unar` it finds once, after the banner
check, on an 85-byte RAR5 archive embedded in `internal/external/unar.py` (the
`unar_drop__.rar` fixture), and requires the member's exact 14 bytes back. A build that
writes anything else, exits non-zero, or runs out of time is not used, and the answer
is cached per binary like the banner's. Under `"auto"` that `unar` counts as absent;
with `RarOptions(decompressor="unar")` a read raises `PackageNotInstalledError`. For the
patch's signature (exit 0, less than the member) it names the patch and says to install
RARLAB `unrar` or a `unar` without the patch; any other failure says what the run did
(its exit status, a signal, the wrong bytes). A check that cannot run at all, such as a
temporary directory with no space, is reported as that and is not cached.
`unar_rar5_probe_failure(path)` runs the check on any binary. Before the check existed,
and still as a second line for a build that passes it: every member read with `unar` is
checked against its declared size and its stored CRC32 or BLAKE2sp, so a dropped member
is reported as truncated and misplaced bytes in a solid run fail the digest; the solid
pass reads a member that has no digest through a `unar` run of its own, which writes it
exactly or not at all. Pinned by `tests/test_unar_probe.py`, and by
`tests/test_rar_unar.py` on the `unar_drop*` and `unar_stale*` fixtures.

**CI.** The Linux test legs install Ubuntu's `unar`, build upstream XADMaster 1.10.8
from source (`scripts/ci/install-unar-from-source.sh`) and put it first on `PATH`, so the
`unar` tests run against a build archivey uses. A separate step *expects* Ubuntu's
`/usr/bin/unar` to fail the check
(`test_distro_unar_matches_the_ci_expectation`, with `ARCHIVEY_DISTRO_UNAR_EXPECT=patched`).
The `unar-distro-packages` job does the same in containers for `debian:stable`
(expected patched), `debian:unstable` (expected clean) and `fedora:latest` (expected
clean); Alpine does not package `unar`. When one of these fails, the package changed:
flip the row's expectation, and, if Ubuntu's package passes, consider dropping the source
build. The test's failure message and the workflow comments say the same.

**What remains.** With a patched build and no other program, RAR member data cannot be
read with `unar` at all. A local dev box with Ubuntu's package skips the `unar` tests
unless a 1.10.8 build comes first on `PATH`; `scripts/setup-dev-env.sh` reports
`REFUSED unar` when that is the case.

**Cause.** Not upstream: it comes from `CSInputBuffer-bit-string-reading.patch`, which
Debian added in 1.10.1-2 and deleted in 1.10.8+ds1-10 (June 2026, for breaking imploded
ZIP members, Debian bug #1134346). With it, the bit reader raises end of file when fewer
bits remain than a Huffman lookup *peeks*, even when the code it uses is shorter; the
error is swallowed and the member comes out empty. `scripts/investigations/find_unar_probe_member.py`
models those reads and found the probe member; its `--validate 300 --check-unar
/usr/bin/unar` agreed with Ubuntu 24.04's package on all 563 compressed cases, 42 of
them solid pairs decided by the first member (2026-10-02). Measured on builds from source
(2026-10-01): upstream 1.10.1, 1.10.7, 1.10.8 (Homebrew's version) and master decode all
300 generated RAR5 archives and the `unar_drop*` / `unar_stale*` fixtures correctly; the
Debian 1.10.1 package build reproduces the drops, the same build without that patch does
not, and upstream 1.10.8 with the patch applied drops the probe member too. The RAR 1.5
refusal (`rar15-comment.rar` missing `FILE1.TXT`) has the same cause.

Which packages carry it (patch series read from the source packages in Ubuntu's archive,
2026-10-01): Ubuntu 22.04 (1.10.1-2build11), 24.04 (1.10.7+ds1+really1.10.1-3build1) and
26.04 (1.10.8+ds1-9build1) do; Debian 1.10.8+ds1-9 does, and is expected to be what
Debian 13 ships (not confirmed: no Debian mirror was reachable); Debian unstable's
1.10.8+ds1-10 does not. So no version string identifies an affected build: Debian's
1.10.8 packages print `unar v1.10.8` with or without the patch, and upstream 1.10.8 and
master still print `v1.10.7`. That is why archivey checks behaviour, not the banner.

**Upstream.** Nothing to file with XADMaster; the patch is Debian's, and Debian has
dropped it. Ubuntu picks that up with its next sync from Debian.

**Evidence.** [`alternative-rar-decompressors.md`](investigations/alternative-rar-decompressors.md)
§Compressed RAR5 member dropped. Handbook: [`formats/rar.md`](formats/rar.md) §3.

## rapidgzip accelerator: upstream defects

Bugs 3, 4 and 5 below were measured on rapidgzip 0.16.0 and are fixed in 0.17.0, the
floor since 2026-12-19 (PyPI yanked 0.16.0 and 0.16.1). 0.17.0's prebuilt wheels raise
where 0.16 aborted, on Linux, macOS and Windows: the canary tests record it, and the
crash search found no crash in about 250,000 damaged inputs on the three systems ([run
50546624909](https://github.com/archivey-dev/archivey/actions/runs/50546624909), 300 s
per codec, 2026-12-19). archivey keeps the child process anyway, for its memory cap:
0.17 holds decoded chunks with no limit the Python API can set, about 2 GiB for a 2 MiB
gzip of zeros ([`formats/gzip.md`](formats/gzip.md) §2.3). Bugs 1 and 2 (closing
accelerator objects at finalization, one accelerator library per process)
are fixed on archivey's side and written up in
[`rapidgzip-upstream-report.md`](investigations/rapidgzip-upstream-report.md) §6 and §7.

### Bug 3: rapidgzip terminates the process when its Python source raises (fixed in 0.17)

**Symptom.** When a rapidgzip object decodes from a Python file object and a callback into
that object raises (for example, the stream was closed underneath it), the C++ layer throws
`std::invalid_argument` ("Cannot convert nullptr Python object to the requested result
type") through a `terminate()` boundary and the process aborts with SIGABRT. It fires on
`read()`, on `close()` and on the GC-time finalize guard, so no Python `try` contains it.
Path sources are unaffected, because rapidgzip owns its own handle.

**What archivey does.** It never closes a source underneath a live accelerator stream: the
single-file reader's `_close_archive` leaves the non-owning `SharedSource` behind member
streams open, so `reader.close()` with a member stream still open cannot trigger it. For a
caller's own stream that fails or is closed mid-read:

- Every codec rapidgzip decodes (gzip, zlib, raw DEFLATE and bzip2) runs in a child
  process (Bug 4). The child's source never raises (a failed read is an end of input);
  this process serves the reads from the caller's stream and raises the caller's
  exception itself, marked as the caller's, so no codec takes it for a verdict on the
  data. (An `EOFError` from an archive's source is `TruncatedError` before it gets
  here: [`topics/errors.md`](topics/errors.md).) The decoder took the fault for the end
  of its input, so the stream is then given up for good: every later `read`, `seek` and
  `tell()` raises `ReadError`, even after the caller's source recovers
  ([`topics/member-streams.md`](topics/member-streams.md) §3).

Pinned by `tests/test_accelerator_bug3_trap.py`. The stdlib codec fallbacks raise an
ordinary `ValueError`.

**What remains.** Nothing: 0.17 raises here
(`test_bug3_untrapped_raw_rapidgzip_does_not_abort`, on every platform). The child
process stays for its memory cap.

**Upstream.** Fixed in 0.17.0.

**Evidence.** `tests/test_accelerator_bug3_trap.py`; [`formats/bzip2.md`](formats/bzip2.md)
§2.3.

### Bug 4: rapidgzip aborts on a truncated DEFLATE stream (fixed in 0.17)

**Symptom.** rapidgzip calls `std::terminate` (SIGABRT) when it decodes a gzip, zlib or raw
DEFLATE stream that ends early:

```
terminate called after throwing an instance of 'std::logic_error'
  what():  The bit buffer should not contain more data than have been read from the file!
```

The throw comes from a destructor (`GzipChunk::determineUsedWindowSymbolsForLastSubchunk`
→ `BitReader::tell()`), so it fires for a path, a file object and a `BytesIO` alike, on
files from about 380 KB up; on an 8 MB gzip, 27 of 30 random cuts aborted. The macOS build
raises `Unexpected end of file when getting block ...` instead. bzip2
(`IndexedBzip2File`) never aborted in 110 tries, nor in the crash search below.

**What archivey does.** gzip, zlib and raw DEFLATE decode through rapidgzip in a child
process (`rapidgzip_child.py` running `rapidgzip_worker.py`). bzip2 does too, as a
precaution: its decoder has not been seen to abort, but it comes from the same library.
The abort ends the child, and
the parent reports it by how the child ended: an abort naming this truncation is
`TruncatedError`, another crash `CorruptionError`, SIGKILL `ResourceLimitError`, anything
else `ReadError`. `tests/test_accelerator_truncation_abort.py` pins the reporting and
keeps a canary that raw rapidgzip raises, and does not abort, on every prebuilt wheel.

A crash hands the read to the standard library, which starts at the last index point the
reader passed, so a cut stream delivers the same bytes as without rapidgzip
([`formats/gzip.md`](formats/gzip.md) §2.3). Before that, rapidgzip's read-ahead lost
everything it had decoded past the reader: up to the whole stream for a cut file of tens
of MB with every core decoding.

**What remains.** Nothing runs rapidgzip in the caller's process.
`scripts/investigations/accelerator_crash_search.py` runs both decoders in-process on
damaged input, in a process it watches, and reports each crash by its signature;
`.github/workflows/accelerator-crash-search.yml` runs it monthly and after a merge that
changes the lockfile, on Linux, macOS and Windows. A new signature (any bzip2 crash)
turns the run red.

**Upstream.** Fixed in 0.17.0: a cut stream raises a catchable exception. Before that,
wrapping the `Finally` guard's `bitReader.seekTo()` in
`GzipChunk::determineUsedWindowSymbolsForLastSubchunk` in `try`/`catch` and building
0.16.0 from source had the same effect.

**Evidence.** [`rapidgzip-upstream-report.md`](investigations/rapidgzip-upstream-report.md)
§2; the design and costs are in [`formats/gzip.md`](formats/gzip.md) §2.3.

### Bug 5: rapidgzip keeps the Python file object it reads from (fixed in 0.17)

**Symptom.** `IndexedBzip2File(f)` never releases `f`: after `close()` and a garbage
collection, a weak reference to `f` is still alive, and so is every bound method of `f` it
took. Each open also leaks a little native memory. Measured on rapidgzip 0.16.0 with an
`io.BytesIO` subclass, through archivey and directly.

**What archivey does.** bzip2 decodes in a child process (Bug 4), one per stream, and the
child's memory goes when it ends. The child reads a caller-owned stream through this
process, which drops it when the stream closes. Before bzip2 moved to the child, an
in-process shim between rapidgzip and the caller's stream did that, and before the shim,
every accelerated bzip2 open of a `BytesIO` leaked a full copy of its buffer: a fuzz run
over the accelerated bzip2 path ran out of memory after about 36 000 inputs.

**What remains.** Nothing. On 0.17.0 (Linux, 2026-12-19) the file object is freed after
`close()`, and 3,000 opens showed no RSS growth, for gzip and bzip2 alike.

**Upstream.** Fixed in 0.17.0. The reproduction is in
[`investigations/rapidgzip-upstream-report.md`](investigations/rapidgzip-upstream-report.md) §9.

**Evidence.**
`tests/test_accelerator_corruption.py::test_indexed_bzip2_frees_a_stream_source_after_close`
pins that the caller's stream is freed. In-process, Python objects measured with `tracemalloc` over
1 000 opens after 200 warm-up opens of a 4 kB `.bz2`: 0 bytes per open from a path, about 1.7 kB
from an `io.BytesIO`. Native memory measured by RSS over 3 000 opens: 2 to 5 kB per open, noisy,
for every source.

## `pyppmd` crashes on damaged or crafted PPMd data (fixed upstream; isolation kept)

**Symptom.** pyppmd 1.3.1 and earlier have a known issue that can crash the process on
damaged or crafted PPMd data. pyppmd 1.3.2 fixes it (GHSA-rhhf-rggw-xcx8,
GHSA-56q7-p87j-g8vc, GHSA-292h-wr4f-7p88, GHSA-8pqq-65h4-fmhg), 1.3.3 fixes an abort
when the output buffer grows, and archivey requires 1.3.3 from 2026-12-19.

**What archivey does.** With archivey-speedups installed, its Rust decoder reads PPMd
and pyppmd is not used. Otherwise every PPMd member decodes in a child process unless
`process_isolation` is `NONE` (`ppmd_child.py`, ADR 0022), and a crash becomes
`CorruptionError` for that member. `PpmdDecoder` (`streams/codecs/ppmd_decoder.py`) also
holds a member up to `DecoderLimits.max_ppmd_held_input` and hands it to pyppmd whole.
Tests: `tests/test_ppmd_crash_isolation.py` and `tests/test_ppmd_raw_streams.py`; the
non-blocking PPMd native stress workflow watches for regressions.

**What remains.** Required CI keeps `--allow-exit-after-green` for
`tests/test_ppmd_raw_streams.py`. Measured against 1.3.3 on 2026-12-20 (no crash in
7,200 generated damaged and edge-case decodes, whose first 1,200 crashed 1.3.1 in 22 of
their 60 batches; valgrind clean on a freed decoder waiting for input; `MemoryError`,
not an abort, on a refused allocation), `PpmdDecoder` dropped its workarounds for 1.3.1:
the NULs fed at teardown and at compressed EOF, the split decode calls, and the drains
past an early `eof`. The child-process rule and the held member stay; dropping them is
the maintainer's call. pyppmd sets a PPMd7 decoder's `eof` only at an end mark (from
1.3.2), which a 7z stream does not have, so `PpmdDecoder` holds back the pack's last
byte to check that a 7z member uses all its input. A 7z PPMd member whose declared size
stops a few symbols before the end of compressible data reads clean: those symbols need
no more input, and pyppmd does not expose the range code 7-Zip checks (archivey-speedups
checks it, so there such a member is refused as 7-Zip refuses it). The 7z CRC
catches it where the member has one (`dev-docs/formats/7z.md`). With pyppmd 1.3.1 still
installed (below the `[recommended]` floor, which archivey does not check at run time),
every 7z PPMd member fails with `TruncatedError`.

## PyPy: rapidgzip, python-lz4, pyppmd and inflate64 misbehave (open)

**Symptom.** Under PyPy 3.11 (the `pypy3.11 / extras` CI job). The versions below
are what that job resolved on 2026-10-20, not floors: rapidgzip 0.16.0, lz4 4.4.5, pyppmd
1.3.1, inflate64 1.0.4. The job's install step prints the versions each run resolves, so
check a newer run before assuming a later release still fails.

- rapidgzip refuses valid gzip streams ("Failed to detect a valid file format"), reads a
  bzip2 stream as empty, and aborts the process when it reads a Python file object.
- python-lz4's frame decoder segfaults on an ordinary frame, and the crash surfaces later
  at unrelated places in the suite.
- pyppmd runs its cffi build, which ends a valid PPMd member early: the decoder relies on
  how the C extension reports the end of data (`ppmd_decoder.py`), and the cffi build
  reports it sooner, so the read returns data cut short.
- inflate64 is wrong in both directions once a call handles more than about 32 KiB. With
  PyPy 3.11.17 and inflate64 1.0.4, measured on 300,000 random bytes:
  - `Inflater.inflate` of a valid stream fed in pieces of 40,000 bytes or more returns
    wrong bytes from offset 128, with no error. Pieces of 32,769 bytes or fewer decode
    correctly.
  - An input of 32 KiB that expands to about 64 KiB segfaults the interpreter.
  - `Deflater` output differs from CPython's from byte 129, and CPython's `Inflater`
    refuses it with error -3.
  - 1,000,000 bytes of one 44-byte line repeated, passed to one `Deflater.deflate`
    call, segfault the interpreter; 900,000 bytes do not. 1,000,000 zero bytes or
    random bytes do not either.

  A decoder child runs the same interpreter, so process isolation does not help.

**What archivey does.** It treats rapidgzip, python-lz4, pyppmd and inflate64 as absent under
PyPy, whether installed or not (`deps.unused_reason` in `internal/streams/codecs/deps.py`;
`rapidgzip_child` refuses to start the child). `MissingComponent.reason` carries why, and
every report of a missing package (the `PackageNotInstalledError` of a read,
`format_availability()`, the registry's refusal and `archivey --version -v`) shows it in
place of the install advice. LZ4, PPMd and Deflate64 data cannot be read there; `AUTO`
decodes gzip, zlib, deflate and bzip2 with the standard library, and `ON` raises. The tests
treat the four as not installed under PyPy (`UNUSED_UNDER_PYPY` in `tests/conftest.py`).

**What remains.** PPMd reads under PyPy need either a pure-Python PPMd decoder or a
workaround for how pyppmd's cffi build reports the end. LZ4 needs a python-lz4 that runs
under PyPy. rapidgzip needs upstream support for PyPy. Deflate64 needs an inflate64 that
handles large buffers under PyPy (its cpyext build), or a pure-Python Deflate64 decoder.

**Upstream.** Not filed with rapidgzip, python-lz4, pyppmd or inflate64.

**Evidence.** The `pypy3.11 / extras` job logs in CI; PyPy is not a supported interpreter
([`docs/install.md`](../docs/install.md) §PyPy).

## Intermittent Linux full-suite heap corruption (`[all]` / Hypothesis late crash; open, the 2026-11 soak did not reproduce it)

**Symptom.** On GitHub Actions `ubuntu-latest` required legs with `--extra all` or
`all-lowest` (py3.11 to 3.13, sometimes 3.14), the suite process dies with
`Fatal Python error: Segmentation fault` (exit 139) or `Fatal Python error: Aborted` (exit
134). The stack at death is a late symptom of a heap already corrupt, not the corrupting
call:

| Crash site (examples) | What it means |
|-----------------------|---------------|
| `Garbage-collecting` → `hypothesis/internal/charmap.py` during `test_property_safety.py::test_normalize_total_and_idempotent` | Hypothesis touches the allocator after earlier native work poisoned the heap |
| `Garbage-collecting` → `subprocess._close_pipe_fds` / `Popen` in `rar.unrar.open_unrar_p` (e.g. `test_multi_volume_stream_materialization`) | GC plus a new subprocess while the heap is bad |

Fatal logs list `backports.zstd`, `lz4`, `_brotli`, `pyppmd.c._ppmd`, `rapidgzip` and
`_cffi_backend` among the loaded extension modules. `[core-only]` legs and the macOS and
Windows `[all]` legs are typically clean on the same commits. A local
`uv run --no-sync pytest tests/ -q` is often green, so there is no one-shot repro. This is
not the pyppmd defect above: a green PPMd stress run does not clear it, and the fatal
stacks are not in a PPMd decode.

**Suspects (unconfirmed).**

1. The in-process rapidgzip decoder in a long-lived pytest process. Every codec now runs
   rapidgzip in a child process (Bug 4), bzip2 included, so the suite's own process no
   longer loads it. The last recorded red runs predate the move. The soak of 2026-11-10
   (below) found no crash after it.
2. Allocator layout: many natives loaded together, plus coverage and GC, with Hypothesis
   or `subprocess` only the tripwire.
3. Not the gzip/zlib truncation-recovery logic: the crashes do not stack in
   `DecompressorStream` or `verify.py`.

**What archivey does.** CI splits the required `[all]` and `[all-lowest]` jobs into four
steps so a corrupted heap in one cannot take down another. That is CI hygiene, not a
product fix.

**Measured 2026-11-10 and 2026-11-11.** 32 whole-suite passes in the shape the crashes
came from (one long-lived pytest process, serial, pytest-cov on, `PYTHONFAULTHANDLER=1`),
and no process died. 30 ran on `ubuntu-latest` in two runs of `heap-corruption-soak.yml`
(42834255485 at 7a0bfab and 43108671291 at 5cbc64d), each with py3.11, 3.12, 3.13 and 3.14
`[all]` and py3.11 `[all-lowest]`, three passes each; 2 ran in a Linux container (py3.11
`[all]`). In 2026-07 the same shape crashed in four CI runs within days, often on two legs
of one run. Zero in 32 puts the per-pass rate below about 9% at 95% confidence (the rule
of three), far under what those runs showed. The crash is not reproduced in the current tree;
the cause was never found, so it is not shown fixed either.

**What remains.** Re-run `heap-corruption-soak.yml` (on demand) after a native dependency
upgrade or a change that brings a native decoder back into the parent process. If a pass
dies, the A/B without rapidgzip in the investigation page is the next step. The four-step
CI split stays: it is cheap, and it is what keeps one native crash from hiding the rest of
the suite's results.

**Upstream.** Unknown owner; nothing to file yet.

**Evidence.** [`linux-heap-corruption-soak.md`](investigations/linux-heap-corruption-soak.md):
the CI step split, the soak and A/B recipes, the recorded red runs and the 2026-11-10 soak.

## PyPy: a C `bool` member reads as an int (open, upstream)

**Symptom.** Under PyPy 3.11.17, a C extension's `bool` struct member (`Py_T_BOOL`) can read
as an int. backports.zstd's `ZstdDecompressor.eof` reads `False` before a frame ends and the
int `1` after it, where CPython gives `True`; `needs_input` read `False` in the same run.
A check that wants `isinstance(value, bool)` drops it, which is how every zstd read in a
decoder child failed with `AttributeError: eof`.

**What archivey does.** The decoder worker takes any int as a flag and sends `bool(value)`
(`_state` in `internal/streams/codecs/decoder_worker.py`). Pinned by
`test_a_flag_read_as_an_int_is_reported_as_a_bool` and
`test_an_int_flag_reaches_the_parent_as_a_bool` in `tests/test_decoder_child.py`.

**What remains.** Any other code that type-checks a flag read from a C extension for `bool`
has the same gap. Truth tests (`if decoder.eof:`) are unaffected.

**Upstream.** Not filed with PyPy.

**Evidence.** A two-line check under PyPy 3.11.17:
`d = ZstdDecompressor(); d.decompress(compress(b"abc")); type(d.eof)` is `int`.

## PyPy: `BufferedRandom.readinto` over-reports its last partial fill (open, upstream)

**Symptom.** Under PyPy 3.11.17, `io.BufferedRandom.readinto` (a file opened `w+b` or
`r+b`, also under `tempfile.NamedTemporaryFile` and a spilled `SpooledTemporaryFile`)
returns more than it filled when fewer bytes are left than the buffer holds. For a
5,000-byte file read into a 128-byte buffer, the last call returns 16 for the 8 bytes
left, so a caller that trusts the count takes 8 stale bytes from the buffer; 300 bytes
read 128 at a time give 344. `read` and a read-only `BufferedReader` are right, and a call
whose buffer is no larger than what is left is right too.

**What archivey does.** Under PyPy, `ArchiveSource`, the one wrapper over a caller's
stream, fills its buffer with `read` instead of the caller's `readinto`
(`_readinto_or_stall` in `internal/source.py`). Pinned by
`test_readinto_over_a_read_write_file_counts_only_what_it_filled` in
`tests/test_archive_source.py`, which fails under PyPy without it, and on CPython by
`test_under_pypy_the_boundary_reads_and_never_trusts_a_readinto_count`, which forces the
PyPy flag over a double that over-reports the same way. The `spooled_tempfile` and
`named_tempfile` cases of `test_readinto_yields_content` in `tests/test_stream_inputs.py`
call the file's own `readinto`, so they skip under PyPy.

**What remains.** Nothing beyond the pins above; the PyPy CI job runs both of them.

**Upstream.** Not filed with PyPy.

**Evidence.** Write 5,000 bytes to `open(path, "w+b")`, `seek(0)`, then call
`readinto(bytearray(128))` until it returns 0: the counts add up to 5,008.

## PyPy: buffer views and non-blocking `readinto` (open, by design upstream)

**Symptom.** Two PyPy 3.11 behaviours that CPython does not share. A `memoryview` that
goes out of scope is released only at a garbage collection, so a caller that resizes the
buffer it handed to `readinto` (`RawIOBase.read` does) gets `BufferError: Existing exports
of data: object cannot be re-sized`. And a non-blocking buffered reader with nothing ready
answers `readinto` with 0, the same as at the end, where CPython answers `None`.

**What archivey does.** Every `readinto` releases its views before it returns, a rule in
`try_readinto`'s docstring and in CONTRIBUTING.md §Coding standards. `ArchiveSource`, the
one wrapper over a caller's stream, asks a 0 again with `read` (`_readinto_or_stall` in
`internal/source.py`), so a stall raises `BlockingIOError` instead of passing for the end.
That is the CPython path. Under PyPy the caller's `readinto` is not called for a
non-empty buffer (see the `BufferedRandom.readinto` entry above): `read` answers a stall
with `None`, which raises the same way, so no 0 arrives to be asked again. The zero-answering doubles in
`tests/test_archive_source.py` pin the 0-confirm on CPython only; under PyPy they reach
`read` directly.

**What remains.** A new `readinto` that keeps a view fails CI only if a test resizes its
buffer under PyPy, and the 0-confirm is still exercised on CPython only.

**Upstream.** Not filed; both are documented PyPy behaviour rather than bugs.

**Evidence.** The PyPy job in `.github/workflows/ci.yml`; the tests named above.

## PyPy: native decoder memory (open, by design upstream)

**Symptom.** Under PyPy 3.11, after the suite has run for a while, every `subprocess` call
in a worker fails with `OSError: [Errno 12] Cannot allocate memory` from `_fork_exec`,
while the worker's RSS is only a few GB. A PyPy decoder from `lzma` (cffi), `bz2`,
`backports.zstd` or `brotli` frees its native buffers only when a major collection takes
it, and their size is invisible to the GC, so that collection comes late. A run that drops
thousands of decoders keeps their dictionaries allocated, glibc grows its heap to hold
them, and `gc.collect()` frees them without shrinking the heap. With heuristic overcommit,
`fork` refuses once the private writable mappings outgrow RAM plus swap.

**What archivey does.** `internal/streams/native_memory.py`. Each decoder `Natives` builds
in-process reports its likely size with `__pypy__.add_memory_pressure`, as PyPy's own
`LZMACompressor` does:

- liblzma: the filter chain's dictionary, else 8 MiB, capped by `memlimit`;
- zstd: 8 MiB, capped by `window_log_max`;
- bzip2: 3.5 MiB;
- brotli: 4 MiB.

A decoder's `close` also ends its liblzma decoders with `ffi.release` and cancels their
pressure, because only the stream declares the real dictionary (up to 4 GiB uncapped).
It lets go of its `bz2` decoder too, which has no way to be ended. PyPy frees a chain of
objects with finalizers one link per collection, so the 3.5 MB decoder at the bottom of a
closed `tar.bz2`'s streams stayed for 12 collections (PyPy 3.11.15), and now goes at the
first. zstd and brotli decoders are not dropped this way, and nothing has measured them.
Pinned by `tests/test_decoder_memory_pressure.py`: each estimate exactly, and 1,600 dropped
xz decoders in a fresh interpreter, where the last 800 must add under 2 GiB through `/proc`.
With the accounting, the growth levels off at whatever pressure PyPy lets build before a
major collection. That level is large and varies: 800 drops reached 3,725 MiB in an xdist
worker (PR #901) and 2,120 MiB in a fresh interpreter (PR #951), and both passed on a
re-run. So the test checks that growth levels off, not how high. Without the accounting,
growth is linear at 8 MiB per drop. The drops run in a child process because the worker
reading was 1.76 times the fresh one, likely because PyPy's threshold scales with the heap
the last collection left (inferred, not reproduced). Each CI run writes the curve to the
job summary.

**What remains.** A zstd frame can reserve up to `window_log_max` (2 GiB under the default
`max_decoder_memory`) and nothing frees it before a collection, nor a brotli window over
4 MiB: neither library can free its state early under PyPy, and reporting the cap would
force a major collection per decoder. A caller who drops streams unclosed relies on the
estimates alone. The PyPy CI job runs the pins above; nothing measures the zstd or brotli
windows, what a caller who leaves streams unclosed really uses, or what the same drops
cost in a long-lived process with a large heap, the shape the ENOMEM failures had.

**zlib copies.** PyPy's `decompressobj.copy()` leaks zlib's inflate state, about
7 KiB, on every call: `inflateCopy` in `rpython/rlib/rzlib.py` allocates the copy with
`inflateInit()`, whose state zlib's `inflateCopy` then overwrites without freeing. No
collection reaches it. The rest of a copy, its 32 KiB window, waits for a major
collection, which copies barely bring forward (40 KB of pressure per copy did not change
the growth). Measured on PyPy 3.11.15 (7.3.23): 60,000 copies hold 2.6 GB; with
`gc.collect()` every 1,000 copies, 200,000 copies keep 1.5 GB; the same count of new
decompressors stays at 98 MB. The pipe path that keeps the bytes before a zlib error
(`_KeepsOutputBeforeErrors` in `codecs/deflate_decoder.py`) used to take a copy before
every bounded step, which is one copy per byte on a source that returns one byte per
read: one parametrised case of `tests/test_arrived_codec_input.py` took 64,121 copies
and grew its worker by 2.7 GB. In the merge queue's PyPy job that put the runner's four
workers past its 16 GB, the runner stopped answering, and the job ran into its
45-minute limit with no log (2026-11-13 and 14). The path now takes one copy per
`REPLAY_MAX_STEPS` steps, 1 MiB of input or 8 MiB of output, and replays the steps since
the copy on an error. Where the copy leaks (`native_memory.ZLIB_COPY_LEAKS`: every
PyPy so far; `_PYPY_ZLIB_COPY_FIXED` names the first fixed release once one exists),
archivey takes no zlib copy at all (maintainer's ruling, 2026-11-14: a leak that never
ends would grow a long-lived process without bound). There, a damaged pipe loses the
failing call's bytes, at most 64 KiB, as every other codec does on a pipe, and gzip,
zlib and raw DEFLATE record no snapshot seek points (`ZlibSnapshot`), so a backward seek
decodes again from the start of the member. On a 64 MiB text gzip under PyPy 3.11.15,
15 random seeks took 4.8 ms median with snapshots and 71 ms (max 384 ms) without; a
full read is about 600 ms.

**Upstream.** Not filed; PyPy documents that native memory needs
`add_memory_pressure` from whoever allocates it. The copy that is never freed is a PyPy
bug (the `rzlib` cause above), not filed yet.

**Evidence.** PR #927. On main, the PyPy job's extras step had 163 failures and
53 errors, 154 of them ENOMEM, with one worker's `[heap]` mapping at 74 GB. With the fix
it had 35 failures, 12 errors and no ENOMEM. On the runner, 800 dropped default-preset xz
decoders hold 9 MB on CPython and 6.4 GB on PyPy; with 8 MiB of pressure each, the PyPy
heap stays at 82 MB. The xdist worker count and `PYPY_GC_MAX` are not the cause.

## Decoding threads can stay after a caught Ctrl-C (open)

**Symptom.** With `decode_threads` above 1, a program that catches a Ctrl-C raised
inside a read of a ZIP or 7z pass can keep that pass's threads, blocked, until it exits.
They hold the reader, its source and up to 128 MB of decoded data. After such a ZIP
pass, several `open()` calls at once (`concurrent_operations=True`) can report a sound
archive as damaged. In a test that interrupts reads over and over, threads were left
after 4 to 55 interrupts. The option is off by default.

**What archivey does.** Nothing yet. A pass that no signal interrupts ends its threads.

**What remains.** The fix changes how a pass ends, and comes with the next minor
release.

## A damaged xz stream can lack the last good byte (open)

**Symptom.** A read of a damaged stream gives the bytes before the damage, then raises.
In these cases it gives one byte too few:

- The block's own check is wrong.
- A good block before the damage has LZMA2 chunks that average under 4 KiB.

The error is still raised.

**What archivey does.** The second decode that recovers the bytes before an error feeds
the library one byte at a time, and the library reports the damage in the call that
would have released the last byte. So it gives liblzma one xz block at a time
(`_BlockwiseDecompressor`), which does not help in the cases above.

**Evidence.** `tests/test_decode_prefix.py` covers the xz cases that work.

## A seek to the end that a strict policy stops leaves the position where the decoder is (open)

**Symptom.** A compressed stream has data after its end, the policy raises for
`ARCHIVE_TRAILING_DATA`, and the first thing that reaches the end is
`seek(0, SEEK_END)`. The seek raises. After it, `tell()` is where it was before the seek
for some codecs and settings, and the end or a place on the way for others: it depends
on the accelerator and on `max_ratio`. The next `read()` starts from there.

**What archivey does.** `tell()` is right in every case, so a caller that asks for it,
or seeks again, reads the right bytes. Once the data has been reported, a seek no longer
raises for it.

**Evidence.** 12,000 random bytes and a short trailer,
`open_stream(..., seekable=True)`: bzip2 under the default ratio limit gives 0 without
the accelerator and 12,000 with it; zlib without a ratio limit gives the opposite. gzip,
zlib and bzip2 of 3 MB give 2,097,152 with the limit.

## Converting a `.cue` disc over one of its track files can lose members (open)

**Symptom.** `add_members()` and `archivey convert` stop at a member that can't be read
when the new archive replaces a file the reader reads
([`topics/writing.md`](topics/writing.md) §Guarantees). For a disc opened by its `.cue`
sheet, or by a raw `.bin` that a sheet of the same name beside it names, archivey knows
only the file it was given. If the new archive replaces another `.bin` of the disc, the
member is left out with a warning and its data is gone.

**What remains.** The ISO reader in `archivey-disk-images` opens the track files itself,
and `ReaderContext` has no way for a reader to say which other files it reads. That
needs a new public name.

## Converting a ZIP over itself loses members that its index leaves out (open)

**Symptom.** `add_members()` and `archivey convert` refuse to replace an archive whose
reader reports that it may hold more than it lists. A ZIP with members that its central
directory does not name, such as two ZIPs joined into one file, gets no such report. It
is replaced with no notice, and those members are gone. With `--salvage` and another
output name they are kept.

**What remains.** Bytes before the first listed member are normal in a self-extracting
ZIP, so a report needs to tell members there from a program.
