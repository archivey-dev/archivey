# bzip3

Current maintainer truth for bzip3 (`.bz3`) as a single-file format and inside `.tar.bz3`.
bzip3 is a young format (2022) with one implementation, libbzip3, so most of this page is
about what archivey checks before that library sees a byte. What bzip3 shares with the other
codecs, the one-member reader, the seek table and the truncation contract, is on
[`single-file.md`](single-file.md).

## At a glance

| | |
| --- | --- |
| Read | `.bz3` as a one-member archive and inside `.tar.bz3` |
| Write | **Not shipped** |
| Backends | The `bzip3` package (imported as `bz3`, libbzip3 bundled), from `[bzip3]` only: not in `[recommended]` or `[all]` |
| Process | libbzip3 runs in the caller's process (§4) |
| Seeking | With seek demand or restart points, a seek resumes at its block's start and decodes one block (§2.1) |
| Size | With seek demand on a source that can seek, from a walk of the block headers (§2.1); else `None` until a full read |
| Digests | None listed. Each block's CRC-32 is checked as it decodes |
| Metadata | None beyond the shared fields |
| Truncation | `TruncatedError` for a cut inside the header or a block; a cut between blocks reads short with no error |
| Contract | [Guarantees](#guarantees) below |
| Refuses | A block size outside 65 KiB to 511 MiB, block sizes out of range, a forged literal block, a block shorter than its own header (§2), as `CorruptionError`; a block size whose decoder is over `DecoderLimits.max_decoder_memory`, as `ResourceLimitError` |

**Three things a reader might expect and will not find.** The extra does not install on
PyPy or free-threaded Python 3.13 (§3). A `.bz3` cut exactly between two blocks is a
valid shorter file: the format has no end mark and no whole-file checksum. And bytes
appended after the last block are not reported as trailing data: they are read as one
more block and fail.

## Guarantees

What callers may rely on for bzip3, as the smallest statement of each rule, with why it
is worth keeping. The contract is these rows, and those for every single file on
[`single-file.md`](single-file.md#guarantees). The rest of this page describes how
archivey behaves today and may change. The tests in §6 explore each row's cases.

| Guarantee | Why |
| --- | --- |
| No size the file declares reaches libbzip3 unchecked. A block size outside 65 KiB to 511 MiB, a block's compressed or decoded size outside what that block size allows, a literal block over 64 bytes or that declares another size than its own, and a block shorter than its own header raise `CorruptionError` before the library sees the block. A block that decodes to another size than it declares raises `CorruptionError` too | libbzip3 and its Python binding trust these sizes, and a wrong one can read or write outside their buffers (§4) |
| The memory libbzip3 needs for the file's block size is checked against `DecoderLimits.max_decoder_memory` before the decoder is built, and `ResourceLimitError` is raised over it | A block size of 511 MiB in a tiny file must not decide how much memory is taken (DR-9) |
| An installed `bzip3` older than 0.1.11 is not used: a `.bz3` file then raises `PackageNotInstalledError`, which names the upgrade | The older one can return uninitialized memory as file data (§4) |
| A file cut inside its header or a block raises `TruncatedError`. A file cut between two blocks reads short with no error | The first is certain damage. The format has no end mark, so nothing can show the second, and callers should know it |
| Bytes after the last block, another `.bz3` file included, are read as one more block and raise `CorruptionError`; they are not reported as trailing data | With no end mark they cannot be told from a damaged block. `bzip3 -d` refuses them too |
| Detection reads no more than 1 MiB of a first block and builds no decoder for blocks over 16 MiB. A `.tar.bz3` past either opens as a bare `.bz3`, and `format=ArchiveFormat(TAR, BZIP3)` lists its TAR | Finding out what a file is must stay cheap, and the caller who knows can say so |

## 1. Shape

```
file:     "BZ3v1"  block_size (s32 LE, 65 KiB to 511 MiB)
          block:   compressed (s32 LE)  decoded (s32 LE)  data[compressed]
          block:   …                                              ← to the end of the file
data:     CRC-32 (u32)  BWT index (s32; -1 = literal)  model byte  [LZP size] [RLE size]  …
literal:  CRC-32  -1  up to 64 raw bytes
```

- No end mark, no stream count, no whole-file checksum. The tool writes blocks until its input
  ends.
- The model byte's flag `0x02` adds a 4-byte LZP size and flag `0x04` a 4-byte RLE size to
  the block header.
- `bzip3 -d` (1.4.0) refuses a second file appended to the first ("Inconsistent headers")
  and bytes appended after the last block ("Corrupt file"); so does archivey.
- A block compresses to at most `n + n/50 + 32` bytes (`bz3_bound`).

## 2. The pipeline here

`bzip3_codec.py` in `packages/archivey-compressors` frames the file itself and hands
libbzip3 one whole block at a time; the binding's own framing
(`bz3.backends.BZ3Decompressor`) is fed the header once and then blocks it has already
been checked against.

1. **Header.** Magic, then the block size range, then `_block_size_check`: the decoder memory
   for that block size (`decoder_memory`, about 10 times the block size, from libbzip3's
   allocations) against `max_decoder_memory`. Only then is the decoder built, lazily.
2. **Each block, before decoding.** The compressed size is in `0..bz3_bound(block_size)`, the
   decoded size in `0..block_size`. A literal block holds at most 64 bytes and decodes to its
   own length. Any other block is at least 9 bytes plus 4 for each size its model byte names.
3. **After decoding.** The output length must match the block header's decoded size.
   0.1.10's binding returned exactly that size whatever the block held (§4); from 0.1.11
   libbzip3 refuses a block that holds another size. The length check does not depend on
   either.
4. **End of input.** Inside the header or a block is `TruncatedError` (the decompressor's
   `end_input` raises `EOFError`, which the stream layer turns into it).

Why archivey frames it rather than the binding: `bzip3` 0.1.10's `BZ3Decompressor`
copied a negative compressed size to `memcpy` as a huge length, and for a literal block
returned as many bytes of its buffer as the header declared, whatever the block held
(stale data from the previous block). 0.1.11 refuses both itself. Step 2 refuses them
before the binding sees them, so archivey does not depend on the binding for it.

`ValueError` from libbzip3 (a CRC mismatch, a damaged block) becomes `CorruptionError`.
`MemoryError` propagates unchanged, as everywhere in archivey: running out of memory is
never a damaged archive.

### 2.1 Seeking

Every block decodes on its own: libbzip3 keeps nothing from one block to the next but the
block size. So under declared seek demand (`seekable_members=True`) or restart points
(the codec stream of a random-access compressed TAR), each block with output is a seek
point, resumed by a new decoder built at the block with the block size as its state
(`Bzip3Decompressor(restart=...)`, the codec's `restart_points`). A forward read records
each block it reaches. With declared seek demand on a source that can seek, a
`SEEK_END`, a size query or a seek past the known points walks the block headers from
the start (`bzip3_index`, the handler's `seek_index`): one 8-byte read per block,
nothing decoded. The walk stops quietly at a header the decoder would refuse or at a
block that runs past the end of the file, keeping the points before it, and gives the
size only when the last block ends at the end of the file.

A seek then decodes at most one block: up to the block size, 16 MiB with the tool's
default. The walk trusts the block sizes, as the xz and lzip indexes are trusted
(threat-model O17): a lying decoded size in a block the seek skips moves the offsets after
it, with no error. A block that is decoded is still checked against its header and its
CRC-32. Each resume builds a new native decoder about ten
times the block size, as the first one did.

**Detection.** `BZ3v1` is an exact magic, so a `.bz3` is found by content, whatever its name.
The inner-TAR probe does not build a decoder for blocks over 16 MiB (the tool's default) and
does not wait for a first block over 1 MiB compressed: past either it records
`CAPABILITY_UNAVAILABLE` for the inner TAR test, and the file opens as a bare `.bz3`, as an
xz with an ARM64 filter does. `format=ArchiveFormat(TAR, BZIP3)` reads such a file as a TAR.
Under that ceiling the probe is held to `DecoderLimits.max_decoder_memory`, as a read
is: a block size whose decoder is over the cap is "can't tell" too, reported as
`DETECTION_DECODER_LIMITED`.

## 3. Packaging

`[bzip3]` installs `bzip3>=0.1.11` (the floor is a security one, §4). That release
publishes wheels for CPython 3.11 to 3.15 on Linux, macOS and Windows, with no source
distribution, so the extra cannot install on PyPy or free-threaded 3.13. That is why it
is not in `[recommended]` (which must install everywhere) or `[all]`. The dev group pins
it with the same markers, so the PyPy jobs run the suite without it and the tests that
need it skip.

## 4. Threat surface

libbzip3 had several memory-safety fixes in its 2023 releases (out-of-bounds reads and writes
on crafted blocks). archivey's answer, ruled by davi when the format was added:

- Every size libbzip3 would trust is range-checked first (§2).
- The block size is checked against the decoder memory cap before allocation.
- `bzip3` 0.1.11 or later is required, by the `[bzip3]` extra and again at run time
  (`deps.bzip3`): an older one counts as not installed. In
  0.1.10 (libbzip3 1.5.3), a block that goes through LZP and not RLE could hold less
  than its header declares: libbzip3 checked the CRC over what the block held and
  returned that size, and the binding ignored it and returned the declared size, so the
  rest was uninitialized memory. archivey cannot
  see it from outside, as the LZP output size is known only after decoding. 0.1.11
  bundles a libbzip3 that refuses such a block.

**In the caller's process since 0.9.0** (maintainer, 2027-01-01; [ADR
0024](../decisions/0024-bzip3-in-process-no-decoder-child.md)). Until 0.8 libbzip3 ran
in a child process, as a precaution and not for a known crash. 0.1.11 was fuzzed first,
on 2027-01-01: about 2.7 million inputs over 3.5 CPU hours, whole `.bz3` files and
single blocks past archivey's checks, mutated and built from valid ones, against the
published wheel and against a build of the same source with AddressSanitizer,
UndefinedBehaviorSanitizer and MemorySanitizer. It found no crash, no memory error, no
hang and no wrong bytes in 0.1.11, and it found the 0.1.10 bug above. It ran on Linux
x86-64 only.

## 5. Sharp edges

- A cut at a block boundary is undetectable; nothing in the format distinguishes it.
- The first byte of a `.tar.bz3` from a pipe waits for the first whole block (16 MiB of
  output by default).

## 6. Verify

- `packages/archivey-compressors/tests/test_bzip3.py`: tool-written fixtures, forged
  block headers, truncation, memory cap, detection limits, the package missing or
  excluded.
- `packages/archivey-compressors/tests/test_bzip3_seek.py`: block seek points, the
  header walk and where it stops, one block decoded per seek.
- Fixtures: `tests/fixtures/external/bzip3/`, written by the `bzip3` 1.4.0 tool.

## 7. References

- bzip3: <https://github.com/kspalaiologos/bzip3> (format in `src/libbz3.c`, the CLI framing
  in `src/main.c`).
- Python binding: <https://pypi.org/project/bzip3/>.
