"""A ZIP entry as the :class:`~archivey.ArchiveMember` archivey lists for it.

Three builders, one for each thing a member can be made from:

- :func:`_plain_member` — a central directory record with nothing unusual about it, as
  nearly every record is, straight from its unpacked fields.
- :meth:`ZipMembers.from_entry` — any other directory entry. Compares field for field
  with the first (``test_zip_plain_entries.py``), and reports what is odd about it.
- :meth:`ZipMembers.from_local` — a local header, for a member no directory entry lists,
  or whose entry has not been read yet (``zip.pipe_reader``).

Each leaves a :class:`_ZipLocator` on the member, which is all that reading its data
needs. Nothing here reads the archive or holds the state of a listing: the readers
(``zip.reader``, ``zip.pipe_reader``) do, and hand in what an entry alone does not say.
"""

from __future__ import annotations

import stat
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from typing import Literal, NamedTuple, cast

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError
from archivey.internal.backends.zip.aes import WinZipAesInfo, parse_winzip_aes_extra
from archivey.internal.backends.zip.extras import (
    _NO_OWNER,
    _NO_UNICODE_PATH,
    _UNICODE_PATH_TAG,
    _ZIP_EXTRA_UNICODE_COMMENT,
    _ZIP_EXTRA_UNICODE_PATH,
    _ZIP_EXTRA_ZIP64,
    ExtraField,
    _dos_modified,
    _rival_unicode_path,
    _unicode_comment_text,
    _unicode_path_name,
    _UnicodePath,
    _unparsed_extra_fields,
    _zip_created,
    _zip_owner,
    _zip_timestamp_field,
    _zip_timestamps,
    _ZipOwner,
    split_extra_fields,
)
from archivey.internal.backends.zip.local_headers import _central_from_local
from archivey.internal.backends.zip.local_walk import LocalEntry
from archivey.internal.backends.zip.methods import (
    _METHOD_DEFLATE,
    _METHOD_STORED,
    _UNKNOWN_COMPRESSION,
    _WINZIP_AES_METHOD,
    _ZIP_COMPRESSION_ALGOS,
    _ZIP_COMPRESSION_TUPLES,
    _ZIP_EMPTY_BODY_SIZES,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
    _ZIP_MASK_UTF8,
)
from archivey.internal.backends.zip.parser import (
    OFFSET_WRAP,
    ZIP64_EXTRA_HEADER,
    CentralEntry,
    CentralFields,
    unused_zip64_values,
    written_by_archive_utility,
)
from archivey.internal.backends.zip.passwords import (
    _is_encrypted_entry,
    _uses_strong_encryption,
)
from archivey.internal.diagnostic_contexts import (
    DigestContext,
    HeaderAmbiguityContext,
    LocalHeaderContext,
    MemberHeaderRecordContext,
    OffsetWrapContext,
    ReaderDisagreementContext,
    SizeWrapContext,
    raw_name_to_base64,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.hashing import crc32_digest
from archivey.internal.link_target_data import settle_empty_reparse_point
from archivey.internal.logs import backends as logger, integrity as integrity_logger
from archivey.internal.member_reports import MemberReports
from archivey.internal.name_encoding import NameFallback
from archivey.internal.naming import (
    emit_member_name_normalized,
    may_need_normalizing,
    normalize_member_name,
)
from archivey.internal.overrides import override
from archivey.internal.timestamps import TimestampIssue
from archivey.internal.unix_mode import special_file_type
from archivey.internal.windows_reparse import FILE_ATTRIBUTE_REPARSE_POINT
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_ALTERNATE_RAW_NAME,
    EXTRA_IS_REPARSE_POINT,
    EXTRA_SIZE_MOD_2_32,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    CreateSystem,
    HashAlgorithm,
    MemberExtra,
    MemberType,
    SpecialFileType,
    ZipExtra,
)

_new_tuple = tuple.__new__

# Decoding of a comment under a set UTF-8 flag its name's bytes do not refute: UTF-8,
# else cp437 (the ZIP appnote default, which maps every byte and therefore never fails).
# An unflagged comment, and one whose name was decoded as unflagged because the bytes
# refute the flag, go through `decode_unflagged_comment`.
_ZIP_ENCODINGS = ("utf-8", "cp437")


def _zip_directory_stores_data(entry: CentralEntry) -> bool:
    """True when a directory entry's body holds something: a declared size, or a
    compressed body larger than an empty one of its method takes (a declared size of
    0 over a real body is the same hidden payload one header field away). A method
    the table does not know reports any body at all."""
    if entry.file_size > 0:
        return True
    return entry.compressed_size > _ZIP_EMPTY_BODY_SIZES.get(entry.method, 0)


# ZIP create-system values whose entries use "\" as a path separator (DOS/Windows
# family). For these, a stored backslash is a separator; for Unix/other entries it is a
# literal filename character (dev-docs/topics/member-model.md §1).
_BACKSLASH_SEPARATOR_SYSTEMS: frozenset[CreateSystem] = frozenset(
    {
        CreateSystem.FAT,
        CreateSystem.OS2_HPFS,
        CreateSystem.WINDOWS_NTFS,
        CreateSystem.VFAT,
    }
)

# ZIP create-system values whose `external_attr` low word is a Win32 DOS attribute word
# (FILE_ATTRIBUTE_*). Deliberately a sibling of _BACKSLASH_SEPARATOR_SYSTEMS rather than
# the same object: the two answer different questions about the same family and are free
# to diverge — a creator could spell paths the DOS way without recording DOS attributes.
_DOS_ATTRIBUTE_SYSTEMS: frozenset[CreateSystem] = frozenset(
    {
        CreateSystem.FAT,
        CreateSystem.OS2_HPFS,
        CreateSystem.WINDOWS_NTFS,
        CreateSystem.VFAT,
    }
)
_CREATE_SYSTEM_BY_VALUE: dict[int, CreateSystem] = {
    member.value: member for member in CreateSystem
}

# APPNOTE 4.4.2.2 gives 10 to Windows NTFS and 11 to MVS, but Info-ZIP's Windows ``zip``
# stamps 11 on NTFS (``FS_NTFS_``), and ``unzip`` reads 11 so.
_CREATE_SYSTEM_BY_VALUE[CreateSystem.MVS.value] = CreateSystem.WINDOWS_NTFS

# _BACKSLASH_SEPARATOR_SYSTEMS by host byte: an enum member hashes in Python, an int
# in C, and the listing asks once per member.
_BACKSLASH_SEPARATOR_HOSTS: frozenset[int] = frozenset(
    host
    for host, system in _CREATE_SYSTEM_BY_VALUE.items()
    if system in _BACKSLASH_SEPARATOR_SYSTEMS
)

#: The code each ``LocalHeaderContext.field`` reports under.
_LOCAL_HEADER_CODES: dict[str, DiagnosticCode] = {
    "name": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "method": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "crc32": DiagnosticCode.MEMBER_LOCAL_CRC_USED,
    "offset": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
    "size": DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS,
}


def _decode_with_fallback(data: bytes) -> str:
    for encoding in _ZIP_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise AssertionError("unreachable: cp437 decodes every byte")


# The types whose entry lists no compression method when it stores no data
# (member-model.md §Data fields). A symlink's data is its target.
_NO_DATA_TYPES = frozenset({MemberType.DIRECTORY, MemberType.OTHER})


class _ZipHashes(Mapping[HashAlgorithm, bytes]):
    """A ZIP stores just one digest. Keep the CRC the locator already holds.

    A listing need not allocate a dictionary and convert each CRC to bytes.
    Snapshot the number, not the mutable locator: a descriptor read later
    replaces the member's mapping and must not change a caller's earlier one.

    It is a ``Mapping``, not a ``dict``. Like ``_ReadOnlyDict``, a copy, a deep
    copy or a pickle round trip gives a plain ``dict``, which names no internal
    class and which the caller owns.
    """

    __slots__ = ("_crc",)

    def __init__(self, crc: int) -> None:
        self._crc = crc

    @override
    def __getitem__(self, key: HashAlgorithm) -> bytes:
        if key == HashAlgorithm.CRC32:
            return crc32_digest(self._crc)
        raise KeyError(key)

    @override
    def __iter__(self) -> Iterator[HashAlgorithm]:
        yield HashAlgorithm.CRC32

    @override
    def __len__(self) -> int:
        return 1

    @override
    def __repr__(self) -> str:
        return repr(dict(self))

    def __copy__(self) -> dict[HashAlgorithm, bytes]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, object]) -> dict[HashAlgorithm, bytes]:
        return dict(self)

    @override
    def __reduce__(
        self,
    ) -> tuple[type[dict[HashAlgorithm, bytes]], tuple[dict[HashAlgorithm, bytes]]]:
        return dict, (dict(self),)


@dataclass(slots=True)
class _ZipLocator:
    """What a listed member keeps for reading its data, as ``member._raw``.

    Not the ``CentralEntry``: its extra field and comment would stay alive for every
    member, for data that is read only while listing. Read-only by convention, not
    ``frozen``, for the construction cost (as ``CentralEntry``). Built positionally by
    ``ZipMembers.from_entry``, for the same cost; test_hot_path_constructors pins this
    field order.
    """

    #: Position in the central directory, or past it for a member a walk over the
    #: local headers found past damage (``_PastDamage.offsets``). Not
    #: the member's id, which counts in data order (``ZipReader._iter_members``). Keys
    #: the overlap guard, which tells same-offset entries apart by it, and decides which
    #: of two copies of a name is current.
    index: int
    #: Absolute position of the local header.
    header_offset: int
    compressed_size: int
    file_size: int
    crc: int
    flags: int
    method: int
    #: The DOS time word: its high byte is the ZipCrypto check byte under bit 3.
    dos_time: int
    #: The central directory's name bytes. ``ZipReader._checked_local_header``
    #: compares the local header's with them and reports a difference.
    name: bytes
    #: The WinZip AES record (strength, real method) for method 99; ``None`` when
    #: absent or malformed.
    aes: WinZipAesInfo | None
    strong_encryption: bool
    #: For an entry flagged as a Windows reparse point, the type it reverts to when
    #: its data is not a link buffer (:func:`_reparse_fallback_type`).
    reparse_fallback: MemberType | None
    #: For a member whose size is unknown until a read (:func:`_wrapped_size`): the
    #: stored size and the bounds its real size lies in. ``None`` otherwise.
    size_unknown: _UnknownSize | None = None
    #: Per-open scratch: where the data starts, once an open has read and checked the
    #: local header (:meth:`ZipReader._with_local_method`), so the open reads it once.
    #: Listing never fills it, so it is ``None`` on every listed member. An open works
    #: on a ``replace()`` copy carrying it, so a write to the listed locator
    #: (``set_deferred_fields``) reaches an open only when it comes first: listing
    #: writes stay ahead of every open.
    data_start: int | None = None


#: Deflate's largest expansion: a 258-byte match costs at least two bits.
_DEFLATE_MAX_RATIO = 1032

#: ZIP compression methods macOS Archive Utility writes: stored and deflated.
_ARCHIVE_UTILITY_METHODS = frozenset({0, 8})


class _UnknownSize(NamedTuple):
    """What a read checks a member's length against when the archive stores its size
    modulo 2³² alone (:func:`_wrapped_size`)."""

    stored: int
    #: Deflate's upper bound on the size: 1032 times the compressed size.
    high: int

    def check(self, length: int) -> None:
        """Refuse a length the stored size or deflate's ratio rules out."""
        if length % OFFSET_WRAP != self.stored or length > self.high:
            raise CorruptionError(
                f"Decompressed content ended after {length} bytes, which the stored "
                f"size of {self.stored} modulo 2**32 and the compressed size rule out."
            )


def size_may_wrap(entry: CentralEntry, *, zip64: bool) -> bool:
    """Whether ``entry`` may hold the low 32 bits of a size past 4 GiB: one that macOS
    Archive Utility writes, with a method it uses. ``zip64``: the archive has a ZIP64
    end record, which that writer never writes."""
    return (
        entry.method in _ARCHIVE_UTILITY_METHODS
        and not zip64
        and written_by_archive_utility(entry)
    )


def _wrapped_size(entry: CentralEntry) -> tuple[int | None, _UnknownSize | None]:
    """The size of a member of a macOS Archive Utility ZIP, whose sizes past 4 GiB the
    archive stores modulo 2³², and its bounds when that leaves it unknown.

    The real size is the stored one plus a multiple of 2³². A stored member's is its
    compressed size, which the walk measured from the layout, when the two agree
    modulo 2³². A deflated member's is at most 1032 times its compressed size (a
    258-byte match takes two bits at the least). When the stored value is the only
    multiple under that, it is the size. When more fit, the size is unknown: ``None``,
    with the bound a read checks the length against. No lower bound narrows them:
    one that real encoders keep (incompressible data shrinks little) does not hold
    for every valid stream, since empty stored blocks pad one without bound, and a
    size picked on it could be 4 GiB too large. A stored value over the bound (a
    damaged entry) stays, and the read fails on it as before.
    """
    stored = entry.file_size
    compressed = entry.compressed_size
    if entry.method == _METHOD_STORED:
        if compressed % OFFSET_WRAP == stored:
            return compressed, None
        return stored, None
    high = compressed * _DEFLATE_MAX_RATIO
    if stored + OFFSET_WRAP <= high:
        return None, _UnknownSize(stored, high)
    return stored, None


def _stored_text(name: bytes) -> str:
    """Stored name bytes as message text: UTF-8, with any other byte kept as a lone
    surrogate for the message's own escaping to show."""
    return name.decode("utf-8", "surrogateescape")


class _DecodedName(NamedTuple):
    """A ZIP entry's name as archivey reads it, before normalization. A tuple, not a
    dataclass: one is built per member on the listing hot path. The ASCII fast path
    in ``decode_name`` builds it positionally; ``test_zip_native_reader``
    pins the field order."""

    text: str
    """The decoded name; ``member.name`` is this, normalized."""
    raw_name: bytes
    """The bytes ``text`` was decoded from."""
    alternate_raw_name: bytes | None
    """The header's bytes, when the Unicode Path field named the entry instead."""
    fallback_encoding: str | None
    """The codec the fallback decoded ``text`` with, because the bytes are not valid
    UTF-8 and nothing usable declares their encoding (an unflagged name, or one whose
    UTF-8 flag the bytes refute): the caller's fallback encoding or cp437. ``None``
    for a name read as UTF-8 or from a Unicode Path field. For the diagnostic."""
    declared_encoding: str | None
    """``"utf-8"`` when the UTF-8 flag is set over bytes that are not UTF-8, so the
    name and its comment decode as unflagged ones; ``None`` otherwise."""
    unicode_extra_fault: str | None
    """Why a malformed Unicode Path field was dropped, for the diagnostic."""
    unicode_path_used: bool
    """Whether the Unicode Path field named the entry."""


def _stored_as_directory(name: str, host: int) -> bool:
    """Whether a decoded ZIP name ends in a separator, which marks a directory entry.

    The test reads archivey's own decoded name with archivey's own separator rule
    (``\\`` is one only for DOS/Windows-origin entries), never ``ZipInfo.is_dir()``:
    that reads stdlib's rewritten ``filename``, which differs by host (``os.sep``
    becomes ``/`` on Windows, and a trailing ``\\`` counts there) and by Python version
    (3.12+ substitutes the Unicode Path field's name), so one entry would change type
    from one machine to the next.
    """
    return name.endswith("/") or (
        host in _BACKSLASH_SEPARATOR_HOSTS and name.endswith("\\")
    )


# The MS-DOS directory attribute, in the low byte of a DOS/Windows creator's
# ``external_attr`` (APPNOTE 4.4.15).
_DOS_DIRECTORY_ATTRIBUTE = 0x10


def _marked_directory(
    external_attr: int, full_mode: int, create_system: CreateSystem
) -> bool:
    """Whether the entry's attributes mark it a directory: a Unix creator's directory
    mode, or a DOS/Windows creator's directory attribute bit.

    APPNOTE never says a directory's name ends in ``/``; that is Info-ZIP's
    convention, and unzip, ``zipfile`` and Java's ``ZipEntry`` go by the name alone.
    The spec marks the type in the attributes (4.4.15), and 7-Zip and libarchive
    read it there, so an entry these mark is a directory with or without the slash.
    An entry that also carries the reparse-point bit is a link instead, and one whose
    data turns out not to be a link buffer falls back by its name alone
    (``_reparse_fallback_type``); only a crafted archive reaches that.
    """
    if create_system is CreateSystem.UNIX:
        return stat.S_ISDIR(full_mode)
    return create_system in _DOS_ATTRIBUTE_SYSTEMS and bool(
        external_attr & _DOS_DIRECTORY_ATTRIBUTE
    )


def _is_flagged_reparse_point(external_attr: int, create_system: CreateSystem) -> bool:
    """Whether a DOS/Windows creator set ``FILE_ATTRIBUTE_REPARSE_POINT`` on the entry."""
    return create_system in _DOS_ATTRIBUTE_SYSTEMS and bool(
        external_attr & FILE_ATTRIBUTE_REPARSE_POINT
    )


def _reparse_fallback_type(
    external_attr: int, create_system: CreateSystem, *, stored_as_directory: bool
) -> MemberType | None:
    """For an entry flagged as a Windows reparse point (handbook §2.2.1), the type it
    reverts to when its data is not a link buffer; ``None`` for any other entry.

    The bit lives in the low (DOS attribute) word of ``external_attr``, and only a
    DOS/Windows creator puts a Win32 attribute word there. Every other creator writes
    whatever its own platform records — a Unix creator's authority is the mode in the
    high word — so bit ``0x400`` outside :data:`_DOS_ATTRIBUTE_SYSTEMS` is somebody
    else's bit and is not read.

    "Flagged as" is the whole claim: the bit says the entry was a reparse point on the
    source filesystem, not that the archive carries the reparse buffer or that the tag
    named a link. What the data turns out to be decides that, in
    ``archivey.internal.link_target_data.apply_reparse_data``.

    ``stored_as_directory`` was decided under the separator family
    (:data:`_BACKSLASH_SEPARATOR_SYSTEMS`, in :func:`_stored_as_directory`), not this
    function's attribute family. The two hold the same hosts today; nothing here relies
    on that.
    """
    if not _is_flagged_reparse_point(external_attr, create_system):
        return None
    return MemberType.DIRECTORY if stored_as_directory else MemberType.FILE


@lru_cache(maxsize=64)
def _member_typing(
    host: int, external_attr: int, stored_as_directory: bool, empty: bool
) -> tuple[
    CreateSystem,
    int | None,
    MemberType,
    MemberType | None,
    SpecialFileType | None,
    bool,
]:
    """The host, permissions and type that an entry's attributes give.

    The cache is process-wide: every reader, archive and thread shares it. That
    is correct only while the result is a pure function of the four arguments:
    no config, no reader state, no reports, and an immutable return value. Of
    the entry's name and size, the key holds only ``stored_as_directory`` (a
    trailing separator) and ``empty`` (no data). Names, sizes and every
    diagnostic stay with the caller, per entry.

    Returns ``(create_system, mode, type, reparse_fallback, special,
    directory_by_attribute)``:

    - ``create_system``: the host byte as a ``CreateSystem``.
    - ``mode``: the Unix permission bits, or ``None`` for a non-Unix host or a
      zero high word.
    - ``type``: the member type the attributes give, provisional for a reparse
      point.
    - ``reparse_fallback``: for a flagged reparse point, the type to use when its
      data holds no link buffer; else ``None``.
    - ``special``: the device, FIFO or socket type a Unix mode names, else ``None``.
    - ``directory_by_attribute``: the DOS directory attribute alone made it a
      directory.
    """
    create_system = _CREATE_SYSTEM_BY_VALUE.get(host, CreateSystem.UNKNOWN)
    full_mode = external_attr >> 16
    is_unix = host == 3
    # With a zero high word unzip falls back to DOS attributes, not mode 000.
    mode = stat.S_IMODE(full_mode) if (full_mode and is_unix) else None

    # A Windows reparse point (symlink or junction) is marked by a DOS attribute
    # bit in the low word, and 7-Zip's `-snl` is the only common writer that sets
    # it. Checked before the directory marker: a directory reparse point carries
    # both and is a link, not a directory — its trailing "/" is then dropped by
    # normalize_member_name, which is how 7z already presents the same member.
    # The type is provisional: the data decides, in `apply_reparse_data`, whether
    # the entry really holds a link buffer, and a member that does not goes back to
    # `reparse_fallback`.
    reparse_fallback = (
        _reparse_fallback_type(
            external_attr, create_system, stored_as_directory=stored_as_directory
        )
        if external_attr & FILE_ATTRIBUTE_REPARSE_POINT
        else None
    )
    is_reparse_point = reparse_fallback is not None

    special = special_file_type(full_mode) if is_unix else None
    if is_reparse_point:
        member_type = MemberType.SYMLINK
    elif stored_as_directory:
        member_type = MemberType.DIRECTORY
    elif is_unix and stat.S_ISLNK(full_mode):
        member_type = MemberType.SYMLINK
    elif special is not None and empty:
        # A device, FIFO or socket with no data. unzip writes these as empty regular
        # files, but every format types them OTHER, so extraction refuses them
        # everywhere. With data the entry is a FILE: ``zip -FI`` stores a named
        # pipe's content under the pipe's FIFO mode, and every extractor writes the
        # bytes (DR-25). ``extra["special_file_type"]`` keeps the stored type.
        member_type = MemberType.OTHER
    else:
        member_type = MemberType.FILE
    # A directory by its attributes whose name lacks the final "/": a directory,
    # as 7-Zip and libarchive extract it, even over data (APPNOTE 4.3.8 gives a
    # directory none; the listing reports the bytes, as for a "d/" entry's).
    directory_by_attribute = member_type is MemberType.FILE and _marked_directory(
        external_attr, full_mode, create_system
    )
    if directory_by_attribute:
        member_type = MemberType.DIRECTORY
    return (
        create_system,
        mode,
        member_type,
        reparse_fallback,
        special,
        directory_by_attribute,
    )


#: What Info-ZIP ``zip`` writes for every entry on Unix, and all it writes: an Extended
#: Timestamp field (its tag and size, the flags, the modification time), then the
#: owner's field (its tag, size and version, and each id after its length).
_ZIP_COMMAND_EXTRA = struct.Struct("<4sBI6sIBI")
_ZIP_COMMAND_TIME = b"UT\x05\0"
_ZIP_COMMAND_OWNER = b"ux\x0b\0\x01\x04"


def _plain_member(
    fields: CentralFields, name: bytes, extra: bytes, index: int, offset: int
) -> ArchiveMember | None:
    """The member ``ZipMembers.from_entry`` builds from a central header, built directly
    from its unpacked ``fields`` when it is plain; ``None`` for the walk to make its
    entry and ``from_entry`` to build it (``PlainBuilder``).

    Plain is what nearly every entry of a ZIP is: a file or a directory with a clean
    ASCII name, stored or deflated, with no comment, no encryption, a valid DOS time,
    no size or offset in a ZIP64 field, and no extra field but ``zip``'s own.
    ``from_entry`` would report nothing about it and looks at a dozen features it does
    not have. ``test_zip_plain_entries.py`` compares the two over every field.
    """
    (
        _signature,
        _made_version,
        made_system,
        _needed_version,
        _needed_system,
        flags,
        method,
        dos_time,
        dos_date,
        crc,
        compressed_size,
        size,
        _name_len,
        _extra_len,
        _comment_len,
        disk_start,
        _internal_attr,
        external_attr,
        stored_offset,
    ) = fields
    if (
        not name.isascii()
        or not name
        or (method != _METHOD_DEFLATE and method != _METHOD_STORED)
        or flags & ~_PLAIN_FLAGS
        or size == _ZIP64_SENTINEL
        or compressed_size == _ZIP64_SENTINEL
        or stored_offset == _ZIP64_SENTINEL
        or disk_start == 0xFFFF
        or may_need_normalizing(name)
    ):
        return None
    mtime = uid = gid = None
    if extra:
        if len(extra) != _ZIP_COMMAND_EXTRA.size or ZIP64_EXTRA_HEADER in extra:
            return None
        time_tag, times, mtime, owner_tag, uid, gid_size, gid = (
            _ZIP_COMMAND_EXTRA.unpack(extra)
        )
        if (
            time_tag != _ZIP_COMMAND_TIME
            # The modification time is there, and no bit but the three times'.
            or times & 0xF9 != 1
            # Which time a set top bit makes depends on the DOS date
            # (``_zip_timestamps``).
            or mtime >> 31
            or owner_tag != _ZIP_COMMAND_OWNER
            or gid_size != 4
        ):
            return None
    text = name.decode("ascii")
    ends_in_slash = text[-1] == "/"
    create_system, mode, member_type, reparse_fallback, special, by_attribute = (
        _member_typing(made_system, external_attr, ends_in_slash, size == 0)
    )
    hashes: Mapping[HashAlgorithm, bytes]
    if member_type is MemberType.FILE and not ends_in_slash and (crc or not size):
        hashes = _ZipHashes(crc)
    elif (
        member_type is MemberType.DIRECTORY
        and ends_in_slash
        and not size
        and not compressed_size
    ):
        hashes = {}
    else:
        return None
    if reparse_fallback is not None or special is not None or by_attribute:
        return None
    try:
        modified = _dos_modified(dos_date, dos_time)
    except ValueError:
        return None
    if mtime is not None:
        modified = datetime.fromtimestamp(mtime, UTC)
    # Positional up to ``gid``, in field order: test_hot_path_constructors pins it.
    return ArchiveMember(
        member_type,  # type
        text,  # name
        name,  # raw_name
        size,  # size
        compressed_size,  # compressed_size
        modified,  # modified
        None,  # accessed
        None,  # created
        None,  # ctime
        mode,  # mode
        uid,  # uid
        gid,  # gid
        # A directory here holds no data, so no method describes any (member-model.md
        # §Data fields); ``extra["zip.compress_type"]`` keeps the stored method.
        compression=(
            _ZIP_COMPRESSION_TUPLES[method] if member_type is MemberType.FILE else ()
        ),
        hashes=hashes,
        extra=MemberExtra({ZipExtra.COMPRESS_TYPE: method}),
        create_system=create_system,
        # Positional too, as in ``from_entry``.
        _raw=_ZipLocator(
            index,  # index
            offset,  # header_offset
            compressed_size,  # compressed_size
            size,  # file_size
            crc,  # crc
            flags,  # flags
            method,  # method
            dos_time,  # dos_time
            name,  # name
            None,  # aes
            False,  # strong_encryption
            None,  # reparse_fallback
            None,  # size_unknown
        ),
    )


#: A 32-bit size or offset field that says "see the ZIP64 extra field".
_ZIP64_SENTINEL = 0xFFFF_FFFF

#: The flag bits a plain entry may set (``_plain_member``, and a member read in one
#: step): the deflate level (bits 1 and 2), a data descriptor and a UTF-8 name. None
#: changes how its bytes are decoded.
_PLAIN_FLAGS = 0x6 | _ZIP_MASK_USE_DATA_DESCRIPTOR | _ZIP_MASK_UTF8


def _crc_is_digest(
    member_type: MemberType, file_size: int, crc: int, aes: WinZipAesInfo | None
) -> bool:
    """Whether a member's CRC-32 field is a digest of its data, to list in
    ``hashes``: for a file or symlink, and for a directory that declares data
    unless the field is 0, a directory's conventional value. Never for AE-2, which
    stores 0 by design and relies on its HMAC. The reader's three
    producers of ``hashes[CRC32]`` take it from here: the central directory's
    members, the local headers' and a data descriptor's update, so the read is
    checked, and several passwords anchored, alike on each.
    """
    if aes is not None and aes.is_ae2:
        return False
    if member_type is MemberType.DIRECTORY:
        return file_size > 0 and crc != 0
    return member_type in (MemberType.FILE, MemberType.SYMLINK)


def set_deferred_fields(
    member: ArchiveMember, crc: int, compressed_size: int, file_size: int
) -> None:
    """Give a bit-3 member the CRC and sizes its data descriptor holds, which a
    read checks the data against, as the directory's would be."""
    loc = cast("_ZipLocator", member._raw)
    loc.crc = crc
    loc.compressed_size = compressed_size
    loc.file_size = file_size
    member.compressed_size = compressed_size
    member.size = file_size
    if member.type in _NO_DATA_TYPES and not file_size:
        member.compression = ()
    if _crc_is_digest(member.type, file_size, crc, loc.aes):
        member.hashes = _ZipHashes(crc)


class ZipMembers:
    """Builds members for one archive, and reports about them to its ``collector``."""

    def __init__(
        self,
        names: NameFallback,
        collector: DiagnosticCollector,
        reports: MemberReports,
        archive_name: str | None,
    ) -> None:
        #: Decodes unflagged names that are not UTF-8, before cp437.
        self._names = names
        self._diagnostics_collector = collector
        self._reports = reports
        self._archive_name = archive_name

    def from_entry(
        self,
        entry: CentralEntry,
        index: int,
        slot: int | None = None,
        *,
        zip64: bool,
        local_crc_for: Callable[[CentralEntry], int | None],
    ) -> ArchiveMember:
        """Build the member a central directory ``entry`` describes.

        ``index`` is the member's position in the listing, which becomes its id and
        names it in the reports below. ``slot`` is the entry's position in the
        directory, kept in ``_ZipLocator.index``; ``index`` when not given. ``zip64``:
        the archive has a ZIP64 end record. ``local_crc_for(entry)`` gives the CRC-32
        its local header holds, when that replaces the directory's 0, else ``None``. The
        steps, in order:

        1. The type and name: the creator's host (``version_made_by``) decides how the
           attributes and a backslash in the name are read.
        2. The compression method; for WinZip AES (method 99) the real one inside it.
        3. The times, from the DOS stamp and any time extra fields.
        4. The CRC-32 digest, and the size, which an Archive Utility ZIP over 4 GiB
           stores modulo 2³².
        5. The member itself, with a :class:`_ZipLocator` for reading its data later.
        6. The fields the constructor call skips: the times, mode, owner ids and
           comment when the entry has them, the leftover extra fields, the
           encryption flag and the creator's host.
        7. The diagnostics for whatever quirk the entry showed.

        This runs once per member on the listing hot path, so the reports are made only
        for an entry with a quirk: one test, in step 7, guards ``_report_entry``.
        """
        # 1. Type and name.
        host = entry.version_made_by >> 8
        # Split once: the name, the times, the owner and the leftovers all read it.
        # This guard and the _zip_created / _zip_owner guards below skip the call for
        # the common empty case; each default matches the callee's own early return.
        fields = split_extra_fields(entry.extra) if entry.extra else ()
        decoded_name = self.decode_name(entry, fields)
        name_source = decoded_name.text
        raw_name = decoded_name.raw_name
        stored_as_directory = _stored_as_directory(name_source, host)
        (
            create_system,
            mode,
            member_type,
            reparse_fallback,
            special,
            directory_by_attribute,
        ) = _member_typing(
            host, entry.external_attr, stored_as_directory, entry.file_size == 0
        )
        is_reparse_point = reparse_fallback is not None
        # Convert "\\" to "/" only for DOS/Windows-origin entries (where it is a
        # separator); a Unix (or other) entry keeps a backslash as a literal filename
        # character.
        backslash_is_separator = host in _BACKSLASH_SEPARATOR_HOSTS
        name = normalize_member_name(
            name_source, member_type, backslash_is_separator=backslash_is_separator
        )

        # 2. Compression method.
        method = entry.method
        aes_info = (
            parse_winzip_aes_extra(entry.extra)
            if method == _WINZIP_AES_METHOD
            else None
        )
        if aes_info is not None:
            # Method 99 is a wrapper; surface the underlying compression algorithm.
            algo = _ZIP_COMPRESSION_ALGOS.get(
                aes_info.actual_method, CompressionAlgorithm.UNKNOWN
            )
            compression: tuple[CompressionMethod, ...] = (CompressionMethod(algo=algo),)
        else:
            compression = _ZIP_COMPRESSION_TUPLES.get(method, _UNKNOWN_COMPRESSION)

        # 3. Times.
        modified, accessed, ntfs_ctime, ut_ctime, ts_issues, time_tags = (
            _zip_timestamps(entry, name, fields)
        )
        created, ctime = (
            _zip_created(create_system, ntfs_ctime, ut_ctime)
            if ntfs_ctime is not None or ut_ctime is not None
            else (None, None)
        )
        # 4. Digest and size.
        # Surface the central-directory CRC-32 as a stored digest (4 big-endian bytes
        # under HashAlgorithm.CRC32), so a dedupe pass can key on it without
        # decompressing. Only for members with data: FILE and SYMLINK, and a directory
        # whose header declares some (``open()`` delivers it, so the read is
        # digest-checked like a file's). A directory's CRC field is 0 by convention, so
        # a zero there over declared data is no digest, not a failing one: the member
        # gets no crc32. Whether that leaves the read unchecked depends on the entry's
        # other checks: a WinZip AES member (method 99, AE-1 and AE-2 alike) carries an
        # HMAC over its bytes, so only an entry whose CRC was its only check reports
        # ``DIGEST_UNVERIFIABLE`` below (design principle 1: say so instead of implying
        # the bytes were checked; DR-4: CorruptionError is for damage). AE-2 stores CRC
        # 0 by design and relies on the HMAC — never surface a fake crc32 for it.
        is_ae2 = aes_info is not None and aes_info.is_ae2
        crc = entry.crc
        # A central CRC-32 of 0 over a file is 0 for its data only once in 2**32;
        # the local header may hold the real value (``_local_crc_stands_in``).
        local_crc = (
            local_crc_for(entry)
            if crc == 0
            and entry.file_size > 0
            and not is_ae2
            and member_type in (MemberType.FILE, MemberType.SYMLINK)
            else None
        )
        if local_crc is not None:
            crc = local_crc
        directory_data = member_type is MemberType.DIRECTORY and entry.file_size > 0
        if member_type in _NO_DATA_TYPES and not entry.file_size:
            # No data, so no method describes any (member-model.md §Data fields);
            # ``extra["zip.compress_type"]`` keeps the stored method.
            compression = ()
        directory_zero_crc = directory_data and entry.crc == 0
        directory_without_anchor = directory_zero_crc and aes_info is None
        if _crc_is_digest(member_type, entry.file_size, entry.crc, aes_info):
            hashes: Mapping[HashAlgorithm, bytes] = _ZipHashes(crc)
        else:
            hashes = {}
        extra = MemberExtra({ZipExtra.COMPRESS_TYPE: method})
        if special is not None:
            # Whatever the type decided above, the key records what the mode said, so
            # a reparse point that settles or re-types to FILE keeps it (DR-25).
            extra[EXTRA_SPECIAL_FILE_TYPE] = special
        if decoded_name.alternate_raw_name is not None:
            extra[EXTRA_ALTERNATE_RAW_NAME] = decoded_name.alternate_raw_name
        if is_reparse_point:
            # From the attribute bit alone, so it is known while listing and stays true
            # even when the data turns out not to be a link buffer and the member is
            # re-typed. `is_junction` needs the tag inside that data, and is set later.
            extra[EXTRA_IS_REPARSE_POINT] = True
        if aes_info is not None:
            extra[ZipExtra.AES_VENDOR_VERSION] = aes_info.vendor_version
            extra[ZipExtra.AES_STRENGTH] = aes_info.strength
            extra[ZipExtra.AES_ACTUAL_METHOD] = aes_info.actual_method
        size: int | None = entry.file_size
        size_unknown: _UnknownSize | None = None
        size_wrapped = False
        if size_may_wrap(entry, zip64=zip64):
            size, size_unknown = _wrapped_size(entry)
            if size_unknown is not None and not hashes:
                # An unknown size is filled in only once a read's CRC-32 matches;
                # with none to check, the stored size stays.
                size, size_unknown = entry.file_size, None
            size_wrapped = size != entry.file_size or bool(
                entry.compressed_size_correction
            )
            if size_unknown is not None:
                extra[EXTRA_SIZE_MOD_2_32] = entry.file_size
        # 5. The member. Skip defaulted None/False kwargs: this runs once per member
        # on the listing hot path.
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw_name,
            size=size,
            compressed_size=entry.compressed_size,
            compression=compression,
            hashes=hashes,
            extra=extra,
            # What reading the data needs, so ``ZipReader._open_member`` needs no
            # name/id lookup table; not the entry, whose extra field and comment would
            # stay alive. Positional, in field order (a keyword call costs about 0.3 µs
            # more per member); test_hot_path_constructors pins the order.
            _raw=_ZipLocator(
                index if slot is None else slot,  # index
                entry.header_offset,  # header_offset
                entry.compressed_size,  # compressed_size
                entry.file_size if size is None else size,  # file_size
                crc,  # crc
                entry.flags,  # flags
                method,  # method
                entry.dos_time,  # dos_time
                entry.name,  # name
                aes_info,  # aes
                # strong_encryption. The bit test repeats the callee's first line, to
                # skip the call for an unencrypted member; it must stay a necessary
                # condition there.
                bool(entry.flags & _ZIP_MASK_ENCRYPTED)
                and _uses_strong_encryption(entry.flags, entry.extra),
                reparse_fallback,  # reparse_fallback
                size_unknown,  # size_unknown
            ),
        )
        if size_unknown is not None:
            # A verified full read fills ``size`` in (``fill_size``): not final yet.
            member._size_unread = True
        # 6. The fields the constructor call skips: the times, mode, owner ids and
        # comment when the entry has them, the leftover extra fields, the encryption
        # flag and the creator's host.
        if modified is not None:
            member.modified = modified
        if accessed is not None:
            member.accessed = accessed
        if created is not None:
            member.created = created
        if ctime is not None:
            member.ctime = ctime
        if mode is not None:
            member.mode = mode
        owner = _zip_owner(fields) if fields else _NO_OWNER
        if owner.ids is not None:
            member.uid, member.gid = owner.ids
        unicode_comment = _NO_UNICODE_PATH
        if entry.comment:
            member.comment, unicode_comment = self._member_comment(
                entry, fields, decoded_name
            )
        if entry.extra:
            used_tags = list(time_tags)
            if owner.tag is not None:
                used_tags.append(owner.tag)
            if decoded_name.unicode_path_used:
                used_tags.append(_ZIP_EXTRA_UNICODE_PATH)
            if unicode_comment.name is not None:
                used_tags.append(_ZIP_EXTRA_UNICODE_COMMENT)
            unparsed = _unparsed_extra_fields(fields, used_tags)
            if unparsed is not None:
                extra[ZipExtra.EXTRA_FIELDS] = unparsed
        if _is_encrypted_entry(entry.flags, method):
            member.is_encrypted = True
        member.create_system = create_system
        # 7. Diagnostics, behind one test that a clean entry fails: every condition
        # ``_report_entry`` reports under has its term here. ``member_type`` is the type
        # before that settles a reparse point, which has a term of its own.
        if (
            decoded_name.fallback_encoding is not None
            or decoded_name.unicode_extra_fault is not None
            or unicode_comment.fault is not None
            or owner.fault is not None
            or name != name_source
            or is_reparse_point
            or entry.offset_correction
            or size_wrapped
            or directory_by_attribute
            or (entry.extra and _UNICODE_PATH_TAG in entry.extra)
            or entry.undeferred_offset >= 0
            or (
                member_type is MemberType.DIRECTORY
                and _zip_directory_stores_data(entry)
            )
            or special is not None
            or ts_issues
            or local_crc is not None
        ):
            self._report_entry(
                member,
                index,
                entry,
                fields,
                decoded_name,
                unicode_comment=unicode_comment,
                owner=owner,
                create_system=create_system,
                reparse_fallback=reparse_fallback,
                size_wrapped=size_wrapped,
                directory_by_attribute=directory_by_attribute,
                directory_without_anchor=directory_without_anchor,
                special=special,
                ts_issues=ts_issues,
                local_crc=local_crc,
            )
        return member

    def _report_entry(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
        decoded_name: _DecodedName,
        *,
        unicode_comment: _UnicodePath,
        owner: _ZipOwner,
        create_system: CreateSystem,
        reparse_fallback: MemberType | None,
        size_wrapped: bool,
        directory_by_attribute: bool,
        directory_without_anchor: bool,
        special: SpecialFileType | None,
        ts_issues: Sequence[TimestampIssue],
        local_crc: int | None,
    ) -> None:
        """Report each quirk of ``entry``, from which ``from_entry`` built ``member``,
        and settle a reparse point that holds no data.

        Called only for an entry with a quirk: a report added here needs its condition
        added to the test in ``from_entry``. The reports keep their order, which the
        walk's replay log shows. Each names the member by its position in the listing,
        because registration has not stamped ``_member_id`` yet and stamps that same
        position.
        """
        name_source = decoded_name.text
        if decoded_name.fallback_encoding is not None:
            self._report_name_fallback(member, index, decoded_name)
        self._report_dropped_extra_fields(
            member, index, decoded_name, unicode_comment, owner
        )
        if member.name != name_source:
            emit_member_name_normalized(
                self._diagnostics_collector,
                member=member,
                # The decoded name before normalization, from whichever source named
                # it; the cp437 text a sniff or the Unicode Path field replaced is not
                # a normalization.
                presented_name=name_source,
                archive_name=self._archive_name,
                member_id=index,
                # A directory reparse point is stored with the directory convention's
                # trailing "/" and is still a link, so normalization drops the slash.
                # Only this backend knows that, so only this backend says so.
                link_stored_as_directory=reparse_fallback is MemberType.DIRECTORY,
            )
        if reparse_fallback is not None:
            settle_empty_reparse_point(
                self._reports,
                member,
                reparse_fallback=reparse_fallback,
                member_id=index,
            )
        if entry.offset_correction:
            self._emit_offset_wrapped(member, entry, index)
        if size_wrapped:
            self._emit_size_wrapped(member, entry, index)
        if directory_by_attribute:
            self._report_directory_by_attribute(member, index, name_source)
        if entry.extra and _UNICODE_PATH_TAG in entry.extra:
            self._check_unicode_path(
                member, index, entry, fields, decoded_name.raw_name
            )
        if entry.undeferred_offset >= 0:
            self._check_undeferred_zip64(member, index, entry, fields)
        # ``member.type`` from here on: settling a reparse point may have changed it.
        if member.type is MemberType.DIRECTORY and _zip_directory_stores_data(entry):
            # APPNOTE 4.3.8 gives a directory no data; unzip, 7-Zip and bsdtar create
            # the directory and drop the bytes silently. Say so; a read delivers them.
            self._reports.directory_data_ignored(member, index)
            if directory_without_anchor:
                self._report_directory_data_unchecked(member, index, entry.file_size)
        if special is not None and member.type is MemberType.FILE:
            # The gate is kept in the shape the 7z reader needs, where a reparse point
            # with a special mode can settle or re-type to FILE. In ZIP the two
            # attribute families cannot coexist: the mode is read only from a Unix
            # creator and the reparse bit only from a DOS/Windows one, so a member
            # with `special` set is never a reparse point.
            self._reports.special_file_has_data(member, index)
        for issue in ts_issues:
            field = _zip_timestamp_field(create_system, issue.field)
            self._reports.timestamp_invalid(member, index, replace(issue, field=field))
        if local_crc is not None:
            self.emit_local_header_differs(
                member,
                index,
                field="crc32",
                local_crc32=local_crc,
                message=(
                    f"ZIP member {quoted(member.name)}: its central directory entry "
                    f"stores CRC-32 0 and its local header {local_crc:08x}; the data "
                    "is checked against the local header's value, as unzip checks it."
                ),
            )

    def from_local(self, entry: LocalEntry, index: int) -> ArchiveMember:
        """The member as its local header describes it, for one no directory entry lists.

        No field the directory alone holds is guessed: ``mode``, ``create_system`` and
        ``comment`` are ``None``, and the type is ``FILE`` or ``DIRECTORY`` from the
        name.

        ``uid`` and ``gid`` are ``None`` too, although the local header has its own
        extra field and Info-ZIP writers put the owner there: a listing takes the owner
        from the directory alone.

        A backslash is a literal character, as the host that would say otherwise is not
        known, except at the end of the name, which makes the member a ``DIRECTORY``: a
        DOS or Windows writer marks its folders that way. Nothing is reported about the
        member's fields; the listing raises after the members.
        """
        header = entry.header
        central = _central_from_local(entry)
        fields = split_extra_fields(central.extra)
        decoded_name = self.decode_name(central, fields)
        stored_as_directory = decoded_name.text.endswith(("/", "\\"))
        member_type = MemberType.DIRECTORY if stored_as_directory else MemberType.FILE
        name = normalize_member_name(
            decoded_name.text, member_type, backslash_is_separator=False
        )
        method = header.method
        aes_info = (
            parse_winzip_aes_extra(header.extra)
            if method == _WINZIP_AES_METHOD
            else None
        )
        if aes_info is not None:
            algo = _ZIP_COMPRESSION_ALGOS.get(
                aes_info.actual_method, CompressionAlgorithm.UNKNOWN
            )
            compression: tuple[CompressionMethod, ...] = (CompressionMethod(algo=algo),)
        else:
            compression = _ZIP_COMPRESSION_TUPLES.get(method, _UNKNOWN_COMPRESSION)
        modified, accessed, ntfs_ctime, ut_ctime, _issues, _tags = _zip_timestamps(
            central, name, fields
        )
        created, ctime = _zip_created(CreateSystem.UNKNOWN, ntfs_ctime, ut_ctime)
        deferred = entry.deferred
        if member_type in _NO_DATA_TYPES and not deferred and not header.file_size:
            # As in ``from_entry``: a directory with no data lists no method. A local
            # header holds no attributes, so no device is typed here. A bit-3 directory
            # is settled when its descriptor gives the size (``set_deferred_fields``).
            compression = ()
        hashes = (
            _ZipHashes(header.crc)
            if not deferred
            and _crc_is_digest(member_type, header.file_size, header.crc, aes_info)
            else {}
        )
        return ArchiveMember(
            type=member_type,
            name=name,
            raw_name=decoded_name.raw_name,
            name_encoding=decoded_name.fallback_encoding,
            size=None if deferred else header.file_size,
            compressed_size=None if deferred else header.compressed_size,
            compression=compression,
            hashes=hashes,
            extra=MemberExtra({ZipExtra.COMPRESS_TYPE: method}),
            modified=modified,
            accessed=accessed,
            created=created,
            ctime=ctime,
            is_encrypted=_is_encrypted_entry(header.flags, method),
            _raw=_ZipLocator(
                index=index,
                header_offset=entry.offset,
                compressed_size=header.compressed_size,
                file_size=header.file_size,
                crc=header.crc,
                flags=header.flags,
                method=method,
                dos_time=header.dos_time,
                name=header.name,
                aes=aes_info,
                strong_encryption=_uses_strong_encryption(header.flags, header.extra),
                reparse_fallback=None,
            ),
        )

    def decode_name(
        self, entry: CentralEntry, fields: Sequence[ExtraField] | None = None
    ) -> _DecodedName:
        """The entry's name as archivey reads it: the source of ``member.name`` and of
        the directory marker. It reports nothing, so the end-record findings can name
        an entry the listing already decoded. ``fields`` is ``entry.extra`` split, for
        a caller that has split it already."""
        raw_name = entry.name
        is_utf8_flagged = bool(entry.flags & _ZIP_MASK_UTF8)
        if raw_name.isascii():
            # The common case, decided without the steps below: ASCII reads the same
            # under every codec, so only a Unicode Path field can rename it.
            if not is_utf8_flagged and entry.extra:
                if fields is None:
                    fields = split_extra_fields(entry.extra)
                has_unicode_path = any(
                    field.tag == _ZIP_EXTRA_UNICODE_PATH for field in fields
                )
            else:
                has_unicode_path = False
            if not has_unicode_path:
                # Positional, in _DecodedName's order (pinned by a test). The pragma:
                # a NamedTuple is a tuple.
                # pyrefly: ignore[bad-specialization]
                return _new_tuple(
                    _DecodedName,
                    (raw_name.decode("ascii"), raw_name, None, None, None, None, False),
                )
        if is_utf8_flagged:
            try:
                decoded = raw_name.decode("utf-8")
            except UnicodeDecodeError:
                # The flag says UTF-8 and the bytes are not (a code-page name under a
                # wrong flag): decoded the way an unflagged name that is not UTF-8 is,
                # and reported (zip.md, "Name rules" 4). The Unicode Path field stays
                # unread, as for any flagged name.
                text, codec = self._names.decode_path(raw_name) or (
                    raw_name.decode("cp437"),
                    "cp437",
                )
                return _DecodedName(
                    text=text,
                    raw_name=raw_name,
                    alternate_raw_name=None,
                    fallback_encoding=codec,
                    declared_encoding="utf-8",
                    unicode_extra_fault=None,
                    unicode_path_used=False,
                )
        else:
            decoded = raw_name.decode("cp437")
        name_source = decoded
        # An unflagged name with an Info-ZIP Unicode Path extra field (0x7075) whose CRC
        # matches the stored bytes is named by the field, ahead of the sniff and of an
        # fallback encoding, as 7-Zip, Info-ZIP unzip and stdlib zipfile 3.12+ do. The
        # field's UTF-8 bytes become raw_name, so name stays raw_name decoded, and the
        # header's bytes are kept in extra. The field is authoritative, not a guess, so
        # no member_name_fallback_encoding diagnostic is emitted for a name taken from
        # it; the header's spelling stays visible as extra["alternate_raw_name"].
        # A malformed field is dropped with a MEMBER_HEADER_RECORD_SKIPPED diagnostic
        # and the name decoded as if it were absent (`_unicode_path_name`). Only the
        # central directory's field is read: the listing comes from there, and the
        # local header's name is only checked against the central one.
        alternate_raw_name: bytes | None = None
        unicode_name: bytes | None = None
        unicode_extra_fault: str | None = None
        if not is_utf8_flagged and entry.extra:
            if fields is None:
                fields = split_extra_fields(entry.extra)
            unicode_path = _unicode_path_name(fields, raw_name)
            unicode_name = unicode_path.name
            unicode_extra_fault = unicode_path.fault
            if unicode_name is not None:
                if self._names.guesses and not raw_name.isascii():
                    # Evidence for the other names, though the field decides this one.
                    self._sniff_unflagged_name(raw_name, decoded)
                name_source = unicode_name.decode("utf-8")
                if unicode_name != raw_name:
                    alternate_raw_name, raw_name = raw_name, unicode_name
        # Many tools write UTF-8 names without setting the UTF-8 flag (APPNOTE says
        # cp437), so cp437 would yield mojibake. With no authoritative signal (flag
        # clear and no Unicode Path field), prefer UTF-8 when the stored bytes are valid
        # UTF-8, else the caller's fallback encoding or cp437. A set flag over valid
        # UTF-8 is honored as-is (one the bytes refute returned above). ASCII bytes
        # decode identically under UTF-8 and cp437 — skip the sniff.
        fallback_encoding: str | None = None
        if not is_utf8_flagged and unicode_name is None and not raw_name.isascii():
            name_source, fallback_encoding = self._sniff_unflagged_name(
                raw_name, decoded
            )
        return _DecodedName(
            text=name_source,
            raw_name=raw_name,
            alternate_raw_name=alternate_raw_name,
            fallback_encoding=fallback_encoding,
            declared_encoding=None,
            unicode_extra_fault=unicode_extra_fault,
            unicode_path_used=unicode_name is not None,
        )

    def _sniff_unflagged_name(
        self, raw_name: bytes, cp437_decoded: str
    ) -> tuple[str, str | None]:
        """Decode an unflagged ZIP name: prefer valid UTF-8, else the caller's fallback
        encoding or the guess it asks for, else cp437, ZIP's own fallback.

        Returns ``(name, fallback_encoding)``: the codec the fallback used when the
        bytes are not valid UTF-8 (for the diagnostic), else ``None``. UTF-8 is
        self-validating, so a clean decode is strong evidence the bytes are UTF-8;
        legacy bytes that are coincidentally valid UTF-8 are the documented residual
        risk, and no fallback setting changes those names.
        """
        try:
            text = raw_name.decode("utf-8")
        except UnicodeDecodeError:
            return self._names.decode_path(raw_name) or (cp437_decoded, "cp437")
        self._names.note_utf8(raw_name, text)
        return text, None

    def decode_unflagged_comment(self, raw: bytes) -> str:
        """Decode a comment with no UTF-8 flag, or one whose name's bytes refute the flag,
        the way an unflagged name is decoded, but never guessed.

        A comment is not a name, so no ``member_name_fallback_encoding`` is reported.
        As for a name, ASCII skips the sniff (UTF-8 and cp437 agree on it), and the
        cp437 decode runs only when it is the answer.
        """
        if raw.isascii():
            return raw.decode("ascii")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            known = self._names.decode_text(raw)
            return raw.decode("cp437") if known is None else known[0]

    def _member_comment(
        self, entry: CentralEntry, fields: Sequence[ExtraField], name: _DecodedName
    ) -> tuple[str, _UnicodePath]:
        """Decode the non-empty comment of ``entry``, for ``from_entry``.

        Returns the text and what the Unicode Comment extra field said, whose
        ``fault`` the caller reports. ``name`` is the entry's decoded name: APPNOTE
        puts the member comment under the name's UTF-8 flag, so a flag the name's
        bytes refute is not trusted for the comment either.
        """
        comment = entry.comment
        if entry.flags & _ZIP_MASK_UTF8 and name.declared_encoding is None:
            return _decode_with_fallback(comment), _NO_UNICODE_PATH
        # A comment with bit 11 clear and an Info-ZIP Unicode Comment field (0x6375)
        # whose CRC matches the stored bytes takes the field's text, ahead of the
        # sniff and of the fallback, as 7-Zip does. The rule is the Unicode Path field's
        # for a name: the field is read only when bit 11 is clear, so a flag the name
        # refutes leaves both fields unread, as 7-Zip 23.01 does.
        unicode_comment = _NO_UNICODE_PATH
        if entry.extra and not entry.flags & _ZIP_MASK_UTF8:
            unicode_comment = _unicode_comment_text(fields, comment)
        text = (
            unicode_comment.name.decode("utf-8")
            if unicode_comment.name is not None
            else self.decode_unflagged_comment(comment)
        )
        return text, unicode_comment

    def _report_name_fallback(
        self, member: ArchiveMember, index: int, decoded_name: _DecodedName
    ) -> None:
        """Report a name decoded with a fallback encoding, and a set UTF-8 flag its
        bytes refute (``_report_entry``)."""
        codec = decoded_name.fallback_encoding
        assert codec is not None
        flagged = decoded_name.declared_encoding == "utf-8"
        self._reports.name_fallback_encoding(
            member,
            index,
            codec=codec,
            format_label="ZIP",
            why=(
                "has its UTF-8 flag set, but its bytes are not UTF-8"
                if flagged
                else "is not valid UTF-8 and has no UTF-8 flag"
            ),
        )
        if flagged:
            self._reports.name_encoding_mismatch(member, index, codec=codec)

    def _report_dropped_extra_fields(
        self,
        member: ArchiveMember,
        index: int,
        decoded_name: _DecodedName,
        unicode_comment: _UnicodePath,
        owner: _ZipOwner,
    ) -> None:
        """Report each malformed extra field the listing dropped: the Unicode Path,
        the Unicode Comment, the Unix owner (``_report_entry``)."""
        if decoded_name.unicode_extra_fault is not None:
            self._emit_extra_field_dropped(
                member,
                index,
                field="The Unicode Path extra field (0x7075)",
                record="unicode_path",
                tag=_ZIP_EXTRA_UNICODE_PATH,
                fault=decoded_name.unicode_extra_fault,
                outcome="the name was decoded from the header.",
            )
        if unicode_comment.fault is not None:
            self._emit_extra_field_dropped(
                member,
                index,
                field="The Unicode Comment extra field (0x6375)",
                record="unicode_comment",
                tag=_ZIP_EXTRA_UNICODE_COMMENT,
                fault=unicode_comment.fault,
                outcome="the comment was decoded from the header.",
            )
        if owner.fault is not None:
            owner_tag, owner_fault = owner.fault
            self._emit_extra_field_dropped(
                member,
                index,
                field=f"The Unix owner extra field (0x{owner_tag:04x})",
                record="unix_owner",
                tag=owner_tag,
                fault=owner_fault,
                outcome="the member has no owner ids.",
            )

    def _emit_extra_field_dropped(
        self,
        member: ArchiveMember,
        index: int,
        *,
        field: str,
        record: str,
        tag: int,
        fault: str,
        outcome: str,
    ) -> None:
        """Report a malformed extra field that ``from_entry`` dropped.

        ``field`` names it at the start of the message, ``outcome`` says what the
        member got instead, and ``record`` and ``tag`` identify it in the context.
        """
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED,
            message=(
                f"{field} of ZIP member {quoted(member.name)} is malformed and was "
                f"dropped ({fault}); {outcome}"
            ),
            context=MemberHeaderRecordContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                record=record,
                record_id=tag,
                reason=fault,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _emit_offset_wrapped(
        self, member: ArchiveMember, entry: CentralEntry, index: int
    ) -> None:
        """``ARCHIVE_OFFSET_WRAPPED`` for a member whose local header offset the walk
        corrected (``CentralDirectoryWalk``)."""
        # Both offsets as the directory counts them, without the stub's length.
        stored = entry.stored_offset
        corrected = stored + entry.offset_correction
        self._diagnostics_collector.emit(
            code=DiagnosticCode.ARCHIVE_OFFSET_WRAPPED,
            message=(
                f"ZIP member {quoted(member.name)} stores its local header offset as "
                f"{stored}, but the header is at {corrected}: the archive was written "
                "past 4 GiB without ZIP64, and the offset was corrected."
            ),
            context=OffsetWrapContext(
                archive_name=self._archive_name,
                format="zip",
                member_name=member.name,
                member_id=index,
                record="local_header",
                stored_offset=stored,
                corrected_offset=corrected,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _emit_size_wrapped(
        self, member: ArchiveMember, entry: CentralEntry, index: int
    ) -> None:
        """``MEMBER_SIZE_WRAPPED`` for a member of a macOS Archive Utility ZIP whose
        compressed size the walk measured, or whose size :func:`_wrapped_size` moved or
        left unknown."""
        stored_compressed = entry.compressed_size - entry.compressed_size_correction
        size = member.size
        stored = (
            f"ZIP member {quoted(member.name)} stores {stored_compressed} bytes "
            f"decoding to {entry.file_size}"
        )
        if size is None:
            # Nothing was found wrapped: the writer keeps only the low 32 bits, and
            # the compressed size allows a size past 4 GiB, whatever the archive's.
            message = (
                f"{stored}; macOS Archive Utility stores sizes modulo 2**32 and "
                f"{entry.compressed_size} bytes of deflate can decode to more than "
                "4 GiB, so the size is unknown until a read counts it."
            )
        else:
            message = (
                f"{stored}, but it holds {entry.compressed_size} bytes and decodes "
                f"to {size}: the archive was written past 4 GiB without ZIP64."
            )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_SIZE_WRAPPED,
            message=message,
            context=SizeWrapContext(
                archive_name=self._archive_name,
                format="zip",
                member_name=member.name,
                member_id=index,
                stored_compressed_size=stored_compressed,
                compressed_size=entry.compressed_size,
                stored_size=entry.file_size,
                size=size,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def _report_directory_by_attribute(
        self, member: ArchiveMember, index: int, stored_name: str
    ) -> None:
        """Report a directory known by its attributes alone, whose stored name has no
        final "/": other tools disagree on what it is."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_READERS_DISAGREE,
            message=(
                f"ZIP entry {quoted(stored_name)} is a directory by its "
                "attributes but its name has no final '/': it is listed as the "
                f"directory {quoted(member.name)}, as 7-Zip and bsdtar extract "
                "it; unzip and zipfile go by the name and write a file."
            ),
            context=ReaderDisagreementContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                shape="directory_attribute_without_slash",
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _check_unicode_path(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
        raw_name: bytes,
    ) -> None:
        """Report a Unicode Path extra field that makes readers name the entry
        differently (``_rival_unicode_path``); ``raw_name`` is the name used. In
        ``ARCHIVE_INTEGRITY_CODES``: ``STRICT`` refuses it."""
        rival = _rival_unicode_path(fields, entry.name, raw_name)
        if rival is None:
            return
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
            message=(
                f"ZIP central directory entry {quoted(member.name)} has a Unicode "
                "Path extra field in a shape no known writer stores; another reader "
                f"may name the entry {quoted(_stored_text(rival))}."
            ),
            context=HeaderAmbiguityContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                ambiguity="unicode_path",
                field="name",
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _check_undeferred_zip64(
        self,
        member: ArchiveMember,
        index: int,
        entry: CentralEntry,
        fields: Sequence[ExtraField],
    ) -> None:
        """Report a ZIP64 extra field whose values differ from the entry's, when no
        field of the entry defers to it (``CentralEntry.undeferred_offset``). The
        entry's values are used, as APPNOTE, stdlib and unzip read them; a reader that
        takes the field anyway lists another size or reads other bytes. In
        ``ARCHIVE_INTEGRITY_CODES``: ``STRICT`` refuses it. The first ZIP64 field is
        the one such a reader takes."""
        for field in fields:
            if field.tag == _ZIP_EXTRA_ZIP64:
                # Stored values throughout: the walk may have corrected the offset
                # and, for macOS Archive Utility, the compressed size. That writer's
                # blob is its UX field alone (written_by_archive_utility), so the
                # size correction cannot meet a ZIP64 field today; taking it off
                # keeps the comparison on stored values regardless.
                unused = unused_zip64_values(
                    field.data,
                    file_size=entry.file_size,
                    compressed_size=(
                        entry.compressed_size - entry.compressed_size_correction
                    ),
                    header_offset=entry.undeferred_offset,
                )
                break
        else:
            return
        if not unused:
            return
        values = "; ".join(
            f"{name} {value} where the entry stores {stored}"
            for name, stored, value in unused
        )
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_AMBIGUOUS,
            message=(
                f"ZIP central directory entry {quoted(member.name)} has a ZIP64 "
                f"extra field that gives {values}. No field of the entry defers to "
                "the ZIP64 field, so the entry's values are used, as unzip and "
                "zipfile read them; a reader that takes the ZIP64 field anyway "
                "lists another size or reads other bytes."
            ),
            context=HeaderAmbiguityContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                ambiguity="zip64_unused",
                field=unused[0][0],
                more_fields=len(unused) - 1,
            ),
            member=member,
            attach_to_member=True,
            logger=integrity_logger,
        )

    def _report_directory_data_unchecked(
        self, member: ArchiveMember, index: int, size: int
    ) -> None:
        """Report a directory with data and a CRC-32 field of 0, the usual value for a
        directory: no digest checks the bytes a read delivers."""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.DIGEST_UNVERIFIABLE,
            message=(
                f"Directory {quoted(member.name)} declares {size} "
                "bytes of data but its CRC-32 field is 0, a directory's "
                "conventional value; the bytes a read delivers are not "
                "checked against any digest."
            ),
            context=DigestContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=index,
                algorithm="crc32",
                reason="no_integrity_anchor",
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )

    def emit_local_header_differs(
        self,
        member: ArchiveMember,
        member_id: int | None,
        *,
        field: Literal["name", "method", "crc32", "offset", "size"],
        message: str,
        member_name: str | None = None,
        local_name: bytes | None = None,
        local_crc32: int | None = None,
        local_method: int | None = None,
        central_method: int | None = None,
        local_offset: int | None = None,
        central_offset: int | None = None,
    ) -> None:
        """Report that the local header of ``member`` disagrees with its central
        directory entry on ``field``; the ``local_*`` and ``central_*`` values that
        apply to ``field`` go into the context. ``member_name`` is the name the
        listing shows, when it is not ``member``'s own."""
        self._diagnostics_collector.emit(
            code=_LOCAL_HEADER_CODES[field],
            message=message,
            context=LocalHeaderContext(
                archive_name=self._archive_name,
                member_name=member.name if member_name is None else member_name,
                member_id=member_id,
                field=field,
                local_raw_name_base64=raw_name_to_base64(local_name),
                local_crc32=local_crc32,
                local_method=local_method,
                central_method=central_method,
                local_offset=local_offset,
                central_offset=central_offset,
            ),
            member=member,
            attach_to_member=True,
            logger=logger,
        )
