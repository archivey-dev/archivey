"""Apple disk images (``.dmg``) for archivey (https://archivey-dev.github.io/archivey/):
UDIF images, encrypted ones too, that hold an HFS+ or APFS volume.

Installing this package is enough: archivey finds it, and ``open_archive("x.dmg")``
works. The constant is for a call that names the format::

    from archivey_dmg import DMG

    reader = archivey.open_archive(source, format=DMG)
"""

from __future__ import annotations

from typing import Final

from archivey import ArchiveFormat
from archivey.types import ExtraKey

__all__ = ["DMG", "DmgExtra"]

DMG = ArchiveFormat("dmg")
"""An Apple disk image: HFS+, HFSX and APFS volumes, compressed and encrypted images
included. Needs a source that can seek."""


class DmgExtra:
    """The ``extra`` keys of Apple disk images. All but the first two are in the archive's
    ``extra`` (``ArchiveInfo``)."""

    XATTRS: Final = ExtraKey[dict[str, bytes | None]]("dmg.xattrs")
    """In a member's ``extra``: the extended attributes of the HFS+ or APFS file, by
    name, with each value up to 1 KiB; a longer value, or one APFS stores apart from
    the record, is ``None``. Absent when the file has none. Extraction does not
    write them. A transparently compressed file's ``com.apple.decmpfs`` holds its
    data and is not listed, nor are APFS's ``com.apple.fs.symlink`` (the symlink
    target) and ``com.apple.ResourceFork`` (the resource fork)."""
    RESOURCE_FORK_SIZE: Final = ExtraKey[int]("dmg.resource_fork_size")
    """In a member's ``extra``: the size of the file's resource fork, when it has one;
    its bytes are not read. Absent on a compressed file, whose resource fork holds
    its data."""
    FILESYSTEM: Final = ExtraKey[str]("dmg.filesystem")
    """``"HFS+"``, ``"HFSX"`` or ``"APFS"``, the first volume's."""
    VOLUME_NAME: Final = ExtraKey[str]("dmg.volume_name")
    """The volume's name, when the image holds one."""
    VOLUMES: Final = ExtraKey[list[str]]("dmg.volumes")
    """Every volume's name, in partition order. With more than one, each volume's
    members are under a top-level directory named after it (``Untitled`` for an
    empty name, `` 1``, `` 2``, ... after a name already taken, as macOS names its
    mount points)."""
    APFS_VOLUMES: Final = ExtraKey[list[str]]("dmg.apfs_volumes")
    """The names of the APFS volumes archivey lists, in container order; absent when
    the image holds none."""
    PARTITION_SCHEME: Final = ExtraKey[str]("dmg.partition_scheme")
    """``"GPT"``, ``"APM"`` or ``"none"``: where the partitions were found (``"none"``:
    the image's run tables)."""
    RUN_CODECS: Final = ExtraKey[list[str]]("dmg.run_codecs")
    """The codecs of the runs that store bytes, sorted: ``"raw"``, ``"adc"``,
    ``"zlib"``, ``"bzip2"``, ``"lzfse"``, ``"xz"``."""
    CODE_SIGNATURE: Final = ExtraKey[bool]("dmg.code_signature")
    """The image carries a code signature (not checked)."""
    ENCRYPTION: Final = ExtraKey[str]("dmg.encryption")
    """``"AES-128"``, ``"AES-192"`` or ``"AES-256"`` for an encrypted image
    (``hdiutil`` writes 128 and 256); absent otherwise."""
