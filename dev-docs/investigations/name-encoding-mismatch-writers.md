# Which writers store names that break their declared encoding

`MEMBER_NAME_ENCODING_MISMATCH` says a member name's bytes are not valid in the encoding
the archive declares for them, and `DiagnosticPolicy.STRICT` refuses it. When this
check began, only ZIP emitted it (UTF-8 flag over bytes that are not UTF-8). The
maintainer ruled on 2026-11-27 that other formats follow only after a check of real
writers, and only where no well-intentioned writer makes the shape. This page is that
check (2026-12-14).

## Results

| Format | Shape | Well-intentioned writer that makes it | Emit? |
| --- | --- | --- | --- |
| TAR | PAX `path`/`linkpath` not UTF-8, no `hdrcharset=BINARY` | GNU tar 1.35 (`--format=posix`), in every locale | No |
| CAB | `_A_NAME_IS_UTF` (0x80) over bytes that are not UTF-8 | gcab 1.6 (msitools, fwupd) | No |
| 7z | lone UTF-16 surrogate | 7-Zip on Windows, for an NTFS name that holds one | No |
| 7z | odd byte count | none: already `CorruptionError` | n/a |
| ISO Joliet | lone UTF-16 surrogate | Windows-side mastering of an NTFS name (same as 7z) | No |
| ISO Joliet | odd trailing byte | none found | No (decided; open to revisit) |
| RAR5 | an encoded lone surrogate (`ED A0..BF xx`) | WinRAR, for an NTFS name that holds one | No |
| RAR5 | a value U+110000..0x1FFFFF in four bytes (`F4 90 80 80`..`F7 BF BF BF`) | RAR 7.30 for Linux in a glibc UTF-8 locale keeps such name bytes (found in cold review) | No |
| RAR5 | any other byte sequence that is not UTF-8 | none found: RAR for Unix maps bytes its locale refuses to U+E080..U+E0FF | Yes |

The two rows with no writer found were a maintainer decision (2026-12), because each
changes what `STRICT` refuses. RAR5 emits: the format declares UTF-8 and both RARLAB
writers keep to it, apart from the two `WideToUtf` forms above. Joliet stays silent for now: no
evidence either way, and Linux isofs drops the odd byte quietly. `formats/iso.md` records
the Joliet choice as open to revisit.

## How each was checked

- **TAR.** A file named `b"\xffbad\xe9.txt"` on Linux, archived three ways. GNU tar 1.35
  writes `path=./\xffbad\xe9.txt` with no `hdrcharset`, under `LC_ALL` unset, `C.UTF-8`
  and `en_US.UTF-8`. bsdtar 3.7.2 and Python's `tarfile` (PAX) write
  `hdrcharset=BINARY` first, which archivey already honours.
- **CAB.** The same file through `gcab -c` (gcab 1.6, Ubuntu 24.04): the entry's
  attributes are `0x00a0`, `_A_NAME_IS_UTF` set, over the raw bytes. gcab sets the flag
  for any name that is not ASCII (GNOME bug 754091) without checking that it is UTF-8.
- **7z.** 7-Zip 23.01 for Linux (`7zz`) stores the same name as valid UTF-16: it maps each
  byte that is not UTF-8 to U+EF00 plus the byte (`ff ef`, `e9 ef`). On Windows 7-Zip stores
  the NTFS name's code units as they are, and NTFS allows a lone surrogate; the 7z parser
  already keeps one (`surrogatepass`) for that reason.
- **Joliet.** The ISO reader keeps a lone surrogate for the same NTFS reason. An odd
  identifier length is not a whole code unit; no writer was found that makes one, and
  Linux isofs drops the byte without a message.
- **RAR5.** unrar 7.1.10 `unicode.cpp`: `WideToUtf` writes a lone surrogate as a 3-byte
  sequence (CESU style), which a strict UTF-8 decoder refuses, so WinRAR writes one for an
  NTFS name that holds a lone surrogate. On Unix, `CharToWide` maps each byte that is not
  valid in the locale to U+E000 plus the byte (`MapAreaStart`), which encodes as valid
  UTF-8. But glibc's UTF-8 locale decodes a 4-byte sequence above U+10FFFF (up to
  0x1FFFFF) without error, and `WideToUtf` writes any value below 0x200000 in four
  bytes, so RAR 7.30 for Linux keeps a name such as `caf\xf4\x90\x80\x80.txt` as it is
  (a cold review reproduced this; `rar t` passes). No other source of invalid UTF-8 in a
  RAR5 name was found.

## Not checked

No large corpus of real CAB, RAR5 or Joliet images was scanned; the rows rest on the
writers above. tar-minefield (`tests/test_tar_minefield_corpus.py`) rejects a member
name that is not UTF-8 (N18), and even one under `hdrcharset=BINARY` (N24): its
verdicts are about safe extraction, not about what writers make. Extraction under the
default policy already refuses such a name (ADR 0013, 2026-10-31 amendment), whatever
this diagnostic does; see `dev-docs/tar-minefield-results.md`.
