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
| **A package's code runs only when a call needs it and its `FormatPolicy` allows the package**: the reader when a file of the format is opened, the probe when a file can be recognised by it only. A probe whose format needs a library that the policy turns off does not run either | A program that reads hostile files chooses whose code runs |
| **Only files of the package itself run for it.** When another package, a directory on `sys.path` or an import hook could answer to the same name, the open is refused. For an import hook that is added while the package itself is being imported, the refusal comes after the hook's file ran ([§4](#4-running-only-the-packages-own-files)) | Otherwise a policy that allows one package would allow whatever has its name |
| A plugin adds and takes nothing over. A format whose name or signature is taken is refused, and an extension that is taken is left out | Installing something must not change how existing files are read |
| A fault in one package changes nothing for the others, and never makes an unrelated call fail | One bad install must not stop a program |
| `archivey.formats.list_providers()` and `archivey --version -v` list every package found, with what was refused and why | Otherwise "it does not work" has no answer |
| A format of a package that cannot be used is still known by name, and opening it raises `PackageNotInstalledError` with the reason | "No such format" would send the user the wrong way |
| `ARCHIVEY_PLUGIN_AUTOLOAD=0` or `disable_autoload()` turns the search off for the process, and `load_provider()` then loads one by name | A program can name what it accepts |
| **A format that moves from archivey to a package of its own is still recognised without it.** The open names the package to install, and only that package can fill the place, unless the caller passes a `replace=` reader | The file is the same thing on every install. It is never read as something else, and no other package can pose as it |

## 1. The format table

`internal/format_table.py` has one entry for each format. For a reader written against
`archivey.formats` it repeats what the handler declares (extensions, signatures, probe,
requirements) and adds what a handler cannot say yet: a signature at the end of the
file, a refinement of another format, a check before the open, whether the signature may
be behind a self-extracting stub, and salvage support. `tests/test_format_table.py`
holds the two equal and imports every path in the table. A reader written against
`BaseArchiveReader` is named by its class.

The registry is filled on its first use, once for the process, from core's table and
then from the packages in the order of their names. A first use that is interrupted
leaves nothing behind, so the next one starts again. Threads that ask at the same time
all see the whole table.

A probe whose module does not import counts as "no", with a warning in the log. A
refinement check or a stub check that does not import raises, because without it a file
could be taken for another format.

Detection asks core's signatures first, and then those of each package in turn. A longer
signature goes first only among those of the same owner.

## 2. The hint table

`HINTED_FORMATS` keeps the entry of each format that left core, with the name of the
package in place of its code. It is empty until the first format moves. Detection uses
the signatures and extensions in it under every policy, whether or not the package is
there. So a file does not change its format with what is installed, also inside a
compression stream: such a TAR-like format in gzip is never reported as a plain `.gz`.

At the open the policy is checked first, then the package. The error tells these apart:
not installed, wrong version, refused, not loaded (it names `load_provider()` and no
install command), or installed without this format.

What the package's manifest has beyond the table (a signature, an extension) is left out
and reported. `register_format()` with a name in the table is refused. With only the
same signature it is accepted, and is asked after the table.

With a `replace=` reader for such a format, `format_info.provider` stays the package's
name, and `providers=` has to list it.

## 3. Reading a manifest

An entry point in the group `archivey.plugins` names one top-level package. Its
`archivey-manifest.toml` is read as a file of the distribution that has the entry point.
`api` is checked first: same major version, and a minor version no higher than
archivey's. For any other version only the names of the formats are read. In an accepted
one an unknown key is an error, so that a typo is not lost. Every path to code in it
(`handler`, `probe`) has to begin with the manifest's own package.

| Outcome | When |
| --- | --- |
| Found | A wheel, a package inside a zip file on `sys.path`, or an editable install that adds a directory |
| Refused | Two packages have the same top-level name; the metadata does not say which files are the package's (an editable install through an import hook); the package has the name of archivey or of a standard library module; or it has more than one entry point, or one that names no top-level package |
| Unreadable | No manifest, not TOML, over 1 MiB, a value of the wrong kind |
| Incompatible | It asks for another version. Both versions are reported |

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

## 5. Where the tests are

`test_format_table.py`, `test_registry.py`, `test_plugin_manifest.py`,
`test_plugin_discovery.py`, `test_plugin_autoload.py`, `test_hinted_formats.py` and
`test_open_names.py`.
