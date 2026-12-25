# Diagnostics

## Purpose

Advisory library events as immutable, policy-controlled data: stable codes, typed
JSON-safe context, bounded retention, and lifecycle-aware aggregation across
detection, readers, streams, and extraction.

## Related specs

| Spec | Relationship |
| --- | --- |
| `archive-reading` | `reader.diagnostics` / stream-filtered views (observables) |
| `format-detection` | Standalone `FormatInfo.diagnostics`; open handoff of one collector |
| `safe-extraction` | Extraction report ranges over the shared collector |
| `access-mode-and-cost` | Runtime events must not mutate `CostReceipt` |
| `logging` | Log-record projection (WARNING, or INFO for the codes `_INFO_LOG_CODES` names); handlers run unlocked |
| `reader-concurrency` | Callbacks / providers hold no Archivey locks |

## Requirements

### Requirement: Immutable diagnostic values with stable codes and safe typed context

Every advisory event SHALL be an immutable `Diagnostic`: opaque process-local
`occurrence_id`, stable `DiagnosticCode`, human `message`,
and code-specific frozen `DiagnosticContext`. Codes are the machine contract;
messages are not stable.

Contexts are a closed typed union of JSON-safe immutable scalar/tuple values.
Raw bytes use an explicitly named base64 field. `to_dict()` on diagnostic and
context SHALL be `json.dumps`-safe without a custom encoder.

| Code | Variant and required fields |
| --- | --- |
| `MEMBER_NAME_NORMALIZED` | `NameNormalizationContext`: `kind="name_normalization"`, `archive_name`, `member_name`, `member_id`, `raw_name_base64`, `presented_name`, `normalized_name` |
| `MEMBER_NAME_FALLBACK_ENCODING` | `NameEncodingContext`: `kind="name_encoding"`, `archive_name`, `member_name`, `member_id`, `raw_name_base64`, `fallback_encoding` (the codec the fallback used, `"surrogateescape"` when bytes were kept as escapes, empty when another record named the member), `declared_encoding` (empty) |
| `MEMBER_NAME_ENCODING_MISMATCH` | `NameEncodingContext`, as above: `fallback_encoding` is the codec the fallback used, and `declared_encoding` the encoding the bytes break (`"utf-8"`) |
| `MEMBER_NAME_BIDI_CONTROL` | `MemberNameControlsContext`: `kind="member_name_controls"`, `archive_name`, `member_name`, `member_id`, `raw_name_base64`, `controls`, `field` (`"name"` or `"link_target"`: which text carries the controls; emitted once per member for each), `category="bidi"` |
| `MEMBER_NAME_ZERO_WIDTH_CHARACTER` | `MemberNameControlsContext` as for `MEMBER_NAME_BIDI_CONTROL`, with `category="zero_width"`: `controls` lists the occurrences of U+200B, U+2060 and U+FEFF |
| `MEMBER_NAME_INVISIBLE_CHARACTER` | `MemberNameControlsContext` as for `MEMBER_NAME_BIDI_CONTROL`, with `category="invisible"`: `controls` lists the other characters of Unicode category Cf that are not bidi controls (for example U+00AD, U+200C, U+200D, the tag characters) |
| `FORMAT_EXTENSION_CONFLICT` | `FormatConflictContext`: `kind="format_conflict"`, `source_name`, `extension`, `extension_format`, `detected_format` |
| `EXPLICIT_FORMAT_LISTED_EMPTY` | `UnconfirmedFormatContext`: `kind="unconfirmed_format"`, `archive_name`, `format`, `chosen_by="argument"`, `detected_format` |
| `EXTENSION_FORMAT_UNCONFIRMED` | `UnconfirmedFormatContext`: `kind="unconfirmed_format"`, `archive_name`, `format`, `chosen_by="extension"`, `detected_format=None` |
| `PROBE_FORMAT_UNCONFIRMED` | `UnconfirmedFormatContext`: `kind="unconfirmed_format"`, `archive_name`, `format`, `chosen_by="content_probe"`, `detected_format` |
| `EMPTY_ARCHIVE` | `EmptyArchiveContext`: `kind="empty_archive"`, `archive_name`, `format` |
| `ENCODING_ARGUMENT_UNUSED` | `UnusedArgumentContext`: `kind="unused_argument"`, `archive_name`, `argument="encoding"`, `format`, `reason` |
| `PASSWORD_ARGUMENT_UNUSED` | `UnusedArgumentContext`: `kind="unused_argument"`, `archive_name`, `argument="password"`, `format`, `reason` |
| `SCAN_ENTRY_VANISHED` | `ScanRaceContext`: `kind="scan_race"`, `archive_name`, `relative_path`, `entry_kind` ∈ `{"directory","entry"}` (a subdirectory the walk was about to list, or another entry) |
| `ARCHIVE_EOF_MARKER_MISSING` | `ArchiveEofContext`: `kind="archive_eof"`, `archive_name`, `format`, `expected_marker` ∈ `{"two_zero_blocks","second_zero_block","end_of_archive_block","end_of_central_directory","zip64_end_of_central_directory","end_of_archive_byte","end_of_archive_header","end_of_volume_space"}`, `expected_bytes`, `observed_bytes`, `observed_kind` |
| `ARCHIVE_TRAILING_DATA` | `ArchiveEofContext`: `kind="archive_eof"`, `archive_name`, `format`, `expected_marker` ∈ `{"zeros_to_eof","end_of_stream","directory_padding"}`, `expected_bytes=0`, `observed_bytes`, `observed_kind="nonzero"` |
| `ARCHIVE_UNLISTED_DATA` | `UnlistedDataContext`: `kind="unlisted_data"`, `archive_name`, `format`, `member_name`, `member_id` (the name and id the pass gave the entry before dropping it), `offset` (of its local header), `compressed_size` |
| `ARCHIVE_UNREAD_SESSION` | `UnreadSessionContext`: `kind="unread_session"`, `archive_name`, `format="iso"`, `sector` (the image sector that holds the other volume's primary volume descriptor; for a `.cue` sheet that hides a session, the address by the sector headers of that session's primary volume descriptor). Emitted at open by a raw CD image read from its first track without its `.cue` sheet, when the data sectors after the listed volume hold another ISO 9660 volume that the sector addresses do not place in a readable later session; and by a `.cue` sheet, when the sector addresses of a data track after the chosen one start a later session that holds a volume the sheet-less reading lists |
| `MEMBER_TIMESTAMP_INVALID` | `MemberTimestampContext`: `kind="member_timestamp"`, `archive_name`, `member_name`, `member_id`, `field` ∈ `{"modified","accessed","created","ctime"}` (the `ArchiveMember` attribute the value would have filled, in every format), `source`, `value_repr` |
| `MEMBER_HEADER_DAMAGED` | `MemberHeaderDamageContext`: `kind="member_header_damage"`, `archive_name`, `member_name`, `member_id`, `format`, `volume_index` (0-based position in a multi-volume set, not the format's volume number; `None` for a single file), `header_offset` (offset of the damaged header in its volume) |
| `MEMBER_HEADER_RECORD_SKIPPED` | `MemberHeaderRecordContext`: `kind="member_header_record"`, `archive_name`, `member_name`, `member_id`, `record`, `record_id`, `reason`, `list_truncated` |
| `SYMLINK_TARGET_UNAVAILABLE` | `SymlinkTargetContext`: `kind="symlink_target"`, `archive_name`, `member_name`, `member_id`, `reason` |
| `DIGEST_UNVERIFIABLE` | `DigestContext`: `kind="digest"`, `archive_name`, `member_name`, `member_id`, `algorithm`, `reason` |
| `SOURCE_CHANGE_UNDETECTABLE` | `SourceChangeContext`: `kind="source_change"`, `archive_name`, `protocol` (the `OpenFile` file system's first protocol), `reason` (why nothing would show a replacement of the same length) |
| `MEMBER_PATH_REFUSED` | `PathRefusedContext`: `kind="path_refused"`, `archive_name`, `member_name`, `member_id`, `policy` (the `ArchiveyFileSystem`'s `ExtractionPolicy` value), `reason` (the refusal message of the extraction check) |
| `MEMBER_DATA_IGNORED` | For a directory, `DirectoryDataContext`: `kind="directory_data"`, `archive_name`, `member_name`, `member_id`, `size` (declared; 0 when none is declared and the body is larger than an empty one of its method), `compressed_size`. For a TAR symlink or hard link, `LinkDataContext`: `kind="link_data"`, `archive_name`, `member_name`, `member_id`, `size` (declared). The only code with two context kinds |
| `MEMBER_HEADER_AMBIGUOUS` | `HeaderAmbiguityContext`: `kind="header_ambiguity"`, `archive_name`, `member_name`, `member_id`, `ambiguity` (`"both_families"`, `"repeated"`, `"global_member_field"`, `"nul_in_value"`, `"global_replaced"`, `"mixed_chain"`, `"global_in_chain"`, `"empty_value"`, `"leading_zero"`, `"field_tail"`, `"size_on_no_data"`, `"signed_checksum"`, `"magic_version"` or `"newline_in_value"` for a TAR header; `"copies_differ"` for an RPM symlink; `"zip64_unused"` for a ZIP central directory entry), `field` (the PAX keyword, or the header field for `"field_tail"`, `"chksum"` for `"signed_checksum"`, `"version"` for `"magic_version"`, `"x size"`, `"g size"`, `"L size"` or `"K size"` for an extended header's own size field; `"path"` or `"linkpath"` for a GNU long name or long link header, `"x"` for a repeated `x` header and for `"mixed_chain"`, `"g"` for `"global_in_chain"`; `"FILELINKTOS"` for `"copies_differ"`; `"uncompressed size"`, `"compressed size"` or `"local header offset"` for `"zip64_unused"`), `more_fields` (how many other fields the same shape holds for on the member; one report covers them) |
| `MEMBER_SPECIAL_FILE_HAS_DATA` | `SpecialFileDataContext`: `kind="special_file_data"`, `archive_name`, `member_name`, `member_id`, `special_file_type` ∈ `{"fifo","char_device","block_device","socket","unknown"}`, `size` |
| `MEMBER_LOCAL_HEADER_DIFFERS`, `MEMBER_LOCAL_CRC_USED` | `LocalHeaderContext`: `kind="local_header"`, `archive_name`, `member_name`, `member_id`, `field` (`"name"`, `"method"` or `"offset"` with `MEMBER_LOCAL_HEADER_DIFFERS`, `"crc32"` with `MEMBER_LOCAL_CRC_USED`), `local_raw_name_base64` (the local header's name bytes, `field="name"` only), `local_method` and `central_method` (`field="method"` only), `local_crc32` (`field="crc32"` only), `local_offset` and `central_offset` (`field="offset"` only: where the header is and where the directory's position puts it, both absolute positions in the file) |
| `ARCHIVE_OFFSET_WRAPPED` | `OffsetWrapContext`: `kind="offset_wrap"`, `archive_name`, `format`, `member_name`, `member_id` (empty and `None` for the directory), `record` ∈ `{"local_header","central_directory"}`, `stored_offset`, `corrected_offset` |
| `MEMBER_SIZE_WRAPPED` | `SizeWrapContext`: `kind="size_wrap"`, `archive_name`, `format`, `member_name`, `member_id`, `stored_compressed_size`, `compressed_size`, `stored_size`, `size` (`None` when only a read can tell) |
| `MEMBER_TYPE_UNKNOWN` | `UnknownMemberTypeContext`: `kind="unknown_member_type"`, `archive_name`, `member_name`, `member_id`, `stored_type` (the format's own spelling of the type: for TAR the typeflag byte as a one-character string, the byte read as Latin-1; for a RAR5 redirect, the type number in decimal; for a plugin format, the value its reader reports), `size` (the member's `size`; `None` for an `OTHER` member) |
| `MEMBER_NAME_DUPLICATE` | `NameDuplicateContext`: `kind="name_duplicate"`, `archive_name`, `member_name`, `member_id`, `earlier_member_id` (the latest member listed before it under the name, or under it with or without a final `/`: listing order, whatever order the archive's own index keeps), `earlier_type` and `member_type` (`MemberType` values). Emitted at listing, in every format, when a member has the name of a member listed before it and the two are not both directories. Both take part whether current or superseded by a later copy of the same name; a backend's kept older versions (a RAR file version, an ISO 9660 version) do not. Names are compared as the listing presents them: a ZIP read from a pipe compares the central directory's names, once it has read the directory |
| `MEMBER_NAME_DUPLICATE_UNEXPECTED` | `UnexpectedNameDuplicateContext`: `kind="name_duplicate_unexpected"`, `archive_name`, `member_name`, `member_id`, `format` (the format whose layout has no way to repeat a name: `"cab"` or `"xar"`). Emitted at listing by a format with no append, update or file versions, when a member has the name of an earlier one (XAR compares normalized names; CAB compares the stored bytes, since a known writer lists one file under two spellings); the same member also reports `MEMBER_NAME_DUPLICATE`. CAB and XAR emit it (XAR not when both are directories); another format with no way to repeat a name may adopt it |
| `MEMBER_READERS_DISAGREE` | `ReaderDisagreementContext`: `kind="reader_disagreement"`, `archive_name`, `member_name`, `member_id`, `shape` (`"file_named_as_directory"`, `"link_name_on_file"` (the header's field or a PAX `linkpath` on a regular file), `"star_prefix"` or `"gnu_prefix_bytes"` for a TAR header; `"hardlink_to_symlink"` in every format with hard links; `"nul_in_name"` in every format; `"directory_attribute_without_slash"` for a ZIP entry; `"file_only_in_joliet"`, `"file_only_in_iso9660"` or `"file_only_in_udf"` for a file an ISO image's Joliet, plain ISO 9660 or UDF tree holds and its listed tree does not, with `member_name` its path in that tree and `member_id` `None`) |
| `ENCRYPTED_MEMBER_UNVERIFIED` | `EncryptedVerificationContext`: `kind="encrypted_verification"`, `archive_name`, `member_name`, `member_id`, `check`, `reason` |
| `SEEK_INDEX_DEGRADED` | `SeekIndexContext`: `kind="seek_index"`, `archive_name`, `member_name`, `member_id`, `codec`, `scan`, `error_type` (the failing exception's class name, or `"SeekIndexContradicted"` for an index a decode proved wrong) |
| `SEEK_TABLE_THINNED` | `SeekTableThinnedContext`: `kind="seek_table_thinned"`, `archive_name`, `member_name`, `member_id`, `codec`, `scan` |
| `STREAM_REWIND_REDECOMPRESSES` | `StreamRewindContext`: `kind="stream_rewind"`, `archive_name`, `member_name`, `member_id`, `codec`, `from_offset`, `to_offset`, `accelerator` |
| `SOLID_OPEN_REDECOMPRESSES` | `SolidReopenContext`: `kind="solid_reopen"`, `archive_name`, `member_name`, `member_id`, `bytes_again` |

(`str | None` / `int | None` as in the typed variants.) `DiagnosticContext` is exactly
this union — no backend-defined variants. `observed_kind` ∈
`{"absent","short","nonzero"}`. `expected_marker` is symbolic (`"two_zero_blocks"` for
the trailer check; `"second_zero_block"` for a TAR trailer whose first block is zero and
ends the members and whose second block is full and non-null, with
`observed_kind="nonzero"` and both byte counts 512, where every member is listed;
`"end_of_archive_block"` for a RAR5 archive or volume that ends without its
end-of-archive block, with `format="rar"`, `observed_kind="absent"` and both byte counts
0, or whose end-of-archive block fails its header CRC, with `observed_kind="nonzero"` (a
block is there, but it is not a valid end block), `observed_bytes` the offset where that
block starts in its volume (counted from that volume's first byte, unlike member
offsets, which count across the whole set; the message names the volume), and
`expected_bytes` 0; `"end_of_central_directory"` for a ZIP end record that does not
match the archive, with `format="zip"`: `observed_kind="nonzero"` when its entry count
differs from the central directory's (`observed_bytes` the record's offset,
`expected_bytes` 0), or `observed_kind="short"` when its comment length runs past the
end of the file (`expected_bytes` 22 plus the declared comment length, `observed_bytes`
the bytes from the record to the end of the file); `"zip64_end_of_central_directory"`
for a ZIP64 end record a locator announces that is missing or does not match it, the
classic record used instead (`observed_kind="absent"`, `observed_bytes` the locator's
offset, `expected_bytes` 0); `"end_of_archive_byte"` for an LHA archive that ends
without the zero byte after its last header (`format="lha"`, `observed_kind="absent"`,
`expected_bytes` 1, `observed_bytes` 0); `"end_of_archive_header"` for an ARJ archive
that ends without its 4-byte end header (`format="arj"`, `observed_kind="absent"`,
`expected_bytes` 4, `observed_bytes` 0); `"zeros_to_eof"` for the trailing-bytes check
after an archive's end (a TAR trailer, a 7z next header or last packed stream, whichever
is later, a RAR end-of-archive block, an ISO image's volume space and partitions, a ZIP
end record and its declared comment, or an LHA end byte or ARJ end header, after either
of which 0x1A also counts as padding), whose `format` names the archive format and whose
`observed_bytes` is the offset of the first non-zero byte past that end;
`"end_of_stream"` for bytes after a compressed stream's end, whose `format` is the codec
name, such as `"gzip"`, and whose `observed_bytes` is the offset of the first non-zero
byte after that end). `member_id` MAY be `None` only before registration. `controls`
SHALL be the comma-joined `U+XXXX` spellings of the bidi codepoints found, in the order
they occur, so a caller can tell an override from a mark without re-scanning the name.
`chosen_by` ∈ `{"argument","extension","content_probe"}`; `detected_format` is `None`
when detection refuses the bytes outright.

`PROBE_FORMAT_UNCONFIRMED` is a **separate code**, not a widening of
`EXTENSION_FORMAT_UNCONFIRMED`. The two describe different provenance and fire on
different events: the extension code keys on `detected_by="extension"` **and an empty
listing or a decode failure** (see `error-handling`, *A decode failure on an
extension-only format names its provenance*); the probe code keys on **probe-only
provenance** — `detected_by="content_probe"` with nothing corroborating the claim (no
matching extension, no inner-TAR upgrade, no self-checking header) — **and a decode
failure**. A probe-only read failure MUST NOT double-report under the extension code.

**Confidence is not part of that trigger.** The probe code fires on a probe-only failure
at *any* `DetectionConfidence`, so an LZMA Alone hit (always `PROBABLE`) and a
compressed-first Brotli hit (`PROBABLE`) are stamped exactly as an uncorroborated
`GUESS` hit is. Confidence grades how strong the evidence looked; this code answers
whether anything independent corroborated it. Keying the diagnostic on confidence left
53% of measured fabrications unsignalled, and made a probe's confidence value double as
a switch for error behaviour. This matches `error-handling`'s `format_unconfirmed`, and
the two SHALL agree by construction: the diagnostic is emitted while stamping that
attribute, never on a separate test.

`ExtractionOutcomeContext`, `NameCollisionContext` and `NameSanitizedContext` SHALL
NOT exist: per-member extraction outcomes are carried by `ExtractionResult` (see
`safe-extraction`), not by this channel.

No diagnostic surface SHALL contain passwords, candidates, provider returns, keys,
KDF material, or decrypted secrets. `PASSWORD_ARGUMENT_UNUSED` therefore records
that a password argument was supplied and unused — never how many candidates, and
never any candidate value.

Copies on multiple surfaces MAY share `occurrence_id` by value; object identity
and cross-run id stability are not promised.

`ENCRYPTED_MEMBER_UNVERIFIED` SHALL be emitted when a member of an encrypted unit is
closed before its declared digest was reached **and** the password behind those bytes
was accepted on a check weaker than that digest. `check` names what accepted the
password (`"weak_open_check"`, `"confirm_budget_exhausted"`); `reason` names why the
digest was not reached (`"partial_read"`, or `"seek"` when a seek left it unreached: a
read skipped bytes past the hashing frontier and no read from it reached the end, or the
stream was closed while parked past it; a WinZip AES HMAC survives seeks, so there
`"seek"` means only that a failed seek left the position unknown). It SHALL NOT be
emitted for a partial read whose password was confirmed against an integrity anchor —
that restates what the caller already knows, which the admission clause refuses. Nor
SHALL it be emitted for a stream closed before any read returned bytes, since nothing
unchecked was delivered.

#### Scenario: value-model matrix

| Case | Expected |
| --- | --- |
| Name normalization | `MEMBER_NAME_NORMALIZED` + typed JSON-safe context; no backend/mutable mapping |
| Same occurrence on aggregate + member | Same `occurrence_id`; value equality; no object-identity promise |
| Encrypted symlink unavailable | May use reason `"password_required"` (or `"password_or_damage"` when a ZIP or RAR 2.9-4 target's data failed its check under an unconfirmed password) + member name; no secret material |
| Member blocked by a universal/policy check | No diagnostic; a `BLOCKED` `ExtractionResult` is the whole record |
| `password=["a","b"]` on a format with no encryption | `PASSWORD_ARGUMENT_UNUSED`; context carries no candidate value and no count |
| Non-zero byte within 1 MiB past a complete TAR trailer | `ARCHIVE_TRAILING_DATA` sharing `ArchiveEofContext`; distinguished by `expected_marker` |
| Non-zero byte within 1 MiB past a 7z archive's end (next header or last packed stream) | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="7z"` |
| Non-zero byte within 1 MiB past a RAR volume's end-of-archive block | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="rar"`, once per volume |
| Non-zero byte within 1 MiB past an ISO image's volume space and listed partitions | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="iso"` |
| Non-zero byte within 1 MiB past the end a cabinet's header declares, outside the signature the header points at; or, for a cabinet stored in a Windows program, the same past the program, outside its certificate table | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="cab"` |
| Non-zero byte within 1 MiB past the last heap byte a XAR or package's table of contents names, a stapled notarization ticket and libarchive's copy of the table's first bytes not counted | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="xar"` |
| Non-zero byte past a ZIP end record and its declared comment | `ARCHIVE_TRAILING_DATA` with `expected_marker="zeros_to_eof"` and `format="zip"` |
| A ZIP read from a pipe holds a local entry its central directory does not list | `ARCHIVE_UNLISTED_DATA` naming the entry; the entry is dropped from the listing, as the seekable read never sees it |
| A raw CD image read without its `.cue` sheet whose sector addresses place no readable later session holds another ISO 9660 volume in the data sectors after the listed one, within 1 MiB | `ARCHIVE_UNREAD_SESSION` naming the volume's sector, and no `ARCHIVE_TRAILING_DATA` for those sectors; the listing is the first track's |
| A raw CD image read without its `.cue` sheet whose sector addresses place a later session with a volume | That session is listed; no `ARCHIVE_UNREAD_SESSION` |
| Non-zero bytes after a single-file codec's stream | `ARCHIVE_TRAILING_DATA` with `expected_marker="end_of_stream"` and the codec name as `format` |
| Probe-only single-file read raises, uncorroborated `GUESS` | `PROBE_FORMAT_UNCONFIRMED` with `chosen_by="content_probe"` |
| Probe-only single-file read raises, uncorroborated **`PROBABLE`** (compressed-first Brotli) | `PROBE_FORMAT_UNCONFIRMED` too — **changed**; confidence is not the trigger |
| Probe-only **LZMA Alone** read raises (always `PROBABLE`) | `PROBE_FORMAT_UNCONFIRMED` — **changed**; previously unsignalled |
| Extension-only empty listing | Still `EXTENSION_FORMAT_UNCONFIRMED` only — unchanged |
| Extension-only read raises (zeros named `backup.gz`) | `EXTENSION_FORMAT_UNCONFIRMED` with `chosen_by="extension"`, `detected_format=None`; no `PROBE_FORMAT_UNCONFIRMED` |
| Probe + `.br` (`PROBABLE`) read raises | No `PROBE_FORMAT_UNCONFIRMED` — the format was corroborated, and corroboration is still what matters |
| Probe hit upgraded to `TAR_*` by the inner-TAR probe, read raises | No `PROBE_FORMAT_UNCONFIRMED` — the upgrade is independent corroboration |
| Probe-only read succeeds | No diagnostic |

#### Scenario: encrypted-member verification matrix

| Case | Expected |
| --- | --- |
| ZipCrypto member, candidate accepted on the header check byte, stream closed before EOF | `ENCRYPTED_MEMBER_UNVERIFIED` (`check="weak_open_check"`, `reason="partial_read"`) |
| 7z LZMA2, CRC at 200 MiB, correct password, stream closed before EOF | `ENCRYPTED_MEMBER_UNVERIFIED` (`check="confirm_budget_exhausted"`) |
| 7z store+AES, CRC at 200 MiB, correct password, stream closed before EOF | No diagnostic (walked to the CRC) |
| 7z store+AES, no CRC, single candidate, stream closed before EOF | `ENCRYPTED_MEMBER_UNVERIFIED` (`check="confirm_budget_exhausted"`) |
| Encrypted member whose password was confirmed against an integrity anchor, stream closed before EOF | No diagnostic |
| Encrypted member read to EOF | No diagnostic; the digest decides |
| Unencrypted member, stream closed before EOF | No diagnostic |

#### Scenario: A malformed optional member-header record is reported, not raised

- **WHEN** a backend drops an optional metadata record inside a member header, or in a
  header that belongs to one member (a RAR 1.5-4 `UOW` owner header), because it could
  not be parsed, and lists the member without it
- **THEN** it SHALL emit `MEMBER_HEADER_RECORD_SKIPPED` with
  `MemberHeaderRecordContext`, attached to that member
- **AND** `record` SHALL name the record as the format names it, and `record_id` SHALL
  carry the format's numeric type where it has one, so a record the backend cannot name
  is still identifiable
- **AND** the field the record would have populated SHALL be absent rather than
  partially written: a dropped record never changes a value, it only fails to set one

### Requirement: Exact bounded diagnostic summaries

`DiagnosticSummary` snapshots SHALL expose `total_count`, exact per-code `counts`,
retained occurrences in emission order, and `dropped_count`. Counts include every
emitted event regardless of disposition/retention, so they add up to `total_count`,
and the constructor SHALL refuse counts that do not with `ArchiveyUsageError`.
`dropped_count` = aggregate occurrences not retained.

Each standalone detection, reader lifetime, top-level extraction, or standalone
stream SHALL enforce one `ArchiveyConfig.max_retained_diagnostic_references`
budget (default 256) across every library-retained reference for that collector.
Aggregate retention = one slot; one eligible object attachment = another.
Order: aggregate first, then most-specific attachment. No attachment without a
retained aggregate. Exact counters do not consume slots.

Snapshots are freshly created, bounded, never mutated. Caller-retained snapshots
and caller-created member copies are outside the library budget, and so is the record
a random-access member walk keeps until it ends so that a walk started over can
replay its diagnostics (`archive-reading` §Each member is listed once per reader).

**Watermark and scope (implementer):** an internal operation watermark consumes no
slot and copies no occurrence; a ranged summary computes counter deltas and selects
from already-retained aggregate entries. A scope does the same for the emits made on
one thread while it is entered: it keeps its own exact counters, and its summary
selects the retained aggregate entries tagged with it. A call whose result reports
its own diagnostics on a reader that other threads use at the same time uses a
scope, so their emits stay out of its report: `extract_all()` enters one for the
whole call, and a reader-owned member stream enters its own on every `read`, `seek`
and `close`, on whichever thread makes the call. `stream.diagnostics` is therefore
that stream's own reads, not everything the reader emitted after it opened.

#### Scenario: retention matrix

| Case | Expected |
| --- | --- |
| Member diagnostic, ≥2 slots left | Aggregate + member attachment; 1 slot → aggregate only |
| Budget exhausted, more events | No further detail/attachment; counts stay exact |
| `before = reader.diagnostics`, more events, `after = …` | `before` unchanged; `after` includes later counts in order |

### Requirement: Lifecycle-aware aggregation and attachment

The system SHALL own diagnostic aggregation per lifetime as follows:

| Lifetime | Collector ownership |
| --- | --- |
| Standalone `detect_format` | One collector; final summary on `FormatInfo` |
| `open_archive` + auto-detect | Prospective-reader collector created before detection, passed in, owned by successful reader — no seed/merge/replay/copy. Same counters, retained tuple, ids, order, one-time budget charges |
| Reader-owned stream | Operation-filtered view over the reader collector (no second aggregate retain) |
| Standalone stream | Own stream-lifetime collector |

Attachment rules:

- Natural member-metadata diagnostics MAY attach to `ArchiveMember.diagnostics`
  under the shared budget.
- `ExtractionResult` has **no** diagnostics field, and no per-member extraction
  outcome is emitted as a diagnostic at all: `status`, `error`, `requested_path`,
  `presented_name` and the failure-group fields are the whole record.
- Detection conflict attaches to `FormatInfo`.
- Runtime rewind, seek-index degradation, scan race, archive EOF: aggregate-only —
  never attached to frozen `CostReceipt` or `ArchiveInfo`.

`ExtractionReport.diagnostics` SHALL remain a real summary: reading an archive during
extraction still emits reading diagnostics (invalid timestamps, unresolvable symlinks,
unverifiable digests, rewinds), and those stay in the aggregate. What leaves the
channel is the per-member *extraction outcome*, not everything observed while
extracting.

#### Scenario: lifetime matrix

| Case | Expected |
| --- | --- |
| `open_archive` detects conflict, opens reader | One collector/budget; conflict one aggregate slot; visible on reader summary; no copy |
| `open_archive` then `extract_all()` | Report is that call's own emits (its scope); detection and open diagnostics, and other threads' emits meanwhile, stay on `reader.diagnostics` |
| Reader-owned stream rewinds | On stream op snapshot + cumulative reader; `CostReceipt`/`ArchiveInfo` unchanged |
| Extraction hits a member with an invalid timestamp and a blocked member | Timestamp diagnostic in the report summary; the block appears only as a `BLOCKED` result |

### Requirement: Complete per-code policy and delivery contract

The system SHALL provide a frozen `DiagnosticPolicy` with two keyword-only code sets,
`ignore` and `raise_on`. A code in `raise_on` resolves to `RAISE`, a code in `ignore` to
`IGNORE`, and every other code to `COLLECT`. The only dispositions SHALL be `IGNORE`,
`COLLECT`, and `RAISE` (no logger matching). The dispositions are the contract's
vocabulary, not a public type: a caller reads a policy through its two sets, and the
policy SHALL NOT expose a resolve method or a disposition enum.

```python
DiagnosticPolicy(*, ignore: Iterable[DiagnosticCode | DiagnosticCodeStr] | None = None,
                 raise_on: Iterable[DiagnosticCode | DiagnosticCodeStr] | None = None)
policy.ignore: frozenset[DiagnosticCode]
policy.raise_on: frozenset[DiagnosticCode]
```

`DiagnosticCodeStr` SHALL be a `Literal` of every code's value and its dash form, as the
other enum arguments' aliases are, so a type checker rejects a misspelled code. The test
suite SHALL fail when a code is added without its spellings.

Each argument SHALL accept any iterable of codes, a code's name or value as a string
included, and the field SHALL hold a `frozenset` of members, so a caller builds a policy
with set operations on the public code sets. A code in both sets SHALL raise
`ArchiveyUsageError`: keyword arguments have no order, so neither can win, and keeping
either silently drops what the other asked for. A bare string SHALL raise
`ArchiveyUsageError` rather than be read as a set of characters, and so SHALL a mapping
(it iterates as its keys, so the removed `{code: disposition}` shape would drop every
disposition) and a single code where a set was meant. There SHALL be no
default disposition other than `COLLECT`: "raise on everything but X" is
`raise_on=frozenset(DiagnosticCode) - {X}`.

| Disposition | Counts | Retain/attach | Log record | Callback | Raise |
| --- | --- | --- | --- | --- | --- |
| `IGNORE` | yes | no | no | no | no |
| `COLLECT` | yes | budget permitting | yes | if configured | no |
| `RAISE` | yes | budget permitting | yes | if configured | `DiagnosticRaisedError` |

Per event: validate typed payload → resolve policy → under collector lock allocate
id, build immutable value, update counts/retention → **release all locks** → log →
synchronous callback on calling thread → escalate. Logs/callbacks see
already-updated state, in emission order. The log record is WARNING, except for the codes
in `archivey.diagnostics._INFO_LOG_CODES`, which log at INFO: they report the caller's
access pattern rather than the archive, or a shape of ordinary archives that only a
caller comparing readers asks for (`logging` spec).

| Failure | Behavior |
| --- | --- |
| Logging-handler exception | Propagates; blocks later callback/escalation |
| Callback exception | Propagates unchanged; not under `OnError.CONTINUE`; blocks later `DiagnosticRaisedError`; operation still halted |

No collector/reader/stream/backend/registry lock while calling handlers/callbacks.
Callbacks MAY read snapshots; same-emitting-reader/stream operational reentry is
rejected: the reader's operation gate raises `ArchiveyUsageError`
(`dev-docs/topics/concurrency.md`), and a re-entrant call that gets as far as emitting a
diagnostic of its own raises `ArchiveyUsageError` from the collector; other readers OK.

**Deduplication is a presentation concern; escalation is not.** Where a code is
documented as recorded *at most once* per stream or per reader, that bound SHALL apply to
counting, retention, logging and callbacks only. The configured policy SHALL be evaluated
on **every** occurrence, so a `RAISE` disposition raises on the second and later
occurrences as well as the first: a report reader wants bounded, readable output, while a
caller who asked to be stopped wants to be stopped, and a guard that disarms after firing
once is not a guard.

This SHALL be the rule for **every** once-per-stream code, not a per-code exception, so
that a future deduplicated code inherits an answer rather than the question. The
collector SHALL expose a way to evaluate a code's policy without recording an occurrence;
the deduplication bookkeeping itself lives with the emitter, which is what knows the scope
("this stream").

**An operation that cannot unwind raises once, when it can.** A stream operation that
emits from inside a decode or an index scan (a read, seek or size query on a
decompressing stream) SHALL hold what an emit or an escalation-only evaluation would
raise, a callback's or a logging handler's exception included, and raise the first
error it held once its own
state is consistent. Each occurrence is still evaluated and delivered as above. The
operation raises at most once: a later occurrence in the same operation that would also
raise is evaluated, and delivered if it is recorded, but not raised. The next operation
evaluates afresh.

#### Scenario: policy / delivery matrix

| Case | Expected |
| --- | --- |
| Code → `IGNORE` | Count++; no retain/attach/log/callback/raise |
| Same code in `ignore` and `raise_on` | `ArchiveyUsageError` at construction |
| `ignore="archive_trailing_data"` (bare string) | `ArchiveyUsageError` at construction |
| `ignore={ARCHIVE_TRAILING_DATA: RAISE}` (a mapping) | `ArchiveyUsageError` at construction, naming both sets |
| `raise_on=STRICT.raise_on - {ARCHIVE_TRAILING_DATA}` | Same as built from `ARCHIVE_INTEGRITY_CODES`; the field is a `frozenset` |
| `raise_on=ARCHIVE_INTEGRITY_CODES - {ARCHIVE_TRAILING_DATA}` | `STRICT` except that code, which is collected |
| Callback reads `reader.diagnostics` | Sees current event counted/retained; no lock held |
| Callback raises during `RAISE` | Callback error propagates; no replacement `DiagnosticRaisedError`; no `OnError.CONTINUE` |
| Callback starts op on same emitting reader | `ArchiveyUsageError` from the reader's operation gate |

#### Scenario: deduplicated code policy matrix

| Case | Expected |
| --- | --- |
| Once-per-stream code, second qualifying occurrence, policy `COLLECT` | No second count, retention, log or callback |
| Once-per-stream code, second qualifying occurrence, policy `RAISE` | `DiagnosticRaisedError` raised again; still no second record |
| Once-per-stream code, second qualifying occurrence, policy `IGNORE` | Nothing happens |
| Two occurrences inside one deferring stream operation, policy `RAISE` | The operation raises once, with the first error held; the second is delivered if recorded, not raised |
| Escalation-only evaluation | Never appears in `retained`, never changes `counts`, never logs or calls back. The raised `DiagnosticRaisedError` still carries a full `Diagnostic` describing *this* occurrence — the caller being stopped should see the event that stopped them, not the first one |

### Requirement: Complete initial warning taxonomy

The initial `DiagnosticCode` set SHALL cover the library's advisory emissions via
the codes in the closed table above. Multiple call sites share a code only with the
same machine meaning; typed context distinguishes variants.

**No advisory SHALL be log-only.** Every condition the library reports as advice to
the caller SHALL be emitted through the central diagnostic path with a code, so it is
queryable on `reader.diagnostics` and escalatable by `DiagnosticPolicy`; the log
record is the projection of that emission, never a substitute for it.

That rule is a floor. The following two clauses are its ceiling, and a proposed code
SHALL satisfy both.

**Admission.** A `DiagnosticCode` SHALL report something the caller could not have
determined from the declared contract of the call, and can act on. It MAY describe a
property of the archive, or an outcome of the caller's request meeting the archive —
the archive-versus-caller distinction is descriptive and SHALL NOT be used as an
admission test. It SHALL NOT restate advice the API surface already carries.

**Placement.** When an operation returns a structured per-item report, that report
SHALL be the authoritative and sole carrier of per-item outcomes; the diagnostics
channel carries only facts with no return-value home. A fact SHALL have exactly one
authoritative channel. Where a fact would otherwise be reported twice, the return
value wins and the code SHALL NOT exist.

Where relocating a fact out of this channel would remove a caller's ability to be
stopped by it, the owning capability SHALL provide a named opt-in rather than
retaining the code for its escalation alone (see `safe-extraction`'s `AbortOn`).

No unused future codes reserved.

#### Scenario: taxonomy coverage

| Case | Expected |
| --- | --- |
| Advisory path that formerly logged only | Emits one of the initial codes through the central path |
| Member name containing a bidi formatting control | `MEMBER_NAME_BIDI_CONTROL` on the aggregate, not only a `logger.warning` |
| Member name containing a zero-width space, so `invoice.pdf` and `invoice<U+200B>.pdf` extract side by side | `MEMBER_NAME_ZERO_WIDTH_CHARACTER` naming U+200B; `STRICT` raises it, the default policy extracts both |
| Member name containing a zero-width joiner, as in an emoji sequence | `MEMBER_NAME_INVISIBLE_CHARACTER` naming U+200D; `STRICT` does not raise it |
| Member name containing a bidi control, a zero-width space and a zero-width joiner | One diagnostic of each of the three codes, each naming only its own characters; no character is reported under two codes |
| Proposed code restating a `CostReceipt` fact already returned at open time | Refused by the admission clause |
| Proposed code for a per-member outcome of an operation that returns a per-item report | Refused by the placement clause; the fact belongs in the result |
| A caller wants to be stopped by a fact that placement moved into a return value | A named opt-in on the owning capability, not a retained code |

### Requirement: Report unused explicit arguments as diagnostics

When an explicit argument is a **resource offered for use if needed** rather than an
assertion about the archive (see `archive-reading`), `open_archive()` SHALL accept it
and, when the resolved backend cannot act on it, SHALL emit one diagnostic naming the
argument. It MUST NOT raise.

| Condition | Code | `reason` |
| --- | --- | --- |
| Caller passed `encoding=` and `ReadBackend.USES_ENCODING` is `False` | `ENCODING_ARGUMENT_UNUSED` | why the backend decodes names another way, or that a replacement reader (`FormatPolicy(replace=)`) does not apply one |
| Caller passed a concrete `password=` (a single value or a sequence) and `ReadBackend.SUPPORTS_PASSWORD` is `False` | `PASSWORD_ARGUMENT_UNUSED` | that the format carries no encryption, or that a replacement reader takes no password |

Each SHALL be emitted **at most once per `open_archive()` call**, before the reader is
returned, so a caller can inspect `reader.diagnostics` without listing anything.

`password=` SHALL open identically in all three forms (a single value, a sequence of
candidates, a provider callable) on a format with no encryption: accepted, never
consulted. A single value or a sequence SHALL record one diagnostic. A provider callable
SHALL record none: it offers a password only if asked, and a format with no encryption
never asks, so no password was supplied. (The CLI passes a provider on every run.) A
wrong password on an *encrypted* archive is unaffected and still raises.

#### Scenario: unused argument matrix

| Case | Expected |
| --- | --- |
| `open_archive(sevenzip, encoding="cp500")` | Opens; one `ENCODING_ARGUMENT_UNUSED`; names unchanged |
| `open_archive(iso, encoding="cp500")` | No diagnostic; UTF-8 names unchanged, and the encoding applies to a Rock Ridge or plain name that is not valid UTF-8 |
| `open_archive(zip, encoding="cp500")` | No diagnostic; UTF-8 names unchanged, and the encoding applies to an unflagged name that is not valid UTF-8 |
| Auto-detected open with no `encoding=` on a backend that ignores encoding | No diagnostic |
| `open_archive(tar, password="p")` / `password=["a","b"]` | Both open; one `PASSWORD_ARGUMENT_UNUSED` each; no `ArchiveyUsageError` |
| `open_archive(tar \| gz \| directory, password=lambda r: "p")` | Opens; no `PASSWORD_ARGUMENT_UNUSED`; the provider is never called |
| `open_archive(zip, password="p")` with ZIP replaced by a plugin | Opens; one `PASSWORD_ARGUMENT_UNUSED` whose message and `reason` name the replacement reader, not the format |
| Wrong password on an encrypted ZIP | Unchanged: `EncryptionError` |

### Requirement: Report an empty listing as a diagnostic

When a member listing completes **without error** and contains **zero members**, the
system SHALL emit `EMPTY_ARCHIVE` exactly once per reader, whatever the format. It MUST
NOT raise: an empty tar is *all zeros*, so no predicate over the bytes separates one from
a zero-filled junk file and any "zero members is an error" rule rejects a file `tar(1)`
itself produces.

The system SHALL NOT restrict the accepted lengths to the canonical ones either. GNU
tar's `-b` blocking factor makes **every** block-aligned zero length a legitimate empty
archive — `tar -b 64 -cf e.tar --files-from /dev/null` emits 32768 zero bytes,
byte-identical to a 32 KiB junk file and listed by `tar -tvf` without error. The two
sizes seen in practice are 1024 (Go `archive/tar`, hence the Docker/OCI empty layer) and
10240 (GNU tar default, Python `tarfile`); a rule admitting only those would emit a false
advisory against valid `-b` output while still being unable to refuse anything.
See `dev-docs/decisions/0015-zero-filled-files-are-valid-empty-tars.md`.

An incomplete listing (one published with an error) SHALL NOT emit it — the member count
is not the archive's.

On an empty listing the system SHALL additionally report **how the format was chosen**,
when that choice was not confirmed against the bytes:

| How the format was chosen | Additional code |
| --- | --- |
| Explicit `format=` argument, and detection now reports a different format or refuses the bytes | `EXPLICIT_FORMAT_LISTED_EMPTY` |
| Extension fallback (`FormatInfo.detected_by == "extension"`), i.e. no magic, probe or far-magic match | `EXTENSION_FORMAT_UNCONFIRMED` |
| Magic, content probe, far magic, or a directory path | none — the bytes confirmed the format |

`format=` SHALL remain an override: neither code refuses the open. The
`EXPLICIT_FORMAT_LISTED_EMPTY` re-detection SHALL run **only** on an empty listing, and
only when the source is a filesystem path, where reopening it cannot disturb the reader;
for a stream source the check is skipped rather than reaching into a live source's
position. The path re-detected is the source as resolution left it — the first volume
of a multi-volume set, the volume a self-extracting stub was followed to — not the name
the caller passed; a joined set has no single path and skips the check. A directory
path opened with `format=DIRECTORY` counts as chosen by the filesystem, not by argument.

#### Scenario: empty listing matrix

| Case | Expected |
| --- | --- |
| `tar cf empty.tar --files-from /dev/null` | Opens, 0 members, `EMPTY_ARCHIVE`, no error |
| 32 KiB of zeros named `z.tar` | Opens, 0 members, `EMPTY_ARCHIVE` **and** `EXTENSION_FORMAT_UNCONFIRMED` |
| `open_archive(iso_path, format=TAR)` | Opens, 0 members, `EMPTY_ARCHIVE` **and** `EXPLICIT_FORMAT_LISTED_EMPTY` with `detected_format="ISO"` |
| `open_archive(tar_path, format=TAR)` on a real one-member tar | No diagnostic |
| Empty directory opened with `format=DIRECTORY` | `EMPTY_ARCHIVE` only |
| Empty ZIP / empty 7z | `EMPTY_ARCHIVE`; no format code (magic confirmed the bytes) |
| A legitimately empty tar (all zeros, so no magic) | `EMPTY_ARCHIVE` **and** `EXTENSION_FORMAT_UNCONFIRMED` — truthful: the bytes really did not confirm it |
| Listing published with an error and zero members | No `EMPTY_ARCHIVE` |

### Requirement: Named diagnostic policy presets and taxonomy-growth contract

The system SHALL provide named `DiagnosticPolicy` instances, as class attributes, so a
caller can express a coarse strictness without enumerating the taxonomy:

```python
ARCHIVE_INTEGRITY_CODES: frozenset[DiagnosticCode]

DiagnosticPolicy.STRICT    # DiagnosticPolicy(raise_on=ARCHIVE_INTEGRITY_CODES)
DiagnosticPolicy.PEDANTIC  # DiagnosticPolicy(raise_on=frozenset(DiagnosticCode))
```

`ARCHIVE_INTEGRITY_CODES` SHALL be a public frozen set covering the codes that report
the archive's own bytes or metadata as anomalous:

| In `ARCHIVE_INTEGRITY_CODES` | Excluded |
| --- | --- |
| `MEMBER_NAME_NORMALIZED`, `MEMBER_NAME_ENCODING_MISMATCH` (name bytes not valid in their declared encoding, such as a ZIP UTF-8 flag the bytes refute), `MEMBER_NAME_BIDI_CONTROL`, `MEMBER_NAME_ZERO_WIDTH_CHARACTER`, `EXTENSION_FORMAT_UNCONFIRMED`, `SCAN_ENTRY_VANISHED`, `ARCHIVE_EOF_MARKER_MISSING`, `ARCHIVE_TRAILING_DATA`, `ARCHIVE_UNLISTED_DATA`, `ARCHIVE_UNREAD_SESSION` (another reading of the file lists another filesystem), `MEMBER_TIMESTAMP_INVALID`, `MEMBER_HEADER_RECORD_SKIPPED`, `SYMLINK_TARGET_UNAVAILABLE`, `DIGEST_UNVERIFIABLE`, `MEMBER_DATA_IGNORED`, `MEMBER_HEADER_AMBIGUOUS`, `MEMBER_HEADER_DAMAGED`, `SEEK_INDEX_DEGRADED`, `MEMBER_LOCAL_HEADER_DIFFERS`, `MEMBER_NAME_DUPLICATE_UNEXPECTED` (no writer of the format makes the shape) | `EMPTY_ARCHIVE` (an empty archive is legitimate), `EXPLICIT_FORMAT_LISTED_EMPTY`, `ENCODING_ARGUMENT_UNUSED`, `PASSWORD_ARGUMENT_UNUSED`, `STREAM_REWIND_REDECOMPRESSES`, `SOLID_OPEN_REDECOMPRESSES`, `PROBE_FORMAT_UNCONFIRMED`, `ENCRYPTED_MEMBER_UNVERIFIED`, `MEMBER_SELECTOR_UNMATCHED`, `MEMBER_SPECIAL_FILE_HAS_DATA`, `MEMBER_NAME_FALLBACK_ENCODING` (a legacy code page is undeclared, not damaged), `MEMBER_NAME_INVISIBLE_CHARACTER`, `FORMAT_EXTENSION_CONFLICT` (the name is wrong, not the bytes), `MEMBER_LOCAL_CRC_USED` (Adobe AIR writes it; the data is checked against the local CRC-32), `ARCHIVE_OFFSET_WRAPPED` and `MEMBER_SIZE_WRAPPED` (macOS writes the shape by default), `MEMBER_TYPE_UNKNOWN` (GNU tar extracts the member as a file), `MEMBER_NAME_DUPLICATE` and `MEMBER_READERS_DISAGREE` (real archives have the shapes, read as the format's tool reads them), `SOURCE_CHANGE_UNDETECTABLE` (it describes the transport an `fsspec` source arrives through, not the archive's bytes, and holds for every read from such a store), `MEMBER_PATH_REFUSED` (an extraction policy's choice for the `archivey://` tree, not a finding about the bytes), `SEEK_TABLE_THINNED` (the index is intact; only a seek costs more) |

Each exclusion is deliberate, and the reason SHALL be recorded so the boundary is not
rediscovered: `EMPTY_ARCHIVE` because an empty archive is legitimate and this spec
forbids treating zero members as an error; `ENCODING_ARGUMENT_UNUSED` and
`PASSWORD_ARGUMENT_UNUSED` because they report argument hygiene, and a pipeline that
speculatively passes a password to every call would otherwise raise on every
unencrypted archive; `EXPLICIT_FORMAT_LISTED_EMPTY` because `format=` is an override
and an override that halts the caller is not an override;
`STREAM_REWIND_REDECOMPRESSES` and `SOLID_OPEN_REDECOMPRESSES` because they report the
caller's access pattern rather than the archive, and are most useful as deliberately
targeted tripwires; `SEEK_TABLE_THINNED` because a seek index past archivey's entry cap
or its total for plugin block states is intact and only makes a seek decode further, so
`STRICT` would refuse a long `.xz` or `.zst` of many blocks over a cost (its sibling
`SEEK_INDEX_DEGRADED`, an index that could not be read or that a decode proved wrong, is
**in** the set; maintainer, 2026-12-14); `ENCRYPTED_MEMBER_UNVERIFIED` because the
trigger is the caller abandoning the stream before EOF (extract never fires it), and
putting it in `STRICT` would turn a ZipCrypto peek into `DiagnosticRaisedError` (revisit
when `stream.verified` lands and this code is retired); and `PROBE_FORMAT_UNCONFIRMED`
because a probe-only identification is an advisory about what the file *is* (its bytes
did pass that format's content check), not a finding about the archive's own bytes, and
the code only ever accompanies a read that has already failed with a typed error, so
`STRICT` would have nothing further to stop (the emit keeps that typed error through
`escalate_as` when a policy does resolve the code to RAISE, so the exclusion is not what
protects it); `MEMBER_SPECIAL_FILE_HAS_DATA` because a documented writer option produces
the shape it reports (Info-ZIP's `zip -FI` stores a named pipe's content under the FIFO
mode) and every official extractor writes the bytes out, so the member is well-formed
and `STRICT` refusing it would hide data rather than damage;
`MEMBER_NAME_FALLBACK_ENCODING` because a name in a legacy code page is how DOS and
Windows tools and older Unix locales wrote archives, undeclared rather than damaged, so
`STRICT` would refuse every such ZIP and TAR; `MEMBER_NAME_INVISIBLE_CHARACTER` because
a zero-width joiner is part of ordinary emoji sequences and a non-joiner of Persian and
Indic spelling, so `STRICT` would refuse archives of legitimately named files;
`ARCHIVE_OFFSET_WRAPPED` because macOS Archive Utility writes a ZIP past 4 GiB
with its offsets cut to 32 bits by default and reads it back, and each correction is
kept only when a local header with the member's name is there, with the CRC-32 still
checked, so `STRICT` would refuse an ordinary Mac archive; `MEMBER_SIZE_WRAPPED` for the
same archives with a member past 4 GiB or a deflated member over about 4 MB compressed
in an archive of any length, whose sizes are corrected only where the layout or
deflate's ratio forces a value, with the length and CRC-32 checked on a read;
`MEMBER_TYPE_UNKNOWN` because GNU tar extracts a TAR member of a typeflag it does not
know as a regular file, with a warning, and archivey lists its data as a `FILE`, so
nothing is hidden and `STRICT` would refuse an archive the reference tool extracts;
`MEMBER_NAME_DUPLICATE` and `MEMBER_READERS_DISAGREE` because real archives have those
shapes (`tar -r` appends, cabal sdists, v7 directories, star and GNU incremental
headers) and archivey reads them as the format's own tool does, so `STRICT` would refuse
archives that tool extracts: they are for a caller who checks an archive another tool
will extract, through `DiagnosticPolicy(raise_on=...)` or `PEDANTIC`; and
`FORMAT_EXTENSION_CONFLICT` because it reports the file's name, which lies outside the
archive, not the archive's bytes: the bytes win and the archive reads in full, so
`STRICT` would refuse a well-formed tarball saved as `b.gz`. The code is still recorded,
and a caller who wants the refusal adds it to `raise_on`. Its sibling
`MEMBER_NAME_ZERO_WIDTH_CHARACTER` is **in** the set: U+200B, U+2060 and U+FEFF have no
use inside a filename. `MEMBER_NAME_DUPLICATE_UNEXPECTED`, the sibling of
`MEMBER_NAME_DUPLICATE`, is **in** the set: only a format with no way to repeat a name
reports it, so no writer of that format makes the shape (maintainer, 2026-11-11).
`EXTENSION_FORMAT_UNCONFIRMED`, its sibling, is **in** the set because it also fires
on a successful open: an extension-only empty listing, where no byte confirmed the
format at all, is exactly the case a `STRICT` caller wants stopped.

Presets SHALL be ordinary frozen `DiagnosticPolicy` values — no new resolution axis, and
no field on `Diagnostic`. A caller adjusts a preset by building another policy from the
same sets, for example
`DiagnosticPolicy(raise_on=ARCHIVE_INTEGRITY_CODES, ignore={PASSWORD_ARGUMENT_UNUSED})`.

**Taxonomy growth.** New `DiagnosticCode` members MAY be added in minor releases.
`PEDANTIC`, and any policy built from `frozenset(DiagnosticCode)`, takes every code of
the installed version, and therefore SHALL NOT be described as version-stable: a
caller running it starts raising on events their working program never produced. The
documentation SHALL state this, and SHALL present `STRICT` — whose membership is
versioned alongside the taxonomy — as the recommended strict mode. Removing a code
remains a breaking change.

#### Scenario: preset matrix

| Case | Expected |
| --- | --- |
| `STRICT`, archive with a truncated TAR trailer | `DiagnosticRaisedError` on `ARCHIVE_EOF_MARKER_MISSING` |
| `STRICT`, unencrypted archive opened with `password=` | No raise; `PASSWORD_ARGUMENT_UNUSED` is collected |
| `PEDANTIC`, same call | `DiagnosticRaisedError` on `PASSWORD_ARGUMENT_UNUSED` |
| `STRICT`, legitimately empty tar | No raise; `EMPTY_ARCHIVE` collected |
| Preset value compared to an equivalent hand-built policy | Equal; presets add no resolution axis |
| A new code added in a later minor release | `STRICT` membership is explicit; `PEDANTIC` silently gains it |
| `ENCRYPTED_MEMBER_UNVERIFIED in ARCHIVE_INTEGRITY_CODES` | False |
| `STRICT`, ZipCrypto member, `read(1)`, close | No raise; `ENCRYPTED_MEMBER_UNVERIFIED` collected |
| `PEDANTIC`, same call | `DiagnosticRaisedError` |

#### Scenario: probe code stays out of strict

| Case | Expected |
| --- | --- |
| `PROBE_FORMAT_UNCONFIRMED in ARCHIVE_INTEGRITY_CODES` | False |
| `DiagnosticPolicy.STRICT` disposition for that code | COLLECT (in neither set) |

#### Scenario: Strictness keeps the refuse-the-archive behaviour a lenient parse gives up

- **GIVEN** a backend that drops a malformed optional member-header record and lists the
  member, emitting `MEMBER_HEADER_RECORD_SKIPPED`
- **WHEN** the caller passes `DiagnosticPolicy.STRICT`
- **THEN** the listing SHALL raise, because the code is in `ARCHIVE_INTEGRITY_CODES`
- **AND** this is why a backend MAY become lenient about such a record without removing
  the strict outcome: leniency moves the default, the policy keeps the choice

### Requirement: Every diagnostic code belongs to one group

```python
class DiagnosticGroup(StrEnum):  # archivey.diagnostics
    DAMAGE; NAMES; TOLERATED_SHAPE; CALLER; DETECTION; SALVAGE

DiagnosticCode.group -> DiagnosticGroup
```

Every `DiagnosticCode` SHALL belong to exactly one `DiagnosticGroup`, read as
`code.group`, which says what the code tells the caller (maintainer, 2026-12-14: one
group per code, so the group is a field of the code):

| Group | Meaning |
| --- | --- |
| `DAMAGE` | The listing may be incomplete, or a member's data or fields may be wrong or unchecked |
| `NAMES` | A member's name was changed, decoded by a guess, or displays as another name |
| `TOLERATED_SHAPE` | An unusual shape a known writer produces, read as the format's own tool reads it |
| `CALLER` | About the calling code or its source, not the archive's bytes |
| `DETECTION` | About how the format was found |
| `SALVAGE` | Recorded only when the caller turned salvage on |

`archivey.diagnostics._CODE_GROUPS` is the source of truth for each code's group.
Every `DAMAGE` code SHALL be in `ARCHIVE_INTEGRITY_CODES`, and the only other codes
there SHALL be the three `NAMES` codes `MEMBER_NAME_NORMALIZED`,
`MEMBER_NAME_BIDI_CONTROL` and `MEMBER_NAME_ZERO_WIDTH_CHARACTER`, so that a caller
asking whether an archive is damaged or possibly incomplete checks `DAMAGE` and is not
told so by a name that only displays oddly. A new code SHALL get a group in the release
that adds it; a code MAY move to another group only in a minor release.

#### Scenario: groups and STRICT

| Case | Expected |
| --- | --- |
| A code with no row in `_CODE_GROUPS` | `code.group` raises; the test suite fails |
| TAR cut between two members, `verify_all()`, any code in `reader.diagnostics.counts` has `group is DAMAGE` | True, listed first or not; the `reader.diagnostics` check is also True after a `stream_members()` pass to the end |
| Whole TAR with a bidi-control name, same check | False; `MEMBER_NAME_BIDI_CONTROL` is collected and `STRICT` refuses it |
| `ARCHIVE_INTEGRITY_CODES - {codes in DAMAGE}` | The three `NAMES` codes above |

### Requirement: Diagnostic messages are inert for terminal display

`Diagnostic.message` interpolates archive-derived values and is logged verbatim to the
CLI's stderr (`log.warning("%s", message)`), which makes it a terminal-display channel as
much as an exception message is. The system SHALL escape `Diagnostic.message` at
construction, losslessly, on the same terms as an exception message.

`Diagnostic.context` SHALL remain **raw**. It is the structured channel — `member_name`
and its siblings, surfaced through `to_dict()` — and a caller routing diagnostics to a
JSON sink needs the real values, not a display rendering.

Escaping SHALL NOT be left to the sites that build diagnostic messages. Every one of
them interpolates through `quoted()` today, so the text would be inert either way — but
that is a property of the current call sites, not of the type: a future message written
as `f"...{name}"` would look exactly like its neighbours and emit raw control bytes, and
only for a hostile archive.

`Diagnostic.message` is subject to the escape-exactly-once rule in `error-handling`:
values interpolated into it SHALL be raw, via `quoted()` rather than `!r`.

#### Scenario: a diagnostic message cannot spoof a terminal line

| Case | Expected |
| --- | --- |
| A diagnostic whose message embeds `ev\x1b[2Kil\rSPOOF.txt` | `message` carries `\x1b` as four literal characters; the logged line cannot be erased and rewritten |
| `context.member_name` for the same diagnostic | The raw name, unescaped |
| `to_dict()["context"]` | Raw values, suitable for a structured sink |
| A message with no control bytes | Unchanged |

### Requirement: A probe-only decode failure is filterable as unconfirmed

When a single-file decode fails and `ArchiveyError.format_unconfirmed` is true (see
`error-handling`), the system SHALL also emit `PROBE_FORMAT_UNCONFIRMED` so callers
that filter diagnostics — without inspecting exception attributes — see the same
fact. The exception attribute and the diagnostic are two views of one provenance;
neither replaces the other.

`PROBE_FORMAT_UNCONFIRMED` SHALL NOT be a member of the `ARCHIVE_INTEGRITY_CODES`
strict set: a probe-only identification is an advisory about what the file is, not a
finding about the archive's own bytes, and the code only accompanies a read that has
already failed with a typed `TruncatedError` / `CorruptionError`.
Default disposition is COLLECT. When a caller's policy resolves this code to RAISE
(notably `DiagnosticPolicy.PEDANTIC`), the emit SHALL surface the same typed error
via `escalate_as` (carrying `format_unconfirmed=True`) rather than
`DiagnosticRaisedError`. The diagnostic is emitted at most once per reader.

That once-per-reader bound SHALL hold under **every** policy, RAISE included: an
escalating emit MUST NOT leave a second count, retention, log line or callback behind on
a later occurrence.

The per-code policy contract's deduplication rule (*"deduplication is a presentation
concern; escalation is not"*) is what makes that safe to state. Its guarantee is that no
qualifying occurrence passes **silently** under RAISE — a guard that disarms after firing
once is not a guard. For this code the raise does not come from the diagnostic: every
qualifying occurrence re-raises the stamped typed error with `format_unconfirmed=True`
whether or not the diagnostic fires again, so the second and later reads stop the caller
exactly as the first did. The escalation obligation is therefore met by the read path
itself, and re-emitting would buy a duplicate record rather than a stop.

#### Scenario: dual channel

| Case | Expected |
| --- | --- |
| Probe-only decode failure | `exc.format_unconfirmed is True` **and** a `PROBE_FORMAT_UNCONFIRMED` diagnostic |
| Corroborated decode failure | `exc.format_unconfirmed is False`; no probe-unconfirmed diagnostic |
| `PEDANTIC`, probe-only decode failure | Same typed `TruncatedError`/`CorruptionError` with `format_unconfirmed=True` — not `DiagnosticRaisedError` |
| Three retried reads on one probe-only member | Diagnostic count stays 1; each exception still has `format_unconfirmed=True` |
| `PEDANTIC`, three retried reads on one probe-only member | Count and retention stay 1; every read still raises the typed error with `format_unconfirmed=True` |

### Requirement: Report an open that decodes a solid run again

On a solid RAR, every `open()` decodes its member's run from the run's start. On a 7z
folder, one does unless it goes on from the decoder an earlier `open()` left
(7z's handbook page, "Kept decoder rules"). The system SHALL emit
`SOLID_OPEN_REDECOMPRESSES` with a `SolidReopenContext` when an `open()` on a reader
would decode again bytes an earlier `open()` on the same reader decoded. `bytes_again`
SHALL be the part of the member's prefix this open decodes that an earlier open decoded,
plus the part of the member's own bytes that another open decoded and discarded; reading
the same member again does not count its own bytes. On a 7z folder whose decoder is
kept, an earlier open counts to the point its reads reached, and to its member's end
while its stream is open. A compressed TAR, a `DIRECT` reader and `stream_members()`
SHALL NOT emit it.

The check SHALL run before the member is opened, so an open that the policy refuses
decodes nothing and is not counted as having decoded. The first occurrence on a reader
SHALL be recorded and logged at INFO (`logging`); every later one SHALL go to the
policy only, so `raise_on` refuses each such open (deduplication is a presentation
concern; escalation is not).

#### Scenario: solid re-decode

| Case | Expected |
| --- | --- |
| `read("a")`, then `read("b")` on a solid RAR | One `SOLID_OPEN_REDECOMPRESSES`, `bytes_again` = `a`'s size |
| `read("a")`, `read("b")`, `read("c")` on a solid 7z | None: each goes on from the last |
| `read("b")`, then `read("a")` on a solid 7z | One `SOLID_OPEN_REDECOMPRESSES`, `bytes_again` = `a`'s size |
| Solid 7z: `open("a")` read halfway and closed, then `read("b")` | None: `b` goes on from the middle of `a` |
| Solid 7z: `open("a")` still open, then `read("b")` | One `SOLID_OPEN_REDECOMPRESSES`, `bytes_again` = `a`'s size |
| A third out-of-order read | Not recorded again; passed to the policy |
| `raise_on={SOLID_OPEN_REDECOMPRESSES}`, solid 7z: `read("b")`, `read("a")`, `read("c")` | `read("a")` raises before decoding; the later `read("c")` goes on from `b` |

### Requirement: Report a selector entry that matched no member

The system SHALL emit `MEMBER_SELECTOR_UNMATCHED` once for each entry of a `members=`
collection that matched no member, at the points that `archive-reading` "Collection
form of MemberSelector" names. `SelectorUnmatchedContext` is part of the
`DiagnosticContext` union:

| Code | Variant and required fields |
| --- | --- |
| `MEMBER_SELECTOR_UNMATCHED` | `SelectorUnmatchedContext`: `kind="selector_unmatched"`, `archive_name`, `entry`, `entry_kind` |

`entry_kind` ∈ `{"name","member"}`. For a `str` entry, `entry` is the entry as the
caller wrote it. For an `ArchiveMember` entry, `entry` is that member's name; a member
entry is unmatched when it belongs to another reader or carries no identity. An entry
that the caller repeated is reported once: a name by its text, a member by its identity.

`MEMBER_SELECTOR_UNMATCHED` SHALL NOT be in `ARCHIVE_INTEGRITY_CODES`: it reports the
caller's argument, not the archive, and a job that passes one list of names to many
archives would otherwise raise on each archive that lacks one of them. Its default
disposition is `COLLECT`.

#### Scenario: unmatched selector entries

| Case | Expected |
| --- | --- |
| `extract_all(members=["a.txt", "typo.txt"])` on an archive holding `a.txt` | `a.txt` extracted; the report carries one `MEMBER_SELECTOR_UNMATCHED` with `entry="typo.txt"`, `entry_kind="name"` |
| Same call under `DiagnosticPolicy.STRICT` | No raise; the diagnostic is collected |
| `stream_members(members=lambda m: False)` | No `MEMBER_SELECTOR_UNMATCHED` |

### Requirement: Report a detection step the decoder memory cap stopped

When the caller's `DecoderLimits.max_decoder_memory` refuses a decoder a detection step
needs (`format-detection`), the system SHALL emit `DETECTION_DECODER_LIMITED`. It
travels as every detection diagnostic does: on `FormatInfo.diagnostics`, on the
reader's diagnostics when `open_archive` detects, and through `on_diagnostic`. A step
that refuses once per candidate SHALL be reported once per detection pass for each
stream format.

#### Scenario: detection cap diagnostic

- **WHEN** a detection step's decoder is over the caller's cap
- **THEN** the code is emitted as below

| Case | Expected |
| --- | --- |
| `.tar.zst`, 8 MiB window, `max_decoder_memory=4 MiB` | `ZST`; one `DETECTION_DECODER_LIMITED` on `FormatInfo.diagnostics`; WARNING on `archivey.detection`; `on_diagnostic` called |
| Same file through `open_archive` | The same diagnostic reaches `on_diagnostic` before the read raises `ResourceLimitError` |
| `.lzma` (LZMA Alone) under `max_decoder_memory=1024` | One diagnostic for the content probe |
| LZMA Alone between 4 KiB and 64 KiB long, cap between the window's and the re-check's dictionary | The hit stands; one diagnostic for the whole-source re-check |
| `.tar.xz` declaring 64 MiB, cap 32 MiB | `TAR_XZ`; no diagnostic (the probe reserves 4 KiB) |

### Requirement: Only the caller's cap is reported as a detection limit

The code SHALL be emitted only when the caller's cap refused the decoder. A probe's own
fixed ceiling (an lzop or mozlz4 block, a bzip3 block size over 16 MiB, a zstd window
over 128 MiB) and a `ResourceUnavailableError` (a decoder child that could not run) are
not the caller's setting, and SHALL stay an INFO log on `archivey.detection`.

#### Scenario: a probe ceiling is not the caller's cap

- **WHEN** a `.tar.zst` whose window is over 128 MiB is detected with no cap
- **THEN** it is `ZST` with `inner_tar` recorded as `CAPABILITY_UNAVAILABLE`, and no
  `DETECTION_DECODER_LIMITED` is emitted

### Requirement: Detection limit context

The context of `DETECTION_DECODER_LIMITED` SHALL be `DetectionDecoderLimitContext`, a
member of the `DiagnosticContext` union: `kind="detection_decoder_limit"`,
`archive_name`, `tier` ∈ `{"inner_tar","content_probe","probe_completion"}` (the
receipt's name for the step), `stream_format` (the codec's `StreamFormat` name),
`max_decoder_memory` (the cap) and `needed` (what the decoder would have reserved, or
`None` when the decoder only says it is over the cap, as libzstd does for a window).

#### Scenario: detection limit context fields

- **WHEN** the `.tar.zst` with an 8 MiB window is detected under a 4 MiB cap
- **THEN** the context is `tier="inner_tar"`, `stream_format="ZSTD"`,
  `max_decoder_memory=4194304`, `needed=None`, and the message names
  `max_decoder_memory=4194304`

### Requirement: The detection limit code is advisory

`DETECTION_DECODER_LIMITED` SHALL NOT be a member of `ARCHIVE_INTEGRITY_CODES`: it
reports the caller's cap, not the archive's bytes, and the read that follows refuses
the same decoder with `ResourceLimitError`. Its log record is WARNING, as for any code
outside `_INFO_LOG_CODES`.

#### Scenario: the detection limit code under policies

- **WHEN** the `.tar.zst` above is detected under `DiagnosticPolicy.STRICT`
- **THEN** detection answers `ZST` and does not raise
- **WHEN** it is detected with `raise_on=["detection_decoder_limited"]`
- **THEN** `detect_format` raises `DiagnosticRaisedError`

### Requirement: Report every read of a member listed from a damaged header

When a member walk lists a member from a header that failed its own check and resumes
past it on a position the format's checks confirm (the TAR,
RAR and LHA handbook pages), every read, open, stream or extraction of that
member SHALL emit `MEMBER_HEADER_DAMAGED` before any of its bytes are returned. Listing
the member SHALL NOT emit it, so that a policy that raises on the code refuses that
member's read and no other: the listing, the other members and the `CorruptionError`
that ends the pass are unchanged. Its default delivery SHALL be a warning. The message
SHALL say which fields nothing checked (the name, type, mode, times and flags) and what
still checks the member: its own digest where the format has one (RAR, LHA), or only the
header its size pointed at where it has none (TAR). The code is
format-neutral, for every walk that lists a member from a damaged header the same way.

#### Scenario: member header damaged

| Case | Expected |
| --- | --- |
| RAR with one damaged, confirmed FILE header, default policy, `members()` | Every member listed, the damaged one included; no `MEMBER_HEADER_DAMAGED` yet; `CorruptionError` at the end |
| The same, read the damaged member | One `MEMBER_HEADER_DAMAGED`; its bytes, checked by its digest |
| The same under `DiagnosticPolicy.STRICT`, `stream_members()` | The damaged member's read raises `DiagnosticRaisedError`; every other member reads; `CorruptionError` at the end |
| `extract_all()` under the default policy | Every member written, the damaged one under its stored name; one `MEMBER_HEADER_DAMAGED`; then `CorruptionError` |
| A damaged header the walk cannot resume past | No `MEMBER_HEADER_DAMAGED`; `CorruptionError` after the members before it |
| TAR with one damaged, confirmed member header, read the damaged member | One `MEMBER_HEADER_DAMAGED`; its bytes, which nothing but the confirmed size checks |

### Requirement: Report a disk image structure the read worked around

The system SHALL report `ARCHIVE_STRUCTURE_INCONSISTENT` when a disk image's structures
are damaged or disagree with each other in a way the read works around, with
`ArchiveStructureContext`: `kind="archive_structure"`, `archive_name`, `format`
(`"dmg"`), `structure` and `offset`. `structure` SHALL be one of `"code_signature"` (a
UDIF code signature outside the file or overlapping another structure, ignored),
`"gpt_primary"` (the primary GPT fails its checks and the backup is read),
`"partition_map"` (neither GPT copy, or the Apple partition map, can be used, and the
run tables' ranges are read), `"partition_name"` (a map type or run table name says
another filesystem than the partition holds; the filesystem decides),
`"partition_start"` (the map and a run table place a partition at different sectors;
the map's range is read), `"member_type"` (an HFS+ file's mode and Finder type
disagree on whether it is a symlink, reported on the member, or an APFS directory
entry's type disagrees with its inode's mode; the mode decides), `"apfs_checkpoint"`
(the newest APFS checkpoint is incomplete, and an older one is looked for),
`"link_count"` (an APFS file's hard-link records disagree with its inode's link count;
the directory records decide what is listed), `"key_entry"` (a password key entry of an
encrypted image that archivey cannot use, skipped because another entry is usable) or
`"folder_thread"` (HFS+ folders whose thread record is missing, unreadable or names
another parent or name than the folder record; reported once per volume, the folder
records decide the paths). The
code SHALL be in `ARCHIVE_INTEGRITY_CODES`, so `DiagnosticPolicy.STRICT` raises on it.

A DMG image that holds, beside the volumes it lists, a partition with contents archivey
does not read (an HFS volume, an APFS container it refuses, or no known filesystem), or
an APFS volume it refuses (encrypted or sealed), SHALL report `ARCHIVE_UNLISTED_DATA`
with `UnlistedDataContext`: `format="dmg"`, `member_name` the partition's name (the
volume's name for a refused APFS volume), `member_id=None`, `offset` the partition's
disk offset and `compressed_size` its length. A partition whose type holds no files
(free space, the map itself, an EFI or Apple boot partition) SHALL not be reported.

#### Scenario: DMG structure reports

| Case | Expected |
| --- | --- |
| A GPT whose primary header fails its CRC | `structure="gpt_primary"`; the backup's partitions are read |
| A GPT whose entries leave the disk in both copies | `structure="partition_map"`; the run tables' ranges are read |
| An APM entry typed `Apple_APFS` holding HFS+ | `structure="partition_name"`; the volume is read |
| A Finder symlink with a regular-file mode | `structure="member_type"` on the member; it lists as a file |
| An HFS volume (an HFS wrapper) beside an HFS+ one | `ARCHIVE_UNLISTED_DATA` naming that partition; the HFS+ volume is listed |
| An encrypted APFS volume beside a readable one | `ARCHIVE_UNLISTED_DATA` naming the encrypted volume; the other is listed |
| A newest APFS checkpoint with a missing checkpoint-map block | `structure="apfs_checkpoint"`; the older complete checkpoint is read |
| An APFS hard-linked file with one sibling-link record for two links | `structure="link_count"`; both names are listed |
| `DiagnosticPolicy.STRICT` and any of the above | The read raises |

### Requirement: Salvage diagnostics

Salvage mode SHALL report with these codes, none of them in `ARCHIVE_INTEGRITY_CODES`,
so that `DiagnosticPolicy.STRICT` does not stop a salvage listing:

| Code | Context | Emitted | Default delivery |
| --- | --- | --- | --- |
| `MEMBER_FOUND_BY_SCAN` | `SalvageScanContext`: `kind="salvage_scan"`, `archive_name`, `member_name`, `member_id`, `format`, `method` ∈ `{"header_search","held_link","header_repair","next_volume","stream_segment"}` (`"header_repair"`: a 7z end header the damaged start header still led to; `"next_volume"`: read by the normal walk of a later RAR volume that only salvage goes on to; `"held_link"`: a CPIO hard link held before the damage; `"stream_segment"`: a member the walk reached after a stream gap without a search), `offset` (of the member's header in its layer; from the segment's first byte when `decoded_offset_known` is false; for 7z, of the end header used), `volume_index` (0-based position in a multi-volume set; `None` for a single file), `segment` (int or `None`: the stream segment, counting the stream's start as 1; `None` on a layer without segments), `decoded_offset_known` (bool), `confirmed` (bool), `unchecked` (tuple of field names) | once per found member, at listing | warning |
| `MEMBER_HIDDEN` | `SalvageScanContext` with `method="unlisted_header"` | once per member that the index of an archive the default reads whole leaves out, at listing, in place of `MEMBER_FOUND_BY_SCAN` | warning |
| `MEMBER_NAME_UNKNOWN` | `SalvageScanContext` as above, `method="content"`, `offset` (where the content starts in its layer), `segment`, `decoded_offset_known`, `unchecked` always holding `"name"` | once per member listed from content without a header (a 7z packed stream, a later segment of a single-file stream), under a name archivey made, at listing | warning |
| `ARCHIVE_REGION_SKIPPED` | `RegionSkippedContext`: `kind="region_skipped"`, `archive_name`, `format`, `layer` (`"archive"` or the name of the codec whose decoded bytes `offset` counts in), `volume_index`, `segment`, `decoded_offset_known`, `offset`, `length` (`None` when unknown), `reason` ∈ `{"no_header","undecodable","search_limit","report_limit"}` (`"undecodable"`: compressed bytes from a unit that failed to the next unit that passed, in the layer of the codec's input; `"search_limit"`: `max_search_bytes` ran out, or a segment search's failed trial decodes reached their work bound, which the message names) | once per range a search stepped over or a codec could not decode, at listing | warning |
| `SALVAGE_UNAVAILABLE` | `SalvageUnavailableContext`: `kind="salvage_unavailable"`, `archive_name`, `format`, `reason` ∈ `{"no_salvage_search","forward_only_reader"}` | once at open, salvage on, on a format without salvage support, on a reader that reads forward only, or on a RAR archive whose headers are encrypted | info |

A member SHALL carry one of `MEMBER_FOUND_BY_SCAN`, `MEMBER_HIDDEN` and
`MEMBER_NAME_UNKNOWN`, never two. `unchecked` SHALL hold `"position"` for a member whose
header only its own parse checked and for a segment member whose offset is unknown, and
SHALL be empty for a 7z member listed from an end header that a CRC-32 confirmed, a
`"next_volume"` member and a `"stream_segment"` member, whose offset is known (a hinted
one becomes known when its header is confirmed; when it is not, a search lists the
member). The code–method table SHALL map `MEMBER_FOUND_BY_SCAN` to its five methods,
`MEMBER_HIDDEN` to `"unlisted_header"` and `MEMBER_NAME_UNKNOWN` to `"content"`.
`DiagnosticCodeStr` SHALL list the codes. None SHALL be emitted with
salvage off.

#### Scenario: salvage diagnostics

| Case | Expected |
| --- | --- |
| Damaged TAR, salvage on, `STRICT` | Listing completes with the found members; the pass ends in the damage error |
| Found member whose next header passes | `MEMBER_FOUND_BY_SCAN` with `confirmed=True` |
| Found member whose next header fails | `confirmed=False`; the search continues inside its data |
| RAR5 member found in volume 3 of a set | `method="header_search"`, `volume_index=2`, `segment=None` |
| `.tar.bz2`, one damaged block | One region record with `layer="archive"`, `reason="undecodable"`; members after it with `segment=2`, `decoded_offset_known=False` |
| `.tar.xz`, index intact, damage inside a member's data | The next member reached with `method="stream_segment"`, `unchecked=()`, `decoded_offset_known=True` |
| `data.bz2`, one damaged block | `data.segment-0002` with `MEMBER_NAME_UNKNOWN` only, `method="content"`, `segment=2` |
| Intact ZIP with an entry deleted from its directory alone, salvage on | `MEMBER_HIDDEN` for it; no `MEMBER_FOUND_BY_SCAN` |
| Cut 7z, salvage on | Each content member carries `MEMBER_NAME_UNKNOWN` and not `MEMBER_FOUND_BY_SCAN` |
| Member of volume 4, walked after a damaged volume 3 | `method="next_volume"`, `volume_index=3`, `unchecked=()` |
| Any reader, salvage off | None of the codes |
