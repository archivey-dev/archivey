"""A small macOS installer package, for the tests of its reader and archivey's own."""

from __future__ import annotations

import gzip

from tests.pbzx_util import make_pbzx, odc_cpio
from tests.xar_util import XarFile, write_xar

BIG = bytes(range(256)) * 400
PAYLOAD = odc_cpio(
    [
        (".", None),
        ("./Applications", None),
        ("./Applications/App.txt", b"hello"),
        ("./Applications/big.bin", BIG),
    ]
)
SCRIPTS = odc_cpio([("./postinstall", b"#!/bin/sh\nexit 0\n")])


def component(
    payload: bytes = PAYLOAD,
    scripts: bytes | None = SCRIPTS,
    *,
    pbzx: bool = True,
    payload_encoding: str = "none",
) -> list[XarFile]:
    """A component package's members: the payload in pbzx (``pkgbuild`` today) or
    gzip (older ones), the scripts in gzip."""
    files = [
        XarFile("Bom", b"BOMStore"),
        XarFile("PackageInfo", b"<pkg-info/>"),
        XarFile(
            "Payload",
            make_pbzx(payload) if pbzx else gzip.compress(payload),
            encoding=payload_encoding,
        ),
    ]
    if scripts is not None:
        files.append(XarFile("Scripts", gzip.compress(scripts), encoding="none"))
    return files


def product(*components: list[XarFile]) -> bytes:
    folders = [
        XarFile(f"app{n}.pkg", type="directory", children=files)
        for n, files in enumerate(components)
    ]
    return write_xar([XarFile("Distribution", b"<installer-gui-script/>"), *folders])


PRODUCT = product(component())
