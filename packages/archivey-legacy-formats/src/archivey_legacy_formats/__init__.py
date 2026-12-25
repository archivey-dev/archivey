"""Old formats for archivey (https://archivey-dev.github.io/archivey/): Unix
``compress`` files (``.Z``, ``.tar.Z``), LHA (``.lzh``), ARJ and Zoo archives, and the
compression methods of DOS-era ZIP files (Shrink, Reduce, Implode and PKWARE's DCL
Implode).

Installing this package is enough: archivey finds it, and ``open_archive("x.lzh")``
works. The constants are for a call that names the format::

    from archivey_legacy_formats import LHA

    reader = archivey.open_archive(source, format=LHA)
"""

from __future__ import annotations

import dataclasses
from typing import Final

from archivey import ArchiveFormat, ContainerFormat, StreamFormat
from archivey.types import ExtraKey

__all__ = ["ARJ", "LHA", "ZOO", "Z", "ZooExtra", "ZooOptions"]

LHA = ArchiveFormat("lha")
"""An LHA archive (``.lzh``, ``.lha``), from DOS, the Amiga and Japanese PCs. Header
levels 0 to 3 are read, with stored members (``-lh0-``, ``-lz4-``, ``-pm0-``) and the
``-lh1-``, ``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``, ``-lzs-`` and ``-lz5-`` methods.
Needs a source that can seek."""

ARJ = ArchiveFormat("arj")
"""An ARJ archive (``.arj``), from DOS and ARJ for Unix. Methods 0 to 4 are read, with
garbled (password-protected) members and volume sets. Needs a source that can seek."""

ZOO = ArchiveFormat("zoo")
"""A Zoo archive (``.zoo``), from Rahul Dhesi's ``zoo`` on Unix, DOS, VMS and the Amiga.
Stored, LZW and LZH members are read. Needs a source that can seek."""

Z = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("Z"))
"""A Unix ``compress`` file (``.Z``): one file, or the stream around another archive,
as in ``.tar.Z``."""


class ZooExtra:
    """The ``extra`` keys of Zoo: of a member, and the last of ``ArchiveInfo``."""

    METHOD: Final = ExtraKey[int]("zoo.method")
    """The method: 0 stored, 1 LZW, 2 LZH."""
    GENERATION: Final = ExtraKey[int]("zoo.generation")
    """The generation number (``name;2``) of a member that has one."""
    DELETED: Final = ExtraKey[bool]("zoo.deleted")
    """``True`` on a member marked deleted, listed with
    :attr:`ZooOptions.include_deleted`."""
    DELETED_COUNT: Final = ExtraKey[int]("zoo.deleted_count")
    """How many members the archive marks deleted, once it has been listed."""


@dataclasses.dataclass(frozen=True)
class ZooOptions:
    """Zoo settings, passed in ``ArchiveyConfig(format_options=[ZooOptions(...)])``."""

    include_deleted: bool = False
    """List the members marked deleted too. ``zoo`` deletes a member by marking it, and
    its data stays until the archive is packed. Such a member has
    ``is_current=False``, so ``extract_all()`` leaves it out."""
