## 1. Package (from #1416's branch)

- [x] 1.1 Rebase the prototype on main; port the twinned-decoder changes made since
  (LZO after PR 1612 first); drop `system-python.yml`
- [x] 1.2 Rename to `packages/archivey-speedups`, import `archivey_speedups`; version in
  `Cargo.toml`; README and CHANGELOG
- [x] 1.3 Decoders to the `LZMADecompressor` shape (D3); one-shot block form; the
  `CodecError` family; `#![forbid(unsafe_code)]` in kernel modules
- [x] 1.4 `KERNELS` table replacing `ABI_VERSION` (D4); stubs and `py.typed`
- [x] 1.5 `tests/test_api.py` (no archivey import); parity tests updated
- [x] 1.6 CRC-16/ARC (D2) with parity tests against `lha_reader.crc16`
- [x] 1.7 `copy()`, `getstate()` / `from_state()`, `total_in` / `total_out` on every
  streaming decoder (D3; BCJ2 without `copy()`, restored with four new streams); LZX
  `output_size` and `flush()`, LZW `flush()` / `truncation`, BCJ2 `out_size`, with
  parity tests for a short E8 last frame read in 1-byte slices, LZW truncation, and BCJ2
  early end and leftover bytes; with resume-equals-straight-decode tests at random
  points

## 2. archivey hook (maintainer merges: public names)

- [x] 2.1 `internal/kernels/_select.py` (was `internal/native.py`) with per-kernel
  minimum revisions and DEBUG fallback log
- [x] 2.2 `OptionalLibrary.ARCHIVEY_SPEEDUPS` passed through the CAB, ZipCrypto, filter,
  LZW and LZO sites (no environment switch)
- [ ] 2.3 `[speedups]` extra with platform markers, checked with pip and uv on PyPy and
  armv7l, i686, ppc64le, s390x and 32-bit Windows; `archivey-cli` depends on
  `archivey[speedups]`; `[free-threaded]` includes the package
  **Left: all of it.** 0.6.0 to 0.6.2 shipped without the extra; `docs/install.md` tells
  users to install the package by name
- [x] 2.4 Tests for every row of the accelerator-selection table, including a forced
  kernel panic (a mocked kernel) that reaches the caller as `CorruptionError`
- [ ] 2.5 `ProcessIsolation` docstrings in `src/archivey/config.py` and
  `dev-docs/threat-model.md` §2 "Parsers to decoders": name archivey-speedups and where
  it runs (in-process under `KNOWN_CRASHES` and `NONE`; the decoding kernels in the
  decoder child under `NATIVE_DECODERS`, question 13; CRC-16/ARC and ZipCrypto
  in-process under every setting, next to checksums and AES)
  **Left: all of it.** Neither names the package yet
- [ ] 2.6 `dev-docs/library-analysis.md`: the per-codec choice and the new LZO order;
  the dependency-audit guard that checks extras against `src/` imports
  **Done:** the guard (`tests/test_extras_imported.py`). **Left:** the page, which names
  the package only for BCJ2
- [ ] 2.7 Kernels in the decoder child under `NATIVE_DECODERS`: one-input kernels
  through the existing protocol, BCJ2 with four inputs; panic in the child -> caller's
  `CorruptionError`; no child can start -> the Python twin in-process; tests for each
  scenario row
  **Done** for every kernel but BCJ2, which still decodes with its Python twin there
  (`internal/kernels/child.py`). **Left:** the four-input protocol
- [x] 2.8 One kernel API (D4a): a Python twin per kernel with the package's API, one
  switch per kernel in `internal/kernels`, call sites that never name the package, and
  parity tests that drive both sides with the same code

## 3. CI and release

- [x] 3.1 Wheel matrix on `PyO3/maturin-action` (D7), per-wheel test job
- [ ] 3.2 Parity job on PRs touching a kernel or a twin; full suite with kernels on,
  post-merge and nightly
  **Done:** the parity job, and on the same pull requests archivey's tests of the code
  that uses the kernels. **Left:** the full suite with kernels on
- [ ] 3.3 clippy, fmt, cargo-deny; atheris targets on the kernels in the nightly fuzz
  job
  **Done:** clippy, fmt and `cargo test`. **Left:** cargo-deny and the atheris targets
- [x] 3.4 `speedups-publish.yml` on `speedups-v*`; TestPyPI dry run; `RELEASING.md`
  section
- [x] 3.5 One-time (davi): PyPI and TestPyPI pending publishers for `archivey-speedups`

## 4. Docs and follow-ups

- [x] 4.1 Install page section and package README (written by Opus)
- [ ] 4.2 First release `speedups-v0.1.0`; then `[recommended]` one archivey release
  later
  **Done:** 0.1.0, released 2026-12-11 with archivey 0.6.0. **Left:** `[recommended]`,
  after the extra (2.3)
- [x] 4.3 LZFSE/LZVN one-shot kernel (D1) once the DMG reader's Python decoder has
  merged, with parity on every DMG fixture and the DMG fuzz corpus; then a codecs
  release (`tests/test_parity.py`; archivey's hook is DMG task H.1)
- [ ] 4.4 Archive this change
