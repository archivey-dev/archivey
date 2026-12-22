"""Seeks through the ratio checks and the ZIP password layers.

A decoder's seek may only note its target, so what a check may count is what was
decoded.
"""

from __future__ import annotations

import gzip
import io
import struct
import zipfile
import zlib
from typing import Any

import pytest

from archivey import ArchiveReader, ArchiveyConfig, open_archive, open_stream
from archivey.config import PartialDataRecovery
from archivey.exceptions import CorruptionError, ResourceLimitError
from tests.conftest import requires
from tests.zip_aes_fixture import build_aes_zip
from tests.zipcrypto import build_zipcrypto_zip

_PASSWORD = b"hunter2"


def _seekable(blob: bytes, **options: Any) -> ArchiveReader:
    return open_archive(io.BytesIO(blob), seekable_members=True, **options)


def _deflated_zip(data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("member.bin", data)
    return out.getvalue()


def _encrypted_zip(data: bytes, encryption: str) -> bytes:
    if encryption == "aes":
        return build_aes_zip([(b"member.bin", data)], password=_PASSWORD)
    return build_zipcrypto_zip(_PASSWORD, b"member.bin", data)


_ENCRYPTIONS = [
    pytest.param("aes", marks=requires("cryptography")),
    pytest.param("zipcrypto"),
]


@pytest.mark.parametrize("accelerator", ["off", "auto"])
def test_a_seek_to_the_end_after_one_past_it_finds_the_end(accelerator: Any) -> None:
    data = b"some data " * 100
    config = ArchiveyConfig(use_rapidgzip=accelerator)
    with open_stream(
        io.BytesIO(gzip.compress(data)), seekable=True, config=config
    ) as stream:
        assert stream.seek(len(data) + 5) == len(data) + 5
        assert stream.seek(0, io.SEEK_END) == len(data)
        assert stream.seek(-10, io.SEEK_END) == len(data) - 10
        assert stream.read() == data[-10:]


def test_a_seek_far_past_the_end_is_not_a_bomb() -> None:
    """Nothing is there to decode: the ratio check counts what was decoded, not where
    the seek points."""
    data = b"some data " * 100
    config = ArchiveyConfig(use_rapidgzip="off")
    with open_stream(
        io.BytesIO(gzip.compress(data)), seekable=True, config=config
    ) as stream:
        assert stream.seek(100_000_000) == 100_000_000
        assert stream.read(1) == b""
        assert stream.seek(0) == 0
        assert stream.read() == data


@pytest.mark.parametrize("whence", [io.SEEK_SET, io.SEEK_END])
def test_a_seek_into_a_bomb_is_refused(whence: int) -> None:
    """The seek itself decodes the gap once a rule could refuse on the way."""
    raw = gzip.compress(bytes(100_000_000), compresslevel=9)
    config = ArchiveyConfig(use_rapidgzip="off")
    with (
        open_stream(io.BytesIO(raw), seekable=True, config=config) as stream,
        pytest.raises(ResourceLimitError),
    ):
        stream.seek(90_000_000 if whence == io.SEEK_SET else -1, whence)


@pytest.mark.parametrize("encryption", _ENCRYPTIONS)
def test_a_seek_from_the_end_of_an_encrypted_member_reports_no_rewind(
    encryption: str,
) -> None:
    data = (b"some text, repeated. " * 500)[:9_000]
    with _seekable(_encrypted_zip(data, encryption), password=_PASSWORD) as reader:
        with reader.open("member.bin") as stream:
            assert stream.seek(-10, io.SEEK_END) == len(data) - 10
            assert stream.read() == data[-10:]
        # Nor is the password left unconfirmed: the way to the end was checked.
        assert [d.code for d in reader.diagnostics.retained] == []


@pytest.mark.parametrize("encryption", _ENCRYPTIONS)
def test_an_encrypted_member_finds_its_end_after_a_seek_past_it(
    encryption: str,
) -> None:
    data = (b"some text, repeated. " * 500)[:9_000]
    with (
        _seekable(_encrypted_zip(data, encryption), password=_PASSWORD) as reader,
        reader.open("member.bin") as stream,
    ):
        assert stream.seek(20_000) == 20_000
        assert stream.seek(0, io.SEEK_END) == len(data)
        assert stream.tell() == len(data)


def test_tell_leaves_out_the_byte_probed_past_the_declared_size() -> None:
    """A read that keeps its bytes leaves the over-run error for the next read. The
    probe that found it took one byte more than the caller got."""
    data = bytes(range(200)) * 3
    size = 500
    blob = bytearray(_deflated_zip(data))
    crc_and_size = zlib.crc32(data[:size]), size
    for header, crc_at, size_at in ((0, 14, 22), (blob.rindex(b"PK\x01\x02"), 16, 24)):
        struct.pack_into("<I", blob, header + crc_at, crc_and_size[0])
        struct.pack_into("<I", blob, header + size_at, crc_and_size[1])
    config = ArchiveyConfig(recover_partial_data=PartialDataRecovery.ALL)
    with (
        _seekable(bytes(blob), config=config) as reader,
        reader.open("member.bin") as stream,
    ):
        assert stream.read(size) == data[:size]
        assert stream.tell() == size
        assert stream.seek(-10, io.SEEK_CUR) == size - 10
        # The waiting error is still the next read's, wherever the caller seeks.
        with pytest.raises(CorruptionError, match="exceeds its declared size"):
            stream.read(5)
        assert stream.tell() == size - 10
        assert stream.seek(size - 10) == size - 10
        assert stream.read(5) == data[size - 10 : size - 5]
