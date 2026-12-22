"""RPM packages for archivey (https://archivey-dev.github.io/archivey/).

Installing this package is enough: archivey finds it, and ``open_archive("x.rpm")``
works. :data:`RPM` is the format, for a call that names it::

    from archivey_package_formats import RPM

    reader = archivey.open_archive(source, format=RPM)
"""

from __future__ import annotations

from archivey import ArchiveFormat

__all__ = ["RPM"]

RPM = ArchiveFormat("rpm")
"""An RPM package, binary or source: its files, listed from its header, with their data
from the CPIO payload that follows. Read in one forward pass, so from a pipe too."""
