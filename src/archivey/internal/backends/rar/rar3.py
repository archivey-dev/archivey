"""The RAR 1.5-4 header walk.

Reads the RAR3-family block sequence (MARK / MAIN / FILE / SUB / old comment / ENDARC,
each ``CRC16 | type | flags | header_size``) into :class:`~.headers.RarArchive` rows:
the FILE header and its extended times, owner and file-version fields, RAR3 name
decoding (8-bit and the compressed Unicode form), old-style comment sub-blocks and
``-hp`` header decryption. :mod:`.parser` starts the walk; :mod:`.headers` holds what it
shares with the RAR5 walk.

RAR3 Unicode filename decompression is adapted from ``rarfile`` 4.3
(https://github.com/markokr/rarfile), Copyright (c) 2005-2024 Marko Kreen, used under
the ISC License (see the notice at the bottom of this file).
"""

from __future__ import annotations

import io
import struct
from collections.abc import Iterator
from datetime import datetime
from typing import TYPE_CHECKING, BinaryIO, Literal, NamedTuple

from archivey.exceptions import (
    CorruptionError,
    EncryptionError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.rar.crypto import (
    RarKdfCache,
    _HeaderDecryptStream,
    aes_cbc_decrypt,
)
from archivey.internal.backends.rar.headers import (
    _MAX_DAMAGED_HEADER_CHAIN,
    _PRIVATE_WALK_ERRORS,
    _RAR3_FILE_PASSWORD,
    _RAR3_M0,
    NEED_FIRST_VOLUME_MSG,
    RAR3_UOW_NAME,
    RAR_ID,
    DamagedServiceHeader,
    ForwardMember,
    RarArchive,
    RarFound,
    RarMemberInfo,
    RarOwner,
    TrailingData,
    _add_damage,
    _add_skipped_uow,
    _append_damaged_service_header,
    _archive_offset,
    _charge_metadata,
    _comment_digest_matches,
    _crc32,
    _crc_damaged_service_header,
    _damaged_header,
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
    _Rar3Comment,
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
    _set_uow_owner,
    _settle_damaged_split_after,
    _settle_unknown_stored_size,
    _solid_damage_after,
    _span_in_file,
    comment_metadata_bytes,
)
from archivey.internal.backends.rar.unar import walk_solid_start
from archivey.internal.excluded_libraries import NO_EXCLUSIONS, LibrariesOff
from archivey.internal.listing_limits import text_bytes
from archivey.internal.name_encoding import NO_NAME_FALLBACK, NameFallback
from archivey.internal.password import wrong_password_error
from archivey.internal.streams.streamtools import read_exact
from archivey.internal.timestamps import (
    TimestampIssue,
    dos_to_datetime,
)
from archivey.terminal import quoted

if TYPE_CHECKING:
    from archivey.internal.salvage import HeaderSearch


RAR3_UOW_NO_NUL = "no NUL in its owner data"


# RAR3 block types
_RAR3_MARK = 0x72


_RAR3_MAIN = 0x73


_RAR3_FILE = 0x74


_RAR3_OLD_COMMENT = 0x75


_RAR3_SUB = 0x7A


_RAR3_ENDARC = 0x7B


#: The old AV (0x76) and signature (0x79) blocks. Old writers did not set their
#: CRC16, and ``unrar`` does not check it.
_RAR3_UNCHECKED_BLOCKS = frozenset({0x76, 0x79})


#: The old sub block (0x77) and its Unix-owner sub type (``UO_HEAD``). RAR 2.x left
#: the owner and group names out of the header size and put them in the CRC16, so
#: ``unrar`` does not check that one either. The sub type follows the common header
#: and the 4-byte data size.
_RAR3_OLD_SERVICE = 0x77
#: The old blocks whose data size ``unrar`` reads without looking at ``LONG_BLOCK``:
#: the sub block and the recovery record (0x78) of RAR 2.x.
_RAR3_OLD_DATA_BLOCKS = frozenset({_RAR3_OLD_SERVICE, 0x78})
_RAR3_OLD_UNIX_OWNER = 0x101
_RAR3_OLD_SERVICE_SUBTYPE = slice(11, 13)


#: Where the CRC16 of a standalone old comment block stops: after the common header and
#: the unpacked size, version, method and comment CRC16.
_RAR3_OLD_COMMENT_CRC_END = 13


# RAR3 MAIN flags
_RAR3_MAIN_VOLUME = 0x0001


_RAR3_MAIN_COMMENT = 0x0002


_RAR3_MAIN_SOLID = 0x0008


_RAR3_MAIN_NEW_NUMBERING = 0x0010


_RAR3_MAIN_PASSWORD = 0x0080


_RAR3_MAIN_ENCRYPTVER = 0x0200


# RAR3 FILE flags
_RAR3_FILE_SPLIT_BEFORE = 0x0001


_RAR3_FILE_SPLIT_AFTER = 0x0002


_RAR3_FILE_COMMENT = 0x0008


_RAR3_FILE_SOLID = 0x0010


_RAR3_FILE_DIRECTORY = 0x00E0


# The DOS directory attribute, which RAR 1.3-1.5 headers use in place of the
# dictionary bits; the first UNP_VER whose dictionary bits mark a directory.
_RAR3_DOS_DIRECTORY_ATTRIBUTE = 0x10


_RAR3_UNP_VER_DIRECTORY_BITS = 20


_RAR3_FILE_LARGE = 0x0100


_RAR3_FILE_UNICODE = 0x0200


_RAR3_FILE_SALT = 0x0400
# The extract version from which a RAR3/4 member's data is AES-128 encrypted (RAR 2.9).
# Earlier versions used RAR 2.0's own cipher, which archivey does not decrypt.
RAR3_AES_EXTRACT_VERSION = 29


_RAR3_FILE_VERSION = 0x0800


_RAR3_FILE_EXTTIME = 0x1000


_RAR3_LONG_BLOCK = 0x8000


_RAR3_OS_UNIX = 3


# MS-DOS, OS/2 and Win32: hosts whose RAR writers store an 8-bit name in the OEM
# code page (see ``_decode_rar3_8bit_name``).
_RAR3_OEM_HOSTS = frozenset({0, 1, 2})


# Dictionary sizes. RAR3 keeps a 3-bit exponent in FILE flags bits 5-7 over a 64 KiB
# base (the value 7 marks a directory instead), so the format's largest is 4 MiB.
# RAR5 keeps it in compression-info bits 10-14 over a 128 KiB base. Algorithm 0
# (RAR 5.0) reads only the low 4 bits of it, so its largest is 4 GiB. Algorithm 1
# (RAR 7.0) reads all 5 bits and adds bits 15-19 in 1/32 steps of the power of two.
# The masks follow RARLAB unrar 7.00, the program whose allocation this sizes.
_RAR3_DICT_BASE = 0x10000


# The same three bits as ``_RAR3_FILE_DIRECTORY``: all ones is the directory marker.
_RAR3_DICT_MASK = 0x00E0


_RAR3_DICT_SHIFT = 5


_RAR3_ENDARC_NEXT_VOLUME = 0x0001


_RAR3_ENDARC_DATACRC = 0x0002


# RAR 3.0 and later record the volume's 0-based number in its end block (RARLAB
# ``EARC_VOLNUMBER``); RAR 1.5 / 2.x do not.
_RAR3_ENDARC_VOLNUMBER = 0x0008


# 7-byte common header, then optional data CRC (4), volume number (2) and the
# reserved space RAR 2.x writers leave (7).
_RAR3_ENDARC_MAX_HEADER = 7 + 4 + 2 + 7


_S_BLK_HDR = struct.Struct("<HBHH")


_S_FILE_HDR = struct.Struct("<LLBLLBBHL")


_S_COMMENT_HDR = struct.Struct("<HBBH")


_S_SHORT = struct.Struct("<H")


# Bit 0 of a RAR 2.9-4 SERVICE header's attribute field (unrar's
# ``SUBHEAD_FLAGS_CMT_UNICODE``): the ``CMT`` payload is UTF-16LE. Without it unrar
# reads the payload as 8-bit text up to the first NUL (``Archive::ReadCommentData``).
_RAR3_SUBHEAD_CMT_UNICODE = 0x01


# The largest comment RARLAB ``rar`` writes and ``unrar`` shows: ``rar`` cuts a
# longer comment file to this size. A compressed RAR 2.9-4 ``CMT`` that declares
# more, or whose packed data is larger (``rar`` compresses a comment only when that
# makes it smaller), is dropped before its bytes are read or its decode is run. A
# stored ``CMT`` is not capped: its bytes are the text, and ``max_metadata_bytes``
# weighs all of them.
RAR3_MAX_COMMENT_SIZE = 0x40000


def rar3_main_crc_end(flags: int) -> int:
    """Exclusive end of MAIN-header CRC coverage, from the start of the block.

    Shared with the SFX hit validator so a flag-walk change cannot silently
    desync detection from the parser.
    """
    pos = _S_BLK_HDR.size
    if flags & _RAR3_LONG_BLOCK:
        pos += 4
    pos += 6
    if flags & _RAR3_MAIN_ENCRYPTVER:
        pos += 1
    return pos


def _rar3_end_block_shaped(flags: int, header_size: int) -> bool:
    """Whether a RAR 1.5-4 header has an end block's shape, whatever its CRC.

    An end block has no data area, so no ``LONG_BLOCK`` flag, and its header is 7
    bytes plus at most a data CRC (4), a volume number (2) and 7 reserved bytes:
    20 at most. A FILE header's fixed fields are 25 bytes past the 7-byte common
    header, so even one with ``LONG_BLOCK`` clear is larger than that.
    """
    return not flags & _RAR3_LONG_BLOCK and header_size <= _RAR3_ENDARC_MAX_HEADER


def _rar3_end_block_volume_number(
    hdata: bytes, flags: int, header_size: int
) -> int | None:
    """The 0-based volume number a RAR 1.5-4 end block records, or ``None``.

    It follows the 7-byte common header and the optional data CRC. RAR 3.0 and
    later write it on every volume; RAR 1.5 / 2.x, and a header too short to hold
    it, give ``None``.
    """
    if not flags & _RAR3_ENDARC_VOLNUMBER:
        return None
    pos = 7 + (4 if flags & _RAR3_ENDARC_DATACRC else 0)
    if pos + 2 > header_size:
        return None
    return int.from_bytes(hdata[pos : pos + 2], "little")


#: :meth:`_Rar3Walk._probe` found the end of the file where a header would start.
_PROBE_END = "end"


#: :meth:`_Rar3Walk._probe` found an intact end block with only zeros after it.
_PROBE_CLEAN_END = "clean end"


def _solid_damage_after_unconfirmed(
    current: Literal["member", "service", "unconfirmed"] | None,
) -> Literal["member", "service", "unconfirmed"]:
    """``RarMemberInfo.after_damaged_header`` for the members after an unconfirmed
    member salvage listed in a solid archive. Like a SERVICE header with data, it
    refuses a member with no digest, so it replaces ``"member"`` and nothing else."""
    return current if current in ("service", "unconfirmed") else "unconfirmed"


def _check_rar3_crc(
    header_crc: int,
    data: bytes,
    what: str,
    *,
    encrypted: bool,
    proven: bool,
) -> bool:
    """Check a RAR3 header's CRC16 and return the updated password proof.

    RAR3 has no header password verifier: a mismatch in an encrypted header is a wrong
    password until a match has proven the key.
    """
    calc = _crc32(data) & 0xFFFF
    if header_crc != calc:
        if encrypted and not proven:
            raise wrong_password_error(
                "Failed to decrypt RAR3 headers (wrong password?)"
            )
        raise _RarHeaderCrcError(
            f"RAR3 {what} header CRC mismatch: expected {header_crc:#x}, got {calc:#x}"
        )
    return proven or encrypted


def _dos_time_issue(stamp: int, field: str, filename: str) -> TimestampIssue:
    """The report for a nonzero DOS word that
    :func:`~archivey.internal.timestamps.dos_to_datetime` could not use."""
    return TimestampIssue(
        field=field,
        source="dos",
        value_repr=f"0x{stamp:08x}",
        message=f"Invalid RAR DOS timestamp for {quoted(filename)}: 0x{stamp:08x}",
    )


def decode_rar3_cmt_text(raw: bytes, *, utf16: bool, encoding: str | None) -> str:
    """Decode the unpacked text of a RAR 1.5-4 comment.

    Two sources reach it: a RAR 2.9-4 ``CMT`` SERVICE header, and a RAR 1.5-2.x
    old-style COMMENT subblock (always 8-bit, so ``utf16`` is false).
    ``utf16`` is ``_RAR3_SUBHEAD_CMT_UNICODE`` from a ``CMT`` header's attribute field.
    With it, unrar converts ``CmtSize / 2`` units, so an odd trailing byte is
    dropped rather than shown as U+FFFD, and the text is cut at the first NUL
    *character*: ASCII text in UTF-16LE is full of NUL bytes. A unit without its
    partner stays as that unit (``surrogatepass``), as it does in a RAR3 Unicode name.
    Without it, the payload is 8-bit text (:func:`_decode_comment_text`).
    """
    if not utf16:
        return _decode_comment_text(raw, encoding=encoding)
    even = raw[: len(raw) - len(raw) % 2]
    return even.decode("utf-16le", "surrogatepass").split("\0", 1)[0]


def _decode_comment_text(raw: bytes, *, encoding: str | None) -> str:
    """Decode an 8-bit RAR 1.5-4 comment the way ``unrar`` reads it.

    The text ends at the first NUL, because ``unrar`` hands the bytes to a C-string
    conversion (``DoGetComment``, ``Archive::ReadCommentData``). What is left is UTF-8
    if it is valid, else the caller's ``fallback_encoding``, else windows-1252. A byte
    the code page cannot decode (five are undefined in windows-1252) survives as a lone
    surrogate, as it does in a name. The order and the error handler are the ones
    ``_decode_rar3_8bit_name`` uses for a name, and the ones a ZIP comment uses; keep
    them in step. Only the last fallback differs from a name's: ``unrar`` reads a
    comment as windows-1252 whatever the host OS.

    A RAR 1.5-4 comment is 8-bit text whose code page is not recorded. It is never
    guessed as UTF-16LE: almost any even-length byte string decodes that way, so
    ``caf\xe9 ok!`` came out as CJK. The one UTF-16LE comment is a RAR 2.9-4 ``CMT``
    SERVICE header with ``_RAR3_SUBHEAD_CMT_UNICODE`` set, decoded on its own path.
    """
    text = raw.split(b"\0", 1)[0]
    try:
        return text.decode("utf8")
    except UnicodeDecodeError:
        pass
    if encoding is not None:
        try:
            return text.decode(encoding, "surrogateescape")
        except UnicodeError:
            # A codec that refuses the bytes or the handler outright (``utf-32`` on a
            # length that is not a multiple of four, ``idna``): decode as without
            # ``fallback_encoding``.
            pass
    return text.decode("windows-1252", "surrogateescape")


def _decode_rar3_8bit_name(
    raw: bytes, *, host_os: int, name_fallback: NameFallback
) -> tuple[str, str | None]:
    """Decode a RAR 1.5-4 name stored as 8-bit bytes, whose code page is not recorded.
    Returns the text and the codec that decoded it past UTF-8, ``None`` for UTF-8.

    Strict UTF-8 is tried first, with or without the header's Unicode flag, because
    ``rar`` on Unix stores the locale's bytes, which today are UTF-8. The caller's
    ``fallback_encoding`` applies only to bytes that are not valid UTF-8, as it does for
    a TAR name or a ZIP name without the UTF-8 flag. Without it, such bytes are in the
    writer's code page. WinRAR on DOS, OS/2 and Windows writes the OEM code page, which
    is how Windows ``unrar`` reads the name back (``ArcCharToWide`` with ``ACTW_OEM``),
    so cp437 is used for those hosts. For a Unix or other host it is the locale's
    single-byte charset, and windows-1252 is used. ``dev-docs/formats/rar.md`` §7 has
    the evidence. UTF-16LE is never tried: almost any even-length byte string decodes as
    UTF-16LE, and a RAR3 UTF-16 name is stored in its own encoded field.

    ``_decode_comment_text`` decodes an 8-bit comment in the same order, but never by a
    guess; keep the two in step.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        name_fallback.note_utf8(raw, text)
        return text, None
    known = name_fallback.decode_path(raw)
    if known is not None:
        return known
    fallback = "cp437" if host_os in _RAR3_OEM_HOSTS else "windows-1252"
    # windows-1252 leaves five bytes undefined; surrogateescape keeps each one distinct.
    return raw.decode(fallback, "surrogateescape"), fallback


def _decode_rar3_unicode_name(std_name: bytes, encdata: bytes) -> str | None:
    """Decode a RAR3 compressed Unicode name, or None if it is corrupt.

    RAR 2.9-4 store a file name as two fields separated by a NUL: an 8-bit name
    in the local/OEM charset, then a compressed UTF-16 name. The compressed form
    is a *delta against the 8-bit name*, which is why both are needed: they are
    position-aligned, character i of the Unicode name against byte i of the
    8-bit one, so ``pos`` indexes the output and ``std_name`` at the same time.

    ``encdata[0]`` is the high UTF-16 byte shared by most of the name. The rest
    is a stream of 2-bit opcodes, four per flags byte, MSB first:

      0  next byte is a low byte, high byte 0        (ASCII / Latin-1)
      1  next byte is a low byte, high byte ``hi``
      2  next two bytes are the low and high bytes   (anything else)
      3  run: the next k characters equal the 8-bit name's, optionally shifted
         by a correction byte. k is 2..129, so one opcode byte can emit 129
         code units.

    Bounded by construction: a t=0/1/2 unit costs an encoding byte and a run
    unit costs a ``std_name`` byte, so the output cannot exceed
    ``len(std_name) + len(encdata)``. (``encdata[0]`` is ``hi`` and any output
    needs a flags byte, so the live length is strictly less; there is no
    runtime cap because it cannot fire.) Overrunning either field means the
    name is corrupt: return None and let the caller fall back to the 8-bit
    field.

    Without that stop, an empty 8-bit field plus RLE-heavy ``encdata`` spent
    ~11 s of CPU at the ``uint16`` ``name_size`` ceiling (~6.7e6 code units,
    13.5 MB, discarded before any member existed). The memory was always
    bounded by ``name_size``; the CPU was not, other than the file size.
    (unrar encname.cpp, EncodeFileName::Decode; ported via rarfile.)
    """
    out = bytearray()
    pos = 0  # output character index AND index into std_name - aligned
    try:
        hi = encdata[0]
        encpos = 1
        flagbits = 0
        flags = 0
        while encpos < len(encdata):
            if flagbits == 0:
                flags = encdata[encpos]
                encpos += 1
                flagbits = 8
            flagbits -= 2
            t = (flags >> flagbits) & 3
            if t == 0:
                out += bytes((encdata[encpos], 0))
                encpos += 1
                pos += 1
            elif t == 1:
                out += bytes((encdata[encpos], hi))
                encpos += 1
                pos += 1
            elif t == 2:
                lo, c_hi = encdata[encpos], encdata[encpos + 1]
                encpos += 2
                out += bytes((lo, c_hi))
                pos += 1
            else:
                n = encdata[encpos]
                encpos += 1
                # ``n & 0x80`` selects the high-byte=hi / correction path even
                # when the correction byte is 0. Folding that into
                # ``if correction:`` would emit high-byte 0 instead of ``hi``.
                if n & 0x80:
                    correction = encdata[encpos]
                    encpos += 1
                    k = (n & 0x7F) + 2
                    run = std_name[pos : pos + k]
                    if len(run) != k:
                        raise IndexError
                    block = bytearray(2 * k)
                    if correction:
                        block[0::2] = bytes((b + correction) & 0xFF for b in run)
                    else:
                        block[0::2] = run
                    block[1::2] = bytes((hi,)) * k
                else:
                    k = n + 2
                    run = std_name[pos : pos + k]
                    if len(run) != k:
                        raise IndexError
                    block = bytearray(2 * k)
                    block[0::2] = run
                out += block
                pos += k
    except IndexError:
        return None
    # surrogatepass: the field is UTF-16 code units, and NTFS lets a name hold a
    # surrogate without its partner. The unit stays in the name, as the 7z reader
    # keeps it; extraction decides what reaches disk. ``out`` has an even length, so
    # the decode cannot fail, and a valid pair still decodes as one character.
    return out.decode("utf-16le", "surrogatepass")


def _fix_rar3_astral_truncation(unicode_name: str, std_name: bytes) -> str:
    """Recover non-BMP (astral) characters truncated by the RAR3 Unicode name compressor.

    *Astral* is the usual Unicode term for a code point above the Basic
    Multilingual Plane — U+10000 and up, stored as a UTF-16 surrogate pair.

    RAR 2.9–4 encode filenames as compressed UTF-16, which cannot represent those
    characters: an emoji like ``😀`` (U+1F600) is stored as a single truncated
    code unit (U+F600, in the Private Use Area) instead of a surrogate pair. The
    legacy 8-bit name field carries the same name — commonly as UTF-8 — so where
    the decompressed name shows a surrogate/PUA code unit exactly ``0x10000``
    below the 8-bit name's character, prefer the 8-bit decoding. (Workaround
    ported from the v1 reader's ``get_non_corrupted_filename``.)
    """
    try:
        utf8_name = std_name.decode("utf-8")
    except UnicodeDecodeError:
        return unicode_name
    if utf8_name == unicode_name:
        return unicode_name
    for u16c, u8c in zip(unicode_name, utf8_name):
        u16 = ord(u16c)
        if (0xD800 <= u16 <= 0xDFFF or 0xE000 <= u16 <= 0xF8FF) and ord(
            u8c
        ) == u16 + 0x10000:
            return utf8_name
    return unicode_name


def _parse_rar3_old_comment_subblocks(
    hdata: bytes, pos: int, *, encoding: str | None
) -> str | _Rar3Comment | None:
    """Read a RAR 1.5/2.x COMMENT subblock appended to a MAIN or FILE header.

    The enclosing header's CRC ends before these subblocks, despite its
    ``header_size`` including them. Keep malformed trailing subblocks ignorable:
    older archives were previously listed after skipping this region entirely.
    """
    comment: str | _Rar3Comment | None = None
    while pos + _S_BLK_HDR.size <= len(hdata):
        _, block_type, flags, block_size = _S_BLK_HDR.unpack_from(hdata, pos)
        next_pos = pos + block_size
        pos += _S_BLK_HDR.size
        if block_size < _S_BLK_HDR.size or next_pos > len(hdata):
            break
        if block_type == _RAR3_OLD_COMMENT and pos + _S_COMMENT_HDR.size <= next_pos:
            unpacked_size, extract_version, compress_type, crc16 = (
                _S_COMMENT_HDR.unpack_from(hdata, pos)
            )
            packed = hdata[pos + _S_COMMENT_HDR.size : next_pos]
            if flags & (_RAR3_FILE_PASSWORD | _RAR3_FILE_SALT):
                # An encrypted comment is a known limitation, stored or compressed:
                # no available writer produces one, so no decode path could be
                # tested. A stored one would otherwise be taken as plaintext.
                comment = None
            elif compress_type == _RAR3_M0:
                if _crc32(packed) & 0xFFFF == crc16:
                    comment = _decode_comment_text(packed, encoding=encoding)
            else:
                comment = _Rar3Comment(
                    packed=packed,
                    unpacked_size=unpacked_size,
                    extract_version=extract_version,
                    compress_type=compress_type,
                    flags=flags,
                    crc16=crc16,
                )
        pos = next_pos
    return comment


class _Rar3Block(NamedTuple):
    """One RAR 1.5-4 block header, read and framed but not yet checked or acted on."""

    start: int
    """Where the block starts in the volume, before the salt of an encrypted header."""
    encrypted: bool
    header_offset: int
    header_crc: int
    block_type: int
    flags: int
    header_size: int
    hdata: bytes
    """The whole header, its CRC field included."""
    data_offset: int
    add_size: int
    """The data-area size the common header declares (``LONG_BLOCK``), else 0. An old
    sub block or recovery block declares one with the flag clear too."""
    pos: int
    """Where the type-specific fields start in ``hdata``."""


def _parse_rar3(
    source: BinaryIO,
    *,
    password: str | bytes | None,
    kdf_cache: RarKdfCache,
    excluded: LibrariesOff = NO_EXCLUSIONS,
    sfx_offset: int,
    volume_index: int = 0,
    max_members: int | None,
    max_metadata_bytes: int | None,
    name_fallback: NameFallback = NO_NAME_FALLBACK,
    password_proven: bool = False,
    salvage: _RarSalvage | None = None,
) -> RarArchive:
    """Walk one RAR 1.5-4 volume from its signature to its end block (:class:`_Rar3Walk`)."""
    _require_exact(source, len(RAR_ID), "RAR3 signature")
    return _Rar3Walk(
        source,
        password=password,
        kdf_cache=kdf_cache,
        excluded=excluded,
        sfx_offset=sfx_offset,
        volume_index=volume_index,
        max_members=max_members,
        max_metadata_bytes=max_metadata_bytes,
        name_fallback=name_fallback,
        password_proven=password_proven,
        salvage=salvage,
    ).run()


def _read_rar3_block(
    header_fd: _Readable, header_start: int, encrypted: bool
) -> _Rar3Block | None:
    """Read and frame one RAR 1.5-4 block header; ``None`` when no byte is left.

    Nothing is checked but the framing: the CRC16 covers type-specific bytes, so the
    caller checks it. A header the file holds only part of raises
    :class:`_RarHeaderCutError`; an invalid size raises :class:`_RarHeaderSizeError`,
    or a plain ``CorruptionError`` when the header's CRC16 matches.
    """
    header_offset = _archive_offset(header_fd)
    buf = read_exact(header_fd, _S_BLK_HDR.size)
    if not buf:
        return None
    if len(buf) < _S_BLK_HDR.size:
        raise _RarHeaderCutError("Unexpected EOF while reading RAR3 block header")

    header_crc, block_type, flags, header_size = _S_BLK_HDR.unpack_from(buf)
    if header_size < _S_BLK_HDR.size:
        raise _RarHeaderSizeError(f"Invalid RAR3 header size: {header_size}")
    if header_size > _S_BLK_HDR.size:
        rest = read_exact(header_fd, header_size - _S_BLK_HDR.size)
        if len(rest) != header_size - _S_BLK_HDR.size:
            raise _RarHeaderCutError("Unexpected EOF while reading RAR3 header body")
        hdata = buf + rest
    else:
        hdata = buf
    data_offset = _archive_offset(header_fd)

    pos = _S_BLK_HDR.size
    if flags & _RAR3_LONG_BLOCK:
        if header_size < pos + 4:
            # The size is too small, but the CRC16 it frames can still be checked. One
            # that matches means the header was written this way, not damaged: it
            # refuses the archive, as any other invalid field under a good CRC does.
            written = header_crc == _crc32(hdata[2:]) & 0xFFFF
            raise (CorruptionError if written else _RarHeaderSizeError)(
                f"Invalid RAR3 header size: {header_size}, too small for the packed "
                "size its flags declare"
            )
        add_size, pos = _load_le32(hdata, pos)
    elif block_type in _RAR3_OLD_DATA_BLOCKS and header_size >= pos + 4:
        # ``unrar`` reads the data size of these two old blocks whatever the flag
        # says (``ReadHeader15``), so the walk steps over the same bytes.
        add_size, _ = _load_le32(hdata, pos)
    else:
        add_size = 0
    return _Rar3Block(
        start=header_start,
        encrypted=encrypted,
        header_offset=header_offset,
        header_crc=header_crc,
        block_type=block_type,
        flags=flags,
        header_size=header_size,
        hdata=hdata,
        data_offset=data_offset,
        add_size=add_size,
        pos=pos,
    )


class _Rar3Walk:
    """The header walk over one RAR 1.5-4 volume.

    A volume is a chain of blocks, each a header and an optional data area. The walk
    reads one header at a time and skips its data area to reach the next:

    1. ``MARK`` is the signature block, skipped.
    2. ``MAIN`` says whether the archive is solid, a volume of a set, and whether
       every later header is encrypted. It may carry an old-style comment.
    3. ``FILE`` is a member. ``SUB`` is a service header: ``UOW`` holds the owner of
       the file before it, and ``CMT`` holds the archive comment, or a solid file's
       comment.
    4. ``ENDARC`` ends the volume and says whether another volume follows.

    Any other block type is skipped. A file that ends where a header should start is
    a clean end: RAR 1.5-4 writers may omit ``ENDARC``. A cut stops the walk and keeps
    the members listed before it (``RarArchive.truncated``). A plain ``FILE`` or
    ``SUB`` header after ``MAIN`` whose CRC fails is followed by its own sizes when
    the two headers they lead to pass their CRCs (:meth:`_follow_damage`), as in the
    RAR5 walk; otherwise it stops the walk (``RarArchive.damaged``), and so does a
    damaged end block with only zeros after it. In an encrypted header, either
    failure is a wrong password until the password is proven
    (:func:`_header_failure`), and a damaged one is not followed. A header size that
    cannot be one is damage too, with nothing to follow. Any other invalid
    header raises.

    In salvage mode (``salvage``), a plain walk that stops on damage searches on
    for the next ``FILE`` or ``SUB`` header that passes its CRC16
    (:meth:`_salvage_resume`). The search starts at the data of the last header
    the walk read: that header passed a 16-bit check only, and the header after it
    failed, so its size is not trusted. A found header is confirmed when the
    position after its data confirms (:meth:`found_confirms`); the walk then goes on
    from it. Otherwise it is listed unconfirmed and the search goes on inside it.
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
        max_members: int | None,
        max_metadata_bytes: int | None,
        name_fallback: NameFallback,
        password_proven: bool,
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
        self.name_fallback = name_fallback
        # Set once an encrypted header decrypted with a matching CRC16, in this volume
        # or an earlier one of the set (the caller passes that in). The walk treats a
        # mismatch as proof of a wrong password, so a match proves the password the
        # same way. From then on a header that fails is damage or a cut, not a wrong
        # password. Each header has its own salt, so the proof says nothing about a
        # later salt: a damaged one decrypts a garbage header, which is reported as
        # damage too.
        self.password_proven = password_proven

        self.is_solid = False
        self.is_volume = False
        self.old_volume_naming = False
        self.has_header_encryption = False
        self.comment: str | _Rar3Comment | None = None
        self.members = _MemberList()
        self.needs_next_volume = False
        self.truncated: str | None = None
        self.damaged: str | None = None
        # Damaged headers the walk confirmed and is about to list or skip, each with
        # its parsed fields and where its CRC stops (:meth:`_follow_damage`).
        self.resume: list[tuple[_Rar3Block, RarMemberInfo, int]] = []
        self.solid_damage: Literal["member", "service", "unconfirmed"] | None = None
        # The SUB headers that failed their CRC and that the walk went past.
        self.damaged_service_headers: list[DamagedServiceHeader] = []
        self.damaged_service_headers_omitted = 0
        self.main_seen = False
        self.end_block_damaged_at: int | None = None
        self.trailing_at: TrailingData | None = None
        #: Yield each FILE member from :meth:`walk` before its data is skipped.
        self.yield_files = False
        self.pending: ForwardMember | None = None
        # Salvage mode (``ArchiveyConfig(salvage=...)``); see the class docstring.
        self.salvage = salvage
        if salvage is not None:
            salvage.bind(source)
        self._search: HeaderSearch | None = None
        self.past_damage = False
        self.found_at: int | None = None
        self.found_here = False
        self.pending_lost: str | None = None
        # The data offset of the last header the walk read that passed its check.
        self.resume_from = source.tell()
        # Whether the walk just stopped on damage that salvage searches past, and
        # where the last header it read starts.
        self.damage_stop = False
        self.header_start = self.resume_from
        self.pending_search: int | None = None
        # Headers a lost start's search found, in order, before the walk reads on.
        self.prefound: list[int] = []
        self.prefound_confirmed = True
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
        return self.salvage is not None and not self.has_header_encryption

    def lose_main(
        self, start: int, found: list[int], *, last_confirmed: bool = True
    ) -> None:
        """Walk a volume whose signature or main header is lost, in salvage mode.

        ``found`` are the headers a lost start's search found, the last one
        confirmed: the others are listed unconfirmed first, then the walk reads on
        from the last. Without ``last_confirmed`` none is confirmed, and the search
        already ran to the volume's end: each one is listed unconfirmed, and the
        walk ends there. With none, the walk searches from ``start`` first.
        """
        self.main_lost = True
        self.start_lost = True
        self.past_damage = True
        assert self.salvage is not None
        if not found:
            self.pending_search = start
            return
        # The stream before the first header found is lost even when that header
        # is at ``start``: the source holds none of it. A MAIN found first clears
        # this (``_on_main``): then only the signature was lost.
        self.pending_lost = _lost_start_text(self.salvage, start, found[0])
        self.prefound = found
        self.prefound_confirmed = last_confirmed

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
        """Salvage mode, the main header failed: read on without it, from the
        damaged header on, and end the pass in the error the default raised. The
        flags the damaged bytes set are not data."""
        self.open_error = (
            _public_walk_error(exc) if isinstance(exc, _PRIVATE_WALK_ERRORS) else exc
        )
        self.main_lost = True
        self.is_solid = self.is_volume = self.old_volume_naming = False
        self.has_header_encryption = False
        self.resume_from = start
        self.damage_stop = True

    def found_confirms(self, offset: int) -> bool:
        """Whether the plain header at ``offset``, which passed its CRC16, is
        confirmed: the position after its data confirms, by the predicate step 1
        uses for its second header (:meth:`_second_confirms`). A position past the
        end of the volume confirms nothing. A ``MAIN`` that says the headers after
        it are encrypted is confirmed as it stands: nothing plain follows it, and
        the encrypted walk from it checks each header it decrypts."""
        assert self.salvage is not None
        try:
            _seek_to(self.source, offset)
            block = _read_rar3_block(self.source, offset, False)
            if block is None:
                return False
            if block.block_type == _RAR3_MAIN and block.flags & _RAR3_MAIN_PASSWORD:
                return True
            if block.block_type == _RAR3_MAIN:
                end = _packed_span_end(block.data_offset, block.add_size)
            else:
                member, _ = self._file_header_fields(block)
                if member is None:
                    return False
                end = _packed_span_end(block.data_offset, member.compress_size)
            if end > self.salvage.end:
                return False
            return self._second_confirms(end, _MAX_DAMAGED_HEADER_CHAIN)
        except CorruptionError:
            return False

    def _list_unconfirmed(self, offset: int) -> None:
        """List the ``FILE`` header at ``offset``, which passed its CRC16 and is not
        confirmed: flagged, claiming nothing. Any other header is passed over."""
        try:
            _seek_to(self.source, offset)
            block = _read_rar3_block(self.source, offset, False)
            if block is None or block.block_type != _RAR3_FILE:
                return
            member, _ = self._file_header_fields(block)
        except CorruptionError:
            return
        if member is None:
            return
        member.found = RarFound("header_search", offset, confirmed=False, searched=True)
        member.after_lost = self.pending_lost
        # It claims nothing, so the search goes on inside what it declares: the
        # next header found is past bytes no confirmed header claims, and a solid
        # stream through them is lost there too.
        assert self.salvage is not None
        self.pending_lost = (
            f"the bytes after the header at {self.salvage.where(offset)}, "
            "which nothing confirms"
        )
        if self._may_be_solid:
            # A member after it in a solid stream decodes on top of a header only a
            # CRC16 checked: without a digest of its own it is refused.
            self.solid_damage = _solid_damage_after_unconfirmed(self.solid_damage)
        # A COMMENT subblock (``_RAR3_FILE_COMMENT``) sits past ``crc_pos``, outside
        # the CRC16 that is the header's only check, so it is not read: nothing
        # vouches for it, and decoding one would run a program per candidate.
        # Its split flags are not trusted: nothing confirms its sizes.
        _emit_walked_member(
            self.members,
            member,
            max_members=self.max_members,
            max_metadata_bytes=self.max_metadata_bytes,
        )

    def _salvage_resume(self, start: int) -> bool:
        """Search on from ``start``; ``True`` with the source at a confirmed header
        the walk reads on from, ``False`` when the search finds none in the volume.
        Each unconfirmed header found on the way is listed, and the search goes on
        at the byte after its first byte."""
        salvage = self.salvage
        if salvage is None or self.has_header_encryption:
            return False
        self._note_default_stop()
        self.past_damage = True
        if self.pending_lost is None:
            self.pending_lost = f"the damaged bytes after {salvage.where(start)}"
        members = self.members
        if members and members[-1].data_offset == start:
            # The search goes through its data, so it claims nothing.
            last = members[-1]
            if last.found is not None:
                last.found = last.found._replace(confirmed=False, check="none")
        if self._search is None:
            from archivey.internal.backends.rar.search import rar3_search

            self._search = rar3_search()
        while True:
            found = salvage.search(self._search, start)
            if found is None:
                self.ended_in_damage = True
                return False
            if self.found_confirms(found):
                self.ended_in_damage = False
                self.found_at = found
                _seek_to(self.source, found)
                return True
            self._list_unconfirmed(found)
            start = found + 1

    def walk(self) -> Iterator[ForwardMember]:
        """Walk the blocks after the signature; see :meth:`_Rar5Walk.walk`."""
        source = self.source
        if self.prefound:
            if not self.prefound_confirmed:
                for offset in self.prefound:
                    self._list_unconfirmed(offset)
                self.prefound = []
                self.ended_in_damage = True
                return
            *unconfirmed, first = self.prefound
            self.prefound = []
            for offset in unconfirmed:
                self._list_unconfirmed(offset)
            self.found_at = first
            _seek_to(source, first)
        elif self.pending_search is not None:
            start, self.pending_search = self.pending_search, None
            if not self._salvage_resume(start):
                return
        while True:
            self.damage_stop = False
            try:
                block = self._read_block()
            except CorruptionError as exc:
                # An invalid header size is a damaged header: after MAIN it ends the
                # walk with the members before it listed. Salvage searches on past
                # it, and past any other error here.
                if isinstance(exc, EncryptionError) or not (
                    self._can_salvage()
                    or (isinstance(exc, _RarHeaderSizeError) and self._main_passed)
                ):
                    raise
                if self._main_passed:
                    self.damaged = _add_damage(
                        self.damaged, self._damage_text(exc, self.header_start)
                    )
                    self.damage_stop = True
                else:
                    self._lose_damaged_main(exc, self.header_start)
                block = None
            if block is None:
                if self.damage_stop and self._salvage_resume(self.resume_from):
                    continue
                break
            try:
                self.found_here = self.found_at == block.start
                self.found_at = None
                if block.block_type == _RAR3_MARK:
                    _seek_after_packed(source, block.data_offset, block.add_size)
                    continue
                if block.block_type == _RAR3_MAIN:
                    if self.past_damage and self._own_main_passed:
                        # Past damage, a second MAIN may be a nested archive's.
                        _seek_after_packed(source, block.data_offset, block.add_size)
                        continue
                    try:
                        self._on_main(block)
                    except _RarHeaderCrcError as exc:
                        if not self._can_salvage() or block.encrypted:
                            raise
                        self._lose_damaged_main(exc, block.start)
                        if self._salvage_resume(block.start):
                            continue
                        break
                    continue
                if block.block_type == _RAR3_ENDARC:
                    outcome = self._on_end_block(block)
                    if outcome is not None:
                        if self._salvage_resume(outcome):
                            continue
                        if outcome > block.start and not self._search_spent():
                            # An intact end block the search went on after, finding
                            # nothing to the volume's end: it ends this volume.
                            self.ended_in_damage = False
                            self._on_end_block(block, searched_after=True)
                    break
                if block.block_type in (_RAR3_FILE, _RAR3_SUB):
                    if not self._on_file_header(block):
                        if not self.resume:
                            if self._can_salvage() and self._salvage_resume(
                                self.resume_from
                            ):
                                continue
                            break
                        chain, self.resume = self.resume, []
                        for damaged, member, crc_pos in chain:
                            _seek_to(source, damaged.data_offset)
                            self._on_parsed_file_header(
                                damaged, member, crc_pos, damaged=True
                            )
                            pending, self.pending = self.pending, None
                            if pending is not None:
                                yield pending
                                _seek_after_packed(
                                    source, pending.data_offset, pending.data_size
                                )
                        continue
                    pending, self.pending = self.pending, None
                    if pending is not None:
                        yield pending
                        _seek_after_packed(
                            source, pending.data_offset, pending.data_size
                        )
                    continue
                # A block the walk does not read. Its CRC16 is still checked: the
                # type was read from unverified bytes, so a FILE header with one
                # damaged byte lands here too, and stepping over it by its sizes
                # would lose the member without a word.
                try:
                    self._check_skipped_block(block)
                except _RarHeaderCrcError as exc:
                    if not self._main_passed:
                        raise
                    # Its type is not one a damaged header is followed for
                    # (rar.md, Damaged header rules 3): the listing ends here.
                    self.damaged = _add_damage(
                        self.damaged, self._damage_text(exc, block.start)
                    )
                    if self._can_salvage() and self._salvage_resume(self.resume_from):
                        continue
                    break
                _seek_after_packed(source, block.data_offset, block.add_size)
            except CorruptionError as exc:
                # Past damage, a found header that fails after its CRC16 passed
                # is damage: the search goes on (``_found_block_failed``).
                if self._found_block_failed(exc, block.start):
                    continue
                break

    def result(self) -> RarArchive:
        """What the walk found; call once :meth:`walk` is exhausted."""
        return self._result()

    def _read_block(self) -> _Rar3Block | None:
        """Read the next header, decrypting it when headers are encrypted.

        Returns ``None`` when the walk ends here, with ``truncated`` set for a cut.
        """
        source = self.source
        header_fd: _Readable = source
        block_encrypted = self.has_header_encryption
        header_start = source.tell()
        self.header_start = header_start
        if self.has_header_encryption:
            password = self.password
            assert password is not None  # MAIN raised without one
            # Nothing here depends on the password being right: the salt read and the
            # key derivation fail the same way for every candidate, so their errors (a
            # spent derivation budget) propagate as they are. A wrong password shows up
            # later, when the decrypted header does not parse or its CRC16 does not
            # match. A salt the file holds only part of is a cut, reported after the
            # members listed. No salt at all is a clean end, as in a plain walk: RAR
            # 1.5-4 writers may omit ENDARC, and unrar lists such a file and exits 0
            # (rar.md §1).
            salt = read_exact(source, 8)
            if len(salt) < 8:
                self._set_truncated(
                    _no_header(source, header_start, encrypted_cut=bool(salt))
                )
                return None
            key, iv = self._header_key(password, salt)
            header_fd = _HeaderDecryptStream(source, key, iv, excluded=self.excluded)

        try:
            block = _read_rar3_block(header_fd, header_start, block_encrypted)
        except CorruptionError as exc:
            # ``header_fd`` is the decrypt stream exactly when ``block_encrypted``.
            cut = _header_failure(
                exc,
                header_fd,
                header_start,
                proven=self.password_proven,
                version="RAR3",
            )
            if cut is None:
                raise
            self._set_truncated(cut)
            self.damage_stop = self._can_salvage()
            return None
        if block is None:
            cut = _no_header(source, header_start, encrypted_cut=block_encrypted)
            if cut is not None:
                self._set_truncated(cut)
                self.damage_stop = self._can_salvage()
        return block

    def _header_key(self, password: str | bytes, salt: bytes) -> tuple[bytes, bytes]:
        """The key and IV of the encrypted header the source is at.

        Until a header proves the password, the form of it that decrypts this one to a
        header whose CRC16 passes is found (:meth:`RarKdfCache.rar3_for`); the headers
        after it, in this volume and the next, use that form.
        """
        if self.password_proven:
            return self.kdf_cache.rar3(password, salt)
        source = self.source
        start = source.tell()

        def reads(key: bytes, iv: bytes) -> bool:
            stream = _HeaderDecryptStream(source, key, iv, excluded=self.excluded)
            try:
                block = _read_rar3_block(stream, start, True)
            except CorruptionError:
                return False
            finally:
                source.seek(start)
            return (
                block is not None
                and block.header_crc
                == _crc32(block.hdata[2 : block.header_size]) & 0xFFFF
            )

        return self.kdf_cache.rar3_for(password, salt, reads, proof=True)

    def _check_skipped_block(self, block: _Rar3Block) -> None:
        """Check the CRC16 of a block the walk steps over, as ``unrar`` checks it.

        It covers the whole header, with the three exceptions ``unrar`` makes
        (``ReadHeader15``): an old AV or signature block is not checked, since old
        writers left its CRC16 unset; an old Unix-owner block is not checked, since
        its CRC16 also covers the names that follow the header; and a standalone old
        comment block is checked over its fixed fields, since the packed comment that
        follows them is counted in the header size.
        """
        block_type = block.block_type
        if block_type in _RAR3_UNCHECKED_BLOCKS:
            return
        if (
            block_type == _RAR3_OLD_SERVICE
            and block.header_size >= _RAR3_OLD_SERVICE_SUBTYPE.stop
            and int.from_bytes(block.hdata[_RAR3_OLD_SERVICE_SUBTYPE], "little")
            == _RAR3_OLD_UNIX_OWNER
        ):
            return
        end = block.header_size
        if block_type == _RAR3_OLD_COMMENT:
            end = min(end, _RAR3_OLD_COMMENT_CRC_END)
        self.password_proven = _check_rar3_crc(
            block.header_crc,
            block.hdata[2:end],
            f"block type {block_type:#x}",
            encrypted=block.encrypted,
            proven=self.password_proven,
        )

    def _on_main(self, block: _Rar3Block) -> None:
        """Read the archive flags, and the old-style comment, from ``MAIN``."""
        flags = block.flags
        crc_pos = rar3_main_crc_end(flags)
        self.is_solid = bool(flags & _RAR3_MAIN_SOLID)
        self.is_volume = bool(flags & _RAR3_MAIN_VOLUME)
        self.old_volume_naming = self.is_volume and not flags & _RAR3_MAIN_NEW_NUMBERING
        if flags & _RAR3_MAIN_PASSWORD:
            self.has_header_encryption = True
            if self.password is None:
                raise EncryptionError(
                    "RAR archive has encrypted headers but no password was provided"
                )
        self.password_proven = _check_rar3_crc(
            block.header_crc,
            block.hdata[2:crc_pos],
            "MAIN",
            encrypted=block.encrypted,
            proven=self.password_proven,
        )
        self.main_seen = True
        self.main_found_first = self.main_lost and self.start_lost
        self.main_lost = False
        if self.main_found_first and not self.members:
            # Only the signature before this MAIN was lost, no member's bytes.
            self.pending_lost = None
        self.resume_from = block.data_offset
        if flags & _RAR3_MAIN_COMMENT:
            self.comment = _parse_rar3_old_comment_subblocks(
                block.hdata, crc_pos, encoding=self.name_fallback.codec
            )
        _seek_after_packed(self.source, block.data_offset, block.add_size)

    def _on_end_block(
        self, block: _Rar3Block, *, searched_after: bool = False
    ) -> int | None:
        """Finish the walk at ``ENDARC``: record whether a volume follows.

        In salvage mode, returns where the search goes on instead: from the data of
        the last header read when the block is a damaged header, and from after the
        block when a search came before it and bytes other than zeros follow it
        (it may be a nested archive's). ``None`` ends the walk. ``searched_after``:
        that search found nothing, so the block ends the volume after all.
        """
        source = self.source
        hdata = block.hdata
        header_size = block.header_size
        flags = block.flags
        # The type was read from the same unverified bytes, so a MAIN or FILE
        # header with one flipped byte reads as ENDARC too. Only a header shaped
        # as an end block, with nothing but zeros after it, is one. Damage after
        # the last member keeps the listing, and the flags, the next-volume flag among
        # them, are not read. unrar lists such an archive and tests every member
        # OK, then reports one error. An unproven key still reads as a wrong
        # password, through _check_rar3_crc.
        if (
            block.header_crc != _crc32(hdata[2:header_size]) & 0xFFFF
            and (self.password_proven or not block.encrypted)
            and _rar3_end_block_shaped(flags, header_size)
            and _only_zeros_after(source, block.data_offset)
        ):
            self.end_block_damaged_at = block.start
            return None
        try:
            self.password_proven = _check_rar3_crc(
                block.header_crc,
                hdata[2:header_size],
                "ENDARC",
                encrypted=block.encrypted,
                proven=self.password_proven,
            )
        except _RarHeaderCrcError as exc:
            # Not an end block, so a header whose type byte is damaged.
            if not self._main_passed:
                raise
            self.damaged = _add_damage(
                self.damaged, self._damage_text(exc, block.start)
            )
            return self.resume_from if self._can_salvage() else None
        end = _packed_span_end(block.data_offset, block.add_size)
        if (
            self.past_damage
            and not searched_after
            and not _only_zeros_after(source, end)
        ):
            return end
        self.needs_next_volume = bool(flags & _RAR3_ENDARC_NEXT_VOLUME)
        _settle_damaged_split_after(self.members, self.needs_next_volume)
        volume_number = _rar3_end_block_volume_number(hdata, flags, header_size)
        if self.volume_index == 0 and self.is_volume and volume_number:
            # A later volume whose first member starts on its boundary: no
            # member continues from an earlier volume, so only this number
            # tells it from volume 1 (RAR5 reads MAIN's instead).
            raise UnsupportedFeatureError(NEED_FIRST_VOLUME_MSG)
        self.trailing_at = _scan_after_end_block(source, end)
        return None

    def _on_file_header(self, block: _Rar3Block) -> bool:
        """Handle a ``FILE`` or ``SUB`` header; ``False`` at damage, which ends the
        walk unless ``resume`` holds the damaged headers to go on past."""
        parsed = self._parse_file_header(block)
        if parsed is None:
            return False
        member, crc_pos = parsed
        self._on_parsed_file_header(block, member, crc_pos)
        return True

    def _on_parsed_file_header(
        self,
        block: _Rar3Block,
        member: RarMemberInfo,
        crc_pos: int,
        *,
        damaged: bool = False,
    ) -> None:
        """List a ``FILE`` header, or act on a ``SUB`` header.

        ``damaged``: the header failed its CRC and :meth:`_follow_damage` confirmed
        its sizes. A ``FILE`` is listed flagged; a ``SUB`` is reported as a damaged
        service header and nothing in it is read, as ``unrar`` skips it.
        """
        starts = restarts = False
        if block.block_type == _RAR3_FILE:
            starts, restarts = walk_solid_start(member, damaged=damaged)
        if restarts:
            self.solid_damage = None
        member.after_damaged_header = None if starts else self.solid_damage
        self.resume_from = block.data_offset
        if damaged:
            member.damaged_header = (self.volume_index, block.start)
            if self._may_be_solid:
                self.solid_damage = _solid_damage_after(
                    self.solid_damage,
                    block.block_type == _RAR3_SUB,
                    member.compress_size,
                )
        if damaged and block.block_type == _RAR3_SUB:
            if not _append_damaged_service_header(
                self.damaged_service_headers,
                _crc_damaged_service_header(member.filename, block.start),
            ):
                self.damaged_service_headers_omitted += 1
            _seek_after_packed(self.source, block.data_offset, member.compress_size)
            return

        # The data size is PACK_SIZE (with HIGH_PACK_SIZE for a >4 GiB member),
        # whatever LONG_BLOCK says, as unrar reads it. ``add_size`` is the same
        # low 32 bits when LONG_BLOCK is set and 0 when it is clear, and skipping
        # 0 parsed a member's data as more headers, listing members unrar does
        # not have.
        packed_size = member.compress_size
        if block.block_type == _RAR3_FILE:
            # RAR 1.5 / 2.x use the same block layout as RAR3 for headers we care about;
            # member data is always left to RARLAB ``unrar``. Do not reject
            # extract_version ≤ 20 — that also false-positives modern RAR3 archives
            # whose stored/small members advertise unp_ver=20. File-version history rows
            # (FILE_VERSION) are kept as members.
            if block.flags & _RAR3_FILE_COMMENT:
                member.comment = _parse_rar3_old_comment_subblocks(
                    block.hdata, crc_pos, encoding=self.name_fallback.codec
                )
            if self.past_damage:
                # Confirmed by the position after its data: the walk goes on there,
                # and a search from its data marks it unconfirmed. A damaged header
                # is confirmed only by step 1 following its sizes.
                member.found = RarFound(
                    "header_search",
                    block.start,
                    confirmed=True,
                    searched=self.found_here,
                    check="followed" if damaged else "after_data",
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
                    self.solid_damage = _solid_damage_after(self.solid_damage, False, 0)
            # The volume's last member decides; an intact end block overrides it.
            self.needs_next_volume = _emit_walked_member(
                self.members,
                member,
                max_members=self.max_members,
                max_metadata_bytes=self.max_metadata_bytes,
            )
            if self.yield_files:
                self.pending = ForwardMember(member, block.data_offset, packed_size)
                return
        elif self.pending_lost is not None and not self._own_comment:
            # A service header right after lost bytes: the member before it is not
            # the one it describes, and its comment may be a nested archive's.
            pass
        elif member.filename == RAR3_UOW_NAME and self.members:
            self._attach_owner(member)
        elif self._own_comment and self._is_readable_comment(
            member, block.data_offset, packed_size
        ):
            self._read_comment_service(member, block.data_offset, packed_size)

        _seek_after_packed(self.source, block.data_offset, packed_size)

    def _parse_file_header(self, block: _Rar3Block) -> tuple[RarMemberInfo, int] | None:
        """Parse a ``FILE`` or ``SUB`` header and check its CRC16.

        Returns the member and where the CRC stops, or ``None`` for a damaged header
        after ``MAIN``: ``resume`` then holds the damaged headers to go on past, or
        ``damaged`` says why the walk stops.
        """
        member, crc_pos = self._file_header_fields(block)
        try:
            self.password_proven = _check_rar3_crc(
                block.header_crc,
                block.hdata[2:crc_pos],
                "FILE",
                encrypted=block.encrypted,
                proven=self.password_proven,
            )
        except _RarHeaderCrcError as exc:
            if not self._main_passed:
                raise
            chain = (
                None if member is None else self._follow_damage(block, member, crc_pos)
            )
            if chain:
                self.resume = chain
                self.damaged = _add_damage(
                    self.damaged, _followed_damaged_header(exc, block.start)
                )
            else:
                self.damaged = _add_damage(
                    self.damaged,
                    self._damage_text(exc, block.start)
                    + (_forward_hold_note(self.source) if chain is not None else ""),
                )
            return None
        # A parse error leaves it unset only with a CRC that fails, raised above.
        assert member is not None
        return member, crc_pos

    def _follow_damage(
        self, first: _Rar3Block, member: RarMemberInfo, crc_pos: int
    ) -> list[tuple[_Rar3Block, RarMemberInfo, int]] | None:
        """The damaged headers to list or skip, from ``first`` on, when their sizes
        lead to two headers that pass their CRCs; otherwise ``None`` or ``[]``.

        :meth:`_Rar5Walk._follow_damage` with the RAR 1.5-4 confirmation: the header
        CRC is 16 bits, so one header passing by chance has odds 2⁻¹⁶, too weak for a
        backup corpus. The header the sizes lead to and the one after it must both
        pass (2⁻³², as RAR5), or the second position is the clean end of the volume.
        A second header that is itself damaged confirms when its own sizes are
        confirmed the same way, so damage two headers apart is followed as RAR5
        follows it; :data:`_MAX_DAMAGED_HEADER_CHAIN` bounds the damaged headers one
        check reads. Each damaged header is a ``FILE`` or ``SUB`` whose fields parse;
        the next position is its data offset plus its packed size, as ``unrar`` reads
        it. Encrypted headers are not followed. ``[]``: confirmed, but the source no
        longer holds the first header's data (a pipe); on success the source is at
        that data.
        """
        if self.has_header_encryption:
            return None
        source = self.source
        chain = [(first, member, crc_pos)]
        try:
            while True:
                block, member, _ = chain[-1]
                probe = self._probe(
                    _packed_span_end(block.data_offset, member.compress_size)
                )
                if isinstance(probe, tuple):
                    if len(chain) >= _MAX_DAMAGED_HEADER_CHAIN:
                        return None
                    chain.append(probe)
                    continue
                if probe == _PROBE_CLEAN_END:
                    break
                if not isinstance(probe, int) or not self._second_confirms(
                    probe, _MAX_DAMAGED_HEADER_CHAIN - len(chain)
                ):
                    return None
                break
        except CorruptionError:
            # A size past the seekable range: not confirmed.
            return None
        try:
            _seek_to(source, first.data_offset)
        except CorruptionError:
            return []
        return chain

    def _second_confirms(self, pos: int, budget: int) -> bool:
        """Whether the header at ``pos``, after one that passed, completes the
        confirmation: it passes, the file ends there, or it is damaged and its own
        sizes lead to a confirmed position, with at most ``budget`` damaged headers
        read on the way."""
        while True:
            probe = self._probe(pos)
            if probe in (_PROBE_END, _PROBE_CLEAN_END) or isinstance(probe, int):
                return True
            if not isinstance(probe, tuple):
                return False
            # A damaged header: follow its sizes (and any damaged run after it) to
            # a header that passes, which then needs its own second.
            while isinstance(probe, tuple):
                if budget <= 0:
                    return False
                budget -= 1
                block, member, _ = probe
                probe = self._probe(
                    _packed_span_end(block.data_offset, member.compress_size)
                )
            if probe == _PROBE_CLEAN_END:
                # The clean end confirms a damaged run here as it confirms one in
                # :meth:`_follow_damage`.
                return True
            if not isinstance(probe, int):
                return False
            pos = probe

    def _probe(
        self, pos: int
    ) -> int | str | tuple[_Rar3Block, RarMemberInfo, int] | None:
        """What the plain header at ``pos`` is, for :meth:`_follow_damage`.

        Where the block after it starts, for a ``FILE``, ``SUB`` or ``ENDARC`` that
        passes its CRC; :data:`_PROBE_END` for exactly the end of the file (not a
        position past it); :data:`_PROBE_CLEAN_END` for an end block that passes and has
        nothing but zeros after it, which confirms on its own; the block, its
        fields and CRC end for a damaged ``FILE`` or ``SUB`` whose fields parse;
        ``None`` for anything else.
        """
        source = self.source
        _seek_to(source, pos)
        try:
            block = _read_rar3_block(source, pos, False)
        except CorruptionError:
            return None
        if block is None:
            # The read is empty at the end of the file and at every position past
            # it. Only the end itself is the clean end: a position past it is where
            # a size no CRC checked points, often one read from random bytes, and
            # counting it would let one CRC16 match confirm the jump.
            try:
                end = source.seek(0, io.SEEK_END)
            except (OSError, ValueError):
                return None
            return _PROBE_END if pos == end else None
        header_size = block.header_size
        if block.block_type == _RAR3_ENDARC:
            if block.header_crc != _crc32(block.hdata[2:header_size]) & 0xFFFF:
                return None
            end = _packed_span_end(block.data_offset, block.add_size)
            # An intact end block with nothing but zeros after it is the clean end
            # of the volume: that is the second check.
            return _PROBE_CLEAN_END if _only_zeros_after(source, end) else end
        if block.block_type not in (_RAR3_FILE, _RAR3_SUB):
            return None
        try:
            member, crc_pos = self._file_header_fields(block)
        except CorruptionError:
            return None
        if member is None:
            return None
        if block.header_crc != _crc32(block.hdata[2:crc_pos]) & 0xFFFF:
            return block, member, crc_pos
        return _packed_span_end(block.data_offset, member.compress_size)

    def _file_header_fields(
        self, block: _Rar3Block
    ) -> tuple[RarMemberInfo | None, int]:
        """A ``FILE`` or ``SUB`` header's fields and where its CRC stops; ``None``
        fields when they do not parse under a CRC that fails.

        Under ``fallback_encoding="auto"`` only a header whose CRC matches is guessed
        from or guessed for. The bytes of any other may be a wrong password's output
        or a search's false hit, and would mislead the guess for the real names.
        """
        flags = block.flags
        hdata = block.hdata
        header_size = block.header_size
        # FILE header re-reads pack_size as first field when LONG_BLOCK was set.
        file_pos = block.pos - 4 if (flags & _RAR3_LONG_BLOCK) else block.pos
        member: RarMemberInfo | None = None

        def parse(name_fallback: NameFallback) -> tuple[RarMemberInfo, int]:
            return _parse_rar3_file_header(
                hdata,
                file_pos,
                flags=flags,
                header_offset=block.header_offset,
                header_size=header_size,
                data_offset=block.data_offset,
                volume_index=self.volume_index,
                is_service=(block.block_type == _RAR3_SUB),
                name_fallback=name_fallback,
            )

        guesses = self.name_fallback.guesses
        try:
            member, crc_pos = parse(NO_NAME_FALLBACK if guesses else self.name_fallback)
            if (
                guesses
                and not member.filename.isascii()
                and block.header_crc == _crc32(hdata[2:crc_pos]) & 0xFFFF
            ):
                member, crc_pos = parse(self.name_fallback)
        except CorruptionError:
            # The fields are parsed before the CRC can be checked, since they
            # say how many bytes it covers. A field that does not parse in a
            # header whose CRC also fails is the same damage as a bad CRC.
            # Once the fields failed, the true end of the CRC is unknown, so
            # this checks the whole header: a deliberate approximation. It is
            # exact except for a FILE_COMMENT header, whose CRC stops before
            # the comment, so there the check cannot match and invalid fields
            # under a valid CRC read as damage too. Either way it is a
            # CorruptionError; only its timing differs (after the listing,
            # not at open), and reaching it needs a crafted CRC.
            if block.header_crc == _crc32(hdata[2:header_size]) & 0xFFFF:
                raise
            crc_pos = header_size
        return member, crc_pos

    def _attach_owner(self, uow: RarMemberInfo) -> None:
        """Give the owner a ``UOW`` service header records to the member before it."""
        # ``rar -ow`` writes a UOW header right after the file it describes.
        # The file was weighed when it was appended, so the names are here.
        members = self.members
        owner = uow.owner
        if owner is None:
            _add_skipped_uow(members[-1], uow.skipped_header_records)
            return
        _set_uow_owner(members[-1], owner)
        if self.max_metadata_bytes is not None:
            _charge_metadata(
                members,
                text_bytes(owner.uname) + text_bytes(owner.gname),
                self.max_metadata_bytes,
                count=len(members),
            )

    def _is_readable_comment(
        self, member: RarMemberInfo, data_offset: int, packed_size: int
    ) -> bool:
        """Whether a service header is a ``CMT`` comment the walk can read now.

        That is an unsplit, non-empty one, stored or small enough for a compressed
        comment, whose data the file holds in full. An encrypted one is read under the
        header password only: with plain headers nothing has proven a password, and a
        comment is not worth asking for one.
        """
        return (
            member.filename == "CMT"
            and (
                not member.is_encrypted
                or (
                    self.has_header_encryption
                    and member.rar3_salt is not None
                    and (member.extract_version or 0) >= RAR3_AES_EXTRACT_VERSION
                    and packed_size % 16 == 0
                )
            )
            and not member.split_before
            and not member.split_after
            and packed_size > 0
            and (
                member.is_stored
                or (
                    member.file_size <= RAR3_MAX_COMMENT_SIZE
                    and packed_size <= RAR3_MAX_COMMENT_SIZE
                )
            )
            and _span_in_file(self.source, data_offset, packed_size)
        )

    def _read_comment_service(
        self, member: RarMemberInfo, data_offset: int, packed_size: int
    ) -> None:
        """Read a ``CMT`` service header's data as the archive or solid file comment.

        A stored comment whose CRC32 does not match is left out, as ``unrar`` shows
        none and as a compressed one is (``RarReader._resolve_rar3_comment``)."""
        source = self.source
        # The span the walk skips below, so no byte is read both as
        # comment data and as a later header, which let a stack of small
        # CMT headers each re-read the rest of the archive.
        source.seek(data_offset)
        raw = _read_comment(
            source, packed_size, "RAR3 comment", self.max_metadata_bytes
        )
        utf16 = bool(
            member.mode is not None and member.mode & _RAR3_SUBHEAD_CMT_UNICODE
        )
        if member.is_encrypted:
            assert self.password is not None and member.rar3_salt is not None
            key, iv = self.kdf_cache.rar3(self.password, member.rar3_salt)
            raw = aes_cbc_decrypt(raw, key, iv, self.excluded)
            if member.is_stored:
                raw = raw[: member.file_size]
        cmt: str | _Rar3Comment
        if member.is_stored:
            if not _comment_digest_matches(member, raw):
                return
            cmt = decode_rar3_cmt_text(
                raw, utf16=utf16, encoding=self.name_fallback.codec
            )
        else:
            # Compressed: ``unrar`` decodes it in the reader layer, as it
            # does a compressed RAR 1.5-2.x comment, once the listing
            # budget has weighed the declared size.
            # A RAR3 FILE or SUB header always carries FILE_CRC.
            assert member.crc32 is not None
            cmt = _Rar3Comment(
                packed=raw,
                unpacked_size=member.file_size,
                extract_version=member.extract_version or 0,
                compress_type=member.compress_type,
                # ``raw`` is plaintext now.
                flags=member.flags & ~(_RAR3_FILE_PASSWORD | _RAR3_FILE_SALT),
                crc16=member.crc32 & 0xFFFF,
                crc32=member.crc32,
                utf16=utf16,
            )
        members = self.members
        if member.file_solid and members:
            # The member was weighed when it was appended, before this
            # comment arrived, so the comment is weighed here.
            members[-1].comment = cmt
            if self.max_metadata_bytes is not None:
                _charge_metadata(
                    members,
                    comment_metadata_bytes(cmt),
                    self.max_metadata_bytes,
                    count=len(members),
                )
        else:
            self.comment = cmt

    def _result(self) -> RarArchive:
        volume_index = self.volume_index
        return RarArchive(
            version=4,
            is_solid=self.is_solid,
            has_header_encryption=self.has_header_encryption,
            comment=self.comment,
            members=self.members,
            sfx_offset=self.sfx_offset,
            is_volume=self.is_volume,
            needs_next_volume=self.needs_next_volume,
            old_volume_naming=self.old_volume_naming,
            damaged_service_headers=self.damaged_service_headers,
            damaged_service_headers_omitted=self.damaged_service_headers_omitted,
            truncated=self.truncated,
            damaged=self.damaged,
            end_block_damaged_volumes=(
                {volume_index: self.end_block_damaged_at}
                if self.end_block_damaged_at is not None
                else {}
            ),
            trailing_data_volumes=(
                {volume_index: self.trailing_at} if self.trailing_at is not None else {}
            ),
            password_proven=self.password_proven,
            open_error=self.open_error,
            main_lost=self.main_lost,
            salvage_ended_in_damage=self.ended_in_damage,
            salvage_lost_at_end=self.pending_lost is not None,
            default_stop=self.default_stop,
            default_needs_next=self.default_needs_next,
        )


class _Rar3Name(NamedTuple):
    """A RAR 1.5-4 name field, decoded (:func:`_decode_rar3_name`)."""

    filename: str
    orig_filename: bytes
    """The 8-bit name, the bytes before the NUL when a Unicode form follows."""
    unicode_name: str | None
    """The Unicode form, when the field has one that decodes to a name."""
    fallback_encoding: str | None
    """The codec the 8-bit name was decoded with past UTF-8, or ``None``."""


def _decode_rar3_name(
    name: bytes, *, flags: int, host_os: int, name_fallback: NameFallback
) -> _Rar3Name:
    """Decode a RAR 1.5-4 name field.

    With the Unicode flag, the field is an 8-bit name, a NUL, then a compressed
    Unicode form of the same name; the Unicode form wins when it decodes. Otherwise
    the field is the 8-bit name alone, decoded by :func:`_decode_rar3_8bit_name`.
    """
    unicode_name: str | None = None
    fallback_encoding: str | None = None
    if flags & _RAR3_FILE_UNICODE and b"\0" in name:
        nul = name.find(b"\0")
        orig_filename = name[:nul]
        decoded = _decode_rar3_unicode_name(orig_filename, name[nul + 1 :])
        if not decoded:
            # ``unrar`` falls back to the 8-bit field on an empty decode too.
            filename, fallback_encoding = _decode_rar3_8bit_name(
                orig_filename, host_os=host_os, name_fallback=name_fallback
            )
        else:
            unicode_name = decoded
            filename = _fix_rar3_astral_truncation(decoded, orig_filename)
    else:
        orig_filename = name
        filename, fallback_encoding = _decode_rar3_8bit_name(
            name, host_os=host_os, name_fallback=name_fallback
        )
    return _Rar3Name(filename, orig_filename, unicode_name, fallback_encoding)


def _parse_rar3_file_header(
    hdata: bytes,
    pos: int,
    *,
    flags: int,
    header_offset: int,
    header_size: int,
    data_offset: int,
    volume_index: int,
    is_service: bool,
    name_fallback: NameFallback = NO_NAME_FALLBACK,
) -> tuple[RarMemberInfo, int]:
    """Build the member a RAR 1.5-4 FILE or SUB header describes.

    ``pos`` is where the file fields start. Returns the member and where the
    header's CRC16 stops: a FILE header's CRC ends with its fields, before any
    old-style comment; a SUB header's covers the whole header.
    """
    if pos + _S_FILE_HDR.size > len(hdata):
        raise CorruptionError("Truncated RAR3 file header")
    fld = _S_FILE_HDR.unpack_from(hdata, pos)
    pos += _S_FILE_HDR.size

    compress_size = fld[0]
    file_size = fld[1]
    host_os = fld[2]
    crc32 = fld[3]
    dos_stamp = fld[4]
    extract_version = fld[5]  # UNP_VER as stored; not clamped to 15/20/29/50
    compress_type = fld[6]
    name_size = fld[7]
    mode = fld[8]

    mtime: datetime | None = dos_to_datetime(dos_stamp)

    # ``rar a -v -si`` writes all ones on every part but the last: it does not know the
    # size yet. ``unrar`` reads the field the same way (``ReadHeader15``).
    size_unknown = file_size == 0xFFFFFFFF
    if flags & _RAR3_FILE_LARGE:
        h1, pos = _load_le32(hdata, pos)
        h2, pos = _load_le32(hdata, pos)
        compress_size |= h1 << 32
        file_size |= h2 << 32
        size_unknown = file_size == 0xFFFFFFFF_FFFFFFFF

    name, pos = _load_bytes(hdata, name_size, pos)
    name_end = pos
    filename, orig_filename, unicode_name, fallback_encoding = _decode_rar3_name(
        name, flags=flags, host_os=host_os, name_fallback=name_fallback
    )
    filename = filename.replace("\\", "/").rstrip("/")
    is_directory = (flags & _RAR3_FILE_DIRECTORY) == _RAR3_FILE_DIRECTORY
    is_symlink = (
        not is_service
        and host_os == _RAR3_OS_UNIX
        and mode is not None
        and (mode & 0xF000) == 0xA000
    )
    # RAR 1.5 writers marked a directory with the DOS directory attribute only, not
    # the all-ones dictionary bits; unrar (arcread.cpp) reads it as one for any host.
    # A Unix symlink's mode has the bit too (group write), so it stays a symlink.
    if (
        not is_service
        and not is_symlink
        and extract_version < _RAR3_UNP_VER_DIRECTORY_BITS
        and mode is not None
        and mode & _RAR3_DOS_DIRECTORY_ATTRIBUTE
    ):
        is_directory = True
    file_version: int | None = None
    if flags & _RAR3_FILE_VERSION:
        filename, file_version = _rar3_split_file_version(filename)
    if is_directory:
        filename = filename + "/"

    rar3_salt: bytes | None = None
    if flags & _RAR3_FILE_SALT:
        rar3_salt, pos = _load_bytes(hdata, 8, pos)

    timestamp_issues: list[TimestampIssue] = []
    if mtime is None and dos_stamp != 0:
        timestamp_issues.append(_dos_time_issue(dos_stamp, "mtime", filename))
    ctime: datetime | None = None
    atime: datetime | None = None
    if flags & _RAR3_FILE_EXTTIME:
        # An EXTTIME mtime only refines the header's DOS word, so it is ``None``
        # exactly when that word was: it adds no report of its own.
        mtime, ctime, atime, pos = _parse_rar3_ext_time(
            hdata, pos, mtime, filename=filename, issues=timestamp_issues
        )
    # else: keep DOS mtime (spec: RAR4 naive wall-clock)

    # CRC covers through the file-header fields; old comment subblocks (if any) follow.
    crc_pos = pos if not is_service else header_size

    member = RarMemberInfo(
        filename=filename,
        orig_filename=orig_filename,
        rar3_unicode_name=unicode_name,
        rar3_fallback_encoding=fallback_encoding,
        file_size=file_size,
        compress_size=compress_size,
        compress_type=compress_type,
        crc32=crc32,
        blake2sp_hash=None,
        mtime=None if is_service else mtime,
        ctime=None if is_service else ctime,
        atime=None if is_service else atime,
        timestamp_issues=()
        if is_service or not timestamp_issues
        else tuple(timestamp_issues),
        mode=mode,
        host_os=host_os,
        flags=flags,
        file_redir=None,
        file_encryption=None,
        header_offset=header_offset,
        header_size=header_size,
        data_offset=data_offset,
        extract_version=extract_version,
        # The header bit; _settle_rar15_solid adds the RAR 1.3-1.5 members.
        file_solid=bool(flags & _RAR3_FILE_SOLID),
        is_directory=is_directory and not is_symlink,
        is_symlink=is_symlink,
        is_hardlink_or_copy=False,
        is_encrypted=bool(flags & _RAR3_FILE_PASSWORD),
        volume_index=volume_index,
        split_before=bool(flags & _RAR3_FILE_SPLIT_BEFORE),
        split_after=bool(flags & _RAR3_FILE_SPLIT_AFTER),
        file_version=file_version,
        # The raw flag, not the narrowed field: a directory-flagged symlink's bits are
        # the directory marker, not a dictionary size.
        dictionary_size=0
        if is_directory
        else _RAR3_DICT_BASE << ((flags & _RAR3_DICT_MASK) >> _RAR3_DICT_SHIFT),
        rar3_salt=rar3_salt,
        size_unknown=size_unknown,
    )
    _settle_unknown_stored_size(member)
    if is_service and filename == RAR3_UOW_NAME:
        # A service header's own data sits between the name and the salt: ``unrar``'s
        # ``ReadHeader15`` reads it right after the name, as the header's remaining
        # size less the salt, and reads the salt after it. The generic parse above
        # reads a salt from right after the name instead, which only a salted
        # service header with data would notice.
        sub_end = header_size - (8 if flags & _RAR3_FILE_SALT else 0)
        member.owner = _parse_rar3_uow(hdata[name_end:sub_end])
        if member.owner is None:
            member.skipped_header_records = ((RAR3_UOW_NAME, None, RAR3_UOW_NO_NUL),)
    return member, crc_pos


def _parse_rar3_uow(data: bytes) -> RarOwner | None:
    """The owner a RAR 1.5-4 ``UOW`` service header records: the user name and the
    group name, each ended by a NUL or the data's end, as ``unrar``'s
    ``ExtractUnixOwner30`` reads them. With no NUL ``unrar`` applies no owner, and
    neither is one listed; the walk reports that header as a dropped record, as
    RAR5 reports an owner record too short for its flags. RAR 3-6 stores names
    only. Names decode as RAR5's do.
    """
    user, nul, rest = data.partition(b"\0")
    if not nul:
        return None
    group = rest.partition(b"\0")[0]
    return RarOwner(
        user.decode("utf8", "surrogateescape") or None,
        group.decode("utf8", "surrogateescape") or None,
        None,
        None,
    )


# Ten digits hold any 32-bit number; a longer run is not treated as a version.
_RAR3_MAX_VERSION_DIGITS = 10


def _rar3_split_file_version(filename: str) -> tuple[str, int | None]:
    """Split a RAR3 ``path;n`` version suffix into ``(path, n)``.

    RAR3 stores the version in the header name when ``FILE_VERSION`` is set.
    Returns ``(filename, None)`` when no trailing decimal ``;n`` is present.

    Only ASCII digits count, at most :data:`_RAR3_MAX_VERSION_DIGITS` of them.
    ``str.isdigit`` also accepts ``²`` and other Unicode digits that ``int`` then
    rejects, and ``int`` refuses a string of more than 4300 digits. Either would
    raise a bare ``ValueError`` out of ``open_archive``. A suffix that fails the
    test stays part of the name, as ``unrar vt -ver`` also shows it.
    """
    stem, sep, ver = filename.rpartition(";")
    if (
        not sep
        or not 0 < len(ver) <= _RAR3_MAX_VERSION_DIGITS
        or not ver.isascii()
        or not ver.isdigit()
    ):
        return filename, None
    return stem, int(ver)


def _parse_rar3_ext_time(
    data: bytes,
    pos: int,
    dos_mtime: datetime | None,
    *,
    filename: str = "",
    issues: list[TimestampIssue] | None = None,
) -> tuple[datetime | None, datetime | None, datetime | None, int]:
    """Parse RAR3 EXTTIME. Returns ``(mtime, ctime, atime, pos)``.

    Nibble order is UnRAR / rarfile, not a guess: flags>>12 mtime (refines the
    header DOS stamp), >>8 ctime, >>4 atime, low nibble arctime. arctime has no
    ``ArchiveMember`` field and is walked only so the cursor stays aligned.

    Without the mtime nibble's present bit, ``dos_mtime`` is returned unchanged.
    """
    flags = 0
    if pos + 2 <= len(data):
        flags = _S_SHORT.unpack_from(data, pos)[0]
        pos += 2

    mtime = dos_mtime
    if flags >> 12 & 8:
        mtime, pos = _parse_rar3_xtime(
            flags >> 12, data, pos, dos_mtime, base_in_header=True
        )
    ctime, pos = _parse_rar3_xtime(
        flags >> 8, data, pos, None, field=("ctime", filename, issues)
    )
    atime, pos = _parse_rar3_xtime(
        flags >> 4, data, pos, None, field=("atime", filename, issues)
    )
    # arctime is walked for the cursor only, so a bad one has no field to report.
    _, pos = _parse_rar3_xtime(flags, data, pos, None)
    return mtime, ctime, atime, pos


def _parse_rar3_xtime(
    flag: int,
    data: bytes,
    pos: int,
    basetime: datetime | None,
    *,
    base_in_header: bool = False,
    field: tuple[str, str, list[TimestampIssue] | None] | None = None,
) -> tuple[datetime | None, int]:
    """One EXTTIME slot: ``(time, pos)``.

    The mtime slot refines the header's DOS word (``base_in_header``, with that
    word's value as ``basetime``); every other slot stores its own DOS word first.
    ``field`` is ``(name, filename, issues)`` for a slot whose invalid word is
    reported. The remainder bytes are consumed either way, so the cursor stays
    aligned when the base time is invalid.
    """
    if not (flag & 8):
        return None, pos
    if not base_in_header:
        if pos + 4 > len(data):
            return None, pos
        stamp, pos = _load_le32(data, pos)
        basetime = dos_to_datetime(stamp)
        if basetime is None and stamp != 0 and field is not None:
            name, filename, issues = field
            if issues is not None:
                issues.append(_dos_time_issue(stamp, name, filename))

    rem = 0
    cnt = flag & 3
    for _ in range(cnt):
        if pos >= len(data):
            break
        b, pos = _load_byte(data, pos)
        rem = (b << 16) | (rem >> 8)

    if basetime is None:
        return None, pos
    if flag & 4 and basetime.second < 59:
        basetime = basetime.replace(second=basetime.second + 1)

    # Convert 100ns units to microseconds (rarfile uses nsdatetime; we keep µs).
    usec = (rem * 100) // 1000
    try:
        return basetime.replace(microsecond=min(usec, 999999)), pos
    except ValueError:
        return basetime, pos


# ---------------------------------------------------------------------------
# ISC License notice for algorithms adapted from rarfile
# (RAR3 Unicode filename decompression above)
# ---------------------------------------------------------------------------
#
# Copyright (c) 2005-2024 Marko Kreen <markokr@gmail.com>
#
# Permission to use, copy, modify, and/or distribute this software for any
# purpose with or without fee is hereby granted, provided that the above
# copyright notice and this permission notice appear in all copies.
#
# THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
# WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
# MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
# ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
# WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
# ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
# OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
