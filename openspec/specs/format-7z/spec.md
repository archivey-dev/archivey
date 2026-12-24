# 7-Zip Archive Support

## Purpose

Archivey reads 7-Zip archives with a native, zero-dependency reader. The reader
parses headers itself and uses shared `compressed-streams` decoders backed by the
standard library for the common methods (`lzma` `FORMAT_RAW`, `bz2`, `zlib`).
`py7zr` is not a read dependency; it is used only for optional 7z writing and as
a test oracle.

The native-first strategy preserves true pull-based streaming and avoids
background thread/queue or per-folder spooling behavior from push-based library
readers. It follows the `archivey-dev` `sevenzip-native-reader` exploration.

This spec covers the limits on the header's counts, folder coder chains, passwords, and
how often a folder is decoded, for a pass and for link targets. The open change
`salvage-7z` adds a start header left as zeros, and salvage mode. Opening and listing,
volumes, names, member metadata, and the BCJ and BCJ2 filters have their contract on the
handbook page (`dev-docs/formats/7z.md`, Guarantees).

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | `open_archive`, multi-source input, passwords, bounded storage, `stream_members` |
| `access-mode-and-cost` | Seek requirement, cost receipt, solid access semantics |
| `compressed-streams` | Decoder composition, CRC verification, optional codec backends |
| `packaging-and-extras` | `[recommended]` extra |
| `testing-contract` | Native parser coverage and `py7zr` oracle checks |

## Requirements

### Requirement: Bound 7z header count fields before allocation

The system SHALL bound count fields read from the 7z header (including
`num_files` and other pre-allocated tables) against the already size-bounded,
CRC-checked header buffer before allocating per-entry structures. A count that
cannot fit in the remaining header semantics SHALL raise `CorruptionError`
(hostile/nonsensical header), independent of `ListingLimits`.

The header buffer is fully resident in memory before parsing, and bounds
enforcement SHALL be independent of how that buffer is walked (byte-cursor or
stream): any field or property read whose length exceeds the bytes remaining in
the header SHALL raise `CorruptionError` at parse, never read past the buffer or
return a short value.

Spine `ListingLimits` (`archive-reading`) still apply. For 7z they are
enforced at header parse — folders, unpack streams, and `num_files` —
because the whole index is resident at `open_archive`. Pack streams are a
coder-graph quantity (a BCJ2 folder has four) and keep the header-size
bound only. A folder, unpack-stream, or file count over
`listing_limits.max_members` (when not `None`) SHALL raise
`ResourceLimitError` at parse, before per-entry allocation. `None`
(`ListingLimits.UNLIMITED`) disables that bound; header-size
`CorruptionError` remains. Parser bounds MUST NOT be implemented by reusing
`ExtractionLimits.max_entries`.

Once the header has parsed (a plain header, or the header an encoded or encrypted
header decodes to), the names it holds (each as `name` and as `raw_name`, two
bytes per character for the stored UTF-16) and the archive comment SHALL be weighed
against `listing_limits.max_metadata_bytes`, by the weights of `archive-reading`;
over it SHALL raise `ResourceLimitError` naming `max_metadata_bytes` at
`open_archive`. The header's own size bound (64 MiB, stored or decoded) is a fixed
parser limit, separate from this budget.

#### Scenario: 7z header bound matrix

| Case | Expected |
| --- | --- |
| `num_files` greater than header buffer size | `CorruptionError` at parse; no giant pre-allocation |
| `NumUnpackStreams` (or the sum across folders) greater than the header buffer size | `CorruptionError` at parse; no giant `* count` allocation |
| Pack-stream, folder, unpack-stream, or file count greater than the header buffer size | `CorruptionError` at parse |
| Legitimate archive whose header is large enough for its file count | Parse succeeds; listing still subject to `ListingLimits` |
| Folder, unpack-stream, or file count over `listing_limits.max_members` | `ResourceLimitError` at parse (`open_archive`), including `stream_members()` |
| `listing_limits.max_members is None` (`UNLIMITED`) | Header-size bound only; a large honest archive opens |
| Plain, encoded or encrypted header, under `max_members`, whose names weigh more than `max_metadata_bytes` | `ResourceLimitError` naming `max_metadata_bytes` at `open_archive`, including `stream_members()` |
| The same archive with `max_metadata_bytes` at exactly what registration weighs | Opens and lists |

#### Scenario: in-header read stays within the buffer

| Case | Expected |
| --- | --- |
| Property payload claims more bytes than remain in the header | `CorruptionError`; no read past the buffer |
| A fixed-width field (uint32 / real-uint64 / byte) read at end-of-buffer | `CorruptionError`; never a short/zero-padded value |
| Well-formed header exactly consumed to its end | Parse succeeds; no residual-bytes error |

### Requirement: Decode folder coder chains through compressed-streams

The system SHALL decode each folder by composing shared `compressed-streams`
backends in decoding order. A coder list such as `AES -> LZMA2` decrypts, then
decompresses. Files in a folder are yielded by reading exactly `member.size`
bytes in archive order from the decompressed folder stream. Per-member CRC32
values SHALL appear in `hashes["crc32"]` and SHALL be verified by the shared
verification stage as data is read.

| 7z codec | Method ID | Backend | Availability |
| --- | --- | --- | --- |
| STORED | `0x00` | pass-through | core |
| LZMA1 / LZMA2 | `0x030101` / `0x21` | `lzma` `FORMAT_RAW` | core |
| Delta | `0x03` | `lzma.FILTER_DELTA` | core |
| BCJ x86/ARM/ARMT/PPC/SPARC/IA64 | `0x04`-`0x09`, `0x03030103`... | `lzma` BCJ filters | core |
| BCJ ARM64 | `0x0A` | archivey's own decoder (pure Python) | core |
| BCJ RISC-V | `0x0B` | archivey's own decoder (pure Python) | core |
| Deflate | `0x040108` | raw `zlib` | core |
| BZip2 | `0x040202` | `bz2` | core |
| Zstd | `0x04f71101` | stdlib `compression.zstd` / `backports.zstd` | core on 3.14+; otherwise `[recommended]` |
| Brotli | `0x04f71102` | `brotli` | `[recommended]` |
| LZ4 | `0x04f71104` | `lz4` frame decoder (same backend as standalone / `.tar.lz4`) | `[recommended]` |
| PPMd (var.H) | `0x030401` | `pyppmd` | `[recommended]` |
| Deflate64 | `0x040109` | `inflate64` | `[recommended]` |
| AES-256 / SHA-256 | `0x06f10701` | crypto backend | `[recommended]` |
| BCJ2 | `0x0303011B` | archivey's own decoder (pure Python) | core |

The `[recommended]` extra SHALL provide PPMd, Deflate64, Zstd on Python versions without
stdlib zstd, Brotli, LZ4, and AES support in one install.

LZMA1+BCJ folders SHALL NOT be decoded via a single combined `lzma` `FORMAT_RAW`
filter chain: liblzma can silently truncate the final BCJ look-ahead bytes when
LZMA1 lacks an end-of-stream marker. The reader MUST stage LZMA1 (and any non-BCJ
`lzma` filters such as Delta) through stdlib `lzma`, then apply each BCJ stage
separately. LZMA2+BCJ remains a single stdlib filter chain.

A folder SHALL be decoded when its coder graph is a **tree**: exactly one coder
output is left unbound (the folder's output), every other output feeds exactly one
input, every input is either bound or a packed stream, and no coder feeds itself.
Each input is decoded as its own branch — a linear chain planned by the rules
above, ending at one packed stream — so a four-input BCJ2 coder over four
branches, each with its own AES coder when the folder is encrypted, is one tree.
Every packed stream SHALL be read through its own view of the archive, with its
own position. A graph that cannot be a valid folder SHALL raise `CorruptionError`:
an input that is neither bound nor packed, an output bound to two inputs, or a
cycle. A valid graph the reader does not run SHALL raise `UnsupportedFeatureError`:
more than one unbound output, or a multi-input coder other than BCJ2. A branch's
coders SHALL be planned with that branch's own sizes, so a coder's input length is
the output length of the coder before it in the same branch.

A folder SHALL hold at most 64 coders and at most 64 coder in-streams and
out-streams, the limits 7-Zip applies (`k_Scan_NumCoders_MAX` and
`k_Scan_NumCodersStreams_in_Folder_MAX` in 7-Zip's `7zIn.cpp`). A larger folder SHALL
raise `UnsupportedFeatureError` at header parse, as 7-Zip reports it unsupported.

An LZMA1 or LZMA2 coder SHALL share a liblzma raw chain only with the Delta and BCJ
filters decoded after it, ARM64 and RISC-V excepted: stdlib `lzma` does not build
those filters, so ARM64 or RISC-V, and every filter decoded after it in its run, SHALL
be decoded as its own stage. An ARM64 coder whose start offset is not a multiple of 4,
or a RISC-V coder whose start offset is not a multiple of 2, SHALL raise
`UnsupportedFeatureError` when the folder is planned, as 7-Zip refuses it. A filter decoded before any LZMA1/LZMA2 coder, and a second LZMA1/LZMA2 coder
in the same run, SHALL be decoded as its own stage, because a liblzma raw chain must
end, in encode order, in its only LZMA1/LZMA2 filter.

Every decoder of a folder runs at once: the stages of a chain are stacked streams, and
a BCJ2 folder's branches run side by side. When a folder has more than one decoder
that declares memory (LZMA dictionary sizes, PPMd memory sizes, and the window of a zstd
frame read directly from a pack stream), their sum SHALL be
checked against `DecoderLimits.max_decoder_memory` before any of them is built, and
exceeding it SHALL raise `ResourceLimitError`.

A coder whose codec ends its own stream (LZMA2, Deflate, Deflate64, BZip2, Zstd, LZ4
and Brotli) that decodes more bytes than its declared unpack size SHALL raise
`CorruptionError`, as 7-Zip reports a data error. In an encrypted folder the password
check can decode the folder before the caller's read does; when it meets the surplus
there, the raised error SHALL be `EncryptionError` ("wrong password or corrupt"), with
the surplus `CorruptionError` in its cause chain, as for any damage the check decodes.
The check SHALL count the coder's decoded output, so AES padding in the coder's input
is not surplus, and the output of concatenated Zstd or LZ4 frames in one coder counts
together. The check SHALL ask the decoder for at most one
byte of output past the declared size, and SHALL NOT decode the folder a second time.
The decoder MAY read the rest of the coder's packed input to produce that byte (a tail
of streams that decode to nothing), so the check's input cost is bounded by the coder's
packed size, the same bound as decoding the folder. A decoder error on that one byte
is not surplus output, except input left after the stream's end (below). LZMA1 and PPMd
coders, which 7-Zip writes without an end marker, SHALL stop at their declared size
and decode nothing past it; the check's read past the size is where they report input
left after that size.

A coder's data SHALL be one stream, as 7-Zip reads it: the decoder SHALL end at the
first stream's end and SHALL NOT decode a further stream after it as output. Any byte
of the coder's input after that end, a zero byte included, and a further stream there,
SHALL raise `CorruptionError` once the output before it is read, whatever the unpack
size and CRC count, as 7-Zip 23.01 reports a data error ("Data Error", or "There are
some data after the end of the payload data"). The exception is Zstd and LZ4, whose
decoders read concatenated frames as one stream: a further frame is output that counts
against the unpack size (below), and only bytes after the last frame that start no
frame SHALL raise. rapidgzip on a Deflate coder is the other exception
(`compressed-streams`): a second Deflate stream that holds the last point of rapidgzip's index, with
an unpack size and CRC that cover both, reads as both. The coder's input is its declared input
size (its pack size, or the size the coder before it declares), so AES padding past it
is not such a byte. An LZMA1 or PPMd coder ends at its declared size: its input SHALL
end there too, or after an end marker right at that size, and a declared size short of
the data the stream holds SHALL raise `CorruptionError`, not `TruncatedError`, since
the input is too long rather than short. One zero byte after an LZMA1 stream without an
end marker reads: 7-Zip's encoder sometimes flushes it past the decoder's last read.
What cannot be told from a valid stream is a declared size that cuts off only zero
bytes of LZMA1 data, or the last few symbols of PPMd data where pyppmd's end flag has
already risen: there the hidden data is zeros, or a few bits. Under the rapidgzip
accelerator, a Deflate or BZip2 coder SHALL hand over to the standard-library decoder
where a further stream starts, so the verdict is the standard library's.

#### Scenario: coder-chain matrix

| Case | Expected |
| --- | --- |
| BCJ + LZMA2 folder | Shared `lzma` raw filter chain returns original bytes |
| BCJ + LZMA1 folder | Staged LZMA1 then a staged liblzma BCJ returns original bytes |
| ARM64 + LZMA2 folder (7-Zip 23's default for an AArch64 executable), with or without a start offset | LZMA2 chain, then a staged ARM64 filter, returns original bytes |
| RISC-V + LZMA2 folder written by 7-Zip 24+ (`-mf=RISCV`), with or without a start offset | LZMA2 chain, then a staged RISC-V filter, returns original bytes; the member CRC32 verifies |
| RISC-V coder with an odd start offset | `UnsupportedFeatureError` when the folder is planned |
| Member with stored CRC32 | Terminal verification raises `CorruptionError` on mismatch |
| PPMd without `pyppmd` | `PackageNotInstalledError` names `pyppmd` and the `[recommended]` extra |
| AES + LZMA2 folder | Crypto stage decrypts before LZMA2 decompression |
| LZ4 folder (`0x04f71104`) with `lz4` installed | Shared `Codec.LZ4` returns original bytes |
| LZ4 folder without `lz4` | `PackageNotInstalledError` names `lz4` and the `[recommended]` extra |
| 7-Zip `-mx9` folder: `BCJ2` over `LZMA2`, `LZMA`, `LZMA` and one raw pack stream | Four branches over four packed streams return the original bytes |
| Same folder, encrypted: an AES coder on each of the four branches | Each branch decrypts, then decodes; the original bytes return |
| Coder output bound to two inputs, or a coder bound to itself | `CorruptionError`; no output bytes |
| Same malformed graph in an encrypted folder | `CorruptionError` on the first attempt; not reported as a wrong password |
| BCJ2 folder whose `main` branch is `AES` then `BZip2` | The BZip2 stage's input length is the AES coder's output, not a sibling branch's |
| Folder of 64 Delta coders | Decodes; no `RecursionError` |
| Folder of 65 coders, or a coder graph with more than 64 in-streams | `UnsupportedFeatureError` at open |
| Delta, BCJ or LZMA2 decoded before LZMA2 (`7z a -m0=LZMA2 -m1=BCJ`) | Staged separately; the original bytes return |
| LZMA2, Copy, LZMA2 whose dictionaries each fit `max_decoder_memory` but together do not | `ResourceLimitError` before a decoder is built |
| LZMA2 coder decodes past the folder's declared unpack size | `CorruptionError` |
| Deflate, Deflate64, BZip2, Zstd, LZ4 or Brotli coder decodes past its declared unpack size, also before a Delta or BCJ filter or in a BCJ2 branch | `CorruptionError` |
| Same, behind AES, in a folder the password check decodes whole (one inside its 64 KiB prefix) | `EncryptionError`, with the surplus `CorruptionError` in its cause chain |
| Same, behind AES, in a folder the password check does not decode whole | `CorruptionError` |
| LZMA1 or PPMd coder whose data decodes 1000 bytes past its declared unpack size | `CorruptionError`, not `TruncatedError` (`7z t`: Data Error) |
| LZMA1 or PPMd coder with junk, zero bytes or a further stream after its data | `CorruptionError` (`7z t`: Data Error) |
| AES then Deflate, Deflate64, BZip2, Zstd, LZ4 or Brotli, decrypted input ending in AES padding | Original bytes return; the padding is not surplus |
| Two Zstd frames or LZ4 frames in one coder | Original bytes when the unpack size counts both; `CorruptionError` when it stops after the first |
| Two BZip2 or Deflate streams in one coder, whatever the unpack size and CRC count | `CorruptionError` (`7z t`: data after the end of the payload data) |
| BZip2, Deflate or Deflate64 coder with junk or zero bytes after its stream | `CorruptionError` (`7z t`: data after the end of the payload data) |
| Two LZMA (end-marked) or LZMA2 streams in one coder, whatever the unpack size counts | `CorruptionError` (`7z t`: Data Error) |
| LZMA (end-marked) or LZMA2 coder whose input has one more byte after the end marker, a zero too | `CorruptionError` (`7z t`: Data Error) |
| AES then LZMA or LZMA2, decrypted input ending in AES padding | Original bytes; the pad is past the coder's input size |
| LZMA1 coder without an end marker, with input after its data | `CorruptionError` (`7z t`: Data Error), except one zero byte |
| 7-Zip's own LZMA, LZMA:eos, LZMA2, PPMd, `-mhe=on`, solid, `-ms=off` and BCJ2 archives | Read clean |
| Two BZip2 streams under rapidgzip (`use_rapidgzip` `ON`), whatever the size and CRC count | `CorruptionError`, as with the accelerator off |
| Two Deflate streams under `use_rapidgzip=ON`, the unpack size covering the first only, or the last index point in the first | `CorruptionError`, as with the accelerator off |
| Two Deflate streams under `use_rapidgzip=ON`, the last index point in the second, the unpack size covering both | Decodes both streams |

### Requirement: Decrypt AES-encrypted 7z with archive-reading passwords

The system SHALL read AES-256-encrypted 7z folders and header-encrypted archives
when a valid password and crypto backend are available. Header encryption SHALL
decrypt the end header before listing; without a password the system raises
`EncryptionError`, and with no crypto backend it raises `PackageNotInstalledError`.

Passwords SHALL use the `archive-reading` candidate model: known-good successes
for this reader, remaining static candidates, then provider requests. Header
requests use `member is None`; folder/member requests identify the member being
decrypted where possible. Members in different encrypted folders MAY use different
passwords in one open or one `stream_members()` pass. Key derivation SHALL use the
7z SHA-256 scheme (UTF-16LE password, salt, `1 << NumCyclesPower` rounds with the
documented `0x3F` no-hash sentinel) via a 7z-local helper that feeds `AesParams` into
the shared crypto stage — not a generic crypto-surface KDF. `NumCyclesPower` values
other than `0x3F` SHALL be accepted only when `≤ 24`; values 25–62 SHALL raise
`UnsupportedFeatureError` (matching 7-Zip’s decoder clamp), not
`EncryptionError`.

Because 7z AES carries no password check value in the format, wrong-password detection
relies on a derived cheap key check, integrity anchors and codec rejection, applied as
the `archive-reading` confirmation ladder. The reader SHALL cache derived keys by
`(password, salt, cycles)` and try known-good passwords first.

**Cheap key check (tail padding).** Where the AES coder decrypts the folder's only pack
stream, that stream is CBC over a plaintext padded to a 16-byte boundary, and the
coder's declared output length gives the unpadded length, so `pack_size - unpack_size`
tail bytes are padding. 7-Zip and py7zr pad with zeros. Where the pack stream is a whole
number of blocks and the padding is **4 to 15 bytes**, the reader SHALL decrypt the
final CBC block from the last two ciphertext blocks (the coder's IV and the only block,
for a one-block stream), without decoding the folder, and treat an all-zero padding
tail as `CONFIRMED`. A wrong key passes it at most once in 2³², so it proves the key as
an anchor does: the folder's members are not watched for an unconfirmed password, and
their verification level starts at `UNLOCKED`. A non-zero tail SHALL NOT reject the
candidate: the padding value is a writer convention, not a format guarantee, so the
ladder goes on to the anchor. Below 4 bytes the check SHALL NOT run, in either
direction. An AES coder that declares more output than its pack stream holds SHALL
raise `CorruptionError` before any candidate is tried: AES-CBC never outputs more than
it reads, and the short decrypt would otherwise read as a wrong password under the
correct one.

**Integrity anchor.** Confirmation SHALL stop at the earliest sufficient anchor rather
than decoding the folder: per-member CRCs are consulted in substream order, and the plan
terminates once CRC-verified bytes reach 4. A folder digest SHALL be used only when it is
the earliest such anchor — a folder carrying both a digest and per-member CRCs SHALL
anchor on the members. If that anchor sits past `PASSWORD_CONFIRM_PREFIX_BYTES` and the chain
has a rejecting codec, the plan SHALL NOT walk it (codec rejection settles a wrong
key). If the chain has no rejecting codec, the plan SHALL walk it anyway.

**Codec rejection.** A chain rejects iff a decompressor measured to fail on random AES
output decodes the AES output, directly or through other coders. A decompressor that
decodes before the AES coder sees the same bytes whatever the key and does not count. Measured as rejecting: LZMA1, LZMA2, BZip2, Deflate, Deflate64,
Zstandard and LZ4. Measured as non-rejecting: Brotli (about one random input in twenty
decodes a full 64 KiB prefix) and PPMd. Filters (Delta, BCJ) never reject —
`MethodKind.LZMA_FAMILY` includes Delta and is the wrong predicate. A codec not measured
is non-rejecting. A rejecting chain with no reachable anchor decodes a bounded plaintext prefix
and treats a survivor as `INCONCLUSIVE`. A non-rejecting chain follows the
`archive-reading` rule: walk a late CRC; with no CRC at all, do not invent an
unbounded decode.

When an encrypted folder has **no** folder digest and a member has **no** CRC
(format-legal for store/copy), the system SHALL still return decoded bytes (best-effort,
matching 7-Zip) and SHALL emit `DIGEST_UNVERIFIABLE` with
`DigestContext.reason="no_integrity_anchor"` — it MUST NOT imply the decryption was
authenticated. A tail-padding confirmation SHALL NOT suppress it: that check attests the
key, not the data. The reader SHALL NOT decode such a folder merely to discover that nothing
can be checked — several candidates do not change that. After decoding a
header-encrypted `kEncodedHeader`, a parsed result with zero file records SHALL raise
`EncryptionError` (legitimate writers never encrypt an empty header) so a wrong password
cannot open as a silent empty listing.

#### Scenario: encryption matrix

| Case | Expected |
| --- | --- |
| Header-encrypted archive, no password/provider result | `EncryptionError` before listing |
| Header-encrypted archive, valid password + crypto | Header is decrypted natively; members list; `ArchiveInfo.is_encrypted` true |
| Encrypted folders with different passwords | Each folder uses its matching candidate in random access or one streaming pass |
| Sole wrong password, integrity anchor present (folder digest and/or member CRC) or compressed codec rejects garbage | `EncryptionError`/`CorruptionError`; no incorrect data handed to the caller as success |
| Header-encrypted archive, wrong password decodes to zero file records | `EncryptionError` (never a silent empty listing) |
| Encrypted store/copy member, no folder digest, no member CRC, any password | Bytes returned; `DIGEST_UNVERIFIABLE` (`reason="no_integrity_anchor"`) emitted |
| `NumCyclesPower` 25–62 | `UnsupportedFeatureError` (not remapped to wrong-password) |
| Repeated salt/cycles/password | Derived key cache avoids repeated key derivation |
| Sole wrong password, LZMA2, CRC at 200 MiB | `EncryptionError` at open (codec rejects in the prefix; no 200 MiB read) |
| Correct password, LZMA2, CRC at 200 MiB, AES tail check not confirming, `read(1)` then close | `INCONCLUSIVE`; `ENCRYPTED_MEMBER_UNVERIFIED` |
| Correct password, LZMA2, CRC at 200 MiB, zero AES tail padding of 4 bytes or more, `read(1)` then close | `CONFIRMED` on the tail; no diagnostic |
| Sole wrong password, store/copy, CRC at 200 MiB | Walk to the CRC; `EncryptionError` at open |
| Correct password, store/copy, CRC at 200 MiB, `read(1)` then close | No diagnostic (anchor confirmed) |
| Sole wrong password, store/copy, no CRC at all | Accepted at open; surfaces on the caller's read; `ENCRYPTED_MEMBER_UNVERIFIED` on an abandoned partial read |
| Store/copy, no CRC, two candidates, AES tail padding under 4 bytes or not zero | First candidate; `DIGEST_UNVERIFIABLE`; confirmation ≤ budget |
| No integrity anchor, several candidates, zero AES tail padding of 4 bytes or more | The candidate whose tail is zero is chosen; `DIGEST_UNVERIFIABLE` still emitted |
| AES tail padding of 4 to 15 bytes, all zero for one candidate | `CONFIRMED` with no folder decode |
| AES tail padding non-zero for every candidate | No candidate dropped; the ladder goes on to the anchor |
| AES tail padding under 4 bytes, or a pack stream that is not a whole number of blocks | Check skipped; the ladder starts at the anchor |
| AES coder declares more output than its pack stream holds | `CorruptionError` before any candidate, not a wrong password |
| Ambiguous candidates, store/copy folder, only CRC at folder end | Unbounded pass; the candidate matching the CRC wins |
| AES → Delta → Copy or AES → BCJ → Copy | Treated as non-rejecting (the filter does not reject random input) |
| Rejecting chain, packed input past 1 MiB before the prefix is decoded | Input capped at `PASSWORD_CONFIRM_MAX_INPUT_BYTES`; running out of it is `INCONCLUSIVE`, not a rejection |
| Solid folder, first member 4 KiB, folder 200 MiB | Confirmation decodes the first member only |
| Folder carrying both a folder digest and per-member CRCs | Anchors on the earliest member CRC, not the folder digest |
| LZMA2 decoded before AES, member CRC past the prefix, candidates `wrong` then `right` | Non-rejecting chain: the CRC is walked, `wrong` is rejected, `right` is used |

### Requirement: Stream solid folders with bounded memory

The system SHALL implement `stream_members()` as a pull stream: each folder is
decoded once, members are yielded in archive order as bytes become available, and
peak memory is bounded by decoder working set plus in-flight output. The reader
MUST NOT buffer an entire solid folder in memory or keep a growing decompressed
cache until close.

#### Scenario: streaming and random access matrix

| Case | Expected |
| --- | --- |
| `stream_members()` over a solid 7z | Each folder decodes once; peak memory is not proportional to folder size |

### Requirement: Keep the last folder's decoder between opens

When a member stream from random `open()` or `read()` closes, the reader SHALL keep the
folder's decoder at the position it reached, and a later `open()` of a member in that
folder at or after the position SHALL go on from it. Any other `open()` decodes the
folder from its start. The bytes, errors and verification levels of each member SHALL be
those of a decode from the folder's start.

The reader SHALL keep at most one decoder, only while a member starts at or after its
position, and SHALL close it before it starts another folder decode and when it closes.
A decoder whose read raised, or met the end of its data, SHALL NOT be kept. Nor SHALL
one opened under `seekable_members=True`, for listing work, or in a folder whose digest
spans members or whose password no checksum has confirmed. Under `concurrent_operations`
an `open()` that finds the decoder taken SHALL decode from the folder's start and not
wait, and the kept decoder MAY exist beside one decoder for each stream still open.

#### Scenario: kept decoder matrix

| Case | Expected |
| --- | --- |
| Members of a solid folder read in order, each by its own `read()`; some skipped or half read | The folder is decoded once |
| A member read twice, or one before the last read | The folder is decoded again from its start |
| A pass, or an `open()` in another folder, after a read | The kept decoder is closed first |
| A read raises on damage, then a member further on is opened | Decoded from the folder's start; the same outcome as with no earlier read |
| The last member read to its end; a folder of one member | No decoder is kept |
| `seekable_members=True` | Every `open()` decodes its folder afresh |

### Requirement: A 7z folder is decoded at most once for its link targets

A 7z symlink's target is stored as the member's data, often in the middle of a solid
folder. This refines the folder-decode budget of "Stream solid folders with bounded
memory" for link targets. For its link targets, a 7z folder SHALL be decoded at most once
per reader, and not past the end of its last link member. The one exception is each pass
the caller abandons before the folder's last link, as the abandoned-pass bullet says. The
consumer's own reads are covered by the bullets below.

- Random-access listing (`members()`, `members_report()`) SHALL decode no more of the
  folder for link targets than the end of its last link member.
- A `stream_members()` pass, in either access mode, SHALL read link targets through its
  own folder decode, and a pass that reaches its end SHALL leave every link target it
  read set on the members it yielded. Per folder,
  the pass SHALL decode from the start to the later of the end of the consumer's reads and
  the end of the last link member it reads, and SHALL decode nothing more at EOF. This
  holds when the consumer reads no data, when a link is the last member with data in its
  folder, and when a link is alone in its folder.
- A pass the caller abandons SHALL keep the link bytes it has read and SHALL NOT set
  their targets. A later listing or pass SHALL resolve those links from the kept bytes
  and SHALL decode the folder only for the links the abandoned pass did not reach. A solid
  decode cannot resume, so when such a link exists the folder is decoded again from its
  start to the last of those links. The cost is per pass, not per reader: each abandoned
  pass that reaches a link no earlier pass reached pays that folder's prefix again, so
  the folder can be decoded once per such pass. A pass abandoned after the folder's last
  link costs nothing more.
- Which links a pass reads when the caller's selector excludes them is set by
  `archive-reading`, "Bounded-memory sequential streaming via stream_members".
- With `read_link_targets=False`, listing and a pass advancing SHALL decode nothing for
  link targets. `extract_all` still reads the targets of the links it accepts. It always
  drives a pass, in both access modes, so it SHALL read them through that pass's own
  folder decoder, within the streaming bullet's bound, counting only accepted links.
  `open()` following a link is an ordinary member read, which MAY re-decode from the folder
  start as "Stream solid folders with bounded memory" allows.

#### Scenario: 7z link-target decode matrix

| Case | Expected |
| --- | --- |
| `members()` on a solid 7z with links before, between and after its file members | Decoded bytes equal each folder's last-link end offset, not the sum of every link's end offset |
| Streaming pass over the same 7z, reading every stream | Every link target resolved; decoded bytes equal the folder sizes, each folder decoded once |
| Streaming pass over the same 7z, reading no stream | Every link target resolved; decoded bytes equal each folder's last-link end offset |
| Random-access pass over the same 7z, no `members()` call, reading every stream or none | As the two streaming rows: every link target resolved on the yielded members, same decoded bytes |
| Random-access pass over the same 7z reading no stream, abandoned after the last link, then `members()` | Every link target resolved; decoded bytes equal the folder's last-link end offset, nothing decoded by `members()` |
| Random-access pass over the same 7z, abandoned after the second of three links, then `members()` | Every link target resolved; decoded bytes equal the second link's end offset plus the last link's end offset |
| Non-solid 7z (`-ms=off`) with links | Each link's own folder decoded once, in both modes |
| `read_link_targets=False`, `members()` then a pass reading no stream | No bytes decoded for link targets |
| `read_link_targets=False`, `extract_all()` accepting every member, either mode | Each folder decoded once; accepted links resolved; no second decode for their targets |

### Requirement: Open a 7z whose start header is zero, as 7-Zip does

When bytes 8 to 31 of the start header are all zero, as an interrupted 7-Zip write
leaves them, the reader SHALL look for the end header where 7-Zip does (in the source's
last 512 bytes, running to its end), in the default mode, and open the archive from it.
It SHALL emit `ARCHIVE_STRUCTURE_INCONSISTENT` once at open, with
`structure="start_header"` and the offset of the end header used; the pass SHALL raise
nothing. When no end header is found there, and for any other start header that fails
its CRC, the open SHALL raise `CorruptionError` with salvage off.

#### Scenario: zeroed start header

| Case | Expected |
| --- | --- |
| 7-Zip archive with bytes 8–31 zeroed | Every member lists and reads; one `ARCHIVE_STRUCTURE_INCONSISTENT` |
| The same, a plain end header that starts before the last 512 bytes | `CorruptionError`, as 7-Zip refuses it |
| The same, one byte appended | `CorruptionError` |
| Zeroed, under `DiagnosticPolicy.STRICT` | `DiagnosticRaisedError` at open |
| Only the start header's CRC field damaged, salvage off | `CorruptionError`, as 7-Zip |

### Requirement: Salvage mode reads a 7z the default refuses at open

In salvage mode, when the default open fails on damage, the reader SHALL look for an end
header it can use: one that a repair of the start header leads to, one that fails its
CRC and still parses, one found in the source's tail, or the packed copy 7-Zip writes in
front of it. Every member of an end header it uses SHALL be listed by name, with
`MEMBER_FOUND_BY_SCAN` (`method="header_repair"` when the start header led to it, else
`"header_search"`; `offset` that of the end header; `confirmed=True` and nothing
`unchecked` when a CRC-32 or the archive's own layout confirms it, else
`unchecked=("position",)`), and be read and checked as in any 7z.

With no usable end header, each packed stream found that starts with an LZMA2 dictionary
reset, and an LZMA1 stream where the first one must be, SHALL be one member
`__salvaged__/7z-stream-NNNN.bin`, numbered from `0001` in archive order, with
`MEMBER_NAME_UNKNOWN` (`method="content"`; `unchecked` holds `"name"`, `"filters"` and,
when `size` is `None`, `"size"`). It SHALL have no times or attributes, and be
`UNLOCKED`. A cut stream SHALL be listed with `size=None`; its read SHALL deliver every
byte that decodes, then raise `TruncatedError`.

The pass SHALL end in the error the default raises at open, whose message SHALL say what
salvage did.

#### Scenario: 7z salvage

| Case, salvage on | Expected |
| --- | --- |
| One byte of the start header damaged | Every member, `confirmed=True`; `CorruptionError` at the end |
| The end header's 36 bytes cut or damaged, its packed copy intact | Every member by name; no content member |
| Non-solid LZMA2, cut at 50 % | One content member per file before the cut, byte-exact, the last with `size=None`; `TruncatedError` at the end |
| Solid LZMA2, cut at 50 % | One content member that holds the files before the cut, in order |
| AES-encrypted folders, cut | No member; one `ARCHIVE_REGION_SKIPPED` |
| Two start-header fields damaged, `max_search_bytes=0` | No member; the error names the limit |

### Requirement: Salvage mode reads a 7z whose start is lost

When the format came from `format=` or the source's name and no signature is found, the
reader in salvage mode SHALL use a start header that still passes its CRC, or else look
for an end header in the source's tail, and SHALL correct every stored offset by the
place that end header itself gives. The files of a folder with a packed stream that
starts in the lost bytes SHALL NOT be listed, and the error SHALL say how many there
are. With no usable end header, the LZMA2 streams found from offset 0 on SHALL be
content members. When nothing is found, the open SHALL raise.

#### Scenario: 7z lost start

| Case, salvage on | Expected |
| --- | --- |
| Non-solid 7z, first 4 KiB deleted, named `.7z` | The files of the folders after the lost bytes, by name; `ARCHIVE_REGION_SKIPPED` from 0 |
| The same named `.bin`, no `format=` | `FormatDetectionError` |
| Solid 7z, first 4 KiB deleted | No file with data; the error counts those left out |
| First 32 bytes zeroed | Every member |
| The end header lost too | One content member per stream that starts after the lost bytes |
| A text file named `.7z` | `CorruptionError` at open |
