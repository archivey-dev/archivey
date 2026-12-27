"""``read(member, max_bytes=)``: the whole member, or ``ResourceLimitError``."""

from __future__ import annotations

import bz2
import gzip
import io
import os
import tarfile
import tracemalloc
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import (
    ArchiveyConfig,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
)
from archivey.config import PartialDataRecovery
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from tests.zipcrypto import build_zipcrypto_zip

DATA = bytes(range(256)) * 40


@pytest.fixture(params=["zip", "tar", "tar.gz", "gz", "bz2"])
def archive(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """An archive whose one file is ``data.bin``; ``bz2`` records no size for it."""
    kind = request.param
    path = tmp_path / f"data.bin.{kind}"
    if kind == "zip":
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.bin", DATA)
    elif kind.startswith("tar"):
        with tarfile.open(path, "w:gz" if kind == "tar.gz" else "w") as tf:
            info = tarfile.TarInfo("data.bin")
            info.size = len(DATA)
            tf.addfile(info, io.BytesIO(DATA))
    else:
        compress = gzip.compress if kind == "gz" else bz2.compress
        path.write_bytes(compress(DATA))
    return path


@pytest.mark.parametrize("cap", [len(DATA), len(DATA) + 1, 1 << 62])
def test_a_member_within_the_cap_is_returned_whole(archive: Path, cap: int) -> None:
    with archivey.open_archive(archive) as reader:
        (member,) = reader.members()
        assert reader.read(member, max_bytes=cap) == DATA


@pytest.mark.parametrize("cap", [0, 1, len(DATA) - 1])
def test_a_member_over_the_cap_raises(archive: Path, cap: int) -> None:
    with archivey.open_archive(archive) as reader:
        (member,) = reader.members()
        with pytest.raises(ResourceLimitError, match=f"max_bytes={cap}") as raised:
            reader.read(member, max_bytes=cap)
        assert raised.value.member_name == member.name
        # The refusal leaves the reader usable.
        assert reader.read(member) == DATA


def test_a_recorded_size_over_the_cap_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.bin", DATA)

    def no_read(self: object, *args: Any) -> bytes:
        raise AssertionError("the member was read")

    monkeypatch.setattr(ArchiveStreamImpl, "read", no_read)
    with (
        archivey.open_archive(path) as reader,
        pytest.raises(ResourceLimitError, match=f"{len(DATA)} bytes"),
    ):
        reader.read("data.bin", max_bytes=100)


@pytest.mark.parametrize("size", [300, 65_536, 70_000])
@pytest.mark.parametrize("by_link", [False, True])
def test_a_recorded_size_over_the_cap_is_refused_before_the_source_is_read(
    size: int, by_link: bool
) -> None:
    """The open of a small ZIP file reads all its data."""
    reads: list[int | None] = []

    class Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            reads.append(size)
            return super().read(size)

    source = Source()
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.bin", os.urandom(size))
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        zf.writestr(link, "data.bin")
    source.seek(0)
    name = "link" if by_link else "data.bin"
    with archivey.open_archive(source) as reader:
        reader.members()
        reads.clear()
        with pytest.raises(ResourceLimitError, match=f"{size} bytes") as raised:
            reader.read(name, max_bytes=1)
        assert raised.value.member_name == name
        assert reads == []
        assert len(reader.read(name)) == size


@pytest.mark.parametrize("password", [None, b"wrong"])
def test_a_recorded_size_over_the_cap_is_refused_before_the_password_is_tried(
    password: bytes | None,
) -> None:
    data = build_zipcrypto_zip(b"pw", b"a.bin", b"x" * 5000)
    with archivey.open_archive(io.BytesIO(data), password=password) as reader:
        with pytest.raises(ResourceLimitError, match="5000 bytes"):
            reader.read("a.bin", max_bytes=10)
        with pytest.raises(EncryptionError):
            reader.read("a.bin", max_bytes=5000)


def test_a_cap_of_zero_reads_an_empty_member(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("empty", b"")
    with archivey.open_archive(path) as reader:
        assert reader.read("empty", max_bytes=0) == b""


@pytest.mark.parametrize("damage", ["bad checksum", "cut"])
@pytest.mark.parametrize("recover", list(PartialDataRecovery))
def test_a_capped_read_raises_on_damage(
    tmp_path: Path, damage: str, recover: PartialDataRecovery
) -> None:
    if damage == "cut":
        path = tmp_path / "data.bin.gz"
        path.write_bytes(gzip.compress(os.urandom(5000))[:-1000])
    else:
        path = tmp_path / "a.zip"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("data.bin", DATA)
        raw = path.read_bytes()
        path.write_bytes(raw.replace(DATA[:64], b"\xff" * 64, 1))
    config = ArchiveyConfig(recover_partial_data=recover)
    with archivey.open_archive(path, config=config) as reader:
        (member,) = reader.members()
        with pytest.raises(CorruptionError):
            reader.read(member, max_bytes=len(DATA))


def test_a_capped_read_holds_the_data_once(tmp_path: Path) -> None:
    size = 8 << 20
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("data.bin", bytes(size))
    with archivey.open_archive(path) as reader:
        reader.members()
        tracemalloc.start()
        try:
            data = reader.read("data.bin", max_bytes=size)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert len(data) == size
    assert peak < 1.6 * size


@pytest.mark.parametrize("cap", [-1, True, "10", 1.5])
def test_a_wrong_cap_is_refused(archive: Path, cap: Any) -> None:
    with archivey.open_archive(archive) as reader:
        (member,) = reader.members()
        with pytest.raises(ArchiveyUsageError, match="max_bytes="):
            reader.read(member, max_bytes=cap)
