# Codec kernels: archivey-speedups and the Python twins

**In one minute.** archivey has its own Python decoders for a number of old or rare
formats: CAB's LZX, Unix `compress` (`.Z`), LZO, 7z's BCJ2 and its ARM64 and RISC-V
branch filters, ZIP's traditional encryption (ZipCrypto), LHA's CRC-16, and Apple's
LZFSE and LZVN (DMG images and HFS+ compressed files). The optional `archivey-speedups`
package has Rust versions of the same ten kernels. Each Python decoder has a *twin* with
the package's exact API, and a switch picks the Rust kernel or the twin: one switch per
package module, so the two branch filters share one. A call site builds its decoder
through the switch and does not know which one it got: both give the same bytes and
raise the same errors, so the package changes speed only. PPMd and Brotli are the
exceptions: they have no Python twin, and pyppmd or `brotli` decodes them where the
kernel cannot run (§2.6, §2.7). This page covers the switch, the two sides, what happens
under `NATIVE_DECODERS`, and the rules for changing a kernel. The guide's [streams and
codecs](../guide/06-streams-and-codecs.md) page sets the codec layer in context.

The code is in `src/archivey/internal/kernels/` (archivey's side) and
`packages/archivey-speedups/` (the package). Other pages own parts of this, and this
page links them rather than repeating them:

- The design and its rulings are the archived openspec change `rust-codecs-package`
  (`openspec/changes/archive/2026-12-26-rust-codecs-package/design.md`): D3 the decoder
  API, D4 the revisions, D4a the switch, D5 installing and isolation, D7 and D8 wheels
  and release.
- What each format does with its kernel is on the format's page:
  [`cab.md`](../formats/cab.md) (LZX), [`7z.md`](../formats/7z.md) (BCJ2 and the branch
  filters), [`unix-compress.md`](../formats/unix-compress.md) (LZW),
  [`squashfs.md`](../formats/squashfs.md) (LZO blocks), [`lha.md`](../formats/lha.md)
  (CRC-16), [`zip.md`](../formats/zip.md) (ZipCrypto) and [`dmg.md`](../formats/dmg.md)
  (LZFSE and LZVN).
- The decoder child that runs the kernels under `NATIVE_DECODERS` is
  [`process-isolation.md`](process-isolation.md)'s.
- The package's own README (`packages/archivey-speedups/README.md`) has the table of
  kernels, their package names and their twins, and the developer commands.

## At a glance

- **Seventeen kernels.** The formats in packages of their own (LZX, LZH, the old ZIP
  methods, LZO1X, Snappy and its CRC-32C, ADC, LZFSE, LZVN) reach theirs through
  `speedup()` alone. The rest have a switch each: `kernels.crc16_arc`,
  `kernels.zipcrypto`, `kernels.filters` (ARM64 and RISC-V, two kernels), `kernels.lzw`,
  `kernels.ppmd`, `kernels.brotli` and `kernels.bcj2`. Each takes the call's excluded
  libraries (and, for a decoding kernel, whether the call is isolated). Most return a
  namespace with the package module's names: `kernels.bcj2(...).Decompressor`, and so
  on. `kernels.crc16_arc`, `kernels.lzw` and `kernels.ppmd` return the package's
  function or class, or `None` (§2.1), and `kernels.brotli` only says whether the kernel
  can run (§2.7).
- **Same bytes, same errors.** The package raises its own `CorruptDataError`,
  `TruncatedDataError` and `UnsupportedDataError`. archivey's wrappers raise them as
  `CorruptionError`, `TruncatedError` and `UnsupportedFeatureError` with the same
  message, and the twins raise those directly. A message differs only where the Rust
  kernel refuses something only a caller can reach (two LZX frame-size cases, in the
  package README).
- **One switch for the caller.** `OptionalLibrary.ARCHIVEY_SPEEDUPS` in the call's
  `FormatPolicy` (`exclude_libraries` or `only_libraries`) turns the package off. No
  environment variable does.
- **Isolation.** Under `KNOWN_CRASHES` (the default) and `NONE` the kernels run in the
  caller's process. Under `NATIVE_DECODERS` every decoding kernel but BCJ2's runs in the
  decoder child. BCJ2 decodes as its twin there, and CRC-16, CRC-32C and ZipCrypto stay
  in the caller's process under every setting (§2.4).
- **A Rust panic is `CorruptionError`.** The panic is its cause, and the kernel object
  that panicked refuses every later call (§2.3). A Snappy block is the exception: Python
  decodes it again (§2.8).
- **What you might expect and will not find:**
  - A kernel for every decoder archivey has. The ones in the package's README have one;
    the rest are Python or another library only.
  - The package's whole API on the twins. A twin has only what archivey's call sites
    use: no state methods (`getstate`, `from_state`, and `copy` except ZipCrypto's),
    and no LZX `unused_data` or `total_in`. The package's stubs
    (`python/archivey_speedups/`) have the whole API.
  - A way to tell, from outside, which side decoded a member. Nothing in the result
    changes. LZO, PPMd, Brotli and Snappy are the kernels whose backend a reader records
    (§2.1, §2.6 to §2.8).
  - Rust parsers. The package holds decoding kernels only; archive parsing stays in
    Python.

## Guarantees

What a program that calls `archivey_speedups` itself may rely on, as archivey does. What
archivey promises with and without the package is DR-5
([`design-rules.md`](../design-rules.md#dr-5-same-input-same-outcome)). The tests are
`packages/archivey-speedups/tests/`: `test_api.py` for the API, `test_parity.py` against
the Python twins. The rules come from the change's own spec
(`openspec/changes/archive/2026-12-26-rust-codecs-package/specs/speedups-package/spec.md`).

| Guarantee | Why |
| --- | --- |
| The package has no dependency and does not import archivey. It holds decoders, filters and checksums that archivey calls, and no archive parser, file access or policy | It can be used, and reviewed, alone |
| A checksum is a function like `zlib.crc32`: `name(data, value)`, which goes on from an earlier value | A caller already knows how to use it |
| A stream decoder is shaped like `lzma.LZMADecompressor`: `decompress(data, max_length)`, `eof`, `needs_input`, `unused_data` (LZH has no `unused_data`, and `ends_clean` in its place). BCJ2 is the exception: it reads its four streams itself, so it has `read(max_length)` and `eof` instead. None returns more than `max_length` bytes in one call | The same, and a caller can bound what one call returns |
| Where the format has no end marker (LZW, LZX), input that stops early only means that more is needed, until `flush()`. LZW's `flush()` reports a cut it can only suspect in `truncation`, and does not raise | The bytes before a cut are kept, and a cut the data cannot prove is not called damage |
| A function that decodes one block takes `out_size=`, and `decompress` raises when the block gives another size. Where a container records only the most a block may hold, it takes `max_size=` instead | A crafted block cannot make the caller hold more than it asked for |
| Memory is bounded by an argument, by the input's length or by the format's own window, never by a size that only the data declares | The same |
| Errors are `CorruptDataError`, `TruncatedDataError` and `UnsupportedDataError`, all a `CodecError` and a `ValueError`. After a decode error, an LZW, LZX or BCJ2 decoder raises it again on every later decoding call | A caller can catch one class, and cannot go on from a broken state |
| An integer outside its parameter's range raises `ValueError`, with one message on every platform. LZX's `window_bits` raises `CorruptDataError` instead | Python's own conversion error has a message that differs by platform. A window size comes from the archive, so a wrong one is damage |
| Every buffer type is accepted. One that is not `bytes` is copied first, so a `bytearray` that another thread changes during the call is read as it was at one moment. Changing any other shared buffer (`mmap`, `array`) during a call is for the caller to prevent | Decoding goes on without the GIL. Only `bytearray` has a lock that the copy can hold, as with the standard library |
| An object is for one thread at a time. A call made while another call on the same object runs raises `RuntimeError`, and the running call is not affected | The state stays whole, and the mistake is seen at once |
| `getstate()` and `from_state()` save and restore the LZW, LZX, BCJ2, filter and ZipCrypto objects. Fed again from `total_in`, the new object gives the bytes that follow `total_out`. A state from another kernel or revision, or a damaged one, is refused, and an LZW, LZX or BCJ2 decoder that holds a decode error has none to give (`ValueError`). BCJ2 has no `copy()`, and takes its four streams again | It is what a seek point inside a compressed stream needs. Two copies of a BCJ2 decoder would share their input streams |
| `KERNELS` gives each kernel a revision, raised by every change in its output, its errors or its saved state. Changed arguments or error classes get a new key, and before 1.0 no key is removed and no revision goes down | archivey and the package are upgraded apart, and each has to know what the other does (§2.5) |
| The version is in `Cargo.toml` alone, and a `speedups-vX.Y.Z` tag that does not match it stops the release. Every wheel passes the package's tests on its own platform before the upload | A wheel cannot be replaced once it is on PyPI |

## 1. Shape

- **The package is a speed-up, never a behaviour change.** This is DR-5
  ([`design-rules.md`](../design-rules.md#dr-5-same-input-same-outcome)) applied to a
  whole package: an accelerator changes speed, never the result or the error type. So
  every kernel is a line-by-line port of archivey's Python decoder, down to its error
  messages, and the Python decoder stays the reference. The consequences run through the
  rest of the page: the twins need the same API (§2.2), a kernel too old to match its
  twin is skipped (§2.5), and a fix is made on both sides at once (§3).
- **One API, so call sites have one code path.** Each twin has the package module's
  names, arguments and attributes, so a call site builds what the switch returns and
  uses it the same way whichever it is. The switch is the only code that knows the
  package exists. The parity tests and the kernel benchmark use the same property from
  the other side: one driver runs over a `PYTHON` namespace and the `RUST` module.
- **The decoders have the standard library's shapes.** A stream decoder is shaped like
  `lzma.LZMADecompressor` (`decompress(data, max_length)`, `eof`, `needs_input`, and
  `unused_data` in all but LZH), plus a call that says the input ended where the data
  does not: `flush()` (LZW, LZX, LZH) or `end_input()` (PPMd, the old ZIP methods).
  BCJ2 reads its four input streams itself, so it has `read(max_length)`. The
  CRC is shaped like a `hashlib`/`zlib.crc32` function. A call site that already drives
  a standard-library decoder drives these the same way, and the decoder child can carry
  them with the protocol it has.
- **archivey imports the package, never the reverse.** The package's tests import
  archivey (for the twins), but the package itself has no Python dependency. Its
  releases are separate (`speedups-vX.Y.Z` tags), so archivey has to cope with an older
  or newer package (§2.5).

## 2. The machinery

### 2.1 The switch (`kernels/__init__.py`)

One function per package module. Each asks `_select` whether the kernel may be used for
this call (§2.5). When it may, the function returns the package's classes and
functions wrapped by `kernels/rust.py` (§2.3); otherwise it returns the twin's from
`kernels/python/` (§2.2). The protocols at the top of the module (`LzxDecompressor`,
`BranchDecoder` and the rest) are the API both sides meet, for the type checker.

Each namespace also has `library`: `OptionalLibrary.ARCHIVEY_SPEEDUPS` when the package
decodes, else `None`. `filters` has `arm64_library` and `riscv_library` instead,
because the two filters are separate kernels with separate revisions. `crc16_arc`,
`crc32c` and `lzw` have no twin in core (§2.2): each returns the package's function or
class, or `None`.

A plugin's `speedup(name)` goes through `kernels.for_plugin`, which asks `_select`
directly and returns the wrapped kernel or `None`. It never loads a twin: a twin that
moves with its format would leave core with the plugin.

The call sites:

| Kernel | Call site |
| --- | --- |
| `crc16_arc` | `archivey_legacy_formats/lha.py`, through `ReaderContext.speedup` |
| `zipcrypto` | `backends/zip/zipcrypto.py` |
| `filters` | `streams/codecs/lzma_filter_decoder.py` (7z ARM64 and RISC-V) |
| `lzo1x` | `archivey_compressors/lzo_codec.py` (raw LZO1X, SquashFS) and `lzop_codec.py` (`.lzo` files), through `CodecCall.speedup` |
| `lzw` | `archivey_legacy_formats/unix_compress.py`, through `CodecCall.speedup` |
| `lzx` | `archivey_package_formats/cab.py` (its folder stream's frame loop), through `ReaderContext.speedup` |
| `lzh` | `archivey_legacy_formats/lha.py`, `arj.py` and `zoo.py` (LZH, and its LZW as `"zoo_lzw"`), through `ReaderContext.speedup` (driven by `lzh_decoder.LzhReads`) |
| `zip_legacy` | `archivey_legacy_formats/zip_methods.py` (Shrink, Reduce, Implode and DCL Implode members), through `CodecCall.speedup` |
| `ppmd` | `streams/codecs/ppmd_codec.py` (§2.6) |
| `brotli` | `archivey_compressors/brotli_codec.py`, through `CodecCall.speedup`, and `streams/codecs/codec_hints.py` for whether it can run (§2.7) |
| `snappy`, `crc32c` | `archivey_compressors/snappy_framed.py`, through `CodecCall.speedup` (§2.8) |
| `bcj2` | `streams/codecs/bcj2_filter.py` |
| `adc`, `lzfse`, `lzvn` | `archivey_dmg/udif.py` (DMG runs) and `archivey_dmg/hfsplus.py` (HFS+ compressed files), through `ReaderContext.speedup` (`udif.apple_decoder`), falling back to `adc_decoder` and `lzfse_decoder` |

LZO1X is the exception to "one code path": its order is archivey-speedups, then
compress-utils, then Python (design question 11). Both handlers go through public names:
`call.speedup("lzo1x")`, which records `archivey_speedups` itself, then
`call.native(optional=True)`, then the Python decoder.

### 2.2 The Python twins (`kernels/python/`)

One module per package module, except `adc`, `crc16_arc`, `crc32c`, `lzfse`, `lzh`,
`lzo1x`, `lzvn`, `lzw`, `lzx`, `snappy` and `zip_legacy`: their Python decoders live
with their formats (`lha.crc16_arc`, `lzh_decoder.py` with the modules its
`decompressor` imports, `unix_compress_decoder.py` and `zip_methods_decoder.py` in
`archivey_legacy_formats`; `lzx_decoder.py` in `archivey_package_formats`;
`adc_decoder.py` and `lzfse_decoder.py` in `archivey_dmg`; `lzo_decoder.py` and
`snappy_framed.py` in `archivey_compressors`). Core never loads those:
`kernels.crc16_arc`, `kernels.lzw`, `speedup("lzh")` and `speedup("zip_legacy")` give
`None` when the package cannot run, and the format calls its own. Most other twins are
thin adapters: the decoder itself stays where it was, and the twin gives it the
package's API.

| Twin | Wraps |
| --- | --- |
| `python.zipcrypto` | its own cipher (the key schedule) |
| `python.filters` | `streams/codecs/arm64_filter.py`, `riscv_filter.py` |
| `python.bcj2` | its own decoder (the core moved into the twin) |

A twin raises archivey's errors directly. It reads any buffer (`bytes`, `bytearray`,
`memoryview`) as its bytes, as the package does.

### 2.3 The Rust side (`kernels/rust.py`)

Each class wraps one package object and keeps its API. Every method goes through two
guards from `kernels/_select.py`:

- `codec_errors` turns the package's errors into archivey's with the same message.
- `panic_to_corruption` turns a Rust panic into `CorruptionError`, the panic its cause.
  PyO3 raises a panic as `pyo3_runtime.PanicException`, a `BaseException` that passes
  `except Exception`, so it has to be caught here. A panic is a missed check in the
  kernel, never something the data or a password causes; `caused_by_panic` tells the two
  apart for code that needs to.

A stateful object also holds a `Latch`. After a panic its state may be half updated, so
the latch makes every later method call raise the same error again. Its counters
(`total_in`, `eof` and the like) still read, so a caller can report where it stopped.

The package releases the GIL while it decodes `bytes` input (the CRC only above 64 KiB,
where the release pays off) and copies other buffers first. BCJ2 holds the GIL, because
it reads its four input streams by calling their `read()` methods. The module declares
`gil_used = false`, so it does not turn the GIL back on in a free-threaded build.

### 2.4 Under `NATIVE_DECODERS` (`kernels/child.py`)

`NATIVE_DECODERS` promises that no native decoder runs in the caller's process, and
the Rust kernels are native. So under it, a decoding kernel runs in archivey's generic
decoder child, as zlib and lzma do ([`process-isolation.md`](process-isolation.md)
§2.2). `child.open_kernels` returns a stand-in for the `archivey_speedups` module whose
objects each live in a child, and the wrappers in `rust.py` use it as they use the real
module. So the bytes, the errors and the panic handling are the same as in-process: a
panic in the child comes back as `ChildPanic`, which `is_panic` counts as a panic.

- **No child, no package.** When no child can start, or the child cannot import the
  package, the call site gets the Python twin in the caller's process. A Python decoder
  is not native, so the promise holds, and the read gives the same bytes as without the
  package. The failure is remembered for the rest of the process, so a CAB with many
  folders does not try a child per folder.
- **BCJ2 decodes as its twin.** The child protocol carries one input stream, and BCJ2
  reads four. Until the protocol carries four, the switch gives the twin under
  `isolated`.
- **CRC-16, CRC-32C and ZipCrypto stay in the caller's process** under every setting, as
  checksums and AES decryption do. They take no part in decoding a compressed stream.
- **LZO takes a child for each block.** LZO1X is a one-shot call, so each SquashFS or
  `.lzo` block takes a child from the pool, decodes, and gives it back.
- **LZO without a child** goes on down its own order: compress-utils (which raises
  `ResourceUnavailableError` when it cannot be isolated either), then Python (design
  D5).

### 2.5 Which kernels are used (`kernels/_select.py`)

A kernel is used when all of these hold:

- the call's `FormatPolicy` leaves `OptionalLibrary.ARCHIVEY_SPEEDUPS` on;
- the package is installed and imports (`streams/codecs/deps.py` loads it once);
- `archivey_speedups.KERNELS[name]` is at least `MIN_REVISIONS[name]`;
- under `NATIVE_DECODERS`, for a decoding kernel, a child can run it (§2.4).

`KERNELS` maps each kernel to a revision, raised whenever the kernel's observable
behaviour changes: its output, an error's kind or message, or where it raises. archivey
needs a revision at least as new as the one its twin matches. An older kernel may differ
from the twin, so it is skipped, and the skip is logged once per process at DEBUG. A
newer one is a fixed kernel: it gives what the next archivey's twin gives, which is the
point of "or newer" over an exact pin. A changed or removed signature, attribute name or
error class is not a new revision; it is a new `KERNELS` key (design D4), since a caller
of the old one would break.

An addition is different: a new method or attribute on a kernel that is there already
(`"zoo_lzw"` and `ends_clean` on `lzh`) raises its revision. So a caller that needs them
asks for the kernel by its one name, and gets either a kernel that has them or the twin.
The cost: an older archivey-speedups loses the whole kernel, formats that do not use the
addition included, until the user updates it. So archivey-speedups is released first, and
archivey's next release requires that version ([release
checklist](../release-checklist.md) §0).

### 2.6 PPMd: no twin, pyppmd instead (`streams/codecs/ppmd_codec.py`)

A PPMd decoder in Python would be slow and a second port to keep, and pyppmd is there
already. So `kernels.ppmd` returns the kernel or `None`, and `PpmdCodec.open` decodes
with pyppmd then, in its child process ([`process-isolation.md`](process-isolation.md)
§2.4). Either package is enough to read PPMd (`PpmdCodec.available`), and
`backends_used` names the one that decoded.

The kernel runs in the caller's process under `KNOWN_CRASHES`, where pyppmd does not. It
is `ppmd-rust`, a port of 7-Zip's decoder whose every model access is an indexed read or
write, so damaged data can at worst panic, which is `CorruptionError` (§2.3).

The two give the same bytes. On damaged data the kernel follows 7-Zip where pyppmd
cannot:

| Damage | pyppmd | The kernel, as 7-Zip |
| --- | --- | --- |
| A symbol the model has no room for | Stops: `TruncatedError` | `CorruptionError` |
| PPMd7 whose declared size cuts a few symbols | Reads clean when they need no more input | Input after the end, unless the range code is zero |
| Damage inside PPMd8's end mark | Reads clean | `CorruptionError`: no end mark |

A model the system refuses to allocate is `ResourceUnavailableError` with both. So is
every PPMd member under `NATIVE_DECODERS` when no child can start, pyppmd installed or
not: the error advises `KNOWN_CRASHES`, under which the kernel decodes in this process.

`packages/archivey-speedups/vendor/ppmd-rust` holds the crate with one patch, so that a
tiny member declaring a large model does not write all of it (`ARCHIVEY.md` there).
`tests/test_kernels.py` compares the kernel with pyppmd.

### 2.7 Brotli: no twin, the `brotli` package instead (`archivey_compressors/brotli_codec.py`)

Brotli's codec is a handler on the public interface, so it asks with
`call.speedup("brotli")` and decodes with the `brotli` package when the answer is
`None`. Core's hint for it (`codec_hints.py`, `speedup_runs`) asks `kernels.brotli` too:
either package is enough to read the format, and `backends_used` names the one that
decoded.

The kernel is `brotli-decompressor`, unpatched, from crates.io. It runs at about the
package's speed. It is here because it says where a stream ends, which the package
cannot. So this is the one kernel that changes a result: bytes after a Brotli stream on
a pipe are reported as trailing data, where the package's error cannot be told from
damage ([`../formats/brotli.md`](../formats/brotli.md) §2.3).
`tests/test_kernels.py` compares the two.

### 2.8 Snappy: after the native packages (`archivey_compressors/snappy_framed.py`)

A Snappy chunk has two jobs, its raw block and its CRC-32C, and each picks its own
backend: a native package (compress-utils; google-crc32c or crc32c), else the
kernel (`snappy`, `crc32c`), else Python. The kernels come second here, unlike LZO's,
because the packages are faster: on text, 544 MB/s for a whole read with the two
kernels against 691 MB/s with compress-utils and google-crc32c. The kernel's CRC uses
the processor's instruction where it has one, as google-crc32c does. That takes one
`unsafe` call for each of x86-64 and ARM64, in `src/crc32c_cpu.rs`, outside the kernel
modules, which forbid it.
What the kernels are for is an install that lacks a package, where the Python CRC runs
at 20 MB/s. Under `NATIVE_DECODERS` the kernels are faster, 288 against 185 MB/s; the
kernel's CRC stays in the caller's process, while google-crc32c runs in the decoder
child. The order is still the same under every isolation setting, so that one install
uses the same decoders in all of them.

The twins are `decode_raw_python` and `crc32c_python`, in `snappy_framed.py`. A block
the kernel refuses is decoded again in Python, which decides, as for a block a native
package refuses. That includes a block that makes the kernel panic: its state is one
call, so nothing is left half done. The parity tests in the package compare the kernel
with the twin directly, messages included.

## 3. Changing a kernel

- **Change it twice.** A fix to a twinned Python decoder is made in Rust in the same
  PR, and the reverse. The kernel's revision goes up, and so does archivey's
  `MIN_REVISIONS` entry. Until the next package release, users get the fixed Python
  decoder, because the installed kernel is too old.
- **Revisions count from the first release.** Until a version is on PyPI, no build has a
  revision to keep, so a change made before it stays at revision 1.
- **A new kernel** needs, in one PR: the Rust module under `src/kernels/` and its
  bindings in `src/lib.rs`, the stubs, a twin under `kernels/python/` with the call
  sites' subset of the API, a switch function and protocol in `kernels/__init__.py`, a
  wrapper in `kernels/rust.py`, its `KERNELS` and `MIN_REVISIONS` entries, parity tests,
  a benchmark row, and the twin's files in `speedups-publish.yml`'s path filter. If it
  decodes a compressed stream, it also needs the decoder child to carry it (§2.4).
- **The kernel modules forbid `unsafe` code** (`#![forbid(unsafe_code)]` in
  `src/kernels/mod.rs`). The PyO3 bindings are in `src/lib.rs`.

## 4. Sharp edges

| Symptom | Where it lives |
| --- | --- |
| `CorruptionError` whose cause is a `PanicException`. | **archivey.** A missed check in a kernel. The object refuses every later call. Fix it in Rust, and add the input to the parity tests. |
| Under `NATIVE_DECODERS`, a 7z with BCJ2 decodes no faster with the package. | **archivey.** BCJ2 decodes as its twin there (§2.4). |

## 5. Decisions

- **Rust, in a separate optional package, in this repository.** The package keeps
  archivey pure Python, and one repository lets one PR change both sides, with the
  parity tests running in its CI. A separate repository was rejected until there are
  outside contributors (design D6).
- **Python stays the reference.** Each kernel is a port of the Python decoder and
  matches it message for message: the Python is what users get without the package.
- **One API and one switch, rather than an `if native` at each call site.** The
  maintainer asked for it (2026-11-22). Before it, each call site had a path for the
  package and a path for Python, with different API shapes.
- **Per-kernel revisions, not one ABI number.** One number would turn every kernel off
  when any one changed (design D4).
- **The caller's switch is `OptionalLibrary.ARCHIVEY_SPEEDUPS`, and nothing else.** The
  prototype's environment variable is gone; tests that need the Python side exclude the
  library or patch the switch (design D5).
- **LZO tries compress-utils between the package and Python,** because ours is tested
  against the Python twin message for message (design question 11).
- **Under `NATIVE_DECODERS`, no child means the twin,** not `ResourceUnavailableError`:
  the twin keeps the promise and gives the same bytes (design D5).

## 6. Open questions

- **BCJ2 in the decoder child.** It needs the child protocol to carry four input
  streams. Until then, `NATIVE_DECODERS` gets the Python speed for BCJ2.

## 7. Verify

With the package built into the environment:

```sh
uv pip install ./packages/archivey-speedups
SPEEDUPS_PARITY_CASES=1000 uv run --no-sync pytest --no-cov packages/archivey-speedups/tests
uv run --no-sync pytest tests/test_kernels.py
uv run --no-sync python packages/archivey-speedups/bench/bench_kernels.py
cargo test --manifest-path packages/archivey-speedups/Cargo.toml
```

Without the package, archivey's tests run with the twins only; the package's tests
skip. `speedups-publish.yml` runs the package's tests on every wheel it builds: all
platforms for a pull request that touches the package, and Linux x86_64 only for one that
touches just a twin or a decoder a twin wraps.

## 8. References

- The archived openspec change `rust-codecs-package`: `design.md` (D1 to D8, the
  questions) and `tasks.md`.
- `packages/archivey-speedups/README.md` and `CHANGELOG.md`.
- [`process-isolation.md`](process-isolation.md) §2.2, the decoder child.
- [`design-rules.md`](../design-rules.md#dr-5-same-input-same-outcome), DR-5.
