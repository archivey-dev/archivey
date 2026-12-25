"""Apple disk images (``.dmg``) for archivey (https://archivey-dev.github.io/archivey/):
UDIF images, encrypted ones too, that hold an HFS+ or APFS volume.

Installing this package is enough: archivey finds it, and ``open_archive("x.dmg")``
works. The constant is for a call that names the format::

    from archivey_dmg import DMG

    reader = archivey.open_archive(source, format=DMG)
"""

from __future__ import annotations

from archivey import ArchiveFormat

__all__ = ["DMG"]

DMG = ArchiveFormat("dmg")
"""An Apple disk image: HFS+, HFSX and APFS volumes, compressed and encrypted images
included. Needs a source that can seek."""
