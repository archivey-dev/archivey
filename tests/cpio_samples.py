"""CPIO archives built member by member, for the tests of the reader and archivey's
own."""

from __future__ import annotations

TRAILER = b"TRAILER!!!"
REGULAR = 0o100644


def newc(*members: tuple[bytes, int, int, int, bytes], nul: bool = True) -> bytes:
    """A newc archive of (name, mode, inode, nlink, data) members, then the trailer.
    ``nul=False`` leaves the first member's name without its NUL."""
    out = bytearray()
    for i, (name, mode, ino, nlink, data) in enumerate(
        members + ((TRAILER, 0, 0, 1, b""),)
    ):
        stored = name if (i == 0 and not nul) else name + b"\0"
        fields = (ino, mode, 0, 0, nlink, 0, len(data), 0, 0, 0, 0, len(stored), 0)
        header = b"070701" + b"".join(b"%08X" % value for value in fields)
        out += header + stored + bytes(-(len(header) + len(stored)) % 4)
        out += data + bytes(-len(data) % 4)
    return bytes(out)


def afio_large_member(
    name: bytes,
    data: bytes,
    *,
    ino: int,
    uid: int,
    xsize: int = 0,
    mtime: int = 0x4B694A10,
) -> bytes:
    """A member under afio's large header, its fields laid out as libarchive reads
    them: dev, ino, 'm', mode (octal), uid, gid, nlink, rdev, mtime, 'n', namesize,
    flag, xsize, 's', filesize, ':'."""
    stored = name + b"\0"
    header = b"070727%08X%016Xm%06o%08X%08X%08X%08X%016Xn%04X%04X%04Xs%016X:" % (
        0x63,
        ino,
        REGULAR,
        uid,
        0,
        1,
        0,
        mtime,
        len(stored),
        0,
        xsize,
        len(data),
    )
    assert len(header) == 116
    return header + stored + data


def newc_member(name: str, data: bytes, ino: int, *, magic: bytes = b"070701") -> bytes:
    """One newc member, or with the magic ``070702`` one of crc."""
    raw = name.encode() + b"\0"
    check = sum(data) & 0xFFFFFFFF if magic == b"070702" else 0
    mode = 0o100644 if name != "TRAILER!!!" else 0
    fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(raw), check]
    header = magic + b"".join(b"%08X" % f for f in fields) + raw
    header += b"\0" * (-len(header) % 4)
    return header + data + b"\0" * (-len(data) % 4)


def odc_member(name: str, data: bytes, ino: int) -> bytes:
    raw = name.encode() + b"\0"
    mode = 0o100644 if name != "TRAILER!!!" else 0
    fields = [(0, 6), (ino, 6), (mode, 6), (0, 6), (0, 6), (1, 6), (0, 6), (0, 11)]
    fields += [(len(raw), 6), (len(data), 11)]
    return b"070707" + b"".join(b"%0*o" % (w, v) for v, w in fields) + raw + data


FILES = [(f"dir/f{i}.txt", bytes([65 + i]) * (200 + 37 * i)) for i in range(6)]


def cpio(
    variant: str, files: list[tuple[str, bytes]] = FILES
) -> tuple[bytes, list[int]]:
    """The archive, and where each member's header starts."""

    def member(name: str, data: bytes, ino: int) -> bytes:
        if variant == "odc":
            return odc_member(name, data, ino)
        return newc_member(
            name, data, ino, magic=b"070702" if variant == "crc" else b"070701"
        )

    out = bytearray()
    offsets = []
    for ino, (name, data) in enumerate(files, 1):
        offsets.append(len(out))
        out += member(name, data, ino)
    out += member("TRAILER!!!", b"", 0)
    return bytes(out), offsets


def archive_with_offsets(
    files: list[tuple[str, bytes]],
) -> tuple[bytes, dict[str, int]]:
    """An archive of ``files``, and the offset of each one's header by its name."""
    out = bytearray()
    offsets = {}
    for ino, (name, data) in enumerate(files, 1):
        offsets[name] = len(out)
        out += newc_member(name, data, ino)
    out += newc_member("TRAILER!!!", b"", 0)
    return bytes(out), offsets
