# Code map

A **signpost, not an inventory.** Every module in `src/archivey/` already carries a
docstring that says what it is; this file answers the question those docstrings cannot —
*where do I start for the change I have been asked to make?*

Deliberately coarse, so it does not rot: directory shape, the call path through a read,
and a task→files index. If you find yourself wanting to add a per-file row here, add the
detail to that file's docstring instead.

The contract is the handbook pages and the tests; this describes the tree, not the
contract.

---

## The shape

```
src/archivey/
├── __init__.py          the export surface — the frozen public API
├── core.py              open_archive(), open_stream()
├── reader.py            ArchiveReader — the caller-facing read interface
├── types.py             Member, ArchiveInfo, ArchiveFormat, extraction policies/results, …
├── detection.py         FormatInfo, DetectionConfidence
├── config.py cost.py diagnostics.py exceptions.py
│                       public value types: config, CostReceipt,
│                       Diagnostic, the error hierarchy
├── terminal.py          public, not re-exported: terminal-safe display of hostile text
├── cli/                 the CLI — a *consumer* of the public API, not a peer of it
└── internal/            everything else; not importable contract
    ├── base_reader.py   BaseArchiveReader ABC + the ReadBackend ABC
    ├── member_reports.py  the findings a reader reports about one member while it
    │                    types it (timestamps, names, stored data), worded once
    ├── link_target_data.py  a link target stored as member data: the size cap, and
    │                    what a Windows reparse buffer says about a member
    ├── solid_opens.py   what open() has decoded of each solid run, for the report of
    │                    a second decode (SOLID_OPEN_REDECOMPRESSES)
    ├── unreached_streams.py  the compressed streams a damaged listing did not read to
    │                    their end, and which of them a lookup by name reads through
    ├── backend_contract.py  the part of BaseArchiveReader a format reader may use:
    │                    its hooks, helpers, flags and state, checked by a test
    ├── extraction.py    extraction coordinator
    ├── placements.py    which result owns each file a run wrote, by key and by file
    │                    identity (the coordinator's collision claims)
    ├── hardlink_sources.py  which paths on disk hold each hardlink source's content
    ├── run_paths.py     where each path of a run physically is, and which paths go
    │                    through a symlink the run made
    ├── run_directories.py  the directories a run made, and the directory metadata that
    │                    waits for the end of the run
    ├── run_results.py   a run's results in order, with the counts progress reports
    ├── spellings.py     which names the disk makes one entry, and the one spelling a run
    │                    uses for each
    ├── bomb_tracker.py  decompression-bomb tracker: byte, ratio and entry-count limits
    ├── dry_run.py       the dry run's scratch tree, what it copies in from dest, and
    │                    its path translation
    ├── filters.py       path-safety checks and policy permission transforms
    ├── detection.py     detect_format() and FormatInfo
    ├── registry.py      ArchiveFormat → backend; format_availability()
    ├── manifest.py      a plugin package's archivey-manifest.toml, as format and codec
    │                    entries
    ├── discovery.py     finds plugin packages without running them; loads their code
    │                    only from their own files
    ├── autoload.py      puts the installed packages' formats in the registry
    ├── reader_state.py  operation ownership, live-stream gate, lifecycle leases
    ├── backends/        one reader module per format (core's table: format_table.py)
    ├── external/        format-agnostic external decompressor programs (unar)
    └── streams/         the codec and stream-plumbing layer
        ├── codecs/      one module per codec, its decoder, and the shared codec base
        └── streamtools/ generic BinaryIO plumbing (slice, lock, share, count)
```

Two boundaries carry most of the design weight:

- **`archivey/` vs `archivey/internal/`.** The former is frozen surface; the latter is
  not. **The CLI importing from `internal/` is a smell** — it usually means the public API
  has a gap, and that is a finding, not a shortcut (`review/archive/2026-07-19-api-coherence/`).
- **`backends/` vs `streams/`.** A backend parses a *container* — headers, member
  metadata, layout. It does not call codec libraries; it composes the uniform pull-based
  decoder layer in `streams/`. A change that makes a backend import `lzma` directly is
  almost always in the wrong file.

---

## The path through a read

```
open_archive(path)                                   core.py
  └─ detect_format(source)                           internal/detection.py
       └─ magic table, non-seekable peek/replay
  └─ registry lookup: ArchiveFormat → backend        internal/registry.py
  └─ backend opens                                   internal/backends/<fmt>_reader.py
       └─ BaseArchiveReader machinery                internal/base_reader.py
            member registration, ids, listing cost, diagnostics emission

reader.members() / .open(m)                          reader.py → base_reader.py
  └─ backend yields member metadata
  └─ member stream: codec pipeline                   internal/streams/codecs/
       ├─ decoder strategies                         internal/streams/codecs/<name>_decoder.py
       ├─ seekable decode engine                     internal/streams/decompressor_stream.py
       ├─ AES stage ([recommended])                  internal/streams/crypto.py
       └─ digest / length verification               internal/streams/verify.py
  └─ ArchiveStreamImpl wraps + translates exceptions internal/streams/archive_stream.py

reader.extract_all(dest)                             base_reader.py → internal/extraction.py
  └─ member selection                                internal/selection.py
  └─ path safety + policy                            internal/filters.py
  └─ bomb accounting                                 internal/bomb_tracker.py
```

Three things about this path are worth knowing before you debug it:

- **A reader lists its members once, and every method hands out the same objects.**
  `BaseArchiveReader` owns one member list (`_listed`) filled by one pull over the
  backend's `_iter_members()`. The peek, `members()`, `members_report()`, `get()`,
  `stream_members()` and `extract_all()` all read that list; `_pull_members_locked`
  stamps, checks and accounts each member exactly once (one at a time, or a listing's
  batches), so per-member work needs no dedupe. The walk runs once when it completes. A
  random-access walk that fails without terminal damage is discarded and may be retried,
  which is why `_iter_members()` must still yield in a stable order; a streaming one
  poisons the reader. Last-entry-wins `is_current` is stamped once, when the walk ends
  (`_end_walk`). A streaming pass keeps its own cursor into the list and finalizes links
  only when that cursor passes the end, so a peek that drains the walk does not finalize
  a pass the caller then abandons. `ArchiveMember` is mutable and filled in place (ADR
  0007), and there is now only one object per member to fill.
- **"Backend" means archivey's class, not the third-party code.** `ReadBackend` /
  `ZipReadBackend` are ours; the library a backend uses (`pyppmd`, stdlib `lzma`, the
  `unrar` binary) is **the library**. Handbook pages tag a limitation **format**
  (inherent), **library** (upstream's — fixable only there or by replacing it) or
  **archivey** (ours), and that middle word is why it is not "backend".
- **Exceptions are translated per backend**, through that backend's translator, into
  `ArchiveyError` subclasses. Unknown exceptions return `None` from the translator and
  propagate; there is no catch-all. The shapes a blind `except` may take, and why, are
  in handbook [`topics/exception-handlers.md`](topics/exception-handlers.md).
- **`ArchiveyUsageError` is deliberately outside the `ArchiveyError` tree** (ADR 0012), so
  a caller-misuse fault cannot be produced by a translator that can only return archive
  errors. A wrong argument raises one of its two private subclasses, `_UsageTypeError`
  or `_UsageValueError`, which are also `TypeError` / `ValueError` (DR-15); mode misuse
  and closed readers raise it plain. A plugin that breaks the plugin interface raises
  `PluginError`, outside both; the check raises it unnamed, and the first translator
  that knows the plugin names it (`internal/plugin_errors.py`).

---

## Task → files

| If you are changing… | Start here |
|---|---|
| A format's parsing or metadata | `internal/backends/<fmt>_{reader,parser}.py`; handbook `dev-docs/formats/<fmt>.md` |
| ZIP internals | `zip/parser.py` (native end record, central directory walk, local headers) · `zip/local_walk.py` (walk over the local headers, for an archive whose directory is missing or damaged) · `zip/pipe_reader.py` (`open_pipe()`: members in local-header order, completed from the directory at the end) · `zip/reader.py` (lists through `zip/parser.py`, finds and checks each member's stored bytes) · `zip/shared_reader.py` (what those two readers share: decoding a member's data, passwords included, and the end record's reports) · `zip/members.py` (a directory entry or a local header as a member, and the reports about it) · `zip/salvage.py` (salvage mode: the bytes no listed member takes, and the search of them) · `zip/detect.py` (scan-hit validator) · `zip/zipcrypto.py` · `zip/aes.py` · `zip/local_headers.py` (overlap guard bounds, local-header checks against the directory, members listed from their local headers) · `zip/extras.py` (extra-field walk, times, owner, Unicode fields; imports nothing else from `zip/` at run time) · `zip/methods.py` (method ids, codec tables, general-purpose flag bits) · `zip/passwords.py` (encryption predicates, password-confirm plans and verdicts); handbook [`formats/zip.md`](formats/zip.md) |
| 7z internals | `sevenzip/parser.py` (headers) · `sevenzip/pipeline.py` (coder graph) · `sevenzip/reader.py` · `sevenzip/methods.py` · `sevenzip/aes.py` (KDF, AES properties, key cache) · `sevenzip/detect.py` (scan-hit validator); handbook [`formats/7z.md`](formats/7z.md) |
| RAR internals | `rar/parser.py` (drives the RAR3/RAR5 header walks in `rar/rar3.py` and `rar/rar5.py`; the damage and salvage bookkeeping both walks share in `rar/walk_state.py`; shared records in `rar/headers.py`) · `rar/crypto.py` (key derivation, header decryption) · `rar/diagnostics.py` (the reader's diagnostic emitters) · `rar/reader.py` · `rar/passes.py` (the data passes: many members from one program's output) · `rar/dictionary_cost.py` (the memory a read needs, from the headers) · `rar/passwords.py` (the candidates and what trying them settled) · `rar/volume_set.py` (the volumes as the reader found them) · `rar/spool.py` (the files `unrar` and `unar` read, and the spool budget) · `rar/synthetic_files.py` (the synthetic archives a reader keeps for `unrar`) · `rar/unrar.py` (the external binary, data only; found by `internal/external/cli.py`, as `unar` is) · `rar/unar.py` + `internal/external/unar.py` (the opt-in `unar` data path) · `rar/copy_sources.py` (a solid pass keeps file-copy sources) · `rar/detect.py` (scan-hit validator); handbook [`formats/rar.md`](formats/rar.md) |
| TAR internals | `tar/parser.py` (header parser and `TarWalker`, over the source or archivey's own decompressor; sparse maps and their checks) · `tar/fields.py` (a header's numbers and checksum) · `tar/walk_stream.py` (`WalkStream`, the stream a walk reads and where it stands) · `tar/window.py` (the window it looks ahead and goes back in) · `tar/search.py` (salvage's search for the next header) · `tar/salvage.py` (salvage's walk past damage) · `tar/plain.py` (a plain header to its member in one step) · `tar/reader.py` (members, member streams, the end-of-archive checks) · `streams/streamtools/sparse.py` (`SparseStream`, a sparse member's logical bytes) · `detection.py` `_probe_inner_container` (a tar inside a compressor); handbook [`formats/tar.md`](formats/tar.md) |
| ISO internals | in `packages/archivey-disk-images/src/archivey_disk_images/`: `iso.py` (namespace, record walk, raw-sector refusal); `iso9660.py` (ISO 9660, Joliet and Rock Ridge parser); `udf.py` (UDF parser); `cd_sectors.py` (raw `.bin` sectors stripped to user data), `cue_sheet.py` (`.cue` discs: tracks, sessions, absolute addresses); handbook [`formats/iso.md`](formats/iso.md) |
| Directory pseudo-archive | `directory_reader.py` (the `scandir` walk, scan-race diagnostics, hardlink grouping, open-by-path); handbook [`formats/directory.md`](formats/directory.md) |
| A format in a package of its own (RPM, Debian packages, ar, CPIO, XAR and macOS packages, CAB, makeself; ISO and SquashFS; DMG; LHA, ARJ and Zoo) | `packages/archivey-package-formats/`, `packages/archivey-disk-images/`, `packages/archivey-dmg/`, `packages/archivey-legacy-formats/` (the reader, `archivey-manifest.toml`, its tests) · `internal/format_table.py` `HINTED_FORMATS` (what core keeps of it) · `internal/hint_checks.py` (a check of the bytes core keeps too, and the checks behind a self-extracting stub) · `tests/test_format_packages.py` (versions, metadata, the hint) · `scripts/ci/check_format_packages.py` (installed from wheels) |
| A codec in a package of its own (LZ4, mozlz4, Brotli, lzop, raw LZO1X, bzip3, Snappy; `.Z`, and ZIP's Shrink, Reduce, Implode and DCL Implode) | `packages/archivey-compressors/`, `packages/archivey-legacy-formats/` (the handlers and decoders, `archivey-manifest.toml`, its tests) · `internal/format_table.py` `CORE_CODECS`, the rows with a `package` (what core keeps of it) · `internal/streams/codecs/codec_hints.py` (what core knows in code of a codec of its own packages: its library, the faster ones, its checks) · `internal/codec_adapter.py` `PackagedCodec` (the stand-in, and the package's codec in its place) |
| A codec, or adding one | `streams/codecs/`: one `<name>_codec.py` per codec (`registry.py` lists them), its engine beside it (`<name>_decoder.py`, framing and resume helpers, the PPMd and rapidgzip child processes and workers), and the rapidgzip modules for the accelerator; which decoders run in a child and why: handbook [`topics/process-isolation.md`](topics/process-isolation.md); handbook [`formats/single-file.md`](formats/single-file.md) and the codec's own page |
| archivey-speedups (Rust kernels) and their Python twins | `internal/kernels/` (the switch, `python/` twins, `rust.py` wrappers, `child.py` for `NATIVE_DECODERS`) · `packages/archivey-speedups/`; handbook [`topics/codec-kernels.md`](topics/codec-kernels.md) |
| Seeking inside a compressed stream | `streams/decompressor_stream.py`; [`topics/seeking.md`](topics/seeking.md) |
| Decoding ahead of a pass on threads (`decode_threads`) | `streams/decode_ahead.py`; handbook [`topics/decode-ahead.md`](topics/decode-ahead.md) |
| Decoding the blocks of one stream on threads (`decode_threads`) | `streams/block_ahead.py`, `streams/codecs/bzip2_ahead.py`, `lzip_ahead.py`, `xz_ahead.py`; handbook [`topics/decode-ahead.md`](topics/decode-ahead.md) §3 |
| Stream wrapping / slicing / locking | `streams/streamtools/`; handbook [`topics/stream-ownership.md`](topics/stream-ownership.md); archived review `review/archive/2026-07-19-stream-layering/` |
| Extraction safety, path traversal, symlinks | `internal/filters.py` + `internal/extraction.py`; a later member changing where an earlier link resolves: `internal/link_watch.py`; Windows paths past `MAX_PATH`: `internal/long_paths.py`; handbook [`topics/extraction.md`](topics/extraction.md); `dev-docs/threat-model.md` |
| Verification levels, `verify()`, `verify_all()` | `internal/streams/verification.py` (proofs, level lock) · `streams/archive_stream.py` (level and ceiling) · `reader.py` (`ArchiveStream.verify`) · `base_reader.py` (`verify_all`); handbook [`topics/verification.md`](topics/verification.md) |
| Decompression-bomb limits | `internal/bomb_tracker.py`; listing-side caps in `internal/listing_limits.py`; handbook [`topics/limits.md`](topics/limits.md) |
| Member names, encoding, bidi, cross-platform safety | `internal/naming.py`; ADRs 0013, 0017 |
| The error hierarchy or a translation | `exceptions.py` + the backend's translator; [`topics/errors.md`](topics/errors.md) |
| Warnings-as-data | `diagnostics.py` (public types) + `internal/diagnostics_collector.py` (emission); handbook [`topics/diagnostics.md`](topics/diagnostics.md) |
| Cost or IO accounting | `cost.py` · `internal/measurement.py` (not public: harness, tests, CLI `--track-io`) · `streams/counting.py` |
| Concurrency, locking, `MemberStreams` | `internal/reader_state.py` + `streams/streamtools/locked.py`; handbook [`topics/concurrency.md`](topics/concurrency.md) |
| Format detection or a magic number | `internal/detection.py`, handbook [`topics/detection.md`](topics/detection.md); UDIF `koly` trailer: declared in `internal/format_table.py`, parsed in `archivey_dmg/udif.py`, handbook [`formats/dmg.md`](formats/dmg.md); prefixed/SFX payloads: `internal/sfx.py` + `<fmt>_detect.py` validators, handbook [`topics/prefixed-archives.md`](topics/prefixed-archives.md) |
| Adding a backend | a module in `backends/` + its entry in `internal/format_table.py` (`CORE_FORMATS`); `internal/registry.py`; one written on `archivey.formats`: handbook [`topics/plugin-interface.md`](topics/plugin-interface.md) |
| Writing archives | `writing.py` (public) + `internal/writing/`; handbook [`topics/writing.md`](topics/writing.md) |
| The git tree hash of an archive | `hashing.py` (public); `archivey hash --git-tree` in `cli/hash_cmd.py`; rules in [`topics/cli.md`](topics/cli.md) |
| The CLI | `cli/main.py` dispatches; one module per subcommand; `extract` also has `smart_dest.py` (where to write), `hoist.py` (lifting a sole root out of the wrapper) and `extract_report.py` (its output) |
| Terminal-safe output of hostile text | `terminal.py`; threat-model O9 |
| Hypothesis inputs that break name handling (Unicode digits, lookalikes, bidi, case folds, surrogates, risky components) | `tests/risky_text.py`; used by `tests/test_property_safety.py` |
| Test-suite leak oracle (live children, owning streams; pipe fds as context) | `tests/leak_oracle.py` (autouse plugin); `tests/test_leak_oracle.py` |
| Whether cramjam or unpackio fits the codec or format layer | [Investigation](investigations/codec-libraries-cramjam-unpackio.md); [`scripts/investigations/codec_libraries/`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/scripts/investigations/codec_libraries) (parity, throughput, memory, packaging and saved repros) |
| Should archivey use a Snappy package or compress-utils? | [`investigations/codec-libraries-snappy-compress-utils.md`](investigations/codec-libraries-snappy-compress-utils.md); [`scripts/investigations/snappy_compress_utils/`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/scripts/investigations/snappy_compress_utils): codec inventory, upstream test cross-reads, parity repros, bounded C API prototype, performance and packaging |
| Snappy framed (`.sz`) reading; which raw backend (compress-utils, archivey-speedups or pure Python) and CRC-32C is used | `packages/archivey-compressors/src/archivey_compressors/snappy_framed.py` (framing, Python CRC and decoder, re-check of native refusals), `snappy_worker.py` beside it (native packages and their selection, through `call.native(optional=True)`), `snappy_codec.py` (the handler); [`investigations/snappy-framing-backends.md`](investigations/snappy-framing-backends.md); [`scripts/investigations/snappy_framing/`](https://github.com/archivey-dev/archivey/tree/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/scripts/investigations/snappy_framing) (differential fuzzing, comparison) |
| How `fallback_encoding="auto"` guesses a code page, how often it is right, and why it is opt-in | `src/archivey/internal/name_encoding.py`; [`investigations/name-encoding-guess.md`](investigations/name-encoding-guess.md); `scripts/investigations/name_encoding/` (corpus builder, detectors, evaluation) |
| Why compress-utils and not python-lzo for LZO1X, and why other end-marker lengths are refused | [`investigations/lzo-compress-utils-vs-python-lzo.md`](investigations/lzo-compress-utils-vs-python-lzo.md); [`scripts/investigations/lzo_compress_utils/compare.py`](https://github.com/archivey-dev/archivey/blob/c8dfe5be0e608ae367366c9da9d2f88d1c734d3e/scripts/investigations/lzo_compress_utils/compare.py): differential fuzz and speed |
| Whether rapidgzip still crashes in-process, so whether its child process is still needed | `scripts/investigations/accelerator_crash_search.py` (in-process decodes of damaged input in a watched process, crashes by signature, known ones listed); `.github/workflows/accelerator-crash-search.yml` (before each release, on demand and after a merge that changes the lockfile; not required) |
| Why an xdist worker died silently in a rapidgzip cut-stream test; stress the child-process path | `scripts/investigations/rapidgzip_resume_stress.py` (named scenarios, per-test stall stacks of the worker and its children); `.github/workflows/rapidgzip-resume-stress.yml` (not required); [`investigations/rapidgzip-worker-deaths.md`](investigations/rapidgzip-worker-deaths.md) |
| How close real archives come to the limits; which archives in a corpus fail or look odd | `scripts/investigations/scan_archives.py` (dry-runs a directory tree: CSV with a `flags` column, a log, and per-limit max/p99 against the defaults); `tests/test_scan_archives.py` |
| Whether archivey reads another library's own test files as that library does | Off unless an environment variable points at a clone: `tests/test_libarchive_corpus.py`, `tests/test_py7zr_corpus.py`, `tests/test_rarfile_corpus.py` run the other library live; `tests/test_commons_compress_corpus.py` compares with Commons Compress's listing pinned in `tests/fixtures/commons_compress/expected.json` (`scripts/fixtures/gen_commons_compress_expected.py` rewrites it; its triage check runs in the normal suite) |

---

## Where the answers live

Most "why is it like this?" questions have a written answer already. In rough order of how
often they turn out to be the right place:

| Question | Look in |
|---|---|
| How does this part of archivey work, and why is it built this way? (a plain-language overview across layers) | [`guide/README.md`](guide/README.md): the internals guide, one page per layer, with the decisions, bugs and odd-looking choices |
| How should we work this change? | `dev-docs/pair-workflow.md` |
| How would the maintainer settle this design question? | `dev-docs/design-rules.md` |
| Why is a review round running, or not running, on this PR? | `dev-docs/review-loop.md` |
| How good are the reviews, by model and prompt? | [`review-eval/results.md`](review-eval/results.md): the comparisons run from 2026-10 to 2026-12 |
| What is true *here* for a format / topic? | `dev-docs/formats/<format>.md` / `dev-docs/topics/<topic>.md` when present; else code-map + threat model + ADRs/investigations — create the handbook page in the PR that needs it ([`formats/README.md`](formats/README.md)) |
| What does archivey promise? | The Guarantees of the format and topic pages ([`formats/README.md`](formats/README.md) lists them), the user docs in `docs/`, and the tests |
| Why was this chosen? (legacy / repo-wide) | `dev-docs/decisions/` (ADR log, `index.md` first); new answers prefer handbook pages |
| Something went red or broke (a scheduled job, a dependency, a new CPython), or a security report or issue arrived: what is the smallest next step? | `dev-docs/maintenance.md` |
| How does the TAR reader do on crafted archives, next to GNU tar and tar-codec? | [`tar-minefield-results.md`](tar-minefield-results.md): 81 cases, per policy, with a reason per difference |
| How does the ZIP reader do on crafted, ambiguous archives, next to other tools? | [`2026-12-zipdiff.md`](investigations/2026-12-zipdiff.md): the first run on ZipDiff's 5,927 ZIPs, with a reason per difference; `tests/test_zipdiff_corpus.py` pins the current results |
| Is this a known defect / upstream bug? | `dev-docs/known-issues.md`, `dev-docs/investigations/` |
| Where does listing time go, and how do I measure it? | [`investigations/listing-speed.md`](investigations/listing-speed.md), [`investigations/zip-listing-sharing-2026-12.md`](investigations/zip-listing-sharing-2026-12.md) (end-to-end workloads); `benchmarks/zip_listing_baseline.py`, `benchmarks/tar_listing_baseline.py`, `benchmarks/archive_workloads.py` |
| What went wrong for apps built on the public API (archive-inventory apps, #2066/#2069), and where each finding went | [`investigations/archive-inventory-apps-2026-12.md`](investigations/archive-inventory-apps-2026-12.md) |
| Is this a known unfixed gap? | `dev-docs/known-issues.md` for defects, `dev-docs/threat-model.md` §5 for open design gaps, §7 of the format page for open questions, `docs/security.md` §"Where the guarantees stop" and `docs/formats.md` for what users are told |
| Has this already been reviewed? | The `SUMMARY.md` of each finished review, [at the commit that still has them](history/records.md#design-documents-and-reviews) |
| Has this *file* been swept? | The `SWEPT` markers on [#315](https://github.com/archivey-dev/archivey/pull/315) (closed 2026-10-02) record the first pass — one per file read end to end, findings or not. [`review/sweep/`](../review/sweep/README.md) is the brief shape. The formal sweep is planned for after the release |
| Was this deliberately deferred? | The format page's §6 Decisions and §7 Open questions for the reasoning. The work itself is tracked internally, not in the repo; ideas are in `dev-docs/IDEAS.md` |
| What is open right now? | Open pull requests, and the OpenSpec changes under `openspec/changes/` with their `tasks.md`, if there are any. Everything else is tracked internally |
| Was this discussed but not settled? | `dev-docs/discussions/` |
| What does the user-facing story say? | `docs/` (published guide only) |

**Check before deriving.** Several questions here have been re-answered from scratch more
than once — the empty-TAR question was raised three times across two review rounds before
ADR 0015 was written. If you find yourself measuring something that feels like it should
already be known, search these first; if it genuinely is not written down, write it down
where the table above says it belongs.
