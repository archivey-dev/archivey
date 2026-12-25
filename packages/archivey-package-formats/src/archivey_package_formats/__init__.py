"""Software package formats for archivey (https://archivey-dev.github.io/archivey/):
RPM and Debian packages, the ar and CPIO archives such packages are made of, makeself
installers, XAR archives, macOS installer packages with their pbzx payloads, and
Microsoft cabinets.

Installing this package is enough: archivey finds it, and ``open_archive("x.rpm")``
works. Each format has a constant here, for a call that names it::

    from archivey_package_formats import RPM

    reader = archivey.open_archive(source, format=RPM)
"""

from __future__ import annotations

from archivey import ArchiveFormat, ContainerFormat, StreamFormat

__all__ = ["AR", "CAB", "CPIO", "DEB", "MAKESELF", "PBZX", "PKG", "RPM", "XAR"]

RPM = ArchiveFormat("rpm")
"""An RPM package, binary or source: its files, listed from its header, with their data
from the CPIO payload that follows. Read in one forward pass, so from a pipe too."""

MAKESELF = ArchiveFormat("makeself")
"""A makeself self-extracting archive (a ``.run`` installer): a shell script that states
where its payloads start, followed by one or more compressed TARs. Its files are the
TARs' files, payload after payload. Read in one forward pass, so from a pipe too."""

XAR = ArchiveFormat("xar")
"""A XAR archive (``.xar``), listed as the archive holds it: a macOS installer package's
``Payload`` is one member, not expanded. Needs a source that can seek."""

PKG = ArchiveFormat("pkg")
"""A macOS installer package (``.pkg``) or Xcode ``.xip``: a XAR archive whose
``Payload``, ``Scripts`` and ``Content`` members are listed as the files they hold,
under ``Payload/``, ``Scripts/`` and ``Content/``, as ``pkgutil --expand-full`` unpacks a
package. ``format=XAR`` reads the XAR layer instead. Needs a source that can seek."""

CAB = ArchiveFormat("cab")
"""A Microsoft cabinet (``.cab``): Windows updates, drivers and installer payloads.
Stored, MSZIP and LZX folders are read; needs a source that can seek."""

AR = ArchiveFormat("ar")
"""A Unix ar archive: a static library (``.a``, ``.lib``) or the outer layer of a ``.deb``
package. Read in one forward pass, so from a pipe and inside a compression stream too."""

DEB = ArchiveFormat("deb")
"""A Debian binary package (``.deb``): an ar archive holding a control tar and a data
tar. Listed as the files it installs, the control files under ``DEBIAN/``, as
``dpkg-deb -R`` unpacks it; ``format=AR`` reads the ar layer instead. Read in one forward
pass, so from a pipe too."""

CPIO = ArchiveFormat("cpio")
"""A CPIO archive in any of its variants (binary, odc, newc, crc): an initramfs or an RPM
payload, for example. Read in one forward pass, so from a pipe and inside a compression
stream too."""

PBZX = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("pbzx"))
"""A file in Apple's pbzx framing: xz chunks, or chunks stored as they are, behind a
chunk size. A macOS ``.pkg`` stores its ``Payload`` this way, and a ``.xip`` its
``Content``, each around a CPIO archive."""
