# Which formats open, and whose code reads them

**In one minute.** Four questions come up before a file is read: can this install read
the format, what may `format=` be, does the caller's `FormatPolicy` allow it, and whose
code will run. This page has what callers may rely on in the answers, and how the
registry gets to them. For users, the guide has [Checking what an install can
read](../../docs/install.md#checking-what-an-install-can-read) and
[Configuration](../../docs/opening.md#configuration), and `FormatPolicy`'s docstring
describes every field. How an installed plugin package joins is in
[`plugin-packages.md`](plugin-packages.md).

## Guarantees

A program uses these to choose at run time (offer a format, tell a user what to
install) and to limit what a hostile file can reach.

**Can this install read it?**

| Guarantee | Why |
| --- | --- |
| `import archivey` works without any optional package, and a missing one never raises `ImportError` | The core has no dependencies ([ADR 0011](../decisions/0011-zero-dependency-core.md)) |
| `format_availability()` answers `FULL`, `PARTIAL` or `NONE`. With `NONE` no file of the format opens. With `PARTIAL` some archives or members need what `missing` names, and the rest can be read | A program must not offer a format that then always fails |
| `missing` names each package or program with a hint, or with the reason when archivey does not use an installed one. The error of the open or the read names the same thing | The answer before and the error after are read by the same person |
| `cryptography` does not lower the answer, and neither does a method archivey does not support at all | Only encrypted members need the first. Nothing to install helps with the second |
| `faster_with` holds packages that only make reading faster. They are never in `missing` | Not having them is not a problem to report |
| `required_source` says whether the format can be read from a pipe at all, also when a package for it is missing | A program can choose to download first, without trying |
| `config=` counts the packages that its policy turns off as missing, and answers for a `replace=` reader. `only=`, `exclude=` and `providers=` do not change the answer; `config.formats.allows()` answers for those | What an install can do and what a call may do are two questions |
| `check_programs=False` starts no program and counts none as missing, so RAR answers `FULL` without `unrar` too | A caller may not want one run |

**What `format=` may be**

| Guarantee | Why |
| --- | --- |
| A format is an `ArchiveFormat` or its name as text: the file extension (`"tar.gz"`) or the constant's name (`"TAR_GZ"`). Case does not matter, and `-` and `_` are the same | A command line or a settings file has text |
| Two formats never share a name | The text would mean one of them by accident |
| When a constant is removed, its name (`"BROTLI"`) stops working with it, and a plugin's format may take that name. The format's own name (`"br"`) keeps working | Text in a settings file breaks when code does, after a release that warned (DR-12a) |
| `open_stream()` also takes a `StreamFormat`, and a compressed TAR, of which it returns the TAR | A compressed stream has no container |
| Anything else raises `ArchiveyUsageError` before the source is read. It never falls back to detection | The caller asked for something. `format=ContainerFormat.TAR` for a `.tar.gz` would otherwise report a good file as damaged |

**What the policy decides**

| Guarantee | Why |
| --- | --- |
| A format that the policy refuses raises `UnsupportedFeatureError`, which names the entry to change. `format=` does not go around it | The person who reads the error is often the one who wrote the policy |
| `detect_format()` still says what the file is, except for the formats of a provider that is not listed | A file must not be one thing under one policy and another under the next. Recognising a plugin's format can run its code |
| `only=` and `exclude=` look at the file that the call opens, and not at the compression of its members | A member's compression is part of its archive's format |
| A `CompressionAlgorithm` in `exclude=` turns that decoder off everywhere in the call. The members are still listed, and reading one raises before it is decoded | It is there to keep a decoder from touching hostile data |
| `providers=`, `exclude_libraries=` and `only_libraries=` hold for all code in the call, also inside archives | They say whose code runs, and that has no exception for a nested file |
| An entry in `FormatPolicy.COMMON` changes only with a changelog line | Upload servers are built on it |

**A reader in place of a built-in one (`replace=`)**

| Guarantee | Why |
| --- | --- |
| Detection, `reader.format` and the names of the format stay as they are | Only the reader is exchanged |
| The plugin never gets what it cannot read as one plain archive: a set of volumes, an archive behind other bytes, raw CD sectors or a source that cannot seek. Those are refused before it runs | It would read a part and report a damaged or shorter archive |
| A handler class runs whatever `providers=` says. A package given by name has to be listed there, or the policy is refused. The package that reads the format without `replace=` has to be listed too, because finding the file can run its code ([the hint table](plugin-packages.md#2-the-hint-table)) | A class is the caller's own code. `providers=` promises that no code of a package it leaves out runs |

`reader.backends_used` lists what ran. It is experimental, and its entries may change.

## 1. How the answer is computed

`internal/registry.py` maps a format to the backend class that reads it. A backend class
keeps no state of an archive, so readers of the same format do not affect each other.
Detection decides what a file is and the registry only looks the result up.

| Kind of format | `NONE` when | `PARTIAL` when |
| --- | --- | --- |
| One codec (`.zst`, `.lz4`, `.br`) | its package is missing | never |
| ZIP, 7z | never | the package of any optional member codec is missing |
| A format that a package of archivey's own reads (ISO, CAB) | the package is missing | as its row here says, once the package is there |
| deb, RPM, SquashFS, makeself | never | the package of any compressor that its own table allows is missing |
| RAR | never | no RARLAB `unrar` or `rar` 6.0 or later is on `PATH` |

- Every missing part comes from the codec's own description (`Codec.requirement`), so
  the answer and the install hint of the error cannot differ. A test holds the lists of
  ZIP and 7z to their method tables.
- A package that brings several of a format's member codecs is one entry in `missing`,
  whose `unlocks` names them all: `archivey-legacy-formats` for ZIP's Shrink, Reduce,
  Implode and DCL Implode.
- For RAR each candidate program is run once, to read its version, and remembered.
  `unar` does not count, because it reads fewer archives. `list_supported_formats()` and
  opening do not run it: a missing program never makes RAR `NONE`. With `config=`,
  `RarOptions.unrar_path` picks the program to look for.
- `required_source` comes from the same declaration that the open checks.
- `ArchiveFormat.UNKNOWN` answers `NONE` with nothing missing, and opening with it is a
  usage error.
- `list_supported_formats()` has everything that is not `NONE`, also a format that the
  policy refuses.
- `faster_with` leaves out a package that the config would not use, such as an
  accelerator set to `OFF`.
- A backend with `READ_IMPLEMENTED = False` raises `UnsupportedFeatureError`. None ships
  today. Writing is not there at all; its design is in
  [`archive-writing-design.md`](../investigations/archive-writing-design.md).

**Names.** All names come from the table of named formats, so a new format has its names
without another edit, and a test fails when two clash. Three compressed TARs have no
name (lzip, zlib and Brotli around a TAR), and are passed as an `ArchiveFormat`.
`open_stream()` looks a text up as an `ArchiveFormat` first, the way `open_archive()`
does. `ContainerFormat` and `StreamFormat` members are also `str`, so the type is
checked before the text is looked up.

## 2. How a method is turned off

- LZMA2 also turns off xz, since every xz stream holds LZMA2 data. The reverse is not
  so: a 7z LZMA2 member has no xz around it.
- The filters of an xz block are only in its header. A block with an excluded one (BCJ,
  Delta) raises before `liblzma` is given that header. The blocks before it decode.
- A format that does not name the method on its members (deb, RPM, SquashFS, makeself)
  is refused when it opens.
- A symbolic link whose target is stored as such data is listed without a target, with
  `SYMLINK_TARGET_UNAVAILABLE`.
- A member that a pass skips raises nothing. On a pipe its data is skipped without
  decoding.

## 3. What `backends_used` holds

The reader first (`archivey` for its own, the class's dotted name for a plugin's,
archivey's own packages included), then each package as it decodes something, and each
program with its path when it is started. A nested archive adds what its reader ran.
Codecs of the standard library are left out, except zstd, which names the module in use.
What a detection probe decoded is left out too.

## 4. Where the tests are

`test_registry.py`, `test_core_format_table.py`, `test_format_arguments.py`,
`test_format_policy.py`, `test_format_policy_methods.py`, `test_exclude_libraries.py`,
`test_only_libraries.py`, `test_faster_with.py`, `test_backends_used.py` and
`test_package_not_installed.py`.
