"""``reader.header_offset()`` and ``reader.data_layers()``: where a member is in the
archive. The oracles are ``zipfile`` and ``tarfile``, and the bytes at the span."""

from __future__ import annotations

import gzip
import io
import random
import struct
import tarfile
import zipfile
import zlib
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticCode,
    DiagnosticPolicy,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.config import SalvageLimits
from archivey.exceptions import DiagnosticRaisedError
from archivey.types import (
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    DataLayer,
    DataSpan,
)
from tests.conftest import requires
from tests.test_audit_zip import _patched_data_zip
from tests.test_tar_salvage import _reached_liar
from tests.zip_aes_fixture import build_aes_zip

TEXT = b"some text that deflates well, " * 200
NOISE = random.Random(7).randbytes(5000)
FILES = {"a.txt": TEXT, "b.bin": NOISE, "empty": b"", "dir/c.txt": TEXT[::-1]}


class _Unseekable(io.BytesIO):
    """Makes ``zipfile`` write data descriptors."""

    def seekable(self) -> bool:
        return False

    def seek(self, *args: Any) -> int:
        raise io.UnsupportedOperation("seek")

    def tell(self) -> int:
        raise io.UnsupportedOperation("tell")


def make_zip(
    out: io.BytesIO | None = None, method: int = zipfile.ZIP_DEFLATED
) -> bytes:
    out = io.BytesIO() if out is None else out
    with zipfile.ZipFile(out, "w", method) as zf:
        for name, data in FILES.items():
            zf.writestr(name, data)
    return out.getvalue()


def make_tar(format: int = tarfile.GNU_FORMAT, long_name: str = "n" * 150) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=format) as tf:
        for name, data in {**FILES, long_name: NOISE}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1_700_000_000
            tf.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _decompressing(data: bytes) -> gzip.GzipFile:
    """``data`` as a file object that seeks and does not know its size."""
    return gzip.GzipFile(fileobj=io.BytesIO(gzip.compress(data)))


def open_bytes(data: bytes, **kwargs: Any) -> ArchiveReader:
    return archivey.open_archive(io.BytesIO(data), **kwargs)


class _Run(NamedTuple):
    offset: int
    size: int


def run_of(reader: ArchiveReader, member: str | ArchiveMember) -> _Run | None:
    """The one run of the one layer of ``member``, or ``None`` without layers."""
    layers = reader.data_layers(member)
    if not layers:
        return None
    (layer,) = layers
    (run,) = layer.runs
    assert run.offset is not None
    return _Run(run.offset, run.size)


def check_zip(data: bytes, reader: ArchiveReader) -> None:
    """Every span holds the member's data, and every offset a local header."""
    for member in reader.members():
        span = run_of(reader, member)
        assert span is not None
        raw = data[span.offset : span.offset + span.size]
        assert len(raw) == span.size == member.compressed_size
        if member.compression[0].algo is CompressionAlgorithm.DEFLATE:
            raw = zlib.decompress(raw, -15)
        assert raw == FILES[member.name]
        offset = reader.header_offset(member)
        assert offset is not None
        assert data[offset : offset + 4] == b"PK\x03\x04"
        name_len, extra_len = struct.unpack_from("<HH", data, offset + 26)
        assert offset + 30 + name_len + extra_len == span.offset


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_zip(method: int) -> None:
    data = make_zip(method=method)
    with open_bytes(data) as reader, zipfile.ZipFile(io.BytesIO(data)) as zf:
        check_zip(data, reader)
        for info in zf.infolist():
            assert reader.header_offset(info.filename) == info.header_offset


def method(algo: CompressionAlgorithm) -> tuple[CompressionMethod, ...]:
    return (CompressionMethod(algo),)


def test_what_the_layer_says() -> None:
    """The methods are the member's, and the size is what undoing them gives."""
    deflated, stored = make_zip(), make_zip(method=zipfile.ZIP_STORED)
    for data, methods in (
        (deflated, method(CompressionAlgorithm.DEFLATE)),
        (stored, method(CompressionAlgorithm.STORED)),
        (make_tar(), method(CompressionAlgorithm.STORED)),
    ):
        with open_bytes(data) as reader:
            run = run_of(reader, "a.txt")
            assert run is not None
            assert reader.data_layers("a.txt") == (
                DataLayer((DataSpan(run.offset, run.size),), methods, len(TEXT)),
            )


def test_zip_layer_has_the_method_a_read_decodes() -> None:
    """The local header's, where the directory names another."""
    data = bytearray(make_zip())
    struct.pack_into("<H", data, data.index(b"PK\x01\x02") + 10, zipfile.ZIP_BZIP2)
    with open_bytes(bytes(data)) as reader:
        member = reader.members()[0]
        assert member.compression == method(CompressionAlgorithm.BZIP2)
        layers = reader.data_layers(member)
        assert layers is not None
        assert layers[0].methods == method(CompressionAlgorithm.DEFLATE)
        assert reader.read(member) == TEXT


def test_zip_aes_layer() -> None:
    """AES is a flag and not a method, and its salt and check value are in the run."""
    path = Path(__file__).parent / "fixtures/external/aes_ae1_pyzipper036.zip"
    with archivey.open_archive(path) as reader:
        (member,) = reader.members()
        layers = reader.data_layers(member)
        assert layers is not None
        (layer,) = layers
        assert layer.is_encrypted
        assert layer.methods == member.compression
        assert layer.methods == method(CompressionAlgorithm.DEFLATE)
        assert (layer.size, layer.runs[0].size) == (member.size, member.compressed_size)


def test_zip_data_descriptors() -> None:
    data = make_zip(_Unseekable())
    assert b"PK\x07\x08" in data
    with open_bytes(data) as reader:
        check_zip(data, reader)


def test_zip64_sizes() -> None:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf,
        zf.open("a.txt", "w", force_zip64=True) as f,
    ):
        f.write(TEXT)
    with open_bytes(out.getvalue()) as reader:
        check_zip(out.getvalue(), reader)


@pytest.mark.parametrize(
    "stub", [b"#!/bin/sh\nexit 0\n", b"MZ" + bytes(3000)], ids=["script", "exe"]
)
@pytest.mark.parametrize("counted", [True, False])
def test_zip_with_data_in_front(stub: bytes, counted: bool) -> None:
    """The offsets count the data in front, whether or not the ZIP's own do."""
    if counted:
        out = io.BytesIO(stub)
        with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as zf:
            for name, content in FILES.items():
                zf.writestr(name, content)
        data = out.getvalue()
        assert data.startswith(stub)
    else:
        data = stub + make_zip()
    for kwargs in ({}, {"format": "zip"}):
        with open_bytes(data, **kwargs) as reader:
            check_zip(data, reader)


def test_zip_that_lost_bytes_between_the_members_and_the_directory() -> None:
    """The members before the damage sit at their stored offsets, and the ones after
    it do not; each offset is where the header is."""
    whole = make_zip(method=zipfile.ZIP_STORED)
    with open_bytes(whole) as reader:
        span = run_of(reader, "b.bin")
        assert span is not None
    at = span.offset + 100
    data = whole[:at] + whole[at + 50 :]
    with open_bytes(data) as reader:
        for name in ("a.txt", "dir/c.txt"):
            offset, found = reader.header_offset(name), run_of(reader, name)
            assert offset is not None and found is not None
            assert data[offset : offset + 4] == b"PK\x03\x04"
            assert data[found.offset : found.offset + found.size] == FILES[name]


def test_zip_directory_in_another_order_than_the_data() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in FILES.items():
            zf.writestr(name, content)
        zf.filelist.reverse()
    with open_bytes(out.getvalue()) as reader:
        check_zip(out.getvalue(), reader)


def test_zip_folders_and_symlinks() -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("folder/", b"")
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        zf.writestr(link, "target")
    data = out.getvalue()
    with open_bytes(data) as reader:
        assert reader.data_layers("folder/") == ()
        assert reader.header_offset("folder/") == 0
        span = run_of(reader, "link")
        assert span is not None
        assert data[span.offset : span.offset + span.size] == b"target"


def test_encrypted_zip_span_needs_no_password_and_holds_the_header() -> None:
    body = bytes(12) + b"secret"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("s", body)
    data = bytearray(out.getvalue())
    for signature, flags, size in ((b"PK\x03\x04", 6, 22), (b"PK\x01\x02", 8, 24)):
        at = data.index(signature)
        data[at + flags] |= 1
        struct.pack_into("<I", data, at + size, 6)
    with open_bytes(bytes(data)) as reader:
        layers = reader.data_layers("s")
        assert layers is not None and layers[0].is_encrypted
        span = run_of(reader, "s")
        assert span is not None
        assert data[span.offset : span.offset + span.size] == body


def test_zip_bad_local_header() -> None:
    data = bytearray(make_zip())
    data[0:4] = b"XXXX"
    with open_bytes(bytes(data), format="zip") as reader:
        with pytest.raises(CorruptionError) as caught:
            run_of(reader, "a.txt")
        assert caught.value.member_name == "a.txt"
        assert run_of(reader, "b.bin") is not None


def test_zip_span_into_the_next_member_is_refused() -> None:
    data = bytearray(make_zip(method=zipfile.ZIP_STORED))
    at = data.index(b"PK\x01\x02")
    struct.pack_into("<II", data, at + 20, len(TEXT) + 500, len(TEXT) + 500)
    with (
        open_bytes(bytes(data)) as reader,
        pytest.raises(CorruptionError, match="[Oo]verlap"),
    ):
        run_of(reader, "a.txt")


def test_zip_offset_outside_the_archive() -> None:
    data = bytearray(make_zip())
    at = data.index(b"PK\x01\x02")
    struct.pack_into("<I", data, at + 42, 0xFFFFFF0)
    with open_bytes(bytes(data)) as reader:
        for call in (reader.header_offset, reader.data_layers, reader.read):
            with pytest.raises(CorruptionError, match="offset"):
                call("a.txt")


def test_zip_span_past_the_end_beside_a_header_offset_past_the_end() -> None:
    # The other member's offset, past the directory, is no bound for the first.
    data = bytearray(make_zip())
    first = data.index(b"PK\1\2")
    second = data.index(b"PK\1\2", first + 4)
    struct.pack_into("<I", data, first + 20, 2 * len(data))
    for _ in range(3):
        struct.pack_into("<I", data, second + 42, 10 * len(data))
        second = data.find(b"PK\1\2", second + 4)
    with open_bytes(bytes(data)) as reader:
        with pytest.raises(CorruptionError, match="Overlapped entries"):
            run_of(reader, "a.txt")
        with pytest.raises(CorruptionError):
            reader.open("a.txt")


@pytest.mark.parametrize("seed", range(4))
def test_damaged_zip_raises_only_archivey_errors(seed: int) -> None:
    """A span that is returned is inside the file, and holds what ``read()`` reads."""
    rng = random.Random(seed)
    whole = make_zip()
    for _ in range(60):
        data = bytearray(whole)
        for _ in range(rng.randrange(1, 4)):
            data[rng.randrange(len(data))] = rng.randrange(256)
        if rng.random() < 0.3:
            del data[rng.randrange(len(data)) :]
        config = ArchiveyConfig(salvage=SalvageLimits() if rng.random() < 0.3 else None)
        try:
            reader = open_bytes(bytes(data), format="zip", config=config)
        except archivey.ArchiveyError:
            continue
        with reader:
            for member in reader.members_report().members:
                try:
                    span = run_of(reader, member)
                    offset = reader.header_offset(member)
                except archivey.ArchiveyError:
                    with pytest.raises(archivey.ArchiveyError):
                        reader.read(member)
                    continue
                assert offset is not None and 0 <= offset < len(data)
                if span is not None:
                    assert offset < span.offset
                    assert span.offset + span.size <= len(data)


def test_zip_member_salvage_found_past_the_end() -> None:
    """A member with no directory entry whose data the file does not hold."""
    whole = make_zip(method=zipfile.ZIP_STORED)
    with open_bytes(whole) as reader:
        span = run_of(reader, "dir/c.txt")
        assert span is not None
    cut = whole[: span.offset + 10]
    with open_bytes(cut, config=ArchiveyConfig(salvage=SalvageLimits())) as reader:
        members = {m.name: m for m in reader.members_report().members}
        assert run_of(reader, members["a.txt"]) is not None
        with pytest.raises(CorruptionError):
            run_of(reader, members["dir/c.txt"])


def test_zip_reads_one_header_for_a_span_and_none_for_an_offset() -> None:
    source = io.BytesIO(make_zip())
    read: list[int] = []
    with archivey.open_archive(
        source, on_source_read=lambda p: read.append(p.bytes_read), source_read_step=1
    ) as reader:
        members = reader.members()
        source_read = read[-1]
        for member in members:
            reader.header_offset(member)
        assert read[-1] == source_read
        run_of(reader, "b.bin")
        assert read[-1] - source_read < 200


@pytest.mark.parametrize("format", [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT])
@pytest.mark.parametrize("decoded", [False, True])
def test_tar(format: int, decoded: bool) -> None:
    """As ``tarfile``, long names and PAX headers included, also over a stream that
    decompresses the TAR."""
    data = make_tar(format)
    source: Any = io.BytesIO(data)
    if decoded:
        source = archivey.open_stream(io.BytesIO(gzip.compress(data)), seekable=True)
    with (
        source,
        archivey.open_archive(source) as reader,
        tarfile.open(fileobj=io.BytesIO(data)) as tf,
    ):
        infos = tf.getmembers()
        assert any(i.offset_data - i.offset > 512 for i in infos)
        for member, info in zip(reader.members(), infos, strict=True):
            assert reader.header_offset(member) == info.offset
            span = run_of(reader, member)
            assert span == _Run(info.offset_data, info.size)
            assert data[span.offset : span.offset + span.size] == reader.read(member)


def test_tar_members_without_data_of_their_own() -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        info = tarfile.TarInfo("f")
        info.size = len(TEXT)
        tf.addfile(info, io.BytesIO(TEXT))
        for name, kind in (
            ("dir", tarfile.DIRTYPE),
            ("sym", tarfile.SYMTYPE),
            ("hard", tarfile.LNKTYPE),
            ("fifo", tarfile.FIFOTYPE),
        ):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, "f"
            tf.addfile(info)
    with open_bytes(out.getvalue()) as reader:
        for member in reader.members()[1:]:
            assert reader.data_layers(member) == ()
            assert reader.header_offset(member) is not None


def test_tar_sparse_file() -> None:
    """The stored bytes are not the file's, and the map's blocks are not a header."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo("s")
        info.size = 4
        info.pax_headers = {
            "GNU.sparse.size": "8",
            "GNU.sparse.map": "4,4",
            "GNU.sparse.numblocks": "1",
        }
        tf.addfile(info, io.BytesIO(b"data"))
    with open_bytes(out.getvalue()) as reader:
        assert reader.read("s") == b"\0\0\0\0data"
        assert reader.data_layers("s") is None
        assert reader.header_offset("s") == 0


@pytest.mark.parametrize("salvage", [None, SalvageLimits()])
def test_compressed_tar_gives_no_offsets(salvage: SalvageLimits | None) -> None:
    """They would count in the decompressed TAR, not in the file that was opened."""
    config = ArchiveyConfig(salvage=salvage)
    with open_bytes(gzip.compress(make_tar()), config=config) as reader:
        for member in reader.members():
            assert reader.data_layers(member) is None
            assert reader.header_offset(member) is None
    with open_bytes(make_tar(), config=config) as reader:
        assert run_of(reader, "a.txt") is not None


@pytest.mark.parametrize("size_known", [True, False])
def test_cut_tar(size_known: bool) -> None:
    """The last member's data is not all there; the ones before it are found."""
    data = make_tar()
    with open_bytes(data) as reader:
        span = run_of(reader, "dir/c.txt")
        assert span is not None
    whole_end = span.offset + span.size
    for end, is_whole in ((whole_end - 1, False), (whole_end, True)):
        cut = data[:end]
        source: Any = io.BytesIO(cut) if size_known else _decompressing(cut)
        with archivey.open_archive(source) as reader:
            members = reader.members_report().members
            assert members[-1].name == "dir/c.txt"
            for member in members[:-1]:
                assert run_of(reader, member) is not None
            if is_whole:
                assert run_of(reader, members[-1]) == span
            else:
                with pytest.raises(TruncatedError):
                    run_of(reader, members[-1])


@pytest.mark.parametrize("concurrent", [False, True])
def test_cut_tar_of_unknown_size_with_a_member_stream_open(concurrent: bool) -> None:
    """Only the last member's ``data_span()`` reads the archive, so only it counts as
    a second open while a member stream is open."""
    data = make_tar()
    with open_bytes(data) as reader:
        span = run_of(reader, "dir/c.txt")
        assert span is not None
    source = _decompressing(data[: span.offset + 10])
    with archivey.open_archive(source, concurrent_operations=concurrent) as reader:
        members = reader.members_report().members
        assert members[-1].name == "dir/c.txt"
        with reader.open(members[0]) as stream:
            assert stream.read(5) == TEXT[:5]
            assert run_of(reader, members[1]) is not None
            assert reader.header_offset(members[-1]) is not None
            with pytest.raises(TruncatedError if concurrent else ArchiveyUsageError):
                run_of(reader, members[-1])
            assert stream.read() == TEXT[5:]
        with pytest.raises(TruncatedError):
            run_of(reader, members[-1])


def test_tar_span_reports_a_damaged_header_as_open_does() -> None:
    data = bytearray(make_tar())
    with open_bytes(bytes(data)) as reader:
        offset = reader.header_offset("b.bin")
        span = run_of(reader, "b.bin")
    assert offset is not None
    data[offset + 150] ^= 1  # a digit of the header's checksum
    code = DiagnosticCode.MEMBER_HEADER_DAMAGED
    with open_bytes(bytes(data)) as reader:
        member = {m.name: m for m in reader.members_report().members}["b.bin"]
        assert reader.header_offset(member) == offset
        assert reader.diagnostics.counts.get(code, 0) == 0
        assert run_of(reader, member) == span
        assert reader.diagnostics.counts[code] == 1
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with open_bytes(bytes(data), config=strict) as reader:
        member = {m.name: m for m in reader.members_report().members}["b.bin"]
        for call in (reader.open, reader.data_layers):
            with pytest.raises(DiagnosticRaisedError, match="failed its checksum"):
                call(member)


def _parts(data: bytes, tmp_path: Path, name: str) -> Path:
    """``data`` cut in two files, not on a block boundary; the first one's path."""
    first, second = (tmp_path / f"{name}{number}" for number in (1, 2))
    first.write_bytes(data[:7000])
    second.write_bytes(data[7000:])
    return first


def test_archive_in_several_files(tmp_path: Path) -> None:
    """An offset does not say which file."""
    for name, data in (("a.zip.00", make_zip()), ("a.tar.part", make_tar())):
        with archivey.open_archive(_parts(data, tmp_path, name)) as reader:
            assert reader.read("a.txt") == TEXT
            assert reader.data_layers("a.txt") is None
            assert reader.header_offset("a.txt") is None


@pytest.mark.parametrize("name", ["x", "folder/"])
def test_zip_in_several_files_cut_inside_a_members_data(
    tmp_path: Path, name: str
) -> None:
    """``None``, as for any member with data there, not the error of the cut."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("big", bytes(8000))
        zf.writestr("empty/", b"")
        start = zf.fp.tell()  # ty: ignore
        zf.writestr(name, b"abcdef")
    data = out.getvalue()[: start + 30 + len(name) + 3]
    path = _parts(data, tmp_path, "cut.zip.00")
    with archivey.open_archive(path) as reader:
        _, empty, cut = reader.members_report().members
        assert reader.data_layers(empty) == ()
        assert reader.header_offset(cut) is None
        assert reader.data_layers(cut) is None
        if name == "x":
            with pytest.raises(TruncatedError):
                reader.read(cut)


def test_zip_empty_file_has_bytes_of_its_own() -> None:
    """A deflated empty file is two stored bytes that decode to none."""
    with open_bytes(make_zip()) as reader:
        layers = reader.data_layers("empty")
        assert layers is not None
        assert (layers[0].size, layers[0].runs[0].size) == (0, 2)


def test_file_object_opened_part_way() -> None:
    """The offsets count from where the object stood."""
    for data in (make_zip(), make_tar()):
        source = io.BytesIO(b"x" * 700 + data)
        source.seek(700)
        with archivey.open_archive(source) as reader:
            assert reader.header_offset("a.txt") == 0


def test_other_formats_answer_none(tmp_path: Path) -> None:
    (tmp_path / "f").write_bytes(TEXT)
    with archivey.open_archive(tmp_path) as reader:
        assert reader.data_layers("f") is None
        assert reader.header_offset("f") is None
    with open_bytes(gzip.compress(TEXT)) as reader:
        member = reader.members()[0]
        assert reader.data_layers(member) is None
        assert reader.header_offset(member) is None


def test_usage() -> None:
    data = make_zip()
    reader = open_bytes(data)
    member = reader.members()[1]
    with open_bytes(data) as other:
        foreign = other.members()[0]
    for call in (reader.header_offset, reader.data_layers):
        assert call(member) == call(member.name) == call(member.replace(name="new"))
        with pytest.raises(KeyError):
            call("missing")
        with pytest.raises(ArchiveyUsageError, match="does not belong"):
            call(foreign)
        with pytest.raises(ArchiveyUsageError, match="takes a member name"):
            call(0)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]
        # Beside an open member stream, but not inside a pass.
        with reader.open(member) as stream:
            stream.read(10)
            assert call(member) is not None
            assert stream.read() == NOISE[10:]
        with reader.stream_members() as members:
            next(members)
            with pytest.raises(ArchiveyUsageError):
                call(member)
    reader.close()
    with pytest.raises(ArchiveyUsageError):
        run_of(reader, member)
    streaming = archivey.open_archive(io.BytesIO(data), streaming=True)
    with streaming, pytest.raises(ArchiveyUsageError, match="streaming"):
        run_of(streaming, "a.txt")  # type: ignore[attr-defined]  # pyrefly: ignore[missing-attribute]  # ty: ignore[unresolved-attribute]


def test_hot_path_keeps_no_header_offset_for_a_plain_member() -> None:
    """A plain member's offset is worked out, so a listing stores nothing for it."""
    with open_bytes(make_tar()) as reader:
        firsts = [m._raw.first_header is None for m in reader.members()]  # type: ignore[union-attr]
    assert firsts == [True, True, True, True, False]


def test_tar_offset_after_a_global_pax_header() -> None:
    """A global header is no member's own: ``tarfile`` starts the member after it. A
    member's own PAX header is the member's, also when a global one is before it."""
    out = io.BytesIO()
    with tarfile.open(
        fileobj=out, mode="w", format=tarfile.PAX_FORMAT, pax_headers={"comment": "x"}
    ) as tf:
        for name in ("a", "n" * 150):
            tf.addfile(tarfile.TarInfo(name))
    first = out.getvalue()
    # The global header is before the member with a header of its own, too.
    second = io.BytesIO()
    with tarfile.open(
        fileobj=second,
        mode="w",
        format=tarfile.PAX_FORMAT,
        pax_headers={"comment": "x"},
    ) as tf:
        tf.addfile(tarfile.TarInfo("n" * 150))
    for data in (first, second.getvalue()):
        with tarfile.open(fileobj=io.BytesIO(data)) as tf, open_bytes(data) as reader:
            infos = tf.getmembers()
            assert infos[0].offset == 1024
            assert [reader.header_offset(m) for m in reader] == [
                info.offset for info in infos
            ]


@pytest.mark.parametrize("decoded", [False, True])
def test_tar_member_salvage_found_that_runs_past_the_end(decoded: bool) -> None:
    """A member that is not the last one listed can claim data past the end, where
    salvage goes on inside it."""
    data = _reached_liar(8 << 20)
    source = _decompressing(data) if decoded else io.BytesIO(data)
    config = ArchiveyConfig(salvage=SalvageLimits())
    with archivey.open_archive(source, config=config) as reader:
        members = {m.name: m for m in reader.members_report().members}
        assert list(members)[-1] != "liar"
        with pytest.raises(TruncatedError):
            reader.read(members["liar"])
        with pytest.raises(TruncatedError):
            reader.data_layers(members["liar"])
        for name in ("m0", "t0", "t2"):
            span = run_of(reader, members[name])
            assert span is not None
            assert data[span.offset : span.offset + span.size] == reader.read(
                members[name]
            )


def test_zip_patched_data_is_refused_as_open_refuses_it() -> None:
    data = _patched_data_zip(TEXT)
    with open_bytes(data) as reader:
        (member,) = reader.members()
        with pytest.raises(UnsupportedFeatureError, match="patched"):
            reader.open(member)
        with pytest.raises(UnsupportedFeatureError, match="patched"):
            reader.data_layers(member)
        assert reader.header_offset(member) == 0


def test_positions_need_no_password_for_another_members_link_target() -> None:
    """Listing resolves links, and a symlink's target can be encrypted data. Where
    another member sits does not depend on it."""
    asked: list[object] = []

    def provider(request: object) -> None:
        asked.append(request)

    path = Path(__file__).parent / "fixtures/sevenzip/encrypted_link.zip"
    with archivey.open_archive(path, password=provider) as reader:
        assert reader.data_layers("a.txt")
        assert reader.header_offset("a.txt") is not None
        assert reader.data_layers("b_link")
        assert asked == []
        with pytest.raises(KeyError):
            reader.data_layers("missing")
        # The listing is still finished as it always is.
        reader.members()
        assert asked


def test_zip_folder_of_unknown_size_is_not_said_to_be_empty() -> None:
    out = _Unseekable()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("folder/", b"some bytes")
    data = out.getvalue()
    cut = data[: data.index(b"PK\x07\x08")]
    with open_bytes(cut, config=ArchiveyConfig(salvage=SalvageLimits())) as reader:
        (member,) = reader.members_report().members
        with pytest.raises((CorruptionError, TruncatedError)):
            reader.data_layers(member)
        assert reader.header_offset(member) == 0


@pytest.mark.parametrize("stub", [b"", b"#!/bin/sh\nexit\n"])
def test_zip_cut_inside_a_members_data_still_says_where_its_header_is(
    stub: bytes,
) -> None:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("whole", b"abcdef")
        zf.writestr("x", b"abcdef")
        start = zf.getinfo("x").header_offset
    data = stub + out.getvalue()[: start + 30 + 1 + 3]
    with open_bytes(data, format=ArchiveFormat.ZIP) as reader:
        whole, cut = reader.members_report().members
        assert reader.header_offset(whole) == len(stub)
        assert reader.header_offset(cut) == len(stub) + start
        with pytest.raises(TruncatedError):
            reader.data_layers(cut)


@requires("cryptography")
def test_zip_aes_folder_has_the_method_of_its_data() -> None:
    data = build_aes_zip([(b"empty-dir/", b"")], password=b"pw")
    with open_bytes(data) as reader:
        layers = reader.data_layers("empty-dir/")
        assert layers is not None
        (layer,) = layers
        assert layer.methods == method(CompressionAlgorithm.DEFLATE)
        assert layer.is_encrypted
