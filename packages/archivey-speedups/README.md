# archivey-speedups

Rust decoders for [archivey](https://github.com/archivey-dev/archivey). When archivey
finds this package, some of its decoders get faster and safer, with the same results
either way. Most replace a Python decoder: the output bytes are the same, and a damaged
archive raises the same exception type with the same message (two caller-only exceptions
are listed below). Two replace a C library. PPMd replaces pyppmd, which archivey
otherwise runs in a child process: the bytes are the same, and a damaged stream may
raise a more exact error. Brotli replaces the `brotli` package: the bytes are the same,
and it also finds where a stream ends when the data comes from a pipe.

This is a pre-release. Every kernel has its final, standard-library-shaped API
(`zlib.crc32`-style checksums, `lzma.LZMADecompressor`-style decoders). The API holds
what archivey calls, plus the saved-state methods its seek points will use.

| Name | Used for | archivey's Python twin |
| --- | --- | --- |
| `crc16_arc` | LHA data and header checks | `archivey_legacy_formats.lha.crc16_arc` |
| `crc32c` | the checks in Snappy files (`.sz`) | `archivey_compressors.snappy_framed.crc32c_python` |
| `snappy.decompress` | Snappy files (`.sz`) | `archivey_compressors.snappy_framed.decode_raw_python` |
| `lzo1x.decompress` | `.lzo` files, LZO SquashFS images | `archivey_compressors.lzo_decoder` |
| `lzw.Decompressor` | Unix `compress` (`.Z`, `.tar.Z`) | `archivey_legacy_formats.unix_compress_decoder` |
| `zipcrypto.Decryptor` | ZIP members with traditional encryption | `kernels.python.zipcrypto` |
| `filters.Arm64Decoder`, `filters.RiscvDecoder` | 7z ARM64 and RISC-V branch filters | `kernels.python.filters` |
| `lzx.Decompressor` | LZX folders in Microsoft cabinets | `archivey_package_formats.lzx_decoder` |
| `bcj2.Decompressor` | 7z BCJ2 (four-stream x86 filter) | `kernels.python.bcj2` |
| `lzh.Decompressor` | LHA's `-lh1-`, `-lh4-` to `-lh7-`, `-lhx-`, `-lk7-`, `-lzs-` and `-lz5-` members, ARJ methods 1 to 4, Zoo's LZW and LZH | `archivey_legacy_formats.lzh_decoder` |
| `zip_legacy.Decompressor` | ZIP members stored with Shrink (1), Reduce (2 to 5), Implode (6) or PKWARE DCL Implode (10) | `archivey_legacy_formats.zip_methods_decoder` |
| `ppmd.Decompressor` | PPMd in 7z (PPMd7) and ZIP (PPMd8, method 98) | none: pyppmd decodes without the package |
| `brotli.Decompressor` | Brotli files and 7z members | none: `brotli` decodes without the package |
| `adc.decompress` | ADC runs in old DMG images | `archivey_dmg.adc_decoder` |
| `lzfse.decompress`, `lzvn.decompress` | LZFSE runs in DMG images, LZFSE and LZVN compressed files on HFS+ | `archivey_dmg.lzfse_decoder` |

Each twin (in `archivey.internal.kernels.python`) has the subset of the package's API
that archivey's call sites use, with the same names, arguments and behaviour. It
leaves out the state methods (`getstate`, `from_state`, `copy` other than ZipCrypto's)
and LZX's `unused_data` and `total_in`. The stubs in `python/archivey_speedups/` give
the package's whole API. archivey's call sites cannot tell which one runs, except
LZO's, which tries compress-utils between the two, and Snappy's, which tries the native
Snappy and CRC-32C packages first.

```python
import archivey_speedups
from archivey_speedups import lzw

archivey_speedups.crc16_arc(b"123456789")  # 0xBB3D
d = lzw.Decompressor()
data = d.decompress(z_bytes)
# flush() returns the output before a bad code, and the next call raises it:
# call it until eof.
while not d.eof:
    data += d.flush()
# A .Z stream has no end marker, so a cut can pass unseen. Some cuts leave
# evidence, which flush() reports here instead of raising:
if d.truncation is not None:
    raise ValueError(f"the .Z stream was cut short: {d.truncation}")
```

Errors are `CorruptDataError`, `TruncatedDataError` and `UnsupportedDataError`, all
subclasses of `CodecError`, which is a `ValueError`. `KERNELS` maps each kernel name to
its revision; a decoder's `getstate()` names that revision, and `from_state()` refuses
a state from another one. Decoders release the GIL while they read `bytes` input (the
CRC only above 64 KiB, where the release pays off); other buffers are copied first.
The BCJ2 decoder holds the GIL, because it reads its four input streams by calling
their `read()` methods. Use each decoder or decryptor object from one thread at a time,
or give each thread its own `copy()` (the BCJ2 decoder has none, as its input streams
are shared). Unlike `zlib` and `lzma` objects, which make a second thread wait, these
raise `RuntimeError` on a call made while another thread's call on the same object runs;
the running call is not affected. Two LZX refusals that only a caller can reach (a frame
size off the 32 KiB grid) raise `CorruptDataError` where Python raises `IndexError` or
grows its window; see `src/kernels/lzx.rs`. The kernel modules (`src/kernels/`) forbid
`unsafe` code. Outside them, `src/crc32c_cpu.rs` has one `unsafe` call for x86-64 and
one for ARM64. It starts the CRC-32C that uses the processor's own instruction, after a
check that the processor has it; elsewhere the table kernel runs. The Brotli decoder is
the crate
`brotli-decompressor`, built without its `unsafe` feature, so it has no `unsafe` code
either. The PPMd decoder is the crate `ppmd-rust` with one small patch, in
`vendor/ppmd-rust` (see `ARCHIVEY.md` there); its one `unsafe` block allocates the
model.

## Develop

From the archivey checkout:

```sh
uv pip install ./packages/archivey-speedups   # then use `uv run --no-sync`
SPEEDUPS_PARITY_CASES=1000 uv run --no-sync pytest --no-cov packages/archivey-speedups/tests
uv run --no-sync python packages/archivey-speedups/bench/bench_kernels.py
```

A change to a Python decoder in the table needs the same change here, in the same pull
request. The differential tests in `tests/test_parity.py` compare the two on clean,
damaged and random input.

The version lives in `Cargo.toml` only. Releases are tagged `speedups-vX.Y.Z`.
