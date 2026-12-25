"""Bug-finding sweep S84 for disk images (AREA = DISK, archivey-disk-images).

Each test asserts the promised behaviour from the specs, handbook pages, or
invariants and stays ``xfail(strict=True)`` until its bug is fixed. Recorded
against ``claude/project-thread-pl8y2y-compressors`` commit
``ca269f330fffcb6bfcdd7ad5c2719b1a99bedb8b`` (``ca269f3``).
"""

from __future__ import annotations

import io
import struct
from typing import Any

import pytest

import archivey
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from tests.conftest import requires
from tests.iso_util import build_rr_iso, to_raw, zisofs_image

pytestmark = requires("archivey_disk_images")


# ── Minimal SquashFS 4.0 builder ─────────────────────────────────────────────

_SQFS_SUPERBLOCK = struct.Struct("<IIIIIHHHHHHQQQQQQQQ")
_SQFS_UNCOMPRESSED_META = 0x8000
_SQFS_UNCOMPRESSED_BLOCK = 1 << 24
_SQFS_NO_FRAGMENT = 0xFFFFFFFF
_SQFS_NO_TABLE = 0xFFFFFFFFFFFFFFFF


def _sqfs_meta(payload: bytes) -> bytes:
    return struct.pack("<H", len(payload) | _SQFS_UNCOMPRESSED_META) + payload


def _sqfs_inode_header(kind: int, number: int, mode: int = 0o644) -> bytes:
    return struct.pack("<HHHHII", kind, mode, 0, 0, 1_700_000_000, number)


def _sqfs_basic_file(
    number: int,
    *,
    blocks_start: int = 96,
    size: int = 0,
    block_sizes: tuple[int, ...] = (),
) -> bytes:
    header = _sqfs_inode_header(2, number)
    body = struct.pack("<IIII", blocks_start, _SQFS_NO_FRAGMENT, 0, size)
    sizes = b"".join(struct.pack("<I", s) for s in block_sizes)
    return header + body + sizes


def _sqfs_flat_image(
    inode_table_bytes: bytes,
    entries: list[tuple[bytes, int, int, int]],
    *,
    data_area: bytes = b"",
    block_size: int = 4096,
) -> bytes:
    """Build a minimal uncompressed SquashFS 4.0 image with a flat root directory.

    Each item of ``entries`` is ``(name, basic_type, inode_block, inode_offset)``.
    ``inode_table_bytes`` holds the file metadata blocks; the root directory inode is
    appended in its own metadata block at the end of the inode table.
    """
    dir_parts = bytearray()
    for index, (name, kind, block, offset) in enumerate(entries, start=2):
        dir_parts += struct.pack("<III", 0, block, index)
        dir_parts += struct.pack("<HhHH", offset, 0, kind, len(name) - 1)
        dir_parts += name
    dir_listing_size = len(dir_parts)
    dir_block = _sqfs_meta(bytes(dir_parts))

    root_block_offset = len(inode_table_bytes)
    root_inode = _sqfs_inode_header(1, 1, 0o755) + struct.pack(
        "<IIHHI", 0, 2, dir_listing_size + 3, 0, 1
    )
    full_inode_table = inode_table_bytes + _sqfs_meta(root_inode)
    id_block = _sqfs_meta(struct.pack("<I", 0))

    data_start = _SQFS_SUPERBLOCK.size
    inode_start = data_start + len(data_area)
    dir_start = inode_start + len(full_inode_table)
    id_data_start = dir_start + len(dir_block)
    id_index_start = id_data_start + len(id_block)
    bytes_used = id_index_start + 8

    block_log = block_size.bit_length() - 1
    superblock = _SQFS_SUPERBLOCK.pack(
        int.from_bytes(b"hsqs", "little"),
        len(entries) + 1,
        1_700_000_000,
        block_size,
        0,
        1,  # gzip
        block_log,
        0,
        1,
        4,
        0,
        root_block_offset << 16,
        bytes_used,
        id_index_start,
        _SQFS_NO_TABLE,
        inode_start,
        dir_start,
        _SQFS_NO_TABLE,
        _SQFS_NO_TABLE,
    )
    return (
        superblock
        + data_area
        + full_inode_table
        + dir_block
        + id_block
        + struct.pack("<Q", id_data_start)
    )


# ── S84-DISK-1 ───────────────────────────────────────────────────────────────


@requires("pycdlib")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-DISK-1: CD-ROM XA + Rock Ridge SP LEN_SKP=14 double-skips 28 bytes "
        "and drops all Rock Ridge metadata on non-root entries"
    ),
)
def test_s84_DISK_1_cd_xa_rock_ridge_sp_skip_double_skips() -> None:
    """🔴 blocking (CONFIRMED).

    On a CD-ROM XA + Rock Ridge image (what ``genisoimage -R -xa`` writes), the
    primary volume descriptor carries ``CD-XA001`` at offset 1024 and the root
    ``.`` record's SUSP ``SP`` entry sets ``LEN_SKP = 14`` to skip the 14-byte
    XA record at the start of every other directory record's System Use area.
    ``IsoVolume._system_use`` strips the 14-byte XA record AND then applies
    ``self._sp_skip`` (14 bytes) a second time, jumping into the middle of the
    first Rock Ridge entry and discarding all Rock Ridge entries (``NM``,
    ``PX``, ``SL``, ``TF``, ``ZF``) on every non-root member with a spurious
    ``MEMBER_HEADER_RECORD_SKIPPED`` diagnostic.

    Breaks: ``openspec/specs/format-iso/spec.md``, heading "Parse ISO 9660,
    Joliet and Rock Ridge without an optional package" ("Image written by
    pycdlib, xorriso or genisoimage, with or without Joliet and Rock Ridge" and
    "The skip count of the root's ``SP`` entry SHALL apply to every other
    System Use area").

    Bug location:
    ``packages/archivey-disk-images/src/archivey_disk_images/iso9660.py:741-753``
    (``IsoVolume._system_use``).

    Suggested fix: do not apply both the XA slice and ``self._sp_skip`` when
    ``self._sp_skip`` already skips the XA prefix (or apply ``self._sp_skip``
    only when XA stripping did not advance past it).
    """

    def populate(iso: Any) -> None:
        iso.add_fp(
            io.BytesIO(b"hello"), 5, "/LONG_FIL.TXT;1", rr_name="long_filename.txt"
        )

    raw = bytearray(build_rr_iso(populate))
    # Mark PVD as CD-ROM XA (Yellow Book) and set root SP LEN_SKP = 14, matching
    # what ``genisoimage -R -xa`` writes.
    raw[16 * 2048 + 1024 : 16 * 2048 + 1032] = b"CD-XA001"
    sp = raw.index(b"SP\x07\x01\xbe\xef\x00")
    raw[sp + 6] = 14

    # Prepend a 14-byte XA record to the child record's System Use area.
    ident = b"LONG_FIL.TXT;1"
    ident_pos = raw.index(ident)
    rec_start = ident_pos - 33
    rec_len = raw[rec_start]
    su_start = rec_start + 33 + len(ident) + (1 - len(ident) % 2)
    su_bytes = bytes(raw[su_start : rec_start + rec_len])
    xa_record = b"\x00" * 6 + b"XA" + b"\x00" * 6
    new_rec_len = rec_len + len(xa_record)
    assert new_rec_len <= 255
    assert raw[rec_start + rec_len : rec_start + new_rec_len] == bytes(len(xa_record))
    raw[su_start : rec_start + new_rec_len] = xa_record + su_bytes
    raw[rec_start] = new_rec_len

    with archivey.open_archive(io.BytesIO(bytes(raw))) as archive:
        members = archive.members()
        assert [m.name for m in members] == ["long_filename.txt"]
        assert members[0].mode is not None
        assert not [
            d
            for d in archive.diagnostics.retained
            if d.code is DiagnosticCode.MEMBER_HEADER_RECORD_SKIPPED
        ]


# ── S84-DISK-2 ───────────────────────────────────────────────────────────────


@requires("pycdlib")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-DISK-2: _ZisofsStream.readinto advances _position before a later "
        "block fails, so the next read returns wrong bytes while tell() stays at 0"
    ),
)
def test_s84_DISK_2_zisofs_readinto_desyncs_position_after_error() -> None:
    """🔴 blocking (CONFIRMED).

    ``_ZisofsStream.readinto`` advances ``self._position`` inside its block loop
    after copying block 0 into the caller's buffer and before reading block 1.
    If reading block 1 raises a transient ``OSError`` (not a content verdict),
    no bytes are returned to the caller and ``ArchiveStream.tell()`` remains 0,
    yet ``_ZisofsStream._position`` stays at 32 768. The next ``read(10)`` then
    silently returns bytes from block 1 (offset 32 768) instead of block 0
    (offset 0).

    Breaks: ``dev-docs/invariants.md``, heading "Streams and the call after a
    failure", INV-4 ("A member stream returns the member's bytes from its
    position, a bounded read returns ``min(n, remaining)`` bytes, and
    ``tell()`` follows, also after a read or seek that raised: the next call
    returns the bytes from ``tell()``, or raises").

    Bug location:
    ``packages/archivey-disk-images/src/archivey_disk_images/iso.py:643-661``
    (``_ZisofsStream.readinto``).

    Suggested fix: advance a local ``pos = self._position`` inside the loop and
    assign ``self._position = pos`` only before returning.
    """
    block0 = b"B" * 32_768
    block1 = b"C" * 7_232
    plain = block0 + block1
    image = zisofs_image(plain)

    # Locate the second compressed block inside the stored zisofs payload.
    import zlib

    z1 = zlib.compress(block1)
    fail_at = image.index(z1)

    class _FailOnceAt(io.BytesIO):
        def __init__(self, data: bytes, offset: int) -> None:
            super().__init__(data)
            self._offset = offset
            self._failed = False

        def read(self, size: int | None = -1) -> bytes:
            pos = self.tell()
            end = len(self.getvalue()) if size is None or size < 0 else pos + size
            if not self._failed and pos <= self._offset < end:
                self._failed = True
                raise OSError("transient read error on block 1")
            return super().read(size)

    with archivey.open_archive(
        _FailOnceAt(image, fail_at), seekable_members=True
    ) as archive:
        member = archive.get("zzz")
        assert member is not None
        with archive.open(member) as stream:
            with pytest.raises(OSError, match="transient read error"):
                stream.read(len(plain))
            assert stream.tell() == 0
            assert stream.read(10) == b"B" * 10


# ── S84-DISK-3 ───────────────────────────────────────────────────────────────


@requires("pycdlib")
@pytest.mark.xfail(
    strict=True,
    raises=UnsupportedFeatureError,
    reason=(
        "S84-DISK-3: Mode 2 Form 1 sector with broken sync and bit 0x20 in "
        "byte 18 raises UnsupportedFeatureError instead of CorruptionError"
    ),
)
def test_s84_DISK_3_mode2_broken_sync_raises_corruption_not_unsupported() -> None:
    """🟡 important (CONFIRMED).

    In a raw Mode 2 Form 1 CD sector image, ``_SectorChecker.check`` calls
    ``self._is_form2(sector)`` (checking bit ``0x20`` of byte 18) without first
    confirming that the sector has a valid sync pattern and mode 2. Any corrupt
    or non-sync sector whose byte 18 has bit ``0x20`` set (such as ASCII text
    like ``b"a"``) therefore raises ``UnsupportedFeatureError`` ("Mode 2 Form 2
    sector") instead of ``CorruptionError``.

    Breaks: ``openspec/specs/format-iso/spec.md``, heading "Read raw CD sector
    images of a data track" ("a sector without the sync or with another mode
    byte SHALL raise ``CorruptionError`` and a Mode 2 Form 2 sector
    ``UnsupportedFeatureError``, for the read that reaches it").

    Bug location:
    ``packages/archivey-disk-images/src/archivey_disk_images/cd_sectors.py:195-213``
    (``_SectorChecker.check``).

    Suggested fix: check sync and mode in ``_is_form2`` (or only raise
    ``UnsupportedFeatureError`` when ``problem`` was caused by the Form 2 bit).
    """

    def populate(iso: Any) -> None:
        iso.add_fp(io.BytesIO(b"Z" * 4096), 4096, "/A.TXT;1", rr_name="a.txt")

    raw = bytearray(to_raw(build_rr_iso(populate), mode=2))
    pos = raw.index(b"Z" * 100)
    sec_index = pos // 2352
    # Overwrite the whole sector with 0x61 ('a'): no sync pattern, mode byte is
    # 0x61 (not 2), and byte 18 has bit 0x20 set.
    raw[sec_index * 2352 : (sec_index + 1) * 2352] = b"a" * 2352

    with (
        archivey.open_archive(io.BytesIO(bytes(raw))) as archive,
        pytest.raises(CorruptionError),
    ):
        archive.read("a.txt")


# ── S84-DISK-4 ───────────────────────────────────────────────────────────────


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-DISK-4: one damaged inode metadata block header causes "
        "_inode_table_capacity to drop all intact regular files in the image"
    ),
)
def test_s84_DISK_4_squashfs_damaged_inode_block_keeps_intact_files() -> None:
    """🟡 important (CONFIRMED).

    When a SquashFS image has intact regular files in inode metadata block 0
    and a damaged metadata block header (declaring 0 bytes) at block 1 for
    another entry, ``_file_inodes`` calls ``_block_list_fits`` ->
    ``_inode_table_capacity()``, which scans every metadata block header up to
    ``directory_table`` and raises ``CorruptionError`` on block 1. Every intact
    regular file in block 0 is then marked damaged and omitted from the
    listing, and the error names ``good.txt`` instead of ``bad.txt``.

    Breaks: ``dev-docs/formats/squashfs.md``, heading "Guarantees" ("Refusals
    and damage": "An entry whose inode does not read, or is of another type
    than the entry says, is left out of the listing, with everything under it
    when it is a directory. ... The rest of the tree is listed and read as
    usual, and the listing then raises ``CorruptionError`` (``TruncatedError``
    for a cut) naming the first entry lost").

    Bug location:
    ``packages/archivey-disk-images/src/archivey_disk_images/squashfs.py:688-704``
    (``SquashfsReader._inode_table_capacity``).

    Suggested fix: stop scanning at a damaged header (or cap capacity from the
    raw table byte span ``(directory_table - inode_table) // 3 * 8192``) so one
    damaged block header does not break capacity checks for intact files.
    """
    block0 = _sqfs_meta(_sqfs_basic_file(2))
    block1_corrupt = struct.pack("<H", 0) + bytes(32)
    image = _sqfs_flat_image(
        block0 + block1_corrupt,
        [(b"good.txt", 2, 0, 0), (b"bad.txt", 2, len(block0), 0)],
    )

    with archivey.open_archive(io.BytesIO(image)) as archive:
        report = archive.members_report()
        assert [m.name for m in report.members] == ["good.txt"]
        assert isinstance(report.error, CorruptionError)
        assert "bad.txt" in str(report.error)


# ── S84-DISK-5 ───────────────────────────────────────────────────────────────


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-DISK-5: SquashFS data_block does not bound reads to sb.bytes_used "
        "and silently reads trailing bytes appended past the image"
    ),
)
def test_s84_DISK_5_squashfs_data_block_past_bytes_used_is_refused() -> None:
    """🟡 important (CONFIRMED).

    ``SquashfsReader.data_block`` (and ``fragment_tail``) never checks that a
    block's ``start`` and ``start + length`` lie within ``self._sb.bytes_used``.
    When a SquashFS image is followed by trailing bytes (such as 4 KiB
    ``mksquashfs`` padding, a dm-verity hash tree, or an appended firmware
    partition), a crafted file inode whose ``blocks_start`` points past
    ``bytes_used`` silently reads and returns bytes from outside the SquashFS
    image instead of raising ``CorruptionError``.

    Breaks: ``dev-docs/formats/squashfs.md``, heading "Guarantees" ("Refusals
    and damage": "A size, offset or name that no valid image holds raises
    ``CorruptionError`` before it decides how much is read") and heading "Image
    checks", rule 1 ("A table or a metadata block that would *start* past the
    declared end is a wrong offset, not a cut, and raises ``CorruptionError``").

    Bug location:
    ``packages/archivey-disk-images/src/archivey_disk_images/squashfs.py:532-545``
    (``SquashfsReader.data_block``; same missing check in ``fragment_tail`` at lines
    547-578 and ``_fragment`` at lines 520-523).

    Suggested fix: reject any data block, fragment block, or fragment table
    index entry whose byte range exceeds ``self._sb.bytes_used`` with
    ``CorruptionError``.
    """
    payload = b"ok-data!"
    file_inode = _sqfs_basic_file(
        2,
        blocks_start=96,
        size=len(payload),
        block_sizes=(len(payload) | _SQFS_UNCOMPRESSED_BLOCK,),
    )
    base = bytearray(
        _sqfs_flat_image(
            _sqfs_meta(file_inode), [(b"leak.txt", 2, 0, 0)], data_area=payload
        )
    )
    bytes_used = struct.unpack_from("<Q", base, 40)[0]
    assert len(base) == bytes_used

    # Point leak.txt's blocks_start past bytes_used into appended trailing data.
    inode_table = struct.unpack_from("<Q", base, 64)[0]
    base[inode_table + 2 + 16 : inode_table + 2 + 20] = struct.pack("<I", bytes_used)
    trailing = b"OUTSIDE!"
    image = bytes(base) + trailing

    with archivey.open_archive(io.BytesIO(image)) as archive:
        try:
            got = archive.read("leak.txt")
        except CorruptionError:
            return
        raise AssertionError(
            f"expected CorruptionError for block past bytes_used, got {got!r}"
        )
