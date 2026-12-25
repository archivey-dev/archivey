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

### Added

- `ArchiveyConfig(decode_threads=4)` lets `stream_members()`, `extract_all()` and
  `verify_all()` decompress ahead on several threads: large deflated ZIP members, and 7z
  archives compressed with LZMA2, about three times faster on four cores. The order, the
  bytes and the errors are the same. `decode_threads="auto"` uses one thread for each
  CPU. Off by default.
- Salvage mode reads a 7z whose first bytes are damaged or gone, under a `.7z` name
  or `format="7z"`: every file whose data starts after the lost bytes, and every empty
  file and directory.
- Salvage mode (`ArchiveyConfig(salvage=SalvageLimits())`, `--salvage`) reads ZIP. It
  lists the members past damage in a ZIP with no usable index, and in an undamaged ZIP
  the members its index leaves out, such as those of an archive another one was appended
  to. Where a member's own header disagrees with the index on its name, size or CRC-32,
  both are listed. The members an undamaged index leaves out carry the new
  `DiagnosticCode.MEMBER_HIDDEN`, and nothing is raised for them; members past damage
  carry `MEMBER_FOUND_BY_SCAN`, as for the other formats.
- Salvage mode reads a damaged `.bz2`, `.lz4`, multi-block `.xz`, multi-member `.gz` or
  `.lz` (joined `.gz` files, BGZF, mgzip, `plzip`) or multi-frame `.zst` file past the
  damage: each part that decodes again is listed as its own member
  (`data.txt.segment-0002`), flagged `MEMBER_NAME_UNKNOWN`. A file whose first block is
  damaged or lost opens too, as the format its name gives (`.tar.bz2`). A damaged
  `.tar.gz`, `.tar.lz`, `.tar.zst` or `.tar.lz4` of several members, frames or blocks
  lists the files after the damage, and one of a single member or frame is searched at
  every byte, so damage that shifts the data no longer hides what follows.
- `ArchiveReader.open_nested(member)` opens a member as an archive in the reader's nest
  (the totals of `parent=`), with no `seekable_members` at any level and no copy up
  front. When the inner archive seeks back in a member that has to be decoded (a
  compressed or encrypted member, or a member of a compressed TAR), the decoded bytes
  are kept, up to `max_seek_bytes`, so the member is decoded once.
- `SpoolLimits.max_seek_bytes` (1 GiB): the most decoded bytes the member streams of one
  archive, and of the archives opened inside it with `parent=`, keep for seeking.
- An archive cut into byte slices named `.part1`, `.part2` … (`split`, or a download
  site publishing `lean.tar.gz.part01` through `.part14`) opens from any one part, or
  from a list of them, as the file it was cut from, in any format. A missing part raises
  `TruncatedError` naming it; missing last parts, which the names cannot show, raise it
  when the archive is read, wherever the format shows the cut (always for a TAR). A
  first part found alone (`x.tar.gz.part01`, and now `x.zip.001` or `x.7z.001` too,
  which were refused) is read as the start of the file that was cut: the files it holds
  are listed, then the error comes where it ends (a 7z one fails at open, its index
  being at the end). Numbered 7-Zip slices of a
  self-extractor (`x.exe.001`, `x.exe.002`) now open whatever the archive inside, a RAR
  one included.
- Multi-volume TAR sets written by GNU `tar -M` open from a list of their volumes, or
  from any one volume named `x.tar.part1`, `x.tar.part2` …, as the one archive GNU tar
  wrote. A missing volume raises `TruncatedError` naming it, except where GNU tar does
  not see it either, in a set without `-V` labels: it both started and ended between
  files or among the headers before a file's data, or it ended inside a stored TAR and
  the next volume opens on a long name in it.
- `archivey.testing` checks a format reader written against `archivey.formats`: on
  archives cut short or damaged, from a pipe, from a source that returns a few bytes at
  a time, under listing limits, and with file names that lead outside. It needs no test
  framework.
- `CodecCall` tells a codec more about a ZIP member: `method_id` (the method number),
  `method_flags` (the general-purpose flags) and `input_runs_on` (the archive goes on
  after the member's data, and its size is not known yet).
- `FormatPolicy(providers={"archivey", "some-plugin"})` lists the packages whose code
  may run in a call, by name. A format or codec from any other is not detected and not
  decoded, inside an archive either. `register_format()` and `register_codec()` take the
  name as `provider=`, and `FormatInfo.provider` reports it (`"archivey"` for a built-in
  format).
- An installed package can add formats with no call in the program: an entry point in
  the `archivey.plugins` group and an `archivey-manifest.toml` file say what it adds.
  archivey reads the file and runs the package's code only when a call that allows the
  package needs it. A package can add codecs the same way (`[[codec]]`).
  `archivey.formats.list_providers()` and `archivey --version -v` list the packages
  found, the formats and compression methods (`ProviderInfo.methods`) of each, and what
  was refused. `ARCHIVEY_PLUGIN_AUTOLOAD=0` or
  `archivey.formats.disable_autoload()` turns this off, and
  `archivey.formats.load_provider()` then loads one package by name.
- ARJ volume sets (`.arj`, `.a01`, `.a02` …) open from any one volume, or from a list of
  them, as one archive, with the files split across volumes joined. One volume of a set
  opened without the others now raises `TruncatedError` once its files are listed.
- A Microsoft cabinet split over several files opens from any one of them, or from a
  list of them, as one archive, where it raised `UnsupportedFeatureError`. archivey
  finds the others by the names in the cabinets' headers. With one missing, the files
  present are listed and `TruncatedError` names it.
- The cabinet inside a Windows installer (`.exe`) is found and read, where it raised
  `FormatDetectionError`: IExpress and Microsoft's update packages, and the first
  cabinet of a WiX bundle.
- `DiagnosticCode.group` says what each code tells you, from
  `archivey.diagnostics.DiagnosticGroup`. Any code in `DiagnosticGroup.DAMAGE` means the
  archive is damaged or possibly incomplete, such as a TAR cut between two members,
  which `verify_all()` reports as `ok`. Unlike `ARCHIVE_INTEGRITY_CODES`, the group
  leaves out names that only display oddly.
- `ReaderContext.decompress_block(data, method, max_size=, one_stream=False)` decodes
  one block a format plugin holds whole, such as a SquashFS block, to at most
  `max_size` bytes under the caller's limits and settings. `LZ4` there is one raw LZ4
  block. `ReaderContext.check_compression_allowed(method)` refuses a method the policy
  turns off, or whose library is missing or turned off, before any of its data is
  read: SquashFS asks it at open for the compressor its superblock names.
- `ReaderSource` helpers for a format plugin that addresses the archive by offset:
  `view_spans()` reads a file kept in several places as one stream, `first_nonzero()`
  finds bytes after an archive's end (within `archivey.formats.DEFAULT_TRAILING_SCAN`,
  1 MiB), `will_read()` and `max_read_hints` let a listing tell a remote source what it
  reads next, and `read_progress()` reports reads of a file the plugin opens itself (a
  `.cue` sheet's tracks) to `on_source_read` through the new
  `archivey.formats.ReadProgress`.
- `ReaderContext.read_tail()` gives a format plugin read in one pass the end of the
  archive at open, where that is cheap, so it can report the listing's cost in advance.
- `ForwardStream.read1()` gives a format plugin what has arrived on a pipe, without
  waiting for the full count.
- `ReaderContext` calls for a format plugin that decodes, keeps or checks data with its
  own code: `charge_retained_metadata()` counts what the reader keeps for as long as it
  is open, `charge_listing_decoded()` counts bytes decoded to list the archive,
  `check_archive_ratio()` holds work the reader repeats to `max_ratio`, and
  `register_spanning_pass()` registers a check `verify_all()` runs after reading the
  members. `archivey.formats.is_callback_error()` tells the caller's own stop from
  archivey's errors, and `archivey.formats.TimeField` names the `set_unix_time()` field
  type.
- A compression format registered with `register_codec()` and no signature can read past
  the bytes its probe is handed, and try its decoder, under the detection budget: a
  `CodecHandler.probe` with a keyword-only `context` parameter gets an
  `archivey.formats.ProbeContext`. `CodecCall.reopen_input()` lets a decoder read its
  input a second time, from its first byte, when the data can be read twice.
- `archivey.exceptions.PluginError` is raised when a format or codec plugin breaks the
  plugin interface while an archive is read. It names the plugin's class and the package
  that ships it, and is neither an `ArchiveyError` nor an `ArchiveyUsageError`, so it is
  not mistaken for a damaged archive or for a mistake in your code.
- `archivey.types.ExtraKey` and a constant for every key of `ArchiveMember.extra` and
  `ArchiveInfo.extra`: `ZipExtra.COMPRESS_TYPE` and so on in `archivey.types`, and for a
  format that a package reads, in the package (`archivey_package_formats.DebExtra`). A
  type checker knows the value's type from a subscript and, new, from `.get()`. A plugin
  makes its own and lists them in its handler's `extra_keys`.
- `FormatDetectionError.unavailable_tiers` lists the detection steps that were skipped
  or cut short, with the reason, as `FormatInfo.unavailable_tiers` does for a format
  that was found. With a `BUDGET_EXHAUSTED` one, a larger `detection_budget` may find
  the format.
- `ArchiveyConfig(fallback_encoding="auto")` guesses the encoding of member names that
  are not valid UTF-8, for each archive, from the names in it. It works best on scripts
  other than Latin (Japanese, Chinese, Korean, Russian). `member.name_encoding` says
  what it guessed, and the default is unchanged.

### Changed

- An initramfs lists all of its files. CPIO archives written one after another in one
  file now read as one, including a compressed archive after a plain one, which is how
  Linux distributions build these images. Before, archivey listed the first archive,
  often only the CPU microcode, and reported the rest as trailing data.
- **Breaking:** RPM packages, Debian packages, CPIO and ar archives, XAR archives, macOS
  installer packages (`.pkg`, `.xip`) with their pbzx streams, CAB files and makeself
  `.run` installers are read by a package of archivey's own, `archivey-package-formats`,
  which `[recommended]`, `[all]`, `[free-threaded]` and `archivey-cli` install. After a
  plain `pip install archivey`, such a file is recognised and opening it raises
  `PackageNotInstalledError`: run `pip install archivey-package-formats`. There is
  nothing to import or register. The constants `RPM`, `DEB`, `CPIO`, `AR`, `XAR`, `PKG`,
  `CAB` and `MAKESELF` of `ArchiveFormat` and `ContainerFormat`, `ArchiveFormat.PBZX`
  and `StreamFormat.PBZX` work for this minor release with a `DeprecationWarning`; use
  the constant of the same name in `archivey_package_formats`, or the name as a string,
  such as `"cab"`.
- **Breaking:** LHA and ARJ archives, `.Z` files, and ZIP members compressed with
  Shrink, Reduce, Implode or DCL Implode, are read by a second package,
  `archivey-legacy-formats`, which the same extras and `archivey-cli` install. After a
  plain `pip install archivey`, each of them is recognised, and reading one raises
  `PackageNotInstalledError`: run `pip install archivey-legacy-formats`.
  `format_availability("zip")` counts these methods, so it says `PARTIAL` without the
  package. `ArchiveFormat.Z` and `StreamFormat.UNIX_COMPRESS`, and the constants `LHA`
  and `ARJ`, work for this minor release with a `DeprecationWarning`; use
  `archivey_legacy_formats.Z`, `.LHA` or `.ARJ`, or the names `"Z"`, `"lha"` and
  `"arj"`. The `display_name` of a `.tar.Z` is now `TAR_Z`; it was `TAR_UNIX_COMPRESS`.
- **Breaking:** ISO images (ISO 9660, UDF and CD images as `.bin` or `.cue`) and
  SquashFS images are read by a third package, `archivey-disk-images`, which the same
  extras and `archivey-cli` install. After a plain `pip install archivey`, which read
  them until 0.6, such an image is recognised and opening it raises
  `PackageNotInstalledError`: run `pip install archivey-disk-images`. The constants
  `ISO` and `SQUASHFS` work for this minor release with a `DeprecationWarning`; use
  `archivey_disk_images.ISO` or `.SQUASHFS`, or the names `"iso"` and `"squashfs"`.
- **Breaking:** Apple disk images (`.dmg`) are read by a fourth package, `archivey-dmg`,
  which the same extras and `archivey-cli` install. After a plain
  `pip install archivey`, such an image is recognised and opening it raises
  `PackageNotInstalledError`: run `pip install archivey-dmg`. The constant `DMG` works
  for this minor release with a `DeprecationWarning`; use `archivey_dmg.DMG` or the name
  `"dmg"`.
- **Breaking:** LZ4, mozlz4, Brotli, lzop (`.lzo`), bzip3 and Snappy (`.sz`) files, the
  LZ4 and Brotli methods of 7z, and LZ4 and LZO in SquashFS images are decoded by a
  fifth package, `archivey-compressors`, which the same extras, `[bzip3]` and
  `archivey-cli` install. After a plain `pip install archivey`, which decoded `.lzo` and
  `.sz` files until 0.6, reading one raises `PackageNotInstalledError`: run
  `pip install archivey-compressors`. The LZ4, Brotli and bzip3 libraries are not its
  dependencies, so an install without archivey's extras names both:
  `pip install archivey-compressors lz4`. The constants `LZ4`, `TAR_LZ4`, `MOZLZ4`,
  `BROTLI`, `LZOP`, `BZIP3` and `SNAPPY` of `ArchiveFormat` and `StreamFormat` work for
  this minor release with a `DeprecationWarning`; use `archivey_compressors.LZ4` and so
  on, or the names `"lz4"`, `"mozlz4"`, `"br"`, `"lzo"`, `"bz3"` and `"sz"`, and
  `ArchiveFormat(ContainerFormat.TAR, "lz4")` for `TAR_LZ4`. The constants' names work
  as `format=` strings (`"BROTLI"`) for as long; `"tar.lz4"` and `"br"` stay. A policy
  that adds one of them to `FormatPolicy.COMMON` must also add `"archivey-compressors"`
  to `providers=`.
- Bytes after the end of a cabinet, a XAR or a macOS `.pkg` are reported as
  `ARCHIVE_TRAILING_DATA`, so `DiagnosticPolicy.STRICT` refuses such a file. The
  signature of a signed cabinet and the ticket stapled to a notarized package are not
  counted.
- A XAR that lists one name twice reports `MEMBER_NAME_DUPLICATE_UNEXPECTED`, as a
  cabinet does, and `STRICT` refuses it. Two directories with one name are not reported.
- `STRICT` reads a cabinet that lists one file under two spellings of its name, such as
  `.\a` and `.\.\a`, as the Visual C++ 2010 installer does. That is now an ordinary
  `MEMBER_NAME_DUPLICATE`; the same stored name twice is still refused.
- In a binary or odc CPIO, a file that shares its inode number with an earlier one but
  has another size, mode, owner or time is listed as a file with its own data. It was
  listed as a hard link to the earlier file, whose data it then gave.
- A macOS package (`.pkg`, `.xip`) reports `ListingCost.REQUIRES_DECOMPRESSION`, where
  it reported `REQUIRES_SCANNING`: its files are listed from inside its payloads, which
  are normally compressed. A package with uncompressed payloads, or with none, reports it
  too and costs less to list.
- **Breaking:** what a plugin does wrong while an archive is read raises `PluginError`,
  where it raised `ArchiveyUsageError`, `TypeError` or `ValueError`. Refusals when a
  plugin is registered are unchanged.
- **Breaking:** A format plugin's `IndexedReader` declares what its listing costs with
  `listing_cost`, a `ListingCost`, in place of `member_list_upfront`. Replace
  `member_list_upfront = False` with `listing_cost = ListingCost.REQUIRES_SCANNING`, or
  with `REQUIRES_DECOMPRESSION` where the reader decompresses the archive to list it.
  Opening an archive with a reader that still sets `member_list_upfront` raises
  `PluginError`.
- **Breaking:** `ContainerFormat` and `StreamFormat` are open string types instead of
  enums, so a plugin's format is a name like any other: `ArchiveFormat("zoo")`. The
  constants keep their values and still work with `is`, `==`, `match`, `.name`,
  `.value`, `str()` and `pickle`. What changes: `isinstance(x, enum.Enum)` is false,
  `repr()` is `ContainerFormat.ZIP`, and a misspelled name is no longer refused when it
  is built (`ContainerFormat("zpi")`, `ArchiveFormat("zpi")`) but by the call that uses
  it, with `ArchiveyUsageError`, which is a `ValueError` too. Iterating over the types,
  `len()`, `ContainerFormat["ZIP"]` and `__members__` work for this minor release with a
  `DeprecationWarning`; `archivey.core.list_known_formats()` lists the formats.
- **Breaking:** A `format=` or a `FormatPolicy` naming a format or codec no plugin has
  registered raises `ArchiveyUsageError` when the call starts. `format=` raised
  `UnsupportedFeatureError`, and the policy was accepted.
- **Breaking:** `FormatPolicy.COMMON` runs no plugin's code: it now has
  `providers={"archivey"}`. Its `only=` already refused every plugin format, so what
  opens is the same, unless you build on it with
  `dataclasses.replace(FormatPolicy.COMMON, only=...)` to add a plugin's format: add the
  plugin's provider there too.
- **Breaking:** `only=` and `exclude=` no longer take a plugin's format out of
  detection, so a file it recognises is refused at open instead of being read as another
  plugin's format. Use `providers=` to keep a plugin's code from running at all.
- On Windows, extraction treats a junction already in the destination as a symlink to a
  folder, in a real run and in a dry run. `overwrite="replace"` replaces the junction
  itself, where it failed unless the folder it points to was empty. A directory member
  of the same name is a clash too, where it went into that folder.
- `ArchiveFormat`'s `stream` defaults to `StreamFormat.UNCOMPRESSED`.
- With `seekable_members=True`, a stream over a compressed or encrypted member keeps
  what it decodes after its first backward seek that decodes again: the first 8 MiB in
  memory, the rest in a temporary file, removed when the stream closes. Seeking back
  into kept bytes decodes nothing; an inner ZIP read in reverse order through an LZMA
  member went from 28 s to 0.5 s. A member of a compressed TAR keeps too: a seek back
  in it decodes the TAR's stream again. A stream read forward only writes nothing.
  `SpoolLimits(max_seek_bytes=0)` restores the old behaviour.
- A ZIP's archive comment can hold another end record, or a whole ZIP, without hiding
  the archive's own members. The second reading is reported as
  `ARCHIVE_STRUCTURE_INCONSISTENT`, so `DiagnosticPolicy.STRICT` refuses the archive.
- `DiagnosticPolicy.STRICT` refuses four more kinds of ZIP that two tools can read as
  two different archives, and the default policy warns about them: a local header with
  other sizes than the index, two central directories, ZIP64 records that contradict the
  end record, and a Unicode Path field that gives another, ASCII name. From a pipe, a
  stored member whose recorded compressed size its data does not have now raises, as it
  does from a file. The shapes come from the paper "My ZIP isn't your ZIP" (USENIX
  Security 2025).
- The `[seekable]` extra needs rapidgzip 0.17.0 or later. PyPI withdrew 0.16.0 and
  0.16.1. With 0.17.0, a gzip member before the last with a wrong size field raises,
  as it does without rapidgzip, and several zlib streams under a forged trailer read
  back as the first stream only.
- With rapidgzip installed, a gzip member after the first whose header sets a reserved
  flag bit now reads like a normal member; without rapidgzip it raises
  `UnsupportedFeatureError`. On macOS the same goes for a later member whose header
  checksum does not match (`CorruptionError` without rapidgzip). archivey no longer
  re-reads the end of each gzip file to check its size field, since rapidgzip 0.17.0
  checks every member itself.
- The `[recommended]` extra needs pyppmd 1.3.3 or later. pyppmd 1.3.2 fixes crashes on
  damaged or crafted PPMd data, and 1.3.3 an abort while decoding. With an older pyppmd
  installed, every 7z PPMd member now fails with `TruncatedError`; upgrade pyppmd.
- A RAR5 member name in bytes no RAR writer produces now reports
  `MEMBER_NAME_ENCODING_MISMATCH`, so `DiagnosticPolicy.STRICT` refuses it. RAR5
  declares every name UTF-8; the two forms RAR itself writes outside strict UTF-8 (a
  lone surrogate, a value above U+10FFFF) are still accepted.
- **Breaking:** A compressed file's seek index thinned to the size archivey keeps is
  reported as the new `SEEK_TABLE_THINNED`, logged at INFO, and
  `DiagnosticPolicy.STRICT` no longer refuses it: the index is intact.
  `SEEK_INDEX_DEGRADED` now means only an index that could not be read or that a decode
  proved wrong, and `STRICT` still refuses it. A policy that raised on
  `SEEK_INDEX_DEGRADED` to catch thinning needs `SEEK_TABLE_THINNED` instead.
- **Breaking:** `ArchiveMember.member_state_final` turns `True` only once archivey has
  finished resolving the member's metadata. Closing the reader, leaving a pass early, a
  pass or read that fails, and a listing that ends on damage no longer make it `True`,
  so such a member stays `False` for good. A `replace()` copy keeps its member's value.
- An LHA member header that fails its checksum no longer ends the listing when the
  header or end byte its size points at confirms it: the member is listed, each read of
  it records `MEMBER_HEADER_DAMAGED`, and the listing ends in `CorruptionError`, as for
  TAR and RAR. ARJ does the same.
- A damaged inode or directory listing in a SquashFS image no longer ends the listing:
  the entries it holds are left out, the rest of the image is listed, and the listing
  then ends in `CorruptionError`.
- An ISO image that ends before the size it declares, such as a partial download, now
  records `ARCHIVE_EOF_MARKER_MISSING` when it opens, and `STRICT` refuses it. It still
  lists every file, and the files before the cut still read.
- A cut LHA or ARJ member, of any compressed method, raises `TruncatedError` at the
  first command past its data, where it often raised `CorruptionError` from the CRC.
  Valid members read the same.
- A wrong password on a RAR 1.5-4 member that decodes to some bytes raises
  `EncryptionError`, saying that the password may be wrong or the data damaged, where it
  raised `CorruptionError` or `TruncatedError`. Those archives store no password check,
  so damage under the right password reads the same way.
- A RAR5 member whose encryption record is damaged no longer refuses the archive: it is
  listed as encrypted, reading it raises `CorruptionError`, and so does the end of the
  listing.
- A file in a Debian package whose `md5sums` line holds something other than an MD5,
  such as a SHA-256 digest, now has a `DIGEST_UNVERIFIABLE` diagnostic. Before, it was
  read unchecked with nothing said. `DiagnosticPolicy.STRICT` raises on such a package.
- An RPM package whose payload is in a compression archivey can't decode opens and
  lists; only reading a file's data raises `UnsupportedFeatureError`. A file whose
  digest is of an algorithm archivey doesn't have records `DIGEST_UNVERIFIABLE` when it
  is read, and `STRICT` refuses that read.
- **Breaking:** For type checkers only, `extra["zip.compress_type"]` with a string
  literal now reads as `object`. Use the key's constant for the value's type:
  `extra[ZipExtra.COMPRESS_TYPE]` is an `int`. The dictionaries hold the same keys and
  values as before.
- A file replaced on an HTTP server while archivey reads it raises `SourceChangedError`
  when the new one has the same length too, if the server sends an `ETag` or
  `Last-Modified` header. `SOURCE_CHANGE_UNDETECTABLE` is then no longer recorded at
  open, unless the server redirects. The same holds for a file replaced on Amazon S3
  (`s3fs`) or Google Cloud Storage (`gcsfs` 2026.7 or later).
- **Breaking:** `ArchiveInfo.is_encrypted` is `True` only when the list of members is
  encrypted, as its documentation says and as ZIP and ARJ already did. For a 7z or RAR
  whose members' data alone is encrypted it was `True` and is now `False`: use
  `any(member.is_encrypted for member in archive.members())`. The line of
  `archivey info` that shows it is now `enc_headers`.
- **Breaking:** On a disk that ignores letter case or accents' two Unicode forms, as
  Windows and macOS disks do, an extraction writes and reports each file and folder
  under the first spelling the archive used: `docs/b` after `Docs/a` is reported at
  `Docs/b`. With `policy="trusted"` and `overwrite="replace"`, the first of two files
  such a disk holds as one is now reported as `overwritten`, not `extracted`.

### Deprecated

- `FormatPolicy(plugins=)` and `FormatPolicy.plugins`, which go in the next minor
  release: `plugins=False` is `providers={"archivey"}`.
- The `CompressionAlgorithm` constants of the methods that only a package decodes now:
  `LZ4`, `BROTLI`, `LZO`, `BZIP3`, `SNAPPY`, `SHRINK`, `IMPLODE`, `REDUCE`,
  `DCL_IMPLODE`, `LZH`, `ARJ_FAST`, `LZW`, `LZX`, `QUANTUM`, `LZFSE`, `LZVN` and `ADC`.
  They go in the next minor release. Write the name, `CompressionAlgorithm("lz4")`,
  which equals the constant and works in `FormatPolicy(exclude=)` whether the package is
  installed or not. `repr()` and the messages that name one of these methods now show
  that spelling.

### Removed

- **Breaking:** The experimental `FormatInfo.from_plugin` is gone. Use
  `info.provider != "archivey"`.
- **Breaking:** The experimental `PluginContainer` and `PluginStream` are gone. A plugin
  declares `format = ArchiveFormat("zoo")`, a codec `stream_format =
  StreamFormat("lzham")`. A name a built-in or another plugin's container or
  compression has, in any case, is refused at registration.
- **Breaking:** `OptionalLibrary` and `CompressionAlgorithm` are open types in the same
  way: `OptionalLibrary("numpy")` is a value, and so is a method archivey has no
  constant for. `CompressionAlgorithm` is still not a string. What the enums did
  (iterating, `len()`, `X["NAME"]`, `__members__`) warns for this minor release.
  `OptionalLibraryStr` is gone: the parameters take `str`.
- **Breaking:** `FormatPolicy(only_libraries=)` turns off every package it does not
  list, a plugin's own included. A plugin whose `requires` names a package needs it
  listed; before, a package archivey did not use was always left on.
  `exclude_libraries=` takes a plugin's packages too, and `allows_library()` answers for
  them.
- archivey does not import a package that `exclude_libraries=` or `only_libraries=`
  turns off. `lz4` and the zstd module, which `import archivey` used to import, are
  imported when a stream needs them, like the others. So `format_availability()` no
  longer sees that an installed `lz4` or `backports.zstd` fails to import;
  `archivey --version -v` does.
- **Breaking:** A misspelled package in `exclude_libraries=` or `only_libraries=` is
  refused by the call that uses the policy, not when the policy is built, still with
  `ArchiveyUsageError`. A string there is an import name: `"bzip3"`, `"backports_zstd"`
  and `"compression_zstd"`, the names of constants, are refused with the constant to use
  (`OptionalLibrary.BZIP3`, imported as `bz3`).
- `archivey.core.list_known_libraries()` lists the packages archivey and the registered
  plugins may decode with, and `ArchiveFormat.outer_stream` is the compression around a
  whole file (`GZIP` for a `.tar.gz`), or `None`.
- **Breaking:** The names 0.6.0 deprecated are gone: the names that had left the package
  root (import them from their submodule, such as `archivey.config.DecoderLimits`);
  `extract_all(on_error=, on_blocked=, abort_on=)` with `OnError`, `OnBlocked`,
  `AbortOn`, `NameCollisionError` and `NameRewrittenError`, and
  `archivey extract --abort-on` (use `on_problem=` and `--stop-on-error`); `encoding=`
  of `open_archive` and `ArchiveyFileSystem`, with `ENCODING_ARGUMENT_UNUSED`, and
  `ArchiveyConfig(zip_unflagged_fallback_encoding=)` (use `fallback_encoding`);
  `ArchiveyConfig(rar_decompressor=, unrar_path=, unar_path=)` (use
  `format_options=[RarOptions(...)]`); `ArchiveyConfig(use_indexed_bzip2=)` (use
  `use_rapidgzip`); `ArchiveyConfig(on_diagnostic=)` (pass `on_diagnostic=` to the
  call); and the old names of the merged diagnostic codes. With those fields gone, the
  later arguments of `ArchiveyConfig` move up, so pass them by keyword.
- **Breaking:** `OptionalLibrary.PYCDLIB` is gone, as 0.6.0 announced. ISO images have
  needed no optional package since 0.6.0; a policy that names `"pycdlib"` now raises a
  usage error instead of a `DeprecationWarning`.

### Fixed

- Bytes appended after a Windows installer that holds its ZIP, 7z or RAR as a resource,
  as Squirrel's do, are reported as `ARCHIVE_TRAILING_DATA`. They were passed over with
  the rest of the program.
- Listing a damaged `.tar.bz2` in salvage mode with rapidgzip in use (by default for a
  file of 1 MiB or more on Linux and macOS) no longer runs forever.
- A `.cue` sheet opened through fsspec or from a stream raises `UnsupportedFeatureError`
  saying a sheet is read only from a local path (its track files are found beside it),
  where it was read as an ISO image and failed as cut short.
- With `OverwritePolicy.REPLACE`, a symlink member no longer deletes the file or symlink
  it would replace and then fail. Its checks run before anything is removed, so a link
  refused as a loop (`A -> a` over `a` on a case-insensitive disk) or one Windows will
  not create without Developer Mode leaves the old file there, still `EXTRACTED`.
- When the destination itself is a symlink to a folder, a `./` member merges into that
  folder and no longer clashes with the symlink. With `OverwritePolicy.REPLACE` the
  symlink was deleted, and the files went into a new folder in its place.
- `extract_all()` with a `members=` predicate on a solid RAR no longer keeps the data of
  files whose copies the predicate did not select (since 0.6.2).

### Performance

- Files of a `.deb` or makeself archive opened out of order no longer decode everything
  before them each time: 20 files of a 100 MB package in a random order went from 4 s to
  0.1 s. A `--base64` or encrypted makeself payload reads as before.
- `import archivey` no longer imports any format's reader: they load on the first call
  that needs the format list (an open, `detect_format`, `format_availability`). The
  import loads about 90 fewer modules and takes about a third less time. A format
  written against `archivey.formats` loads its reader on the first open of that
  format, or earlier when detection first needs one of its probes or checks.
- With archivey-speedups installed, PPMd members of 7z and ZIP archives decode with its
  Rust decoder instead of pyppmd, in the caller's process rather than a child: an
  archive of many small members reads in about half the time, and PPMd no longer needs
  pyppmd. `backends_used` then names `archivey_speedups`, and
  `exclude_libraries={"pyppmd"}` alone no longer refuses PPMd: list both packages to do
  that.
- With archivey-speedups installed, Brotli decodes with its Rust decoder, at about the
  speed of the `brotli` package, which is no longer needed then. It finds where the
  Brotli data ends, so a `.br` file with other bytes after it reads from a pipe too, and
  those bytes are reported as `ARCHIVE_TRAILING_DATA`; the `brotli` package still raises
  `CorruptionError` there. List both packages in `exclude_libraries` to refuse Brotli. A
  plugin asks for the decoder as `speedup("brotli")`.
- With archivey-speedups installed, Snappy files (`.sz`) decode and check in Rust where
  no native package does it: about 30 times faster than Python for the data, and about
  70 times for the CRC-32C, which had no fast version on free-threaded Python
  without `google-crc32c` or `crc32c`. compress-utils, cramjam and the CRC packages are
  still used first, because they are faster. A plugin asks for the two as
  `speedup("snappy")` and `speedup("crc32c")`.
- Reading the members of a solid 7z archive in order through `open()` or `read()`
  decompresses each solid block once, as `stream_members()` does, and no longer once per
  member. The archive keeps one decompressor in memory between those reads. This does
  not apply with `seekable_members=True`, or to a block whose files share one checksum
  or whose password no checksum confirmed. `SOLID_OPEN_REDECOMPRESSES` now reports only
  a 7z read that does start a block over.
- `open()` and `read()` of a member far into a large solid 7z block no longer decompress
  the block from its start, when 7-Zip wrote it with several threads (its default) and
  LZMA2 alone: they start at the last restart point before the member. The last file of
  a 262 MB block takes 1.4 s instead of 5.7 s. With `seekable_members=True`, seeking
  back in such a member starts there too. Encrypted and filtered blocks, and archives
  read from a remote file, are read as before.
- With archivey-speedups installed, LHA and ARJ members of every compressed method
  archivey reads, ZIP members stored with Shrink, Reduce, Implode or DCL Implode, and
  old DMG images' ADC runs decode in Rust; a plugin asks for them as `speedup("lzh")`,
  `speedup("zip_legacy")` and `speedup("adc")`.
- A pass over a remote RAR whose members need `unrar`, and a read far into a remote
  solid RAR, download the members once. They fetched most of the archive twice.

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

[Unreleased]: https://github.com/archivey-dev/archivey/compare/v0.6.2...HEAD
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
