# Archivey — Project Context

> Cross-cutting context shared by all capability specs in `openspec/specs/`.
> Authoritative contracts are the capability specs in this tree. Historical prose
> (`SPEC` / `ARCHITECTURE` / `COMPARISON`) lives under `dev-docs/history/` and may
> drift; end-user docs are under `docs/`, decision rationales under
> `dev-docs/decisions/`.

## What this is

Archivey is a Python library for reading, streaming, and safely extracting
archives through a single, uniformly-typed interface. Archives (ZIP, TAR, 7z, RAR),
disk images (ISO, DMG, SquashFS), packages (deb, RPM, macOS `.pkg`), single compressed
files and plain directories all open as the same reader. `docs/formats.md` has the full
list, with what each format needs installed.

## Design authority

When a format quirk cannot be cleanly mapped to the unified model, the library
surfaces the inconsistency as an explicit, documented field value (`None` or an
`Unknown` sentinel) — never as a silent guess, default, or exception.

## OpenSpec authoring

Default change schema is **`library`** (`openspec/config.yaml`): proposal →
compact specs + design → tasks. Use `--schema minimalist` for tiny deltas that
skip proposal/design.

- **Specs** keep OpenSpec’s structural headers (`### Requirement:` /
  `#### Scenario:`) so `openspec validate` works, but bodies stay dense:
  signatures + matrices, no user stories, one scenario per behavioral axis.
  Prefer pinning edge cases in **tests** and principles in the **handbook** over
  growing scenario farms — see
  `dev-docs/discussions/2026-09-specs-to-handbook-and-tests.md` (thin as you go).
- **design.md** is where hard technical work lives (investigations, rejected
  alternatives, module layout). Full design for parsers/codecs/concurrency/
  safety; a short stub is enough for trivial deltas.

See `openspec/schemas/library/README.md` and the `rules:` / `context:` blocks in
`openspec/config.yaml`.

## Target environment

| Item | Constraint |
|------|------------|
| Python version | 3.11+ |
| Core dependencies | None (stdlib only) |
| Optional extras | `[recommended]`, `[seekable]`, `[free-threaded]` and `[all]`, named for what they add, not for a format (member codecs are shared across containers), plus `[bzip3]`, whose library is in none of them. Compressed RAR data needs an outside program, `unrar` or `unar`, which no extra can supply (see `packaging-and-extras`) |
| OS support | Linux, macOS, Windows |
| Thread safety | One thread at a time by default. A reader opened with `concurrent_operations=True` takes member opens and reads from many threads; a pass over the archive still has the reader to itself, and `close()` never waits for another thread (see `reader-concurrency`). CI runs the concurrency tests on free-threaded CPython |
| Concurrency model | Synchronous API only (async is deferred, ADR 0005) |

## Capability map

| Capability | Concern |
|------------|---------|
| `archive-reading` | `open_archive()`, the caller-facing `ArchiveReader` surface, iteration, random/sequential access, link following, passwords |
| `reader-concurrency` | `concurrent_operations=True`: many open members at once, one pass at a time, the shared member list, `close()` while other threads read, password providers, free-threaded builds |
| `archive-data-model` | `ArchiveMember`, `ArchiveInfo`, `ArchiveFormat`, `MemberType`, compression methods |
| `access-mode-and-cost` | the `streaming: bool` access mode and the `CostReceipt` cost surface |
| `safe-extraction` | `extract_all()`, extraction policies, the path-safety checks no option turns off, decompression-bomb limits, and the extraction report |
| `format-detection` | `detect_format()`, magic table, non-seekable peek/replay |
| `detection-cost` | What detection may spend (`DetectionBudget`) and what it reports having spent |
| `backend-registry` | How a format finds its reader, what each format can do in this install, and optional dependencies |
| `format-manifest` | Core's formats described as data, so `import archivey` loads no reader |
| `format-plugins` | `archivey.formats`: what a format or stream plugin declares and which services it gets |
| `error-handling` | The `ArchiveyError` hierarchy and error-translation contract |
| `diagnostics` | Lifecycle-aware advisory data: stable codes, exact bounded summaries, reader/stream/format/member/extraction aggregates, policy/callback delivery, and typed escalation |
| `logging` | The `archivey` logger hierarchy (cross-cutting; library never configures handlers) |
| (makeself) | No spec: the Guarantees section of its handbook page (`dev-docs/formats/makeself.md`) is the contract, and the format's tests check it |
| `format-zip` / `format-tar` / `format-single-file-compressors` / `format-7z` / `format-rar` / `format-iso` / `format-directory` | Per-format behavioral contracts |
| (ar, deb, lha, rpm, cab, xar, cpio, squashfs, arj) | No spec: the Guarantees section of the handbook page (`dev-docs/formats/ar.md`, `dev-docs/formats/deb.md`, `dev-docs/formats/lha.md`, `dev-docs/formats/rpm.md`, `dev-docs/formats/cab.md`, `dev-docs/formats/xar.md`, `dev-docs/formats/cpio.md`, `dev-docs/formats/squashfs.md`, `dev-docs/formats/arj.md`) is the contract, and the format's tests check it |
| `compressed-streams` | Uniform pull-based codec decompressor layer (single-file + 7z/ZIP container codecs + AES stage); format parsers compose it instead of calling codec libs |
| `seekable-decompressor-streams` | Random access inside single compressed streams (builds on `compressed-streams`) |
| `format-dmg` | macOS disk images: UDIF, partitions, HFS+ and APFS |
| `testing-contract` | Equivalence matrix, adversarial corpus, round-trip and non-seekable coverage |
| `fsspec-integration` | Remote archives through fsspec, and an archive as an fsspec file system |
| `cli` | The `archivey` command-line interface |
| `packaging-and-extras` | Install-time contract: zero-dep core (incl. native 7z read + RAR metadata), extras→capability mapping, Python/OS matrix, `__version__` |
| `documentation` | Source-derived API reference (MkDocs + mkdocstrings/Griffe extensions); strict docs build in CI |

**7z and RAR are read by archivey's own parsers**, not by `py7zr` or `rarfile`, which
serve only as test oracles (`testing-contract`). 7z reading needs nothing beyond the
standard library for the common codecs; PPMd, Deflate64 and AES come from the
`[recommended]` extra. RAR headers are parsed natively and the outside program decodes
only the compressed data. ADRs 0001 and 0002 have the reasons.

## Deferred / out of scope (v1)

These are **decided** deferrals (a conscious "not for v1"):

- In-place archive modification (append/update).
- Encryption write for 7z/RAR.
- Native sparse-file extraction (detected and flagged, extracted dense).
- NTFS junction recreation on non-Windows.
- Async API.

Multi-volume **joining** is **no longer deferred**: a split set reads as one logical
archive (RAR volume stitching; 7z volume concatenation). See `archive-reading`,
"Multi-volume and multi-source input", and the RAR and 7z handbook pages.

For looser, speculative "might do later" ideas see `dev-docs/IDEAS.md`.
