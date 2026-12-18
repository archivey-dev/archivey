"""GNU tar multi-volume sets (``tar -M``) read as one archive (``archive-reading``
§volumes).

The sets in ``tests/fixtures/external/tar_multivolume_gnu/`` were written by GNU tar
1.35 (its README gives the command). Every volume after the first opens with an ``M``
continuation header, after a ``V`` label when ``-V`` was given. Dropping those headers
gives back the archive GNU tar wrote, which is read as one TAR.
"""

from __future__ import annotations

import io
import random
import shutil
import tarfile
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.exceptions import (
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.tar.multivolume import stitch_skips
from archivey.types import ArchiveFormat

FIXTURES = Path(__file__).parent / "fixtures" / "external" / "tar_multivolume_gnu"


def _volumes(name: str) -> list[Path]:
    return sorted(FIXTURES.glob(f"{name}-*.tar"))


def _expected() -> dict[str, dict[str, bytes]]:
    """What each fixture set holds, rebuilt the way the README says it was made."""
    rnd = random.Random(20261218)
    long_name = "d/" + "long-name-" * 12 + "end.bin"
    basic = {
        "a.txt": b"first member\n" * 60,
        "big.bin": rnd.randbytes(25000),
        long_name: rnd.randbytes(6000),
        "z.txt": b"last member\n" * 40,
    }
    label = {"a.txt": b"labelled\n" * 100, "b.bin": rnd.randbytes(12000)}
    boundary = {
        "f1.bin": rnd.randbytes(9728),
        "f2.txt": b"starts a volume\n" * 50,
    }
    header_last = {
        "f1.bin": rnd.randbytes(9216),
        "f2.txt": b"header on the volume before\n" * 50,
    }
    end_split = {"f1.bin": rnd.randbytes(9216)}
    zero_end_f2 = rnd.randbytes(7168) + bytes(2048)
    zero_end = {
        "f1.bin": rnd.randbytes(9728),
        "f2.bin": zero_end_f2,
        "f3.txt": b"after a boundary\n" * 35,
    }
    return {
        "basic": basic,
        "label": label,
        "boundary": boundary,
        "header-last": header_last,
        "end-split": end_split,
        "zero-end": zero_end,
        "end-next": {"f1.bin": b"\x01" + rnd.randbytes(9727)},
    }


EXPECTED = _expected()


def _files(source: object) -> dict[str, bytes]:
    with open_archive(source) as archive:  # type: ignore[arg-type]
        assert archive.format is ArchiveFormat.TAR
        assert archive.info.is_multivolume is True
        return {
            member.name: archive.read(member)
            for member in archive.members()
            if member.is_file
        }


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_a_gnu_set_reads_as_the_archive_gnu_tar_wrote(name: str) -> None:
    assert _files(_volumes(name)) == EXPECTED[name]


def test_a_set_of_streams_reads_the_same() -> None:
    streams = [io.BytesIO(path.read_bytes()) for path in _volumes("basic")]
    assert _files(streams) == EXPECTED["basic"]


def test_the_volume_label_lists_as_gnu_tar_lists_it() -> None:
    """The first volume's ``V`` label is a member of the archive, as in a single
    labelled TAR; the later volumes' labels are not."""
    with open_archive(_volumes("label")) as archive:
        names = [member.name for member in archive.members()]
    assert names == ["fixture Volume 1", "a.txt", "b.bin"]


def test_volumes_named_as_split_parts_are_found_and_stitched(tmp_path: Path) -> None:
    """``tar -M -f x.tar.part1 -f x.tar.part2 …``: the parts are found beside the
    first and read under the set's name."""
    for number, path in enumerate(_volumes("basic"), start=1):
        shutil.copy(path, tmp_path / f"x.tar.part{number}")
    with open_archive(tmp_path / "x.tar.part1") as archive:
        assert archive.info.is_multivolume is True
        files = {m.name: archive.read(m) for m in archive.members() if m.is_file}
    assert files == EXPECTED["basic"]


def test_a_missing_middle_volume_is_named_as_missing() -> None:
    volumes = _volumes("basic")
    del volumes[1]
    with pytest.raises(TruncatedError, match="basic-3.tar continues 'big.bin'"):
        open_archive(volumes)


def test_volumes_out_of_order_are_refused() -> None:
    first, second, third, fourth = _volumes("basic")
    with pytest.raises(TruncatedError, match="out of order"):
        open_archive([first, third, second, fourth])


def test_a_missing_first_volume_is_named_as_missing() -> None:
    with pytest.raises(TruncatedError, match="the volumes before it are missing"):
        open_archive(_volumes("basic")[1:])


def test_a_missing_first_volume_behind_a_label_is_named_as_missing() -> None:
    second = _volumes("label")[1]
    with pytest.raises(TruncatedError, match="the volumes before it are missing"):
        open_archive([second, second])


def test_a_missing_last_volume_is_named_as_missing() -> None:
    """The set ends where GNU tar would ask for the next volume: the last one given
    has no end-of-archive marker."""
    with pytest.raises(TruncatedError, match="the volumes after it are missing"):
        open_archive(_volumes("basic")[:3])


def test_a_later_volume_that_continues_nothing_is_corrupt() -> None:
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("other.txt"), io.BytesIO(b""))
    volumes: list[object] = [io.BytesIO(p.read_bytes()) for p in _volumes("basic")]
    volumes[2] = io.BytesIO(plain.getvalue())
    with pytest.raises(CorruptionError, match="does not start with a continuation"):
        open_archive(volumes)  # type: ignore[arg-type]


def test_a_list_of_whole_tar_archives_is_still_refused() -> None:
    """Two complete archives are not volumes of one: the second does not start with
    a continuation header."""
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("one.txt"), io.BytesIO(b""))
    parts = [io.BytesIO(whole.getvalue()) for _ in range(2)]
    with pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"):
        open_archive(parts)


def test_a_posix_format_set_is_refused_by_name() -> None:
    """GNU tar's POSIX format continues a volume with ``GNU.volume.*`` records in a
    ``g`` header, not an ``M`` header."""
    first = io.BytesIO()
    with tarfile.open(fileobj=first, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("big.bin")
        info.size = 2048
        tar.addfile(info, io.BytesIO(bytes(2048)))
    second = io.BytesIO()
    records = {
        "GNU.volume.filename": "big.bin",
        "GNU.volume.size": "1024",
        "GNU.volume.offset": "1024",
    }
    with tarfile.open(
        fileobj=second, mode="w", format=tarfile.PAX_FORMAT, pax_headers=records
    ) as tar:
        info = tarfile.TarInfo("GNUFileParts/big.bin.2")
        info.size = 1024
        tar.addfile(info, io.BytesIO(bytes(1024)))
    first.seek(0)
    second.seek(0)
    with pytest.raises(UnsupportedFeatureError, match="POSIX format"):
        open_archive([first, second])


def test_the_skips_are_the_continuation_headers() -> None:
    """One block per ``M`` header, plus one per ``V`` label before it; nothing for a
    volume that holds only the end-of-archive marker."""

    def skips(name: str) -> list[int] | None:
        data = b"".join(path.read_bytes() for path in _volumes(name))
        sizes = [path.stat().st_size for path in _volumes(name)]
        starts = [sum(sizes[:index]) for index in range(len(sizes))]

        def read_at(offset: int, n: int) -> bytes:
            return data[offset : offset + n]

        names = [path.name for path in _volumes(name)]
        return stitch_skips(read_at, list(zip(starts, sizes, strict=True)), names)

    assert skips("basic") == [0, 512, 512, 512]
    assert skips("label") == [0, 1024]
    assert skips("boundary") == [0, 512]
    assert skips("end-split") == [0, 0]


def test_a_joined_file_drops_the_skipped_bytes_of_each_volume() -> None:
    from archivey.internal.volumes import ConcatenatedFile

    parts = [io.BytesIO(b"HHabc"), io.BytesIO(b"HHHdef"), io.BytesIO(b"gh")]
    joined = ConcatenatedFile(parts, skips=[2, 3, 0])  # type: ignore[arg-type]
    assert joined.size == 8
    assert joined.volume_ranges == [(0, 3), (3, 3), (6, 2)]
    assert joined.read() == b"abcdefgh"
    joined.seek(4)
    assert joined.read(3) == b"efg"
    assert joined.nearest_resume_offset(4) == 4


def _corrupt_continuation_offset(volume: Path) -> io.BytesIO:
    block = bytearray(volume.read_bytes())
    block[369:381] = b"zzzzzzzzzzz\0"
    block[148:156] = b"        "
    block[148:156] = b"%06o\0 " % sum(block[:512])
    return io.BytesIO(bytes(block))


def test_a_continuation_offset_that_is_not_a_number_is_corrupt() -> None:
    volumes: list[object] = [io.BytesIO(p.read_bytes()) for p in _volumes("basic")]
    volumes[1] = _corrupt_continuation_offset(_volumes("basic")[1])
    with pytest.raises(CorruptionError, match="offset field is not a number"):
        open_archive(volumes)  # type: ignore[arg-type]
    with pytest.raises(CorruptionError, match="offset field is not a number"):
        open_archive([volumes[1], volumes[2]])  # type: ignore[list-item]


def test_a_set_cut_on_a_member_boundary_after_zero_data_is_refused() -> None:
    """``zero-end-2`` ends where ``f2.bin`` ends, on zero bytes, so its tail looks like
    the end-of-archive marker. The walk finds no marker after the last member, where
    GNU tar asks for volume 3."""
    with (
        open_archive(_volumes("zero-end")[:2]) as archive,
        pytest.raises(TruncatedError, match="zero-end-2.tar ends without"),
    ):
        archive.members()


def test_a_missing_volume_that_started_on_a_member_boundary_is_not_seen() -> None:
    """Pinned limit: ``zero-end-2`` starts on a member boundary, so without it
    ``zero-end-3``'s ``M`` header (offset 0) continues nothing the bytes before can
    check, and ``f2.bin`` is not listed. GNU tar 1.35 lists the same two files."""
    first, _second, third = _volumes("zero-end")
    with open_archive([first, third]) as archive:
        assert [m.name for m in archive.members()] == ["f1.bin", "f3.txt"]


def test_a_labelled_volume_out_of_place_is_refused() -> None:
    """``-V`` labels number the volumes, which catches what offsets cannot."""
    first = _volumes("label")[0]
    with pytest.raises(TruncatedError, match="labelled volume 1, but it is volume 2"):
        open_archive([first, first])


def test_a_whole_archive_and_an_empty_one_are_not_a_set() -> None:
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("a.txt"), io.BytesIO(b""))
    empty = io.BytesIO(bytes(10240))
    with pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"):
        open_archive([io.BytesIO(whole.getvalue()), empty])
