"""The RAR5 header walk.

Reads the vint-framed RAR5 block sequence (MAIN / FILE / SERVICE / ENCRYPTION / ENDARC)
into :class:`~.headers.RarArchive` rows: the FILE block and its extra records
(encryption, hash, times, version, redirect, owner), encrypted-header passwords, the
stored comment, and the quick-open (QO) fast path that lists from the FILE header copies
the MAIN locator points at. :mod:`.parser` starts the walk; :mod:`.headers` holds what
it shares with the RAR 1.5-4 walk.

When a stored unencrypted QO is reachable from the locator, listing parses those copies,
seeks back to after MAIN, and walks. A FILE whose offset is in QO is emitted from the
copy and skipped (consecutive cached spans chain in memory, then one seek). ``CMT``
after MAIN is a normal SERVICE on that walk. FILE after QO is kept. Encrypted headers
are decrypted through :mod:`.crypto`, which uses :mod:`archivey.internal.streams.crypto`
(never ``cryptography`` directly).
"""

from __future__ import annotations

import hashlib
import hmac
import io
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, BinaryIO, Literal

from archivey.exceptions import (
    CorruptionError,
    EncryptionError,
    TruncatedError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal.backends.rar.crypto import (
    _RAR_MAX_KDF_SHIFT,
    RarKdfCache,
    _HeaderDecryptStream,
    _rar5_s2k,
    aes_cbc_decrypt,
    rar5_data_key,
    rar5_hash_key,
)
from archivey.internal.backends.rar.headers import (
    _MAX_DAMAGED_HEADER_CHAIN,
    _MAX_SEEK,
    _PRIVATE_WALK_ERRORS,
    _RAR3_FILE_PASSWORD,
    _RAR3_M0,
    _RAR5_KNOWN_REDIRECTS,
    _RAR5_XREDIR_FILE_COPY,
    _RAR5_XREDIR_HARD_LINK,
    _RAR5_XREDIR_UNIX_SYMLINK,
    _RAR5_XREDIR_WINDOWS_JUNCTION,
    _RAR5_XREDIR_WINDOWS_SYMLINK,
    NEED_FIRST_VOLUME_MSG,
    RAR5_ENCRYPTION_RECORD,
    RAR5_ID,
    RAR5_QO_UNMATCHED_COPIES,
    DamagedServiceHeader,
    ForwardMember,
    RarArchive,
    RarEncryptionInfo,
    RarFound,
    RarMemberInfo,
    RarOwner,
    TrailingData,
    _add_damage,
    _append_damaged_service_header,
    _append_member,
    _archive_offset,
    _comment_digest_matches,
    _crc32,
    _crc_damaged_service_header,
    _damaged_header,
    _emit_file_member,
    _emit_walked_member,
    _followed_damaged_header,
    _forward_hold_note,
    _header_failure,
    _load_byte,
    _load_bytes,
    _load_le32,
    _lost_start_text,
    _MemberList,
    _no_header,
    _only_zeros_after,
    _packed_span_end,
    _public_walk_error,
    _Rar5Block,
    _RarEndBlockCrcError,
    _RarHeaderCrcError,
    _RarHeaderCutError,
    _RarHeaderSizeError,
    _RarSalvage,
    _read_comment,
    _Readable,
    _require_exact,
    _salvaged_damage,
    _scan_after_end_block,
    _seek_after_packed,
    _seek_to,
    _settle_damaged_split_after,
    _settle_unknown_stored_size,
    _solid_damage_after,
    _span_in_file,
    _unreadable_encryption,
)
from archivey.internal.backends.rar.unar import walk_solid_start
from archivey.internal.excluded_libraries import NO_EXCLUSIONS, LibrariesOff
from archivey.internal.password import wrong_password_error
from archivey.internal.streams.streamtools import read_exact
from archivey.internal.timestamps import (
    TimestampIssue,
    filetime_to_datetime,
    unix32_to_datetime,
)

if TYPE_CHECKING:
    from archivey.internal.salvage import HeaderSearch


_RAR5_MAX_HEADER = 2 * 1024 * 1024


# Most FILE extras are a handful of records (encryption, hash, time, version,
# redir, owner). Each skipped record is one retained tuple plus one diagnostic,
# and ``max_members`` cannot see that — it is one member. After this many the
# extra area is junk and the walk stops. Structural, not a ListingLimits
# field: a caller cannot usefully raise a "more skipped extras" budget.
_MAX_SKIPPED_HEADER_RECORDS = 16


# The ``record`` of the ``skipped_header_records`` entry for bytes between a RAR5
# header's fixed fields and its declared extra area. They are not a record, so the
# reader words that diagnostic on its own.
RAR5_UNPLACED_BYTES = "unplaced bytes"


# RAR5 block types / flags
_RAR5_MAIN = 1


_RAR5_FILE = 2


_RAR5_SERVICE = 3


_RAR5_ENCRYPTION = 4


_RAR5_ENDARC = 5


_RAR5_FLAG_EXTRA = 0x01


_RAR5_FLAG_DATA = 0x02


_RAR5_FLAG_SPLIT_BEFORE = 0x08


_RAR5_FLAG_SPLIT_AFTER = 0x10


_RAR5_MAIN_ISVOL = 0x01


_RAR5_MAIN_HAS_VOLNR = 0x02


_RAR5_MAIN_SOLID = 0x04


_RAR5_FILE_ISDIR = 0x01


_RAR5_FILE_HAS_MTIME = 0x02


_RAR5_FILE_HAS_CRC32 = 0x04


# The unpacked size is unknown: ``rar a -v -si`` sets it on each part of a member read
# from stdin but the last, which carries the size once the input has ended. ``unrar``
# lists the size as "?" and reads such a member to the end of its packed data.
_RAR5_FILE_UNKNOWN_SIZE = 0x08


_RAR5_COMPR_SOLID = 0x40


_RAR5_DICT_BASE = 0x20000


_RAR5_DICT_SHIFT = 10


_RAR5_ALGO_MASK = 0x3F


_RAR5_ALGO_RAR50 = 0


_RAR5_ENC_HAS_CHECKVAL = 0x01


_RAR5_XENC_CHECKVAL = 0x01


_RAR5_XENC_AES256 = 0
# The record's digests are keyed with the password (``ConvertHashToMAC``).
RAR5_XENC_TWEAKED = 0x02


_RAR5_XFILE_ENCRYPTION = 1


_RAR5_XFILE_HASH = 2


_RAR5_XFILE_TIME = 3


_RAR5_XFILE_VERSION = 4


_RAR5_XFILE_REDIR = 5


_RAR5_XFILE_OWNER = 6


# Names for the FHEXTRA record types, for the diagnostic raised when one of them
# is malformed and dropped. The numeric type travels with it, so a record this
# map does not name is still identifiable.
_RAR5_XNAMES: dict[int, str] = {
    _RAR5_XFILE_ENCRYPTION: RAR5_ENCRYPTION_RECORD,
    _RAR5_XFILE_HASH: "hash",
    _RAR5_XFILE_TIME: "time",
    _RAR5_XFILE_VERSION: "version",
    _RAR5_XFILE_REDIR: "redir",
    _RAR5_XFILE_OWNER: "owner",
}


_RAR5_MHEXTRA_LOCATOR = 1


_RAR5_MHEXTRA_LOCATOR_QLIST = 0x01


_RAR5_QO_NAME = "QO"


_RAR5_CMT_NAME = "CMT"


# Stored QO is copies of FILE headers (~50–200 B each; measured 55 B/member on
# `rar a -m0 -qo+`, RAR 7.00). 16 MiB covers roughly 300k members — below the
# 1 048 576 parser ceiling, so a very large archive silently falls back to the
# FILE walk (same listing, more seeks). The cap is a read-into-memory bound so a
# hostile packed-size cannot force a 2 GiB read.
_RAR5_QO_PAYLOAD_MAX = 16 * 1024 * 1024


_RAR5_XTIME_UNIXTIME = 0x01


_RAR5_XTIME_HAS_MTIME = 0x02


_RAR5_XTIME_HAS_CTIME = 0x04


_RAR5_XTIME_HAS_ATIME = 0x08


_RAR5_XTIME_UNIXTIME_NS = 0x10


_RAR5_XHASH_BLAKE2SP = 0


# FHEXTRA_UOWNER flags: which of the four owner fields follow, in this order.
_RAR5_XOWNER_UNAME = 0x01


_RAR5_XOWNER_GNAME = 0x02


_RAR5_XOWNER_UID = 0x04


_RAR5_XOWNER_GID = 0x08


# ``unrar``'s ``FSREDIR_NONE``: a record of this type names no redirect, and ``unrar``
# treats the member as a plain file.
_RAR5_XREDIR_NONE = 0


_RAR5_ENDARC_NEXT_VOLUME = 0x01


_RAR5_OS_WINDOWS = 0


def _rar5_end_block_shaped(hdata: bytes, pos: int) -> bool:
    """Whether a RAR5 header from ``pos`` (its type field) has an end block's shape.

    That is the type, block flags with neither an extra nor a data area, then the
    end-of-archive flags (absent, or cut by the header's end, as the walk reads them:
    ``_load_vint_or_zero``), and nothing after them. A FILE or service header declares a
    data area. A MAIN header with no extra and no data area passes this; the blocks that
    follow it in any archive with members keep it out (see ``dev-docs/formats/rar.md``).
    """
    try:
        _type, pos = load_vint(hdata, pos)
        block_flags, pos = load_vint(hdata, pos)
        if block_flags & (_RAR5_FLAG_EXTRA | _RAR5_FLAG_DATA):
            return False
        _end_flags, pos = _load_vint_or_zero(hdata, pos)
    except CorruptionError:
        return False
    return pos == len(hdata)


# The most bytes :func:`load_vint` decodes for one vint. Salvage's RAR5 finder
# (``rar.search``) takes its type prefilter's width from it, so the two agree.
RAR5_VINT_MAX_BYTES = 11


# The most bytes of a RAR5 header-size vint. The RAR5 technical note: the field "must
# not be longer than 3 bytes in current implementation, resulting in 2 MB maximum
# header size". The walk (:func:`_read_rar5_block`) refuses a longer one, and
# salvage's RAR5 finder (``rar.search``) finds none, so the two agree.
RAR5_HEADER_SIZE_VINT_MAX_BYTES = 3


def load_vint(buf: bytes | bytearray | memoryview, pos: int) -> tuple[int, int]:
    # Hot path: most RAR5 vints are a single byte (< 0x80). Avoid the multi-byte
    # loop and ``min()`` on every call (listing many-member archives).
    length = len(buf)
    if pos >= length:
        raise CorruptionError("Invalid RAR5 variable-length integer")
    b = buf[pos]
    if b < 0x80:
        return b, pos + 1
    limit = min(pos + RAR5_VINT_MAX_BYTES, length)
    res = b & 0x7F
    ofs = 7
    pos += 1
    while pos < limit:
        b = buf[pos]
        res += (b & 0x7F) << ofs
        pos += 1
        ofs += 7
        if b < 0x80:
            return res, pos
    raise CorruptionError("Invalid RAR5 variable-length integer")


def _load_vint_or_zero(
    buf: bytes | bytearray | memoryview, pos: int
) -> tuple[int, int]:
    """A RAR5 vint, or 0 when the header ends before the vint does.

    unrar's ``RawRead::GetV`` reads a field that is absent, or cut by the header's
    end, as zero; checked with unrar 7.00 on MAIN and end blocks without their flags,
    with them cut after one and after twelve continuation bytes, and on a MAIN volume
    number. A vint that ends inside the header but is longer than ``load_vint``
    allows still raises.
    """
    if all(b & 0x80 for b in buf[pos:]):
        return 0, len(buf)
    return load_vint(buf, pos)


def _load_vstr(buf: bytes | bytearray | memoryview, pos: int) -> tuple[bytes, int]:
    slen, pos = load_vint(buf, pos)
    return _load_bytes(buf, slen, pos)


def _load_unixtime(
    buf: bytes | bytearray | memoryview, pos: int
) -> tuple[datetime, int]:
    secs, pos = _load_le32(buf, pos)
    return unix32_to_datetime(secs), pos


def _load_windowstime(
    buf: bytes | bytearray | memoryview,
    pos: int,
    *,
    filename: str = "",
    field: str = "mtime",
    issues: list[TimestampIssue] | None = None,
) -> tuple[datetime | None, int]:
    lo, pos = _load_le32(buf, pos)
    hi, pos = _load_le32(buf, pos)
    ticks = (hi << 32) | lo
    # Shared FILETIME helper. ticks=0 → None is that helper's ZIP unset
    # rule, accepted for RAR (do not revive 1601-01-01). An out-of-range value
    # is ``None`` plus an issue, which the reader reports; listing continues.
    dt, issue = filetime_to_datetime(ticks, filename, field=field)
    if issue is not None and issues is not None:
        issues.append(issue)
    return dt, pos


@dataclass(slots=True)
class _Rar5HdrEnc:
    algo: int
    flags: int
    kdf_count: int
    salt: bytes
    check_value: bytes | None


def _rar5_locator_qopen_abs(
    hdata: bytes, extra_size: int, header_offset: int
) -> int | None:
    """Absolute offset of the QO SERVICE header from MAIN extra 0x01, or None.

    Locator field 0 means the reserved vint had no room for the real offset
    (technote: ignore). The stored value is the distance from MAIN to QO.
    """
    if extra_size <= 0:
        return None
    extra_start = len(hdata) - extra_size
    if extra_start < 0:
        return None
    pos = extra_start
    while pos < len(hdata) - 1:
        try:
            xsize, pos = load_vint(hdata, pos)
        except CorruptionError:
            break
        if xsize < 1 or pos + xsize > len(hdata):
            # Same rule as the FILE extra walk: one byte is the smallest legal
            # record, so a declared size of zero is a broken size rather than an
            # empty record. Stopping matters here for cost rather than
            # correctness — a zero-size record advances one byte and raises, so
            # falling through would walk a crafted MAIN extra one byte and one
            # exception at a time. Giving up costs only quick open, which is what
            # every other exit from this walk costs too.
            break
        xdata, pos = _load_bytes(hdata, xsize, pos)
        try:
            xtype, xp = load_vint(xdata, 0)
        except CorruptionError:
            continue
        if xtype != _RAR5_MHEXTRA_LOCATOR:
            continue
        try:
            flags, xp = load_vint(xdata, xp)
            if not (flags & _RAR5_MHEXTRA_LOCATOR_QLIST):
                return None
            offset, xp = load_vint(xdata, xp)
        except CorruptionError:
            return None
        if offset == 0:
            return None
        abs_off = header_offset + offset
        if abs_off < 0 or abs_off > _MAX_SEEK:
            return None
        return abs_off
    return None


def _is_stored_rar5_cmt(member: RarMemberInfo) -> bool:
    # ``encryption_unknown`` refuses: the payload is sliced straight out of the
    # archive and decoded as text, so a header that stopped before it could rule
    # encryption out would put ciphertext in ``ArchiveInfo.comment``. Losing the
    # comment is a missing answer; that would be a wrong one. An encrypted one is
    # for :meth:`_Rar5Walk._comment_text`.
    return (
        member.filename == _RAR5_CMT_NAME
        and member.is_stored
        and not member.split_before
        and not member.split_after
        and member.compress_size > 0
        and not member.encryption_unknown
    )


def _decode_rar5_cmt_bytes(raw: bytes) -> str:
    """Decode a RAR5 comment: UTF-8 by the format, cut at the first NUL.

    A byte that is not valid UTF-8 survives as a lone surrogate, as it does in a RAR5
    name (``surrogateescape``), so the comment keeps every stored byte. RARLAB ``rar``
    never writes one; only a crafted comment has it.
    """
    return raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape")


def _parse_rar5_qo_payload(
    payload: bytes,
    qo_header_offset: int,
    volume_index: int,
    *,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> list[RarMemberInfo] | None:
    """Parse QO cache structures into FILE members, or None if unusable."""
    members = _MemberList()
    pos = 0
    n = len(payload)
    # Trailing zeros: AES/size overprovisioning. Stop before them; do not try
    # to parse a CRC=0 record out of the pad.
    data_end = len(payload.rstrip(b"\0"))
    while pos < data_end:
        if n - pos < 5:
            return None
        try:
            crc, pos = _load_le32(payload, pos)
            body_size, pos_after_size = load_vint(payload, pos)
        except CorruptionError:
            return None
        size_bytes = payload[pos:pos_after_size]
        pos = pos_after_size
        if body_size <= 0 or body_size > _RAR5_MAX_HEADER or pos + body_size > n:
            return None
        body = payload[pos : pos + body_size]
        pos += body_size
        if _crc32(size_bytes + body) != crc:
            return None
        try:
            bp = 0
            # UnRAR reads this flags vint and does not act on it.
            _flags, bp = load_vint(body, bp)
            offset_from_qo, bp = load_vint(body, bp)
            data_size, bp = load_vint(body, bp)
        except CorruptionError:
            return None
        if data_size < 0 or bp + data_size > len(body):
            return None
        cached = body[bp : bp + data_size]
        if offset_from_qo <= 0 or offset_from_qo > qo_header_offset:
            return None
        original_offset = qo_header_offset - offset_from_qo
        bio = io.BytesIO(cached)
        try:
            parsed = _read_rar5_block(bio)
        except CorruptionError:
            return None
        if parsed is None:
            return None
        (
            block_type,
            block_flags,
            hdata,
            hpos,
            header_offset_rel,
            header_size,
            data_offset_rel,
            add_size,
            extra_size,
        ) = parsed
        if block_type != _RAR5_FILE:
            continue
        try:
            member = _parse_rar5_file_block(
                hdata,
                hpos,
                block_flags=block_flags,
                extra_size=extra_size,
                header_offset=original_offset + header_offset_rel,
                header_size=header_size,
                data_offset=original_offset + data_offset_rel,
                add_size=add_size,
                volume_index=volume_index,
            )
        except CorruptionError:
            return None
        _append_member(
            members,
            member,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
        )
    if not members:
        return None
    return members


def _qo_spans_consistent(
    members: list[RarMemberInfo], *, min_offset: int, qopen_abs: int
) -> bool:
    """True if QO-derived packed spans do not overlap and end before QO."""
    prev_end = min_offset
    for member in sorted(members, key=lambda m: m.header_offset):
        if member.header_offset < prev_end:
            return False
        prev_end = _packed_end(member)
    return prev_end <= qopen_abs


def _try_list_via_rar5_qo(
    source: BinaryIO,
    *,
    qopen_abs: int,
    volume_index: int,
    min_file_offset: int,
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> tuple[list[RarMemberInfo], int] | None:
    """Seek to QO and parse FILE copies.

    On success the file pointer is at the end of QO's packed span (also
    returned). The caller seeks back to after MAIN and walks, skipping FILE
    offsets present in the copies. None means the caller should walk FILE
    headers with an empty skip map.
    """
    try:
        source.seek(qopen_abs)
    except (OSError, OverflowError):
        return None
    try:
        parsed = _read_rar5_block(source)
        if parsed is None:
            return None
        (
            block_type,
            block_flags,
            hdata,
            pos,
            header_offset,
            header_size,
            data_offset,
            add_size,
            extra_size,
        ) = parsed
        if block_type != _RAR5_SERVICE:
            return None
        member = _parse_rar5_file_block(
            hdata,
            pos,
            block_flags=block_flags,
            extra_size=extra_size,
            header_offset=header_offset,
            header_size=header_size,
            data_offset=data_offset,
            add_size=add_size,
            volume_index=volume_index,
        )
        if (
            member.filename != _RAR5_QO_NAME
            or not member.is_stored
            or member.is_encrypted
            # Same slice-and-parse hazard as the CMT gate above: an unsettled
            # header would have this parse a member table out of bytes that may
            # be ciphertext. Refusing costs the quick open, and the FILE walk
            # answers the same question from the headers themselves.
            or member.encryption_unknown
            or member.split_before
            or member.split_after
            or member.file_size <= 0
            or member.file_size != member.compress_size
            or member.file_size > _RAR5_QO_PAYLOAD_MAX
        ):
            return None
        source.seek(data_offset)
        payload = _require_exact(source, member.file_size, "RAR5 QO")
        qo_members = _parse_rar5_qo_payload(
            payload,
            header_offset,
            volume_index,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
        )
        if qo_members is None or any(m.encryption_damaged for m in qo_members):
            # The walk reads the header itself, and records the damage.
            return None
        if not _qo_spans_consistent(
            qo_members, min_offset=min_file_offset, qopen_abs=qopen_abs
        ):
            return None
        _seek_after_packed(source, data_offset, add_size)
        return qo_members, source.tell()
    # ResourceLimitError must propagate: an over-limit QO is not "unusable".
    except (CorruptionError, OSError, OverflowError):
        return None


def _packed_end(member: RarMemberInfo) -> int:
    return member.data_offset + member.compress_size


def _emit_and_skip_qo_run(
    source: BinaryIO,
    *,
    qo_by_off: dict[int, RarMemberInfo],
    members: _MemberList,
    seen_file_offsets: set[int],
    max_members: int | None,
    max_metadata_bytes: int | None,
) -> bool | None:
    """If ``tell()`` is a QO FILE, emit the consecutive cached run and seek past it.

    Returns ``None`` when ``tell()`` is not a QO FILE (caller parses the block).
    Otherwise returns whether the last emitted member has ``split_after``.
    """
    pos = source.tell()
    if pos not in qo_by_off:
        return None
    run: list[RarMemberInfo] = []
    visited: set[int] = set()
    while pos in qo_by_off:
        if pos in visited:
            return None
        visited.add(pos)
        member = qo_by_off[pos]
        run.append(member)
        nxt = _packed_end(member)
        if nxt <= pos:
            return None
        pos = nxt
    needs_next = False
    for member in run:
        needs_next = _emit_file_member(
            members,
            member,
            max_members=max_members,
            max_metadata_bytes=max_metadata_bytes,
        )
    seen_file_offsets.update(m.header_offset for m in run)
    _seek_to(source, pos)
    return needs_next


def _qo_unmatched_copies(
    qo_by_off: dict[int, RarMemberInfo], seen_file_offsets: set[int]
) -> DamagedServiceHeader | None:
    """The ``QO`` header's report of copies a clean walk never reached, or ``None``.

    Listing follows the walk: a copy is used only when the walk lands on its
    ``header_offset``, as ``unrar`` substitutes a copy only for a FILE header it
    reaches, so an unmatched copy is not a member and the listing is unchanged.
    ``rar`` writes one copy per FILE header it caches, so a copy that matches none is
    a damaged or crafted record, which a strict policy should be able to refuse. It
    rides on the ``MEMBER_HEADER_RECORD_SKIPPED`` channel of a damaged service header.
    The caller asks only after a clean end. A walk that was cut or stopped at a
    damaged header leaves copies unreached for that reason alone. A damaged end block
    stops nothing, but it already makes the archive corrupt, and a claim that the QO
    record is crafted would then rest on a walk whose last header failed its check.
    """
    count = sum(1 for offset in qo_by_off if offset not in seen_file_offsets)
    if not count:
        return None
    noun = "copy" if count == 1 else "copies"
    return DamagedServiceHeader(
        name=_RAR5_QO_NAME,
        skipped_header_records=(
            (
                RAR5_QO_UNMATCHED_COPIES,
                None,
                f"{count} FILE header {noun} that matched no header the walk reached",
            ),
        ),
        header_walk_stop_reason=None,
    )


def _parse_rar5(
    source: BinaryIO,
    *,
    password: str | bytes | None,
    kdf_cache: RarKdfCache,
    excluded: LibrariesOff = NO_EXCLUSIONS,
    sfx_offset: int,
    volume_index: int = 0,
    use_qo: bool = True,
    max_members: int | None,
    max_metadata_bytes: int | None,
    salvage: _RarSalvage | None = None,
) -> RarArchive:
    """Walk one RAR5 volume from its signature to its end block (:class:`_Rar5Walk`)."""
    _require_exact(source, len(RAR5_ID), "RAR5 signature")
    return _Rar5Walk(
        source,
        password=password,
        kdf_cache=kdf_cache,
        excluded=excluded,
        sfx_offset=sfx_offset,
        volume_index=volume_index,
        use_qo=use_qo,
        max_members=max_members,
        max_metadata_bytes=max_metadata_bytes,
        salvage=salvage,
    ).run()


class _Rar5Walk:
    """The header walk over one RAR5 volume.

    A volume is a chain of blocks, each a header and an optional data area. The walk
    reads one header at a time and skips its data area to reach the next:

    1. ``ENCRYPTION``, when present, comes first: every header after it is
       encrypted, each behind its own IV.
    2. ``MAIN`` says whether the archive is solid and which volume of a set this is.
       It may point at a quick-open (``QO``) service header near the end, which
       holds copies of the FILE headers. When those copies are readable, the walk
       uses them in place of reading the FILE headers they copy (§1.1 of
       ``dev-docs/formats/rar.md``).
    3. ``FILE`` is a member. ``SERVICE`` carries extra data. A stored ``CMT`` is
       read as the archive comment, and any service header whose extra records do
       not parse is reported in ``damaged_service_headers``.
    4. ``ENDARC`` ends the volume and says whether another volume follows.

    Any other block type is skipped. A cut stops the walk and keeps the members
    listed before it (``RarArchive.truncated``). A plain header after ``MAIN`` whose
    CRC fails is followed by its own sizes when the header they point at passes its
    CRC (:meth:`_follow_damage`): a damaged ``FILE`` is listed, flagged
    (``RarMemberInfo.header_damaged``), and ``RarArchive.damaged`` is set. When
    nothing confirms it, it stops the walk as a cut does, and so does a damaged end
    block with only zeros after it. In an encrypted header, either failure is a wrong
    password until the password is proven (:func:`_header_failure`), and a damaged
    one is not followed. Any other invalid header raises.

    In salvage mode (``salvage``), a plain walk that stops on damage searches on
    for the next header that passes its CRC-32 (:meth:`_salvage_resume`), and walks
    on from it; so does an invalid header after ``MAIN``, and a ``MAIN`` that fails
    its CRC (the walk then reads without it). Every member listed past that point
    is flagged (``RarMemberInfo.found``). The search starts at the header that
    failed, not at the data of the member before it (as the RAR 1.5-4 walk does):
    that member's header passed a 32-bit CRC, so it claims its declared data, and
    a nested archive inside that data is not searched. The cost is that a header
    the deletion of bytes inside that data moved into the declared span is passed
    over (``design.md`` §2).
    """

    def __init__(
        self,
        source: BinaryIO,
        *,
        password: str | bytes | None,
        kdf_cache: RarKdfCache,
        excluded: LibrariesOff,
        sfx_offset: int,
        volume_index: int,
        use_qo: bool,
        max_members: int | None,
        max_metadata_bytes: int | None,
        salvage: _RarSalvage | None = None,
    ) -> None:
        self.source = source
        self.password = password
        self.kdf_cache = kdf_cache
        self.excluded = excluded
        self.sfx_offset = sfx_offset
        self.volume_index = volume_index
        self.max_members = max_members
        self.max_metadata_bytes = max_metadata_bytes

        self.is_solid = False
        self.is_volume = False
        self.comment: str | None = None
        self.members = _MemberList()
        self.hdr_enc: _Rar5HdrEnc | None = None
        # Whether a check value positively confirmed the header password; see
        # _header_failure and _check_rar5_password.
        self.password_proven = False
        self.needs_next_volume = False
        # Header offsets of the FILE headers listed, from a QO copy or from the walk.
        self.seen_file_offsets: set[int] = set()
        # The QO copies by the header offset of the FILE header each one copies.
        self.qo_by_off: dict[int, RarMemberInfo] = {}
        self.damaged_service_headers: list[DamagedServiceHeader] = []
        self.damaged_service_headers_omitted = 0
        self.truncated: str | None = None
        self.damaged: str | None = None
        # Whether a damaged header ended the walk, rather than being followed.
        self.stopped_at_damage = False
        # Damaged headers the walk confirmed and is about to list or skip
        # (:meth:`_follow_damage`).
        self.resume: list[_Rar5Block] = []
        self.solid_damage: Literal["member", "service", "unconfirmed"] | None = None
        self.main_seen = False
        self.end_block_seen = False
        self.end_block_damaged_at: int | None = None
        self.trailing_at: TrailingData | None = None
        # Only the first MAIN of a volume is asked for the quick-open table. unrar
        # accepts a repeated MAIN, and each try reads a QO payload of up to
        # _RAR5_QO_PAYLOAD_MAX, so trying on every MAIN would let a 17-byte header buy
        # that read again.
        self.qo_tried = not use_qo
        #: Yield each FILE member from :meth:`walk` before its data is skipped.
        self.yield_files = False
        self.pending: ForwardMember | None = None
        # Salvage mode (``ArchiveyConfig(salvage=...)``); see the class docstring.
        self.salvage = salvage
        if salvage is not None:
            salvage.bind(source)
        self._search: HeaderSearch | None = None
        # Set once the walk stopped on damage: every member after is one only
        # salvage lists.
        self.past_damage = False
        # Where the last search found a header, until the walk has read it.
        self.found_at: int | None = None
        self.found_here = False
        # The lost bytes the next listed member comes after (``after_lost``).
        self.pending_lost: str | None = None
        # Where the header the walk just stopped on starts, when salvage searches on.
        self.damage_at: int | None = None
        # A search to start before the first header is read (a lost start).
        self.pending_search: int | None = None
        self.main_lost = False
        # Set when a lost start's search found this volume's own MAIN first: its
        # comment, before any member, is this archive's (``_own_comment``). Only a
        # lost start (``lose_main``): after a damaged MAIN (``_lose_damaged_main``)
        # a MAIN found later is some other archive's, so its comment is not read.
        self.main_found_first = False
        self.start_lost = False
        self.open_error: CorruptionError | None = None
        self.ended_in_damage = False
        self.default_stop: Literal["truncated", "damaged"] | None = None
        self.default_needs_next: bool | None = None
        self.headers_read = 0

    def run(self) -> RarArchive:
        """Walk the blocks after the signature and return what they describe."""
        for _ in self.walk():
            pass
        return self.result()

    @property
    def _own_comment(self) -> bool:
        """Whether a comment service here is this archive's: before any damage, or
        after a MAIN a lost start found first and before any member."""
        return not self.past_damage or (self.main_found_first and not self.members)

    @property
    def _main_passed(self) -> bool:
        """Whether the walk is past ``MAIN``: it read it, or salvage lost it."""
        return self.main_seen or self.main_lost

    def lose_main(self, start: int, first: int | None) -> None:
        """Walk a volume whose signature or main header is lost, in salvage mode:
        from ``first``, the header a search found, or, with ``None``, from the
        header a search from ``start`` finds."""
        self.main_lost = True
        self.start_lost = True
        self.past_damage = True
        assert self.salvage is not None
        if first is None:
            self.pending_search = start
            return
        # As in the RAR 1.5-4 walk: lost even when ``first`` is ``start``.
        self.pending_lost = _lost_start_text(self.salvage, start, first)
        self.found_at = first
        _seek_to(self.source, first)

    @property
    def _may_be_solid(self) -> bool:
        """Whether a solid stream may run through the walk's members: the main
        header says so, or it was lost, so nothing says yet (the archive's flag is
        settled from the members after the walk, ``_flags_without_main``, which
        clears what was marked when it is not solid)."""
        return self.is_solid or self.main_lost

    @property
    def _own_main_passed(self) -> bool:
        """Whether the volume's own ``MAIN`` is behind the walk: read, or damaged in
        its place after an intact signature. A ``MAIN`` found after it is a nested
        archive's, whose flags are not read."""
        return self.main_seen or (self.main_lost and not self.start_lost)

    def _found_block_failed(self, exc: CorruptionError, start: int) -> bool:
        """Past damage in salvage mode, the header at ``start`` passed its check and
        then failed: a field it declares, a record it holds, or its place among the
        others (a split, a seek past its data) is invalid. That is damage the search
        found, not the end of the open: the damage is recorded after the default's,
        and the search goes on from the byte after the header's first. ``True`` with
        the walk at the next header found; ``False`` when it is the volume's end.
        Raises ``exc`` before the damage, or with no search to make."""
        if (
            not self.past_damage
            or not self._can_salvage()
            or isinstance(exc, EncryptionError)
        ):
            raise exc
        self.damaged = _add_damage(self.damaged, self._damage_text(exc, start))
        self.found_here = False
        members = self.members
        if members and members[-1].header_offset == start:
            # Listed before the failure (a seek past its data): as the damaged
            # header where a walk stops, it is not listed.
            members.pop()
        return self._salvage_resume(start + 1)

    def _can_salvage(self) -> bool:
        return self.salvage is not None and self.hdr_enc is None

    def _salvage_resume(self, start: int) -> bool:
        """Search on from ``start`` for the next header that passes; ``True`` with
        the source at it, ``False`` when the search finds none in the volume."""
        salvage = self.salvage
        if salvage is None or self.hdr_enc is not None:
            return False
        self._note_default_stop()
        if not self.past_damage:
            self.past_damage = True
            # Past the default walk's end every FILE header is read from the
            # volume, so each member listed is flagged.
            self.qo_by_off = {}
        if self.pending_lost is None:
            self.pending_lost = f"the damaged bytes at {salvage.where(start)}"
        if self._search is None:
            from archivey.internal.backends.rar.search import rar5_search

            self._search = rar5_search()
        found = salvage.search(self._search, start, accept=self._not_qo_copy)
        if found is None:
            self.ended_in_damage = True
            return False
        self.ended_in_damage = False
        self.found_at = found
        _seek_to(self.source, found)
        return True

    def _not_qo_copy(self, offset: int) -> bool:
        """A found header that a quick-open cache record holds is a copy, not a
        member: the search passes it over inside the same skipped range."""
        from archivey.internal.backends.rar.search import is_rar5_qo_copy

        assert self.salvage is not None
        return not is_rar5_qo_copy(self.salvage.read_at, offset)

    def _set_truncated(self, text: str | None) -> None:
        """Record a cut; the first one is kept, as the error the default ends in."""
        if self.truncated is None:
            self.truncated = text

    def _search_spent(self) -> bool:
        """Whether ``SalvageLimits.max_search_bytes`` stopped the searches."""
        return self.salvage is not None and self.salvage.limit_reached

    def _note_default_stop(self) -> None:
        """At the first search of the volume, where the default stops: record the
        error the default ends in there and whether it reads the next volume."""
        if self.default_needs_next is not None:
            return
        self.default_needs_next = self.needs_next_volume
        if self.truncated is not None:
            self.default_stop = "truncated"
        elif self.damaged is not None:
            self.default_stop = "damaged"

    def _damage_text(self, exc: CorruptionError, start: int) -> str:
        if self._can_salvage():
            return _salvaged_damage(exc, start)
        return _damaged_header(exc, start)

    def _lose_damaged_main(self, exc: CorruptionError, start: int) -> None:
        """Salvage mode, the first header after the signature failed: read on
        without ``MAIN``, and end the pass in the error the default raised."""
        self.open_error = (
            _public_walk_error(exc) if isinstance(exc, _PRIVATE_WALK_ERRORS) else exc
        )
        self.main_lost = True
        self.damage_at = start

    def walk(self) -> Iterator[ForwardMember]:
        """Walk the blocks after the signature.

        With :attr:`yield_files` set, each FILE member is yielded before its data is
        skipped, with the source at its data, so a forward reader can consume the
        data first (the skip is then a no-op). Otherwise nothing is yielded.
        """
        source = self.source
        if self.pending_search is not None:
            start, self.pending_search = self.pending_search, None
            if not self._salvage_resume(start):
                return
        while True:
            header_start = source.tell()
            self.damage_at = None
            header_fd = self._open_header(header_start)
            if header_fd is None:
                break

            skipped = _emit_and_skip_qo_run(
                source,
                qo_by_off=self.qo_by_off,
                members=self.members,
                seen_file_offsets=self.seen_file_offsets,
                max_members=self.max_members,
                max_metadata_bytes=self.max_metadata_bytes,
            )
            if skipped is not None:
                self.needs_next_volume = skipped
                continue

            block = self._read_block(header_fd, header_start)
            if block is None:
                if not self.resume:
                    if self.damage_at is not None and self._salvage_resume(
                        self.damage_at
                    ):
                        continue
                    break
                chain, self.resume = self.resume, []
                # The search found the header before these, not them.
                self.found_here = False
                for damaged in chain:
                    _seek_to(source, damaged.data_offset)
                    self._on_file_or_service(damaged, damaged=True)
                    pending, self.pending = self.pending, None
                    if pending is not None:
                        yield pending
                        _seek_after_packed(
                            source, pending.data_offset, pending.data_size
                        )
                continue
            try:
                self.headers_read += 1
                self.found_here = self.found_at == block.header_offset
                self.found_at = None
                # Past damage, a MAIN or ENCRYPTION header after the first header the
                # walk read may be a nested archive's: its flags are not read.
                nested = self.past_damage and (
                    self._own_main_passed or self.headers_read > 1
                )
                if block.block_type == _RAR5_MAIN:
                    if nested:
                        _seek_after_packed(source, block.data_offset, block.add_size)
                        continue
                    self._on_main(block)
                    continue
                if block.block_type == _RAR5_ENCRYPTION:
                    # After a damaged MAIN with the signature intact, the archive's own
                    # headers are plain: its ENCRYPTION header would precede MAIN. So
                    # only a lost start can find the archive's own.
                    if nested or (self.past_damage and not self.start_lost):
                        # The headers after it are ciphertext: search on past them.
                        if self._salvage_resume(
                            _packed_span_end(block.data_offset, block.add_size)
                        ):
                            continue
                        break
                    self._on_encryption(block)
                    continue
                if block.block_type == _RAR5_ENDARC:
                    end = _packed_span_end(block.data_offset, block.add_size)
                    if self.past_damage and not _only_zeros_after(source, end):
                        # After a search, an end block with more bytes after it may be
                        # a nested archive's: search on after it. When the search
                        # finds nothing to its end, the block ends this volume.
                        if self._salvage_resume(end):
                            continue
                        if self._search_spent():
                            break
                        self.ended_in_damage = False
                    self._on_end_block(block)
                    break
                if block.block_type in (_RAR5_FILE, _RAR5_SERVICE):
                    self._on_file_or_service(block)
                    pending, self.pending = self.pending, None
                    if pending is not None:
                        yield pending
                        _seek_after_packed(
                            source, pending.data_offset, pending.data_size
                        )
                    continue
                # Unknown block — skip data area.
                _seek_after_packed(source, block.data_offset, block.add_size)
            except CorruptionError as exc:
                # Past damage, a found header that fails after its CRC passed
                # is damage: the search goes on (``_found_block_failed``).
                if self._found_block_failed(exc, block.header_offset):
                    continue
                break

        self._report_unmatched_qo_copies()

    def result(self) -> RarArchive:
        """What the walk found; call once :meth:`walk` is exhausted."""
        return self._result()

    def _open_header(self, header_start: int) -> _Readable | None:
        """The stream the next header is read from: the source, or a decrypt stream.

        Returns ``None`` when an encrypted walk ends here, with ``truncated`` set
        for a cut.
        """
        source = self.source
        hdr_enc = self.hdr_enc
        if hdr_enc is None:
            return source
        password = self.password
        assert password is not None  # the ENCRYPTION block raised without one
        # See the RAR3 walk: the IV read and key derivation do not depend on the
        # password, so their errors are not a wrong password. No IV at all is the
        # walk's end, as for a plain header; part of one is a cut.
        iv = read_exact(source, 16)
        if len(iv) < 16:
            self.truncated = _no_header(source, header_start, encrypted_cut=bool(iv))
            return None
        return _rar5_decrypt_header(
            source, iv, hdr_enc, password, self.kdf_cache, excluded=self.excluded
        )

    def _read_block(self, header_fd: _Readable, header_start: int) -> _Rar5Block | None:
        """Read the next header; ``None`` ends the walk, with the reason recorded.

        A cut sets ``truncated``, a damaged header after ``MAIN`` sets ``damaged``,
        and a damaged end block with only zeros after it sets
        ``end_block_damaged_at``. Any other failure raises.
        """
        source = self.source
        try:
            block = _read_rar5_block(header_fd)
        except CorruptionError as exc:
            # A plain cut includes one inside the CRC or the size vint.
            cut = _header_failure(
                exc,
                header_fd,
                header_start,
                proven=self.password_proven,
                version="RAR5",
            )
            if cut is not None:
                self._set_truncated(cut)
                if self._can_salvage():
                    self.damage_at = header_start
                return None
            if isinstance(exc, _RarEndBlockCrcError):
                # As in the RAR3 walk: only a block with nothing but zeros after it is
                # the end block. Damage after the last member keeps the listing, and
                # the block's next-volume flag is not read.
                if _only_zeros_after(source, exc.data_offset):
                    self.end_block_seen = True
                    self.end_block_damaged_at = header_start
                    return None
                if not self._main_passed:
                    if self._can_salvage():
                        self._lose_damaged_main(exc.generic, header_start)
                        return None
                    raise exc.generic from None
                # Not an end block, so a member header whose type byte is damaged.
                # Its type is not FILE or SERVICE, so it is not followed.
                self._stop_at_damage(
                    self._damage_text(exc.generic, header_start), header_start
                )
                return None
            if isinstance(exc, _RarHeaderCrcError) and self._main_passed:
                chain = self._follow_damage(exc.damaged_block)
                if chain:
                    self.resume = chain
                    self.damaged = _add_damage(
                        self.damaged, _followed_damaged_header(exc, header_start)
                    )
                else:
                    self._stop_at_damage(
                        self._damage_text(exc, header_start)
                        + (_forward_hold_note(source) if chain is not None else ""),
                        header_start,
                    )
                return None
            if self._main_passed and (
                isinstance(exc, _RarHeaderSizeError) or self._can_salvage()
            ):
                # No size to follow, so the walk stops; salvage searches on.
                self._stop_at_damage(self._damage_text(exc, header_start), header_start)
                return None
            if self._can_salvage():
                # A MAIN that fails: by default it refuses the archive at open.
                self._lose_damaged_main(exc, header_start)
                return None
            raise
        if block is None:
            self._set_truncated(
                _no_header(source, header_start, encrypted_cut=self.hdr_enc is not None)
            )
            if self.truncated is not None and self._can_salvage():
                self.damage_at = header_start
        return block

    def _stop_at_damage(self, text: str, start: int) -> None:
        """End the walk at the damaged header at ``start``; in salvage mode the
        walk searches on from there."""
        self.damaged = _add_damage(self.damaged, text)
        self.stopped_at_damage = True
        if self._can_salvage():
            self.damage_at = start

    def _follow_damage(self, first: _Rar5Block | None) -> list[_Rar5Block] | None:
        """The damaged headers to list or skip, from ``first`` on, when their own
        sizes lead to a header that passes its CRC; otherwise ``None`` or ``[]``.

        As ``unrar`` does, each damaged header's next position is its data offset plus
        its data size, read from the damaged bytes. Unlike ``unrar``, the walk goes
        there only when the header there passes its CRC and its type may follow ``MAIN``
        (``FILE``, ``SERVICE`` or ``ENDARC``): a damaged size then lands on bytes that
        pass a CRC32 by chance with odds 2⁻³². That proves the landing is a header, not
        the *next* one: a size that points at a real later header passes, and the
        members between are skipped, as ``unrar`` skips them. A header at that position
        that is itself damaged is followed the same way, up to
        :data:`_MAX_DAMAGED_HEADER_CHAIN` in a row. Each damaged header must be a
        ``FILE`` or ``SERVICE`` whose fields parse in full. Encrypted headers are not
        followed: the next header's IV would come from a size no CRC checked, and
        ``unrar`` stops there too.

        ``[]`` means the chain was confirmed but the source no longer holds its
        start, which happens only on a pipe (``rar.forward``); the source is left
        wherever the check took it, as the walk stops. On success it is at the first
        header's data.
        """
        if self.hdr_enc is not None:
            return None
        source = self.source
        chain: list[_Rar5Block] = []
        block = first
        try:
            while True:
                if block is None or not self._damaged_fields_parse(block):
                    return None
                chain.append(block)
                _seek_to(source, _packed_span_end(block.data_offset, block.add_size))
                try:
                    after = _read_rar5_block(source)
                except _RarHeaderCrcError as exc:
                    if len(chain) >= _MAX_DAMAGED_HEADER_CHAIN:
                        return None
                    block = exc.damaged_block
                    continue
                if after is None or after.block_type not in (
                    _RAR5_FILE,
                    _RAR5_SERVICE,
                    _RAR5_ENDARC,
                ):
                    return None
                break
        except CorruptionError:
            # A cut, an invalid size or an end-block-shaped header: not confirmed.
            return None
        try:
            _seek_to(source, chain[0].data_offset)
        except CorruptionError:
            return []
        return chain

    def _damaged_fields_parse(self, block: _Rar5Block) -> bool:
        """Whether a damaged header is a ``FILE`` or ``SERVICE`` whose fields parse."""
        if block.block_type not in (_RAR5_FILE, _RAR5_SERVICE):
            return False
        try:
            member = self._parse_file_block(block)
        except CorruptionError:
            return False
        return not member.encryption_damaged

    def _parse_file_block(self, block: _Rar5Block) -> RarMemberInfo:
        return _parse_rar5_file_block(
            block.hdata,
            block.pos,
            block_flags=block.flags,
            extra_size=block.extra_size,
            header_offset=block.header_offset,
            header_size=block.header_size,
            data_offset=block.data_offset,
            add_size=block.add_size,
            volume_index=self.volume_index,
        )

    def _on_main(self, block: _Rar5Block) -> None:
        """Read the archive flags from ``MAIN``, then try the quick-open copies."""
        source = self.source
        volume_index = self.volume_index
        hdata = block.hdata
        main_flags, pos = _load_vint_or_zero(hdata, block.pos)
        if main_flags & _RAR5_MAIN_HAS_VOLNR:
            volnr, pos = _load_vint_or_zero(hdata, pos)
            # RAR5: first volume omits the field (implicit 0); later volumes
            # store 1 for the second volume, 2 for the third, …
            if volume_index == 0 and volnr != 0:
                raise UnsupportedFeatureError(NEED_FIRST_VOLUME_MSG)
            if volume_index > 0 and volnr != volume_index:
                raise TruncatedError(
                    f"Out-of-order RAR volume: expected volume index "
                    f"{volume_index}, got {volnr}"
                )
        elif volume_index > 0:
            raise TruncatedError(
                f"Out-of-order RAR volume: expected volume index {volume_index}, "
                f"got first-volume header"
            )
        self.is_solid = bool(main_flags & _RAR5_MAIN_SOLID)
        self.is_volume = bool(main_flags & _RAR5_MAIN_ISVOL)
        self.main_seen = True
        # A search found this MAIN first: its flags stand, and the members' flags do
        # not replace them. After a lost start it is the archive's own, comment too.
        self.main_found_first = self.main_lost and self.start_lost
        self.main_lost = False
        if self.main_found_first and not self.members:
            # Only the signature before this MAIN was lost, no member's bytes.
            self.pending_lost = None
        _seek_after_packed(source, block.data_offset, block.add_size)
        # Header-encrypted QO stores IV+ciphertext header copies and
        # file-encrypts the QO payload; reconstructed data_offset then
        # misses AES padding. Treat that QO as unreadable (FILE walk).
        if self.hdr_enc is None and not self.qo_tried:
            self.qo_tried = True
            self._load_qo_copies(block)

    def _load_qo_copies(self, main: _Rar5Block) -> None:
        """Fill ``qo_by_off`` from the QO header MAIN points at, when it is usable.

        The read position is left after MAIN either way. CMT is a normal SERVICE on
        the walk; a FILE in ``qo_by_off`` is emitted from the copy.
        """
        source = self.source
        qopen_abs = _rar5_locator_qopen_abs(
            main.hdata, main.extra_size, main.header_offset
        )
        if qopen_abs is None:
            return
        resume_pos = source.tell()
        listed = _try_list_via_rar5_qo(
            source,
            qopen_abs=qopen_abs,
            volume_index=self.volume_index,
            min_file_offset=resume_pos,
            max_members=self.max_members,
            max_metadata_bytes=self.max_metadata_bytes,
        )
        if listed is not None:
            qo_members, _qo_end = listed
            self.qo_by_off = {m.header_offset: m for m in qo_members}
        _seek_to(source, resume_pos)

    def _on_encryption(self, block: _Rar5Block) -> None:
        """Set up header decryption from ``ENCRYPTION``, checking the password."""
        hdata = block.hdata
        algo, pos = load_vint(hdata, block.pos)
        enc_flags, pos = load_vint(hdata, pos)
        kdf_count, pos = _load_byte(hdata, pos)
        salt, pos = _load_bytes(hdata, 16, pos)
        check_value = None
        if enc_flags & _RAR5_ENC_HAS_CHECKVAL:
            check_value, pos = _load_bytes(hdata, 12, pos)
        if algo != _RAR5_XENC_AES256:
            raise UnsupportedFeatureError(
                f"Unsupported RAR5 header encryption cipher: {algo}"
            )
        if self.password is None:
            raise EncryptionError(
                "RAR archive has encrypted headers but no password was provided"
            )
        if check_value is not None:
            self.password_proven = _check_rar5_password(
                check_value, kdf_count, salt, self.password, kdf_cache=self.kdf_cache
            )
        self.hdr_enc = _Rar5HdrEnc(
            algo=algo,
            flags=enc_flags,
            kdf_count=kdf_count,
            salt=salt,
            check_value=check_value,
        )
        _seek_after_packed(self.source, block.data_offset, block.add_size)

    def _on_end_block(self, block: _Rar5Block) -> None:
        """Finish the walk at ``ENDARC``: record whether a volume follows."""
        endarc_flags = _load_vint_or_zero(block.hdata, block.pos)[0]
        self.needs_next_volume = bool(endarc_flags & _RAR5_ENDARC_NEXT_VOLUME)
        _settle_damaged_split_after(self.members, self.needs_next_volume)
        self.end_block_seen = True
        self.trailing_at = _scan_after_end_block(
            self.source, _packed_span_end(block.data_offset, block.add_size)
        )

    def _on_file_or_service(self, block: _Rar5Block, *, damaged: bool = False) -> None:
        """List a ``FILE`` header, or read a ``SERVICE`` header's comment or damage.

        ``damaged``: the header failed its CRC and :meth:`_follow_damage` confirmed
        its sizes. A ``FILE`` is listed flagged; a ``SERVICE`` is reported as a
        damaged service header and nothing in it is read, as ``unrar`` skips it.
        """
        source = self.source
        member = self._parse_file_block(block)
        starts = restarts = False
        if block.block_type == _RAR5_FILE:
            starts, restarts = walk_solid_start(member, damaged=damaged)
        if restarts:
            self.solid_damage = None
        member.after_damaged_header = None if starts else self.solid_damage
        if damaged:
            member.damaged_header = (self.volume_index, block.header_offset)
            if self._may_be_solid:
                self.solid_damage = _solid_damage_after(
                    self.solid_damage, block.block_type == _RAR5_SERVICE, block.add_size
                )
        if damaged and block.block_type == _RAR5_SERVICE:
            if not _append_damaged_service_header(
                self.damaged_service_headers,
                _crc_damaged_service_header(member.filename, block.header_offset),
            ):
                self.damaged_service_headers_omitted += 1
            _seek_after_packed(source, block.data_offset, block.add_size)
            return
        if block.block_type == _RAR5_FILE:
            # File-version history rows (extra 0x04) are kept as members.
            # QO copies are emitted in `_emit_and_skip_qo_run` before this
            # read; this branch is holes, FILE after QO, and the no-QO walk.
            if member.encryption_damaged:
                # Its CRC passed, so its sizes lead to the next header.
                self.damaged = _add_damage(self.damaged, _unreadable_encryption(member))
                if self._may_be_solid:
                    # ``unrar`` cannot decrypt it either, so the solid state after
                    # it is wrong, as after a service header it skips.
                    self.solid_damage = _solid_damage_after(
                        self.solid_damage, True, block.add_size
                    )
            if member.header_offset not in self.seen_file_offsets:
                if self.past_damage:
                    # Its CRC-32 passed, a 32-bit check: confirmed. A damaged one is
                    # confirmed only by step 1 following its sizes.
                    member.found = RarFound(
                        "header_search",
                        block.header_offset,
                        confirmed=True,
                        searched=self.found_here,
                        check="followed" if damaged else "crc32",
                    )
                    member.after_lost, self.pending_lost = self.pending_lost, None
                    # The first member after a search's lost bytes, wherever the
                    # search landed (on it, or on a service header before it),
                    # unless it restarts the decoder.
                    if (
                        self._may_be_solid
                        and member.after_lost is not None
                        and not restarts
                    ):
                        self.solid_damage = _solid_damage_after(
                            self.solid_damage, False, 0
                        )
                # The volume's last member decides; an intact end block overrides it.
                self.needs_next_volume = _emit_walked_member(
                    self.members,
                    member,
                    max_members=self.max_members,
                    max_metadata_bytes=self.max_metadata_bytes,
                )
                self.seen_file_offsets.add(member.header_offset)
                if self.yield_files:
                    self.pending = ForwardMember(
                        member, block.data_offset, block.add_size
                    )
                    return
        else:
            if (
                member.skipped_header_records or member.header_walk_stop_reason
            ) and not _append_damaged_service_header(
                self.damaged_service_headers, member
            ):
                self.damaged_service_headers_omitted += 1
            if (
                _is_stored_rar5_cmt(member)
                and self._own_comment
                and (not member.is_encrypted or self._comment_decryptable(member))
                and _span_in_file(source, block.data_offset, member.compress_size)
            ):
                source.seek(block.data_offset)
                # The packed size, as for any stored payload: the unpacked one
                # is only a claim, and bytes past the packed span belong to the
                # next header.
                raw = _read_comment(
                    source,
                    member.compress_size,
                    "RAR5 comment",
                    self.max_metadata_bytes,
                )
                text = self._comment_text(member, raw)
                if text is not None:
                    self.comment = text
        _seek_after_packed(source, block.data_offset, block.add_size)

    def _comment_decryptable(self, member: RarMemberInfo) -> bool:
        """Whether an encrypted ``CMT`` can be decrypted with the header password.

        Only that one: with plain headers nothing has proven a password, and a comment
        is not worth asking for one."""
        enc = member.file_encryption
        return (
            self.hdr_enc is not None
            and enc is not None
            and enc.algo == _RAR5_XENC_AES256
            and enc.kdf_count <= _RAR_MAX_KDF_SHIFT
            and enc.iv is not None
            and len(enc.iv) == 16
            and member.compress_size % 16 == 0
        )

    def _comment_text(self, member: RarMemberInfo, raw: bytes) -> str | None:
        """The text of a stored ``CMT`` whose data is ``raw``, or ``None`` when its
        digest does not match, as ``unrar`` then shows no comment."""
        hash_key: bytes | None = None
        if member.is_encrypted:
            enc = member.file_encryption
            assert enc is not None and enc.iv is not None and self.password is not None
            key = rar5_data_key(
                self.password, enc.salt, enc.kdf_count, kdf_cache=self.kdf_cache
            )
            raw = aes_cbc_decrypt(raw, key, enc.iv, self.excluded)[: member.file_size]
            if enc.flags & RAR5_XENC_TWEAKED:
                hash_key = rar5_hash_key(
                    self.password, enc.salt, enc.kdf_count, kdf_cache=self.kdf_cache
                )
        if not _comment_digest_matches(member, raw, hash_key):
            return None
        return _decode_rar5_cmt_bytes(raw)

    def _report_unmatched_qo_copies(self) -> None:
        """Report QO copies a clean walk never reached (:func:`_qo_unmatched_copies`)."""
        # A cut or a damaged header stops the walk early, so copies past it are
        # unreached for that reason alone; both end the walk before ``end_block_seen``
        # is set, so that flag alone withholds the report for them. A damaged end block
        # stops nothing, but the archive is already corrupt and the QO claim would rest
        # on a header whose CRC failed, so it is withheld there too. The entry bypasses
        # the cap (_is_qo_unmatched_copies). A damaged header the walk followed is the
        # same: the walk did reach every header, but the comparison would rest on one
        # that failed its CRC.
        if (
            self.end_block_seen
            and self.end_block_damaged_at is None
            and self.damaged is None
        ):
            unmatched = _qo_unmatched_copies(self.qo_by_off, self.seen_file_offsets)
            if unmatched is not None:
                self.damaged_service_headers.append(unmatched)

    def _result(self) -> RarArchive:
        volume_index = self.volume_index
        hdr_enc = self.hdr_enc
        return RarArchive(
            version=5,
            is_solid=self.is_solid,
            has_header_encryption=hdr_enc is not None,
            rar5_header_crypt=(
                {volume_index: (hdr_enc.salt, hdr_enc.kdf_count)}
                if hdr_enc is not None
                else {}
            ),
            comment=self.comment,
            members=self.members,
            sfx_offset=self.sfx_offset,
            is_volume=self.is_volume,
            needs_next_volume=self.needs_next_volume,
            damaged_service_headers=self.damaged_service_headers,
            damaged_service_headers_omitted=self.damaged_service_headers_omitted,
            truncated=self.truncated,
            damaged=self.damaged,
            end_block_missing_volumes=(
                [volume_index]
                if not self.end_block_seen
                and self.truncated is None
                and not self.stopped_at_damage
                and not self.ended_in_damage
                and self.open_error is None
                else []
            ),
            end_block_damaged_volumes=(
                {volume_index: self.end_block_damaged_at}
                if self.end_block_damaged_at is not None
                else {}
            ),
            trailing_data_volumes=(
                {volume_index: self.trailing_at} if self.trailing_at is not None else {}
            ),
            open_error=self.open_error,
            main_lost=self.main_lost,
            salvage_ended_in_damage=self.ended_in_damage,
            salvage_lost_at_end=self.pending_lost is not None,
            default_stop=self.default_stop,
            default_needs_next=self.default_needs_next,
        )


def _read_rar5_block(fd: _Readable) -> _Rar5Block | None:
    """Read one RAR5 block header and check its CRC; ``None`` at EOF.

    Reads the size vint byte-at-a-time rather than prefetching a large window and
    seeking back: :class:`_HeaderDecryptStream` has no ``seek``, and its ``tell``
    is the ciphertext cursor. Leftover ``_buf`` is not rewind room — mid-header
    it is still-owed plaintext; after ``header_size`` it is AES padding.
    """
    header_offset = _archive_offset(fd)
    preload = 4 + 1
    head = bytearray(read_exact(fd, preload))
    if not head:
        return None
    if len(head) < preload:
        raise _RarHeaderCutError("Unexpected EOF while reading RAR5 header")
    # The header-size vint starts at byte 4 (after the 4-byte CRC), and is at most
    # ``RAR5_HEADER_SIZE_VINT_MAX_BYTES`` bytes, as the RAR5 note requires. The cap
    # also keeps a crafted run of 0x80 bytes from driving a long byte-at-a-time read.
    while head[-1] & 0x80:
        if len(head) - 4 >= RAR5_HEADER_SIZE_VINT_MAX_BYTES:
            raise _RarHeaderSizeError(
                "Invalid RAR5 header size (variable-length integer longer than "
                f"{RAR5_HEADER_SIZE_VINT_MAX_BYTES} bytes)"
            )
        b = fd.read(1)
        if not b:
            raise _RarHeaderCutError("Unexpected EOF while reading RAR5 header size")
        head += b
    start_bytes = bytes(head)
    header_crc, pos = _load_le32(start_bytes, 0)
    # At most 3 bytes: under 2 MiB (``_RAR5_MAX_HEADER``), the note's cap.
    hdrlen, pos = load_vint(start_bytes, pos)
    header_size = pos + hdrlen
    hdata = start_bytes + read_exact(fd, header_size - len(start_bytes))
    if len(hdata) != header_size:
        raise _RarHeaderCutError("Unexpected EOF while reading RAR5 header body")
    data_offset = _archive_offset(fd)

    if header_crc != _crc32(memoryview(hdata)[4:]):
        try:
            damaged_type, _ = load_vint(hdata, pos)
        except CorruptionError:
            damaged_type = None
        if damaged_type == _RAR5_ENDARC and _rar5_end_block_shaped(hdata, pos):
            raise _RarEndBlockCrcError(header_offset, data_offset)
        error = _RarHeaderCrcError(
            f"RAR5 header CRC mismatch at offset {header_offset}"
        )
        # unrar parses a damaged header anyway and takes the next header's position
        # from its sizes (``arcread.cpp``); the walk does the same when the header
        # after it confirms them.
        try:
            error.damaged_block = _rar5_block_fields(
                hdata, pos, header_offset, header_size, data_offset
            )
        except CorruptionError:
            pass
        raise error

    return _rar5_block_fields(hdata, pos, header_offset, header_size, data_offset)


def _rar5_block_fields(
    hdata: bytes, pos: int, header_offset: int, header_size: int, data_offset: int
) -> _Rar5Block:
    """The common fields of a RAR5 header read from ``hdata`` at ``pos`` (after the
    size vint), whether or not its CRC matched."""
    block_type, pos = load_vint(hdata, pos)
    block_flags, pos = load_vint(hdata, pos)
    extra_size = 0
    add_size = 0
    if block_flags & _RAR5_FLAG_EXTRA:
        extra_size, pos = load_vint(hdata, pos)
    if block_flags & _RAR5_FLAG_DATA:
        add_size, pos = load_vint(hdata, pos)
    return _Rar5Block(
        block_type=block_type,
        flags=block_flags,
        hdata=hdata,
        pos=pos,
        header_offset=header_offset,
        header_size=header_size,
        data_offset=data_offset,
        add_size=add_size,
        extra_size=extra_size,
    )


def _rar5_decrypt_header(
    source: BinaryIO,
    iv: bytes,
    hdr_enc: _Rar5HdrEnc,
    password: str | bytes,
    kdf_cache: RarKdfCache,
    *,
    excluded: LibrariesOff,
) -> _HeaderDecryptStream:
    if hdr_enc.kdf_count > _RAR_MAX_KDF_SHIFT:
        raise CorruptionError(f"RAR5 kdf_count too large: {hdr_enc.kdf_count}")
    key = kdf_cache.rar5(password, hdr_enc.salt, 1 << hdr_enc.kdf_count)
    return _HeaderDecryptStream(source, key, iv, excluded=excluded)


def _check_rar5_password(
    check_value: bytes,
    kdf_count_shift: int,
    salt: bytes,
    password: str | bytes,
    *,
    kdf_cache: RarKdfCache | None = None,
) -> bool:
    """Verify the RAR5 header password against the check value.

    Returns ``True`` when the check value positively confirms the password (so a later
    header failure is genuine corruption, not a wrong password); ``False`` when the
    check value is unusable/absent (no verifier — a later failure is indistinguishable
    from a wrong password). Raises :class:`EncryptionError` when the password is
    provably wrong.
    """
    if len(check_value) != 12:
        return False
    if kdf_count_shift > _RAR_MAX_KDF_SHIFT:
        raise CorruptionError(f"RAR5 kdf_count too large: {kdf_count_shift}")
    hdr_check = check_value[:8]
    hdr_sum = check_value[8:]
    if not hmac.compare_digest(hashlib.sha256(hdr_check).digest()[:4], hdr_sum):
        return False
    kdf_count = (1 << kdf_count_shift) + 32
    derive = kdf_cache.rar5 if kdf_cache is not None else _rar5_s2k
    pwd_hash = derive(password, salt, kdf_count)
    pwd_check = bytearray(8)
    for i, v in enumerate(pwd_hash):
        pwd_check[i & 7] ^= v
    if not hmac.compare_digest(bytes(pwd_check), hdr_check):
        raise wrong_password_error("Wrong password for RAR5 header encryption")
    return True


def _rar5_dictionary_size(compress_info: int) -> int:
    """The dictionary size a RAR5 compression-info field declares, in bytes."""
    rar50 = (compress_info & _RAR5_ALGO_MASK) == _RAR5_ALGO_RAR50
    exponent = (compress_info >> _RAR5_DICT_SHIFT) & (0x0F if rar50 else 0x1F)
    size = _RAR5_DICT_BASE << exponent
    if not rar50:
        size += size // 32 * ((compress_info >> 15) & 0x1F)
    return size


@dataclass(slots=True)
class _Rar5FileExtras:
    """What the extra records of a RAR5 FILE or SERVICE header add to its fixed fields.

    :func:`_walk_rar5_file_extras` fills it; a field no record set keeps its default.
    """

    mtime: datetime | None
    """Starts as the fixed fields' mtime; a time record can replace it."""
    ctime: datetime | None = None
    atime: datetime | None = None
    blake2sp_hash: bytes | None = None
    file_redir: tuple[int, int, str] | None = None
    file_encryption: RarEncryptionInfo | None = None
    file_version: int | None = None
    owner: RarOwner | None = None
    flags: int = 0
    """RAR3-style member flags: ``_RAR3_FILE_PASSWORD`` for an encryption record."""
    encryption_damaged: bool = False
    skipped_records: list[tuple[str, int | None, str]] = field(default_factory=list)
    timestamp_issues: list[TimestampIssue] = field(default_factory=list)
    stop_reason: str | None = None
    """Why the walk stopped, or ``None`` if it ran to the end. Four exits reach it
    and they are not the same fault, so the diagnostic must not name one of them
    for all four: a single zero-size record is not "more than sixteen malformed"."""


def _walk_rar5_file_extras(
    hdata: bytes,
    pos: int,
    *,
    extra_size: int,
    header_offset: int,
    filename: str,
    extras: _Rar5FileExtras,
) -> None:
    """Read the extra records of a RAR5 FILE or SERVICE header into ``extras``.

    ``pos`` is where the fixed fields end. A record that cannot be read is dropped
    and listed in ``extras.skipped_records``. For the encryption record that also sets
    ``extras.encryption_damaged``: a member listed as plaintext when it is not is a
    wrong answer, not a missing one. A walk that cannot go on sets
    ``extras.stop_reason``.
    """
    unplaced_bytes = 0
    # The extra area is the header's last ``extra_size`` bytes, wherever the
    # fixed fields end — the same rule as the MAIN locator walk, and the one
    # ``unrar`` applies (``ProcessExtra50``). Walking on from the end of the
    # name instead reads the wrong bytes as records whenever the two disagree.
    extra_start = len(hdata) - extra_size
    if extra_start <= 0:
        # ``unrar`` 7.00 checks ``ExtraSize >= HeadSize`` when it reads the
        # size and reports "Corrupt header": an extra area that does not fit
        # in its own header is not one a walk can place. Both sizes count the
        # whole header, its CRC and size vint included, which is ``hdata``;
        # the oracle rows at ``len(hdata) - 1`` and ``len(hdata)`` pin it.
        raise CorruptionError(
            f"RAR5 header at offset {header_offset} declares an extra area of "
            f"{extra_size} bytes in a {len(hdata)}-byte header"
        )
    if extra_start < pos:
        # The area would overlap the fields already read. ``unrar`` ignores
        # the extras then and lists the member from its fixed fields. Do the
        # same, but through the stop reason: an unread area may hold the
        # encryption record, so the member is ``encryption_unknown`` rather
        # than silently plaintext.
        extras.stop_reason = "its extra area overlaps the header's fixed fields"
        pos = len(hdata)
    else:
        # A writer leaves no room here: the fixed fields end where the extra
        # area starts. ``unrar`` skips any bytes in between without a word and
        # lists the member, and so does this walk; but bytes no writer puts
        # there mean the header is damaged or crafted, which is what the
        # diagnostic (and a strict policy) is for. Should a later RAR add a
        # fixed field this parser does not read, this fires on every such
        # header and is the place to teach it.
        unplaced_bytes = extra_start - pos
        pos = extra_start
    # Walk extras until near end (allow 1 byte of padding like rarfile).
    while pos < len(hdata) - 1:
        if len(extras.skipped_records) >= _MAX_SKIPPED_HEADER_RECORDS:
            # Still inside the loop, so bytes remain; a member whose last
            # skipped record is also its last extra never gets here.
            extras.stop_reason = (
                f"more than {_MAX_SKIPPED_HEADER_RECORDS} of its extra "
                f"records were malformed"
            )
            break
        try:
            xsize, pos = load_vint(hdata, pos)
        except CorruptionError as exc:
            # ``load_vint`` does not advance ``pos`` on failure, so the
            # next record has no boundary. Stop, and say so.
            extras.skipped_records.append(("unknown", None, raw_message_of(exc)))
            extras.stop_reason = "an extra record's size could not be read"
            break
        if xsize < 1:
            # A record's body opens with its type vint, so one byte is the
            # smallest legal record: a type with no payload, which is what an
            # unimplemented record looks like. A declared size of zero names
            # nothing, so the size vint is wrong and the offset it puts the
            # next record at is wrong with it. It is also one attacker byte
            # per record, which is what made a crafted extra area expensive
            # rather than merely damaged. ``unrar`` 7.00 does carry on here
            # and gets a wrong answer for it — one such record in front of an
            # encrypted member and ``unrar l`` reports it as plaintext — so
            # the oracle that justifies the leniency above does not reach
            # this case.
            extras.skipped_records.append(
                ("unknown", None, "extra record declares a size of zero")
            )
            extras.stop_reason = "an extra record declared a size of zero"
            break
        if pos + xsize > len(hdata):
            extras.skipped_records.append(
                ("unknown", None, "extra record overruns the extra area")
            )
            extras.stop_reason = "an extra record overran the extra area"
            break
        xdata, pos = _load_bytes(hdata, xsize, pos)
        try:
            xtype, xpos = load_vint(xdata, 0)
        except CorruptionError as exc:
            # A body of the declared length whose type vint has no terminating
            # byte. The framing is intact — the next record's offset is known —
            # so this is a dropped record like any other, not a reason to stop.
            # Two attacker bytes apiece, which is what the cap at the loop head
            # keeps from becoming one retained tuple per extra byte.
            extras.skipped_records.append(("unknown", None, raw_message_of(exc)))
            continue
        try:
            if xtype == _RAR5_XFILE_TIME:
                extras.mtime, extras.ctime, extras.atime = _parse_rar5_xtime(
                    xdata,
                    xpos,
                    extras.mtime,
                    extras.ctime,
                    extras.atime,
                    filename=filename,
                    issues=extras.timestamp_issues,
                )
            elif xtype == _RAR5_XFILE_ENCRYPTION:
                extras.file_encryption = _parse_rar5_file_encryption(xdata, xpos)
                extras.flags |= _RAR3_FILE_PASSWORD
            elif xtype == _RAR5_XFILE_HASH:
                hash_type, xpos = load_vint(xdata, xpos)
                if hash_type == _RAR5_XHASH_BLAKE2SP:
                    extras.blake2sp_hash, xpos = _load_bytes(xdata, 32, xpos)
            elif xtype == _RAR5_XFILE_REDIR:
                redir_type, xpos = load_vint(xdata, xpos)
                redir_flags, xpos = load_vint(xdata, xpos)
                redir_name, xpos = _load_vstr(xdata, xpos)
                # The last record decides, as in ``unrar``: one of type 0 after a
                # link's makes the member a plain file again, with its data.
                extras.file_redir = (
                    None
                    if redir_type == _RAR5_XREDIR_NONE
                    else (
                        redir_type,
                        redir_flags,
                        redir_name.decode("utf8", "surrogateescape"),
                    )
                )
            elif xtype == _RAR5_XFILE_VERSION:
                _vflags, xpos = load_vint(xdata, xpos)
                file_version, xpos = load_vint(xdata, xpos)
                # Version 0 names no version, and ``unrar`` passes over it. A
                # second number is one no writer stores: ``unrar`` adds it to the
                # name after the first, so the first is kept and this one reported.
                if file_version:
                    if extras.file_version:
                        raise CorruptionError(
                            "a second file version record "
                            f"({file_version} after {extras.file_version})"
                        )
                    extras.file_version = file_version
            elif xtype == _RAR5_XFILE_OWNER:
                extras.owner = _parse_rar5_owner(xdata, xpos)
            # SERVICE / unknown: ignore
        except CorruptionError as exc:
            if xtype == _RAR5_XFILE_ENCRYPTION:
                # Dropping it silently would list the member as plaintext, the
                # wrong answer this library treats as the worst.
                extras.encryption_damaged = True
            # Drop this record and keep the member. The walk already ignores a
            # record type it does not know; a *known* type it cannot parse is
            # the same amount of missing information, and refusing the archive
            # over it loses every member that parsed. ``unrar`` 7.00 lists such
            # an archive. The caller surfaces this as a diagnostic, which under
            # a strict policy raises — so strictness stays available without
            # being the default. Whatever the record would have set keeps the
            # value it had; nothing half-written is committed, because each
            # branch assigns only on its own last statement.
            extras.skipped_records.append(
                (_RAR5_XNAMES.get(xtype, "unknown"), xtype, raw_message_of(exc))
            )

    if unplaced_bytes:
        # Added after the walk so the cap on malformed records counts records
        # only, and first because the bytes come first in the header.
        extras.skipped_records.insert(
            0,
            (
                RAR5_UNPLACED_BYTES,
                None,
                (
                    f"{unplaced_bytes} bytes between its fixed fields and its "
                    "declared extra area"
                ),
            ),
        )


def _parse_rar5_file_block(
    hdata: bytes,
    pos: int,
    *,
    block_flags: int,
    extra_size: int,
    header_offset: int,
    header_size: int,
    data_offset: int,
    add_size: int,
    volume_index: int,
) -> RarMemberInfo:
    """Build the member a RAR5 FILE or SERVICE header describes.

    Three steps: the fixed fields from ``pos`` (sizes, mode, name), the extra records
    at the end of the header (:func:`_walk_rar5_file_extras`), then the member, with
    the redirect record deciding whether it is a link.
    """
    file_flags, pos = load_vint(hdata, pos)
    file_size, pos = load_vint(hdata, pos)
    mode, pos = load_vint(hdata, pos)

    mtime: datetime | None = None
    crc32: int | None = None
    if file_flags & _RAR5_FILE_HAS_MTIME:
        mtime, pos = _load_unixtime(hdata, pos)
    if file_flags & _RAR5_FILE_HAS_CRC32:
        crc32, pos = _load_le32(hdata, pos)

    compress_info, pos = load_vint(hdata, pos)
    host_os_raw, pos = load_vint(hdata, pos)
    orig_filename, pos = _load_vstr(hdata, pos)
    # surrogateescape, not replace: two names that differ only in bytes that are not
    # UTF-8 stay two names, as they do in TAR, and the extraction name policy escapes
    # those bytes (O7). unrar is addressed from ``orig_filename``, not from this.
    filename = orig_filename.decode("utf8", "surrogateescape").rstrip("/")

    host_os = 2 if host_os_raw == _RAR5_OS_WINDOWS else 3  # RAR_OS_WIN32 / UNIX
    compress_type = _RAR3_M0 + ((compress_info >> 7) & 7)
    file_solid = bool(compress_info & _RAR5_COMPR_SOLID)
    is_directory = bool(file_flags & _RAR5_FILE_ISDIR)
    split_before = bool(block_flags & _RAR5_FLAG_SPLIT_BEFORE)
    split_after = bool(block_flags & _RAR5_FLAG_SPLIT_AFTER)

    extras = _Rar5FileExtras(mtime=mtime)
    if extra_size:
        _walk_rar5_file_extras(
            hdata,
            pos,
            extra_size=extra_size,
            header_offset=header_offset,
            filename=filename,
            extras=extras,
        )

    is_symlink = False
    is_hardlink_or_copy = False
    file_redir = extras.file_redir
    if file_redir is not None:
        rtype = file_redir[0]
        if rtype in (
            _RAR5_XREDIR_UNIX_SYMLINK,
            _RAR5_XREDIR_WINDOWS_SYMLINK,
            _RAR5_XREDIR_WINDOWS_JUNCTION,
        ):
            is_symlink = True
        elif rtype in (_RAR5_XREDIR_HARD_LINK, _RAR5_XREDIR_FILE_COPY):
            is_hardlink_or_copy = True

    # An unknown redirect is not a directory even under the directory flag: ``unrar``
    # creates nothing for it (``RarMemberInfo.has_unknown_redirect``).
    unknown_redirect = (
        file_redir is not None and file_redir[0] not in _RAR5_KNOWN_REDIRECTS
    )
    if is_directory and not is_symlink and not unknown_redirect:
        filename = filename + "/"

    member = RarMemberInfo(
        filename=filename,
        orig_filename=orig_filename,
        file_size=file_size,
        compress_size=add_size,
        compress_type=compress_type,
        crc32=crc32,
        blake2sp_hash=extras.blake2sp_hash,
        mtime=extras.mtime,
        ctime=extras.ctime,
        atime=extras.atime,
        mode=mode,
        host_os=host_os,
        flags=extras.flags,
        file_redir=file_redir,
        file_encryption=extras.file_encryption,
        header_offset=header_offset,
        header_size=header_size,
        data_offset=data_offset,
        extract_version=50,
        file_solid=file_solid,
        is_directory=is_directory and not is_symlink,
        is_symlink=is_symlink,
        is_hardlink_or_copy=is_hardlink_or_copy,
        # What the header actually said, and only that. A member whose walk
        # stopped before the encryption record could be ruled out is not
        # "not encrypted" — it is *unknown*, which is ``encryption_unknown``
        # rather than this flag. Keeping the two apart is what stops one
        # damaged member from reporting a whole plaintext archive as encrypted.
        is_encrypted=extras.file_encryption is not None,
        volume_index=volume_index,
        split_before=split_before,
        split_after=split_after,
        size_unknown=bool(file_flags & _RAR5_FILE_UNKNOWN_SIZE),
        file_version=extras.file_version,
        owner=extras.owner,
        # RAR5 keeps the directory flag apart from the dictionary bits, so a
        # directory-flagged link reports what its compression info declares.
        dictionary_size=0
        if is_directory and not is_symlink
        else _rar5_dictionary_size(compress_info),
        rar5_algorithm_version=compress_info & _RAR5_ALGO_MASK,
        skipped_header_records=tuple(extras.skipped_records),
        header_walk_stop_reason=extras.stop_reason,
        encryption_damaged=extras.encryption_damaged,
        timestamp_issues=tuple(extras.timestamp_issues)
        if extras.timestamp_issues
        else (),
    )
    _settle_unknown_stored_size(member)
    return member


def _parse_rar5_owner(xdata: bytes, pos: int) -> RarOwner:
    """The fields of a RAR5 owner record (``FHEXTRA_UOWNER``) after its type vint.

    Flags, then each field its flag announces, in order: user name and group name
    (vint length, bytes), user id and group id (vints). Names are decoded as UTF-8,
    with any other byte kept as a lone surrogate, as for link targets.
    """
    flags, pos = load_vint(xdata, pos)
    uname = gname = None
    uid = gid = None
    if flags & _RAR5_XOWNER_UNAME:
        raw, pos = _load_vstr(xdata, pos)
        uname = raw.decode("utf8", "surrogateescape")
    if flags & _RAR5_XOWNER_GNAME:
        raw, pos = _load_vstr(xdata, pos)
        gname = raw.decode("utf8", "surrogateescape")
    if flags & _RAR5_XOWNER_UID:
        uid, pos = load_vint(xdata, pos)
    if flags & _RAR5_XOWNER_GID:
        gid, pos = load_vint(xdata, pos)
    return RarOwner(uname, gname, uid, gid)


def _apply_rar5_unix_ns(
    xdata: bytes, pos: int, dt: datetime | None, *, present: bool
) -> tuple[datetime | None, int]:
    """Consume a unix-ns extra when the corresponding HAS_* flag is set.

    The nsec word is present whenever HAS_* is set, even if the timestamp
    itself failed to decode — skip it and the later fields desync.
    """
    if not present:
        return dt, pos
    if pos + 4 > len(xdata):
        # Truncated ns word: keep whatever decoded, do not abort the listing.
        return dt, pos
    nsec, pos = _load_le32(xdata, pos)
    if dt is None:
        return None, pos
    try:
        return dt.replace(microsecond=min(nsec // 1000, 999999)), pos
    except ValueError:
        return dt, pos


def _parse_rar5_xtime(
    xdata: bytes,
    pos: int,
    current_mtime: datetime | None,
    current_ctime: datetime | None = None,
    current_atime: datetime | None = None,
    *,
    filename: str = "",
    issues: list[TimestampIssue] | None = None,
) -> tuple[datetime | None, datetime | None, datetime | None]:
    """Apply one RAR5 time extra. A FILETIME out of ``datetime``'s range is
    ``None`` and, when ``issues`` is given, is recorded there."""
    tflags, pos = load_vint(xdata, pos)

    def ldr(field: str, at: int) -> tuple[datetime | None, int]:
        if tflags & _RAR5_XTIME_UNIXTIME:
            return _load_unixtime(xdata, at)
        return _load_windowstime(
            xdata, at, filename=filename, field=field, issues=issues
        )

    mtime = current_mtime
    ctime = current_ctime
    atime = current_atime
    if tflags & _RAR5_XTIME_HAS_MTIME:
        mtime, pos = ldr("mtime", pos)
    if tflags & _RAR5_XTIME_HAS_CTIME:
        ctime, pos = ldr("ctime", pos)
    if tflags & _RAR5_XTIME_HAS_ATIME:
        atime, pos = ldr("atime", pos)
    if tflags & _RAR5_XTIME_UNIXTIME_NS:
        mtime, pos = _apply_rar5_unix_ns(
            xdata, pos, mtime, present=bool(tflags & _RAR5_XTIME_HAS_MTIME)
        )
        ctime, pos = _apply_rar5_unix_ns(
            xdata, pos, ctime, present=bool(tflags & _RAR5_XTIME_HAS_CTIME)
        )
        atime, pos = _apply_rar5_unix_ns(
            xdata, pos, atime, present=bool(tflags & _RAR5_XTIME_HAS_ATIME)
        )
    return mtime, ctime, atime


def _parse_rar5_file_encryption(xdata: bytes, pos: int) -> RarEncryptionInfo:
    algo, pos = load_vint(xdata, pos)
    flags, pos = load_vint(xdata, pos)
    kdf_count, pos = _load_byte(xdata, pos)
    salt, pos = _load_bytes(xdata, 16, pos)
    iv, pos = _load_bytes(xdata, 16, pos)
    check_value = None
    if flags & _RAR5_XENC_CHECKVAL:
        check_value, pos = _load_bytes(xdata, 12, pos)
    return RarEncryptionInfo(
        algo=algo,
        flags=flags,
        kdf_count=kdf_count,
        salt=salt,
        iv=iv,
        check_value=check_value,
    )
