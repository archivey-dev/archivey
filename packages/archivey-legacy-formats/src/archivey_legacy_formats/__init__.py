"""Old formats for archivey (https://archivey-dev.github.io/archivey/): Unix
``compress`` files (``.Z``, ``.tar.Z``), LHA (``.lzh``) and ARJ archives, and the
compression methods of DOS-era ZIP files (Shrink, Reduce, Implode and PKWARE's DCL
Implode).

Installing this package is enough: archivey finds it, and ``open_archive("x.lzh")``
works. The constants are for a call that names the format::

    from archivey_legacy_formats import LHA

    reader = archivey.open_archive(source, format=LHA)
"""

from __future__ import annotations

from archivey import ArchiveFormat, ContainerFormat, StreamFormat

__all__ = ["ARJ", "LHA", "Z"]

LHA = ArchiveFormat("lha")
"""An LHA archive (``.lzh``, ``.lha``), from DOS, the Amiga and Japanese PCs. Header
levels 0 to 3 are read, with stored members (``-lh0-``, ``-lz4-``, ``-pm0-``) and the
``-lh1-``, ``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``, ``-lzs-`` and ``-lz5-`` methods.
Needs a source that can seek."""

ARJ = ArchiveFormat("arj")
"""An ARJ archive (``.arj``), from DOS and ARJ for Unix. Methods 0 to 4 are read, with
garbled (password-protected) members and volume sets. Needs a source that can seek."""

Z = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("Z"))
"""A Unix ``compress`` file (``.Z``): one file, or the stream around another archive,
as in ``.tar.Z``."""
