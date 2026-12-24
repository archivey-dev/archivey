# Backend Registry

## Purpose

The backend registry maps detected archive formats to stateless read backend
factories. It knows core and optional formats from the first use on, reports
availability with install hints, and keeps format detection separate from backend
selection.

## Related specs

| Spec | Relationship |
| --- | --- |
| `format-detection` | Central magic/probe/extension matching before registry lookup |
| `compressed-streams` | Codec descriptors and codec availability used in format support |
| `archive-reading` | `open_archive()` calls detection then registry selection |
| `error-handling` | `FormatDetectionError`, `PackageNotInstalledError`, `UnsupportedFeatureError` |
| `packaging-and-extras` | Extras that satisfy optional dependencies |
| `format-manifest` | Core's format table, which the registry registers on its first use |

## Requirements

### Requirement: Core's backends register from its format table on first use

The system SHALL register all known core and optional backends from core's format table
(`format-manifest`) on the registry's first use, not when `archivey` imports. A missing
optional dependency SHALL make a format known but unavailable, not unknown, and the
import and the registration MUST NOT fail.

Each backend SHALL declare dependency metadata as data. Availability SHALL be derived
centrally from the module-or-`None` sentinel idiom (`_optional("lz4")` returns module
or `None`), not per-backend booleans. 7z and RAR reading are native and known; RAR data
reads additionally require the external `unrar` binary at read time. That binary SHALL
be counted as an optional tool (see *Format support is tri-state and compositional*):
RAR reports PARTIAL, with `unrar` in `missing`, when no usable RARLAB `unrar` or `rar`
is on `PATH`, and a member read that needs it raises `PackageNotInstalledError`.

```python
example = _optional("example")

class ExampleReadBackend(ReadBackend):
    FORMATS = (ArchiveFormat.EXAMPLE,)
    EXTENSIONS = {".example": ArchiveFormat.EXAMPLE}
    MAGIC = ((0, b"EXMP", ArchiveFormat.EXAMPLE),)
    OPTIONAL_DEPENDENCY = "example"

    def open_read(self, source, format, streaming, password, encoding, archive_name):
        assert example is not None
        ...

# core's table: ModuleEntry("archivey.internal.backends.example:ExampleReadBackend")
```

The sentinel SHALL type-check cleanly under Pyrefly and ty because uses occur behind
`is not None` or equivalent registry-selection guarantees.

#### Scenario: registration matrix

| Case | Expected |
| --- | --- |
| `import archivey` with no optional extras | No backend registers and no reader module is imported |
| First use of the registry with no optional extras | Core formats plus native 7z/RAR register; supported formats show FULL/PARTIAL where applicable |
| A backend's optional dependency absent at first use | No `ImportError`; its format absent from supported formats but present in known formats with NONE support and install hint |

### Requirement: Backend classes are stateless factories

Each `ReadBackend` subclass SHALL hold no per-archive state.
All archive state lives in the returned `ArchiveReader`.
Multiple readers from the same backend class MUST be independent.

#### Scenario: stateless backend matrix

| Case | Expected |
| --- | --- |
| `open_archive("a.zip")` and `open_archive("b.zip")` are both open | Independent `ArchiveReader` instances; operations do not affect each other |

### Requirement: Detection owns matching and registry selects by format

The system SHALL keep format detection and backend selection separate.
`detect_format()` is the authority for source format: it aggregates backend `MAGIC`,
`TRAILER`, `HEADER_CHECKS`, `EXTENSIONS`, and `CONTENT_PROBES`, performs special
probes through the detection workspace, consumes no bytes, and raises
`FormatDetectionError` when no format matches. The registry SHALL map the resolved
`ArchiveFormat` to a registered available backend. If a detected format has no
available backend, lookup SHALL raise `PackageNotInstalledError` with the install
hint.

A backend that declares the format and sets `READ_IMPLEMENTED` false is not a missing
dependency. `format_availability` SHALL report `NONE` with an empty `missing`, and
`reader_for_format` SHALL raise `UnsupportedFeatureError` with that backend's message
rather than `PackageNotInstalledError`.

```python
class BackendRegistry:
    def register_reader(self, backend_cls: type[ReadBackend]) -> None: ...
    def reader_for_format(self, format: ArchiveFormat) -> type[ReadBackend]: ...
    def list_known_formats(self) -> list[ArchiveFormat]: ...
    def list_supported_formats(self) -> list[ArchiveFormat]: ...
```

#### Scenario: detection/selection matrix

| Case | Expected |
| --- | --- |
| Detection reports `ArchiveFormat.SEVEN_Z` | `reader_for_format()` returns native `SevenZReadBackend` |
| Detected backend's optional dependency is missing | `PackageNotInstalledError` names missing package and install hint |
| Detected format whose backend sets `READ_IMPLEMENTED` false (none ships today) | `UnsupportedFeatureError` naming the format; `missing` is empty |
| No magic/probe/extension matches | `FormatDetectionError`; no backend lookup |

### Requirement: Read backends declare detection signals as data

Read backends SHALL declare all detection signals as data, and each signal SHALL
name the `ArchiveFormat` it implies so multi-format backends can map each
extension/magic/probe to the correct format without re-inspecting the source.
Magic-less or weak-signature formats SHALL use `CONTENT_PROBES` plus extensions, or
`HEADER_CHECKS` when the format's first block checks itself (a TAR header checksum);
there is no weak-magic flag.

```python
class MagicSignature(NamedTuple):
    offset: int
    magic: bytes
    format: ArchiveFormat

class ReadBackend(ABC):
    FORMATS: tuple[ArchiveFormat, ...]
    EXTENSIONS: Mapping[str, ArchiveFormat] = {}
    MAGIC: tuple[MagicSignature, ...] = ()
    CONTENT_PROBES: tuple[tuple[ArchiveFormat, ContentProbe], ...] = ()  # answers REJECTED, GUESS or PROBABLE
    HEADER_CHECKS: tuple[tuple[ArchiveFormat, Callable[[bytes], bool]], ...] = ()
    SUPPORTS_STREAMING_NON_SEEKABLE: bool = False
    OPTIONAL_DEPENDENCY: str | None = None

    @abstractmethod
    def open_read(self, source, format, streaming, password, encoding, archive_name) -> ArchiveReader: ...
```

The `format` argument SHALL be the already-resolved `ArchiveFormat`; multi-format
backends use it to choose a variant, while single-format backends may ignore it.

**Writing is not shipped.** There is no write backend ABC, no writer half in the
registry and no `archivey.create`. Unused scaffolding for them would only drift from
the design, so the writer surface stays in
[`archive-writing-design.md`](../../../dev-docs/investigations/archive-writing-design.md)
until an OpenSpec change for writing adds it.

#### Scenario: backend ABC matrix

| Case | Expected |
| --- | --- |
| `SingleFileBackend.MAGIC` has gzip and bzip2 signatures | Detector resolves `GZ` vs `BZ2`; both are served by one backend |

### Requirement: Optional dependencies degrade gracefully

The system SHALL degrade missing optional components to NONE or PARTIAL support
rather than import crashes. Opening a format or reading a member that needs a
missing component SHALL raise an error naming the package/tool and install
command from the same metadata exposed by `format_availability()`.

| Missing component kind | Support | Later error |
| --- | --- | --- |
| Single-codec format backend/codec missing (`.zst` without zstd backend before 3.14, `.lz4` without `lz4`) | NONE | `PackageNotInstalledError` at open with hint, except a non-seekable source for a format that needs seek, which gets `StreamNotSeekableError` (`access-mode-and-cost`) |
| Multi-codec container missing optional member codec/tool | PARTIAL | Opens; a member read, or the listing of an archive whose payload needs the missing codec (deb, RPM, SquashFS, makeself), raises `PackageNotInstalledError` or a documented missing-tool error |
| 7z writing (not yet implemented) | Read support unaffected | Write raises `UnsupportedFeatureError` |

#### Scenario: graceful degradation matrix

| Case | Expected |
| --- | --- |
| `.zst` source opened with no zstd backend (before 3.14) | `PackageNotInstalledError` names `backports.zstd` and `pip install archivey[recommended]`; no `ImportError` |
| `list_supported_formats()` with no optional package | Native 7z/RAR and satisfied formats present; formats whose only backend or codec is missing absent |

### Requirement: Codec availability and install hints come from descriptors

The system SHALL derive compositional support and missing-component install hints
from codec descriptor `requirement` fields. The separate `_CODEC_REQUIREMENT`
table SHALL not exist. FULL/PARTIAL/NONE results MUST remain unchanged by this
refactor.

#### Scenario: codec requirement matrix

| Case | Expected |
| --- | --- |
| Single-codec format's backend is missing | `format_availability()` reports NONE with descriptor-sourced install hint |
| ZIP / 7z / `tar.<codec>` availability is queried with missing optional codecs | Support level and missing list match the previous behavior, computed from descriptors |

### Requirement: Format support is tri-state and compositional

The system SHALL report readability as FULL, PARTIAL, or NONE:

```python
class FormatSupport(Enum):
    FULL = "full"
    PARTIAL = "partial"
    NONE = "none"

@dataclass(frozen=True)
class MissingComponent:
    name: str
    install_hint: str
    unlocks: tuple[str, ...]
    reason: str = ""

    @property
    def advice(self) -> str: ...

@dataclass(frozen=True)
class FormatAvailability:
    format: ArchiveFormat
    support: FormatSupport
    missing: tuple[MissingComponent, ...]
    required_source: StreamCapability = StreamCapability.SEEKABLE
    faster_with: tuple[MissingComponent, ...] = ()

def format_availability(
    format: ArchiveFormat,
    *,
    check_programs: bool = True,
    config: ArchiveyConfig | None = None,
) -> FormatAvailability: ...
def list_supported_formats(
    *, config: ArchiveyConfig | None = None
) -> list[ArchiveFormat]: ...
def list_known_formats() -> list[ArchiveFormat]: ...
def list_known_libraries() -> list[OptionalLibrary]: ...
```

Support SHALL be computed across the format backend and codecs/tools:

- NONE when the format backend is unavailable, or a single-codec format's only
  codec/backend is unavailable.
- FULL for an available multi-codec container only when every optional codec/tool
  it can use is present.
- PARTIAL for available multi-codec containers with missing optional codecs/tools.
- ZIP follows the same rule: FULL with every optional member-codec package (Deflate64,
  Zstd, PPMd, and `archivey-legacy-formats` for Shrink, Reduce, Implode and DCL Implode)
  installed, PARTIAL when any is missing. A package that brings several of a container's
  member codecs is one entry in `missing`, whose `unlocks` names them all.
- The optional member codecs of 7z are PPMd, Deflate64, Zstd, Brotli and LZ4: every
  codec in its method table that needs a package. A test pins the list against that
  table, and ZIP's against its own.
- A package or image format with a compressed payload counts the codecs of its own
  compressor table the same way: zstd for deb and RPM; zstd and LZ4 for SquashFS; zstd,
  LZ4 and bzip3 for makeself. It reads the archives that need no missing package, and an
  archive whose payload needs one raises `PackageNotInstalledError` when it lists or
  reads.
- RAR counts one optional tool: a RARLAB `unrar` or `rar` 6.0 or later on `PATH`, the
  program the default `RarOptions.decompressor` (`AUTO`) uses. Without one RAR is PARTIAL and
  `missing` names `unrar`; it still opens and lists, and stored members read. A usable
  `unar` does not make RAR FULL, because it reads fewer archives than `unrar`. The
  public `format_availability()` finds out by running each candidate once to read its
  banner (cached per binary, as for a member read), and the `unrar` entry's
  `install_hint` is the refusal that probe gives a member read. `reason` is set when the
  package may be installed but archivey does not use it on the running interpreter, and
  `advice` is `reason` when set, otherwise `install_hint`; every report of a missing
  component prints `advice`. `open_archive` and `list_supported_formats()` do not run
  it: a missing tool never makes a format NONE, so they need no answer about tools.
  `RarOptions.decompressor` does not change the answer. `check_programs=False` runs no
  program and counts no tool, for a caller who wants no external program run.
- `cryptography`, which only encrypted members need, SHALL NOT lower support.
- By-design unsupported features such as unknown 7z method IDs SHALL
  not lower support; members using them raise `UnsupportedFeatureError`.

Without `config` the answer SHALL NOT depend on `ArchiveyConfig`. With `config`, two of
its fields change it, and no other:

- `config.formats.exclude_libraries`: an excluded package counts as absent (see
  `packaging-and-extras`, *An excluded optional library reads as not installed*).
- `config.formats.replace`: for a replaced container the answer is for the
  replacement's backend, not the built-in's. The replacement's `requires` count as a
  registered plugin's do, so a missing one makes the format NONE, and the open raises
  `PackageNotInstalledError` before the plugin's `open` runs. (A replacement whose
  `requires` holds an excluded package is refused when the policy is built; see
  `packaging-and-extras`.) The `cryptography` rule above is about the built-in readers,
  where only encrypted members need it; a replacement that lists it in `requires`
  reads nothing without it.

The policy's `only`, `exclude` and `plugins` SHALL NOT change the answer;
`config.formats.allows(fmt)` answers whether a format may open.

`list_supported_formats()` SHALL return FULL plus PARTIAL formats; with `config`, the
formats that are FULL or PARTIAL under that config. It SHALL NOT filter by
`config.formats.allows()`. `list_known_formats()` SHALL return every known format
including NONE. `list_known_libraries()` SHALL return the packages archivey and the
registered plugins may decode with, installed or not (`packaging-and-extras`, *An
excluded optional library reads as not installed*).

`format_availability()` SHALL answer only for an `ArchiveFormat`. Any other argument —
a `StreamFormat`, `None`, or a value of an unrelated type — SHALL raise
`ArchiveyUsageError` per the boundary rule below, and MUST NOT produce a
`FormatAvailability`: returning one would put a value in its `format` field that
violates the type declared above, and a fabricated `NONE` with an empty `missing` is
indistinguishable from a legitimate unsupported verdict. The refusal SHALL key on the
argument's **type**, never on the shape of the verdict: `ArchiveFormat.UNKNOWN` answers
`NONE` with an empty `missing`, and that is a real answer.

`required_source` SHALL report **the weakest source shape the format can be read
from**, so that the split between formats readable from a pipe and formats that must
seek is queryable as data rather than discovered by catching
`StreamNotSeekableError`. It SHALL be derived from the backend's
`SUPPORTS_STREAMING_NON_SEEKABLE` declaration — the same fact `open_archive()`
enforces — and MUST NOT be declared separately per backend:

| `SUPPORTS_STREAMING_NON_SEEKABLE` | `required_source` | Formats |
| --- | --- | --- |
| `True` | `StreamCapability.FORWARD_ONLY` | TAR and its compressed combos, ZIP, RAR, the single-file compressors |
| `False` | `StreamCapability.SEEKABLE` | ISO, 7z, DMG, directory |

`required_source` SHALL be reported independently of `support`: a format whose
optional dependency is missing still answers the source-shape question. For a format
with no registered backend at all, `required_source` SHALL be `SEEKABLE` — the
conservative answer.

#### Scenario: format support matrix

| Case | Expected |
| --- | --- |
| 7z availability without the optional 7z packages | PARTIAL; missing names each absent package and `[recommended]`; LZMA2/bzip2/copy members still read |
| ZSTD availability before Python 3.14 without zstd backend | NONE with `backports.zstd` / `pip install archivey[recommended]` hint |
| GZIP availability | FULL; no missing components |
| 7z with the optional 7z packages installed | FULL even though an unknown method ID still raises `UnsupportedFeatureError` |
| 7z without `lz4` | PARTIAL; `missing` names `lz4` |
| deb, RPM, SquashFS or makeself without a zstd package | PARTIAL; `missing` names it |
| RAR with no usable RARLAB `unrar` or `rar` on `PATH` | PARTIAL; `missing` names `unrar` with the probe's refusal as its hint (a too-old binary is named with its version); RAR is in `list_supported_formats()` |
| `format_availability(RAR, check_programs=False)` | No program runs; FULL when no codec is missing |
| RAR with a usable RARLAB `unrar` on `PATH` | FULL; no missing components |
| ZIP with every optional member codec installed | FULL; no missing components |
| ZIP missing deflate64 and/or zstd packages | PARTIAL; missing names absent codec packages; stored/deflate members still list/read |
| ZIP without `archivey-legacy-formats` | PARTIAL; `missing` holds one entry for it, whose `unlocks` names `shrink`, `implode`, `reduce` and `dcl_implode` |
| `format_availability(StreamFormat.ZSTD)` | `ArchiveyUsageError`; no `FormatAvailability` returned |
| `format_availability(ArchiveFormat.UNKNOWN)` | `NONE` with an empty `missing` — a hintless NONE is an answer, not a fabrication |

#### Scenario: required source matrix

| Case | Expected |
| --- | --- |
| `format_availability(TAR).required_source` | `FORWARD_ONLY` |
| `format_availability(TAR_GZ).required_source` | `FORWARD_ONLY` |
| `format_availability(GZ).required_source` | `FORWARD_ONLY` |
| `format_availability(DMG).required_source` | `SEEKABLE` — the run table is at the end of the image and the filesystem metadata can be anywhere in it |
| `format_availability(ZIP).required_source` | `FORWARD_ONLY` — `pipe=True` reads a ZIP forward over its local headers |
| `format_availability(RAR).required_source` | `FORWARD_ONLY` — `pipe=True` reads a single-volume RAR forward with RARLAB `unrar` 7.00 or later; without it the open raises `StreamNotSeekableError` naming the fix |
| `format_availability(ISO \| SEVEN_Z \| FOLDER).required_source` | `SEEKABLE` |
| ISO with `archivey-disk-images` installed and every other optional package absent | `support=FULL` **and** `required_source=SEEKABLE`: the package needs no other one |
| ISO without `archivey-disk-images` | `support=NONE`, `missing` names the package, and `required_source=SEEKABLE` all the same |
| `required_source <= reader.cost.stream_capability` for a format opened successfully from that source | `True` for every format/source pair the library accepts |

#### Scenario: Speed-up packages are reported apart from missing ones

`faster_with` SHALL list the optional packages that are not installed and would only
make reading the format faster: archivey reads the same data without them. They never
change `support` and never appear in `missing`. A package is listed once, with the
policy's or the interpreter's `reason` when `config.formats` turns it off or archivey
does not use it there. A package that `config` would not use even when installed (an
accelerator set to `OFF`, or rapidgzip under `process_isolation=NONE`) is left out. The
member and payload codecs of ZIP, 7z, SquashFS, XAR, PKG, RPM, DEB and makeself count. A
format whose `support` is NONE lists none.

| Case | `faster_with` |
| --- | --- |
| `.lzo`, SquashFS without compress-utils | compress-utils (LZO1X decodes in Python) |
| `.sz` without compress-utils or cramjam, and without google-crc32c or crc32c | compress-utils and google-crc32c |
| gzip, zlib, bzip2, a TAR in one of them, ZIP or 7z without rapidgzip | rapidgzip (no parallel decoding) |
| `exclude_libraries={"rapidgzip"}` with rapidgzip installed, for gzip | rapidgzip, with the policy's reason |
| gzip with `use_rapidgzip=OFF`, or any with `process_isolation=NONE`, rapidgzip absent | empty |
| XAR, PKG, RPM, DEB or makeself without rapidgzip | rapidgzip (members or payload in gzip, zlib or bzip2) |
| xz, TAR, or every package installed | empty |

#### Scenario: The supported list does not filter by the format policy

- **WHEN** a caller asks `list_supported_formats(config=cfg)` with
  `cfg.formats == FormatPolicy(only={ContainerFormat.ZIP})` and 7z readable
- **THEN** the list holds `ArchiveFormat.SEVEN_Z`
- **AND** `cfg.formats.allows(ArchiveFormat.SEVEN_Z)` is false

#### Scenario: Availability answers for the replacement

- **WHEN** a caller asks `format_availability(ArchiveFormat.ZIP, config=cfg)` with
  `cfg.formats == FormatPolicy(replace={ContainerFormat.ZIP: P})`,
  `P.requires == ("acme_zipcrypt",)` and `acme_zipcrypt` not installed
- **THEN** the answer is NONE and its `missing` names `acme_zipcrypt`
- **AND** opening a ZIP file with `cfg` raises `PackageNotInstalledError`, and `P.open`
  is not called

### Requirement: A format argument outside its declared type is a usage error

Four public functions take a format argument. Each SHALL accept a value of the types
its own signature declares, **or that format spelled as a string**, and SHALL reject
anything else with `ArchiveyUsageError` — which sits outside `ArchiveyError`
(`error-handling`), so `except ArchiveyError` cannot swallow a caller bug — **before**
resolving, peeking or reading the source:

| Call | Accepts | Anything else |
| --- | --- | --- |
| `format_availability(format)` | `ArchiveFormat`, its spelling | `ArchiveyUsageError` |
| `open_archive(source, format=…)` | `ArchiveFormat`, its spelling, `None` (auto-detect) | `ArchiveyUsageError` |
| `open_stream(source, format=…)` | `StreamFormat`, raw-stream or compressed-tar `ArchiveFormat`, either spelling, `None` | `ArchiveyUsageError` |

`open_stream`'s wider argument is by design, not an inconsistency to remove: a raw
compressed stream has no container, so the codec alone identifies it. A compressed-tar
`ArchiveFormat` (`TAR_GZ`, `(TAR, LZIP)`, …) is accepted too: `open_stream` decodes its
outer codec and returns the tar bytes (`compressed-streams`). Only the compressed tars
with a named constant (`TAR_GZ`, `TAR_BZ2`, `TAR_XZ`, `TAR_ZST`, `TAR_LZ4`) have a
string spelling; the three unnamed pairs — `(TAR, LZIP)`, `(TAR, ZLIB)`,
`(TAR, BROTLI)` — have none, because the spellings are built from the named-format
table, so they are passed as the `ArchiveFormat` object. Any other container
`ArchiveFormat`, an uncompressed `TAR` included, remains a usage error, because it has
no compression layer for `open_stream` to remove.

An `ArchiveFormat` is a `(container, stream)` pair rather than an `Enum`, so it has no
`value` to spell. Its spellings SHALL be its **file extension** (`"zip"`, `"tar.gz"`)
and its **attribute name** (`"TAR_GZ"`), both derived from the existing tables so a
format added later is spellable without a second edit. `DIRECTORY` and `UNKNOWN` have
no extension, so the name alone spells those. The name of a constant whose format moved
to a package of its own (`"BROTLI"`) is a spelling for as long as the constant works,
with the constant's `DeprecationWarning`, and a format that registers under it is
refused; `TAR_LZ4` keeps both spellings, without one.
Case is ignored and `-` and `_` are interchangeable, matching the boundary rule in
`error-handling`. No two formats may share a spelling, and the test suite SHALL fail if
a new format introduces a collision.

`open_stream` SHALL resolve a string against `ArchiveFormat` before `StreamFormat`. The
spellings the two types share name the same format at two levels, so the order picks a
representation rather than a meaning — and picks the one `open_archive` would.

A `StreamFormat` **object** passed where an `ArchiveFormat` is required SHALL still be
refused rather than widened: accepting `"gz"` as a spelling does not make the codec
half a valid pair.

A `ContainerFormat` **object** SHALL be refused on the same grounds, and for a reason
that needs stating because it is easy to get wrong: both component enums mix in `str`,
so every member passes an `isinstance(value, str)` test and its value is exactly a
spelling the coercion table keys on. The wrong-type check therefore SHALL run before
the spelling lookup. Otherwise `format=ContainerFormat.TAR` is completed into
`ArchiveFormat.TAR` and a healthy `.tar.gz` is read as an uncompressed tar, reporting a
caller's mistake as damaged input.

The rejection SHALL be a refusal, never a substitute answer: the call MUST NOT fall
back to auto-detection, return a fabricated record, or let an internal `AttributeError`
reach the caller.

The message SHALL name **what was passed** and **what was expected**. For a
`StreamFormat` passed where an `ArchiveFormat` was required — the likeliest mistake,
since `open_stream` accepts one — it SHALL also name the predefined `ArchiveFormat`
pairs built on that codec, so one message ends the mistake:

```
format_availability() takes an ArchiveFormat, but got StreamFormat.ZSTD. A StreamFormat
is only the codec half of an ArchiveFormat's (container, stream) pair, so pass the pair
instead: ArchiveFormat.ZST (a raw .zst stream) or ArchiveFormat.TAR_ZST (a tar
compressed with it).
```

Those names SHALL be derived from the predefined `ArchiveFormat` instances rather than
a separate table, so a codec added later is named here without a second edit.

#### Scenario: wrong-typed format argument matrix

| Case | Expected |
| --- | --- |
| `format_availability(StreamFormat.ZSTD)` | `ArchiveyUsageError` naming `StreamFormat.ZSTD`, `ArchiveFormat.ZST` and `ArchiveFormat.TAR_ZST` |
| `format_availability(None)` | `ArchiveyUsageError` — the query has no auto-detect form |
| `open_archive("a.tar.gz", format=ContainerFormat.TAR)` | `ArchiveyUsageError` naming `ContainerFormat.TAR` and the pairs built on it, never a `TruncatedError` |
| `open_archive(path, format=StreamFormat.ZSTD)` | `ArchiveyUsageError`, not `AttributeError: 'StreamFormat' object has no attribute 'container'` |
| `open_stream(src, format=object())` | `ArchiveyUsageError`; the source is not read and detection does not run |
| `open_stream(src, format=StreamFormat.GZIP \| ArchiveFormat.GZ \| None)` | Opens as before |
| `open_stream(src, format=ArchiveFormat.TAR_GZ)` | Opens the gzip layer; returns the tar bytes |
| `open_stream(src, format=ArchiveFormat.TAR \| ArchiveFormat.ZIP)` | `ArchiveyUsageError` |
| `open_archive(path, format=ArchiveFormat.ZIP \| None)` | Opens as before |
| `open_archive(src, format=…)` with an `UNKNOWN` container (`ArchiveFormat.UNKNOWN`, `"unknown"`, or an unnamed pair such as `(UNKNOWN, GZIP)`) | `ArchiveyUsageError` before the source is read; `format_availability(ArchiveFormat.UNKNOWN)` still answers `NONE` |
| `open_stream(src, format=…)` with an `UNKNOWN` container (`ArchiveFormat.UNKNOWN`, `"unknown"`, or an unnamed pair such as `(UNKNOWN, GZIP)`) | `ArchiveyUsageError` before the source is read, also for a missing path or a directory; it does not call it a container format or point to `open_archive`, which refuses it too |
| `except ArchiveyError` around any of the refusals | Does not catch it |

#### Scenario: format spelled as a string

| Case | Expected |
| --- | --- |
| `open_archive(path, format="zip")` | Opens as `ArchiveFormat.ZIP` |
| `format_availability("zip")` | Same record as `format_availability(ArchiveFormat.ZIP)` |
| Every format, by its name and by its file extension, in any case | Resolves to that format |
| `open_stream(src, format="gz")` | `ArchiveFormat.GZ` — what `open_archive` would resolve it to |
| `open_stream(src, format="gzip")` | `StreamFormat.GZIP` — no `ArchiveFormat` spells it |
| `open_archive(path, format="not-a-format")` | `ArchiveyUsageError` naming the accepted spellings |
| Two formats sharing a normalized spelling | Test suite fails |

### Requirement: The caller's format policy decides whether a detected format opens

`ArchiveyConfig.formats` SHALL hold a `FormatPolicy`. After detection, or after an
explicit `format=`, `open_archive` and `open_stream` SHALL refuse a format the policy
does not allow, with `UnsupportedFeatureError` whose `source_format` is that format and
whose message names the policy entry that would allow it. The policy SHALL NOT change
which built-in format detection reports (see `format-detection` for plugin formats).

#### Scenario: A compression missing from an allow-list is refused

- **WHEN** a caller opens a gzip-compressed TAR with
  `FormatPolicy(only={ContainerFormat.TAR})`
- **THEN** the open raises `UnsupportedFeatureError` that names `StreamFormat.GZIP`
- **AND** `detect_format` on the same file still reports `ArchiveFormat.TAR_GZ`

### Requirement: The format policy reaches nested decodes only through plugins, libraries and methods

The container and stream format entries of `FormatPolicy.only` and
`FormatPolicy.exclude` SHALL check only the format of the file the call opens (a
`CompressionAlgorithm` entry is a member method: see *A method the format policy
excludes is not decoded*). A stream format there is the compression around that whole file, not
a codec: a member's compression, or a compression stream a reader decodes inside its
archive (`ReaderContext.decompress`, `ForwardStream.decompress`), SHALL NOT be refused
by them. `FormatPolicy.providers` and `FormatPolicy.exclude_libraries` SHALL hold for
every decode in the call. A `ReaderContext.decompress` or `ForwardStream.decompress`
call for a stream format whose provider is barred SHALL raise `UnsupportedFeatureError`
that names `providers=`, before the codec's code runs, and so SHALL a
`ReaderContext.open_nested` call whose format has a barred provider's container or
stream, before the inner reader runs. A package `exclude_libraries` names SHALL read as
not installed for a nested decode as for the outer file (`packaging-and-extras`, *An
excluded optional library reads as not installed*).

#### Scenario: A barred provider's codec inside an archive is refused

- **WHEN** a caller opens a ZIP with
  `FormatPolicy(providers={"archivey"}, replace={ContainerFormat.ZIP: P})` and `P`
  returns a member through `ReaderContext.decompress` with a registered plugin codec's
  `StreamFormat`
- **THEN** reading the member raises `UnsupportedFeatureError` that names `providers=`
- **AND** that codec's decoder is not created

#### Scenario: A barred provider's format nested inside an archive is refused

- **WHEN** a reader's walk calls `ReaderContext.open_nested` with an `ArchiveFormat`
  whose container is a registered plugin's, under `FormatPolicy(providers={"archivey"})`
- **THEN** the walk raises `UnsupportedFeatureError` that names `providers=`
- **AND** that format's reader is not created

### Requirement: A method the format policy excludes is not decoded

`FormatPolicy.exclude` SHALL accept `CompressionAlgorithm` members, except `STORED` and
`UNKNOWN`, which SHALL be refused as a usage error; `FormatPolicy.only` SHALL refuse
them as a usage error. Such an entry SHALL refuse a file whose whole-file compression
decodes with that method (gzip and zlib with DEFLATE, bzip2 with BZIP2, xz with XZ,
LZMA Alone and lzip with LZMA, zstd with ZSTD, LZ4 and mozLz4 with LZ4, Brotli with
BROTLI, lzop with LZO, Snappy with SNAPPY), as the stream format's own entry does. Every
xz stream holds LZMA2 data, so an LZMA2 entry SHALL refuse everything an XZ entry
refuses: an xz file, an xz stream format, and a member whose `compression` chain lists
XZ. An XZ entry SHALL NOT refuse LZMA2 data outside an xz stream, such as a 7z LZMA2
member. A `ReaderContext.decompress` or `ForwardStream.decompress` call for the method
or for such a stream format, a `ReaderContext.open_nested` call for a format with such a
stream format, and a built-in reader's own decode of its blocks with the method (the
SquashFS LZ4 decoder) SHALL raise `UnsupportedFeatureError` before the codec runs, so a
format that compresses data inside itself without listing the method on its members
(`.deb`, RPM, SquashFS, makeself) is refused when it opens. The filters an xz block runs
ahead of LZMA2 are named in its block header, not in a member's `compression`: a block
whose header declares a filter an entry names (Delta as DELTA; x86, PowerPC, IA-64, ARM,
ARM-Thumb, SPARC, ARM64 and RISC-V as BCJ) SHALL raise `UnsupportedFeatureError` that
names the method before liblzma is given the whole header, wherever the xz stream is
decoded (a file, a member, a nested payload, a SquashFS block, a resume from the
stream's index, the detection probe). The blocks before it SHALL still decode, and an xz
stream none of whose blocks declares such a filter SHALL NOT be refused. A block header
that liblzma refuses on its own (a CRC32 mismatch, reserved flags, a field that does not
parse) SHALL raise the error it raises without the entry. A member
whose `compression` chain lists an excluded method SHALL still be listed; opening,
reading or extracting it SHALL raise `UnsupportedFeatureError` that names the method
and `exclude=`, before the member's decoder is created, on every path that hands out
member data: `open()`, `read()`, a `stream_members()` pass (where the yielded stream
raises on its first read, and a member the caller skips raises nothing), extraction,
and a forward pass over a source that cannot seek, which skips the member's data
without decoding it. A symbolic link whose target is stored as such data SHALL be
listed without a target and reported with `SYMLINK_TARGET_UNAVAILABLE`, reason
`target_data_unsupported`.

`FormatPolicy.COMMON` SHALL be `FormatPolicy(only={ZIP, TAR, RAR, SEVEN_Z, RAW_STREAM,
GZIP, BZIP2, XZ, ZSTD}, exclude={SHRINK, IMPLODE, REDUCE, DCL_IMPLODE},
providers={"archivey"})`. A change to its entries is a user-visible change.
`dataclasses.replace(FormatPolicy.COMMON, only=...)` SHALL keep every other setting.

#### Scenario: An imploded ZIP member is refused before it decodes

- **WHEN** a caller opens a ZIP holding an Implode member and a stored member with
  `FormatPolicy(exclude={CompressionAlgorithm.IMPLODE})`
- **THEN** `members()` lists both
- **AND** reading the Implode member raises `UnsupportedFeatureError` and no Implode
  decoder is created
- **AND** the stored member reads

#### Scenario: A method entry refuses a file compressed with it

- **WHEN** a caller opens a `.tar.xz` file with `FormatPolicy(exclude={CompressionAlgorithm.XZ})`
- **THEN** the open raises `UnsupportedFeatureError` that names `CompressionAlgorithm.XZ`

#### Scenario: An LZMA2 entry refuses an xz file

- **WHEN** a caller opens a `.xz` or `.tar.xz` file with
  `FormatPolicy(exclude={CompressionAlgorithm.LZMA2})`
- **THEN** the open raises `UnsupportedFeatureError` that names
  `CompressionAlgorithm.LZMA2`
- **AND** a ZIP member compressed with xz is listed, and reading it raises
  `UnsupportedFeatureError`

#### Scenario: A BCJ entry refuses an xz block that runs the filter

- **WHEN** a caller reads a `.xz` file whose second block declares the x86 BCJ filter
  with `FormatPolicy(exclude={CompressionAlgorithm.BCJ})`
- **THEN** the first block's bytes read
- **AND** the read then raises `UnsupportedFeatureError` that names
  `CompressionAlgorithm.BCJ`, and no BCJ decoder runs
- **AND** a `.xz` file whose blocks declare no BCJ filter reads in full

### Requirement: The format policy lists whose code may run

`FormatPolicy(providers=)` SHALL take the distribution names whose formats and codecs
may run in the call, or `None` (the default) for any, compared in the normalized form of
PEP 503. `"archivey"` is the provider of every built-in format and codec; a set without
it, a bare string, and a value that is not a distribution name SHALL be refused with
`ArchiveyUsageError`. A format or codec registered without a `provider=` SHALL be barred
by every value but `None`. A barred provider's code SHALL NOT run in the call: not in
detection (`format-detection`, *Magic-first detection*), not for the outer file and not
inside an archive. `FormatPolicy(plugins=)` SHALL be a deprecated spelling, with a
`DeprecationWarning`: `False` for `providers={"archivey"}`, `True` for `None`; given
with a different `providers=` it SHALL be refused. In
`dataclasses.replace(policy, plugins=...)` the new value SHALL win over the providers the
policy holds, which it keeps when they already mean that value.

#### Scenario: providers

| Policy, with a format from `other-dist` and one registered with no provider | Expected |
| --- | --- |
| `FormatPolicy()` | both open |
| `providers={"archivey", "Other_Dist"}` | the first opens; the second is refused, "registered with no provider=" |
| `providers={"archivey"}`, or `FormatPolicy.COMMON` | neither opens, and neither is detected |
| `providers={"other-dist"}` | `ArchiveyUsageError` |
| `plugins=False` | equal to `providers={"archivey"}`, with a `DeprecationWarning` |

### Requirement: A replacement plugin reads a built-in container

A `FormatPolicy(replace={container: plugin})` SHALL open that built-in container with
the plugin's reader. Detection SHALL stay the built-in's, `reader.format` SHALL be the
built-in format, and `format_info.provider` SHALL stay `"archivey"`. `providers=` SHALL
NOT bar the replacement: the caller named it.

A replaceable format that a package of its own reads (`format-manifest`, a hinted format)
is the exception to the last two: `format_info.provider` SHALL be that package's name,
and `providers=` SHALL have to list it.

The replacement SHALL NOT be given a multi-volume set or an archive found behind an SFX
stub; each SHALL raise `UnsupportedFeatureError` that names the replacement. A read-once
source SHALL raise `StreamNotSeekableError`, as it does for any indexed plugin. A raw CD
sector image detected as ISO SHALL be refused, including the layouts the built-in reader
reads: only the built-in reader strips the sectors. Each
refusal SHALL come before the plugin's `open` runs.

#### Scenario: A ZIP opens with the replacement

- **WHEN** a caller opens a ZIP file with `FormatPolicy(replace={ContainerFormat.ZIP: P})`
- **THEN** `P.open` reads it and `reader.format` is `ArchiveFormat.ZIP`

#### Scenario: A replacement is not given a volume set

- **WHEN** a caller opens the first part of a multi-volume ZIP set with
  `FormatPolicy(replace={ContainerFormat.ZIP: P})`
- **THEN** the open raises `UnsupportedFeatureError` that names `P`
- **AND** `P.open` is not called

### Requirement: A reader lists the backends it ran

`ForwardArchiveReader.backends_used` SHALL return a tuple of `BackendUse(kind, name,
used_for, path)`, in the order each was first used, without repeats. It is
experimental.

- The format reader SHALL come first: `("reader", "archivey", <format>)` for a reader
  archivey ships, including one built on the plugin interface (ISO, LHA), and
  `("reader", "module.QualName", <format>)` for a plugin, a `replace=` one and one of
  archivey's own packages included. The packages a handler reads with
  (`OPTIONAL_DEPENDENCY`, a plugin's `requires`) SHALL follow as `"library"` entries.
- An optional package SHALL be listed as `("library", <import name>, <what>)` once it
  decodes: a codec's package (the zstd module in use, `pyppmd`, `lz4`, `brotli`, …),
  the rapidgzip accelerator when a child decodes, `compress_utils` when chosen (a
  build without the algorithm, LZO1X or Snappy, is never chosen),
  SquashFS's `lz4.block`, and `cryptography` once a reader decrypts AES with it.
- A plugin codec SHALL be listed as `("codec", "module.QualName", <stream>)`, followed
  by one `("library", <module>, <stream>)` entry per module its `requires` names, as a
  format plugin's are.
- An archive a plugin reads through `ReaderContext.open_nested` SHALL add what its
  reader ran to the outer reader's list: its own `("reader", "archivey", <format>)`
  entry, then its packages and programs.
- An external program SHALL be listed as `("program", "unrar" | "unar", "RAR",
  <absolute path>)` when it is spawned for a read.
- A standard-library codec SHALL NOT be listed, except zstd, which SHALL name the module
  in use (`compression.zstd` on Python 3.14 and later, `backports.zstd` before). Nothing
  a detection probe decoded SHALL be listed, even when a recorder reaches the probe.

#### Scenario: backends_used

| Case | Expected |
| --- | --- |
| Deflate ZIP read | `(BackendUse("reader", "archivey", "ZIP"),)` |
| `.zst` file read | reader, then `("library", <zstd module>, "zstd")` |
| `.gz` read under `use_rapidgzip="on"` | includes `("library", "rapidgzip", "gzip")`; under `"off"`, only the reader |
| Stored encrypted RAR member read | includes `("library", "cryptography", "AES decryption")` |
| Member read through `unrar` | includes `("program", "unrar", "RAR", <path>)` |
| ZIP under `replace={C.ZIP: Plugin}` | `("reader", "<module>.Plugin", "ZIP")` |
| AES ZIP member read from a non-seekable source | includes `("library", "cryptography", "AES decryption")` |
| Plugin reading a nested `.tar.zst` | the plugin, then the inner `("reader", "archivey", <format>)` and the zstd module |
| Plugin codec with `requires=("json",)` | `("codec", "<module>.Handler", <stream>)`, then `("library", "json", <stream>)` |
