"""The ``context`` of each :class:`~archivey.diagnostics.Diagnostic`: one frozen
dataclass per ``kind``, on the public base class
:class:`~archivey.diagnostics.DiagnosticContext`.

A caller reads the other fields off ``diagnostic.context`` without the class name, and
the table in ``docs/api.md`` lists them (``scripts/checks/diagnostic_fields.py``). The
classes that a format package creates are exported from ``archivey.formats``, the
experimental plugin interface.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

from archivey.diagnostics import DiagnosticContext
from archivey.internal.overrides import override


@dataclass(frozen=True)
class NameNormalizationContext(DiagnosticContext):
    """Member path rewritten for display/lookup (separators, ``.``/``..``, etc.)."""

    kind: Literal["name_normalization"] = "name_normalization"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    raw_name_base64: str | None = None
    presented_name: str = ""
    normalized_name: str = ""


@dataclass(frozen=True)
class NameEncodingContext(DiagnosticContext):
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
class MemberNameControlsContext(DiagnosticContext):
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
class UnusedArgumentContext(DiagnosticContext):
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
class EmptyArchiveContext(DiagnosticContext):
    """A listing completed without error and contained no members."""

    kind: Literal["empty_archive"] = "empty_archive"
    archive_name: str | None = None
    format: str = ""


@dataclass(frozen=True)
class UnconfirmedFormatContext(DiagnosticContext):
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
class DetectionDecoderLimitContext(DiagnosticContext):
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
class FormatConflictContext(DiagnosticContext):
    """Extension suggested one format; content detection chose another."""

    kind: Literal["format_conflict"] = "format_conflict"
    source_name: str | None = None
    extension: str | None = None
    extension_format: str = ""
    detected_format: str = ""

    @property
    @override
    def archive_name(self) -> str | None:
        """``source_name``, which keeps its own name in ``to_dict()``."""
        return self.source_name


@dataclass(frozen=True)
class ScanRaceContext(DiagnosticContext):
    """Directory-archive entry vanished between listing and open (TOCTOU)."""

    kind: Literal["scan_race"] = "scan_race"
    archive_name: str | None = None
    relative_path: str = ""
    entry_kind: Literal["directory", "entry"] = "entry"


@dataclass(frozen=True)
class ArchiveEofContext(DiagnosticContext):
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
      archive's end within the first MiB past it (64 KiB for LHA), so the file carries
      something the listing did not account for. ``format`` names where the end was:
      ``"tar"`` for the TAR trailer (complete, or its second block damaged and reported
      as ``"second_zero_block"`` first), ``"7z"`` for the later of a 7z archive's next
      header and its last packed stream, ``"rar"`` for a RAR volume's end-of-archive
      block, ``"iso"`` for the furthest of an ISO image's volume space, the partitions
      its MBR or GPT lists and the GPT backup header, ``"zip"`` for the end of a ZIP's
      end-of-central-directory record and its declared comment, ``"cpio"`` for the CPIO
      trailer, ``"lha"`` for an LHA archive's end byte, ``"arj"`` for an ARJ archive's
      end header (where the scan covers 64 KiB and also allows the DOS end-of-file byte
      0x1A), ``"cab"`` for the end a cabinet's header declares (a signature the header
      places after it is skipped, and so is the rest of a Windows program the cabinet is
      stored in), ``"xar"`` for the furthest byte a XAR or ``.pkg`` table of contents
      names (a stapled notarization ticket is skipped) and ``"dmg"`` for the end of an
      encrypted DMG image's last encrypted block; a format plugin names its own format.
      ``observed_bytes`` is that byte's offset past the end. RAR emits one per volume,
      and its offset counts from that volume's end block, unlike member offsets, which
      count across the whole set; the message names the volume. The UDIF layer of a DMG
      image (an unencrypted image's file, or an encrypted image's decrypted data)
      reports each range that no structure its ``koly`` block declares covers, wherever
      it is, so there ``observed_bytes`` is that byte's offset in that image, not past
      an end.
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
class UnlistedDataContext(DiagnosticContext):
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
class UnreadSessionContext(DiagnosticContext):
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
class ArchiveStructureContext(DiagnosticContext):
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
      names another parent or name than the folder record. Reported once per volume; the
      folder records decide the paths, and ``offset`` is the first such folder's catalog
      id.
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
class MemberTimestampContext(DiagnosticContext):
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
class MemberHeaderDamageContext(DiagnosticContext):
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
class MemberHeaderRecordContext(DiagnosticContext):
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
class SymlinkTargetContext(DiagnosticContext):
    """Symlink/hardlink target could not be resolved inside the archive."""

    kind: Literal["symlink_target"] = "symlink_target"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    reason: str = ""


@dataclass(frozen=True)
class DigestContext(DiagnosticContext):
    """Stored digest present but not verifiable with the available data."""

    kind: Literal["digest"] = "digest"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    algorithm: str = ""
    reason: str = ""


@dataclass(frozen=True)
class DirectoryDataContext(DiagnosticContext):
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
class LinkDataContext(DiagnosticContext):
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
class HeaderAmbiguityContext(DiagnosticContext):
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
    ``"version"`` for ``"magic_version"``), with ``"path"`` and ``"linkpath"`` standing
    for GNU long name and long link headers, ``"x"`` for a repeated ``x`` header and for
    ``"mixed_chain"``, and ``"g"`` for ``"global_in_chain"``. A global header's shape is
    reported on the member after it.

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
class EncryptedVerificationContext(DiagnosticContext):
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
class SeekIndexContext(DiagnosticContext):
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
class SeekTableThinnedContext(DiagnosticContext):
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
class StreamRewindContext(DiagnosticContext):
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
class SolidReopenContext(DiagnosticContext):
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
class SelectorUnmatchedContext(DiagnosticContext):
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
class SpecialFileDataContext(DiagnosticContext):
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
class LocalHeaderContext(DiagnosticContext):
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
class OffsetWrapContext(DiagnosticContext):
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
class SizeWrapContext(DiagnosticContext):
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
class SourceChangeContext(DiagnosticContext):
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
class PathRefusedContext(DiagnosticContext):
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
class MemberNotWrittenContext(DiagnosticContext):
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
class MemberSourceGrewContext(DiagnosticContext):
    """Which file grew after a writer listed it, and how many of its bytes, from the
    start, the archive holds. Experimental, as its code is."""

    kind: Literal["member_source_grew"] = "member_source_grew"
    archive_name: str | None = None
    member_name: str = ""
    stored_size: int = 0


@dataclass(frozen=True)
class MemberNameUnsafeContext(DiagnosticContext):
    """Which member has a name that leads out of the folder an archive is unpacked in,
    and why, in ``reason``. Experimental, as its code is."""

    kind: Literal["member_name_unsafe"] = "member_name_unsafe"
    archive_name: str | None = None
    member_name: str = ""
    reason: str = ""


@dataclass(frozen=True)
class MemberMetadataDroppedContext(DiagnosticContext):
    """The :class:`~archivey.ArchiveMember` fields the written format cannot hold, by
    name, such as ``("windows_attrs",)``. ``"hardlink"`` stands for a hard link that
    became a full copy. Experimental, as its code is."""

    kind: Literal["member_metadata_dropped"] = "member_metadata_dropped"
    archive_name: str | None = None
    member_name: str = ""
    fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnknownMemberTypeContext(DiagnosticContext):
    """A member header has a type archivey does not know: a TAR typeflag, a RAR5
    redirect type, or the file-type bits of another format's mode, from a format plugin.

    For TAR, POSIX reserves ``A`` to ``Z`` for vendors and leaves the rest undefined;
    GNU tar extracts any typeflag it does not know as a regular file and warns ("Unknown
    file type"). A header that declares data is listed as a ``FILE`` of that ``size``,
    readable and extracted (design rule DR-25); one that declares none stays ``OTHER``.
    ``stored_type`` is the format's own spelling of the type: for TAR the typeflag byte
    as a one-character string (the byte as Latin-1), the same byte as
    ``extra["tar.type"]``; for a RAR5 redirect the type number in decimal (``"6"``); for
    CPIO the mode's file-type bits in octal (``"0o130000"``); a plugin chooses its own.
    ``size`` is the member's ``size``, ``None`` for an ``OTHER`` member. Advisory, so it
    is not in :data:`ARCHIVE_INTEGRITY_CODES`: a TAR member's bytes are delivered and
    nothing is hidden, and a RAR5 redirect of an unknown type holds no bytes, while its
    stored target, which names nothing ``unrar`` creates, is not kept.
    """

    kind: Literal["unknown_member_type"] = "unknown_member_type"
    archive_name: str | None = None
    member_name: str = ""
    member_id: int | None = None
    stored_type: str = ""
    size: int | None = None


@dataclass(frozen=True)
class NameDuplicateContext(DiagnosticContext):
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
class UnexpectedNameDuplicateContext(DiagnosticContext):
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
class ReaderDisagreementContext(DiagnosticContext):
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
class SalvageScanContext(DiagnosticContext):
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
class RegionSkippedContext(DiagnosticContext):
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
class SalvageUnavailableContext(DiagnosticContext):
    """``ArchiveyConfig(salvage=...)`` opened a format whose salvage search cannot run
    (``SALVAGE_UNAVAILABLE``). ``format`` is the archive format's name. ``reason`` is
    ``"no_salvage_search"`` when archivey has no salvage search for the format, and
    ``"forward_only_reader"`` when the format has one but it cannot run on this
    reader: an archive inside another one, which archivey reads forward only."""

    kind: Literal["salvage_unavailable"] = "salvage_unavailable"
    archive_name: str | None = None
    format: str = ""
    reason: Literal["no_salvage_search", "forward_only_reader"] = "no_salvage_search"


def raw_name_to_base64(raw_name: bytes | None) -> str | None:
    """Encode raw archive name bytes for a JSON-safe diagnostic context field."""
    if raw_name is None:
        return None
    return base64.b64encode(raw_name).decode("ascii")


#: The class of each ``kind``, for ``DiagnosticContext``'s pickle support.
CLASS_OF_KIND: Mapping[str, Callable[..., DiagnosticContext]] = MappingProxyType(
    {cls().kind: cls for cls in DiagnosticContext.__subclasses__()}
)
