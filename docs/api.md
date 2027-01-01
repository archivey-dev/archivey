# API reference

This page lists archivey's public API, grouped by what you use it for. Each entry is headed by the
full name to import, such as `archivey.open_archive` or `archivey.terminal.quoted`, and each group
links to the page that explains it, where there is one.

The most used names come straight from `archivey`: `open_archive`, the reader, member, format
and policy types, and the errors you are most likely to catch. Every other name comes from its
submodule, such as `from archivey.config import DecoderLimits`. Code that
imports such a name from `archivey` itself, which 0.6 still allowed with a warning, needs the
submodule's name instead.

## Opening

See [Opening an archive](opening.md).

::: archivey.open_archive
::: archivey.open_pipe
::: archivey.open_stream
::: archivey.detect_format
::: archivey.detection.FormatInfo
::: archivey.detection.DetectionConfidence
::: archivey.format_availability
::: archivey.types.FormatAvailability
::: archivey.types.FormatSupport
::: archivey.types.MissingComponent
::: archivey.types.OptionalLibrary
::: archivey.types.BackendUse
::: archivey.core.list_supported_formats
::: archivey.core.list_known_formats
::: archivey.core.list_known_libraries

## Readers and streams

See [Choosing how to read](reading.md), in particular [Reading once](reading.md#reading-once).

`open_archive` returns an `ArchiveReader` unless you pass `streaming=True`. Then its return type,
like `open_pipe`'s, is `ForwardArchiveReader`, which leaves out `members`, `get`, `read`, `open` and
the other calls that need random access, so a type checker flags calls to them. The object is still
an `ArchiveReader` at run time, and those calls raise `ArchiveyUsageError`. `stream_members()` is
the way to read members.

::: archivey.ForwardArchiveReader
::: archivey.ArchiveReader
::: archivey.ArchiveStream
::: archivey.types.Verification
::: archivey.diagnostics.VerifyReport
::: archivey.types.DataLayer
::: archivey.types.DataSpan
::: archivey.reader.MemberPass
::: archivey.reader.MemberSelector
::: archivey.diagnostics.MemberListReport

## Members and archive details

See [Open and list](index.md#open-and-list) and [Members with the same
name](opening.md#members-with-the-same-name).

::: archivey.ArchiveMember
::: archivey.ArchiveInfo
::: archivey.types.HashAlgorithm
::: archivey.types.MemberExtra
::: archivey.types.ArchiveInfoExtra
::: archivey.types.ExtraKey
::: archivey.types.EXTRA_IS_JUNCTION
::: archivey.types.EXTRA_IS_REPARSE_POINT
::: archivey.types.EXTRA_IS_FILE_COPY
::: archivey.types.EXTRA_ALTERNATE_RAW_NAME
::: archivey.types.EXTRA_SIZE_MOD_2_32
::: archivey.types.EXTRA_SPECIAL_FILE_TYPE
::: archivey.types.GzipExtra
::: archivey.types.RarExtra
::: archivey.types.SevenZExtra
::: archivey.types.TarExtra
::: archivey.types.UuExtra
::: archivey.types.ZipExtra

## Formats and member types

See [Format](opening.md#format).

::: archivey.ArchiveFormat
::: archivey.ContainerFormat
::: archivey.StreamFormat
::: archivey.MemberType
::: archivey.types.CompressionMethod
::: archivey.types.CompressionAlgorithm
::: archivey.types.CreateSystem

## Format packages

Each package has a constant for every format it reads, and a class with the keys that format adds to
`ArchiveMember.extra` or `ArchiveInfo.extra`. They import from the package, which `[recommended]`
installs. See [Formats and extras](formats.md).

::: archivey_compressors
::: archivey_disk_images
::: archivey_dmg
::: archivey_legacy_formats
::: archivey_package_formats

## Extraction

See [Extracting](extracting.md).

::: archivey.ExtractionReport
::: archivey.types.ExtractionResult
::: archivey.types.ExtractionStatus
::: archivey.types.NameRewrite
::: archivey.types.ExtractionProgress
::: archivey.ExtractionPolicy
::: archivey.types.OverwritePolicy
::: archivey.OnProblem
::: archivey.types.MemberFilter
::: archivey.paths.sanitize_names
::: archivey.paths.strip_components

## Configuration and passwords

See [Configuration](opening.md#configuration), [Passwords](opening.md#passwords) and
[Hardening](security.md#hardening).

::: archivey.ArchiveyConfig
::: archivey.config.DEFAULT_ARCHIVEY_CONFIG
::: archivey.types.SourceProgress
::: archivey.types.OnSourceRead
::: archivey.FormatPolicy
::: archivey.config.ExtractionLimits
::: archivey.config.ListingLimits
::: archivey.config.DecoderLimits
::: archivey.config.SpoolLimits
::: archivey.config.SalvageLimits
::: archivey.config.RarOptions
::: archivey.config.AcceleratorMode
::: archivey.config.ProcessIsolation
::: archivey.config.RarDecompressor
::: archivey.config.PartialDataRecovery
::: archivey.config.PasswordInput
::: archivey.config.PasswordRequest
::: archivey.config.PasswordProvider

## Diagnostics

See [Diagnostics](errors-and-diagnostics.md#diagnostics).

::: archivey.Diagnostic
::: archivey.diagnostics.DiagnosticContext
::: archivey.DiagnosticCode
::: archivey.diagnostics.DiagnosticGroup
::: archivey.DiagnosticPolicy
::: archivey.diagnostics.ARCHIVE_INTEGRITY_CODES
::: archivey.diagnostics.DiagnosticSummary
::: archivey.diagnostics.OnDiagnostic

### Fields of each code

`diagnostic.context` always has `kind`, `archive_name`, `member_name` and `member_id`. When the
warning is about no one member, `member_name` is empty or `None`. Diagnostics from writing an
archive name the member but leave `member_id` as `None`. The rest of its fields depend on
the code. A file name in them is as the archive stores it, so escape it before you print it.

<!-- diagnostic fields: written by scripts/checks/diagnostic_fields.py --write -->

| Codes | `kind` | Other fields |
| --- | --- | --- |
| `MEMBER_NAME_NORMALIZED` | `name_normalization` | `raw_name_base64` (str or None), `presented_name` (str), `normalized_name` (str) |
| `MEMBER_NAME_FALLBACK_ENCODING`, `MEMBER_NAME_ENCODING_MISMATCH` | `name_encoding` | `raw_name_base64` (str or None), `fallback_encoding` (str), `declared_encoding` (str) |
| `MEMBER_NAME_BIDI_CONTROL`, `MEMBER_NAME_ZERO_WIDTH_CHARACTER`, `MEMBER_NAME_INVISIBLE_CHARACTER` | `member_name_controls` | `raw_name_base64` (str or None), `controls` (str), `field` (str), `category` (str) |
| `FORMAT_EXTENSION_CONFLICT` | `format_conflict` | `source_name` (str or None), `extension` (str or None), `extension_format` (str), `detected_format` (str) |
| `EXPLICIT_FORMAT_LISTED_EMPTY`, `EXTENSION_FORMAT_UNCONFIRMED`, `PROBE_FORMAT_UNCONFIRMED` | `unconfirmed_format` | `format` (str), `chosen_by` (str), `detected_format` (str or None) |
| `DETECTION_DECODER_LIMITED` | `detection_decoder_limit` | `tier` (str), `stream_format` (str), `max_decoder_memory` (int), `needed` (int or None) |
| `EMPTY_ARCHIVE` | `empty_archive` | `format` (str) |
| `PASSWORD_ARGUMENT_UNUSED` | `unused_argument` | `argument` (str), `format` (str), `reason` (str) |
| `SCAN_ENTRY_VANISHED` | `scan_race` | `relative_path` (str), `entry_kind` (str) |
| `ARCHIVE_EOF_MARKER_MISSING`, `ARCHIVE_TRAILING_DATA` | `archive_eof` | `format` (str), `expected_marker` (str), `expected_bytes` (int), `observed_bytes` (int), `observed_kind` (str) |
| `ARCHIVE_UNLISTED_DATA` | `unlisted_data` | `format` (str), `offset` (int), `compressed_size` (int or None) |
| `ARCHIVE_UNREAD_SESSION` | `unread_session` | `format` (str), `sector` (int) |
| `ARCHIVE_STRUCTURE_INCONSISTENT` | `archive_structure` | `format` (str), `structure` (str), `offset` (int) |
| `MEMBER_TIMESTAMP_INVALID` | `member_timestamp` | `field` (str), `source` (str), `value_repr` (str) |
| `MEMBER_HEADER_DAMAGED` | `member_header_damage` | `format` (str), `volume_index` (int or None), `header_offset` (int) |
| `MEMBER_HEADER_RECORD_SKIPPED` | `member_header_record` | `record` (str), `record_id` (int or None), `reason` (str), `list_truncated` (bool) |
| `SYMLINK_TARGET_UNAVAILABLE` | `symlink_target` | `reason` (str) |
| `DIGEST_UNVERIFIABLE` | `digest` | `algorithm` (str), `reason` (str) |
| `MEMBER_DATA_IGNORED` | `directory_data` | `size` (int), `compressed_size` (int or None) |
| `MEMBER_DATA_IGNORED` | `link_data` | `size` (int) |
| `MEMBER_HEADER_AMBIGUOUS` | `header_ambiguity` | `ambiguity` (str), `field` (str), `more_fields` (int) |
| `ENCRYPTED_MEMBER_UNVERIFIED` | `encrypted_verification` | `check` (str), `reason` (str) |
| `SEEK_INDEX_DEGRADED` | `seek_index` | `codec` (str), `scan` (str), `error_type` (str) |
| `SEEK_TABLE_THINNED` | `seek_table_thinned` | `codec` (str), `scan` (str) |
| `STREAM_REWIND_REDECOMPRESSES` | `stream_rewind` | `codec` (str), `from_offset` (int), `to_offset` (int), `accelerator` (str or None) |
| `SOLID_OPEN_REDECOMPRESSES` | `solid_reopen` | `bytes_again` (int) |
| `MEMBER_SELECTOR_UNMATCHED` | `selector_unmatched` | `entry` (str), `entry_kind` (str) |
| `MEMBER_SPECIAL_FILE_HAS_DATA` | `special_file_data` | `special_file_type` (str), `size` (int or None) |
| `MEMBER_LOCAL_HEADER_DIFFERS`, `MEMBER_LOCAL_CRC_USED` | `local_header` | `field` (str), `local_raw_name_base64` (str or None), `local_crc32` (int or None), `local_method` (int or None), `central_method` (int or None), `local_offset` (int or None), `central_offset` (int or None) |
| `ARCHIVE_OFFSET_WRAPPED` | `offset_wrap` | `format` (str), `record` (str), `stored_offset` (int), `corrected_offset` (int) |
| `MEMBER_SIZE_WRAPPED` | `size_wrap` | `format` (str), `stored_compressed_size` (int), `compressed_size` (int), `stored_size` (int), `size` (int or None) |
| `MEMBER_TYPE_UNKNOWN` | `unknown_member_type` | `stored_type` (str), `size` (int or None) |
| `MEMBER_NAME_DUPLICATE` | `name_duplicate` | `earlier_member_id` (int or None), `earlier_type` (str), `member_type` (str) |
| `MEMBER_NAME_DUPLICATE_UNEXPECTED` | `name_duplicate_unexpected` | `format` (str) |
| `SOURCE_CHANGE_UNDETECTABLE` | `source_change` | `protocol` (str), `reason` (str) |
| `MEMBER_PATH_REFUSED` | `path_refused` | `policy` (str), `reason` (str) |
| `MEMBER_NOT_WRITTEN` | `member_not_written` | `reason` (str), `failed` (bool) |
| `MEMBER_SOURCE_GREW` | `member_source_grew` | `stored_size` (int) |
| `MEMBER_NAME_UNSAFE` | `member_name_unsafe` | `reason` (str) |
| `MEMBER_METADATA_DROPPED` | `member_metadata_dropped` | `fields` (tuple of str) |
| `MEMBER_READERS_DISAGREE` | `reader_disagreement` | `shape` (str) |
| `MEMBER_FOUND_BY_SCAN`, `MEMBER_NAME_UNKNOWN`, `MEMBER_HIDDEN` | `salvage_scan` | `format` (str), `method` (str), `offset` (int), `confirmed` (bool), `unchecked` (tuple of str), `volume_index` (int or None), `segment` (int or None), `decoded_offset_known` (bool) |
| `ARCHIVE_REGION_SKIPPED` | `region_skipped` | `format` (str), `layer` (str), `offset` (int), `length` (int or None), `reason` (str), `volume_index` (int or None), `segment` (int or None), `decoded_offset_known` (bool) |
| `SALVAGE_UNAVAILABLE` | `salvage_unavailable` | `format` (str), `reason` (str) |

<!-- end of diagnostic fields -->

## Errors

archivey's exceptions have three roots. `ArchiveyError` covers problems with the archive
or its environment. `ArchiveyUsageError` covers mistakes in the calling code and is
deliberately outside that tree, so `except ArchiveyError` does not hide them.
`PluginError` is a bug in a format or codec plugin, outside both. The
entries below follow the class tree: each group starts with its base class, except the
group from `ResourceLimitError` to `DiagnosticRaisedError`. Those four are direct
subclasses of `ArchiveyError` and unrelated to each other, and only `ResourceLimitError`
has a subclass, `ResourceUnavailableError`, listed after it.
[Errors and diagnostics](errors-and-diagnostics.md) explains which one to catch.

::: archivey.ArchiveyError
::: archivey.exceptions.OpenError
::: archivey.FormatDetectionError
::: archivey.exceptions.StreamNotSeekableError
::: archivey.exceptions.ReadError
::: archivey.CorruptionError
::: archivey.TruncatedError
::: archivey.EncryptionError
::: archivey.exceptions.LinkTargetNotFoundError
::: archivey.exceptions.LinkTargetNotFoundReason
::: archivey.exceptions.SourceChangedError
::: archivey.exceptions.ExtractionError
::: archivey.exceptions.FilterRejectionError

::: archivey.ResourceLimitError
::: archivey.exceptions.ResourceUnavailableError
::: archivey.UnsupportedFeatureError
::: archivey.PackageNotInstalledError
::: archivey.exceptions.DiagnosticRaisedError

::: archivey.ArchiveyUsageError
::: archivey.exceptions.PluginError

## Access cost

See [Solid archives](reading.md#solid-archives) for what these mean for your reads.
::: archivey.cost.CostReceipt
::: archivey.cost.ListingCost
::: archivey.cost.AccessCost
::: archivey.cost.StreamCapability

## Detection budgets

These live in the `archivey.detection_cost` module and are not re-exported from `archivey`. A budget
bounds what [`detect_format`][archivey.detect_format] and `open_archive` may read and decode before
they answer. You set it with `ArchiveyConfig(detection_budget=...)`, and `BALANCED_BUDGET` is the
default. The receipt on [`FormatInfo.cost_receipt`][archivey.detection.FormatInfo] says what
detection actually did.

The three preset names are part of the API. The fields of `DetectionBudget` and the three `*_BUDGET`
constants are settings that [any release may change](versioning.md#what-counts-as-the-public-api).

::: archivey.detection_cost.DetectionBudget
::: archivey.detection_cost.DetectionBudgetPreset
::: archivey.detection_cost.BALANCED_BUDGET
::: archivey.detection_cost.FAST_BUDGET
::: archivey.detection_cost.THOROUGH_BUDGET
::: archivey.detection_cost.DetectionCostReceipt
::: archivey.detection_cost.TierSkip
::: archivey.detection_cost.TierSkipReason

## fsspec file system

`ArchiveyFileSystem` lives in the `archivey.fsspec` module, the only archivey module that
imports [fsspec](https://filesystem-spec.readthedocs.io/). fsspec finds it as the `archivey`
protocol without an import, so `pandas.read_csv("archivey://t.csv::s3://bucket/a.7z")` works
once archivey is installed.

::: archivey.fsspec.ArchiveyFileSystem
    options:
      members: [reader, close]

## Writing

[Creating archives](writing.md) shows these in use. `archivey.writing` creates ZIP, 7z and TAR
archives and compressed files. It is experimental: any release may change or remove it (see
[Versioning](versioning.md)).

::: archivey.writing.create_archive
::: archivey.writing.create_stream
::: archivey.writing.ArchiveWriter

## Hashing an archive

`archivey.hashing` computes the id git gives an archive's files. It is experimental: any release may
change or remove it (see [Versioning](versioning.md)). `archivey hash --git-tree` is [the same on
the command line](cli.md#the-hash-git-gives-the-files).

::: archivey.hashing.git_tree_hash

## Display and naming helpers

These live in the `archivey.terminal` and `archivey.paths` modules and are not
re-exported from `archivey`. archivey's own command-line tool is built on them.

The `archivey.terminal` helpers are for showing archive-derived text, such as member
names, to a person without letting it control the terminal ([Names in other
encodings](opening.md#names-in-other-encodings)).

::: archivey.terminal.escape_control_chars
::: archivey.terminal.display_path
::: archivey.terminal.quoted

`archivey.paths` holds the naming rules extraction applies to destination paths, for a
front end that moves or renames what extraction wrote and wants the names a direct
extraction would have chosen.

::: archivey.paths.numbered_name

It also holds two functions that turn patterns into a `members=` argument, for
selecting by pattern where `members=` itself matches names exactly. They read the same
pattern differently: `match_glob` keeps `*` inside one folder, as archivey's CLI does,
and `match_tar_glob` follows `tar`, where `*` also matches `/` ([Extracting all or some
members](extracting.md#extracting-all-or-some-members)).

::: archivey.paths.match_glob
::: archivey.paths.match_tar_glob
