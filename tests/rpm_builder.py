"""Builds small RPM packages: the headers' tags and a CPIO payload. For the rpm reader's
own tests (``packages/archivey-package-formats/tests``) and for the tests here that need
an RPM. It imports nothing from archivey or from the package."""

from __future__ import annotations

import gzip
import hashlib
import io
import struct
from dataclasses import dataclass, field

INT8, INT16, INT32, INT64, STRING, BIN, STRING_ARRAY = 2, 3, 4, 5, 6, 7, 8
_ALIGN = {INT16: 2, INT32: 4, INT64: 8}
_FORMATS = {INT16: ">H", INT32: ">I", INT64: ">Q"}


def rpm_header(tags: dict[int, tuple[int, object]]) -> bytes:
    """An RPM header store: the intro, the index sorted by tag, and the data."""
    index = b""
    store = b""
    for tag in sorted(tags):
        kind, value = tags[tag]
        store += b"\0" * (-len(store) % _ALIGN.get(kind, 1))
        offset = len(store)
        if kind == STRING:
            assert isinstance(value, bytes)
            store += value + b"\0"
            count = 1
        elif kind == STRING_ARRAY:
            assert isinstance(value, list)
            store += b"".join(v + b"\0" for v in value)
            count = len(value)
        elif kind == BIN:
            assert isinstance(value, bytes)
            store += value
            count = len(value)
        else:
            assert isinstance(value, list)
            store += b"".join(struct.pack(_FORMATS[kind], v) for v in value)
            count = len(value)
        index += struct.pack(">IIiI", tag, kind, offset, count)
    return (
        b"\x8e\xad\xe8\x01\0\0\0\0"
        + struct.pack(">II", len(tags), len(store))
        + index
        + store
    )


@dataclass
class RpmFile:
    path: bytes
    mode: int = 0o100644
    data: bytes = b""
    link: bytes = b""
    flags: int = 0
    inode: int = 0
    # The FILEINODES value as stored, when it must be one a set would not use (0).
    raw_inode: int | None = None
    # A hard-link set only the CPIO entries tell, by their inode: data with the last.
    entry_inode: int = 0


@dataclass
class RpmPackage:
    files: list[RpmFile]
    stripped: bool = False
    compressor: bytes | None = b"gzip"
    digest_algo: int | None = 8
    lead_major: int = 3
    signature: dict[int, tuple[int, object]] = field(default_factory=dict)
    # Signature-header tags to store the main header's digest under, as rpm does:
    # 273 (SHA-256) and 269 (SHA-1).
    header_digests: tuple[int, ...] = ()
    extra_tags: dict[int, tuple[int, object]] = field(default_factory=dict)
    drop_tags: tuple[int, ...] = ()
    # Change the payload's entries: the files to store, in order, by index.
    order: list[int] | None = None
    tamper_digest: int | None = None
    after_trailer: bytes = b""
    # End a stripped payload with rpm's index -1 rather than the newc trailer.
    stripped_end: bool = False
    # Name the files with OLDFILENAMES, as packages before rpm 4.0 did.
    old_names: bool = False


def _size(f: RpmFile) -> int:
    if f.mode & 0o170000 == 0o120000:
        return len(f.link)
    return len(f.data)


def build_rpm(package: RpmPackage) -> bytes:
    files = package.files
    paths = [f.path for f in files]
    dirs: list[bytes] = []
    indexes = []
    bases = []
    for path in paths:
        head, _, base = path.rpartition(b"/")
        head += b"/"
        if head not in dirs:
            dirs.append(head)
        indexes.append(dirs.index(head))
        bases.append(base)
    digests = []
    for i, f in enumerate(files):
        if f.mode & 0o170000 == 0o100000:
            digest = hashlib.sha256(f.data).hexdigest().encode()
            if package.tamper_digest == i:
                digest = hashlib.sha256(f.data + b"!").hexdigest().encode()
            digests.append(digest)
        else:
            digests.append(b"")
    sizes = [_size(f) for f in files]
    tags: dict[int, tuple[int, object]] = {
        63: (BIN, b"\0" * 16),
        1000: (STRING, b"built"),
        1001: (STRING, b"1"),
        1002: (STRING, b"1"),
        1022: (STRING, b"noarch"),
        1030: (INT16, [f.mode for f in files]),
        1034: (INT32, [0 for _ in files]),
        1035: (STRING_ARRAY, digests),
        1036: (STRING_ARRAY, [f.link for f in files]),
        1037: (INT32, [f.flags for f in files]),
        1039: (STRING_ARRAY, [b"root" for _ in files]),
        1040: (STRING_ARRAY, [b"root" for _ in files]),
        1044: (STRING, b"built-1-1.src.rpm"),
        1095: (INT32, [1 for _ in files]),
        1096: (
            INT32,
            [
                f.raw_inode if f.raw_inode is not None else f.inode or i + 1
                for i, f in enumerate(files)
            ],
        ),
        1116: (INT32, indexes),
        1117: (STRING_ARRAY, bases),
        1118: (STRING_ARRAY, dirs),
        1124: (STRING, b"cpio"),
    }
    if package.stripped:
        tags[5008] = (INT64, sizes)
    else:
        tags[1028] = (INT32, sizes)
    if package.compressor is not None:
        tags[1125] = (STRING, package.compressor)
    if package.digest_algo is not None:
        tags[5011] = (INT32, [package.digest_algo])
    if package.old_names:
        for tag in (1116, 1117, 1118):
            del tags[tag]
        tags[1027] = (STRING_ARRAY, paths)
    tags.update(package.extra_tags)
    for tag in package.drop_tags:
        del tags[tag]
    if not files:
        for tag in (1030, 1034, 1035, 1036, 1037, 1039, 1040, 1095, 1096, 1116):
            tags.pop(tag)
        for tag in (1117, 1118, 1028, 5008):
            tags.pop(tag, None)

    # Hard-link sets: data with the last in index order. As rpm builds them, only
    # regular files that are not ghosts join one.
    sets: dict[int, list[int]] = {}
    for i, f in enumerate(files):
        regular = f.mode & 0o170000 == 0o100000
        if f.inode and regular and not f.flags & (1 << 6):
            sets.setdefault(f.inode, []).append(i)
    payload = io.BytesIO()

    def pad() -> None:
        payload.write(b"\0" * (-payload.tell() % 4))

    order = package.order
    if order is None:
        order = [i for i, f in enumerate(files) if not f.flags & (1 << 6)]
    for i in order:
        f = files[i]
        data = f.link if f.mode & 0o170000 == 0o120000 else f.data
        linked = sets.get(f.inode, [])
        if i in linked and linked[-1] != i:
            data = b""
        entry_set = [j for j in order if files[j].entry_inode == f.entry_inode]
        if f.entry_inode and entry_set[-1] != i:
            data = b""
        pad()
        if package.stripped:
            payload.write(b"07070X" + b"%08x" % i)
        else:
            name = b"." + f.path + b"\0"
            inode, links = (f.entry_inode, 2) if f.entry_inode else (i + 1, 1)
            fields = [
                inode,
                f.mode,
                0,
                0,
                links,
                0,
                len(data),
                0,
                0,
                0,
                0,
                len(name),
                0,
            ]
            payload.write(b"070701" + b"".join(b"%08x" % v for v in fields) + name)
        pad()
        payload.write(data)
    pad()
    if package.stripped_end:
        payload.write(b"07070Xffffffff")
    else:
        trailer = b"TRAILER!!!\0"
        fields = [0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(trailer), 0]
        payload.write(b"070701" + b"".join(b"%08x" % v for v in fields) + trailer)
    pad()
    raw = payload.getvalue() + package.after_trailer
    if package.compressor == b"gzip":
        raw = gzip.compress(raw, mtime=0)
    lead = b"\xed\xab\xee\xdb" + bytes([package.lead_major, 0]) + b"\0" * 90
    header = rpm_header(tags)
    hashes = {273: hashlib.sha256, 269: hashlib.sha1}
    digests = {
        tag: (STRING, hashes[tag](header).hexdigest().encode())
        for tag in package.header_digests
    }
    signature = rpm_header({62: (BIN, b"\0" * 16), **digests, **package.signature})
    signature += b"\0" * (-len(signature) % 8)
    return lead + signature + header + raw
