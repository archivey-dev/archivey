"""Public diagnostic value types — structured advisories as queryable data.

A reader reports something odd but not fatal, such as a renamed member or a missing
end-of-archive marker, as a :class:`Diagnostic` with a :class:`DiagnosticCode`.
Readers emit them through ``archivey.internal.diagnostics_collector``, which applies
the caller's :class:`DiagnosticPolicy` (ignore, collect or raise
:exc:`~archivey.exceptions.DiagnosticRaisedError`) and calls ``on_diagnostic``.
Callers read the collected records from ``reader.diagnostics``, a stream's
``ArchiveStream.diagnostics``, ``ArchiveMember.diagnostics``,
``FormatInfo.diagnostics`` after detection, an :class:`ExtractionReport` or a
:class:`MemberListReport`. A raised record is on the error, as
``DiagnosticRaisedError.diagnostic``.

``dev-docs/topics/diagnostics.md`` has the lifecycle, retention and policy contracts.

Layout of this module:

1. **Codes / disposition** — stable enums callers match on.
2. **Context payloads** — one frozen dataclass per ``kind``; fields are JSON-safe
   scalars so :meth:`Diagnostic.to_dict` needs no per-class serializers.
3. **Records** — :class:`Diagnostic`, :class:`DiagnosticSummary`, policy, reports.
4. **Helpers** — ``validate_code_context``, ``raw_name_to_base64``, ``format_path_name``
   (used when *emitting* diagnostics; end users mostly read the records).
"""

from __future__ import annotations

import base64
import dataclasses
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Literal, NoReturn, TypeVar, overload

from archivey.exceptions import (
    ArchiveyError,
    DiagnosticRaisedError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.enum_args import coerce_enum_collection
from archivey.internal.overrides import override
from archivey.internal.resource_usage import ResourceUsage
from archivey.terminal import escape_control_chars
from archivey.types import ArchiveMember, ExtractionResult, ExtractionStatus

_K = TypeVar("_K")
_V = TypeVar("_V")


def _freeze_mapping(mapping: Mapping[_K, _V] | None) -> Mapping[_K, _V]:
    """Defensive copy into an immutable mapping proxy."""
    if mapping is None:
        return MappingProxyType({})
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class _JsonSafeContext:
    """Shared ``to_dict`` for the flat context dataclasses below.

    Subclasses declare their own fields (this base adds none). Every field is a
    JSON-safe scalar (``str`` / ``int`` / ``bool`` / ``None`` / ``Literal``) or a tuple
    of strings, so ``dataclasses.asdict`` is enough — no per-class boilerplate. A tuple
    comes out as a list, the shape ``json.loads`` gives back.
    """

    def to_dict(self) -> dict[str, object]:
        return {
            name: list(value) if isinstance(value, tuple) else value
            for name, value in dataclasses.asdict(self).items()
        }


class DiagnosticGroup(StrEnum):
    """What a :class:`DiagnosticCode` tells the caller. Every code is in exactly one
    group: ``code.group``.

    To ask whether an archive is damaged or possibly incomplete, look for a code in
    ``DAMAGE`` among the diagnostics::

        damaged = any(
            code.group is DiagnosticGroup.DAMAGE for code in reader.diagnostics.counts
        )

    A release may add codes to any group, and may move a code to another group only in a
    minor release.
    """

    DAMAGE = "damage"
    """The listing may be incomplete, or a member's data or fields may be wrong or
    unchecked: the archive's bytes are damaged, contradict themselves, end early, hold
    data the listing leaves out, or carry no checksum for a member's data."""
    NAMES = "names"
    """A member's name was changed, decoded by a guess, or holds characters that make it
    display as another name."""
    TOLERATED_SHAPE = "tolerated_shape"
    """An unusual shape that a known writer produces and archivey reads as the format's
    own tool does, such as a repeated name or a size past 4 GiB in a Mac ZIP."""
    CALLER = "caller"
    """About the calling code or its source, not the archive's bytes: an argument that
    went unused, an access pattern that decompresses again, a stream abandoned before
    its check, or a store that cannot pin a version."""
    DETECTION = "detection"
    """About how the format was found: an empty archive, a file name that disagrees with
    the content, or a guess that could not be confirmed."""
    SALVAGE = "salvage"
    """Recorded only when the caller turned salvage on: what salvage found or skipped."""


class DiagnosticCode(StrEnum):
    """Stable machine codes for advisory events.

    The codes in :data:`ARCHIVE_INTEGRITY_CODES` report the archive's own bytes or
    metadata as anomalous, and ``DiagnosticPolicy.STRICT`` raises them. Each code's
    ``group`` (:class:`DiagnosticGroup`) says what it tells the caller, such as
    ``DAMAGE`` for an archive that is damaged or possibly incomplete. A diagnostic's
    ``context`` carries the details, such as the member and the field involved.
    """

    MEMBER_NAME_NORMALIZED = "member_name_normalized"
    """A member's stored name was changed to give ``name``, for example its
    separators or a ``.`` segment. Not reported for a leading ``./`` alone, which
    ``tar czf a.tar.gz .`` writes, or for a directory gaining its trailing ``/``."""
    MEMBER_NAME_FALLBACK_ENCODING = "member_name_fallback_encoding"
    """A member's name declares no encoding its bytes fit and is not valid UTF-8, so
    the fallback decoded it: ``ArchiveyConfig.fallback_encoding`` (the code page
    guessed, with ``"auto"``), or the format's own
    (cp437 for ZIP, surrogate escapes for most others). A different
    ``fallback_encoding`` could change the name; the context names the codec used."""
    MEMBER_NAME_ENCODING_MISMATCH = "member_name_encoding_mismatch"
    """A member's name bytes are not valid in the encoding the archive declares for
    them, so that encoding cannot be honoured. The archive contradicts itself, so
    ``DiagnosticPolicy.STRICT`` refuses it. ZIP reports it for a name whose UTF-8 flag
    (bit 11) is set over bytes that are not UTF-8; the name went to the fallback, also
    reported as ``MEMBER_NAME_FALLBACK_ENCODING``. A UTF-8 name without the flag,
    which macOS writes, declares nothing and is not reported. RAR5 reports it for a
    name in bytes no RAR writer makes; the name keeps its surrogate escapes. Two forms
    that are not strict UTF-8 but that RAR's own encoder writes are not reported: a
    lone surrogate in three bytes, as WinRAR stores one from an NTFS name, and a value
    above U+10FFFF in four bytes, which RAR for Linux keeps when its UTF-8 locale
    decodes a name's bytes that way."""
    MEMBER_NAME_BIDI_CONTROL = "member_name_bidi_control"
    """A member's name or link target contains bidi controls, which change the order
    the text displays in and can make an ``.exe`` look like a ``.png``."""
    MEMBER_NAME_ZERO_WIDTH_CHARACTER = "member_name_zero_width_character"
    """A member's name or link target contains a zero-width space, word joiner or
    byte-order mark, so two different names can look the same."""
    MEMBER_NAME_INVISIBLE_CHARACTER = "member_name_invisible_character"
    """A member's name or link target contains another invisible format character,
    such as a zero-width joiner or a soft hyphen. These occur in ordinary names, such
    as in emoji."""
    FORMAT_EXTENSION_CONFLICT = "format_extension_conflict"
    """The file name's extension suggests one format and the content another.
    archivey goes by the content."""
    EXPLICIT_FORMAT_LISTED_EMPTY = "explicit_format_listed_empty"
    """An archive opened with ``format=`` listed no members. The context's
    ``detected_format`` says what detection finds in the content."""
    EXTENSION_FORMAT_UNCONFIRMED = "extension_format_unconfirmed"
    """A format chosen from the file name alone, with nothing in the content to
    confirm it, listed no members or failed to read."""
    PROBE_FORMAT_UNCONFIRMED = "probe_format_unconfirmed"
    """A format found only by decoding a sample of the content failed to read, so the
    file may not be in that format."""
    DETECTION_DECODER_LIMITED = "detection_decoder_limited"
    """Detection did not run a decode because the decoder it needed is over
    ``DecoderLimits.max_decoder_memory``, so it could not tell what that decode would
    have shown. Looking inside a compressed stream for an archive is the usual case: a
    ``.tar.zst`` whose window is over the cap is reported as a bare ``.zst``. Advisory:
    it reports the caller's cap, not the archive's bytes, and a read of the stream
    refuses the same decoder."""
    EMPTY_ARCHIVE = "empty_archive"
    """The listing finished without error and found no members."""
    PASSWORD_ARGUMENT_UNUSED = "password_argument_unused"
    """A password was passed for a format with no encryption (TAR, ISO, a directory,
    a single-file format), or for a format whose replacement reader
    (``FormatPolicy(replace=)``) takes no password. A password provider callable is not
    reported, since such a reader never calls it."""
    SCAN_ENTRY_VANISHED = "scan_entry_vanished"
    """A directory opened as an archive changed while it was read: an entry listed
    earlier was gone. The context's ``entry_kind`` says whether it was a subdirectory
    the walk was about to list (``"directory"``) or another entry (``"entry"``)."""
    ARCHIVE_EOF_MARKER_MISSING = "archive_eof_marker_missing"
    """The record that marks the end of the archive is missing or short, such as a
    TAR's two zero blocks or a ZIP's end of central directory record, or an ISO image
    ends before the size it declares. The archive may be truncated."""
    ARCHIVE_TRAILING_DATA = "archive_trailing_data"
    """Bytes other than zeros follow the end of the archive or of the compressed
    stream, or fill padding the format says is zero, such as the rest of an ISO
    directory block after its last record."""
    ARCHIVE_UNLISTED_DATA = "archive_unlisted_data"
    """A ZIP read from a pipe holds a member its central directory does not list. It
    is left out of the listing, as a read from a file never sees it. Or a DMG disk
    image holds a partition beside the volumes it lists whose contents archivey does
    not read (an HFS volume, an APFS container it refuses, or no filesystem it knows),
    or an APFS volume it refuses (encrypted or sealed) beside the volumes it lists."""
    ARCHIVE_UNREAD_SESSION = "archive_unread_session"
    """A disc image holds a later session or volume that its listing does not read,
    and another reading of the same file does: the image read with or without the
    sheet that describes its tracks, for example. The listing follows one reading;
    the context says where the other one starts."""
    ARCHIVE_STRUCTURE_INCONSISTENT = "archive_structure_inconsistent"
    """An archive's structures are damaged or disagree with each other in a way the
    read works around, and the context's ``structure`` says which: a structure that
    fails its checks, which is ignored or replaced by a backup copy or another record,
    or two records that disagree, where one of them decides. The listing comes from
    what the read could check; another tool may read the damaged structure."""
    MEMBER_TIMESTAMP_INVALID = "member_timestamp_invalid"
    """A stored timestamp could not be used, so that time is left unset."""
    MEMBER_HEADER_DAMAGED = "member_header_damaged"
    """A member's header failed its checksum, and the member is listed from the
    fields its damaged bytes hold, as the format's own tool lists it, because the
    header after it confirmed where the damaged header's sizes point. Where the
    format has a member digest (RAR), the member's data is still checked against
    it, so damage to its sizes or digest makes its read fail; where it has none
    (TAR), only the size is confirmed, by that next header. Its name, type, mode,
    times and flags are checked by nothing and may be wrong. Reported when the
    member is read, never at listing, and the archive's listing still ends in
    :class:`~archivey.CorruptionError`."""
    MEMBER_HEADER_RECORD_SKIPPED = "member_header_record_skipped"
    """An optional record in a member's header could not be read and was dropped, so
    the field it would fill is left unset rather than wrong. RAR also reports two
    faults here that drop no record, because they too are header damage a strict
    policy should refuse: bytes in a RAR5 header that belong to no record, and a RAR5
    quick-open record holding FILE header copies that match no header the walk reached.
    The context's ``record`` tells them apart."""
    SYMLINK_TARGET_UNAVAILABLE = "symlink_target_unavailable"
    """A link's target could not be read: it is empty, too long, damaged, or needs a
    codec or package that is missing. The link stays listed with ``link_target``
    unset, and the context's ``reason`` says why."""
    DIGEST_UNVERIFIABLE = "digest_unverifiable"
    """A member's data cannot be checked against a stored checksum, so damage may go
    unnoticed."""
    MEMBER_DATA_IGNORED = "member_data_ignored"
    """A member whose type holds no data declares some, which extraction does not
    write. A directory entry (context ``DirectoryDataContext``) is still created; a
    TAR symlink or hard link (``LinkDataContext``) is listed and extracted as a
    link."""
    MEMBER_HEADER_AMBIGUOUS = "member_header_ambiguous"
    """A member's TAR headers state a field in a way no known writer produces, and
    readers disagree on the result: both a GNU long name and a PAX ``path``, a field
    set twice, a global header naming or sizing members, or a NUL inside a PAX name.
    archivey reads it as GNU tar does; another tool may list another name or size.
    Also an RPM symlink whose payload stores another target than the package
    header: archivey keeps the header's, as ``rpm`` installs it. And a ZIP entry whose
    ZIP64 extra field gives other sizes or offset than the entry, which defers none of
    them to it: archivey uses the entry's, as unzip does."""
    ENCRYPTED_MEMBER_UNVERIFIED = "encrypted_member_unverified"
    """An encrypted member's stream was closed or seeked before its checksum
    confirmed the password, and nothing stronger had confirmed it, so the bytes read
    may come from a wrong password."""
    SEEK_INDEX_DEGRADED = "seek_index_degraded"
    """A compressed stream's seek index is damaged: it could not be read, or a decode
    proved it wrong. archivey stops using it and decodes from points it finds itself,
    with every check as before, so a seek may decompress more than usual."""
    SEEK_TABLE_THINNED = "seek_table_thinned"
    """A compressed stream's seek index passed what archivey keeps (its entry cap, or
    the total size of a plugin codec's block states), so it kept a spaced subset and a
    seek may decompress further. The index is intact."""
    STREAM_REWIND_REDECOMPRESSES = "stream_rewind_redecompresses"
    """A backward seek decompressed at least 1 MiB again from an earlier point."""
    SOLID_OPEN_REDECOMPRESSES = "solid_open_redecompresses"
    """Opening a member of a solid 7z or RAR archive decompressed again data that an
    earlier open on the same reader had already decompressed."""
    MEMBER_SELECTOR_UNMATCHED = "member_selector_unmatched"
    """An entry of ``members=`` matched no member of the archive."""
    MEMBER_SPECIAL_FILE_HAS_DATA = "member_special_file_has_data"
    """An entry stored as a device, FIFO or socket carries data, so it is listed as a
    ``FILE`` with that data, as unzip, 7-Zip and bsdtar extract it."""
    MEMBER_LOCAL_HEADER_DIFFERS = "member_local_header_differs"
    """A ZIP member's local header disagrees with its central directory entry, and the
    context's ``field`` says on what. ``"name"``: the member keeps the central
    directory's name, as unzip and 7-Zip read it, and a tool that trusts the local
    header shows the other one. ``"method"``: the member is decoded by the local
    header's method, the one a read from a pipe uses. ``"offset"``: the local header
    is at the member's stored offset, not where the central directory's own position
    puts it, so bytes were lost from the archive (or added to it) between the member
    and the directory; the member is read from its stored offset, where a local header
    with its name, method, CRC-32 and sizes is. In each case a complete read still
    checks the data as for any member: by its CRC-32, or by its HMAC for a WinZip AE-2
    member."""
    MEMBER_LOCAL_CRC_USED = "member_local_crc_used"
    """A ZIP member's central directory entry stores CRC-32 0 and its local header
    another value, which the data is checked against. Adobe AIR writes such files."""
    ARCHIVE_OFFSET_WRAPPED = "archive_offset_wrapped"
    """A ZIP stores an offset past 4 GiB in a 32-bit field without ZIP64, as macOS
    Archive Utility does, and archivey corrected it."""
    MEMBER_SIZE_WRAPPED = "member_size_wrapped"
    """A ZIP member's stored sizes are its real sizes modulo 2³², as macOS Archive
    Utility writes a member over 4 GiB without ZIP64. archivey corrects them, or
    lists ``size`` as ``None`` until a read can tell."""
    MEMBER_TYPE_UNKNOWN = "member_type_unknown"
    """A member's stored type is one archivey does not know: a TAR typeflag, a RAR5
    redirect type, or the file-type bits of another format's mode (a format plugin may
    report it). One that declares data is listed as a ``FILE``, as GNU tar extracts it;
    one that declares none stays ``OTHER``. A RAR5 redirect of an unknown type is
    ``OTHER`` with or without the directory flag, as ``unrar`` writes nothing for
    it."""
    MEMBER_NAME_DUPLICATE = "member_name_duplicate"
    """A member has the name of an earlier one that is not a directory, or is not a
    directory itself. The later member supersedes the earlier one, as ``tar -x`` and
    unzip write them, but another reader may keep the first, write through an earlier
    symlink, or refuse the archive. Real archives have it (``tar -r`` appends, cabal
    sdists), so it is advisory. :meth:`~archivey.writing.ArchiveWriter.add_members`
    reports it too, without member ids, for a name it kept twice."""
    MEMBER_NAME_DUPLICATE_UNEXPECTED = "member_name_duplicate_unexpected"
    """A member has the name of an earlier one in a format that has no way to repeat
    a name: no append, no update, no file versions. A writer never produces it, so
    archivey reads it as damage or as crafted input. The member is listed and read
    like any other, and the later member supersedes the earlier one, as for
    ``MEMBER_NAME_DUPLICATE``, which the same member also reports. Any reader of such
    a format may report it."""
    SOURCE_CHANGE_UNDETECTABLE = "source_change_undetectable"
    """The archive is read by range requests from an ``fsspec`` file system that
    names no version of the object archivey can check, so a replacement of the same
    length while it reads would go unseen, and so would a longer one on a store whose
    answers name no size. A shorter one raises
    :class:`~archivey.exceptions.SourceChangedError` on the first fetch past its end,
    and over HTTP so does an answer that names another size, longer included. Over HTTP
    it is recorded when the server, asked for the size, sends no ``ETag`` or
    ``Last-Modified``, or redirects. On S3 and Google Cloud Storage each request is held
    to the version seen at open, so it is recorded only when the store or the installed
    ``s3fs`` or ``gcsfs`` cannot tell that version. An ``OpenFile`` with
    ``compression=`` records it too: it is read through fsspec's decompressing file, and
    archivey checks nothing about the object. Advisory: it
    describes how the archive arrives, not its bytes."""
    MEMBER_PATH_REFUSED = "member_path_refused"
    """A member is left out of an ``archivey://`` file system's tree
    (:class:`~archivey.fsspec.ArchiveyFileSystem`) because the file system's extraction
    policy refuses its name: ``extract_all(dest, policy=policy)`` would not write it
    either. Advisory: the archive is read as before, and the member stays reachable
    through ``fs.reader``."""
    MEMBER_NOT_WRITTEN = "member_not_written"
    """An :class:`~archivey.writing.ArchiveWriter` left a member out, because the
    format being written cannot hold it (a socket, a device in a ZIP) or because it
    failed before any of it was written and the caller asked to go on
    (``on_problem="continue"``). ``MemberNotWrittenContext.reason`` says which.

    Experimental, as ``archivey.writing`` is: any release may change or remove it."""
    MEMBER_SOURCE_GREW = "member_source_grew"
    """A file grew after :meth:`~archivey.writing.ArchiveWriter.add_path` listed it, as a
    log does. The archive holds the first ``MemberSourceGrewContext.stored_size`` bytes,
    the size the file had then. A policy that raises on this code ends the archive,
    because the growth is seen when the file is already written.

    Experimental, as ``archivey.writing`` is: any release may change or remove it."""
    MEMBER_NAME_UNSAFE = "member_name_unsafe"
    """:meth:`~archivey.writing.ArchiveWriter.add_members` kept a name of the source that
    leads out of the folder an archive is unpacked in: it is absolute or has a ``..``
    part. ``MemberNameUnsafeContext.reason`` says which. Reading such an archive reports
    nothing, because extraction refuses the member.

    Experimental, as ``archivey.writing`` is: any release may change or remove it."""
    MEMBER_METADATA_DROPPED = "member_metadata_dropped"
    """An :class:`~archivey.writing.ArchiveWriter` wrote a member's data but could not
    keep part of what describes it. ``MemberMetadataDroppedContext.fields`` names the
    :class:`~archivey.ArchiveMember` fields the format cannot hold.

    Experimental, as ``archivey.writing`` is: any release may change or remove it."""
    MEMBER_READERS_DISAGREE = "member_readers_disagree"
    """A member, or a file in another tree of an ISO image, takes a shape that real
    writers produce but readers make different trees of: some TAR header layouts, a
    hard link to a symlink, a name with a NUL in it, a ZIP directory entry named
    without a final ``/``, or, in an ISO image, a file that only the Joliet, plain
    ISO 9660 or UDF tree holds, not the tree archivey lists.
    ``ReaderDisagreementContext.shape`` names which, and its docstring says what
    archivey does with each. Another reader may write another tree or refuse the
    archive. Advisory: the archive is read as before."""
    MEMBER_FOUND_BY_SCAN = "member_found_by_scan"
    """A reader opened with ``ArchiveyConfig(salvage=...)`` listed this member past
    damage the format's normal walk stops at: a search found its header, the walk
    reached it by walking on from a member the search found, it is a hard link the
    walk read before the damage and held for data no link before the damage carried,
    or it comes from a header salvage repaired (a 7z start or end header)
    (``SalvageScanContext.method``). Its header passed the format's own checks, but
    nothing says it belongs at this level of the archive: a header of an archive
    stored inside a member passes too. The context says which fields no check covers.
    Reported once per member, at listing. Salvage only."""
    ARCHIVE_REGION_SKIPPED = "archive_region_skipped"
    """A salvage search (``ArchiveyConfig(salvage=...)``) stepped over a range of the
    archive in which no header passed the format's checks, stepped over compressed
    bytes a codec could not decode (a damaged bzip2 block), or stopped at a
    :class:`~archivey.config.SalvageLimits` limit. The range may hold member data nothing
    lists. Reported once per range, at listing. Salvage only."""
    SALVAGE_UNAVAILABLE = "salvage_unavailable"
    """``ArchiveyConfig(salvage=...)`` opened a format whose salvage search cannot run:
    the format has none, or its search cannot run on this reader (an archive inside
    another one, read forward only). The archive is read as it is without salvage.
    The context's ``reason`` says which. Reported once, at open."""
    MEMBER_NAME_UNKNOWN = "member_name_unknown"
    """archivey made up this member's name: salvage (``ArchiveyConfig(salvage=...)``)
    found its content where no header names it. The name is under ``__salvaged__/``
    (a 7z packed stream), or the stream's own name with ``.segment-<n>`` after it (a
    later segment of a damaged single-file stream, such as ``data.txt.segment-0002``).
    The context (``SalvageScanContext``, ``method="content"``) says where the
    content starts and which fields no check covers. Reported once per member, at
    listing, in place of ``MEMBER_FOUND_BY_SCAN``. Salvage only."""
    MEMBER_HIDDEN = "member_hidden"
    """A reader opened with ``ArchiveyConfig(salvage=...)`` listed this member of an
    archive whose listing is whole without it: its header is in the file, but the
    archive's own index does not give it, so the format's usual tools do not show it.
    The context (``SalvageScanContext``) says where the header is, and its ``method``
    which kind this is. For a ZIP:

    - ``"unlisted_header"``: a local header no entry of the central directory points
      at, as in an archive with another one appended to it, or after a tool deleted an
      entry from the directory alone;
    - ``"second_copy"``: the local header of a listed member, which disagrees with the
      member's directory entry.

    In a damaged archive the code is ``MEMBER_FOUND_BY_SCAN`` instead, since the damage
    may be why the index does not give the member. Damaged means that the listing
    without salvage raises, or that a listed member's own header cannot be read. A
    CRC-32 or size that only a read of the data checks does not count, so this code
    does not say that every listed member reads. Reported once per member, at listing.
    Salvage only."""
    # No per-member extraction outcome has a code here. Extraction returns a structured
    # per-item report, so ``ExtractionResult`` is the sole carrier of those facts — see
    # "When to add a code" in ``dev-docs/topics/diagnostics.md``.

    @property
    def group(self) -> DiagnosticGroup:
        """What the code tells the caller (:class:`DiagnosticGroup`)."""
        return _CODE_GROUPS[self]


#: The string spellings of :class:`DiagnosticCode` a type checker accepts: each value, and
#: its dash form. The runtime also accepts a member's name in any case.
DiagnosticCodeStr = Literal[
    "member_name_normalized",
    "member-name-normalized",
    "member_name_fallback_encoding",
    "member-name-fallback-encoding",
    "member_name_encoding_mismatch",
    "member-name-encoding-mismatch",
    "member_name_bidi_control",
    "member-name-bidi-control",
    "member_name_zero_width_character",
    "member-name-zero-width-character",
    "member_name_invisible_character",
    "member-name-invisible-character",
    "format_extension_conflict",
    "format-extension-conflict",
    "explicit_format_listed_empty",
    "explicit-format-listed-empty",
    "extension_format_unconfirmed",
    "extension-format-unconfirmed",
    "probe_format_unconfirmed",
    "probe-format-unconfirmed",
    "empty_archive",
    "empty-archive",
    "password_argument_unused",
    "password-argument-unused",
    "scan_entry_vanished",
    "scan-entry-vanished",
    "archive_eof_marker_missing",
    "archive-eof-marker-missing",
    "archive_trailing_data",
    "archive-trailing-data",
    "archive_unlisted_data",
    "archive-unlisted-data",
    "archive_unread_session",
    "archive-unread-session",
    "archive_structure_inconsistent",
    "archive-structure-inconsistent",
    "member_timestamp_invalid",
    "member-timestamp-invalid",
    "member_header_damaged",
    "member-header-damaged",
    "member_header_record_skipped",
    "member-header-record-skipped",
    "symlink_target_unavailable",
    "symlink-target-unavailable",
    "digest_unverifiable",
    "digest-unverifiable",
    "encrypted_member_unverified",
    "encrypted-member-unverified",
    "seek_index_degraded",
    "seek-index-degraded",
    "seek_table_thinned",
    "seek-table-thinned",
    "stream_rewind_redecompresses",
    "stream-rewind-redecompresses",
    "solid_open_redecompresses",
    "solid-open-redecompresses",
    "member_selector_unmatched",
    "member-selector-unmatched",
    "member_special_file_has_data",
    "member-special-file-has-data",
    "member_local_header_differs",
    "member-local-header-differs",
    "member_local_crc_used",
    "member-local-crc-used",
    "member_data_ignored",
    "member-data-ignored",
    "member_header_ambiguous",
    "member-header-ambiguous",
    "archive_offset_wrapped",
    "archive-offset-wrapped",
    "member_size_wrapped",
    "member-size-wrapped",
    "member_type_unknown",
    "member-type-unknown",
    "member_name_duplicate",
    "member-name-duplicate",
    "member_name_duplicate_unexpected",
    "member-name-duplicate-unexpected",
    "member_readers_disagree",
    "member-readers-disagree",
    "source_change_undetectable",
    "source-change-undetectable",
    "detection_decoder_limited",
    "detection-decoder-limited",
    "member_path_refused",
    "member-path-refused",
    "member_not_written",
    "member-not-written",
    "member_source_grew",
    "member-source-grew",
    "member_name_unsafe",
    "member-name-unsafe",
    "member_metadata_dropped",
    "member-metadata-dropped",
    "member_found_by_scan",
    "member-found-by-scan",
    "archive_region_skipped",
    "archive-region-skipped",
    "salvage_unavailable",
    "salvage-unavailable",
    "member_name_unknown",
    "member-name-unknown",
    "member_hidden",
    "member-hidden",
]


@dataclass(frozen=True)
class NameNormalizationContext(_JsonSafeContext):
    """Member path rewritten for display/lookup (separators, ``.``/``..``, etc.)."""

    kind: Literal["name_normalization"] = "name_normalization"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    raw_name_base64: str | None = None
    presented_name: str = ""
    normalized_name: str = ""


@dataclass(frozen=True)
class NameEncodingContext(_JsonSafeContext):
    """A member name decoded by the fallback (``MEMBER_NAME_FALLBACK_ENCODING``), or a
    name whose bytes break its declared encoding (``MEMBER_NAME_ENCODING_MISMATCH``).

    ``fallback_encoding`` is the codec of the decode that gave ``member_name``, and
    the member's ``name_encoding``: the caller's
    ``ArchiveyConfig.fallback_encoding``, the codec guessed under
    ``fallback_encoding="auto"``, or the format's own fallback, such as
    ``"cp437"`` for ZIP, or ``"surrogateescape"`` when each byte that is not UTF-8 was
    kept as a lone surrogate. Where a format decodes a path one component at a time
    (ISO, XAR), it is the codec of the deepest component a fallback decoded, which
    the joined bytes need not decode with. It is empty when no decode of the stored
    bytes produced the name: ISO takes a Rock Ridge name that is not UTF-8 from the
    file's Joliet record instead, unless ``fallback_encoding`` names a codec.

    ``raw_name_base64`` is the member's ``raw_name``, the name as stored, kept as
    evidence. A format may decode other bytes than these: RPM decodes its payload's
    spelling (``./`` in front of the header's absolute name), and LHA a symlink's
    name and target together. So the stored bytes need not decode with
    ``fallback_encoding`` alone.

    ``declared_encoding`` is the encoding the archive declared for the name and the
    bytes break (``"utf-8"`` for a ZIP name with its UTF-8 flag set), and tells the two
    codes apart: it is empty for ``MEMBER_NAME_FALLBACK_ENCODING``.
    """

    kind: Literal["name_encoding"] = "name_encoding"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    raw_name_base64: str | None = None
    fallback_encoding: str = ""
    declared_encoding: str = ""


@dataclass(frozen=True)
class MemberNameControlsContext(_JsonSafeContext):
    """Member name or link target carries Unicode format characters a reader cannot see.

    ``category`` says which set they come from, and so which code reports them:

    - ``"bidi"`` (``MEMBER_NAME_BIDI_CONTROL``): bidi formatting controls. A caller can
      tell an *override* (U+202A–202E, U+2066–2069 — the `…gnp.exe` disguise) from a
      *directional mark* (U+061C, U+200E, U+200F, which occur in legitimate Arabic and
      Hebrew filenames) from ``controls``.
    - ``"zero_width"`` (``MEMBER_NAME_ZERO_WIDTH_CHARACTER``): zero-width space U+200B,
      word joiner U+2060 and BOM U+FEFF. They have no use inside a filename and make
      two names that display the same compare different (``invoice.pdf`` beside
      ``invoice<U+200B>.pdf``).
    - ``"invisible"`` (``MEMBER_NAME_INVISIBLE_CHARACTER``): every other character of
      Unicode category Cf, for example zero-width joiner U+200D, non-joiner U+200C,
      soft hyphen U+00AD and the tag characters. These are legitimate in some names:
      ZWJ joins emoji sequences, ZWNJ is part of Persian and Indic spelling, and tag
      characters spell subdivision flags.

    ``controls`` is the comma-joined ``U+XXXX`` spellings in the order they occur, so a
    caller can decide without re-scanning the text.

    ``field`` says which text carries them: ``"name"``, the member's name, or
    ``"link_target"``, the target a link member stores. ``member_name`` and
    ``raw_name_base64`` always identify the member.
    """

    kind: Literal["member_name_controls"] = "member_name_controls"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    raw_name_base64: str | None = None
    controls: str = ""
    field: Literal["name", "link_target"] = "name"
    category: Literal["bidi", "zero_width", "invisible"] = "bidi"


@dataclass(frozen=True)
class UnusedArgumentContext(_JsonSafeContext):
    """An explicit argument the resolved backend cannot act on, accepted anyway.

    Carries no argument *value*: the password variant must never surface candidates
    (``dev-docs/topics/diagnostics.md``, Guarantees), and the count
    would leak a little of the same thing.
    """

    kind: Literal["unused_argument"] = "unused_argument"
    archive_name: str | None = None
    argument: Literal["password"] = "password"
    format: str = ""
    reason: str = ""


@dataclass(frozen=True)
class EmptyArchiveContext(_JsonSafeContext):
    """A listing completed without error and contained no members."""

    kind: Literal["empty_archive"] = "empty_archive"
    archive_name: str | None = None
    format: str = ""


@dataclass(frozen=True)
class UnconfirmedFormatContext(_JsonSafeContext):
    """A format claim the archive's bytes did not (or no longer) support.

    Two events share this context:

    * **Empty listing** (``chosen_by="argument"`` / ``"extension"``): listing finished
      with zero members under a format chosen by an override or the filename, not by
      content. ``detected_format`` is what a fresh content detection reports now —
      ``None`` when every content signal declines (the extension fallback's usual case).
    * **Extension-only decode failure** (``chosen_by="extension"``): a read of a format
      chosen by the filename alone raised. ``detected_format`` is ``None``: detection
      had declined the bytes, which is why the filename decided.
    * **Probe-only decode failure** (``chosen_by="content_probe"``): listing succeeded
      (typically one fabricated single-file member) and a later read raised. ``format``
      is the probe's claim; ``detected_format`` is the same claim restated (there is no
      separate re-detection step — the probe *was* content detection).
    """

    kind: Literal["unconfirmed_format"] = "unconfirmed_format"
    archive_name: str | None = None
    format: str = ""
    chosen_by: Literal["argument", "extension", "content_probe"] = "argument"
    detected_format: str | None = None


@dataclass(frozen=True)
class DetectionDecoderLimitContext(_JsonSafeContext):
    """A detection step the caller's decoder memory cap stopped.

    ``tier`` is the step, as the detection receipt names it: ``"inner_tar"`` (looking
    inside a compressed stream for an archive), ``"content_probe"`` (decoding a sample
    to recognize a format with no magic) or ``"probe_completion"`` (decoding the whole
    source to confirm a probe's hit; the hit stands without it). ``stream_format`` is
    the codec's :class:`~archivey.StreamFormat` name (``"ZSTD"``).
    ``max_decoder_memory`` is the cap, and ``needed`` what the decoder would have
    reserved, or ``None`` when the decoder only says it is over the cap (a zstd
    window).
    """

    kind: Literal["detection_decoder_limit"] = "detection_decoder_limit"
    archive_name: str | None = None
    tier: Literal["inner_tar", "content_probe", "probe_completion"] = "inner_tar"
    stream_format: str = ""
    max_decoder_memory: int = 0
    needed: int | None = None


@dataclass(frozen=True)
class FormatConflictContext(_JsonSafeContext):
    """Extension suggested one format; content detection chose another."""

    kind: Literal["format_conflict"] = "format_conflict"
    source_name: str | None = None
    extension: str | None = None
    extension_format: str = ""
    detected_format: str = ""


@dataclass(frozen=True)
class ScanRaceContext(_JsonSafeContext):
    """Directory-archive entry vanished between listing and open (TOCTOU)."""

    kind: Literal["scan_race"] = "scan_race"
    archive_name: str | None = None
    relative_path: str = ""
    entry_kind: Literal["directory", "entry"] = "entry"


@dataclass(frozen=True)
class ArchiveEofContext(_JsonSafeContext):
    """The end of the archive did not look the way the format says it should.

    These checks share this shape, told apart by ``expected_marker``:

    - ``"two_zero_blocks"`` (``ARCHIVE_EOF_MARKER_MISSING``) — the TAR trailer itself is
      missing (``observed_kind="absent"``), short (``"short"``), or a non-null block
      where a header or the trailer belongs (``"nonzero"``). ``"nonzero"`` is always
      escalated to ``CorruptionError``: a header did not parse and the listing is
      shortened, or the file has no member and is not shown to be a TAR archive.
    - ``"second_zero_block"`` (``ARCHIVE_EOF_MARKER_MISSING``) — the first TAR trailer
      block is zero and ends the members, and the second is a full non-null block.
      Every member is listed; only the marker is damaged. ``observed_kind`` is
      ``"nonzero"`` and both byte counts are 512.
    - ``"end_of_archive_block"`` (``ARCHIVE_EOF_MARKER_MISSING``) — a RAR5 archive, or
      a volume of a RAR5 set, ends without the end-of-archive block its writers always
      put last, so the file was most likely cut at a header boundary. ``format`` is
      ``"rar"``, ``observed_kind`` is ``"absent"`` and both byte counts are 0: the
      block has no fixed size. The same marker with ``observed_kind="nonzero"``
      reports an end-of-archive block that is there but fails its header CRC; the
      members before it are all listed, ``observed_bytes`` is the offset where that
      block starts in its volume, and ``expected_bytes`` is 0. That offset counts
      from the volume's first byte, unlike member offsets, which count across the
      whole set; the message names the volume.
    - ``"end_of_central_directory"`` (``ARCHIVE_EOF_MARKER_MISSING``) — a ZIP end
      record that does not match the archive. ``observed_kind="nonzero"``: the entry
      count it declares (classic, or ZIP64 when stdlib used that record) is not the
      number of entries the central directory holds; ``observed_bytes`` is the
      record's offset in the file, a self-extractor's stub included, and
      ``expected_bytes`` is 0. ``observed_kind="short"``: the archive comment length
      runs past the end of the file; ``expected_bytes`` is
      the record's declared size (22 plus the comment length) and ``observed_bytes``
      the bytes from the record to the end of the file.
    - ``"zip64_end_of_central_directory"`` (``ARCHIVE_EOF_MARKER_MISSING``) — the ZIP64
      end record a locator announces is missing or does not match it, and the classic
      end record, none of whose fields needs it, is used instead. ``observed_kind`` is
      ``"absent"``, ``observed_bytes`` is the locator's offset in the file and
      ``expected_bytes`` is 0.
    - ``"end_of_archive_byte"`` (``ARCHIVE_EOF_MARKER_MISSING``) — an LHA archive
      ends right after its last member, without the zero byte its writers put after
      the last header. Every member is listed. ``format`` is ``"lha"``,
      ``observed_kind`` is ``"absent"``, ``expected_bytes`` is 1 and
      ``observed_bytes`` 0.
    - ``"end_of_archive_header"`` (``ARCHIVE_EOF_MARKER_MISSING``) — an ARJ archive
      ends right after its last member, without the 4-byte end header (``60 EA 00
      00``) its writers put last. Every member is listed. ``format`` is ``"arj"``,
      ``observed_kind`` is ``"absent"``, ``expected_bytes`` is 4 and
      ``observed_bytes`` 0.
    - ``"end_of_volume_space"`` (``ARCHIVE_EOF_MARKER_MISSING``) — an ISO image ends
      before the volume space its primary volume descriptor declares, so the file was
      most likely cut. ``format`` is ``"iso"``, ``observed_kind`` is ``"short"``,
      ``expected_bytes`` is the declared size and ``observed_bytes`` the file's.
    - ``"zeros_to_eof"`` (``ARCHIVE_TRAILING_DATA``) — a non-zero byte follows the
      archive's end within the first MiB past it (64 KiB for LHA), so the file carries something the
      listing did not account for. ``format`` names where the end was: ``"tar"`` for
      the TAR trailer (complete, or its second block damaged and reported as
      ``"second_zero_block"`` first), ``"7z"`` for the later of a 7z archive's next
      header and its last packed stream, ``"rar"`` for a RAR volume's end-of-archive
      block, ``"iso"`` for the furthest of an ISO image's volume space, the partitions
      its MBR or GPT lists and the GPT backup header, ``"zip"`` for the end of a ZIP's
      end-of-central-directory record and its declared comment, ``"cpio"`` for the
      CPIO trailer, ``"lha"`` for an LHA archive's end byte, ``"arj"`` for an ARJ
      archive's end header (where the scan covers 64 KiB and also allows the DOS
      end-of-file byte 0x1A), ``"cab"`` for the end a cabinet's header declares (a
      signature the header places after it is skipped, and so is the rest of a Windows
      program the cabinet is stored in), ``"xar"`` for the furthest byte
      a XAR or ``.pkg`` table of contents names (a stapled notarization ticket is
      skipped) and ``"dmg"`` for the end of an encrypted DMG image's last
      encrypted block; a format plugin names its own format. ``observed_bytes`` is that
      byte's offset past the end. RAR emits one per volume, and its offset counts from
      that volume's end block, unlike member offsets, which count across the whole set;
      the message names the volume. The UDIF layer of a DMG image (an unencrypted
      image's file, or an encrypted image's decrypted data) reports each range that no
      structure its ``koly`` block declares covers, wherever it is, so there
      ``observed_bytes`` is that byte's offset in that image, not past an end.
    - ``"directory_padding"`` (``ARCHIVE_TRAILING_DATA``) — an ISO directory block's
      padding, which starts at a zero length byte and fills the rest of the logical
      block, holds a non-zero byte. Every record before it is listed; a record whose
      length byte was damaged to zero would be missing, so it is reported. ``format``
      is ``"iso"`` and ``observed_bytes`` is that byte's offset in the image.
    - ``"end_of_stream"`` (``ARCHIVE_TRAILING_DATA``) — a compressed stream (gzip, xz,
      zstd and the other stream codecs) decoded to its end, and bytes follow that end
      which are neither another stream nor padding the format allows. ``format`` names
      the codec and ``observed_bytes`` is the compressed offset where those bytes start.
    """

    kind: Literal["archive_eof"] = "archive_eof"
    archive_name: str | None = None
    format: str = ""
    expected_marker: str = ""
    expected_bytes: int = 0
    observed_bytes: int = 0
    observed_kind: Literal["absent", "short", "nonzero"] = "absent"


@dataclass(frozen=True)
class UnlistedDataContext(_JsonSafeContext):
    """A member's data that no entry of the archive's index points to.

    A ZIP read from a source that cannot seek finds members by their local headers,
    and learns only from the central directory, after the last one, which of them the
    archive lists. A local entry the directory does not list (an update appended
    without rewriting it, or a planted member) is dropped from the listing, as the
    seekable read never sees it. ``member_name`` and ``member_id`` are what the pass
    gave it before then; ``offset`` is where its local header starts and
    ``compressed_size`` the bytes of data after it.

    A DMG disk image (``format`` ``"dmg"``) reports a partition it does not list:
    ``member_name`` is the partition's name (its partition map entry, or its run
    table), ``member_id`` is ``None``, ``offset`` is where the partition starts on
    the image's disk and ``compressed_size`` is its length in bytes.
    """

    kind: Literal["unlisted_data"] = "unlisted_data"
    archive_name: str | None = None
    format: str = ""
    member_name: str = ""
    member_id: int | None = None
    offset: int = 0
    compressed_size: int | None = None


@dataclass(frozen=True)
class UnreadSessionContext(_JsonSafeContext):
    """Another filesystem volume after the one a disc image's listing reads.

    Two cases. A raw CD image read without its ``.cue`` sheet whose sector addresses
    show no later session it can read is read from its first track, and another
    volume follows it: ``sector`` is the image's sector that holds that volume's
    primary volume descriptor. Or a ``.cue`` sheet chose a session, and the sector
    addresses of a data track after it start a later one that holds a volume:
    ``sector`` is the address, by those sector headers, of that volume's primary
    volume descriptor.
    """

    kind: Literal["unread_session"] = "unread_session"
    archive_name: str | None = None
    format: str = ""
    sector: int = 0


@dataclass(frozen=True)
class ArchiveStructureContext(_JsonSafeContext):
    """A structure of a disk image or archive that is damaged or disagrees with
    another, which the read worked around (``ARCHIVE_STRUCTURE_INCONSISTENT``).

    ``format`` is ``"dmg"``, ``"7z"`` or ``"zip"``. ``structure`` names it:

    - ``"code_signature"``: the UDIF code signature's range is outside the file or
      overlaps another structure. It is ignored; ``offset`` is where it says it starts.
    - ``"gpt_primary"``: the primary GPT header or its entry array fails its CRC or
      its geometry, and the backup at the disk's last sector is read; ``offset`` is
      the primary header's disk offset.
    - ``"partition_map"``: neither GPT copy (or the Apple partition map) can be used,
      or it is larger than archivey reads, so the partitions come from the run
      tables' sector ranges; ``offset`` is the map's disk offset.
    - ``"partition_name"``: a run table's name or a partition map's type says one
      filesystem and the partition holds another, or none; the filesystem decides.
      ``offset`` is the partition's disk offset.
    - ``"partition_start"``: the partition map and the run tables place a partition
      at different sectors; the map's range is read. ``offset`` is the map's start.
    - ``"member_type"``: an HFS+ file's BSD mode and its Finder type and creator
      disagree on whether it is a symlink; the mode decides. Reported on the member;
      ``offset`` is the file's catalog id. Also an APFS directory entry whose type
      disagrees with its inode's mode (the mode decides), with ``offset`` the inode id.
    - ``"apfs_checkpoint"``: the newest APFS checkpoint is incomplete (a
      checkpoint-map block is missing or damaged), so an older one is read.
      ``offset`` is the disk offset of that newest container superblock.
    - ``"link_count"``: an APFS file's sibling-link records (one per hard-link name)
      disagree with its inode's link count; the directory records decide what is
      listed. ``offset`` is the inode id.
    - ``"key_entry"``: a password key entry of an encrypted DMG image that archivey
      cannot use (another key derivation, cipher or mode, or a field out of range),
      skipped because another password entry is usable. A password for it is
      rejected as wrong. ``offset`` is the entry's file offset.
    - ``"folder_thread"``: HFS+ folders whose thread record is missing, unreadable, or
      names another parent or name than the folder record. Reported once per volume; the folder
      records decide the paths, and ``offset`` is the first such folder's catalog id.
    - ``"end_record"`` (ZIP): the file holds two usable end of central directory
      records, one inside the other's archive comment, so two tools can list
      different members. ``offset`` is the one not used.
    - ``"directory"`` (ZIP): the end record's offset points at one central directory,
      and another ends right before the end record. The second is used, as ``unzip``
      uses it; ``offset`` is the first.
    - ``"zip64_end_record"`` (ZIP): the ZIP64 end record and the end record give
      different directories or entry counts, although the end record does not defer to
      the ZIP64 one. The ZIP64 values are used; ``offset`` is the end record.
    - ``"start_header"`` (7z): the start header is zero, as 7-Zip leaves it when a
      write stops before it fills it in, so the end header was found by its position,
      as 7-Zip finds it: from the last pair of its first two bytes in the file's last
      512 bytes, to the end of the file. ``offset`` is where that end header starts in
      the source.
    """

    kind: Literal["archive_structure"] = "archive_structure"
    archive_name: str | None = None
    format: str = ""
    structure: str = ""
    offset: int = 0


@dataclass(frozen=True)
class MemberTimestampContext(_JsonSafeContext):
    """A stored timestamp field was present but unusable / out of range.

    ``source`` names the representation the value came from, such as ``"dos"``,
    ``"ntfs"``, ``"tar"`` or ISO's ``"directory_record"``. ``field`` names the
    ``ArchiveMember`` attribute the value would have filled (``"modified"``,
    ``"accessed"``, ``"created"`` or ``"ctime"``) in every format; the stored field's
    own name, such as ZIP's ``date_time`` or a PAX ``atime`` record, is in the message.
    ``value_repr`` is the stored value as text.
    """

    kind: Literal["member_timestamp"] = "member_timestamp"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    field: str = ""
    source: str = ""
    value_repr: str = ""


@dataclass(frozen=True)
class MemberHeaderDamageContext(_JsonSafeContext):
    """A member is listed from a header that failed its checksum
    (``MEMBER_HEADER_DAMAGED``).

    ``header_offset`` is where the damaged header starts, counted from the start of
    the file named by ``volume_index``: its 0-based position in a volume set, or
    ``None`` for an archive in one file. ``format`` is the archive format's name.
    """

    kind: Literal["member_header_damage"] = "member_header_damage"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    format: str = ""
    volume_index: int | None = None
    header_offset: int = 0


@dataclass(frozen=True)
class MemberHeaderRecordContext(_JsonSafeContext):
    """An optional metadata record inside a member header was unreadable.

    The record was dropped and the member listed without whatever it carried, so the
    field it would have populated is absent rather than wrong. ``record`` names the
    record as the format calls it (a RAR5 extra area's ``hash``, ``time``, ``redir``,
    ``version``; ZIP's Unicode Path extra field, ``unicode_path``, its Unicode Comment
    extra field, ``unicode_comment``, and its Unix owner extra fields, ``unix_owner``;
    ISO's Rock Ridge records, ``rock_ridge``, and its alternate-name entry, ``NM``, when
    it spells an empty name; a TAR device header's ``device_numbers``,
    when its devmajor or devminor field is not a number); ``record_id`` is its numeric
    type where the format has one (0x7075 for ``unicode_path``, 0x6375 for
    ``unicode_comment``, the field's tag for ``unix_owner``), so an unnamed record is
    still identifiable.

    Two RAR5 ``record`` values name no dropped record, and nothing is left unset for
    them. ``"unplaced bytes"`` is bytes between a header's fixed fields and its
    declared extra area, which were skipped. ``"unmatched copies"`` is on the ``QO``
    quick-open service header, whose payload was read whole: some of its cached FILE
    header copies match no header the walk reached, which ``rar`` never writes, so the
    record is damaged or crafted. The listing comes from the headers the walk read, as
    with ``unrar``. ``reason`` says how many copies; ``record_id`` is ``None``.

    A RAR5 member header is attacker-sized, so how many records one member may drop is
    capped and reaching the cap stops the header being read; an ISO Rock Ridge entry
    list stops at its first malformed entry. ``list_truncated`` is true on the one
    diagnostic reporting either cut — it is the *record* list that was cut short, not
    the archive's listing; ``record`` names nothing on that one. Everywhere else it is
    false. ZIP never sets it: a member reports at most one ``unicode_path``, one
    ``unicode_comment`` and one ``unix_owner`` record.

    A RAR5 archive's own ``CMT`` and ``QO`` service headers carry the same records
    and are reported the same way, plus the ``QO`` header's ``"unmatched copies"``
    above, and they are not members: those diagnostics
    carry an empty ``member_name`` and a ``member_id`` of ``None``, and the message
    names the header and what the archive therefore does without. How many such
    damaged headers one archive describes is bounded, so there is one further shape:
    a single diagnostic, in the same empty-``member_name`` shape but naming no header
    and with ``list_truncated`` false, saying how many were left undescribed. The
    ``"unmatched copies"`` diagnostic is never one of those left out.
    """

    kind: Literal["member_header_record"] = "member_header_record"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    record: str = ""
    record_id: int | None = None
    reason: str = ""
    list_truncated: bool = False


@dataclass(frozen=True)
class SymlinkTargetContext(_JsonSafeContext):
    """Symlink/hardlink target could not be resolved inside the archive."""

    kind: Literal["symlink_target"] = "symlink_target"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class DigestContext(_JsonSafeContext):
    """Stored digest present but not verifiable with the available data."""

    kind: Literal["digest"] = "digest"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    algorithm: str = ""
    reason: str = ""


@dataclass(frozen=True)
class DirectoryDataContext(_JsonSafeContext):
    """A directory entry declares member data, which extraction does not write.

    ``size`` is the declared uncompressed size and ``compressed_size`` the stored
    one (``None`` where the format does not record it). The directory is still
    created. A declared size is reachable through ``open()`` / ``read()`` and the
    stream ``stream_members()`` yields for the directory, where the backend can decode
    the body (RAR delivers stored data only), except a bit-3 ZIP directory read from
    a source that cannot seek: its size arrives after its data, so the pass yields
    ``None`` for it and the message says so. A ``size`` of 0 over a non-empty body
    has nothing to read, so ``open()`` refuses it and the pass yields ``None``.
    """

    kind: Literal["directory_data"] = "directory_data"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    size: int = 0
    compressed_size: int | None = None


@dataclass(frozen=True)
class LinkDataContext(_JsonSafeContext):
    """A TAR symlink or hard link header declares data, which nothing delivers.

    ``size`` is the declared byte count. The link is listed and extracted as a link;
    the declared blocks are skipped so the members after them stay listed. Nothing
    reads them: ``open()`` on a link reads its target.
    """

    kind: Literal["link_data"] = "link_data"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    size: int = 0


@dataclass(frozen=True)
class HeaderAmbiguityContext(_JsonSafeContext):
    """A member's headers take a shape no known writer produces, which readers
    resolve differently. archivey reads a TAR as GNU tar 1.35 does, an RPM as
    ``rpm`` does, and a ZIP as APPNOTE and unzip do.

    ``ambiguity`` names the shape:

    - ``"both_families"``: a PAX record overrode a GNU long name or link name. The
      record is the member's own or a global ``path``, its ``GNU.sparse.name``, or a
      ``linkpath``; the PAX record wins.
    - ``"repeated"``: one field set twice. That is two GNU long name or long link
      headers, a PAX keyword twice in one header, or two ``x`` headers for one
      member, of which only the last applies. The last value wins, the first in a
      global header.
    - ``"global_member_field"``: a global PAX header sets ``path``, ``linkpath`` or
      ``size`` for every member after it.
    - ``"nul_in_value"``: a PAX ``path``, ``linkpath``, ``uname``, ``gname`` or
      ``GNU.sparse.name`` holds a NUL byte; the value ends there. Or a PAX keyword
      holds one; the whole keyword is used.
    - ``"global_replaced"``: a global header drops a keyword an earlier global header
      set. GNU tar replaces the global records, ``tarfile`` merges them.
    - ``"mixed_chain"``: a GNU long name or link name header and an ``x`` header
      both extend one member, and no PAX record overrode the long name. Both apply
      to the member; a reader that knows only PAX applies the ``x`` header (its
      ``size`` too) to the long name header instead.
    - ``"global_in_chain"``: a global header comes between an ``x`` or long name
      header and its member. The extended header applies to the member.
    - ``"empty_value"``: the last ``x`` header record of ``path``, ``mtime``,
      ``atime``, ``ctime``, ``uid`` or ``gid`` has an empty value, which is skipped:
      the value in force before it stays.
    - ``"leading_zero"``: a PAX ``size``, ``GNU.sparse.size`` or
      ``GNU.sparse.realsize`` with a leading zero, read as decimal (a reader that
      takes it as octal frames or sizes the member differently).
    - ``"field_tail"``: the member header's ``size``, ``name``, ``prefix`` or
      ``linkname`` field, or the size field of an extended header before it
      (``field`` ``"x size"``, ``"g size"``, ``"L size"`` or ``"K size"``), has bytes
      after the NUL or blank that ends it, which are ignored. A member field an
      extended header overrode does not count.
    - ``"size_on_no_data"``: a directory or link header has a size, and another
      header follows it at once, so the size names no data.
    - ``"signed_checksum"``: a header's checksum matches only the signed sum of its
      bytes, as SunOS 4 and Ultrix tars wrote it; a reader that takes the POSIX
      unsigned sum refuses the header.
    - ``"magic_version"``: the POSIX magic with a version other than ``00`` or NULs;
      a reader that takes the header as v7 drops its name prefix.
    - ``"newline_in_value"``: a PAX value, other than an extended attribute's or an
      ACL's, holds a newline and then text that looks like a record (``12 size=512``),
      or a PAX keyword holds a newline; a reader that splits records on lines reads
      another record. A newline alone, as in a file name, is not reported.
    - ``"copies_differ"`` (RPM): a symlink's payload entry stores another target than
      the header's ``FILELINKTOS``. The member keeps the header's, which ``rpm``
      installs and the header digests cover; ``rpm2cpio | cpio`` makes the payload's.
      It is found when a read of another file passes the entry, after the link is
      listed. ``field`` is ``"FILELINKTOS"``.
    - ``"zip64_unused"`` (ZIP): a central directory entry has a ZIP64 extra field
      although none of its size and offset fields is all ones, and the field's values
      differ from the entry's. APPNOTE has the field hold only deferred values, so the
      entry's are used, as unzip and ``zipfile`` read them; a reader that takes the
      field anyway lists another size or reads other bytes. ``field`` is the first
      value that differs: ``"uncompressed size"``, ``"compressed size"`` or
      ``"local header offset"``.
    - ``"unicode_path"`` (ZIP): a central directory entry has an Info-ZIP Unicode Path
      extra field that readers resolve to different names: it has an unknown version,
      comes twice with two names, sits beside the UTF-8 flag with another name, or
      gives an ASCII name other than the stored one. A writer adds one, for a name
      that is not ASCII. ``field`` is ``"name"``.

    ``field`` is the PAX keyword (the header field's name for ``"field_tail"``,
    ``"size"`` for ``"size_on_no_data"``, ``"chksum"`` for ``"signed_checksum"`` and
    ``"version"`` for ``"magic_version"``), with ``"path"`` and ``"linkpath"`` standing for GNU
    long name and long link headers, ``"x"`` for a repeated ``x`` header and for
    ``"mixed_chain"``, and ``"g"`` for ``"global_in_chain"``. A global
    header's shape is reported on the member after it.

    A shape is reported once per member. When it holds for several fields, ``field``
    is the first, ``more_fields`` counts the others, and the message names a few of
    them.
    """

    kind: Literal["header_ambiguity"] = "header_ambiguity"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    ambiguity: Literal[
        "both_families",
        "repeated",
        "global_member_field",
        "nul_in_value",
        "global_replaced",
        "mixed_chain",
        "global_in_chain",
        "empty_value",
        "leading_zero",
        "field_tail",
        "size_on_no_data",
        "signed_checksum",
        "magic_version",
        "newline_in_value",
        "copies_differ",
        "zip64_unused",
        "unicode_path",
    ] = "repeated"
    field: str = ""
    more_fields: int = 0


@dataclass(frozen=True)
class EncryptedVerificationContext(_JsonSafeContext):
    """An encrypted member's stream closed before its digest checked the password.

    ``check`` names what accepted the password: ``"weak_open_check"`` (a per-open
    check weaker than 2⁻³², such as ZipCrypto's check byte or WinZip AES's
    ``pw_verify``), ``"confirm_budget_exhausted"`` (confirmation survived its bounded
    prefix without reaching a checksum) or ``"no_password_check"`` (the member carries
    no password check at all, as RAR3/4 data does, so nothing accepted the password
    before decoding). ``reason`` names why the digest was not reached:
    ``"partial_read"`` (closed before the end) or ``"seek"`` (a seek that jumped past
    the bytes read so far gave up a CRC; a ZIP member's CRC-32 or WinZip AES HMAC
    survives seeks, so for a ZIP member it means only that a failed seek left the
    position unknown). No password or key material is ever carried.

    ``member.verified`` answers the same question for a caller who asks. The code is for
    one who does not.
    """

    kind: Literal["encrypted_verification"] = "encrypted_verification"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    check: str = ""
    reason: str = ""


@dataclass(frozen=True)
class SeekIndexContext(_JsonSafeContext):
    """A seek index could not be read, or a decode proved it wrong.

    An index that could not be read is not used, so the stream may decompress again
    on a rewind. An index that a decode proved wrong is dropped: seeks resume only from
    points found by decoding, and the size is the decoded one (a size query decodes to
    the end until a decode has).
    """

    kind: Literal["seek_index"] = "seek_index"
    archive_name: str | None = None
    member_name: str | None = None
    member_id: int | None = None
    codec: str = ""
    scan: str = ""
    # The failing exception's class name, or "SeekIndexContradicted" (scan
    # "decode_check") for an index a decode proved wrong.
    error_type: str = ""


@dataclass(frozen=True)
class SeekTableThinnedContext(_JsonSafeContext):
    """A seek table passed its entry cap or its total for plugin block states and kept
    a spaced subset: it still works, with points further apart, so a seek may decode
    further than it would otherwise."""

    kind: Literal["seek_table_thinned"] = "seek_table_thinned"
    archive_name: str | None = None
    member_name: str | None = None
    member_id: int | None = None
    codec: str = ""
    # Which index was thinned, such as "seek_table" or "bgzf_blocks".
    scan: str = ""


@dataclass(frozen=True)
class StreamRewindContext(_JsonSafeContext):
    """A backward seek re-decompressed from an earlier offset (no accelerator)."""

    kind: Literal["stream_rewind"] = "stream_rewind"
    archive_name: str | None = None
    member_name: str | None = None
    member_id: int | None = None
    codec: str = ""
    from_offset: int = 0
    to_offset: int = 0
    accelerator: str | None = None


@dataclass(frozen=True)
class SolidReopenContext(_JsonSafeContext):
    """An ``open()`` of a solid 7z or RAR member decompressed data again.

    ``member_name`` and ``member_id`` name the member being opened. ``bytes_again`` is
    how much of what this open decompressed an earlier open on the same reader had
    already decompressed: the part of the solid block before the member, and the
    member's own bytes only when an earlier open decompressed them for another member.
    On a 7z archive, a member whose stream is still open counts as decompressed to its
    end, since it may still be read that far.
    """

    kind: Literal["solid_reopen"] = "solid_reopen"
    archive_name: str | None = None
    member_name: str | None = None
    member_id: int | None = None
    bytes_again: int = 0


@dataclass(frozen=True)
class SelectorUnmatchedContext(_JsonSafeContext):
    """One ``members=`` selector entry matched no member of the archive.

    ``entry`` is the name the caller passed (``entry_kind="name"``), or the name of
    the ``ArchiveMember`` the caller passed (``entry_kind="member"``). A member entry
    matches by identity, so it is unmatched when it came from another archive or
    another reader, or was built by hand and carries no identity.
    """

    kind: Literal["selector_unmatched"] = "selector_unmatched"
    archive_name: str | None = None
    entry: str = ""
    entry_kind: Literal["name", "member"] = "name"


@dataclass(frozen=True)
class SpecialFileDataContext(_JsonSafeContext):
    """A member whose stored type is a device, FIFO or socket carries data, so it is
    listed as a ``FILE`` (design rule DR-25).

    Info-ZIP's ``zip -FI`` stores a named pipe's content under the pipe's own FIFO mode,
    and unzip, 7-Zip, bsdtar and ``zipfile`` all write such an entry as a regular file,
    so archivey does too: the bytes are the content. ``special_file_type`` is what the
    archive called the entry (the same value as ``extra["special_file_type"]``) and
    ``size`` the bytes it stores. Advisory: nothing is hidden or misread, so it is not
    in :data:`ARCHIVE_INTEGRITY_CODES`.
    """

    kind: Literal["special_file_data"] = "special_file_data"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    special_file_type: str = ""
    size: int | None = None


@dataclass(frozen=True)
class LocalHeaderContext(_JsonSafeContext):
    """A ZIP member's local header disagrees with its central directory entry, and the
    member is read anyway.

    ``field`` says on what. ``"name"``, ``"method"``, ``"offset"`` and ``"size"`` come
    with ``MEMBER_LOCAL_HEADER_DIFFERS``, ``"crc32"`` with ``MEMBER_LOCAL_CRC_USED``.

    ``"name"``: the local header stores other name bytes (``local_raw_name_base64``),
    such as another code page or ``\\`` for ``/``. The member keeps the central
    directory's name, as unzip and 7-Zip read it; a tool that trusts the local header
    shows another name, so ``STRICT`` refuses the member.

    ``"method"``: the local header names another compression method (``local_method``)
    than the directory (``central_method``). The member is decoded by the local method,
    which sits next to the data and is the one a read from a pipe uses, so a file and a
    pipe read the same bytes; the CRC-32 still checks them. A tool that trusts the
    directory decodes other bytes or fails, so ``STRICT`` refuses the member.

    ``"offset"``: the local header is not where the central directory's position puts
    it (``central_offset``) but at the offset the entry stores (``local_offset``), both
    absolute positions in the file. Bytes were lost from the archive, or added to it,
    between the member and the directory; the member is read from ``local_offset``,
    where a header with its name, method, CRC-32 and sizes is, and the data is
    checked as for any member (by its CRC-32, or by its HMAC for a WinZip AE-2
    member). ``STRICT`` refuses the member.

    ``"size"``: the local header gives other sizes than the directory, and no data
    descriptor defers them. The directory's sizes are used, so a tool that trusts the
    local header reads more or fewer bytes; ``STRICT`` refuses the member. A read from
    a pipe has only the local sizes, and fails.

    ``"crc32"``: the central directory stores CRC-32 0 and the local header a non-zero
    value (``local_crc32``). The data is checked against the local value, as unzip
    checks it, and ``hashes`` holds it. Every Adobe AIR package stores
    ``META-INF/AIR/hash`` this way; ``STRICT`` reads it.
    """

    kind: Literal["local_header"] = "local_header"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    field: Literal["name", "method", "crc32", "offset", "size"] = "name"
    local_raw_name_base64: str | None = None
    local_crc32: int | None = None
    local_method: int | None = None
    central_method: int | None = None
    local_offset: int | None = None
    central_offset: int | None = None


@dataclass(frozen=True)
class OffsetWrapContext(_JsonSafeContext):
    """An offset the archive stores is short of where its record is by a multiple of
    2³², because the writer stored a 32-bit field past 4 GiB without ZIP64.

    macOS Archive Utility (Finder's Compress, ``ditto -c -k``) writes such ZIPs. The
    reader adds 2³² to an offset that falls below the furthest end of the members before
    it, until it no longer does, and keeps the result only when a local header with the
    member's name starts there; the member's CRC-32 is still checked when it is read.
    ``record`` says which offset was corrected:

    - ``"local_header"`` — a central directory entry's local header offset.
      ``member_name`` and ``member_id`` name the member.
    - ``"central_directory"`` — the end record's offset of the central directory. The
      archive is reported once, with an empty ``member_name`` and a ``member_id`` of
      ``None``.

    ``stored_offset`` is the value in the archive and ``corrected_offset`` the one used,
    both counted as the format counts them (before a self-extractor stub's length is
    added).
    """

    kind: Literal["offset_wrap"] = "offset_wrap"
    archive_name: str | None = None
    format: str = ""
    member_name: str = ""
    member_id: int | None = None
    record: Literal["local_header", "central_directory"] = "local_header"
    stored_offset: int = 0
    corrected_offset: int = 0


@dataclass(frozen=True)
class SizeWrapContext(_JsonSafeContext):
    """A ZIP member's stored sizes are its real sizes modulo 2³², because the writer
    stored 32-bit fields for a member past 4 GiB without ZIP64.

    macOS Archive Utility (Finder's Compress, ``ditto -c -k``) writes such ZIPs. The
    reader corrects sizes only for an entry that carries that writer's fields (version
    made by Unix 2.1, a data descriptor, only the ``0x5855`` extra field) in an archive
    with no ZIP64 records:

    - The compressed size is measured from the layout: the member's data and data
      descriptor end where the next local header starts, or the central directory,
      and that end must be past the stored size's by a multiple of 2³².
    - A stored member's size is its compressed size. A deflated member's size is the
      stored value plus a multiple of 2³² that deflate's ratio allows (at most 1032 to
      1; nothing bounds it from below). When it allows several, the size is unknown
      until a read: ``size`` is ``None`` here and on the
      member, and ``extra["size_mod_2_32"]`` holds the stored value. A read that
      reaches the end checks the length against both, then the CRC-32, and only then
      fills in ``member.size``.

    ``stored_*`` are the values in the archive; ``compressed_size`` and ``size`` the
    ones the member carries.
    """

    kind: Literal["size_wrap"] = "size_wrap"
    archive_name: str | None = None
    format: str = ""
    member_name: str = ""
    member_id: int | None = None
    stored_compressed_size: int = 0
    compressed_size: int = 0
    stored_size: int = 0
    size: int | None = None


@dataclass(frozen=True)
class SourceChangeContext(_JsonSafeContext):
    """Why a change to a remote source would go undetected.

    ``protocol`` is the first protocol of the ``fsspec`` file system the archive is
    read from (``"s3"``, ``"https"``, ``"memory"``). ``reason`` says why nothing
    shows that the object was replaced, or that the archive is
    read through fsspec's decompressing file (``compression=``), which archivey cannot
    check at all.
    """

    kind: Literal["source_change"] = "source_change"
    archive_name: str | None = None
    protocol: str = ""
    reason: str = ""


@dataclass(frozen=True)
class PathRefusedContext(_JsonSafeContext):
    """Why an ``archivey://`` file system's tree leaves a member out. ``policy`` is the
    file system's :class:`~archivey.ExtractionPolicy` value and ``reason`` the refusal
    the extraction checks give (``"Path traversal ('..') in member name"``).
    """

    kind: Literal["path_refused"] = "path_refused"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    policy: str = ""
    reason: str = ""


@dataclass(frozen=True)
class MemberNotWrittenContext(_JsonSafeContext):
    """Which member a writer left out, and why, in ``reason``.

    ``failed`` is ``True`` when the member could not be read, so that something is
    missing. It is ``False`` when nothing went wrong: the format has no entry for a
    socket, and an archive does not hold itself. Experimental, as its code is."""

    kind: Literal["member_not_written"] = "member_not_written"
    archive_name: str | None = None
    member_name: str = ""
    reason: str = ""
    failed: bool = True


@dataclass(frozen=True)
class MemberSourceGrewContext(_JsonSafeContext):
    """Which file grew after a writer listed it, and how many of its bytes, from the
    start, the archive holds. Experimental, as its code is."""

    kind: Literal["member_source_grew"] = "member_source_grew"
    archive_name: str | None = None
    member_name: str = ""
    stored_size: int = 0


@dataclass(frozen=True)
class MemberNameUnsafeContext(_JsonSafeContext):
    """Which member has a name that leads out of the folder an archive is unpacked in,
    and why, in ``reason``. Experimental, as its code is."""

    kind: Literal["member_name_unsafe"] = "member_name_unsafe"
    archive_name: str | None = None
    member_name: str = ""
    reason: str = ""


@dataclass(frozen=True)
class MemberMetadataDroppedContext(_JsonSafeContext):
    """The :class:`~archivey.ArchiveMember` fields the written format cannot hold, by
    name, such as ``("windows_attrs",)``. ``"hardlink"`` stands for a hard link that
    became a full copy. Experimental, as its code is."""

    kind: Literal["member_metadata_dropped"] = "member_metadata_dropped"
    archive_name: str | None = None
    member_name: str = ""
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnknownMemberTypeContext(_JsonSafeContext):
    """A member header has a type archivey does not know: a TAR typeflag, a RAR5
    redirect type, or the file-type bits of another format's mode, from a format plugin.

    For TAR, POSIX reserves ``A`` to ``Z`` for vendors and leaves the rest undefined; GNU tar
    extracts any typeflag it does not know as a regular file and warns ("Unknown file
    type"). A header that declares data is listed as a ``FILE`` of that ``size``,
    readable and extracted (design rule DR-25); one that declares none stays ``OTHER``.
    ``stored_type`` is the format's own spelling of the type: for TAR the typeflag byte
    as a one-character string (the byte as Latin-1), the same byte as
    ``extra["tar.type"]``; for a RAR5 redirect the type number in decimal (``"6"``);
    for CPIO the mode's file-type bits in octal (``"0o130000"``); a plugin chooses its
    own. ``size`` is the member's
    ``size``, ``None`` for an ``OTHER`` member. Advisory, so it is not in
    :data:`ARCHIVE_INTEGRITY_CODES`: a TAR member's bytes are delivered and nothing is
    hidden, and a RAR5 redirect of an unknown type holds no bytes, while its stored
    target, which names nothing ``unrar`` creates, is not kept.
    """

    kind: Literal["unknown_member_type"] = "unknown_member_type"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    stored_type: str = ""
    size: int | None = None


@dataclass(frozen=True)
class NameDuplicateContext(_JsonSafeContext):
    """A member has the name of an earlier member, and the two are not both
    directories. ``earlier_member_id`` is the latest member of that name listed
    before it (listing order, whatever order the archive's own index keeps), and
    ``earlier_type`` and ``member_type`` are the two members' ``MemberType`` values
    (``"file"``, ``"symlink"`` ...). A repeated directory is not reported: every reader
    makes the same tree of it. Members a backend lists as superseded versions (a RAR
    file version, an older ISO 9660 version) are not compared.
    """

    kind: Literal["name_duplicate"] = "name_duplicate"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    earlier_member_id: int | None = None
    earlier_type: str = ""
    member_type: str = ""


@dataclass(frozen=True)
class UnexpectedNameDuplicateContext(_JsonSafeContext):
    """A member has the name of an earlier member in a format whose layout gives no
    meaning to a repeated name (``MEMBER_NAME_DUPLICATE_UNEXPECTED``).

    ``format`` names the format whose rule it breaks (``"cab"`` or ``"xar"``). A XAR's
    names are compared after normalization, as the listing presents them, and a
    cabinet's by their stored bytes. The member also reports
    ``MEMBER_NAME_DUPLICATE`` with :class:`NameDuplicateContext`, which names the
    earlier member; this code adds that the format allows no repeat, and
    ``DiagnosticPolicy.STRICT`` raises on it.
    """

    kind: Literal["name_duplicate_unexpected"] = "name_duplicate_unexpected"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    format: str = ""


@dataclass(frozen=True)
class ReaderDisagreementContext(_JsonSafeContext):
    """A member, or a file in another tree of an ISO image, takes a shape that real
    writers produce and readers read differently. Each bullet below says what archivey
    does with its shape.

    ``shape`` names it:

    - ``"file_named_as_directory"``: a TAR regular-file header whose name ends in
      ``/``. It is a directory, as GNU tar extracts it (v7 tars store directories this
      way); other readers make an empty file of it or refuse it.
    - ``"link_name_on_file"``: a TAR regular file that also stores a link name, in
      its header's field or a PAX ``linkpath``. The link name is not used, as GNU tar
      ignores it; a reader that goes by the link name makes a link.
    - ``"star_prefix"``: a ustar header with star's ``tar\\0`` mark whose prefix runs
      past star's 131 bytes. archivey joins the whole field to the name, as GNU tar
      does; star reads the bytes after 131 as times.
    - ``"gnu_prefix_bytes"``: an old GNU header with bytes where ustar keeps the
      prefix, which GNU tar uses for times in incremental archives. They are not part
      of the name; a reader that joins the prefix for every magic names the member
      differently.
    - ``"hardlink_to_symlink"``: a hard link whose target is a symlink. It links to
      the symlink, as ``link()`` does on Linux; a reader that follows the symlink
      links to its target instead.
    - ``"nul_in_name"``: a name with a NUL in it, which a format that stores a name's
      length can hold (ZIP, CPIO). It is listed whole, and extraction skips the member
      under every policy, since no filesystem takes the name (a filter that rewrites
      the name, such as ``sanitize_names``, writes it); unzip writes the name up to
      the NUL, and 7-Zip refuses the archive.
    - ``"directory_attribute_without_slash"``: a ZIP entry whose attributes (a Unix
      directory mode, or the DOS directory bit) mark it a directory, named without the
      final ``/``. It is a directory, as 7-Zip and libarchive extract it and as
      APPNOTE 4.4.15 marks it; unzip and ``zipfile`` go by the name and write a file.
    - ``"file_only_in_joliet"``, ``"file_only_in_iso9660"`` and ``"file_only_in_udf"``:
      an ISO image whose Joliet, plain ISO 9660 or UDF tree holds a file the tree
      archivey lists does not (Rock Ridge, else Joliet). Windows and 7-Zip read Joliet
      and UDF, a reader without Joliet the plain tree, Linux and xorriso Rock Ridge;
      each sees the files of its own tree. ``member_name`` is the file's path in that
      tree and ``member_id`` is ``None``: it is not a member. Files are matched by the
      data they point at; at most 16 are reported per tree.
    """

    kind: Literal["reader_disagreement"] = "reader_disagreement"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    shape: Literal[
        "file_named_as_directory",
        "link_name_on_file",
        "star_prefix",
        "gnu_prefix_bytes",
        "hardlink_to_symlink",
        "nul_in_name",
        "directory_attribute_without_slash",
        "file_only_in_joliet",
        "file_only_in_iso9660",
        "file_only_in_udf",
    ] = "file_named_as_directory"


@dataclass(frozen=True)
class SalvageScanContext(_JsonSafeContext):
    """A salvage search found a member past damage (``MEMBER_FOUND_BY_SCAN``), or
    the walk reached it from a member the search found, or content no header names
    (``MEMBER_NAME_UNKNOWN``), or a member an undamaged archive's index leaves out
    (``MEMBER_HIDDEN``).

    ``format`` is the archive format's name. ``method`` says how the member was
    found:

    - ``"header_search"``: a search for a header that passes the format's checks, and
      the walk on from the header it found (for 7z, an end header found by a search
      of the file's tail, or a copy of the header found in the packed area);
    - ``"held_link"``: a hard link whose header the normal walk read whole before the
      damage and held for data a later link carries (CPIO ``newc`` and ``crc``), which
      no link before the damage did;
    - ``"header_repair"``: a header whose stored fields salvage corrected under a CRC,
      or used although it fails its own CRC (7z: the start header, or the end header
      when its parse and decode check it);
    - ``"content"`` (``MEMBER_NAME_UNKNOWN``): content found where no header names it,
      listed under a name archivey made (for 7z, a packed stream with no usable
      header; for a single-file stream, a later segment, named by ``segment``).
      ``unchecked`` then always holds ``"name"``; 7z adds ``"filters"`` (a
      filter that followed the codec is not known) and ``"size"`` when the size is not
      known;
    - ``"next_volume"``: the normal walk of a later volume of a multi-volume set,
      which only salvage goes on to after a volume that ended in damage;
    - ``"stream_segment"``: a member the walk reached without a search in a later
      segment of a compressed stream, after compressed bytes the codec could not
      decode (``RegionSkippedContext`` with ``reason="undecodable"``);
    - ``"unlisted_header"`` (``MEMBER_HIDDEN``): the same search as
      ``"header_search"``, over the bytes of an undamaged archive that nothing it lists
      accounts for (for ZIP, a local header the central directory leaves out);
    - ``"second_copy"``: the archive describes the member's data twice, and the copy
      that decides the listed member disagrees with this one (for ZIP, a local header
      whose name, sizes, CRC-32 or encryption differ from its central directory
      entry's). Both are listed. ``MEMBER_HIDDEN``, or
      ``MEMBER_FOUND_BY_SCAN`` in a damaged archive (as ``MEMBER_HIDDEN`` defines it).

    ``offset`` is where the member's header starts, counted from the start of its
    layer (``RegionSkippedContext.layer``), and in a multi-volume set from the start
    of its volume; for 7z, where the end header used starts, and for ``"content"``,
    where the content starts. ``volume_index`` is that volume's 0-based position in
    the set (not the format's own volume number), or ``None`` for an archive in one
    file.

    ``segment`` is the stream segment the header or content is in, for a layer that a
    damaged compressed stream splits into segments: the stream from its start is
    segment 1, and each run of units the codec decodes after a gap is the next one.
    ``None`` on a layer without segments. ``decoded_offset_known`` is ``False`` when
    the decoded size of the bytes lost before that segment is not known: ``offset``
    then counts from the segment's first byte, not from the stream's start.

    ``confirmed`` is ``True`` when the header after the member's data passes the same
    checks, or is the format's clean end, and for a ``"second_copy"``, whose data the
    listed copy places. For ZIP, whose headers carry no check, it is
    ``True`` when a ZIP record follows the member's data, when the data ends exactly
    where the searched bytes do, or when stored data matches its CRC-32. A format whose
    headers carry a 32-bit check confirms a header by that check alone: RAR5 by its
    CRC-32, while RAR 1.5-4, with a CRC16, needs the position after the data. A header
    that fails its own check is confirmed only when the walk follows its sizes to a
    position that confirms, and the message says so. For 7z, ``confirmed`` is ``True``
    when a CRC-32 confirmed the end header used. An unconfirmed member's sizes are
    checked by nothing, so its data may run into other members' bytes. A ``"held_link"``
    member has size 0 and no data of its own, and the normal walk read its header whole:
    ``confirmed`` is ``False`` only because the header after it is the damage.

    ``unchecked`` names the fields no check covers. For a format that searches for
    member headers it always holds ``"position"``: nothing says the member belongs at
    this level of the archive, since a header of an archive stored inside a member
    passes the checks too. A format adds the fields its damage could leave wrong, such
    as ``"name"`` when a long name may have been in the lost region. A 7z member
    listed from an end header a CRC-32 confirmed has it empty, and so does a
    ``"next_volume"`` member: the walk read the header where the volume's own start
    puts it.
    """

    kind: Literal["salvage_scan"] = "salvage_scan"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    format: str = ""
    method: Literal[
        "header_search",
        "held_link",
        "header_repair",
        "content",
        "next_volume",
        "stream_segment",
        "unlisted_header",
        "second_copy",
    ] = "header_search"
    offset: int = 0
    confirmed: bool = False
    unchecked: tuple[str, ...] = ("position",)
    volume_index: int | None = None
    segment: int | None = None
    decoded_offset_known: bool = True


@dataclass(frozen=True)
class RegionSkippedContext(_JsonSafeContext):
    """A salvage search stepped over a range (``ARCHIVE_REGION_SKIPPED``).

    ``format`` is the archive format's name. ``layer`` is ``"archive"`` for the
    archive's own bytes, or the name of the codec whose decoded stream was searched,
    such as ``"gzip"``. ``offset`` is where the range starts in that layer, and
    ``length`` its length in bytes, or ``None`` when it is not known. In a
    multi-volume set ``offset`` counts from the start of the volume
    ``volume_index`` names (its 0-based position in the set); ``volume_index`` is
    ``None`` for an archive in one file. ``segment`` and ``decoded_offset_known`` are
    as in :class:`SalvageScanContext`: on a decoded layer that a damaged stream splits
    into segments, the segment ``offset`` counts in, and whether it counts from the
    stream's start (``True``) or from the segment's first byte.

    ``reason`` says why the range was skipped:

    - ``"no_header"``: no header in the range passes the format's checks.
    - ``"undecodable"``: compressed bytes from a codec unit (a bzip2 block) that failed
      its check to the next unit that passes, or to the end of the input when none
      does. ``layer`` is the layer of the codec's input: ``"archive"`` for a
      ``.tar.bz2``.
    - ``"search_limit"``: :attr:`SalvageLimits.max_search_bytes
      <archivey.config.SalvageLimits.max_search_bytes>` stopped the search, which started at
      ``offset``, or, in a search for a stream segment, the bound on the work of trial
      decodes that failed (four times the bytes searched, plus 1 MiB); the message
      says which. Nothing after it is listed. ``length`` is ``None``.
    - ``"report_limit"``: the record after the last one
      :attr:`SalvageLimits.max_reported_regions
      <archivey.config.SalvageLimits.max_reported_regions>` allows. ``offset`` is where the
      first range not reported starts, ``length`` is ``None``, and the message counts
      the ranges not reported.
    """

    kind: Literal["region_skipped"] = "region_skipped"
    archive_name: str | None = None
    format: str = ""
    layer: str = "archive"
    offset: int = 0
    length: int | None = None
    reason: Literal["no_header", "undecodable", "search_limit", "report_limit"] = (
        "no_header"
    )
    volume_index: int | None = None
    segment: int | None = None
    decoded_offset_known: bool = True


@dataclass(frozen=True)
class SalvageUnavailableContext(_JsonSafeContext):
    """``ArchiveyConfig(salvage=...)`` opened a format whose salvage search cannot run
    (``SALVAGE_UNAVAILABLE``). ``format`` is the archive format's name. ``reason`` is
    ``"no_salvage_search"`` when archivey has no salvage search for the format, and
    ``"forward_only_reader"`` when the format has one but it cannot run on this
    reader: an archive inside another one, which archivey reads forward only."""

    kind: Literal["salvage_unavailable"] = "salvage_unavailable"
    archive_name: str | None = None
    format: str = ""
    reason: Literal["no_salvage_search", "forward_only_reader"] = "no_salvage_search"


DiagnosticContext = (
    NameNormalizationContext
    | NameEncodingContext
    | MemberNameControlsContext
    | UnusedArgumentContext
    | EmptyArchiveContext
    | UnconfirmedFormatContext
    | FormatConflictContext
    | DetectionDecoderLimitContext
    | ScanRaceContext
    | ArchiveEofContext
    | ArchiveStructureContext
    | UnlistedDataContext
    | UnreadSessionContext
    | MemberTimestampContext
    | MemberHeaderDamageContext
    | MemberHeaderRecordContext
    | SymlinkTargetContext
    | DigestContext
    | DirectoryDataContext
    | LinkDataContext
    | HeaderAmbiguityContext
    | EncryptedVerificationContext
    | SeekIndexContext
    | SeekTableThinnedContext
    | StreamRewindContext
    | SolidReopenContext
    | SelectorUnmatchedContext
    | SpecialFileDataContext
    | LocalHeaderContext
    | OffsetWrapContext
    | SizeWrapContext
    | UnknownMemberTypeContext
    | SourceChangeContext
    | PathRefusedContext
    | MemberNotWrittenContext
    | MemberSourceGrewContext
    | MemberNameUnsafeContext
    | MemberMetadataDroppedContext
    | NameDuplicateContext
    | UnexpectedNameDuplicateContext
    | ReaderDisagreementContext
    | SalvageScanContext
    | RegionSkippedContext
    | SalvageUnavailableContext
)

#: The context kind each code takes. ``MEMBER_DATA_IGNORED`` is the one code with two:
#: a directory's declared data and a link's have different fields.
_CODE_CONTEXT_KINDS: Mapping[DiagnosticCode, str | tuple[str, ...]] = MappingProxyType(
    {
        DiagnosticCode.MEMBER_NAME_NORMALIZED: "name_normalization",
        DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING: "name_encoding",
        DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH: "name_encoding",
        DiagnosticCode.MEMBER_NAME_BIDI_CONTROL: "member_name_controls",
        DiagnosticCode.MEMBER_NAME_ZERO_WIDTH_CHARACTER: "member_name_controls",
        DiagnosticCode.MEMBER_NAME_INVISIBLE_CHARACTER: "member_name_controls",
        DiagnosticCode.FORMAT_EXTENSION_CONFLICT: "format_conflict",
        DiagnosticCode.EXPLICIT_FORMAT_LISTED_EMPTY: "unconfirmed_format",
        DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED: "unconfirmed_format",
        DiagnosticCode.PROBE_FORMAT_UNCONFIRMED: "unconfirmed_format",
        DiagnosticCode.DETECTION_DECODER_LIMITED: "detection_decoder_limit",
        DiagnosticCode.EMPTY_ARCHIVE: "empty_archive",
        DiagnosticCode.PASSWORD_ARGUMENT_UNUSED: "unused_argument",
        DiagnosticCode.SCAN_ENTRY_VANISHED: "scan_race",
        DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING: "archive_eof",
        DiagnosticCode.ARCHIVE_TRAILING_DATA: "archive_eof",
        DiagnosticCode.ARCHIVE_UNLISTED_DATA: "unlisted_data",
        DiagnosticCode.ARCHIVE_UNREAD_SESSION: "unread_session",
        DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT: "archive_structure",
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID: "member_timestamp",
        DiagnosticCode.MEMBER_HEADER_DAMAGED: "member_header_damage",
        DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED: "member_header_record",
        DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE: "symlink_target",
        DiagnosticCode.DIGEST_UNVERIFIABLE: "digest",
        DiagnosticCode.MEMBER_DATA_IGNORED: ("directory_data", "link_data"),
        DiagnosticCode.MEMBER_HEADER_AMBIGUOUS: "header_ambiguity",
        DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED: "encrypted_verification",
        DiagnosticCode.SEEK_INDEX_DEGRADED: "seek_index",
        DiagnosticCode.SEEK_TABLE_THINNED: "seek_table_thinned",
        DiagnosticCode.STREAM_REWIND_REDECOMPRESSES: "stream_rewind",
        DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: "solid_reopen",
        DiagnosticCode.MEMBER_SELECTOR_UNMATCHED: "selector_unmatched",
        DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA: "special_file_data",
        DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS: "local_header",
        DiagnosticCode.MEMBER_LOCAL_CRC_USED: "local_header",
        DiagnosticCode.ARCHIVE_OFFSET_WRAPPED: "offset_wrap",
        DiagnosticCode.MEMBER_SIZE_WRAPPED: "size_wrap",
        DiagnosticCode.MEMBER_TYPE_UNKNOWN: "unknown_member_type",
        DiagnosticCode.MEMBER_NAME_DUPLICATE: "name_duplicate",
        DiagnosticCode.MEMBER_NAME_DUPLICATE_UNEXPECTED: "name_duplicate_unexpected",
        DiagnosticCode.MEMBER_READERS_DISAGREE: "reader_disagreement",
        DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE: "source_change",
        DiagnosticCode.MEMBER_PATH_REFUSED: "path_refused",
        DiagnosticCode.MEMBER_NOT_WRITTEN: "member_not_written",
        DiagnosticCode.MEMBER_SOURCE_GREW: "member_source_grew",
        DiagnosticCode.MEMBER_NAME_UNSAFE: "member_name_unsafe",
        DiagnosticCode.MEMBER_METADATA_DROPPED: "member_metadata_dropped",
        DiagnosticCode.MEMBER_FOUND_BY_SCAN: "salvage_scan",
        DiagnosticCode.ARCHIVE_REGION_SKIPPED: "region_skipped",
        DiagnosticCode.SALVAGE_UNAVAILABLE: "salvage_unavailable",
        DiagnosticCode.MEMBER_NAME_UNKNOWN: "salvage_scan",
        DiagnosticCode.MEMBER_HIDDEN: "salvage_scan",
    }
)


# Each code's group (``DiagnosticCode.group``). ``test_diagnostic_groups`` fails until a
# new code has a row, so each one gets a deliberate choice.
_CODE_GROUPS: Mapping[DiagnosticCode, DiagnosticGroup] = MappingProxyType(
    {
        DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING: DiagnosticGroup.DAMAGE,
        DiagnosticCode.ARCHIVE_TRAILING_DATA: DiagnosticGroup.DAMAGE,
        DiagnosticCode.ARCHIVE_UNLISTED_DATA: DiagnosticGroup.DAMAGE,
        DiagnosticCode.ARCHIVE_UNREAD_SESSION: DiagnosticGroup.DAMAGE,
        DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_HEADER_DAMAGED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_HEADER_AMBIGUOUS: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_NAME_DUPLICATE_UNEXPECTED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_DATA_IGNORED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE: DiagnosticGroup.DAMAGE,
        DiagnosticCode.DIGEST_UNVERIFIABLE: DiagnosticGroup.DAMAGE,
        DiagnosticCode.SCAN_ENTRY_VANISHED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.SEEK_INDEX_DEGRADED: DiagnosticGroup.DAMAGE,
        DiagnosticCode.MEMBER_NAME_NORMALIZED: DiagnosticGroup.NAMES,
        DiagnosticCode.MEMBER_NAME_BIDI_CONTROL: DiagnosticGroup.NAMES,
        DiagnosticCode.MEMBER_NAME_ZERO_WIDTH_CHARACTER: DiagnosticGroup.NAMES,
        DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING: DiagnosticGroup.NAMES,
        DiagnosticCode.MEMBER_NAME_INVISIBLE_CHARACTER: DiagnosticGroup.NAMES,
        DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.MEMBER_LOCAL_CRC_USED: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.ARCHIVE_OFFSET_WRAPPED: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.MEMBER_SIZE_WRAPPED: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.MEMBER_TYPE_UNKNOWN: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.MEMBER_NAME_DUPLICATE: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.MEMBER_READERS_DISAGREE: DiagnosticGroup.TOLERATED_SHAPE,
        DiagnosticCode.PASSWORD_ARGUMENT_UNUSED: DiagnosticGroup.CALLER,
        DiagnosticCode.EXPLICIT_FORMAT_LISTED_EMPTY: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_SELECTOR_UNMATCHED: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_PATH_REFUSED: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_NOT_WRITTEN: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_SOURCE_GREW: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_NAME_UNSAFE: DiagnosticGroup.CALLER,
        DiagnosticCode.MEMBER_METADATA_DROPPED: DiagnosticGroup.CALLER,
        DiagnosticCode.STREAM_REWIND_REDECOMPRESSES: DiagnosticGroup.CALLER,
        DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: DiagnosticGroup.CALLER,
        DiagnosticCode.SEEK_TABLE_THINNED: DiagnosticGroup.CALLER,
        DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED: DiagnosticGroup.CALLER,
        DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE: DiagnosticGroup.CALLER,
        DiagnosticCode.PROBE_FORMAT_UNCONFIRMED: DiagnosticGroup.DETECTION,
        DiagnosticCode.FORMAT_EXTENSION_CONFLICT: DiagnosticGroup.DETECTION,
        DiagnosticCode.DETECTION_DECODER_LIMITED: DiagnosticGroup.DETECTION,
        DiagnosticCode.EMPTY_ARCHIVE: DiagnosticGroup.DETECTION,
        DiagnosticCode.MEMBER_FOUND_BY_SCAN: DiagnosticGroup.SALVAGE,
        DiagnosticCode.MEMBER_NAME_UNKNOWN: DiagnosticGroup.SALVAGE,
        DiagnosticCode.MEMBER_HIDDEN: DiagnosticGroup.SALVAGE,
        DiagnosticCode.ARCHIVE_REGION_SKIPPED: DiagnosticGroup.SALVAGE,
        DiagnosticCode.SALVAGE_UNAVAILABLE: DiagnosticGroup.SALVAGE,
    }
)


ARCHIVE_INTEGRITY_CODES: frozenset[DiagnosticCode] = frozenset(
    {
        DiagnosticCode.MEMBER_NAME_NORMALIZED,
        DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH,
        DiagnosticCode.MEMBER_NAME_BIDI_CONTROL,
        DiagnosticCode.MEMBER_NAME_ZERO_WIDTH_CHARACTER,
        DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED,
        DiagnosticCode.SCAN_ENTRY_VANISHED,
        DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING,
        DiagnosticCode.ARCHIVE_TRAILING_DATA,
        DiagnosticCode.ARCHIVE_UNLISTED_DATA,
        DiagnosticCode.ARCHIVE_UNREAD_SESSION,
        DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT,
        DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
        DiagnosticCode.MEMBER_HEADER_DAMAGED,
        DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
        DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE,
        DiagnosticCode.DIGEST_UNVERIFIABLE,
        DiagnosticCode.MEMBER_DATA_IGNORED,
        DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
        DiagnosticCode.SEEK_INDEX_DEGRADED,
        DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
        DiagnosticCode.MEMBER_NAME_DUPLICATE_UNEXPECTED,
    }
)
"""Codes reporting the archive's own bytes or metadata as anomalous.

The ``raise_on`` set of ``DiagnosticPolicy.STRICT``. Twenty-six codes are deliberately
**out**, and the reasons are part of the contract rather than an oversight:

- ``EMPTY_ARCHIVE`` — an empty archive is legitimate, and no check can tell an empty
  TAR from a file of zeros (ADR 0015).
- ``PASSWORD_ARGUMENT_UNUSED`` — argument hygiene. A
  pipeline that speculatively passes a password to every call would otherwise raise on
  every unencrypted archive.
- ``EXPLICIT_FORMAT_LISTED_EMPTY`` — ``format=`` is an override, and an override that
  halts the caller is not an override.
- ``STREAM_REWIND_REDECOMPRESSES`` and ``SOLID_OPEN_REDECOMPRESSES`` — report the
  caller's access pattern rather than the archive, and are most useful as deliberately
  targeted tripwires.
- ``SEEK_TABLE_THINNED`` — the index is intact and only a seek costs more: it passed
  archivey's entry cap or its total for plugin block states, as a long ``.xz`` or
  ``.zst`` with many blocks does. Its sibling ``SEEK_INDEX_DEGRADED`` is **in** the set:
  there the index could not be read, or a decode proved it wrong.
- ``ENCRYPTED_MEMBER_UNVERIFIED`` — fires only when the caller abandons a member stream
  before EOF (extraction reads every member to EOF and never fires it). In ``STRICT`` it
  would turn a peek at a ZipCrypto or RAR3/4 encrypted member into
  ``DiagnosticRaisedError``.
- ``PROBE_FORMAT_UNCONFIRMED`` — a probe-only identification is an advisory about
  what the file *is* (its bytes passed that format's content check), not a finding
  about the archive's own bytes, and it only accompanies a read that already failed
  with a typed error that carries ``format_unconfirmed=True``. A policy that resolves
  it to RAISE still gets that typed error, through ``escalate_as``. Its sibling
  ``EXTENSION_FORMAT_UNCONFIRMED`` is **in** the set: it also fires on an
  extension-only empty listing, a successful open that no byte confirmed.
- ``DETECTION_DECODER_LIMITED`` — reports the caller's ``max_decoder_memory``, not
  the archive: the decode detection skipped is the one a read would refuse under the
  same cap. A caller who wants detection to fail rather than settle can raise it.
- ``MEMBER_SELECTOR_UNMATCHED`` — reports the caller's ``members=`` argument, not the
  archive. A job that passes one fixed list of names to many archives would otherwise
  raise on every archive that lacks one of them.
- ``MEMBER_SPECIAL_FILE_HAS_DATA`` — a documented writer option (Info-ZIP ``zip -FI``)
  produces the shape, and the member's bytes are delivered and checked like any file's,
  so nothing is hidden; ``STRICT`` would refuse an ordinary archive (DR-25).
- ``MEMBER_NAME_FALLBACK_ENCODING`` — a name in a legacy code page is how DOS and
  Windows tools, and older Unix locales, wrote archives: the bytes are not damaged,
  only undeclared. ``STRICT`` would refuse every such ZIP and TAR. A ZIP name whose
  UTF-8 flag its bytes contradict, or a RAR5 name in bytes no RAR writer makes (see
  that code for the two forms RAR writes outside strict UTF-8), is refused through
  ``MEMBER_NAME_ENCODING_MISMATCH``.
- ``MEMBER_NAME_INVISIBLE_CHARACTER`` — zero-width joiners are part of ordinary emoji
  sequences, non-joiners of Persian and Indic spelling, and tag characters of
  subdivision flags. ``STRICT`` would refuse an archive of legitimately named files.
  Its sibling ``MEMBER_NAME_ZERO_WIDTH_CHARACTER`` is **in** the set: U+200B, U+2060
  and U+FEFF have no use inside a filename.
- ``FORMAT_EXTENSION_CONFLICT`` — reports the file's name, not its bytes: the bytes
  win and the archive reads in full. A tarball saved as ``b.gz`` is an ordinary mistake,
  and ``STRICT`` would refuse a well-formed archive over it. The code is still recorded.
- ``MEMBER_LOCAL_CRC_USED`` — a common packager (Adobe AIR) writes the shape, and the
  data is still checked, against the local header's CRC-32, so nothing is left
  unverified. Its sibling ``MEMBER_LOCAL_HEADER_DIFFERS`` is **in** the set: there a
  tool that trusts the other header shows the member under another name, decodes
  other bytes, or reads it from another place.
- ``ARCHIVE_OFFSET_WRAPPED`` — macOS Archive Utility (Finder's Compress) writes a ZIP
  past 4 GiB this way by default and reads it back, and a correction is kept only when
  a local header with the member's name is there, with the CRC-32 still checked.
  ``STRICT`` would refuse an ordinary Mac archive.
- ``MEMBER_SIZE_WRAPPED`` — the same Mac archives: a member past 4 GiB, or a deflated
  one over about 4 MB compressed in an archive of any length, whose size only a read
  can tell. A size is corrected only where the layout or deflate's ratio forces it,
  and an unknown one is ``None``, with the length and CRC-32 checked on a read.
  ``STRICT`` would refuse ordinary Mac archives.
- ``MEMBER_TYPE_UNKNOWN`` — a TAR typeflag archivey does not know. GNU tar extracts
  such a member as a regular file with a warning, and archivey lists its data as a
  ``FILE``, so nothing is hidden. ``STRICT`` would refuse an archive GNU tar extracts.
  The same holds for a RAR5 redirect of an unknown type: it holds no data, and
  ``unrar`` warns, skips it and extracts the rest with exit code 0.
- ``SOURCE_CHANGE_UNDETECTABLE`` — describes the transport an ``fsspec`` source
  arrives through, not the archive's bytes, and holds for every read from such a
  store. ``STRICT`` would refuse every remote archive.
- ``MEMBER_PATH_REFUSED`` — reports what an extraction policy chose for the
  ``archivey://`` tree, not a new finding about the bytes: a name with hidden
  characters is already reported (``MEMBER_NAME_BIDI_CONTROL``), and an absolute name
  is ordinary. ``STRICT`` would refuse a whole archive for one name it can still
  read.
- ``MEMBER_NOT_WRITTEN`` and ``MEMBER_METADATA_DROPPED`` — report what a format being
  written can hold, not the bytes of an archive read. ``DiagnosticPolicy(raise_on=...)``
  with both asks for a lossless write.
- ``MEMBER_NAME_UNSAFE`` — reported only by a writer that copies an archive with its
  names. A reader reports no such name, so ``STRICT`` has nothing to refuse there.
- ``MEMBER_SOURCE_GREW`` — says that a file on disk changed while it was packed, not
  that an archive read is damaged.
- ``MEMBER_NAME_DUPLICATE`` and ``MEMBER_READERS_DISAGREE`` — shapes real archives
  have (``tar -r`` appends, cabal sdists, v7 directories, star and GNU incremental
  headers, a ZIP directory without its ``/``, a file only Joliet lists), which archivey
  reads the way some real tool reads them. ``STRICT`` would refuse archives such a tool
  extracts. They are for a caller who checks an archive that
  another tool will extract: ``DiagnosticPolicy(raise_on=...)`` with them, or
  ``DiagnosticPolicy.PEDANTIC``, refuses what other readers may read otherwise.
  Their sibling ``MEMBER_NAME_DUPLICATE_UNEXPECTED`` is **in** the set: it reports a
  repeated name only in a format that gives one no meaning (CAB, XAR), where no known
  writer makes the shape (maintainer, 2026-11-11).
- ``MEMBER_FOUND_BY_SCAN``, ``MEMBER_NAME_UNKNOWN``, ``MEMBER_HIDDEN``,
  ``ARCHIVE_REGION_SKIPPED`` and ``SALVAGE_UNAVAILABLE`` — recorded only when the caller
  turned salvage on, which lists past damage, and what an index leaves out, on purpose.
  ``STRICT`` would stop the salvage listing at its first found member. The damage itself
  still raises at the end of the listing, as without salvage.

``ARCHIVE_UNREAD_SESSION`` is **in** the set, as ``ARCHIVE_UNLISTED_DATA`` is: the
listing leaves out a filesystem the file holds, which another reading of the same file
lists.
"""


_INFO_LOG_CODES: frozenset[DiagnosticCode] = frozenset(
    {
        DiagnosticCode.STREAM_REWIND_REDECOMPRESSES,
        DiagnosticCode.SOLID_OPEN_REDECOMPRESSES,
        DiagnosticCode.SEEK_TABLE_THINNED,
        DiagnosticCode.MEMBER_NAME_DUPLICATE,
        DiagnosticCode.MEMBER_READERS_DISAGREE,
        DiagnosticCode.SOURCE_CHANGE_UNDETECTABLE,
        DiagnosticCode.SALVAGE_UNAVAILABLE,
        DiagnosticCode.MEMBER_METADATA_DROPPED,
    }
)
"""Codes whose log record is INFO rather than WARNING (``dev-docs/topics/logging.md``).

``STREAM_REWIND_REDECOMPRESSES`` and ``SOLID_OPEN_REDECOMPRESSES`` report the caller's
access pattern, not the archive: the reason they are out of
:data:`ARCHIVE_INTEGRITY_CODES` too (maintainer, 2026-10-23). ``SEEK_TABLE_THINNED``
reports only a seek's cost, on an intact index. ``MEMBER_NAME_DUPLICATE``
and ``MEMBER_READERS_DISAGREE`` report shapes
of ordinary archives that only matter to a caller comparing readers, who asks for them
through the policy. ``SOURCE_CHANGE_UNDETECTABLE`` is recorded at every open of a
remote archive whose store names no version, so a warning would fire on every one.
``SALVAGE_UNAVAILABLE`` says how the caller's salvage request was read, not what the
archive holds. The policy still collects, counts and raises them like any other code.
"""


# Codes that share a context kind with another code, and the context field that tells
# them apart. The kind alone cannot reject a mismatched pairing for these, so
# ``validate_code_context`` checks the field too. A code added to a shared kind needs a
# row here; ``test_every_shared_kind_code_has_a_discriminator`` fails until it has one.
# A code may accept several values of its field (``ARCHIVE_TRAILING_DATA`` is reported
# after a TAR trailer and after a compressed stream's end); the sets never overlap, so
# the field still tells the codes apart.
_SHARED_KIND_DISCRIMINATORS: Mapping[DiagnosticCode, tuple[str, frozenset[str]]] = (
    MappingProxyType(
        {
            DiagnosticCode.MEMBER_NAME_BIDI_CONTROL: (
                "category",
                frozenset({"bidi"}),
            ),
            DiagnosticCode.MEMBER_NAME_ZERO_WIDTH_CHARACTER: (
                "category",
                frozenset({"zero_width"}),
            ),
            DiagnosticCode.MEMBER_NAME_INVISIBLE_CHARACTER: (
                "category",
                frozenset({"invisible"}),
            ),
            DiagnosticCode.MEMBER_FOUND_BY_SCAN: (
                "method",
                frozenset(
                    {
                        "header_search",
                        "held_link",
                        "header_repair",
                        "next_volume",
                        "stream_segment",
                        "second_copy",
                    }
                ),
            ),
            DiagnosticCode.MEMBER_NAME_UNKNOWN: ("method", frozenset({"content"})),
            DiagnosticCode.MEMBER_HIDDEN: (
                "method",
                frozenset({"unlisted_header", "second_copy"}),
            ),
            DiagnosticCode.EXPLICIT_FORMAT_LISTED_EMPTY: (
                "chosen_by",
                frozenset({"argument"}),
            ),
            DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED: (
                "chosen_by",
                frozenset({"extension"}),
            ),
            DiagnosticCode.PROBE_FORMAT_UNCONFIRMED: (
                "chosen_by",
                frozenset({"content_probe"}),
            ),
            DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING: (
                "expected_marker",
                frozenset(
                    {
                        "two_zero_blocks",
                        "second_zero_block",
                        "end_of_archive_block",
                        "end_of_central_directory",
                        "zip64_end_of_central_directory",
                        "end_of_archive_byte",
                        "end_of_archive_header",
                        "end_of_volume_space",
                    }
                ),
            ),
            DiagnosticCode.ARCHIVE_TRAILING_DATA: (
                "expected_marker",
                frozenset({"zeros_to_eof", "end_of_stream", "directory_padding"}),
            ),
            DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS: (
                "field",
                frozenset({"name", "method", "offset", "size"}),
            ),
            DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING: (
                "declared_encoding",
                frozenset({""}),
            ),
            DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH: (
                "declared_encoding",
                frozenset({"utf-8"}),
            ),
            DiagnosticCode.MEMBER_LOCAL_CRC_USED: ("field", frozenset({"crc32"})),
        }
    )
)


# Codes with a context kind of their own whose cases one context field tells apart, as
# for the codes above. ``SCAN_ENTRY_VANISHED`` took over ``SCAN_DIRECTORY_VANISHED``
# in 0.6.0, and ``entry_kind`` says which case it reports.
_CASE_DISCRIMINATORS: Mapping[DiagnosticCode, tuple[str, frozenset[str]]] = (
    MappingProxyType(
        {
            DiagnosticCode.SCAN_ENTRY_VANISHED: (
                "entry_kind",
                frozenset({"directory", "entry"}),
            ),
        }
    )
)


#: What a replayed emit is matched by: see :func:`_diagnostic_case`.
_DiagnosticCase = DiagnosticCode | tuple[DiagnosticCode, str, object]


def _discriminator(code: DiagnosticCode) -> tuple[str, frozenset[str]] | None:
    found = _SHARED_KIND_DISCRIMINATORS.get(code)
    return found if found is not None else _CASE_DISCRIMINATORS.get(code)


def _case_keys() -> dict[DiagnosticCode, dict[str, dict[object, _DiagnosticCase]]]:
    # One key object per case, built once: a code with one case is its own key, and
    # each case of the others is one shared tuple, by kind and then by field value.
    keys: dict[DiagnosticCode, dict[str, dict[object, _DiagnosticCase]]] = {}
    for code, kinds in _CODE_CONTEXT_KINDS.items():
        kind_names = kinds if isinstance(kinds, tuple) else (kinds,)
        discriminator = _discriminator(code)
        values: tuple[object, ...] = (
            (None,) if discriminator is None else tuple(sorted(discriminator[1]))
        )
        one_case = len(kind_names) == 1 and len(values) == 1
        keys[code] = {
            kind: {value: code if one_case else (code, kind, value) for value in values}
            for kind in kind_names
        }
    return keys


_CASE_KEYS = _case_keys()


def _diagnostic_case(
    code: DiagnosticCode, context: DiagnosticContext
) -> _DiagnosticCase:
    """The case of ``code`` that ``context`` reports: the code, the context's kind and
    the value of the field that tells the code's cases apart.

    Work that repeats its emits (a listing's retry) matches each one by its case, so
    two cases of one code, such as a directory and an entry that vanished, are not
    taken for each other. A replay log keeps one of these per emit, so each case has
    one shared key (``_CASE_KEYS``): the code itself when it has one case, else one
    tuple per case. A pairing the table does not hold builds its own tuple.
    """
    discriminator = _discriminator(code)
    value = None if discriminator is None else getattr(context, discriminator[0], None)
    by_value = _CASE_KEYS.get(code, {}).get(context.kind)
    key = None if by_value is None else by_value.get(value)
    return key if key is not None else (code, context.kind, value)


def validate_code_context(code: DiagnosticCode, context: DiagnosticContext) -> None:
    """Reject unregistered or mismatched code→context pairings.

    Most codes map 1:1 onto a context ``kind`` via ``_CODE_CONTEXT_KINDS``;
    ``MEMBER_DATA_IGNORED`` takes either of two. Codes that share a kind
    (``member_name_controls``, ``unused_argument``, ``unconfirmed_format``,
    ``archive_eof``, ``local_header``, ``name_encoding``) are told apart by one context
    field, and every one of them is checked against the values its code allows, as is
    ``SCAN_ENTRY_VANISHED``'s ``entry_kind``.
    """
    expected = _CODE_CONTEXT_KINDS.get(code)
    if expected is None:
        raise ValueError(f"Unknown diagnostic code: {code!r}")
    kinds = expected if isinstance(expected, tuple) else (expected,)
    if context.kind not in kinds:
        required = " or ".join(repr(kind) for kind in kinds)
        raise ValueError(
            f"Diagnostic code {code.value!r} requires context kind {required}, "
            f"got {context.kind!r}"
        )
    discriminator = _discriminator(code)
    if discriminator is not None:
        field_name, allowed = discriminator
        actual = getattr(context, field_name, None)
        if actual not in allowed:
            required = " or ".join(repr(value) for value in sorted(allowed))
            raise ValueError(
                f"{code.name} requires {field_name}={required}, got {actual!r}"
            )


@dataclass(frozen=True)
class Diagnostic:
    """One immutable advisory occurrence: something archivey noticed and reported
    instead of raising.

    ``message`` and ``context`` carry the same facts for different readers.
    ``message`` is display text, and its control characters are escaped: it includes
    names from the archive, and a name carrying ``\\x1b[2K\\r`` could otherwise
    erase the terminal line reporting it and write something else in its place.
    ``context`` keeps the raw values, for matching on a name or for a structured log
    (see :meth:`to_dict`). :class:`~archivey.ArchiveyError` escapes its ``message``
    and keeps ``member_name`` raw for the same reason.
    """

    # Escaping here rather than trusting the sites that build messages: every one of
    # them today interpolates through terminal.quoted or !r, so the text would be inert
    # either way, but that is a property of the current call sites, not of the type. A
    # future message written as f"...{name}" would pass review looking exactly like its
    # neighbours while emitting raw control bytes, and only for a hostile archive.
    #
    # Escaping runs in __post_init__: on a frozen dataclass that is the hook that covers
    # every construction path. Nothing reconstructs a Diagnostic with
    # dataclasses.replace, which would escape a second time.

    occurrence_id: str
    """An opaque id, unique to this occurrence within the process."""

    code: DiagnosticCode
    """What kind of event this is."""

    message: str
    """A sentence describing the event, with control characters escaped."""

    context: DiagnosticContext
    """The event's details as typed fields with raw values, such as the archive and
    member names. Its ``kind`` field says which context class it is."""

    # Set on each instance. ClassVar only keeps dataclass from making it a field.
    _raw_message: ClassVar[str]

    def __post_init__(self) -> None:
        # frozen dataclass — the escape has to go in through the back door.
        # The unescaped text stays for an error made from this diagnostic, which escapes
        # its own message. It is no field, so that repr, equality and to_dict skip it.
        object.__setattr__(self, "_raw_message", self.message)
        object.__setattr__(self, "message", escape_control_chars(self.message))

    def to_dict(self) -> dict[str, object]:
        return {
            "occurrence_id": self.occurrence_id,
            "code": self.code.value,
            "message": self.message,
            "context": self.context.to_dict(),
        }


@dataclass(frozen=True)
class DiagnosticSummary:
    """Immutable point-in-time snapshot of diagnostic counts and retained detail."""

    total_count: int
    """Every diagnostic emitted in the summary's scope, ignored ones included."""

    counts: Mapping[DiagnosticCode, int] = field(
        default_factory=lambda: MappingProxyType({})
    )
    """The exact count for each code, ignored ones included. They add up to
    ``total_count``, and the constructor refuses counts that do not."""

    retained: tuple[Diagnostic, ...] = ()
    """The diagnostics kept in full, in the order they were emitted. Ignored codes are
    not kept, and nor is anything past the
    ``ArchiveyConfig.max_retained_diagnostic_references`` budget."""

    dropped_count: int = 0
    """How many of ``total_count`` are not in ``retained``: ``total_count`` less the
    length of ``retained``. Left out (or 0), the constructor works it out; another
    value that disagrees is refused."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "counts", _freeze_mapping(self.counts))
        counted = sum(self.counts.values())
        if counted != self.total_count:
            raise _UsageValueError(
                f"DiagnosticSummary counts add up to {counted}, not total_count="
                f"{self.total_count}."
            )
        if len(self.retained) > self.total_count:
            raise _UsageValueError(
                f"DiagnosticSummary retains {len(self.retained)} diagnostics but "
                f"total_count is {self.total_count}."
            )
        dropped = self.total_count - len(self.retained)
        if self.dropped_count == 0:
            object.__setattr__(self, "dropped_count", dropped)
        elif self.dropped_count != dropped:
            raise _UsageValueError(
                f"DiagnosticSummary dropped_count={self.dropped_count} does not match "
                f"total_count={self.total_count} less the {len(self.retained)} "
                "retained diagnostics. Leave dropped_count out: the summary works it "
                "out."
            )

    @override
    def __reduce__(self) -> tuple[object, ...]:
        # ``counts`` is a read-only mapping proxy, which pickle cannot store. A summary
        # travels inside the report a FilterRejectionError carries, and every archivey
        # exception survives pickle, so rebuild it from a plain dict.
        return (
            DiagnosticSummary,
            (self.total_count, dict(self.counts), self.retained, self.dropped_count),
        )

    @override
    def __repr__(self) -> str:
        """The count for each code. ``retained`` has the messages."""
        codes = ", ".join(
            str(code) if count == 1 else f"{code} x{count}"
            for code, count in self.counts.items()
        )
        return f"<DiagnosticSummary {codes or 'empty'}>"

    @staticmethod
    def empty() -> DiagnosticSummary:
        return DiagnosticSummary(total_count=0, counts={}, retained=(), dropped_count=0)


def _coerce_policy_codes(
    value: object, *, call: str, param: str
) -> frozenset[DiagnosticCode]:
    """One ``DiagnosticPolicy`` code set, refusing the two shapes that iterate wrongly."""
    if isinstance(value, Mapping):
        # A dict iterates as its keys, so the removed overrides={code: disposition}
        # spelling would pass and drop every disposition: under ignore= a code the
        # caller wanted raised would be silenced.
        raise _UsageTypeError(
            f"{call} takes a set of DiagnosticCode for {param}, not a mapping. Put the "
            "codes to raise on in raise_on= and the codes to ignore in ignore=."
        )
    if isinstance(value, DiagnosticCode):
        # A StrEnum member is a str, so the shared helper would call it a bare string.
        raise _UsageTypeError(
            f"{call} takes a set of DiagnosticCode for {param}, but got the single "
            f"code DiagnosticCode.{value.name}. Pass a set, e.g. "
            f"{{DiagnosticCode.{value.name}}}."
        )
    return coerce_enum_collection(value, DiagnosticCode, call=call, param=param)


@dataclass(frozen=True, init=False)
class DiagnosticPolicy:
    """Which diagnostic codes to ignore and which to raise; every other code is collected.

    Matching is by code only. Both arguments take any iterable of :class:`DiagnosticCode`
    (or their values as strings), and the fields always hold a ``frozenset``; a code in
    both is refused. A policy is built with set operations on the code sets, for example
    ``DiagnosticPolicy(raise_on=ARCHIVE_INTEGRITY_CODES - {DiagnosticCode.X})``.

    Two ready-made instances:

    - ``DiagnosticPolicy.STRICT`` is ``DiagnosticPolicy(raise_on=ARCHIVE_INTEGRITY_CODES)``:
      RAISE on the codes about the archive's own bytes, COLLECT on everything else. It is
      the recommended strict mode because it is version-stable in the way that matters:
      a patch release may add new codes but adds none to ``ARCHIVE_INTEGRITY_CODES``,
      unless the new code reports damage archivey should already have caught. A minor
      release may add to the set, and each addition is a deliberate decision.
    - ``DiagnosticPolicy.PEDANTIC`` is ``DiagnosticPolicy(raise_on=frozenset(DiagnosticCode))``:
      RAISE on every code, including the argument-hygiene and access-pattern ones.
      ``frozenset(DiagnosticCode)`` is every code of the installed version, so it raises
      on codes added after the caller wrote it.
    """

    STRICT: ClassVar[DiagnosticPolicy]
    PEDANTIC: ClassVar[DiagnosticPolicy]

    ignore: frozenset[DiagnosticCode]
    """Codes that are counted but not kept, logged or passed to ``on_diagnostic``."""

    raise_on: frozenset[DiagnosticCode]
    """Codes whose occurrences stop the call that found them.

    Each occurrence raises :class:`~archivey.exceptions.DiagnosticRaisedError`, also
    one past the first of a code recorded once per stream or per reader (a repeated
    rewind or solid open still raises). An occurrence that comes with a read error
    raises that typed error instead: ``EXTENSION_FORMAT_UNCONFIRMED`` and
    ``PROBE_FORMAT_UNCONFIRMED`` after a failed read (with
    ``format_unconfirmed=True``), and ``ARCHIVE_EOF_MARKER_MISSING`` for a TAR whose
    header does not parse where a header or the trailer belongs, or one with no
    member and a non-zero block after its first zero block (a ``CorruptionError``).
    A damaged second trailer block after listed members still raises
    :class:`~archivey.exceptions.DiagnosticRaisedError`."""

    # A hand-written __init__ (the decorator has init=False) so the parameters can
    # describe what a caller passes while the fields describe what every reader gets
    # back: always a frozenset of members, so set operations work on them.
    def __init__(
        self,
        *,
        ignore: Iterable[DiagnosticCode | DiagnosticCodeStr] | None = None,
        raise_on: Iterable[DiagnosticCode | DiagnosticCodeStr] | None = None,
    ) -> None:
        # Converted, not only checked: the collector and the reader answer by membership
        # in these sets, so a code spelled as its name would be stored and never match.
        call = "DiagnosticPolicy()"
        ignore_parsed = _coerce_policy_codes(ignore, call=call, param="ignore=")
        raise_on_parsed = _coerce_policy_codes(raise_on, call=call, param="raise_on=")
        both = ignore_parsed & raise_on_parsed
        if both:
            # Keyword arguments have no order, so neither can win: keeping either would
            # silently drop what the other asked for.
            names = ", ".join(sorted(code.value for code in both))
            raise _UsageValueError(
                f"{call} got codes in both ignore= and raise_on=: {names}."
            )
        object.__setattr__(self, "ignore", ignore_parsed)
        object.__setattr__(self, "raise_on", raise_on_parsed)


DiagnosticPolicy.STRICT = DiagnosticPolicy(raise_on=ARCHIVE_INTEGRITY_CODES)
DiagnosticPolicy.PEDANTIC = DiagnosticPolicy(raise_on=frozenset(DiagnosticCode))


_PROBLEM_STATUSES = (ExtractionStatus.BLOCKED, ExtractionStatus.FAILED)
"""The statuses that make :attr:`ExtractionReport.ok` false."""


def _report_repr(
    name: str, ok: bool, *parts: str, diagnostics: DiagnosticSummary
) -> str:
    """The one-line ``repr`` of the report called ``name``: its ``ok``, then ``parts``,
    without the empty ones, then the diagnostics if there are any."""
    shown = [f"ok={ok}", *(part for part in parts if part)]
    if diagnostics.total_count:
        shown.append(f"diagnostics={diagnostics!r}")
    return f"<{name} {', '.join(shown)}>"


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


@dataclass(frozen=True)
class ExtractionReport:
    """Immutable extraction outcome: fixed result tuple plus diagnostic summary.

    ``results`` is a frozen outcome structure. Each :class:`ExtractionResult` is frozen,
    but ``ExtractionResult.member`` refers to the live mutable :class:`ArchiveMember`
    (caller-read-only), whose late-bound metadata and member diagnostics may still be
    filled in place.

    The report iterates, indexes, and sizes as its ``results`` sequence, so the common
    ``for result in reader.extract_all(...)`` / ``len(...)`` / ``report[0]`` idioms keep
    working while ``report.diagnostics`` exposes the call's diagnostic summary. It covers
    that :meth:`ForwardArchiveReader.extract_all` call only; detection and open
    diagnostics stay on ``reader.diagnostics``.

    Testing its truth raises ``TypeError``, as for :class:`VerifyReport`: a report of a
    failed extraction is not empty, and one of an empty archive is. Test ``ok``, or
    ``len(report)`` for the number of members processed.
    """

    results: tuple[ExtractionResult, ...]
    """One result per member processed, in the order they were processed."""

    diagnostics: DiagnosticSummary
    """The diagnostics emitted during this ``extract_all()`` call."""

    # A dry run's top-level entries, as (name, is a directory), read from its scratch
    # tree before removing it: what a real run would leave directly under ``dest``.
    # Private, for the CLI's hoist prediction; ``None`` after a real run.
    _dry_run_top_level: tuple[tuple[str, bool], ...] | None = field(
        default=None, repr=False, compare=False
    )
    # A dry run's symlinks, as (path under ``dest`` with ``/`` separators, target),
    # read from the same scratch tree when it held a single top-level entry. ``None``
    # with a single top-level entry means part of the tree could not be read. Private,
    # for the same prediction: the CLI walks them as its hoist walks a real tree.
    _dry_run_links: tuple[tuple[str, str], ...] | None = field(
        default=None, repr=False, compare=False
    )
    # Every entry of the same scratch tree, as (path under ``dest`` with ``/``
    # separators, is a directory and not a symlink), recorded with ``_dry_run_links``
    # and ``None`` when it is. Private, for the same prediction: the CLI checks the
    # hoist's merge against them as its hoist checks a real tree.
    _dry_run_entries: tuple[tuple[str, bool], ...] | None = field(
        default=None, repr=False, compare=False
    )
    # How close the reader came to each reader-lifetime limit, taken when the call
    # ended. Private, for the backup-scan script and ``archivey extract --dry-run``:
    # ``extract_all()`` (the function) closes its reader, so the report is where a
    # caller of it can read the numbers. Public later, if a corpus scan shows which
    # numbers are worth keeping.
    _resource_usage: ResourceUsage | None = field(
        default=None, repr=False, compare=False
    )

    @override
    def __repr__(self) -> str:
        """The count for each status and the first problem. ``results`` has the rest."""
        counts = Counter(result.status.value for result in self.results)
        first = next((r for r in self.results if r.status in _PROBLEM_STATUSES), None)
        return _report_repr(
            type(self).__name__,
            self.ok,
            _counted(len(self.results), "result"),
            *(f"{count} {status}" for status, count in counts.items()),
            "" if first is None else f"first problem: {first!r}",
            diagnostics=self.diagnostics,
        )

    def __iter__(self) -> Iterator[ExtractionResult]:
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)

    @overload
    def __getitem__(self, index: int) -> ExtractionResult: ...
    @overload
    def __getitem__(self, index: slice) -> tuple[ExtractionResult, ...]: ...
    def __getitem__(
        self, index: int | slice
    ) -> ExtractionResult | tuple[ExtractionResult, ...]:
        return self.results[index]

    def __bool__(self) -> NoReturn:
        raise TypeError(
            "test ExtractionReport.ok, not the report itself: a report is not empty "
            "or true when every member was extracted"
        )

    @property
    def ok(self) -> bool:
        """``True`` when no member was refused (``BLOCKED``) or failed (``FAILED``).

        A member skipped by ``overwrite="skip"``, superseded by a later one with the
        same name, or a link whose target the archive never recorded does not make it
        ``False``. Diagnostics do not count: the :class:`DiagnosticPolicy` decides
        which of them are errors.
        """
        return not any(r.status in _PROBLEM_STATUSES for r in self.results)

    def raise_for_failure(self) -> None:
        """Raise the error of the first ``BLOCKED`` or ``FAILED`` member, in order.

        Does nothing when ``ok`` is ``True``. The error raised is the result's own
        object, as ``concurrent.futures.Future.result()`` raises its exception, so
        each call adds to its traceback.
        """
        for result in self.results:
            if result.status in _PROBLEM_STATUSES and result.error is not None:
                raise result.error


@dataclass(frozen=True)
class MemberListReport:
    """Immutable member-list outcome: recovered members plus listing honesty.

    ``error is None`` means ``members`` is a complete archive listing. A non-``None``
    error means the tuple is the recovered prefix and the error is the terminal
    archive-level damage that stopped listing.

    Like :class:`ExtractionReport`, the report iterates, indexes, and sizes as its
    primary sequence so common ``for member in report`` / ``len(report)`` idioms work,
    and testing its truth raises ``TypeError``: test ``ok``, or ``len(report)`` for the
    number of members listed.
    """

    members: tuple[ArchiveMember, ...]
    """The members listed, all of them when ``error`` is ``None``."""

    error: ArchiveyError | None
    """The damage that stopped the listing, or ``None`` when it completed."""

    diagnostics: DiagnosticSummary
    """The diagnostics emitted while listing."""

    @override
    def __repr__(self) -> str:
        """The number of members and the error. ``members`` has the members."""
        return _report_repr(
            type(self).__name__,
            self.ok,
            _counted(len(self.members), "member"),
            "" if self.error is None else f"error={self.error!r}",
            diagnostics=self.diagnostics,
        )

    def __iter__(self) -> Iterator[ArchiveMember]:
        return iter(self.members)

    def __len__(self) -> int:
        return len(self.members)

    @overload
    def __getitem__(self, index: int) -> ArchiveMember: ...
    @overload
    def __getitem__(self, index: slice) -> tuple[ArchiveMember, ...]: ...
    def __getitem__(
        self, index: int | slice
    ) -> ArchiveMember | tuple[ArchiveMember, ...]:
        return self.members[index]

    def __bool__(self) -> NoReturn:
        raise TypeError(
            "test MemberListReport.ok, not the report itself: a report is not empty "
            "or true when the listing completed"
        )

    @property
    def ok(self) -> bool:
        """``True`` when the listing reached the end of the archive (``error`` is
        ``None``), so ``members`` is the complete listing."""
        return self.error is None

    def raise_for_failure(self) -> None:
        """Raise ``error``, the damage that stopped the listing. Does nothing when
        ``ok`` is ``True``."""
        if self.error is not None:
            raise self.error


@dataclass(frozen=True)
class VerifyReport:
    """What :meth:`~archivey.ForwardArchiveReader.verify_all` found.

    ``ok`` is the one answer to "is this archive whole": no member failed, nothing
    stopped the walk through the archive, and nothing read so far shows a sign of
    damage. The fields keep the detail. The report is
    not a sequence, and testing its truth raises ``TypeError``, so the 0.3.0 idiom
    ``if not reader.verify_all():`` fails loudly instead of quietly reading the report
    as true: test ``ok``, or read the fields yourself.

    Of the diagnostics, only the codes in ``DiagnosticGroup.DAMAGE`` count toward
    ``ok``. To accept one of them, put it in the ``ignore`` of the
    :class:`DiagnosticPolicy`. A code the policy raises on stops ``verify_all()`` with
    :class:`~archivey.exceptions.DiagnosticRaisedError` instead of returning a report.

    Experimental, like ``verify_all()``: any release, a patch included, may change it.
    """

    failures: tuple[tuple[ArchiveMember, ArchiveyError], ...]
    """Each member that failed, with its error, in listing order. A check that covers
    several members (a 7z folder CRC) pairs each member it covers with the same
    error."""

    structure_error: ArchiveyError | None
    """Damage that stopped the walk through the archive, such as a ZIP cut inside its
    central directory or a TAR cut inside a member: the members after it were never
    reached. ``None`` when the walk reached the end. The same error as
    ``members_report().error``."""

    diagnostics: DiagnosticSummary
    """The diagnostics the listing emitted and the ones this ``verify_all()`` call
    emitted, each counted once. The listing's are here whether it ran before the call or
    during it on the call's thread, so the same archive gives the same listing
    diagnostics whatever ran first. They include what the format's reader emitted while
    ``open_archive`` built it. They do not include what the check ``open_archive`` runs
    after the build emitted when it read member data (a single-file reader decodes a
    byte of its member). Detection's findings, the notices about unused arguments and
    listing work another thread runs during the call are on ``reader.diagnostics``
    only. A member's read before the call is not part of the listing, and the call
    skips a member that read already verified: what the read emitted (a ``.gz`` file's
    trailing data) is here only when the call reads the member again."""

    damage: tuple[Diagnostic, ...] = ()
    """Signs that the archive is damaged or incomplete though every check that ran
    passed, such as a TAR with no end-of-archive marker: the first diagnostic of each
    code in ``DiagnosticGroup.DAMAGE`` that the reader has recorded since the archive
    was opened, an earlier read's included. ``reader.diagnostics.counts`` says how many
    there were of each. A code the :class:`DiagnosticPolicy` ignores is not here.

    A link that the archive records no target for
    (``ArchiveMember.link_target_unrecorded``) is not here either: some writers store
    Windows links that way. Nor is a file that is flagged as a Windows link but holds
    ordinary data, and is listed as a file.

    A sign is not proof. Some old or unusual writers leave out the end marker of a TAR,
    and then the whole archive is still there."""

    @override
    def __repr__(self) -> str:
        """What was found, with the first failure. The fields have the rest."""
        failures = ""
        if self.failures:
            member, error = self.failures[0]
            failures = (
                f"{_counted(len(self.failures), 'failure')}, "
                f"first failure: {member.name!r}: {error!r}"
            )
        stopped = self.structure_error
        return _report_repr(
            type(self).__name__,
            self.ok,
            failures,
            "" if stopped is None else f"structure_error={stopped!r}",
            f"damage={[d.code.value for d in self.damage]}" if self.damage else "",
            diagnostics=self.diagnostics,
        )

    @property
    def ok(self) -> bool:
        """``True`` when no member failed, the walk reached the end of the archive and
        ``damage`` is empty."""
        return not self.failures and self.structure_error is None and not self.damage

    def __bool__(self) -> NoReturn:
        raise TypeError(
            "test VerifyReport.ok, not the report itself: a report is not empty or "
            "true when every check passed"
        )

    def raise_for_failure(self) -> None:
        """Raise ``structure_error`` if there is one, else the first member's error, else
        a :class:`~archivey.exceptions.DiagnosticRaisedError` with the first of
        ``damage``.

        Does nothing when ``ok`` is ``True``.
        """
        if self.structure_error is not None:
            raise self.structure_error
        if self.failures:
            raise self.failures[0][1]
        if self.damage:
            sign = self.damage[0]
            raise DiagnosticRaisedError(sign._raw_message, diagnostic=sign)


OnDiagnostic = Callable[[Diagnostic], None]
"""Optional synchronous callback invoked for COLLECT/RAISE diagnostics."""


def raw_name_to_base64(raw_name: bytes | None) -> str | None:
    """Encode raw archive name bytes for a JSON-safe diagnostic context field."""
    if raw_name is None:
        return None
    return base64.b64encode(raw_name).decode("ascii")


def format_path_name(path: str | Path | None) -> str | None:
    """Stringify a source path for diagnostic context without retaining Path objects."""
    if path is None:
        return None
    return str(path)


__all__ = [
    "ARCHIVE_INTEGRITY_CODES",
    "ArchiveEofContext",
    "ArchiveStructureContext",
    "DetectionDecoderLimitContext",
    "Diagnostic",
    "DiagnosticCode",
    "DiagnosticCodeStr",
    "DiagnosticContext",
    "DiagnosticGroup",
    "DiagnosticPolicy",
    "DiagnosticSummary",
    "DigestContext",
    "DirectoryDataContext",
    "EmptyArchiveContext",
    "EncryptedVerificationContext",
    "ExtractionReport",
    "FormatConflictContext",
    "HeaderAmbiguityContext",
    "LinkDataContext",
    "LocalHeaderContext",
    "MemberHeaderDamageContext",
    "MemberHeaderRecordContext",
    "MemberListReport",
    "MemberMetadataDroppedContext",
    "MemberNameControlsContext",
    "MemberNameUnsafeContext",
    "MemberNotWrittenContext",
    "MemberSourceGrewContext",
    "MemberTimestampContext",
    "NameDuplicateContext",
    "NameEncodingContext",
    "NameNormalizationContext",
    "OffsetWrapContext",
    "OnDiagnostic",
    "PathRefusedContext",
    "ReaderDisagreementContext",
    "RegionSkippedContext",
    "SalvageScanContext",
    "SalvageUnavailableContext",
    "ScanRaceContext",
    "SeekIndexContext",
    "SeekTableThinnedContext",
    "SelectorUnmatchedContext",
    "SizeWrapContext",
    "SolidReopenContext",
    "SourceChangeContext",
    "SpecialFileDataContext",
    "StreamRewindContext",
    "SymlinkTargetContext",
    "UnconfirmedFormatContext",
    "UnexpectedNameDuplicateContext",
    "UnknownMemberTypeContext",
    "UnlistedDataContext",
    "UnreadSessionContext",
    "UnusedArgumentContext",
    "VerifyReport",
    "format_path_name",
    "raw_name_to_base64",
    "validate_code_context",
]
