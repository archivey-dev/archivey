"""Builds Snappy framed (``.sz``) files for the tests, without a Snappy package.

It shares nothing with the decoder it tests, the checksum included.
"""

from __future__ import annotations

MAX_CHUNK_DATA = 65536
STREAM_IDENTIFIER = b"\xff\x06\x00\x00sNaPpY"


def _crc_table() -> list[int]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = value >> 1 ^ (0x82F63B78 if value & 1 else 0)
        table.append(value)
    return table


_CRC32C = _crc_table()


def _masked_crc32c(data: bytes) -> int:
    """The CRC-32C of ``data``, rotated and offset as the framing format stores it."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc = crc >> 8 ^ _CRC32C[(crc ^ byte) & 0xFF]
    crc ^= 0xFFFFFFFF
    return ((crc >> 15 | crc << 17) + 0xA282EAD8) & 0xFFFFFFFF


def varint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def literal(data: bytes) -> bytes:
    n = len(data) - 1
    if n < 60:
        return bytes([n << 2]) + data
    width = (n.bit_length() + 7) // 8
    return bytes([(59 + width) << 2]) + n.to_bytes(width, "little") + data


def raw_block(data: bytes) -> bytes:
    """A raw Snappy block: greedy 4-byte matches as 2-byte-offset copies of 4 to 64
    bytes, the rest as literals. A run gives a copy whose offset is shorter than its
    length, which the decoder must expand byte by byte."""
    out = bytearray(varint(len(data)))
    last: dict[bytes, int] = {}
    pos = start = 0
    while pos + 4 <= len(data):
        key = data[pos : pos + 4]
        candidate = last.get(key)
        last[key] = pos
        if candidate is None or pos - candidate > 0xFFFF:
            pos += 1
            continue
        length = 4
        while (
            length < 64
            and pos + length < len(data)
            and data[candidate + length] == data[pos + length]
        ):
            length += 1
        if start < pos:
            out += literal(data[start:pos])
        out += bytes([(length - 1) << 2 | 2]) + (pos - candidate).to_bytes(2, "little")
        pos += length
        start = pos
    if start < len(data):
        out += literal(data[start:])
    return bytes(out)


def written_frame(data: bytes) -> bytes:
    """A ``.sz`` file of compressed chunks of blocks from :func:`raw_block`."""
    return frame(
        *(
            data_chunk(data[i : i + MAX_CHUNK_DATA])
            for i in range(0, len(data), MAX_CHUNK_DATA)
        )
    )


def chunk(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + len(body).to_bytes(3, "little") + body


def data_chunk(
    data: bytes, *, compressed: bool = True, crc: int | None = None
) -> bytes:
    stored = _masked_crc32c(data) if crc is None else crc
    payload = stored.to_bytes(4, "little") + (raw_block(data) if compressed else data)
    return chunk(0x00 if compressed else 0x01, payload)


def frame(*chunks: bytes) -> bytes:
    return STREAM_IDENTIFIER + b"".join(chunks)


def stored_frame(data: bytes) -> bytes:
    """A ``.sz`` file of uncompressed chunks, which needs no Snappy package to write."""
    return frame(
        *(
            data_chunk(data[i : i + MAX_CHUNK_DATA], compressed=False)
            for i in range(0, len(data), MAX_CHUNK_DATA)
        )
    )
