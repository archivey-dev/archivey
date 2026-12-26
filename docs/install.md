# Install

Archivey is on PyPI as `archivey`. It needs Python 3.11 or later and has no dependencies of its own.
Optional packages, grouped as extras, add the rest:

```bash
pip install archivey                 # no dependencies
pip install "archivey[recommended]"  # every format and compression method that installs everywhere
pip install "archivey[seekable]"     # large gzip, bzip2 and DEFLATE data decoded in parallel
pip install "archivey[all]"          # recommended and seekable together
pip install "archivey[bzip3]"        # .bz3 files; not part of [recommended] or [all]
```

If you only want the `archivey` command, `uvx archivey-cli` runs it with everything
`[recommended]` adds, without installing anything for good, and `pipx install archivey-cli`
installs it. `archivey-cli` is a separate package that holds no code: it depends on
`archivey[recommended]` at the same version, plus `fsspec` and `aiohttp` so the command reads
HTTP and HTTPS URLs. Where they install from a ready-made wheel, it also adds what `[bzip3]` and
`[seekable]` add. `uvx archivey` works too, but it runs the base package only, because an extra
must be named to be installed.

If you use a free-threaded Python build, [Free-threaded Python](#free-threaded-python) has the extra
to use instead. There's no extra per format, because ZIP, 7z and TAR share their compression
methods. Some formats are read by a package of archivey's own, which `[recommended]` brings and
which you can also install by its name: `pip install archivey-package-formats` for RPM, Debian and
macOS packages, CPIO, ar, CAB, XAR and makeself, `pip install archivey-disk-images` for ISO, CD
and SquashFS images, `pip install archivey-dmg` for macOS disk images,
`pip install archivey-legacy-formats` for LHA, ARJ, Zoo and `.Z` files and the methods of old ZIP
archives, and `pip install archivey-compressors` for lzop and Snappy files. LZ4, Brotli and bzip3
files need `archivey-compressors` and the library that decodes them, for example
`pip install archivey-compressors lz4`. Each has archivey's version number.

| You install | It reads |
| --- | --- |
| `archivey` | ZIP, TAR and 7z with their common compression methods, and directories. gzip, bzip2, xz, LZMA, zlib and lzip files, alone or inside a TAR, and Zstandard too on Python 3.14 and later. RAR archives can be listed, and their uncompressed, unencrypted files read. |
| `[recommended]` adds | RPM, Debian and macOS installer packages, CPIO, ar, CAB, XAR and makeself files, through the package `archivey-package-formats`. ISO, CD and SquashFS images, through the package `archivey-disk-images`. macOS disk images (`.dmg`), through the package `archivey-dmg`. LHA, ARJ and Zoo archives, `.Z` files, alone or inside a TAR, and ZIP members compressed with Shrink, Reduce, Implode or DCL Implode, through the package `archivey-legacy-formats`. lzop, Snappy, LZ4, mozlz4 and Brotli files, through the package `archivey-compressors`. Zstandard files before Python 3.14. PPMd, Deflate64 and Zstandard inside 7z and ZIP, and Brotli and LZ4 inside 7z. AES decryption for 7z, RAR and WinZip AES ZIP files. Faster decoding of many methods, through [archivey-speedups](#faster-decoders-archivey-speedups) where it has a wheel. Progress bars in the command-line tool. |
| `[bzip3]` adds | `.bz3` files, alone or inside a TAR ([bzip3](#bzip3)). |
| `[seekable]` adds | No new format. Large gzip, zlib and bzip2 data, and large DEFLATE members in ZIP and 7z, decoded in parallel. Seeking works without it, and is faster with it when you open with `seekable_members=True`. Without that option, reading is faster with it for large bzip2 data on two or more CPUs, and on Linux and macOS for large DEFLATE data that compresses 3:1 or less. |

Compressed RAR files, and a few encrypted ones, also need an outside program, which no extra can
install. The next section covers it.

### bzip3

`.bz3` files need `pip install "archivey[bzip3]"`, which installs `archivey-compressors` and the
`bzip3` package. `bzip3` is kept out of `[recommended]` and `[all]` for two reasons. The `bzip3`
package publishes wheels only for CPython 3.11 to 3.14 on Linux and Windows, and no source package,
so the extra doesn't install on macOS, on PyPy or on Python 3.15. And libbzip3 is young: its 2023
releases fixed several memory-safety bugs, so archivey decodes `.bz3` data in a child process unless
you set `process_isolation=ProcessIsolation.NONE` ([Decoders in a child
process](security.md#decoders-in-a-child-process)).

### Faster decoders: archivey-speedups

archivey-speedups holds archivey's own Rust decoders. They make some of what archivey decodes faster
and safer, with the same results either way. `[recommended]`, `[all]` and `archivey-cli` install it
where it has a wheel, and so does `[free-threaded]` from Python 3.14; you can also install it alone,
with `pip install archivey-speedups`.

- In place of Python decoders: LZX in CAB files, BCJ2 and the ARM64 and RISC-V filters in 7z, Unix
  compress (`.Z`), LZO, the compressed methods of LHA and ARJ and LHA's CRC-16, the old ZIP methods
  Shrink, Reduce, Implode and DCL Implode, ZipCrypto, and LZFSE, LZVN and ADC in macOS disk images.
- In place of pyppmd: PPMd in 7z and ZIP. pyppmd is C code that has crashed on damaged files, so
  archivey runs it in a child process. The Rust decoder doesn't need one, which about halves the
  time for an archive of many small PPMd members, and it reads PPMd without pyppmd installed.
- In place of the `brotli` package: Brotli files, and Brotli in 7z. The Rust decoder can tell where
  the Brotli data ends, so a file with other bytes after it also reads from a pipe, and
  `archivey-compressors` then reads Brotli without `brotli` installed.
- Snappy (`.sz`) files, where compress-utils and google-crc32c aren't installed.

archivey uses the package whenever it is installed. Version 0.1.0 lacks the decoders for PPMd,
Brotli, Snappy, LHA and ARJ methods, the old ZIP methods and ADC. If you have it, run
`pip install -U archivey-speedups` to get them.

It is a separate package with its own version, not an extra, and has wheels for CPython 3.11 and
later and for free-threaded 3.14t and 3.15t, on Linux (glibc and musl), macOS and Windows, on
x86-64 and ARM64. There is no wheel for free-threaded 3.13t, and its source package does not build
there: archivey runs without it.

These packages do the same jobs, and archivey still uses them when they are installed:

| Package | It decodes | When archivey uses it |
| --- | --- | --- |
| `pyppmd` | PPMd in 7z and ZIP | Without archivey-speedups |
| `brotli` | Brotli files, and Brotli in 7z | Without archivey-speedups |
| `compress-utils` | LZO, and Snappy | For LZO, without archivey-speedups. For Snappy, always, because it's faster |
| `google-crc32c` | The checksums of Snappy files | Always, because it's faster |

Where archivey-speedups has no wheel, such as on PyPy, 32-bit Windows or RISC-V, the extras install
`brotli` in its place, and `pyppmd` too except on PyPy, where archivey doesn't use it. No extra
installs the other two: without them and without archivey-speedups, archivey decodes LZO and Snappy
in Python. Two kinds of system match the extras' rule and have no wheel, so installing there needs a
Rust compiler: Linux with glibc older than 2.28, and a 32-bit Python on 64-bit Windows. To choose
the packages yourself, install `archivey` with the ones you want, without the extra.

If you turn archivey-speedups off with `exclude_libraries={"archivey_speedups"}`, install `pyppmd`
and `brotli` to keep reading PPMd and Brotli.

## RAR needs an outside program

RAR is a proprietary format, and there's no self-contained Python decoder for it, so archivey reads
compressed RAR members with an outside program. It lists RAR archives and reads stored
(uncompressed) members itself, encrypted ones too when `cryptography` is installed and the member is
in one part.

The preferred program is RARLAB's `unrar` (or `rar`), version 6.0 or later. Archivey also supports
`unar` 1.10 or later, from The Unarchiver, but it has some limitations. Archivey uses `unar` when it
finds no usable `unrar`, and then passes an encrypted archive's password on `unar`'s command line,
where other users on the same machine can see it while it runs. Some `unar` packages in Debian and
Ubuntu have a bug that drops some files; archivey tests the `unar` it finds and won't use one that
has it. If you want to choose the program yourself, pass
`format_options=[archivey.config.RarOptions(decompressor=...)]` in `ArchiveyConfig`, with
`"unrar"`, `"unar"`, `"none"` or `"auto"` (the default). With `"unrar"`, archivey never runs `unar`.

### Getting `unrar`

On Debian and Ubuntu, `sudo apt install unrar` installs RARLAB's program. It's in the non-free
(Debian) or multiverse (Ubuntu) section, and the `unrar-free` package is a different program that
archivey doesn't use. Other Linux distributions have a package of RARLAB's UnRAR under a similar
name.

On Windows, installing WinRAR is enough: it puts `UnRAR.exe` and `Rar.exe` in a `WinRAR` folder
under Program Files, and archivey looks there when it finds neither program on your `PATH`.
Without WinRAR, download the command-line UnRAR from [RARLAB](https://www.rarlab.com/rar_add.htm),
unpack `UnRAR.exe` into a folder of your choice, and add that folder to your `PATH`. A program on
your `PATH` is used before WinRAR's. In PowerShell, this adds a folder, here `C:\Tools\UnRAR`, for
your user account, with no administrator rights needed:

```powershell
$p = [Environment]::GetEnvironmentVariable('Path', 'User')
[Environment]::SetEnvironmentVariable('Path', "$p;C:\Tools\UnRAR", 'User')
```

You can do the same in the Start menu: search for "environment variables", open "Edit environment
variables for your account", select **Path**, click **Edit**, then **New**, and enter the folder.
Programs that are already running keep their old `PATH`, so open a new terminal, and restart your
editor if you run archivey from it. You can also skip the `PATH` search and pass the full path as
`ArchiveyConfig(format_options=[RarOptions(unrar_path=...)])`.

On macOS, Homebrew no longer ships `unrar`. You can install it from an unofficial Homebrew tap,
which builds or downloads RARLAB's program:

```bash
brew install gromgit/new-life/unrar
```

If you'd rather not trust that tap, download the UnRAR source from
[RARLAB](https://www.rarlab.com/rar_add.htm) and build it with Xcode's command-line tools:

```bash
tar xf unrarsrc-*.tar.gz
cd unrar
make
cp unrar ~/.local/bin/   # or any folder on your PATH
```

Running `unrar` with no arguments prints its version, so you can check it's 6.0 or later.

### Getting `unar`

On macOS, `brew install unar` installs a version archivey accepts. On Debian and Ubuntu, the
packaged `unar` may have the bug described above; if archivey won't use it, either install `unrar`
or build `unar` 1.10.8 from [The Unarchiver's source](https://github.com/MacPaw/XADMaster).

## Checking what an install can read

If your program needs to know at run time which formats work with what's installed,
[`format_availability()`](api.md#archivey.format_availability) says whether a format is fully
supported, partly supported (some archives or members need a missing package) or not available,
and which packages would add the rest. RAR counts as partly supported without RARLAB's `unrar`, even
when `unar` is installed. To find out, it runs each `unrar` or `rar` on your `PATH` once to read its
version, whatever `RarOptions.decompressor` says; pass `check_programs=False` to run nothing.
`cryptography` isn't counted, because only encrypted members need it. Pass the `config=` you open
with to count the packages its `FormatPolicy(exclude_libraries=)` or `only_libraries=` turns off as
missing.

Its `faster_with` lists the packages that would only make reading faster: without
archivey-speedups or compress-utils, archivey decodes LZO and Snappy in Python, and without
rapidgzip it decodes gzip, zlib, DEFLATE and bzip2 without parallel decoding. `archivey --version
-v` prints the same answers for the whole install, with the command that installs each missing
package. It also imports each optional package it finds, which `format_availability()` doesn't, so a
package that is installed but fails to import (a broken wheel, say) shows up there as missing, with
the import error.

## Python versions and platforms

Archivey needs Python 3.11 or later. Every release is tested on Linux with CPython 3.11 to 3.15
and PyPy 3.11, and on macOS and Windows with CPython 3.11 and 3.15. Each change runs part of that
set before it merges, and the whole set runs every day. Other platforms aren't
tested, and PyPy has some limits ([PyPy](#pypy) lists them). [How it is built](how-it-is-built.md) has the full test
setup.

## Free-threaded Python

On a free-threaded build (3.13t and later), importing a compiled package that doesn't declare
free-threading support turns the GIL back on for the rest of the process. If you use `pip install
"archivey[free-threaded]"`, you get only the optional packages that keep it off: LZ4 and
Zstandard support, and CLI progress bars, plus AES decryption and archivey-speedups, which
reads PPMd and Brotli, from 3.14t. On 3.13t, `[recommended]` doesn't install at all, because
`cryptography` can't be installed there yet, and neither does `archivey-cli`, which depends on it.
Use `[free-threaded]` there instead.

Other optional packages can still be installed. Archivey imports each one only when a file needs it,
so the GIL comes back the first time you read Deflate64 data, or PPMd or Brotli data without
archivey-speedups.
`archivey --version -v` imports all of them, to check that each one loads. Free-threaded builds
are tested on Linux only.

## PyPy

archivey works on PyPy 3.11, with the limits below. Every change to the main branch runs the whole
test suite on PyPy 3.11, with and without the optional packages, and it has to pass there.

Under PyPy, archivey doesn't use rapidgzip, lz4, pyppmd or inflate64, even when they are
installed, because there they misread data or crash the interpreter. It reads as if they weren't
installed:

- LZ4 files, including `.tar.lz4`, and LZ4 members of 7z archives can't be read.
- PPMd members of ZIP and 7z archives can't be read.
- Deflate64 members of ZIP and 7z archives can't be read.
- The accelerator behind `[seekable]` is off, so seeking backwards in gzip, zlib or bzip2 data, or
  in a DEFLATE member of a ZIP or 7z archive, decompresses more of it again.

PyPy's zlib leaks memory each time a decompressor's state is copied, so under PyPy archivey never
copies one. That has two effects:

- Archivey keeps no restart points inside gzip, zlib or raw DEFLATE data. A backward seek there
  decompresses again from the start of the stream, and so does reading a `.tar.gz` member by name
  after listing the archive.
- A damaged gzip or deflate stream read from a pipe can lose up to 64 KiB before the damage, as
  other formats can.

If you read data that needs lz4, pyppmd or inflate64, the error says why archivey doesn't use the
package, in place of an install hint, and so do `format_availability()` and
`archivey --version -v`. rapidgzip only speeds things up, so `format_availability()` lists it in
`faster_with` with that reason, and so does `archivey --version -v`. Setting `use_rapidgzip` to
`AcceleratorMode.ON` raises an error with the same reason.

If you use PyPy, close member streams and passes yourself, with a `with` block or `close()`. On
CPython, one that nothing refers to any more is closed at once. PyPy closes it only at a later
garbage collection, and until then it still holds the archive. When a call finds the archive held,
archivey runs a garbage collection and tries once more, so a stream or pass you dropped doesn't
block it. One you still refer to does: unless you opened the archive with
`concurrent_operations=True`, the next `open` raises `ArchiveyUsageError` because a member stream
is already open, and an unfinished `stream_members` pass makes the archive's other calls raise. A
RAR member read through `unrar` also keeps its `unrar` process running until the collection, and
so does a decoder's child process where one is in use
([Decoders in a child process](security.md#decoders-in-a-child-process)). Closing an XZ or LZMA
stream also frees its decoder's dictionary at once. Dropped unclosed, the dictionary, as large as
the data declares, stays allocated until that collection.
[Reading once](reading.md#reading-once) shows the `with` form for a pass.
