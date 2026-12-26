"""ZIP extra fields and the member metadata they carry.

A leaf module at run time: apart from a type-only import of ``CentralEntry``, it
imports nothing from the rest of the ZIP backend, so the parser, the local-header walk,
the AES stage and the reader can all import it.

- The extra-field walk: :class:`ExtraField`, :func:`split_extra_fields` and its lazy
  twin :func:`iter_extra_fields`.
- The tags archivey knows, and which of them are part of the ZIP structure.
- Timestamps (DOS stamp, NTFS, PKWARE / Info-ZIP Unix, Extended Timestamp), the Unix
  owner fields, the Info-ZIP Unicode Path and Unicode Comment fields, and the fields
  archivey took nothing from.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Collection, Iterator, Sequence
from datetime import datetime
from functools import lru_cache
from typing import TYPE_CHECKING, NamedTuple

from archivey.internal.timestamps import (
    TimestampIssue,
    filetime_to_datetime,
    unix32_to_datetime,
)
from archivey.terminal import quoted
from archivey.types import CreateSystem

if TYPE_CHECKING:
    from archivey.internal.backends.zip.parser import CentralEntry

_FIELD_HEADER = struct.Struct("<HH")
_new_tuple = tuple.__new__


class ExtraField(NamedTuple):
    # Also built positionally (split_extra_fields); test_zip_aes pins this order.
    tag: int
    data: bytes
    complete: bool  # False: the declared size ran past the end of the blob


def iter_extra_fields(extra: bytes) -> Iterator[ExtraField]:
    """Yield each field of a ZIP extra-field blob lazily, as
    :func:`split_extra_fields` returns them.

    For callers that stop at the first match (the ZIP64 and AES probes): a blob can
    hold 16 000 fields, and splitting all of them to find the first costs thousands of
    times more. ``test_zip_aes`` checks that the two walks agree.
    """
    end_of_blob = len(extra)
    pos = 0
    while pos + 4 <= end_of_blob:
        tag, size = _FIELD_HEADER.unpack_from(extra, pos)
        start = pos + 4
        pos = start + size
        yield ExtraField(tag, extra[start:pos], pos <= end_of_blob)


def split_extra_fields(extra: bytes) -> tuple[ExtraField, ...]:
    """Every field of a ZIP extra-field blob, AES or not.

    It is the walk every ZIP extra-field parser that reads all the fields uses;
    :func:`iter_extra_fields` is its lazy twin for callers that stop early. The
    listing splits a member's blob once and reads the fields for its name, times,
    owner and leftovers.

    A last field whose declared size runs past the blob comes back with the bytes
    that are there and ``complete`` false; each caller decides what that means (the
    Unicode Path field reports it as malformed). Trailing bytes too short for a header
    are ignored.
    """
    if not extra:
        return ()
    fields: list[ExtraField] = []
    end_of_blob = len(extra)
    pos = 0
    while pos + 4 <= end_of_blob:
        tag, size = _FIELD_HEADER.unpack_from(extra, pos)
        start = pos + 4
        pos = start + size
        # tuple.__new__ directly: the NamedTuple constructor adds a Python call. The
        # order is ExtraField's, pinned by test_zip_aes.
        fields.append(
            _new_tuple(  # pyrefly: ignore[bad-specialization]  # a NamedTuple is a tuple
                ExtraField, (tag, extra[start:pos], pos <= end_of_blob)
            )
        )
    return tuple(fields)


# The extra-field tags archivey reads. PKWARE Strong Encryption: the algorithm of a
# strongly encrypted member.
_ZIP_EXTRA_STRONG_ENCRYPTION = 0x0017
# Info-ZIP Unicode Path extra field: the name as UTF-8, tied to the header's name bytes
# by their CRC-32 (`_unicode_path_name`).
_ZIP_EXTRA_UNICODE_PATH = 0x7075
#: That tag as an extra blob stores it: a blob without these bytes has no such field.
_UNICODE_PATH_TAG = b"up"
# Info-ZIP Unicode Comment extra field: a member comment as UTF-8, tied to the
# header's comment bytes by their CRC-32 (`_unicode_comment_text`).
_ZIP_EXTRA_UNICODE_COMMENT = 0x6375
# ZIP64 extended information: the 64-bit sizes and offset, which the parser applies.
_ZIP_EXTRA_ZIP64 = 0x0001
# NTFS extra field: modification, access and creation FILETIMEs (`_zip_timestamps`).
_ZIP_EXTRA_NTFS = 0x000A
# Info-ZIP Extended Timestamp: Unix times, flagged present (`_zip_timestamps`).
_ZIP_EXTRA_EXTENDED_TIMESTAMP = 0x5455
# The DOS date word of 2038-01-18, the day from which unzip 6.00 reads a 32-bit Unix
# time with its top bit set as a time after 2038 (`_zip_timestamps`).
_DOS_DATE_2038_01_18 = (2038 - 1980) << 9 | 1 << 5 | 18
# WinZip AES: the encryption strength and the real compression method.
_ZIP_EXTRA_WINZIP_AES = 0x9901


# Hosts whose stored creation time is a birth time. The same four as ``zip.reader``'s
# _DOS_ATTRIBUTE_SYSTEMS today, kept apart on purpose: a host added there for its
# attribute or separator rules is not a birth-time host until someone says so, since
# its creation time would otherwise flow into ``created``.
_ZIP_BIRTH_TIME_HOSTS: frozenset[CreateSystem] = frozenset(
    {
        CreateSystem.FAT,
        CreateSystem.OS2_HPFS,
        CreateSystem.WINDOWS_NTFS,
        CreateSystem.VFAT,
    }
)


def dos_fields(d: int, t: int) -> tuple[int, int, int, int, int, int]:
    """Unvalidated fields of a DOS date and time, including invalid stamps."""
    return (
        (d >> 9) + 1980,
        (d >> 5) & 0xF,
        d & 0x1F,
        t >> 11,
        (t >> 5) & 0x3F,
        (t & 0x1F) * 2,
    )


@lru_cache(maxsize=64)
def _dos_modified(date: int, time: int) -> datetime | None:
    """A DOS stamp as a ``datetime``, cached process-wide (every reader shares it).

    Safe to share: a pure function of the two words, and ``datetime`` is
    immutable. ``(0, 0)`` is the no-timestamp stamp and gives ``None``. An
    invalid stamp raises ``ValueError``, and ``lru_cache`` keeps no exceptions,
    so the caller reports each member that has one. Do not catch it here: a
    cached ``None`` would leave every later member with that stamp unreported.
    """
    if date == 0 and time == 0:
        return None
    return datetime(*dos_fields(date, time))


def _zip_timestamps(
    entry: CentralEntry, member_name: str, fields: Sequence[ExtraField]
) -> tuple[
    datetime | None,
    datetime | None,
    datetime | None,
    datetime | None,
    list[TimestampIssue],
    tuple[int, ...],
]:
    """Return ``(modified, accessed, ntfs_ctime, ut_ctime, issues, used_tags)`` for a
    member, ``used_tags`` being the extra fields a time the member keeps came from:
    a field whose every time a higher layer replaced is not among them.

    Sources, lowest to highest precedence (each layer overrides only the times it
    actually carries):

    1. The DOS ``date_time``: a 2-second-granularity local wall-clock modification time
       (naive ``datetime``; ``None`` for the "no timestamp" sentinel year 1980).
    2. An NTFS extra field (0x000A): three 64-bit FILETIMEs (modification, access,
       creation) in 100 ns UTC ticks since 1601; zero means "not set". Written by
       Windows tools (e.g. 7-Zip).
    3. A PKWARE Unix (0x000D) or Info-ZIP old Unix (0x5855) extra field: access then
       modification time, each a 32-bit Unix time in UTC, then (local header only) the
       owner ids. macOS ditto and Archive Utility write only 0x5855. As unzip 6.00 reads
       it (measured, dev-docs/formats/zip.md §6 Decisions), it is ignored in a blob that
       holds an Extended Timestamp, or after an Info-ZIP Unix type 2 or new Unix field
       (0x7855, 0x7875), the rule ``_zip_owner`` applies to its ids; of several, the
       last one long enough for both times counts.
    4. An Extended Timestamp extra field (0x5455): real Unix timestamps, its flags byte
       signaling which of modification/access/"creation" follow (in that order), each a
       signed 32-bit Unix time interpreted as UTC. The central directory typically
       carries only the modification time even when the flags advertise more.

    A Unix time of 3 or 4 with its top bit set is a time after 2038-01-19 when the
    entry's DOS date is 2038-01-18 or later, as unzip 6.00 reads it, and a time
    before 1970 otherwise.

    The two "creation" times come back raw, apart from each other: ``ntfs_ctime``
    from the NTFS field and ``ut_ctime`` from the Extended Timestamp's third time.
    Whether either is a birth time depends on the writer, not the field, so the caller
    decides (``_zip_created``).

    ``member_name`` names the member in the issue messages; ``fields`` is
    ``entry.extra`` split (``split_extra_fields``).
    """
    issues: list[TimestampIssue] = []
    try:
        modified = _dos_modified(entry.dos_date, entry.dos_time)
    except ValueError:
        date_time = entry.date_time
        issues.append(
            TimestampIssue(
                field="mtime",
                source="dos",
                value_repr=repr(date_time),
                message=(
                    f"Invalid ZIP date_time for {quoted(member_name)}: {date_time!r}"
                ),
            )
        )
        modified = None
    accessed: datetime | None = None
    ntfs_ctime: datetime | None = None
    ut_ctime: datetime | None = None

    # One scan collecting the timestamp extra fields, applied afterwards in precedence
    # order (NTFS, then Unix, then Extended Timestamp) regardless of their order in the
    # blob. Empty extra is the common case (zipfile.writestr / many tools) — skip it.
    ntfs_field: bytes | None = None
    ut_field: bytes | None = None
    unix_field: ExtraField | None = None
    newer_unix = False
    # The extra field each time came from, None for the DOS stamp or no time.
    modified_from: int | None = None
    accessed_from: int | None = None
    if not fields:
        return modified, accessed, ntfs_ctime, ut_ctime, issues, ()
    # A cut-short field is read for what it carries: the NTFS and UT walks below
    # check every read against the field's actual length.
    for field in fields:
        tag = field.tag
        if tag == _ZIP_EXTRA_NTFS and ntfs_field is None:
            ntfs_field = field.data
        elif tag == _ZIP_EXTRA_EXTENDED_TIMESTAMP and field.data and ut_field is None:
            ut_field = field.data
        elif tag in (_OWNER_TAG_INFOZIP_NEW_UNIX, _OWNER_TAG_INFOZIP_UNIX2):
            newer_unix = True
        elif (
            tag in (_OWNER_TAG_PKWARE_UNIX, _OWNER_TAG_INFOZIP_OLD_UNIX)
            and len(field.data) >= _UNIX_TIMES_LEN
            and not newer_unix
        ):
            unix_field = field

    if ntfs_field is not None:
        # Layout: 4 reserved bytes, then (tag, size) attributes; tag 1 carries the three
        # FILETIMEs. Malformed/short fields are skipped rather than failing the listing.
        cursor = 4
        while cursor + 4 <= len(ntfs_field):
            attr_tag, attr_size = struct.unpack_from("<HH", ntfs_field, cursor)
            cursor += 4
            if (
                attr_tag == 0x0001
                and attr_size >= 24
                and cursor + 24 <= len(ntfs_field)
            ):
                mtime, atime, ctime = struct.unpack_from("<QQQ", ntfs_field, cursor)
                for value, field_name in (
                    (mtime, "mtime"),
                    (atime, "atime"),
                    (ctime, "ctime"),
                ):
                    dt, issue = filetime_to_datetime(
                        value, member_name, field=field_name
                    )
                    if issue is not None:
                        issues.append(issue)
                    if dt is None:
                        continue
                    if field_name == "mtime":
                        modified, modified_from = dt, _ZIP_EXTRA_NTFS
                    elif field_name == "atime":
                        accessed, accessed_from = dt, _ZIP_EXTRA_NTFS
                    else:
                        ntfs_ctime = dt
                break
            cursor += attr_size

    # A 32-bit Unix time with its top bit set is before 1970 or after 2038-01-19, and
    # the field does not say which. unzip 6.00 takes the entry's DOS date for it
    # (measured, dev-docs/formats/zip.md §6 Decisions): from 2038-01-18 on, a day
    # early since the DOS stamp is local time, the value is read unsigned.
    after_2038 = entry.dos_date >= _DOS_DATE_2038_01_18

    def unix_time(seconds: int) -> datetime:
        """``seconds``, a signed 32-bit field's value, as the time it stands for."""
        if seconds < 0 and after_2038:
            seconds += 1 << 32
        # Every value the field can hold, read either way, is a valid datetime on
        # every platform, and a pre-1970 date is legitimate.
        return unix32_to_datetime(seconds)

    if unix_field is not None and ut_field is None:
        atime, mtime = struct.unpack_from("<ii", unix_field.data)
        accessed = unix_time(atime)
        modified = unix_time(mtime)
        accessed_from = modified_from = unix_field.tag

    if ut_field is not None:
        flags = ut_field[0]
        cursor = 1
        for bit in (0x01, 0x02, 0x04):
            if flags & bit and cursor + 4 <= len(ut_field):
                ts = int.from_bytes(
                    ut_field[cursor : cursor + 4], "little", signed=True
                )
                cursor += 4
                when = unix_time(ts)
                if bit == 0x01:
                    modified, modified_from = when, _ZIP_EXTRA_EXTENDED_TIMESTAMP
                elif bit == 0x02:
                    accessed, accessed_from = when, _ZIP_EXTRA_EXTENDED_TIMESTAMP
                else:
                    ut_ctime = when

    # A field counts as read only for a time it still gives once every layer has run;
    # the creation slot takes the Extended Timestamp's time over the NTFS one
    # (``_zip_created``).
    creation_from = (
        _ZIP_EXTRA_EXTENDED_TIMESTAMP
        if ut_ctime is not None
        else _ZIP_EXTRA_NTFS
        if ntfs_ctime is not None
        else None
    )
    used: tuple[int, ...] = ()
    for tag in (modified_from, accessed_from, creation_from):
        if tag is not None and tag not in used:
            used += (tag,)
    return modified, accessed, ntfs_ctime, ut_ctime, issues, used


# Extra fields that record a Unix owner: Info-ZIP's "new Unix" field (variable-width
# ids), its "Unix type 2" (16-bit ids), PKWARE's Unix field and Info-ZIP's old "Unix"
# field (both 16-bit ids after two times, the same layout). ``_zip_owner`` reads them
# as unzip 6.00 does.
_OWNER_TAG_INFOZIP_NEW_UNIX = 0x7875
_OWNER_TAG_INFOZIP_UNIX2 = 0x7855
_OWNER_TAG_PKWARE_UNIX = 0x000D
_OWNER_TAG_INFOZIP_OLD_UNIX = 0x5855
# The id widths unzip reads from the new Unix field; Info-ZIP writes 4 bytes.
_NEW_UNIX_ID_SIZES = frozenset((2, 4, 8))
# The two times every PKWARE or old Info-ZIP Unix field starts with; the ids follow.
_UNIX_TIMES_LEN = 8


class _ZipOwner(NamedTuple):
    """What a member's owner extra fields give.

    ``ids`` is ``(uid, gid)``, or ``None``; ``tag`` is the field they came from.
    ``fault`` is ``(tag, reason)`` when there are no ids because a field was damaged;
    the reader drops it and reports that.
    """

    ids: tuple[int, int] | None
    fault: tuple[int, str] | None = None
    tag: int | None = None


_NO_OWNER = _ZipOwner(None)


def _zip_owner(fields: Sequence[ExtraField]) -> _ZipOwner:
    """The owner ids an extra field's ``fields`` record, read as unzip 6.00 reads them.

    The fields are read in blob order (measured with ``unzip -X`` as root, see
    dev-docs/formats/zip.md §6):

    - A ``0x7875`` or ``0x7855`` decides the owner afresh, readable or not: the ids are
      its own, or none. A ``0x7855`` after a ``0x7875`` is ignored.
    - A PKWARE or old Info-ZIP field is ignored after either of them. Otherwise one
      that holds ids replaces the earlier ids, and one that does not changes nothing.

    Not damage, so not reported: a field holding only what its central directory copy
    holds (an empty ``0x7855``, a PKWARE or old Info-ZIP field with its two times only;
    those hold their ids in local headers only, which listing does not read), and a
    ``0x7875`` of a version other than 1. Either still decides as above. No ZIP field
    records the owner's names.
    """
    if not fields:
        return _NO_OWNER
    ids: tuple[int, int] | None = None
    ids_tag: int | None = None
    fault: tuple[int, str] | None = None
    # 0: no newer field seen; 1: a 0x7855; 2: a 0x7875.
    newer = 0
    # Once a 0x7875 is seen the last one decides, so its owner is the answer as is.
    newest: _ZipOwner | None = None
    for field in fields:
        tag = field.tag
        data = field.data
        if tag == _OWNER_TAG_INFOZIP_NEW_UNIX:
            newer = 2
            newest = (
                _cached_new_unix_owner(data, field.complete)
                if len(data) <= _NEW_UNIX_CACHED_LEN
                else _new_unix_owner(data, field.complete)
            )
        elif tag == _OWNER_TAG_INFOZIP_UNIX2:
            if newer == 2:
                continue
            newer = 1
            ids = None
            if not field.complete:
                fault = (tag, "cut_short")
            elif len(data) == 4:
                ids, fault, ids_tag = struct.unpack_from("<HH", data), None, tag
            else:
                fault = (tag, "wrong_size") if data else None
        elif tag in (_OWNER_TAG_PKWARE_UNIX, _OWNER_TAG_INFOZIP_OLD_UNIX):
            if newer:
                continue
            if field.complete and len(data) >= _UNIX_TIMES_LEN + 4:
                ids, fault = struct.unpack_from("<HH", data, _UNIX_TIMES_LEN), None
                ids_tag = tag
            elif ids is None and (not field.complete or len(data) != _UNIX_TIMES_LEN):
                fault = (tag, "cut_short" if not field.complete else "too_short")
    if newest is not None:
        return newest
    if ids is not None:
        return _ZipOwner((ids[0], ids[1]), tag=ids_tag)
    return _NO_OWNER if fault is None else _ZipOwner(None, fault)


def _new_unix_owner(data: bytes, complete: bool) -> _ZipOwner:
    """The ids in an Info-ZIP new Unix field (``0x7875``) holding ``data``.

    Layout: version (1), uid size, uid, gid size, gid, each id little-endian.
    """
    tag = _OWNER_TAG_INFOZIP_NEW_UNIX
    if not complete:
        return _ZipOwner(None, (tag, "cut_short"))
    if not data:
        return _ZipOwner(None, (tag, "too_short"))
    if data[0] != 1:
        return _NO_OWNER
    if len(data) < 3:
        return _ZipOwner(None, (tag, "too_short"))
    uid_size = data[1]
    gid_at = 2 + uid_size
    if gid_at >= len(data):
        return _ZipOwner(None, (tag, "too_short"))
    gid_size = data[gid_at]
    end = gid_at + 1 + gid_size
    if end > len(data):
        return _ZipOwner(None, (tag, "too_short"))
    if uid_size not in _NEW_UNIX_ID_SIZES or gid_size not in _NEW_UNIX_ID_SIZES:
        return _ZipOwner(None, (tag, "id_size"))
    uid = int.from_bytes(data[2:gid_at], "little")
    gid = int.from_bytes(data[gid_at + 1 : end], "little")
    return _ZipOwner((uid, gid), tag=tag)


# The members of one archive mostly share an owner, so mostly share the field's bytes.
# Only fields a writer could produce are cached (19 bytes at most: version, two sizes,
# two 8-byte ids): hashing a long hostile field costs more than parsing it, and the
# cache would keep its bytes for the life of the process.
_NEW_UNIX_CACHED_LEN = 19
_cached_new_unix_owner = lru_cache(maxsize=64)(_new_unix_owner)


# Fields that are part of the ZIP structure rather than a record about the member: the
# ZIP64 sizes (applied by the parser), WinZip AES and PKWARE Strong Encryption. They
# never appear among the unparsed fields.
_STRUCTURAL_EXTRA_TAGS = frozenset(
    (_ZIP_EXTRA_ZIP64, _ZIP_EXTRA_WINZIP_AES, _ZIP_EXTRA_STRONG_ENCRYPTION)
)


def _unparsed_extra_fields(
    fields: Sequence[ExtraField], used_tags: Collection[int]
) -> dict[int, bytes] | None:
    """The central extra fields archivey took nothing from, by tag, or ``None``.

    ``used_tags`` names the fields a value was taken from. A field archivey knows
    but took nothing from (malformed, or a Unicode Path field about another name) is
    unparsed too, so a caller can see what was ignored. Of several fields with one
    tag, the first is kept; a tag any copy of which was used is left out.
    """
    unparsed: dict[int, bytes] | None = None
    for field in fields:
        tag = field.tag
        if tag in _STRUCTURAL_EXTRA_TAGS or tag in used_tags:
            continue
        if unparsed is None:
            unparsed = {tag: field.data}
        else:
            unparsed.setdefault(tag, field.data)
    return unparsed


def _zip_created(
    create_system: CreateSystem,
    ntfs_ctime: datetime | None,
    ut_ctime: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    """Split a member's stored creation time into ``(created, ctime)``.

    The writer's host decides what the time means, not the field that carries it: on
    Linux and macOS, 7-Zip and p7zip fill the NTFS creation FILETIME from st_ctime and
    libarchive fills the Extended Timestamp's third time from it; on Windows the same
    writers store the birth time. A FAT, OS/2, NTFS or VFAT host stores a birth time.
    Any other host, unknown included, has its time reported as ``ctime`` and ``created``
    left None, as RAR does for an unknown ``host_os``. Measured per writer and OS in
    dev-docs/investigations/writer-timestamp-slots.md.

    One measured writer loses a birth time this way: libarchive on Windows stamps host
    3 but stores the birth time. It lands in ``ctime``, so ``created`` can
    miss a birth time but never holds st_ctime.

    The Extended Timestamp wins when both are present, the same precedence
    ``_zip_timestamps`` gives it for the other times.
    """
    stored = ut_ctime if ut_ctime is not None else ntfs_ctime
    if stored is None:
        return None, None
    if create_system in _ZIP_BIRTH_TIME_HOSTS:
        return stored, None
    return None, stored


def _zip_timestamp_field(create_system: CreateSystem, slot: str) -> str:
    """The ``ArchiveMember`` field a stored time slot would have filled.

    The creation slot is ``created`` or ``ctime`` by host, as in :func:`_zip_created`.
    That field may still hold a value from a lower-precedence layer, such as the DOS
    stamp under a bad NTFS modification time.
    """
    if slot == "ctime":
        return "created" if create_system in _ZIP_BIRTH_TIME_HOSTS else "ctime"
    return {"mtime": "modified", "atime": "accessed"}[slot]


class _UnicodePath(NamedTuple):
    """What the first Info-ZIP Unicode extra field of a name or comment says: the
    Unicode Path field (0x7075) or the Unicode Comment field (0x6375).

    ``name`` is the UTF-8 text when the field gives it. ``fault`` says why a field that
    should have given it could not, when it is malformed rather than merely not about
    these bytes; the reader drops it and reports that.
    """

    name: bytes | None = None
    fault: str | None = None


_NO_UNICODE_PATH = _UnicodePath()


def _unicode_path_name(
    fields: Sequence[ExtraField], stored_name: bytes
) -> _UnicodePath:
    """Read the Info-ZIP Unicode Path extra field (0x7075) of a name, if any."""
    return _info_zip_unicode_field(
        fields, _ZIP_EXTRA_UNICODE_PATH, stored_name, what="name"
    )


def _local_field_renames(stored: bytes, local: bytes, central: bytes) -> bool:
    """Whether a local header's Unicode Path field gives another name than the
    directory: both headers hold the ``stored`` bytes, the field makes the local one
    ``local``, and the directory's name is ``central``.

    A field in the local header alone that gives a non-ASCII name says nothing against
    the directory: it is what the field is for.
    """
    if local in (stored, central):
        return False
    return central != stored or local.isascii()


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _rival_unicode_path(
    fields: Sequence[ExtraField], stored_name: bytes, used: bytes
) -> bytes | None:
    """The name another reader takes, when a Unicode Path extra field (0x7075) about
    ``stored_name`` lets readers name the entry differently; ``None`` when all agree
    or the field is there for its purpose. ``used`` is the name archivey takes.

    Writers store one version 1 field, with no UTF-8 flag, for a name that is not
    ASCII; an ASCII stored name is then a stand-in for it (``#U00e9``, ``?``). Two
    shapes have no such reason:

    - a field about these bytes gives another name than ``used``: an unknown version,
      a second field, or a field beside a UTF-8 flag, each of which some reader takes;
    - the field gives an ASCII name, other than the stored one, which needs no field;
      a reader without the field does not see it.

    A field whose CRC does not match is stale, not a rival: readers that know the
    field check it. One that is not UTF-8 names nothing, and is reported as malformed
    where it is consulted.
    """
    for field in fields:
        if (
            field.tag == _ZIP_EXTRA_UNICODE_PATH
            and field.complete
            and len(field.data) > 5
            and field.data[5:] != used
            and struct.unpack_from("<I", field.data, 1)[0] == zlib.crc32(stored_name)
            and _is_utf8(field.data[5:])
        ):
            return field.data[5:]
    if used != stored_name and used.isascii():
        return stored_name
    return None


def _unicode_comment_text(
    fields: Sequence[ExtraField], stored_comment: bytes
) -> _UnicodePath:
    """Read the Info-ZIP Unicode Comment extra field (0x6375) of a member comment."""
    return _info_zip_unicode_field(
        fields, _ZIP_EXTRA_UNICODE_COMMENT, stored_comment, what="comment"
    )


def _info_zip_unicode_field(
    fields: Sequence[ExtraField], tag: int, stored: bytes, *, what: str
) -> _UnicodePath:
    """Read the first Info-ZIP Unicode extra field ``tag`` about ``stored``.

    Both fields (0x7075 for a name, 0x6375 for a member comment) are version 1, a
    CRC-32 of the header's bytes, then the text as UTF-8. The CRC ties the field to
    ``stored``, so a tool that changed the name or comment without updating the field
    leaves a stale field that does not match. Only the first such field counts, as in
    7-Zip. A stale field and an unknown version are not about these bytes and are
    ignored like any unknown record. A field too short for its version and CRC, one
    the extra field's end cuts short, or one whose CRC matches but whose text is empty
    or not UTF-8, is malformed: it gives nothing, and the caller reports it as a
    dropped record. ``what`` names the text in the fault (``name`` or ``comment``).
    """
    for extra_field in fields:
        if extra_field.tag != tag:
            continue
        field = extra_field.data
        if len(field) < 5:
            return _UnicodePath(
                fault=f"{len(field)} bytes, shorter than its version and {what} CRC"
            )
        if field[0] != 1 or struct.unpack_from("<I", field, 1)[0] != zlib.crc32(stored):
            return _NO_UNICODE_PATH
        if not extra_field.complete:
            return _UnicodePath(
                fault="its CRC matches but the extra field ends inside it"
            )
        text = field[5:]
        if not text:
            return _UnicodePath(fault=f"its CRC matches but it holds no {what}")
        try:
            text.decode("utf-8")
        except UnicodeDecodeError:
            return _UnicodePath(
                fault=f"its CRC matches but its {what} is not valid UTF-8"
            )
        return _UnicodePath(name=text)
    return _NO_UNICODE_PATH
