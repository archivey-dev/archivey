"""Disc and filesystem images for archivey (https://archivey-dev.github.io/archivey/): CD
and DVD images (``.iso``, ``.bin`` with or without ``.cue``) in ISO 9660 and UDF, and
SquashFS images (``.squashfs``, ``.sqfs``, ``.snap``).

Installing this package is enough: archivey finds it, and ``open_archive("x.iso")``
works. The constants are for a call that names the format::

    from archivey_disk_images import ISO

    reader = archivey.open_archive(source, format=ISO)
"""

from __future__ import annotations

from archivey import ArchiveFormat

__all__ = ["ISO", "SQUASHFS"]

ISO = ArchiveFormat("iso")
"""A CD or DVD image: ISO 9660 with its Joliet and Rock Ridge names, or UDF, from a plain
image, a raw CD sector dump or a ``.cue`` sheet. Needs a source that can seek."""

SQUASHFS = ArchiveFormat("squashfs")
"""A SquashFS 4.0 filesystem image: a snap package or a live system's root, for example.
Needs a source that can seek."""
