"""Files cut into ``name.EXT.partN`` byte slices (``dev-docs/topics/volumes.md``).

``split -b … --numeric-suffixes=1 x.tar.gz x.tar.gz.part`` cuts one file into
``x.tar.gz.part01`` … with no regard for its format, and download sites publish large
archives that way. The parts join back into the file that was cut, which is then read
as whatever it is, under its own name (``x.tar.gz``).
"""

from __future__ import annotations

import gzip
import io
import shutil
import subprocess
import tarfile
import zipfile
import zlib
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig
from archivey.exceptions import (
    ArchiveyUsageError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.volumes import (
    _SPLIT_PART_RE,
    discover_volume_siblings,
    join_volumes,
)
from archivey.types import ArchiveFormat
from tests.conftest import requires_binary
from tests.pe_build import pe_file

MEMBERS = {f"dir/m{i}.txt": f"member {i}\n".encode() * (300 + 97 * i) for i in range(8)}


def _tar_gz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for name, data in MEMBERS.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _cut(
    directory: Path, base: str, data: bytes, count: int, width: int = 2
) -> list[Path]:
    """Cut ``data`` into ``count`` slices named ``base.part01`` …, as ``split`` does."""
    directory.mkdir(parents=True, exist_ok=True)
    step = -(-len(data) // count)
    paths = []
    for index, start in enumerate(range(0, len(data), step), 1):
        path = directory / f"{base}.part{index:0{width}d}"
        path.write_bytes(data[start : start + step])
        paths.append(path)
    assert len(paths) == count
    return paths


def _contents(source: object, **kwargs: object) -> dict[str, bytes]:
    with open_archive(source, **kwargs) as reader:  # type: ignore[arg-type]
        return {m.name: reader.read(m) for m in reader.members() if m.is_file}


@pytest.mark.parametrize("anchor", [0, 2, -1], ids=["first", "middle", "last"])
def test_a_split_tar_gz_opens_from_any_part(tmp_path: Path, anchor: int) -> None:
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 5)
    with open_archive(parts[anchor]) as reader:
        assert reader.format == ArchiveFormat.TAR_GZ
        assert reader.info.is_multivolume is True
        assert {m.name: reader.read(m) for m in reader.members() if m.is_file} == (
            MEMBERS
        )


def test_a_split_tar_gz_opens_as_a_list(tmp_path: Path) -> None:
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 4)
    assert _contents(parts) == MEMBERS
    assert _contents([str(part) for part in parts]) == MEMBERS


def _gnu_split() -> bool:
    """Whether ``split`` is GNU's: BSD ``split`` (macOS) has no ``--numeric-suffixes``."""
    if shutil.which("split") is None:
        return False
    done = subprocess.run(
        ["split", "--version"], capture_output=True, text=True, check=False
    )
    return done.returncode == 0 and "GNU" in done.stdout


@pytest.mark.skipif(not _gnu_split(), reason="needs GNU split")
def test_a_set_cut_by_gnu_split_opens(tmp_path: Path) -> None:
    """The shape of a real published set: GNU ``split`` with numeric suffixes from 1."""
    whole = tmp_path / "lean.tar.gz"
    whole.write_bytes(_tar_gz())
    size = whole.stat().st_size
    subprocess.run(
        [
            "split",
            "-b",
            str(size // 3 + 1),
            "-d",
            "--numeric-suffixes=1",
            whole.name,
            f"{whole.name}.part",
        ],
        cwd=tmp_path,
        check=True,
    )
    whole.unlink()
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "lean.tar.gz.part01",
        "lean.tar.gz.part02",
        "lean.tar.gz.part03",
    ]
    assert _contents(tmp_path / "lean.tar.gz.part02") == MEMBERS


@requires_binary("split")
@pytest.mark.parametrize("anchor", ["part00", "part02"])
def test_a_set_gnu_split_numbers_from_zero_opens(tmp_path: Path, anchor: str) -> None:
    """``split -d`` without ``--numeric-suffixes=1`` numbers the parts from ``00``."""
    whole = tmp_path / "lean.tar.gz"
    whole.write_bytes(_tar_gz())
    size = whole.stat().st_size
    subprocess.run(
        ["split", "-b", str(size // 3 + 1), "-d", whole.name, f"{whole.name}.part"],
        cwd=tmp_path,
        check=True,
    )
    whole.unlink()
    parts = sorted(tmp_path.iterdir())
    assert [p.name for p in parts] == [
        "lean.tar.gz.part00",
        "lean.tar.gz.part01",
        "lean.tar.gz.part02",
    ]
    assert _contents(tmp_path / f"lean.tar.gz.{anchor}") == MEMBERS
    assert _contents(parts) == MEMBERS


def test_a_set_numbered_from_zero_with_a_gap_names_it(tmp_path: Path) -> None:
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 4)
    renamed = []
    for number, part in enumerate(parts):
        target = part.with_name(f"lean.tar.gz.part{number:02d}")
        part.rename(target)
        renamed.append(target)
    with pytest.raises(TruncatedError, match="missing part 1$"):
        open_archive([renamed[0], *renamed[2:]])


def test_a_whole_archive_named_as_a_first_part_reads(tmp_path: Path) -> None:
    """A lone first part is read as the start of the file that was cut; a whole
    archive under such a name reads with no error, as ``.part00`` or ``.part1``."""
    for name in ("x.tar.gz.part00", "y.tar.gz.part1"):
        (tmp_path / name).write_bytes(_tar_gz())
        assert _contents(tmp_path / name) == MEMBERS


def test_discovery_orders_parts_numerically_and_keeps_one_width(
    tmp_path: Path,
) -> None:
    for name in ("x.tar.part1", "x.tar.part2", "x.tar.part10", "x.tar.part02"):
        (tmp_path / name).write_bytes(b"")
    for number in range(3, 10):
        (tmp_path / f"x.tar.part{number}").write_bytes(b"")
    found = discover_volume_siblings(tmp_path / "x.tar.part1")
    assert found is not None
    assert [p.name for p in found] == [f"x.tar.part{n}" for n in range(1, 11)]


def test_split_parts_are_matched_case_insensitively(tmp_path: Path) -> None:
    _cut(tmp_path, "LEAN.TAR.GZ", _tar_gz(), 3)
    (tmp_path / "LEAN.TAR.GZ.part02").rename(tmp_path / "lean.tar.gz.PART02")
    assert _contents(tmp_path / "LEAN.TAR.GZ.part01") == MEMBERS


def test_a_split_single_file_member_is_named_after_the_cut_file(tmp_path: Path) -> None:
    """The set is read as ``notes.txt.gz``, so the member is ``notes.txt``."""
    data = b"some notes\n" * 5000
    compressed = gzip.compress(data, mtime=0)
    parts = _cut(tmp_path, "notes.txt.gz", compressed, 3)
    with open_archive(parts[0]) as reader:
        assert reader.format == ArchiveFormat.GZ
        assert reader.info.is_multivolume is True
        (member,) = reader.members()
        assert member.name == "notes.txt"
        assert reader.read(member) == data


def test_a_split_zip_opens(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in MEMBERS.items():
            zf.writestr(name, data)
    parts = _cut(tmp_path, "bundle.zip", buf.getvalue(), 3)
    with open_archive(parts[1]) as reader:
        assert reader.format == ArchiveFormat.ZIP
        assert reader.info.extra["zip.volume_count"] == 3
        assert {m.name: reader.read(m) for m in reader.members() if m.is_file} == (
            MEMBERS
        )


def test_the_extension_names_a_format_with_no_magic(tmp_path: Path) -> None:
    """A raw zlib stream has no magic: only the cut file's name (``.zz``) says what
    it is, so the set must be read under that name, not ``.part01``."""
    data = b"zlib payload\n" * 4000
    parts = _cut(tmp_path, "blob.zz", zlib.compress(data), 2)
    with open_archive(parts[0]) as reader:
        assert reader.format == ArchiveFormat.ZLIB
        (member,) = reader.members()
        assert reader.read(member) == data


@pytest.mark.parametrize(
    ("present", "named", "missing"),
    [
        ([3], 3, ["lean.tar.gz.part01", "lean.tar.gz.part02", "lean.tar.gz.part04"]),
    ],
    ids=["later"],
)
def test_a_lone_part_names_the_missing_parts(
    tmp_path: Path, present: list[int], named: int, missing: list[str]
) -> None:
    parts = _cut(tmp_path / "all", "lean.tar.gz", _tar_gz(), 4)
    alone = tmp_path / "alone"
    alone.mkdir()
    for number in present:
        shutil.copy(parts[number - 1], alone)
    with pytest.raises(TruncatedError, match="Incomplete multi-volume set") as caught:
        open_archive(alone / f"lean.tar.gz.part{named:02d}")
    message = str(caught.value)
    assert f"found part {named} only" in message
    for name in missing:
        assert name in message


def test_a_lone_part_with_format_named_is_read_alone(tmp_path: Path) -> None:
    """An explicit format is honoured, as for a numbered part of another format:
    the one file is read as that format, here a whole archive under a part's name."""
    path = tmp_path / "whole.tar.gz.part1"
    path.write_bytes(_tar_gz())
    assert _contents(path, format=ArchiveFormat.TAR_GZ) == MEMBERS


def test_a_lone_part_without_discovery_is_read_alone(tmp_path: Path) -> None:
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 3)
    with pytest.raises(TruncatedError) as caught:
        _contents(parts[0], config=ArchiveyConfig(discover_volumes=False))
    assert "Incomplete multi-volume set" not in str(caught.value)


def test_a_set_with_a_gap_is_refused(tmp_path: Path) -> None:
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 3)
    parts[1].unlink()
    with pytest.raises(TruncatedError, match="missing part 2"):
        open_archive(parts[0])
    with pytest.raises(TruncatedError, match="missing part 2"):
        join_volumes([parts[0], parts[2]])


def test_a_list_mixing_two_sets_is_refused(tmp_path: Path) -> None:
    alpha = _cut(tmp_path, "alpha.tar.gz", _tar_gz(), 2)
    beta = _cut(tmp_path, "beta.tar.gz", _tar_gz(), 2)
    with pytest.raises(ArchiveyUsageError, match="different sets"):
        open_archive([alpha[0], beta[1]])


def test_a_list_mixing_split_and_numbered_parts_is_refused(tmp_path: Path) -> None:
    (tmp_path / "x.zip.001").write_bytes(b"")
    (tmp_path / "x.zip.part2").write_bytes(b"")
    with pytest.raises(ArchiveyUsageError, match="named name.EXT.partN"):
        open_archive([tmp_path / "x.zip.001", tmp_path / "x.zip.part2"])


def test_a_list_of_unnamed_tar_streams_is_still_not_a_volume_set(
    tmp_path: Path,
) -> None:
    """Only names say the parts are slices of one file; streams say nothing."""
    parts = _cut(tmp_path, "lean.tar.gz", _tar_gz(), 2)
    streams = [io.BytesIO(part.read_bytes()) for part in parts]
    with pytest.raises(UnsupportedFeatureError, match="does not support multi-volume"):
        open_archive(streams)


@pytest.mark.parametrize(
    "name", ["movie.part1.rar", "movie.part01.exe", "notes.part", "notes.partial1"]
)
def test_other_part_names_are_not_split_parts(name: str) -> None:
    assert _SPLIT_PART_RE.match(name) is None


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    ("fixture", "cut_name"),
    [
        ("rar/basic_nonsolid__.rar", "basic.rar"),
        ("sevenzip/links_mid_folder_solid.7z", "links.7z"),
    ],
    ids=["rar", "sevenz"],
)
def test_a_split_archive_of_a_volume_format_is_one_file(
    tmp_path: Path, fixture: str, cut_name: str
) -> None:
    """A RAR or 7z file cut by ``split`` is one archive once joined, not a set of the
    format's own volumes: the RAR reader does not read the slices as RAR volumes."""
    data = (FIXTURES / fixture).read_bytes()
    with open_archive(FIXTURES / fixture) as reader:
        expected = [m.name for m in reader.members()]
    parts = _cut(tmp_path, cut_name, data, 2, width=1)
    with open_archive(parts[1]) as reader:
        assert [m.name for m in reader.members()] == expected
        assert reader.info.is_multivolume is True


def test_a_numbered_set_holding_a_rar_sfx_is_one_file(tmp_path: Path) -> None:
    """7-Zip's ``-v`` cut of a RAR SFX (``x.exe.001`` …) was read as RAR volumes,
    which they are not, and refused as truncated inside volume 1. The same SFX cut by
    ``split`` (``x.exe.part1`` …) reads too."""
    rar = FIXTURES / "rar/basic_nonsolid__.rar"
    data = pe_file() + rar.read_bytes()
    half = len(data) // 2
    with open_archive(rar) as reader:
        expected = {m.name: reader.read(m) for m in reader.members() if m.is_file}
    for first, second in (("x.exe.001", "x.exe.002"), ("y.exe.part1", "y.exe.part2")):
        (tmp_path / first).write_bytes(data[:half])
        (tmp_path / second).write_bytes(data[half:])
        with open_archive(tmp_path / first) as reader:
            assert reader.format == ArchiveFormat.RAR
            got = {m.name: reader.read(m) for m in reader.members() if m.is_file}
        assert got == expected


def test_a_split_tar_missing_its_last_parts_is_truncated(tmp_path: Path) -> None:
    """Names cannot show a missing tail: parts 1 and 2 of a set numbered 1..N look
    whole. A TAR walk that ends with no end-of-archive marker shows it, and in a
    split set that is the parts after the last one being missing."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name in ("first.txt", "second.txt"):
            info = tarfile.TarInfo(name)
            info.size = 100
            tar.addfile(info, io.BytesIO(b"x" * 100))
    raw = data.getvalue()
    # Parts 1 and 2 hold the first member whole; the rest is missing.
    for number, at in enumerate((0, 512), start=1):
        (tmp_path / f"x.tar.part{number}").write_bytes(raw[at : at + 512])
    with (
        open_archive(tmp_path / "x.tar.part1") as archive,
        pytest.raises(
            TruncatedError, match="x.tar.part2 ends without the TAR .* probably missing"
        ),
    ):
        archive.members()


def test_a_lone_first_part_lists_what_it_holds_then_raises(tmp_path: Path) -> None:
    """Maintainer ruling, 2026-12-20: the first part alone shows what is in it.
    Its members are read, and the walk raises where the bytes end, naming it."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name in ("first.txt", "second.txt"):
            info = tarfile.TarInfo(name)
            info.size = 100
            tar.addfile(info, io.BytesIO(b"x" * 100))
    (tmp_path / "x.tar.part1").write_bytes(data.getvalue()[:1024])
    seen = []
    with (
        open_archive(tmp_path / "x.tar.part1") as archive,
        pytest.raises(
            TruncatedError, match="x.tar.part1 ends without the TAR .* probably missing"
        ),
    ):
        for member, stream in archive.stream_members():
            seen.append((member.name, stream.read() if stream else None))
    assert seen == [("first.txt", b"x" * 100)]


def test_a_lone_first_part_of_a_tar_gz_reads_up_to_the_cut(tmp_path: Path) -> None:
    parts = _cut(tmp_path / "all", "lean.tar.gz", _tar_gz(), 4)
    alone = tmp_path / "alone"
    alone.mkdir()
    shutil.copy(parts[0], alone)
    with pytest.raises(TruncatedError, match="truncated"):
        _contents(alone / "lean.tar.gz.part01")


def test_a_lone_whole_tar_without_its_marker_names_the_way_to_read_it(
    tmp_path: Path,
) -> None:
    """A whole TAR written without its end marker, named as a first part, looks cut.
    The error says how to read it as one file, which there is no part to join to."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name in ("first.txt", "second.txt"):
            info = tarfile.TarInfo(name)
            info.size = 100
            tar.addfile(info, io.BytesIO(b"x" * 100))
    lone = tmp_path / "x.tar.part1"
    lone.write_bytes(data.getvalue()[:2048])
    with (
        open_archive(lone) as archive,
        pytest.raises(TruncatedError, match="discover_volumes=False") as caught,
    ):
        archive.members()
    assert "join the parts" not in str(caught.value)
    off = ArchiveyConfig(discover_volumes=False)
    with open_archive(lone, config=off) as archive:
        assert [m.name for m in archive.members()] == ["first.txt", "second.txt"]
