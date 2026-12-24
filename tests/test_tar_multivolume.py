"""GNU tar multi-volume sets (``tar -M``) read as one archive
(``dev-docs/topics/volumes.md``).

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

from archivey import ArchiveyConfig, open_archive
from archivey.config import SalvageLimits
from archivey.exceptions import (
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.tar.multivolume import StitchedTar, stitch_volumes
from archivey.types import ArchiveFormat
from tests.tar_build import END, block, field, octal

FIXTURES = Path(__file__).parent / "fixtures" / "external" / "tar_multivolume_gnu"


def _volumes(name: str) -> list[Path]:
    return sorted(FIXTURES.glob(f"{name}-[0-9].tar"))


def _sparse(rnd: random.Random) -> bytes:
    """Three 512-byte chunks at 64 KiB steps, holes between: a sparse map that fits
    in the member's header, with no extension block."""
    data = bytearray(3 * 65536)
    for at in range(0, len(data), 65536):
        data[at : at + 512] = rnd.randbytes(512)
    return bytes(data)


def _expected() -> dict[str, dict[str, bytes]]:
    """What each fixture set holds, rebuilt the way the README says it was made."""
    rnd, later = random.Random(20261218), random.Random(20261222)
    in_name = random.Random(20261223)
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
    end_next = {"f1.bin": b"\x01" + rnd.randbytes(9727)}
    mid_gap = {
        "f1.bin": rnd.randbytes(19456),
        "f2.txt": b"after a volume of f1\n" * 30,
    }
    n120 = "n" * 120
    long_name_set = {"f1.bin": rnd.randbytes(9728), n120: b"long name\n" * 15}
    long_name_cut = {"f1.bin": rnd.randbytes(9216), n120: b"long name\n" * 15}
    dataless = {"a.bin": rnd.randbytes(9728), "z.txt": b"has data\n" * 20}
    sparse = bytearray(230000)
    sparse[0:5000] = rnd.randbytes(5000)
    sparse[200000:230000] = rnd.randbytes(30000)
    return {
        "basic": basic,
        "label": label,
        "boundary": boundary,
        "header-last": header_last,
        "end-split": end_split,
        "zero-end": zero_end,
        "end-next": end_next,
        "mid-gap": mid_gap,
        "long-name": long_name_set,
        "long-name-cut": long_name_cut,
        "dataless": dataless,
        "sparse": {"s.bin": bytes(sparse), "z.txt": b"after sparse\n" * 20},
        "links": {"a.bin": rnd.randbytes(9728)},
        "cut-chain": {
            "a.bin": rnd.randbytes(8704),
            "x" * 120: rnd.randbytes(1024),
            "y.bin": rnd.randbytes(7680),
            "z.bin": rnd.randbytes(3000),
        },
        "same-size": {
            "a.bin": rnd.randbytes(19456),
            "x.bin": rnd.randbytes(5120),
            "y.bin": rnd.randbytes(14336),
            "z.bin": rnd.randbytes(4608) + bytes(512),
        },
        "link-chain": {"a.bin": rnd.randbytes(9216)},
        "zero-data": {"z.bin": bytes(9728)},
        "link-chain-data": {
            "a.bin": rnd.randbytes(9216),
            "m" * 120: rnd.randbytes(3000),
        },
        "dir-long": {"a.bin": rnd.randbytes(9216), "e" * 120: rnd.randbytes(3000)},
        "sparse-boundary": {"a.bin": rnd.randbytes(9728), "s.bin": _sparse(rnd)},
        "sparse-after-dir": {"a.bin": rnd.randbytes(9728), "s.bin": _sparse(rnd)},
        "sparse-after-link": {"a.bin": rnd.randbytes(9216), "s.bin": _sparse(rnd)},
        "hole-after-dir": {
            "a.bin": rnd.randbytes(9728),
            "h.bin": bytes(200000),
            "s.bin": _sparse(rnd),
        },
        "sparse-named": {
            "a.bin": later.randbytes(9728),
            "s.bin": bytes(131072) + later.randbytes(5000),
        },
        "sparse-named-next": {
            "a.bin": later.randbytes(8192),
            "s" * 120: bytes(131072) + later.randbytes(9216),
            "z.txt": b"after sparse\n" * 20,
        },
        "named-in-long-name": {
            "a.bin": in_name.randbytes(500),
            "n" * 200 + "/end.bin": in_name.randbytes(1),
        },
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


_GNU = b"ustar  \x00"
_DIR = block(b"d/", typeflag=b"5", magic=_GNU)
_FIRST = block(b"a", size=512, magic=_GNU) + b"\x01" * 512


def _sparse_member(name: bytes) -> bytes:
    """A sparse file of 1,536 bytes: a hole of 1,024, then 512 stored."""

    def patch(h: bytearray) -> None:
        h[386:398] = octal(1024, 12)
        h[398:410] = octal(512, 12)
        h[483:495] = octal(1536, 12)

    header = block(name, size=512, typeflag=b"S", magic=_GNU, patch=patch)
    return header + b"\x07" * 512


def _continuation(name: bytes, *, size: int = 512, offset: int = 1024) -> bytes:
    patch = field(369, 381, octal(offset, 12))
    return block(name, size=size, typeflag=b"M", magic=_GNU, patch=patch)


def _set(*volumes: bytes) -> list[io.BytesIO]:
    return [io.BytesIO(volume) for volume in volumes]


@pytest.mark.parametrize("streaming", [False, True])
def test_volumes_that_open_among_members_with_no_data_before_a_sparse_one(
    streaming: bool,
) -> None:
    """Two volumes in a row open at a directory: the ``M`` header of each names the
    sparse member after them, with its logical size less its stored size as offset."""
    volumes = _set(
        _FIRST,
        _continuation(b"s") + _DIR,
        _continuation(b"s") + _DIR + _sparse_member(b"s") + END,
    )
    with open_archive(volumes, streaming=streaming) as archive:
        names = [member.name for member, _stream in archive.stream_members()]
    assert names == ["a", "d/", "d/", "s"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "second",
    [
        _continuation(b"other") + _DIR + _sparse_member(b"s"),
        _continuation(b"s", offset=512) + _DIR + _sparse_member(b"s"),
        _continuation(b"s", size=1024, offset=512) + _DIR + _sparse_member(b"s"),
        # The member it names comes after another one with data.
        _continuation(b"s") + _DIR + _FIRST + _sparse_member(b"s"),
        _continuation(b"s") + _DIR,
    ],
    ids=["name", "offset", "size", "later-member", "no-member"],
)
def test_a_continuation_before_another_member_than_it_names_is_refused(
    second: bytes, streaming: bool
) -> None:
    """The ``M`` header before a member with no data has a non-zero offset, so it names
    the next member with data, a sparse one. When that one is another, the volumes
    do not join, in each listing asked for."""
    volumes = _set(_FIRST, second + END)
    with open_archive(volumes, streaming=streaming) as archive:
        for _ in range(1 if streaming else 2):
            with pytest.raises(TruncatedError, match="part 2 continues a member at"):
                for _member in archive.stream_members():
                    pass


@pytest.mark.parametrize("named", [b"a", b"other"])
def test_only_the_member_named_before_opens_a_volume_with_no_continuation(
    named: bytes,
) -> None:
    """GNU tar names a member once, so its header may open the next volume bare. The
    header of any other member with data there is a gap."""
    volumes = _set(_FIRST, _continuation(named, offset=0) + _DIR, _FIRST + END)
    with open_archive(volumes) as archive:
        if named == b"a":
            assert [member.name for member in archive.members()] == ["a", "d/", "a"]
            return
        with pytest.raises(TruncatedError, match="starts with no continuation header"):
            archive.members()


def test_salvage_lists_the_members_after_a_sparse_one_lost_behind_a_join() -> None:
    """The sparse member that the second volume's ``M`` header names has a damaged
    header. The search goes on past it, and the member it finds next is not compared
    with that ``M`` header."""
    lost = bytearray(_sparse_member(b"s"))
    lost[:300] = b"\x99" * 300
    second = _continuation(b"s") + _DIR + bytes(lost) + _FIRST + END
    names = []
    with (
        pytest.raises(CorruptionError),
        open_archive(
            _set(_FIRST, second), config=ArchiveyConfig(salvage=SalvageLimits())
        ) as archive,
    ):
        for member in archive:
            names.append(member.name)
    assert names == ["a", "d/", "a"]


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


def _list(volumes: list[Path] | list[io.BytesIO]) -> list[str]:
    with open_archive(volumes) as archive:
        return [member.name for member in archive.members()]


def test_a_missing_middle_volume_is_named_as_missing() -> None:
    """The walk checks each volume join inside a member: ``basic-3`` continues
    ``big.bin`` at byte 17920, but without ``basic-2`` its bytes would follow byte
    9216 of it."""
    volumes = _volumes("basic")
    del volumes[1]
    match = "basic-3.tar continues a member at byte 17920, .* inside 'big.bin'"
    with pytest.raises(TruncatedError, match=match):
        _list(volumes)


def test_volumes_out_of_order_are_refused() -> None:
    first, second, third, fourth = _volumes("basic")
    with pytest.raises(TruncatedError, match="out of order"):
        _list([first, third, second, fourth])


def test_a_missing_volume_before_a_member_boundary_is_named_as_missing() -> None:
    """``mid-gap-3`` starts on a member boundary (an ``M`` header with offset 0, then
    ``f2.txt``'s own header), but ``mid-gap-1`` ends inside ``f1.bin``: the volume
    between them is missing. GNU tar 1.35 refuses this set too."""
    first, _second, third = _volumes("mid-gap")
    with pytest.raises(TruncatedError, match="mid-gap-3.tar continues a member at"):
        _list([first, third])


def test_a_missing_volume_inside_a_sparse_member_is_named_as_missing() -> None:
    """A sparse member's ``M`` offsets count its logical bytes, so the check compares
    offset plus size with its logical size."""
    volumes = _volumes("sparse")
    del volumes[2]
    with pytest.raises(TruncatedError, match="sparse-4.tar continues .* 's.bin'"):
        _list(volumes)


def test_a_missing_first_volume_is_found_before_the_rest_is_looked_at() -> None:
    first, second, third, fourth = _volumes("basic")
    with pytest.raises(TruncatedError, match="the volumes before it are missing"):
        open_archive([second, first, third, fourth])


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


def test_a_later_volume_that_continues_nothing_is_refused() -> None:
    """A volume that starts with a member's own header continues nothing, which GNU
    tar writes only after a volume that ends on a member boundary."""
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("other.txt"), io.BytesIO(b""))
    volumes = [io.BytesIO(p.read_bytes()) for p in _volumes("basic")]
    volumes[2] = io.BytesIO(plain.getvalue())
    with pytest.raises(TruncatedError, match="basic-4.tar|part 3"):
        _list(volumes)  # type: ignore[arg-type]


def test_a_later_volume_that_is_no_tar_is_refused() -> None:
    """A volume with no ``M`` header that starts inside a member's data continues
    nothing: GNU tar starts one so only among members with no data."""
    volumes = [io.BytesIO(p.read_bytes()) for p in _volumes("basic")]
    volumes[2] = io.BytesIO(b"\x01" * 10240)
    with pytest.raises(TruncatedError, match="inside 'big.bin'"):
        _list(volumes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "inside"), [("same-size", "x.bin"), ("cut-chain", "x" * 120)]
)
def test_an_offset_0_volume_inside_a_member_must_name_it(
    name: str, inside: str
) -> None:
    """Without the middle volume, the third one's ``M`` header (offset 0, ``z.bin``)
    falls at the start of ``x.bin``'s data (``same-size``, where ``z.bin`` is as long
    as ``x.bin``) or inside its long-name record (``cut-chain``). Offset and size
    cannot tell this from ``header-last``; the name can, as GNU tar checks it."""
    first, _second, third = _volumes(name)
    with pytest.raises(TruncatedError, match=f"inside '{inside}'"):
        _list([first, third])


def test_a_volume_that_starts_inside_a_links_long_name_is_read() -> None:
    """``link-chain-2`` starts with the name block of the link's ``L`` record, whose
    header ends ``link-chain-1``: GNU tar writes no ``M`` header among the headers of
    a member with no data."""
    assert _list(_volumes("link-chain")) == ["a.bin", "l" * 120]


def test_a_plain_tar_cut_by_split_is_still_byte_slices(tmp_path: Path) -> None:
    """Parts named as a cut file, with no ``M`` header or label, are read as the
    bytes they were cut from, whatever their cuts start with."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for member, content in EXPECTED["basic"].items():
            info = tarfile.TarInfo(member)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    raw = data.getvalue()
    for number, at in enumerate(range(0, len(raw), 7000), start=1):
        (tmp_path / f"x.tar.part{number}").write_bytes(raw[at : at + 7000])
    with open_archive(tmp_path / "x.tar.part1") as archive:
        files = {m.name: archive.read(m) for m in archive.members() if m.is_file}
    assert files == EXPECTED["basic"]


def test_zero_data_at_the_start_of_a_split_part_is_not_an_end_marker(
    tmp_path: Path,
) -> None:
    """A plain TAR cut by ``split`` into 1 KiB parts: the second and third parts start
    inside a member's zero bytes. With no ``M`` header or label anywhere, the parts
    are the bytes of one file, whatever their cuts start with."""
    content = b"\x01" * 512 + bytes(3584)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo("z.bin")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    raw = data.getvalue()
    parts = []
    for number, at in enumerate(range(0, len(raw), 1024), start=1):
        part = tmp_path / f"x.tar.part{number}"
        part.write_bytes(raw[at : at + 1024])
        parts.append(part)
    assert len(parts) > 3
    for source in (parts[0], parts):
        with open_archive(source) as archive:
            files = {m.name: archive.read(m) for m in archive.members() if m.is_file}
        assert files == {"z.bin": content}


def test_a_volume_that_starts_with_a_member_after_a_boundary_is_read() -> None:
    """GNU tar writes no ``M`` header among the headers of a member with no data:
    ``links-2`` starts with a symbolic link's own header."""
    with open_archive(_volumes("links")) as archive:
        names = [member.name for member in archive.members()]
    assert names == ["a.bin", "l1", "l2"]


@pytest.mark.parametrize("name", ["link-chain-data", "dir-long"])
def test_a_volume_with_no_continuation_before_a_member_with_data_is_read(
    name: str,
) -> None:
    """GNU tar writes no ``M`` header until it has started a member with data:
    ``link-chain-data-2`` opens inside a link's long name and ``dir-long-2`` with the
    long-name record of a member with data, after a directory, and both hold a member
    with data after it."""
    files = _files(_volumes(name))
    assert files == EXPECTED[name]
    assert any(len(path) == 120 for path in files)


def _refused_when_listed(parts: list[io.BytesIO] | list[Path]) -> None:
    """The list is refused as not one archive's volumes, at open or, where the
    first volume ends in zero blocks, when the files are listed."""
    with (
        pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"),
        open_archive(parts) as archive,  # type: ignore[arg-type]
    ):
        archive.members()


def test_a_list_of_whole_tar_archives_is_still_refused() -> None:
    """Two complete archives are not volumes of one: the second does not start with
    a continuation header."""
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("one.txt"), io.BytesIO(b""))
    parts = [io.BytesIO(whole.getvalue()) for _ in range(2)]
    _refused_when_listed(parts)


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

    def stitched(name: str) -> StitchedTar | None:
        data = b"".join(path.read_bytes() for path in _volumes(name))
        sizes = [path.stat().st_size for path in _volumes(name)]
        starts = [sum(sizes[:index]) for index in range(len(sizes))]

        def read_at(offset: int, n: int) -> bytes:
            return data[offset : offset + n]

        names = [path.name for path in _volumes(name)]
        return stitch_volumes(read_at, list(zip(starts, sizes, strict=True)), names)

    def skips(name: str) -> tuple[int, ...]:
        found = stitched(name)
        assert found is not None
        return found.skips

    assert skips("basic") == (0, 512, 512, 512)
    assert skips("label") == (0, 1024)
    assert skips("boundary") == (0, 512)
    assert skips("end-split") == (0, 0)
    boundary = stitched("boundary")
    assert boundary is not None
    # Where each later volume's kept bytes start, and the M header's offset and size.
    assert [join[:3] for join in boundary.joins] == [(10240, 0, 800)]
    end_split = stitched("end-split")
    assert end_split is not None
    # The last volume holds only the end-of-archive marker: it continues nothing.
    assert [join[:3] for join in end_split.joins] == [(10240, None, None)]


def test_a_joined_file_drops_the_skipped_bytes_of_each_volume() -> None:
    from archivey.internal.volumes import ConcatenatedFile

    parts = [io.BytesIO(b"HHabc"), io.BytesIO(b"HHHdef"), io.BytesIO(b"gh")]
    stitched = StitchedTar(skips=(2, 3, 0), joins=(), names=("1", "2", "3"))
    joined = ConcatenatedFile(parts, stitched_tar=stitched)  # type: ignore[arg-type]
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


def _relabelled(volume: Path, number: int) -> io.BytesIO:
    data = bytearray(volume.read_bytes())
    name = data[0:100].rstrip(b"\0")
    data[0:100] = name[:-1].ljust(99, b"\0") + b"\0"
    data[0 : len(name)] = name[:-1] + str(number).encode()
    data[148:156] = b"        "
    data[148:156] = b"%06o\0 " % sum(data[:512])
    return io.BytesIO(bytes(data))


def test_a_labelled_volume_out_of_place_is_refused() -> None:
    """``-V`` labels number the volumes, which catches what offsets cannot."""
    first, second = _volumes("label")
    third = _relabelled(second, 3)
    with pytest.raises(TruncatedError, match="labelled volume 3, but it is volume 2"):
        open_archive([io.BytesIO(first.read_bytes()), third])


def test_a_labelled_whole_archive_after_another_is_not_a_set() -> None:
    """A ``V`` label opens a later volume, but only an ``M`` header after it makes
    the volume a continuation: a whole labelled archive is not one."""
    labelled = io.BytesIO()
    with tarfile.open(fileobj=labelled, mode="w", format=tarfile.GNU_FORMAT) as tar:
        label = tarfile.TarInfo("other Volume 2")
        label.type = b"V"
        tar.addfile(label)
        tar.addfile(tarfile.TarInfo("b.txt"), io.BytesIO(b""))
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("a.txt"), io.BytesIO(b""))
    parts = [io.BytesIO(whole.getvalue()), io.BytesIO(labelled.getvalue())]
    _refused_when_listed(parts)


def test_a_whole_archive_and_an_empty_one_are_not_a_set() -> None:
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("a.txt"), io.BytesIO(b""))
    empty = io.BytesIO(bytes(10240))
    _refused_when_listed([io.BytesIO(whole.getvalue()), empty])


def test_a_missing_volume_ending_inside_a_nested_tar_is_refused() -> None:
    """``t.tar`` holds a TAR, and ``nested-3`` continues it at byte 9216, where an
    inner header sits. Without ``nested-2``, that header follows ``a.bin``, which
    ends ``nested-1``: the walk would list the inner files as the outer archive's.
    The ``M`` offset says bytes of a member came before, so the boundary is refused."""
    first, _second, third = _volumes("nested")
    with pytest.raises(TruncatedError, match="nested-3.tar continues a member at byte"):
        _list([first, third])


def test_a_split_tar_under_other_names_is_not_a_set(tmp_path: Path) -> None:
    """A plain TAR cut by ``split`` into ``part_aa`` … has no ``M`` header and no
    label: the list is refused as any list that is not one archive's volumes, not
    as a GNU set with a volume missing."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo("big")
        info.size = 30000
        tar.addfile(info, io.BytesIO(bytes(range(256)) * 118))
    raw = data.getvalue()
    parts = []
    for index, at in enumerate(range(0, len(raw), 7000)):
        part = tmp_path / f"part_a{chr(ord('a') + index)}"
        part.write_bytes(raw[at : at + 7000])
        parts.append(part)
    with pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"):
        _list(parts)


def _split_list_without_second_part(
    tmp_path: Path, inner_size: int, *, count: int = 20, long_names: bool = False
) -> list[Path]:
    """A plain TAR holding ``a.bin`` (ending exactly at byte 10 240) and then
    ``t.tar``, a TAR of ``count`` files of ``inner_size`` bytes (named with 120
    characters under ``long_names``), cut every 10 240 bytes; the list leaves out
    the second part."""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for number in range(count):
            info = tarfile.TarInfo(
                f"inner{number:02d}".ljust(120, "x")
                if long_names
                else f"inner{number:02d}"
            )
            info.size = inner_size
            tar.addfile(info, io.BytesIO(b"i" * inner_size))
    outer = io.BytesIO()
    with tarfile.open(fileobj=outer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo("a.bin")
        info.size = 9728
        tar.addfile(info, io.BytesIO(b"a" * 9728))
        info = tarfile.TarInfo("t.tar")
        info.size = len(inner.getvalue())
        tar.addfile(info, io.BytesIO(inner.getvalue()))
    raw = outer.getvalue()
    parts = []
    for index, at in enumerate(range(0, len(raw), 10240)):
        part = tmp_path / f"part_a{chr(ord('a') + index)}"
        part.write_bytes(raw[at : at + 10240])
        parts.append(part)
    del parts[1]
    return parts


def test_a_volume_with_no_continuation_at_a_header_with_data_is_refused(
    tmp_path: Path,
) -> None:
    """The third part starts with an inner header of ``t.tar``, on a boundary after
    ``a.bin``, with no ``M`` header. GNU tar writes one where a volume opens at the
    header of a member with data, so this is a gap."""
    with pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"):
        _list(_split_list_without_second_part(tmp_path, 512))


def test_a_gap_ending_inside_a_tar_in_the_tar_at_a_long_name_is_not_seen(
    tmp_path: Path,
) -> None:
    """The documented gap: the third part starts at the ``L`` record of the second
    member of ``t.tar``, inside ``t.tar``'s data. With no ``M`` header, those bytes read
    as the long-name record before a member with data, where GNU tar may write no ``M``
    header (``dir-long``), so the walk lists that inner member as the outer
    archive's."""
    with open_archive(
        _split_list_without_second_part(tmp_path, 8192, count=2, long_names=True)
    ) as archive:
        listed = [(member.name, member.size) for member in archive.members()]
    assert listed == [("a.bin", 9728), ("inner01".ljust(120, "x"), 8192)]


def test_a_gap_followed_only_by_empty_files_is_refused_when_parts_are_left(
    tmp_path: Path,
) -> None:
    """When only members with no data follow the gap, the walk reads the bytes as a
    GNU set ending with such members; here it meets the inner TAR's end marker with
    parts still after it, and a part the walk never reaches belongs to no archive
    it read (S81-PARTS-2)."""
    with pytest.raises(UnsupportedFeatureError):
        _list(_split_list_without_second_part(tmp_path, 0))


def test_a_foreign_tar_after_a_gnu_volume_is_refused() -> None:
    """``zero-end-2`` (an ``M`` header) ends on a member boundary; a plain TAR put in
    place of ``zero-end-3`` starts with a member's own header, and that member has
    data, where GNU tar would have written an ``M`` header."""
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w", format=tarfile.GNU_FORMAT) as tar:
        info = tarfile.TarInfo("z.bin")
        info.size = 4000
        tar.addfile(info, io.BytesIO(b"z" * 4000))
    first, second, _third = _volumes("zero-end")
    volumes = [io.BytesIO(first.read_bytes()), io.BytesIO(second.read_bytes())]
    volumes.append(io.BytesIO(plain.getvalue()))
    with pytest.raises(
        TruncatedError,
        match="part 3 starts with no continuation header, at the header of 'z.bin', "
        "which has data",
    ):
        _list(volumes)  # type: ignore[arg-type]


def test_a_marked_set_with_an_end_only_volume_in_the_middle_is_refused() -> None:
    """A volume of only zero blocks ends a GNU set, so one in the middle of a set
    that has ``M`` headers means the volumes are out of order."""
    first, second, third = _volumes("zero-end")
    end_only = _volumes("end-split")[1]
    with pytest.raises(TruncatedError, match="holds only the end of the archive, but"):
        open_archive([first, end_only, second, third])


def test_an_unmarked_list_with_zeros_starting_a_middle_part_is_not_a_set(
    tmp_path: Path,
) -> None:
    """With no ``M`` header or label, a part starting with zero blocks before the
    last is refused as any list that is not one archive's volumes."""
    first, second = _volumes("zero-data")
    parts = []
    for number, volume in enumerate((first, second, second), start=1):
        part = tmp_path / f"p{number}"
        part.write_bytes(volume.read_bytes())
        parts.append(part)
    _refused_when_listed(parts)


class _CountingBytes(io.BytesIO):
    """Counts the bytes read from it."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        data = super().read(size)
        self.bytes_read += len(data)
        return data

    def readinto(self, buffer) -> int:  # type: ignore[no-untyped-def,override]
        count = super().readinto(buffer)
        self.bytes_read += count
        return count


def test_a_first_volume_ending_in_zero_data_is_not_walked_at_open() -> None:
    """A first volume that ends in zero blocks, with no ``M`` header on the next,
    is only told from a whole archive by its headers. Opening reads a bounded
    prefix, not the 2,000 headers; the TAR reader's walk tells the two apart when
    the files are listed."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for number in range(2000):
            tar.addfile(tarfile.TarInfo(f"e{number:04d}"), io.BytesIO(b""))
        info = tarfile.TarInfo("z.bin")
        info.size = 1024
        tar.addfile(info, io.BytesIO(bytes(1024)))
    first = _CountingBytes(data.getvalue()[: 2001 * 512 + 1024])
    second = io.BytesIO(bytes(10240))
    with open_archive([first, second]) as archive:
        assert first.bytes_read <= 64 * 1024
        names = [member.name for member in archive.members()]
    assert names[-1] == "z.bin"
    assert len(names) == 2001


def test_a_long_whole_archive_before_zeros_is_refused_when_listed() -> None:
    """Past the headers read at open, the TAR reader's walk finds the first
    volume's own end-of-archive marker: the list is two archives, not a set."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for number in range(100):
            tar.addfile(tarfile.TarInfo(f"e{number:03d}"), io.BytesIO(b""))
    _refused_when_listed([io.BytesIO(data.getvalue()), io.BytesIO(bytes(10240))])
