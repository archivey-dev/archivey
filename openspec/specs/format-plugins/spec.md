# format-plugins Specification

## Purpose

`archivey.formats` is the public surface a format or stream plugin is written against:
what the plugin declares, how detection and selection treat it, and the services its
reader gets for nested archives, passwords, limits and decoders.

## Requirements

### Requirement: A replacement plugin declares a built-in format and no detection

An `IndexedFormatHandler` named in `FormatPolicy(replace=)` SHALL NOT be registered. Its `format`
SHALL be the built-in `ArchiveFormat(key, StreamFormat.UNCOMPRESSED)` of the container
it replaces, the key SHALL be `ZIP`, `SEVEN_Z`, `RAR` or `ISO`, the plugin SHALL be an
indexed one, and it SHALL declare no `extensions`, `magic` or `probe`. Building the
policy SHALL refuse any other plugin with `ArchiveyUsageError`, so a bad replacement
fails before any open.

#### Scenario: replacement refusals

| Case | Expected |
| --- | --- |
| `replace={ContainerFormat.ZIP: P}`, `P.format` is `ArchiveFormat.ZIP`, no signals | Accepted |
| `replace={ContainerFormat.TAR: P}` | `ArchiveyUsageError` naming `ContainerFormat.TAR` |
| `P.format` is a plugin format, or another built-in format | `ArchiveyUsageError` |
| `P` declares `extensions`, `magic` or `probe` | `ArchiveyUsageError` |
| `P` is a sequential plugin | `ArchiveyUsageError` |
| The value is not an `IndexedFormatHandler` subclass | `ArchiveyUsageError` |

### Requirement: A sequential walk reads an archive stored inside its archive

`ForwardStream.take(n)` SHALL return a stream of the next `n` bytes, read forward from
the archive, that ends after them and raises `TruncatedError` where the archive ends
first. The next `read`, `skip`, `take` or `decompress` on the `ForwardStream` SHALL skip
what the stream left unread; a read of the stream after that SHALL raise
`ArchiveyUsageError`.

`ForwardStream.read1(n)` SHALL return at least one and at most `n` bytes of what has
arrived, wait only while none has, and return `b""` only at the end of the archive (or
for `n` of 0). The `read1` of a `take` stream SHALL do the same within its bytes, and an
archive opened on that stream SHALL be decoded from what has arrived.

`ReaderContext.open_nested(data, format)`, called from `SequentialReader.walk`, SHALL
read `data` with archivey's reader for `format` (or the caller's `FormatPolicy`
replacement for it) in one forward pass and yield one `MemberSpan` per inner member, in
the inner archive's order, its decoded data as `MemberSpan.data`. The inner reader SHALL
use the caller's config and `encoding`; what it reports SHALL go into the outer reader's
diagnostics with `member_id` as the outer listing numbers the member, when the walk
yields each span in order, and SHALL be attached to that member, while its data is read
too; its errors SHALL raise from the walk. Name checks SHALL run once, on the members
the outer listing lists. The inner reader SHALL join the outer reader's nest
(`archive-reading`, "A reader opened inside another joins its nest"): it shares
`max_metadata_bytes` through the outermost listing, charges what its listing decodes to
the enclosing listing's `max_decoded_bytes` while that listing runs, gets the
`max_decoder_memory` the open outer levels left, is held to `max_ratio` against the
outermost archive, and counts toward the nest's totals ("Limits apply per nest"). A
chain of more than nine archives, the outermost included and readers opened with
`open_archive(..., parent=)` counted too (`MAX_NESTED_DEPTH` is 8 levels below the
outermost), SHALL be refused with `UnsupportedFeatureError`.

When `data` is a `take` stream over a seekable source and random access, the inner
reader SHALL read it with random access. A member opened after the listing SHALL then
be reached without starting the outer walk again, when an idle walk is still inside
that member's inner archive.

#### Scenario: nested reads

- **WHEN** a call is made as each row says
- **THEN** it behaves as the row's Expected column says

| Case | Expected |
| --- | --- |
| A walk yields the spans of a `.tar` and a `.tar.xz`, renamed, read from a pipe | The renamed members, their bytes, no diagnostics |
| The same with random access, members opened out of order | The same bytes |
| A `.deb` or makeself file, gzip inside, its files opened in a random order after the listing | The files' bytes; one walk after the listing's; each jump back reads what it reads in the `.tar.gz` alone |
| An inner TAR header with an unknown type, third member listed | One `MEMBER_TYPE_UNKNOWN`, `member_id` 2, attached to that member |
| The same name twice across two inner archives | One `MEMBER_NAME_DUPLICATE` |
| An inner archive shorter than its `take` | The walk resumes after the taken bytes |
| A ZIP inside, read from a pipe | Its members |
| A `.tar.gz` inside a `.deb`, cut after 30 KB, from a pipe its writer keeps open | The members whose bytes have arrived |
| A 7z inside | `UnsupportedFeatureError` |
| `open_nested` called outside `walk()` | `ArchiveyUsageError` |
| A format that names itself as its inner format, 9 levels deep | `UnsupportedFeatureError` |
| An `open_nested` archive inside a reader opened with `parent=` 8 levels below the outermost | `UnsupportedFeatureError` |
| A `take` stream read after the walk moved on, one byte read before | `ArchiveyUsageError` |

### Requirement: A reader names the borders between the trees it joins

`ReaderContext.open_nested(data, format, under=..., keep_out=...)` SHALL check each
inner member against the borders the call names before it yields the member's span,
and raise `CorruptionError` naming the member for one that crosses a border. With
`under="F/"` it SHALL list each inner member under `F/` (`.` as `F/` itself) and a hard
link's `link_target` with it, and refuse a member whose name, or a hard link whose
target, extracts outside `F/` under any policy or filter, compared spelled as `F` is.
With `keep_out=("K/", ...)` it SHALL refuse a member that can reach `K/` under any
spelling that extraction or a filesystem takes for `K` (`collision_key`): by its name,
by a hard link's target, by a symlink whose target lands there, read lexically or
through the inner archive's earlier symlinks, or through a later symlink that redirects
an earlier one. With either option it SHALL refuse a member under a symlink of the
inner archive, a symlink at the path of a directory or of another symlink, and a
directory at a symlink's path. With `keep_out`, the path steps taken inside symlink
targets and in re-resolving earlier targets SHALL count against
`ListingLimits.max_members` (`ResourceLimitError`); with `under` alone no target is
resolved. A rooted folder, one with `..`, an empty one, or a single `str` for
`keep_out` SHALL raise `ArchiveyUsageError`.

`ReaderContext.read_nested(span)` SHALL return the whole data of a span `open_nested`
yielded and the span with its data served from those bytes, which count once toward
`ListingLimits.max_decoded_bytes`. A span whose data `open_nested` did not make SHALL
raise `ArchiveyUsageError`.

#### Scenario: borders

- **WHEN** a walk calls `open_nested` as each row says
- **THEN** the listing behaves as the row's Expected column says

| Case | Expected |
| --- | --- |
| `under="Payload/"`, inner `.`, `a`, a hard link `h` to `a`, a symlink `l -> a` | `Payload/`, `Payload/a`, `Payload/h` linked to `Payload/a`, `Payload/l -> a` |
| `under="Payload/"`, inner `../Bom`, `a\..\..\Bom` or `../payload/x` | `CorruptionError` |
| `under="Payload/"`, inner `l -> ..`, then `l/Bom` | `CorruptionError` naming `l/Bom` |
| `under="Payload/"`, 20 chained symlinks, `max_members=100` | Lists |
| `keep_out=("DEBIAN/",)`, inner `debian/control`, `d -> .` then `d/DEBIAN/control`, `x -> y/DEBIAN/control` then `y -> .` | `CorruptionError` |
| `keep_out=("DEBIAN/",)`, inner `usr/share/DEBIAN`, `usr/lib/libfoo.so -> libfoo.so.1` | Lists |
| `under="/Payload"`, `under="a/../b"`, `keep_out="DEBIAN/"` | `ArchiveyUsageError` |
| `read_nested` of each span of a 50 kB `.tar.xz` file, `max_decoded_bytes` 80 000 | Lists; the same bytes in a `BytesIO` raise `ResourceLimitError` |

### Requirement: An indexed reader reads an archive stored inside its archive

`ReaderContext.open_nested(data, format)` SHALL also be callable from
`IndexedReader.iter_members`, with the behavior it has from a walk: the reader yields a
`MemberRecord` of each span's member at once, in order, and inner reports carry the
outer listing's `member_id`. Called from `IndexedReader.open_member` for a member listed
from an inner archive, over the same inner archive's bytes and format, it SHALL yield
one span, the member being opened, whose `data` is that member's data. Reading the inner
archive forward to that member SHALL report nothing the listing reported. When the
member's data stream is closed, the next member opened further on in the same inner
archive SHALL carry on from that point, so a pass over the members in order reads each
inner archive once. Called from `open_member` for any other member, it SHALL raise
`ArchiveyUsageError`.

#### Scenario: nested reads from an indexed reader

| Case | Expected |
| --- | --- |
| An indexed reader lists a `.tar` and a `.tar.xz` and opens their members out of order, and again | The bytes; a hard link names its prefixed target |
| An inner TAR header with an unknown type, then every member read | One `MEMBER_TYPE_UNKNOWN`, `member_id` 2 |
| `extract_all` of a package with two payloads | Each payload read once after the listing |
| `open_nested` from `open_member` of a member no inner archive holds | `ArchiveyUsageError` |

### Requirement: A plugin unlocks an encrypted unit by handing archivey a NeedsPassword request

A plugin whose handler sets `supports_password = True` SHALL read the caller's
`password=` only through a `NeedsPassword(what, check, *, full_check=None, member=None,
then=None)` request, where `check` and `full_check` take one password and return
`(data, PasswordConfirmVerdict)`. The handler's `open` and `open_member` SHALL hand it
over by returning it with `then`; `iter_members` and `walk` SHALL hand it over by
yielding it without `then`, and archivey SHALL send `(data, verdict)` back into the
generator. archivey SHALL call `then(data, verdict)` for a returned request, and `then`
MAY return another request. archivey SHALL call `check` with one candidate at a time, in
the order the built-in readers use (the password that last unlocked a unit of this
reader first, then the static candidates, then the provider's answers, skipping any
already tried for this request), SHALL pass on the winning data with the verdict it won
with, the first `CONFIRMED` result winning at once, and when several static candidates
come back `INCONCLUSIVE` SHALL run `full_check` on each in order until one is
`CONFIRMED`. A provider answer that `check` calls `INCONCLUSIVE` SHALL go through
`full_check` when one is given, and a `REJECTED` answer SHALL lead to the next provider
call. An exception from either callback SHALL stop resolution and then go through the
plugin's `translate_exception`. A request handed over by a plugin whose handler does not
set `supports_password` SHALL be a plugin bug (`ArchiveyUsageError`), and a concrete
`password=` (a value or a list) given for its format SHALL be reported with
`PASSWORD_ARGUMENT_UNUSED`; a provider callable SHALL stay uncalled and unreported.

#### Scenario: request outcomes

| Case | Expected |
| --- | --- |
| `check` returns `(x, CONFIRMED)` for the first candidate | `then(x, CONFIRMED)` (or `(x, CONFIRMED)` sent into the walk); later candidates are not tried; the password is tried first for the next unit |
| `password=None` | `EncryptionError`: "{what} is encrypted: pass password= to read it" |
| Provider's first answer is `None` | Same as `password=None` |
| `check` returns `REJECTED` for every candidate and provider answer | `EncryptionError` from the wrong-password path: "Wrong password for {what}" |
| Every candidate reached `full_check` and came back `REJECTED` there only | Unverified-data `EncryptionError` (wrong password or damaged data) |
| `check` raises `CorruptionError` | Resolution stops; that error, after `translate_exception` |
| `check` raises `EncryptionError` | Resolution stops; that error, not a wrong-password exhaustion |
| `check` raises a library exception the plugin translates | The translated error |
| A callback returns a non-tuple, or `None` data with `CONFIRMED` | Plugin bug |
| Static `["a", "b"]`, `a` `INCONCLUSIVE`, `b` `CONFIRMED` | `b`'s data |
| Static `["a", "b"]`, `a` `INCONCLUSIVE`, `b` `REJECTED` | `a`'s data; `full_check` not called |
| Static `["a", "b"]`, both `INCONCLUSIVE`, `full_check`: `a` `REJECTED`, `b` `CONFIRMED` | `(b's data, CONFIRMED)` |
| Static `["a", "b"]`, both `INCONCLUSIVE`, `full_check` `INCONCLUSIVE` for both | `(a's data, INCONCLUSIVE)` (fallback to the first survivor) |
| No static candidates; provider answers `a` (`REJECTED` at `check`), then `b` (`INCONCLUSIVE`, `full_check` CRC fails), then `None` | Unverified-data `EncryptionError` (password or damage) |
| Two member-less requests yielded in one walk, needing different keys | Each has its own rejected set and provider attempt count |
| ARJ trial: source ends early inside a decoder pull | `TruncatedError` propagates (source-side), next password not tried |
| Static `["a", "b"]`, both `INCONCLUSIVE`, no `full_check` | `a`'s data; `a` is not promoted |
| Provider answers wrong then right, `check` always `INCONCLUSIVE`, `full_check` given | Second answer's data; `full_check` rejected the first |
| Handler without `supports_password` returns or yields a request | `ArchiveyUsageError` |
| `open_member` returns a request without `then` | Plugin bug |
| `walk` yields a request with `then` | Plugin bug |
| `then` returns a second request (headers, then data) | Resolved in turn; its `then` returns the `MemberData` |
| `then` raises | That error, after `translate_exception` |
| Handler without `supports_password`, `password="x"` | `PASSWORD_ARGUMENT_UNUSED` |
| Handler without `supports_password`, `password=provider` | No diagnostic; provider never called |

### Requirement: CONFIRMED needs evidence of at least CRC-32 strength

A plugin SHALL return `CONFIRMED` only on evidence at least as strong as a CRC-32 over 4
or more decoded bytes, or a cryptographic check of that strength. Weaker evidence (a
magic number, padding, a CRC over fewer than 4 bytes) SHALL give `INCONCLUSIVE` or
`REJECTED`. The toy test plugins and the built-in plugins SHALL follow it.

#### Scenario: strength

| Evidence | Verdict |
| --- | --- |
| gzip magic in the first decrypted block (about 2^-24) | `INCONCLUSIVE` |
| Weak pass in `check`, then CRC-32 over the whole member in `full_check` | `CONFIRMED` |
| ARJ member of 3 bytes, CRC-32 matches | `INCONCLUSIVE` |
| AES key unwrap with integrity check, decrypted `koly` block valid | `CONFIRMED` |

### Requirement: The verdict is attached to the data it covers

`MemberRecord`, `MemberSpan` and `MemberData` SHALL carry
`unlocked: PasswordConfirmVerdict | None = None`. An `is_encrypted` member SHALL be
`verified` `UNLOCKED` when listed only if its `MemberRecord` or `MemberSpan` says
`CONFIRMED`, and `NONE` otherwise until a stream of it proves more. A stream's
`MemberData.unlocked` SHALL be kept on that stream's own verification proof. Under
`INCONCLUSIVE`, a digest mismatch at the end of the stream SHALL raise the
unverified-data `EncryptionError`, and a stream closed after delivering bytes but before
its digest SHALL emit `ENCRYPTED_MEMBER_UNVERIFIED`.

#### Scenario: verification of encrypted members

| Case | Expected |
| --- | --- |
| `is_encrypted=False` | `UNLOCKED` at listing |
| `is_encrypted=True`, `unlocked=None` on the record | `NONE` at listing |
| DMG member, record `unlocked=CONFIRMED` | `UNLOCKED` at listing |
| Replaced RAR: headers confirmed, member data not yet unlocked | `NONE` at listing |
| Stream `unlocked=INCONCLUSIVE`, CRC-32 mismatch at the end | Unverified-data `EncryptionError`; link-target report `password_or_damage` |
| Stream `unlocked=INCONCLUSIVE`, CRC-32 matches | `verified` rises past `UNLOCKED` |
| Stream `unlocked=INCONCLUSIVE`, closed after 10 bytes | `ENCRYPTED_MEMBER_UNVERIFIED` |
| Stream `unlocked=INCONCLUSIVE`, digest in `MemberData.digests` mismatches | Unverified-data `EncryptionError` |
| Stream `unlocked=INCONCLUSIVE`, `checked=True` stream raises `CorruptionError` | That error, through ordinary translation (not remapped) |
| Stream `unlocked=INCONCLUSIVE`, source ends early | `TruncatedError` (not remapped) |
| Stream `unlocked=CONFIRMED`, CRC-32 mismatch | `CorruptionError` |
| Two concurrent streams of one member, one `CONFIRMED`, one `INCONCLUSIVE` | Each keeps its own verdict |

### Requirement: A plugin checks the limits of work outside the walk and the member streams

`ReaderContext.check_decoder_memory(declared, what=, counted_from=)` SHALL note
`declared` in the reader's resource usage and SHALL raise `ResourceLimitError` when it
passes `DecoderLimits.max_decoder_memory`; with `counted_from`, the message SHALL say
the count is counted from those values. `CodecCall.check_decoder_memory` SHALL do the
same for a codec, against the call's `limits`, noting in the usage of the reader the
call decodes for; a call built by hand SHALL note nowhere.
`ReaderContext.metadata_limit_error(detail)` SHALL return the listing-limit
`ResourceLimitError` for `max_metadata_bytes`, stamped as the reader's own refusal, and
SHALL raise `ArchiveyUsageError` when that limit is `None`.
`ReaderContext.skip_decoded(read, n)` SHALL decode up to `n` bytes through `read`, draw
each read's bytes from the nest's `max_nest_decoded_bytes`, ask at most one byte past
what the cap leaves, and return the bytes skipped. `ReaderContext.mark_checked(member)`
SHALL make the member's listed `verifiable` `CHECKSUM`.
`ReaderContext.charge_retained_metadata(nbytes, what=)` SHALL count `nbytes` against
`max_metadata_bytes` with what the listing holds, at any time, until the reader closes,
and SHALL raise `ResourceLimitError` when they would cross it; on a context archivey did
not build it SHALL bound the kept bytes alone. `ReaderContext.charge_listing_decoded(n)`
SHALL count `n` toward `max_decoded_bytes` while archivey opens or lists the archive
(what the open decodes is part of the first listing) and SHALL do nothing during a
member read; `decompress()` and `decompress_block()` SHALL NOT draw
that budget themselves.
`ReaderContext.check_archive_ratio(total, archive_size=, what=)` SHALL raise
`ResourceLimitError`, stamped as the reader's own refusal, when `total` passes
`max_ratio` times `archive_size` above the activation threshold, SHALL check no ratio
when `archive_size` is `None` or 0, and SHALL keep no state between calls.
`ReaderContext.register_spanning_pass(run)` SHALL make `verify_all()` call
`run(check_open)` after it reads the members and return `True`, and SHALL do nothing and
return `False` on a context archivey did not build.
`archivey.formats.is_callback_error(exc)` SHALL be true for an exception the caller's
`on_source_read` or `on_diagnostic` raised.

#### Scenario: limits outside the walk

| Case | Expected |
| --- | --- |
| `max_decoder_memory=64 KiB`, declared 128 KiB | `ResourceLimitError` naming `what`; usage notes 128 KiB |
| A codec's call, `max_decoder_memory=64 KiB`, declared 128 KiB | `ResourceLimitError`; the reader's usage notes 128 KiB |
| `max_metadata_bytes=100`, `metadata_limit_error("d")` | `max_metadata_bytes=100 (d)`, the reader's own refusal |
| `max_nest_decoded_bytes=50`, skip 200 | One read of 51 bytes, then `ResourceLimitError` |
| `read` returns `b""` after 50 of 70 bytes | Returns 50 |
| A file member marked, no `hashes` | `verifiable` is `CHECKSUM` |
| `declared` or `n` negative, a `bool` or not an `int` | `ArchiveyUsageError`; nothing noted or read |
| `max_metadata_bytes=100`, kept 60, 40, then 1 | The third `charge_retained_metadata` raises `ResourceLimitError` |
| `charge_listing_decoded(n)` during a member read | Nothing counted |
| `max_decoded_bytes=1000`, 600 charged in `open()` and 600 in the first listing | `ResourceLimitError` in the listing |
| `exclude={LZVN}`, `check_compression_allowed(LZFSE)` | `UnsupportedFeatureError`: LZFSE decodes with LZVN |
| `max_ratio=10`, threshold 1000, total 1001 of a 100-byte archive | `ResourceLimitError` whose message names `what` |
| A DMG image with partition CRC-32s, `verify_all()` | The pass runs after the members; a mismatch fails every covered file |

### Requirement: A reader source joins spans, scans past the end and passes hints

`ReaderSource.view_spans(spans)` SHALL return one seekable stream reading each
`(offset, length)` span in turn, `length` zero bytes for an offset of `None`, and
closing it SHALL close the views it made. A span that runs past the source's end SHALL
end the stream there (on a source of unknown size, reading into it SHALL raise
`TruncatedError` instead); no byte SHALL show at another span's place.
`ReaderSource.first_nonzero(start, length)` SHALL return the position in the source of
the first non-zero byte at or after `start`, within `length` bytes
(`archivey.formats.DEFAULT_TRAILING_SCAN`, 1 MiB, by default), or `None`.
`ReaderSource.max_read_hints` SHALL be 0 on a source that acts on no hint, and
`will_read(start, end)` SHALL then do nothing. `read_progress(name, size)` SHALL return
`None` when the caller passed no `on_source_read`.

#### Scenario: source helpers

| Case | Expected |
| --- | --- |
| `view_spans([(10, 4), (None, 3)])` | bytes 10 to 13, then 3 zero bytes |
| `view_spans([])` | an empty stream |
| `view_spans([(0, 3), (size - 4, 10), (0, 2)])`, size known | the first 3 bytes, then the last 4, then the end |
| A view fails part-way | the views already made are closed |
| `first_nonzero` over zeros to the end | `None` |
| A local file | `max_read_hints == 0` |
| A `.cue` sheet read with `on_source_read` | each track file's reads reported |

### Requirement: A block format decodes a block it holds whole

`ReaderContext.decompress_block(data, method, max_size=, one_stream=False)` SHALL decode
`data`, one block's compressed bytes, with archivey's decoder for `method` (a method or
a stream format `decompress` takes, other than raw `LZMA` and `LZMA2`), under the
caller's limits, isolation and `FormatPolicy`, and SHALL return at most `max_size`
decoded bytes; `one_stream` SHALL mean what it means for `decompress`. `LZ4` SHALL mean
one raw LZ4 block with no frame. A `max_size` above `max_decoder_memory` SHALL raise
`ResourceLimitError` before the decode, for every method. A block that decodes to more
than `max_size` bytes, or whose stream stops before its end, SHALL raise
`CorruptionError`. Raw `LZMA` or `LZMA2`, a `max_size` that is not an `int` of 0 or
more, and a context archivey did not build, SHALL raise `ArchiveyUsageError`.
`ReaderContext.check_compression_allowed(method)` SHALL raise `UnsupportedFeatureError`
for a method `config.formats` turns off and `PackageNotInstalledError` for one whose
library is missing or turned off, before any data is read; on a context archivey did not
build it SHALL ask the policy only. For `LZ4` it SHALL check the raw-block library only.

#### Scenario: a block call

| Case | Expected |
| --- | --- |
| A zlib block, `max_size` past its length | Its bytes |
| A zlib block that decodes past `max_size` | `CorruptionError` |
| A zlib block cut short | `CorruptionError`, not `TruncatedError` |
| A zlib block with bytes after it, `one_stream=True` | `CorruptionError` |
| `LZ4`, a raw block | Its bytes; past `max_size`, `CorruptionError` |
| `LZ4` with lz4 excluded by `exclude_libraries` | `PackageNotInstalledError` |
| A zlib bomb, `max_size` above `max_decoder_memory` | `ResourceLimitError`, nothing decoded |
| Raw `LZMA` or `LZMA2` | `ArchiveyUsageError` |
| `check_compression_allowed(LZ4)`, `exclude={LZ4}` | `UnsupportedFeatureError` |
| `check_compression_allowed(LZ4)`, `exclude_libraries={LZ4}` | `PackageNotInstalledError` |
| The same on a context archivey did not build | returns: the policy only is asked |

### Requirement: Plugin key derivation is charged to the reader's budget

`ReaderContext.charge_key_derivation(rounds)` SHALL add `rounds` to the reader's one
key-derivation budget, the same `max_key_derivation_rounds` total the built-in readers
charge, built before the plugin's `open` runs. It SHALL raise `ResourceLimitError`
before returning when the total would pass the cap, leaving the total unchanged.
`rounds` SHALL be an `int` of 0 or more.

#### Scenario: budget

| Case | Expected |
| --- | --- |
| Cap `2**25`, plugin charges `10_000` per try, 3 tries | Returns each time; resource usage shows 30 000 rounds |
| Cap `20_000`, third charge of `10_000` | `ResourceLimitError` before the third derivation; total stays 20 000 |
| Charge at `open` (DMG) | Counted on the same total |
| `rounds=0` | Returns; total unchanged |
| `rounds=-1` or `1.5` | Plugin bug; total unchanged |
| Cap `None` | Never raises |
| A nested archive inside the plugin's archive | Its own reader and budget |

### Requirement: The provider runs while no plugin code is in progress

archivey SHALL run `check`, `full_check` and `then` under the same scoped handle guard
and adapter state as the plugin call that handed over the request, entered and left
around each callback. Before each provider call archivey SHALL leave the handle guard it
holds for the request and take it again after the answer, putting back the adapter state
the request's step had set. A lock that orders the request against other work on the
reader (the walk lock a listing or a paused walk holds, an outer frame's, such as
listing finalization reading link targets) SHALL stay held: the request's owner is then
the thread holding it, the active worker for a returned request or the paused walk for a
yielded one. Every same-reader entry that would wait on that owner (listing, iteration,
member `open()`, `stream_members()`, `close()`, link-target reads) SHALL raise
`ArchiveyUsageError` at once when called from the provider's own thread or a context
copied from it, and SHALL wait for the answer when called from any other thread. No
plugin call SHALL be repeated to try a provider answer. Retry state SHALL live on the
request. When the adapter calls a hook again on its own (a data walk, a respawn, a
rewalk), it SHALL try first the saved winner of each request, keyed by the plugin call
plus the request's index in that call's chain. A replacement open SHALL try first the
winners the stream it replaces was unlocked with, even when another open has since
saved a different winner for the same request, and SHALL keep that password when
`check` does not reject it; a random-access data walk left idle SHALL be taken for a
replacement open only when it unlocked the requests it passed with those same winners.
On a fresh open a saved winner that `check` does not confirm SHALL compete with the
other passwords as the first `INCONCLUSIVE` survivor, so a password confirmed since by
another unit can win. archivey SHALL call the provider only on
the first unlock of a unit: a request from the handler's `open` (with `member=None`), a
listing walk's request, or a first open of a member (the caller's `open()`, a data walk
it starts, the first open of a lazy `stream_members()` or extraction handle). It SHALL
never call it on a replacement open of an already unlocked stream, and SHALL give a
replacement stream the new `unlocked` verdict (a respawn's `MemberData`, a data walk's
span). A replacement whose `digests`, `checked` or `bounded` differ from the first
open's SHALL be refused as a plugin bug. When resolution fails for a yielded request,
archivey SHALL close the generator and the error SHALL end the walk. Two workers needing
the provider at once SHALL be served one after the other.

#### Scenario: concurrency

| Case | Expected |
| --- | --- |
| `MemberStreams.CONCURRENT`, provider calls `reader.open(other_encrypted_member)` | Provider's own thread: `ArchiveyUsageError`, no deadlock |
| Same, after another member's stream was materialized | `ArchiveyUsageError`, no deadlock |
| Provider waits on a copied-context worker that calls `reader.open()` during first-touch listing | `ArchiveyUsageError` in the worker, no deadlock |
| Two threads open two encrypted members, provider sleeps | Provider called once at a time; both members read |
| Thread A waits on the provider for a nested member while thread B reopens another nested member | Both read; neither sees the other's reopen state |
| Provider answers wrong then right for one `open_member` | `open_member` called once, `then` once; rounds charged once per answer |
| makeself on a pipe, payload 2 needs a provider answer after payload 1's members were yielded | Walk paused at the request, provider called, walk resumed; payload 1 is not yielded again |
| makeself payload 2: every password wrong | Generator closed; wrong-password `EncryptionError` ends the walk |
| Another thread calls `reader.members()` while the walk waits on the provider | Waits, then gets the full list |
| DMG `open` returns a request | Handler `open` called once; `then` returns the reader |
| Provider calls `reader.close()` from a copied context while an `open_member` request waits on it | `ArchiveyUsageError` in the helper, no deadlock |
| Listing finalization reads an encrypted link target whose request needs the provider | Listing lock stays held for the provider call; provider's own-context `reader.members()` raises `ArchiveyUsageError`; another thread's waits |
| Toy plugin with one shared handle, two overlapping requests, `full_check` decoding on the handle | Callbacks serialized by the handle guard; provider runs with the guard released |
| Provider's own thread calls `reader.read(member)` during a paused walk | `ArchiveyUsageError`, no deadlock |

#### Scenario: calls archivey makes again

| Case | Expected |
| --- | --- |
| makeself, payload 1 unlocked by a provider answer at listing; a member of it opened later through a random-access data walk | The saved winner is tried first and unlocks it; the provider is not asked again |
| Indexed member opened `INCONCLUSIVE`; backward seek respawns it and the toy plugin's `then` now reports `CONFIRMED` | The replacement stream is checked as `CONFIRMED` |
| Same with the original `CONFIRMED` and the replacement `INCONCLUSIVE` | A digest mismatch on the replacement raises the unverified-data `EncryptionError` |
| Respawn (replacement open) inside `read()` where the saved winner no longer unlocks the unit | The wrong-password-or-unverified-data `EncryptionError` for an exhausted provider (`archive-reading`, "Confirm candidates when a weak check permits retries") from that `read()`; provider not called |
| Handle A unlocked a member with an `INCONCLUSIVE` provider answer; handle B, a fresh open of the same member, then won a different, confirmed password; A seeks back to a nonzero offset | A's respawn or data walk unlocks with A's own password and returns the bytes it returned before; B's winner and B's idle data walk are not used for it |
| Reader closed, then reopened with `open_archive` | No saved winners carried over |
| `open_member` chain: header request then data request, each won by a different provider answer; then seek to zero, provider has no more answers | Both saved winners reused; replacement stream reads |
| Fresh reader, provider only, ARJ garbled member read through `stream_members()` | Provider asked on the handle's first `read()`; member reads |
| Same pass, caller skips two garbled members and reads a third | Provider asked only for the third |
| `extract_all()` with provider only, two ARJ garbled members sharing one key, each over 4 bytes (CRC-32 confirms) | Provider called once, for the first; the confirmed password is promoted and the second reads with no prompt; both extract |

#### Scenario: ARJ trial decode failures

| Case | Expected |
| --- | --- |
| Source ends inside the packed span | `TruncatedError` propagates; no next password |
| Complete span, decoder runs out of input under a wrong key | `REJECTED`; next password tried |

### Requirement: A replacement reader receives password= when it supports passwords

A replacement plugin (`FormatPolicy(replace=)`) whose handler sets `supports_password`
SHALL receive the caller's `password=` through `NeedsPassword` like any plugin.

#### Scenario: replaced ZIP with an encrypted member

| Case | Expected |
| --- | --- |
| Replacement sets `supports_password`, correct `password=` | Member reads |
| Replacement does not set it, `password="x"` | `PASSWORD_ARGUMENT_UNUSED` with the replacement reason; member raises the plugin's own error |

### Requirement: A package adds a format through archivey.formats

The system SHALL let a package outside archivey add a read-only format by subclassing
`archivey.formats.FormatHandler` and one of `archivey.formats.IndexedReader` or
`archivey.formats.SequentialReader`, and calling
`archivey.formats.register_format()`, or being installed with a manifest that names the
handler (`format-manifest`). A plugin reader SHALL NOT subclass or see
`BaseArchiveReader`. An internal adapter SHALL present it as an ordinary
`ArchiveReader`.

#### Scenario: plugin format through the public API

| Case | Expected |
| --- | --- |
| An LHA plugin is registered; `open_archive("a.lha")` | Reader with `format.container` the plugin's name; `members()`, `open()`, `stream_members()`, `extract_all()` work |
| Same, `detect_format("a.lha")` | The plugin format |
| Same, `format_availability("lha")` | `FULL` |
| No plugin registered, `open_archive("a.lha")` | `FormatDetectionError`, as today |

### Requirement: A plugin's names are its own

A plugin SHALL name its container or stream with a `ContainerFormat` or `StreamFormat`
archivey has no constant for. Containers and streams share one namespace, because
`FormatPolicy` holds both in one set and they compare as strings. `register_format()`
and `register_codec()` SHALL refuse with `ArchiveyUsageError` a name that equals a
built-in or registered container or stream, or that `ArchiveFormat()` would read as one:
one that differs only in case or in `-` for `_`, or is a constant's name (`seven_z`).
`register_format()` SHALL refuse an extension a built-in format claims.

#### Scenario: registration refusals

| Case | Expected |
| --- | --- |
| Plugin container named `"zip"`, `"Zip"`, `"xz"`, `"raw-stream"` or `"seven_z"` | `ArchiveyUsageError` |
| Plugin codec named `"zip"` or `"z"` (archivey keeps `"Z"` for `archivey-legacy-formats`) | `ArchiveyUsageError` |
| Plugin extension `".tar"` | `ArchiveyUsageError` |
| Same plugin registered twice | `ArchiveyUsageError` |

### Requirement: Built-in detection signals outrank plugin signals

A plugin magic or probe match SHALL count only when no built-in format matched at the
same or a higher confidence. A plugin probe SHALL receive only the prefix detection
already read. A probe that raises SHALL count as no match, so one plugin cannot change
how unrelated input fails to be detected; `MemoryError` and `OSError` still propagate.
In the same way, a plugin codec's decoder that raises an exception its
`translate_exception` does not map, while detection decodes the start of the stream to
look for a container inside it, SHALL count as no container there; the open still
raises it.

#### Scenario: plugin magic does not change built-in detection

| Case | Expected |
| --- | --- |
| A plugin declares magic `PK\x03\x04`; a ZIP is detected | `ArchiveFormat.ZIP` |
| A plugin declares magic `55 AA` at 510; an isohybrid ISO is detected | `ArchiveFormat("iso")` (far magic is a signal archivey keeps for the format) |
| A plugin declares magic `MZ` at 0; a ZIP behind a PE stub is detected | `ArchiveFormat.ZIP` (the SFX scan is a built-in signal) |

### Requirement: Plugin member data is checked like built-in member data

The adapter SHALL verify every plugin member stream against the listed size and the
digests the plugin returns, and SHALL apply the built-in name normalization, name
checks, listing limits and extraction limits to plugin members. A member a plugin keeps
back to yield later and passes to `ReaderContext.hold()` SHALL count toward the listing
limits with the members already listed while it is held, and once in all after it is
yielded.

#### Scenario: plugin data checks

| Case | Expected |
| --- | --- |
| Plugin stream shorter than the listed size, read to the end | `TruncatedError` |
| Plugin returns a CRC-32 that does not match | `CorruptionError` |
| Plugin lists a member named `../x`; `extract_all` | Refused as for a built-in format |
| Three members listed, then two held with `hold()`, under `max_members=4` | `ResourceLimitError` at the second `hold()` |

### Requirement: Sequential plugins read forward-only sources

A `SequentialReader` plugin SHALL be readable from a non-seekable source in one forward
pass through `stream_members()`, iteration and `extract_all()`, with the listing limits
enforced as members arrive. The adapter SHALL own each member's data window and skip
what the caller leaves unread. On a seekable source the adapter SHALL serve random
access without an `open_member` from the plugin.
`ReaderContext.read_tail(n)` SHALL return the last `n` bytes of the archive (all of it
when it is shorter) without moving the walk's stream, and `None` where the end is not
cheap to reach (a pipe, a stream of unknown size, one whose seeks decode, an archive
inside a compression stream), in an indexed reader and on a context archivey did not
build.

#### Scenario: sequential plugin sources

| Case | Expected |
| --- | --- |
| An archive of a sequential plugin format piped to `open_archive(stream, pipe=True)`; `stream_members()` | Every member with its data, in one pass |
| `x.lha.gz` from a file; `open(member)` on the third member | Its data |
| A caller reads half of a member's stream and advances | The next member's header and data are read correctly |
| `read_tail(16)` at open, from a path | The last 16 bytes; the walk then lists every member |
| `read_tail(16)` from a pipe or in a `.gz` | `None` |

### Requirement: Sequential plugins may hand over decoded member data

A `SequentialReader` whose library decodes each member SHALL be able to yield the
member's decoded bytes as `MemberSpan.data`, with `data_length` 0. The adapter SHALL
read the member through that stream with the checks stored data gets, drain what the
caller leaves (at most one byte past a listed size) before the walk moves on, and serve
random access by walking again from the start to the member, carrying on from the last
such walk when members are opened in archive order. A walk started again SHALL yield the
same members in the same order.

#### Scenario: decoded member data

| Case | Expected |
| --- | --- |
| A pipe; `stream_members()`, each member read part-way | Every member's start, in one walk |
| A file; `open()` on members in archive order | Their data, through one walk after the listing |
| A file; `open()` on a member before the last one opened | Its data, through a walk from the start |
| Decoded data longer than the listed size | `CorruptionError` |
| Decoded data shorter than the listed size | `TruncatedError` when read |
| A second walk yields another member at the opened member's place | `ValueError` (a plugin bug) |

### Requirement: A sequential plugin may list from a header and read data on demand

A `SequentialReader` that sets `data_on_demand` lists every member from a header at the
start of the archive and hands each member's data as a `MemberSpan.data` stream that
reads the rest of the archive only when it is read. The adapter SHALL close such a
stream unread when the walk moves on instead of draining it, SHALL report the listing
as `ListingCost.INDEXED`, and SHALL drop the reports a walk started over to reach member
data makes, since the listing walk made them already.

#### Scenario: data on demand

| Case | Expected |
| --- | --- |
| An RPM whose payload does not decode; `members()` | Every member; `CorruptionError` only when a member's data is read |
| An RPM; `info.cost.listing_cost` | `INDEXED` |
| An RPM with a member reported at listing; `read()` of another member | The report once |

### Requirement: Sequential plugin formats are detected inside compression streams

Detection SHALL check registered sequential plugins' magic inside any single-file
compression stream archivey decodes (gzip, bzip2, xz, zstd and the rest, the set a
compressed TAR has) after TAR, within the prefix and budget the inner-TAR probe uses
today. A plugin with no magic SHALL be found there by its probe, run on the same decoded
prefix under the rule its probe follows on an uncompressed source: where the extension
names the plugin's format inside the compressor (`x.lha.gz`), or `always_probe_content`
is set.

#### Scenario: compressed plugin format

| Case | Expected |
| --- | --- |
| `x.lha.gz` from a file, a sequential plugin for LHA registered; `detect_format` | `ArchiveFormat("lha", StreamFormat.GZIP)` |
| No plugin registered; `x.lha.gz` | Detects as `GZ`, as today |
| A sequential LHA plugin with a probe and no magic; gzip of an archive it matches, named `x.lha.gz` | `ArchiveFormat("lha", StreamFormat.GZIP)` |
| The same bytes named `x.gz`, default config | `GZ`: the name does not let the probe run |

### Requirement: FormatInfo names a format's provider

`register_format()` and `register_codec()` SHALL take `provider=`, the name of the
distribution that ships the handler, `None` by default. A value that is not a
distribution name, archivey's own name, and the name of an installed plugin package
SHALL be refused with `ArchiveyUsageError`, with nothing registered.
`FormatInfo.provider` SHALL be that name in its normalized form (PEP 503), of the
container's plugin or else the compression's, and `"archivey"` for a built-in format.

#### Scenario: provider

| Case | Expected |
| --- | --- |
| `FormatInfo` for a format registered with `provider="Other_Dist"` | `provider` is `"other-dist"` |
| The same, registered without `provider=` | `provider` is `None` |
| A tarball inside a codec registered with `provider="toy-dist"` | `provider` is `"toy-dist"` |
| `ArchiveFormat.ZIP` | `provider` is `"archivey"` |
| `register_format(handler, provider="archivey")` | `ArchiveyUsageError` |

### Requirement: A package adds a compression format through register_codec

`archivey.formats` SHALL provide `CodecHandler` and `register_codec()`.
A handler declares a `StreamFormat` of its own as its `stream_format`, and its
`decompressor(call)` returns a decoder with the interface of `bz2.BZ2Decompressor`.
The `CodecCall` it is given SHALL carry the `size` and `properties` a format reader
passed to `ReaderContext.decompress()`, the caller's `DecoderLimits`, and, during a
detection probe only, the probe's output bound. For a ZIP member it SHALL also carry the
member's method number (`method_id`) and general-purpose flags (`method_flags`), and
`input_runs_on` SHALL be true where the input goes on after a member whose size the
reader does not know. After `register_codec()`, archivey SHALL read the format as a
single compressed file, around a TAR, around each sequential plugin format registered
before or after it, in `open_stream()` and in `ReaderContext.decompress()`, and
`detect_format`, `format_availability`, the format lists and `format=` SHALL know it.
The decoder's output SHALL be held to the decoder limits and the ratio guard, and its
end of data SHALL follow the rules of the built-in one-stream codecs (truncation, zero
padding, further streams by magic, trailing data). `FormatPolicy(providers=)` SHALL bar
the codec unless it lists its provider.

#### Scenario: a registered codec

| Case | Expected |
| --- | --- |
| `x.toy` with the codec's magic; `open_archive` | `ArchiveFormat(RAW_STREAM, "toy")`, one member, decoded bytes |
| A TAR inside the codec, no name | `ArchiveFormat(TAR, "toy")` by the inner probe |
| The same, `FormatPolicy(only={TAR, StreamFormat("toy")})` | `ArchiveFormat(TAR, "toy")`: the policy allows a pair with the codec, so its magic stays |
| A sequential plugin registered after the codec; `x.lha.toy` | `ArchiveFormat("lha", "toy")` |
| The stream cut short | `TruncatedError` |
| `ReaderContext.decompress(data, StreamFormat("toy"), size=n, properties=p)` | the decoder's `CodecCall` has `size=n`, `properties=p` and the caller's limits |
| A ZIP member of method 5 (Reduce, factor 4) | `CodecCall.method_id == 5`, `method_flags` the member's flags; `None` and `0` for a file, and for `ReaderContext.decompress` |
| A Shrink member with a data descriptor, read from a pipe | `CodecCall.input_runs_on`, `size` `None`: the decoder raises `UnsupportedFeatureError` |
| The inner-TAR probe decodes the codec | `CodecCall.probe_bound` set; `None` on a read |
| A module in `requires` missing | `FormatSupport.NONE` with the handler's install hint |
| `open_stream(format=StreamFormat("toy"))` before `register_codec()` | `ArchiveyUsageError` before the source is read, as `open_archive` refuses an unregistered format |
| `stream_format = StreamFormat.GZIP`, or a value a built-in uses | `ArchiveyUsageError` at registration |

### Requirement: A codec whose stream is a run of blocks restarts a seek at a block

A `CodecHandler` with `restart_points = True` SHALL return a decompressor with
`block_starts()` (`archivey.formats.RestartableDecompressor`), which reports each block
it begins, in the call that began it or a later one once its state is known, as a
`BlockStart` with offsets from its own first input and output byte and a
`state` that is `None`, a `bool`, `int`, `float`, `str` or `bytes`, or a tuple of those,
taking at most 256 bytes of memory by a fixed charge at least what CPython spends (a
tuple's slots counted before its items, a str that is not ASCII at 4 bytes a character),
holding no NaN float. When the stream keeps seek points, archivey SHALL keep those
blocks as seek points, and a seek SHALL build a decompressor with `CodecCall.restart`
set to the block, its offsets counted from the start of the data, and feed it the input
from the block's first byte. Of two blocks at one output offset, archivey SHALL keep the
later. archivey MAY leave out a block reported while 64 blocks that output has not
reached are held, and MAY keep a spaced subset of the blocks once the seek table passes
its entry cap (262,144) or its total for plugin block states (16 MiB), reporting
`SEEK_TABLE_THINNED`; it SHALL NOT leave out any other block that starts inside the
stream's output, after the point the decompressor started from. A decompressor that does
not match its handler's `restart_points` SHALL raise `ArchiveyUsageError`, except during
a detection probe, and so SHALL a `BlockStart` whose offsets are not non-negative
`int`s, whose `input_offset` is past the input fed so far or not past the stream's
previous block's, whose `output_offset` is before the previous block's, or whose `state`
breaks that rule, whether or not the stream keeps it. A seek SHALL start at the nearest
kept block at or before its target, or at the stream's start. A decode that reports
another input offset or state for a block archivey keeps SHALL raise `CorruptionError`.
`holds_back_errors = True` SHALL tell archivey that the decompressor returns every good
byte before damage before it raises, so archivey does not decode that part again. The
built-in bzip2, bzip3, lzop, LZ4 and Snappy codecs SHALL use the same declarations.

#### Scenario: seeking in a block codec

| Case | Expected |
| --- | --- |
| `open_stream(seekable=True)`, read to the end, seek back into block 5 | the decompressor is built with `CodecCall.restart == BlockStart(<block 5's input offset>, <its output offset>, 5)`, and the bytes match |
| the same, `seekable=False` | no decompressor is built with a `restart` |
| `restart_points = True`, the decompressor has no `block_starts()` | `ArchiveyUsageError` |
| `restart_points = False`, the decompressor has `block_starts()` | `ArchiveyUsageError` |
| `restart_points = 1` | `ArchiveyUsageError` at registration |
| an empty block, then a block at the same output offset | the later block is the seek point, on every read |
| `block_starts()` reports a negative or non-`int` offset, an input offset past the input fed, or a state that is not a small plain value, seekable or not | `ArchiveyUsageError` |
| a seek into the first block | the decompressor is built with no `restart` |
| a second decode reports a kept block at another input offset | `CorruptionError` |
| a call returns 192 one-byte blocks with their output | 191 seek points, none left out |
| every block reported only at the stream's end, after its output | each is a seek point; a seek back into block 5 restarts there |
| a block reported past its stream's output, seekable or forward | `ArchiveyUsageError` when the stream ends |
| a restart call with a plain-value state | pickles and round-trips |
| `holds_back_errors = True`, damaged block, `seekable=True` | the error raises after the good bytes, with no second decode before it |
| the same, `holds_back_errors = False` | one second decoder is built to find the bytes before the damage |

### Requirement: A codec's optional native speed-ups

A `CodecHandler` MAY list modules that only speed it up in `speedups`, a tuple of
non-empty import names sharing none with `requires`; registration SHALL refuse any
other value with `ArchiveyUsageError`. A missing `speedups` module SHALL leave the
format's support unchanged and SHALL be listed in `FormatAvailability.faster_with`, and
one the library policy turns off SHALL be listed with the policy as its reason.
`CodecCall.native(optional=True)` SHALL return `None` when none of `speedups` is
installed and allowed, SHALL otherwise build the `native` object with `libraries=`
those that are, in the handler's order, here or in a decoder child alike, and SHALL
raise `ArchiveyUsageError` for a handler with no `speedups` or a caller that passes
`libraries=`. When the object has a `libraries_used()` method, archivey SHALL list what
it returns in `backends_used` and SHALL return `None` when it returns none; without
the method, archivey SHALL list every library passed. A detection probe's decode SHALL
list none. When the object has a `libraries_failed()` method, archivey SHALL log a
warning, once per process and place (a decoder child or the caller's process), for
each library it names among those passed, and SHALL pass that library to no later
object that runs in the place where it failed; objects in the other place SHALL still
get it.

#### Scenario: optional speed-ups

| Case | Expected |
| --- | --- |
| `speedups` = installed, missing, installed, installed | the object gets the three installed, in order |
| one turned off by the policy | the object gets the others |
| none installed, or all turned off | `None` |
| `libraries_used()` returns the first | `backends_used` lists that one |
| `libraries_used()` returns none | `None` |
| no `libraries_used()` | `backends_used` lists every library passed |
| `libraries_failed()` names one | one warning; later objects in the same place are not passed it |
| it failed in a decoder child, then an object runs in the caller's process | that object is passed it |
| a missing speed-up | `FULL`, listed in `faster_with` |
| a speed-up the policy turns off | listed in `faster_with` with a reason |
| a list, an empty name, or a module also in `requires` | `ArchiveyUsageError` at registration |

### Requirement: A codec declares further-stream magics and per-frame checks

A `concatenated` `CodecHandler` MAY set `further_stream_magic`, a non-empty tuple of
non-empty `bytes`; archivey SHALL then start a further stream at bytes that begin with
any of them, instead of the offset-0 magics of `magic`, and SHALL raise
`CorruptionError` for bytes one byte off any of them. A handler MAY set `frame_check`
to a `FrameCheck(head, judge)`; archivey SHALL call `judge` with a frame's first
`head` bytes once they are known to be that frame's own, and SHALL NOT call it for a
frame shorter than `head`, except one that fills a whole read before its end. A frame
shorter than `head` that has content SHALL count as one without a check. archivey SHALL
count a read at `Verification.CHECKSUM` only when every frame with content was judged
`True`; frames judged `None` are ignored. Registration SHALL refuse with
`ArchiveyUsageError` a `further_stream_magic` that is not such a tuple, a `frame_check`
that is not a `FrameCheck` with a positive `int` `head` and a callable `judge`, and a
handler with both `frame_check` and `checks_content`. A `StreamChecksumError` from
`translate_exception` SHALL be handled as core's own whole-stream checksum failures are.
The built-in LZ4 codec SHALL use these declarations.

#### Scenario: frames and further magics

| Case | Expected |
| --- | --- |
| frame, skip frame, frame, with the skip magic in `further_stream_magic` | both frames' output |
| the same without `further_stream_magic` | the first frame's output; the rest ends the data |
| a further magic one byte off | `CorruptionError` |
| two checked frames, or with a skip frame between | `CHECKSUM` |
| one frame unchecked | `LENGTH` |
| a checked frame shorter than `head`, between checked frames | `LENGTH`, under any read size |
| a bad declaration | `ArchiveyUsageError` at registration |

### Requirement: A codec gives seek points a decode has not reached

A `restart_points` codec MAY override `CodecHandler.further_stream_restarts(head)`. For
each further stream of a `concatenated` codec, archivey SHALL call it with the stream's
first bytes (at least its magic) when the stream keeps seek points, and SHALL keep the
stream's start as a seek point where it returns `True`; a seek there SHALL build a
decompressor with no `restart`.

A `restart_points` codec MAY override `CodecHandler.seek_index(source)` with a
generator that yields a `BlockStart` for each block in the compressed data's headers
and returns the decoded size, or `None`. archivey SHALL call it at most once per
stream, only when the stream keeps seek points and a seek needs the index, and SHALL
NOT call it otherwise. archivey SHALL hand the hook `source` at offset 0 of the
compressed data and SHALL restore the source's position afterwards, also when the walk
raises. archivey SHALL take the blocks one at a time, so the walk's memory stays at the
seek-table caps (points and block-state bytes) whatever the block count. The blocks SHALL become
seek points as decoder reports do, under the same checks, thinning and
`SEEK_TABLE_THINNED` report; of blocks at one output offset, archivey SHALL keep the
last. A returned size SHALL give the stream's size. A result that is not an iterator,
a block whose offsets are not non-negative `int`s or out of order, a state that breaks
the `BlockStart` rule, a bad size, or a block past the size SHALL raise
`ArchiveyUsageError`. A decode that reports another input offset or state for an
indexed block SHALL raise `CorruptionError`. An `ArchiveyError` or an error
`translate_exception` maps, raised from the call or the walk, SHALL drop the whole
index and report `SEEK_INDEX_DEGRADED`; any other error SHALL propagate.

#### Scenario: seek points before the decode

| Case | Expected |
| --- | --- |
| `seek_index` walks the headers, `seekable=True`, seek forward into block 5 | the hook runs once; after the decompressor opened at the start, the next one is built with `restart` at block 5 |
| the same, `seek(0, SEEK_END)` | the index's size |
| `seekable=False`, read to the end | the hook is not called |
| the hook raises `CorruptionError` or a mapped error, at the call or after 6 blocks | no index, `SEEK_INDEX_DEGRADED`; the seek decodes from the start and the bytes match |
| the hook raises an unmapped error | the error propagates |
| blocks out of order, a negative offset, a bad state, a bad size, a block past the size, or a list | `ArchiveyUsageError` |
| an empty block between blocks 2 and 3, seek to 40 or to 5 | the bytes match; no `CorruptionError` |
| more blocks than the seek-table cap | a spaced subset, `SEEK_TABLE_THINNED`; memory stays at the cap |
| the index gives block 5 another state than the decode reports, read through it | `CorruptionError` |
| the index gives block 5 an input offset one byte off, same state, read through it | `CorruptionError` |
| `read(10)`, then a seek to the middle of 2,000 blocks | the bytes match; no `CorruptionError` |
| `read(10)`, a seek whose walk reads the source and raises an unmapped error, then `seek(10)` and read | the error propagates; the later read's bytes match |
| block states past the 16 MiB state cap | a spaced subset within half the cap; `SEEK_TABLE_THINNED` names the state bytes |
| two concatenated streams, `further_stream_restarts` true, read to the end, seek into the second | the decompressor is built at the second stream's start with no `restart` |

### Requirement: A codec that wraps xz decodes it with archivey's xz decoder

`CodecCall.core_decompressor(StreamFormat.XZ)` SHALL return a decompressor for one xz
stream: bytes after its end in `unused_data`, a dictionary over the call's
`max_decoder_memory` refused with `ResourceLimitError` before liblzma allocates it, the
dictionary the first block declares noted to the caller's resource usage, a block that
runs a filter the format policy excludes refused, a check liblzma cannot compute
reported with `DIGEST_UNVERIFIABLE` as for a `.xz` file, the decoder run in a decoder
child under `ProcessIsolation.NATIVE_DECODERS`, and liblzma's errors
raised as `ArchiveyError` subclasses. It SHALL give back its decoder child when its xz
stream ends, and archivey SHALL give back one it still holds when the member stream
closes, as for `CodecCall.speedup`. Any other stream format SHALL raise
`ArchiveyUsageError`. A call built by hand SHALL decode with default isolation and no
usage record.

#### Scenario: a core xz decoder inside a codec

| Case | Expected |
| --- | --- |
| a hand-built call, one xz stream then `b"tail"` | the stream's bytes; `eof`; `unused_data == b"tail"` |
| bytes that are not xz | `CorruptionError`, no `LZMAError` |
| `max_decoder_memory=8 MiB`, a 64 MiB dictionary | `ResourceLimitError` naming the cap |
| `StreamFormat.GZIP` | `ArchiveyUsageError` |
| a pbzx stream under `NATIVE_DECODERS`, closed part-way | each chunk's child is given back at close |
| a pbzx stream of five xz chunks under `NATIVE_DECODERS`, each decoder kept referenced | at most one child leased at a time |

### Requirement: A codec reports what its header stores about the compressed file

When a `CodecHandler` sets `metadata_head`, archivey SHALL call
`stored_metadata(head)` when it lists a single file of the format, with the file's
first `metadata_head` bytes, and SHALL put each field of the `StoredMetadata` it
returns that is not `None` on the member: the stored name as `raw_name` and, decoded,
as `extra[name_key]`; `modified`, `mode` and `size`; and the record's `extra`. The
member's `name` SHALL stay the one archivey gives every single file, from the
source's name. An `ArchiveyError` from the hook, or an error the handler's
`translate_exception` maps, SHALL add nothing and leave the open to proceed; so SHALL
a stored name that its `name_encoding` cannot decode; any other exception SHALL
propagate. A `StoredMetadata` SHALL refuse with `ValueError`, when it
is made, a name without a `name_key`, an unknown `name_encoding`, a negative `size`,
a `mode` with more than permission bits, and a `name_key` that `extra` repeats.

#### Scenario: a stored name, time and mode

| Case | Expected |
| --- | --- |
| `notes.txt.toym` whose record names `café.txt` under `toym.original_filename` | `name == "notes.txt"`, `raw_name == "café.txt".encode()`, `extra["toym.original_filename"] == "café.txt"` |
| the hook raises an error `translate_exception` maps | the open succeeds; no field set |
| the hook raises an error nothing maps | that error from `open_archive` |
| a name `utf-16-le` cannot decode (odd length) | no field set; the open and the read succeed |
| `StoredMetadata(mode=0o100644)` | `ValueError` |

### Requirement: A codec's probe may take a probe context

A `CodecHandler.probe` with a parameter named `context` that can be passed by keyword
SHALL be called with the detection bytes and a `ProbeContext` as `context=`; one without
SHALL be called with the bytes alone, whatever else it accepts. `ProbeContext.read_at`
and `read_available` SHALL serve the bytes detection holds first and read further only
under the detection budget, returning `None` past it, and SHALL raise
`ArchiveyUsageError` for a negative offset or length. `ProbeContext.decodes()` SHALL
decode the handed bytes with the handler's own decompressor under the caller's decoder
limits and process isolation, failing a stream that has not ended when the bytes are the
whole source. `decodes(end)` SHALL decode the source's first `end` bytes, charged to the
detection budget before they are read, and SHALL return `None` when the budget, the 1
MiB probe reach or the source does not cover them, a cached verdict included. A
`ResourceLimitError` from the context SHALL propagate out of the probe as "can't tell";
any other error SHALL be no match, logged.

#### Scenario: a probe that reads and decodes

| Case | Expected |
| --- | --- |
| a 106 KB source, probe reads its last byte | the byte; `source_length` is its length |
| `decodes()` and `decodes(len(prefix) + 100)` on a good stream | both `True` |
| the same on a damaged stream | both `False`; detection refuses the source |
| `decodes(2 MiB)` on a 1.3 MB source | `None` |
| `decodes(source_length + 1)`, whole source held or a prefix | `None` |
| `read_at(-1, 4)`, `decodes(-1)` | `ArchiveyUsageError` |
| a probe of one argument | called with the bytes alone |
| a probe `(prefix, extra=None)` | called with the bytes alone |

### Requirement: A decoder may read its input again

`CodecCall.reopen_input()` SHALL return, for a decompressor archivey builds over data
that can seek, a new, independent seekable reader of that decompressor's input from the
first byte it is fed (also after a restart) to the end of the data, past the stream's
end; reading it SHALL NOT move the decode, and it is valid only during the active
decode. It SHALL return `None` over data that cannot seek (a pipe), and for a call built
outside a decode. Brotli SHALL use it where the `brotli` package decodes, to tell bytes
after its stream (trailing data) from damage (`CorruptionError`), and over a pipe SHALL
then raise the error `brotli` gives for any byte after the stream, however the bytes
arrive.

#### Scenario: reading the input again

| Case | Expected |
| --- | --- |
| a decoder reads its input again on its first call, from a seekable source | the whole data; the read output is unchanged |
| the same from a pipe | `None` |
| `CodecCall().reopen_input()` | `None` |
| a `.br` file with bytes appended | the payload, then `ARCHIVE_TRAILING_DATA` |
| the same from a pipe | `CorruptionError` with the `brotli` package; with `archivey-speedups` as from a file |

### Requirement: A plugin asks for an archivey-speedups fast decoder by name

`ReaderContext.speedup(name)` and `CodecCall.speedup(name)` SHALL return the named fast
decoder of archivey-speedups when it can run: the package is installed and recent
enough, the caller's library policy allows it, and, for the decoders, under
`ProcessIsolation.NATIVE_DECODERS`, a decoder child can run it. The `"crc16_arc"`
and `"crc32c"` checksums SHALL follow the in-process checksum rule under every isolation
setting. Otherwise they SHALL return `None`. A name that is not a speedup SHALL raise
`ArchiveyUsageError`. `archivey.speedups` SHALL name the interface of each speedup.
archivey SHALL give back the decoder child of each object it handed out when the member
stream (for a codec) or the reader closes, and when the codec's `decompressor()` or the
reader's open raises. Each decompressor SHALL own what its call handed out, whatever its
equality or hash. `CodecCall` SHALL pickle, resolve its type hints and convert as a
plain dataclass, and a call copied with `dataclasses.replace` SHALL ask with the
caller's policy. The lookup SHALL check what can run; under `NATIVE_DECODERS`, making a
decoder or decoding a block SHALL raise `ResourceUnavailableError` when no decoder child
can start then.

#### Scenario: asking for a speedup

| Case | Expected |
| --- | --- |
| archivey-speedups installed, default config | each name returns a callable |
| `FormatPolicy(exclude_libraries={"archivey-speedups"})` | each name returns `None` |
| `ProcessIsolation.NATIVE_DECODERS` | a decoder is asked to run in a decoder child |
| the same, no decoder child can run | `"crc16_arc"` and `"crc32c"` return a callable; the decoders return `None` |
| two live decompressors that compare equal; the first stream closes | only the first one's child is given back |
| `decompressor()` or the reader's open raises after making an LZW decompressor | the child is given back before the error reaches the caller |
| `speedup("bcj2")` | `ArchiveyUsageError` |
| a reader made an LZW decompressor in a decoder child; the reader closes | the child is given back |
| the same, the object is in this process | it is closed, which does nothing: it keeps decoding |
| a reader closes its LZW decompressor when the member is done | the child is given back then, and closing again at reader close is harmless |

### Requirement: Published checks for a plugin's reader

`archivey.testing` SHALL give a plugin's author checks that need no test framework and
raise `AssertionError` (R19 of the plugin plan for the checks themselves).
`check_sample()` SHALL run every check of `SAMPLE_CHECKS` on a `FormatSample`: an
archive, the format that reads it, and its files. The checks SHALL use archivey's public
API only, take no network access, and give the same result on every run. archivey's own
format packages SHALL run them on their readers.

#### Scenario: what the checks refuse

| Reader | Check | Expected |
| --- | --- | --- |
| Raises something other than `ArchiveyError` on a damaged copy | `cut_short`, `damaged` | `AssertionError` with the exception and the place of the damage |
| Gives wrong bytes for a file of an archive that ends early, without an error | `cut_short` | `AssertionError` |
| Reads differently from a pipe or in short reads | `pipe`, `short_reads` | `AssertionError` |
| Refuses a pipe at the open with `StreamNotSeekableError` | `pipe` | Passes |
| Has a probe and no signature, and the probe refuses the format's own archive | `detection` | `AssertionError` |
| Is detected as its own format, while the sample says `detected=False` | `detection` | `AssertionError` |
| Known by its extension only, and its bytes are detected as another format; the sample says `detected=False` | `detection` | Passes |
| Raises when it is closed with a file open, or with a pass suspended | `early_close` | `AssertionError` |
| Lists or passes a file twice | `reads`, `short_reads`, `pipe` | `AssertionError` |
| Any reader that works, on an archive with no members | every check | Passes |
| Has a probe that takes a text file | `check_not_detected()` | `AssertionError` naming the kind of file |
| Any, given by a name no format goes by | `check_not_detected()` | `ArchiveyUsageError` |
| Writes a file by itself outside the destination, by an absolute name in the temporary directory or a relative one | `check_extraction_stays_inside()` | `AssertionError` with the path |
