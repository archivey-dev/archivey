# Formats and extras

Which formats archivey reads, what each needs installed, and what to expect when listing and
reading it. The table below lists every format and its extra. Each format then has a section
that starts with what is supported and what isn't. It ends with a link to the format's
development docs, which explain how archivey parses it, which damaged or unusual archives it
refuses and why, and where it differs from the format's own tools. The last sections cover
what holds across formats: seeking in compressed files, detection, reading from a pipe,
and self-extracting archives.

## Overview

"Core" means a plain `pip install archivey`, with no other packages. `archivey[recommended]` is
the usual choice ([Install](install.md)). At run time,
[`format_availability()`](api.md#archivey.format_availability) says what the current install can
read.

| Format | Install |
|---|---|
| [ZIP](#zip) (`.zip`, `.jar`, `.whl`, `.apk`) | Core. `[recommended]` adds Deflate64, PPMd, the old PKZIP methods, WinZip AES, and Zstandard* |
| [TAR](#tar-and-compressed-tar) (`.tar`) | Core |
| [Compressed TAR](#tar-and-compressed-tar) (`.tar.gz` or `.tgz`, `.tar.bz2`, `.tar.xz`, `.tar.zst`, …) | What its compressor needs (below) |
| [7z](#7z) (`.7z`) | Core. `[recommended]` adds PPMd, Deflate64, Brotli, LZ4, AES, and Zstandard* |
| [RAR](#rar) (`.rar`) | Core lists it and reads uncompressed members. Compressed members need the `unrar` program, and encrypted headers need `[recommended]` |
| [gzip](#single-file-compressors) (`.gz`), bzip2 (`.bz2`), xz (`.xz`), lzip (`.lz`), LZMA Alone (`.lzma`), zlib (`.zz`) | Core |
| [lzop](#single-file-compressors) (`.lzo`), Snappy (`.sz`) | `[recommended]`, or the package `archivey-compressors` alone, which decodes them more slowly |
| [Unix compress](#single-file-compressors) (`.Z`) | `[recommended]`, or the package `archivey-legacy-formats` alone |
| [Zstandard](#single-file-compressors) (`.zst`) | Core on Python 3.14 and later, `[recommended]` before |
| [LZ4](#single-file-compressors) (`.lz4`), Firefox's mozlz4 (`.jsonlz4`, `.mozlz4`), Brotli (`.br`) | `[recommended]`, or `archivey-compressors` with `lz4` or `brotli` |
| [bzip3](#single-file-compressors) (`.bz3`) | `[bzip3]`, or `archivey-compressors` with `bzip3` |
| [uuencode](#single-file-compressors) (`.uu`, `.uue`), base64 (`.b64`) | Core |
| [ISO 9660 and UDF](#iso-9660) (`.iso`, and CD images as `.bin`, with or without `.cue`) | `[recommended]`, or the package `archivey-disk-images` alone |
| [SquashFS](#squashfs) (`.squashfs`, `.sqfs`, `.snap`) | `[recommended]`, or the package `archivey-disk-images` alone. Zstandard*, LZ4 and LZO images need `[recommended]` |
| [macOS disk images](#disk-images) (`.dmg`) | `[recommended]`, or the package `archivey-dmg` alone. Encrypted images need `[recommended]` |
| [Debian packages](#debian-packages) (`.deb`, `.udeb`) | `[recommended]`, or the package `archivey-package-formats` alone. Zstandard* packages need `[recommended]` |
| [RPM](#rpm) (`.rpm`) | `[recommended]`, or the package `archivey-package-formats` alone. Zstandard* payloads (Fedora's default) need `[recommended]` |
| [XAR](#xar) (`.xar`) | `[recommended]`, or the package `archivey-package-formats` alone |
| [macOS installer packages](#macos-installer-packages) (`.pkg`, `.mpkg`, `.xip`) | `[recommended]`, or the package `archivey-package-formats` alone |
| [CAB](#cab) (`.cab`) | `[recommended]`, or the package `archivey-package-formats` alone |
| [makeself](#makeself) (`.run`) | `[recommended]`, or the package `archivey-package-formats` alone. The payload also needs what its compressor needs, and `--ssl-encrypt` payloads need `[recommended]` |
| [LHA](#lha) (`.lzh`, `.lha`), [ARJ](#arj) (`.arj`), [Zoo](#zoo) (`.zoo`) | `[recommended]`, or the package `archivey-legacy-formats` alone |
| [CPIO](#cpio) (`.cpio`), [ar](#ar) (`.a`, `.lib`) | `[recommended]`, or the package `archivey-package-formats` alone |
| [A directory on disk](#directory) | Core |

\* Only before Python 3.14, which has Zstandard built in.

These are not read at all, and opening one raises `FormatDetectionError`:

- Windows images and virtual disks: WIM and ESD (`.wim`, `.esd`), MSI (`.msi`), VHD and VHDX
  (`.vhd`, `.vhdx`), VMDK (`.vmdk`) and QCOW2 (`.qcow2`). 7-Zip reads them.
- Linux disk images holding an ext2, ext3 or ext4 file system. 7-Zip reads them.
- Older archive formats: ACE (`.ace`), StuffIt (`.sit`) and ARC (`.arc`). The Unarchiver's `unar`
  reads them.
- ZPAQ (`.zpaq`) and lrzip (`.lrz`), which the `zpaq` and `lrzip` tools read.

Where this page names a diagnostic, such as `ARCHIVE_TRAILING_DATA`, archivey records it on the
reader and carries on: it is a warning by default and an exception under `DiagnosticPolicy.STRICT`
([Diagnostics](errors-and-diagnostics.md#diagnostics)).

The
[library analysis](https://github.com/archivey-dev/archivey/blob/main/dev-docs/library-analysis.md)
explains the choice of each compression library, and [Acknowledgements](acknowledgements.md)
credits them.

## What works on which format

The first table says how each format can be opened and what checks its files. The second says what a
listing tells you about a file. The [sections below](#everyday-archives) have the exceptions.

| Format | From a pipe | Password | Set of volumes | Checksum of each file | Archivey writes it |
|---|---|---|---|---|---|
| ZIP | To read members, not to extract (below) | ZipCrypto, WinZip AES | Yes | CRC-32 | Yes |
| TAR, plain or compressed | Yes | No | GNU `tar -M` | None | Yes |
| 7z | No | Yes, the file list too | Yes | CRC-32 | No |
| RAR | No | Yes, the file list too | Yes | CRC-32, or BLAKE2sp in RAR5 | No |
| ISO 9660 and UDF | No | No | No | None | No |
| SquashFS | No | No | No | None | No |
| macOS disk images | No | Yes, the whole image | No | None. `verify_all()` checks a CRC-32 of each partition | No |
| Debian packages | Yes | No | No | MD5, for files the package lists one for | No |
| RPM | Yes | No | No | Yes, usually SHA-256 | No |
| XAR | No | No | No | SHA-1, or the one the archive names | No |
| macOS installer packages | No | No | No | One for each payload | No |
| CAB | No | No | Yes | One for each data block | No |
| makeself | Yes | Yes (`--ssl-encrypt`) | No | One for the whole payload | No |
| LHA | No | No | No | CRC-16 | No |
| ARJ | No | Yes (garbled) | Yes | CRC-32 | No |
| Zoo | No | No | No | CRC-16 | No |
| CPIO | Yes | No | No | None, except a sum in the crc variant | No |
| ar | Yes | No | No | None | No |

From a pipe, a ZIP's members have no type, mode, owner, comment or link target until the last one
has been read, and `extract_all()` is refused ([more](#reading-from-a-pipe)).

"No" under "From a pipe" means that the source must be able to seek.
`open_pipe(allow_temp_copy=True)` reads those formats too, from [a temporary
copy](reading.md#a-temporary-copy). Any archive cut into `.part1`, `.part2` and so on opens [as one
file](opening.md#archives-in-several-files), whatever its format.

| Format | Links | Owner | Finest modification time |
|---|---|---|---|
| ZIP | Symlinks | Numbers | 2 s, 1 s or 1 µs, by the time fields it has |
| TAR, plain or compressed | Symlinks and hard links | Names and numbers | 1 µs in a pax archive, else 1 s |
| 7z | Symlinks | None | 1 µs |
| RAR | Symlinks, and hard links in RAR5 | Names or numbers, when made with `rar -ow` | 1 µs, or 2 s in some older archives |
| ISO 9660 and UDF | Symlinks | Numbers | 1 s, or 10 ms when stored in ISO 9660. 1 µs in UDF |
| SquashFS | Symlinks and hard links | Numbers | 1 s |
| macOS disk images | Symlinks and hard links | Numbers | 1 s in HFS+, 1 µs in APFS |
| Debian packages | Symlinks and hard links | Names and numbers | As in TAR |
| RPM | Symlinks and hard links | Names | 1 s |
| XAR | Symlinks and hard links | Names and numbers | 1 s, or 1 µs when stored |
| macOS installer packages | Symlinks and hard links | Numbers for payload files | 1 s |
| CAB | None | None | 2 s |
| makeself | Symlinks and hard links | Names and numbers | As in TAR |
| LHA | Symlinks | Numbers, and names when stored | 1 s, or 2 s from DOS |
| ARJ | Symlinks and hard links | None | 1 s, or 2 s from DOS |
| Zoo | None | None | 2 s |
| CPIO | Symlinks and hard links | Numbers | 1 s |
| ar | None | Numbers | 1 s |

An archive holds only what the tool that made it wrote, so a member can have less than its row says.
Three things surprise people:

- **Hard links in a ZIP or a 7z come back as copies.** Neither format has them, so the tool that
  made the archive stored the file once for each name.
- **A ZIP never has owner names,** only the numbers, and a 7z has no owner at all.
- **Some things are never restored.** Extended attributes and ACLs aren't written to disk, sparse
  files are written in full, and device files and named pipes are
  [refused](extracting.md#what-each-policy-does-with-unusual-members).

## Everyday archives

### ZIP

Archivey reads the index at the end of the file, so listing is quick and every member can be read
directly.

- **Supported:** every compression method in common use, and with `[recommended]` the old PKZIP ones
  too (Shrink, Reduce, Implode and DCL Implode). The package `archivey-legacy-formats` reads those,
  and you can install it alone. ZipCrypto, and WinZip AES with `[recommended]`. Sets split by 7-Zip
  (`name.zip.001`, `.002`, …) or spanned by `zip -s` or WinZip (`name.z01`, `.z02`, …, `name.zip`),
  opened from any part when all parts are in one folder. Archives over 4 GiB that macOS Finder wrote
  without ZIP64.
- **Not supported:** WinZip's JPEG, WavPack and MP3 methods and IBM's mainframe methods. A member
  that uses one is listed normally, and reading it raises `UnsupportedFeatureError`. PKWARE Strong
  Encryption.
- **Split sets:** a missing part raises `TruncatedError`.
- **Encryption:** ZipCrypto's password check lets about one wrong password in 256 through, so a
  wrong password and a damaged member fail with the same error, and its decryption is slow, a few
  MiB/s.
- **Names:** a name not flagged as UTF-8 is still read as UTF-8 when it is valid UTF-8, because
  many tools write UTF-8 without setting the flag. Otherwise archivey uses `fallback_encoding`, or
  cp437 by default. Unlike `zipfile`'s `metadata_encoding`, `fallback_encoding` applies only to
  names that are not valid UTF-8.
- **Archives from macOS:** in a ZIP over 4 GiB that Finder wrote without ZIP64, which 7-Zip and
  `zipfile` can't read, a member's size can be listed as `None` until a full read fills it in.
  Finder also adds `__MACOSX/` sidecar files ([macOS sidecar
  files](opening.md#macos-sidecar-files)).

Damaged and unusual archives are read as far as they can be, and each problem is reported with a
diagnostic: a missing or damaged index, local headers that disagree with the index, bytes missing
from the middle, or data after a member's compressed stream. The
[ZIP development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/zip.md)
describes each case and the error it raises.

### TAR (and compressed TAR)

Members of a plain `.tar` file are read directly. A compressed TAR is solid: reaching a member
means decompressing everything before it, so a single `stream_members()` pass is the fast way to
read many members. Reading one by name after listing resumes from the nearest restart point
([Seeking in compressed files](#seeking-in-compressed-files)).

- **Supported:** GNU, POSIX (pax), ustar and old v7 tars, which have no `ustar` signature and
  are recognised by their checksum. Hard links, extracted as hard links. Sparse members
  (`tar -S`). Every compressor in [Single-file compressors](#single-file-compressors).
- **Multi-volume sets** written by GNU `tar -M` (GNU format, the default): pass the volumes as
  a list, in order, or name them `x.tar.part1`, `x.tar.part2` … and open any one. They read as
  the one archive GNU tar wrote. A missing volume, or volumes out of order, raise
  `TruncatedError` naming the volume, when the files are listed. Gaps the bytes do not show, as GNU
  tar does not see them either: a missing volume that both started and ended between files or among
  the headers before a file's data (a long name, or a link or folder header), and one that ended
  inside a file whose contents are a TAR, where the next volume opens on a long name in that inner
  TAR. The files in it are then not listed, and in the second case the inner TAR's files after the
  cut are listed as the archive's own. A set written with `-V` numbers its volumes, and these gaps
  are refused too. A set in GNU tar's POSIX format (`--format=posix -M`) raises
  `UnsupportedFeatureError`. One volume opened alone is a cut archive: a file continued from the
  volume before is listed as `OTHER`, and a file cut at its end raises `TruncatedError`.
- **Headers** are read the way GNU tar reads them, the same on every Python version. Where tools
  disagree on a member's name, link target or size, archivey gives GNU tar's answer and reports a
  diagnostic.
- **Sparse members** are extracted with their holes filled with zeros. That output
  counts towards the ratio limit, so a very sparse file can raise `ResourceLimitError`.
  `member.is_sparse` tells you which members are sparse. For an archive you trust, raise
  `DecoderLimits.max_ratio`.
- **A tar cut exactly between two members** looks complete, because a tar has no member count.
  Archivey reports the missing end blocks as `ARCHIVE_EOF_MARKER_MISSING`, which
  `DiagnosticPolicy.STRICT` raises, for when you need the listing proven complete. A cut inside a
  member always raises `TruncatedError`.
- A tar made by macOS `tar` can hold `._name` sidecar files
  ([macOS sidecar files](opening.md#macos-sidecar-files)).

Damaged headers, and header shapes no writer produces, are refused or reported with a diagnostic.
The [TAR development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/tar.md)
describes each case.

### 7z

Archivey reads the index at the end of the file. Members are solid, so reaching one decodes the ones
before it in its block, unless the archive was written without solid blocks (`7z -ms=off`). A
`stream_members()` pass always decodes each solid block once. By default, opening its members one
after another in archive order does too, and opening a member before the last one you read decodes
the block again from its start. Every open starts over with `seekable_members=True`, in a
block whose files have only one checksum between them, and in an encrypted block with no checksum
that confirmed the password.

A symlink's target is stored with the file data, so listing an archive with symlinks decodes each
block up to its last link. `extract_all()` on the whole archive reads the targets as it goes and
decodes each block once. If you call `members()` first, pass `members=` or `filter=`, or use a
policy that raises, such as `DiagnosticPolicy.STRICT`, the blocks with links are decoded a second
time. `ArchiveyConfig(read_link_targets=False)` avoids that, and leaves `link_target` as `None`
until something reads the link.

Starting over is cheaper in a large LZMA2 block that 7-Zip wrote with several threads, which it does
by default: it has a restart point about every four times the dictionary size (every 64 or 128 MiB
at the default level, depending on the version), and archivey decodes from the last one before the
member. Blocks that are encrypted, use an executable or Delta filter, or have one checksum for
several files always decode from the start, and so does any archive read from a remote file or from
inside another archive.

- **Supported:** LZMA, LZMA2, Deflate, BZip2, Delta and the executable filters, including BCJ2,
  ARM64 and RISC-V, in the core install (the last three are slower without
  [archivey-speedups](install.md#faster-decoders-archivey-speedups)). PPMd, Deflate64, Brotli, LZ4,
  AES encryption, and Zstandard[\*](#overview), with `[recommended]`. Self-extracting `.exe` files,
  code-signed ones included.
- **Not supported:** rare LZMA settings that 7-Zip writes only when asked (for example
  `-mlc=8`). Such an archive can be listed, and reading its members raises
  `UnsupportedFeatureError`.
- **Encryption:** 7z stores no password check. A wrong password usually makes decompression fail,
  or else the data fails its CRC. Only a member stored without compression and without a CRC can
  come back as garbage, which archivey reports as unchecked data (`DIGEST_UNVERIFIABLE`). With
  encrypted headers, a wrong password raises `EncryptionError`, except in archives written by
  `py7zr`, which store no header checksum: there a wrong password can, rarely, list garbage
  members.
- **Names** are stored as UTF-16, so `fallback_encoding` has no effect.

Damaged archives, and the details of confirming a password among several candidates, are covered
in the [7z development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/7z.md).

### RAR

Archivey reads the RAR structure itself, RAR 1.5 to RAR5, but no Python package decodes RAR
compression. Listing and reading uncompressed members need nothing extra. Compressed members are
decoded by running RARLAB's `unrar` (or `rar`) 6.0 or later, found on `PATH` or, on Windows, in a
WinRAR installation, or else The Unarchiver's `unar` 1.10 or later
([Getting unrar](install.md#getting-unrar)). With neither, reading a compressed member raises
`PackageNotInstalledError`. `RarOptions.decompressor`, in `ArchiveyConfig.format_options`,
picks the program:

```python
from archivey.config import RarOptions

RarOptions(decompressor="auto")   # default: unrar when found, otherwise unar
RarOptions(decompressor="unrar")  # only unrar; unar is never run
RarOptions(decompressor="unar")   # only unar
RarOptions(decompressor="none")   # run no program
```

- **Supported:** RAR 1.5 to RAR5, solid archives, volume sets (`.part1.rar`, or `.rar` with
  `.r00`) opened from any volume when all are in one folder, encryption (encrypted headers need
  `[recommended]`), and file versions (`rar -ver`).
- **`unar` exposes the password.** `unar` takes the password on its command line, where other
  users on the same machine can see it. On a shared machine, install `unrar`, or set
  `RarOptions(decompressor="unrar")`. `unar` also gets some archives wrong, and archivey refuses
  those reads before running it.
- **Solid archives,** where reaching a member decodes every member before it: a
  `stream_members()` pass decodes the archive in one run. Opening members
  out of order decodes the solid stream again from its start each time.
- **Volume sets:** if a volume is missing, the members in the remaining volumes are listed, and
  reading a member with data in the missing volume raises `TruncatedError`.
- **Encryption:** RAR5 stores a password check, so a list of passwords is tried quickly. RAR 1.5-4
  doesn't, so each wrong candidate costs a decode, and putting the likely password first is faster.
  For the same reason, a wrong password and a damaged member fail there with the same
  `EncryptionError`.
- **File versions:** older revisions are listed under names like `path;1`, as `unrar`
  names them, with the number in `extra["rar.file_version"]` and `is_current=False`. Extraction
  skips them by default.
- **Names** in RAR 1.5-4 that are stored only as 8-bit bytes are read as UTF-8 when they are valid
  UTF-8. Otherwise they're decoded with `fallback_encoding`, or by default with cp437 for an archive
  from DOS or Windows and windows-1252 otherwise.
- **With `unrar` older than 7.00**, a large member or solid stream from an archive opened as a
  stream (not a path) is copied whole to a temporary file before `unrar` reads it.
  `SpoolLimits.max_bytes` (1 GiB by default) bounds the copy, and a read over it raises
  `ResourceLimitError`. `unrar` 7.00 or later avoids the copy.
- **No timeout:** a member read waits as long as `unrar` does. A solid archive can produce nothing
  for a long time while `unrar` decodes the members ahead of the one you asked for.

Damaged archives, and the details of how archivey runs `unrar` and `unar`, are covered in the
[RAR development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/rar.md).

## Single-file compressors

A compressed file holds one file, so archivey lists it as one member, named after the source
without its compression extension (`notes.txt.gz` holds `notes.txt`, `sessionstore.jsonlz4` holds
`sessionstore.json`), or `data` for a source with no name. The [Overview](#overview) says what each
format needs. A member stream can seek only with `seekable_members=True` ([Seeking in compressed
files](#seeking-in-compressed-files)).

- **Not supported:** Hadoop's `.snappy` files and raw Snappy blocks, which have no signature,
  and lzip files from lzip before 1.0, which raise `UnsupportedFeatureError`.
- **Size:** most formats store no original size that can be read without decoding, so
  `member.size` is often `None` at listing and is filled in when a read reaches the end. `.xz` and
  `.lz` give it at open when the source can seek, and mozlz4 always does.
- **Checksums:** gzip, bzip2, xz, lzip, zlib, bzip3, lzop and Snappy files carry checksums, and so
  do the Zstandard and LZ4 files their command-line tools write. Each is checked as the data is
  read. Most cover a block or one stream rather than the whole file, so they don't appear in
  `member.hashes`. Snappy files written by Firefox use a variant checksum, which archivey reads
  although other Snappy tools refuse it. Brotli, `.Z`, LZMA Alone, mozlz4 and legacy LZ4 files have
  none, so damaged data can decode to wrong bytes with no error.
- **Cut files:** `.Z`, `.bz3`, Snappy and legacy LZ4 files have no end marker, so a file cut
  between two blocks reads short with no error. A cut mozlz4 file raises `CorruptionError`, and in
  the other formats a cut raises `TruncatedError`.
- **Concatenated files** (`cat a.gz b.gz > ab.gz`) are read as one payload in every format that
  allows it: gzip, bzip2, xz, lzip, LZMA Alone, Zstandard, LZ4 and Snappy. zlib and Brotli hold one
  stream each.
- **Bytes after the stream**, such as a signature appended to a download, don't stop the read in
  most formats. Archivey returns the whole payload, then reports `ARCHIVE_TRAILING_DATA`. `.Z`,
  `.bz3` and Snappy have no end marker, so they can't tell where the data stops: `.Z` decodes
  appended bytes as data, and `.bz3` and Snappy raise `CorruptionError` on them. mozlz4 decodes the
  whole file as one block, so it raises `CorruptionError` too. Snappy makes one exception, for zero
  bytes that run to the end of the file, such as the padding `dd` or a tape write adds: four or
  more are read past, and fewer may be a cut chunk header, so they raise `TruncatedError`.
- **Memory:** a Zstandard window, a mozlz4 size and a bzip3 block size are declared by the file.
  `DecoderLimits.max_decoder_memory` (2 GiB by default) caps the memory they ask for, and a file
  over the cap raises `ResourceLimitError`.

Some formats have more to know:

- **mozlz4** is the format Firefox keeps its session, add-on and search files in
  (`sessionstore.jsonlz4`, `search.json.mozlz4`). Archivey finds it by its header, whatever the
  extension. It decodes only once the whole file has arrived.
- **Snappy** (`.sz`) is the framing format that `snzip` and the Snappy libraries write.
- **lzop** (`.lzo`) and Snappy decode in Python, many times slower, when `archivey-compressors` is
  installed without `compress-utils` and without
  [archivey-speedups](install.md#faster-decoders-archivey-speedups), which `[recommended]` adds. A
  `compress-utils` built from source that leaves out LZO1X or Snappy is skipped for that format.
- **bzip3** (`.bz3`) needs `[bzip3]`, whose library is in neither `[recommended]` nor `[all]` and
  doesn't install on PyPy or free-threaded Python 3.13 ([Install](install.md#bzip3)).
- **uuencode and base64** compress nothing, but they wrap a file as text, so archivey peels them
  the same way: `files.tar.uu` lists the tar. A uuencoded file is found by its `begin` line, and a
  base64 one by a `.b64` or `.base64` name, or when its decoded start is a format archivey knows.
  Neither has a checksum.

The [single-file development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/single-file.md) cover when
the size arrives, how appended bytes are told apart from a damaged header, which pipe reads wait and
why, and the checks archivey adds around the accelerators.

## Disk and filesystem images

### ISO 9660

The package `archivey-disk-images` reads ISO images, which `[recommended]` includes and you can
install alone. An image can carry several name trees over the same files. Archivey lists Rock Ridge
first, then UDF, then Joliet, then plain ISO 9660, and says which in
`ArchiveInfo.extra["iso.namespace"]`.

- **Supported:** Rock Ridge, UDF, Joliet and plain ISO 9660 names. Images with only UDF, as on
  most Blu-ray discs. zisofs compression (`mkzftree`, `genisoimage -z`, `xorriso --zisofs`). Files
  of 4 GiB or more, stored in several pieces, read as one member. Raw CD images (`.bin` with or
  without its `.cue`) in Mode 1 or Mode 2 Form 1, multisession discs included. Hybrid installer
  images, with an EFI partition after the ISO data.
- **Not supported:** UDF on a rewritable or incrementally written disc (a sparable or virtual
  partition), or with extended allocation descriptors: the image is listed from another tree when
  it has one, and otherwise raises `UnsupportedFeatureError`. zisofs2 members are listed, and
  reading one raises `UnsupportedFeatureError`. Video CD, CD-i and audio-only CD images raise
  `UnsupportedFeatureError`.
- **Names:** Rock Ridge and plain names are read as UTF-8, then with `fallback_encoding` when you
  set one. Without it, a name that isn't UTF-8 takes the matching Joliet name when the image has
  one, and is escaped otherwise. Joliet names are UTF-16, and UDF names are Latin-1 or UTF-16, as
  each name says, so `fallback_encoding` has no effect on them.
- **File versions:** the `;1` at the end of a plain or Joliet file name is dropped, and the number
  is kept in `extra["iso.version"]`. When a folder holds several versions of one name, the highest
  takes the bare name, and older ones are listed as `FOO.;1` with `is_current=False`, as RAR file
  versions are.
- **Files in other trees:** a file that only an unlisted tree holds (such as Joliet or UDF, which
  Windows and 7-Zip read) is not a member. Archivey reports it with `MEMBER_READERS_DISAGREE`.
- **Boot catalog:** a bootable image's boot catalog is listed as an ordinary file, as a mounted
  image shows it.
- **CD images:** archivey reads the session an operating system would mount, from one track file
  or one per track, with or without the `.cue`. Open the `.cue` by its path: its track files are
  found on disk beside it, so a `.cue` passed as a file object or through fsspec raises
  `UnsupportedFeatureError`. When the sector addresses can't place a later session, it reads the
  first and reports `ARCHIVE_UNREAD_SESSION`.
- **Damage:** ISO 9660 stores no checksums, so damaged data comes back without an error. A
  truncated image still opens when its folders survive, with the diagnostic
  `ARCHIVE_EOF_MARKER_MISSING`, and only the files the cut reaches raise `TruncatedError`. The
  diagnostic stays off for raw sector images, `.cue` sheets and UDF-only images, and when only
  padding is missing (up to 150 blocks). A cut that reaches the folders, or the UDF anchor at block
  256, makes `open_archive` raise `TruncatedError`.

Archivey also refuses folder trees that loop back on themselves. The details, and how `.cue`
sheets and multisession discs are read, are in the
[ISO development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/iso.md).

### SquashFS

The package `archivey-disk-images` reads SquashFS images, which `[recommended]` includes and you can
install alone. gzip, xz and LZMA images need nothing more. Zstandard[\*](#overview), LZ4
and LZO images need `[recommended]`. Members are read directly. `ArchiveInfo.extra`
names the compressor (`"squashfs.compressor"`) and the block size (`"squashfs.block_size"`).

- **Supported:** SquashFS 4.0, written since 2009, alone or inside an AppImage. Files, folders,
  symlinks, hard links, sparse files (`is_sparse`), and devices, FIFOs and sockets (`OTHER`).
- **Not supported:** SquashFS 3 and older, which raise `UnsupportedFeatureError`. Extended
  attributes are not read.
- **Damage:** SquashFS stores no checksums of its own. A damaged block is caught when it doesn't
  decode to its length, or when its compressor's own check fails (zlib's Adler-32, the xz CRC).

The [SquashFS
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/squashfs.md)
cover the layout and how damaged images are handled.

### Disk images

The package `archivey-dmg` reads macOS disk images (`.dmg`, UDIF, as `hdiutil` writes them), which
`[recommended]` includes and you can install alone.
Archivey lists the files of the volumes inside it, as the Mac shows them once the image is mounted.
An uncompressed image of an ISO 9660 disk is read as that ISO.

- **Supported:** HFS+, HFSX and APFS volumes, in a GPT, an Apple partition map or no partition
  map. Every compression `hdiutil` writes: zlib (UDZO), bzip2 (UDBZ), LZFSE (ULFO), xz (ULMO), ADC
  (UDCO) and uncompressed (UDRO). Files that macOS stores compressed (decmpfs) read as their
  contents. Images encrypted with a password (`hdiutil create -encryption`), with `password=` and
  the `[recommended]` extra; without a password, opening one raises `EncryptionError`.
- **Raw disks and volumes:** a read-write `.dmg` (`hdiutil` UDRW), a copy of a whole disk or of one
  HFS+ or APFS partition reads the same way, whatever its name is. Two kinds of disk copy aren't
  recognised and need `format="dmg"`: one whose Apple partition map has 4096-byte blocks, and one
  whose first GPT is damaged, which is then read by the backup GPT at its end.
- **Not supported:** segmented images, and images encrypted before macOS 10.5 or locked by a
  certificate raise `UnsupportedFeatureError`. HFS+ volumes whose journal still holds changes,
  APFS volumes encrypted by APFS itself or sealed (macOS system volumes), and APFS Fusion
  containers raise it too when nothing else in the image can be read; beside a volume archivey
  reads, they are left out and reported as `ARCHIVE_UNLISTED_DATA`. APFS snapshots are not listed:
  you get the live files.
- **Several volumes:** an image with one volume lists its files at the top. With several, each
  volume's files sit under a folder named after the volume, as macOS names their mount points.
- **Links and metadata:** symlinks and hard links are listed as links; the second path to a file is
  a `HARDLINK` to the first. Extended attributes are in `extra["dmg.xattrs"]`. `ArchiveInfo.extra`
  has the volume names in `dmg.volumes` (and `dmg.volume_name` when there is one volume) and the
  filesystem in `dmg.filesystem`.
- **Source:** a disk image needs a file or another source that can seek, because its tables are at
  its end. From a pipe it isn't recognised, and with `format="dmg"` it raises
  `StreamNotSeekableError`. A seekable stream whose size archivey can't learn cheaply (a
  user-written wrapper over a network or decoding stream) needs `format="dmg"` too, because
  archivey doesn't seek to the end of such a stream to look. Without it, an image larger than
  about 32 KiB isn't recognised, and an image whose data is compressed with bzip2 or xz opens as a
  bzip2 or xz stream of its first block, whatever its size. With `format="dmg"` it reads as it
  does from a file.
- **Damage:** `verify_all()` checks each partition's CRC-32 as well as reading every file. On HFS+,
  damage in a volume's file list stops that volume's listing after the files before it. On APFS,
  only the files the damaged part held are left out. Either way, the other volumes are listed, and
  then the error is raised.

The [DMG development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/dmg.md) say how the image
is recognised, which damaged images are refused and why, and where archivey differs from 7-Zip.

## Packages and installers

The package `archivey-package-formats` reads the formats of this section, and [CPIO](#cpio) and
[ar](#ar). `[recommended]` installs it, and so does `pip install archivey-package-formats` alone.
Without it archivey still recognises these files, and opening one raises
`PackageNotInstalledError` with that command.

### Debian packages

A `.deb` is an ar archive holding two tars: the control files and the files the package
installs. Archivey lists it as `dpkg-deb -R` unpacks it: the installed files under their own
names, and the control files (`control`, `md5sums`, the maintainer scripts) under `DEBIAN/`.
Packages compressed with xz, gzip, bzip2 or LZMA need nothing more, and Zstandard[\*](#overview)
ones need `[recommended]`. Listing decompresses both tars. The first member opened after a listing
decompresses what comes before it once more. After that, opening members out of order costs what it
does in the same compressed TAR.

- **Package fields:** `ArchiveInfo.extra` has `deb.package`, `deb.version` and
  `deb.architecture`, each when the control file has that field, once the listing or
  `stream_members()` has read it.
- **Checksums:** each file that `DEBIAN/md5sums` lists gets its MD5 in `member.hashes`, checked
  when you read it to its end. A file whose `md5sums` line has something other than an MD5, such
  as a SHA-256 digest, is read unchecked and reported as `DIGEST_UNVERIFIABLE`.
- **The raw layout:** `format="ar"` lists the ar members instead (`debian-binary`,
  `control.tar.xz`, `data.tar.xz`, and a signature member when the package has one), to read a
  tar whole.

Archivey follows `dpkg-deb` on which members it reads, and refuses a package whose data files or
links would land in `DEBIAN/` or let one extraction write through another's symlink. The [Debian
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/deb.md) have
the rules and their limits.

### RPM

An RPM package is a header listing every file, followed by a compressed CPIO payload. gzip,
bzip2, xz and LZMA payloads need nothing more, and Zstandard[\*](#overview) ones (Fedora's default)
need `[recommended]`. Where a call takes a format, use `archivey_package_formats.RPM` or
`"rpm"`.

- **Supported:** binary and source packages, RPM 3, 4 and 6.
- **Not supported:** delta RPMs raise `UnsupportedFeatureError`. A package whose payload is in a
  compression archivey can't decode opens and lists, and reading a file raises it.
- **Listing** comes from the header alone, so nothing is decompressed until you read a member.
  Members are named as `rpm2cpio | cpio -i` extracts them: `usr/bin/tool` for `/usr/bin/tool`.
  The exception is a package built before rpm 4.12 (CentOS 7 and older): its header doesn't say
  how the payload is ordered, so listing it reads the whole payload.
- **Reading:** one compression stream holds every file. Members are listed in the order the
  payload stores them, so `stream_members()` and `extract_all()` read it once, front to back;
  opening members out of order decodes the files before them again.
- **Fields** come from the header, as `rpm` installs them. Owners are names (`uname`, `gname`),
  and `uid` and `gid` are `None`. `%ghost` files are not stored, and are not members.
  `ArchiveInfo.extra` holds `rpm.name`, `rpm.version`, `rpm.release`, `rpm.arch` and more.
- **Checksums:** the header's own digests are checked at open, and each file's digest as it is
  read. They catch damage, not tampering: signatures are not checked, so use `rpm -K` for that.

Damage to the payload is found only when a member is read, since listing never reads it. The
[RPM development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/rpm.md)
cover payload forms, hard links, symlink targets and how damage is reported.

### XAR

The archive format written by Apple's `xar` and `bsdtar --format xar`. macOS installer packages
and `.xip` files are XAR archives too: archivey opens them as
[installer packages](#macos-installer-packages), and as XAR only with `format="xar"`. Members are
read directly, each compressed on its own.

- **Supported:** stored, gzip, bzip2, LZMA and xz data. MD5, SHA-1, SHA-224, SHA-256, SHA-384
  and SHA-512 checksums.
- **Not supported:** signatures are not checked.
- **Checksums:** the index's own checksum is checked at open. Each file stores a checksum of its
  data (SHA-1 by default), which is in `member.hashes` and checked when you read the member to
  its end.
- **Names** stored as base64, as writers do for bytes that aren't UTF-8, are decoded with
  `fallback_encoding` like names in any other format.

The [XAR development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/xar.md) cover the index,
its limits, hard links, and the shapes archivey refuses.

### macOS installer packages

A macOS installer package (`.pkg`, `.mpkg`, written by `pkgbuild` and `productbuild`) or an
Xcode `.xip` is a [XAR](#xar) archive whose payloads are compressed CPIO archives. Archivey lists
the files inside the payloads, as `pkgutil --expand-full` unpacks them, under a folder named after
the payload: `app.pkg/Payload/Applications/App.app/...`. `Distribution`, `PackageInfo`, `Bom` and
the other files are listed as they are.

- **Supported:** component packages, product archives with one folder per component, and `.xip`.
  Payloads compressed with gzip or Apple's pbzx.
- **Not supported:** signatures are not checked, so use `pkgutil --check-signature` for that.
- **Listing** decodes every payload. Within one payload, reading a file decodes the payload up to
  it, so `stream_members()` and `extract_all()` decode each payload once.
- **Checksums:** each payload's XAR checksum, when it is one archivey checks, is checked as the
  listing reads it, and a payload that fails raises `CorruptionError`. Files from a payload have
  nothing in `member.hashes`; `Distribution`, `Bom` and the other XAR files keep their XAR checksum
  there.
- **The raw layout:** `format="xar"` lists the XAR files instead, with each payload as one file.

A payload that is not a CPIO, or that is stored with a XAR encoding archivey does not read or
`FormatPolicy` turns off, is listed as the one file it is. The
[XAR development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/xar.md)
cover packages too.

### CAB

Microsoft cabinets: Windows updates and drivers, the payloads inside many installers, and what
`makecab` and `gcab` write. They need nothing more than the package: MSZIP is read with Python's
`zlib`, and LZX is decoded in Python, at a few megabytes a second, or faster with
[archivey-speedups](install.md#faster-decoders-archivey-speedups).

- **Supported:** stored, MSZIP and LZX folders, cabinets split across several files, and the
  cabinet inside a Windows installer ([Self-extracting archives](#self-extracting-archives)).
- **Not supported:** Quantum-compressed members are listed, and reading one raises
  `UnsupportedFeatureError`.
- **Split cabinets:** open any one file of the set (`disk1.cab`, `disk2.cab`), and archivey finds
  the others beside it by the names their headers give. If the files were renamed, pass them as a
  list, in order. With one missing, `members()` raises `TruncatedError` naming it, and the files
  that don't need it still read.
- **Solid folders:** a cabinet groups its files into folders, each one compressed stream.
  Reaching a file decodes its folder from the start. Reading the files in listed order, as
  `stream_members()` does, decodes each folder once.
- **Names** are UTF-8 when valid, otherwise decoded with `fallback_encoding`. A Japanese cabinet
  from `makecab` is usually `fallback_encoding="cp932"`. A cabinet stores paths, not folders, and
  `\` becomes `/`.
- **Checksums:** each data block stores a checksum, checked as it is read, so a member read to its
  end is checked when its blocks carry one (some writers store 0, meaning none).

Archivey also refuses a cabinet whose file table doesn't match its folders. The
[CAB development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/cab.md)
have the details.

### makeself

A makeself archive is a `.run` installer: a shell script that unpacks the TARs stored after it.
NVIDIA's Linux drivers, VirtualBox extension packs and many vendor SDKs are shipped this way.
Archivey reads the TARs and never runs the script. It finds them by
the script's first lines, whatever the file is called. The payload needs what its compressor needs
(as for the same `.tar.gz`, `.tar.zst`, …). Listing decompresses it. The first member opened after a
listing decompresses what comes before it once more. After that, opening members out of order costs
what it does in the same compressed TAR, plus a little more for a `--base64` payload: going back
decodes up to about 300 KiB of the base64 again.

- **Supported:** makeself 2.2.0 and later. Several payloads (makeself 2.2.0 to 2.4.0 add a TAR
  at each `--append`), listed in the order makeself extracts them. `--base64` payloads, and
  `--ssl-encrypt` ones with `password=` and `cryptography`.
- **Not supported:** `--gpg-encrypt` payloads raise `UnsupportedFeatureError`.
- **Checksums:** the CRC, MD5 and SHA-256 that the script stores for each payload are checked
  when the payload is read to its end. A mismatch raises `CorruptionError`.
- **Archive fields:** `ArchiveInfo.extra` holds the label, the command run after extraction
  (`makeself.script`), the target folder and the compression.

Since archivey doesn't run the script, a script that does more than unpack can leave a different
result than running the `.run` file would. The [makeself
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/makeself.md)
cover the header forms, the encryption schemes and the limits.

## Older and Unix formats

### LHA

LHA and LZH archives, from LHarc, LHA and their kin on DOS, the Amiga, OS/2, OS-9, the Atari ST
and Japanese PCs, and from LHa for UNIX. The package `archivey-legacy-formats` reads them, which
`[recommended]` includes and you can install alone. It decodes the methods itself, in Python, at
about 4 to 8 MB a second, or faster with
[archivey-speedups](install.md#faster-decoders-archivey-speedups). Each member is compressed on its
own and read directly.

- **Supported:** header levels 0 to 3. Stored members and the `-lh1-`, `-lh4-` to `-lh7-`,
  `-lhx-`, `-lk7-`, `-lzs-` and `-lz5-` methods. Self-extracting programs for DOS, Windows, the
  Amiga, the Atari and the X68000 ([Self-extracting archives](#self-extracting-archives)). Mac
  files from MacLHA, read as their data fork, or their resource fork when the data fork is empty,
  as `lhasa` reads them.
- **Not supported:** `-lh2-`, `-lh3-`, `-pm1-` and `-pm2-` members. They are listed, and reading
  one raises `UnsupportedFeatureError`.
- **Checksums:** each member stores a CRC-16 of its data, checked when you read it to its end.
- **Names** are UTF-8 when valid, otherwise decoded with `fallback_encoding`. An archive from a
  Japanese PC is usually `fallback_encoding="cp932"`.

The [LHA development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/lha.md) cover header
levels, the per-system fields, and how the MacLHA wrapper is recognised.

### ARJ

ARJ archives, from ARJ for DOS, ARJ32 and ARJ for Unix (the `arj` command on Linux). The package
`archivey-legacy-formats` reads them, which `[recommended]` includes and you can install alone. It
decodes methods 0 to 4 itself, in Python, at about 10 to 30 MB a second, or faster with
[archivey-speedups](install.md#faster-decoders-archivey-speedups). Each member is compressed
on its own and read directly.

- **Supported:** methods 0 (stored) to 4. Self-extracting programs: ARJ's DOS `.EXE` modules and
  ARJ for Unix's ELF programs ([Self-extracting archives](#self-extracting-archives)).
- **Passwords:** garbled (password-protected) members read with `password=`. ARJ's garble has no
  password check of its own, so with more than one password, or a password callback, archivey
  decodes each candidate to the member's checksum before the read. One password is decoded once,
  and a wrong one fails the read with `EncryptionError`.
- **Volume sets:** `.arj`, `.a01`, `.a02` and so on open from any one volume when all are in one
  folder, or as a list in order. If volumes are missing, the files in the others are listed, then
  `members()` raises `TruncatedError`, and so does reading a file with a part in a missing volume.
  If the first volume is a self-extracting program, pass the volumes as a list.
- **Not supported:** members encrypted with ARJ's later GOST cipher raise `UnsupportedFeatureError`
  when read.
- **Checksums:** each member stores a CRC-32 of its data, checked when you read it to its end.
- **Names** are UTF-8 when valid, otherwise decoded with `fallback_encoding`. DOS archives are
  usually `fallback_encoding="cp437"`, or `"cp866"` from Russian systems.

The [ARJ development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/arj.md) cover the
per-system fields and the ARJ-SECURITY envelope.

### Zoo

Zoo archives, from the `zoo` command on Unix, DOS, VMS and the Amiga. The package
`archivey-legacy-formats` reads them, which `[recommended]` includes and you can install alone. It
decodes the methods itself, in Python, at about 3 to 10 MB a second. Each member is
compressed on its own and read directly.

- **Supported:** stored, LZW and LZH members, long names, directories, comments, time zones and Unix
  permissions.
- **Older versions:** an archive can keep several generations of a file. All are listed, only the
  latest has `is_current` set, and `extract_all()` writes that one. `member.extra["zoo.generation"]`
  is the number.
- **Deleted files:** `zoo` only marks a file as deleted, and its data stays until the archive is
  packed. archivey leaves these out and counts them in `reader.info.extra["zoo.deleted_count"]`. To
  list and read them, pass `ArchiveyConfig(format_options=[ZooOptions(include_deleted=True)])`, with
  `ZooOptions` from `archivey_legacy_formats`. `extract_all()` still leaves them out.
- **Not supported:** self-extracting programs.
- **Checksums:** each member stores a CRC-16 of its data, checked when you read it to its end.
- **Names** are UTF-8 when valid, otherwise decoded with `fallback_encoding`.

The [Zoo development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/zoo.md) cover the
directory's layout and the methods.

### CPIO

CPIO is the old Unix archive format still used inside RPM packages, Linux initramfs images and macOS
installer payloads. The [package for software packages](#packages-and-installers) reads it. Members
are read directly, or inside a compressor (`.cpio.gz`, …) one after another, as in a compressed TAR.

- **Supported:** the binary (either byte order), odc, newc and crc variants, plain or inside any
  compressor a TAR can be in. `ArchiveInfo.extra["cpio.variant"]` names the variant as GNU cpio's
  `-H` option does. In crc, each file's checksum is checked as it is read.
- **Initramfs images:** CPIO archives written one after another in one file are listed as one
  archive, including a compressed one at the end. That is how Linux distributions build an
  initramfs. `reader.cost` says from the start that reading such a file needs decompression. A cut
  or damaged plain CPIO file may say so too. The cost can still change when the listing reaches
  the compressed part if archivey could not read the end of the file cheaply (a pipe, a stream of
  unknown size, a compressed member of another archive), or if the end looks like that of a plain
  archive.
- **Detection:** a binary archive (GNU cpio's default) has only a 2-byte magic, so it is found
  only by a name ending in `.cpio` (or `.cpio.gz`, …), or with `format="cpio"` or
  `always_probe_content=True`.
- **Hard links:** names that share a device and inode are one file. newc and crc store the data
  with the last name, so archivey lists that name first and the others right after it as
  `HARDLINK` members. binary and odc store the data with every name, but cut the inode number
  short, so two files can share one: when their size, mode, owner or time differs, archivey lists
  both as files.
- **Endings:** an archive cut before its trailer raises `TruncatedError`.

The [CPIO development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/cpio.md) cover afio's
large headers, detection inside a compressor, and data after the last trailer.

### ar

ar archives (static libraries, Windows `.lib` files) are read by the [package for software
packages](#packages-and-installers). Every member is a file, read directly: ar has no folders or
links.

- **Supported:** the GNU (System V, Windows `.lib`) and BSD (macOS) dialects.
  `ArchiveInfo.extra["ar.dialect"]` says which.
- **Not supported:** thin archives (`!<thin>`), which only name files kept outside them, raise
  `UnsupportedFeatureError`.
- **Symbol table:** the index a linker uses to find which member defines each symbol (`/`,
  `/SYM64/`, `__.SYMDEF`) is not listed as a member. `ArchiveInfo.extra["ar.symbol_table"]` is
  `True` when the archive has one; its contents are not read.
- **macOS padding:** macOS `ar` pads members with newlines and counts the padding in the size, so
  the padding is part of the member, as `llvm-ar` and `bsdtar` extract it.

The [ar development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/ar.md)
cover long names in each dialect and the streaming details.

## Directory

A folder on disk can be opened like an archive, with the same API, which helps tests and code that
handles folders and archives alike. It needs nothing extra. Member streams have the same defaults
as an archive's: forward-only, one at a time, until you pass `seekable_members=True` or
`concurrent_operations=True`.

- **Hard links:** when several names in the folder share one file, the first name the walk reaches
  is a `FILE` and the others are `HARDLINK` members to it, as `tar` lists them.
- **Names** come from the filesystem, so `fallback_encoding` has no effect.
- **`/proc` and `/sys`** files report sizes that aren't their content's, so they are listed with
  `size` set to `None` and read to their end.

The [directory
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/formats/directory.md)
cover the walk order and symlinks.

## Seeking in compressed files

If you'll seek backwards often inside a compressed member, extracting it to a file first is
usually faster, unless its format keeps a restart point near every target (the first group below).
The same points decide how fast archivey opens one member of a `.tar.gz` or other compressed TAR by
name.

A member stream can seek when you pass `seekable_members=True`
([Seeking inside a member](reading.md#seeking-inside-a-member)). A seek forward decodes the bytes
in between. A seek backward resumes from the last point before its target where decoding can
restart, or from the start of the stream when there is none.

**Always near the target:**

- **gzip, zlib, and Deflate members of ZIP and 7z:** from a point archivey keeps about every MiB
  that a read has passed, except on PyPy ([PyPy](install.md#pypy)). `[seekable]` adds an
  accelerator that keeps its own points.
- **bzip2:** from the start of the block, which holds about 900 kB of data at the default level.
- **bzip3:** from the start of the block. Its size is set by the writer, and is 16 MiB by default.
- **lzop:** from the start of the block, 256 KiB of data by default.
- **Snappy:** from the start of the chunk, which holds at most 64 KiB of data.
- **Legacy LZ4** (`lz4 -l`): from the start of the block, which holds 8 MiB of data.
- **uuencode and base64:** from a point archivey keeps about every 192 KiB that a read has passed.

**Near the target only if the file was written in pieces:**

- **xz:** from the start of a block, found from the file's index without decoding.
  Single-threaded `xz` writes one block. `xz -T0` writes one every 24 MiB at the default level.
- **lzip:** from the start of a member. `lzip` writes one, and `plzip` writes several for a large
  file.
- **LZ4:** from the start of a frame. `lz4` writes one frame per file.
- **Zstandard:** from the start of a frame. `zstd` writes one frame per file. Files in the
  Seekable Zstandard format have many frames, and archivey finds them without decoding.
- **Unix compress (`.Z`):** from a reset code (CLEAR), which the writer adds only when compression
  gets worse.

**Always from the start:** LZMA Alone, Brotli and mozlz4. Archivey keeps no restart points in
them.

## Detection

Archivey decides the format from the file's contents first and its name last, so a wrong extension
doesn't matter. `detect_format()` returns the answer without opening the archive
([Opening](opening.md)).

- **Magic first:** most formats start with a fixed signature, and archivey checks it before
  anything else. When only the name matched and decoding then fails, the error has
  `format_unconfirmed=True`.
- **Formats with no signature** (LZMA Alone, zlib and Brotli) can only be recognised by trying to
  decode them, and ordinary binary files sometimes pass that test. So archivey tries only when the
  name ends in one of their extensions (`.lzma`, `.zz`, `.br`, and their `.tar.` forms). To read
  one with no name or another name, pass `format=`, use `open_stream()`, or set
  `ArchiveyConfig(always_probe_content=True)`.
- **Archives behind a program or other bytes** are found too
  ([Self-extracting archives](#self-extracting-archives)).
- **A file that is two formats at once** gets one fixed answer. Pass `format=` to read it as the
  other.

The [detection
development docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/topics/detection.md)
give the full order of the checks, each format's probe, and how signed and resource-packed
installers are handled.

## Reading from a pipe

A pipe, a socket or an HTTP response can be read once, from start to end, with
`open_pipe` ([Reading from a pipe](reading.md#reading-from-a-pipe)). It reads any source that way,
one that can seek included, so the lists below hold for the function, not for the object you pass.
Whether a format can be read that way depends on where it keeps what archivey needs.

- **Can be read from a pipe:** TAR and compressed TAR, CPIO, ar, Debian packages, RPM, makeself,
  and every single-file compressor. ZIP too, but in the loop its members have [no type, permissions
  or comment](reading.md#a-zip-from-a-pipe), and `extract_all` needs a copy.
- **Need a source that can seek:** RAR, 7z, ISO 9660, SquashFS, DMG, XAR and macOS installer
  packages, CAB, LHA, ARJ and Zoo. Opening one with `open_pipe` raises `StreamNotSeekableError`,
  unless you pass `allow_temp_copy=True`, which reads it from [a temporary
  copy](reading.md#a-temporary-copy).

Some formats behave differently from a pipe:

- **TAR** reads up to 1 MiB past the end of the archive (4 MiB through gzip, bzip2, xz, zstd, LZ4,
  lzip or zlib) to check for trailing data, so the listing ends only when the sender closes the
  pipe.
- **ZIP** members are complete only after the loop. A symlink then has its `link_target`, unless its
  data is damaged. If it's encrypted, or compressed with something other than Deflate, it may need
  you to read its data in the loop. A deflated one has no target with `use_rapidgzip=ON`, which
  can't read it from a pipe. A Unix symlink's target must also be one line of up to 4096 bytes.
  Nothing tells such a target from a small file, so archivey keeps the text of both until the end,
  up to a quarter of `ListingLimits.max_metadata_bytes` (16 MiB by default). Past that, it drops the
  longest, and if one of those was a symlink's target, the loop ends with `ResourceLimitError`.
  Raise the limit, or set `read_link_targets=False` if you don't need the targets. A name written
  with backslashes becomes one with `/` at that point too. The index at the end must agree with what
  was read: one that leaves out, renames or contradicts a member raises `CorruptionError` at the end
  of the loop, where a file is read by its index. Of several passwords, the first that passes the
  member's quick check is used. A member whose size comes after its data can't be read when it uses
  WinZip AES, PPMd, Shrink, Reduce or Implode, or LZMA with no end marker. A compressed member of
  that kind is decompressed even when you skip it, because only that shows where it really ends.
  When it's damaged, goes over a limit or uses a method archivey can't read, the loop ends there
  with that error. `allow_temp_copy=True` has none of these limits.
- **Compressed files** are decoded from what has arrived. bzip2 and bzip3 decode only whole blocks
  (about 900 kB, and 16 MiB by default), mozlz4 decodes only once the whole file has arrived, and
  `open_pipe` on a file of a few KiB waits for the pipe to close. Close the sending side when
  the file is done.
- **Detection** sees only the start of a pipe. A `.dmg` isn't recognised, because its marker is at
  the end, unless `allow_temp_copy=True` lets archivey look at a copy. LZMA Alone, zlib and Brotli
  have no name to go by, so they need `format=`. An archive behind other bytes is found only within
  the bytes that have arrived when detection runs.

## Self-extracting archives

A self-extracting archive is a program with an archive stored after it, or for some Windows
installers inside it. Archivey reads the archive and never runs the program. It finds:

- a ZIP, 7z, RAR, LHA, ARJ, CAB or SquashFS behind a Windows, Linux or macOS program. An AppImage
  is a Linux program with a SquashFS image after it, so its files can be listed and extracted;
- the cabinet inside a Windows installer, such as one made with IExpress, and the first cabinet of
  a WiX bundle, which holds its setup screens;
- the DOS, Windows, Amiga, Atari and X68000 self-extractors of LHA, and ARJ's own;
- any of those behind a `#!` launcher, such as a Python zipapp (`.pyz`), and a compressed TAR behind
  a shell-script installer, such as CMake's CPack `.sh`;
- any of those behind other bytes, such as an image, within the first 2 MiB.

`FormatInfo.prefixed` is `True`, and `payload_offset` says where the archive starts. A signed
Windows program's signature isn't reported as data after the archive. makeself `.run` installers
are their own format ([makeself](#makeself)).

The [prefixed-archives
development
docs](https://github.com/archivey-dev/archivey/blob/main/dev-docs/topics/prefixed-archives.md) cover
how far the search goes and how installers that pack the archive as a resource are read.
