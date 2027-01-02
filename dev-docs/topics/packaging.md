# What an install contains, and what can be imported

**In one minute.** `pip install archivey` brings no other package. A few extras, named
after what a person wants and not after a format, bring the packages that decode more
or decode faster. A missing package never stops `import archivey`: only the reads that
need it fail, and the error says what to install. What a caller imports from archivey
is public, what is under `archivey.internal` is not. For users, the guide has
[Install](../../docs/install.md), [Configuration](../../docs/opening.md#configuration)
and the [stability policy](../../docs/how-it-is-built.md#versioning-and-stability). Why
the core has no dependencies is [ADR 0011](../decisions/0011-zero-dependency-core.md),
and why each package was chosen is in [`library-analysis.md`](../library-analysis.md).

## Guarantees

A program relies on these when it lists archivey in its requirements, and when it tells
a user what to install.

**Installing**

| Guarantee | Why |
| --- | --- |
| `pip install archivey` installs no other package. What it reads is the first row of [the guide's table](../../docs/install.md#install) | archivey can be added to a project without a second thought ([ADR 0011](../decisions/0011-zero-dependency-core.md)) |
| `[recommended]` holds the packages that add a format, a method or decryption and install on every supported platform but one, and a few that only make reading faster or draw progress bars. The exception is free-threaded Python 3.13, where `cryptography` does not install, so `[recommended]` and `archivey-cli` do not either | One name is enough for most users. If one package fails to install, the whole command fails |
| `[seekable]` is separate, and `[all]` is exactly those two | rapidgzip is a large build that can fail to compile |
| `[bzip3]` is in none of the others | Its package has no wheel for PyPy or free-threaded 3.13, and no source package |
| `[free-threaded]` holds only packages that leave the GIL off when they are imported. It can grow | The others turn the GIL on for the whole process. archivey itself needs none of them to be safe there |
| The names of the extras stay. What is in them may change in any release | A name in someone's requirements file cannot be taken back |
| No extra brings `unrar`, `unar` or fsspec | The first two are not Python packages. Whoever reads remote files already has fsspec, through `s3fs`, `gcsfs` or `adlfs` |
| Python 3.11 or later, on Linux, macOS and Windows | [What is tested where](../../docs/install.md#python-versions-and-platforms) is in the guide |

**When a package is missing**

| Guarantee | Why |
| --- | --- |
| Only a read that cannot give the bytes without the package raises, with `PackageNotInstalledError`. One that is only faster is passed over, unless the config says it must be used (`AcceleratorMode.ON`). The archive is still listed when its listing does not need the package | The rest of the archive is good |
| The error and `format_availability()` give the same advice, which names the extra that brings the package, or the package alone when no extra brings it on this platform or the call turns off archivey-speedups, which the extra brings in its place. It never names the format that is read | Methods are shared: Deflate64 is in ZIP and in 7z. A user should not find two answers |
| A package that is installed but fails to import counts as missing. `format_availability()` does not see that, since it imports nothing; `archivey --version -v` does | A broken wheel must not stop `import archivey` |
| Under PyPy, archivey does not use `lz4`, `pyppmd`, `inflate64` or `rapidgzip`, also when they are installed. The report gives that as the reason, and no install advice | They misread data or crash there. Installing them again would not help |
| `import archivey` and the calls that list formats import no optional package. Each is imported when something is decoded with it: `pyppmd`, `inflate64` and `brotli` only in the process that decodes, and `rapidgzip` never in the caller's | Importing `pyppmd`, `inflate64`, `brotli` or `rapidgzip` turns the GIL back on in a free-threaded build. Having it installed should not be enough for that |

**Turning a package off (`exclude_libraries=`, `only_libraries=`)**

A caller does this to keep a native decoder away from hostile data.

| Guarantee | Why |
| --- | --- |
| A package that is turned off decodes nothing in the call, inside archives too, and everything else is as if it were not installed. The `reason` in the error and in `format_availability(config=)` names the policy | It is a package that the caller does not trust with this file. A user who reads "install pyppmd" with pyppmd installed would look in the wrong place |
| archivey does not import a package that is turned off. It can still be loaded by a call whose config allows it, by the caller's own code, or by a plugin that uses it without saying so, and Python itself may import `compression.zstd` | Importing a package already runs its code |
| Other calls in the process, in any thread, are not affected | The setting is part of the config, not of the process |
| `only_libraries=` turns off everything it does not list, also a package that a later release adds. `set()` allows none. On Python 3.14 that includes `compression.zstd`, the only standard library module that can be turned off | An allowlist must not grow by itself |
| A name that turns nothing off raises `ArchiveyUsageError` before anything is read: a misspelled one, a module inside a package (`lz4.block`), or a standard library module. So does a package in both sets | A typo would leave the package on, and nobody would notice |
| `only_libraries=` also takes an installed package that nothing declares. `exclude_libraries=` refuses it | A plugin may use one without saying so. Excluding it would do nothing, since archivey does not know who uses it |
| A plugin whose `requires` names the package reads nothing in the call, and its code to recognise a file by its content does not run. A policy that turns the package off and names that plugin raises `ArchiveyUsageError` | Its code may import the package. The second policy contradicts itself |

The last limit is a plugin that imports a package without declaring it. It has to ask
`config.formats.allows_library()` itself, as [Adding a
format](../../docs/adding-a-format.md) says.

**Which program reads RAR data**

What is read without a program, and with which options, is in
[`rar.md`](../formats/rar.md).

| Guarantee | Why |
| --- | --- |
| RARLAB's `unrar` is used, or else RARLAB's `rar`, version 6.0 or later, from `PATH`. On Windows, when `PATH` has neither, it is looked for in the `WinRAR` folder in Program Files. Each one found is asked for its version before it is used | They are the only complete decoders. WinRAR's installer does not add itself to `PATH` |
| `unar` 1.10 or later is used when no such program is found, unless `RarOptions(decompressor=)` says `"unrar"` or `"none"`, or when it says `"unar"`. One that fails archivey's check, as some Debian and Ubuntu packages do, counts as missing | It reads fewer archives, and those packages drop files without an error |
| No other program is ever run: not `unrar-free`, `7z`, `7zz` or `bsdtar` | Each fails on archives that RARLAB's program reads. What each does is in [`rar.md`](../formats/rar.md) |
| The program is chosen once for an archive. A read that fails with one is not tried with the other | The result would depend on what else is installed |

**The command and the other packages**

| Guarantee | Why |
| --- | --- |
| The base install has the `archivey` command and `python -m archivey`. `tqdm` adds only the progress bars | The command should not need an extra |
| `archivey-cli` installs `archivey[recommended]` at its own version, fsspec with HTTP support, and what `[bzip3]` and `[seekable]` bring where they have a wheel. It has the commands `archivey` and `archivey-cli`, and no code | `uvx archivey` cannot name a default extra, and `uvx` runs the command that is called like the package |
| `fsspec.filesystem("archivey", …)` works without importing archivey first. Without fsspec, `import archivey.fsspec` raises Python's own `ModuleNotFoundError` | fsspec finds protocols by entry point. A `PackageNotInstalledError` would name an extra, and there is none |

**Formats in packages of archivey's own**

[`plugin-packages.md`](plugin-packages.md) has how archivey finds them. There are five:

| Package | What it reads |
| --- | --- |
| `archivey-package-formats` | RPM, Debian packages, ar, CPIO, XAR, macOS installer packages, pbzx, CAB, makeself |
| `archivey-disk-images` | ISO 9660, UDF and raw CD images, SquashFS |
| `archivey-dmg` | Apple disk images |
| `archivey-legacy-formats` | LHA, ARJ, Zoo, `.Z`, and ZIP's Shrink, Reduce, Implode and DCL Implode methods |
| `archivey-compressors` | LZ4, mozlz4, Brotli, lzop, LZO, bzip3, Snappy |

| Guarantee | Why |
| --- | --- |
| A format that such a package reads needs only the package installed: nothing to import or register. Without it, opening a file of the format raises `PackageNotInstalledError` with the command that installs it. So does a 7z or ZIP member or a SquashFS block whose method a missing package decodes | archivey still recognises the file, so it can say what is missing |
| When the format needs a library too, one command installs both: `pip install archivey-compressors lz4` | The library is in archivey's extras and is no dependency of the package, so `pip install archivey-compressors` alone would not be enough |
| Such a package has archivey's version and is published with it. It needs that minor of archivey (`~=`) and no other package | A user never has to find out which versions go together |
| `[recommended]` and `[free-threaded]` bring it, and so do `[all]` and `archivey-cli`. No extra is named after a package | It is installed alone by its own name |
| `[bzip3]` brings `archivey-compressors` with the library | An extra has to make its format open |
| A package defines what only its formats have: a constant for each format, and a class with the format's keys of `extra` (`archivey_dmg.DmgExtra`) | A third party's package does the same, since archivey cannot hold its names |
| `archivey.types` has no constant for a format that a package reads, nor for a method that only a package decodes: write the package's constant (`archivey_package_formats.RPM`) or the name (`CompressionAlgorithm("lzfse")`). `OptionalLibrary` keeps its constants | An outside plugin's formats work the same way. The old constants warned for one minor release, 0.7 ([DR-12a](../design-rules.md)). archivey's own extras install every library that `OptionalLibrary` names |
| `FormatPolicy(exclude=)` takes such a method by its name (`CompressionAlgorithm("lzfse")`), whether the package is installed or not | A policy reads the same on every install |

**What can be imported**

| Guarantee | Why |
| --- | --- |
| Every public name is in the `__all__` of `archivey` or of one public submodule. All of them are under the stability policy, except the names that it calls experimental | A caller never needs `archivey.internal` |
| A public class or function gives its public module as `__module__`, so a pickled value keeps loading when internal code moves | A pickle stores that path |
| `typing.get_type_hints()` works on every public class and function | Frameworks read the annotations at run time |
| `archivey.__version__` is the version of the installed distribution | It cannot differ from what `pip` shows |

`archivey.terminal` (showing names from an archive safely) and `archivey.paths` (the
names that extraction gives, and `match_glob` and `match_tar_glob`) are such submodules.
Their docstrings, on the [API page](../../docs/api.md), have the exact rules, and the
root does not export their names. Extraction and the command line call the same
functions, so a program that uses them gets the same names and the same selection.

## 1. Rules for the extras

- **A new extra needs a very good reason**, because its name stays. The old names
  (`[7z]`, `[rar]`, `[crypto]`, `[iso]`, `[zstd]`, `[lz4]`, `[cli]`,
  `[recommended-lite]`) do not come back as aliases: they were called after formats and
  held shared methods, so the install advice named the wrong thing. `[bzip3]` is the one
  extra for a format, for the reason in the table above.
- **An extra lists only archivey's own format packages and what `src/` imports at run
  time.** What only tests, fixtures or
  fuzzing use is in a dependency group: `dev` (`py7zr`, `rarfile`, `pycdlib`,
  `ncompress` and others), `docs` or `fuzz` (`atheris`). A test compares the extras with
  the imports, and has a short list for a package that is added ahead of its code.
- **The advice for a package is declared once**, in the codec's `requirement`, and both
  the error and the report read it from there.
- **`[free-threaded]` is measured.** CI installs the extra on free-threaded Python,
  imports each package in it and checks that the GIL is still off. When more
  packages pass, it grows, and it may one day be the same as `[recommended]`.
- **One crypto package**, `cryptography`, and only for AES blocks. Key derivation, HMAC
  and the hashes, BLAKE2sp included, are the standard library's. A second provider only
  because the first cannot be installed somewhere yet would double what has to be
  trusted. In core, only `internal/streams/crypto.py` imports it, and the readers reach
  AES through its `CryptoBackend`, so the choice stays cheap to change. A test checks
  this. A reader written on public names cannot reach that wrapper: it checks
  `ReaderContext.require_library("cryptography", ...)` and imports the package itself.
- **`pyproject.toml` says why each floor is what it is**, next to the floor.
- When a package has no wheel for a new Python, see [the maintenance
  runbook](../maintenance.md#a-dependency-broke-or-stopped-shipping-wheels).

## 2. How packages are loaded

`internal/streams/codecs/deps.py` looks each package up once, without importing it. It
is imported when a stream needs it, after the policy has allowed it, and one that then
fails to import counts as missing. A package that archivey does not use on this
interpreter is marked absent there, with the reason.

`FormatPolicy` keeps one set of what is off, computed from both settings, and every
check reads that set. A name may be written in any case and with `-` for `_`.
`bzip3` is imported as `bz3` and has to be called that, or `OptionalLibrary.BZIP3`; the
error for `"bzip3"` says so.

## 3. How the source is laid out

- A format package under `packages/` uses only archivey's public names, as any plugin
  has to, so the plugin interface is tried by real formats. archivey keeps the format's
  name, extensions and signatures, equal to the package's manifest, and names the format
  nowhere else, except in its old constants. The exception is the salvage search
  (`archivey.internal.salvage`), which stays private and which the CPIO, ar and Debian
  readers use. `tests/test_plugin_modules_use_public_api.py` fails on any other private
  name. The oldest release of each package for the current minor version is tested with
  the newest archivey (`scripts/ci/check_format_packages.py`).
- A public class is defined in a public module. A function may live under `internal/`,
  and then its `__module__` is set to the module that exports it.
- The root exports what most callers need. Everything else is only in its submodule,
  where it does not crowd the root.
- `archivey.terminal` imports no other archivey module, because `archivey.exceptions`
  imports it.
- `import archivey` makes every built-in format known.
- `__version__` is looked up on first use, since reading the metadata takes time.
- Names that left the root in 0.6.0 work through 0.6 with a warning, and are gone in
  0.7.0. The two experimental ones left without one.
- `scripts/checks/api_surface.py` writes the whole public surface to
  `dev-docs/api-surface.txt`, so a change to it shows in the diff.

## 4. What is uploaded

The build backend is hatchling. A tag builds `archivey`, `archivey-cli` and the format
packages together, and the job stops before the upload when a version differs from the
tag.

The source packages hold only what a build needs. Tests are left out: many of them read
files that exist only in a git checkout, so they would fail from an unpacked source
package. Whoever packages archivey and wants to run them takes the git tag. The job also
stops when a source package has a top-level entry that is not expected.

The wheels that `archivey-cli` asks for are chosen by environment markers, so that
installing it compiles nothing. The one case that markers cannot tell apart is
rapidgzip on free-threaded Python 3.14 for Windows, which has no wheel.

## 5. Where the tests are

`test_extras_imported.py`, `test_lazy_optional_imports.py`,
`check_free_threaded_gil.py`, `test_package_not_installed.py`,
`test_exclude_libraries.py`, `test_only_libraries.py`, `test_crypto_boundary.py`,
`test_cli_uses_public_api.py`, `test_cli_companion_package.py`,
`test_format_packages.py`, `test_sdist_contents.py`, `test_public_api.py`, `test_api_surface.py`,
`test_paths_match_glob.py`, `test_fsspec_filesystem.py`, `test_rar_winrar_fallback.py`,
`test_rar_unar.py` and `test_rar_no_decompressor.py`.
