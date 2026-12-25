# uuencode and base64

Code: `src/archivey/internal/streams/codecs/text_codecs.py` (its module docstring holds the
format details). Tests: `tests/test_text_codecs.py`.

## Guarantees

What callers may rely on for uuencode and base64, as the smallest statement of each
rule, with why it is worth keeping. The contract is these rows, and those for every
single file on [`single-file.md`](single-file.md#guarantees). The rest of this page
describes how archivey behaves today and may change.

| Guarantee | Why |
| --- | --- |
| A TAR inside a uuencoded or base64 file lists as the TAR | A `.tar.uu` in a mail is an archive, and a caller should not have to unwrap it first |
| A uuencoded file is read from its first `begin MODE NAME` line to its `end` line, or from `begin-base64` to `====`. Without the end line it raises `TruncatedError`. Bytes after it other than white space are reported as `ARCHIVE_TRAILING_DATA` | The end line is all that tells a cut file from a whole one, and a post's signature after it is normal (DR-3) |
| With a `.uu` or `.uue` name, up to 64 KiB of text before the `begin` line is skipped, and more raises `CorruptionError`. Without such a name the `begin` line must be the first | Mail and news posts keep their headers there. A README that shows a `begin` line must not turn into a uuencoded file |
| A uuencode line over 4,096 bytes, before the `begin` line or after it, raises `CorruptionError` | A line is held in memory, so its length needs a bound (DR-9), and no mail or news line comes near this one |
| The stored name is in `raw_name` and `extra["uu.original_filename"]`, and the stored mode in `mode`. The stored name never becomes the member's name | The name is whatever the sender wrote, so it must not choose where a file is written |
| Base64 ends at its `=` padding or at the end of the input. Line breaks are skipped, and any other character that is not base64, a space included, raises `CorruptionError` | Base64 has no checksum, so a stray character is the only sign of damage there is |
| A file with neither name is taken for uuencode only when a valid encoded line follows its first `begin` line, and for base64 only when its first four or more lines have one length of at least 40 characters and decode to the start of a format archivey knows. Both are reported as `PROBABLE` | Plain text, hex dumps and lists of ids are made of the same characters, and neither format has a signature |

## What they are here

Text wrappers, not compressors, presented as single-file stream formats (`StreamFormat.UU`,
`StreamFormat.BASE64`) so they nest like one: `x.tar.uu` lists the tar. libarchive reads the
same two as its `uu` filter. yEnc, BinHex and quoted-printable were weighed and left out: yEnc
posts are split across many articles, BinHex carries a Mac resource fork, and quoted-printable
encodes mail text, not files.

## Detection, and why it is shaped this way

Neither has magic, so the checks run as `StreamCodec.header_check` (on every source, inside the
first window, reported as `PROBABLE` from a content test, like the v7 tar header check) and as
content probes (only for a name that claims the format):

- **uuencode by magic:** `begin` at offset 0, a mode of 3 to 6 octal digits, a name, and a next
  line that is a valid encoded line. For `begin-base64`, that line must also be at least 40
  characters, end in `=`, or be followed by `====`, since one short word is base64 characters
  too. A `begin` line followed by prose does not pass.
- **uuencode by name:** the same, but the `begin` line may come after other text (mail and news
  headers). Without the name, leading text is not searched: a README that shows a `begin` line
  as an example must not become a uuencoded file.
- **base64 by magic:** at least four full lines of one length (40 or more, a multiple of 4), all
  alphabet characters, whose decoded bytes hold a known format's exact magic. Hex digits and
  plain identifiers are base64 characters, so the line shape alone would claim hex dumps and
  ID lists; the decoded magic is what makes it safe. gzip's and `.Z`'s magics are two bytes
  each, so base64 of random bytes passes about once in 32 768 files, and such a file is still
  base64. Neither check is a signature, so neither is reported as `CERTAIN`.
- **base64 by name:** the line shape alone, or one long line (`base64 -w0`) that mixes letter
  cases or digits.

## Limits

- Only the first uuencoded file of a source is read; a second `begin` after the first `end` is
  trailing data.
- Neither format has a checksum.
- The base64 decoder skips line breaks only, so a line of prose (with a space) after unpadded
  base64 fails. A single trailing word with no space cannot be told from data and decodes as
  more of the file.
- A uuencoded line is decoded only as far as its length character declares, so the checksum
  character some old encoders add after it is ignored, as libarchive does. The
  zero-length line before `end` may carry one too. A longer line whose length character
  says 0 is `CorruptionError`: libarchive ends the data there, but it is a data line
  with a damaged length, and ending at it would drop its bytes with no error.
- A zero-byte `.b64` file is the encoding of an empty file and reads as one.
- A uuencode line over 4 096 bytes (`_MAX_LINE`), in the text before `begin` or after
  it, is `CorruptionError`, and detection stops looking for a `begin` line at one. An
  encoded line is at most 76 bytes, and RFC 5322 limits a mail line to 998 characters
  (news follows it), so only a file that is not mail or news reaches the cap. The cap
  bounds each line the decoder buffers and every line the `begin` pattern sees.
