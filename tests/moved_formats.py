"""The compressed file types that archivey-compressors decodes, for tests that run with
and without the package: archivey knows the names on every install."""

from __future__ import annotations

from archivey import ArchiveFormat, ContainerFormat, StreamFormat


def _file(name: str) -> ArchiveFormat:
    return ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat(name))


BROTLI = _file("br")
BZIP3 = _file("bz3")
LZ4 = _file("lz4")
LZOP = _file("lzo")
MOZLZ4 = _file("mozlz4")
SNAPPY = _file("sz")
TAR_LZ4 = ArchiveFormat(ContainerFormat.TAR, StreamFormat("lz4"))
