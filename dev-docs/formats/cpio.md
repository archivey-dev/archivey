# CPIO

Current maintainer truth for CPIO archives: initramfs images, RPM payloads, and what
`cpio` and `bsdcpio` write. The format is one header after another up to a member named
`TRAILER!!!`, with no index, so archivey reads it in one forward pass, from a pipe and
inside a compression stream too. The reader is written against `archivey.formats`, the API
a format added from outside uses, and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps). Its salvage search is
archivey's, which has no public name yet (`archivey.internal.salvage`).

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/cpio.py`, a `CpioHandler` (`SequentialFormatHandler`) and a `CpioReader` (`SequentialReader`), named by the package's `archivey-manifest.toml` |
| Write | **Not shipped**, for any format ([writing design](../investigations/archive-writing-design.md)) |
| Source | A file, a stream that can seek, or a pipe (`pipe=True`). Inside any single-file compression stream (`.cpio.gz`, `.cpio.xz`, …), as TAR is |
| Listing cost | `REQUIRES_SCANNING`, header by header; inside a compression stream, `REQUIRES_DECOMPRESSION`, as a compressed TAR is |
| Access cost | `DIRECT` from a source that can seek; inside a compression stream, `SOLID`, as a compressed TAR is |
| Dependencies | archivey |
| Encryption | None |
| Name encoding | Bytes. UTF-8 first, then `fallback_encoding`, then escaped, as in every format |
| Checksums | crc only: the header's 32-bit sum of a regular file's data bytes, checked as the data is read (GNU cpio stores none for a symlink) |
| Refuses | An afio large header that declares extra bytes, with `UnsupportedFeatureError` |
| Contract | [Guarantees](#guarantees) below, with the tests §8 names. No OpenSpec spec |

Not here, though a reader might look for it: `ArchiveInfo.format_version` is always
`None` (the variant is in `extra["cpio.variant"]`, §6), and a second archive
concatenated after the first, as in many initramfs images, is reported as trailing data
rather than listed (§6). An RPM package is a format of its own ([`rpm.md`](rpm.md)).

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
those are [Hard-link rules](#hard-link-rules) and [Salvage rules](#salvage-rules) only.
A link to a section for its reasoning does not make that section binding, so the rest of
this page describes how the reader behaves today and may change. Rows also promised in
the public docs (`docs/formats.md`, CPIO) change only together with that page. Behaviour
every reader shares (the reader API, `format=` spellings, detection, limits, extraction
rules, how salvage mode is turned on and bounded, a time no `datetime` can hold,
`MEMBER_TYPE_UNKNOWN`, `MEMBER_SPECIAL_FILE_HAS_DATA`) is not repeated here. The tests
in the files §8 names explore each row's cases.

**Reading an archive**

| Guarantee | Why |
| --- | --- |
| The binary (either byte order), odc, newc and crc variants are read, and afio's large header inside an odc archive | These are the variants GNU cpio, bsdcpio, afio and the kernel's tools write (§3), so a caller need not know which tool made the archive |
| Every variant can be read forward-only: from a file, a seekable stream or a pipe, and inside the single-file compression streams archivey reads. This promises the capability, not that every operation makes exactly one pass | Initramfs images are usually compressed, and archives often arrive as a stream. The format allows it: there is no index (§1) |
| `extra["cpio.variant"]` names the variant as GNU cpio's `-H` option does (`"bin"`, `"odc"`, `"newc"`, `"crc"`), and `"bin-be"` for a big-endian binary archive. An archive with afio's large header is `"odc"` | A caller that writes the archive again, or hands it to a tool that wants one variant (the kernel reads only newc and crc), needs the name that tool uses |
| `format_version` is `None` | A header variant is not a version of the format. ar and TAR report `None` for their dialects too (§6) |
| Files that share a device and inode number and have a link count above 1 are hard links to one another: a name that is not a `FILE` is a `HARDLINK`, which always names a member listed before it. In newc and crc a name that carries data is a `FILE`, so the listing's order can differ from the archive's. [Hard-link rules](#hard-link-rules) has the exact conditions | A link that points back can be resolved, and extracted, in one forward pass, as in every format. newc stores the data with the last name, so keeping the archive's order would leave the earlier names pointing forward (§6) |
| Plain CPIO reports `REQUIRES_SCANNING` listing and `DIRECT` access; inside a compression stream, `REQUIRES_DECOMPRESSION` and `SOLID` | Callers choose between one pass and lookups by these values (DR-10). They are what TAR and ar report for the same shapes |

**Checksums**

| Guarantee | Why |
| --- | --- |
| In a crc archive, a `FILE` member's data is checked against the header's 32-bit sum on a full read. A mismatch raises `CorruptionError`; a match sets `verified` to `Verification.CHECKSUM`. A symlink's target is not checked | Bytes that differ from the archive's own record must not pass as the file (DR-1). GNU cpio stores no sum for a symlink, so checking one would refuse good archives |

**Ends and damage**

| Guarantee | Why |
| --- | --- |
| The archive ends at its first `TRAILER!!!` member. One that ends without it raises `TruncatedError`, after a pass has given the members listed before the cut; empty newc and crc links still waiting for their data then are not listed | The trailer is all that tells a cut archive from a whole one (§1), and what came before the cut is still good (DR-2) |
| A byte other than zero within the first 1 MiB after the trailer is reported once as `ARCHIVE_TRAILING_DATA`; zero padding is not | Bytes nobody listed must not go unnoticed (DR-3), and a second archive in an initramfs is such bytes (§6). GNU cpio pads every archive with zeros to its block size |
| A header of another variant than the ones before it raises `CorruptionError` naming both variants | The variant decides the size of a header and its padding, so a switch means the walk has lost its place, and what follows cannot be trusted to be members |
| A stored name whose declared size is 0 or over 64 KiB raises `CorruptionError` before any of the name is read, and so does a name that does not end with a NUL once it is read | A 32-bit size from the header must not decide the size of a buffer. The bound is structural: no file system takes a path that long (§6, DR-9) |

**Limits**

| Guarantee | Why |
| --- | --- |
| A newc or crc link held back for its data counts toward `ListingLimits.max_members` and `ListingLimits.max_metadata_bytes` from the moment it is held, together with the members already listed, and is counted once in all. Crossing a limit raises `ResourceLimitError` then, not when the data arrives | A small compressed archive can hold millions of such links, each with a long name, and never send their data. Counting them late would let them fill memory first (§4, DR-9) |

**Salvage mode**

| Guarantee | Why |
| --- | --- |
| In salvage mode, damage before the trailer in an odc, newc or crc archive does not end the listing: the reader searches on for the next header and lists each member after the damage, flagged with `MEMBER_FOUND_BY_SCAN`. The pass still ends in the error of the first damage. [Salvage rules](#salvage-rules) has the exact conditions | A damaged header hides only its own member. Each later header still names its file, so those files can be recovered, and the flag tells the caller which ones rest on a search |

## 1. Shape

- **Headers back to back, up to a trailer member.** Each member is a header, the
  NUL-terminated name, padding, the data, and padding; the archive ends with a member
  named `TRAILER!!!`. With no index, listing is a walk and works on a pipe; the trailer
  is how a cut archive is told from a whole one.
- **Four header variants, which differ only in the header and the padding:**
  - **Binary** (`cpio -H bin`, GNU cpio's default): 26 bytes of 16-bit words, in the
    writer's byte order, told apart by the magic `0o070707`. Name and data are padded to
    2 bytes. Its 2-byte magic is the format's weak point for detection (§2.1).
  - **odc** (`-H odc`, POSIX.1 "portable"): 76 bytes of octal ASCII fields after
    `070707`. No padding.
  - **afio's large header** (`070727`, 116 bytes of mostly hexadecimal fields, as
    libarchive reads it): afio writes it in an odc archive for a file over 2 GB, a uid or
    gid over 65535, or an archive of more than 64K hard-linked files. It has odc's rules
    otherwise, so the archive is still `odc`.
  - **newc** (`-H newc`, SVR4) and **crc** (`-H crc`): 110 bytes of hexadecimal ASCII
    fields after `070701` or `070702`. Name and data are padded to 4 bytes. crc adds a
    32-bit sum of the data bytes.
- **Hard links are members that share a device and inode number,** and where the data
  goes depends on the variant: binary and odc store it with every link, newc and crc with
  the **last** link only, the earlier ones empty. That one fact drives the hard-link
  handling in §2.2.
- **A symlink's target is its data,** so the walk reads it before it lists the member.
- **A name or a target can end in several NULs.** `c_namesize` counts the name's ending
  NUL and may count more of them, which `dracut-cpio` and the kernel's
  `gen_init_cpio -a` use to align the data. `gen_init_cpio` counts a symlink target's
  ending NUL too. The reader takes off every NUL at the end of either.

## 2. The pipeline here

### 2.1 Identify

The ASCII variants are found by their 6-byte magic at offset 0. The binary variant's
2-byte magic is too weak alone, so it has a content probe instead: the header must also
hold a name of the size it declares, ending in a NUL. archivey itself keeps this probe
(`internal/hint_checks.py`) and runs it with the package or without, so a file is the
same format on every install. Like every container's probe, it
runs only when the extension names CPIO (`.cpio`) or the config sets
`always_probe_content`.

Inside a compressor, the inner-container probe decodes the first 512 bytes, matches the
ASCII magics there, and runs the binary probe on those bytes under the same rule: where
the name is `.cpio.gz` (or another compressed spelling), or `always_probe_content` is
set. A binary archive whose first name ends past those 512 bytes is not found inside a
compressor; `format="cpio.gz"` opens it.

### 2.2 Open and list

`ArchiveInfo.extra["cpio.variant"]` (Guarantees, Reading an archive) is set by the first
header, which the open reads. In salvage mode it stays absent when no header the walk
can trust has been read.

A modification time past what `datetime` holds, which only afio's 16-digit field can
reach, lists as `modified=None`.

Device nodes, FIFOs and sockets are `OTHER` members, with `extra["special_file_type"]`,
as in every format; one that stores data reports `MEMBER_SPECIAL_FILE_HAS_DATA`.

#### Hard-link rules

These rules are part of the guarantee on hard links ([Guarantees](#guarantees), Reading
an archive): each numbered rule is a promise, and a change to one needs the decision a
Guarantees row needs. This is the one place that lists them. A *group* is the regular
files that share a device and inode number and have a link count above 1; in binary and
odc they also share mode, owner, group, link count and modification time.

1. **binary and odc** store the data with every name. The first name of each data size
   in the group is a `FILE`. A later name of the same size is a `HARDLINK` to it, and
   its own copy of the data is skipped. In odc, a later name with no data is a
   `HARDLINK` to the group's first name when that one had no data either, and otherwise
   to the group's latest `FILE`.
2. **newc and crc** store the data with one name, normally the last. The empty names
   before it are held back, the name with the data is listed as the `FILE`, and the held
   names follow it as `HARDLINK` members to it.
3. In newc and crc, a second name in the group that carries data too is a `FILE` of its
   own, with its own bytes. An empty name after it links to it.
4. A newc or crc group whose data never comes is an empty file: at the trailer, its
   first name is listed as an empty `FILE` and the others as `HARDLINK` members to it.

The variants of rule 1 keep only 16 or 18 bits of the inode number, so unrelated files
can carry one number. GNU cpio links them all to the first, which loses the others'
data. Two names of one file have one inode, so a name whose size (maintainer,
2026-12-23) or other inode field differs is another file. Two unrelated files alike in
all of them still look like links (§5). afio, which writes only odc, leaves the data out
of later links, hence the last sentence of rule 1. GNU cpio and 7-Zip both extract the
second data name of rule 3 with its own bytes. The reader holds a name with
`ReaderContext.hold()`, which counts it as the Limits row says.

#### Salvage rules

These rules are part of the guarantee on salvage mode ([Guarantees](#guarantees)), with
the same standing as the rules above. They hold with
`ArchiveyConfig(salvage=SalvageLimits())`, where a header fails before the trailer.

1. The search looks for headers of the variant the archive showed, or, when the start of
   the archive is lost, of any of odc, newc and crc. It looks at every 4 bytes for newc
   and crc, whose headers are aligned, and at every byte for odc. For any variant it
   looks at every byte in two more cases: after a lost start, until a confirmed header
   shows the variant, and where bytes lost from a compressed stream leave the alignment
   unknown.
2. A header is accepted when its magic matches, every numeric field parses, its name
   size is from 1 byte to 64 KiB, its name ends with a NUL there, and the archive holds
   all the data it declares.
3. A found member is *confirmed* when the header after its data passes the same check or
   is the trailer. An unconfirmed member is listed with `confirmed=False` in its record,
   does not claim its data (the search goes on inside it), and changes nothing for the
   members after it: not the variant, not the alignment, and it does not become the
   `FILE` of a hard-link group.
4. A found `TRAILER!!!` ends the walk, as an intact one does.
5. Each range of bytes passed over is reported as `ARCHIVE_REGION_SKIPPED`, as for TAR.
6. A newc or crc name held before the damage, whose data no name before the damage
   carried, is listed too, flagged with `method="held_link"`: as a `HARDLINK` to a data
   name found past the damage, or by hard-link rule 4 where the pass ends.

A binary archive has no search, since its 2-byte magic would match ordinary data: it
reads as it does without salvage. A CPIO read inside another archive (a `.pkg` payload)
reads forward only and records `SALVAGE_UNAVAILABLE`. The design is in
`openspec/changes/archive/2026-12-06-salvage-mode`, decision 7.

### 2.3 Member data

Nothing here is format-specific apart from the crc sum (Guarantees, Checksums). archivey
reads and skips member data itself, checking each member's length, as for every format
read through `archivey.formats`.

### 2.4 Extract

Nothing here is format-specific. Members go through the same extraction rules as every
format's; `OTHER` members are not created.

### 2.5 Write

Not shipped.

## 3. In the wild

- **GNU cpio** writes binary by default, and pads the archive to a 512-byte block after
  the trailer, which is not reported.
- **bsdcpio** (libarchive) writes odc by default, and newc with `--format newc`.
- **The Linux kernel's initramfs** is newc, often several archives concatenated (an
  early microcode archive, then the main one), each compressed or not.
- **RPM payloads** are newc, or rpm's stripped form of it, inside a compressor. The RPM
  reader parses them itself ([`rpm.md`](rpm.md) §1).
- **afio** writes odc, and switches a member to its large header when the fields do not
  fit (§1).
- **Corpus evidence.** On 2026-10-30, against libarchive 3.7.2, every CPIO fixture of
  libarchive's test suite that both read matched, the compressed ones included; the one
  difference is the newc and crc link order, recorded as POLICY (§5).

## 4. Threat surface

Names are archive-controlled bytes like any format's and go through the same extraction
rules ([`threat-model.md`](../threat-model.md)). The format-specific surface is memory a
header can ask for:

- A stored name is read into memory before the member, so its size is bounded first
  (Guarantees, Ends and damage). newc's 32-bit name size would otherwise let one header
  ask for 4 GiB.
- Held newc and crc links are charged to the listing's limits as they are held
  (Guarantees, Limits). Each name can be 64 KiB, so a count alone would let a small
  compressed archive hold gigabytes.
- The check for bytes after the trailer reads at most 1 MiB.

## 5. Sharp edges

| What you see | Where | More |
| --- | --- | --- |
| In a newc or crc archive, a hard-linked file lists under its last name, where libarchive lists the first | **archivey** | Hard-link rule 2 (§2.2, §6) |
| In a binary or odc archive, a later file with the same device, inode, size, mode, owner, group, link count and modification time, the link count above 1, lists as a hard link to the first, its own data unread | **format** | Those variants keep 16 or 18 bits of the inode, so unrelated files can collide; any of the other fields tells them apart, and nothing else in the archive does ([Hard-link rules](#hard-link-rules) 1) |
| A gzipped binary archive opens as a one-member `.gz` | **format** | Its magic is too weak to trust alone: name it `.cpio.gz`, or pass `format="cpio.gz"` (§2.1) |
| An initramfs lists only its first archive and reports `ARCHIVE_TRAILING_DATA` | **archivey** | The walk stops at the first trailer (§6) |
| An afio archive with extra header bytes raises `UnsupportedFeatureError` | **format** | Nothing says where the extra bytes go (§6) |
| `format_version` is `None` | **archivey** | The variant is in `extra["cpio.variant"]` (§6) |

## 6. Decisions

- **In a package of archivey's own, not in core,** as ar is, and with the same use of
  the private salvage search for 0.7 ([ar's decision](ar.md#6-decisions)).
- **The variant goes in `extra["cpio.variant"]`, not `format_version`.** A header
  variant is not a version; TAR and ar report `format_version=None` for the same reason.
- **In newc and crc, the link with the data is listed first, as the `FILE`**
  ([Hard-link rules](#hard-link-rules) 2). Rejected: keeping the archive's order with
  the first name as the file, which would mean holding that member back until its data,
  the last link, arrives.
- **Stop at the first trailer.** A second concatenated archive is reported as trailing
  data, as archivey's TAR reader stops at its first end marker. Reading on would mean
  guessing whether bytes after a trailer are an archive or padding.
- **A 64 KiB cap on a stored name, as a module constant.** Structural, not policy (§4),
  so it has a Guarantees row and no setting (DR-9).
- **Refuse an afio large header that declares extra bytes.** Nothing says where those
  bytes go, so the next header could not be found.
- **The binary probe runs where the name allows, inside a compressor too.** The same
  rule as uncompressed, so a binary `.cpio.gz` opens and an unrelated `.gz` is not probed.

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh \
  packages/archivey-package-formats/tests/test_{cpio,salvage_cpio_ar,salvage_cpio_ar_segments}.py
```

The fixtures in `tests/fixtures/cpio/` were written by GNU cpio 2.15 and bsdcpio 3.7.2;
`tests/fixtures/cpio/make-archives.sh` writes them again (as root: the tree has device
nodes). afio headers, damaged headers and link groups are built in the tests. The Atheris
target `cpio` fuzzes the walk, plain and inside gzip, with every probe on so the binary
variant is reached. The libarchive corpus harness (`ARCHIVEY_LIBARCHIVE_TEST_FILES`) and
the Commons Compress harness compare the reader with those libraries.

## 9. References

- POSIX.1-1988 `cpio` (odc); the binary, odc, newc and crc layouts in FreeBSD
  [`cpio(5)`](https://man.freebsd.org/cgi/man.cgi?query=cpio&sektion=5).
- The Linux kernel's
  [initramfs buffer format](https://docs.kernel.org/driver-api/early-userspace/buffer-format.html).
- libarchive `archive_read_support_format_cpio.c` for afio's large header.
- `openspec/changes/archive/2026-11-27-plugin-api/tasks.md` §3, the reader's history as
  a plugin.
