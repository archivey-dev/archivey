"""More compression formats for archivey (https://archivey-dev.github.io/archivey/):
LZ4 (``.lz4``), Firefox's mozlz4 (``.jsonlz4``), Brotli (``.br``), lzop (``.lzo``),
bzip3 (``.bz3``) and Snappy (``.sz``), as single files, around another archive
(``.tar.lz4``), and inside the archives that use them (7z, SquashFS).

Installing this package is enough for lzop and Snappy: archivey finds it, and
``open_archive("x.lzo")`` works. LZ4 and mozlz4 also need ``lz4``, Brotli ``brotli`` and
bzip3 ``bzip3``. The constants are for a call that names the format::

    from archivey_compressors import LZ4

    reader = archivey.open_archive(source, format=LZ4)
"""

from __future__ import annotations

from typing import Final

from archivey import ArchiveFormat, ContainerFormat, StreamFormat
from archivey.types import ExtraKey

__all__ = ["BROTLI", "BZIP3", "LZ4", "LZOP", "MOZLZ4", "SNAPPY", "LzopExtra"]

LZ4 = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("lz4"))
"""An LZ4 file (``.lz4``), frames or the older legacy format. Needs ``lz4``."""

MOZLZ4 = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("mozlz4"))
"""Firefox's ``mozLz40`` files (``.jsonlz4``, ``.mozlz4``, ``.baklz4``, and
``addonStartup.json.lz4``): one raw LZ4 block behind a magic and the decoded size. Needs
``lz4``."""

BROTLI = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("br"))
"""A Brotli stream (``.br``, ``.brotli``). It has no signature, so archivey detects it by
the file name. Needs ``brotli``."""

LZOP = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("lzo"))
"""The ``.lzo`` files ``lzop`` writes: LZO1X blocks behind a header. Decoded with
``compress-utils`` when it is installed, else in Python, more than 20 times slower on
text."""

BZIP3 = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("bz3"))
"""The ``.bz3`` files the ``bzip3`` tool writes. Needs ``bzip3``; the decoder runs in a
child process unless ``process_isolation`` is ``NONE``."""

SNAPPY = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("sz"))
"""Snappy's framing format (``.sz``), as ``snzip`` and the Snappy libraries write it:
64 KiB chunks, each with a CRC-32C. Decoded in Python; ``cramjam`` or
``compress-utils`` makes it faster when installed, and ``google-crc32c`` or ``crc32c``
speeds up the checksum. Hadoop's ``.snappy`` and raw Snappy have no signature and are not
read."""


class LzopExtra:
    """The keys of ``ArchiveMember.extra`` for a ``.lzo`` file."""

    ORIGINAL_FILENAME: Final = ExtraKey[str]("lzop.original_filename")
    """The name the lzop header stores, as ``gzip.original_filename`` is for gzip."""
