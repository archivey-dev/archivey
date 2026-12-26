"""ISO images and raw CD sector images, written with pycdlib or by hand, for the tests of
more than one module."""

from __future__ import annotations

import io
import struct
from collections.abc import Callable
from typing import Any

SECTOR_SYNC = b"\x00" + b"\xff" * 10 + b"\x00"


def raw_sector(
    index: int, *, mode: int, form2: bool = False, size: int = 2352
) -> bytes:
    """One raw sector: sync, BCD MSF address, mode byte, payload, zeroed EDC/ECC."""
    lba = index + 150  # the two-second pregap every MSF address counts from
    minute, rest = divmod(lba, 75 * 60)
    second, frame = divmod(rest, 75)
    msf = bytes(int(str(v), 16) for v in (minute, second, frame))
    header = SECTOR_SYNC + msf + bytes([mode])
    if mode == 2:
        submode = 0x20 if form2 else 0x08
        body = bytes([0, 0, submode, 0]) * 2 + b"D" * (2324 if form2 else 2048)
    else:
        body = b"D" * 2048
    sector = header + body
    sector += b"\x00" * (2352 - len(sector))
    return sector + b"\x00" * (size - 2352)


def raw_image(
    *, mode: int, form2: bool = False, size: int = 2352, count: int = 4
) -> bytes:
    return b"".join(
        raw_sector(i, mode=mode, form2=form2, size=size) for i in range(count)
    )


def to_raw(iso: bytes, *, mode: int = 1, size: int = 2352, first: int = 0) -> bytes:
    """``iso`` written as a raw sector image: each 2048-byte block in a whole sector,
    the first one at address ``first``."""
    out = []
    for index in range(0, len(iso), 2048):
        sector = bytearray(raw_sector(first + index // 2048, mode=mode, size=size))
        offset = 16 if mode == 1 else 24
        sector[offset : offset + 2048] = iso[index : index + 2048].ljust(2048, b"\0")
        out.append(bytes(sector))
    return b"".join(out)


def build_iso(*, rock_ridge: bool, joliet: bool) -> bytes:
    """Build a small ISO with a file, a nested file, a directory, and (RR) a symlink."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    kwargs = {}
    if rock_ridge:
        kwargs["rock_ridge"] = "1.09"
    if joliet:
        kwargs["joliet"] = 3
    iso.new(interchange_level=3, **kwargs)
    iso.add_fp(
        io.BytesIO(b"hello world"),
        11,
        "/FILE.TXT;1",
        rr_name="file.txt" if rock_ridge else None,
        joliet_path="/file.txt" if joliet else None,
    )
    iso.add_fp(
        io.BytesIO(b""),
        0,
        "/EMPTY.TXT;1",
        rr_name="empty.txt" if rock_ridge else None,
        joliet_path="/empty.txt" if joliet else None,
    )
    iso.add_directory(
        "/DIR",
        rr_name="subdir" if rock_ridge else None,
        joliet_path="/subdir" if joliet else None,
    )
    iso.add_fp(
        io.BytesIO(b"nested!"),
        7,
        "/DIR/N.TXT;1",
        rr_name="n.txt" if rock_ridge else None,
        joliet_path="/subdir/n.txt" if joliet else None,
    )
    if rock_ridge:
        iso.add_symlink("/SYM.TXT;1", "sym", "file.txt")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


def build_rr_iso(populate: Callable[[Any], None]) -> bytes:
    """A Rock Ridge image whose contents ``populate(iso)`` adds."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    populate(iso)
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()


def zisofs(
    data: bytes,
    *,
    log2_block_size: int = 15,
    mangle: Callable[[bytes], bytes] = lambda chunk: chunk,
) -> bytes:
    """``data`` as ``mkzftree`` stores it: a header, block pointers, zlib blocks.

    A block of zeros is stored as two equal pointers, as ``mkzftree`` writes it.
    ``mangle`` rewrites each stored zlib block, and the pointers follow it.
    """
    import zlib

    block_size = 1 << log2_block_size
    blocks = [data[i : i + block_size] for i in range(0, len(data), block_size)]
    header = (
        b"\x37\xe4\x53\x96\xc9\xdb\xd6\x07"
        + struct.pack("<I", len(data))
        + bytes([4, log2_block_size, 0, 0])
    )
    offset = len(header) + 4 * (len(blocks) + 1)
    pointers = [offset]
    packed = b""
    for block in blocks:
        chunk = b"" if block == bytes(len(block)) else mangle(zlib.compress(block))
        packed += chunk
        pointers.append(pointers[-1] + len(chunk))
    return header + b"".join(struct.pack("<I", p) for p in pointers) + packed


def zf_entry(
    size: int,
    *,
    tag: bytes = b"ZF",
    version: int = 1,
    algorithm: bytes = b"pz",
    header_size: int = 16,
    log2_block_size: int = 15,
) -> bytes:
    return (
        tag
        + b"\x10"
        + bytes([version])
        + algorithm
        + bytes([header_size // 4, log2_block_size])
        + struct.pack("<I", size)
        + struct.pack(">I", size)
    )


def replace_tf(data: bytes, name: bytes, entries: bytes) -> bytes:
    """Replace the 26-byte ``TF`` entry after Rock Ridge name ``name`` by ``entries``."""
    at = data.index(b"NM" + bytes([5 + len(name)]) + b"\x01\x00" + name)
    tf = data.index(b"TF\x1a\x01", at)
    assert len(entries) == 26
    return data[:tf] + entries + data[tf + 26 :]


UNKNOWN_ENTRY = b"XX\x0a\x01" + b"\x00" * 6


def zisofs_image(
    plain: bytes,
    *,
    short: bool = False,
    mangle: Callable[[bytes], bytes] = lambda chunk: chunk,
    **zf: Any,
) -> bytes:
    """``plain`` stored as zisofs, with a ``ZF`` entry built from ``zf``; ``short``
    cuts the entry to 12 bytes, which cannot hold the fields. ``mangle`` as for
    ``zisofs``."""
    stored = zisofs(plain, mangle=mangle)

    def populate(iso: Any) -> None:
        iso.add_fp(io.BytesIO(stored), len(stored), "/ZZZ.;1", rr_name="zzz")
        iso.add_fp(io.BytesIO(b"BBBB"), 4, "/BBB.;1", rr_name="bbb")

    data = build_rr_iso(populate)
    entry = zf_entry(len(plain), **zf)
    if short:
        entry = entry[:2] + b"\x0c" + entry[3:12] + b"XX\x04\x01"
    return replace_tf(data, b"zzz", entry + UNKNOWN_ENTRY)


ZISOFS_PLAIN = (b"zisofs block data " * 3000) + bytes(70_000) + b"tail"


def latin1_names_with_joliet_image() -> bytes:
    """Rock Ridge names in Latin-1 beside a Joliet tree that has them right, as
    ``genisoimage -R -J -input-charset iso8859-1`` writes. ``#`` stands for the
    Latin-1 byte in each Rock Ridge name, swapped in after pycdlib writes the image."""
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", joliet=3)
    iso.add_directory("/REP", rr_name="r#pertoire", joliet_path="/répertoire")
    iso.add_fp(
        io.BytesIO(b"naive"),
        5,
        "/REP/NAIVE.TXT;1",
        rr_name="na#ve.txt",
        joliet_path="/répertoire/naïve.txt",
    )
    iso.add_directory("/ONLY", rr_name="only#", joliet_path="/onlyé")
    iso.add_directory("/ONLY/INNER", rr_name="inner", joliet_path="/onlyé/inner")
    iso.add_fp(
        io.BytesIO(b"f"),
        1,
        "/ONLY/INNER/F.TXT;1",
        rr_name="f.txt",
        joliet_path="/onlyé/inner/f.txt",
    )
    iso.add_fp(
        io.BytesIO(b"cafe"),
        4,
        "/CAFE.TXT;1",
        rr_name="caf#.txt",
        joliet_path="/café.txt",
    )
    iso.add_fp(io.BytesIO(b""), 0, "/EMPTY.;1", rr_name="empty#", joliet_path="/emptyé")
    iso.add_fp(io.BytesIO(b""), 0, "/OTHER.;1", rr_name="other", joliet_path="/other")
    iso.add_symlink("/LNK.;1", rr_symlink_name="lnk", rr_path="caf#.txt")
    iso.add_symlink("/REP/UP.;1", rr_symlink_name="up", rr_path="../caf#.txt")
    iso.add_symlink("/DOWN.;1", rr_symlink_name="down", rr_path="r#pertoire/na#ve.txt")
    iso.add_symlink("/ABS.;1", rr_symlink_name="abs", rr_path="/caf#.txt")
    # A Joliet name cut short, as writers cut them at 64 characters.
    iso.add_fp(
        io.BytesIO(b"long"),
        4,
        "/LONG.TXT;1",
        rr_name="long#name.txt",
        joliet_path="/longé",
    )
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    data = out.getvalue()
    for name in (b"r#pertoire", b"only#", b"caf#.txt", b"empty#", b"long#name"):
        data = data.replace(name, name.replace(b"#", b"\xe9"))
    return data.replace(b"na#ve.txt", b"na\xefve.txt")


CUE_PAYLOAD = bytes(range(256)) * 40


def cue_iso() -> bytes:
    import pycdlib

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    iso.add_fp(
        io.BytesIO(CUE_PAYLOAD), len(CUE_PAYLOAD), "/BIG.DAT;1", rr_name="big.dat"
    )
    iso.add_fp(io.BytesIO(b"hello\n"), 6, "/A.TXT;1", rr_name="a.txt")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue()
