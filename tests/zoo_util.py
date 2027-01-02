"""Writes small Zoo archives, sound and damaged, for the tests."""

from __future__ import annotations

import random
import struct
from dataclasses import dataclass

from tests.lha_util import crc16

ZOO_TAG = 0xFDC4A7DC
DEFAULT_DOS_DATE = ((2024 - 1980) << 9) | (6 << 5) | 15
DEFAULT_DOS_TIME = (14 << 11) | (30 << 5) | 10  # 14:30:20


@dataclass
class Entry:
    name: bytes
    data: bytes
    dirname: bytes = b""
    method: int = 0
    org_size: int | None = None
    file_crc: int | None = None
    dtype: int = 2
    dos_date: int = DEFAULT_DOS_DATE
    dos_time: int = DEFAULT_DOS_TIME
    tz: int = 0
    deleted: int = 0
    struc: int = 0
    comment: bytes = b""
    system_id: int = 0
    fattr: int = (1 << 22) | 0o644
    vflag: int = 0
    version_no: int = 0
    use_long_name: bool = True
    short_name: bytes | None = None


def build_zoo(
    entries: list[Entry],
    *,
    header_type: int = 1,
    archive_comment: bytes = b"",
    vdata: int = 0x03,
    trailing: bytes = b"",
) -> bytes:
    """Build a valid Zoo archive from ``Entry`` records."""
    hdr_size = 34 if header_type == 0 else 42
    pos = hdr_size

    # First pass: compute layout offsets
    raw_entries: list[tuple[int, Entry, bytes, int]] = []
    for spec in entries:
        if spec.dtype == 2:
            lfname = (spec.name + b"\x00") if spec.use_long_name else b""
            dname = (spec.dirname + b"\x00") if spec.dirname else b""
            var = (
                bytes([len(lfname), len(dname)])
                + lfname
                + dname
                + struct.pack("<H", spec.system_id)
                + bytes(
                    [
                        spec.fattr & 0xFF,
                        (spec.fattr >> 8) & 0xFF,
                        (spec.fattr >> 16) & 0xFF,
                    ]
                )
                + struct.pack("<BH", spec.vflag, spec.version_no)
            )
            entry_len = 56 + len(var)
        else:
            var = b""
            entry_len = 51
        data_off = pos + entry_len + 5  # 5-byte "@)#(\0" file leader
        next_off = data_off + len(spec.data)
        raw_entries.append((pos, spec, var, data_off))
        pos = next_off

    sentinel_pos = pos
    sentinel_dtype = 1 if header_type == 0 else 2
    sentinel_size = 51 if sentinel_dtype == 1 else 56
    comment_cursor = sentinel_pos + sentinel_size

    acmt_pos = 0
    if header_type >= 1 and archive_comment:
        acmt_pos = comment_cursor
        comment_cursor += len(archive_comment)

    entry_cmt_offsets: list[int] = []
    for spec in entries:
        if spec.comment:
            entry_cmt_offsets.append(comment_cursor)
            comment_cursor += len(spec.comment)
        else:
            entry_cmt_offsets.append(0)

    # Archive header
    base_hdr = struct.pack(
        "<20sIIIBB",
        b"ZOO 2.10 Archive.\x1a\x00\x00",
        ZOO_TAG,
        hdr_size,
        (-hdr_size) & 0xFFFFFFFF,
        2 if header_type >= 1 else 1,
        0,
    )
    if header_type >= 1:
        hdr = base_hdr + struct.pack(
            "<BIHB", header_type, acmt_pos, len(archive_comment), vdata
        )
    else:
        hdr = base_hdr

    out = bytearray(hdr)

    for idx, (entry_pos, spec, var, data_off) in enumerate(raw_entries):
        assert len(out) == entry_pos
        next_off = data_off + len(spec.data)
        org_size = len(spec.data) if spec.org_size is None else spec.org_size
        fcrc = crc16(spec.data) if spec.file_crc is None else spec.file_crc
        sname = (
            spec.short_name
            if spec.short_name is not None
            else spec.name[:12].ljust(13, b"\x00")
        )
        fixed = struct.pack(
            "<IBBIIHHHIIBBBBIH13s",
            ZOO_TAG,
            spec.dtype,
            spec.method,
            next_off,
            data_off,
            spec.dos_date,
            spec.dos_time,
            fcrc,
            org_size,
            len(spec.data),
            2 if spec.dtype == 2 else 1,
            0,
            spec.deleted,
            spec.struc,
            entry_cmt_offsets[idx],
            len(spec.comment),
            sname,
        )
        if spec.dtype == 2:
            t2_zero = struct.pack("<HBH", len(var), spec.tz & 0xFF, 0)
            dcrc = crc16(fixed + t2_zero + var)
            out.extend(fixed)
            out.extend(struct.pack("<HBH", len(var), spec.tz & 0xFF, dcrc))
            out.extend(var)
        else:
            out.extend(fixed)
        out.extend(b"@)#(\x00")
        out.extend(spec.data)

    # End sentinel
    assert len(out) == sentinel_pos
    s_fixed = struct.pack(
        "<IBBIIHHHIIBBBBIH13s",
        ZOO_TAG,
        sentinel_dtype,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        2 if sentinel_dtype == 2 else 1,
        0,
        0,
        0,
        0,
        0,
        b"\x00" * 13,
    )
    if sentinel_dtype == 2:
        s_t2_zero = struct.pack("<HBH", 0, 0, 0)
        s_dcrc = crc16(s_fixed + s_t2_zero)
        out.extend(s_fixed)
        out.extend(struct.pack("<HBH", 0, 0, s_dcrc))
    else:
        out.extend(s_fixed)

    if header_type >= 1 and archive_comment:
        out.extend(archive_comment)
    for spec in entries:
        if spec.comment:
            out.extend(spec.comment)
    out.extend(trailing)
    return bytes(out)


def build_single_file_zoo(name: str, data: bytes = b"x") -> bytes | None:
    """Build a one-file Zoo archive for ``check_extraction_stays_inside``."""
    raw = name.encode("utf-8", "surrogateescape")
    if b"\x00" in raw:
        return None
    if b"/" in raw:
        dir_raw, base_raw = raw.rsplit(b"/", 1)
        if raw.startswith(b"/") and dir_raw == b"":
            dir_raw = b"/"
    else:
        dir_raw, base_raw = b"", raw
    if not base_raw or len(base_raw) > 254 or len(dir_raw) > 254:
        return None
    return build_zoo([Entry(name=base_raw, dirname=dir_raw, data=data)])


def lzw_random_codes(rng: random.Random, count: int) -> tuple[bytes, bytes]:
    """Zoo LZW data of ``count`` random codes and an end code, and what it decodes to by
    a table of whole entries. Clears are rare, so a long run fills the table."""
    bits = bit_count = 0
    content = bytearray()
    table: dict[int, bytes] = {}
    width, previous = 9, b""

    def put(code: int) -> None:
        nonlocal bits, bit_count
        bits |= code << bit_count
        bit_count += width

    for _ in range(count):
        if rng.random() < 1 / 12_000:
            put(256)
            table, width, previous = {}, 9, b""
            continue
        new = 258 + len(table)
        code = rng.randrange(256)
        if previous and rng.random() < 0.7:
            # Mostly a recent entry, and often the one this code makes.
            code = max(258, new - rng.randrange(40))
            if code == 8192:
                code -= 1
        put(code)
        if code < 256:
            entry = bytes((code,))
        else:
            entry = table.get(code) or previous + previous[:1]
        if previous and new < 8192:
            table[new] = previous + entry[:1]
            if new + 1 == 1 << width and width < 13:
                width += 1
        content += entry
        # Entries would grow by a byte a code: start over from a short one.
        previous = entry
    put(257)
    return bits.to_bytes((bit_count + 7) // 8, "little"), bytes(content)
