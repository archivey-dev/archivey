# Compressed Streams

## Purpose

Compressed streams are the shared pull-stream layer that turns compressed or
encrypted bytes into decompressed bytes. Format parsers compose this layer rather
than calling codec libraries directly, so codecs, AES decryption, exception
translation, dependency checks, digest verification, diagnostics, and compressed
byte accounting are implemented once.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-data-model` | `CompressionMethod`, member hashes, and standalone raw-stream formats |
| `seekable-decompressor-streams` | Seekable/indexed behavior when seekability is requested |
| `error-handling` | Typed exception hierarchy and cause preservation |
| `diagnostics` | Digest, rewind, and seek-index diagnostic policy/retention |
| `backend-registry` | Codec availability and install hints for format support |

## Requirements

### Requirement: Format parsers use the shared decompressor-stream layer

The system SHALL expose codec decompression through one pull-based
`open_stream(...)`-style API returning `BinaryIO`/`ArchiveStream`. Single-file
compressors, native 7z, and future native ZIP SHALL compose shared stream
backends and MUST NOT directly import or drive codec libraries such as `pyppmd`,
`inflate64`, raw `lzma` filters, or the crypto backend.

#### Scenario: shared pipeline matrix

| Case | Expected |
| --- | --- |
| Native 7z decodes Delta + LZMA2 | Builds pipeline from shared stream backends |
| 7z and future ZIP need Deflate64 | Both use the same `inflate64`-backed stream backend |

### Requirement: open_stream is forward-only unless seekability is requested

The single-stream API SHALL default to a forward-only stream and accept
`seekable: bool = False`. Without `seekable=True`, the stream reports
`seekable() is False`, `seek()` raises `io.UnsupportedOperation`, `tell()` works,
and no seek index or accelerator is instantiated. With `seekable=True`, the
`seekable-decompressor-streams` contract SHALL apply. Concurrency is not a
parameter because the API returns one stream.

#### Scenario: seekability matrix

| Case | Expected |
| --- | --- |
| Open compressed source without `seekable=True` | Reads forward; `seekable()` false; `seek()` unsupported; no index |
| Open same source with `seekable=True` | Seekable behavior follows `seekable-decompressor-streams` |

### Requirement: open_stream peels the compression layer of a compressed tar

When `open_stream` is given a compressed tar — any `(TAR, <codec>)` pair whose codec is
not `UNCOMPRESSED`, such as `TAR_GZ`, `TAR_XZ` or `(TAR, LZIP)` — it SHALL open that
codec's stream and return the decompressed tar bytes, the same bytes the raw-stream
format of the same codec returns (`format="gz"` for a `.tar.gz`). This SHALL hold
whether auto-detection (`format=None`) found the pair or the caller passed it as
`format=`: how the format was chosen does not change what the file is. The codec SHALL
be the pair's stream half, the one the detector built the pair from, read through one
shared rule rather than a second table. This is what `gzip.open` does for a `.tar.gz`,
and the migration guide offers `open_stream` as its replacement.

Any other container — ZIP, 7z, RAR, ISO, DMG, or an uncompressed tar — has no
compression layer to remove. Detecting one SHALL raise `FormatDetectionError`; passing
one as `format=` SHALL raise `ArchiveyUsageError` (`backend-registry`). A directory path
is refused as `ArchiveyUsageError` before detection runs, and so is
`format=ArchiveFormat.DIRECTORY`.

#### Scenario: compressed tar through open_stream

| Case | Expected |
| --- | --- |
| `open_stream("a.tar.gz")` | Returns the tar bytes; equal to `open_stream("a.tar.gz", format="gz").read()` |
| `open_stream("a.tar.gz", format=ArchiveFormat.TAR_GZ)` or `format="tar.gz"` | The same tar bytes |
| `open_archive(open_stream(p, seekable=True))` for every compressed-tar corpus fixture | Same members (every compared field) and data as `open_archive(p)`; `format` is `TAR` |
| `open_archive(open_stream(p), pipe=True)` | Same `stream_members()` pass as `open_archive(p, streaming=True)` |
| `open_stream("a.tar")`, `open_stream("a.zip")` | `FormatDetectionError` |
| `open_stream(p, format=ArchiveFormat.TAR)`, `format=ArchiveFormat.ZIP` | `ArchiveyUsageError` |

### Requirement: One StreamCodec descriptor describes each codec

The system SHALL register each single-stream codec through one descriptor
containing its open function, exception translator, exact magic signatures,
optional content probe, file extensions, metadata extractor, and optional
dependency requirement (package/extra/tool, install hint, unlocked capability).
A codec SHALL be recognized by exact magic or content probe; there is no separate
weak-magic flag. Descriptor construction MUST NOT eagerly import optional codec
libraries.

A content probe SHALL receive the peeked prefix and MAY additionally receive the
**length of the source** when the caller knows it. The length is an optional input,
not a required one: a probe that does not need it SHALL be unaffected, and a probe that
uses it SHALL behave as before when it is absent — an unknown length means "cannot apply
the check", never "reject".

Two uses follow from those two inputs together, and neither requires a new one:

- **Framing.** A probe MAY test a declared framing length against the bytes the source can
  actually hold (see `format-detection`). Brotli tests a declared meta-block length against
  the source. **LZMA Alone** tests the weaker version of the same invariant: its 13-byte
  header is followed by range-coder payload, so a source no longer than the header cannot
  be an Alone stream — which was the whole of its measured real-world false-positive set,
  4 files in 40 000, each exactly 13 bytes.
- **Completeness.** When `source_length` does not exceed the prefix the probe was handed,
  the probe holds the whole source, and a decode that still wants more input after a
  **declared bounded output drain** SHALL be a rejection (see `format-detection`). This is
  available to every probe without any interface change, and it is why the sentence above
  no longer names zlib as a probe that has no use for the length: completeness applies to
  every probe that decodes.

A probe MUST NOT use the source length to read beyond the prefix it was given, **except**
through a bounded read facility the caller supplies explicitly for that purpose. Where such
a facility exists, it SHALL be optional, absent by default, and bounded in both offset
range (forward-only ceiling today: 1 MiB) and number of links walked; a probe that does not
take it SHALL behave exactly as it does today. This exception exists for the self-describing
block chain in `format-detection`, whose successor offsets frequently sit past a 4 KiB
prefix, and for the decode up to the first compressed block of that chain (within the
same 1 MiB reach). It does not license open-ended reading. A probe that decodes past its
sample SHALL first ask a second optional facility, `charge_decode(n)`, which the detector
backs with its decode allowance; when the answer is no, the probe keeps the verdict it
has.

Registering a standalone codec descriptor SHALL make detection, the single-file
reader, and availability reporting work without edits elsewhere.

#### Scenario: descriptor matrix

| Case | Expected |
| --- | --- |
| New standalone codec descriptor is registered | `detect_format()`, `SingleFileBackend`, and availability reporting pick it up |
| Import `archivey` with no optional codec packages | No third-party codec import and no `ImportError` |
| Probe that ignores the source length | Same verdict with the length supplied or omitted |
| Probe that uses it, length known | May reject a prefix whose declared framing exceeds the source |
| Probe that uses it, length unknown (non-seekable source longer than the peek) | Falls back to the prefix-only verdict; MUST NOT reject on that basis |
| LZMA Alone probe, known length ≤ 13 | Reject — a source that is only the header carries no range-coder payload |
| LZMA Alone probe, length unknown | Today's prefix-only verdict |
| Any probe, `source_length <= len(prefix)`, decode wants more input within the output drain | Reject — the whole source is visible and the stream does not terminate |
| Any probe, `source_length <= len(prefix)`, decode completes within the output drain | Accept |
| Probe offered no bounded read facility | Behaves exactly as today; prefix is its whole world |
| Probe given one, reads past the prefix within its bound | Permitted, for the block-chain walk and the Brotli decode to its first compressed block only |
| Probe given one, attempts an unbounded or unlimited-count read | Not permitted |

### Requirement: Each supported codec has a default backend

The system SHALL decompress supported codecs through these default backends:

| Codec | Default backend | Availability |
| --- | --- | --- |
| gzip | stdlib `gzip` | core |
| bzip2 | stdlib `bz2` | core |
| xz | native xz stream over stdlib `lzma` | core |
| LZMA Alone | stdlib `lzma` `FORMAT_ALONE` | core |
| LZMA1 / LZMA2 raw | stdlib `lzma` `FORMAT_RAW` | core |
| Delta, BCJ x86/ARM/ARMT/PPC/SPARC/IA64 | `lzma` raw filters | core |
| raw Deflate | stdlib `zlib` (`-15`) | core |
| Copy/STORED | pass-through | core |
| zstd | stdlib `compression.zstd` (3.14+) / `backports.zstd` (<3.14) | optional `[recommended]` before 3.14; core on 3.14+ |
| lz4 | `lz4` | optional `[recommended]` |
| Brotli | `brotli` | optional `[recommended]` |
| unix-compress `.Z` | native LZW `DecompressorStream` | core |
| PPMd var.H | `pyppmd` | optional `[recommended]` |
| Deflate64 | `inflate64` | optional `[recommended]` |
| AES-256 decrypt stage | wrapped crypto backend | optional `[recommended]` |

LZMA Alone SHALL be a distinct stream-codec descriptor from raw LZMA1/LZMA2
(`FORMAT_RAW` + properties). Alone is standalone (`StreamFormat.LZMA_ALONE`);
raw LZMA1/LZMA2 remain container-only.

#### Scenario: backend matrix

| Case | Expected |
| --- | --- |
| Default gzip stream | stdlib `gzip` |
| Default zstd on Python 3.14+ | stdlib `compression.zstd` |
| Default zstd on Python 3.11-3.13 with `backports.zstd` | `backports.zstd` using the same API |
| Standalone `.lzma` / Alone stream | `lzma` in `FORMAT_ALONE` mode |
| 7z folder LZMA2 raw stream | `lzma` in `FORMAT_RAW` mode |
| Default unix-compress `.Z` stream | native LZW stream; no `uncompresspy` import |
| Core-only install opens `.Z` | Succeeds without optional extras |

### Requirement: AES decryption is one wrapped pipeline stage

Core SHALL use `cryptography` from `[recommended]` only through an internal wrapper.
In core, AES decryption SHALL be a stream stage composed before decompression, such
as AES then LZMA2 for an encrypted 7z folder. Core format parsers MUST use the wrapper
instead of importing `cryptography` directly. A reader ported onto public names (one
that leaves core in the plugin split) cannot reach the wrapper: it SHALL check for the
package with `ReaderContext.require_library("cryptography", purpose=...)` and then
import it itself (plugin-platform ruling R29).

#### Scenario: crypto matrix

| Case | Expected |
| --- | --- |
| AES-encrypted 7z folder over LZMA2 with `cryptography` installed | Pipeline applies AES decrypt stage, then LZMA2 |
| Any core format parser needs AES | Uses internal crypto abstraction |
| A reader on public names needs AES | Calls `require_library("cryptography", ...)`, then imports `cryptography` itself |

### Requirement: Missing optional backends raise PackageNotInstalledError

The system SHALL raise `PackageNotInstalledError`, naming the missing package,
extra, or tool, when the selected codec/decrypt backend requires an unavailable
optional component.

#### Scenario: missing backend matrix

| Case | Expected |
| --- | --- |
| PPMd stream without `pyppmd` | `PackageNotInstalledError` naming `pyppmd` |
| AES stream without `cryptography` | `PackageNotInstalledError` naming the crypto backend |

### Requirement: Returned streams translate decompression errors

The system SHALL wrap backend streams so decompression failures surface as
Archivey exceptions: corrupt data as `CorruptionError`, unexpected end-of-input
as `TruncatedError`, and source seek requirements as the documented non-seekable
error. No raw backend exception SHALL escape. For zstd specifically,
`compression.zstd.ZstdError` SHALL map to `CorruptionError`, and its truncation
`EOFError` SHALL map to `TruncatedError`, except for a declared window the decoder
refuses: a window over `DecoderLimits.max_decoder_memory` SHALL raise
`ResourceLimitError`, and a window over libzstd's own ceiling, which no cap lifts, SHALL
raise `UnsupportedFeatureError`.

A liblzma failure that is not damage SHALL NOT surface as `CorruptionError`: a filter,
filter option or integrity check liblzma cannot decode SHALL raise
`UnsupportedFeatureError`, and a decoder memory cap refusing a declared dictionary
SHALL raise `ResourceLimitError`. These are not `ReadError`s, so a listing that meets
one fails rather than publishing the members before it as an incomplete report.

A source that ends before its first complete header is end-of-input too. For the
native xz, lzip and unix-compress decoders, a source that is empty, or holds only a
prefix of the format's magic bytes, SHALL raise `TruncatedError`; a short source whose
bytes cannot begin that format SHALL raise `CorruptionError`. Neither SHALL decode as a
valid empty stream.

#### Scenario: decompression error matrix

| Case | Expected |
| --- | --- |
| Corrupt compressed stream is read | `CorruptionError` with backend exception as `__cause__` |
| Compressed stream ends mid-data | `TruncatedError` |
| Zstd stream ends before end-of-frame marker | `TruncatedError`, not a silent short read |
| Zstd checksum frame is corrupted | `CorruptionError` with backend `ZstdError` as `__cause__` |
| Empty source, or only a prefix of the magic, to xz / lzip / unix-compress | `TruncatedError` |
| Source shorter than a header whose bytes are not the format's magic (xz / lzip / unix-compress) | `CorruptionError`, never `b""` |
| xz block header (valid CRC) names a filter liblzma does not know | `UnsupportedFeatureError`, not `CorruptionError` |
| xz / LZMA stream declares a dictionary above `DecoderLimits.max_decoder_memory` | `ResourceLimitError` |
| zstd frame declares a window above `DecoderLimits.max_decoder_memory` | `ResourceLimitError` |
| zstd frame declares a window above libzstd's ceiling (2^31 on a 64-bit build) | `UnsupportedFeatureError`, naming no cap to raise |

### Requirement: Content faults raise from read, never from close

This requirement scopes to the streams this layer owns: `DecompressorStream`
(and every codec `Decoder` behind it) and `VerifyingStream` / the fused
`MemberVerifier`. Other backends (the rapidgzip accelerator and its
its end checks, and any third-party wrapper) are **out of scope**
here; they already surface content faults from `read` rather than `close`, and
retargeting them is deferred (see the rapidgzip follow-up). The wording below is
a standing rule for the in-scope streams, not a claim that every stream type in
the library has been audited to it. The one exception is the paragraph on accelerated
decoders and its three `Accelerated decoder` matrix rows, which are deliberately
normative for the rapidgzip decoder process, which decodes the DEFLATE family and bzip2.

Decode and verify streams SHALL raise content `TruncatedError` and
`CorruptionError` from `read` / `readall` (and from size/seek paths that would
otherwise report a false clean completion). `close()` MUST NOT raise those
content faults. `close()` MAY still propagate teardown failures (`OSError`,
translated inner-close errors).

Public bounded `read(n)` for `n ≥ 1` on `ArchiveStream` and
`VerifyingStream` / `MemberVerifier` SHALL be **full-count**: return exactly `n`
bytes unless a terminal boundary is reached (clean EOF, truncation-shaped short,
or a raised content error). Implementations SHALL issue one `inner.read(n)` and
forward a short non-empty return as terminal — they SHALL NOT retry it, which would
pull a decoder's deferred truncation into the call. The `n`-or-terminal guarantee
therefore rests on inners being fill-or-EOF (`DecompressorStream`, `ZipExtFile`,
`BytesIO`); an inner that may short mid-stream SHALL be read through a full-count
reader in front (at the source boundary, the `ArchiveSource`) rather than a gather loop
at the public surface. `read(0)` is a no-op, never EOF: it SHALL return `b""` (and
`readinto` of an empty buffer `0`) without opening the member or reading the source, and
SHALL NOT raise a content error, a waiting one or a kept verdict; the next read that
asks for bytes raises it. A closed stream still refuses it with `ValueError`, and a
stream that `verify()` consumed, or whose `stream_members()` pass moved on, with
`ArchiveyUsageError`.

`VerifyingStream` / fused `MemberVerifier` SHALL verify digests (CRC and other
expected hashes) when a read **reaches the member's end**:

- **Size-declared** (`expected_size` set): the read that consumes the declared
  size is a verifying event (checksum and over-run). On digest mismatch or
  over-run it SHALL raise `CorruptionError` and return **no bytes** for that call
  (withhold the final chunk). When the data past the declared size fails to
  decode, that read SHALL raise the decoder's error as the verdict and return no
  bytes, even when the declared bytes match their checksum; the translator above
  the verifier types it as `CorruptionError`. On truncation-shaped EOF before the
  declared size, the first read that asks past available output returns the
  remaining prefix (short return); the next empty `read` raises `TruncatedError`.
- **Size-unknown**: every data chunk MAY be returned first; `CorruptionError`
  SHALL raise on the read that observes end-of-stream (typically the terminal
  empty `read`) — no mandatory one-chunk delayed-release lookahead.

On `readall` / `read(-1)`, the complete-stream read SHALL include the EOF verdict
and SHALL raise `CorruptionError` on mismatch (and `TruncatedError` on hash-less
short) so `read(); close()` cannot silently accept bad content. `finish_on_close`
SHALL close the inner and MUST NOT introduce a first content `TruncatedError` /
`CorruptionError` solely because the caller is closing.

The digests SHALL cover the bytes from position 0 to the hashing frontier: the end of
the reads that ran contiguously from position 0. A seek SHALL pause them only when a
read then skips bytes the digests have not seen, and SHALL never lose them for good:

- A seek to or behind the frontier SHALL keep the digests; later reads hash only
  the bytes past the frontier.
- A forward seek past the frontier whose inner stream would decode the skipped
  bytes anyway (its `nearest_resume_offset` for the target, asked as for a seek, is
  at or before the frontier) SHALL keep them: the next read SHALL read those bytes
  through the digests before its own. The seek itself SHALL decode nothing, so a
  later seek replaces its target and a stream closed with no read decodes nothing.
  A decode error in those bytes raises from that read, as it would after an inner
  whose own seek is lazy (the unrar pipe).
- A seek to or past the declared size SHALL keep the digests: concluding reads the
  skipped gap through them (below), so the seek itself reads nothing.
- A seek past the frontier that the inner can jump (a seek index, an accelerator, a
  stored or decrypt-only member, or an inner that cannot say) SHALL pause the
  digests once a read starts past the frontier: that read SHALL NOT move the
  frontier, and the length checks still run on it. A seek back to the frontier or
  behind it, then reads on to the end, SHALL complete the digests and check them; the
  read that brings the frontier to the end gives the digest verdict, and on a
  mismatch SHALL raise and withhold its bytes as a first reaching read does. This
  holds whether or not an earlier read already reached the end and gave the length
  verdict. A seek back to the frontier before any skipping read skips nothing.

The digests SHALL cover the first pass over each byte: bytes read again after a seek
back are not hashed again, so a re-decode that returns different bytes there (a crafted
seek index) is not caught by the digest.

A seek to position 0 SHALL re-arm every check: the digests start again and the read
frontier is cleared, so a read from position 0 to the end after any seeks is verified as
a first read is, for every format. Length / truncation / over-run checks SHALL remain
active and SHALL key off bytes actually read (not a seek-updated logical position
alone). When a seek jumps the logical position to/past the declared size without reading
the intervening bytes, concluding SHALL read that skipped gap (bounded by the declared
size, through the digests when the hashing frontier sits at its start) **and probe one
byte past the declared size**, reproducing the same length + over-run verdict a
sequential reaching read runs, rather than returning `b""` blind. So a past-EOF
`seek(declared_size)` on a **truncated** member MUST NOT silence `TruncatedError`, and
on an **over-long** member (one that decodes past its declared size) MUST NOT silence
`CorruptionError`.
Symmetrically, the same jump on a **complete** member MUST NOT fabricate either fault: a
seek to/past the declared size followed by `read` returns `b""` (standard `BinaryIO`
past-EOF semantics), and the `seek(member.size); read(1)` completeness idiom works. A
member already read to its declared size is length-verified, so a later seek past the
end concludes with no extra reads, unless a seek to 0 has re-armed the checks since.

Deliberate partial read then close before clean EOF remains quiet for
digest/length verification (abandon before verdict), modulo the length checks
that only fire when a read reaches EOF / asks past available.

On the complete-stream (`readall` / `read(-1)`) path the verifier SHALL drain
the inner to genuine EOF (`inner.read` returning `b""`) in **bounded** steps.
It MUST NOT assume a single `inner.read` returns the whole body: `inner` is an
arbitrary `BinaryIO` and MAY return fewer bytes than requested without being at
EOF (a short read). A single `inner.read(remaining)` therefore under-returns on
any short-reading inner and skips the EOF verdict — the drain loop fixes both.
When a decompressed size is declared, each step SHALL stay capped by the
remaining declared byte count so a corrupt/adversarial **over-long** stream is
stopped at the declared size (raising `CorruptionError`) and never slurped
unbounded into memory. This is why the sized path MUST NOT delegate to
`inner.read(-1)`; the size cap is a decompression-bomb bound, and the code
carrying it SHALL say so inline. The unsized path (no declared size, no cap)
MAY delegate to `inner.read(-1)` and then run the EOF verdict.

Once the public `ArchiveStream` has raised a content verdict (`CorruptionError` or
`TruncatedError`, or an error raised from one, such as ZipCrypto's password-or-damage
`EncryptionError`), every later `read` / `readinto` that asks for bytes SHALL raise that
verdict again until the caller seeks: an error of the same type and arguments, whose
`__cause__` shows where it was first raised as text, rather than a traceback that grows
per call. The raise SHALL NOT be the instance the stream keeps, and the stream SHALL NOT
keep a traceback: a kept traceback holds the stream's frames, a cycle that keeps the
stream and its decoder (a leased decoder process among them) alive until the garbage
collector runs. The one exception is an error whose type the stream cannot copy: it is
raised again as itself, and that stream waits for the collector. A seek SHALL succeed
and restart the decode, so the prefix reads again, as a truncated `DecompressorStream`
does; the read that then reaches the end SHALL raise the verdict again and return no
bytes, whether or not a seek forfeited the digest check (a seek to 0 re-arms it, and the
damage found again raises the first verdict again). A read reaches the end when it
returns short or empty, is `read(-1)`, or leaves the stream at or past the member's
declared size; a full-length `read(member.size)` after `seek(0)` is one. A caller who
catches the verdict and seeks back SHALL NOT read the damaged member as complete, clean
data. `tell()`, `seekable()` and `close()` are not gated by the verdict, and `close()`
still does not raise it. After a read that raised a content verdict, and until a seek,
`tell()` SHALL be the position the caller's received bytes reach, on every stream: a
read that raised returned nothing, so bytes it took from the inner and withheld do not
count, and a `seek(offset, SEEK_CUR)` counts from that position. Opening the member
again gives a fresh stream.

An accelerated decoder (the rapidgzip decoder process, for the DEFLATE family and bzip2)
SHALL leave `tell()` at the bytes the caller received after a read that raised,
by moving the decoder back to where that read started. When it cannot, its position
matches no byte the caller received, and the stream SHALL be given up rather than read
on from past a gap. That is the case when the caller's own source raised during a read or
a seek (the decoder took the fault for the end of its input), or when a read raised and
the decoder could not be moved back. The call that met the fault SHALL raise it: the
source's error, or the read's own. From then on, for the life of the stream, every
`read`, `readinto`, `seek` and `tell()` that reaches the decoder SHALL raise `ReadError`
with a message naming the cause. This narrows the paragraph above: after a verdict on a
given-up stream, a seek raises `ReadError` instead of restarting the decode, and
`tell()` raises too. `close()` SHALL still succeed. Opening the member again gives a
fresh stream.

#### Scenario: close vs read matrix

| Case | Expected |
| --- | --- |
| Truncated `DecompressorStream`; catch on empty `read`; then `close()` | `close()` succeeds |
| Truncated gzip stdlib path; error already observed on `read`; then `close()` | `close()` succeeds |
| Size-declared digest/CRC mismatch; `read(expected_size)` or chunk reaching size | Raises `CorruptionError`; that call returns no bytes (withholds) |
| Size-unknown digest/CRC mismatch; chunked `read(n)` | All content bytes delivered; terminal empty `read` raises `CorruptionError`; `close()` quiet |
| Digest/CRC mismatch; `read()` / `read(-1)` | Raises `CorruptionError` (complete-stream verdict); `close()` alone does not raise the digest fault |
| `read(); close()` with bad CRC | `read()` raises — must not succeed quietly |
| Hash-less short member; `read(-1)` | Raises `TruncatedError` |
| Hash-less short; chunked until empty | Available prefix delivered; terminal empty `read` raises `TruncatedError` |
| Exact-available `read(k)` then `close` (k == decompressed length < declared) | Quiet — did not ask past available |
| `read(-1)` over a short-reading inner (returns `< n`, not EOF) | Full body gathered via bounded drain; EOF verdict fires in that call |
| Bounded `read(n)` over a short-reading inner | Full-count: returns `n` or short only at terminal boundary |
| `read(-1)` over an over-long inner with a declared size | Stopped at the declared size; `CorruptionError`; inner not read unbounded past the cap |
| Seek off frontier then short of declared size | `TruncatedError` still raises on completing/empty read |
| Backward seek, then a read to the end over a digest mismatch | Checksum kept (bytes before the frontier not hashed twice); `CorruptionError` |
| Forward seek on a decompressing member (resume point at or before the frontier), then a read to the end over a digest mismatch | Gap read through the digests by the next read, not the seek; `CorruptionError` |
| Forward seek that jumps (stored member, seek index), then a read | Checksum paused by that read; length checks still run |
| Jump, a read past it (even to the end), then a seek back to the frontier and a read to the end over a digest mismatch | Checksum completed by the reads after the seek back; `CorruptionError` from the read that reaches the end, bytes withheld |
| Forward jump undone by a seek back to the frontier before any read | Checksum kept |
| Any seeks, then `seek(0)` and a read to the end over a digest mismatch | Checksum re-armed by the seek to 0; `CorruptionError` |
| Seek to/past declared size on a **complete** member, then `read` (incl. `seek(size); read(1)`) | Returns `b""`; no fabricated `TruncatedError`; the gap read checks the digest |
| Seek to/past declared size over a digest mismatch, then `read` | Concluding hashes the skipped gap; `CorruptionError` |
| Seek to/past declared size on a **truncated** member, then `read` | Concluding reads the skipped gap; `TruncatedError` with the true recoverable length |
| Seek to/past declared size on an **over-long** member, then `read` | Concluding reads the gap and probes past the declared size; `CorruptionError` (over-run), not a silent `b""` |
| Declared size met; the compressed bytes after it are damaged (a ZIP DEFLATE member declared empty, body not DEFLATE) | `CorruptionError` from the probe past the declared size, not a silent end |
| Partial read then `close` before clean EOF (verify) | No digest/length verdict |
| Inner teardown fails on `close` | Teardown error may propagate |
| `ArchiveStream` raised a content verdict; caller catches it, then `read()` | Raises the verdict again (same type and arguments, first raise as its cause); no bytes returned |
| Same, then `seek(0)` and a bounded `read(n)` inside the member | Seek succeeds; the prefix bytes are returned |
| Same, then `seek(0)` and a read that reaches the end | Raises the verdict again; that call returns no bytes |
| Same, retried many times | Traceback does not grow per call |
| Same, `tell()` or `close()` | Not gated; `close()` does not raise the verdict |
| Same, then `tell()` or `seek(0, SEEK_CUR)` | The bytes the caller received; not the declared size the withheld read went past |
| Accelerated decoder; a read raises and the decoder moves back | `tell()` equals the bytes delivered; the stream stays usable |
| Accelerated decoder; a read raises and the decoder cannot be moved back | That read raises its own error; every later `read` / `readinto` / `seek` / `tell()` raises `ReadError` naming the cause; `close()` succeeds |
| Accelerated decoder; the caller's source raises during a read or a seek | That call raises the source's error; then as the row above, even if the source recovers |
| Same, then the caller drops the stream, with the garbage collector off | The stream is freed at once (unless the verdict's type cannot be copied) |

### Requirement: Decompressed output digests are verified at clean EOF

The verification stage SHALL compute available expected digest algorithms
incrementally over decompressed bytes and raise `CorruptionError` for a
computable mismatch at clean EOF. A mismatch SHALL surface from the terminal read
after all data chunks have been delivered; a bytes-returning full read raises and
returns no bytes. Partial/random-access reads SHALL NOT produce a digest verdict.

Supported computable algorithms SHALL include `crc32` (via `zlib.crc32`), the
`hashlib.algorithms_available` set, and `blake2sp` (the 8-way parallel BLAKE2s tree
hash used by RAR5), computed via an internal zero-dependency hasher. A well-formed
member carrying only a `blake2sp` digest SHALL therefore be verified, not skipped. A
zlib stream's Adler-32 trailer is checked by the decompressor, not by a verifying
stream.

When an expected digest cannot be computed because the algorithm is genuinely unknown
or a backend is missing, the system SHALL emit `DIGEST_UNVERIFIABLE` with algorithm,
non-secret reason, and member identity when available. Diagnostic policy controls
collection, logging/callback delivery, member attachment, and escalation. An xz stream
whose header names a check liblzma cannot compute SHALL likewise emit
`DIGEST_UNVERIFIABLE` and keep decoding; a stream declaring no check (ID 0) SHALL NOT.

#### Scenario: digest matrix

| Case | Expected |
| --- | --- |
| Expected `blake2sp` on a well-formed RAR5 member | Computed and verified; mismatch raises `CorruptionError` |
| Expected digest under a genuinely-unknown algorithm name | `DIGEST_UNVERIFIABLE` counted/retained/logged; bytes still returned without that check |
| Full member read reaches EOF with computable digest mismatch | `CorruptionError` naming the algorithm |
| Chunked read reaches EOF with mismatch | All valid chunks delivered; following terminal read raises |
| Caller abandons stream before clean EOF | No digest verdict or mismatch exception |
| xz stream header names check ID 2 (liblzma cannot compute it) | `DIGEST_UNVERIFIABLE`; bytes still returned unverified |
| Unverifiable digest resolves to `RAISE` | `DiagnosticRaisedError` halts open/read |

### Requirement: Public ArchiveStream exposes bounded operation diagnostics

Every public `ArchiveStream` SHALL expose an immutable `diagnostics` snapshot. A
reader-owned stream shows an operation-filtered view over the reader collector; a
standalone codec stream owns a stream-lifetime collector. Serving the view SHALL
not retain another aggregate copy of each occurrence.

#### Scenario: ArchiveStream diagnostics matrix

| Case | Expected |
| --- | --- |
| Standalone codec stream emits index/rewind diagnostic | `stream.diagnostics` exposes exact counts and bounded details without a reader |
| Reader-owned member stream emits diagnostic | Stream view and reader aggregate share one retained occurrence |

### Requirement: Read-only stream wrappers share one internal base

Read-only wrappers in this layer SHALL share an internal base for the read-only
`BinaryIO` surface (`readable`, `writable`, `write`) and canonical `readinto` /
`readall` built from each wrapper's `read`. The public codec-stream path SHALL
return an `ArchiveStream` carrying stream-level presentation metadata; internal
`backend.open()` calls MAY return raw backend streams.

The seekable decompressor path SHALL be a single concrete stream class
(`DecompressorStream`) parameterized by a `Decoder` strategy, not a per-codec
subclass hierarchy. Every codec — forward-only and segmented alike — SHALL plug in
through **one** decoder protocol, which also owns seek-index discovery:

```python
@dataclass
class DecodeOut:
    data: bytes
    points: list[SeekPoint]  # absolute; empty for forward-only codecs

class Decoder(Protocol):
    def recreate(self, point: SeekPoint, inner: BinaryIO) -> Decoder: ...
    def feed(self, chunk: bytes) -> DecodeOut: ...
    def flush(self) -> DecodeOut: ...
    @property
    def finished(self) -> bool: ...
    @property
    def pending_error(self) -> BaseException | None: ...
    def clear_pending_error(self) -> None: ...
    # Default no-op; only index-bearing codecs (xz, lzip, future BGZF) override it.
    def build_index(
        self, inner: BinaryIO, last_known: SeekPoint
    ) -> tuple[list[SeekPoint], int | None]: ...
```

The stream — not the decoder — SHALL own the buffer, position, seek-point table,
and seek algorithm; it SHALL be format-agnostic, storing whatever `SeekPoint`s a
decoder emits. The `Decoder` SHALL choose seek-point placement (member/stream start
vs. post-realignment) and MAY perform progressive index enrichment during `feed`
using the `inner` it retained from `recreate`, restoring `inner`'s position itself.
Forward-only codecs SHALL emit empty `points` and inherit the no-op `build_index`.
Deferred truncation (e.g. unix-compress leftover bits, or a zlib, gzip, raw deflate or
xz stream cut short) SHALL surface through `pending_error`. A chunked `read(n)` SHALL
return the bytes decoded before it and raise it on the next empty read; a whole-stream
`read()` SHALL raise it without returning the prefix. The stream SHALL clear the
decoder's copy via `clear_pending_error` after raising (and on seek reset), and SHALL
record the error it raised. Until a seek, every later read with no buffered bytes
SHALL raise that same error, as SHALL a `seek(0, SEEK_END)` that has no size from an
index, and the decode SHALL publish no size. A seek SHALL restart the decoder from the
nearest seek point, which reaches the same error again at the same place. Adding a
codec SHALL add a `Decoder` and MUST NOT require a new stream subclass or a
`SegmentedDecompressorStream` layer.

#### Scenario: wrapper surface matrix

| Case | Expected |
| --- | --- |
| Any read-only stream wrapper is used | Shared base supplies read-only surface and `readinto` / `readall` |
| Public codec stream is opened | Returned object is an `ArchiveStream` with stream presentation metadata |

#### Scenario: decoder composition matrix

| Case | Expected |
| --- | --- |
| Forward-only codec (zlib, brotli, ppmd, bcj, deflate64) | Implements `recreate`/`feed`/`flush`/`finished`; emits empty `points`; inherits no-op `build_index`; `pending_error` set only when the input ends incompletely |
| Segmented boundary codec (lzip, xz stream start) | `feed` emits a `SeekPoint` at the boundary with the codec's own before/after placement; stream stores it |
| Progressive enrichment (xz block index) | `feed` scans the completed stream's footer via retained `inner` and emits block `SeekPoint`s (carrying resume `state`); restores `inner` position |
| One-shot / forward walk (xz, lzip backward scan; BGZF forward walk) | `build_index` returns points + size; stream drives it demand-driven per `seekable-decompressor-streams`; a size query does not run a scan that reads the payload (the BGZF walk, `index_reads_whole_source`) |
| Deferred truncation (unix-compress leftover bits; a DEFLATE-family or xz stream cut short) | `pending_error` set after `flush`; `read(n)` raises it on the next empty read, `read()` at once |
| Stream that already raised its deferred error | Later reads with no buffered bytes, and `seek(0, SEEK_END)` without an index size, raise the same error; the decode publishes no size; a seek re-decodes from the nearest seek point |
| A new codec is added | One `Decoder` added; no new stream subclass; no `SegmentedDecompressorStream` layer |

### Requirement: Backend dispatch is separable from opening

The system SHALL allow callers to resolve a codec/configuration's open function
and matching exception translator independently of opening a stream, so detection,
TAR, and 7z folder pipelines reuse the same backend selection.

#### Scenario: backend dispatch matrix

| Case | Expected |
| --- | --- |
| Open function is requested for a codec/configuration | Function and matching exception translator are returned |

### Requirement: Decompression streams count compressed bytes consumed

The decompression layer SHALL expose a monotonically increasing count of
compressed bytes consumed from the underlying source, such as
`input_bytes_consumed`. The counter SHALL be cheap, available for non-seekable
pipes, and MUST NOT perturb bytes read or decompressed.

Archive readers SHALL surface the running total for a single outer compressed
source as `compressed_bytes_consumed`. An uncompressed container read from a
non-seekable source with no trusted size reports the bytes its source has taken from
that stream instead, the live ratio denominator (`safe-extraction`). It is `None` when
the source size is trusted (the static ratio applies) and for a directory. When
solid/streamed member streams share that outer source, the count is cumulative across
the archive.

#### Scenario: compressed-byte counter matrix

| Case | Expected |
| --- | --- |
| `.gz` read incrementally from non-seekable source | Count increases monotonically and is readable mid-stream |
| Uncompressed container from a path or a seekable stream with a cheap size, or a directory | `compressed_bytes_consumed is None` |
| Uncompressed container from a non-seekable source | `compressed_bytes_consumed` is the bytes taken from the source so far |
| Count is observed repeatedly during extraction | Decompressed output is byte-for-byte unchanged |

### Requirement: An accelerator preserves the error contract of the path it replaces

When an optional accelerator backend (today rapidgzip, including its bundled bzip2
decoder) replaces a codec's default decoder, the accelerated stream SHALL raise the same
class of translated error, on the same inputs, as the non-accelerated path. An accelerator
SHALL NOT convert a decode failure into a successful empty read.

Specifically, a decoder that ends a stream having produced no output, without consuming its
input and without reaching a valid end-of-stream marker, SHALL raise rather than report
end-of-file. Where the accelerator cannot report enough to tell that apart from a genuine
empty stream (rapidgzip's bundled bzip2 decoder cannot), the first empty read before any
output SHALL be re-decoded by the non-accelerated decoder over a fresh view of the
source, which raises or confirms the empty stream. A seek before that first read does not
bypass the check: on such a stream the accelerator clamps the seek to 0. Accelerator mode
is a performance choice and SHALL NOT be observable as a difference in whether a corrupt
source raises, with three exceptions. First, where every byte of output is covered by
checks the data itself declares, those checks give the verdict, and an accelerator MAY
differ from the standard-library decoder on a stream-boundary malformation they cannot
see: for a standalone multi-member gzip, a wrong ISIZE on a member other than the last,
when every member's CRC-32 is still checked. rapidgzip from 0.17, the floor, compares
that ISIZE and raises as the standard library does, so archivey no longer uses this
exception. Second, rapidgzip on a container member's raw DEFLATE data MAY read a second
stream as content (below). Third, in a standalone multi-member gzip, a member after the
first whose header sets a reserved `FLG` bit MAY read clean under rapidgzip, where the
standard-library decoder raises `UnsupportedFeatureError`: no writer sets those bits,
and every member's data is still checked by its CRC-32 (maintainer ruling, 2026-12-20,
on a decision card in the rapidgzip 0.17 thread, when the trailer backstop that caught
it by side effect was removed).

A container member's compressed data (a ZIP member's, a 7z coder's declared input) is
one stream of its codec and nothing else. A byte of it the codec leaves after the
stream's end, a zero byte too, and a second stream there SHALL raise `CorruptionError`,
after the output before that end has been delivered, whatever the declared size and CRC
cover, with the accelerator on or off: an accelerator that reads on past the first
stream hands the read to the standard-library decoder there, which refuses it. 7-Zip
23.01 fails such a member ("There are some data after the end of the payload data", or
"Data Error"), and the bytes may hide a second payload. The exception is a ZIP Zstd
member and a 7z Zstd or LZ4 coder, whose concatenated frames are read as one stream, as
RFC 8878 defines Zstd data as one or more frames and the LZ4 frame format lets frames be
appended: a further frame is content that counts against the declared size and CRC, and
only bytes after the last frame that start no frame SHALL raise. A codec that stops at a
declared output size (LZMA1 without an end marker, PPMd) SHALL raise the same way when
its input goes on past that size; such a cut leaves input over, so it is not a
`TruncatedError`. A standalone compressed file keeps reporting the bytes after its
streams as `ARCHIVE_TRAILING_DATA` instead.

rapidgzip on a container member's raw DEFLATE data is the second exception, to that
rule and to the parity above. rapidgzip does not report where a stream ends, and it
reads on into a second stream. When its output ends, zlib SHALL decode only the tail,
from the last point of rapidgzip's complete index before the end (or from the start
when there is none), to find a final block and any input after it. A decode from the
start would cost as much as the standard-library read that the accelerator replaces;
where the index has no point the check is that decode, and the read costs what it did
without the tail check. So when a second DEFLATE stream holds that point, the check
sees only that stream's end, and the member MAY read as both streams when its declared
size and CRC cover both. With the accelerator off it raises `CorruptionError`, and
7-Zip and Info-ZIP read the first stream and fail the CRC. No known writer makes such a
member. Where rapidgzip places its points, and so which stream holds the last one,
depends on the data, on how many threads it runs (which follows the core count) and on
the platform: on Linux and macOS a member of a few MiB had several, and on the
windows-latest CI runner a ZIP member's index held none past 0. A second stream that
does not hold it, junk, zero bytes and a cut stream keep the standard library's
verdict. zlib parses only the tail: the output before the point is rapidgzip's, checked
by the member's CRC where the container declares one.

A wrong ISIZE or a cut on the last member of a gzip, of one member or of several,
whatever follows it and after any seek, SHALL give the standard library's error.
rapidgzip 0.17, the floor, checks every member's CRC-32 and ISIZE and raises on a cut
stream, so the system adds no trailer check of its own; a fuzz soak with archivey's
former trailer backstop switched off found no difference (2026-12-19).

#### Scenario: accelerator error parity

| Source | Accelerator `OFF` | Accelerator `AUTO` |
| --- | --- | --- |
| Valid bzip2 stream | Content | Content |
| Valid **empty** bzip2 stream | `b""` | `b""` |
| bzip2 source of 40 000 zero bytes | `CorruptionError` | `CorruptionError` — not `b""` |
| Zero-byte bzip2 source | `TruncatedError` | `TruncatedError` — not `b""` |
| Corrupt gzip source | `CorruptionError` | `CorruptionError` |

#### Scenario: the parity holds through the public reader

| Case | Expected |
| --- | --- |
| `open_archive(corrupt.bz2, seekable_members=True).read(member)` | Raises, matching `seekable_members=False` |
| A capability flag (`seekable_members`) | Never changes whether a corrupt source raises, except through the accelerator on the stream-boundary malformations listed above |

#### Scenario: a container member with input after its stream

| Member | Accelerator `OFF` | Accelerator `ON` |
| --- | --- | --- |
| Two bzip2 streams; declared size and CRC cover both, or the first only | `CorruptionError` | `CorruptionError` |
| Two DEFLATE streams; declared size and CRC cover the first only | `CorruptionError` | `CorruptionError` |
| Two DEFLATE streams; declared size and CRC cover both, the last rapidgzip index point in the first | `CorruptionError` | `CorruptionError` |
| Two DEFLATE streams; declared size and CRC cover both, the last rapidgzip index point in the second | `CorruptionError` | Decodes both |
| One DEFLATE or bzip2 stream, then junk or zero bytes | `CorruptionError` | `CorruptionError` |
| ZIP Zstd member with two frames; declared size and CRC cover both | Decodes both | — |
| ZIP Zstd member with two frames; declared size and CRC cover the first only, or junk after the last | `CorruptionError` | — |
| ZIP LZMA without an end marker, or 7z LZMA1, whose declared size is 1000 bytes short of its data | `CorruptionError` (not `TruncatedError`) | — |
| ZIP PPMd8 or 7z PPMd, then junk, or a declared size 1000 bytes short of its data | `CorruptionError` (not `TruncatedError`) | — |
| A `.bz2` file with junk after its stream | Content, and `ARCHIVE_TRAILING_DATA` | Content, and `ARCHIVE_TRAILING_DATA` |

### Requirement: Native decoders run where process_isolation puts them

The system SHALL decide where each native decoder runs from
`ArchiveyConfig.process_isolation`:

| Value | Runs in a child process | Runs in the caller's process |
| --- | --- | --- |
| `KNOWN_CRASHES` (default) | rapidgzip (every codec it decodes); `pyppmd` (every PPMd member) | every other decoder |
| `NATIVE_DECODERS` | every native decoder: `zlib`, `bz2`, `lzma` (all formats and filter chains), zstd, `lz4` (frame and block), `brotli`, `inflate64`, `pyppmd`, rapidgzip, Snappy's raw-block decoder and CRC-32C (`compress-utils` or `cramjam`, `google-crc32c` or `crc32c`) | nothing that decodes compressed data |
| `NONE` | nothing | every decoder |

The setting SHALL cover every decode of archive data the library runs, not only member
reads: format detection's content probes, password confirmation, the decodes a seek
index is built from and the checks that end a stream. The native code that does not
decode compressed data SHALL stay in the caller's process under every value: checksums
(`zlib.crc32`, `hashlib`) and AES decryption through `cryptography`. Snappy's CRC-32C
package is the exception: under `NATIVE_DECODERS` it runs in the Snappy child with the
raw-block decoder, so each chunk crosses the pipe once. The external
programs (`unrar`, `unar`, `7z`) are separate processes under every value.

#### Scenario: where decoding runs

| Case | Expected |
| --- | --- |
| `.tar.xz` read under `NATIVE_DECODERS` | Same bytes as `KNOWN_CRASHES`; `lzma` decodes in a child process |
| `.br` stream under `NATIVE_DECODERS` on a free-threaded build | Same bytes; `brotli` never imported by the caller's process, the GIL stays disabled |
| `detect_format` on a `.zz` stream under `NATIVE_DECODERS` | The zlib content probe decodes in a child process |
| A WinZip AES member under `NATIVE_DECODERS` | AES decrypts in the caller's process; the codec after it decodes in a child |
| `.sz` stream under `NATIVE_DECODERS` with cramjam and google-crc32c installed | Same bytes; each chunk is decoded and its CRC computed in one child round trip; the framing checks run in the caller's process |

### Requirement: Each open decoder has a child process of its own

A child process SHALL run one decoder at a time, and an open decoder SHALL have a child
of its own, so a crash is charged to the one decoder whose request was in flight and
threads decode in parallel. A child SHALL import only the standard library and the
library of the codec it is asked for (for Snappy, one raw-block decoder package and one
CRC-32C package), and MUST NOT import `archivey`; importing
`archivey` SHALL NOT import any codec library the caller's process would not import
without the setting. Under `NATIVE_DECODERS` the caller's process MUST NOT import
`pyppmd`, `inflate64`, `brotli`, `rapidgzip`, `cramjam`, `compress_utils`,
`google_crc32c` or `crc32c`.

A child MAY be kept and reused for a later decoder only after a clean finish: the
decoder ended with no error from the child and was closed normally, so a run of small
members does not start a process per member. A child MUST NOT be reused after it
reported an error, died, or was interrupted part-way through a request or its reply. A
PPMd child MUST NOT be reused after a member that did not decode to its declared end,
whose check value did not match, or that was refused, nor after the decoder sent the
one-symbol decode that stops a worker waiting on input, since pyppmd can corrupt its
memory there without crashing at once. A child SHALL serve at most a fixed number of
decoders (64) before it is ended.

A crash or an error in a child that served earlier decoders MUST NOT be charged to the
decoder at once, since an earlier member may have left damage that surfaces only now:
the decoder SHALL re-run what it sent in a fresh child, once, and only a crash or error
there SHALL be its verdict. A decoder SHALL keep what it sent while in a reused child up
to 1 MiB of input, and past that SHALL move to a fresh child at once, so a re-run is
always possible. Output already returned to the caller SHALL be checked during the
re-run: when the fresh child's output for those requests differs, the call SHALL raise
`ReadError`, which is not a verdict on the data. A PPMd read abandoned before the
member's end SHALL retire its child, since closing it sends the one-symbol decode. Idle
children SHALL be ended when the interpreter exits, MUST NOT outlive it, and a process
created by `fork` MUST NOT use its parent's children: idle ones are dropped, closing an
inherited decoder leaves the parent's child alone, and a call on one SHALL raise
`ArchiveyUsageError`.

#### Scenario: child per decoder and reuse

| Case | Expected |
| --- | --- |
| Two members of one archive read on two threads under `NATIVE_DECODERS` | Two children, decoding at the same time |
| A ZIP of 1,000 small deflate members read one after another under `NATIVE_DECODERS` | Children reused; far fewer than 1,000 started |
| A two-stream `.xz`, two-member gzip or two-frame zstd or lz4 file read under `NATIVE_DECODERS`, every finished decoder kept referenced | The first stream's child is back in the pool before the next stream's decoder takes one; at most one child is leased at a time |
| 1,000 small valid PPMd members read one after another under `KNOWN_CRASHES` | Each in a child process; children reused |
| A PPMd member that ends early (corrupt or cut) | Child process; that child is not reused |
| Member A leaves its reused child damaged without crashing; member B's decode then crashes in that child | B re-runs in a fresh child and reads correctly; nothing is charged to B |
| A corrupt member decoded in a reused child | Its error comes from the re-run in a fresh child, the same error as in-process |
| A reused child returned wrong bytes for part of a member, then crashed | The re-run's output differs from what was returned: `ReadError`, nothing charged to the data |
| A PPMd member whose read is stopped part-way, then closed | That child is not reused |

### Requirement: A decoder child's end and errors keep the in-process verdicts

A decoder child that ends during a request SHALL be reported by how it ended, and every
later call on that decoder SHALL raise the same error: a fault signal (or its Windows
status) SHALL raise `CorruptionError`; SIGKILL SHALL raise `ResourceUnavailableError`; any other
end SHALL raise `ReadError`, which is not a verdict on the data. An exception the
decoder raises in the child SHALL reach the codec's translator as the same type it
would raise in-process, so a corrupt or truncated stream raises the same archivey
error under every value.

#### Scenario: child ends and errors

| Case | Expected |
| --- | --- |
| The decoder child crashes / is killed by SIGKILL / by SIGTERM during a read | `CorruptionError` / `ResourceUnavailableError` / `ReadError`; every later read raises it again |
| A corrupt deflate stream under `NATIVE_DECODERS` | `CorruptionError`, the same message as `KNOWN_CRASHES`; that child is not reused |

### Requirement: Start failures, NONE and time limits

Under `NATIVE_DECODERS`, and for PPMd and rapidgzip `ON` under `KNOWN_CRASHES`, where no
child process can be started (a frozen application,
an interpreter without `sys.executable`, an archivey imported from a zip with no worker
script on disk, a spawn the operating system refuses), opening a decoder SHALL raise
`ResourceUnavailableError` naming the reason and `process_isolation`; it MUST NOT decode
in-process. A decoder that needs a fresh child part-way through a member (a re-run, or
the move past the replay record's bound) SHALL raise the same error the same failure
raises at open. rapidgzip `AUTO` under `KNOWN_CRASHES` keeps falling back to the standard
library with one warning.

Under `NONE` no child process SHALL be started for decoding. PPMd SHALL decode
in-process at any size, a ZIP member with bit 3 set read from a non-seekable source
included: as in a child, a member up to `max_ppmd_held_input` is held and handed
to pyppmd whole, and a larger one, or one whose size is not known, is fed to it in pieces,
which can crash the process on corrupt input. That risk is the one `NONE` accepts.
rapidgzip SHALL NOT be used: `use_rapidgzip=AUTO` SHALL decode with the standard library
without the warning that a child that cannot start logs, and `ON` is refused at
configuration (`archive-reading`, "Explicit configuration object").

The system SHALL NOT bound the time a decoder takes under any value.

#### Scenario: start failure and NONE

| Case | Expected |
| --- | --- |
| `NATIVE_DECODERS`, no child process can be started | `ResourceUnavailableError` naming `process_isolation`; nothing decoded in-process |
| 7z PPMd member of 1 KB, default config, no child process can be started | `ResourceUnavailableError` naming `process_isolation` on the first read |
| A decoder needs a fresh child part-way through a member, and none can start / the fresh child cannot allocate the PPMd model | `ResourceUnavailableError` naming `process_isolation` / `ResourceUnavailableError` saying the decoder process could not allocate the model |
| 7z PPMd member of 200 KB compressed, `max_ppmd_held_input=1024`, `NONE` | Decoded in-process |
| gzip stream opened seekable, `use_rapidgzip=AUTO`, `NONE` | Standard library decoder; no warning |

### Requirement: A decoder seek decodes at the next read

A `DecompressorStream` seek that would decode to reach its target (a seek back, or
forward past the buffered output) SHALL record the target and decode nothing. The next
`read`, `read_ahead`, `readinto` or `readall` SHALL decode to the target first, from
the nearest seek point, and then read on. A seek that a later seek replaces, or that no
read follows, SHALL decode nothing. `tell()` SHALL return the target at once, and
`SEEK_CUR` SHALL count from it. A seek within the buffered output, to the decoder's
position, or at or past a size already known SHALL move at once, since it decodes
nothing. `SEEK_END` needs the size: a seek to it SHALL find the size as before, and an
error it meets SHALL raise from that seek.

An error in the bytes before the target (a truncation, damage, a report the collector
escalates) SHALL raise from the read that decodes them, before it returns any byte,
and leave `tell()` at the target. After a decode error the stream keeps it, as after
any read that raised: later reads raise it again, and a seek restarts the decoder at
the next read. Any other error (the source's own seek failing) SHALL keep the target,
so the next read tries again.

#### Scenario: lazy decoder seeks

| Case | Expected |
| --- | --- |
| Seek back to 100 after a full read, no read after | No decoder restart, no decode; `tell()` is 100 |
| Seek, a `SEEK_CUR` seek, another seek, then a read | One restart at most, for the last target; the read returns its bytes |
| Seek past a truncation | `seek` returns the target; the next read raises `TruncatedError`, and so does the read after it; `seek(0)` and a read return the start |
| Seek past damage in the gap | `seek` returns the target; the next read raises `CorruptionError`; `tell()` is still the target |
| Forward seek past the last seek point on an index the decoder builds (BGZF walk) | The seek walks nothing; the read after it walks to the target |
| `seek(0, SEEK_END)` with no known size | Decodes to the end at the seek, from the last seek point past the decoder; a cut stream raises there |

### Requirement: A stream reports the verification it has reached and can reach

Every public `ArchiveStream` SHALL expose two read-only properties of type
`archivey.types.Verification`, an `IntEnum` ordered `NONE < UNLOCKED < LENGTH < CHECKSUM`:

- `verified`: the highest level the stream has proved. It SHALL NOT decrease, and a
  read that raises SHALL NOT raise it.
- `verifiable`: the highest level a read from the start to the end can reach if the
  archive is not damaged. For a
  member that a check over several members covers (a 7z folder CRC, for a file with
  no CRC of its own; the checksum of the compressed stream a TAR, CPIO or ar archive
  is read from, for a file whose data is a slice of it), it is the level that check
  proves once it passes: `CHECKSUM`. Such a check runs only when all the members it
  covers are read, so a read of one member alone, `verify()` included, can end at
  `LENGTH` below it, and `verify_all()` reaches it. A TAR file whose data lies inside
  `.bz2` or `.bz3` blocks whose CRCs passed, or inside `.xz` blocks whose checks passed,
  SHALL reach `CHECKSUM` once those blocks are checked, before the walk reaches the
  stream's end: each byte passed a check stored with it. An `.xz` block is checked once
  the decode is past its end, or at the end of its stream. Bytes decoded from a restart
  point the file's own index named do not count, and neither do bytes an accelerator
  decoded. When damage keeps the stream's whole check from passing, `verify_all()` SHALL
  return each file the block checks raised as a failure: only that check shows no block
  is missing. `verified` SHALL NOT exceed it. Before a lazy stream opens its member it
  describes what the stream knows without opening it. Once the stream is open it MAY
  rise (a password confirmed by another member), and it SHALL fall only when the format
  shows, late, that no read can check every byte: a read finds a stream or frame of
  an `.xz`, `.zst` or `.lz4` file that carries no check (below), or a walk over a
  compressed TAR, CPIO or ar archive finds a stream or frame of the stream it is read
  from that carries none. Then the members that stream's checksum covers fall once,
  to `LENGTH`. Damage SHALL NOT lower it. A checksum that fails, or that damage keeps
  from running (a 7z folder decode that fails or ends before the folder's end, a
  compressed TAR, CPIO or ar walk that damage ends before the codec's end, an xz or
  bzip2 check failure, which the decoder reports as damage), leaves the members only
  it covers below `CHECKSUM`, and `verify_all()` SHALL return each of them as a
  failure.
  Each says whether it carries a check only in its own header, which a read reaches
  only as it decodes, and a read that jumps reaches some headers only on a later
  read from the start. So until such a stream or frame is found, the file's
  `verifiable` SHALL be `CHECKSUM`: a read from the start can still reach it, and a
  lower ceiling would let `verified == verifiable` claim that nothing more can be
  checked.

The levels mean:

- `NONE`: nothing is proved yet about the data, or a check that can pass by chance
  accepted its password and nothing has confirmed it since.
- `UNLOCKED`: the member is not encrypted, or its password passed a check that cannot pass
  by chance.
- `LENGTH`: `UNLOCKED`, and a read reached the end with every length and end-of-data
  check passing.
- `CHECKSUM`: `LENGTH`, and every output byte passed a stored check that a wrong byte
  fails, at any layer: a member digest the verifier computes, the WinZip AES HMAC, a
  codec's whole-stream checksum, or per-frame or per-block checks that cover every frame
  of an `.xz`, `.zst` or `.lz4` file. A codec check counts only over a decode from the
  start with no seek between, other than seeks to 0 and seeks by `SEEK_SET` or
  `SEEK_CUR` to the current position, which change nothing. The check's value need not
  be exposed. A check that spans several members (a `.tar.gz` trailer, a 7z folder CRC
  over several files) SHALL raise the level of every member it covers only once it
  passes, at the end of the folder or stream; a 7z folder CRC over a single file SHALL
  count as that file's digest when it has none of its own. A 7z folder CRC over several
  files that does not match SHALL raise `CorruptionError`, naming the folder, from the
  read at the end of the file that ends the folder, after that file's own CRC, if it
  has one, has run; when that own CRC fails, its error SHALL be the one the read
  raises. `verify_all()` SHALL return every file of the folder with no CRC of its own
  as a failure, and no level SHALL fall. A member stream's
  `verified` and `verifiable` SHALL equal those of the reader's own member with the
  same identity, at every moment, whether or not the stream has opened its data; a
  stream opened from a `replace()` copy mirrors and raises the reader's member, not the
  copy.

The level SHALL NOT claim a check that did not run. Where a check cannot be traced to
the stream, the level SHALL report less. Reading the properties SHALL NOT read,
decode or seek.

A stream that reaches the end raises any content verdict from that read, as today. The
level adds no new error and no new way to read.

#### Scenario: verification level matrix

| Case | Expected |
| --- | --- |
| ZIP deflate member with CRC-32, read to the end | `verified` is `CHECKSUM`; `verifiable` is `CHECKSUM` |
| Same member, half read | `verified` is `UNLOCKED` |
| Same member, `seek(0)` after a full read, then half read | `verified` stays `CHECKSUM` |
| TAR member read to the end | `verified` and `verifiable` are `LENGTH` |
| `.gz` file through `open_stream`, read to the end | `CHECKSUM` |
| `.gz` file, seek forward through an index, then read to the end | `LENGTH`; a `seek(0)` and a read to the end then gives `CHECKSUM` |
| `.xz` file, every block checked, read to the end | `CHECKSUM` |
| `.xz`, `.zst` or `.lz4` file, every frame checked, half read, or read after a jump to the end | `verified` is below `CHECKSUM`; `verifiable` is `CHECKSUM` |
| `.xz`, `.zst` or `.lz4` file with no check, half read, or read after a jump to the end | `verifiable` is `LENGTH` |
| `.zst` file of three frames with a seek table, the middle one unchecked: a seek into the last frame, then a read | `verifiable` is `CHECKSUM`; `verify()` reaches `LENGTH`, and `verifiable` falls to `LENGTH` |
| `.xz` file with one stream of check type None, read to the end | `LENGTH` |
| `.zst` file, every frame with a content checksum, read to the end | `CHECKSUM` |
| `.lz4` frame with a content checksum, read to the end | `CHECKSUM` |
| `.zst` file with one frame lacking Content_Checksum_flag, read to the end | `LENGTH` |
| `.zst` file with a skippable frame between checked frames, read to the end | `CHECKSUM` |
| `.lz4` frame with block checksums only, read to the end | `CHECKSUM` |
| Legacy-format `.lz4` stream, alone or followed by a checked frame, read to the end | `LENGTH` |
| TAR member of a `.tar.gz`, read to the end | `verified` is `LENGTH` and `verifiable` is `CHECKSUM`; both `CHECKSUM` once the archive is read to its end and the trailer matches |
| Same, through `stream.verify()` in a streaming pass | returns `LENGTH`; `verifiable` stays `CHECKSUM` |
| `.tar.xz` whose stream has check type None | every file's `verifiable` is `LENGTH` once the walk finds it |
| `.tar.gz` cut inside its footer, the files whole, walked to the end | every file's `verified` is `LENGTH` and `verifiable` stays `CHECKSUM`; `verify_all()` returns every file |
| `.tar.gz` listed to its end, trailer matches | every member's `verified` is `CHECKSUM` |
| `.tar.bz2` walked in a streaming pass, a file whose data lies in blocks already checked | `verified` is `CHECKSUM` before the walk reaches the stream's end |
| Same, a block after the file damaged | the file stays at `CHECKSUM`; the files in the damaged block stay below it, and the walk raises `CorruptionError`; `verify_all()` returns the file, as the whole-stream check did not pass |
| `.tar.bz2` with one whole block cut out between intact markers | the files the blocks before the gap raised, the one spanning the gap among them, are at `CHECKSUM`; `verify_all()` returns each of them |
| `.tar.xz` of several blocks with a check, walked in a streaming pass, a file whose data lies in blocks the decode is past | `verified` is `CHECKSUM` before the walk reaches the stream's end |
| `.tar.gz`, a one-block `.tar.xz`, or a `.tar.xz` with no check, walked in a streaming pass, before the end | no file is at `CHECKSUM` |
| 7z one-file folder with a folder CRC and no file CRC, read to the end | `CHECKSUM` |
| 7z folder of several files with only a folder CRC, a file read to the end | `verified` is `LENGTH` and `verifiable` is `CHECKSUM`; both `CHECKSUM` for all once the folder is read and its CRC matches |
| Same, the folder CRC does not match | the read at the last file's end raises `CorruptionError`; `verify_all()` returns every file of the folder; the files read before stay at `LENGTH`, below their `CHECKSUM` ceiling |
| Same, the folder's data damaged inside the last file, so the decode stops there | `verify_all()` returns every file of the folder; the files before stay at `LENGTH`, below their `CHECKSUM` ceiling |
| Same as the CRC mismatch, the last file carries a CRC of its own that matches | the last file reaches `CHECKSUM` and is not returned; `verify_all()` returns the other files, on a second call too |
| 7z AES folder with no CRC, read to the end | `verified` and `verifiable` are `NONE` |
| 7z: a file's CRC matches in AES folder A; AES folder B has no CRC, read to the end | B stays `NONE`: A's match does not prove B's key |
| ZipCrypto member, password on its check byte, half read | `verified` is `NONE`; `verifiable` is `CHECKSUM` |
| Same member read to the end, CRC matches | `CHECKSUM` |
| Encrypted member with no stored digest, password accepted only on a weak check | `verifiable` is `NONE`; it rises once the password is confirmed |
| WinZip AES AE-2 member read to the end | `CHECKSUM` (the HMAC) |
| Lazy stream from `stream_members()` of a ZipCrypto member, before its first read | `verified` is `NONE` |
| Lazy stream from `stream_members()` of an unencrypted member, before its first read | `verified` is `UNLOCKED` (changed: `verification-level` reported `NONE`) |
| Random-access reader after `verify_all()`; a lazy `stream_members()` stream before its first read | `verified` is the member's level (`CHECKSUM` for a ZIP member with a CRC) |
| Stream opened from a `replace()` copy of a member, read to the end | the reader's own member rises to `CHECKSUM`; the copy keeps the level it was copied with |
| Member whose read raises `CorruptionError` | `verified` stays at the level it had before that read |
| Reading `verified` on a stream that has not opened | Opens nothing; returns the member's level (`NONE` when nothing is proved) |

### Requirement: A stream verifies itself on request

Every public `ArchiveStream` SHALL have a `verify(*, password_only=False)` method that
runs the stream's checks, discarding the bytes, and returns `verified`. Its target is
`verifiable`, or `UNLOCKED` when `password_only` is true (`verifiable` when that is
lower). It SHALL raise what its reads raise and nothing else. It SHALL NOT raise when
`verified` ends below the target: it returns `verified`, and the caller compares. Its
own seeks SHALL NOT report `STREAM_REWIND_REDECOMPRESSES`. On a closed stream it SHALL
raise `ValueError`. It SHALL NOT read past its own member.

On a stream that can seek, it SHALL read on until `verified` reaches the target, and
SHALL read and decode nothing when `verified` has already reached the target and is
above `NONE`. A target of `NONE` is never reached this way, so the length and
end-of-data checks still run to the end. When the reads end below the target and the
stream did not start at 0, it SHALL seek to 0 and read on once more. It SHALL then seek
back to the position it started from, also when a read raised, so a later `read()`
returns the same bytes.

On a stream that cannot seek, it SHALL read to the end whatever the target, and every
later `read()`, `readinto()` or `read_ahead()` SHALL raise `ArchiveyUsageError`, also
when a check failed. When `verified` has already reached the target and is above
`NONE`, it SHALL mark the stream consumed without reading. A later `verify()` SHALL
read nothing: it SHALL raise the first call's check failure again if that call failed,
and otherwise return `verified`.

A later release MAY reach a target with less reading (a cheaper password check); the
returned level and the errors SHALL stay those a read to the target gives.

#### Scenario: verify matrix

| Case | Expected |
| --- | --- |
| Fresh ZIP deflate member | returns `CHECKSUM` |
| Same member, 100 bytes read first | returns `CHECKSUM`; position 100 |
| Member already at `CHECKSUM`, positioned mid-way | reads nothing; returns `CHECKSUM`; position unchanged |
| ZIP member whose CRC fails | raises `CorruptionError`; `verified` stays `UNLOCKED` |
| TAR member | returns `LENGTH` |
| Seekable `.gz` member after a forward seek | reads again from 0; returns `CHECKSUM`; position restored |
| Seekable `.zst` member with a checksum in every frame, after a jump to the end and a read there (`verified` is `LENGTH`, `verifiable` is `CHECKSUM`) | reads again from 0; returns `CHECKSUM`; `verify_all()` reads it again too |
| Same, with the last frame unchecked | the jump read that frame's header, so `verifiable` is `LENGTH`: reads nothing; returns `LENGTH` |
| `stream_members()` stream, either mode | reads to the end; later `read()` raises `ArchiveyUsageError`; a second `verify()` reads nothing |
| `stream_members()` stream whose CRC fails | raises `CorruptionError`; later `read()` raises `ArchiveyUsageError`; a second `verify()` raises `CorruptionError` again |
| Non-seekable stream whose member is already at `CHECKSUM` (proved by `verify_all()`) | reads nothing; returns `CHECKSUM`; later `read()` raises `ArchiveyUsageError` |
| Forward-only `open_stream()` `.gz` | returns `CHECKSUM` |
| Closed stream | raises `ValueError` |
| `password_only=True` on a seekable unencrypted member | reads nothing; returns `UNLOCKED` |
| `password_only=True` on a ZipCrypto member (one-byte check only) | reads to the CRC; returns `CHECKSUM` |
| `password_only=True` under a colliding wrong ZipCrypto password | raises `EncryptionError` |
| 7z AES member with no CRC, truncated | raises `TruncatedError`, on a first and on a second call |
| 7z AES member with no CRC, intact | reads to the end; returns `NONE` |

### Requirement: A file gets every byte before a decode error

On a source that can seek, the bytes a `DecompressorStream`'s bounded reads (`read(n)`,
`n ≥ 1`) return before a decoder's data error SHALL be every byte the decoder gives
before it, whatever `n` is, found by decoding again from the last seek point to the
failing byte. Each decoder call SHALL ask for what the read asks, at most 1 MiB, so a
clean read costs about what it did before fixed feeding. A read after an index seek MAY
return a different prefix from a linear read (DR-4a). An accelerator SHALL give the
prefix of the decoder it replaces. A decoder that hands out every byte before an error
before it raises it ("In-house decoders hand back their bytes before an error") already
gives that prefix, and SHALL NOT be decoded again for it.

With `ArchiveyConfig.recover_partial_data=OFF` a stream SHALL NOT decode again: the
read that meets the error raises the same error, and MAY lose the bytes the failing
decoder call gave before it. On a pipe a deflate decoder SHALL NOT copy its state for
them either ("A pipe loses at most the call that failed" then holds to its bound for
deflate too). What costs no extra work still holds under it: "In-house decoders hand
back their bytes before an error" and "A read that meets a decoder error returns what it
holds first". Brotli's replay to find its stream's end is not recovery and runs under
every level, since it decides the error. A compressed TAR's own stream SHALL recover
its bytes whatever the setting, so every member that ends before the damage reads whole
at every level.

With `recover_partial_data=ALL`, recovery is as under the default (`BEFORE_DAMAGE`), and
a member stream from `open()` or `stream_members()` SHALL also return the bytes of a
read whose checksum or size check fails; the next read SHALL raise the error the default
raises, and the member's verification level SHALL NOT rise. A `read()` to the end SHALL
return every byte read before a failure that finds the data damaged (a
`CorruptionError`, or an error raised from one) and raise it on the next read. A
resource limit, a raised diagnostic or the caller's `on_source_read` exception SHALL
raise from the read that meets it, at every level. A bool for the field SHALL raise
`ArchiveyUsageError`, naming the level that does what it did.

#### Scenario: a CRC failure at ALL

- **GIVEN** a ZIP member whose CRC is wrong and whose data decodes cleanly
- **WHEN** it is read at `ALL` in sized steps, or with one `read()`, from a file, with
  `streaming=True` or from a pipe
- **THEN** the reads return every byte of the member, and the next read raises
  `CorruptionError`, the error the default raises

#### Scenario: read sizes

- **GIVEN** a `.gz`, `.xz`, `.bz2` or `.zst` file of 3 MB of text with 64 bytes damaged
  in the middle
- **WHEN** it is read in loops of `read(61)`, `read(4096)`, `read(65536)`, `read(100000)`,
  `read(1 MiB)` and `read(5 MiB)`
- **THEN** every loop gets the same bytes before the same error, as many as a decoder
  asked for one output byte per call gives

#### Scenario: damage in a later gzip member

- **GIVEN** a two-member `.gz` with the damage in member 2
- **WHEN** it is read in loops of `read(61)`, `read(65536)` and `read(1 MiB)`
- **THEN** every loop gets the same prefix, member 1 whole

#### Scenario: rapidgzip

- **GIVEN** the damaged `.gz`
- **WHEN** it is read with rapidgzip on
- **THEN** the prefix is the one the standard-library decoder gives

### Requirement: A pipe loses at most the call that failed

On a source that cannot seek, a bounded read SHALL lose at most the output of the decoder
call that raised. Each call SHALL be fed compressed input up to the next multiple of
64 KiB of compressed offset from where the decoder started (a short source read is fed
as it is) and SHALL ask for what the read asks, at most 64 KiB.

Unless the caller set `recover_partial_data=OFF`, a gzip, zlib or raw deflate decoder
on such a source SHALL lose nothing: it keeps a copy of its zlib state
(`decompressobj.copy()`) taken before the call or up to 256 calls, 1 MiB of compressed
input or 8 MiB of output earlier, and when a call raises, the copy decodes the calls
since it again and then the failing call's input one output byte per call up to the
error. The decoder returns those bytes and raises the error from its next call. A
decoder in a decoder child, which has no `copy()`, keeps the bound above, and so does
every such decoder under a PyPy whose `copy()` leaks memory (every release so far).

#### Scenario: read sizes on a pipe

- **GIVEN** the damaged `.gz` or `.xz` from a pipe
- **WHEN** it is read in loops of `read(512)` and `read(1 MiB)`, and from a pipe that
  returns 1 000-byte reads
- **THEN** each loop gets no more than a file gets, the `read(512)` loops at most 512
  bytes fewer, and the `read(1 MiB)` loop at most 64 KiB fewer

#### Scenario: deflate on a pipe

- **GIVEN** a `.gz`, a zlib stream or raw deflate of 1 MB of text with 64 bytes of `0xff`
  in the middle, or a `.gz` whose second member is damaged, from a pipe
- **WHEN** it is read in loops of `read(512)` and `read(1 MiB)`
- **THEN** each loop gets the bytes a file gets, then the error; under a PyPy whose
  `copy()` leaks, each loop gets at most the failing call's bytes fewer (64 KiB at most)

#### Scenario: a small read

- **GIVEN** 2 MB of one repeated byte, deflate-compressed
- **WHEN** `read(1)` is called
- **THEN** the stream buffers less than 64 KiB

### Requirement: In-house decoders hand back their bytes before an error

The decoders archivey implements (`.Z` LZW, lzop, ZIP Shrink, Reduce, Implode and DCL
Implode), the bzip3 decoder, which reads the block framing itself and calls libbzip3
once per block, and the bzip2 decoder, which feeds `bz2` one block at a time, SHALL
return the bytes they decoded before a corrupt code or a failed block, and raise the
error from the next call. The bzip2 decoder SHALL hand out a block's bytes only once
`bz2` has checked the block's CRC, and SHALL hand out none of a block whose CRC fails:
the inverse Burrows-Wheeler transform scrambles a damaged block as a whole. It finds
block starts by their 48-bit magic and confirms each by the output a drain gives there,
and it checks the stream's combined CRC itself. Holding a block holds its output, at
most 46.6 MB, which counts against `DecoderLimits.max_decoder_memory` as it grows: a
block over the cap raises `ResourceLimitError`. A decoder that calls its decompressor
more than once per call (`FramedDecoder`) SHALL return the bytes earlier calls gave when
a later one raises, and raise the error from its next call.

#### Scenario: a bad LZW code

- **GIVEN** a `.Z` or ZIP Shrink stream of 300 KB of text with a code past the table in
  the middle
- **WHEN** it is read from a pipe in `read(512)` or `read(1 MiB)` steps
- **THEN** it gets as many bytes as a decoder asked for one output byte per call gives,
  then the error

#### Scenario: a damaged lzop block

- **GIVEN** an lzop file of stored 256 KiB blocks whose third block is damaged
- **WHEN** it is read in `read(512)` or `read(1 MiB)` steps, from a file or a pipe
- **THEN** it gets the first two blocks whole, then the error

#### Scenario: a damaged bzip2 block

- **GIVEN** a bzip2 stream of several blocks with a byte flipped inside its fourth
  block, or a block whose data is intact and whose stored CRC is wrong
- **WHEN** it is read in `read(61)`, `read(4 KiB)` or `read(1 MiB)` steps, from a file
  or a pipe, under `process_isolation` `NONE` or `NATIVE_DECODERS`
- **THEN** it gets every byte of the blocks before that block, none of that block, then
  `CorruptionError`

#### Scenario: a damaged bzip2 block magic

- **GIVEN** a bzip2 stream of several blocks with a bit flipped in the magic of a block
  after the first, so the block before it ends in bytes that are no marker
- **WHEN** it is read as in the scenario above
- **THEN** it gets every byte of the blocks before the damaged magic, the block right
  before it included, then `CorruptionError`

#### Scenario: a bad bzip3 block header

- **GIVEN** a two-block `.bz3` file followed by a block header that fails its size checks,
  or by a second `.bz3` file
- **WHEN** it is read in `read(4 KiB)` or `read(1 MiB)` steps, under every
  `process_isolation`
- **THEN** it gets every byte of the two blocks, then `CorruptionError`

### Requirement: A read that meets a decoder error returns what it holds first

A bounded read whose decoder call raises SHALL return the bytes it already holds, and the
next read SHALL raise the error. A whole-stream read (`read()`, `read(-1)`, `readall`)
SHALL raise without returning the bytes it decoded (see "Content faults raise from read,
never from close"): a caller that wants a damaged stream's good bytes reads it in bounded
chunks.

#### Scenario: whole-stream read

- **GIVEN** the damaged `.gz`
- **WHEN** it is read with `read()`
- **THEN** it raises and returns no bytes

### Requirement: LZO is a built-in codec

archivey SHALL read the `.lzo` file format `lzop` writes (`StreamFormat.LZOP`) as a
single compressed file and around a TAR (`.tar.lzo`, `.tzo`), and SHALL decode raw
LZO1X (`CompressionAlgorithm.LZO`) through `ReaderContext.decompress` with `size` as the
most it may decode to. LZO1X SHALL decode with `compress-utils` when it is installed and
not excluded (`OptionalLibrary.COMPRESS_UTILS`), and otherwise in Python, with the same
results; neither is a requirement, so the formats are available in a core install. An
LZO1X end marker whose length is not 3 SHALL raise `CorruptionError`, as the kernel's
decoder does; no writer produces one. An lzop header's checksum, and each block checksum
its flags ask for, SHALL be checked. An lzop method other than LZO1X (1 to 3), or a
filter, SHALL raise `UnsupportedFeatureError`.

#### Scenario: lzop files

| Case | Expected |
| --- | --- |
| A file `lzop` 1.04 wrote, with or without `compress-utils` | The input bytes; name, mtime and mode from the header |
| Two files `lzop -c a b` wrote | Their contents, one after the other |
| A `.tar.lzo` with no name | `ArchiveFormat(TAR, StreamFormat.LZOP)` by the inner probe |
| The file cut short | `TruncatedError` |
| A changed byte under the header checksum | `CorruptionError` |
| `ReaderContext.decompress(data, CompressionAlgorithm.LZO)` with no `size` | `UnsupportedFeatureError` |
| An lzop block that declares more than 64 MiB | `CorruptionError` |
| A block ending with `12 00 00`, an end marker of length 4, with or without `compress-utils` | `CorruptionError` |
| Raw LZO1X input longer than any LZO1X stream that decodes to `size` (`size + size // 7 + 67` bytes) | `CorruptionError`, before the input is held |
| An lzop block over `DecoderLimits.max_decoder_memory` | `ResourceLimitError` |
| Detection meeting an lzop block larger than its probe decodes | Not decoded; the probe can't tell |

### Requirement: Salvage mode splits a damaged compressed stream into segments

In salvage mode, a compressed stream whose decode raises a damage error at one of
its units (a bzip2 block, an xz block or stream, a gzip, BGZF, mgzip or lzip member, a
zstd frame, an LZ4 frame or independent block) SHALL go on at the next unit that passes.
A **segment** SHALL be a run of units that decode one after the other with no lost bytes
between them. A stream SHALL split into segments only where bytes are lost; an intact
stream SHALL be one segment.

Segment 1 SHALL be the default decode, unchanged: the same bytes, seek points and error,
including the bytes a failed unit handed out before its check. The next segment's first
unit SHALL be found first from the codec's own structure (the xz index, the zstd seek
table, the BGZF or mgzip member size, the lzip trailer, the LZ4 block size), and else by
a forward search from the byte (bzip2: the bit) after the failed unit's start for a unit
whose header passes the codec's header check. Either way the first unit SHALL then
decode to its end and pass its check (or, without a check, end where its structure
says). When a structure target fails its header check or that decode, the search SHALL
run from the byte after the failed unit's start, over the bytes the jump would have
stepped over. (An LZ4 block that fails still gives the size to the block after it: the
search runs only once no block of the frame passes or a size is not one a writer
stores.) A candidate whose unit ends but fails its check SHALL claim its bytes only
when a size field lands on a header that passes (a BGZF BSIZE, an mgzip `MZ` size, an
lzip member size, an xz block header's compressed size); otherwise it, and a candidate
whose decode fails before its unit ends, SHALL claim nothing, and the search SHALL go on
at the byte (bzip2: the bit) after the candidate's start. No search SHALL start inside a
unit of a segment.

A later segment SHALL be decoded as the default decodes from offset 0, with standard
library decoders (never an accelerator), and SHALL hand out and raise what its codec
hands out and raises. Its offsets SHALL count from its first byte; its seek points SHALL
be its unit starts. `DecoderLimits` and `process_isolation` SHALL apply to it and to
each trial decode. Every decode a salvage listing does on its own (trial decodes, later
segments, the single-file listing decode) SHALL count toward `max_decoded_bytes` and the
archive-wide ratio as one running total over the listing, not one count per trial. The
first unit of a segment, which its trial and its read both decode, SHALL count once
toward the archive-wide ratio and twice toward `max_decoded_bytes`. The same SHALL hold
for the good blocks of a failed LZ4 frame that the search decodes again. A limit error
inside a trial decode SHALL end the segment search with that error; it SHALL NOT count
as a failed candidate.

#### Scenario: segments

| Case | Expected |
| --- | --- |
| Intact multi-block `.tar.bz2`, salvage on | One segment; same bytes as the default |
| `.tar.bz2` with a 4 KiB zeroed region | Segment 1 ends before the damaged block; segment 2 starts at the next block whose CRC passes |
| False bzip2 block magic inside a block's data, after damage | Its trial decode fails; the search goes on at the next bit |
| BGZF whose failed member's BSIZE points at a damaged member header | The jump is dropped; the search runs from the byte after the failed member's start |
| A damaged gzip member in a concatenated `.gz`, its end not corroborated | It claims nothing; the next member header inside its bytes is found |
| Single-block `.xz`, single-frame `.zst` or single-member `.gz`, damaged | No later segment; reads as the default |
| salvage off | No segment driver runs |
| Crafted `.bz2` of many small high-ratio blocks whose CRCs fail | The trials' output adds up; the listing stops at `max_decoded_bytes` and the error names it |

### Requirement: Each codec restarts at its own units, by its own checks

The finders and checks SHALL be:

| Codec | Unit | Header check | Unit check |
| --- | --- | --- | --- |
| bzip2 | block | 48-bit block magic at any bit offset | block CRC-32, before any of its output is handed out |
| xz | block | LZMA2 filter flags `21 01` with a dictionary byte ≤ 40, at any byte offset, ending a header whose size byte fits and whose CRC-32 passes | the block check and the sizes its header stores |
| xz | stream | stream magic and flags CRC-32 | as above |
| gzip | member | `1f 8b 08`, reserved flag bits zero, header CRC-16 when `FHCRC` is set | CRC-32 and ISIZE |
| BGZF / mgzip | member | as gzip, with a `BC` (SLEN 2) / `MZ` (SLEN 4) subfield | CRC-32 and ISIZE |
| lzip | member | `LZIP`, version 1, coded dictionary size 2¹² to 2²⁹ | CRC-32, data size, member size |
| zstd | frame | magic, reserved bit zero, a block chain ending in a last block | content checksum, when present |
| LZ4 | frame | magic, version `01`, header checksum byte | block and content checksums, when present |
| LZ4 | independent block | inside a frame with block independence | block checksum, when present |

A resumed bzip2 decode SHALL take the level of the last stream header seen, or 9, and
SHALL NOT check a combined stream CRC that folds in blocks before its start. The xz
check type SHALL come from the stream header, else the stream footer. When both are
lost, the distance from the block's data end to the next block header (0, 4, 8 or 32
bytes: None, CRC-32, CRC-64, SHA-256) SHALL only order the types tried, and the first
type whose check verifies SHALL be taken; `Check=None` SHALL be taken only at a distance
of 0 with the next header passing its CRC-32. When no type verifies, the unit has
failed. zstd skippable frames SHALL be passed over.
In a segment after the first, a unit that asks for what archivey does not support SHALL
end the segment as a damaged unit does: a damaged header reads the same way. (DR-4,
"unsupported is not corrupt", covers a valid file; past damage, a header that reads as
unsupported is more likely damaged.)

#### Scenario: restart points

| Case | Expected |
| --- | --- |
| `.tar.xz` from `xz -T2 --block-size=128KiB`, 65 539 bytes deleted mid-file | Every block header after the gap found; segment 2 starts at the first whose block decodes |
| `.xz` whose stream header is lost | Check type from the footer |
| `.xz` with header and footer lost, `Check=None` | Distance 0 and the next header passes: `Check=None`; the block's members stay at `LENGTH` |
| `.xz` with header and footer lost, bytes deleted before the next block header | The distance suggests a wrong type; the type whose check verifies is taken, or the unit fails |
| Last block of an `.xz` with header and footer lost | Every check type tried; no next header needed |
| BGZF with one damaged member | Segment 2 starts at the next member, by its BSIZE |
| Concatenated `.gz` with a damaged middle member | Segment 2 starts at the next member header |
| LZ4 frame with independent blocks and block checksums, one block damaged | Segment 2 starts at the next block, by the size chain |
| LZ4 frame with linked blocks (`-BD`), one block damaged | Segment 2 starts at the next frame, if any |

### Requirement: A segment's decoded offset is known only when a check covers the lost size

The **lost** decoded size before a later segment SHALL be the failed unit's decoded size
minus the prefix it handed out. A later segment's decoded offset SHALL be known only
when every lost size comes from a field a check covers: the xz index (CRC-32), or an xz
block header that passes its CRC-32 and whose compressed size lands on the next block. A
size field no check covers (a BGZF or mgzip ISIZE, an lzip trailer's data size, a zstd
seek-table entry or `Frame_Content_Size`, an LZ4 content size) SHALL be a hint: the
container walk SHALL try the header it predicts first, and the offset SHALL become known
only when that header passes and is confirmed, and a search at every byte finds no
header before it in the segment. A zstd seek-table entry that equals the failed frame's
`Frame_Content_Size` from a header that passes SHALL count as known. Otherwise, and for
every segment after a segment with an unknown offset, the offset SHALL be unknown, and
no unchecked size SHALL be reported as an offset.

#### Scenario: decoded offsets

| Case | Expected |
| --- | --- |
| `.tar.xz`, index intact, one block damaged | Segment 2's offset known |
| `.tar.bz2`, one block damaged | Unknown |
| BGZF, a 4 KiB zeroed region inside one member | Hinted; known once the TAR header at the predicted offset passes and is confirmed |
| BGZF, the failed member's ISIZE damaged | The header at the predicted offset fails; the walk searches from the segment's start; the offset stays unknown |
| BGZF, the ISIZE of the failed member too small by whole archive members | Another member's header is at the predicted offset; the search finds the ones before it, and lists them; unknown |
| BGZF, an odd-length gap across a member header | Unknown |
| Concatenated `.gz`, one member damaged | Unknown |
| `.gz` damaged in its last 64 KiB, zlib handed out a prefix | The prefix stays in segment 1; the lost size excludes it |

### Requirement: Segment searches are counted once per layer

The codec finder SHALL scan each gap's compressed bytes forward once, and each byte it
examines SHALL count once against `max_search_bytes`, which SHALL stay uncapped by
default. Each segment SHALL have its own forward search cursor in its decoded layer
(keyed by layer, volume and segment), and the budget SHALL be shared by all cursors. The
input fed to each trial decode SHALL also count. Bytes a structure step jumps over SHALL
NOT count. Decoding a segment SHALL NOT count against `max_search_bytes`, except what
the walk decodes ahead to confirm a hinted offset: that SHALL count, and the walk SHALL
NOT look ahead further than the budget left allows; the offset then stays unconfirmed.
When the header is not at the hinted offset, the search that follows examines those
bytes again, and they SHALL count again. When the budget runs out, step 3's
`search_limit` rule SHALL apply. With any `max_search_bytes`, `None` included, the
search SHALL also stop under that rule when the work of its trial decodes that failed
exceeds four times the bytes the finder examined plus 1 MiB; the record's message SHALL
name that bound. Each lost compressed range SHALL be one `ARCHIVE_REGION_SKIPPED` with
`reason="undecodable"`, in the layer of the codec's input.

#### Scenario: search accounting

| Case | Expected |
| --- | --- |
| `.tar.bz2` with one damaged block, `max_search_bytes=0` | Segment 1 only; one `search_limit` record, seen through `on_diagnostic`; the damage error names the limit |
| BGZF `.tar.gz` with a damaged block, whose member before it declares a size past `max_search_bytes` | The hinted offset is not looked at; the search runs from the segment's first byte within the budget |
| `.tar.bz2` with two damaged blocks | The TAR search in segment 3 starts at its offset 0 although segment 2's cursor is further on |
| `.tar.xz` with the index intact | No byte searched; the index gives the next block |
| `.tar.bz2` with one damaged block | One `ARCHIVE_REGION_SKIPPED(layer="archive", reason="undecodable")` |
| Crafted false block headers after a damaged block, default limits | One `search_limit` record whose message names the trial-work bound |

### Requirement: Salvage finds a compressed stream whose start is lost

In salvage mode, when detection finds no format and `format=` or the source name's
extension names a codec of this requirement's list, the codec's finder SHALL run from
offset 0. Segment 1 SHALL hold no bytes; `ARCHIVE_REGION_SKIPPED` SHALL cover the bytes
before the first unit found, and every later segment's offset SHALL be unknown. When no
unit is found, the open SHALL raise as it does without salvage.

When detection finds the codec but its first unit is damaged, the open probe and the
first step of a container walk SHALL NOT raise in salvage mode: segment 1 SHALL hold
what the default hands out before the damage, and the segment search SHALL start after
the failed unit's start. When detection's decode of the stream's first bytes fails on
that damage, and the extension names a TAR, CPIO or ar archive over the codec found,
detection SHALL answer, in salvage mode only, with the format the extension names.

#### Scenario: lost start of a compressed stream

| Case | Expected |
| --- | --- |
| `.tar.bz2` with its first 4 KiB deleted | TAR members from the first block found on, flagged |
| `.xz` with its first 4 KiB deleted | `data.segment-0002` and later members |
| Same file renamed `.bin`, no `format=` | Raises as today |
| `.bz2` whose first block is damaged, magic intact | Opens; `data` holds no bytes; `data.segment-0002` from the next block |
| `.tar.bz2` whose first block is damaged, no `format=` | TAR members of the later blocks |
| The same, salvage off | Raises at open as today |
