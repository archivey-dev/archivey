"""The content checks archivey keeps for a format a package of its own reads
(``internal/hint_checks.py``): a file they find is the same format with the package,
without it, and where a policy bars it (plugin-platform rulings R13 and R16)."""

from __future__ import annotations

import gzip
import io
import os
import random
import struct
import subprocess
import sys
import uuid
import zlib
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from archivey import ArchiveFormat, StreamFormat, detect_format
from archivey.detection import DetectionConfidence
from archivey.exceptions import FormatDetectionError
from archivey.internal.hint_checks import (
    apple_disk,
    arj_main_header,
    binary_cpio,
    lha_member,
    raw_cd_image,
    squashfs_superblock,
)
from archivey.internal.sfx import HitOutcome
from tests import dmg_build
from tests.arj_util import archive as arj_archive, header as arj_header
from tests.cab_util import CabFile, write_cab
from tests.conftest import requires
from tests.lha_util import Member, archive as lha_archive
from tests.pe_build import pe_file

BINARY = Path(__file__).parent / "fixtures" / "cpio" / "gnu-bin.cpio"
CPIO = ArchiveFormat("cpio")
CPIO_GZ = ArchiveFormat("cpio", StreamFormat.GZIP)


def test_the_binary_cpio_check_answers_with_a_verdict() -> None:
    """It knows yes from no, so it answers a match or no."""
    data = BINARY.read_bytes()
    assert binary_cpio(data) is DetectionConfidence.PROBABLE
    swapped = bytearray(data[: 26 + 64])
    swapped[:26:2], swapped[1:26:2] = data[1:26:2], data[:26:2]
    assert binary_cpio(bytes(swapped)) is DetectionConfidence.PROBABLE
    assert binary_cpio(data[:25]) is DetectionConfidence.REJECTED
    assert binary_cpio(b"\xc7\x71" + b"\0" * 30) is DetectionConfidence.REJECTED
    assert binary_cpio(b"not a cpio archive at all") is DetectionConfidence.REJECTED


def test_the_raw_cd_check_goes_by_a_whole_sector_header() -> None:
    sync = b"\0" + b"\xff" * 10 + b"\0"
    assert raw_cd_image(sync + bytes(12)) == "a raw CD sector image"
    assert raw_cd_image(sync + bytes(11)) is None
    assert raw_cd_image(b"\0" * 64) is None
    assert raw_cd_image(b"") is None


_SCRIPT = """
import sys
import archivey
from archivey import ArchiveyConfig, FormatPolicy

path, named, barred = sys.argv[1], sys.argv[2] == "named", sys.argv[3] == "barred"
config = ArchiveyConfig(
    always_probe_content=not named,
    formats=FormatPolicy(providers={"archivey"} if barred else None),
)
info = archivey.detect_format(path, config=config)
print(info.format.container.value, info.format.stream.value, info.detected_by)
try:
    with archivey.open_archive(path, config=config) as reader:
        print(len(reader.members()))
except archivey.ArchiveyError as exc:
    print(type(exc).__name__, exc)
"""


def _printed(path: Path, name: str, install: str) -> list[str]:
    return subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(path), name, install],
        env={
            **os.environ,
            "ARCHIVEY_PLUGIN_AUTOLOAD": "0" if install == "not-loaded" else "1",
        },
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("name", ["named", "unnamed"])
@pytest.mark.parametrize(
    "install",
    [
        pytest.param("package", marks=requires("archivey_package_formats")),
        pytest.param("barred", marks=requires("archivey_package_formats")),
        "not-loaded",
    ],
)
def test_a_binary_cpio_is_one_format_on_every_install(
    tmp_path: Path, compressed: bool, name: str, install: str
) -> None:
    data = BINARY.read_bytes()
    if compressed:
        data = gzip.compress(data, mtime=0)
    suffix = (".cpio.gz" if compressed else ".cpio") if name == "named" else ""
    path = tmp_path / f"initrd{suffix}"
    path.write_bytes(data)
    printed = _printed(path, name, install)
    fmt = CPIO_GZ if compressed else CPIO
    assert printed[0] == f"{fmt.container.value} {fmt.stream.value} content_probe"
    if install == "package":
        assert printed[1:] == ["13"]
    else:
        error = (
            "UnsupportedFeatureError"
            if install == "barred"
            else "PackageNotInstalledError"
        )
        assert printed[1].startswith(error)
        assert "archivey-package-formats" in printed[1]


_ARJ = arj_archive((b"a.txt", b"hello\n"))
_CAB = write_cab([CabFile("a.txt", b"hello\n")])
_LHA = lha_archive([Member(b"a.txt", b"hello\n", method="-lh0-", level=2)])


@pytest.mark.parametrize(
    "install",
    [
        "package",
        "barred",
        "not-loaded",
    ],
)
@pytest.mark.parametrize("behind", ["start", "stub"])
@pytest.mark.parametrize(
    ("name", "package"),
    [
        ("lha", "archivey-legacy-formats"),
        ("arj", "archivey-legacy-formats"),
        ("cab", "archivey-package-formats"),
    ],
)
def test_an_lha_arj_or_cab_is_one_format_on_every_install(
    tmp_path: Path, name: str, package: str, behind: str, install: str
) -> None:
    if install != "not-loaded":
        pytest.importorskip(package.replace("-", "_"))
    data = {"lha": _LHA, "arj": _ARJ, "cab": _CAB}[name]
    if behind == "stub":
        data = pe_file(0x1000, payload=data)
    path = tmp_path / "setup.exe"
    path.write_bytes(data)
    printed = _printed(path, "named", install)
    found = "magic" if behind == "start" else "sfx_scan"
    assert printed[0] == f"{name} {StreamFormat.UNCOMPRESSED.value} {found}"
    if install == "package":
        assert printed[1:] == ["1"]
    else:
        error = (
            "UnsupportedFeatureError"
            if install == "barred"
            else "PackageNotInstalledError"
        )
        assert printed[1].startswith(error)
        assert package in printed[1]


def test_a_program_with_arjs_two_bytes_by_chance_is_no_arj() -> None:
    """2 MiB of any program holds ``60 EA`` about 32 times. A size that fits and a CRC-32
    of those bytes tell an archive from them."""
    image = bytearray(random.Random(5).randbytes(2 << 20))
    for at in range(0, len(image) - 8, 0x4000):
        image[at : at + 4] = b"\x60\xea" + (30 + at % 2000).to_bytes(2, "little")
    program = pe_file(0x1000, payload=bytes(image))
    with pytest.raises(FormatDetectionError):
        detect_format(io.BytesIO(program))
    # The same program with an archive after its image.
    info = detect_format(
        io.BytesIO(pe_file(0x1000, payload=bytes(image[: 1 << 20]) + _ARJ))
    )
    assert info.format == ArchiveFormat("arj")
    assert info.payload_offset == len(pe_file(0x1000, payload=bytes(image[: 1 << 20])))


def _arj_verdict(data: bytes, remaining: int | None) -> HitOutcome:
    return arj_main_header(lambda n: data[:n], remaining)


def test_the_arj_check_reads_the_extended_headers() -> None:
    """The reader refuses an archive whose main header has a bad one."""
    data = arj_header(b"a.arj", file_type=2, extended=(b"first", b"second" * 99))
    assert _arj_verdict(data, len(data)) is HitOutcome.VALID
    assert _arj_verdict(data, None) is HitOutcome.VALID
    for name in (b"first", b"second"):
        broken = data.replace(name, name[::-1], 1)
        assert _arj_verdict(broken, len(data)) is HitOutcome.NOT_THIS_FORMAT
    cut = data[:-20]
    assert _arj_verdict(cut, len(cut)) is HitOutcome.DAMAGED
    assert _arj_verdict(cut, None) is HitOutcome.NOT_THIS_FORMAT
    # A chain past what the check may peek.
    data = arj_header(b"a.arj", file_type=2, extended=(bytes(60_000),) * 3)
    assert _arj_verdict(data, len(data)) is HitOutcome.NOT_THIS_FORMAT


@pytest.mark.parametrize("damage", ["size", "crc", "type", "name"])
def test_the_arj_check_refuses_a_header_that_does_not_hold(damage: str) -> None:
    data = bytearray(_ARJ)
    size = int.from_bytes(data[2:4], "little")

    def verdict() -> HitOutcome:
        return arj_main_header(lambda n: bytes(data[:n]), len(data))

    assert verdict() is HitOutcome.VALID
    if damage == "size":
        data[2:4] = (2601).to_bytes(2, "little")
    elif damage == "crc":
        data[4 + size] ^= 1
    else:
        if damage == "type":  # a member's header
            data[4 + 6] = 0
        else:  # no NUL after the name
            data[4 + data[4] : 4 + size] = b"x" * (size - data[4])
        data[4 + size : 8 + size] = zlib.crc32(data[4 : 4 + size]).to_bytes(4, "little")
    assert verdict() is HitOutcome.NOT_THIS_FORMAT


def _lha(level: int) -> bytes:
    return lha_archive([Member(n, b"data " * 9, "-lh0-", level) for n in (b"a", b"b")])


def _lha_verdict(data: bytes, remaining: int | None = None) -> HitOutcome:
    return lha_member(lambda n: data[:n], len(data) if remaining is None else remaining)


@pytest.mark.parametrize("level", [0, 1, 2, 3])
def test_the_lha_check_takes_each_header_level(level: int) -> None:
    data = _lha(level)
    assert _lha_verdict(data) is HitOutcome.VALID
    # Padding after the end byte is not data; anything else may be another archive.
    assert _lha_verdict(data + b"\0\x1a" * 9) is HitOutcome.VALID
    assert _lha_verdict(data + b"code") is HitOutcome.VALID_SHORT
    # The first member's data runs past the source.
    assert _lha_verdict(data[:60]) is HitOutcome.DAMAGED
    second = data.index(b"-lh0-", 7)
    broken = data[:second] + b"?" + data[second + 1 :]
    assert _lha_verdict(broken) is HitOutcome.DAMAGED


_BIG = 5 << 30


@pytest.mark.parametrize("level", [0, 1, 2, 3])
def test_the_lha_check_walks_a_source_of_more_than_4_gib_too(level: int) -> None:
    data = _lha(level)
    assert _lha_verdict(data + b"\0" * 70_000, _BIG) is HitOutcome.VALID
    # The usage text's archive in a stub, and code whose bytes pass the sum by chance.
    assert _lha_verdict(data + b"code" * 20_000, _BIG) is HitOutcome.VALID_SHORT
    assert _lha_verdict(data[:-1] + b"code" * 20_000, _BIG) is HitOutcome.DAMAGED


@pytest.mark.parametrize("level", [1, 2, 3])
def test_the_lha_check_reads_the_size_of_a_member_past_4_gib(level: int) -> None:
    """The header's own field has the low 32 bits, which place the member's end among
    its first bytes."""
    stored = (1 << 32) + 64
    records = [(0x42, struct.pack("<QQ", stored, stored))]
    member = Member(b"a", b"data" * 16, "-lh0-", level, extra_records=records)
    data = lha_archive([member], end=b"") + b"more" * 20_000
    assert _lha_verdict(data, _BIG) is HitOutcome.VALID
    # Without the record that end is wrong, and what is there is no header.
    member = Member(b"a", b"data" * 16, "-lh0-", level)
    data = lha_archive([member], end=b"") + b"more" * 20_000
    assert _lha_verdict(data, _BIG) is HitOutcome.DAMAGED


def test_the_lha_check_refuses_a_header_that_does_not_hold() -> None:
    for level, at, value in (
        (0, 1, 0xFF),  # the header's sum
        (1, 1, 0xFF),
        (0, 21, 0xFF),  # a name longer than the header
        (2, 24, 0xFF),  # a first extended header longer than the header
        (3, 24, 0),  # a header shorter than its fixed part
        (3, 0, 5),  # the size of a size field, always 4
        (2, 20, 4),  # no such level
        (2, 2, 0),  # no method
    ):
        data = bytearray(_lha(level))
        assert data[at] != value
        data[at] = value
        verdict = _lha_verdict(bytes(data))
        assert verdict is HitOutcome.NOT_THIS_FORMAT, (level, at)


_SQUASHFS = (Path(__file__).parent / "fixtures" / "squashfs" / "gzip.sqfs").read_bytes()


def _squashfs_verdict(data: bytes, remaining: int | None = None) -> HitOutcome:
    return squashfs_superblock(lambda n: data[:n], remaining)


def test_the_squashfs_check_takes_an_image() -> None:
    assert _squashfs_verdict(_SQUASHFS, len(_SQUASHFS)) is HitOutcome.VALID
    # From a stream of unknown length, and an unfinished download: the reader says it.
    assert _squashfs_verdict(_SQUASHFS) is HitOutcome.VALID
    assert _squashfs_verdict(_SQUASHFS[:200], 200) is HitOutcome.VALID


@pytest.mark.parametrize(
    ("offset", "value"),
    [
        pytest.param(0, b"sqsh", id="big-endian"),
        pytest.param(12, b"\0\0\0\0", id="block size"),
        pytest.param(20, b"\7\0", id="compressor"),
        pytest.param(22, b"\x0b\0", id="block log"),
        pytest.param(28, b"\3\0", id="major version"),
        pytest.param(30, b"\1\0", id="minor version"),
        pytest.param(40, bytes(8), id="image size"),
        pytest.param(48, b"\xff" * 8, id="id table"),
        pytest.param(64, bytes(8), id="inode table"),
        pytest.param(72, bytes(8), id="directory table"),
    ],
)
def test_the_squashfs_check_refuses_a_superblock_of_no_image(
    offset: int, value: bytes
) -> None:
    data = _SQUASHFS[:offset] + value + _SQUASHFS[offset + len(value) :]
    assert _squashfs_verdict(data, len(data)) is HitOutcome.NOT_THIS_FORMAT


def test_the_squashfs_check_refuses_a_cut_superblock() -> None:
    assert _squashfs_verdict(_SQUASHFS[:95], 95) is HitOutcome.NOT_THIS_FORMAT
    assert _squashfs_verdict(_SQUASHFS[:95]) is HitOutcome.NOT_THIS_FORMAT


def _mac_volume() -> bytes:
    volume = dmg_build.write_hfsplus([dmg_build.Node("a.txt", data=b"hi")]).volume
    return volume + bytes(-len(volume) % 512)


def _mapped(write: Callable[[list[dmg_build.Partition]], dmg_build.Disk]) -> bytes:
    disk = write([dmg_build.Partition(_mac_volume())])
    return b"".join(
        s if isinstance(s, bytes) else bytes(s.sectors * 512) for s in disk.segments
    )


def test_a_mac_volume_or_disk_is_recognised_by_its_first_block() -> None:
    for disk in (
        _mac_volume(),
        _mapped(dmg_build.write_gpt),
        _mapped(dmg_build.write_apm),
        bytes(32) + b"NXSB" + struct.pack("<I", 4096) + bytes(4000),
    ):
        assert apple_disk(disk[:4096])
        # What detection sees of a compressed file's data: a pair no reader has.
        assert not apple_disk(disk[:512])


@pytest.mark.parametrize("block", [1024, 2048])
def test_a_mac_disk_of_larger_blocks_is_recognised(block: int) -> None:
    """With 2048, only the map's entry for itself is in the first 4 KiB."""
    disk = _mapped(partial(dmg_build.write_apm, block=block))
    assert apple_disk(disk[:4096])
    # A map that ends in the window and names no Mac partition is not claimed.
    alone = bytearray(disk[:4096])
    alone[block + 4 : block + 8] = (1).to_bytes(4, "big")
    assert not apple_disk(bytes(alone))


def test_a_disk_of_another_system_is_not_a_mac_s() -> None:
    gpt = bytearray(_mapped(dmg_build.write_gpt))
    gpt[1024:1040] = uuid.UUID("0FC63DAF-8483-4772-8E79-3D69D8477DE4").bytes_le  # Linux
    apm = _mapped(dmg_build.write_apm).replace(b"Apple_HFS", b"Apple_UNIX")
    volume = bytearray(_mac_volume())
    volume[1024 + 40 : 1024 + 44] = struct.pack(">I", 5000)  # the block size
    for disk in (gpt, apm, volume, b"", bytes(4096), b"ER" + bytes(4094)):
        assert not apple_disk(bytes(disk[:4096]))


def test_an_image_with_a_trailer_goes_by_its_trailer() -> None:
    """An uncompressed UDIF image of a volume starts as the volume does."""
    image = dmg_build.sample_image(layout="none", codec=1)
    info = detect_format(io.BytesIO(image))
    assert (info.format, info.detected_by) == (ArchiveFormat("dmg"), "magic")
