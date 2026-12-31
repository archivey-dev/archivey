# RPM

Current maintainer truth for RPM packages, binary and source. A package is two headers
and then a CPIO payload inside a compressor. The main header lists every file, so
archivey lists the package from the headers alone and decodes the payload only when a
member's data is read, in one forward pass, from a pipe too. The reader is written
against `archivey.formats`, the API a format added from outside uses, and ships in a
package of its own, `archivey-package-formats`
([`packages/archivey-package-formats/`](../../packages/archivey-package-formats/README.md)),
which `archivey[recommended]` installs. archivey itself keeps the format's name,
extension and magic (`internal/format_table.py`, `HINTED_FORMATS`), so without the
package an RPM is still recognised, and refused with what to install.

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/rpm.py`, an `RpmHandler` (`SequentialFormatHandler`) and an `RpmReader` (`SequentialReader` with `data_on_demand`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped.** archivey writes ZIP, TAR and some single-file formats ([`topics/writing.md`](../topics/writing.md)) |
| Source | A file, a stream that can seek, or a pipe (`open_pipe()`) |
| Listing cost | `INDEXED`: the file list is the header's, and listing decodes none of the payload |
| Access cost | `SOLID`: one compression stream holds every file (`DIRECT` for an uncompressed payload) |
| Dependencies | archivey. The payload is decoded by archivey's codecs (gzip, bzip2, xz, LZMA Alone, Zstandard) |
| Encryption | None |
| Checksums | The main header's SHA-256 and SHA-1 digests from the signature header, each one stored checked as the header is read; each regular file's digest from `FILEDIGESTS` (SHA-256 in current packages, MD5 in old ones), checked as it is read |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format |
| Refuses | Lead versions other than 3 and 4, and delta RPMs, at the open; a file's data in a payload compressor archivey has no codec for |
| Contract | [Guarantees](#guarantees) below, with the tests §8 names |

Not here, though a reader might look for it: signatures are not checked (only reported),
the payload digests (`PAYLOADSHA256` and friends) and the MD5 over header and payload
(signature tag 1004) are not checked, bytes after the payload's trailer are not read,
`%ghost` files are not listed, and scriptlets, dependencies and the changelog are not
exposed.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
that is [Payload rules](#payload-rules) only. A link to a section for its reasoning does
not make that section binding, so the rest of this page describes how the reader behaves
today and may change. Rows also promised in the public docs (`docs/formats.md`, RPM)
change only together with that page. Behaviour every reader shares (the reader API,
`format=` spellings, detection, limits, the timing of a failed check, the same contents
whatever the access mode, extraction rules, `MEMBER_TYPE_UNKNOWN` for a type the format
does not name) is not repeated here. The tests in the file §8 names explore each row's
cases.

**Reading a package**

| Guarantee | Why |
| --- | --- |
| Binary and source packages with an RPM 3, 4 or 6 header, a newc or stripped CPIO payload, and a gzip, bzip2, xz, LZMA or Zstandard payload compressor, or none, are read. A Zstandard payload needs what a `.zst` file needs (`[recommended]` before Python 3.14) | These are the packages rpm writes and has written (§3, `docs/formats.md`). RPM 6 writes the stripped form for every package, so a reader of newc alone would miss every new package |
| A package lists one member per file of its main header that is not a `%ghost`, read from the lead and the two headers alone: listing reads no payload byte, and `cost.listing_cost` is `INDEXED`. A package built by an rpm before 4.12 is the exception: its listing reads the payload, with `REQUIRES_DECOMPRESSION`, or `REQUIRES_SCANNING` when it has no compressor (§2.2, "Older packages") | The header is what `rpm` installs, so the listing is the package as installed. A ghost is never stored (§1). Listing a package costs two headers, however large its payload. The header of an older package does not say in which order its payload stores the files (§1) |
| A member is named as the payload stores it, relative (`usr/bin/x` for `/usr/bin/x`), and `raw_name` is the header's name. Its type, mode, size, modification time, owner names (`uname`, `gname`; `uid` and `gid` are `None`) and link target come from the header | This is what `rpm2cpio \| cpio -i` extracts, so extraction's default policy does not block every name (§6). The header carries no numeric owners |
| Members come in the order rpm writes the payload (§1), or in an older package stores it, so `stream_members()` and `extract_all()` decode it once, front to back. `cost.access_cost` is `SOLID` for a compressed payload and `DIRECT` for one with no compressor | A pass over a solid payload must not decode it more than once. The cost receipt tells a caller which access pattern is cheap (DR-10) |
| In a hard-link set (regular files sharing `FILEDEVICES` and `FILEINODES`), the last file in header order is the `FILE` and the others are `HARDLINK` members to it, listed after it. In a package built by an rpm before 4.12, the `FILE` is the set's first entry with data (its first entry when the files are empty), an entry with data of its own is a `FILE` too, and in a package with no `FILEINODES` the sets come from the CPIO entries' inode numbers (§2.2, "Older packages"). A `HARDLINK` whose size or digest in the header differs from that of the file holding its data raises `CorruptionError` when the listing reaches it | rpm stores the set's data with its last file (§1), but older versions put it elsewhere, and a hard link points back to a member already listed, as in every format. Nothing checks a link's own size and digest at a read, so they must be its target's (DR-1) |
| A package can be read forward-only: from a file, a seekable stream or a pipe (`open_pipe()`). This promises the capability, not that every operation makes exactly one pass | Packages come from mirrors and build steps as streams. The header lists every file before the payload, so nothing later is needed to list a member |
| `ArchiveInfo.format_version` is `"6"` when the header stores `RPMFORMAT`, else `"4"` for a header with an immutable region (tag 63), else `"3"` | This is rpm's own rule, so a caller can tell an RPM 6 package, which older tools refuse (§3), without parsing the header |
| `ArchiveInfo.extra` has `rpm.name`, `rpm.version`, `rpm.release`, `rpm.arch`, `rpm.source` (no `SOURCERPM` tag), `rpm.signed` (the signature header holds a signature, §2.2), `rpm.payload_compressor` (`"none"` when the tag is absent, `"gzip"` when `PAYLOADFORMAT` is absent too) and `rpm.epoch` when the header sets one, from the open | A caller can name the package and see how it was built without parsing the header. The open reads the header anyway, so the keys cost nothing (DR-15b) |

**Checksums**

| Guarantee | Why |
| --- | --- |
| Each digest of the main header that the signature header stores, SHA-256 (tag 273) and SHA-1 (tag 269), is checked at the open, before any member is listed, from a file and from a pipe. A mismatch, or a digest that is not hexadecimal, raises `CorruptionError` naming the first that differs, SHA-256 before SHA-1. A package that stores neither is read unchecked | The member list comes from the header, and no member read checks names, modes, owners or link targets. The digests catch damage, not tampering: they are not signed, and signatures are not checked (§6) |
| A regular file's digest from `FILEDIGESTS`, in the algorithm `FILEDIGESTALGO` names (MD5 when absent), is checked on a full read. A mismatch raises `CorruptionError`; a match sets `verified` to `Verification.CHECKSUM`. The listing gives the digest in `member.hashes`. Archivey reads MD5, SHA-1, SHA-224, SHA-256, SHA-384 and SHA-512; under any other algorithm id the file is unchecked and has no digest in `member.hashes`, and each read of it reports `DIGEST_UNVERIFIABLE`. In a package built by an rpm before 4.12, the listing reports it for each such file, since it reads their bytes | Bytes that differ from the package's own record must not pass as the file (DR-1). An algorithm that archivey does not have cannot be checked, which is not damage (DR-4), but bytes that reach the caller unchecked are reported, as in XAR and Debian packages, though here at the read rather than at the listing: nothing is unchecked until its bytes are read, and a package can hold thousands of files (DR-1; maintainer, 2026-12-23). An older package's listing reads the bytes, so the report comes there (maintainer, 2026-12-27) |

**Refusals and damage**

| Guarantee | Why |
| --- | --- |
| A lead version other than 3 or 4 and a payload format other than CPIO (`drpm` is a delta RPM) raise `UnsupportedFeatureError` at the open | Each is something archivey does not read, not damage (DR-4). RPM 6 packages carry lead version 4 |
| A package whose payload compressor archivey has no codec for opens and lists. Reading a file's data raises `UnsupportedFeatureError` naming the compressor | The header names every file and is not compressed, so the caller sees the whole package and can tell "needs another tool" from damage (DR-2, DR-4; maintainer, 2026-12-23). An unknown method in a ZIP, 7z or ARJ archive does the same |
| A main or signature header with bad magic, a repeated tag (but see §1, "Signed again"), an entry that starts outside the data store, a per-file array of the wrong length, or more entries or data than rpm's own bounds of 65 535 and 256 MiB raises `CorruptionError` at the open, before any member is listed. So does a tag the reader reads whose value runs past the data store or holds a string with no NUL; a tag it does not read is not checked | rpm refuses these headers too (DR-6). The listing comes from the header, so a value the reader reads must be whole before it is trusted |
| Damage to the payload is found only when a member's data is read: the listing is unaffected. A file the payload lacks where rpm's order puts it raises `CorruptionError` for that file alone, and the later files read. [Payload rules](#payload-rules) has the exact conditions. In an older package the listing meets the damage, after the members before it | Listing never reads the payload (accepted in §6). A missing file says nothing about the files after it, so they stay readable (DR-2) |
| A symlink whose payload entry stores another target than `FILELINKTOS` keeps the header's target, and is reported as `MEMBER_HEADER_AMBIGUOUS` (`ambiguity="copies_differ"`, `field="FILELINKTOS"`) once per reader, when a read of a later file passes the entry. `STRICT` raises it in that read | rpm installs the header's target, which the header digests cover; `rpm2cpio \| cpio -i` makes the payload's. No writer makes the two differ, and tools resolve it differently, so the caller is told (§6) |

**Limits**

| Guarantee | Why |
| --- | --- |
| The size both headers declare counts against `ListingLimits.max_metadata_bytes` before they are read, a header listing more files or directory names than `ListingLimits.max_members` is refused before any per-file list is built, and each member's name is weighed as it is listed. Crossing a limit raises `ResourceLimitError` | Sizes and counts come from the package, and must not decide how much memory a read takes before the limit applies (DR-9). `DIRINDEXES` lets every file share one long directory name, so the names must be weighed as they are made (§4) |

## 1. Shape

- **Lead, signature header, header, payload.** The lead is 96 bytes starting
  `ED AB EE DB`; apart from the magic it is historical (its version byte is 3 in v4
  packages and 4 in v6 ones). Both headers have one shape: `8E AD E8 01`, four reserved
  bytes, the entry count and the data size, then 16-byte entries (tag, type, offset,
  count) and the data store. The signature header is padded to 8 bytes; the main header
  is not. The payload runs to the end of the file.
- **Signed again.** A signature header can hold a region: its first entry, tag 62, says
  how many entries it covers. A package signed a second time can keep its first
  signatures there and hold the new ones after them, under the same tags; half of Red
  Hat Linux 7.3's packages do. rpm takes the later one (`headerLoad`, `lib/header.c`),
  and so does the reader, once per tag. A tag repeated inside the region, after it, or
  in the main header is still refused.
- **The header is the file list.** Names (`DIRNAMES` + `BASENAMES` + `DIRINDEXES`, or
  `OLDFILENAMES` in old packages), modes, sizes (`FILESIZES`, or `LONGFILESIZES` when a
  file is 4 GiB or more), times, owner names, link targets, flags and digests, one array
  entry per file.
- **The payload is CPIO, in one of two forms.** newc (`070701`) entries named
  `./usr/bin/x`, or the *stripped* form (`07070X`, then the file's index in the header
  as 8 hexadecimal digits, and nothing else), which RPM 6 always uses and RPM 4 uses for
  a package with a file of 4 GiB or more. Entries are 4-byte aligned from the payload's
  start, and the payload ends with a newc `TRAILER!!!` entry. rpm also ends a stripped
  payload at an index of `ffffffff` (`rpmcpioHeaderRead`), which it does not write.
- **Ghost files are in the header only.** A `%ghost` file (flag bit 6) is never stored.
- **Hard links:** regular, non-ghost files that share `FILEDEVICES` and `FILEINODES`.
  rpm writes their entries together, and only the set's last file in header order
  carries the data.
- **Entry order.** rpm 4.12 and later (`iterWriteArchiveNextFile`, `lib/rpmfi.c`) write
  every file that is not in a hard-link set in header order, then each set, ordered by
  its first file, with its files in header order. rpm reads the entries in any order.
- **Entry order before rpm 4.12.** The header does not tell it. rpm 4.0.3 to 4.11
  (`saveHardLink`, `lib/fsm.c`) put at the end every file that had more than one link
  when it was packaged, though the package holds no other link of it: in CentOS 7's
  binutils that is `ld.gold`. Before 4.10 the sets came last one first. rpm 4.0.2 and
  older wrote a set where its last file came, and source packages of rpm 2 follow no
  order the header has.
- **A symlink's target is its entry's data**, and also in `FILELINKTOS`.

## 2. The pipeline here

### 2.1 Identify

By the lead's magic at offset 0, `.rpm` by extension. There is no content probe.

### 2.2 Open and list

The walk reads the lead and both headers. For each digest of the main header the
signature header stores (Guarantees, Checksums), it hashes the main header as it reads
it, from its magic to the end of its data store. Both access modes read the header the
same way, so the check is the same in both.

The walk then hands the rest of the file to `ForwardStream.decompress()` with the codec
`PAYLOADCOMPRESSOR` names, which decodes nothing yet. With no such tag the payload is
read uncompressed: rpm's `ufdio` writes none. With no `PAYLOADFORMAT` either, the
package is from rpm 3.0.4 or older, which wrote neither, and the payload is gzip. A
compressor archivey has no codec for is not decoded either: the walk still yields every
member, and each file's read raises `UnsupportedFeatureError` before it reads the
payload (Refusals and damage). The walk then yields every member from the header, in the
order rpm writes the entries (§1), before any payload byte is read: the reader sets
`SequentialReader.data_on_demand`, and each `FILE` member's `MemberSpan.data` finds the
file's entry in the payload only when it is read (§2.3). Listing an RPM is reading its
two headers. The member's metadata comes from the header, as `rpm` installs it.

Members are named as the payload stores them, `./usr/bin/x`, so `usr/bin/x` once
normalized: what `rpm2cpio | cpio -i` extracts, relative to the directory given. The
header's absolute name is `raw_name`. A source package's names are relative already.

Device nodes, FIFOs and sockets are `OTHER` members with `extra["special_file_type"]`, as
in every format. A type the header does not name is `OTHER` too, reported with
`MEMBER_TYPE_UNKNOWN` (DR-25). None of these carries payload bytes, nor does a directory
([Payload rules](#payload-rules) 5): rpm would read such bytes as the next entry's
header, and the package fails in rpm.

Hard links: the set's earlier files are held (`ReaderContext.hold()`, counted toward the
listing's limits), and the set's last file, which carries the data, is yielded as the
`FILE` with the held ones as `HARDLINK` members to it after it. A symlink's target is
the header's (Guarantees, Refusals and damage).

**Older packages.** When `RPMVERSION` is below 4.12, or is 5.x (rpm5.org's), the walk
lists the members as it reads the payload (`_walk_payload`), each with its entry's data,
and sets its own `data_on_demand` to false before it yields the first, so the cost
receipt is right from the open. The metadata still comes from the header. A package that
names no version, or one that is not a version, is another builder's and lists from the
header, unless it has no `PAYLOADFORMAT`. A hard link with an empty entry is held until
the set's data comes; in a set of empty files the first entry is the `FILE`. A package
with no `FILEINODES` (before rpm 2.4) has its sets told by the inode numbers of the CPIO
entries. The entries' numbers are not used when the header has its own.

`ArchiveInfo`:

- `format_version`: see Guarantees, Reading a package.
- `is_solid` is true for a compressed payload and false for one with no compressor
  (`identity`, `ufdio` or no tag), which reads as a CPIO archive does. The header that
  says which is read by the open's first walk step, so the cost receipt is right from
  the open.
- `extra` (Guarantees, Reading a package): `rpm.signed` is true when the signature
  header holds an RSA, DSA, PGP, GPG or OpenPGP signature: tags 267, 268, 278, 1002,
  1005 or 1006, as rpm numbers them on disk. The keys are set once the walk has read
  the header, which the open does.

### 2.3 Member data

Each walk has one cursor in the payload (`_Payload`), shared by the data streams of the
members it yields, which moves forward only. A file's data stream, read for the first
time, moves the cursor to the file's entry by the payload rules below. archivey reads a
pass's members in the walk's order, which is the payload's, so `stream_members()` and
`extract_all` decode the payload once. `open()` of one member walks again from the start
of the archive with a cursor of its own, as for any solid archive.

#### Payload rules

These rules are part of the guarantee "Damage to the payload is found only when a
member's data is read" ([Guarantees](#guarantees)): each numbered rule is a promise, and
a change to one needs the decision a Guarantees row needs. This is the one place that
lists them.

1. An entry maps to its file as `rpm` maps it (`lib/rpmfi.c`): a newc entry by its name,
   a stripped one by its index in the header.
2. The entries on the way to a file's entry are skipped: directories, symlinks, the
   empty entries of earlier hard links, files nobody read, a ghost that rpm < 4.11
   stored, a second entry for a file already passed.
3. A stripped entry whose index is `ffffffff` ends the payload, as the newc trailer does
   (rpm's `rpmcpioHeaderRead` accepts it).
4. A file the payload lacks fails alone. The search for it stops at the next entry that
   carries a later file's data (by rpm's order, §1), leaves that entry for that file,
   and raises `CorruptionError` for this one. A payload whose data entries are in
   another order than rpm's fails the same way, for the file found out of place.
5. An entry that does not parse, a newc name the header does not list, a stripped index
   past the file list, a name longer than 4096 bytes (the longest rpm reads,
   `lib/cpio.c`), and an entry size other than the one rpm reads for the file raise
   `CorruptionError` for the read that finds them. rpm reads the header's size for a
   symlink, for a regular file outside any hard-link set and for the last file of a set,
   which carries its data; and 0 for everything else: the earlier files of a hard-link
   set, a directory, a device, a FIFO, a socket and an unknown type
   (`iterReadArchiveNext`). So payload bytes given for one of those are damage.

How the reader behaves past those rules today, not promised:

- **Payload damage that is not a missing file** (rule 5, a cut, a codec error) also
  raises for every later read of that cursor: rpm would not get past it either.
- **A symlink's payload target** is compared with the header's only when a read of a
  later file passes the entry; a symlink whose entry no read passes is not compared.
- **Nothing past the last file read is read.** Listing never reads the payload, and a
  pass stops after the last file's data, so the trailer, what follows it and the codec's
  own end check are not reached, and damage in the entries after the last file read is
  not reported.

A regular file's digest (Guarantees, Checksums) is a `MemberDigest`, checked as the data
is read. The listing puts it in `ArchiveMember.hashes`, under the name `FILEDIGESTALGO`
gives, for the six algorithms that archivey reads.

### 2.4 Extract

Nothing here is format-specific. `OTHER` members are not created; ghosts are not
members, so not created either.

### 2.5 Write

Not shipped.

## 3. In the wild

- **rpmbuild** (rpm 4.x) writes newc payloads compressed with zstd (Fedora since 31), xz
  (RHEL 8, openSUSE) or gzip, and the stripped form for a file of 4 GiB or more.
- **rpm 6.0** (2025) writes v6 packages: the stripped form always, `LONGFILESIZES`
  always, SHA-256 or stronger file digests, and `RPMFORMAT` = 6. Ubuntu 26.04's
  rpmbuild (6.0.1) does so by default; archivey reads its packages, and libarchive 3.8.5
  (the same image) refuses them with "Unrecognized archive format" (checked 2026-11-17).
  `--define=_rpmformat 4` makes rpm 6 write v4 again.
- **rpm < 4.11** sometimes stored a ghost file in the payload; rpm skips it, and so does
  archivey.
- **Source packages** hold the spec file and sources with relative names, and no
  `SOURCERPM` tag.
- `tests/fixtures/rpm/` holds rpm 4.18.2 packages, one per payload compressor, and
  `rpm6.rpm`, the same package as rpmbuild 6.0.1 writes it by default (v6, zstd). The
  stripped form was also checked against a package rpm 4.18.2 wrote for a 4 GiB file
  (not committed: its payload decodes to 4 GiB), and is built in the tests.

## 4. Threat surface

Names and link targets are archive-controlled bytes like any format's, and go through
the same extraction rules ([`threat-model.md`](../threat-model.md)). The format-specific
surface is memory a header can ask for:

- A header's entry count and data size are bounded before the index and the data are
  read (Guarantees, Refusals and damage and Limits).
- Every value read from the store is bounds-checked; a string must end inside it.
- Every per-file array must have one entry per file; a directory index must name a
  directory.
- A payload entry's name and a stripped entry's index are checked
  ([Payload rules](#payload-rules) 5).
- A header listing more files, or more directory names, than
  `ListingLimits.max_members` is refused before any per-file list is built (Guarantees,
  Limits). Below that, the memory a file costs while the walk lists is measured in
  [`rpm-measurements.md`](../investigations/rpm-measurements.md).
- Names stay split as the header stores them (directory, base) and each member is made
  as the walk yields it, since `DIRINDEXES` lets every file share one long directory
  name: joined up front, the names grow with files times directory length. Each
  member's name is weighed by the listing's limits as it is listed, so
  `max_metadata_bytes` stops a listing whose names grow that way.
- A string array cannot declare more strings than its bytes can hold.
- A tag read for one value (NAME, VERSION, EPOCH, the payload tags and the like) reads
  only its first value, whatever count its entry declares.
- Held hard links are charged to the listing's limits as they are held.
- The payload is decoded by archivey's codecs, under the caller's decoder limits and the
  decompression-ratio guard.

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| Names are relative (`usr/bin/x`) where `rpm -qpl` prints `/usr/bin/x` | **archivey** | What `rpm2cpio \| cpio -i` extracts; `raw_name` keeps the header's (§2.2, §6) |
| A hard-linked file lists under its last name | **format** | The data comes with the set's last file (§1, §2.2) |
| A `%ghost` file is not listed | **format** | It is never stored (§1) |
| Listing a package of CentOS 7 or older takes as long as decompressing it | **format** | Its header does not tell the payload's order (§1) |
| A package with neither `PAYLOADFORMAT` nor `PAYLOADCOMPRESSOR` whose payload is not gzip raises `CorruptionError`; rpm reads it | **archivey** | rpm 3.0.4 and older name neither and write gzip (§2.2). No writer of the other kind is known |
| `rpm.signed` is true for a package whose signature does not verify | **archivey** | Signatures are reported, not checked (§6) |

## 6. Decisions

- **In a package of archivey's own,** `archivey-package-formats`, written against
  `archivey.formats`, as ar and CPIO are.
- **The header is the truth, the payload only carries data.** That is how rpm installs a
  package, and the only way to read the stripped form, whose entries hold nothing but an
  index. A newc entry whose size disagrees with the header is `CorruptionError`.
- **Relative names, as the payload stores them.** An absolute name would be blocked by
  extraction's default policy; `rpm2cpio | cpio -i` extracts relative to the directory.
- **Ghosts are not members,** as `rpm2cpio` does not give them.
- **Signatures are reported, not checked.** Checking needs keys and an OpenPGP
  implementation; archivey is an archive reader, and `rpm -K` exists.
- **Every header digest stored is checked.** SHA-256 and SHA-1, as `rpm -K` checks
  every digest it finds; the first that differs is named. A package with neither (an
  old or rewritten one) is not damage. The digests are not signed, so they detect
  damage, not tampering: whoever changes the header can change them too. The
  member list comes from the header, so without this check a changed link target, mode
  or owner passed `archivey test`.
- **The listing is the header's; the payload is read only for data.** The header is what
  rpm installs and what the header digests cover, so listing needs nothing else, and
  `list` costs two headers. What this gives up, accepted by the maintainer: a file the
  payload lacks (rpm's `RPMERR_MISSING_FILE`) or a damaged payload is found only when
  data is read, and fails that read (§2.3), not the listing. Packages from before rpm
  4.12 are the exception (§2.2; maintainer, 2026-12-27), and list more slowly: from the
  header alone, files of CentOS 6 and 7's glibc-common and CentOS 7's binutils were
  taken for missing in an extraction.
- **A symlink's two targets that differ are reported, not refused** (maintainer,
  2026-11-12). The member keeps `FILELINKTOS`, which rpm installs and the header
  digests cover; `rpm2cpio | cpio -i` makes the payload's. The report is
  `MEMBER_HEADER_AMBIGUOUS` (a shape no writer produces, which tools resolve
  differently), so `STRICT` raises it. It comes only when a read passes the entry,
  after the link is listed: extraction never reads a symlink's entry.
- **Members come in the order rpm writes the payload** (§1), so a pass reads it forward
  once. Header order would put a hard-link set's data before the files rpm writes ahead
  of it.
- **Bytes after the payload are not reported.** Nothing past the last file a read needs
  is decoded, and a listing does not read the payload at all, so finding its end would
  cost every caller a full decode. `rpm2cpio | cpio` and bsdtar accept such bytes
  silently; `rpm -K` catches them through the payload digest, which is the check that
  belongs here (§7).
- **No content probe:** the lead's magic is four bytes at offset 0.

## 7. Open questions

- **The payload digests.** `PAYLOADSHA256` (and the v6 SHA-512 and SHA3-256 tags) cover
  the compressed and the uncompressed payload as a whole, including bytes no member
  reads. Checking them needs a hook in `archivey.formats` for a check that spans the
  payload; tracked internally.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests
python scripts/ci/check_format_packages.py   # installed from wheels, as CI does
```

`tests/fixtures/rpm/make-rpms.sh` writes the fixtures again with rpmbuild (as root: the
package has a device node); with `RPM6_PREFIX` set to an rpm 6.0 install it writes
`rpm6.rpm` alone. Other stripped payloads, RPM 6 headers and damaged packages are built
in the tests with `tests/rpm_builder.py`. The fixtures and the builder stay in the
repository's `tests/`, because archivey's own tests, the fuzz seeds and the library
comparisons use them too.

## 9. References

- rpm.org [V4 package format](https://rpm.org/docs/6.0.x/manual/format_v4.html),
  [V6 package format](https://rpm.org/docs/6.0.x/manual/format_v6.html), the
  [header format](https://rpm.org/docs/6.0.x/manual/format_header.html) and the tag list.
- rpm 4.18.2 `lib/rpmfi.c` (payload entry to file mapping, hard links, ghosts) and
  `lib/cpio.c` (newc and stripped entries, padding, the trailer).
