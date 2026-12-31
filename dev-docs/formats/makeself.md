# makeself

Current maintainer truth for makeself archives, the `.run` installers. A makeself
archive is a shell script that states where its payloads start, followed by those
payloads: one or more compressed TARs. archivey parses the script and never runs it,
then reads each TAR in one forward pass, from a pipe too, or with random access on a
file. The reader is written against `archivey.formats` and ships in
[`archivey-package-formats`](../../packages/archivey-package-formats/README.md), as
RPM's does ([RPM](rpm.md) says what archivey itself keeps). Payloads
read with random access go through `ForwardStream.take_watched` (§2.3).

## At a glance

| | |
| --- | --- |
| Read | Yes. `archivey_package_formats/makeself.py`, a `MakeselfHandler` (`SequentialFormatHandler`) and a `MakeselfReader` (`SequentialReader`), named by the package's `archivey-manifest.toml` |
| Versions | makeself 2.2.0 and later (fixtures from 2.2.0, 2.4.0, 2.4.5 and 2.7.1) |
| Source | A file, a stream that can seek, or a pipe (`open_pipe()`) |
| Listing cost | `REQUIRES_DECOMPRESSION`: each payload is a compressed TAR |
| Access cost | `SOLID` |
| Compressors | gzip, bzip2, xz, zstd, lz4, lzop, bzip3, Unix compress, none; base64 over any of them |
| Encryption | openssl AES-256-CBC read with `password=` (PBKDF2 since 2.6.0, `EVP_BytesToKey` before; `cryptography`); gpg refused by name |
| Checksums | The header's CRC (POSIX `cksum`), MD5 and SHA-256 of each payload's stored bytes, all that are stated, as a check over the payload's files |
| Name encoding | The TAR's: UTF-8 first, then `fallback_encoding`, then escaped |
| Contract | [Guarantees](#guarantees) below, with the tests §8 names. The maintainer's rulings behind it are in §6 |

Not here: the startup script is reported (`makeself.script`), never run; the gpg
signature (`--sign`) is reported (`makeself.signed`), not checked; the license text and
help header are not exposed.

## Guarantees

What callers may rely on, as the smallest statement of each rule, with why it is worth
keeping. The contract is these rows and the exact rules a row links to by name: today
that is [Header rules](#header-rules) only. A link to a section for its reasoning does
not make that section binding, so the rest of this page describes how the reader behaves
today and may change. Rows also promised in the public docs (`docs/formats.md`,
makeself) change only together with that page. Behaviour every reader shares (the reader
API, `format=` spellings, `fallback_encoding`, limits, extraction rules, how passwords
and providers are asked, what a payload's compressor needs, the TAR members themselves)
is not repeated here. The tests §8 names explore each row's cases.

**Reading an archive**

| Guarantee | Why |
| --- | --- |
| A file has the format `"makeself"` when its first two lines are makeself's (`#!/bin/sh`, then `# This script was generated using Makeself`), whatever it is called. It is detected by magic, with `payload_offset` 0 and `prefixed` false. The format claims no extension | Every makeself since 2.2.0 writes those lines, and other installers use `.run` too. The script is the archive's header, not a stub before some other format, so nothing is skipped to reach it (§6) |
| Archives from makeself 2.2.0 and later are read, with payloads in gzip, bzip2, xz, Zstandard, LZ4, lzop, bzip3 or Unix compress, or not compressed, and base64 over any of them | 2.2.0 is the first release with this header (§6), and these are the compressors its options offer |
| The script is never run. What is read comes from the header as [Header rules](#header-rules) parse it. A header that breaks those rules is refused, never guessed at | Opening an archive must not run its code. A script may still unpack something else than the listing shows, which the public docs say; the rules close the ways a careless edit makes the two differ |
| The listing is every payload's TAR members, in payload order, and `extra["makeself.payloads"]` is how many payloads there are | makeself 2.2.0 to 2.4.0 add a payload at each `--append` and unpack them all, in this order. Listing only the first would hide files |
| Every archive can be read forward-only, from a file, a seekable stream or a pipe. The archive is solid: `REQUIRES_DECOMPRESSION` listing and `SOLID` access | The sizes come first and the payloads follow in order, so nothing needs a seek. Callers choose between one pass and lookups by the costs (DR-10) |
| `format_version` is the version the header states. `extra` holds `makeself.label`, `makeself.script` and `makeself.target_dir` when they are not empty, `makeself.compression`, `makeself.encryption` when there is one (`"base64"` or `"openssl"`), and `makeself.signed` | They tell a caller what the installer is and what it would run, without running it. `makeself.signed` says a gpg signature is there, not that it holds: archivey does not check it |
| Opening members out of order costs what it does in the same compressed TAR, once a first open has reached its member. This needs a source that can seek. It holds for base64 and encrypted payloads too, except that a jump back into a base64 layer decodes it again from the last noted place before the target. Those places are about 256 KiB of decoded data apart | An installer can hold thousands of files, and decoding everything before each one again would make lookups useless |
| With another `format=` than `"makeself"`, an open that raises `CorruptionError` on a makeself file says in its message that the file is a makeself archive and how to open it. This needs a source that can seek | Someone who knows the payload is a `.tar.gz` may name that format. Reading it that way would list only what one payload holds and check no digest, so the error names the format that reads it all |

**Checksums and damage**

| Guarantee | Why |
| --- | --- |
| Every digest the header states for a payload (the POSIX `cksum` CRC, MD5, SHA-256) is checked over the payload's stored bytes, at the payload's end. Each file of such a payload has `verifiable` `Verification.CHECKSUM` from the listing on. A match sets each of its files to `Verification.CHECKSUM`. A mismatch raises `CorruptionError` from the pass, and makes each of its files a failure of `verify_all()` | Bytes that differ from the archive's record must not pass (DR-1), and makeself's own check tests every digest too. A digest covers a whole payload, so it says something about each file in it, and only at its end |
| Files of an encrypted payload fail on a mismatch the same way, but a match does not set `Verification.CHECKSUM`, and their `verifiable` does not promise it | The digests cover the encrypted bytes. They match under a wrong password too, so they cannot say that the decrypted files are right (DR-1) |
| An archive that ends inside its header or a payload raises `TruncatedError` | The caller can fetch the file again (DR-4) |
| A byte other than zero within the first 1 MiB after the last payload is reported once as `ARCHIVE_TRAILING_DATA`; zero padding is not | makeself writes nothing there, so other bytes must not go unnoticed (DR-3) |

**Encrypted payloads**

| Guarantee | Why |
| --- | --- |
| `--ssl-encrypt` payloads of every makeself this page covers are read with `password=` and `cryptography`, whichever key derivation and digest the header names. When it names no digest, both MD5 and SHA-256 are tried. Their members have `is_encrypted`, and so does the archive | The derivation changed over the releases (§1), and a caller cannot know which one made a file. openssl's default digest changed in 1.1.0, and the header does not say which openssl ran |
| A password is taken only when the first bytes it decrypts start the payload's compressor stream, or a TAR header with a right checksum when the payload is not compressed. With no password, or none that is taken, `EncryptionError` is raised | openssl stores no password check, and this one needs no second decode. A wrong password can pass it by a rare chance, and then fails as damage (§5) |
| openssl padding that is damaged at a payload's end raises `CorruptionError` | It is the only check openssl's format has of its own, so it is not skipped (DR-1) |
| A payload encrypted with gpg raises `UnsupportedFeatureError` naming gpg, at the open | The caller learns which tool to use instead (DR-4). Archivey has no OpenPGP implementation (§6) |

## 1. Shape

From `makeself-header.sh` at each release tag:

- **Line 1** `#!/bin/sh`, **line 2** `# This script was generated using Makeself
  <version>`: the magic, the same since 2.2.0. 2.6.0's header says `2.5.0`.
- **The variable block**, before the first function (`MS_Printf()`): `CRCsum`, `MD5`,
  `SHA` (2.4.0+), `label`, `script`, `licensetxt`, `targetdir`, `filesizes`,
  `totalsize` (2.4.x+), `decrypt_cmd` (2.4.2+), `skip` (2.4.2+), `SIGNATURE`. Values
  are double-quoted; `licensetxt` and `helpheader` may span lines. makeself escapes the
  license since 2.4.0 (2.2.0 to 2.3.1 write it as it is), and the help header in no
  release that double-quotes it (2.5.0 to 2.7.1); `label` and `scriptargs` are never
  escaped. A quoted word in such a text, as in MIT's `(the "Software")`, closes the
  value and opens it again, and one with a space in it (`"AS IS"`) makes the shell run
  the rest as a command, which fails; the script goes on and installs either way.
- **The header is `skip` lines.** 2.4.2+ state `skip="N"`; 2.2.0 to 2.4.0 write N into
  each ``offset=`head -n N "$0" | wc -c | tr -d " "` `` line of the script.
- **The payload command** is the one the script pipes each payload through:
  `| eval "gzip -cd" |` before 2.4.2, `MS_Decompress()` after (`eval "$decrypt_cmd"`
  then the compressor).
- **Payloads** follow back to back, sizes in `filesizes`. Several payloads only from
  2.2.0 to 2.4.0, one per `--append`; 2.4.2+ `--append` rewrites the one payload.
- **Digests** list one value per payload, over the payload's stored bytes (after
  encryption or encoding): `CRCsum` decimal (`0000000000` for none), `MD5` and `SHA`
  hexadecimal (all zeros for none).
- **Encryption.** 2.2.0 to 2.4.0 had base64 (`base64 -d -i`), gpg (`gpg -d`) and openssl
  (`openssl aes-256-cbc -d -a`) as compressors over the plain TAR. 2.4.2+ apply them
  after compression and name the command in `decrypt_cmd`; `-pbkdf2` since 2.6.0.
  openssl's output is `Salted__`, an 8-byte salt, then AES-256-CBC with PKCS#7 padding.
  The key and IV come from PBKDF2-HMAC-SHA256 (10 000 rounds) with `-pbkdf2`, else from
  one round of `EVP_BytesToKey` with `-md`'s digest; with no `-md` (2.4.2 to 2.5.0
  `--ssl-no-md`) the digest was openssl's default, MD5 before openssl 1.1.0 and SHA-256
  after, so both are tried. The old `openssl aes-256-cbc -d -a` compressor is the
  EVP form, base64-armored, over the plain TAR. The digests cover the ciphertext.
  A password is taken when the first decrypted bytes start the compressor's stream
  (its magic) or, uncompressed, a TAR header whose checksum matches; the padding is
  checked when the walk reaches the payload's end.

## 2. The pipeline here

### 2.1 Identify

By the magic at offset 0, nothing else, and no scan. A forced other format on a makeself
file fails at byte 0 as on any non-archive, and `core._name_makeself` adds the hint to
its `CorruptionError`. A pipe gets no hint: its first bytes are gone.

### 2.2 Open and list

The open parses the header. The listing then reads each payload's TAR.

#### Header rules

These rules are part of the guarantee that the script is read, never run
([Guarantees](#guarantees)): each numbered rule is a promise, and this is the one place
that lists them. The *variables* are the ones the reader uses: `CRCsum`, `MD5`, `SHA`,
`label`, `script`, `targetdir`, `filesizes`, `totalsize`, `decrypt_cmd`, `skip` and
`SIGNATURE`.

1. Variables are read only from the double-quoted assignments before the first function
   definition. Text inside a value is never taken for a variable, whatever it holds.
   After them, only the lines that give the command a payload is piped through and,
   before makeself 2.4.2, the header's line count are read.
2. The header ends after the number of lines it states, and the payloads follow it back
   to back, with the sizes `filesizes` lists.
3. A header that contradicts itself raises `CorruptionError`: a variable assigned twice,
   or plainly assigned (`NAME=`) on a line the parse does not read as an assignment;
   anything but blanks, a `;` or a comment after the value of any variable but `label`,
   `script` and `targetdir`; a missing `filesizes`, `CRCsum` or `MD5`, or a `filesizes`
   with no size; a number that is not a number or has over 40 digits; a digest that is
   not hexadecimal of its length; a `totalsize` that is not the sum of `filesizes`; a
   line count that ends before the variables do; old line counts that disagree; no
   payload command, or more than one.
4. `CRCsum` and `MD5` list one value for each payload, and so does `SHA` unless all its
   values are zeros; another count is `CorruptionError`. A value of zeros states no
   digest.
5. A payload command or `decrypt_cmd` archivey does not know raises
   `UnsupportedFeatureError` with the command in its message.
6. The header counts against `max_metadata_bytes`, the only bound on its length, and the
   number of payloads against `max_members`. Crossing either raises
   `ResourceLimitError`. The parse takes time in proportion to the header's length.
7. A license, help text, `label`, `script` or `targetdir` may hold quoted words, as in
   `(the "Software")`. Its line is then read on as the shell reads it, to the newline
   outside quotes. A `label`, `script` or `targetdir` followed by more than blanks, a
   `;` or a comment is not reported. A backtick, `$(`, `${`, `$'` or `<<` between the
   quotes raises `CorruptionError`.

#### How the parse works

The header is read in 16 KiB chunks until its lines are in; what was read past it starts
the first payload. `_VariableParser` goes on from where the last chunk stopped, and
`_LineCounter` likewise for the lines, which keeps rule 6's time linear. Only the
variables of the rules are kept, so memory does not grow with the others. The patterns
repeat possessively (`*+`), since a repeated alternation keeps about 150 bytes of
backtracking state per byte of a value. Payloads are counted before the list of sizes is
built: each one builds a TAR reader, which costs far more than the bytes of header that
list it, and an empty one adds no member to count.

`_read_rest` reads the lines of rule 7: quoted and bare parts, comments, escapes, and
lines a backslash joins. The shell syntax the rule refuses has its own rules for a quote
inside it. What follows a `label` is most often a command, and then the shell sets the
variable for that command only. A redirection, `&&`, `||` or another assignment
(`label="a" b=c`) also leaves it out, though the shell keeps the value there.

The all-zeros exception of rule 4 is for makeself 2.4.0, whose `--append` leaves `SHA`
at one entry. The `NAME=` check of rule 3 catches a header edited by hand or by a
careless tool. It is not every way the shell sets a variable (`for`, `read`, `eval`,
`${NAME:=…}`), so the script can still read its payloads another way than archivey does:
§5, first row.

### 2.3 Member data

On a seekable source, a payload is a `take()` of
the file's own bytes, stepping back over what the header read took of it. `open_nested`
gives the TAR reader a seekable view of them, so a salvage search can go back, and a
member opened out of order is reached through the compression's restart points
(`_DataWalk`). In a file cut inside the payload the view holds the bytes there are, so
the TAR is read and salvaged as the same TAR cut there is; `open_nested` raises
`TruncatedError` after its members, since a cut between two of them looks whole to the
TAR reader. The first open after a listing still decodes up to its member, as in a
`.deb` ([deb.md](deb.md) says why).

On a pipe a payload is a `_Payload` stream (left-over header bytes, then
`ForwardStream.take`), which feeds the digests as it is read. After the TAR's last
member the rest of it is read for the digests.

Either way, `_Base64Reader` and `_OpenSSLReader` go over it when the header says so, and
the result goes to `ReaderContext.open_nested` as a TAR in the payload's compressor.
Text after a padded group decodes on, as GNU `base64 -d -i` does. Both layers seek where
the stream under them does:

- **openssl:** CBC decrypts from any block, with the encrypted block before it as the
  IV.
- **base64:** any character may be one to skip, so no offset in the text can be
  computed. The layer notes a place to start from about every 256 KiB of output as it
  decodes.

`WatchedTake.over` tells `open_nested` that such a layer stands for the taken bytes. A
layer over seekable bytes ends its data at damage and does not raise, because a
decompressor reading with random access drops the bytes it decoded since its last
restart point when its source raises, and the last files before the damage would be
lost. What the layer still held is part of that data: the openssl block kept back as
possible padding, the whole bytes of an unfinished base64 group (`_before_damage`).
When only base64 text after the last block is cut (its `=` or line break), that block's
padding goes out as data, after the TAR's end and before the error.
The walk and the member streams then raise the layer's error (`damage`), not the
truncation the TAR reader saw.

#### The payload digests

Each digest covers the stored bytes of every file in its payload's TAR: a check over
several members, as a 7z folder CRC or a `.tar.gz` trailer is. The reader asks the
adapter for a `SpanningCheck` (`ReaderContext.spanning_check`) per payload with a stated
digest, `cover()`s each member before yielding it, and calls `passed()` or raises
`failed()` at the payload's end. Covered files have `verifiable=CHECKSUM` from listing.
A failure is kept in `_spanning_unreachable` under the payload's key, so every later
`verify_all()` returns it until a walk passes the check. An encrypted payload's files
are covered with `proves_data=False`, since the key is only `INCONCLUSIVE`. The POSIX
`cksum` CRC is CRC-32 MSB first, computed with `binascii.crc32` over bit-reversed bytes
(`_Cksum`).

With random access the TAR reader may read the stored bytes in any order, or not all of
them. `ForwardStream.take_watched` gives the digests each byte once, in order, as reads
reach it, and reads what is left once the TAR is listed. Each byte reaches the digests
once, but the source can be read more than once:

- **Compressed payload, read front to back:** the listing reads it about once.
- **Stored TAR:** the listing skips file data, so what it read past the first skipped file
  is read again for the digests. Measured: 1.9 times the payload with 1 KB files, 1.4
  with 20 KB, 1.01 with 1 MB.
- **rapidgzip:** it reads in its own order. Measured: 1.6 times a 17 MB payload.

Reading the skipped data in passing would avoid the second case, but every later jump to
a member would then read all the data before it.

### 2.4 Extract

Nothing here is format-specific. The files land as the TARs name them, and the
`targetdir` of the header is not used. The startup script is not run.

### 2.5 Write

Not shipped.

## 3. In the wild

- **makeself 2.2.0 to 2.7.1** differ in how they state the header's length, escape
  texts, encrypt and append (§1). Before 2.4.2 they archive `.` itself.
- **Edited headers.** License and help texts go in as their authors wrote them, quotes
  included, and the shell does not mind ([Header rules](#header-rules) 7).

## 4. Threat surface

Names, sizes and counts are archive-controlled, as in any format, and go through the
shared limits and extraction rules ([`threat-model.md`](../threat-model.md)). What is
makeself's own is that its header is a program:

- **It is never run,** and only a few assignments are read from it
  ([Header rules](#header-rules)). It can still do something else than what archivey
  lists, and nothing here can tell.
- **Its commands are compared with a list of known ones,** and an unknown one is refused
  by name. None is passed to a shell.
- **The header's length has no bound of its own,** so it counts toward
  `max_metadata_bytes`, and the parse takes time in proportion to it.

## 5. Sharp edges

**format** — inherent · **library** — upstream's · **archivey** — ours.

| What you see | Where | More |
| --- | --- | --- |
| The listing is what the TARs hold, not what running the script does | **format** | Threat model §4 "A self-extracting archive's stub is not run" |
| An old archive lists `.` as a directory member | **format** | makeself before 2.4.2 tars `.` itself |
| A license or help text with a quoted word is refused when `NAME=` for a variable the reader uses comes after that word | **archivey** | The text after the first inner quote is partly shell code, so all of it is checked for a hidden `NAME=` (§2.2) |
| A 2.4.x header whose `--help-header` text holds `NAME=` for a variable the reader uses (`label=`, `skip=`) is refused | **archivey** | That makeself writes `helpheader='…'` single-quoted, which the parse does not read as a value, so its lines are checked for a hidden `NAME=` (§2.2) |
| gpg payloads are refused | **archivey** | Decided 2026-11-08: no OpenPGP implementation here |
| A wrong password is told from the first decrypted bytes; damaged padding only at the payload's end | **format** | §1 "Encryption" |
| The first password whose first block passes is taken, with no later check among candidates; a wrong one passes about once in 2^24 (2^19 for a Unix compress payload) and then fails as damage | **archivey** | The magic check is the only one before the walk |
| A member is `CHECKSUM` only after the walk reaches its payload's end | **format** | The digest is over the whole payload |

## 6. Decisions

The maintainer's rulings of 2026-11-08 are in
`openspec/changes/archive/2026-11-17-makeself-format/design.md`: a format of its own
rather than the inner `TAR_GZ` with `prefixed=True`; the header parsed, not scanned;
every payload listed; a forced other format refused, naming makeself; every stated
digest checked; makeself 2.2.0 and later.

## 7. Open questions

None are open.

## 8. Verify

```bash
./scripts/test.sh packages/archivey-package-formats/tests/test_{makeself,nested_random_access}.py
```

`tests/fixtures/makeself` holds `.run` files from makeself 2.2.0, 2.4.0, 2.4.5 and
2.7.1: compressors, base64, `--append` and openssl. Edited headers and other payloads
are built in the tests.

## 9. References

- `makeself-header.sh` at each release tag of makeself.
- `EVP_BytesToKey` and `openssl enc`, for the encryption (§1).
