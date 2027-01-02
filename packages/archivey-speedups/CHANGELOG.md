# Changelog

archivey-speedups has its own version and its own releases, tagged `speedups-vX.Y.Z`.

## 0.3.0 - 2027-01-02

- `lzh.Decompressor` decodes the LZW of Zoo archives, as the method `"zoo_lzw"`. Zoo's
  LZH is LHA's `-lh5-`.
- `lzh.Decompressor.ends_clean`: whether the data ended with the member, with nothing
  but zero bits after it. Kernel revision `lzh` 3; the other methods decode as before.
- `lzw.Decompressor.from_state` refuses, with a `CodecError`, three saved states that no
  decoder writes. Decoding from two of them panicked. Kernel revision `lzw` stays 1.

## 0.2.1 - 2026-12-25

- Wheels for free-threaded CPython 3.15, on the same platforms as the others.
- `crc32c` uses the processor's CRC-32C instruction on x86-64 and ARM64, about 10 times
  as fast as before, and `snappy.decompress` is about 30% faster on text. The results
  and the kernel revisions stay the same.

## 0.2.0 - 2026-12-25

- `adc.decompress`: Apple Data Compression (ADC) runs, as old DMG images store them,
  with an exact `out_size=` or a `max_size=` bound. Kernel revision `adc` 1.
- `lzh.Decompressor(method, size)`: LHA's methods (`-lh1-`, `-lh4-` to `-lh7-`,
  `-lhx-`, `-lk7-`, `-lzs-`, `-lz5-`) and ARJ's methods 1 to 3 (`"arj"`) and 4
  (`"arj4"`), with the `lzma.LZMADecompressor` interface plus `flush()`. Kernel
  revision `lzh` 2.
- `zip_legacy.Decompressor(method, size, flags=0)`: ZIP's legacy methods Shrink (1),
  Reduce (2 to 5), Implode (6) and PKWARE DCL Implode (10), with `decompress`,
  `end_input`, `eof`, `unused_data` and `needs_input`. Implode takes one more zero
  literal after the size as the end of the data. It has two flags of its own: 0x8000
  (the shortest match of PKZIP 1.01 and 1.02) and 0x4000 (refuse a last match past the
  size, and leave that zero literal in `unused_data`). Kernel revision `zip_legacy` 2.
- `ppmd.Decompressor(variant, order, mem_size, restore_method=0, size=None)`: 7z's PPMd7
  and ZIP's PPMd8, with the same interface as `zip_legacy.Decompressor`. It wraps
  `ppmd-rust`, a port of 7-Zip's decoder. Kernel revision `ppmd` 1.
- `brotli.Decompressor()`: Brotli streams, with the `lzma.LZMADecompressor` interface.
  `unused_data` is the input after the stream's end, which the `brotli` package cannot
  give. It wraps `brotli-decompressor`, a port of Google's decoder. Kernel revision
  `brotli` 1.
- `snappy.decompress`: raw Snappy blocks, with an exact `out_size=` or a `max_size=`
  bound, and `crc32c(data, value=0)`: the CRC-32C that Snappy's framing format checks
  each block with. Kernel revisions `snappy` 1 and `crc32c` 1.

## 0.1.0 - 2026-12-10

- First version: Rust ports of archivey's LZX, Unix `compress` (LZW), LZO1X,
  ZipCrypto, BCJ2, ARM64 and RISC-V decoders, from the 2026-11-09 prototype, brought up
  to date with archivey's Python decoders.
- Final API for CRC-16, LZO1X, LZW, ZipCrypto and the ARM64 and RISC-V filters:
  `CodecError` errors, the `KERNELS` revision table and `copy()`; `getstate()` and
  `from_state()` on the filters, ZipCrypto and LZW.
- `lzx.Decompressor`: LZX with the `lzma.LZMADecompressor` interface, the cabinet
  folder's output size (`output_size=`, `set_output_size()`), `flush()` for the end of
  the input, `copy()`, `getstate()` and `from_state()`. It decodes as far
  as the input given goes and keeps its place inside a frame, so it needs no input
  before the Python decoder would ask for it. After a decode error it raises the same
  error again, and `getstate()` is refused.
- `bcj2.Decompressor`: BCJ2 reading its four input streams, with `read(max_length)`,
  the output size (`out_size=`), `total_in` per stream, `decoded` (output decoded
  so far, ahead of `total_out`), `getstate()` and `from_state()` (restored onto four
  new streams placed at `total_in`).
- `lzo1x.decompress(block, max_size=n)`: a block whose decoded size is known only as
  an upper bound, as SquashFS stores it.
- `lzfse.decompress` and `lzvn.decompress`: Apple's LZFSE streams and raw LZVN, as DMG
  images and HFS+ compressed files store them, with an exact `out_size=` or a
  `max_size=` bound.
