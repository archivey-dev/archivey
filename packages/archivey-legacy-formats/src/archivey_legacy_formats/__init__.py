"""Old formats for archivey (https://archivey-dev.github.io/archivey/): Unix
``compress`` files (``.Z``, ``.tar.Z``), and the compression methods of DOS-era ZIP
files (Shrink, Reduce, Implode and PKWARE's DCL Implode).

Installing this package is enough: archivey finds it, and ``open_archive("x.tar.Z")``
works. ``Z`` is for a call that names the format::

    from archivey_legacy_formats import Z

    reader = archivey.open_archive(source, format=Z)
"""

from __future__ import annotations

from archivey import ArchiveFormat, ContainerFormat, StreamFormat

__all__ = ["Z"]

Z = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("Z"))
"""A Unix ``compress`` file (``.Z``): one file, or the stream around another archive,
as in ``.tar.Z``."""
