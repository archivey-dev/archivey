"""What both RAR header walks share.

The member and archive records the walks build (:class:`RarMemberInfo`,
:class:`RarArchive`), the member list and metadata budget they append to, the damage
and salvage bookkeeping, the low-level readers (vints, little-endian fields, times),
the block framing helpers and the RAR3/RAR5 constants more than one walk reads. The
RAR 1.5-4 walk is :mod:`.rar3`, the RAR5 walk :mod:`.rar5`, and :mod:`.parser` drives
them over one archive or a volume set.

On-disk layout both walks read::

    [ optional SFX stub ][ magic ]
        RAR 1.5–3.x:  b"Rar!\\x1a\\x07\\x00"      → RarArchive.version == 4
        RAR5:         b"Rar!\\x1a\\x07\\x01\\x00"  → RarArchive.version == 5
    [ block sequence … until ENDARC ]
        RAR3 family: MARK / MAIN / FILE / … / ENDARC
          each: CRC16 | type | flags | header_size | [body] | [packed add_size]
        RAR5: vint-framed MAIN / FILE / SERVICE / ENCRYPTION / ENDARC
          optional encryption block before encrypted headers
          optional MAIN locator extra → QO SERVICE (FILE header copies after the members)
    FILE rows point at packed bytes after the header (``data_offset``).
"""

from __future__ import annotations

import io
import re
import struct
import zlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, BinaryIO, Literal, NamedTuple, Protocol

from archivey.config import ListingLimits
from archivey.exceptions import (
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.internal.backends.rar.crypto import (
    RarKdfCache,
    _HeaderDecryptStream,
    convert_blake2sp_to_mac,
    convert_crc_to_mac,
)
from archivey.internal.excluded_libraries import NO_EXCLUSIONS, LibrariesOff
from archivey.internal.hashing.blake2sp import blake2sp
from archivey.internal.listing_limits import metadata_limit_error, text_bytes
from archivey.internal.name_encoding import NO_NAME_FALLBACK, NameFallback
from archivey.internal.password import wrong_password_error
from archivey.internal.sfx import (
    SFX_MAX,
    cut_signature_error,
    describe_scan_miss,
    is_cut_signature,
    overlay_start_of,
    scan_for_magic,
)
from archivey.internal.streams.streamtools import read_exact
from archivey.internal.timestamps import (
    TimestampIssue,
)
from archivey.internal.trailing_scan import first_nonzero_offset
from archivey.internal.windows_reparse import normalize_windows_link_target
from archivey.terminal import quoted

if TYPE_CHECKING:
    from archivey.internal.salvage import HeaderSearch, SalvageState
    from archivey.types import ArchiveMember


class _Readable(Protocol):
    """Header-walk surface: sequential ``read`` plus ``tell`` as an archive offset.

    Both the archive ``BinaryIO`` and :class:`_HeaderDecryptStream` provide this,
    and the walk reads the offset through :func:`_archive_offset`. For the archive
    handle ``tell`` is that offset; for the decrypt stream it is the ciphertext
    cursor in the archive, by design. It is not ``BinaryIO``: the decrypt stream
    is not an ``IOBase`` (no ``readinto`` / ``close`` / ``writable``), and the walk
    never seeks it — packed-data skips go through the underlying ``source`` so
    AES-CBC state is not asked to reposition. ``AesDecryptStream`` borrows its
    source too, but its ``tell`` is the plaintext position, so it must not be
    passed as one: it matches the protocol's shape, not its meaning.
    """

    def read(self, n: int = -1, /) -> bytes: ...
    def tell(self) -> int: ...


def _archive_offset(fd: _Readable) -> int:
    """Offset in the archive file of the next byte the header walk reads from ``fd``.

    The one name for what ``tell`` means on both arms of ``_Readable``: the raw
    archive handle, or the header decrypt stream's ciphertext cursor (AES padding
    included), which is where packed data or the next header's IV starts.
    """
    return fd.tell()


RAR_ID = b"Rar!\x1a\x07\x00"


RAR5_ID = b"Rar!\x1a\x07\x01\x00"


# The ``record`` of the entry on the ``QO`` service header for its FILE copies whose
# ``header_offset`` a clean walk never reached (:func:`_qo_unmatched_copies`). Not a
# dropped record either: the QO payload parsed whole, and the reader words this
# diagnostic on its own. At most one per volume and it retains nothing
# attacker-sized, so :data:`_MAX_DAMAGED_SERVICE_HEADERS` does not count it.
RAR5_QO_UNMATCHED_COPIES = "unmatched copies"

#: The ``record`` of the ``skipped_header_records`` entry for a RAR5 encryption record
#: that cannot be read (``RarMemberInfo.encryption_damaged``).
RAR5_ENCRYPTION_RECORD = "encryption"


# The ``record`` of the entry on a SERVICE header (either version) whose header CRC
# failed and that the walk went past by its sizes, as ``unrar`` and ``lsar`` skip it.
# Nothing in such a header is read. Counted by :data:`_MAX_DAMAGED_SERVICE_HEADERS`.
RAR_SERVICE_HEADER_CRC = "header CRC"


# RAR 1.5-4 service header holding the preceding file's Unix owner (``rar -ow``),
# and the ``reason`` of the ``skipped_header_records`` entry for one whose data holds
# no NUL, which ``unrar`` applies no owner from.
RAR3_UOW_NAME = "UOW"


# SERVICE headers (``CMT``, ``QO``) are not members, so ``max_members`` never
# counts them and a damaged one is retained for the reader to report. Both halves
# of that are attacker-controlled: a 3.4 MB archive of nothing but damaged SERVICE
# headers retained 80 MB before this cap. Counting them as members instead would
# refuse an archive ``unrar`` lists, which is the opposite of this walk's posture,
# so they get their own cap and the overflow is reported as a count. Structural
# for the same reason as the cap above. It counts only headers whose walk did not
# finish: the overflow message says so, and a ``QO`` unmatched-copies entry is not one.
_MAX_DAMAGED_SERVICE_HEADERS = 16


# BytesIO/file seek offsets must fit in a C ssize_t; hostile RAR5 vints can exceed that.
_MAX_SEEK = (1 << 63) - 1


# Same default as ListingLimits.max_members. None is the explicit UNLIMITED opt-out.
_DEFAULT_MAX_MEMBERS = ListingLimits().max_members


_DEFAULT_MAX_METADATA_BYTES = ListingLimits().max_metadata_bytes


_RAR3_FILE_PASSWORD = 0x0004


_RAR3_M0 = 0x30


# The newest RAR5 compression-info version ``unrar`` 7.00 decodes (1: RAR 7.0).
_RAR5_ALGO_NEWEST = 1


# The ``UNP_VER`` range ``unrar`` 7.00 accepts for RAR 1.5-4 compressed data.
_RAR3_UNP_VER_OLDEST = 13


_RAR3_UNP_VER_NEWEST = 29


_RAR5_XREDIR_UNIX_SYMLINK = 1


_RAR5_XREDIR_WINDOWS_SYMLINK = 2


_RAR5_XREDIR_WINDOWS_JUNCTION = 3


_RAR5_XREDIR_HARD_LINK = 4


_RAR5_XREDIR_FILE_COPY = 5


_RAR5_KNOWN_REDIRECTS = frozenset(
    {
        _RAR5_XREDIR_UNIX_SYMLINK,
        _RAR5_XREDIR_WINDOWS_SYMLINK,
        _RAR5_XREDIR_WINDOWS_JUNCTION,
        _RAR5_XREDIR_HARD_LINK,
        _RAR5_XREDIR_FILE_COPY,
    }
)


_S_LONG = struct.Struct("<L")


@dataclass(slots=True)
class RarEncryptionInfo:
    algo: int
    flags: int
    kdf_count: int
    salt: bytes
    iv: bytes | None  # file-level has IV; header enc block may not
    check_value: bytes | None


@dataclass(slots=True)
class _Rar3Comment:
    """Compressed RAR 1.5-4 comment awaiting ``unrar`` in the reader layer.

    Two sources make one: a RAR 1.5-2.x COMMENT subblock (``crc16`` only) and a
    compressed RAR 2.9-4 ``CMT`` SERVICE header, which carries a full ``crc32`` and
    can hold UTF-16LE text (``utf16``, from ``_RAR3_SUBHEAD_CMT_UNICODE``).
    """

    packed: bytes
    unpacked_size: int
    extract_version: int
    compress_type: int
    flags: int
    crc16: int
    crc32: int | None = None
    utf16: bool = False


class RarOwner(NamedTuple):
    """A RAR5 owner record: names and numeric ids, each optional."""

    uname: str | None
    gname: str | None
    uid: int | None
    gid: int | None


class RarFound(NamedTuple):
    """How salvage mode reached a member past the default walk's end
    (``ArchiveyConfig(salvage=...)``); the reader reports it as
    ``MEMBER_FOUND_BY_SCAN``.

    ``method`` is ``"header_search"`` for a member in a volume whose walk stopped at
    damage: the search found its header (``searched``), or the normal walk reached
    it from one the search found. It is ``"next_volume"`` for a member of a later
    volume that only salvage goes on to. ``offset`` is where its header starts in its
    own volume. ``confirmed``: RAR5 headers always (a CRC-32); a RAR 1.5-4 header when
    the position after its data confirms, as for step 1's second header.

    ``check`` is what confirmed it, for the report: ``"crc32"``, a RAR5 header's own
    CRC-32; ``"after_data"``, the position after a RAR 1.5-4 member's data;
    ``"followed"``, a header that failed its CRC and whose sizes step 1 followed to
    a position that confirms; ``"none"`` for an unconfirmed one.
    """

    method: Literal["header_search", "next_volume"]
    offset: int
    confirmed: bool
    searched: bool
    check: Literal["crc32", "after_data", "followed", "none"] = "none"


@dataclass(slots=True)
class RarMemberInfo:
    filename: str
    orig_filename: bytes | None
    file_size: int
    compress_size: int
    # RAR3: the stored method byte as written, which a crafted header can set to
    # any value. RAR5: 0x30 plus its 3-bit method field (0x30..0x37).
    compress_type: int
    crc32: int | None
    blake2sp_hash: bytes | None
    mtime: datetime | None  # RAR4 naive; RAR5 aware UTC
    ctime: datetime | None  # same tz; Unix RARLAB writer stores st_ctime, not birth
    atime: datetime | None  # same tz; RAR5 0x03 HAS_ATIME / RAR3 EXTTIME after ctime
    mode: int | None
    host_os: int | None
    flags: int
    file_redir: tuple[int, int, str] | None  # type, flags, target
    file_encryption: RarEncryptionInfo | None
    header_offset: int
    header_size: int
    data_offset: int
    extract_version: int | None
    # Decodes on top of the members before it: the header's own solid bit, or for
    # a RAR 1.3-1.5 member the archive-wide rule (_settle_rar15_solid).
    file_solid: bool
    is_directory: bool
    is_symlink: bool  # RAR4 unix mode or RAR5 redir symlink types
    is_hardlink_or_copy: bool  # RAR5 HARD_LINK or FILE_COPY: no data stream of its own
    is_encrypted: bool
    volume_index: int
    split_before: bool
    split_after: bool
    comment: str | _Rar3Comment | None = None
    spanned_volumes: bool = False
    # RAR5 ``_RAR5_FILE_UNKNOWN_SIZE``, or a RAR 1.5-4 ``UNP_SIZE`` of all ones:
    # ``file_size`` is not the member's size. A merge takes the size from a later part
    # that knows it; a plaintext stored member that no part sizes takes its packed
    # size, which is its size.
    size_unknown: bool = False
    # Where each part's packed bytes sit, as ``(data_offset, size)`` in the
    # concatenated volume space, for a member merged across volumes; empty for a
    # member in one part. ``data_offset`` and ``compress_size`` stay the first part's
    # offset and the total. Each part continues the one before it
    # (:func:`_merge_split_member`), and the merged member keeps the first part's
    # ``split_before`` and the last part's ``split_after``: with both clear the list
    # is the whole member. ``split_before`` set means the first part is in a volume
    # outside the set; the parser refuses that only when the continuation is the
    # first volume's first member and its header is intact (a damaged header's flag is
    # cleared there, :func:`_damaged_split_continues`). ``split_after`` set means the
    # last part was not found (an end block that claimed no next volume).
    data_parts: list[tuple[int, int]] = field(default_factory=list)
    # The dictionary (sliding window) size the header declares, in bytes; 0 for a
    # directory (on RAR5, one that is not also a link: its flag is kept apart from
    # the dictionary bits). A stored member declares one too, and no decoder uses
    # it. The header chooses this number: it is not bounded by the member's size,
    # and the reader checks it against ``DecoderLimits.max_decoder_memory`` before
    # a decompressor runs.
    dictionary_size: int = 0
    # RAR5 only: the compression-info version field (bits 0-5). ``None`` for RAR
    # 1.5-4, whose version is ``extract_version``.
    rar5_algorithm_version: int | None = None
    # A RAR3/4 encrypted member's own 8-byte salt (``FILE_SALT``); its data key and IV
    # are derived from the password and this salt. ``None`` for RAR5, whose salt is in
    # ``file_encryption``, and for a RAR3 member that stores none.
    rar3_salt: bytes | None = None
    # WinRAR ``-ver`` history: RAR5 FHEXTRA_VERSION vint, or RAR3 ``FILE_VERSION``
    # (``;n`` stripped from ``filename``). ``None`` / ``0`` = live revision.
    file_version: int | None = None
    # A RAR3 name whose Unicode field decoded, as decoded: the name ``unrar``
    # reads, which the plain-name rule checks (``rar.reader._plain_unrar_text``).
    # ``filename`` can differ from it (``_fix_rar3_astral_truncation``). ``None``
    # for RAR5 and for a RAR3 name ``unrar`` reads from the 8-bit field.
    rar3_unicode_name: str | None = None
    # The codec a RAR 1.5-4 8-bit name that is not valid UTF-8 was decoded with: the
    # caller's fallback encoding, or the host's (cp437 or windows-1252). ``None`` for
    # a name read as UTF-8, from its Unicode field, and for RAR5.
    rar3_fallback_encoding: str | None = None
    # RAR5 FHEXTRA records that were malformed and dropped, and a RAR 1.5-4 ``UOW``
    # header after the member with no owner in it, as ``(record_name, record_type,
    # reason)``. Empty for every well-formed archive, and the shared empty tuple
    # keeps that case at one slot rather than an object: the listing bound is
    # expressed in members, so per-member retained bytes are load-bearing. Capped at
    # ``_MAX_SKIPPED_HEADER_RECORDS`` so a crafted extra area cannot retain one tuple
    # per attacker byte, and at one ``UOW`` entry per member. The reader turns each
    # entry into a ``MEMBER_HEADER_RECORD_SKIPPED`` diagnostic.
    skipped_header_records: tuple[tuple[str, int | None, str], ...] = ()
    # Why the extra-area walk gave up with area still unread, in the words the
    # diagnostic uses, or ``None`` when the header was read to the end. The list
    # above is then what was read rather than all there was. There is no count of
    # the rest: counting it would mean walking it, which is the cost the cap avoids.
    header_walk_stop_reason: str | None = None
    # Stored times that were present but invalid, and so left ``None``. The reader
    # turns each into a ``MEMBER_TIMESTAMP_INVALID`` diagnostic. Empty (the shared
    # tuple) for every well-formed header.
    timestamp_issues: tuple[TimestampIssue, ...] = ()
    # The owner ``rar -ow`` stores: ``(uname, gname, uid, gid)``, each ``None`` when
    # the record leaves it out. RAR5 reads it from the file header's owner record;
    # RAR 1.5-4 from the ``UOW`` service header after the file, which the walk
    # attaches to the member before it. ``None`` when there is no owner record.
    owner: RarOwner | None = None
    # A member merged across volumes: where its last part's header is, as
    # ``(volume_index, header_offset, header_size)``, offsets in the concatenated
    # volume space like ``header_offset``. That header carries the whole member's
    # digest, and a synthetic archive for ``unrar`` copies it
    # (``rar/synthetic.py``). ``None`` for a member in one part.
    last_part_header: tuple[int, int, int] | None = None
    # The member's header failed its CRC, and the walk listed it from the fields the
    # damaged bytes hold because the header after it confirmed its sizes
    # (``salvage-step-1``). Its data is still checked by its own digest; its name,
    # type, mode, times and flags are not checked by anything. The reader reports
    # ``MEMBER_HEADER_DAMAGED`` on each read. ``(volume_index, offset)``: the
    # damaged header's volume and where it starts in that volume's own offsets; for a
    # member split across volumes, its first damaged part's. ``None`` for a header
    # that passed its CRC.
    damaged_header: tuple[int, int] | None = None
    # In a solid archive, the damaged header the walk went past before this member
    # (``"member"``: a listed FILE; ``"service"``: a skipped SERVICE with data, which
    # ``unrar`` does not decode, so the solid state after it is wrong;
    # ``"unconfirmed"``: in salvage mode, a member listed from a header nothing
    # confirms, which may be a false one). The reader refuses or flags a member that
    # has no digest to check its bytes with: it flags one after ``"member"``, and
    # refuses one after either of the others.
    after_damaged_header: Literal["member", "service", "unconfirmed"] | None = None
    # RAR5: the header holds an encryption record that cannot be read, so the member is
    # encrypted with parameters nobody has. It is listed as encrypted, its data is
    # refused, and the listing ends in an error (``RarArchive.damaged``).
    encryption_damaged: bool = False
    # In a set, a part of the member's packed data runs past the end of the volume
    # file it is in, and another volume follows that file: the bytes after that end
    # are the next volume's, not this member's, so the read refuses it as cut.
    packed_cut: bool = False
    # Salvage mode only: how the member was reached past the default walk's end
    # (:class:`RarFound`); ``None`` for every member the default lists.
    found: RarFound | None = None
    # Salvage mode only: bytes before this member, and after the member listed
    # before it, are lost (a range the search stepped over, a damaged header that
    # is not listed, a volume that ended in damage), named for a message. A member
    # whose solid stream runs across them cannot be decoded.
    after_lost: str | None = None
    # The member's place in ``RarArchive.members``, and so in the reader's list, set
    # when that list is complete (:func:`number_members`). Every table of facts about
    # members is keyed by it. -1 before that.
    index: int = -1

    @property
    def header_damaged(self) -> bool:
        """Whether the member was listed from a header that failed its CRC."""
        return self.damaged_header is not None

    @property
    def skipped_header_records_truncated(self) -> bool:
        """True when the extra-area walk gave up with area still unread."""
        return self.header_walk_stop_reason is not None

    @property
    def encryption_unknown(self) -> bool:
        """True when the header has no encryption parameters but may be encrypted.

        The extra-area walk gave up with area still unread, and no encryption
        record had been seen — so an unread record may be the one that says this
        member is ciphertext. Also when the encryption record itself could not be read
        (:attr:`encryption_damaged`). Distinct from :attr:`is_encrypted`, which is what
        the header actually said, because the two are acted on differently: a
        member that is *known* encrypted is presented with its parameters and
        needs a password, while one that is merely unknown is presented as
        encrypted (a wrong answer here is worse than a missing one) but asserts
        nothing about the archive it sits in.
        """
        return (
            self.skipped_header_records_truncated or self.encryption_damaged
        ) and not self.is_encrypted

    @property
    def known_encrypted(self) -> bool:
        """Whether the header says the member is encrypted, readable parameters or not."""
        return self.is_encrypted or self.encryption_damaged

    def is_payload_file(self) -> bool:
        """True if ``unrar p`` emits this member's bytes (regular file, not dir/link/redir)."""
        return not (
            self.is_directory
            or self.is_symlink
            or self.is_hardlink_or_copy
            or self.has_unknown_redirect()
        )

    def has_unknown_redirect(self) -> bool:
        """True for a RAR5 redirect of a type this parser does not know (not 1 to 5;
        a type-0 record is no redirect and is not kept, see ``_RAR5_XREDIR_NONE``).

        ``unrar`` 7.00 lists such a member as a file, or as a directory under the
        directory flag, warns "Unknown extra field", creates nothing for it either
        way and emits no bytes for it in ``unrar p``, so a solid pass must not count
        it either (measured on ``redirect_unknown_solid__.rar`` and on a copy with
        the directory flag set).
        """
        redir = self.file_redir
        return redir is not None and redir[0] not in _RAR5_KNOWN_REDIRECTS

    def is_file_copy(self) -> bool:
        """True for a RAR5 ``FILE_COPY`` redirect (``rar -oi``, "file reference").

        A regular file whose bytes are those of an earlier member, stored once. Unlike a
        hard link it is extracted as an independent file, so it is presented as one.
        """
        redir = self.file_redir
        return (
            redir is not None
            and redir[0] == _RAR5_XREDIR_FILE_COPY
            and not self.is_directory
        )

    @property
    def is_stored(self) -> bool:
        """Whether the member's data is stored (method M0), not compressed.

        ``compress_type`` is normalised to the RAR3 method byte for both formats
        (``_RAR3_M0`` plus the RAR5 method), so this holds for RAR4 and RAR5 alike.
        """
        return self.compress_type == _RAR3_M0

    def unknown_compression_version(self) -> str | None:
        """The compression version this member declares and ``unrar`` cannot decode.

        ``None`` when the data can be decoded, or is stored: a stored member is
        copied whatever version it declares. Otherwise a short description of the
        version, for a message. The bounds are ``unrar`` 7.00's, measured: RAR5
        compression-info versions 0 (RAR 5.0) and 1 (RAR 7.0), and RAR 1.5-4
        ``UNP_VER`` 13 to 29. Outside them ``unrar`` reports "Unknown method" and
        "You may need a newer version of RAR" and writes nothing.
        """
        if self.is_stored:
            return None
        if self.rar5_algorithm_version is not None:
            if self.rar5_algorithm_version > _RAR5_ALGO_NEWEST:
                return f"RAR5 compression version {self.rar5_algorithm_version}"
            return None
        version = self.extract_version
        if version is not None and not (
            _RAR3_UNP_VER_OLDEST <= version <= _RAR3_UNP_VER_NEWEST
        ):
            return f"RAR compression version {version}"
        return None

    def is_file_version_history(self) -> bool:
        """True for a prior ``-ver`` revision (presented as ``path;n``)."""
        return self.file_version is not None and self.file_version != 0


@dataclass(slots=True, frozen=True)
class DamagedServiceHeader:
    """A SERVICE header whose extra-area walk dropped a record or gave up, or a ``QO``
    header whose FILE copies matched no header a clean walk reached
    (:data:`RAR5_QO_UNMATCHED_COPIES`).

    Not a :class:`RarMemberInfo`: a service header is not a member, nothing lists
    it, and keeping the whole parse of one both says otherwise and retains far more
    than the reader reads. These three fields are what the reader reports.
    """

    #: ``CMT``, ``QO`` — the header's own name, not a member name.
    name: str
    skipped_header_records: tuple[tuple[str, int | None, str], ...]
    header_walk_stop_reason: str | None


class TrailingData(NamedTuple):
    """A non-zero byte after a volume's end-of-archive block."""

    #: Where the end block's bytes stop, in the volume's own offsets (the parser's
    #: read positions).
    archive_end: int
    #: How far past ``archive_end`` the byte lies.
    offset: int


def data_is_in_one_place(info: RarMemberInfo) -> bool:
    """Whether the member's packed data is one run starting at ``data_offset``.

    A part of a split member has a split flag set. Once the parser merges the parts,
    the member keeps the first part's ``data_offset`` and the total packed size, and
    ``spanned_volumes`` marks it: a read from ``data_offset`` would run past the first
    volume's part into the next header.
    """
    return not (info.split_before or info.split_after or info.spanned_volumes)


def data_is_reachable(info: RarMemberInfo) -> bool:
    """Whether every packed byte of the member can be sliced out of the sources.

    Either one run (:func:`data_is_in_one_place`) or every part of a member merged
    across volumes: ``data_parts``, with no part expected before the first or after
    the last.
    """
    return data_is_in_one_place(info) or (
        bool(info.data_parts) and not info.split_before and not info.split_after
    )


def has_stored_digest(raw: RarMemberInfo) -> bool:
    """Whether the header holds a digest of the member's data. RARLAB writers always
    store one for a file."""
    return raw.crc32 is not None or raw.blake2sp_hash is not None


def number_members(archive: RarArchive) -> None:
    """Set each member's ``index``. Runs once the listing is complete: after the last
    member of a split set is joined."""
    for index, info in enumerate(archive.members):
        info.index = index


def archive_index(member: ArchiveMember) -> int:
    """The archive index of a listed RAR ``member`` (:attr:`RarMemberInfo.index`)."""
    raw = member._raw
    assert isinstance(raw, RarMemberInfo)
    return raw.index


def walked_members(members: list[RarMemberInfo]) -> Iterator[RarMemberInfo]:
    """The members the default walk lists: every one salvage did not find past
    damage (``RarMemberInfo.found``). A solid pass plans its run over the original
    archive from these alone: a found row is read on its own, so it changes nothing
    for them, under ``unrar`` or ``unar``."""
    return (info for info in members if info.found is None)


@dataclass(slots=True)
class RarArchive:
    version: int  # 4 = RAR3-on-disk family (1.5/2/3); 5 = RAR5 (not "RAR 4.x")
    is_solid: bool
    has_header_encryption: bool
    comment: str | _Rar3Comment | None
    members: _MemberList
    sfx_offset: int
    is_volume: bool
    needs_next_volume: bool = False
    #: A RAR 1.5-2.x volume set named ``name.rar``, ``name.r00``, ``name.r01`` …: the
    #: RAR3 main header lacks the new-numbering flag. ``False`` for RAR5 and for
    #: ``name.partN.rar`` sets. Taken from volume 1.
    old_volume_naming: bool = False
    #: SERVICE headers (``CMT``, ``QO``) whose extra-area walk dropped a record or gave
    #: up, in file order, at most ``_MAX_DAMAGED_SERVICE_HEADERS`` of them, plus at most
    #: one ``QO`` entry per volume for copies that matched no header the walk reached,
    #: which the cap does not count. They are not members, so nothing lists them and the
    #: reader's per-member diagnostics never see them — yet the same leniency applies to
    #: their headers, and the argument that leniency is not silent rests on a diagnostic
    #: being emitted. The reader emits from this at open.
    damaged_service_headers: list[DamagedServiceHeader] = field(default_factory=list)
    #: How many damaged SERVICE headers the cap above kept out of that list. The
    #: reader reports the count, so hitting the cap is itself never silent.
    damaged_service_headers_omitted: int = 0
    #: Set when the walk ended because the file was cut: a block's packed data ran past
    #: the end of the file, or the file ends part-way into a header. For an encrypted
    #: header that covers a cut in its salt or IV, or before its first whole cipher
    #: block. A cut after that block is set here only once the password is proven: in
    #: RAR5 by a password check value, in RAR 1.5-4 by an earlier encrypted header
    #: whose CRC16 matched. Before that it reads like a wrong key, so the walk raises
    #: ``EncryptionError`` at open and lists nothing: inside the first encrypted RAR
    #: 1.5-4 header, or any header of a RAR5 archive with no check value. A file that
    #: ends exactly at a header boundary is not cut. The members listed are a prefix.
    #: The reader lists them and then reports this as ``TruncatedError``, as TAR does
    #: for a member whose data runs past the end. The walk cannot tell it at open, so
    #: raising here would lose the prefix a caller can still read. A cut before the walk
    #: has read the main header leaves ``is_solid``, ``is_volume`` and
    #: ``old_volume_naming`` at their ``False`` defaults, and ``has_header_encryption``
    #: too when the cut is before the header that sets it: those values are not data.
    truncated: str | None = None
    #: Set when the walk ended at a member header whose CRC failed, after the main
    #: header. The members of that volume listed are the ones before it; no later
    #: member of that volume is listed. The reader lists them and then reports this
    #: as ``CorruptionError`` (DR-2), as TAR does for a damaged header after its
    #: first member. The walk does not go past the damaged header: its size is not
    #: data, so the next header's position is unknown. ``unrar`` searches for it;
    #: archivey does not. Not set for a damaged main header, which still raises at
    #: open, nor where the header password is unproven: there a CRC mismatch reads
    #: the same as a wrong key, so the walk raises the wrong-password
    #: ``EncryptionError``. In a set, ``needs_next_volume`` is still set by a member
    #: header before the damage (CRC intact) whose data continues, and the walk
    #: follows it: the next volume's first header is at its own offset 0, so the
    #: damaged header's size is not needed to find it. Its members are listed and the
    #: error follows the whole listing, as for a missing middle volume (DR-2).
    #: The first damaged volume's text is kept.
    damaged: str | None = None
    #: 0-based indices of the RAR5 volumes whose block walk reached end of file
    #: without an end-of-archive block. RAR5 writers always close a volume with one,
    #: so its absence means the file was cut at a header boundary — bytes that would
    #: otherwise list as a complete archive. The reader reports it as
    #: ``ARCHIVE_EOF_MARKER_MISSING`` after the members. Not set when
    #: ``truncated`` already reports the cut, nor for RAR 1.5-4, whose writers
    #: may omit the block.
    end_block_missing_volumes: list[int] = field(default_factory=list)
    #: 0-based volume index -> byte offset, within that volume, where its end-of-archive
    #: block starts (its salt or IV first, when headers are encrypted), for the volumes
    #: whose end block failed its header CRC. A header whose CRC failed is taken for the
    #: end block only if all three hold: its type reads as the end block, it has an end
    #: block's shape (no data area, a header no larger than an end block's), and nothing
    #: but zero padding follows it in the volume, as far as the 1 MiB trailing scan
    #: looks. One flipped byte cannot make a FILE header pass the shape; a MAIN header
    #: with no extra or data area can, and is then kept out only by the blocks after it
    #: (see ``dev-docs/formats/rar.md``). Anything else stays a ``CorruptionError``. The
    #: block sits after the last member, so the walk keeps the members before it and
    #: stops there; the reader reports the damage as ``ARCHIVE_EOF_MARKER_MISSING``
    #: after the members, and a strict policy refuses. The block's flags are not data
    #: once its CRC fails, so its next-volume flag is not read: ``needs_next_volume`` is
    #: then set only by a member header (CRC intact) whose data continues, as for a
    #: volume with no end block. Both formats. Never set where the header password is
    #: unproven: there a CRC mismatch reads the same as a wrong key, so the walk raises
    #: the wrong-password ``EncryptionError`` instead.
    end_block_damaged_volumes: dict[int, int] = field(default_factory=dict)
    #: 0-based volume index -> the first non-zero byte within
    #: :data:`~archivey.internal.trailing_scan.MAX_TRAILING_SCAN` bytes after that
    #: volume's end-of-archive block (:class:`TrailingData`). Only for a volume whose
    #: end block was read intact: a damaged one is taken for the end block only when
    #: nothing but zeros follows it. The reader reports each as
    #: ``ARCHIVE_TRAILING_DATA`` after the members. Zero padding is not recorded.
    trailing_data_volumes: dict[int, TrailingData] = field(default_factory=dict)
    #: RAR 1.5-4 only: an encrypted header of this volume, or of an earlier volume
    #: of the set, decrypted with a matching CRC16, which proves the header password.
    #: :func:`parse_rar_volumes` passes it to the next volume's walk, since a set has
    #: one password, and merges it like the other fields: on the merged archive it
    #: is set when any volume proved the password.
    password_proven: bool = False
    #: RAR5 only: 0-based volume index -> ``(salt, kdf_count)`` of that volume's
    #: header-encryption record, for each volume whose headers are encrypted. Each
    #: volume of a set carries its own record. A synthetic archive for ``unrar``
    #: decrypts a member's stored header again with it (``rar/synthetic.py``).
    rar5_header_crypt: dict[int, tuple[bytes, int]] = field(default_factory=dict)
    #: Salvage mode only: the error the default raised at open, which salvage turns
    #: into the end of the listing: no signature (a lost start), a main header that
    #: fails its CRC, or a later volume with either. The reader lists what the search
    #: found and raises it after the last member. ``None`` without one.
    open_error: CorruptionError | None = None
    #: Salvage mode only: the main header was lost, so ``is_solid`` and
    #: ``is_volume`` come from the members' own flags.
    main_lost: bool = False
    #: Salvage mode only: the walk of the last volume read ended in a search that
    #: ran to its end, not at an end block or the end of the file after a header.
    salvage_ended_in_damage: bool = False
    #: Salvage mode only: the walk of the last volume read ended with bytes it lost
    #: that no header after them claims (a search ran and no member was listed
    #: after it), as when the search found the volume's own end block. The member
    #: those bytes held may be the one the next volume's first member continues,
    #: so that volume is merged as after a gap.
    salvage_lost_at_end: bool = False
    #: Salvage mode only, set where salvage read past the point the default stops:
    #: the error the default ends in there, ``"truncated"`` or ``"damaged"``. Damage
    #: or a cut only salvage reaches is reported after it, never in its place.
    default_stop: Literal["truncated", "damaged"] | None = None
    #: Salvage mode only, set where a volume's walk first searched: whether the
    #: default, which stops there, goes on to the next volume
    #: (:attr:`needs_next_volume` at that point).
    default_needs_next: bool | None = None


def _rebase_member_offsets(part: RarArchive, base_offset: int) -> None:
    """Move a volume's member offsets into the set's concatenated byte space."""
    for member in part.members:
        member.header_offset += base_offset
        member.data_offset += base_offset
        member.data_parts = [
            (offset + base_offset, size) for offset, size in member.data_parts
        ]


# The refusal of a later volume read as the first. The reader matches it to add the
# remedy for a lone remote part (``REMOTE_VOLUMES_AS_LIST``).
NEED_FIRST_VOLUME_MSG = "Need first volume of multi-volume RAR archive"


def mark_missing_next_volume(
    archive: RarArchive,
    *,
    volumes_read: int,
    missing: Sequence[int] = (),
    remedy: str | None = None,
) -> None:
    """Record the volumes a set is missing as a truncation.

    ``volumes_read`` is the number of the last volume read, and ``missing`` the
    numbers before it that were not there (volume 1, or a gap). The last volume
    read saying another follows adds the one after it. The members of the volumes
    present are kept and the listing ends with ``TruncatedError``, the same
    channel as a cut single file: ``unrar`` lists and tests the members it has and
    fails only on the ones that run into a missing volume. Those keep
    ``split_after`` or ``split_before``, which is what the reader refuses their
    data on. A cut the walk already recorded is the earlier fault and keeps its
    own message. ``remedy``, when given, ends the message.
    """
    if archive.truncated is not None:
        return
    reasons: list[str] = []
    if missing:
        listed = ", ".join(str(number) for number in missing[:10])
        if len(missing) > 10:
            listed += f" and {len(missing) - 10} more"
        noun, verb = ("volume", "is") if len(missing) == 1 else ("volumes", "are")
        reasons.append(f"{noun} {listed} {verb} missing")
    if archive.needs_next_volume:
        reasons.append(
            "end of archive expects another volume "
            f"(volume {volumes_read + 1} is missing)"
        )
    if reasons:
        archive.truncated = "Incomplete RAR multi-volume set: " + "; ".join(reasons)
        if remedy is not None:
            archive.truncated += f". {remedy}"


def _append_damaged_service_header(
    headers: list[DamagedServiceHeader],
    source: RarMemberInfo | DamagedServiceHeader,
) -> bool:
    """Retain a damaged SERVICE header, or report that the cap turned it away.

    Takes the parsed header from the walk or the already-narrowed record from
    another volume, and narrows it here rather than at the call sites, so nothing
    is built for a header the cap is about to turn away. The caller counts what
    this refuses: nothing is dropped silently, because the reader reports the
    count alongside the headers it does describe. A ``QO`` unmatched-copies entry
    is always kept and never counted: the overflow message says each counted
    header was not read to the end, which is not true of it.
    """
    if len(headers) >= _MAX_DAMAGED_SERVICE_HEADERS and not _is_qo_unmatched_copies(
        source
    ):
        return False
    headers.append(
        source
        if isinstance(source, DamagedServiceHeader)
        else DamagedServiceHeader(
            name=source.filename,
            skipped_header_records=source.skipped_header_records,
            header_walk_stop_reason=source.header_walk_stop_reason,
        )
    )
    return True


def _crc_damaged_service_header(name: str, header_offset: int) -> DamagedServiceHeader:
    """The record of a SERVICE header that failed its CRC and that the walk went
    past by its sizes (:data:`RAR_SERVICE_HEADER_CRC`)."""
    return DamagedServiceHeader(
        name=name,
        skipped_header_records=(
            (
                RAR_SERVICE_HEADER_CRC,
                None,
                f"a header CRC that does not match, at byte {header_offset}",
            ),
        ),
        header_walk_stop_reason=None,
    )


def _is_qo_unmatched_copies(source: RarMemberInfo | DamagedServiceHeader) -> bool:
    return isinstance(source, DamagedServiceHeader) and any(
        record == RAR5_QO_UNMATCHED_COPIES
        for record, _, _ in source.skipped_header_records
    )


# The two RAR5 redirect types that are Windows reparse points. RAR is the one format
# that records the kind in a header field rather than in the member's data, which is
# why it can flag both while listing and never has to read anything.
_RAR5_XREDIR_REPARSE_POINTS = frozenset(
    {_RAR5_XREDIR_WINDOWS_SYMLINK, _RAR5_XREDIR_WINDOWS_JUNCTION}
)


# How RAR for Unix stores a byte its locale could not decode: U+E000 plus the byte, in
# text that holds the mark U+FFFE somewhere before the first one (``CharToWideMap`` in
# unrar's ``unicode.cpp``).
_LOCALE_MAP_MARK = "\ufffe"
_LOCALE_MAPPED_RUN = re.compile("[\ufffe\ue080-\ue0ff]+")


def restore_locale_mapped(text: str) -> str:
    """``text`` with the bytes RAR could not decode put back and read as UTF-8.

    ``rar`` run under the C or POSIX locale, as in a cron job or most container images,
    stores ``\u00e9`` as ``U+FFFE U+E0C3 U+E0A9``. ``unrar`` undoes the mapping when it
    writes a file (``WideToCharMap``), and so does this, by the same two rules: only
    text that holds the mark is touched, and only U+E080 to U+E0FF go back to bytes, so
    ASCII stays mapped. The result still needs the name checks of extraction, as any
    name does: it can hold a C1 control character, or a ``..`` that the mark split. A
    byte that is not UTF-8 stays as a lone surrogate, as an undecodable byte of any name
    does.
    """
    if _LOCALE_MAP_MARK not in text:
        return text
    return _LOCALE_MAPPED_RUN.sub(_mapped_run_text, text)


def locale_mapped_escapes(info: RarMemberInfo) -> bool:
    """Whether ``info``'s name was mapped (:func:`restore_locale_mapped`) from bytes that
    are not UTF-8, so that it holds a surrogate escape. A RAR 1.5-4 name is UTF-16 and
    can store lone surrogates of its own, which are not escapes."""
    stored = info.rar3_unicode_name
    if stored is None:
        mark = _LOCALE_MAP_MARK.encode()
        if info.orig_filename is None or mark not in info.orig_filename:
            return False
        return _count_escapes(info.filename) > 0
    if _LOCALE_MAP_MARK not in stored:
        return False
    return _count_escapes(info.filename) > _count_escapes(stored)


def _count_escapes(text: str) -> int:
    return sum("\udc80" <= c <= "\udcff" for c in text)


def _mapped_run_text(run: re.Match[str]) -> str:
    raw = bytes(ord(c) - 0xE000 for c in run[0] if c != _LOCALE_MAP_MARK)
    return raw.decode("utf-8", "surrogateescape")


def _rar5_redirect_target(file_redir: tuple[int, int, str]) -> str:
    """The ``link_target`` of a RAR5 redirect record.

    A Windows symlink or junction stores a Windows path, so it is normalized the way a
    ZIP or 7z reparse buffer is (``\\??\\C:\\x`` gives ``C:/x``, ``..\\up`` gives
    ``../up``). Every ``\\`` becomes ``/``, as unrar's ``DosSlashToUnix`` does on
    POSIX. Dropping the ``\\??\\`` prefix is archivey's own step, and extraction then
    refuses a drive or UNC result. Measured on unrar 7.00 on Linux
    (``dev-docs/formats/rar.md``): it refuses the prefixed spellings too, by a
    different route, and it creates a stored, unprefixed ``C:\\abs\\y`` as the
    relative link ``C:/abs/y``, which archivey refuses. It also refuses ``..\\up\\x``,
    which archivey refuses only when the target leaves the destination.

    A hard link names another member, so its ``\\`` becomes ``/`` as in the member's
    own name (``backslash_is_separator=True`` in ``RarReader._to_member``); archivey
    then normalizes the target as a name at registration. A Unix symlink and a file
    copy keep the stored string: in those a backslash can be part of a name.
    """
    redir_type, _flags, target = file_redir
    if redir_type in _RAR5_XREDIR_REPARSE_POINTS:
        return normalize_windows_link_target(target)
    if redir_type == _RAR5_XREDIR_HARD_LINK:
        return target.replace("\\", "/")
    return target


class _MemberList(list[RarMemberInfo]):
    """A member list that keeps the running metadata weight of what it holds.

    Every walk, the QO run and the cross-volume merge build one, and
    :func:`_append_member` adds to its weight, so each list is held to
    ``max_metadata_bytes`` the way its length is held to ``max_members``.
    """

    __slots__ = ("metadata_bytes",)

    def __init__(self) -> None:
        super().__init__()
        self.metadata_bytes = 0


def comment_metadata_bytes(comment: str | _Rar3Comment | None) -> int:
    """A comment's weight before it is decoded.

    A compressed RAR 1.5-4 comment counts the larger of its declared size and its
    packed bytes. The declared size bounds the decode (``decompress_rar3_blob``
    discards output of any other length); the packed bytes are what the listing
    holds until then, and a header can declare a 1-byte text over 256 KiB of them.
    """
    if isinstance(comment, _Rar3Comment):
        return max(comment.unpacked_size, len(comment.packed))
    return text_bytes(comment)


def header_metadata_bytes(member: RarMemberInfo) -> int:
    """What the header gave ``member`` that the listing keeps, by the weights
    registration uses (``listing_limits``), applied to the stored values.

    The name counts twice, as ``name`` and ``raw_name`` do. It is the stored name:
    registration weighs the normalized one, which can be shorter (``a/./b`` lists as
    ``a/b``), so a name normalization shortens weighs a little more here. A RAR5 name
    has no stored bytes of its own, and its length stands for its UTF-8 bytes, which
    are at least that many. The owner's user and group names (RAR5 owner record,
    RAR 1.5-4 ``UOW`` header) count as ``uname`` and ``gname`` do. The comment
    counts per :func:`comment_metadata_bytes`.
    """
    filename = member.filename
    raw = member.orig_filename
    total = text_bytes(filename) + (len(raw) if raw is not None else len(filename))
    if member.file_redir is not None:
        total += text_bytes(_rar5_redirect_target(member.file_redir))
    if member.owner is not None:
        total += text_bytes(member.owner.uname) + text_bytes(member.owner.gname)
    return total + comment_metadata_bytes(member.comment)


def _append_member(
    members: _MemberList,
    member: RarMemberInfo,
    *,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> None:
    # ``None`` is ListingLimits.UNLIMITED: no count bound. RAR walks sequentially
    # and has no header-size analogue, so UNLIMITED can allocate until OOM.
    # Refuse the member that would make len == max_members + 1 — same bound as
    # ListingLimitTracker._check_members (count > max_members after increment).
    if max_members is not None and len(members) >= max_members:
        raise ResourceLimitError(
            f"Listing limit reached: max_members={max_members} "
            f"(registered {len(members) + 1} members)"
        )
    # The names a header walk keeps are held to the metadata budget here, as they
    # arrive, not only when the members are registered after the whole walk: a
    # volume's headers have no size bound of their own (RAR5 caps one header at
    # 2 MiB, RAR 1.5-4 a name at 64 KiB), so ``max_members`` long names would
    # otherwise all be in memory first. A split member's later parts merge into
    # the first and are not weighed again. Under ``None`` nothing reads the total.
    if max_metadata_bytes is not None:
        _charge_metadata(
            members,
            header_metadata_bytes(member),
            max_metadata_bytes,
            count=len(members) + 1,
        )
    members.append(member)


def _charge_metadata(
    members: _MemberList, nbytes: int, max_metadata_bytes: int, *, count: int
) -> None:
    """Add ``nbytes`` to ``members``' running weight, refusing past the budget.

    The message is built only on refusal: this runs once per member of the walk.
    """
    total = members.metadata_bytes + nbytes
    if total > max_metadata_bytes:
        # Unstamped: the header walk refuses at open, where nothing that recovers
        # from a reader's own refusal runs, as its ``max_members`` refusal is.
        raise metadata_limit_error(
            max_metadata_bytes,
            f"RAR headers of {count} members hold {total} bytes",
            owner=None,
        )
    members.metadata_bytes = total


@dataclass(frozen=True, slots=True)
class RarParseOptions:
    """What a parse takes from the reader and passes down unchanged: the same for
    every volume of a set and for both header walks.

    ``max_members`` and ``max_metadata_bytes`` are the reader's ``ListingLimits``
    (``None`` is ``ListingLimits.UNLIMITED``). RAR has no header-size analogue, so
    with both lifted a walk can go on until memory is exhausted.

    ``kdf_cache`` holds the header-key derivations. ``RarReader`` passes its own, so a
    member's PswCheck reuses the header's. Each volume of a header-encrypted set
    carries its own encryption record, normally with the same salt, so the volumes
    share the cache too.

    ``name_fallback`` holds the caller's ``fallback_encoding``, for RAR 1.5-4 names
    stored as 8-bit bytes that are not valid UTF-8 (``_decode_rar3_8bit_name``). RAR5
    names are UTF-8.

    ``salvage`` is the reader's salvage state when it was opened in salvage mode:
    where the walk stops on damage it searches on for the next header
    (:class:`_RarSalvage`). ``None``, or a state that does not salvage, reads as the
    default.
    """

    max_members: int | None = _DEFAULT_MAX_MEMBERS
    max_metadata_bytes: int | None = _DEFAULT_MAX_METADATA_BYTES
    kdf_cache: RarKdfCache = field(default_factory=RarKdfCache)
    excluded: LibrariesOff = NO_EXCLUSIONS
    name_fallback: NameFallback = NO_NAME_FALLBACK
    salvage: SalvageState | None = None

    def salvage_for(self, volume: int | None) -> _RarSalvage | None:
        """The search for one volume (:class:`_RarSalvage`), or ``None`` when the
        reader does not salvage."""
        if self.salvage is None or not self.salvage.enabled:
            return None
        return _RarSalvage(self.salvage, volume)


class _RarSalvage:
    """Salvage mode's search over one volume (``ArchiveyConfig(salvage=...)``).

    The walks call :meth:`search` where they stop on damage. ``volume`` is the
    volume's 0-based position in a set, or ``None`` for an archive in one file: each
    volume is its own layer for the shared driver
    (:func:`~archivey.internal.salvage.search_forward`), so no byte of a volume is
    searched twice, and the diagnostics name the volume. The bytes one search read
    past its header are kept for the next (``SearchLookahead``), so a volume with
    damage every few bytes is not read again for each search.
    """

    def __init__(self, state: SalvageState, volume: int | None) -> None:
        from archivey.internal.salvage import SearchLookahead

        self.state = state
        self.volume = volume
        self._source: BinaryIO | None = None
        self.end = 0
        self._lookahead = SearchLookahead()

    def bind(self, source: BinaryIO) -> None:
        """Search ``source``, the volume the walk reads."""
        if self._source is source:
            return
        from archivey.internal.salvage import SearchLookahead

        self._source = source
        self._lookahead = SearchLookahead()
        here = source.tell()
        self.end = source.seek(0, 2)
        source.seek(here)

    @property
    def limit_reached(self) -> bool:
        return self.state.limit_reached

    def where(self, offset: int) -> str:
        """An offset as a message names it, with its volume in a set."""
        if self.volume is None:
            return f"byte {offset}"
        return f"byte {offset} of volume {self.volume + 1}"

    def read_at(self, offset: int, size: int) -> bytes:
        source = self._source
        assert source is not None
        source.seek(offset)
        return read_exact(source, size)

    def search(
        self,
        search: HeaderSearch,
        start: int,
        *,
        accept: Callable[[int], bool] | None = None,
    ) -> int | None:
        """The next header at or after ``start`` that passes, or ``None`` when none
        does before the volume's end (or the search budget ran out). The source's
        position is not kept: the walk seeks where it reads next."""
        # Imported here: the driver's module imports nothing of RAR, and this keeps
        # the default walk from loading it.
        from archivey.internal.salvage import WINDOW_SIZE, SearchPlace, search_forward

        if self.state.limit_reached or start >= self.end:
            return None
        result = search_forward(
            self.state,
            self.read_at,
            search,
            start=start,
            end=self.end,
            place=SearchPlace(volume_index=self.volume),
            # A window at least twice the overlap, so a window's search moves the
            # position on by more than the overlap it reads again.
            window_size=max(WINDOW_SIZE, 2 * search.max_header_size),
            accept=accept,
            lookahead=self._lookahead,
        )
        return result.found


def _lost_start_text(salvage: _RarSalvage, start: int, first: int) -> str:
    """What was lost before ``first``, the first header a lost start's search found
    from ``start``: the ``after_lost`` of the first member listed."""
    if first > start:
        return f"the bytes before {salvage.where(first)}"
    return f"the archive's lost start, before {salvage.where(first)}"


def _salvaged_damage(exc: CorruptionError, start: int) -> str:
    """The ``RarArchive.damaged`` text for a member header that failed its CRC and
    stopped the walk, in salvage mode: the members after it come from the search."""
    return (
        f"{exc}; the header starts at byte {start}, and the members listed after it "
        "were found by salvage's header search"
    )


def _mark_next_volume(part: RarArchive, number: int, *, after_damage: bool) -> None:
    """Flag the members of volume ``number``, which only salvage walks: salvage
    listed members of a volume before it, and ``after_damage`` when that volume's
    walk ended in damage. Each member the normal walk read keeps its offset in the
    volume; one the volume's own search found keeps that record."""
    for member in part.members:
        if member.found is None:
            member.found = RarFound(
                "next_volume", member.header_offset, confirmed=True, searched=False
            )
    if after_damage and part.members and part.members[0].after_lost is None:
        part.members[
            0
        ].after_lost = (
            f"the end of the volume before volume {number}, whose walk ended in damage"
        )


def _flags_without_main(archive: RarArchive, first_volume: RarArchive | None) -> None:
    """The archive flags of a volume whose main header was lost (salvage mode).

    A later volume of a set takes them from the volumes before it, the solid flag
    from its own members too when the first volume lost its MAIN. Without one, the
    members' own flags say what they can: solid when a member's own solid flag is
    set, a volume of a set when a member's data continues from or into another.
    Nothing says the archive has a comment or a quick-open table.
    """
    members = archive.members
    if first_volume is not None:
        # The set's own MAIN decides; when the first volume lost its MAIN too, the
        # members of each volume say what they can.
        archive.is_solid = first_volume.is_solid or (
            first_volume.main_lost and any(member.file_solid for member in members)
        )
        archive.is_volume = True
        archive.old_volume_naming = first_volume.old_volume_naming
    else:
        archive.is_solid = any(member.file_solid for member in members)
        archive.is_volume = archive.is_volume or any(
            member.split_before or member.split_after for member in members
        )
    if not archive.is_solid:
        # The walk marked the members after a found one as if the archive were
        # solid, since nothing said it yet: no solid state runs between them.
        for member in members:
            member.after_damaged_header = None


def _find_sfx_header(source: BinaryIO, start: int) -> tuple[int, int]:
    """Return ``(version, offset_from_start)`` for RAR4 (version 4) or RAR5.

    Scanning both ids rather than their shared ``Rar!\x1a\x07`` prefix lets the shared
    scanner resolve the version by which id matched first, so a stub containing the bare
    prefix (without a valid version byte) no longer needs a rescan loop here. A
    candidate that fails
    :func:`~archivey.internal.backends.rar.detect.validate_rar_main_header` is skipped
    while a later ``VALID`` hit is sought; if none validate, the first identified
    candidate is used so a damaged payload still reaches the parser.

    Raises ``TruncatedError`` when the source ends before a whole signature, every
    byte of it matching (:func:`~archivey.internal.sfx.is_cut_signature`), and
    ``CorruptionError`` when no signature is found.
    """
    source.seek(start)
    # Fast path: magic at current position.
    head = read_exact(source, len(RAR5_ID))
    if head.startswith(RAR5_ID):
        return 5, 0
    if head.startswith(RAR_ID):
        return 4, 0
    # A source that ends inside the signature it starts with was cut short, not a
    # stub to scan past.
    if is_cut_signature(head, (RAR5_ID, RAR_ID)):
        raise cut_signature_error("RAR", len(head))

    source.seek(start)
    # Imported here: rar.detect imports this module for the ids / CRC helpers.
    from archivey.internal.backends.rar.detect import validate_rar_main_header

    scan = scan_for_magic(
        source,
        (RAR5_ID, RAR_ID),
        limit=SFX_MAX,
        validator=validate_rar_main_header,
        first_at=overlay_start_of(source),
    )
    if scan.hit is not None:
        return (5 if scan.hit.needle == RAR5_ID else 4), scan.hit.candidate_origin

    raise CorruptionError(
        "Not a RAR archive: " + describe_scan_miss(scan, limit=SFX_MAX)
    )


def _crc32(data: bytes | memoryview) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _require_exact(stream: BinaryIO, n: int, what: str) -> bytes:
    if n < 0 or n > _MAX_SEEK:
        raise CorruptionError(f"Invalid {what} length: {n}")
    try:
        data = read_exact(stream, n)
    except OverflowError as exc:
        raise CorruptionError(f"Invalid {what} length: {n}") from exc
    if len(data) != n:
        raise CorruptionError(f"Unexpected EOF while reading {what}")
    return data


def _read_comment(
    stream: BinaryIO, n: int, what: str, max_metadata_bytes: int | None
) -> bytes:
    """A comment's ``n`` packed bytes, refused before the read when ``n`` alone is
    over ``max_metadata_bytes``.

    The walks call it only for a span inside the file (:func:`_span_in_file`), so a cut
    comment is reported as a cut and the read gets every byte it asks for. A stored
    comment has no size cap of its own, and its packed bytes are what the read holds, so
    they are weighed here, before the cost is paid (DR-9). The later total weighs the
    comment too: for a member's comment, the ``_charge_metadata`` call in
    :func:`_parse_rar3`'s ``file_solid`` arm, which charges it to the member it attaches
    to; for the archive comment, ``RarReader._check_header_metadata_budget``. This check
    weighs the packed bytes and that total weighs the decoded text
    (:func:`comment_metadata_bytes`), so this one is stricter wherever the text is
    smaller than its packed bytes: a UTF-16LE comment, about half as many characters as
    it packs, and one whose text stops at a NUL. Those bytes are held all the same, as a
    compressed comment's packed bytes are weighed.
    """
    if max_metadata_bytes is not None and n > max_metadata_bytes:
        # Unstamped, as the header walk's refusals are (_charge_metadata).
        raise metadata_limit_error(
            max_metadata_bytes, f"a RAR comment packs {n} bytes", owner=None
        )
    return _require_exact(stream, n, what)


def _comment_digest_matches(
    member: RarMemberInfo, data: bytes, hash_key: bytes | None = None
) -> bool:
    """Whether a comment's bytes match the digest its service header has, if it has
    one. ``hash_key``: a RAR5 digest is tweaked with it (``ConvertHashToMAC``)."""
    if member.crc32 is not None:
        crc = zlib.crc32(data)
        if hash_key is not None:
            crc = convert_crc_to_mac(crc, hash_key)
        return crc == member.crc32
    if member.blake2sp_hash is not None:
        digest = blake2sp(data)
        if hash_key is not None:
            digest = convert_blake2sp_to_mac(digest, hash_key)
        return digest == member.blake2sp_hash
    return True


def _packed_span_end(data_offset: int, add_size: int) -> int:
    """First byte after a packed-data region, or CorruptionError on a hostile span."""
    if data_offset < 0 or add_size < 0:
        raise CorruptionError(
            f"Invalid RAR packed-data span: offset={data_offset}, size={add_size}"
        )
    if add_size > _MAX_SEEK - data_offset:
        raise CorruptionError(
            f"RAR packed size {add_size} at offset {data_offset} exceeds the seekable range"
        )
    return data_offset + add_size


def _seek_to(source: BinaryIO, pos: int) -> None:
    if pos < 0 or pos > _MAX_SEEK:
        raise CorruptionError(f"Invalid RAR seek offset: {pos}")
    try:
        source.seek(pos)
    except (OverflowError, OSError) as exc:
        raise CorruptionError(f"RAR packed-data seek failed at offset {pos}") from exc


def _scan_after_end_block(source: BinaryIO, end: int) -> TrailingData | None:
    """The first non-zero byte after an end block at ``end``, if any.

    ``end`` is where the block's bytes stop in the volume: past any data area it
    declares, as every other block ends, and past its AES padding when headers are
    encrypted, as the walk's ``data_offset`` is a ciphertext offset. The read position
    is left at ``end``. See ``RarArchive.trailing_data_volumes``.
    """
    _seek_to(source, end)
    try:
        found = first_nonzero_offset(source)
    finally:
        source.seek(end)
    return None if found is None else TrailingData(end, found)


def _only_zeros_after(source: BinaryIO, pos: int) -> bool:
    """Whether nothing but zero padding follows ``pos``; the read position is kept.

    The same test an intact end block's tail gets, with the same 1 MiB bound, so a
    damaged end block on a volume ``rar`` padded with zeros is still recognised as one.
    """
    here = source.tell()
    try:
        return _scan_after_end_block(source, pos) is None
    finally:
        source.seek(here)


def _data_past_end(source: BinaryIO) -> str | None:
    """Why the walk reached end of file inside a block's packed data, or ``None``.

    Called where the walk found no further header. A clean end sits exactly at the
    end of the file; a skip over packed data that the file does not hold leaves the
    position past it, and the read there is empty as well.
    """
    pos = source.tell()
    end = source.seek(0, io.SEEK_END)
    source.seek(pos)
    if pos <= end:
        return None
    return (
        f"RAR archive is truncated: the last block's packed data ends at byte {pos}, "
        f"past the end of the file ({end} bytes)"
    )


def _span_in_file(source: BinaryIO, data_offset: int, size: int) -> bool:
    """Whether the ``size`` bytes at ``data_offset`` all lie inside the file.

    The read position is kept. A comment whose data runs past the end is not read:
    the walk skips its span as it skips any packed data, and the next header read
    finds the cut (:func:`_data_past_end`), so the members before it still list.
    """
    end = _packed_span_end(data_offset, size)
    here = source.tell()
    file_end = source.seek(0, io.SEEK_END)
    source.seek(here)
    return end <= file_end


def _encrypted_header_cut(start: int) -> str:
    """Why the walk stopped at an encrypted header that the file holds only part of.

    Each encrypted header is a salt (RAR3) or IV (RAR5) and then whole 16-byte
    ciphertext blocks, so a file that ends anywhere after its first byte and before
    its last cannot be a clean end: the writer never stops part-way.
    """
    return f"RAR archive is truncated: {_ends_inside_encrypted_header(start)}"


# Set on a raised error whose message gives a byte offset within one volume, so that
# ``parse_rar_volumes`` can name the volume, as it does for the returned strings.
_OFFSET_IN_VOLUME = "_archivey_rar_offset_in_volume"


def _ends_inside_encrypted_header(start: int) -> str:
    """The clause that places a cut in an encrypted header, shared by the proven cut
    and the unproven wrong-password message so the two say it the same way."""
    return f"the file ends inside the encrypted header that starts at byte {start}"


class _RarHeaderCrcError(CorruptionError):
    """A header failed its CRC; private signal for the walk.

    With plain headers or a proven password, the walks catch it by this type after
    the main header. They follow the damaged header's sizes when the headers after
    it confirm them (``_follow_damage`` of the RAR5 and the RAR 1.5-4 walk),
    and otherwise list the members before the damaged header
    (``RarArchive.damaged``). Any other :class:`CorruptionError` raised in the same
    place, except :class:`_RarHeaderSizeError`, still fails the open, and so does this
    one in the main header.
    """

    #: The RAR5 header as its damaged bytes read, when its type, flags and sizes
    #: parse; ``None`` otherwise. Set by :func:`_read_rar5_block`.
    damaged_block: _Rar5Block | None = None


#: How many damaged headers in a row the walk follows by their sizes. The header
#: after the last one must pass its CRC, which vouches for every position before it;
#: the cap bounds the work per damaged region and keeps an archive of nothing but
#: damaged headers from being followed to its end on one CRC (``salvage-step-1``).
_MAX_DAMAGED_HEADER_CHAIN = 8


def _damaged_header(exc: CorruptionError, start: int) -> str:
    """The ``RarArchive.damaged`` text for a member header that failed its CRC and
    stopped the walk."""
    return (
        f"{exc}; the header starts at byte {start}, "
        "and no later member of that volume is listed"
    )


def _followed_damaged_header(exc: CorruptionError, start: int) -> str:
    """The ``RarArchive.damaged`` text for a member header that failed its CRC and
    that the walk went past by its sizes, confirmed by the headers after it."""
    return (
        f"{exc}; the header starts at byte {start}, and the members after it are "
        "listed from where its sizes point, which the next header confirmed"
    )


# How many damages ``RarArchive.damaged`` names before it only counts the rest, so a
# crafted archive of thousands of damaged headers cannot grow the error with its size.
_NAMED_DAMAGES = 4


_MORE_DAMAGES = re.compile(
    r"; and ([0-9]+) more damaged headers? (?:was|were) "
    r"(followed|followed or searched past)\Z"
)


_SEARCHED_PAST = "found by salvage's header search"
"""In a ``damaged`` text from :func:`_salvaged_damage`: the walk stopped there and
salvage searched on, so an overflow count names both kinds."""


def _add_damage(current: str | None, text: str) -> str:
    """``RarArchive.damaged`` with ``text`` added: the first damage leads, a later one,
    past a followed header, is named after it, and past :data:`_NAMED_DAMAGES` of them
    the rest are only counted. Once salvage searched past a header in it, the count
    says the headers were followed or searched past: in salvage mode a stop is
    counted with the followed headers."""
    if current is None:
        return text
    more = _MORE_DAMAGES.search(current)
    searched = _SEARCHED_PAST in text or _SEARCHED_PAST in current
    verb = "followed or searched past" if searched else "followed"
    if more is not None:
        count = int(more.group(1)) + 1
        if more.group(2) != "followed":
            verb = more.group(2)
        return (
            f"{current[: more.start()]}; and {count} more damaged headers were {verb}"
        )
    if current.count("; also ") + 1 >= _NAMED_DAMAGES:
        return f"{current}; and 1 more damaged header was {verb}"
    return f"{current}; also {text}"


def _solid_damage_after(
    current: Literal["member", "service", "unconfirmed"] | None,
    service: bool,
    data_size: int,
) -> Literal["member", "service", "unconfirmed"] | None:
    """``RarMemberInfo.after_damaged_header`` for the members after a damaged header
    the walk followed in a solid archive. A SERVICE header with data is the worse
    case and stays: ``unrar`` skips its data, so the solid state after it is wrong."""
    if current == "unconfirmed":
        return current
    if current == "service" or (service and data_size):
        return "service"
    return current if service else "member"


def _unreadable_encryption(member: RarMemberInfo) -> str:
    """The ``RarArchive.damaged`` text for a member whose encryption record cannot be
    read."""
    return (
        f"The encryption record of RAR member {quoted(member.filename)} cannot be "
        f"read; its header starts at byte {member.header_offset}"
    )


class _RarEndBlockCrcError(CorruptionError):
    """A RAR5 header shaped as an end block failed its CRC; private signal for the walk.

    :func:`_read_rar5_block` raises this in place of the generic CRC error when the
    header's type reads as the end block and its shape is an end block's (see
    :func:`_rar5_end_block_shaped`). The walk keeps the members before it only if
    nothing but zeros follows ``data_offset``, as far as the 1 MiB trailing scan
    looks (:func:`_only_zeros_after`), and the header password is proven or headers
    are plain. Behind an unproven header password the walk's earlier check raises
    the wrong-password :class:`EncryptionError` instead. With a proven key or plain
    headers, a non-zero byte within that scan is handled as ``generic``, the error
    a header of any other type would have raised. The end-of-archive flags are not
    used.
    """

    def __init__(self, header_offset: int, data_offset: int) -> None:
        super().__init__(
            f"RAR5 end-of-archive header CRC mismatch at offset {header_offset}"
        )
        self.data_offset = data_offset
        self.generic = _RarHeaderCrcError(
            f"RAR5 header CRC mismatch at offset {header_offset}"
        )


class _RarHeaderCutError(TruncatedError):
    """The file ended before the bytes a header declares; private signal for the walk.

    The RAR3 and RAR5 header readers raise this, and only this, at their "file ended
    early" points. The plain walks catch it by this type and list the members before
    the header, so any other :class:`TruncatedError` raised inside the same ``try``
    still fails the open. Callers catching ``TruncatedError`` are unaffected.
    """


class _RarHeaderSizeError(CorruptionError):
    """A header's declared size cannot be one; private signal for the walk.

    The size is read before the CRC that covers it can be, so this is a damaged header
    as :class:`_RarHeaderCrcError` is. No size says where the next header is, so the
    walk lists the members before it and stops.
    """


_PRIVATE_WALK_ERRORS = (
    _RarHeaderCrcError,
    _RarEndBlockCrcError,
    _RarHeaderCutError,
    _RarHeaderSizeError,
)


def _public_walk_error(exc: CorruptionError) -> CorruptionError:
    """The public exception for a private walk signal that the walk re-raised.

    The private types are for the walks to catch by type. One that escapes them (a
    damaged main header, say) leaves the parser as its public base class, so callers
    and ``type(exc).__name__`` never see a private name (DR-13). The traceback of the
    original raise is kept.
    """
    public = TruncatedError if isinstance(exc, TruncatedError) else CorruptionError
    return public(exc.raw_message).with_traceback(exc.__traceback__)


def _plain_header_cut(start: int) -> str:
    """Why the walk stopped at a plain header that the file holds only part of.

    The header readers raise :class:`_RarHeaderCutError` only when the file ends
    before the bytes the header declares; a declared size that is invalid stays a
    :class:`CorruptionError`. The first byte was present, so this is not a clean end.
    """
    return (
        f"RAR archive is truncated: the file ends inside the header that starts at "
        f"byte {start}"
    )


def _no_header(source: BinaryIO, start: int, *, encrypted_cut: bool) -> str | None:
    """Why the walk found no header at ``start``, or ``None`` for a clean end.

    ``encrypted_cut``: part of a salt/IV, or a whole one with no ciphertext behind it,
    was read. That is a cut, and needs no password to tell.
    """
    if encrypted_cut:
        return _encrypted_header_cut(start)
    return _data_past_end(source)


def _header_failure(
    exc: CorruptionError,
    header_fd: _Readable,
    start: int,
    *,
    proven: bool,
    version: str,
) -> str | None:
    """Classify a header read that failed; ``None`` means re-raise ``exc``.

    Neither format has a verifier for every header: a wrong key decrypts a garbage
    header that fails its size or CRC checks, so in an encrypted header that is an
    :class:`EncryptionError` and password candidates keep iterating. Once the key is
    proven (a matching CRC16 in RAR3, a check value in RAR5), a failure there is
    damage, and one that ran out of ciphertext is a cut. Unproven, a garbage size
    reads to the end of the file as well, so that stays a wrong password; when the
    read did run out, the message also names a cut or a damaged header, because
    with the right password one of those is the cause (damage can garble the size
    just as a wrong key does) and nothing here can tell them apart. A plain
    header the file holds only part of is a cut: unrar lists the members before it
    and reports an unexpected end of archive.

    :raises EncryptionError: (from :func:`wrong_password_error`) for a failure in an
        encrypted header while the password is unproven.
    """
    if isinstance(header_fd, _HeaderDecryptStream):
        if not proven:
            message = f"Failed to decrypt {version} headers (wrong password?)"
            if header_fd.hit_eof:
                # A wrong key's garbage size runs to the end of a small archive as
                # well, so the cut is the second reading, not the first; a damaged
                # header garbles the size the same way, so it is named too.
                message += (
                    "; if the password is right, "
                    f"{_ends_inside_encrypted_header(start)}, "
                    "or that header is damaged"
                )
                error = wrong_password_error(message)
                # The offset is within this volume; ``parse_rar_volumes`` names it.
                setattr(error, _OFFSET_IN_VOLUME, True)
                raise error from exc
            raise wrong_password_error(message) from exc
        if header_fd.hit_eof:
            return _encrypted_header_cut(start)
    elif isinstance(exc, _RarHeaderCutError):
        return _plain_header_cut(start)
    return None


def _seek_after_packed(source: BinaryIO, data_offset: int, add_size: int) -> None:
    """Skip past a packed-data region, translating hostile sizes to CorruptionError."""
    _seek_to(source, _packed_span_end(data_offset, add_size))


def _load_byte(buf: bytes | bytearray | memoryview, pos: int) -> tuple[int, int]:
    if pos >= len(buf):
        raise CorruptionError("Unexpected EOF while reading byte")
    return buf[pos], pos + 1


def _load_le32(buf: bytes | bytearray | memoryview, pos: int) -> tuple[int, int]:
    end = pos + 4
    if end > len(buf):
        raise CorruptionError("Unexpected EOF while reading le32")
    return _S_LONG.unpack_from(buf, pos)[0], end


def _load_bytes(
    buf: bytes | bytearray | memoryview, num: int, pos: int
) -> tuple[bytes, int]:
    end = pos + num
    if end > len(buf):
        raise CorruptionError("Unexpected EOF while reading bytes")
    return bytes(buf[pos:end]), end


def _add_skipped_uow(
    member: RarMemberInfo, records: tuple[tuple[str, int | None, str], ...]
) -> None:
    """Record a dropped RAR 1.5-4 ``UOW`` header on the file it follows.

    Kept only while the member has no owner, so the report ("listed without one")
    is true whenever it is there: a writer puts one ``UOW`` after a file, and with
    several, ``unrar`` applies the owner of any that names one. A stack of headers
    with no owner retains one entry.
    """
    if (
        records
        and member.owner is None
        and not any(r[0] == RAR3_UOW_NAME for r in member.skipped_header_records)
    ):
        member.skipped_header_records += records[:1]


def _set_uow_owner(member: RarMemberInfo, owner: RarOwner) -> None:
    """Give ``member`` the owner a ``UOW`` header names, dropping any report of an
    earlier ``UOW`` header that named none (see :func:`_add_skipped_uow`)."""
    member.owner = owner
    if member.skipped_header_records:
        member.skipped_header_records = tuple(
            r for r in member.skipped_header_records if r[0] != RAR3_UOW_NAME
        )


def _settle_unknown_stored_size(member: RarMemberInfo) -> None:
    """Size a stored member whose header leaves the size unknown by its packed bytes.

    Only for the whole member: a member in one part, or a merged one whose last part
    is in. A part before the last would give the size so far, and an unmerged
    continuation (``split_before``) only its own share. Only for plaintext, which
    packs exactly its own bytes; ciphertext is padded to the AES block, and a member
    whose encryption is unknown may be ciphertext. Not for a hard link or a file
    copy: it packs no bytes of its own, so its packed size says nothing of the
    file's. Any other member keeps the flag, and the reader lists it with no size
    (``rar.reader._size_left_unknown``); no known writer leaves one unresolved on
    the last part.
    """
    if (
        member.size_unknown
        and member.is_stored
        and not member.is_hardlink_or_copy
        and not member.split_after
        and not member.split_before
        and not member.is_encrypted
        and not member.encryption_unknown
    ):
        member.file_size = member.compress_size
        member.size_unknown = False


def _merge_split_member(
    old: RarMemberInfo, new: RarMemberInfo, *, check_name: bool = True
) -> None:
    """Collapse a SPLIT_AFTER continuation into the first part (rarfile-style).

    A genuine continuation repeats the same file name and follows a part that was itself
    marked SPLIT_AFTER. Reject a continuation that names a different file or follows a
    non-split member, so a crafted split_before flag cannot silently fold an unrelated
    member's size/CRC into the previous one (and hide it from the listing).
    ``check_name=False``: a damaged header is involved and
    :func:`_damaged_split_continues` already decided; the name and flags are not
    compared, and the member keeps ``old``'s name.
    """
    if check_name and (not old.split_after or old.filename != new.filename):
        raise CorruptionError(
            "Mismatched RAR split continuation: "
            f"{quoted(new.filename)} does not continue {quoted(old.filename)}"
        )
    # A volume holds at most one part of a member: a continuation is the first file
    # header of the next volume. A walk merges within one volume only when the volume
    # repeats a continuation, and every repeat would add a retained part (and later a
    # view) that ``max_members`` does not count: 200 000 one-byte parts in a 6.8 MB
    # archive held 26 MB after open and peaked at 153 MB on the read. Refused, so
    # the parts of a member stay bounded by the volumes the caller passed.
    # ``old.volume_index`` stays the volume the member started in: a merge inside
    # one volume's walk compares two members of that volume, and every merge across
    # volumes compares against an earlier one, so ``==`` is the whole test.
    if new.volume_index == old.volume_index:
        raise CorruptionError(
            f"RAR split continuation of {quoted(new.filename)} is in the same "
            "volume as the part it continues"
        )
    if not old.data_parts:
        old.data_parts.append((old.data_offset, old.compress_size))
    old.data_parts.append((new.data_offset, new.compress_size))
    old.last_part_header = (new.volume_index, new.header_offset, new.header_size)
    old.compress_size += new.compress_size
    if new.crc32 is not None:
        old.crc32 = new.crc32
    if new.blake2sp_hash is not None:
        old.blake2sp_hash = new.blake2sp_hash
    # The digests above are the last part's, and so is the record that says how to
    # check them: RAR5 sets the tweaked-checksum flag (``ConvertHashToMAC``) only on
    # the part that carries the whole file's digest, under that part's salt.
    if new.file_encryption is not None:
        old.file_encryption = new.file_encryption
    # RAR 1.5-4 writes a member's UOW header after its last part.
    if new.owner is not None:
        _set_uow_owner(old, new.owner)
    _add_skipped_uow(
        old, tuple(r for r in new.skipped_header_records if r[0] == RAR3_UOW_NAME)
    )
    old.split_after = new.split_after
    old.spanned_volumes = True
    old.packed_cut = old.packed_cut or new.packed_cut
    old.encryption_damaged = old.encryption_damaged or new.encryption_damaged
    # One damaged part makes the member's header damaged: its digest, or the split
    # that joins it, rests on a header no CRC checked.
    if old.damaged_header is None:
        old.damaged_header = new.damaged_header
    if old.size_unknown and not new.size_unknown:
        # The part that knows the size is the last one ``rar -v -si`` writes.
        old.file_size = new.file_size
        old.size_unknown = False
    _settle_unknown_stored_size(old)


def _emit_file_member(
    members: _MemberList,
    member: RarMemberInfo,
    *,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> bool:
    """Merge a ``split_before`` FILE into the previous member, else append it.

    Both header walks, the QO run and the cross-volume merge use this one rule. A
    continuation is appended only when ``members`` is empty: in a header walk that is
    the first member of a volume, which :func:`_parse_rar_volume` refuses on volume 1
    when its header is intact. A header that failed its CRC does not decide the merge
    alone (:func:`_damaged_split_continues`). Returns ``split_after``.
    """
    if members and (
        members[-1].damaged_header is not None or member.damaged_header is not None
    ):
        old = members[-1]
        if _damaged_split_continues(old, member):
            _merge_split_member(old, member, check_name=False)
            return member.split_after
        # Not a continuation, so a damaged header's split flag that says otherwise
        # is wrong: ``old`` is not continued here, and ``member`` continues nothing.
        # An intact header's SPLIT_BEFORE stays, and the merge below refuses it as
        # it refuses it between two intact headers.
        if old.damaged_header is not None:
            old.split_after = False
        if member.damaged_header is not None:
            member.split_before = False
    if member.split_before and members:
        _merge_split_member(members[-1], member)
    else:
        _append_member(
            members,
            member,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
        )
    return member.split_after


def _emit_walked_member(
    members: _MemberList,
    member: RarMemberInfo,
    *,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> bool:
    """:func:`_emit_file_member` for a member a header walk read, and for the first
    member of a later volume. One that comes after bytes salvage lost
    (``after_lost``) is never merged into the member before them: their data does
    not join. Nor is a member salvage listed unconfirmed merged, or merged into:
    its split flags rest on a header only a CRC16 checked. A damaged header's
    ``split_before`` is then wrong, as in :func:`_emit_file_member`: it continues
    nothing.
    Returns ``split_after``."""
    previous = members[-1] if members else None
    tentative = _unconfirmed(member) or (
        previous is not None and _unconfirmed(previous)
    )
    if member.after_lost is None and not tentative:
        return _emit_file_member(
            members,
            member,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
        )
    if member.damaged_header is not None:
        member.split_before = False
    _append_member(
        members,
        member,
        max_members=max_members,
        max_metadata_bytes=max_metadata_bytes,
    )
    return member.split_after


def _unconfirmed(member: RarMemberInfo) -> bool:
    """Whether salvage listed ``member`` from a header nothing confirms."""
    return member.found is not None and not member.found.confirmed


def _damaged_split_continues(old: RarMemberInfo, new: RarMemberInfo) -> bool:
    """Whether ``new`` continues ``old`` when one of them, or both, was listed from a
    header that failed its CRC.

    The split flags and the name of a damaged header are not checked by anything, and
    one damaged byte can set ``SPLIT_BEFORE`` or change the name. The walk does not
    trust them over what it knows: a continuation is never in the volume of the part
    it continues, and across a volume boundary the flag of the intact header decides.
    The names are not compared, because a damaged name would fail the open. The
    merged member keeps ``damaged_header``, and its data is still checked by the last
    part's digest. When both headers are damaged, both flags must say so.
    """
    if new.volume_index == old.volume_index:
        return False
    if new.damaged_header is None:
        return new.split_before
    if old.damaged_header is None:
        return old.split_after
    return new.split_before and old.split_after


def _settle_damaged_split_after(members: _MemberList, next_volume: bool) -> None:
    """Clear a damaged last member's ``SPLIT_AFTER`` when the volume's intact end
    block says no volume follows: the end block's CRC checks that flag, and nothing
    checks the damaged header's."""
    if members and not next_volume:
        last = members[-1]
        if last.damaged_header is not None and last.split_after:
            last.split_after = False


class _Rar5Block(NamedTuple):
    """One RAR5 block header, read and CRC-checked (:func:`_read_rar5_block`)."""

    block_type: int
    flags: int
    hdata: bytes
    """The whole header, from its CRC field to its last extra record."""
    pos: int
    """Where the type-specific fields start in ``hdata``."""
    header_offset: int
    header_size: int
    data_offset: int
    add_size: int
    """The size of the data area after the header, 0 when it has none."""
    extra_size: int
    """The size of the extra area at the end of the header, 0 when it has none."""
