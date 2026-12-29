"""An ISO image read from a URL: its directories are read in disc order,
found from the path tables, and the walk takes them from there."""

from __future__ import annotations

import io
from typing import Any

import pytest

fsspec = pytest.importorskip("fsspec")
pycdlib = pytest.importorskip("pycdlib")

from archivey_disk_images import iso9660  # noqa: E402
from fsspec.implementations.memory import MemoryFileSystem  # noqa: E402

from archivey import ArchiveyConfig, open_archive  # noqa: E402
from archivey.internal import remote  # noqa: E402
from tests.iso_util import to_raw  # noqa: E402


def _image(directories: int) -> bytes:
    """ISO 9660 and Joliet trees, each directory with subdirectories and a file, so
    the walk goes back and forth across the directory area of each tree."""
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3)
    for i in range(directories):
        iso.add_directory(f"/D{i}", joliet_path=f"/d{i}")
        for j in range(3):
            iso.add_directory(f"/D{i}/S{j}", joliet_path=f"/d{i}/s{j}")
            iso.add_fp(
                io.BytesIO(b"x" * 3000),
                3000,
                f"/D{i}/S{j}/F.TXT;1",
                joliet_path=f"/d{i}/s{j}/f.txt",
            )
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


def _list_remote(
    data: bytes, config: ArchiveyConfig | None = None
) -> tuple[list[str], int]:
    fetches: list[tuple[int, int]] = []
    cat = remote.RangeSource._cat

    def counted(
        self: remote.RangeSource, start: int, end: int, *args: Any
    ) -> tuple[int, bytes, bool]:
        fetches.append((start, end))
        return cat(self, start, end, *args)

    fs = MemoryFileSystem()
    fs.pipe("/iso-hints/a.iso", data)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(remote.RangeSource, "_cat", counted)
            with open_archive(
                fsspec.open("memory://iso-hints/a.iso"), config=config
            ) as reader:
                names = [m.name for m in reader.members()]
    finally:
        fs.rm("/iso-hints", recursive=True)
    return names, len(fetches)


def _scattered(directories: int, gap: int) -> tuple[bytes, int]:
    """:func:`_image` with the directories moved ``gap`` bytes apart, as a mastering
    tool that stores each one beside its files leaves them: depth first, a directory's
    Joliet copy right after its ISO 9660 one. Returns the number of such pairs too."""
    data = bytearray(_image(directories))

    def table(vd: int) -> tuple[int, int, int]:
        size = int.from_bytes(data[vd + 132 : vd + 136], "little")
        le = int.from_bytes(data[vd + 140 : vd + 144], "little") * 2048
        be = int.from_bytes(data[vd + 148 : vd + 152], "big") * 2048
        return size, le, be

    def tree(vd: int) -> list[int]:
        """The tree's directory blocks, depth first."""

        def below(block: int) -> list[int]:
            found = [block]
            for at in records(block):
                if data[at + 25] & 2 and data[at + 32] > 1:
                    found += below(int.from_bytes(data[at + 2 : at + 6], "little"))
            return found

        return below(int.from_bytes(data[vd + 158 : vd + 162], "little"))

    def records(block: int) -> list[int]:
        at = block * 2048
        length = int.from_bytes(data[at + 10 : at + 14], "little")
        found, end = [], at + length
        while at < end:
            if data[at] == 0:
                at = (at // 2048 + 1) * 2048
                continue
            found.append(at)
            at += data[at]
        return found

    vds = (16 * 2048, 17 * 2048)
    assert data[vds[1]] == 2  # Joliet
    pairs = list(zip(*(tree(vd) for vd in vds), strict=True))
    base = len(data) // 2048
    moved: dict[int, int] = {}
    at = base
    for pair in pairs:
        at += gap // 2048
        for block in pair:
            length = int.from_bytes(
                data[block * 2048 + 10 : block * 2048 + 14], "little"
            )
            moved[block] = at
            at += length // 2048

    def move(offset: int) -> None:
        block = moved[int.from_bytes(data[offset : offset + 4], "little")]
        data[offset : offset + 8] = block.to_bytes(4, "little") + block.to_bytes(
            4, "big"
        )

    for block in moved:
        for record in records(block):
            # ``.`` last, as ``records`` reads the directory's length from it.
            if data[record + 25] & 2:
                move(record + 2)
    for vd in vds:
        move(vd + 158)
        size, le, be = table(vd)
        for start, order in ((le, "little"), (be, "big")):
            entry = start
            while entry < start + size:
                old = int.from_bytes(data[entry + 2 : entry + 6], order)  # type: ignore[arg-type]
                data[entry + 2 : entry + 6] = moved[old].to_bytes(4, order)  # type: ignore[arg-type]
                entry += 8 + data[entry] + data[entry] % 2
        data[vd + 80 : vd + 88] = at.to_bytes(4, "little") + at.to_bytes(4, "big")
    out = bytearray(at * 2048)
    out[: len(data)] = data
    for block, new in moved.items():
        length = int.from_bytes(data[block * 2048 + 10 : block * 2048 + 14], "little")
        out[new * 2048 : new * 2048 + length] = data[
            block * 2048 : block * 2048 + length
        ]
        out[block * 2048 : block * 2048 + length] = bytes(length)
    return bytes(out), len(pairs)


# A pool of a few windows, so a small image costs what a disc larger than the real pool
# does: a window is gone by the time the walk comes back to its place.
_SMALL_POOL = remote.PlannerConstants(
    min_fetch=16 * 1024, max_fetch=2**20, pool_bytes=2**20
)


def _local(data: bytes) -> list[str]:
    with open_archive(io.BytesIO(data)) as reader:
        return [m.name for m in reader.members()]


@pytest.mark.parametrize("raw", [False, True], ids=["iso", "raw-sectors"])
def test_directories_together_are_one_request(raw: bool) -> None:
    data = _image(40)
    expected = _local(data)
    names, requests = _list_remote(to_raw(data) if raw else data)
    assert names == expected
    assert requests <= 6


@pytest.mark.parametrize("raw", [False, True], ids=["iso", "raw-sectors"])
def test_scattered_directories_cost_one_request_a_place(raw: bool) -> None:
    # The walk goes level by level through one tree and then the other: read in that
    # order, each of the places is fetched twice.
    data, places = _scattered(20, 64 * 1024)
    expected = _local(data)
    assert len(expected) == 20 * 7
    with remote.planner_constants(_SMALL_POOL):
        names, requests = _list_remote(
            to_raw(data) if raw else data, ArchiveyConfig(max_read_through=16 * 1024)
        )
    assert names == expected
    assert requests <= places + 6


def test_scattered_directories_within_the_read_through_gap_share_requests() -> None:
    data, places = _scattered(10, 192 * 1024)
    with remote.planner_constants(_SMALL_POOL):
        names, requests = _list_remote(data)
    assert names == _local(data)
    assert requests <= places // 2


def _reads(data: bytes, max_bytes: int = 2**20) -> tuple[iso9660.IsoVolume, list[int]]:
    """The volume read with read-ahead, and the offset of every read."""
    reads: list[int] = []

    def read_at(offset: int, n: int) -> bytes:
        reads.append(offset)
        return data[offset : offset + n]

    volume = iso9660.IsoVolume(
        read_at,
        len(data),
        archive_name=None,
        budget=None,
        read_ahead=iso9660.ReadAhead(lambda a, b: read_at, 2**20, max_bytes),
    )
    return volume, reads


def _idents(volume: iso9660.IsoVolume) -> list[tuple[bytes, int]]:
    found: list[tuple[bytes, int]] = []
    assert volume.joliet is not None
    queue = [volume.primary.root, volume.joliet.root]
    while queue:
        entry = queue.pop()
        found.append((entry.ident, entry.extent))
        queue += entry.children or []
    return found


def test_each_directory_is_read_once_in_disc_order() -> None:
    data, places = _scattered(10, 4096)
    _, reads = _reads(data)
    directories = reads[-places * 2 :]
    assert directories == sorted(set(directories))


def test_directories_past_the_byte_limit_are_left_to_the_walk() -> None:
    data, _ = _scattered(10, 4096)
    whole, reads = _reads(data)
    capped, more = _reads(data, max_bytes=5 * 2048)
    assert _idents(capped) == _idents(whole)
    assert len(more) == len(reads) + 1  # the one that did not fit is read again


@pytest.mark.parametrize("damage", ["cut", "past-the-image", "elsewhere"])
def test_a_wrong_path_table_changes_nothing_listed(damage: str) -> None:
    data = bytearray(_scattered(3, 4096)[0])
    expected = _idents(_reads(bytes(data))[0])
    for vd in (16 * 2048, 17 * 2048):
        table = int.from_bytes(data[vd + 140 : vd + 144], "little") * 2048
        if damage == "cut":
            data[table] = 255
        else:
            block = 2**31 if damage == "past-the-image" else 16
            data[table + 2 : table + 6] = block.to_bytes(4, "little")
    assert _idents(_reads(bytes(data))[0]) == expected
    names, _ = _list_remote(bytes(data))
    assert names == _local(bytes(data))


def test_a_path_table_that_lies_does_not_fetch_the_image() -> None:
    # The table names a block every 1 MiB of a long run of zeros, where there is no
    # directory: the pass stops at the first one, so the table alone fetches at most
    # one span.
    data = bytearray(_image(3))
    end = len(data) // 2048
    data += bytes(40 * 2**20)
    table = b"".join(
        bytes([1, 0]) + (end + i * 512).to_bytes(4, "little") + b"\x01\x00A\x00"
        for i in range(40)
    )
    at = len(data)
    data += table + bytes(-len(table) % 2048)
    size = len(table)
    for vd in (16 * 2048, 17 * 2048):
        data[vd + 132 : vd + 140] = size.to_bytes(4, "little") + size.to_bytes(4, "big")
        data[vd + 140 : vd + 144] = (at // 2048).to_bytes(4, "little")
    spans: list[int] = []

    def read_span(start: int, stop: int) -> Any:
        spans.append(stop - start)
        return lambda offset, n: bytes(data[offset : offset + n])

    volume = iso9660.IsoVolume(
        lambda offset, n: bytes(data[offset : offset + n]),
        len(data),
        archive_name=None,
        budget=None,
        read_ahead=iso9660.ReadAhead(read_span, 2**20, 2**24),
    )
    assert volume.primary.root.children
    assert len(spans) == 1
    names, _ = _list_remote(bytes(data))
    assert names == _local(bytes(data))


def test_a_path_table_naming_a_bad_raw_sector_is_no_error() -> None:
    # Reading ahead follows the path table to a sector the listing never reads, so
    # damage there is not the listing's to report.
    data = bytearray(_image(3) + bytes(4 * 2048))
    bad = len(data) // 2048 - 2
    table = int.from_bytes(data[16 * 2048 + 140 : 16 * 2048 + 144], "little") * 2048
    data[table + 2 : table + 6] = bad.to_bytes(4, "little")
    raw = bytearray(to_raw(bytes(data)))
    raw[bad * 2352 : bad * 2352 + 16] = b"\xaa" * 16
    names, _ = _list_remote(bytes(raw))
    assert names == _local(bytes(raw))


@pytest.mark.parametrize("remote_source", [True, False], ids=["remote", "local"])
def test_the_walk_reads_alone(
    remote_source: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``max_read_through=0`` fetches only the bytes each read needs, and a local source
    # takes no hints: neither reads the path tables.
    def refuse(*_: object) -> None:
        raise AssertionError("read ahead")

    monkeypatch.setattr(iso9660.IsoVolume, "_read_directories_ahead", refuse)
    data = _image(3)
    if remote_source:
        names, _ = _list_remote(data, ArchiveyConfig(max_read_through=0))
        assert names == _local(data)
    else:
        assert _local(data)


def test_clusters_split_at_long_gaps_and_at_the_longest_span() -> None:
    # Blocks 20, 21, 40 and 41: 38 KiB from 21 to 40.
    starts = [b * 2048 for b in (20, 21, 40, 41)]
    clusters = iso9660.directory_clusters
    assert clusters(starts, 2048, 16 * 1024) == [range(2), range(2, 4)]
    assert clusters(starts, 2048, 64 * 1024) == [range(4)]
    assert clusters([], 2048, 2**20) == []
    far = [i * 2**20 for i in range(10)]
    assert clusters(far, 2048, 2**20) == [range(8), range(8, 10)]
