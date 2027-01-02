"""The CPIO reader against archives written by GNU cpio and bsdcpio
(``fixtures/cpio/make-archives.sh``), read from a file and from a pipe."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import random
import struct
import threading
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from archivey_package_formats import CPIO, cpio as cpio_module
from archivey_package_formats.cpio import (
    MAX_NAME_BYTES,
    CpioReader,
)

import archivey
from archivey import (
    ArchiveyConfig,
    CorruptionError,
    MemberType,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
    open_pipe,
)
from archivey.diagnostics import DiagnosticCode
from archivey.formats import (
    ArchiveEofContext,
    ForwardStream,
    SequentialReader,
    SpecialFileDataContext,
)
from archivey.internal.listing_limits import member_metadata_bytes
from tests.conftest import requires, requires_zstd, zstd_backend
from tests.cpio_samples import (
    REGULAR as _FILE,
    TRAILER,
    afio_large_member as _afio_large_member,
    newc as _newc,
    newc_member,
    odc_member,
)
from tests.lzop_build import make_lzop
from tests.salvage_util import SALVAGE
from tests.streams_util import (
    NonSeekableBytesIO,
    ShortReadBytesIO,
    open_archive_or_pipe,
    open_mode,
)

DATA = Path(__file__).parents[3] / "tests" / "fixtures" / "cpio"

# The tree make-archives.sh writes, as archivey lists it.
CONTENT = {
    "a.txt": b"hello\n",
    "dir/blocks.bin": random.Random(1).randbytes(10000),
    "dir/sub/text.txt": "".join(f"line {i}\n" for i in range(2500)).encode(),
    "dir/zero-hard.txt": b"",
    "zero.txt": b"",
    "dir/hard.txt": b"hello\n",
}
TYPES = {
    "blk": MemberType.OTHER,
    "chr": MemberType.OTHER,
    "dir/": MemberType.DIRECTORY,
    "dir/blocks.bin": MemberType.FILE,
    "dir/link": MemberType.SYMLINK,
    "dir/sub/": MemberType.DIRECTORY,
    "dir/sub/text.txt": MemberType.FILE,
    "empty/": MemberType.DIRECTORY,
    "fifo": MemberType.OTHER,
}
# Which name of each hard-linked pair carries the data: the first in binary and odc,
# the last in newc and crc.
LINKED = {
    "bin": ("a.txt", "dir/zero-hard.txt"),
    "odc": ("a.txt", "dir/zero-hard.txt"),
    "newc": ("dir/hard.txt", "dir/zero-hard.txt"),
    "crc": ("dir/hard.txt", "dir/zero-hard.txt"),
}
ARCHIVES = {
    "gnu-bin": "bin",
    "gnu-odc": "odc",
    "gnu-newc": "newc",
    "gnu-crc": "crc",
    "bsd-odc": "odc",
    "bsd-newc": "newc",
}


class _Pipe(io.RawIOBase):
    """A source that cannot seek, as a pipe."""

    def __init__(self, data: bytes) -> None:
        self._inner = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int:  # type: ignore[override]
        return self._inner.readinto(b)


def _archive(tmp_path: Path, data: bytes, name: str = "t.cpio") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _check_listing(members: list[archivey.ArchiveMember], variant: str) -> None:
    by_name = {m.name: m for m in members}
    assert len(by_name) == len(members) == 13
    for name, kind in TYPES.items():
        assert by_name[name].type is kind, name
    assert by_name["dir/link"].link_target == "../a.txt"
    assert by_name["blk"].extra["special_file_type"] == "block_device"
    assert by_name["fifo"].extra["special_file_type"] == "fifo"
    for first in LINKED[variant]:
        assert by_name[first].type is MemberType.FILE
    # Each hard link names the member with the data, listed before it.
    names = [m.name for m in members]
    for member in members:
        if member.type is MemberType.HARDLINK:
            assert member.link_target in LINKED[variant]
            assert names.index(member.link_target) < names.index(member.name)
    assert by_name["dir/sub/text.txt"].mode == 0o644
    assert by_name["dir/sub/text.txt"].uid == 0
    assert by_name["dir/sub/text.txt"].modified is not None
    assert by_name["dir/sub/text.txt"].modified.timestamp() == 0


@pytest.mark.parametrize("name", ARCHIVES)
def test_list_and_read(name: str) -> None:
    variant = ARCHIVES[name]
    with open_archive(DATA / f"{name}.cpio") as reader:
        assert reader.format == CPIO
        assert reader.info.format_version is None
        assert reader.info.extra["cpio.variant"] == variant
        members = reader.members()
        _check_listing(members, variant)
        for member_name, data in CONTENT.items():
            # A hard link reads its target's data.
            assert reader.read(member_name) == data, member_name
        if variant == "crc":
            with reader.open("dir/blocks.bin") as stream:
                stream.read()
                assert stream.verified is archivey.types.Verification.CHECKSUM


@pytest.mark.parametrize("name", ARCHIVES)
def test_stream_from_a_pipe(name: str) -> None:
    variant = ARCHIVES[name]
    data = (DATA / f"{name}.cpio").read_bytes()
    seen: dict[str, bytes] = {}
    members = []
    # A binary archive has no magic: on a nameless stream, detection runs no probe.
    fmt = CPIO if variant == "bin" else None
    with open_pipe(_Pipe(data), format=fmt) as reader:
        assert reader.format == CPIO
        for member, stream in reader.stream_members():
            members.append(member)
            if stream is not None:
                seen[member.name] = stream.read()
    _check_listing(members, variant)
    # Only the files with the data have streams; their links read through them.
    first, empty = LINKED[variant]
    assert seen == {
        "dir/blocks.bin": CONTENT["dir/blocks.bin"],
        "dir/sub/text.txt": CONTENT["dir/sub/text.txt"],
        first: b"hello\n",
        empty: b"",
    }


@pytest.mark.parametrize("name", ["gnu-odc", "gnu-newc"])
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_extract(tmp_path: Path, name: str, pipe: bool) -> None:
    data = (DATA / f"{name}.cpio").read_bytes()
    dest = tmp_path / "out"
    source = _Pipe(data) if pipe else DATA / f"{name}.cpio"
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        reader.extract_all(dest, on_problem="continue")
    for member_name, content in CONTENT.items():
        assert (dest / member_name).read_bytes() == content
    assert os.readlink(dest / "dir" / "link") == os.path.join("..", "a.txt")
    assert (dest / "a.txt").stat().st_ino == (dest / "dir" / "hard.txt").stat().st_ino
    assert (dest / "empty").is_dir()


def test_a_compressed_archive_from_a_pipe_reaches_the_checksum() -> None:
    """The format adapter's walk over a pipe reads the codec's tail through the walk
    buffer's read-ahead; that end counts as reached, so the gzip trailer raises every
    file and verify_all() fails nothing."""
    data = gzip.compress((DATA / "gnu-newc.cpio").read_bytes())
    with open_pipe(_Pipe(data)) as reader:
        report = reader.verify_all()
        files = [m for m in reader.members_report().members if m.is_file]
    assert report.failures == ()
    assert files
    assert {m.verified for m in files} == {_V.CHECKSUM}


def test_an_os_pipe(tmp_path: Path) -> None:
    data = (DATA / "gnu-newc.cpio").read_bytes()
    read_fd, write_fd = os.pipe()

    def write() -> None:
        with open(write_fd, "wb") as out:
            out.write(data)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        with (
            open(read_fd, "rb", buffering=0) as pipe,
            open_pipe(pipe) as reader,
        ):
            names = [m.name for m, _ in reader.stream_members()]
    finally:
        writer.join()
    assert "dir/sub/text.txt" in names


def test_detection() -> None:
    for name, variant in ARCHIVES.items():
        if variant == "bin":
            continue
        info = detect_format(io.BytesIO((DATA / f"{name}.cpio").read_bytes()))
        assert info.format == CPIO, name
        assert info.detected_by == "magic"
        assert info.provider == "archivey-package-formats"
    # The binary variant has no ASCII magic: the probe finds it where probes run.
    probing = archivey.ArchiveyConfig(always_probe_content=True)
    data = (DATA / "gnu-bin.cpio").read_bytes()
    assert detect_format(io.BytesIO(data), config=probing).format == CPIO
    assert detect_format(DATA / "gnu-bin.cpio").format == CPIO
    not_cpio = io.BytesIO(b"\xc7\x71" + bytes(40))
    with pytest.raises(archivey.FormatDetectionError):
        detect_format(not_cpio, config=probing)


@pytest.mark.parametrize(
    ("stream", "compress", "suffix"),
    [
        (archivey.StreamFormat.GZIP, lambda d: gzip.compress(d, mtime=0), ".gz"),
        (archivey.StreamFormat.XZ, lzma.compress, ".xz"),
    ],
    ids=["gz", "xz"],
)
def test_a_compressed_binary_archive_is_found_by_its_probe(
    tmp_path: Path,
    stream: archivey.StreamFormat,
    compress: Callable[[bytes], bytes],
    suffix: str,
) -> None:
    """GNU cpio's default output, compressed: the binary probe runs on the decoded
    bytes where the name says ``.cpio.gz`` or the config asks for every probe, and
    nowhere else, as on an uncompressed source."""
    data = compress((DATA / "gnu-bin.cpio").read_bytes())
    fmt = archivey.ArchiveFormat(CPIO.container, stream)
    named = tmp_path / f"t.cpio{suffix}"
    named.write_bytes(data)
    with open_archive(named) as reader:
        assert reader.format == fmt
        _check_listing(reader.members(), "bin")
    probing = archivey.ArchiveyConfig(always_probe_content=True)
    assert detect_format(io.BytesIO(data), config=probing).format == fmt
    bare = archivey.ArchiveFormat(archivey.ContainerFormat.RAW_STREAM, stream)
    assert detect_format(io.BytesIO(data)).format == bare
    other = tmp_path / f"t.tar{suffix}"
    other.write_bytes(data)
    assert detect_format(other).format == bare


def _binary(name: bytes) -> bytes:
    """A little-endian binary archive of one empty file, then the trailer."""
    out = b""
    for stored in (name + b"\0", b"TRAILER!!!\0"):
        # magic, dev, ino, mode, uid, gid, nlink, rdev, mtime (2), namesize, filesize (2)
        fields = (0o070707, 0, 1, 0o100644, 0, 0, 1, 0, 0, 0, len(stored), 0, 0)
        out += struct.pack("<13H", *fields) + stored + b"\0" * (len(stored) & 1)
    return out


def test_a_big_endian_binary_archive() -> None:
    """GNU cpio writes the binary header in host order; a big-endian host's archive
    starts ``71 C7`` and reads the same, as ``bin-be``."""
    out = b""
    for stored, data in ((b"hello\0", b"hi!\n"), (b"TRAILER!!!\0", b"")):
        # magic, dev, ino, mode, uid, gid, nlink, rdev, mtime (2), namesize, filesize (2)
        fields = (0o070707, 0, 1, 0o100644, 0, 0, 1, 0, 0, 0, len(stored), 0, len(data))
        out += struct.pack(">13H", *fields) + stored + b"\0" * (len(stored) & 1)
        out += data + b"\0" * (len(data) & 1)
    assert out[:2] == b"\x71\xc7"
    with open_archive(io.BytesIO(out), format=CPIO) as reader:
        assert [m.name for m in reader.members()] == ["hello"]
        assert reader.info.extra["cpio.variant"] == "bin-be"
        assert reader.read("hello") == b"hi!\n"


@pytest.mark.parametrize(("name_size", "found"), [(400, True), (600, False)])
def test_a_compressed_binary_archive_needs_its_first_name_in_512_bytes(
    tmp_path: Path, name_size: int, found: bool
) -> None:
    """Inside a compressor the probe sees the first 512 decoded bytes, so a first name
    that ends past them is not found there; uncompressed, the same archive is."""
    data = _binary(b"n" * name_size)
    plain = tmp_path / "t.cpio"
    plain.write_bytes(data)
    assert detect_format(plain).format == CPIO
    packed = tmp_path / "t.cpio.gz"
    packed.write_bytes(gzip.compress(data, mtime=0))
    pair = archivey.ArchiveFormat(CPIO.container, archivey.StreamFormat.GZIP)
    assert detect_format(packed).format == (
        pair if found else archivey.ArchiveFormat.GZ
    )
    with open_archive(packed, format="cpio.gz") as reader:
        assert [m.name for m in reader.members()] == ["n" * name_size]


@pytest.mark.parametrize(
    ("stream", "compress"),
    [
        (archivey.StreamFormat.GZIP, lambda data: gzip.compress(data, mtime=0)),
        (archivey.StreamFormat.XZ, lzma.compress),
    ],
    ids=["gz", "xz"],
)
@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_inside_a_compression_stream(
    stream: archivey.StreamFormat, compress: Callable[[bytes], bytes], pipe: bool
) -> None:
    """``.cpio.gz`` and ``.cpio.xz``: archivey decodes the stream, the reader sees
    cpio, found by its magic in the decoded bytes."""
    data = compress((DATA / "gnu-newc.cpio").read_bytes())
    fmt = archivey.ArchiveFormat(CPIO.container, stream)
    assert detect_format(io.BytesIO(data)).format == fmt
    source = _Pipe(data) if pipe else io.BytesIO(data)
    with open_archive_or_pipe(source, pipe=pipe) as reader:
        assert reader.format == fmt
        members = []
        for member, member_stream in reader.stream_members():
            members.append(member)
            if member.name in CONTENT and member_stream is not None:
                assert member_stream.read() == CONTENT[member.name], member.name
    _check_listing(members, "newc")


@pytest.mark.parametrize(
    ("spelling", "stream", "compress"),
    [
        ("cpio.gz", archivey.StreamFormat.GZIP, lambda d: gzip.compress(d, mtime=0)),
        ("cpio.xz", archivey.StreamFormat.XZ, lzma.compress),
    ],
    ids=["gz", "xz"],
)
def test_a_compressed_pair_is_spelled_like_a_plugins(
    tmp_path: Path,
    spelling: str,
    stream: archivey.StreamFormat,
    compress: Callable[[bytes], bytes],
) -> None:
    """``format="cpio.gz"`` names the pair, which has no named constant;
    ``format="cpio"`` on the same bytes reads them as plain CPIO and refuses them."""
    path = tmp_path / "t.bin"
    path.write_bytes(compress((DATA / "gnu-newc.cpio").read_bytes()))
    with open_archive(path, format=spelling) as reader:
        assert reader.format == archivey.ArchiveFormat(CPIO.container, stream)
        _check_listing(reader.members(), "newc")
    with pytest.raises(CorruptionError, match="No CPIO header"):
        open_archive(path, format="cpio").close()


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_seeks_inside_a_member(tmp_path: Path, compressed: bool) -> None:
    """With ``seekable_members=True`` a member stream seeks, plain and inside a
    compression stream (the shared seek matrix has no CPIO row)."""
    data = (DATA / "gnu-newc.cpio").read_bytes()
    path = tmp_path / ("t.cpio.gz" if compressed else "t.cpio")
    path.write_bytes(gzip.compress(data, mtime=0) if compressed else data)
    content = CONTENT["dir/blocks.bin"]
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("dir/blocks.bin") as stream,
    ):
        assert stream.seekable()
        stream.seek(5000)
        assert stream.read(100) == content[5000:5100]
        stream.seek(10)
        assert stream.read() == content[10:]


def _offset_of(data: bytes, content: bytes) -> int:
    at = data.find(content)
    assert at > 0
    return at


def test_a_symlink_target_ends_before_its_nul(tmp_path: Path) -> None:
    # The kernel's gen_init_cpio counts the target's ending NUL in its size.
    data = _newc(
        (b"busybox", _FILE, 1, 1, b"ELF"),
        (b"sh", 0o120777, 2, 1, b"busybox\0"),
        (b"odd", 0o120777, 3, 1, b"a\0b\0"),
    )
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.get("sh").link_target == "busybox"
        # A NUL inside a target is no terminator: it stays, for extraction to refuse.
        assert reader.get("odd").link_target == "a\0b"
        reader.extract_all(tmp_path / "out", members=["busybox", "sh"])
    assert (tmp_path / "out" / "sh").read_bytes() == b"ELF"


def test_a_symlink_target_decodes_as_a_name_does() -> None:
    """The caller's ``fallback_encoding`` is for every stored name, a target included:
    decoded otherwise, the link would name no member."""
    name = "caf\u00e9".encode("latin-1")
    data = _newc((name, _FILE, 1, 1, b"menu"), (b"link", 0o120777, 2, 1, name))
    config = ArchiveyConfig(fallback_encoding="latin-1")
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert reader.get("link").link_target == "caf\u00e9"
        assert reader.read("link") == b"menu"
    # Without one, no byte is lost.
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.get("link").link_target == "caf\udce9"


@pytest.mark.parametrize("nuls", [1, 2, 11])
def test_a_name_padded_with_nuls(tmp_path: Path, nuls: int) -> None:
    # gen_init_cpio -a and dracut-cpio pad a name, inside its size, to align the data.
    pad = b"\0" * (nuls - 1)
    data = _newc(
        (b"vmlinux" + pad, _FILE, 1, 1, b"kernel"), (TRAILER + pad, 0, 0, 1, b"")
    )
    with open_archive(io.BytesIO(data)) as reader:
        reader.extract_all(tmp_path / "out")
        assert [m.name for m in reader.members()] == ["vmlinux"]
        assert reader.get("vmlinux").raw_name == b"vmlinux"
    assert (tmp_path / "out" / "vmlinux").read_bytes() == b"kernel"


def test_a_crc_mismatch_raises(tmp_path: Path) -> None:
    data = bytearray((DATA / "gnu-crc.cpio").read_bytes())
    at = _offset_of(bytes(data), CONTENT["dir/blocks.bin"][:64])
    data[at + 100] ^= 0xFF
    path = _archive(tmp_path, bytes(data))
    with open_archive(path) as reader:
        assert reader.read("dir/sub/text.txt") == CONTENT["dir/sub/text.txt"]
        with pytest.raises(CorruptionError, match="cpio-crc"):
            reader.read("dir/blocks.bin")


@pytest.mark.parametrize("streaming", [False, True])
def test_a_crc_file_lists_at_the_checksum_it_can_reach(streaming: bool) -> None:
    # The sum in a crc header is checked by a read to the end, so the listing says
    # CHECKSUM before any read: ``verified`` never passes ``verifiable``.
    level = archivey.types.Verification
    with open_archive(DATA / "gnu-crc.cpio", streaming=streaming) as reader:
        seen = []
        for member, stream in reader.stream_members():
            if stream is not None and member.is_file:
                before = member.verifiable
                stream.read()
                seen.append((before, member.verified))
    assert seen
    assert set(seen) == {(level.CHECKSUM, level.CHECKSUM)}


def _crc_link(name: bytes, check: int, data: bytes = b"") -> bytes:
    """A crc member with two links, its sum field ``check``."""
    header = bytearray(_newc((name, _FILE, 7, 2, data)))
    header[:6] = b"070702"
    header[102:110] = b"%08X" % check
    return bytes(header[: header.index(b"070701")])


def test_an_empty_hard_linked_crc_file_is_checked() -> None:
    """The first name of a group whose data never comes is a FILE, so its sum counts
    as any other file's does."""
    trailer = newc_member(TRAILER.decode(), b"", 0, magic=b"070702")
    for check in (0, 1):
        data = _crc_link(b"a", check) + _crc_link(b"b", check) + trailer
        with open_archive(io.BytesIO(data)) as reader:
            first, second = reader.members()
            assert (first.name, first.type) == ("a", MemberType.FILE)
            assert (second.type, second.link_target) == (MemberType.HARDLINK, "a")
            if check:
                with pytest.raises(CorruptionError, match="cpio-crc"):
                    reader.read(first)
            else:
                assert reader.read(first) == b""
                assert first.verified is archivey.types.Verification.CHECKSUM


def test_a_held_crc_link_to_a_data_name_is_checked_by_that_names_sum() -> None:
    trailer = newc_member(TRAILER.decode(), b"", 0, magic=b"070702")
    # The empty name's own sum is no FILE's, so nothing is checked against it.
    data = _crc_link(b"a", 1) + _crc_link(b"b", sum(b"hi"), b"hi") + trailer
    with open_archive(io.BytesIO(data)) as reader:
        assert [reader.read(member) for member in reader.members()] == [b"hi", b"hi"]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_cut_archive_keeps_the_members_before_the_cut(
    tmp_path: Path, pipe: bool
) -> None:
    data = (DATA / "gnu-newc.cpio").read_bytes()
    cut = data[: _offset_of(data, CONTENT["dir/sub/text.txt"][:64]) + 1000]
    source = _Pipe(cut) if pipe else _archive(tmp_path, cut)
    names = []
    with (
        open_archive_or_pipe(source, pipe=pipe) as reader,
        pytest.raises(TruncatedError),
    ):
        for member, stream in reader.stream_members():
            names.append(member.name)
            if stream is not None:
                stream.read()
    assert names[-1] == "dir/sub/text.txt"
    assert "dir/blocks.bin" in names


def _without_trailer(data: bytes) -> bytes:
    return data[: data.index(b"TRAILER!!!") - 110]


def test_a_missing_trailer_is_truncation(tmp_path: Path) -> None:
    data = (DATA / "gnu-newc.cpio").read_bytes()
    path = _archive(tmp_path, _without_trailer(data))
    with open_archive(path) as reader, pytest.raises(TruncatedError, match="trailer"):
        reader.members()


def test_data_after_the_trailer_is_reported(tmp_path: Path) -> None:
    data = (DATA / "gnu-newc.cpio").read_bytes()
    with open_archive(_archive(tmp_path, data + b"junk")) as reader:
        reader.members()
        counts = reader.diagnostics.counts
    assert counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1
    with open_archive(_archive(tmp_path, data + bytes(4096), "z.cpio")) as reader:
        reader.members()
        assert DiagnosticCode.ARCHIVE_TRAILING_DATA not in reader.diagnostics.counts


def _lz4_legacy(data: bytes) -> bytes:
    import lz4.block

    body = lz4.block.compress(data, store_size=False)
    return b"\x02\x21\x4c\x18" + len(body).to_bytes(4, "little") + body


def _lzma_4k(data: bytes) -> bytes:
    """An ``.lzma`` file with a 4 KiB dictionary. The header is written here, since
    PyPy's ``lzma`` takes no filters for this format. It says that the size is unknown,
    and a raw LZMA1 stream ends in the marker that such a file needs."""
    filters = [{"id": lzma.FILTER_LZMA1, "dict_size": 4096}]
    packed = lzma.compress(data, format=lzma.FORMAT_RAW, filters=filters)
    return b"\x5d" + struct.pack("<I", 4096) + b"\xff" * 8 + packed


_COMPRESS: dict[str, Callable[[bytes], bytes]] = {
    "gzip": lambda data: gzip.compress(data, mtime=0),
    "bzip2": bz2.compress,
    "xz": lzma.compress,
    "lzma": lambda data: lzma.compress(data, format=lzma.FORMAT_ALONE),
    # The third byte is the dictionary's: 0x10 here, 0 for the usual sizes.
    "lzma-4k": _lzma_4k,
    "zstd": lambda data: zstd_backend().compress(data),
    "lz4": _lz4_legacy,
    "lzop": make_lzop,
}


def _padded(data: bytes, to: int = 512) -> bytes:
    return data + bytes(-len(data) % to)


def _all(reader: archivey.ArchiveReader) -> dict[str, bytes | None]:
    return {
        member.name: stream.read() if stream is not None else None
        for member, stream in reader.stream_members()
    }


def test_archives_one_after_another_are_all_listed(tmp_path: Path) -> None:
    """Each archive's inode numbers are its own, so a link names a file of its own
    archive, and each may be another ASCII variant, after any zero padding."""
    first = _newc((b"early", _FILE, 7, 2, b"x"), (b"early-link", _FILE, 7, 2, b""))
    second = _newc((b"main-link", _FILE, 7, 2, b""), (b"main", _FILE, 7, 2, b"main"))
    third = _odc_member(b"old", b"old data", ino=1) + _odc_trailer()
    data = _padded(first) + second + bytes(3) + third + bytes(700)
    with open_archive(_archive(tmp_path, data)) as reader:
        assert [(m.name, m.link_target) for m in reader.members()] == [
            ("early", None),
            ("early-link", "early"),
            ("main", None),
            ("main-link", "main"),
            ("old", None),
        ]
        assert reader.read("old") == b"old data"
        assert reader.read("main-link") == b"main"
        assert reader.info.extra["cpio.variant"] == "newc"
        assert reader.cost.access_cost is archivey.cost.AccessCost.DIRECT
        assert reader.diagnostics.total_count == 0
    with open_archive(_archive(tmp_path, data + b"junk")) as reader:
        assert len(reader.members()) == 5
        (record,) = reader.diagnostics.retained
        assert record.code is DiagnosticCode.ARCHIVE_TRAILING_DATA
        assert isinstance(record.context, ArchiveEofContext)
        assert record.context.observed_bytes == 700


@pytest.mark.parametrize(
    "method",
    [
        "gzip",
        "bzip2",
        "xz",
        "lzma",
        "lzma-4k",
        pytest.param("lzop", marks=requires("archivey_compressors")),
        pytest.param("zstd", marks=requires_zstd()),
        pytest.param("lz4", marks=requires("lz4")),
    ],
)
@pytest.mark.parametrize("mode", ["file", "pipe"])
def test_an_initramfs_lists_its_compressed_main_archive(
    tmp_path: Path, method: str, mode: str
) -> None:
    """What Linux distributions write: CPU microcode in a plain archive, sometimes
    more plain ones, then the main archive, compressed."""
    main = b"main data " * 5000
    data = (
        _padded(_newc((b"microcode", _FILE, 1, 1, b"m")))
        + _padded(_newc((b"module.ko", _FILE, 1, 1, b"k")))
        + _COMPRESS[method](
            _newc((b"init", _FILE, 1, 1, main), (b"z", _FILE, 2, 1, b"z"))
        )
    )
    expected = {"microcode": b"m", "module.ko": b"k", "init": main, "z": b"z"}
    if mode == "pipe":
        with open_pipe(NonSeekableBytesIO(data)) as reader:
            assert _all(reader) == expected
        return
    with open_archive(_archive(tmp_path, data)) as reader:
        # The test's lzop stores its data as it is, trailer included, so the end of
        # that file looks plain (as a real one's does when its last block is stored).
        assert _cost(reader) == (_PLAIN_COST if method == "lzop" else _COMPRESSED_COST)
        assert [m.name for m in reader.members()] == list(expected)
        for name in ("z", "module.ko", "init", "microcode"):
            assert reader.read(name) == expected[name]
        assert _cost(reader) == _COMPRESSED_COST
        assert reader.diagnostics.total_count == 0


def test_a_compressed_archive_may_hold_several(tmp_path: Path) -> None:
    a, b = (_padded(_newc((name, _FILE, 1, 1, name))) for name in (b"a", b"b"))
    with open_archive(_archive(tmp_path, a + gzip.compress(b + a))) as reader:
        assert [m.name for m in reader.members()] == ["a", "b", "a"]


def test_what_follows_a_compressed_archive_is_reported(tmp_path: Path) -> None:
    a = _padded(_newc((b"a", _FILE, 1, 1, b"a")))
    b = gzip.compress(_newc((b"b", _FILE, 1, 1, b"b")))
    path = _archive(tmp_path, a + b + bytes(-len(b) % 4) + a)
    with open_archive(path) as reader:
        assert [m.name for m in reader.members()] == ["a", "b"]
        counts = reader.diagnostics.counts
    assert counts == {DiagnosticCode.ARCHIVE_TRAILING_DATA: 1}


def test_a_later_archive_that_is_damaged_fails_after_the_first(tmp_path: Path) -> None:
    first = _padded(_newc((b"early", _FILE, 1, 1, b"x")))
    main = _newc((b"main", _FILE, 1, 1, b"y" * 5000))
    for rest, error in (
        (gzip.compress(main)[:-30], TruncatedError),
        (gzip.compress(b"not a CPIO archive"), CorruptionError),
        (main[:-200], TruncatedError),
        (b"070701" + b"z" * 200, CorruptionError),
    ):
        names = []
        with (
            open_archive(_archive(tmp_path, first + rest)) as reader,
            pytest.raises(error) as raised,
        ):
            for member in reader:
                names.append(member.name)
        assert names[0] == "early"
        # The offsets of a compressed archive's errors are not the file's.
        compressed = rest[:2] == b"\x1f\x8b"
        notes = "".join(getattr(raised.value, "__notes__", []))
        assert (
            f"starts at offset {len(first)} of the CPIO data" in notes
        ) == compressed


def test_each_compressed_archive_around_the_damage_is_named(tmp_path: Path) -> None:
    cut = gzip.compress(_newc((b"late", _FILE, 1, 1, b"z"))[:50])
    middle = _padded(_newc((b"mid", _FILE, 1, 1, b"y" * 3000)))
    first = _padded(_newc((b"early", _FILE, 1, 1, b"x")))
    path = _archive(tmp_path, first + gzip.compress(middle + cut))
    names = []
    with open_archive(path) as reader, pytest.raises(TruncatedError) as raised:
        for member in reader:
            names.append(member.name)
    assert names == ["early", "mid"]
    # From the innermost out: each offset counts in the archive the next line names.
    assert len(first) != len(middle)
    assert [note.split(";")[0] for note in raised.value.__notes__] == [
        f"in a compressed archive that starts at offset {len(start)} of the CPIO data "
        f"around it"
        for start in (middle, first)
    ]


@pytest.mark.parametrize("variant", ["odc", "newc", "afio"])
def test_a_later_archive_starts_at_any_byte(tmp_path: Path, variant: str) -> None:
    """The search for the next archive may stop anywhere in its header."""
    first = _newc((b"early", _FILE, 7, 1, b"x"))
    second = {
        "odc": _odc_member(b"late", b"data", ino=1) + _odc_trailer(),
        "newc": _newc((b"late", _FILE, 8, 1, b"data")),
        "afio": _afio_large_member(b"late", b"data", ino=1, uid=1) + _odc_trailer(),
    }[variant]
    for zeros in range(120):
        with open_archive(_archive(tmp_path, first + bytes(zeros) + second)) as reader:
            assert [m.name for m in reader.members()] == ["early", "late"], zeros
            assert reader.read("late") == b"data"
            assert reader.diagnostics.total_count == 0


def test_the_padding_before_a_later_archive_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Up to 1 MiB of zeros, in reads of a header's size and not of a few bytes. What
    follows more zeros than that is not looked at, so it is not reported either."""
    first = _newc((b"early", _FILE, 7, 1, b"x"))
    second = _newc((b"late", _FILE, 8, 1, b"data"))
    reads = 0

    def counted(
        read: Callable[[ForwardStream, int], bytes],
    ) -> Callable[[ForwardStream, int], bytes]:
        def count(self: ForwardStream, size: int) -> bytes:
            nonlocal reads
            reads += 1
            return read(self, size)

        return count

    monkeypatch.setattr(ForwardStream, "read", counted(ForwardStream.read))
    monkeypatch.setattr(ForwardStream, "read1", counted(ForwardStream.read1))
    for zeros, names in (
        ((1 << 20) - 1, ["early", "late"]),
        (1 << 20, ["early"]),
        ((1 << 20) + 1, ["early"]),
    ):
        with open_archive(_archive(tmp_path, first + bytes(zeros) + second)) as reader:
            assert [m.name for m in reader.members()] == names
            assert reader.diagnostics.total_count == 0
    assert reads < 3 * ((1 << 20) // 64)


class _OneByte(io.RawIOBase):
    """A pipe that gives one byte to a read, whatever it asks for."""

    def __init__(self, data: bytes) -> None:
        self._data = io.BytesIO(data)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self._data.read(1) if len(buffer) else b""
        buffer[: len(data)] = data
        return len(data)


@pytest.mark.parametrize("kind", ["gzip", "xz", "lzma", "plain", "junk", "short-junk"])
@pytest.mark.parametrize("zeros", [0, 100])
def test_a_later_archive_that_arrives_a_byte_at_a_time(kind: str, zeros: int) -> None:
    """How much each read of a pipe gives does not change what is found."""
    second = _newc((b"late", _FILE, 8, 1, b"data"))
    later = {
        "plain": second,
        "junk": b"0707xx, not an archive",
        "short-junk": b"07",
    }.get(kind) or _COMPRESS[kind](second)
    data = _newc((b"early", _FILE, 7, 1, b"x")) + bytes(zeros) + later
    with open_pipe(_OneByte(data)) as reader:
        names = [member.name for member, _stream in reader.stream_members()]
        counts = reader.diagnostics.counts
    junk = kind.endswith("junk")
    assert names == (["early"] if junk else ["early", "late"])
    assert counts.get(DiagnosticCode.ARCHIVE_TRAILING_DATA, 0) == junk


def test_a_second_binary_archive_is_reported(tmp_path: Path) -> None:
    """Two bytes of magic do not tell a binary header from other data."""
    data = (DATA / "gnu-bin.cpio").read_bytes()
    with open_archive(_archive(tmp_path, data + data)) as reader:
        count = len(reader.members())
        counts = reader.diagnostics.counts
    with open_archive(_archive(tmp_path, data)) as reader:
        assert len(reader.members()) == count
    assert counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


def test_not_a_cpio_archive(tmp_path: Path) -> None:
    with pytest.raises(CorruptionError, match="No CPIO header"):
        open_archive(_archive(tmp_path, b"070799" + bytes(200)), format="cpio")
    with pytest.raises(TruncatedError, match="empty"):
        open_archive(_archive(tmp_path, b""), format="cpio")
    bad = bytearray((DATA / "gnu-newc.cpio").read_bytes())
    bad[6:14] = b"xxxxxxxx"
    with pytest.raises(CorruptionError, match="not a number"):
        open_archive(_archive(tmp_path, bytes(bad)), format="cpio")


@pytest.mark.parametrize(
    ("variant", "field"),
    [
        ("newc", b"0x000005"),
        ("newc", b"0X000005"),
        ("odc", b"0o000000005"),
        ("odc", b"0O000000005"),
    ],
)
def test_a_number_takes_no_base_prefix(
    tmp_path: Path, variant: str, field: bytes
) -> None:
    """``int()`` reads ``0x000005`` in base 16 as 5. GNU cpio calls such a field
    malformed, and 7-Zip reports a headers error."""
    if variant == "newc":
        member = newc_member("a", b"hello", 1)
        at = 6 + 6 * 8
    else:
        member = odc_member("a", b"hello", 1)
        at = 6 + 7 * 6 + 11 + 6
    assert int(member[at : at + len(field)], 16 if variant == "newc" else 8) == 5
    member = member[:at] + field + member[at + len(field) :]
    trailer = (newc_member if variant == "newc" else odc_member)("TRAILER!!!", b"", 0)
    with (
        pytest.raises(CorruptionError, match="not a number"),
        open_archive(_archive(tmp_path, member + trailer), format="cpio") as reader,
    ):
        reader.members()


def test_each_newc_name_in_one_inode_reads_the_bytes_stored_with_it(
    tmp_path: Path,
) -> None:
    """Two newc headers share a device and inode and both store data.

    Each name reads the bytes in its own header, as GNU cpio and 7-Zip
    extract them. A crc archive takes the same path.
    """
    data = _newc(
        (b"early", _FILE, 7, 2, b"EARLY"),
        (b"late", _FILE, 7, 2, b"LATE!!"),
    )
    with open_archive(_archive(tmp_path, data)) as reader:
        assert reader.read("early") == b"EARLY"
        assert reader.read("late") == b"LATE!!"


def test_a_later_odc_name_in_one_inode_links_by_its_size(tmp_path: Path) -> None:
    """odc stores the data with every name, and keeps 18 bits of the inode number: a
    later file whose data has another size is another file, and its later links name
    it. One with no data (afio leaves it out) links to the latest file."""
    data = b"".join(
        (
            _odc_member(b"first", b"FIRST", ino=7, nlink=2),
            _odc_member(b"other", b"LONGER DATA", ino=7, nlink=2),
            _odc_member(b"first-link", b"FIRST", ino=7, nlink=2),
            _odc_member(b"other-link", b"LONGER DATA", ino=7, nlink=2),
            _odc_member(b"empty-link", b"", ino=7, nlink=2),
            _odc_trailer(),
        )
    )
    with open_archive(_archive(tmp_path, data)) as reader:
        members = [(m.name, m.type, m.link_target) for m in reader.members()]
        assert reader.read("other") == reader.read("other-link") == b"LONGER DATA"
        assert reader.read("first-link") == b"FIRST"
    assert members == [
        ("first", MemberType.FILE, None),
        ("other", MemberType.FILE, None),
        ("first-link", MemberType.HARDLINK, "first"),
        ("other-link", MemberType.HARDLINK, "other"),
        ("empty-link", MemberType.HARDLINK, "other"),
    ]


@pytest.mark.parametrize("order", ["<", ">"], ids=["bin", "bin-be"])
def test_an_empty_binary_file_is_not_a_link_to_one_with_data(
    tmp_path: Path, order: str
) -> None:
    """binary stores the data with every name, and no writer leaves it out as afio does
    in odc, so an empty file is another file, whose later empty links name it."""

    def member(name: bytes, data: bytes, nlink: int = 2) -> bytes:
        stored = name + b"\0"
        # magic, dev, ino, mode, uid, gid, nlink, rdev, mtime (2), namesize, size (2)
        fields = (
            0o070707,
            0,
            7,
            _FILE,
            0,
            0,
            nlink,
            0,
            0,
            0,
            len(stored),
            0,
            len(data),
        )
        header = struct.pack(order + "13H", *fields)
        return b"".join(part + bytes(len(part) & 1) for part in (header, stored, data))

    raw = b"".join(
        (
            member(b"first", b"FIRST"),
            member(b"empty", b""),
            member(b"first-link", b"FIRST"),
            member(b"empty-link", b""),
            member(TRAILER, b"", nlink=1),
        )
    )
    with open_archive(_archive(tmp_path, raw)) as reader:
        assert [(m.name, m.link_target) for m in reader.members()] == [
            ("first", None),
            ("empty", None),
            ("first-link", "first"),
            ("empty-link", "empty"),
        ]
        assert reader.read("empty") == reader.read("empty-link") == b""
        assert reader.read("first-link") == b"FIRST"


@pytest.mark.parametrize("data", [b"", b"OTHER"], ids=["empty", "same-size"])
@pytest.mark.parametrize(
    "other",
    [{"uid": 1000}, {"mode": _FILE ^ 0o100}, {"nlink": 3}, {"mtime": 5}],
    ids=str,
)
def test_odc_files_whose_inodes_differ_are_not_links(
    tmp_path: Path, data: bytes, other: dict[str, int]
) -> None:
    """The names of one file share its owner, mode, link count and time too."""
    fields = {"ino": 7, "nlink": 2}
    raw = b"".join(
        (
            _odc_member(b"a", b"FIRST", **fields),
            _odc_member(b"b", data, **(fields | other)),
            _odc_member(b"b-link", data, **(fields | other)),
            _odc_member(b"a-link", b"", **fields),
            _odc_trailer(),
        )
    )
    with open_archive(_archive(tmp_path, raw)) as reader:
        assert [(m.name, m.link_target) for m in reader.members()] == [
            ("a", None),
            ("b", None),
            ("b-link", "b"),
            ("a-link", "a"),
        ]
        assert reader.read("b") == reader.read("b-link") == data
        assert reader.read("a-link") == b"FIRST"


def test_empty_newc_links_bind_to_the_data_name_around_them(tmp_path: Path) -> None:
    """With two names that carry data, an empty link held before or between them
    links to the first, and one after both links to the latest."""
    data = _newc(
        (b"pre", _FILE, 7, 5, b""),
        (b"early", _FILE, 7, 5, b"EARLY"),
        (b"mid", _FILE, 7, 5, b""),
        (b"late", _FILE, 7, 5, b"LATE!!"),
        (b"tail", _FILE, 7, 5, b""),
    )
    with open_archive(_archive(tmp_path, data)) as reader:
        members = {m.name: m for m in reader.members()}
        assert members["early"].type is MemberType.FILE
        assert members["late"].type is MemberType.FILE
        for name, target in (("pre", "early"), ("mid", "early"), ("tail", "late")):
            assert members[name].type is MemberType.HARDLINK
            assert members[name].link_target == target
        assert reader.read("tail") == b"LATE!!"


def test_too_many_held_links(tmp_path: Path) -> None:
    """Links held back for their data count toward max_members while they are held."""
    links = [(f"l{i}".encode(), _FILE, 7, 6, b"") for i in range(5)]
    data = _newc(*links, (b"data", _FILE, 7, 6, b"x"))
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_members=2)
    )
    with (
        pytest.raises(ResourceLimitError, match="waiting for their data"),
        open_archive(_archive(tmp_path, data), config=config) as reader,
    ):
        reader.members()


def test_held_links_count_with_the_members_listed_before_them(tmp_path: Path) -> None:
    """Three listed members and two held links are five, over max_members=4, though
    neither alone is. The archive is cut after the held links, so only a check made
    while they are held raises ResourceLimitError, not TruncatedError."""
    files = [(f"f{i}".encode(), _FILE, 10 + i, 1, b"x") for i in range(3)]
    links = [(f"l{i}".encode(), _FILE, 7, 3, b"") for i in range(2)]
    data = _without_trailer(_newc(*files, *links))
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_members=4)
    )
    with (
        pytest.raises(
            ResourceLimitError,
            match=r"max_members=4 \(counted 5 members, 2 of them CPIO hard links "
            "waiting for their data",
        ),
        open_archive(_archive(tmp_path, data), config=config) as reader,
    ):
        reader.members()


def test_held_link_names_count_toward_max_metadata_bytes(tmp_path: Path) -> None:
    """Held links' names count toward max_metadata_bytes while they are held, so a
    long run of them is refused as it is read, not once the data link arrives. The
    archive is cut after the held links, so only a check made while they are held
    raises ResourceLimitError; a check at release or at the trailer would surface
    TruncatedError instead."""
    links = [(b"%02d" % i + b"a" * 1000, _FILE, 7, 30, b"") for i in range(20)]
    data = _without_trailer(_newc(*links))
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_metadata_bytes=10_000)
    )
    with (
        pytest.raises(ResourceLimitError, match="max_metadata_bytes=10000"),
        open_archive(_archive(tmp_path, data), config=config) as reader,
    ):
        reader.members()


def test_held_link_names_count_with_the_members_listed_before_them(
    tmp_path: Path,
) -> None:
    """Listed names (8,000 bytes with their raw bytes) and held ones (3,000) are over
    10,000 together, though neither alone is: refused while the links are held,
    before the cut."""
    files = [(b"%d" % i + b"f" * 1999, _FILE, 10 + i, 1, b"x") for i in range(2)]
    links = [(b"%d" % i + b"l" * 749, _FILE, 7, 3, b"") for i in range(2)]
    data = _without_trailer(_newc(*files, *links))
    config = archivey.ArchiveyConfig(
        listing_limits=archivey.config.ListingLimits(max_metadata_bytes=10_000)
    )
    with (
        pytest.raises(
            ResourceLimitError,
            match=r"max_metadata_bytes=10000 \(retained \d+ bytes, \d+ of them for 2 "
            "CPIO hard links waiting for their data",
        ),
        open_archive(_archive(tmp_path, data), config=config) as reader,
    ):
        reader.members()


def test_links_still_held_when_the_walk_fails_stop_counting(tmp_path: Path) -> None:
    """A walk that ends on damage releases the links it still held: the listing's
    totals are those of the members it listed."""
    links = [(f"l{i}".encode(), _FILE, 7, 3, b"") for i in range(2)]
    data = _without_trailer(_newc((b"f", _FILE, 1, 1, b"x"), *links))
    with open_archive(_archive(tmp_path, data)) as reader:
        with pytest.raises(TruncatedError):
            reader.members()
        assert reader._usage.snapshot().listed_members == 1


def test_a_held_link_is_counted_once(tmp_path: Path) -> None:
    """A held link stops counting as held when it is listed: limits equal to what
    the listing holds are not crossed."""
    links = [(f"l{i}".encode(), _FILE, 7, 4, b"") for i in range(3)]
    path = _archive(tmp_path, _newc(*links, (b"data", _FILE, 7, 4, b"x")))
    with open_archive(path) as reader:
        members = reader.members()
    weight = sum(member_metadata_bytes(m) for m in members)
    assert len(members) == 4
    exact = archivey.config.ListingLimits(max_members=4, max_metadata_bytes=weight)
    config = archivey.ArchiveyConfig(listing_limits=exact)
    with open_archive(path, config=config) as reader:
        assert [m.name for m in reader.members()] == ["data", "l0", "l1", "l2"]
    under = archivey.config.ListingLimits(max_members=4, max_metadata_bytes=weight - 1)
    config = archivey.ArchiveyConfig(listing_limits=under)
    with pytest.raises(ResourceLimitError), open_archive(path, config=config) as reader:
        reader.members()


def test_a_held_link_keeps_its_stored_name(tmp_path: Path) -> None:
    """A held hard link is reported when its name is normalized, as any member is."""
    data = _newc((b"dir//weird", _FILE, 7, 2, b""), (b"plain", _FILE, 7, 2, b"x"))
    path = _archive(tmp_path, data)
    with open_archive(path) as reader:
        members = reader.members()
        counts = reader.diagnostics.counts
    assert [(m.name, m.type) for m in members] == [
        ("plain", MemberType.FILE),
        ("dir/weird", MemberType.HARDLINK),
    ]
    assert counts[DiagnosticCode.MEMBER_NAME_NORMALIZED] == 1
    strict = archivey.ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    with (
        pytest.raises(archivey.exceptions.DiagnosticRaisedError),
        open_archive(path, config=strict) as reader,
    ):
        reader.members()


_CHAR_DEVICE = 0o020644


def test_a_report_from_the_walk_step_at_open_is_sent_at_close(tmp_path: Path) -> None:
    """The walk takes its first step at open. A report on that member is held until
    the member is listed, so a reader closed without listing sends it at close.
    It is recorded, and a policy that raises on it does not raise from close."""
    data = _newc((b"./dev", _CHAR_DEVICE, 7, 1, b"xyz"))
    path = _archive(tmp_path, data)
    seen: list[archivey.Diagnostic] = []
    with open_archive(path, on_diagnostic=seen.append):
        assert seen == []
    assert [d.code for d in seen] == [DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA]
    # archivey listed no member, so the report names the member as stored.
    context = seen[0].context
    assert isinstance(context, SpecialFileDataContext)
    assert context.member_name == "./dev"
    assert context.member_id is None
    strict = archivey.ArchiveyConfig(
        diagnostic_policy=archivey.DiagnosticPolicy.STRICT,
    )
    seen.clear()
    with open_archive(path, config=strict, on_diagnostic=seen.append):
        pass
    assert [d.code for d in seen] == [DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA]


def test_a_report_made_while_listing_quotes_the_stored_name(tmp_path: Path) -> None:
    """The message quotes the member's name as the archive stores it; the context's
    ``member_name`` is the name the member is listed by
    (``docs/errors-and-diagnostics.md`` §Diagnostics)."""
    data = _newc((b"./dev", _CHAR_DEVICE, 7, 1, b"xyz"))
    with open_archive(_archive(tmp_path, data)) as reader:
        (member,) = reader.members()
    (report,) = [
        d
        for d in member.diagnostics
        if d.code is DiagnosticCode.MEMBER_SPECIAL_FILE_HAS_DATA
    ]
    assert member.name == "dev"
    assert isinstance(report.context, SpecialFileDataContext)
    assert report.context.member_name == "dev"
    assert "'./dev'" in report.message


def test_a_name_that_is_not_utf8_follows_encoding(tmp_path: Path) -> None:
    """CPIO declares no name encoding, so ``encoding=`` replaces the escape fallback."""
    path = _archive(tmp_path, _newc((b"caf\xe9.txt", _FILE, 1, 1, b"x")))
    with open_archive(path) as reader:
        assert [m.name for m in reader.members()] == ["caf\udce9.txt"]
    with open_archive(
        path, config=ArchiveyConfig(fallback_encoding="latin-1")
    ) as reader:
        assert [m.name for m in reader.members()] == ["café.txt"]


@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gz"])
def test_the_cost_follows_the_compression_layer(compressed: bool) -> None:
    """Plain CPIO is scanned and direct; inside a compressor, as a compressed TAR is."""
    data = (DATA / "gnu-newc.cpio").read_bytes()
    with open_archive(io.BytesIO(gzip.compress(data) if compressed else data)) as r:
        cost = r.info.cost
    assert (cost.listing_cost, cost.access_cost) == (
        (
            archivey.cost.ListingCost.REQUIRES_DECOMPRESSION,
            archivey.cost.AccessCost.SOLID,
        )
        if compressed
        else (
            archivey.cost.ListingCost.REQUIRES_SCANNING,
            archivey.cost.AccessCost.DIRECT,
        )
    )


_PLAIN_COST = (
    archivey.cost.ListingCost.REQUIRES_SCANNING,
    archivey.cost.AccessCost.DIRECT,
    False,
)
_COMPRESSED_COST = (
    archivey.cost.ListingCost.REQUIRES_DECOMPRESSION,
    archivey.cost.AccessCost.SOLID,
    True,
)


def _cost(reader: archivey.ArchiveReader) -> tuple[object, ...]:
    info = reader.info
    assert reader.cost == info.cost
    return (info.cost.listing_cost, info.cost.access_cost, info.is_solid)


def _drain(reader: archivey.ArchiveReader) -> None:
    """Read the archive to its end, or to the damage it ends in."""
    try:
        for _, stream in reader.stream_members():
            if stream is not None:
                stream.read()
    except (CorruptionError, TruncatedError):
        pass


_ONE = _newc((b"a", _FILE, 1, 1, b"a" * 300))


@pytest.mark.parametrize(
    ("data", "cost"),
    [
        *(
            pytest.param((DATA / name).read_bytes(), _PLAIN_COST, id=name)
            for name in sorted(p.name for p in DATA.glob("*.cpio"))
        ),
        pytest.param(_ONE, _PLAIN_COST, id="no-padding"),
        pytest.param(_ONE + bytes(40_000), _PLAIN_COST, id="long-padding"),
        pytest.param(_padded(_ONE) + _ONE, _PLAIN_COST, id="two-plain"),
        # On the costly side: nothing at the end says that the file is plain.
        pytest.param(_ONE + bytes(70_000), _COMPRESSED_COST, id="padding-past-tail"),
        pytest.param(_ONE + b"junk", _COMPRESSED_COST, id="junk"),
        pytest.param(_ONE[:-6], _COMPRESSED_COST, id="cut-in-the-trailer"),
        pytest.param(_ONE[:200], _COMPRESSED_COST, id="cut-in-the-data"),
        # A compressor may leave the trailer's name as it is, but not its header.
        pytest.param(
            _padded(_ONE) + gzip.compress(_ONE) + b"0" * 60 + b"TRAILER!!!\0\0",
            _COMPRESSED_COST,
            id="only-the-name",
        ),
    ],
)
@pytest.mark.parametrize("mode", ["path", "stream", "streaming", "salvage"])
def test_the_cost_is_right_at_the_open_and_stays(
    tmp_path: Path, data: bytes, cost: tuple[object, ...], mode: str
) -> None:
    """A caller may list a file only when that is cheap, so a cost that rises once
    the listing is under way comes too late."""
    source = _archive(tmp_path, data) if mode == "path" else io.BytesIO(data)
    config = SALVAGE if mode == "salvage" else None
    with open_archive(
        source, format="cpio", streaming=mode == "streaming", config=config
    ) as reader:
        assert _cost(reader) == cost
        _drain(reader)
        assert _cost(reader) == cost


class _SeekLog(io.RawIOBase):
    """A caller's stream that counts its reads near the end, with a length or without."""

    def __init__(self, data: bytes, known_size: bool) -> None:
        self._data = io.BytesIO(data)
        self._tail = len(data) - 64 * 1024
        self.far_reads = 0
        if known_size:
            self.size = len(data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._data.seek(offset, whence)

    def tell(self) -> int:
        return self._data.tell()

    def readinto(self, buffer: Any, /) -> int:
        self.far_reads += self.tell() >= self._tail
        return self._data.readinto(buffer)


@pytest.mark.parametrize("known_size", [True, False])
def test_the_end_is_read_once_and_only_where_the_size_is_known(
    known_size: bool,
) -> None:
    """Finding the end of a seekable stream of unknown size may cost a whole decode,
    so its cost follows the listing, as a pipe's does."""
    data = _padded(_ONE) + bytes(200_000) + gzip.compress(_ONE)
    source = _SeekLog(data, known_size)
    with open_archive(source, format="cpio") as reader:
        assert _cost(reader) == (_COMPRESSED_COST if known_size else _PLAIN_COST)
        assert source.far_reads == (1 if known_size else 0)
        reader.members()
        assert _cost(reader) == _COMPRESSED_COST


@pytest.mark.parametrize("claimed", [0, 1000, 100_352, 10**9])
@pytest.mark.parametrize("streaming", [False, True])
def test_a_size_the_caller_claims_does_not_move_the_end(
    claimed: int, streaming: bool
) -> None:
    first = _padded(_newc((b"a", _FILE, 1, 1, bytes(100_000))))
    assert len(first) == 100_352
    later = gzip.compress(random.Random(1).randbytes(100_000))
    source = _SeekLog(first + later, True)
    source.size = claimed
    with open_archive(source, format="cpio", streaming=streaming) as reader:
        assert _cost(reader) == _COMPRESSED_COST


def test_a_compressed_member_is_not_decoded_to_find_its_end(tmp_path: Path) -> None:
    """An image inside a ZIP: its end is known, but reading it decodes all of it."""
    data = _padded(_ONE) + gzip.compress(random.Random(1).randbytes(300_000))
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("initrd", data)
    with (
        open_archive(outer, seekable_members=True) as zipped,
        zipped.open("initrd") as member,
        open_archive(member, format="cpio") as reader,
    ):
        assert _cost(reader) == _PLAIN_COST


def test_from_a_pipe_the_cost_follows_the_listing() -> None:
    data = _padded(_ONE) + gzip.compress(_ONE)
    with open_pipe(NonSeekableBytesIO(data)) as reader:
        assert _cost(reader) == _PLAIN_COST
        _drain(reader)
        assert _cost(reader) == _COMPRESSED_COST


def test_hostile_headers(tmp_path: Path) -> None:
    def opened(data: bytes) -> None:
        with open_archive(_archive(tmp_path, data), format="cpio") as reader:
            reader.members()

    with pytest.raises(CorruptionError, match="not NUL-terminated"):
        opened(_newc((b"a", _FILE, 1, 1, b"x"), nul=False))
    with pytest.raises(CorruptionError, match="is crc, in a newc archive"):
        mixed = bytearray(_newc((b"a", _FILE, 1, 1, b"x"), (b"b", _FILE, 2, 1, b"y")))
        # The second header: 110 + "a\0" + pad (112), then the data and its pad (116).
        mixed[116:122] = b"070702"
        opened(bytes(mixed))
    long_name = bytearray(_newc((b"a", _FILE, 1, 1, b"x")))
    long_name[94:102] = b"%08X" % (MAX_NAME_BYTES + 1)
    with pytest.raises(CorruptionError, match=f"a name of {MAX_NAME_BYTES + 1} bytes"):
        opened(bytes(long_name))
    no_name = bytearray(_newc((b"a", _FILE, 1, 1, b"x")))
    no_name[94:102] = b"%08X" % 0
    with pytest.raises(CorruptionError, match="a name of 0 bytes"):
        opened(bytes(no_name))
    # The longest name that is read.
    opened(_newc((b"n" * (MAX_NAME_BYTES - 1), _FILE, 1, 1, b"x")))


def _odc_member(
    name: bytes,
    data: bytes,
    *,
    ino: int,
    mode: int = _FILE,
    uid: int = 0,
    nlink: int = 1,
    mtime: int = 0o1234567,
) -> bytes:
    stored = name + b"\0"
    fields = (0, ino, mode, uid, 0, nlink, 0, mtime, len(stored), len(data))
    widths = (6, 6, 6, 6, 6, 6, 6, 11, 6, 11)
    header = b"070707" + b"".join(
        b"%0*o" % (w, v) for w, v in zip(widths, fields, strict=True)
    )
    return header + stored + data


def _odc_trailer() -> bytes:
    return _odc_member(TRAILER, b"", ino=0)


def test_afio_large_headers(tmp_path: Path) -> None:
    """afio writes odc, but gives a member whose fields need it its large header
    (libarchive's test_read_format_cpio_afio has one such member, for a uid of
    65536): both kinds read in one archive, which stays odc."""
    data = (
        _odc_member(b"file1", b"0123456789abcdef\n", ino=1)
        + _afio_large_member(b"file2", b"0123456789abcdef\n", ino=2, uid=65536)
        + _odc_trailer()
    )
    data += bytes(-len(data) % 5120)  # afio's block size
    for source in (_archive(tmp_path, data), _Pipe(data)):
        with open_archive_or_pipe(
            source, **open_mode(source, streaming=True)
        ) as reader:
            got = [
                (m.name, m.uid, m.size, s.read()) for m, s in reader.stream_members()
            ]
            assert reader.info.extra["cpio.variant"] == "odc"
        assert got == [
            ("file1", 0, 17, b"0123456789abcdef\n"),
            ("file2", 65536, 17, b"0123456789abcdef\n"),
        ]
    with open_archive(_archive(tmp_path, data)) as reader:
        (_, second) = reader.members()
    assert second.modified == datetime.fromtimestamp(0x4B694A10, UTC)
    # An archive whose first member has the large header is found by its magic.
    first_large = _afio_large_member(b"big", b"x", ino=1, uid=1 << 20) + _odc_trailer()
    assert detect_format(io.BytesIO(first_large)).format == CPIO
    with open_archive(io.BytesIO(first_large)) as reader:
        assert [(m.name, m.uid) for m in reader.members()] == [("big", 1 << 20)]


@pytest.mark.parametrize("mtime", [0xFFFFFFFFFFFFFFFF, 10**12, 2**40])
def test_an_afio_time_past_the_datetime_range(mtime: int) -> None:
    """16 hexadecimal digits reach past what a datetime holds: no time, not a raw
    OverflowError or ValueError."""
    data = _afio_large_member(b"f", b"x", ino=1, uid=0, mtime=mtime) + _odc_trailer()
    with open_archive(io.BytesIO(data)) as reader:
        (member,) = reader.members()
    assert member.modified is None
    codes = [d.code for d in member.diagnostics]
    assert codes == [DiagnosticCode.MEMBER_TIMESTAMP_INVALID]


def test_an_unknown_file_type_is_listed_as_other_and_reported(tmp_path: Path) -> None:
    """File-type bits no Unix type uses: OTHER, the type recorded as ``"unknown"``,
    as every format records it, and reported."""
    data = _newc((b"odd", 0o030644, 1, 1, b""))
    with open_archive(_archive(tmp_path, data)) as reader:
        (member,) = reader.members()
    assert member.type is MemberType.OTHER
    assert member.extra["special_file_type"] == "unknown"
    codes = [d.code for d in member.diagnostics]
    assert codes == [DiagnosticCode.MEMBER_TYPE_UNKNOWN]


def test_afio_large_header_damage(tmp_path: Path) -> None:
    def opened(data: bytes) -> None:
        with open_archive(_archive(tmp_path, data), format="cpio") as reader:
            reader.members()

    good = _afio_large_member(b"a", b"x", ino=1, uid=1) + _odc_trailer()
    no_m = bytearray(good)
    no_m[30:31] = b"x"
    with pytest.raises(CorruptionError, match="no 'm' separator"):
        opened(bytes(no_m))
    bad_digit = bytearray(good)
    bad_digit[37:38] = b"g"  # in the uid field
    with pytest.raises(CorruptionError, match="the uid field"):
        opened(bytes(bad_digit))
    extra = _afio_large_member(b"a", b"x", ino=1, uid=1, xsize=4) + _odc_trailer()
    with pytest.raises(UnsupportedFeatureError, match="4 bytes of extra data"):
        opened(extra)


def test_the_reader_is_a_sequential_reader() -> None:
    assert issubclass(CpioReader, SequentialReader)


@pytest.mark.parametrize("sized", [True, False], ids=["sized", "unsized"])
def test_a_cut_inside_a_long_member_raises_while_listing(sized: bool) -> None:
    """A long skip that seeks checks that its end exists, also on a seekable source
    whose size is not known (see test_ar's test of the same name)."""
    data = _newc((b"small", _FILE, 1, 1, b"abc"), (b"big", _FILE, 2, 1, bytes(200_000)))
    data = data[: data.index(b"big\0") + 100_000]
    source = io.BytesIO(data) if sized else ShortReadBytesIO(data, max_chunk=1 << 20)
    with (
        open_archive(source, format="cpio") as reader,
        pytest.raises(TruncatedError, match="inside the 200000 bytes"),
    ):
        reader.members()


def _spanning_levels(data: bytes, *, streaming: bool) -> tuple[list, list]:
    """Each file's (verified, verifiable) as a pass reaches it, then after it."""
    during = []
    with open_archive(io.BytesIO(data), streaming=streaming) as reader:
        for member, stream in reader.stream_members():
            if stream is not None:
                during.append(member.verifiable)
                stream.read()
        after = [
            (m.verified, m.verifiable)
            for m in reader.members_report().members
            if m.is_file
        ]
    return during, after


_SPANNED = _newc((b"a", _FILE, 1, 1, b"first " * 400), (b"b", _FILE, 2, 1, b"x" * 9))
_V = archivey.types.Verification


def test_a_compressed_cpio_file_lists_at_the_codec_checksum_ceiling() -> None:
    # The outer gzip trailer covers every file: CHECKSUM is its ceiling before the
    # walk reaches the trailer, and both levels are CHECKSUM after.
    during, after = _spanning_levels(gzip.compress(_SPANNED), streaming=True)
    assert during == [_V.CHECKSUM, _V.CHECKSUM]
    assert after == [(_V.CHECKSUM, _V.CHECKSUM)] * 2


@pytest.mark.parametrize("streaming", [False, True])
def test_a_compressed_cpio_with_no_check_drops_the_ceiling(streaming: bool) -> None:
    # An xz stream with no check: no read can reach CHECKSUM, which is the format,
    # so the format adapter drops the ceiling to LENGTH.
    data = lzma.compress(_SPANNED, check=lzma.CHECK_NONE)
    with open_archive(io.BytesIO(data), streaming=streaming) as reader:
        assert reader.verify_all().failures == ()
        files = [m for m in reader.members_report().members if m.is_file]
    assert {(m.verified, m.verifiable) for m in files} == {(_V.LENGTH, _V.LENGTH)}


@pytest.mark.parametrize("streaming", [False, True])
def test_a_compressed_cpio_cut_in_its_footer_keeps_the_ceiling(
    streaming: bool,
) -> None:
    # Damage does not lower verifiable: the files stay below their CHECKSUM ceiling
    # and verify_all() returns them as failures.
    data = gzip.compress(_SPANNED)[:-6]
    with open_archive(io.BytesIO(data), streaming=streaming) as reader:
        failures = reader.verify_all().failures
        files = [m for m in reader.members_report().members if m.is_file]
    assert sorted(m.name for m, _e in failures) == ["a", "b"]
    assert {(m.verified, m.verifiable) for m in files} == {(_V.LENGTH, _V.CHECKSUM)}


def test_a_compressed_cpio_cut_in_its_footer_fails_after_listing_and_again() -> None:
    # Random access walks the listing once; the damage it found still fails the
    # files on every later verify_all().
    data = gzip.compress(_SPANNED)[:-6]
    with open_archive(io.BytesIO(data)) as reader:
        reader.members_report()
        for _ in range(2):
            failures = reader.verify_all().failures
            assert sorted(m.name for m, _e in failures) == ["a", "b"]


def test_archive_text_in_a_refusal_is_escaped_once() -> None:
    with pytest.raises(archivey.ArchiveyError) as info:
        cpio_module._number(b"\x1b[2K", 16, "filesize", 0)
    message = info.value.message
    assert "\x1b" not in message
    assert "\\x1b" in message and "\\\\x1b" not in message, message
