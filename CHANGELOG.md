# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Pull requests may add or edit lines under `[Unreleased]`, and the release does the final
pass: new features, public API changes and security fixes get a line each, and other bug
fixes are summarized in one line that the release writes, so a plain bug fix needs no
line. How to write the entry: see
[`dev-docs/release-checklist.md`](dev-docs/release-checklist.md).

## [Unreleased]

### Breaking changes

Names that 0.8 deprecated:

| Gone | Use |
|---|---|
| `open_archive(pipe=True)` | `open_pipe()` |
| `open_archive(pipe=False)` | `open_archive()` |
| the 40 context classes in `archivey.diagnostics`, such as `ScanRaceContext` | the fields of `diagnostic.context`, without the class |
| the same in a plugin: the 14 classes it may create, and `raw_name_to_base64` | the same names in `archivey.formats` |
| `archivey.diagnostics.format_path_name` | `None if path is None else str(path)` |
| `archivey.diagnostics.validate_code_context` | nothing |
| `archivey.types.EXTRA_RAR_EXTRACT_VERSION` | `RarExtra.EXTRACT_VERSION` |
| `ProcessIsolation.NATIVE_DECODERS`, and the string `"native_decoders"` | the default, `KNOWN_CRASHES`. If a crash in any decoder must not end your program, read the archive in a process of your own |

Also changed:

- `ArchiveyConfig.UNTRUSTED` no longer runs every decoder in a child process. Only
  rapidgzip still has one, and `UNTRUSTED` does not use rapidgzip.
- `.bz3` files decode in your process, not in a child process: the `bzip3` release that
  archivey needs now came through a long fuzzing run with no crash. They open faster,
  and also where no process can start, such as in a frozen application.
- Archivey uses `bzip3` 0.1.11 or newer only (see Security). An older one now counts as
  not installed, and the error says how to upgrade it.
- `CodecHandler.native_isolation` is gone: a plugin's native decoder runs in the
  caller's process. A plugin that still sets it works, and the setting does nothing.
- pyppmd decodes PPMd in your process, which makes an archive of many small PPMd members
  faster to read without archivey-speedups. Archivey uses pyppmd 1.3.3 or newer only. An
  older one, which can crash on damaged data, now counts as not installed, and the error
  says how to upgrade it.
- `DecoderLimits.max_ppmd_held_input` is gone. Nothing replaces it: PPMd members are no
  longer held in memory before they decode.

### Security

- `archivey[bzip3]` needs `bzip3` 0.1.11 or later. With 0.1.10, a crafted `.bz3` file
  could declare more data than it holds, and archivey returned uninitialized memory as
  the rest of the file with no error. Archivey no longer uses an older one that is
  installed.

### Added

- `reader.data_layers(member)` says where a member's stored bytes are in a ZIP or an
  uncompressed TAR file and how they are compressed, and `reader.header_offset(member)`
  where its header starts. With them another tool can read, map or copy those bytes
  itself. Both are experimental.
- `archivey.writing`, `archivey create` and `archivey convert` write 7z too, with LZMA2
  or stored. `block_size=` says how much is compressed together. A 7z needs a path, or a
  stream that can seek. See [Creating
  archives](docs/writing.md#formats-and-compression).
- `archivey.hashing.git_tree_hash(reader)` and `archivey hash --git-tree` compute the
  tree hash that git gives an archive's files, so you can check that a release archive
  holds what its tag holds. The module `archivey.hashing` is experimental.
- An AppImage opens as the SquashFS image inside it. A SquashFS image is found behind a
  program, a script or other bytes, as a ZIP or 7z is.
- A Mac disk or volume with no DMG wrapper opens as a DMG does: a read-write `.dmg`
  (`hdiutil` UDRW), encrypted or not, and a copy of a disk or of an HFS+ or APFS
  partition.
- `extract_all(dest, filter=strip_components(1))` drops the first folder of each path,
  as `tar --strip-components` does. `strip_components` is in `archivey.paths`, and the
  command has `archivey extract --strip-components N`.
- `--password-file PATH`, on every command that reads an archive, takes the password
  from a file, where it is not visible in the process list. With several lines, each is
  tried.
- `--max-ratio N`, on the same commands, raises the limit on how far data may expand, or
  removes it with `none`. A file of zeros, such as a blank disk image, needs that.

### Changed

- A compressed file whose method archivey doesn't support, such as a zstd file that
  needs a dictionary, opens and can be listed. The `UnsupportedFeatureError` comes when
  you read it, as for a member of a ZIP. Before, `open_archive()` raised it.
- In a `.tar.gz`, `.tar.zst` or `.tar.lz4` made of several parts with a checksum each
  (as `bgzip` and `pzstd` write), `member.verified` is `CHECKSUM` as soon as the parts
  that hold the file have passed, not only at the end of the archive. Files before
  damage stay confirmed.
- When the loop over a ZIP from `open_pipe()` ends, symlinks have their `link_target`
  too, not only the `type`. If the ZIP holds so much text in small files that a target
  could not be kept in memory, the loop ends with `ResourceLimitError`.
- **Breaking:** `archivey extract` without `-d` no longer merges an archive's single top
  folder into a folder of the same name. A folder or file at the top whose name is
  taken, `data` from `extract -` included, gets a free name, such as `proj (1)/`,
  whatever `--overwrite` says. Pass `-d .` to merge.
- `archivey extract --salvage` warns about each file that may have wrong contents, such
  as those past the damage in a `.tar.gz`, where nothing else shows it
  ([Reading a damaged archive](docs/cli.md#reading-a-damaged-archive)).
- `archivey convert --salvage` writes every file of a damaged archive that can be read
  whole into a new archive, and names the ones it leaves out. Before, most damage
  stopped it ([Making a new archive from a damaged
  one](docs/cli.md#making-a-new-archive-from-a-damaged-one)).

### Performance

- `decode_threads` also decompresses bzip2 data on several threads, such as a
  `.tar.bz2`, without rapidgzip: almost three times faster on four cores. The same goes
  for xz and lzip files written in blocks, as `xz -T0` and `plzip` write them. It works
  for `open()`, `read()` and `open_stream()` too. The `archivey` command uses it.
- Listing an uncompressed TAR file takes about a fifth of the time: 9 ms instead of 48
  for 1,000 files packed by GNU `tar`. It does not change for a TAR that stores each
  file's exact times (`tar --format=pax`, Python's `tarfile.add()`).
- Extracting a whole 7z that holds symlinks decodes it once instead of twice, when the
  call has no `filter=`.
- Listing a ZIP after reading `reader.info` takes about a quarter less time: the ZIP's
  index is read once instead of twice.
- Extracting many small files takes about a quarter less time: 1,000 files of 1 KB from
  a ZIP went from 0.22 s to 0.16 s on one machine.
- Zoo archives decode in Rust with archivey-speedups 0.3.0 or later: reading a 1.5 MB
  LZW file went from 0.39 s to 0.014 s on one machine, and a 0.6 MB LZH file from
  0.064 s to 0.005 s. LHA and ARJ need that version too: with an older one they decode
  in Python.
- Opening and reading a small file (up to 64 KB) with `open()` takes about half the
  time: 39 µs instead of 94 in a ZIP, 54 instead of 90 in an uncompressed TAR.

### Plugins

- Two installed packages can read the same format. A package whose manifest says
  `experimental = true` never becomes the default over another one, and a call chooses
  it with `FormatPolicy(replace={ContainerFormat("dwarfs"): "package-name"})` or
  `--reader dwarfs=package-name`. A package can also read archivey's own formats this
  way. For a compressed file type, the key is a `StreamFormat`:
  `replace={StreamFormat.GZIP: "package-name"}`. The plugin interface version is 1.3.
- `CodecHandler.member_name()` lets a compression format name the file inside, for
  formats that don't add an extension: `SETUP.EX_` holds `SETUP.EXE`.
- `ReaderContext.set_filetime()` sets a time from a Windows FILETIME, and `TimeField`
  includes `"ctime"`.
- `register_format()` and `register_codec()` raise `ArchiveyUsageError` for a signature
  that another format has. Before, the format registered first was the one found,
  without a word. Installed packages were refused already.
- `archivey.testing.FormatSample(cut_noticed=False)` is for a format that can't tell
  that a file was cut.

## [0.8.1] - 2027-01-01

A bug-fix release. Nothing in your code needs to change.

### Security

- `ListingLimits.max_metadata_bytes` also counts the comments and extra fields that come
  at the end of a ZIP read with `open_pipe()`. In 0.8.0, a crafted ZIP could make archivey
  keep more of them than the limit allows.

### Fixed

- Extracting with `OverwritePolicy.REPLACE` into a folder that holds a symlink back to
  that folder no longer deletes a file that it reports as extracted.
- After a `ResourceLimitError` for data that unpacks to far more than its size, every
  later read of that file raises the error too. Before, a program that caught it and read
  on could get data with a piece missing in the middle.
- Reading a cut or damaged file line by line gives the unfinished last line before the
  error, as reading it in pieces does. Before, that line was lost.
- After a Ctrl-C during a read, the next read goes on right after the last byte your
  program received, or raises `ArchiveyUsageError` if the data can't be read again. 0.8.0
  fixed only some of these cases.
- With `concurrent_operations=True`, a callback that reads the same archive raises
  `ArchiveyUsageError`. In some formats the program froze.
- Accented and Asian file names in a RAR made without a UTF-8 locale, as in many
  containers and scheduled jobs, are read as `unrar` reads them.
- `archivey test` exits with 1 for a DMG whose partition checksum fails. It said that all
  files were fine.
- archivey finds more in a makeself installer or a `.deb` that was cut short, with or
  without `salvage=True`. A `.deb` cut in its last bytes raises `TruncatedError`; it
  looked whole.
- A TAR with a number field that isn't a number, such as a size or a date made of a space,
  a digit and a letter, is refused as damaged. The field was read as 0.
- Good TAR files in conda packages built with rattler are no longer reported as ambiguous.
- Error messages say what to do about a web address, a kind of file that archivey doesn't
  read, and a file of zeros that the ratio limit refuses.
- Many smaller bugs.

### Performance

Against 0.8.0, timed on the same runner on 2026-12-31 (`main` at `463f0530`), every time in
the table of [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) moved by 6% or less, inside
the noise of one benchmark run. archivey takes 1.0 to 3.4 times as long as the standard
library or reference reader to read, and 1.7 to 10.7 times as long to list.

## [0.8.0] - 2026-12-31

archivey can now write archives, read from a pipe with `open_pipe()`, and decompress on
several cores. It reads most files in a ZIP about twice as fast as 0.7.0.

**To upgrade:** run your tests on 0.7.0 with `python -W error::DeprecationWarning` and
fix what it names. Then read "Breaking changes" below.

### Breaking changes

Names that 0.7 deprecated, and two that had no warning (the last two rows):

| Gone | Use |
|---|---|
| constants of formats that a package reads, such as `ArchiveFormat.CAB`, `ContainerFormat.ISO` and `StreamFormat.LZ4` | `archivey_package_formats.CAB`, or the name: `"cab"`, `ContainerFormat("iso")`, `StreamFormat("lz4")` |
| constants of methods that only a package decodes, such as `CompressionAlgorithm.LZ4` | `CompressionAlgorithm("lz4")` |
| `format="brotli"`, `"bzip3"`, `"lzop"`, `"snappy"`, `"unix_compress"` | `"br"`, `"bz3"`, `"lzo"`, `"sz"`, `"Z"` |
| `FormatPolicy(plugins=False)`, `FormatPolicy.plugins` | `providers={"archivey"}`, `FormatPolicy.providers` |
| iterating over `ContainerFormat`, `StreamFormat` or `OptionalLibrary`, `len()`, `X["NAME"]`, `X.__members__` | `archivey.core.list_known_formats()`, `list_known_libraries()` |
| the same on `CompressionAlgorithm` | the names in its documentation |
| `ArchiveMember.member_state_final` | nothing: `is_current` and `link_target_member` are settled when the loop over the members ends |
| `CodecCall.input_runs_on` (plugins) | nothing |

Pipes:

- A RAR can no longer be read from a source that cannot seek. It raises
  `StreamNotSeekableError`, as 7z and ISO do. Pass `allow_temp_copy=True` to
  `open_pipe()`, or copy the archive to a file first.
- In the loop over a ZIP read from a pipe, fields that only the index at the ZIP's end
  decides raise `ArchiveyUsageError`: `type`, `is_file`, `is_dir`, `is_link`, `mode`,
  `comment` and a few more. They used to hold a guess, so a symlink looked like a file.
  They are filled in when the loop ends, and an index that contradicts the members
  already read is a `CorruptionError`. `extract_all()` on such a ZIP raises
  `StreamNotSeekableError`. With `open_pipe(allow_temp_copy=True)` none of these limits
  apply. Test code that uses `open_pipe()` on a ZIP.

Folders, links and devices:

- `size`, `compression` and `hashes` mean the same in every format for a member that is
  not a file. A folder, a hard link and a device have `size` 0, no compression and no
  hash. A symlink's `size` is the length of its `link_target` in UTF-8 (in ZIP, 7z and
  RAR 1.5-4, the length the archive records). In TAR and the plugin formats their `size`
  was `None`, and a RAR hard link had its target's size. `compression` was `STORED` on a
  ZIP or RAR folder, a TAR hard link and a RAR5 link. Code that used `size is None` to
  tell a folder or a link from a file must read `type`.

Checking and reporting:

- `verify_all().ok` is `False`, and `archivey test` exits with 1, when the archive shows
  signs of damage that failed no check, such as a TAR cut between two members. The new
  `report.damage` lists them. An intact TAR whose writer left out the end marker fails
  too: to accept those from Python, ignore `ARCHIVE_EOF_MARKER_MISSING` in the
  `DiagnosticPolicy`.
- `DiagnosticContext` is a class, no longer a union of the 40. `archive_name`,
  `member_name` and `member_id` read as `None` on a context without the field, where
  they raised `AttributeError`. A type checker sees only the fields that every context
  has.
- `import *` binds fewer names: from `archivey.diagnostics` only the 11 that the module
  keeps, and two fewer each from `archivey.types` and `archivey.config`. Import an old
  name by its name (see Deprecated and Changed).

The `archivey` command and plugins:

- `--exclude` with a pattern that has no slash, such as `*.log`, matches in every
  folder, not only at the top of the archive. Write `/docs` for only the top one.
  Patterns that choose members did not change.
- `ReaderContext.open_nested` refuses an inner ZIP or RAR with
  `UnsupportedFeatureError`.

### Deprecated

These still work, with a `DeprecationWarning`:

- `open_archive(pipe=)`, until 0.9.0. Use `open_pipe()` in place of `pipe=True`, and
  leave `pipe=False` out.
- The 40 context classes in `archivey.diagnostics`, such as `ScanRaceContext`, until
  0.9.0. Read the fields of `diagnostic.context` without the class; the
  [table of fields](https://archivey-dev.github.io/archivey/api/#fields-of-each-code)
  lists them. Plugins import the 14 classes they may create, and `raw_name_to_base64`,
  from `archivey.formats`.
- `format_path_name` (use `str(path)`) and `validate_code_context` (nothing needed) in
  `archivey.diagnostics`, until 0.9.0.
- `archivey.types.EXTRA_RAR_EXTRACT_VERSION`, until 0.9.0. Use
  `RarExtra.EXTRACT_VERSION`, the same key.
- `ProcessIsolation.NATIVE_DECODERS`, until 0.9.0. Leave `process_isolation` at its
  default. `ArchiveyConfig.UNTRUSTED` still uses it, without a warning, and changes to
  the default, `KNOWN_CRASHES`, in 0.9.0.
- `archivey.formats.FormatReader`, for as long as the plugin interface is version 1. Use
  `IndexedReader` or `SequentialReader`.

### Added

- `open_pipe(source)` reads an archive once, from start to end, from a pipe, a socket or
  any other source that cannot seek. With `allow_temp_copy=True` it reads every format:
  a ZIP, or a format that needs to seek, is first copied to a temporary file, up to
  `SpoolLimits.max_bytes` (1 GiB by default).
- `ArchiveyConfig(decode_threads=4)` lets `stream_members()`, `extract_all()` and
  `verify_all()` decompress large deflated ZIP members, and 7z archives compressed with
  LZMA2, on several threads: about three times faster on four cores. `"auto"` uses one
  thread for each CPU. It is off by default in the library, and on in the `archivey`
  command.
- `extract_all(dest, on_problem="discard")` extracts the whole archive or nothing. If
  the call ends with an error, everything it wrote is removed. `dest` must be missing or
  empty. A TAR cut between two members raises `TruncatedError`.
- `ArchiveReader.read(member, max_bytes=...)` raises `ResourceLimitError` for a member
  that holds more, instead of reading it all into memory.
- `archivey-legacy-formats` reads Zoo archives (`.zoo`).
- `archivey extract` and `archivey test` take `--json`. Every command that reads an
  archive takes it from stdin when its name is `-`.

### Experimental

Any release may change these.

- The new module `archivey.writing` writes ZIP, and TAR plain or with gzip, bzip2, xz or
  zstd. `create_archive()` packs files, folders, bytes and streams, and copies the
  members of an archive you are reading. `create_stream()` compresses one file. A write
  that fails leaves no file behind. See [Creating archives](docs/writing.md).
- `archivey create` packs files and folders, and `archivey convert` writes an archive
  again in another format.
- For plugins, `archivey.formats.API_VERSION` is `(1, 2)`: base classes for a format's
  own streams that need only a `read(n)`, `ReaderContext.inflate()`, and other helpers.
- `archivey.speedups` and `archivey.testing`, which only plugins use, are now listed as
  experimental too.

### Changed

- Any release may now change or remove some tuning settings, such as the fields of
  `DetectionBudget`, without a warning first:
  [Versioning and stability](https://archivey-dev.github.io/archivey/versioning/) lists
  them.
- `RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE` and `INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE` in
  `archivey.config`, `DiagnosticCodeStr` in `archivey.diagnostics` and `BackendKindStr`
  in `archivey.types` are no longer public. They still import by name for now.
- `EXTENSION_FORMAT_UNCONFIRMED` moved from `DiagnosticGroup.DAMAGE` to `DETECTION`,
  because an intact empty TAR has it.
- A single compressed file from stdin that stores no name is called `data`, not
  `<stdin>.uncompressed`.

### Fixed

- RPM packages built before rpm 4.12 (CentOS 7 and older) list and read all of their
  files. 0.7.0 reported some as missing, or refused packages that were signed twice.
- Intact npm packages, TAR files with a line break in a name, and old Mac disk images
  with an `Applications` shortcut are no longer reported as damaged or ambiguous.
- After a Ctrl-C during a read, reading on from the same stream no longer skips bytes or
  misses a failed checksum.
- `salvage=True` no longer gives back the wrong part of a large file in a `.tar.gz` that
  is both damaged and cut short.
- Many other bugs.

### Performance

Against 0.7.0, timed on the same runner on 2026-12-30 (commit `5ef5c831`) with archives
of 400 files from 26 bytes to 2.4 MiB: reading a ZIP takes half the time, listing one a
third less and extracting one 23% less. Reading a TAR takes 15% less. Reading a
`.tar.gz` without the `seekable` extra takes 6 to 10% more, because archivey now keeps a
restart point at the start of a file. In return, reading its files in random order after
a listing takes less than half the time. Most other
cases moved by 3% or less. archivey takes 1.1 to 3.0 times as long as the standard
library or reference reader to read, and 1.5 to 10.2 times as long to list.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table. Outside those
cases:

- Reading 25,000 files of under 1 KB one by one takes about a quarter of the time for a
  ZIP and half for a TAR.
- `for line in stream` and `readline()` no longer read one byte at a time: a 1 MB text
  file in a ZIP takes about 0.1 seconds, not several.
- The first archive a program opens takes about a fifth less time to start.
- Files of a makeself installer written with `--base64` or `--ssl-encrypt` open out of
  order about four times faster.
- Encrypted RAR archives in the older format (RAR 2.9 to 4) open about 0.04 s faster for
  each password tried.
- Listing an old CD image from a URL, when its folders are spread over the disc, needs
  far fewer requests: 53 instead of 1,299 for one CD from 1997.
- `salvage=True` searches a damaged RAR for its next file about twice as fast.

## [0.7.0] - 2026-12-26

Most formats beyond the common ones are now read by five separate packages, and any
installed package can add formats of its own. `archivey[recommended]`, `archivey[all]`
and `archivey-cli` install all five, so with those you read everything you read in 0.6.

**To upgrade:** run your tests on 0.6.2 with `python -W error::DeprecationWarning` and
fix what it names. Then read "Breaking changes" below.

### Formats in separate packages

After a plain `pip install archivey`, these formats are recognised but not read: opening
one raises `PackageNotInstalledError`, which names the package to install. There is
nothing to import.

| Package | Reads |
|---|---|
| `archivey-package-formats` | RPM, Debian packages, CPIO, ar, XAR, macOS `.pkg` and `.xip`, CAB, makeself `.run` |
| `archivey-disk-images` | ISO and CD images, SquashFS |
| `archivey-dmg` | macOS `.dmg` |
| `archivey-legacy-formats` | LHA, ARJ, `.Z`, and the old ZIP methods Shrink, Reduce, Implode and DCL Implode |
| `archivey-compressors` | LZ4, mozlz4, Brotli, lzop, bzip3, Snappy |

If you install `archivey-compressors` by itself, add the library for LZ4 (`lz4`), Brotli
(`archivey-speedups` or `brotli`) or bzip3 (`bzip3`). `[recommended]` brings the first
two, and `archivey[bzip3]` the third.

### Breaking changes

Removed names, all deprecated in 0.6 except the last three:

| Gone | Use |
|---|---|
| names that had left the package root, such as `archivey.DecoderLimits` | their submodule: `archivey.config.DecoderLimits` |
| `extract_all(on_error=, on_blocked=, abort_on=)` and their enums, `NameCollisionError`, `NameRewrittenError`, `archivey extract --abort-on` | `on_problem=`, `--stop-on-error` |
| `encoding=` of `open_archive` and `ArchiveyFileSystem`, `ArchiveyConfig(zip_unflagged_fallback_encoding=)` | `ArchiveyConfig(fallback_encoding=)` |
| `ArchiveyConfig(rar_decompressor=, unrar_path=, unar_path=)` | `format_options=[RarOptions(...)]` |
| `ArchiveyConfig(use_indexed_bzip2=)` | `use_rapidgzip=` |
| `ArchiveyConfig(on_diagnostic=)` | `on_diagnostic=` of the call |
| the old names of the merged diagnostic codes | `SCAN_ENTRY_VANISHED`, `MEMBER_LOCAL_HEADER_DIFFERS`, `MEMBER_DATA_IGNORED` |
| `ENCODING_ARGUMENT_UNUSED`, `OptionalLibrary.PYCDLIB` | nothing: archivey no longer uses them |
| `OptionalLibrary.CRAMJAM`: archivey no longer uses cramjam for `.sz` files | archivey-speedups or compress-utils |
| `OptionalLibraryStr` | `str` |
| `FormatInfo.from_plugin`, `PluginContainer`, `PluginStream` | `info.provider`, `ArchiveFormat("zoo")`, `StreamFormat("lzham")` |

Installing:

- `[recommended]`, `[all]`, `archivey-cli` and, from Python 3.14, `[free-threaded]`
  install archivey-speedups in place of pyppmd, brotli, compress-utils and
  google-crc32c. If your program imports one of those, install it yourself. Platforms
  with no archivey-speedups wheel still get brotli, and pyppmd except on PyPy.
  [Install](docs/install.md) has the details.
- With archivey-speedups 0.2.0 or later, `exclude_libraries={"pyppmd"}` or `{"brotli"}`
  no longer refuses PPMd or Brotli. List `"archivey_speedups"` too.

Configuration and types:

- `ArchiveyConfig` takes keyword arguments only.
- `ContainerFormat`, `StreamFormat`, `OptionalLibrary` and `CompressionAlgorithm` are no
  longer enums, so that packages can add names. The constants work as before. A
  misspelled name is refused by the call that uses it, with `ArchiveyUsageError`.
- `FormatPolicy.COMMON` runs no other package's code, archivey's five included. To use
  one, list it in `providers=`. `FormatPolicy(only_libraries=)` turns off every package
  that it does not list, plugins too.
- `FormatPolicy(only=, exclude=)` no longer takes a plugin's format out of detection.
- `exclude_libraries=` and `only_libraries=` take import names, such as `"brotli"`, or
  the constants. `"bzip3"`, `"backports_zstd"` and `"compression_zstd"` are refused.
- For type checkers, `extra["zip.compress_type"]` is an `object`. Use the key's new
  constant to get the type.

Reading:

- `ArchiveInfo.is_encrypted` is `True` only when the list of members is encrypted. For
  the data, use `any(m.is_encrypted for m in archive.members())`. `archivey info` now
  calls the line `enc_headers`.
- `ArchiveMember.member_state_final` stays `False` when the member's details were not
  all read, for example because the reader closed early.
- `SEEK_INDEX_DEGRADED` means only a damaged index. One that archivey thinned to save
  memory is `SEEK_TABLE_THINNED`, which `STRICT` accepts.
- The `display_name` of a `.tar.Z` is `TAR_Z`.

Extracting:

- The default policy refuses a member name with DEL or a control character from U+0080
  to U+009F, which some terminals run as commands.
- On a disk that ignores letter case or accent forms, as on Windows and macOS, each path
  is written and reported under the first spelling the archive used.

### Deprecated

These still work, with a `DeprecationWarning`, and go in the next minor release:

- constants of the formats that moved, such as `ArchiveFormat.CAB`: use
  `archivey_package_formats.CAB` or `"cab"`;
- `CompressionAlgorithm` constants of the methods that only a package decodes, such as
  `LZ4`: use `CompressionAlgorithm("lz4")`, which is equal;
- `FormatPolicy(plugins=False)`: use `providers={"archivey"}`;
- iterating over the four types that were enums, `len()` and `X["NAME"]`: use
  `archivey.core.list_known_formats()` or `list_known_libraries()`.

### Added

- `open_nested(member)` opens an archive inside an archive, under the outer one's
  limits.
- `archivey hash` prints the SHA-256 of each file, for `sha256sum -c` to check.
- `archivey list`, `info` and `hash` take `--json`. `--exact` takes a name such as
  `a[1].txt` as it is, not as a pattern.
- An archive cut into `.part1`, `.part2` … opens from any one slice, in any format. So
  do sets of GNU `tar -M` volumes, and of CAB and ARJ volumes.
- Salvage mode reads damaged ZIP files, a 7z whose first bytes are lost, and damaged
  `.bz2`, `.xz`, `.gz`, `.lz`, `.zst` and `.lz4` files made of several parts.
- `ArchiveyConfig(fallback_encoding="auto")` guesses the encoding of old member names.
- `DiagnosticCode.group` sorts the codes. Those in `DiagnosticGroup.DAMAGE` mean that
  the archive is damaged or may be incomplete.
- Every key of `member.extra` and `info.extra` has a typed constant, such as
  `archivey.types.ZipExtra.COMPRESS_TYPE`.
- `archivey --version -v` and `archivey.formats.list_providers()` show the packages that
  add formats. `ARCHIVEY_PLUGIN_AUTOLOAD=0` keeps them from loading.
- `FormatDetectionError.unavailable_tiers` says which detection steps were skipped, and
  why.

### Changed

- `DiagnosticPolicy.STRICT` refuses more damaged files: a ZIP that two tools can read as
  two different archives, a cut ISO, and bytes after the end of a CAB, XAR or `.pkg`,
  among others.
- An error that your own stream raises comes out as itself, so `except ArchiveyError`
  does not catch it. An `EOFError` still means that the data ends early.
- Under the default policy, an extracted folder keeps the group and other permissions
  the archive stores, without write access. It was always `rwxr-xr-x`, which opened
  private folders to everyone.
- `max_entries` also counts the folders extraction makes on the way to a file.
- `[seekable]` needs rapidgzip 0.17.0 or later, and pyppmd, where it is used, must be
  1.3.3 or later.

### Fixed

- Reading a file by its name from a damaged compressed archive, such as a `.tar.gz`,
  could return wrong bytes with no error. It now raises the checksum error.
- One damaged block or header in a RAR no longer hides or breaks the files after it. A
  damaged directory in a SquashFS image, or header in an LHA or ARJ, no longer hides the
  rest either; the listing ends with `CorruptionError`.
- A wrong password on an old RAR (1.5 to 4) raises `EncryptionError`.
- With `overwrite="replace"`, a symlink that cannot be created no longer deletes the
  file it would have replaced.
- The cabinet inside a Windows installer is found, and an initramfs made of several CPIO
  archives lists all of its files.
- A remote file replaced while archivey reads it raises `SourceChangedError` in more
  cases.
- Many other bugs.

### Performance

Against 0.6.2, timed on the same runner on 2026-12-26 at commit `70cd5aa9`, most
standard benchmark cases moved by 5% or less. archivey takes 1.1 to 2.7 times as long as
the standard library or reference reader to read, and 1.6 to 12.0 times as long to list.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table. Outside those
cases:

- `import archivey` takes about a third less time.
- PPMd, Brotli, LHA, ARJ and the old ZIP methods decode in Rust with archivey-speedups
  0.2.0 or later. A 7z of many small PPMd members reads in about half the time.
- With `seekable_members=True`, seeking back in a compressed member no longer starts
  again from the beginning: an inner ZIP read in reverse order went from 28 s to 0.5 s.
- Reading the files of a solid 7z in order with `open()` or `read()` decompresses each
  block once. Reading only the last file of a 262 MB block takes 1.4 s, down from 5.7 s.
- Reading files of a `.deb` in a random order is much faster: 20 files of a 100 MB
  package went from 4 s to 0.1 s.
- Snappy decodes about 20% more slowly after a new install of `[recommended]`, unless
  you add compress-utils and google-crc32c.

### For plugin authors

The plugin API (`archivey.formats`) is still experimental. See
[Adding a format](docs/adding-a-format.md).

- New: a manifest file, with which archivey finds your format with no call in the
  program; codecs, volume sets and listing limits; and `archivey.testing`, which checks
  a reader against damaged, cut and hostile archives.
- **Breaking:** an `IndexedReader` sets `listing_cost`, a `ListingCost`, in place of
  `member_list_upfront`.
- **Breaking:** a plugin that breaks the interface while an archive is read raises
  `archivey.exceptions.PluginError`.
- **Breaking:** a format's extension must not have a `/` or `\` in it.

## [0.6.2] - 2026-12-15

A patch release: faster ZIP listing, and fixes for extraction results on
case-insensitive disks and for plugin streams that return too many bytes.

### Fixed

- On a case-insensitive disk (macOS, Windows), extracting with
  `OverwritePolicy.REPLACE` and `ExtractionPolicy.TRUSTED` reports a member as
  `OVERWRITTEN` when a later member whose name differs only in case removed its file
  or folder and left nothing of it there, such as a symlink then refused as a loop.
  Before, it still reported `EXTRACTED`.
- Other bugs: a plugin's member stream, or a caller's own file object, that returns
  more bytes than a read asked for raises `ValueError` instead of reporting the archive
  as damaged; and on Windows, extraction warnings name folders without the `\\?\`
  prefix.

### Performance

Against 0.6.1, timed beside it on the same runner on 2026-12-15 at commit `de524827`,
no case's time moved by more than 6%, inside the noise of one benchmark run. archivey
takes 1.1 to 2.6 times as long as the standard library or reference reader to read, and
1.6 to 11.0 times as long to list; the ratios above 4 are archives that list in under 1.5 ms.
Listing a ZIP of 25,000 small files takes about 9% fewer CPU instructions and about 19%
less peak Python memory. A ZIP member's `hashes` is now a read-only mapping rather than
a `dict`; copy it with `dict(member.hashes)` to change it.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.6.1] - 2026-12-13

A patch release: one security fix for reading a ZIP from a pipe, extraction fixes on
case-insensitive disks, and Snappy files written by Firefox.

### Security

- Reading a ZIP from a pipe, archivey decodes only the start of each bzip2 member it
  skips, as it already did for other methods. Before, each one decoded a whole bzip2
  block, up to 46.6 MB from a few dozen bytes, and no limit counted it.

### Fixed

- archivey reads Snappy files written by Firefox, whose block checksums skip the
  specification's last step. 0.6.0 refused them as damaged.
- On a case-insensitive disk (macOS, Windows), extracting a TAR whose members repeat a
  name in different cases no longer deletes a member right after writing it, and
  streaming extraction no longer links a hard link to the wrong member's data.
- Other bugs: `verify_all()` now reports what the listing found (a TAR with no
  end-of-archive blocks) also when the members were listed before the call; the mapper
  from `ArchiveyFileSystem.get_mapper()` raises a callback's own exception as itself;
  and a few rarer stream, verification and extraction cases.

### Performance

Against 0.6.0, timed beside it on the same runner on 2026-12-12 at commit `b26ab372`,
reading members of a solid 7z archive out of order takes 16% less time, and every other
case moved by 7% or less, inside the noise of one benchmark run. archivey takes 1.1 to
3.6 times as long as the standard library or reference reader to read, and 1.5 to 11.0
times as long to list; the ratios above 4 are archives that list in under 2.5 ms.
Reading a ZIP from a pipe decodes each small deflated member (64 KiB or less) in one
step instead of through a streaming decoder, as reading from a file already did.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.6.0] - 2026-12-10

A minor release: macOS disk images, salvage mode for damaged archives, a smaller
package root and a tidier configuration, and archivey-speedups, a separate package of
faster decoders. Several changes are breaking; reading from a pipe now needs
`pipe=True`. Each one is marked **Breaking** below.

### Added

- archivey reads macOS disk images (`.dmg`): HFS+ and APFS volumes, compressed and
  password-encrypted images included. 0.5 recognised a `.dmg` and refused it.
- Salvage mode, `ArchiveyConfig(salvage=SalvageLimits())`, searches past damage for
  more members: TAR, CPIO and ar (also inside bzip2 or xz), RAR and 7z. Each member it
  finds is flagged, and each stretch it skips is reported. The CLI turns it on with
  `--salvage` ([Reading a damaged archive](docs/cli.md#reading-a-damaged-archive)).
- `archivey --version -v` shows which formats the install can read, and which packages
  would make one faster (`FormatAvailability.faster_with`).
- `open_archive(on_source_read=)` and `open_stream(on_source_read=)` report how far
  archivey has read the archive's own file or URL. The CLI shows this progress.
- `ArchiveyConfig(fallback_encoding=)` names the codec for member names that are not
  valid UTF-8 and whose archive declares no encoding, in every format.
  `ArchiveMember.name_encoding` names the codec that was used.
- `ArchiveyConfig(format_options=[...])` holds the settings of single formats, such as
  `archivey.config.RarOptions`.
- `ArchiveyConfig.UNTRUSTED`, the settings for files you didn't make, such as uploads.
- archivey-speedups, a separate package (`pip install archivey-speedups`), has Rust
  versions of decoders archivey otherwise runs in Python. archivey uses it whenever it
  is installed, with the same results and errors
  ([Install](docs/install.md#faster-decoders-archivey-speedups)).

### Experimental

- `PluginContainer` and `PluginStream` left the package root with no deprecation
  release; import them from `archivey.types`.
- Plugins can let a seek start at a block of a compressed stream
  ([Adding a format](docs/adding-a-format.md#seeking-to-a-block)), use archivey's own xz
  decoder (`CodecCall.core_decompressor`), read encrypted archives with the caller's
  passwords ([Adding a format](docs/adding-a-format.md#encrypted-archives)), use
  archivey-speedups' decoders (`archivey.speedups`), and get the names extraction would
  write (`archivey.formats.collision_key()`, `extracted_segments()`).

### Changed

- **Breaking:** `open_archive` reads a source that can't seek (a pipe, a socket, an HTTP
  response, a `stream_members()` stream) only with the new `pipe=True`.
  `streaming=True` alone now raises `StreamNotSeekableError` for such a source. The CLI
  opens a piped stdin this way by itself.
- **Breaking:** `ArchiveyConfig.recover_partial_data` takes a `PartialDataRecovery`:
  `True` is now `BEFORE_DAMAGE` and `False` is `OFF`.
- **Breaking:** `extract_all()` takes one setting for problems, `on_problem=`:
  `"stop"`, `"finish"` (the default), `"continue"` or `"keep_partial"`. A damaged member
  no longer stops the run at once; pass `on_problem="stop"` for that.
- **Breaking:** with `concurrent_operations=True`, `stream_members()`, `extract_all()`
  and `verify_all()` no longer run beside other calls on the same reader; such a call
  raises `ArchiveyUsageError`. Several open member streams, and `open()`, `read()`,
  `get()` and `members()` from several threads, work as before.
- **Breaking:** `reader.close()` never waits for another thread: it marks the reader
  closed and returns, and calls still running raise at their next check. `close()` from
  a callback of the reader's own call stops that call, which is how to cancel an
  `extract_all()`.
- **Breaking:** a call on a `stream_members()` stream after the pass has moved on raises
  `ArchiveyUsageError` in every format; TAR and ZIP raised `ValueError`. A call on a
  member stream that is already in a call, from another thread or a callback, raises
  `ArchiveyUsageError` too.
- **Breaking:** seven diagnostic codes are now three: `SCAN_ENTRY_VANISHED`,
  `MEMBER_LOCAL_HEADER_DIFFERS` and `MEMBER_DATA_IGNORED`. The old names still work in
  0.6 (see Deprecated).
- **Breaking:** `MEMBER_NAME_ENCODING_INFERRED` is now `MEMBER_NAME_FALLBACK_ENCODING`,
  emitted for any name decoded by the fallback codec; `DiagnosticPolicy.STRICT` no
  longer refuses it. A ZIP name whose UTF-8 flag is wrong is reported as the new
  `MEMBER_NAME_ENCODING_MISMATCH`, which `STRICT` refuses.
- **Breaking:** `from archivey import *` binds only the 31 names the package root keeps
  (see Deprecated).
- **Breaking:** a plugin's `probe` returns a `DetectionConfidence`, not a bool: replace
  `True` with `PROBABLE` and `False` with `REJECTED`.
- **Breaking:** `ArchiveyConfig.use_rapidgzip` decides bzip2 too, so
  `use_rapidgzip="off"` keeps rapidgzip away from bzip2 as well.
- **Breaking:** the deprecated `ArchiveyConfig` fields `zip_unflagged_fallback_encoding`,
  `rar_decompressor`, `unrar_path` and `unar_path` read back as `None`; read the value
  from `fallback_encoding` or `format_options`.
- ISO images are read by archivey's own parser, and pycdlib is no longer used.
- A damaged member header no longer ends the listing of a RAR or TAR archive, or of a
  ZIP read from a pipe, when the header's sizes lead to an intact header. The damaged
  member is listed and reports `MEMBER_HEADER_DAMAGED`.
- A ZIP whose central directory lists entries out of file order lists its members in
  the order of their data, as a read from a pipe does.
- A 7z with a zeroed start header, as an interrupted 7-Zip write leaves it, opens as
  7-Zip opens it.
- A streaming pass over a format with an index (ZIP, 7z, RAR, ISO, CAB and others) reads
  the whole index before its first member.

### Deprecated

All of these keep working in 0.6 with a `DeprecationWarning` that names the
replacement, and 0.7.0 removes them.

- The package root keeps 31 names; the other names come from the submodule that defines
  them, such as `archivey.config.DecoderLimits` or `archivey.exceptions.ReadError`. The
  [API page](docs/api.md) heads each entry with its full name.
- The old names and values of the merged diagnostic codes.
- `extract_all(on_error=, on_blocked=, abort_on=)` and `archivey extract --abort-on`;
  use `on_problem=` and `--stop-on-error`.
- `ArchiveyConfig(rar_decompressor=, unrar_path=, unar_path=)`; use
  `format_options=[RarOptions(...)]`.
- `open_archive(encoding=)`, `ArchiveyFileSystem(encoding=)` and
  `ArchiveyConfig(zip_unflagged_fallback_encoding=)`; use
  `ArchiveyConfig(fallback_encoding=)`.
- `ArchiveyConfig.use_indexed_bzip2`; use `use_rapidgzip`.
- `ArchiveyConfig(on_diagnostic=)`; pass `on_diagnostic=` to `open_archive`,
  `open_stream`, `detect_format` or `ArchiveyFileSystem`.
- `OptionalLibrary.PYCDLIB`, which no longer has an effect.

### Removed

- **Breaking:** `ArchiveyConfig.rar_allow_glob_member_concatenation`, deprecated with no
  effect in 0.4.0.

### Security

- Extracting into the current directory (`"."`), a member could be written through a
  symlink that the same extraction had created. It is refused there, as for any other
  destination.
- On Windows, where `a.` and `a` name the same file, a symlink could lead out of the
  destination through `a.`. It is checked again now.

### Fixed

- Many other bugs, most found by sweeps of the ZIP, extraction, stream and CLI code.

### Performance

Against 0.5.1, reading and listing take about as long: from 1% longer to read TAR and
ZIP archives to 10% longer for some listings, inside the noise of one benchmark run.
Reading a solid RAR archive in order takes 15% less time, opening a RAR archive on
Windows without `unrar` about 50 ms less, and listing an ISO image 9 to 18% less.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.5.1] - 2026-11-20

A patch release with fixes for reading archives from a URL.

### Added

- For a URL, `archivey --track-io` reports how many range requests archivey made and how
  many bytes they fetched, in total and as a share of the archive's size.

### Fixed

- Reading an archive from a URL: a server that answers a range request with the whole
  file no longer costs the whole file in memory, and an occasional such answer is asked
  again; a server that sends each range in several parts is read to the end; a file
  replaced or cut short on the server while it is read raises `SourceChangedError`; and
  a few malformed answers raise an `OSError` instead of another library's error.

### Performance

From a benchmark run on 2026-11-20 at commit `7512aff1`, archivey takes 1.1 to 3.5 times
as long as the standard library or reference reader to read, and 1.5 to 11.0 times as
long to list; the ratios above 4 are archives that list in under 2.5 ms. Against 0.5.0,
timed beside it on the same runner, no case changed by more than 5%, and this release
changes no decoder or format reader. Listing an ISO image from a URL takes fewer
requests: a 488 MB CD image from archive.org went from 18 requests and 5.2 MB fetched to
6 requests and 2.9 MB.

[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.5.0] - 2026-11-19

A minor release: the UDF file system of DVD and Blu-ray images, spanned ZIP sets, the
files inside macOS installer packages, Snappy files, URLs as the command's archive
argument, compress-utils in place of python-lzo, and fixes from a sweep of the new code.

### Added

- archivey reads the UDF file system of ISO images, DVD and Blu-ray images included, and
  images that hold only UDF, which are read without `pycdlib`.
- ZIP sets spanned by `zip -s` or WinZip (`name.z01`, `name.z02`, …, `name.zip`) are
  read, opened from any part when all parts are in one folder. Before, they were
  refused.
- macOS installer packages (`.pkg`, `.mpkg`) and Xcode archives (`.xip`) are a new
  format, `ArchiveFormat.PKG`. They list the files inside their payloads, each under a
  folder named after its payload, as `pkgutil --expand-full` unpacks them.
- Snappy framed files (`.sz`, `.tar.sz`) are a built-in format: `StreamFormat.SNAPPY`,
  `ArchiveFormat.SNAPPY` and `CompressionAlgorithm.SNAPPY`. They need no package; with
  `[recommended]`, compress-utils and google-crc32c make them faster.
- The `archivey` command takes a URL as its archive argument (`archivey list
  https://…/data.zip`, `archivey x s3://bucket/a.tar.zst`) and reads it through
  fsspec. The `archivey-cli` package now installs fsspec and aiohttp, so HTTP(S) URLs
  work with nothing else installed.
- A raw CD image (`.bin`) read without its `.cue`, from a stream or from a path with no
  sheet beside it, lists the session an operating system would mount, as it already did
  beside its sheet. When the sector addresses can't place a later session, the first is
  read and the new diagnostic `ARCHIVE_UNREAD_SESSION` reports the one left out.
- ZIP members compressed with method 20, Zstandard's first method number, are read as
  Zstandard.
- XAR file and table-of-contents checksums in SHA-224 and SHA-384 are checked, with the
  new `HashAlgorithm.SHA224` and `HashAlgorithm.SHA384`.
- A ZIP64 extra field whose values differ from the entry's own values, in an entry that
  does not use it, is reported as `MEMBER_HEADER_AMBIGUOUS` with the new ambiguity
  `"zip64_unused"`.
- `DetectionBudget.max_probe_forward_bytes` sets how far detection may read ahead on a
  source that cannot seek to check a Brotli stream's framing.

### Changed

- **Breaking:** compress-utils replaces python-lzo as the optional LZO1X decoder, and
  `OptionalLibrary.LZO` is replaced by `OptionalLibrary.COMPRESS_UTILS`. compress-utils
  and google-crc32c join `[recommended]`, and compress-utils joins `[free-threaded]` on
  Python 3.14 and later. An LZO1X end marker of a length other than 3, which no writer
  produces, is refused.
- A `.pkg` or `.xip` file is detected as `ArchiveFormat.PKG` instead of `XAR`, and lists
  its payloads' files instead of the payloads themselves. `format=ArchiveFormat.XAR`
  gives the earlier view.
- When an ISO image holds several file trees, the names come from Rock Ridge, then UDF,
  then Joliet, then the plain ISO 9660 names, so an image with UDF and Joliet now lists
  its UDF names.
- Joliet file names are listed without their `;1` version suffix, as plain ISO 9660 names
  already were.
- A backward seek in an lzop, legacy LZ4, Snappy or multi-frame LZ4 file resumes at the
  block or frame it lands in, instead of decoding again from the start of the file.

### Security

- A member whose path goes through a symlink that the same extraction created is
  refused, under every policy, `TRUSTED` included, also when the path reaches that link
  through a symlink that was already in the destination.
- When a later copy of a name replaced an earlier directory copy, the directory removed
  was the one the name led to at that time, which a symlink could point at the caller's
  own directory or, under `TRUSTED`, a directory outside the destination. The copy is
  now removed where it was written.
- `ListingLimits.max_decoded_bytes` counts the bytes decoded by every level of a nested
  archive together. Before, each archive opened inside another had its own allowance.

### Fixed

- A few other bugs, among them a hard link that, on a case-insensitive file system, got
  the bytes of a file that replaced its source under another spelling, and data from a
  source of unknown size taken for Brotli without a check of its framing.

### Performance

From a benchmark run on 2026-11-19 at commit `b5c7a01a`, archivey takes 1.1 to 3.4 times
as long as the standard library or reference reader to read, and 1.5 to 10.9 times as
long to list; the ratios above 4 are archives that list in under 2.5 ms. Against 0.4.1,
timed beside it on the same runner:

- Listing a 7z archive with many members measured about 10% less time on the runner,
  but a local check that alternated the two versions found no difference, so it is
  noise.
- Reading a `.Z` file of text takes about 7% less time, from the faster LZW decoder.
- Reading a `.Z` file of highly repetitive data measured 22% slower by the fastest round,
  but its rounds spread from 129 to 199 ms on both sides, and the middle rounds differ
  by 3%, so it is noise. The other cases are within about 5%.

[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.4.1] - 2026-11-17

A patch release: RAR archives read from a pipe, bzip2 and xz blocks checked before
their bytes are handed out, makeself installers read in more of their forms, faster
listing and small reads, and fixes from a sweep of the 0.4.0 code.

### Added

- With `streaming=True` and RARLAB `unrar` 7.00 or later, `stream_members()` and
  `extract_all()` read a single-volume RAR archive from a pipe, a socket or any other
  source that cannot seek. Before, RAR was refused there.
- makeself installers written with `--ssl-encrypt` are decrypted with `password=`
  instead of refused.
- A compressed TAR (gzip, bzip2, xz, zstd, LZ4 or lzip) behind a `#!` shell script,
  such as a CPack STGZ installer, is found and read.

### Changed

- RAR reads from a stream source no longer copy a whole member or archive to a
  temporary file, and are no longer refused when that copy would pass
  `SpoolLimits.max_bytes`. With `unrar` 7.00 or later, archivey feeds `unrar` rolling
  16 MiB volumes, so the disk use peaks at one volume.
- bzip2 hands out a block's bytes only after the block's CRC passes, so a damaged block
  gives none of its bytes, where before up to about 900 kB of it came out before the
  error. Each block is also a seek point. A block held back for its check counts
  against `DecoderLimits.max_decoder_memory`.
- A file in a `.tar.bz2`, a `.tar.bz3` or a `.tar.xz` written in several blocks reaches
  `verified == CHECKSUM` once every block its data lies in passes its check, instead of
  when the whole stream ends. A `.tar.bz2` read through the bzip2 accelerator still
  waits for the end.
- A single-file member (`.gz`, `.bz2`, `.xz`, `.lzma`, `.lz`, zlib, zstd, LZ4, Brotli,
  lzop, `.Z`, bzip3) lists its stream's method in `member.compression`, the same method a
  ZIP or 7z member compressed that way lists. The new `CompressionAlgorithm.LZW` and
  `CompressionAlgorithm.BZIP3` name the methods of `.Z` and bzip3, and `exclude=` takes
  them too. uuencode and base64 are encodings and still list `()`.
- `seek(0, SEEK_END)` on a member whose recorded size is small is held to the ratio
  limit, as a read is.
- When no format is detected, the error names every format the leading-bytes scan
  looked for.

### Security

- `FormatPolicy(exclude={CompressionAlgorithm.LZMA2})` also refuses xz, which always
  holds LZMA2 data, and `exclude={BCJ}` or `exclude={DELTA}` stops an xz read at the
  first block that declares that filter. Before, both were decoded.
- A symlink target stored as member data (ZIP, 7z, RAR4) that went over
  `ListingLimits.max_metadata_bytes`, or failed the control-character check, stayed on
  the member uncounted, so a later listing could pass the cap.
- A Debian package whose data symlinks lead into `DEBIAN/` is refused, as a data name
  that extracts there already was.
- A makeself header that sets a variable the reader uses on a line the reader skips, so
  that the shell and the listing would disagree on where the payloads are, is refused.
  A header that lists more payloads than `ListingLimits.max_members` is refused before
  any payload is read.

### Fixed

- A hard link whose source is not extracted is made at its place in archive order as
  an empty file, then filled from the source in a second pass, as GNU tar does. Later
  members meet it on disk as they would meet the link, which fixes the cases where a
  held-back link landed somewhere other than where the link would have been made.
- About fifteen other bugs found by a sweep of the 0.4.0 code, among them cue sheets
  with a `FILE` that holds no `TRACK` refused, and a long uuencode line or a MacLHA
  member no longer costing far more time than its size.

### Performance

From two benchmark runs on 2026-11-18 at commit `2f0db5d8`, archivey takes 1.0 to 3.5
times as long as the standard library or reference reader to read, and 1.6 to 11.4 times
as long to list; the ratios above 4 are archives that list in under 2 ms. Against 0.4.0:

- Reading a `.gz` file takes about 7% less time, and reading a `.Z` file of highly
  repetitive data about 18% less. Listing a 7z archive with many members takes about 11%
  less.
- Reading a `.tar.bz2` file through the optional accelerator takes about 10% longer. The
  other cases are within about 6%, apart from one 7z listing case that measured 11% more
  here and 19% less in a run the day before, which is noise.

Against 0.3.0, timed beside 0.4.1 in the second run, this recovers most of what 0.4.0
lost:

- Reading a `.gz` file takes about 9% longer, where 0.4.0 took about 20% longer. Listing
  a 7z archive takes 3 to 7% longer, against 10 to 15% in 0.4.0. Reading a `.Z` file of
  highly repetitive data takes less time, where 0.4.0 took 40% longer.
- Listing a RAR archive still takes 13 to 19% longer, a slowdown that came with 0.4.0.
  The other cases are within about 9%.

[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full tables.

## [0.4.0] - 2026-11-15

A minor release: more formats built in, archives read by range from fsspec URLs and
browsed as an `archivey://` file system, self-extracting programs read the way their own
tools read them, limits that hold across nested archives, and the 0.3.0 deprecations
removed.

### Added

- archivey reads RPM packages, Debian packages (`.deb`, listed as the files they
  install), Microsoft cabinets (`.cab`, with a pure-Python LZX decoder), XAR archives
  and macOS `.pkg` files, LHA and LZH archives (`.lzh`, `.lha`), ARJ archives (`.arj`),
  raw CD images (`.bin` with a Mode 1 or Mode 2 Form 1 data track, or a whole disc
  through its `.cue` sheet), makeself installers (`.run`), uuencode and base64 text
  (`.uu`, `.b64`, so a `.tar.uu` lists the tar) and Firefox `.mozlz4` files as built-in
  formats. bzip3 files (`.bz3`, `.tar.bz3`) need the new `[bzip3]` extra.
- ZIP members compressed with Reduce (methods 2 to 5) and PKWARE DCL Implode (method 10)
  are supported, so archivey now reads every compression method that DOS-era ZIP writers
  used.
- `open_archive()`, `open_stream()` and `detect_format()` accept an fsspec `OpenFile`
  (what `fsspec.open(url)` returns) and read it with range requests. A multi-volume set
  is passed as a list of them. `ArchiveyConfig.max_read_through` sets how large a gap a
  read fetches through before it starts a new request. `SourceChangedError` is raised
  when the remote object gets shorter while it is being read. Credentials in a URL never
  appear in names or messages.
- `archivey.fsspec.ArchiveyFileSystem` presents an archive as a read-only fsspec file
  system, under the `archivey://` protocol, so pandas, pyarrow, dask and other fsspec
  users can open its members by path.
- Self-extracting programs: detection looks first for the archive where a Windows, Linux
  or macOS program's own image ends. It finds a ZIP far behind a Windows stub from the
  ZIP's end record, and it stops reading a signed Windows program's archive where the
  signature starts. LHA and ARJ archives behind a DOS or Windows stub are found too.
  `FormatInfo.prefixed` says whether the archive comes after other bytes, and
  `FormatInfo.payload_end` says where a signature starts.
- `open_archive(..., parent=reader)` opens an archive found inside another as part of
  the outer reader's nest. Every level then counts against one member total, one ratio
  against the outermost archive's size, and the new
  `DecoderLimits.max_nest_decoded_bytes` when you set it.
- `ListingLimits.max_decoded_bytes` caps the bytes one listing decodes on its own (a
  `.tar.gz` listing decodes all of it), 4 GiB by default.
- `FormatPolicy.COMMON` is a ready-made policy for files you did not make, such as
  uploads: ZIP, TAR, RAR, 7z and gzip, bzip2, xz and zstd files, without the ZIP methods
  only PKZIP 1.x and earlier wrote. `FormatPolicy(exclude=)` also takes
  `CompressionAlgorithm` values, to refuse members compressed with them.
  `FormatPolicy(only_libraries=)` is the allowlist form of `exclude_libraries=`, and
  `FormatPolicy.allows_library()` answers for both.
- `ArchiveyConfig.unrar_path` and `unar_path` pin the one RAR program archivey runs,
  with no `PATH` lookup. On Windows, archivey finds `UnRAR.exe` in WinRAR's install
  folder when `PATH` has none.
- `ArchiveyConfig.recover_partial_data=False` skips decoding damaged data again to
  recover the bytes before the damage, so a read of a damaged member fails sooner.
- A backward seek in gzip, zlib or raw DEFLATE data, ZIP members included, resumes from
  points archivey records about every MiB, without rapidgzip. mgzip files seek by their
  member sizes, as BGZF files do. A member read from a compressed TAR after the listing
  resumes from the nearest recorded point instead of decoding the archive again from its
  start, xz included even when the file has no usable index.
- `ExtractionReport` and `MemberListReport` gain `ok` and `raise_for_failure()`, which
  answer whether every member was extracted or listed.
- New diagnostics: `SOLID_OPEN_REDECOMPRESSES` (opening members of a solid 7z or RAR
  archive out of order decodes data again), `DETECTION_DECODER_LIMITED` (detection
  skipped a probe that needed more than `max_decoder_memory`), `MEMBER_LOCAL_OFFSET_SHIFTED`
  and `MEMBER_NAME_DUPLICATE_UNEXPECTED` (both in `ARCHIVE_INTEGRITY_CODES`),
  `SOURCE_CHANGE_UNDETECTABLE` and `MEMBER_PATH_REFUSED`.
- `HashAlgorithm` gains `MD5`, `SHA1`, `SHA256` and `SHA512`, for the digests RPM and
  XAR record.
- `ArchiveyConfig` and `ArchiveFormat` are typed to take the string spellings the docs
  show (`ArchiveyConfig(process_isolation="none")`), through new `Literal` aliases:
  `AcceleratorModeStr`, `ProcessIsolationStr` and `RarDecompressorStr` in
  `archivey.config`, `DetectionBudgetPresetStr` in `archivey.detection_cost`, and
  `ContainerFormatStr` and `StreamFormatStr` in `archivey.types`.

### Experimental

- Plugin interface: `IndexedFormatHandler` (with `non_seekable_reason`) now holds
  `open()`, which `FormatHandler` no longer has, and `register_format()` takes an
  `IndexedFormatHandler` or a `SequentialFormatHandler`. Plugin readers yield names as
  stored and archivey normalizes them, so `stored_name` is gone from `MemberRecord`,
  `MemberSpan` and `ReaderContext.hold()`. New: `ForwardStream.take()`,
  `ReaderContext.open_nested()` (an archive stored inside a member),
  `ReaderContext.charge_metadata()`, `MemberData.ranges` and
  `SequentialReader.data_on_demand`.
- Verification: `verify_all()` returns a `VerifyReport`. Its `failures` are the
  `(member, error)` pairs it returned before, `structure_error` holds damage that stopped
  the walk (a ZIP cut inside its central directory, say), and `ok` and
  `raise_for_failure()` answer for both.
- `reader.backends_used` lists what a reader ran to read its archive: each reader, codec,
  library and external program, with what it was used for.

### Changed

- **Breaking:** `extract_all()` raises `FilterRejectionError` when a safety check
  refused a member. The other members are still extracted first, and the error carries
  the full report in `.report`. Pass `on_blocked="skip"` (the new `OnBlocked` enum) to
  get the report back without raising, as before.
- **Breaking:** a RAR program that cannot start for lack of system resources raises
  `ResourceUnavailableError`, and a command line that is too long raises `ReadError`,
  instead of `PackageNotInstalledError` for both.
- **Breaking:** the boolean flags of the public functions (`open_archive(streaming=,
  seekable_members=, concurrent_operations=)`, `open_stream(seekable=)`,
  `detect_format(follow_stub_volumes=)`, `extract_all(dry_run=)`,
  `ArchiveStream.verify(password_only=)` and the rest) refuse a value that is not a
  `bool` with a `TypeError`, as `ArchiveyConfig`'s switches already did. Before, a
  string such as `"false"` counted as true.
- **Breaking:** a truth test (`if report:`) on an `ExtractionReport` or a
  `MemberListReport` raises `TypeError`. A report's truth was its length, so a failed
  extraction read as true. Use `report.ok`.
- `ArchiveyConfig`'s accelerator conflicts (`ON` with `process_isolation=NONE`, or with
  rapidgzip excluded by the format policy) raise an `ArchiveyUsageError` that is also a
  `ValueError`.
- `ExtractionPolicy.TRUSTED` writes a symlink whose target starts at `/` as stored, as
  GNU tar does for a root filesystem image. `STRICT` and `STANDARD` still refuse it, and
  no policy writes anything through such a link.
- A hard link's `link_target` is normalized in every format, so it equals the listed
  name of the member it links to (TAR's `./b` lists as `b`). A target that ends in `/`
  keeps it, and resolves only to a directory.
- A file in a directory source on procfs or sysfs lists with `size=None` and reads to
  its end. Anywhere else, a file that grew past its listed size, 0 included, is refused.
- RAR: `unrar` reads each member through a small archive that holds only what that
  member needs. No member name reaches `unrar` any more, so names with wildcards,
  backslashes or tens of thousands of characters read without a config switch. A RAR opened
  from a file object copies only the data a member needs instead of the whole archive.
  Passes over many small members read them in batches.
- ZIP: when bytes are missing from the middle of an archive, the members before the gap
  are read from their stored offsets instead of failing with the rest.
- An ISO image whose directory padding is damaged opens with an `ARCHIVE_TRAILING_DATA`
  warning instead of raising `CorruptionError`. `DiagnosticPolicy.STRICT` still refuses
  it.
- Detection holds its probes to `DecoderLimits.max_decoder_memory`.
- A 7z AES password is confirmed from the padding of the last encrypted block where the
  archive allows it, without decoding the folder.
- A `.zz` file holding several zlib streams under one final checksum that covers all of
  them reads differently under `use_rapidgzip=ON`. This is now a documented difference:
  the 0.3.0 check for it cost about 45% of a decode.
- The `[recommended]` extra asks for `pyppmd` below 2.0 until archivey supports 2.0's
  new decoder.

### Deprecated

- `ArchiveyConfig.rar_allow_glob_member_concatenation` has no effect, and setting it
  `True` warns. Removed in 0.5.0.

### Removed

- The ratio fields of `ExtractionLimits` (`max_ratio`, `ratio_activation_threshold`,
  `live_ratio_activation_threshold`), deprecated in 0.3.0: set them on `DecoderLimits`.
  `ExtractionLimits.UNLIMITED` now lifts only the byte and entry caps, and
  `max_entries` is keyword-only. Add `DecoderLimits(max_ratio=None)` to the reader's
  config to lift the ratio too.
- Building `ArchiveStream` or `MemberPass` yourself, or through a subclass that leaves
  an abstract method unimplemented (deprecated in 0.3.0), now raises `TypeError`. Get
  one from `open()`, `stream_members()` or `open_stream()`.

### Security

- When an archive's path holds `*` or `?`, archivey links it under a fixed name before
  `unrar` reads it, because `unrar` expands wildcards in the archive name. Before this,
  a planted archive beside the real one could mix its members into the output, and a
  matching FIFO could hang the read. The archive's directory no longer reaches `unrar`'s
  command line either.
- `open_stream()` is held to `DecoderLimits.max_ratio`, as a member read is, so a bare
  `.gz` or `.bz2` bomb that `open_archive()` refuses no longer decodes in full through
  it.
- Each hard link, symlink or RAR file copy that a read follows counts its bytes against
  the archive-wide ratio limit. Before, links to one file counted its bytes once, so a
  `.tar.gz` of one file and many hard links could be read out far past `max_ratio`.
- PAX records and their entries count against `ListingLimits.max_metadata_bytes` by
  what they keep.
- Errors about a `password=` value of the wrong type no longer print the value.

### Fixed

- For a ZIP or 7z archive behind a self-extracting stub, every offset in an error or
  diagnostic now counts from the start of the file, stub included, as RAR's already did.
- About 40 bugs found since 0.3.0, most of them by fuzzing each reader and by comparing
  archivey with each format's official tool on real archives.

### Performance

From one benchmark run on 2026-11-15 at commit `14a36e8a`, archivey takes 1.1 to 3.6
times as long as the standard library or reference reader to read, and 1.2 to 12.6 times
as long to list; the ratios above 4 are archives that list in under 2 ms. Against 0.3.0:

- Reading many small ZIP members takes about half the time (4 000 members, measured on
  2026-11-09), and extracting many hard links to one file takes linear time instead of
  quadratic.
- In the 2026-11-15 run, which timed 0.3.0 beside 0.4.0, listing a RAR archive takes 20
  to 30% longer and listing a 7z archive 10 to 15% longer. Reading a `.Z` file of highly
  repetitive data takes about 40% longer. The other cases are within about 10%.

[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.3.0] - 2026-11-04

A minor release: new formats built in, a per-call format policy, the ratio limit on
every read, and stricter defaults for names and for archive shapes no writer produces.

### Added

- archivey reads ar, CPIO (including afio) and SquashFS archives as built-in formats,
  compressed ones too (`.cpio.gz`, `.a.xz` and the like). LZO is a built-in codec, so
  lzop files (`.lzo`, `.tar.lzo`) and the LZO data in SquashFS images are read without
  an extra package.
- ZIP members compressed with XZ (method 95), Shrink (1) and Implode (6) are supported.
- `ArchiveyConfig(formats=FormatPolicy(...))` chooses which formats one open may use
  (`only=`, `exclude=`, `plugins=`) and which optional libraries it may load
  (`exclude_libraries=`, with the new `OptionalLibrary` enum).
  `PackageNotInstalledError.missing` names what is missing.
- `ArchiveMember.accessed_utc()`, `created_utc()` and `ctime_utc()`, beside
  `modified_utc()`. Extraction restores a member's birth time (`created`) on Windows and
  macOS.
- `ArchiveyConfig.discover_volumes` turns off looking for an archive's other volumes.
- `ResourceUnavailableError`, a `ResourceLimitError` for the system running short (a
  killed decoder process, out of file descriptors) rather than a limit you set.
- Detection finds a ZIP, 7z or RAR behind leading bytes of any kind, and a TAR with no
  magic by its header checksum.
- New diagnostics: `MEMBER_HEADER_AMBIGUOUS` (TAR header shapes no known writer
  produces; in `ARCHIVE_INTEGRITY_CODES`, so `DiagnosticPolicy.STRICT` refuses them),
  and `MEMBER_NAME_DUPLICATE` and `MEMBER_READERS_DISAGREE` (shapes other readers take
  differently; reported at INFO, raised only by `PEDANTIC` or `raise_on=`).
  `MEMBER_READERS_DISAGREE` also names a file that only one of an ISO image's trees
  (ISO 9660, Joliet, UDF) holds, and a member name with a NUL byte.
- Python 3.15 is supported and tested on Linux, macOS and Windows, free-threaded 3.15t
  included.

### Experimental

These are outside the stability policy: any release, a patch included, may change or
remove them.

- An interface for formats and codecs from outside archivey: `archivey.formats` with
  `register_format()` and `register_codec()`, and `FormatPolicy(replace=)` to read a
  built-in container with your own reader.
- Verification levels. `verified` and `verifiable`, on `ArchiveMember` and on
  `ArchiveStream`, say how far a member's data has been checked: `Verification.NONE`,
  `UNLOCKED` (the password is confirmed), `LENGTH` (all the data is there) or `CHECKSUM`
  (every byte passed a stored checksum, at whatever layer it sits).
  `ArchiveStream.verify()` runs the checks without keeping the bytes, and
  `password_only=True` stops once the password is confirmed. A stream that can seek is
  left where it was; one that cannot is read to the end. `reader.verify_all()` checks
  every member, checks that cover several members included (a 7z folder CRC, the
  checksum of a `.tar.gz`), and returns each member it could not prove, with its error.

### Changed

- **Breaking:** the decompression ratio limit, now `DecoderLimits.max_ratio`, applies
  to every read, not only extraction, and its default is 800:1, down from 1000:1.
  `read()`, `open()` and `stream_members()` raise `ResourceLimitError` for a member, or
  a whole archive, that expands past it, and it applies to a compressed TAR while
  listing too. Set `DecoderLimits.max_ratio` to raise it or turn it off.
- **Breaking:** `ExtractionPolicy.STRICT`, the default, refuses a member name with a
  backslash, a control character or bytes that are not UTF-8. `STANDARD` still writes
  such names with the portable rewrite.
- **Breaking:** a ZIP member whose attributes say directory is read as a directory even
  without a trailing `/`, as 7-Zip and libarchive do.
- **Breaking:** errors that changed type. A listed volume that is missing raises its
  `OSError` (`FileNotFoundError`) instead of `OpenError`; running out of file
  descriptors raises `ResourceUnavailableError`. A ZIP, 7z or RAR file that is empty or
  holds only the start of its signature raises `TruncatedError` instead of
  `CorruptionError`.
- TAR follows GNU tar where readers disagree: PAX records combine as GNU tar combines
  them, a PAX size on a directory or link no longer frames data, and an mtime field with
  no digit is `None`, not 1970.
- `MEMBER_NAME_NORMALIZED` is no longer reported for a leading `./` alone.
- A seek in a compressed stream no longer decodes anything itself: the next read decodes
  up to the new position. A seek that no read follows, or that another seek replaces,
  costs nothing.
- Under `use_rapidgzip=AUTO`, rapidgzip also decodes large sequential DEFLATE reads on
  Linux and macOS, where it was measured to pay.

### Deprecated

- The ratio fields of `ExtractionLimits` (`max_ratio`, `ratio_activation_threshold`,
  `live_ratio_activation_threshold`): set them on `DecoderLimits`. They still apply, and
  are removed in 0.4.0.
- Constructing or subclassing `ArchiveStream` or `MemberPass` as in 0.2: they are now
  base classes you receive from `open()`, `stream_members()` and `open_stream()`. A 0.2
  subclass still works, with a `DeprecationWarning`. Removed in 0.4.0.

### Security

- The archive-wide ratio limit applies to a ZIP or TAR read from a pipe, as it does to
  one read from a file.
- A discovered sibling volume that is a symlink is refused.
- Extraction never replaces a file that another writer made after archivey checked the
  path was free.
- A raw LZO1X stream is refused once its input exceeds what LZO1X needs for the
  declared size.

### Fixed

- About 30 bugs found since 0.2.1, most of them in TAR, RAR and the decoders. Many came
  from comparing archivey with
  [Apache Commons Compress](https://commons.apache.org/proper/commons-compress/) and its
  test archives, and from the [tar-minefield](https://github.com/haampie/tar-minefield)
  corpus of TAR files that readers take differently.

### Performance

From one benchmark run on 2026-11-15 at the `v0.3.0` tag (`f013eec9`), measured after
the release, archivey takes 1.0 to 3.6 times as long as the standard library or
reference reader to read, and 1.5 to 9.4 times as long to list. Extracting a ZIP takes
about 0.8x the 0.2.1 time, and reading a single `.gz` file about 0.7x (same-runner
comparison against 0.2.1; the other cases are within about 15% of it).
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.2.1] - 2026-10-24

A patch release: no public name was added, renamed or removed.

### Added

- 7z archives that use 7-Zip 24's RISC-V branch filter are now supported. The filter is
  decoded in Python, so it needs no extra package.
- `archivey extract --dry-run` prints a `peak use of the reader limits:` line: the
  largest decoder allocation, the temporary-file peak, the key-derivation rounds and
  the listing size, to compare with the limits before tightening them.
- Reading a member of a solid 7z or RAR archive with `open()` or `read()` logs one INFO
  record per reader when it decodes data an earlier call already decoded, and names
  `stream_members()` as the one-pass alternative.
- The docs state the versioning and stability policy: until 1.0, a removed or renamed
  name warns for one minor release before it goes.

### Changed

- `ExtractionPolicy.STANDARD` refuses a path segment made only of dots or spaces (such
  as `... ` or `.. `), as `STRICT` already did: Windows trims such a segment to `..` or
  merges it away, so the name means something different there. `STANDARD` also treats
  `notes.` and `notes` as the same file, as Windows does, so the second one is a
  collision on every platform instead of silently replacing the first on Windows.
- archivey reads every frame of a ZIP member compressed with Zstandard, as it does for a
  `.zst` file. A second frame used to raise `DataAfterEndError`.
- The `STREAM_REWIND_REDECOMPRESSES` diagnostic is logged at INFO instead of WARNING.
  It is still collected and can still be escalated by a `DiagnosticPolicy`.
- When `rapidgzip` speeds up seeking, the members of one archive share its child process
  on Linux instead of starting one each, and the child reads a ZIP member from the
  archive file directly instead of through the parent process.

### Fixed

- Several bugs: a zstd seek table pointing where the decoder cannot start no longer
  makes a seek fail, a rapidgzip member stream used after `fork()` raises
  `ArchiveyUsageError` instead of disturbing the parent's decoder, and a PPMd member
  refused under `NATIVE_DECODERS` isolation now names the setting that reads it.

### Performance

From one benchmark run on 2026-11-01 at the `v0.2.1` tag (`5f28bde7`), measured after
the release, archivey takes 1.1 to 2.5 times as long as the standard library or
reference reader to read, and 1.4 to 7.6 times as long to list.
[`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

## [0.2.0] - 2026-10-22

First public release. This repository is a rewrite: the earlier v1 / alpha line
(previously published from what is now
[`davitf/archivey-old`](https://github.com/davitf/archivey-old)) is a separate codebase
with no compatibility promise.

The public API is not frozen until 1.0: minor releases before then may still change it,
and each change will be listed here. No major changes are expected.

### Added

- **One interface for every format.** `open_archive()` returns a reader that lists,
  reads, streams and extracts members the same way for ZIP, TAR (plain or compressed),
  7z, RAR, ISO 9660, plain directories and single compressed files. The format is
  detected from the content, so a misnamed file still opens.
- **Native readers.** archivey parses ZIP, TAR, 7z and RAR headers itself. The
  compression methods come from three places:
  - the standard library, with no extra package: Deflate, bzip2, LZMA, LZMA2, xz, Delta
    and BCJ, and Zstandard on Python 3.14 and later;
  - archivey's own code: the BCJ2 and ARM64 filters, Unix compress (`.Z`), ZipCrypto
    and the lzip container;
  - third-party packages in `[recommended]`: PPMd, Deflate64, Brotli, LZ4, Zstandard
    before Python 3.14, and AES.

  ISO images also need `[recommended]`, and RAR data needs `unrar`, `rar` or `unar`. The
  [install page](docs/install.md) has the details.
- **Encrypted archives** in ZIP, 7z and RAR, with one password or a list of candidates.
- **Safe extraction by default.** `extract_all()` blocks path traversal, link escapes
  and special files, and caps size, compression ratio and entry count, under three
  policies (`STRICT`, `STANDARD`, `TRUSTED`). It can also report progress, choose what
  happens to existing files, and do a dry run.
- **Resource limits** on listing size, decoder memory, password key-derivation work and
  temporary files.
- **Built for streaming.** `stream_members()` reads every member in one pass, so a solid
  7z or RAR is decoded once. TAR, ZIP and single compressed files can also be read from a pipe,
  and zstd and gzip files can seek instead of decompressing from the start.
- **Crash isolation.** The native decoders known to crash on hostile input run in a
  child process, so a crash costs one member, not your process.
- **Overlapping operations on one reader**, from one thread or several, with
  `concurrent_operations=True`.
- **Verified reads.** A failed checksum or a cut member raises an error, and non-fatal
  oddities are reported as diagnostics that `DiagnosticPolicy.STRICT` turns into errors.
- **The `archivey` command** lists, tests, extracts and prints archives from the shell.
  `uvx archivey-cli` runs it with the recommended extras.
- Tested on Python 3.11 to 3.14 on Linux, macOS and Windows, and on free-threaded 3.13t.
  PyPy 3.11 works and every change has to pass the test suite there, but it can't read
  LZ4, PPMd or Deflate64 data; the install page lists the limits.

### Changed

- **Breaking:** `DecoderLimits.max_ppmd_in_process_input` (0.2.0rc1) is now
  `DecoderLimits.max_ppmd_held_input`, with no alias.

### Removed

- **Breaking:** `crc32_digest`, public in 0.2.0rc1. Use
  `zlib.crc32(data).to_bytes(4, "big")` instead.

### Fixed

- About 30 bugs found since 0.2.0rc1, most in reading damaged or crafted archives.

### Performance

From one benchmark run on 2026-10-21 at commit `de8a6565`, archivey takes 0.9 to 2.7
times as long as the standard library or reference reader to read, and 1.5 to 8.5 times
as long to list. [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md) has the full table.

### Security

- [`SECURITY.md`](SECURITY.md) describes how to report a vulnerability privately.
- Extraction refuses a link whose target can't be looked up. In 0.2.0rc1, a crafted TAR
  (the technique of CPython's CVE-2025-4517) could write outside the destination.
- `[recommended]` now requires brotli 1.2.1 or later, which fixes a buffer overflow in
  brotli's decoder (CVE-2026-111497).
- The test suite replays published vulnerabilities of other archive tools against
  archivey; the [security page](docs/security.md#known-attacks-on-other-archive-tools)
  lists them.

## [0.2.0rc1] - 2026-10-18

Release candidate for 0.2.0, to test the release flow. 0.2.0 adds the `archivey-cli`
companion package and `ArchiveyConfig.process_isolation`, renames one `DecoderLimits`
field and removes `crc32_digest` (see Changed and Removed under 0.2.0), and fixes bugs,
one of them a security fix.

<!--
What goes in this file, from 0.2.0 on:

- One line per new feature and per public API change (Added / Changed / Deprecated /
  Removed). A line that makes callers change their code starts with **Breaking:**.
- A name outside the stability policy (`EXPERIMENTAL` in scripts/checks/api_surface.py)
  gets its line under Experimental, after Added.
- Each security fix gets its own line under Security.
- A Performance section, after Fixed, gives the peer wall ratios
  for the release with the run's date and commit, and links benchmarks/RESULTS.md for
  the host, method and analysis (dev-docs/release-checklist.md, section 2).
- Other bug fixes share one line under Fixed, e.g. "Fixed N bugs in ZIP and RAR
  reading", unless one changes behavior users rely on.
- Pull requests may add or edit lines under [Unreleased], merged into the lines above; a
  plain bug fix needs no line. The release PR does the final pass
  (dev-docs/release-checklist.md, section 1).

`scripts/release/release.py start` writes the compare links below this comment.
-->

[Unreleased]: https://github.com/archivey-dev/archivey/compare/v0.8.1...HEAD
[0.8.1]: https://github.com/archivey-dev/archivey/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/archivey-dev/archivey/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/archivey-dev/archivey/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/archivey-dev/archivey/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/archivey-dev/archivey/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/archivey-dev/archivey/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/archivey-dev/archivey/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/archivey-dev/archivey/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/archivey-dev/archivey/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/archivey-dev/archivey/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/archivey-dev/archivey/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/archivey-dev/archivey/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/archivey-dev/archivey/releases/tag/v0.2.0
[0.2.0rc1]: https://github.com/archivey-dev/archivey/releases/tag/v0.2.0rc1
