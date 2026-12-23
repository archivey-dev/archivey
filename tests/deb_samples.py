"""Debian packages built from their tars, for the tests of the reader and archivey's
own."""

from __future__ import annotations

import bz2
import hashlib
import io
import lzma
import tarfile

CONTROL = b"Package: tiny\nVersion: 2:1.0-3\nArchitecture: amd64\n"
FILES = {"usr/a": b"alpha", "usr/b": b"beta" * 1000}


def tar_of(members: list[tuple[str, bytes | None]], compress: str = "") -> bytes:
    """A tar of (name, data) pairs, ``data`` None for a directory, compressed with
    ``compress`` (``""``, ``gz``, ``xz``, ``bz2`` or ``lzma``). A name ending in
    ``@link`` is a hard link and one ending in ``@symlink`` a symlink, ``data`` its
    target."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.mtime = 1_700_000_000
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif name.endswith("@link"):
                info.name = name.removesuffix("@link")
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode()
                tar.addfile(info)
            elif name.endswith("@symlink"):
                info.name = name.removesuffix("@symlink")
                info.type = tarfile.SYMTYPE
                info.linkname = data.decode()
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    raw = out.getvalue()
    if compress == "gz":
        import gzip

        return gzip.compress(raw, mtime=0)
    if compress == "xz":
        return lzma.compress(raw)
    if compress == "bz2":
        return bz2.compress(raw)
    if compress == "lzma":
        return lzma.compress(raw, format=lzma.FORMAT_ALONE)
    return raw


def ar(*members: tuple[bytes, bytes]) -> bytes:
    out = bytearray(b"!<arch>\n")
    for name, data in members:
        out += name.ljust(16) + b"0".ljust(12) + b"0".ljust(6) + b"0".ljust(6)
        out += b"100644".ljust(8) + str(len(data)).encode().ljust(10) + b"`\n" + data
        out += b"\n" * (len(data) & 1)
    return bytes(out)


def md5sums(files: dict[str, bytes]) -> bytes:
    return b"".join(
        hashlib.md5(data).hexdigest().encode() + b"  " + name.encode() + b"\n"
        for name, data in files.items()
    )


def deb(
    *,
    version: bytes = b"2.0\n",
    control: list[tuple[str, bytes | None]] | None = None,
    data: list[tuple[str, bytes | None]] | None = None,
    control_kind: str = "",
    data_kind: str = "xz",
    before: tuple[tuple[bytes, bytes], ...] = (),
    between: tuple[tuple[bytes, bytes], ...] = (),
    after: tuple[tuple[bytes, bytes], ...] = (),
    version_name: bytes = b"debian-binary",
) -> bytes:
    if control is None:
        control = [
            ("./", None),
            ("./control", CONTROL),
            ("./md5sums", md5sums(FILES)),
        ]
    if data is None:
        data = [("./", None), ("./usr/", None)]
        data += [(f"./{name}", content) for name, content in FILES.items()]
    control_name = b"control.tar" + (
        b"." + control_kind.encode() if control_kind else b""
    )
    data_name = b"data.tar" + (b"." + data_kind.encode() if data_kind else b"")
    return ar(
        *before,
        (version_name, version),
        (control_name, tar_of(control, control_kind)),
        *between,
        (data_name, tar_of(data, data_kind)),
        *after,
    )
