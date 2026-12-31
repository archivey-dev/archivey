"""The content checks archivey keeps for a format that a package of its own reads.

A format of the hint table (``format_table.HINTED_FORMATS``) is recognised on every
install, whether or not its package is there and whatever providers a caller allows. For
most, signatures and extensions are enough, and those are data. A format with no
signature strong enough to be data, that an outer format would otherwise be read in
place of (a binary CPIO inside a ``.gz``), has a check here instead, which archivey runs
itself (``openspec/changes/archive/2026-12-26-plugin-platform``, ruling R13).

The bar for one is high: arithmetic over the bytes detection already holds, in a few
lines, with no decoding and no reading.

LHA, ARJ, CAB and SquashFS have one for each place their signature turns up inside a
program: it says whether an archive starts there, and so finds one behind a
self-extracting stub. archivey runs it for detection and for a forced ``format=`` alike,
and hands the reader the archive alone, so the package needs no scan of its own.
"""

from __future__ import annotations

import struct
import uuid
import zlib
from collections.abc import Callable

from archivey.detection import DetectionConfidence
from archivey.exceptions import TruncatedError
from archivey.internal.sfx import (
    VALIDATOR_PEEK_MAX,
    HitOutcome,
    PeekSource,
    ShortPeek,
)


def raw_cd_image(head: bytes) -> str | None:
    """What an ISO's replacement reader (``FormatPolicy(replace=)``) cannot be given: a
    dump of raw CD sectors is detected as ISO, and only the package's reader strips
    them. ``head`` is the start of the file."""
    if len(head) >= 24 and head.startswith(b"\0" + b"\xff" * 10 + b"\0"):
        return "a raw CD sector image"
    return None


def binary_cpio(prefix: bytes) -> DetectionConfidence:
    """A binary CPIO header: the two-byte magic (``0o070707`` as a 16-bit word, in
    either byte order) is too weak a signature alone, so the header must also hold a
    name of the size it declares, ending in a NUL. The check tells yes from no, so a
    match is ``PROBABLE``."""
    if len(prefix) < 26:
        return DetectionConfidence.REJECTED
    for order, magic in (("<", b"\xc7\x71"), (">", b"\x71\xc7")):
        if prefix[:2] != magic:
            continue
        name_size = struct.unpack_from(f"{order}H", prefix, 20)[0]
        end = 26 + name_size
        if 1 < name_size and end <= len(prefix) and prefix[end - 1] == 0:
            return DetectionConfidence.PROBABLE
        return DetectionConfidence.REJECTED
    return DetectionConfidence.REJECTED


# The GPT types of an HFS+ and an APFS partition, as a GPT stores them.
_GPT_APPLE = frozenset(
    uuid.UUID(kind).bytes_le
    for kind in (
        "48465300-0000-11AA-AA11-00306543ECAC",
        "7C3457EF-0000-11AA-AA11-00306543ECAC",
    )
)


def apple_disk(prefix: bytes) -> bool:
    """A disk or volume of a Mac with no UDIF trailer, as ``hdiutil`` writes a
    read-write ``.dmg``: an HFS+, HFSX or APFS volume, or a GPT or an Apple partition
    map that names a partition as one. A disk whose map names no HFS+ or APFS partition
    is not claimed, since the package reads nothing in it (:func:`_apple_map` has the
    one exception).

    A check and not signatures, so that it comes last: an uncompressed UDIF image of a
    volume starts as the volume does and is known by its trailer, and a disc for both
    a Mac and a PC is read as the ISO it also is."""
    return _apple_volume(prefix) or _apple_partition(prefix)


def _apple_volume(prefix: bytes) -> bool:
    if len(prefix) < 1024 + 44:
        # Also the 512 bytes a compressed file is judged by: no such pair is read.
        return False
    if prefix[1024:1028] in (b"H+\0\4", b"HX\0\5"):
        order, at, smallest = ">I", 1024 + 40, 512
    elif prefix[32:36] == b"NXSB":
        order, at, smallest = "<I", 36, 4096
    else:
        return False
    (block_size,) = struct.unpack_from(order, prefix, at)
    return block_size >= smallest and block_size & (block_size - 1) == 0


def _apple_partition(prefix: bytes) -> bool:
    if prefix[512:520] == b"EFI PART" and len(prefix) >= 1024:
        (first,) = struct.unpack_from("<Q", prefix, 512 + 72)
        count, size = struct.unpack_from("<II", prefix, 512 + 80)
        if size < 128:
            return False
        end = min(len(prefix), first * 512 + count * size)
        return any(
            prefix[at : at + 16] in _GPT_APPLE for at in range(first * 512, end, size)
        )
    return prefix[:2] == b"ER" and _apple_map(prefix)


def _apple_map(prefix: bytes) -> bool:
    """Whether an Apple partition map names a Mac partition, or goes on past
    ``prefix`` with none named so far: a CD's 2048-byte blocks leave one entry in the
    window, and an old disk has several driver partitions first. The package then says
    what the disk holds. With 4096-byte blocks no entry is in the window, and the two
    bytes ``ER`` are too weak alone, so such a disk needs ``format=``."""
    (block,) = struct.unpack_from(">H", prefix, 2) if len(prefix) >= 4 else (0,)
    if block not in (512, 1024, 2048, 4096):
        block = 512  # as the package reads it
    count = 0
    seen = 0
    for at in range(block, len(prefix) - 79, block):
        if prefix[at : at + 2] != b"PM":
            return False
        (count,) = struct.unpack_from(">I", prefix, at + 4)
        if prefix[at + 48 : at + 80].startswith((b"Apple_HFS", b"Apple_APFS")):
            return True
        seen += 1
        if seen >= count:
            return False
    return seen > 0


# LHA, ARJ, CAB and SquashFS behind a self-extracting stub: validators of a scan hit
# (``sfx``).

# How many members past the first the LHA check walks looking for the end byte. The
# decoy it looks for (the usage text Amiga LhASFX carries inside its stub) is one
# member; a few more cover a small decoy of several. The bound keeps each candidate's
# cost fixed: a window carpeted with valid headers offers each one as a candidate, and
# a walk to the end of the window from each costs time quadratic in the window.
_LHA_WALK_MAX = 8
_LHA_HEADER_MAX = 1 << 20  # as the reader's: no writer comes near it
# In a source past this size a member may keep its size in an extended header (0x42).
# The check looks for it there alone, in this many of the header's records: a writer
# makes a dozen at most.
_LHA_SIZE_MAX = 0xFFFFFFFF
_LHA_RECORDS_MAX = 32


def lha_member(peek_more: Callable[[int], bytes], remaining: int | None) -> HitOutcome:
    """Whether an LHA member starts at the candidate: its header's layout, and its 8-bit
    sum where the level has one. One whose data runs past the source is ``DAMAGED``.

    An archive found to end before the source does, with more than padding after its
    end byte, is ``VALID_SHORT``, so the scan looks on: Amiga LhASFX carries a small
    archive of its own (its usage text) inside the stub, ahead of the real one, which
    ends the file. lhasa skips it by the stub's name; the walk needs no name.
    """
    source = PeekSource(peek_more, remaining)
    try:
        end = _lha_member_end(source, 0)
    except ShortPeek:
        return HitOutcome.NOT_THIS_FORMAT
    except TruncatedError:
        return HitOutcome.DAMAGED
    if end is None:
        return HitOutcome.NOT_THIS_FORMAT
    if remaining is None:
        return HitOutcome.VALID
    if end > remaining:
        return HitOutcome.DAMAGED
    # Walk a few members, to the end byte. Running past the peek or the walk bound
    # says nothing either way, so the candidate stays VALID. A next header that does
    # not read is DAMAGED, not VALID: a level-0/1 header in stub code can pass the
    # 8-bit sum by chance (1 in 256), but its successor almost never reads, and a
    # VALID grade would end the scan ahead of the real archive. Opening keeps a
    # DAMAGED hit as a fallback, so a real archive with a damaged member still opens
    # when named with format=; detection, as for a damaged 7z, does not claim it.
    for _ in range(_LHA_WALK_MAX):
        try:
            if source.read_at(end, 1) in (b"", b"\0"):
                break
            end = _lha_member_end(source, end)
        except ShortPeek:
            return HitOutcome.VALID
        except TruncatedError:
            return HitOutcome.DAMAGED
        if end is None or end > remaining:
            return HitOutcome.DAMAGED
    else:
        return HitOutcome.VALID
    reach = min(remaining, VALIDATOR_PEEK_MAX)
    if end + 1 >= reach:
        return HitOutcome.VALID
    tail = source.read_at(end + 1, reach - end - 1)
    # Zeros and CP/M's end-of-file byte pad an archive to a record size.
    return HitOutcome.VALID_SHORT if tail.strip(b"\0\x1a") else HitOutcome.VALID


def _lha_member_end(source: PeekSource, at: int) -> int | None:
    """Where the member whose header is at ``at`` ends, or ``None`` when no header is
    there. ``dev-docs/formats/lha.md`` has the four levels' layouts."""
    base = source.read_exact(at, 22)
    level = base[20]
    if base[2:3] != b"-" or base[6:7] != b"-":
        return None
    (stored,) = struct.unpack_from("<I", base, 7)
    if level in (0, 1):
        # The sum covers the header, and the name must fit. Level 1 counts its
        # extended headers in the stored size.
        fixed = 22 if level == 0 else 25
        if base[0] < fixed + base[21]:
            return None
        raw = source.read_exact(at, base[0] + 2)
        if sum(raw[2:]) & 0xFF != raw[1]:
            return None
        end = at + base[0] + 2
        if level == 1:
            (first,) = struct.unpack_from("<H", raw, base[0])
            long = _lha_long_end(source, end, 2, first, None)
            if long is not None:
                return long
        return end + stored
    if level == 2:
        (length,) = struct.unpack_from("<H", base)
        if length < 26:
            return None
        # No sum: the first extended header's size, which has to fit, stands in for it.
        raw = source.read_exact(at, length)
        # OS-9/68k LHA (``K``) writes two bytes more than its size field counts.
        length += 2 * (raw[23:24] == b"K")
        (first,) = struct.unpack_from("<H", raw, 24)
        if first and not 3 <= first <= length - 26:
            return None
        end = at + length
        return _lha_long_end(source, at + 26, 2, first, end) or end + stored
    if level == 3 and base[:2] == b"\x04\0":
        (length,) = struct.unpack("<I", source.read_exact(at + 24, 4))
        if 32 <= length <= _LHA_HEADER_MAX:
            raw = source.read_exact(at, length)
            (first,) = struct.unpack_from("<I", raw, 28)
            end = at + length
            return _lha_long_end(source, at + 32, 4, first, end) or end + stored
    return None


def _lha_long_end(
    source: PeekSource, pos: int, field: int, length: int, data: int | None
) -> int | None:
    """Where a member's data ends by its 64-bit sizes record, or ``None`` without one.
    The extended headers are at ``pos``, the first ``length`` bytes long, each ended by
    the next one's length in ``field`` bytes. The data is at ``data``, or after them
    (level 1)."""
    if source.size is None or source.size <= _LHA_SIZE_MAX:
        return None
    stored = None
    try:
        for _ in range(_LHA_RECORDS_MAX):
            if length <= field:
                break
            record = source.read_exact(pos, length)
            if record[0] == 0x42 and length >= 17 + field:
                (stored,) = struct.unpack_from("<Q", record, 1)
            length = int.from_bytes(record[-field:], "little")
            pos += len(record)
    except (ShortPeek, TruncatedError):
        return None
    if stored is None:
        return None
    return (pos if data is None else data) + stored


def arj_main_header(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """Whether an ARJ main header starts at the candidate: its size, its CRC-32, its
    file type (2, where a member's header has another), the end of its name, and the
    CRC-32 of each extended header after it. One that fails any of these the reader
    refuses, so it must not end the scan ahead of an archive that opens.

    The signature is two bytes, which any program holds by chance. The CRC-32 leaves
    them a chance of 1 in 2^32, so, unlike LHA's 8-bit sum, one header is enough. A
    header the source ends inside is ``DAMAGED``.
    """
    source = PeekSource(peek_more, remaining)
    try:
        size = int.from_bytes(source.read_exact(0, 4)[2:], "little")
        if not 30 <= size <= 2600:
            return HitOutcome.NOT_THIS_FORMAT
        body = _arj_block(source, 4, size)
        if body is None or body[6] != 2 or not 30 <= body[0] <= size:
            return HitOutcome.NOT_THIS_FORMAT
        if b"\0" not in body[body[0] :]:
            return HitOutcome.NOT_THIS_FORMAT
        # Each extended header: its size in two bytes (0 ends them), then as the main
        # one. The peek's own bound (``VALIDATOR_PEEK_MAX``) ends a long chain.
        pos = 4 + size + 4
        while length := int.from_bytes(source.read_exact(pos, 2), "little"):
            if _arj_block(source, pos + 2, length) is None:
                return HitOutcome.NOT_THIS_FORMAT
            pos += 2 + length + 4
    except ShortPeek:
        return HitOutcome.NOT_THIS_FORMAT
    except TruncatedError:
        return HitOutcome.DAMAGED
    return HitOutcome.VALID


def _arj_block(source: PeekSource, at: int, size: int) -> bytes | None:
    """The ``size`` bytes at ``at``, or ``None`` when the CRC-32 after them is not
    theirs."""
    raw = source.read_exact(at, size + 4)
    body = raw[:size]
    return body if zlib.crc32(body) == int.from_bytes(raw[size:], "little") else None


_CAB_HEADER = struct.Struct("<4sIIIIIBBHHHHH")
_CAB_FOLDER = struct.Struct("<IHH")
_CAB_FILE = struct.Struct("<IIHHHH")
# A cabinet before or after it in a set, or a reserve area: each adds to the header.
_CAB_LONGER_HEADER = 0x0001 | 0x0002 | 0x0004
# From here on, a file's folder number says that it crosses into another cabinet.
_CAB_CROSSING = 0xFFFD
_CAB_NAME_MAX = 256  # as the reader's


def cabinet_header(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """Whether a cabinet starts at the candidate: its header is version 1.3 and names
    at least one folder and one file, and the first record of each fits in the size the
    header gives, the file's with a name and a folder the cabinet has.

    No checksum covers these fields, and a program that unpacks cabinets can hold the
    signature in its code. A cabinet the source ends inside, after the name of its first
    file, is ``VALID`` too: the members before the cut read. One cut before that gives
    too little to tell.
    """
    source = PeekSource(peek_more, remaining)
    try:
        header = _CAB_HEADER.unpack(source.read_exact(0, _CAB_HEADER.size))
        _, _, size, _, files_at, _, minor, major, folders, files, flags, _, _ = header
        if (major, minor) != (1, 3) or not folders or not files:
            return HitOutcome.NOT_THIS_FORMAT
        folders_end = _CAB_HEADER.size + folders * _CAB_FOLDER.size
        if files_at < folders_end or files_at + _CAB_FILE.size + 2 > size:
            return HitOutcome.NOT_THIS_FORMAT
        # The folder records follow what the flags add to the header: then the first
        # record's place takes a full parse.
        if not flags & _CAB_LONGER_HEADER:
            folder_record = source.read_exact(_CAB_HEADER.size, _CAB_FOLDER.size)
            data_at, _, _ = _CAB_FOLDER.unpack(folder_record)
            if not folders_end <= data_at <= size:
                return HitOutcome.NOT_THIS_FORMAT
        record = source.read_exact(files_at, _CAB_FILE.size)
        _, _, folder, _, _, _ = _CAB_FILE.unpack(record)
        if folder >= folders and folder < _CAB_CROSSING:
            return HitOutcome.NOT_THIS_FORMAT
        name = source.read_at(files_at + _CAB_FILE.size, _CAB_NAME_MAX)
        if name.startswith(b"\0") or b"\0" not in name:
            return HitOutcome.NOT_THIS_FORMAT
    except (ShortPeek, TruncatedError):
        return HitOutcome.NOT_THIS_FORMAT
    return HitOutcome.VALID


_SQUASHFS_SUPERBLOCK = struct.Struct("<4sIIIIHHHHHHQQQQQQQQ")


def squashfs_superblock(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """Whether a SquashFS 4.0 image starts at the candidate, as after the program of an
    AppImage: its version, compressor and block size are ones the format has, and its
    tables lie in order inside the size it gives.

    No checksum covers the superblock, and a program that mounts images holds the
    signature in its code. An image the source ends inside is ``VALID`` too, as an
    unfinished download is: nothing of it reads, since its tables come last, and the
    reader says that it is cut short. A big-endian image (version 3 or older) is not
    looked for, since the reader refuses every one.
    """
    source = PeekSource(peek_more, remaining)
    try:
        raw = source.read_exact(0, _SQUASHFS_SUPERBLOCK.size)
    except (ShortPeek, TruncatedError):
        return HitOutcome.NOT_THIS_FORMAT
    fields = _SQUASHFS_SUPERBLOCK.unpack(raw)
    magic, _, _, block_size, _, compressor, block_log, _, _, major, minor = fields[:11]
    _, size, id_table, _, inode_table, directory_table, _, _ = fields[11:]
    if (
        magic != b"hsqs"
        or (major, minor) != (4, 0)
        or not 1 <= compressor <= 6
        or not 12 <= block_log <= 20
        or block_size != 1 << block_log
        or not len(raw) <= inode_table < directory_table < id_table < size
    ):
        return HitOutcome.NOT_THIS_FORMAT
    return HitOutcome.VALID
