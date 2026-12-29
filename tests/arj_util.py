"""Writes small ARJ archives of stored members, for the tests."""

from __future__ import annotations

import struct
import zlib


def block(body: bytes) -> bytes:
    return struct.pack("<H", len(body)) + body + struct.pack("<I", zlib.crc32(body))


def header(
    name: bytes,
    *,
    file_type: int,
    method: int = 0,
    flags: int = 0,
    stored: int = 0,
    size: int = 0,
    crc: int = 0,
    extended: tuple[bytes, ...] = (),
    host: int = 0,  # MS-DOS
    modified: int = 0x5A6E_5000,  # a DOS time in 2025
    mode: int = 0x20,
    part_start: int | None = None,
    times: bytes = b"",  # after ``part_start``, in a header of 46 bytes or more
    modifier: int = 0,  # in the main header, the garble's version: 2 and later is GOST
) -> bytes:
    optional = b"" if part_start is None else struct.pack("<I", part_start)
    optional += times
    fixed = struct.pack(
        "<BBBBBBBBIIIIHHBB",
        30 + len(optional),
        11,
        1,
        host,
        flags,
        method,
        file_type,
        modifier,
        modified,
        stored,
        size,
        crc,
        0,
        mode,
        0,
        0,
    )
    out = b"\x60\xea" + block(fixed + optional + name + b"\0" + b"\0")
    for ext in extended:
        out += block(ext)
    return out + b"\0\0"


def archive(*members: tuple[bytes, bytes], tail: bytes = b"", **options: int) -> bytes:
    """An ARJ archive of stored members (name, data), from MS-DOS."""
    out = header(b"test.arj", file_type=2)
    for name, data in members:
        out += header(
            name,
            file_type=0,
            stored=len(data),
            size=len(data),
            crc=zlib.crc32(data),
            **options,
        )
        out += data
    return out + b"\x60\xea\0\0" + tail
