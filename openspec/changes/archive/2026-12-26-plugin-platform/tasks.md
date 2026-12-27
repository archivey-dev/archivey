## 0. Interface first: port in place (R14)

- [x] 0.1 The public-names test (merged, pull request 1849): a list of modules that
  may import only public names and read no private attribute. It starts with ar, cpio
  and rpm, and it allows two internal names for now, `register_builtin_format` and
  `override`, which all 13 readers import
- [x] 0.1a Registration leaves the reader modules (review F3): core registers the 13
  handler classes from a table (`internal/format_table.py`); DMG's offset-0 magic is a
  handler declaration, and what a handler cannot declare yet (DMG's trailers, pkg's
  refinement, the LHA and ARJ stub scans) is data in the table entry, as in step 1's
  entries; `override` is a shim in each ported module. The test of 0.1 then drops its
  two allowed names
- [x] 0.2 For each of the other ten readers, one pull request: the reader still lives in
  core, the public interface gains what it needs (tasks 0.4 to 0.9, the probe context),
  and its module joins the list of 0.1. What each still takes from `archivey.internal`
  is listed in design.md §5. LHA is done: its reader and its two decoders on the list as
  one package, the CRC-16 from `context.speedup("crc16_arc")` with the Python twin in
  the reader, LZH with its own copy of the Huffman table builder (LZX keeps core's for
  CAB), and the stub scan's names (`internal.sfx`) allowed by the test (core runs the
  scan from the entry since 4.8; what the messages still take from it is in 5.1b). ARJ
  is done: its reader joins LHA's package on the list (it decodes with LHA's LZH and ARJ
  fast decoders), its times through `set_unix_time` and `set_dos_time`, its password
  full check drawn through `skip_decoded`, a member a garbled password fails to decode
  raising a plain `EncryptionError` (ARJ keeps no link target in member data, so core's
  private mark for that case changes nothing), and the same stub-scan names allowed
- [x] 0.3 The same for the eight stream codecs that move (the seven of R11 and pbzx,
  whose xz chunks come from `CodecCall` as capped core decoders), onto `CodecHandler`
  with the hooks of R15; `.Z` goes first among those that need the richer decoder (its
  public shape is settled: Open Question 11). The header-metadata hook of R28 is public
  (`CodecHandler.stored_metadata` and `metadata_head`, the `StoredMetadata` record that
  core puts on the member), for lzop and mozlz4. `.Z` is done: `UnixCompressHandler`,
  with `restart_points` and `end_input()`, its two modules on the list of 0.1, and
  core's codec table naming the handler and loading it on the first decode
  (`codecs/core_handler.py`, removed by 5.3b, the codec side of 0.3a's registration);
  raw LZO1X uses it with no restart points (a SquashFS LZO image and a direct block
  decode that ends at end of input; the size check before any allocation; a short last
  block). pbzx is done: `PbzxHandler`, its module on the list of 0.1, each xz chunk from
  `CodecCall.core_decompressor(StreamFormat.XZ)` (capped, isolated, noted, errors
  translated), and core's codec table naming the handler. mozlz4 is done:
  `MozLz4Handler` with `stored_metadata` for the size, its block decoded by
  `call.native()` through a worker class (`mozlz4_worker.Lz4Block`, which a decoder
  child loads by its file, not through `archivey`), its memory check on the public
  `CodecCall.check_decoder_memory`, and core's table giving the extension aliases and
  the lz4 requirement. The seek-point hooks of the 12-14 ruling are public
  (`CodecHandler.further_stream_restarts` for lz4's further frames,
  `CodecHandler.seek_index`, a generator of blocks, for bzip3's header walk). lz4 is
  done: `Lz4Handler` with `further_stream_magic` (frame, legacy and skippable magics),
  `frame_check` (`FrameCheck`), `further_stream_restarts` for further frames, its frame
  and legacy blocks from `call.native()` through `lz4_worker.lz4_native`, and the
  content checksum as the public `StreamChecksumError` (davi 12-14); core's table gives
  the requirement and the shell-script payload check. bzip3 is done: `Bzip3Handler` with
  `seek_index` for its header walk, its decoder from `call.native()`
  (`bz3.backends:BZ3Decompressor`, `native_isolation = "known_crashes"`, the binding's
  `ValueError` as `NativeError`), its memory check on `CodecCall.check_decoder_memory`;
  `Bzip3Handler.checks_before_output` says that its decoder checks a block before it
  gives it (public since 5.1b). `CodecHandler.speedups` and
  `CodecCall.native(optional=True)` are public (davi 12-14): `None` when no speed-up
  module can run, else the object built with `libraries=`; a missing one is listed in
  `faster_with`; core's table entries keep their own `missing_speedups` reports. Snappy
  is done: `SnappyHandler` with three `speedups` (`compress_utils` for blocks;
  `google_crc32c`, `crc32c` for the CRC) built by `call.native(optional=True)` as
  `snappy_worker.SnappyNative`, which reports the ones it uses (`libraries_used`); a
  block a package refuses is decided in Python. lzop is done for `.lzo` files:
  `LzopHandler` with `stored_metadata` (name, time, mode), archivey-speedups' LZO1X
  kernel from `call.speedup`, else compress-utils from `call.native(optional=True)`
  (`lzop_worker.LzoNative`), else Python. Raw LZO1X (SquashFS blocks) is done:
  `Lzo1xHandler` in `lzo_codec`, on lzop's package of the list, with no restart points;
  its decompressor holds the input (bounded by the most LZO1X takes to store `call.size`
  bytes) and decodes at `end_input()`, after `call.check_decoder_memory(size)`; the
  block decoder is lzop's; core's table entry has no stream format (a member method
  only). Core's own compress-utils LZO path (`Natives.lzo_*`, the worker's `lzo` loader)
  is gone.
- [x] 0.3a The in-process registration a ported codec uses before the manifest exists:
  the handler class declares its native target and takes the probe context in Python,
  and core's present dispatch by method id and by block call reaches the new handler, so
  every entry point the codec has today still works (file detection, whole-file read,
  container method, block). Group 4 then reads the same declarations from the manifest.
  Brotli's port passes its probe and read tests, the 7z member path and the isolation
  checks in this step. The native declaration is done: `CodecHandler.native`,
  `native_isolation` and `native_errors`, `CodecCall.native()` (the object in this
  process, or a stand-in in a child of core's pool), and `NativeError` for every listed
  library error in both places (R25, R26); its first users are the codec ports. Brotli
  is done: `BrotliHandler` with the probe on the public `ProbeContext` Protocol (a probe
  with a keyword-only `context`: `source_length`, `read_at`, `read_available`,
  `decodes`), grading its own match (`_brotli_probe_confidence` is out of core), its
  decoder through `call.native()` (`brotli_worker.BrotliNative`), and
  `CodecCall.reopen_input()` for the replay that tells bytes after the stream from
  damage (the plan had not covered that: brotli fails the same way on both); core's
  table entry declares the probe and loads the handler on the first probe
- [x] 0.4 The public kernel helper (revision check, panic guard, child), used by core
  and by the moved readers; `archivey-speedups` unchanged (R1). Shape: `speedup(name)`
  on `ReaderContext` and `CodecCall`, returning the kernel or `None`; the interfaces in
  `archivey.speedups`
- [x] 0.5 `ReaderContext.decompress` by name, with the single-stream option (xar); the
  block call (SquashFS, DMG). Both are done: xar's by-name call with `one_stream=`, and
  `ReaderContext.decompress_block(data, method, max_size=, one_stream=False)`, bytes in
  and at most `max_size` bytes out, `LZ4` as one raw block
  (`lz4_block_codec.Lz4BlockHandler`, on mozlz4's package of the list, through
  `mozlz4_worker.Lz4Block`). SquashFS is ported on it: its module on the list, every
  block through the call, its own lz4 handling (`Natives`, `deps`, the policy's private
  attributes) gone
- [x] 0.6 Public listing-limit, timestamp and Unix-mode helpers (ISO, xar, CAB, DMG,
  LHA, ARJ). DMG's are public (its first step):
  `ReaderContext.charge_retained_metadata`, `charge_listing_decoded`,
  `check_compression_allowed`, `check_archive_ratio` and `register_spanning_pass`, and
  `archivey.formats.is_callback_error` and `TimeField`. DMG is done: its six modules and
  the ADC and LZFSE decoders on the list of 0.1 as one package, encryption on its own
  `cryptography` after `require_library` (core's 3DES went with it), and LZFSE, LZVN
  and ADC from `context.speedup` with the Python decoders as the fallback
- [x] 0.7 `ReaderContext.require_library(name, purpose=)` in place of a crypto facade
  (R29), and `ReaderContext.spanning_check(key)` public (R30): makeself, then DMG.
  makeself is done: both calls public, its module on the list of 0.1, `cryptography`
  imported by the reader itself after `require_library`, and a cut-short last
  block (`ValueError` from `finalize`) mapped to `TruncatedError` there. DMG is
  done too (see 0.6)
- [x] 0.8 Nested-archive helpers folded into `ReaderContext.open_nested`; the path
  helpers public (deb, pkg). Done as `open_nested(under=, keep_out=)` and
  `read_nested`, with `collision_key` and `extracted_segments` public for pkg's
  check of its own XAR members
- [x] 0.8a Public calls for each private attribute listed in design.md §5 (spanning
  checks under 0.7, decoded-byte and decoder-use accounting, listing budgets, source origin,
  range hints and progress), each with the reader that needs it. CAB's are done,
  its module on the list of 0.1: `ReaderContext.check_decoder_memory`,
  `metadata_limit_error` (its kept block tables), `skip_decoded` (its folder skip) and
  `mark_checked` (its block checksums); its LZX decoder, Python twin and Huffman
  tables are in its package
- [x] 0.9 `ReaderSource` source helpers (ISO, DMG). ISO's are done, its six modules on
  the list of 0.1: `view_spans` (in place of `JoinedViews`), `first_nonzero` with
  `formats.DEFAULT_TRAILING_SCAN` (the trailing scan; CPIO and makeself use it too),
  `will_read` and `max_read_hints` (range hints), `read_progress` and
  `ReadProgress.report` (a cue sheet's track files); zisofs blocks decode through
  `ReaderContext.decompress_block(ZLIB, one_stream=True)`. DMG's came with its port
  (0.6)
- [x] 0.9a The test kit as a helper in the repository (R19): the first port that
  needs a check adds it there, and every later port runs the whole kit on its reader
- [x] 0.10 No behaviour change: the full suite and the corpus comparison pass
  unchanged after each port (every port is merged, each with its suite green)

## 1. Manifest and lazy loading, inside core

- [x] 1.1 The entry shape and core's own table: one entry per format on main, the 13
  plugin-shaped readers and ZIP, TAR, 7z, RAR, single-file and directory
  (the 13 handler entries carry their handlers' declarations, held to them by
  `tests/test_format_table.py`; the six `BaseArchiveReader` formats name a module, and
  stay that way: they are core's own and no package holds them)
- [x] 1.1a Core's table has codec entries too (review F5): for every stream codec on
  main, its stream facet, the method it runs and the methods it also decodes, so
  the policy's tables can be read from data in step 2. Method bindings and
  eligibility stay in group 4 (`format_table.CORE_CODECS`, held to the codecs and to
  the policy's `_STREAM_METHODS` and `_DECODES_WITH` by `tests/test_format_table.py`)
- [x] 1.1b The two imports of reader modules in `core.py` go (review F2): the ISO
  raw-sector refusal becomes a check the entry names, run before open and for a
  replacement too; the makeself hint reads the magic from the entry
- [x] 1.2 Registry built from entries; handler modules imported on first open
  (the registry registers the whole table on its first use; a handler module loads on
  the first open, probe or check of its format; the six `BaseArchiveReader` modules
  still load with the table until they become handlers)
- [x] 1.3 Detection in three phases (design.md §4): family from data, bounded
  refinement after a signature match, availability; the probe step between them
  (`internal/detection.py`; `dev-docs/topics/plugin-packages.md` §2)
- [x] 1.4 `refines` and `preempts` replace the deb-before-ar import order and the
  trailer preempt list; deb's refinement as a longer signature (a built-in signature
  is tried before a shorter one at the same offset that it starts with, so the
  table's order no longer decides deb over ar; a plugin's signatures stay after core's)
- [x] 1.5 Remove the side-effect imports in `backends/__init__.py`
- [x] 1.6 A test that `import archivey` loads no reader module, with the module count
  and the import time recorded before and after (`tests/test_import_cost.py`; 419 to
  332 modules, 223 to 145 of them archivey's, about 0.30 s to 0.19 s)
- [x] 1.7 Detection parity: pkg and plain xar, deb and plain ar, with correct, missing
  and misleading suffixes; `detect_format()` and `open_archive()` agree; read budgets
  measured on seekable and forward-only sources (`tests/test_detection_parity.py`)
- [x] 1.7a One tail window for every trailer declaration: several declarations on a
  source that counts range reads, and on a member stream; a trailer over the cap
  refused at load (one read of the longest trailer serves every declaration:
  `test_seekable_koly_image_reads_the_trailer_once`. Trailers stayed in core's table,
  and a manifest has no key for one, so there is no cap to refuse)
- [x] 1.7b Core's binary CPIO check (R13): a binary `.cpio` is CPIO with no stream
  format, and a binary `initrd.cpio.gz` is `(CPIO, GZIP)`, named and unnamed
  (`test_cpio.py`, the binary-probe tests)
- [x] 1.8 Spec deltas: `format-manifest` (new), `backend-registry`, `format-detection`
  (`backend-registry`'s "Backends self-register at import time" and its example's
  `register_reader(...)` call: registration now happens on the registry's first use,
  from the table). Edited in the live specs, as this change has no delta (`skip_specs`)

## 2. Open names (breaking)

- [x] 2.0 Usage audit, written into the pull request: every use of enum iteration, enum
  attributes, the `Literal` aliases and persisted values in `src/`, `tests/`, `docs/`
  and the CLI; which names get a deprecation window under DR-12a (the stable ones) and
  which go at once (the experimental ones)
- [x] 2.0a The couplings outside the readers that step 2 touches (design.md §5): the
  policy's stream-to-method and decodes-with tables read from the codec entries of 1.1a,
  a public query for the known libraries (the CLI's version report), a public "has an
  outer stream" property in place of the CLI's container list, the speed-up codecs and
  "may be replaced" as entry fields; a test that core's source names no moved format
  outside the hint table (done: the policy's two tables, the speed-up codecs and "may be
  replaced", all read from `format_table`; the two queries, as
  `archivey.core.list_known_libraries()` and `ArchiveFormat.outer_stream`; the source
  test is in `tests/test_format_packages.py`)
- [x] 2.1 `ContainerFormat`, `StreamFormat`, `OptionalLibrary` as open string types and
  `CompressionAlgorithm` as an open non-string type, with core's constants;
  construction checks spelling only and touches no registry; membership is checked
  when a call resolves the name, before I/O
- [x] 2.1a Tests: a known name whose package is missing, a typo at resolution, and a
  value built from a stored string before any discovery
  (the typo and the stored string in `tests/test_open_names.py`, the missing package in
  `tests/test_hinted_formats.py`)
- [x] 2.1f Role and display name without enums (review AG8): `ArchiveFormat` refuses
  a typed name in the wrong position at construction; `ArchiveFormat("gz")` and
  `FormatPolicy(exclude={ContainerFormat("xz")})` raise `ArchiveyUsageError` at
  resolution; `display_name` from the entries, with every pair name of today pinned
- [x] 2.1b `FormatPolicy` stores containers, streams and methods by role;
  `only_libraries` by membership; a test that `exclude={StreamFormat("xz")}` still reads
  an xz member of a ZIP (They stay in the public sets as given: one namespace and the
  check at the start of a call leave a name one role)
- [x] 2.1d One namespace for container and stream names (R10): the registry refuses a
  name the other role owns, and a test pins that core's two lists do not overlap
  (the hint table's reservation across roles is task 3.6)
- [x] 2.1e Every core constant of the four types passes the spelling rule; names are
  case-sensitive and two names differing only in case are refused
  (a library whose name differs from a known one only in case is refused with the name
  meant, not at registration: an import name may have capitals)
- [x] 2.1g `format="ZIP"`, a mixed-case extension and a spelling alias still resolve,
  on an explicit open and in `format_availability()`
- [x] 2.2 Remove `PluginContainer`, `PluginStream` and the `Literal` spelling lists
- [x] 2.2a `ExtraKey` and the generic overloads on `MemberExtra` and
  `ArchiveInfoExtra`; key constants for every format; the 62 per-key overloads
  removed; the conformance check that a reader sets only declared keys (R3); the two
  `get()` overloads ahead of the `str` ones, under both type checkers; the `EXTRA_*`
  constants retyped in place; keys declared on the handler, core's shared keys
  allowed to every reader
- [x] 2.3 `FormatInfo.provider` replaces `from_plugin`; `FormatPolicy(providers=...)`,
  with `plugins=False` as a deprecated spelling of `providers={"archivey"}` (R2)
- [x] 2.3c `register_format()` and `register_codec()` take `provider=`, `None` by
  default (R17): tests that an entry without a provider opens under the default
  policy and is barred by every `providers=` value, `COMMON` included; that a named
  entry is allowed by its name; and that `archivey` or an installed manifest's
  distribution name is refused as a provider
  (the refusal of an installed manifest's name lands with the manifests, in step 3)
- [x] 2.3a Detect first, judge after (R9), in the same pull request as `providers=`: a
  policy that allows a base and bars its refinement refuses the refined file and
  names the refinement; a barred provider's check and probe never run; the
  2026-10-28 "left out of detection" tests are rewritten
- [x] 2.3b `FormatPolicy.COMMON` gains `providers={"archivey"}` (R11) with 2.3a, with a
  **Breaking:** line; the docstring's recipe for building on `COMMON` rewritten as
  `dataclasses.replace` (R22), with a test that its result carries `providers` and bars
  an outside probe (review F9); the recorder test uses a file that would run an outside
  probe and one that would run an outside refinement check under another policy (a
  refinement check from outside needs a manifest: its half of the test is step 3's)
- [x] 2.3d Format options (R24), the manifest's side: the options class named on an
  entry under a short name, core's `rar` included; tests that a field
  holding a callable is refused when the class is declared, and that a name with a
  mapping of plain values builds the same object. `ArchiveyConfig.format_options`,
  the context call and `RarOptions` land earlier, with the config trim
  (R21), which also tests that two objects of one class are refused
- [x] 2.4 `register_format` and `register_builtin_format` become one function that
  takes an entry (`format_adapter.register_entry`; the public functions still take a
  handler and make the entry from it)
- [x] 2.5 `CHANGELOG.md` **Breaking:** lines; `dev-docs/api-surface.txt` updated
- [x] 2.6 Spec deltas: `archive-data-model`, `format-plugins` (as edits to the live
  specs, each in the pull request that changes the behaviour)

## 3. Pilot wheel (after 0.6.0 is cut)

- [x] 3.1 Passive discovery: list the `archivey.plugins` entry points without loading,
  read `archivey-manifest.toml` as a file of the entry point's distribution; sorted,
  once, on first use; cost measured in a small and a large environment
  (3 to 4 ms with 106 distributions installed; the crowded environment is 3.9b)
- [x] 3.1a Owner before code: a manifest's module names belong to one distribution, the
  manifest's own, and the resolved file is that distribution's; checked for handlers,
  probes, refinement checks, decoders and the child's `native` target; two
  distributions with one import name are both refused and reported; `find_spec`
  never called on a dotted name; a dotted target the file list does not show is
  refused with the parent's initializer not run; each part of a dotted path is
  executed from the spec whose origin was compared with the listed file, and a
  parent `__path__` that leads elsewhere is refused, in the host and in the child
  (in the host by `PluginPackage.load`, in the child by 4.6a)
- [x] 3.2 Policy before import: no dotted path of an installed package is imported
  before the call's policy allows its provider and every library its entry lists
  (`exclude_libraries={"brotli"}` and `only_libraries=set()` with the compressors
  installed: no Brotli probe, no import of `brotli`). The provider policy gates every code
  load; the format policy gates opening and decoding the detected format (R9), so a
  probe or refinement of an allowed provider runs for a format the call refuses; a
  refinement check skipped for a barred library refuses the base's file with that
  reason (built differently: where a refinement's check cannot run, the file's name
  decides, `test_a_refinement_goes_by_the_name_where_its_check_cannot_run`)
- [x] 3.3 The recorder test: a wheel whose `__init__` records that it ran; discovery,
  opening a core ZIP and `format_availability()` under the default policy,
  `plugins=False` and `FormatPolicy.COMMON`, in both orders; and the files of 2.3b,
  since opening a ZIP alone cannot show that a probe ran
- [x] 3.4 Ownership: one owner per name and signature, owner before length (an
  outside signature at another offset, a stub needle and a trailer over a core ZIP:
  core's answer stands), longest first inside one owner, a
  clashing extension dropped alone; `refines` and `preempts` only with the owner's
  consent, never by a policy (an outside refinement is opened with `format=`); a
  refinement from another distribution is data only, and the file is refused, never read
  as its base, when that provider is missing or barred; a bad manifest skipped
  (a manifest cannot carry `refines`, `preempts` or a trailer yet, so the consent rule
  comes with the first package that needs one; core's own entries have them)
- [x] 3.4a The provider query and `archivey --version -v`: found, refused, unparsable
  and incompatible providers, each with its reason
- [x] 3.5 The off switch (environment variable and function); it turns our own packages
  off too; `load_provider()` for one named distribution under the same checks; the
  error for an installed package that was not loaded differs from the install hint
- [x] 3.6 The hint table, and the test that keeps it equal to the packages' manifests;
  it reserves a name for both roles (R10) and lists the libraries and methods of the
  moved formats, so a policy that names one stays valid without the package
  (`format_table.HINTED_FORMATS`; `tests/test_format_packages.py` compares it with the
  manifests. Method slots come with the first package that has a codec)
- [x] 3.7 `packages/archivey-package-formats` with rpm alone (cpio waits for pkg,
  which opens it nested; a test lists every `open_nested` target of a core reader
  and fails when one is not a core format), exporting a constant for every library
  it uses (R8, as each later package does), added to
  `[recommended]`, `[all]` and `[free-threaded]`; type checkers, fuzz targets and
  `test.sh --all-configs` extended to `packages/`
  (rpm uses no library itself, so it exports none. The source test of 2.0a stands for
  the `open_nested` test: core's source names no format of a package, nested or not)
- [x] 3.8 CI: build the wheel, install it beside a core wheel in a fresh environment,
  run the public-names test of 0.1 and the pilot checks (discovery, an rpm with a
  compressed payload, limits, cleanup); wheel, editable and zipped installs; the
  editable rule of design.md §3 (a `.pth` of directory lines is accepted, one with an
  `import` line and a hook-based install are refused)
  (`scripts/ci/check_format_packages.py`; the `.pth` rule is tested in
  `tests/test_plugin_discovery.py`)
- [x] 3.9 `archivey.formats.API_VERSION` with the acceptance rule of design.md §5,
  checked on the manifest before import; the manifest envelope (`api` and names) read
  whatever the version; `format_availability()` and an open by name pinned for an
  incompatible outside format, a missing known package and an unknown name; an older
  and a newer plugin tried against two host versions
- [x] 3.9a The test kit of 0.9a published as a public module with the pilot wheel
  (R19), run from the package's own tests against an installed core wheel
  (`archivey.testing`; no port made the helper of 0.9a, so both tasks came at once)
- [x] 3.9b Timing: cold import and first successful operation, on a core-only, a
  recommended and a crowded environment (2026-12-22, medians of 10 new processes, Python
  3.11. Import: 220 ms in each, since it looks for no package. First open and listing of
  a ZIP: 84 ms core-only, 86 ms recommended, 106 ms with 400 more distributions
  installed, 19 ms of it the search, once in a process. First RPM: 100 ms, and 178 ms in
  the crowded one, where the check that no other distribution has the package's name
  reads every file list)
- [~] 3.9c The CI rule of R18: which jobs a core change and a package change run,
  with the edges read from the manifests' `speedups` lists and each package's test
  dependency group; a package's tests run with core, the package and that group
  only; skipped jobs report success; the nightly and pre-release full matrix
  (a change to a format package alone skips the merge queue's extra jobs:
  `FORMAT_PACKAGES` in `scripts/ci/ci_scope.py`. Dropped: the edges, and an environment
  with core, one package and its test group alone. The pull request set installs all
  five, `scripts/ci/check_format_packages.py` installs them as users do, and no fault
  so far needed the finer split)
- [x] 3.9d Before the wheel is first published, check that its name is free on PyPI
  (R20); the same check opens each step that publishes a package
- [x] 3.9e `docs/security.md` and the threat model, in the step where discovery
  lands: an installed package's probe runs by default, a plugin is trusted code like
  any dependency, the pure-Python claim covers archivey's own packages, and
  `FormatPolicy.COMMON` is the setting for files you did not make
- [~] 3.10 A session that did not work on the migration writes the guide's indexed
  example from the guide alone; its unchanged wheel is tried against the next minor.
  Written 12-22: the plugin works, and the guide's gaps it found are filled. The same
  wheel against the next minor needs that minor, so it is tracked for 0.8
- [x] 3.11 Spec deltas: `format-manifest`, `format-plugins`, `packaging-and-extras`
  (no delta: the handbook pages in `dev-docs/topics/` and `dev-docs/formats/` hold these
  rules now, and each move changed its page)

## 4. Services, pulled by the reader that needs them

- [~] 4.1 Codec entries: names, method namespaces with vacant and occupied slots, the
  stream facet. *Done:* `[[codec]]` and `[[method]]` in the manifest, and the place core
  keeps for a codec that leaves it (`CodecEntry.package`). *Dropped until somebody needs it, and
  additive then:* an outside package binding a vacant method number of ZIP or 7z
- [~] 4.2 Eligibility before priority: a second implementation runs only when the
  name's owner lists it or the caller selects it; the provider that ran is in
  `BackendUse`. *Dropped until somebody needs it, and additive then:* nothing adds a
  second implementation, and a manifest that claims a taken codec is refused
- [~] 4.3 Tests: a vacant slot with and without its provider; an unrelated
  distribution claiming a higher priority for a stock method; a test wheel that
  the name's owner lists, and its fallback; an allow-list keeps its decoder set
  (what 4.1 and 4.2 built is tested; the rest was dropped with them)
- [x] 4.4 ZIP legacy methods through `("zip", n)`; the ZIP reader's legacy table gone;
  `CodecCall` carries the method id, the container flags and whether the input runs
  on; the entry says whether the decoder rejects random input; Implode with both
  window sizes, Reduce at each factor, and a password list on an encrypted legacy
  member stay as fast as before. The four methods are
  `CodecHandler` classes on public names (`zip_methods.py`), and `CodecCall` has
  `method_id`, `method_flags` and `input_runs_on`. `[[method]]` binds them from a
  package (4.1), and they are in `archivey-legacy-formats`
- [x] 4.4a `format_availability(ZIP)` counts core's and the hint table's methods
- [x] 4.6a Process isolation for package codecs (R4): `native` on a codec entry (the
  Python declaration and `call.native(...)` are from 0.3a), the child loading each part
  of an allowed dotted path from the origin the parent checked and sent, the error mapping; a
  test wheel with a native decoder that runs in the child under `NATIVE_DECODERS` and
  in process otherwise; the `isolation` floor (a `.bz3` file decodes in a child under
  the default config and raises `ResourceUnavailableError` where none can start);
  `native` naming a worker module of the package; `requires` apart from `speedups`
  (lzop and Snappy stay `FULL` with `faster_with` when `compress-utils` is absent);
  `docs/security.md` and the threat model state the undeclared case. *Done:* the child
  runs a package's own worker module from the file the parent checked
- [x] 4.7a The probe declared on the manifest entry. The three-valued verdict as the
  only return type of a probe has landed (pull request 1850); the probe context and
  Brotli's probe on it are from 0.3a (done); `_brotli_probe_confidence` is out of core
- [x] 4.8 SFX stub scan (LHA, ARJ, CAB) run by core: needles, whether an open scans too,
  and the check of a candidate are data in the hint table, and the checks are core's
  (`internal/hint_checks.py`), so there is one copy and a manifest key is not needed
  (design.md §5); a 2 MiB program with chance `60 EA` bytes is not ARJ; on a core-only
  install an LHA stub and an ARJ stub are both refused with the hint
  (`tests/test_hint_checks.py`)
- [x] 4.12 Spec deltas: `compressed-streams`, `format-plugins`
  (as 3.11, except `compressed-streams`, which is still a spec and was changed directly)

## 5. The other moves, one pack at a time

- [x] 5.0 Each move is the files, the manifest entry and the hint line, with no
  change to the code: the port was group 0
- [x] 5.1 The rest of `archivey-package-formats`: ar with deb, cpio and xar with pkg and
  the pbzx codec, makeself, CAB; a base and its refinements in one pull request
  - [x] xar with pkg and the pbzx codec, makeself, CAB
  - [x] ar with deb, cpio. Their readers use core's salvage search, which has no public
    names: in 0.7 archivey's own packages may import `archivey.internal.salvage`
    (maintainer ruling, 2026-12-23), from a list a test holds, with a test that runs the
    oldest 0.7 package against the newest archivey 0.7
    (`scripts/ci/check_format_packages.py`, from the second 0.7 release on)
- [x] 5.1b For 0.8, not 0.7: public names for the salvage search, for where an archive
  behind a stub starts in the file (LHA's, ARJ's and CAB's messages name file offsets),
  for whether a byte after it is the program's (CAB), for a taken range whose bytes the
  reader also follows (`internal.watched_take`, makeself's digests), for a codec to say
  that damage in it shifts the bytes after (`salvage_segments._INEXACT_COUNTS`), and for
  a decoder to say it checks every byte it returns (bzip3's `checks_output`, which core
  reads by `getattr`) (maintainer ruling, 2026-12-23). The salvage search stays private,
  and cpio, ar and deb stay on the list of 5.1 for it (maintainer ruling, 2026-12-26).
  The others are `ReaderContext.inflate`, `ReaderSource.file_offset`,
  `first_nonzero(archive_end=)`, `ForwardStream.take_watched` (with
  `WatchedTake.over`, for a payload decoded before it is read) and
  `CodecHandler.checks_before_output`, in plugin API 1.1
- [x] 5.1a With cpio: the two files of 1.7b on a core-only install, a full install and
  with the provider barred: detected the same in all three, read with the package and
  refused with the hint without it (`tests/test_hint_checks.py`). The package names no
  probe: core runs its own check on every install, so there is one copy and no public
  name for it
- [x] 5.2 `packages/archivey-legacy-formats`: LHA, ARJ, the legacy ZIP methods, `.Z`
  - [x] the legacy ZIP methods, `.Z`
  - [x] LHA, ARJ, with 4.8
- [x] 5.3 `packages/archivey-disk-images`: ISO, UDF, CD images, SquashFS. No
  `open_check` in the manifest: the package's reader refuses the raw CD images it cannot
  read, and archivey keeps one check of its own, for a replacement reader
- [x] 5.3a `packages/archivey-dmg`: DMG with HFS+, APFS and encryption. archivey keeps
  the trailers an image is found by, so the manifest has no key for them
- [x] 5.3b `packages/archivey-compressors` (R11): lz4, mozlz4, Brotli, lzop,
  bzip3, Snappy as codec entries with stream facets; the 7z LZ4 and Brotli bindings;
  their libraries stay in core's extras as today (`brotli` out of `[free-threaded]`,
  `bzip3` in `[bzip3]` only); the wheel resolves on macOS and 3.13t, and LZ4 is read in
  the free-threaded job;
  SquashFS with LZ4 or LZO, and a 7z with those methods, refused with the hint when
  the package is missing; the hint for LZ4, mozlz4 and Brotli names the package and
  the library in one command, and a core-only install that runs it reads the file
- [x] 5.3c `VISION.md` never said that ISO comes with the bare install: nothing to
  change
- [x] 5.4 For each pack: the pilot checks, the public-imports test, and a corpus run on
  a core-only install (refused with the hint) and a full install (same results as
  before the move) (`scripts/ci/check_format_packages.py` and CI's core-only runs)
- [x] 5.5 `[recommended]`, `[all]`, `[free-threaded]` and `archivey-cli` include the
  five; `[bzip3]` requires `archivey-compressors` beside the library, and a clean
  install of that extra alone opens `.bz3` and `.tar.bz3` on a supported platform;
  no extra named after a package; publish matrix rows; type checkers, fuzz
  targets and `--all-configs` cover each moved package
- [x] 5.6 The moved constants as deprecated aliases (13 containers, eight
  streams, their `ArchiveFormat` constants, the moved methods), clean under both type
  checkers; importing archivey warns nothing. *The 17 methods went last, together with
  the classes of `extra` keys (`DmgExtra` and ten more), which no release had, so those
  moved with no alias.*
- [x] 5.7 Spec deltas: `packaging-and-extras`, the moved format specs
  (as 3.11)
- [x] 5.8 Remove `openspec/changes/plugin-api`, which this change replaces, only
  after its requirements that survive are in `openspec/specs/` (review AG10): the
  reader contract, `hold()`, `data_on_demand`, inner-stream detection and
  `CodecHandler` existed only in that change's deltas. Either `plugin-api` is
  archived first, or the implementing change of step 2 folds them into its
  `format-plugins` and `compressed-streams` deltas; a dry-run `openspec archive`
  shows it. *Archived first, in PR 1854 (2026-11-27).*
- [x] 5.8a Archive `nested-archives`, `plugin-passwords` and `dmg-reader` before the
  readers they describe move, so their format specs are in `openspec/specs/` when
  step 5 edits them. *Archived in PR 1854 (2026-11-27).*

## 6. Afterwards

- [ ] 6.1 Remove the aliases one release later (not built here: for 0.8, and tracked
  there)
- [x] 6.2 Rewrite `docs/adding-a-format.md` against the settled contract
- [x] 6.3 `openspec validate --strict plugin-platform`
- [x] 6.4 Archive the change (`openspec archive plugin-platform --yes`) in the pull
  request that ticks the last box
