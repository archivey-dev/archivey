# External fixtures

Archives and streams produced by **other** tools, committed because we cannot generate
them here. Everything else in `tests/fixtures/` is built at test time; these exist
because the producer is the point.

## `encoding_infozip_jules.zip`

Info-ZIP output whose member names are valid UTF-8 with general-purpose bit 11 *not* set —
the case `tests/test_zip.py::test_unflagged_utf8_name_is_sniffed` exists for. Neither
stdlib `zipfile` nor `7z` writes this combination.

## `zip_spanned_infozip/`

A spanned set from Info-ZIP `zip` 3.0,
`zip -X -s 64k set.zip first.txt big.bin last.txt`: `set.z01` and `set.z02` of 64 KiB
each, then `set.zip`, which holds the central directory and whose end record names
disk 3. `first.txt` sits on the first part, `big.bin` (140 000 bytes from
`random.Random(20261118).randbytes`, SHA-256 `87dd44c4…f6dd5360`) runs across all three,
and `last.txt` sits on the `.zip`. Written on 2026-11-18.

`tests/test_zip_spanned.py` reads it from every part and checks it against 7-Zip, which
reads these sets too (Info-ZIP `unzip` 6.0 refuses them). Info-ZIP is not on the macOS
or Windows CI images, so this set is the one real `zip -s` output every platform reads;
the other spanned sets in that file are built from stdlib ZIPs. The two `.zNN` files
have no `.zip` name, so only the `.zip` is in the `rglob("*.zip")` fixture sweeps, and
those skip this directory: read alone, it is the last part of a set.

## `tar_multivolume_gnu/`

Multi-volume sets from GNU tar 1.35, `tar -c -M -L 10 --format=gnu
--mtime=@1766016000 --owner=0 --group=0 --numeric-owner --mode=u=rw,go=r --sort=name
-f NAME-1.tar -f NAME-2.tar …`, so every volume but the last is 10 KiB. Each later
volume opens with an `M` continuation header (after a `V` label in `label`), except
where `links` says. `sparse` adds `-S`. The member contents come from
`random.Random(20261218)` and fixed text; `tests/test_tar_multivolume.py` rebuilds them
and compares every byte. A `V` header's mtime is the time of writing, so `label` is not
rebuilt byte for byte. Written on 2026-12-18.

| Set | What it pins |
| --- | --- |
| `basic-1..4` | `big.bin` (25 000 bytes) runs across three volumes; a 129-character name continues on the last one, whose `M` header GNU truncates to 100 characters |
| `label-1..2` | `-V fixture`: a `V` header before the `M` header |
| `boundary-1..2` | a member starts exactly on the volume boundary: an `M` header with offset 0, then the member's own header |
| `header-last-1..2` | a member's header is the last block of the first volume: an `M` header with offset 0, then its data |
| `end-split-1..2` | the end-of-archive marker is cut across the volumes: the second holds only zero blocks, with no `M` header |
| `end-next-1..2` | the only member's data ends exactly at the end of the first volume, so the whole end-of-archive marker is on the second |
| `zero-end-1..3` | the second and third volumes each start on a member boundary, and the second ends with `f2.bin`, whose last 2 048 bytes are zero: dropping a volume shows in no byte nearby |
| `mid-gap-1..3` | `f1.bin` fills the first two volumes and the third starts on a member boundary (an `M` header with offset 0, then `f2.txt`): without the second, the first ends inside `f1.bin` |
| `long-name-1..2` | a 120-character name starts the second volume: an `M` header with the name cut to 100 characters and offset 0, then the `L` record |
| `long-name-cut-1..2` | the same name's `L` header is the last block of the first volume: the `M` header (offset 0) comes between it and the name it carries |
| `dataless-1..2` | a directory and a symbolic link start the second volume: its `M` header names `z.txt`, the next member with data, with offset 0 |
| `links-1..2` | two symbolic links start the second volume and no member with data follows: GNU writes no `M` header, the volume starts with the link's own header |
| `cut-chain-1..3` | a 120-character name's `L` record ends the first volume; the third starts on a boundary (`M` for `z.bin`, offset 0, then its header): without the second, that join falls inside the long name |
| `same-size-1..3` | `x.bin`'s header is the last block of the first volume, and `z.bin`, which starts the third on a boundary, is as long as `x.bin`: without the second, offset and size match and only the `M` name differs |
| `link-chain-1..2` | a symbolic link with a 120-character name ends the archive and its `L` header ends the first volume: the second starts with the name block, with no `M` header |
| `zero-data-1..2` | `z.bin`, 9 728 zero bytes, ends exactly at the end of the first volume, so that volume ends in zero blocks that are its data; the second holds the end-of-archive marker, with no `M` header. Written on 2026-12-20 |
| `link-chain-data-1..2` | `-b 1`: a symbolic link with a 120-character name follows `a.bin`, and its `L` header ends the first volume; the second starts with the name block, with no `M` header, though `m…` (120 characters, with data) follows. Written on 2026-12-22 |
| `dir-long-1..2` | `-b 1`: a directory's header ends the first volume; the second starts with the `L` record of `e…` (120 characters, with data), with no `M` header. Written on 2026-12-22 |
| `sparse-boundary-1..3` | `-S -b 1`: a sparse member whose map fits in its header starts the second volume; GNU writes its `M` header with offset = logical size less stored size (184 320), not 0. Written on 2026-12-22 |
| `sparse-after-dir-1..3` | `-S`, default blocking: a directory starts the second volume and a sparse member follows; the `M` header names that member, with offset = logical size less stored size. Written on 2026-12-22 |
| `sparse-after-link-1..3` | the same with a symbolic link of a 120-character name, whose `L` header ends the first volume. Written on 2026-12-22 |
| `hole-after-dir-1..3` | the same with a sparse member that is all hole first: the `M` header names it, with offset 200 000 (its logical size) and size 0. Written on 2026-12-22 |
| `sparse-named-1..3` | `-S`: 19 directories fill the second volume, whose `M` header names `s.bin`; the third starts with that member's own header and has no `M` header, as GNU names a member once. `--mode=u=rwX,go=rX`; random bytes from `random.Random(20261222)`, as the next set. Written on 2026-12-22 |
| `sparse-named-next-1..4` | the same with a 120-character sparse name whose `L` record ends the second volume: the third starts between that record and the member's header, with an `M` header that names `z.txt`, the member after it; the fourth starts with the header of `z.txt` and no `M` header. Written on 2026-12-22 |
| `named-in-long-name-1..5` | `-L 1 -b 2`, two blocks a volume, after a directory: the third volume opens inside the `L` record of `n…/end.bin` (208 characters, with data), with an `M` header that names it; the fourth starts with that member's own header and has no `M` header; the fifth holds only zero blocks. `--no-recursion --format=gnu`; random bytes from `random.Random(20261223)`. Written on 2026-12-22 |
| `nested-1..3` | `t.tar`, itself a TAR of 16 files of 512 bytes (`-b 2`), follows `a.bin`, which ends the first volume; the third continues `t.tar` at byte 9 216, where an inner header sits |
| `sparse-1..5` | a sparse member (`-S`: 5 000 bytes, a hole, 30 000 bytes, 230 000 in all) across five volumes: each `M` offset counts logical bytes, its size stored bytes |

GNU tar is not on the macOS or Windows CI images (bsdtar has no `-M`), so these are
committed rather than built at test time.

## `aes_ae1_pyzipper036.zip`

A WinZip **AE-1** member (method 99, extra `0x9901` vendor version 1, AES-256, DEFLATE),
password `secret`, one entry `secret.txt`.

Written with `pyzipper` 0.3.6 on 2026-09-03. AE-1 keeps the plaintext CRC in the headers;
AE-2 zeroes it. No tool on the test image writes AE-1 — `7z -mem=AES256` emits AE-2 — so
without this fixture every AE-1 case in `tests/test_zip_aes.py` would be bytes we
assembled and then read back ourselves.

`pyzipper` is not a dependency, and this is not a hostage to its behaviour: it is a
snapshot of what versions 0.3.0 (2019-02) through 0.3.6 (2022-07) emitted for *every* AES
member regardless of size. 0.3.6 was the only release available until 0.4.0 switched the
default to AE-2 on 2026-05-14, and stdlib `zipfile` writes no encryption at all, so a
Python program emitting an AES ZIP in those four years was almost certainly emitting AE-1.
0.4.0 still emits AE-1 under its opt-in `conditionally_include_crc` for members of at
least 20 bytes.

See [`dev-docs/formats/zip.md`](../../../dev-docs/formats/zip.md) §3.

## `lzma_bpo21872/`

Three real LZMA Alone (`.lzma`) streams from the attachments on CPython's BPO-21872,
"LZMA library sometimes fails to decompress a file" — files that stdlib `lzma` used to
decompress *short* while the `xz` utility read them whole. Committed 2026-09-19.

They are a shape nothing on the test image writes: **the declared uncompressed size is
known and there is no end-of-payload marker**, so a decoder has to stop at the size rather
than at a marker. stdlib `FORMAT_ALONE` always writes the unknown-size marker instead, and
`tests/test_single_file.py::test_lzma_alone_size_from_header_when_known` cannot fill the
gap: it patches the size field into stdlib output, and that contradictory header (size
*and* end marker) is rejected as corrupt by some liblzma builds, so it must not be read
back.

| File | Source attachment | Notes |
| --- | --- | --- |
| `22h_ticks_bad.bi5` | `Archive.zip` (2014-06-25) | The original report's failing file. Dukascopy tick data. Also shipped as `14_22h_ticks.bi5` in `more_bad_lzma_files.zip` — byte-identical. |
| `23h_ticks_good.bi5` | `Archive.zip` (2014-06-25) | The control uploaded beside it: same producer, never failed. |
| `failed_file_01.lzma` | `failed_files_more.zip` (2017-12-24) | A later report, different submitter and three years apart. |

CPython fixed this in 3.7 (PR 14048, the `needs_input` handling in the decompress reader),
so all three decode correctly today — `tests/test_single_file.py::test_bpo21872_lzma_alone_samples_decode_whole`
is a regression pin on our own stream layer, which chunks reads differently from
`lzma.open`, not a live bug hunt. The bug was sensitive to where reads landed relative to
internal buffer boundaries, so the test reads each file at several chunk sizes, 8192
among them.

Only three of the nineteen attached files are committed; the rest are the same shape from
the same two sources.

## `junction/`

Two archives of the same Windows tree, one ZIP and one 7z, both written by **7-Zip
26.03 with `-snl`** (store symbolic links as links) on a `windows-latest` GitHub runner
on 2026-09-21. They exist because an NTFS junction cannot be created on Linux or macOS
at all, so nothing here can produce the shape under test.

The tree is a junction and two symlinks beside the directory they point at:

```cmd
mkdir tree\target
echo hello> tree\target\payload.txt
echo plain> tree\regular.txt
cd tree
mklink /J junction_dir target
mklink /D symlink_dir target
mklink symlink_file target\payload.txt
cd ..
7z a -t7z  junction_7zip_snl.7z  tree\* -snl
7z a -tzip junction_7zip_snl.zip tree\* -snl
```

The symlinks are the control: telling a junction from a directory symlink is the whole
job of `extra["is_junction"]`, so a fixture with only a junction in it could not show
whether detection works or merely guesses.

### What they turned out to contain

**7-Zip stores the reparse data buffer for a *file* reparse point and nothing at all for
a *directory* one.** `symlink_file` carries its full 92-byte buffer, tag
`IO_REPARSE_TAG_SYMLINK`, from which the real target decodes. `junction_dir` and
`symlink_dir` carry the `FILE_ATTRIBUTE_REPARSE_POINT` bit (`0x410` with the directory
bit) and zero bytes of content — no reparse data, and no extra field carrying it
either. The 7z and the ZIP agree entry for entry.

**Without `-snl`, 7-Zip follows every link and records no reparse bit at all.** Measured
on the probe's own `zip_default.zip` and `7z_default.7z` (built by the same job, not
committed): `symlink_file` comes back as an ordinary file, `external_attr` `0x20`, holding
the target's 7 bytes; `junction_dir/` and `symlink_dir/` come back as ordinary directories,
`0x10`, with the target's contents copied in under each. So the reparse bit never appears
on a member whose data is something other than a reparse buffer — the flag and the buffer
arrive together or not at all. That is the fact that bounds how far a reader can trust the
bit: archivey still treats it as a candidate and lets the data decide (see
`dev-docs/formats/zip.md` §2.2.1), because nothing in the format obliges another writer to
be as consistent.

A junction is always a directory reparse point. The reparse tag is the only thing that
separates one from a directory symlink, and it lives in the data that was never
written, so **a junction written by 7-Zip cannot be recognised as one** — by archivey,
or by 7-Zip itself on the way back out. `tests/test_windows_reparse.py` pins that as a
measured fact, so a future 7-Zip that starts storing it will fail the test rather than
pass unnoticed.

The other two tools on a stock Windows box do not get that far, which is why neither is
committed here:

- **bsdtar** (`tar.exe`) follows a junction and archives the target's contents through
  it, while converting Windows symlinks into ordinary Unix symlinks (`create_system` 3,
  mode `0o120666`) that archivey already reads.
- **`Compress-Archive`** follows everything, storing even a file symlink as a regular
  file holding the target's bytes.

See [`dev-docs/formats/zip.md`](../../../dev-docs/formats/zip.md) for how the reader
uses this.

## `rar4_solid_encrypted_libarchive.rar`

libarchive's `test_read_format_rar4_solid_encrypted.rar` (from the `.uu` in
`libarchive/test/`, commit `9dc6678c`, BSD-2-Clause), decoded and committed 2026-09-27.
A solid RAR 2.9 (`-ma4`) archive, `-m3`, of four 18-byte members `a.txt`..`d.txt`
("This is from a.txt" and so on), every one encrypted with the password `password`.
`rar` 7 cannot write RAR4, and it is the only solid RAR3/4 encrypted archive in the
tree.

Under the wrong password `wrong0`, `unrar` 7.00 decodes `a.txt` into 18 garbage bytes
and streams them before its CRC fails (exit 3): the shape
`tests/test_encrypted_member_unverified.py` needs for the solid pass. About one wrong
password in four does that on this member; the rest emit nothing. See
[`dev-docs/formats/rar.md`](../../../dev-docs/formats/rar.md) §2.2.

## `lzop/`

`.lzo` files written by `lzop` 1.04 with LZO library 2.10 (Ubuntu 24.04 package),
committed 2026-10-30, since no tool on the test image writes the format. The inputs are
rebuilt in `packages/archivey-compressors/tests/test_lzop.py`, each with mtime
2024-03-01 12:00 UTC and mode 0644:

- `text.txt.lzo`: `lzop` (LZO1X-1, Adler-32), 12 000 numbered lines in two blocks.
- `text-9-crc32.txt.lzo`: the same input with `lzop -9 --crc32` (LZO1X-999, CRC-32).
- `random.bin.lzo`: 20 000 random bytes, which lzop stores uncompressed.
- `empty.lzo`: an empty file: a header and the end block.
- `two-files.lzo`: `lzop -c a.txt b.txt`, two lzop files back to back.
- `files.tar.lzo`: a USTAR archive of `dir/one.txt` and `dir/two.txt`.

## `bzip3/`

Four `.bz3` files written by the **`bzip3` 1.4.0** tool (Ubuntu 24.04's `bzip3`
package) on 2026-11-07, with `bzip3 -e -k -c`. No other common tool writes the format.
`packages/archivey-compressors/tests/test_bzip3.py` reads them beside files the `bzip3`
package's `BZ3Compressor` writes.

| File | Made from | Notes |
| --- | --- | --- |
| `tiny.txt.bz3` | `hi\n` | one literal block (BWT index -1) |
| `empty.txt.bz3` | an empty file | the 9-byte header and no block |
| `lines.txt.bz3` | 30 000 lines `%07d the quick brown fox jumps over the lazy dog\n` | `-b 1`: two blocks, 1 MiB and 511 424 bytes |
| `files.tar.bz3` | a GNU tar of `tiny.txt` and an empty `empty.txt` | 16 MiB block size (the default) |

## `xar_bsdtar/`

Five XAR archives written by **bsdtar 3.7.2** (libarchive) on 2026-11-07, one per
`--options xar:compression=` value: `none.xar`, `gzip.xar`, `bzip2.xar`, `lzma.xar`
and `xz.xar`. Each holds the same tree, every time stamp 2024-03-01 12:00 UTC:

- `b.txt` (mode 0640): 1 500 words drawn from eight, a line of about 8 KB.
- `dir/` and `dir/a.txt` (`hello\n`).
- `link`, a symlink to `dir/a.txt`.
- `hard.txt`, a hard link to `dir/a.txt`. bsdtar keeps the data on `dir/a.txt`
  (`<type link="original">`) and writes `hard.txt` after it.
- a file whose name on disk was `caf\xe9.txt`. bsdtar could not convert the byte to
  UTF-8, wrote U+FFFD in its place and stored the name base64-encoded
  (`<name enctype="base64">`), so it reads back as `caf�.txt`.

Made with
`bsdtar --format xar --options xar:compression=<c> -cf <c>.xar b.txt dir link hard.txt 'caf'$'\xe9''.txt'`.
7-Zip cannot list them. The package's `tests/test_xar.py`
(`packages/archivey-package-formats/`) reads them beside the archives
`tests/xar_util.py` writes.

## `cab_libarchive/`

Four cabinets written by Microsoft's **`makecab.exe`**, copied from libarchive's test
suite (`libarchive/test/test_read_format_cab_*.cab.uu`, decoded; libarchive is
BSD-2-Clause) on 2026-11-07. No tool on the test image writes LZX, and the other two
show what Microsoft's own writer does with stored and MSZIP folders, so
`packages/archivey-package-formats/tests/test_cab.py` reads them beside the cabinets
`tests/cab_util.py` writes.

| File | Folder | Notes |
| --- | --- | --- |
| `test_read_format_cab_1.cab` | stored | `empty`, `dir1/file1`, `dir2/file2` |
| `test_read_format_cab_2.cab` | MSZIP | the same, and `zero` (33 000 zero bytes, two blocks) |
| `test_read_format_cab_3.cab` | LZX | as `_2` |
| `test_read_format_cab_filename_cp932.cab` | MSZIP | two names in cp932 (`表だよ/漢字.txt`, `表だよ/一覧表.txt`) |

How they were made is in libarchive's `test_read_format_cab.c` (`mkcab1` to `mkcab3`).

## `lha_lhasa/`

Twenty-nine LHA archives from lhasa's test suite (`test/archives/<tool>/<file>`, renamed
`<tool>_<file>`; lhasa commit `75ed835`, v0.6.0), copied on 2026-11-09 (the MacLHA ones
on 2026-11-10). Each was written by the tool its directory names, most on the system it ran on; no tool on the test image
writes LHA, so `tests/test_lha.py` reads them beside the archives `tests/lha_util.py`
writes. Their expected bytes are what lhasa 0.4.0 extracts.

| Tool | Files | What they hold |
| --- | --- | --- |
| LHa for UNIX 1.14i | `lha_unix114i_*` | `-lh5-` level 0, `-lh6-` level 1, `-lh7-` level 2; symlinks; directories with Unix modes |
| LHA for OS/2 2.08 | `lha_os2_208_*` | level 3, `-lh5-` and directories |
| UNLHA32.DLL 2.67a | `unlha32_h2_lhx.lzh` | `-lhx-` |
| LHARK-A 0.4d | `lhark04d_lh7.lzh` | LHARK's `-lh7-`, read as `-lk7-` |
| LArc 3.33 | `larc333_lz4.lzs` | `-lz4-` (stored) |
| PMARC2 (MSX-DOS) | `pmarc2_pm0.pma` | `-pm0-` (stored), no time |
| LhA 1.22 (Amiga) | `lha_amiga_122_*` | `-lh4-`, `-lh1-`, a file in subdirectories |
| LHarc 1.13 | `lharc113_lh1.lzh` | `-lh1-` |
| LArc 3.33 | `larc333_lz5.lzs`, `larc333_initial.lzs` | `-lz5-`; one crafted to copy the whole starting ring (`initial.bin`), with no end byte |
| By hand (lhasa's `lz5-to-lzs` script) | `generated_lzs.lzs` | `-lzs-`, with no end byte |
| OS-9/68k LHA 2.01 | `lha_osk_201_h2_lh0.lzh` | the level-2 header two bytes longer than its size; OS-9 permissions |
| MorphOS LhA 2.7.17 | `morphos_lha_2717_h2_metadata.lzh` | a `0x71` comment record, skipped |
| LH/2 2.22 (OS/2) | `lh2_222_eas.lzh` | mixed levels 0 and 1, OS/2 extended attributes as a file |
| MacLHA 2.24 | `maclha_224_*` | MacBinary-wrapped members at levels 0 to 2 (`-lh0-`, `-lh1-`, `-lh5-`), one made with "non-Mac" (no wrapper), TeachText files in subdirectories; lhasa's `test-decompress` gives their CRC-32s |

lhasa is under the ISC license:

> Copyright (c) 2011-2025, Simon Howard
>
> Permission to use, copy, modify, and/or distribute this software for any purpose with
> or without fee is hereby granted, provided that the above copyright notice and this
> permission notice appear in all copies.
>
> THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD
> TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO
> EVENT SHALL THE AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL
> DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER
> IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN
> CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

## `arj_310/`

ARJ archives written 2026-11-09 by ARJ 3.10 for Linux (`arj` 3.10.22 in Ubuntu), the
open-source continuation of Robert Jung's ARJ. Nothing on the CI image writes ARJ.

- `method1.arj` to `method4.arj`: the same four files (`words.txt`, 15 995 bytes of
  random words; `runs.bin`, 37 353 bytes of repeated random runs and zeros; `small.txt`;
  `empty`) with `arj a -m1` to `-m4`. ARJ stores `small.txt` and `empty` with method 0.
  `tests/test_arj.py` pins their sizes and SHA-256.
- `stored.arj`: `small.txt` with `-m0`.
- `links.arj`: `arj a -a1 -r` of a file, a symlink to it, a hard link to it, a FIFO and a
  directory, which ARJ for Unix stores as type-6 members with `U` extended headers.
- `garbled.arj`: `small.txt` garbled with `-gsecret`.
- `garbled_m1.arj` and `garbled_m4.arj`: `words.txt` and `small.txt` with
  `arj a -m1 -gsecret` and `-m4 -gsecret`, written 2026-11-21. ARJ stores `small.txt`
  with method 0, so each holds a compressed and a stored garbled member.
- `volumes.arj` and `volumes.a01`: `noise.bin` (12 000 random bytes), `words.txt` and
  `small.txt` with `arj a -m1 -v10240b`, written 2026-12-22. `noise.bin` is split across
  the two. `volumes_garbled.arj` and `volumes_garbled.a01`: the same with `-gsecret`.
- `sfx_junior`: `small.txt` with `arj a -je1 -m1`, a self-extractor whose stub is ARJ for
  Unix's small ARJSFXJR module, an x86-64 ELF program (GPL-2, built from the `arj`
  source package), written 2026-11-11. The archive starts at byte 23 104.
- `cc_bla_dos.arj` and `cc_bla_unix.arj`: Commons Compress's `bla.arj` (ARJ for Windows,
  host 11) and `bla.unix.arj` (Apache-2.0, github.com/apache/commons-compress
  `src/test/resources`), fetched 2026-11-09.

See [`dev-docs/formats/arj.md`](../../../dev-docs/formats/arj.md).

## `zoo_210/`

Zoo archives written 2026-12-24 by `zoo` 2.10, built from Debian's source package `zoo`
2.10-28 (`make linux64`), with `TZ=UTC`. Nothing on the CI image writes Zoo.

- `methods.zoo`: `stored.txt` (`zoo af`, with a member comment), `lzw.txt` (`zoo a`),
  `lzh.txt` (`zoo ah`), `empty.txt` and a long name in a folder, with an archive
  comment.
- `multiblock.zoo`: `lzw_13bit.dat`, 56 000 bytes, whose LZW codes reach 13 bits and
  clear the table, and `lzh_multi.dat`, 26 615 bytes in several LZH blocks.
- `generations_deleted.zoo`: `notes.txt` added once, then three times more with
  generations on (`zoo gA+`), `removed.txt`, deleted with `zoo D`, and `kept.txt`.
- `empty.zoo`: one member, deleted with `zoo D`. It was meant to be packed with `zoo P`
  too, but the deleted entry is still there.

`packages/archivey-legacy-formats/tests/test_zoo.py` holds what each member reads as.
See [`dev-docs/formats/zoo.md`](../../../dev-docs/formats/zoo.md).

## `reduce_pkzip092/`

Two raw ZIP Reduce streams (method 5, compression factor 4) that PKZIP 0.92 wrote under
DOSBox, from the Rust `zip` crate's test data (`tests/data/legacy/`, MIT licence,
github.com/zip-rs/zip2), fetched 2026-11-09. No tool on the test image writes Reduce, and
Info-ZIP `unzip` is built without it, so these are the only bytes from a real writer.

- `reduce_hamlet_2048.bin`: the first 2048 bytes of Project Gutenberg's *Hamlet*, which
  are `hamlet_2048.txt` (CRLF line ends, as PKZIP read them; the crate's copy lost them
  to a git text conversion).
- `reduce_zero_reduced.bin`: the same 2048 bytes then 1024 zero bytes, which reach a copy
  from before the start of the output.

The crate's comment on `reduce_zero_reduced.bin` gives the commands that made them.

## `dmg_hdiutil/`

Disk images that `hdiutil` on macOS 26.7.1 wrote (`macos-version.txt`). The content is
our own test files, so there is no licence question. Most were made with
`openspec/changes/archive/2026-11-27-dmg-reader/resources/make-dmg-fixtures.sh` from one
tree (design §9.1 of `openspec/changes/archive/2026-11-27-dmg-reader/`): an absolute and
a relative symlink, a hard link, a decmpfs-compressed file (type 8, LZVN in the resource
fork), a non-ASCII name and an extended attribute.

- `hfs-UDZO.dmg` (zlib), `hfs-UDBZ.dmg` (bzip2), `hfs-ULFO.dmg` (LZFSE),
  `hfs-ULMO.dmg` (xz), `hfs-UDRO.dmg` (raw): that tree on an HFS+ volume named
  `Fixture`, in a GPT.
- `apfs-UDZO.dmg`, `apfs-UDBZ.dmg`, `apfs-ULFO.dmg`, `apfs-ULMO.dmg`, `apfs-UDRO.dmg`:
  the same files on an APFS volume (refused until APFS is read).
- `hfs-UDZO-AES-128.dmg`, `hfs-UDZO-AES-256.dmg`, `apfs-UDZO-AES-128.dmg`,
  `apfs-UDZO-AES-256.dmg`: encrypted (`encrcdsa`), password `archivey` (refused until
  encryption is read).
- `hfs-sha256.txt`, `hfs-listing.txt`, `hfs-xattrs.txt` and the `apfs-*.txt` set:
  macOS's own hashes, listing and extended attributes of each mounted volume, the
  expected values. `heads.txt` is the first bytes of each image.
- `hfs-UDCO.dmg`: ADC (UDIF format `UDCO`, Disk Copy's compression from about 1999 to
  2002), an HFS+ volume holding `repeat.txt` (300,000 bytes of the line
  `hello adc fixture`; SHA-256 `f49602b2…01a02`) and `hello.txt` (`hello dmg`;
  SHA-256 `c6ced9f7…677de`). The maintainer made it with
  `hdiutil create -srcfolder <dir> -fs HFS+ -volname ADC -format UDCO`.

`packages/archivey-dmg/tests/test_dmg.py` reads them against the macOS listings and
7-Zip, and `packages/archivey-dmg/tests/test_lzfse_decoder.py` decodes their runs: each
partition's runs must decode to the CRC-32 the image stores, and the LZFSE images hold
both `bvx2` and `bvxn` blocks.
