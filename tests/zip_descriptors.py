"""ZIP builders and rewrites around data descriptors, for the ZIP tests."""

from __future__ import annotations

import io
import struct
import zipfile
import zlib
from collections.abc import Callable

from archivey.exceptions import CorruptionError
from archivey.internal.backends.zip.parser import (
    NO_END_RECORD_MSG,
    EndRecord,
    ReadAt,
    SpannedPartsError,
    locate_end_record,
    read_end_record,
    spanned_parts_missing,
)

_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"


class NonSeekableSink(io.RawIOBase):
    """Where stdlib ``zipfile`` writes bit-3 members: it cannot seek back."""

    def __init__(self) -> None:
        super().__init__()
        self._data = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, b: bytes | bytearray | memoryview) -> int:  # type: ignore[override]
        self._data += b
        return len(b)

    def getvalue(self) -> bytes:
        return bytes(self._data)


def find_end_record(
    read_at: ReadAt,
    file_size: int,
    *,
    members_end: Callable[[], int | None] | None = None,
) -> EndRecord:
    """Locate and read the end record of one whole file, as the reader's open does
    without salvage or volumes."""
    found, _stopped = locate_end_record(read_at, file_size, members_end=members_end)
    if found is None:
        raise CorruptionError(NO_END_RECORD_MSG)
    try:
        return read_end_record(read_at, file_size, found)
    except SpannedPartsError as exc:
        raise spanned_parts_missing(exc) from None


def without_descriptor_signatures(raw: bytes) -> bytes:
    """``raw`` with the ``PK\\x07\\x08`` left out of every data descriptor, as early
    PKZIP wrote them (APPNOTE 4.3.9.3), offsets in the directory moved to match.

    Classic (non-ZIP64) archives only.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos = zf.infolist()
    cut: list[int] = []
    for info in infos:
        if not info.flag_bits & 0x08:
            continue
        at = info.header_offset
        name_len, extra_len = struct.unpack_from("<HH", raw, at + 26)
        end = at + 30 + name_len + extra_len + info.compress_size
        assert raw[end : end + 4] == _DESCRIPTOR_SIGNATURE, info.filename
        cut.append(end)

    def moved(offset: int) -> int:
        return offset - 4 * sum(1 for c in cut if c < offset)

    out = bytearray(raw)
    eocd = out.rindex(b"PK\x05\x06")
    (count,) = struct.unpack_from("<H", out, eocd + 10)
    (cd_offset,) = struct.unpack_from("<L", out, eocd + 16)
    at = cd_offset
    for _ in range(count):
        assert out[at : at + 4] == b"PK\x01\x02"
        (header_offset,) = struct.unpack_from("<L", out, at + 42)
        assert header_offset != 0xFFFF_FFFF, "ZIP64 offsets are not rewritten"
        struct.pack_into("<L", out, at + 42, moved(header_offset))
        name_len, extra_len, comment_len = struct.unpack_from("<HHH", out, at + 28)
        at += 46 + name_len + extra_len + comment_len
    struct.pack_into("<L", out, eocd + 16, moved(cd_offset))
    for c in reversed(cut):
        del out[c : c + 4]
    return bytes(out)


def with_data_descriptor(data: bytes) -> bytes:
    """``data``'s one member written as a pipe writer would: bit 3, zero CRC and
    sizes in the local header, a signed descriptor after the data."""
    out = bytearray(data)
    flags, crc, csize, usize, name_len, extra_len = struct.unpack_from(
        "<H6xIIIHH", out, 6
    )
    struct.pack_into("<H", out, 6, flags | 0x8)
    struct.pack_into("<III", out, 14, 0, 0, 0)
    end_of_data = 30 + name_len + extra_len + csize
    descriptor = struct.pack("<IIII", 0x08074B50, crc, csize, usize)
    eocd = out.rindex(b"PK\x05\x06")
    (cd_offset,) = struct.unpack_from("<I", out, eocd + 16)
    struct.pack_into("<H", out, cd_offset + 8, flags | 0x8)
    out[end_of_data:end_of_data] = descriptor
    eocd += len(descriptor)
    struct.pack_into("<I", out, eocd + 16, cd_offset + len(descriptor))
    return bytes(out)


def with_plain_member(data: bytes) -> bytes:
    """``data`` with an unencrypted ``plain.txt`` after its members, so a test can
    see that the pass goes on past the encrypted one."""
    with zipfile.ZipFile(io.BytesIO(data)) as src:
        entries = src.infolist()
    eocd = data.rindex(b"PK\x05\x06")
    cd_size, cd_offset = struct.unpack_from("<II", data, eocd + 12)
    body = data[:cd_offset]
    directory = data[cd_offset : cd_offset + cd_size]
    name = b"plain.txt"
    payload = b"plain"
    crc = zlib.crc32(payload)
    local = (
        struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50,
            20,
            0,
            0,
            0,
            0,
            crc,
            len(payload),
            len(payload),
            len(name),
            0,
        )
        + name
        + payload
    )
    central = (
        struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50,
            20,
            20,
            0,
            0,
            0,
            0,
            crc,
            len(payload),
            len(payload),
            len(name),
            0,
            0,
            0,
            0,
            0,
            len(body),
        )
        + name
    )
    count = len(entries) + 1
    directory += central
    end = struct.pack(
        "<IHHHHIIH",
        0x06054B50,
        0,
        0,
        count,
        count,
        len(directory),
        len(body) + len(local),
        0,
    )
    return body + local + directory + end
