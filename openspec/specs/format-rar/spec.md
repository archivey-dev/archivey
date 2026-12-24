# RAR Archive Support

## Purpose

Archivey parses RAR metadata natively (RAR 1.5 / 2.x through RAR5) with no
`rarfile` dependency. Listing uses the native parser only (except a compressed
RAR 1.5-4 comment, which the data program decodes); reading compressed or
encrypted member data delegates to the system RARLAB `unrar` binary, or to `unar`
when selected. RAR is
read-only, and `rarfile` is only a test oracle.

This native-metadata/system-decompressor split follows the `archivey-dev`
`rar-native-metadata-reader` exploration. A full native RAR decompressor is out
of scope because RAR compression is proprietary and `unrar` is the reference
implementation.

Everything else about RAR is not in this spec: the Guarantees section of
[`dev-docs/formats/rar.md`](../../../dev-docs/formats/rar.md) is the contract for it.
What is left here is how archivey decodes the names and the comments.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | `fallback_encoding`, member names and their diagnostics |
| `testing-contract` | Native parser coverage and `rarfile` oracle checks |

## Requirements

### Requirement: Decode RAR member names

A RAR5 name, and a RAR 1.5-4 name whose UTF-16 field decodes, SHALL be listed as that
text. A RAR5 name or redirect target that is not valid UTF-8 SHALL decode with
`surrogateescape`, so two names that differ only in such bytes stay two members and
extraction escapes the bytes by the portable-name rule, as for a TAR name. A member
whose stored name is such SHALL have `name_encoding == "surrogateescape"`. RAR5 declares
every name UTF-8, so such a member name SHALL also carry
`MEMBER_NAME_ENCODING_MISMATCH` (which `STRICT` refuses), and not
`MEMBER_NAME_FALLBACK_ENCODING`: `fallback_encoding` does not apply to it. Two forms
that RARLAB's `WideToUtf` writes are not reported: a lone surrogate in three bytes
(`ED A0..BF xx`), which WinRAR writes for an NTFS name that holds one, and a value from
U+110000 to 0x1FFFFF in four bytes (`F4 90..BF xx xx` to `F7 BF BF BF`), which RAR for
Linux keeps from a name its UTF-8 locale decodes that way. A surrogate pair written as
two 3-byte sequences is reported, because `WideToUtf` writes a pair as one 4-byte
sequence; so is an overlong form, or a lead byte from `F8`, which it never writes.
A RAR 1.5-4
name stored only as 8-bit bytes records no code page. The system SHALL try strict UTF-8
first, with or without the Unicode flag. When the bytes are not valid UTF-8 it SHALL
decode them with the caller's `fallback_encoding` when one is set (under `"auto"`, with
the guessed codec for the names it can decode: `archive-reading`, "Guess an undeclared
name encoding on request"), and without one with
cp437 (the OEM code page WinRAR writes) for a member whose host is MS-DOS, OS/2 or
Win32, and windows-1252 for any other host, with `surrogateescape` for the bytes the
codec leaves undefined. A member whose 8-bit name is not valid UTF-8, and so went through
that fallback, SHALL carry `MEMBER_NAME_FALLBACK_ENCODING` naming the codec used, as in
ZIP and TAR. The system MUST NOT decode an 8-bit name as UTF-16LE. `raw_name` SHALL be the
stored bytes in every case, and RAR SHALL NOT emit `ENCODING_ARGUMENT_UNUSED`. How a
name is decoded SHALL NOT change which member a read returns: a read gives `unrar` the
member through a synthetic archive under a placeholder name, or the stored name itself
only when it is plain (`dev-docs/formats/rar.md` §2.3), never a mask built from the
decoded text. A RAR 1.5-4 UTF-16 field SHALL decode with `surrogatepass`: a surrogate
without its partner stays in `name` as that code unit, and a valid pair decodes as one
character. Extraction writes such a name by `safe-extraction` "Lone surrogates in a
member name". A name with a lone surrogate is not plain, so the member reads through a
synthetic archive like any other name that is not plain.

#### Scenario: RAR name decoding matrix

| Case | Expected |
| --- | --- |
| 8-bit `caf\x82.txt` written on Windows or DOS | `café.txt` (cp437); `MEMBER_NAME_FALLBACK_ENCODING` naming `cp437` |
| 8-bit `caf\xe9.txt` written on Unix | `café.txt` (windows-1252); `MEMBER_NAME_FALLBACK_ENCODING` naming `windows-1252` |
| 8-bit name whose bytes are valid UTF-8 | Decoded as UTF-8 |
| 8-bit name that is not valid UTF-8, with `fallback_encoding="cp1251"` | Decoded with cp1251; still reads |
| 8-bit name whose bytes are valid UTF-8, `fallback_encoding` set, with or without the Unicode flag | UTF-8; no `MEMBER_NAME_FALLBACK_ENCODING` |
| RAR5 name with the deprecated `encoding=` passed | Unchanged; no `ENCODING_ARGUMENT_UNUSED` |
| Any 8-bit name | `raw_name` is the stored bytes |
| UTF-16 field holds a lone surrogate (`hi` U+D800) | `name == "hi\ud800"`; `raw_name` is the 8-bit field; the member reads |
| RAR5 `a\xffq.txt` and `a\xfeq.txt` | Two members, `a\udcffq.txt` and `a\udcfeq.txt`; each reads its own bytes through `unrar` |
| RAR5 `caf\xe9.txt`, with or without `fallback_encoding` | `caf\udce9.txt`; `name_encoding == "surrogateescape"`; `MEMBER_NAME_ENCODING_MISMATCH`, so `STRICT` refuses it |
| RAR5 `a\xed\xa0\x80.txt` (a lone surrogate in three bytes) | `a\udced\udca0\udc80.txt`; `name_encoding == "surrogateescape"`; no report |
| RAR5 `caf\xf4\x90\x80\x80.txt` (0x110000 in four bytes, as RAR for Linux keeps it) | `name_encoding == "surrogateescape"`; no report, so `STRICT` lists it |
| 8-bit `b\x81.txt` and `b\x8d.txt` written on Unix | `b\udc81.txt` and `b\udc8d.txt` |

### Requirement: Decode RAR 1.5-4 comments in the order names use

A RAR5 comment is UTF-8 by the format and SHALL ignore `fallback_encoding`; a byte that is not
valid UTF-8 SHALL survive as a lone surrogate, as it does in a RAR5 name. A RAR 2.9-4
`CMT` SERVICE header with `SUBHEAD_FLAGS_CMT_UNICODE` set SHALL decode as UTF-16LE, a
surrogate unit without its partner kept as that unit, as in a RAR3 Unicode name. Every
other RAR 1.5-4 comment (an unflagged `CMT` or an old-style COMMENT subblock, each stored
or compressed) records no code page. It SHALL be cut at the first NUL, as `unrar` reads
it, and SHALL decode as strict UTF-8 when the bytes are valid UTF-8, else with the
caller's `fallback_encoding` when one is set, else as windows-1252, as under
`fallback_encoding="auto"`, which never guesses a comment. A byte the chosen code
page leaves undefined SHALL survive as a lone surrogate, as it does in a name. The system
MUST NOT decode an 8-bit comment as UTF-16LE. A comment is not a name, so decoding it
SHALL NOT emit `MEMBER_NAME_FALLBACK_ENCODING`.

#### Scenario: An undecodable comment byte survives

- **WHEN** an 8-bit comment holds `b"a\x98b"` and the archive is opened with
  `fallback_encoding="cp1251"`, which leaves 0x98 undefined
- **THEN** the comment is `"a\udc98b"`, the same string a ZIP comment with those bytes gives

#### Scenario: A RAR5 comment byte that is not UTF-8 survives

- **WHEN** a RAR5 comment holds `b"caf\xe9 \xff ok"` and the archive is opened with
  `fallback_encoding="cp1252"`
- **THEN** the comment is `"caf\udce9 \udcff ok"`, never U+FFFD
