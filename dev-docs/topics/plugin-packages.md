# How formats and plugin packages are found

**In one minute.** archivey describes each format as data, so `import archivey` loads no
reader and the reader of a format is imported when a file needs it. An installed plugin
package describes its formats the same way, in a file that archivey reads without
running the package. This page has what a program and a package author may rely on, and
how archivey makes sure that only the package's own code runs. To write a package, see
[Adding a format](../../docs/adding-a-format.md#a-package-archivey-finds-by-itself).

## Guarantees

| Guarantee | Why |
| --- | --- |
| `import archivey` imports no reader and looks for no package | It stays quick, and a broken plugin cannot break it |
| Finding packages, listing formats and asking for availability run none of a package's code | Asking what is there must be safe |
| **A package's code runs only when a call needs it and its `FormatPolicy` allows the package**: the reader when a file of the format is opened, the probe when a file can be recognised by it only. A probe whose format needs a library that the policy turns off does not run either, nor does a codec's probe while such a library is missing | A program that reads hostile files chooses whose code runs |
| **Only files of the package itself run for it.** When another package, a directory on `sys.path` or an import hook could answer to the same name, the open is refused. For an import hook that is added while the package itself is being imported, the refusal comes after the hook's file ran ([§4](#4-running-only-the-packages-own-files)) | Otherwise a policy that allows one package would allow whatever has its name |
| A plugin adds and takes nothing over. A format whose name is taken is not used, except in a call whose `FormatPolicy(replace=)` names the package. One whose signature is taken is refused, and an extension that is taken is left out. An extension with a path separator refuses the format, as it refuses a codec (maintainer ruling 2026-12-26). A signature that ends past the far window (`max_far_bytes` of the three budgets, 32 774) is kept and listed in the provider's `problems`: it matches only under a budget a caller builds with a wider window. Both rules are for declarations that register as new detection rules. A package named in archivey's own tables (`HINTED_FORMATS`, the codec table) takes its extensions and signatures from the table: a declaration the table lacks is listed in `problems` and left out, and the package still loads ([§2](#2-the-hint-table)) | Installing something must not change how existing files are read |
| **A package whose manifest says `experimental = true` takes no format from another package**, whatever the two names are (maintainer ruling 2026-12-31). For two packages that both say it, or both do not, the first name in the alphabet is the default | Someone who installs a trial version must not find that their stable reader changed |
| A fault in one package changes nothing for the others, and never makes an unrelated call fail | One bad install must not stop a program |
| `archivey.formats.list_providers()` and `archivey --version -v` list every package found, with what was refused and why | Otherwise "it does not work" has no answer |
| A format of a package that cannot be used is still known by name, and opening it raises `PackageNotInstalledError` with the reason | "No such format" would send the user the wrong way |
| `ARCHIVEY_PLUGIN_AUTOLOAD=0` or `disable_autoload()` turns the search off for the process, and `load_provider()` then loads one by name | A program can name what it accepts |
| **A format or a compressed file type that moves from archivey to a package of its own is still recognised without it.** The open names the package to install, and only that package can fill the place, unless the caller passes a `replace=` reader for a format the table marks as replaceable | The file is the same thing on every install. It is never read as something else, and no other package can pose as it |
| An archive whose members use a compression method that a package decodes opens and lists on every install, with none of the package's code run. Reading such a member names the package to install, or `providers=` when the policy leaves the package out | Only the members that need the package are out of reach without it |

## 1. The format table

`internal/format_table.py` has one entry for each format. For a reader written against
`archivey.formats` it repeats what the handler declares (extensions, signatures, probe,
requirements) and adds what a handler cannot say yet: a signature at the end of the
file, a refinement of another format, a check before the open, whether the signature may
be behind a self-extracting stub, and salvage support. `tests/test_format_table.py`
holds the two equal and imports every path in the table. A reader written against
`BaseArchiveReader` is named by its class.

The registry is filled on its first use, once for the process, from core's table and
then from the packages in the order of their names, those marked `experimental` last.
With `load_provider()` the order is that of the calls. A first use that is interrupted
leaves nothing behind, so the next one starts again. Threads that ask at the same time
all see the whole table.

A probe whose module does not import counts as "no", with a warning in the log, and the
next file that needs the probe tries the import again. A
refinement check or a stub check of core's own that does not import raises, because
without it a file could be taken for another format.

Detection asks core's signatures first, and then those of each package in turn. A longer
signature goes first only among those of the same owner.

## 2. The hint table

`HINTED_FORMATS` keeps the entry of each format that left core, with the name of the
package in place of its code. A row of `CORE_CODECS` with a `package` does the same for
a codec: a compressed file type, alone or around a TAR, or a method that only containers
use. Detection uses the signatures and extensions in both under every policy, whether or
not the package is there. So a file does not change its format with what is installed,
also inside a compression stream: such a TAR-like format in gzip is never reported as a
plain `.gz`.

The table may say that a format refines another of the same package, as a macOS `.pkg`
refines XAR. The check is the package's code. Where it cannot run, or the policy turns
off its package or a library the narrower format needs, a name with the narrower
format's extension decides, and any other file is the wider format. Between two
sequential formats the check also runs inside a compression stream, on the first 512
decoded bytes. Both opens name the same package.

A format whose signature is too weak keeps a probe of core's own
(`internal/hint_checks.py`), today for the header of a binary CPIO. It runs where any
probe runs and under every policy, installed package or not, and the package names no
probe itself. It is arithmetic on the bytes detection already holds.

At the open the policy is checked first, then the package. The error tells these apart:
not installed, wrong version, refused, not loaded (it names `load_provider()` and no
install command), or installed without this format.

What the package's manifest has beyond the table (a signature, an extension) is left out
and reported. `register_format()` with a name or a signature in the table is refused, as
it is for any format archivey has. A `[[method]]` that the
table does not keep for the distribution is refused, and the package's formats and
codecs are kept.

With a `replace=` reader for such a format, `format_info.provider` stays the package's
name, and `providers=` has to list it.

## 3. Reading a manifest

A manifest has tables for formats (`[[format]]`), compressed file types (`[[codec]]`)
and methods that only archives use (`[[method]]`). The rules on this page for a format
hold for a codec too, whose name is a `StreamFormat`. `list_providers()` lists a codec
among the formats, as its `RAW_STREAM` file, and the methods apart.

An entry point in the group `archivey.plugins` names one top-level package. Its
`archivey-manifest.toml` is read as a file of the distribution that has the entry point.
`api` is checked first: same major version, and a minor version no higher than
archivey's. For any other version only the names of the formats, codecs and methods are
read. The optional `experimental` line needs 1.3. In an accepted one an unknown key is
an error, so that a typo is not lost. Every path to code in it (`handler`, `probe`) has
to begin with the manifest's own package.

For a file that a package's codec compresses, detection already runs the codec, when the
policy allows it: it reads the start of the data, which may be a TAR. When the codec
needs a library that is missing or turned off, nothing of the package runs, and the open
names the library.

| Outcome | When |
| --- | --- |
| Found | A wheel, a package inside a zip file on `sys.path`, or an editable install that adds a directory |
| Refused | Two packages have the same top-level name; the metadata does not say which files are the package's (an editable install through an import hook); the package has the name of archivey or of a standard library module; or it has more than one entry point, or one that names no top-level package |
| Unreadable | No manifest, not TOML, over 1 MiB, a value of the wrong kind |
| Incompatible | It asks for another version. Both versions are reported |

A `[[format]]` whose name another reader has is kept beside it
(`BackendRegistry.add_alternative`) without its signatures, extensions, probe and
refinements, and has to be read in one pass exactly when the other is.
`list_providers()` says how to choose it. A `[[codec]]` for a compressed file type that
another codec decodes is kept the same way (`add_alternative_codec`). A call that names
it decodes with it only the compression around the whole file
(`StreamConfig.chosen_codec`), as `only=` and `exclude=` judge a `StreamFormat`: a
member's compression is part of its archive's format. The member's metadata still comes
from the registered codec, then from the chosen one's `stored_metadata()`; its name comes
from the chosen one's `member_name()`, else from the registered one's. A registered
plugin that fails there (its import, or a bug in its hook) adds nothing, since the caller
may have replaced it for that (`StreamCodec.extract_replaced_metadata`,
`replaced_member_name`). Detection
looks inside the file with the chosen codec, or with the registered one when the chosen
one is missing, so that the open finds the same format and names the missing package.
The salvage search for later segments decodes with archivey's own codecs, so it is off
then. A `[[method]]` with a taken name is refused.

A format may refine only an earlier one of the same manifest (`refines`). A check that
raises counts as "no", with a warning in the log, and the file stays the wider format.
`salvage`, which says that the reader searches past damage, is accepted only for a
format of the hint table: the search is not public, so another package cannot do it, and
its format is refused.

The manifest may say more than the handler and never less. A handler with an attribute
that its manifest leaves out is refused at the open, because the policy was applied to
the manifest.

## 4. Running only the package's own files

Python finds a module by its name, and knows nothing of who installed it. Before a path
of a manifest is imported:

1. Every part of the path is a file that the distribution lists. This is checked before
   anything runs.
2. No other installed distribution has the same top-level name, a plugin or not.
3. Each part is loaded after its parent, from the listed file, through the import system
   and its lock. `importlib.util.find_spec` is never given a dotted name, because that
   runs the parent.

A module that is already imported is used only when it came from the listed file, and
otherwise the open is refused. One case is left: an import hook that is added *during*
the import, by the module itself or by another thread. Its file is refused after it ran.
A package that does this could run the code itself, so nothing is lost.

A codec's `native` may name a module of its own package. The decoder child then gets
that module's listed file, which may be inside a zip file on `sys.path`, and runs it
without importing the package. A module that the distribution does not list is refused
before any decode. A `native` that names a library's module is imported by name.

## 5. Decisions

All are the maintainer's, from November and December 2026.

- **Installed packages are found without a call** (2026-11-24). This replaced an earlier
  rule that a program registers each one. Rejected: importing archivey's own packages
  by a fixed name, a way in that others would not have.
- **The manifest is a data file.** Rejected: an entry point that is a Python object,
  because reading it runs the package.
- **Detect first, judge after.** A policy on formats refuses what was found. Only
  `providers=` keeps code from running, and with it a format from being looked for.
  Rejected: leaving a barred format out of detection, which would make one file two
  things under two policies.
- **A weak signature gets a small check in core, not a refusal.** This is why binary
  CPIO and the stub of an ARJ file are recognised without their package. Rejected:
  refusing on two matching bytes, which hits good files, and listing these formats as
  exceptions.
- **A format registered at run time has no provider name unless the program gives one.**
  A policy with `providers=` then leaves it out. Rejected: one fixed name for all of
  them, since a package that registers by itself would be allowed along with the
  program's own.
- **`FormatPolicy.COMMON` is a written list** and does not follow what archivey ships. A
  format added later must not open on an upload server by itself. Build on it with
  `dataclasses.replace()`, which also keeps its `providers`.
- **DMG has a package of its own; CAB is with the package formats; `.Z` is with the old
  archive formats**, because ZIP's Shrink method uses its decoder.
- **The format packages live in this repository and each needs one minor version of
  archivey.** A change to the interface and its users is then one pull request.

## 6. Where the tests are

`test_format_table.py`, `test_registry.py`, `test_plugin_manifest.py`,
`test_packaged_codecs.py`, `test_plugin_discovery.py`, `test_plugin_autoload.py`,
`test_hinted_formats.py`, `test_experimental_packages.py` and `test_open_names.py`.
