# Format Manifest

## Purpose

Core describes every format it reads as data: one entry per format in a table inside
`archivey`, in the shape a plugin package's manifest will have. The registry and
detection read the entries without importing the readers, so `import archivey` loads
no reader and a format's reader loads when that format is first needed. The plan is
`openspec/changes/plugin-platform` (design.md §1, §3 and §4).

## Related specs

| Spec | Relationship |
| --- | --- |
| `backend-registry` | Registers core's backends from the table on its first use |
| `format-detection` | Reads signatures, extensions, trailers and refinements from the entries |
| `format-plugins` | The handler declarations an entry repeats as data |

## Requirements

### Requirement: Core's formats are entries in one table

Core SHALL list every format it reads as an entry in one table inside `archivey`
(`internal/format_table.py`). An entry for a reader written against `archivey.formats`
SHALL name its handler by dotted path and SHALL repeat, as data, what the handler
declares as class attributes: the format, its extensions, its signatures at a fixed
offset, the dotted path of its content probe, whether it takes a password, what it
requires and the install hint, whether it reads in one pass, whether it decodes names
in an encoding, and for an indexed handler the reason it cannot read a forward-only
source.

The entry SHALL also carry what a handler cannot declare yet, which only the entry
holds: its trailers and the formats they preempt, a refinement of another format (by a
check's dotted path), a check to run before open, whether its signature may sit behind
a self-extracting stub (with the stub-hit validator, and whether its reader scans the
stub itself), and whether its reader searches past damage in salvage mode. A reader
written against `BaseArchiveReader` SHALL be named by the dotted path of its backend
class until it becomes a handler.

A test SHALL hold every field the entry repeats from its handler equal to the handler's
declaration, and SHALL import every dotted path the table names.

#### Scenario: table and handler agree

| Case | Expected |
| --- | --- |
| An entry's extensions, magic, `sequential`, `uses_encoding` or `non_seekable_reason` differ from its handler's | `tests/test_format_table.py` fails |
| An entry names a probe, refinement check, stub validator or pre-open check that does not import | `tests/test_format_table.py` fails |

### Requirement: The registry is built from the table on its first use

`import archivey` SHALL import no reader module. The registry SHALL register core's
whole table on its first use (an open, `detect_format()`, `format_availability()`,
`list_supported_formats()`), once per process, from every thread at once without
listing part of the table. A registration that fails or is interrupted SHALL leave the
registry as it was, so that the next use registers again from the start.

A format whose reader is written against `archivey.formats` SHALL be registered from its
entry alone. Its handler module SHALL be imported on the first open of the format, or
earlier when detection first calls its content probe, refinement check or stub
validator. A content probe whose module fails to import SHALL count as no match and
log a warning that names the probe; a refinement check or stub validator whose module
fails to import SHALL raise.

#### Scenario: what loads when

| Case | Expected |
| --- | --- |
| `import archivey` | No module that core's table names is imported (no reader module) |
| First use of the registry | Only the `BaseArchiveReader` modules are imported |
| Opening an ISO in a fresh process | The package's ISO module is the only handler module imported |
| A ZIP, a `.tar.gz` or a file that is no archive, opened in a fresh process | No handler module is imported |
| Eight threads use the registry first at the same time | Each sees all of core's formats |
| Ctrl-C during the first registration | The next use registers the whole table |
| A fork while another thread registers | The child registers, and does not deadlock |

### Requirement: Installed packages join the registry on its first use

After core's table, the registry's first use SHALL register the formats, codecs
(`[[codec]]`) and methods (`[[method]]`) of every package found, in the order of their
names, from their manifests alone. The rules here for a format hold for a codec, whose
name is a `StreamFormat`, too. `import archivey` SHALL
look for none.

No module of a package SHALL be imported in a call whose `FormatPolicy` bars the package
(`providers=`) or, for a probe, a library its entry requires. An allowed package's probe
MAY run for a format that `only=` or `exclude=` then refuses.

A plugin SHALL add and never take over:

- a format whose name, `format=` spelling or exact signature core or an earlier package
  has SHALL be refused, and the package's other formats kept;
- an extension that is taken, alone or in a compressed pair of a sequential format,
  SHALL be left out, and the format kept;
- a format MAY refine only an earlier format of the same manifest (`refines`, a check by
  dotted path). A check that raises SHALL count as no and log a warning that names it,
  and the file stays the wider format;
- detection SHALL ask core's signals first, then each package's in the order of
  registration, and a longer signature goes ahead only of the same package's, inside a
  compression stream too.

`ARCHIVEY_PLUGIN_AUTOLOAD=0` and `archivey.formats.disable_autoload()` SHALL turn the
search off for the process. Any value of the variable but an empty one, `1`, `true`,
`yes` and `on` turns it off. With the search off, `archivey.formats.load_provider(name)`
SHALL register one package under the same checks. The registry's first use decides for
the process, and a first use that was interrupted decides nothing.

#### Scenario: which calls run a package's code

| Case | Expected |
| --- | --- |
| `format_availability()`, `list_supported_formats()`, `list_providers()`, or building a `FormatPolicy` that lists its format | None of its modules is imported, nor one its entry requires |
| Any call under `providers={"archivey"}` or `FormatPolicy.COMMON`, in any order with others | None |
| A ZIP opened under the default policy | None |
| Its own format opened under a policy that allows it | The handler's module and its parents |
| A file its codec compresses, detected, opened or read under a policy that allows it | The same: detection reads the start of the data, which may be a TAR |
| Its codec needs a library that is missing or turned off | None; the open names the library |
| A member's method that the package decodes, listed | None |
| A file only its probe identifies, under `exclude=` with that format | The probe's module; the open refuses the format |

### Requirement: A package that cannot be used is named with its reason

`archivey.formats.list_providers()` SHALL list every installed package with an
`archivey.plugins` entry point: its name, version, status, registered formats and
methods, and the problems found. A codec is listed among the formats, as its
`RAW_STREAM` file. `archivey --version -v` SHALL print the list.

A format name in the manifest of a package that is incompatible, refused or left out by
the off switch SHALL stay known. `open_archive(format=)` with it SHALL raise
`PackageNotInstalledError`, and `format_availability()` answer `NONE`, with the package
in `missing` and the reason in its `reason`. A `FormatPolicy` MAY list the name.

#### Scenario: lookups by name

| Case | Expected |
| --- | --- |
| The package needs another API version | Both versions in the error |
| The package is installed and the search is off | The error names `load_provider()`, not an install command |
| Another distribution has the same top-level package | The open is refused, naming it; `list_providers()` says `REFUSED` |
| The handler's module fails to import something, or is not what the manifest says | `PackageNotInstalledError` with the reason |
| The package is in use, and archivey did not take this one of its formats | `PackageNotInstalledError` that says so, with the reason for this format alone and no install command |
| The handler sets something its manifest leaves out (`uses_encoding` without `encoding`, one more extension) | The open is refused, naming the attribute and the key; the manifest MAY say more than the handler |
| A class attribute of the handler has a wrong type, such as `requires = None` | The open is refused with `PackageNotInstalledError`, naming the package |
| The package's module calls `register_format()` for the format too | `ArchiveyUsageError` that names the manifest |
| A file nothing detects, while a package has a format archivey did not take | The detection error names the package and `list_providers()` |
| A name in no manifest | `ArchiveyUsageError` |

### Requirement: A format that has left core stays known

Core SHALL keep a hint table (`format_table.HINTED_FORMATS`): for each format that a
package of its own reads, the same entry data as in core's table, with the name of the
distribution in place of the dotted paths. The table reserves the format's name, its
`format=` spellings, its signatures and its extensions for that distribution, whether
or not it is installed.

Detection SHALL use the table's signatures, trailers, stub scan and extensions as core's
own, under every policy, and SHALL keep them when the package fills the place. So a file
is the same format on every install, and is read by its package or refused. An open
SHALL apply the policy first, then raise `PackageNotInstalledError` with the
distribution's name and what to do.

A codec row (`format_table.CORE_CODECS`) with a `package` is the same for a codec that
has left core: a stream by its name, signatures and extensions, or a method that only
containers use. A member whose method the package decodes SHALL list on every install,
and its read SHALL be refused by the policy or name the package.

The table MAY say that a format refines another of the same distribution. Where the
package's check cannot run (the package is missing, or `providers=` leaves it out), a
name with the narrower format's extension SHALL decide, and any other file is the wider
one, whose refusal names the same package.

A format of the table that has no signature strong enough MAY keep a probe of core's own
(`internal/hint_checks.py`), today the binary CPIO header's. Core SHALL run it where any
probe runs and under every policy, whether the package is installed or not, so the file
is the same format everywhere. The package SHALL name no probe of its own. Such a check
is arithmetic on the bytes detection holds: it decodes nothing and reads nothing.

`salvage` in a manifest, which says that the reader searches past damage, SHALL be
accepted only for a format of the table. The search has no public names, so in any other
package the claim would be false, and the format is refused.

Only the distribution the table names SHALL fill the place, unless the caller chooses a
replacement (`FormatPolicy(replace=)`) for a format the table marks as replaceable. A
signature or an extension that its manifest has and the table does not SHALL be left out
and reported.

#### Scenario: a hinted format

| Case | Expected |
| --- | --- |
| The package is missing | `detect_format()` names the format; `format_availability()` is `NONE`; the open names `pip install <distribution>` |
| The package is missing, and the file is a sequential format inside gzip | The pair, never a plain `.gz` |
| The package is installed and incompatible, unreadable, refused, not loaded, or lacks the format | The open says which, with the package's version. For one that is not loaded it names `load_provider()`, and `install_hint` is empty |
| `providers=` leaves the package out | The format is detected by the table's signatures and extensions; the policy's refusal comes first; no code of the package runs |
| The same, and an allowed plugin codec compresses the file | The pair, refused; never the bare stream |
| `only=` or `exclude=` refuses the format | The format is detected as under any policy, so the package's content probe may run; the policy's refusal comes before its reader is imported |
| The package has a content probe that accepts a stream archivey's own probe recognises (zlib) | archivey's format |
| A policy lists the format or a library it reads with, and the package is missing | Accepted |
| Another distribution claims its name or signature | Refused, installed or not, naming the owner |
| `register_format()` claims its name | Refused, installed or not, naming the owner |
| `register_format()` claims its signature under another name | Accepted; detection still names the hinted format, as it does for a core format's signature |
| `FormatPolicy(replace=)` gives a replaceable format a handler, and the package is missing | The handler reads it; `format_info.provider` is the distribution |
| The same, and `providers=` leaves the distribution out | Refused, as without the replacement |
| Another distribution claims its extension | The extension is left out and the format kept |
| A binary `.cpio`, or an unnamed gzip of one with `always_probe_content`, the package installed, missing or left out | CPIO, alone or inside gzip; without the package, the open names it |
| Another distribution's format says `salvage = true` | Refused; its other formats are kept |
| A macOS `.pkg` and the same file unnamed, the package missing | PKG and XAR; both opens name the same package |
| A codec's package is missing | Its file is recognised, alone or around a TAR; the open names `pip install <distribution>` |
| A method's package is missing | The archive opens and lists; reading the member names `pip install <distribution>` |
| `providers=` leaves out the package of a member's method | The archive lists; reading the member raises `UnsupportedFeatureError` that names `providers=` |
| A distribution lists a `[[method]]` that the table does not keep for it | Refused; its formats and codecs are kept |

### Requirement: A package's manifest is a data file, read without running the package

`internal/discovery.py` SHALL find plugin packages from the `archivey.plugins` entry
points, sorted by normalized distribution name, without loading any entry point. An
entry point's value SHALL name one top-level package, and the package's
`archivey-manifest.toml` SHALL be read as a file of the entry point's own distribution.
Finding packages SHALL import and run nothing of them.

The manifest SHALL state the plugin API it needs, `api = "MAJOR.MINOR"`. archivey
accepts it when its own major is equal and its own minor is not lower. The `api` line
and the names of the formats, codecs and methods SHALL be read for any version; the rest
only for an accepted one, where an unknown key or a value of the wrong shape SHALL make
the manifest unreadable. Every dotted path in a manifest SHALL begin with the manifest's
own package.

Each package SHALL have one outcome, with a reason for every outcome but the first. One
package's fault SHALL NOT change another's outcome, nor raise.

#### Scenario: what finding a package reports

| Case | Expected |
| --- | --- |
| A wheel, a package in a zip file on `sys.path`, or an editable install whose `.pth` file holds directory lines only | `found` |
| Two packages with an entry point expose one top-level name | `refused`, both, also when one manifest is wrong or the caller asks for one package only |
| A package whose metadata has no name | Left out |
| An editable install whose `.pth` file has an `import` line, or a file list without the package | `refused` |
| A list of installed files that does not parse or is not UTF-8 | `unreadable` |
| Another installed package, a plugin or not, whose metadata is damaged | No change |
| No manifest, not TOML, over 1 MiB, or a value of the wrong shape | `unreadable` |
| `api` of another major, or a higher minor | `incompatible`, with both versions and the names of its formats |

### Requirement: A dotted path runs only the code of its own distribution

Before a dotted path of a manifest is imported, archivey SHALL establish that the code
is the distribution's own, and SHALL refuse the path otherwise:

- every part of the path is a file the distribution lists, checked before any part runs;
- no other installed distribution, a plugin or not, exposes the top-level name;
- each part is loaded after its parent, from a spec whose origin is the listed file. That
  same spec SHALL be executed, by the import system, under its lock for the module. A
  dotted name SHALL NOT be given to `importlib.util.find_spec`, which runs the parent.
  An import hook that another thread, or the module being imported, puts in front during
  that import is outside this: its file is refused only after it ran.

An editable install that exposes a name through an import hook lists no directory, so
the second check does not see it. The third one SHALL refuse its files.

A module already in `sys.modules` SHALL be used only when its origin is the listed file.

A codec's `native` that names a module of its own package SHALL reach a decoder child as
that module's listed file, which the child runs without importing the package. The file
MAY be in a ZIP file on `sys.path`.

#### Scenario: whose code runs

| Case | Expected |
| --- | --- |
| Another distribution, which is no plugin, installs the same top-level name | Refused; neither runs |
| A directory of that name comes first on `sys.path` | Refused; neither runs |
| The path names a module the distribution does not list | Refused; the package's initializer does not run |
| The initializer puts another directory in front in its `__path__`, with a module of the same name | Refused; the other module does not run |
| The initializer puts an import hook of its own in front, which finds the module elsewhere, and archivey imports that module | Refused; the other module does not run |
| The same, and the initializer imports that module itself | Refused, after the other module ran |
| The program imported the module itself, from the listed file | That module is used, and nothing runs again |
| `native` names a module of the package that the distribution does not list | Refused, before any decode |
| `native` names a module of a library | The child imports it by name, as for a codec registered in Python |
| Another thread is importing the module | archivey waits for it; the module runs once |
