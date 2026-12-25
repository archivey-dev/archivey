"""Disc and filesystem images for archivey (https://archivey-dev.github.io/archivey/): CD
and DVD images (``.iso``, ``.bin`` with or without ``.cue``) in ISO 9660 and UDF, and
SquashFS images (``.squashfs``, ``.sqfs``, ``.snap``).

Installing this package is enough: archivey finds it, and ``open_archive("x.iso")``
works. The constants are for a call that names the format::

    from archivey_disk_images import ISO

    reader = archivey.open_archive(source, format=ISO)
"""

from __future__ import annotations

from typing import Final

from archivey import ArchiveFormat
from archivey.types import ExtraKey

__all__ = ["ISO", "SQUASHFS", "IsoExtra", "SquashfsExtra"]

ISO = ArchiveFormat("iso")
"""A CD or DVD image: ISO 9660 with its Joliet and Rock Ridge names, or UDF, from a plain
image, a raw CD sector dump or a ``.cue`` sheet. Needs a source that can seek."""

SQUASHFS = ArchiveFormat("squashfs")
"""A SquashFS 4.0 filesystem image: a snap package or a live system's root, for example.
Needs a source that can seek."""


class IsoExtra:
    """The ``extra`` keys of ISO images."""

    VERSION: Final = ExtraKey[int]("iso.version")
    """In a member's ``extra``: the ``;N`` file version stripped from its name, in a
    plain ISO 9660 or Joliet listing. Versions of one name share it; the highest is
    listed last and is the current one."""
    NAMESPACE: Final = ExtraKey[str]("iso.namespace")
    """In the archive's ``extra``: the name tree the members are listed from,
    ``"rock_ridge"``, ``"udf"``, ``"joliet"`` or ``"iso9660"``."""


class SquashfsExtra:
    """The keys of ``ArchiveInfo.extra`` for a SquashFS image."""

    COMPRESSOR: Final = ExtraKey[str]("squashfs.compressor")
    """What the image's blocks are compressed with: ``"gzip"``, ``"lzma"``, ``"lzo"``,
    ``"xz"``, ``"lz4"`` or ``"zstd"``."""
    BLOCK_SIZE: Final = ExtraKey[int]("squashfs.block_size")
    """The size in bytes of the blocks a file is split into."""
