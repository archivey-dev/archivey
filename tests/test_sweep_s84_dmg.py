"""Bug-finding sweep S84 for macOS disk images (AREA = DMG).

Each test asserts the promised behaviour from ``dev-docs/formats/dmg.md``,
``dev-docs/invariants.md``, or ``dev-docs/design-rules.md`` and stays
``xfail(strict=True)`` until its bug is fixed. Recorded against
``claude/project-thread-pl8y2y-compressors`` commit
``ca269f330fffcb6bfcdd7ad5c2719b1a99bedb8b`` (``ca269f3``).
"""

from __future__ import annotations

import io
import plistlib
import stat
import struct

import pytest

import archivey
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    UnsupportedFeatureError,
)
from archivey.types import MemberType
from tests.apfs_build import reseal, write_apfs
from tests.conftest import requires
from tests.dmg_build import (
    Node,
    Partition,
    dmg_of,
    write_apm,
    write_gpt,
    write_hfsplus,
    write_udif,
)

pytestmark = requires("archivey_dmg")

_KOLY_SIZE = 512
_MISH_SIZE = 204
_RUN = struct.Struct(">IIQQQQ")
_ZERO_FILL = 0x00000000


class _SeekableNoSize(io.RawIOBase):
    """A seekable stream with no ``fileno()`` so ``ReaderSource.size`` is ``None``."""

    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        return self._buf.readinto(b)

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._buf.seek(offset, whence)

    def tell(self) -> int:
        return self._buf.tell()


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason="S84-DMG-1: UdifImage._load_runs crashes with OverflowError when stored_at >= 2**64",
)
def test_s84_DMG_1_udif_zero_fill_offset_overflow_crashes_with_overflow_error() -> None:
    """S84-DMG-1 (🔴 blocking, CONFIRMED): a crafted ``mish`` table whose
    ``data_offset + run_offset`` reaches ``2**64`` on a zero-fill, ignore, or unknown
    run crashes ``open_archive()`` with an uncaught ``OverflowError`` when appended to
    ``array('Q')`` instead of raising ``ArchiveyError`` or ignoring the unused offset.

    Breaks ``dev-docs/invariants.md`` INV-3 and ``dev-docs/design-rules.md`` DR-15a
    (every error from damaged input must surface as an ``ArchiveyError``).

    Bug lives in ``UdifImage._load_runs``
    (``packages/archivey-dmg/src/archivey_dmg/udif.py:742``).

    Suggested fix: store ``0`` in ``self._offset`` for ``_STORED_NOTHING`` runs and
    raise ``CorruptionError`` when ``stored_at >= 1 << 64`` on any other run.
    """
    hfs = write_hfsplus([Node("a.txt", data=b"hi")])
    disk = write_gpt([Partition(hfs.volume, "Vol")])
    udif = write_udif(disk.segments, tables=disk.tables)

    raw = bytearray(udif.image)
    pl = plistlib.loads(bytes(raw[udif.plist_at : udif.plist_at + udif.plist_length]))
    mish = bytearray(pl["resource-fork"]["blkx"][0]["Data"])
    # Set mish data_offset (offset 24) to 2**64 - 1 and first run to ZERO_FILL with
    # run offset = 1 so stored_at = fork_start + data_offset + offset >= 2**64.
    struct.pack_into(">Q", mish, 24, (1 << 64) - 1)
    _, _, sector, sectors, _, _ = _RUN.unpack_from(mish, _MISH_SIZE)
    _RUN.pack_into(mish, _MISH_SIZE, _ZERO_FILL, 0, sector, sectors, 1, 0)
    pl["resource-fork"]["blkx"][0]["Data"] = bytes(mish)
    new_plist = plistlib.dumps(pl)

    koly = bytearray(raw[udif.koly_at : udif.koly_at + _KOLY_SIZE])
    new_xml_offset = udif.data_fork_at + udif.data_fork_length
    struct.pack_into(">QQ", koly, 0xD8, new_xml_offset, len(new_plist))
    crafted = bytes(raw[:new_xml_offset]) + new_plist + bytes(koly)

    try:
        with archivey.open_archive(io.BytesIO(crafted)) as reader:
            reader.members()
    except ArchiveyError:
        pass


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-DMG-2: DmgReader._load hits assert failure is not None on a 0-volume APFS "
        "container"
    ),
)
def test_s84_DMG_2_empty_apfs_container_crashes_with_assertion_error() -> None:
    """S84-DMG-2 (🔴 blocking, CONFIRMED): an APFS container whose superblock lists
    zero volumes (``nx_fs_oid`` all zeros) returns empty ``volumes``, ``refusals``, and
    ``lost`` from ``ApfsContainer.load()``, causing ``DmgReader._load()`` to crash with
    ``AssertionError`` on ``assert failure is not None`` during ``members()`` and
    ``archive_info()``.

    Breaks ``dev-docs/invariants.md`` INV-3, ``dev-docs/design-rules.md`` DR-15a, and
    ``dev-docs/formats/dmg.md`` §Guarantees ("Opening an image").

    Bug lives in ``DmgReader._load``
    (``packages/archivey-dmg/src/archivey_dmg/dmg.py:428``).

    Suggested fix: when ``not units`` and ``failure is None``, raise
    ``UnsupportedFeatureError`` naming the empty APFS container (or return ``[]``).
    """
    apfs = write_apfs([])
    buf = bytearray(apfs.container)
    bs = apfs.block_size
    for blk in range(len(buf) // bs):
        off = blk * bs
        if buf[off + 32 : off + 36] == b"NXSB":
            buf[off + 184 : off + 184 + 800] = bytes(800)
            reseal(buf, blk, bs)
    disk = write_gpt([Partition(bytes(buf), "APFS", apm_type="Apple_APFS")])
    udif = write_udif(disk.segments, tables=disk.tables)

    with archivey.open_archive(io.BytesIO(udif.image)) as reader:
        try:
            assert reader.members() == []
        except ArchiveyError:
            pass


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-DMG-3: HfsWalk._link_member lists a hard-linked symlink as MemberType.FILE",
)
def test_s84_DMG_3_hfs_hardlinked_symlink_listed_as_regular_file() -> None:
    """S84-DMG-3 (🟡 important, CONFIRMED): on HFS+, a hard link (``hlnk``/``hfs+``)
    whose private-data inode has BSD mode ``S_IFLNK`` is listed as ``MemberType.FILE``
    with the target bytes as file content instead of ``MemberType.SYMLINK`` with
    ``link_target`` set, unlike APFS (``ApfsWalk._entry``).

    Breaks ``dev-docs/formats/dmg.md`` §Guarantees ("Volumes and members") and §HFS+
    rules #1, and ``dev-docs/design-rules.md`` DR-1 and DR-5.

    Bug lives in ``HfsWalk._link_member``
    (``packages/archivey-dmg/src/archivey_dmg/listing.py:414-427``).

    Suggested fix: dispatch on ``hfsplus.file_kind(hfsplus.file_info(inode.record))``
    for the first path to a hard-linked inode so symlinks and special files keep their
    true ``MemberType``.
    """
    img = dmg_of(
        [
            Node("sym1", data=b"target.txt", mode=stat.S_IFLNK | 0o777),
            Node("sym2", kind="hardlink", target="sym1"),
        ]
    )

    with archivey.open_archive(io.BytesIO(img)) as reader:
        by_name = {m.name: m for m in reader.members()}
        assert by_name["sym1"].type is MemberType.SYMLINK
        assert by_name["sym1"].link_target == "target.txt"
        assert by_name["sym2"].type is MemberType.HARDLINK
        assert by_name["sym2"].link_target == "sym1"


@pytest.mark.xfail(
    strict=True,
    raises=UnsupportedFeatureError,
    reason=(
        "S84-DMG-4: _apm accepts pmMapBlkCnt == 0 as a valid empty map, skipping blkx "
        "fallback"
    ),
)
def test_s84_DMG_4_apm_zero_entry_count_skips_blkx_fallback() -> None:
    """S84-DMG-4 (🟡 important, CONFIRMED): an Apple Partition Map whose first ``PM``
    entry declares ``pmMapBlkCnt == 0`` is accepted by ``_apm()`` as a valid empty map
    (``[]``) with no diagnostic, skipping the ``blkx`` run-table fallback; ``DmgReader``
    then probes only the whole disk and refuses a valid HFS+ partition with
    ``UnsupportedFeatureError``.

    Breaks ``dev-docs/formats/dmg.md`` §Volume rules #1 and §2.2 item 3 (an invalid
    Apple partition map is reported and falls back to the run tables' ranges).

    Bug lives in ``_apm``
    (``packages/archivey-dmg/src/archivey_dmg/disk_partitions.py:257-294``).

    Suggested fix: refuse ``count == 0`` in ``_apm`` via ``refuse(...)`` and return
    ``None`` so ``layout()`` falls back to the ``blkx`` run tables.
    """
    hfs = write_hfsplus([Node("hello.txt", data=b"hello world")])
    disk = write_apm([Partition(hfs.volume, "Vol", apm_type="Apple_HFS")])
    raw_disk = bytearray(
        b"".join(s if isinstance(s, bytes) else bytes(s.length) for s in disk.segments)
    )
    # Entry 1 sits at byte 512; pmMapBlkCnt is the big-endian u32 at +4.
    struct.pack_into(">I", raw_disk, 512 + 4, 0)
    udif = write_udif(bytes(raw_disk), tables=disk.tables)

    with archivey.open_archive(io.BytesIO(udif.image)) as reader:
        assert reader.read("hello.txt") == b"hello world"
        assert any(
            d.code is DiagnosticCode.ARCHIVE_STRUCTURE_INCONSISTENT
            for d in reader.diagnostics
        )


@pytest.mark.xfail(
    strict=True,
    raises=CorruptionError,
    reason=(
        "S84-DMG-5: _refuse_version_1 skips check when source.size is None, raising "
        "CorruptionError"
    ),
)
def test_s84_DMG_5_encrypted_v1_on_seekable_stream_without_size_raises_corruption() -> (
    None
):
    """S84-DMG-5 (🟡 important, CONFIRMED): opening a version 1 encrypted DMG
    (``cdsaencr`` trailer) with ``format="dmg"`` from a seekable stream whose
    ``source.size`` is ``None`` bypasses ``_refuse_version_1()`` and raises
    ``CorruptionError`` ("no UDIF koly block") instead of ``UnsupportedFeatureError``
    naming the version 1 layout, unlike opening the same bytes from ``BytesIO``.

    Breaks ``dev-docs/formats/dmg.md`` §Guarantees ("Opening an image") and
    ``dev-docs/design-rules.md`` DR-4 and DR-5 ("Same input, same outcome").

    Bug lives in ``_refuse_version_1``
    (``packages/archivey-dmg/src/archivey_dmg/dmg.py:932-940``).

    Suggested fix: when ``source.size is None``, determine the length by seeking
    ``source.view(0)`` to ``io.SEEK_END``, as ``UdifImage.__init__`` already does.
    """
    v1_image = b"\x00" * 512 + b"cdsaencr"

    with pytest.raises(UnsupportedFeatureError, match="cdsaencr"):
        archivey.open_archive(_SeekableNoSize(v1_image), format="dmg")
