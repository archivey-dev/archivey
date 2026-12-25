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

from typing import Final

from archivey import ArchiveFormat, ContainerFormat, StreamFormat
from archivey.types import ExtraKey

__all__ = [
    "AR",
    "CAB",
    "CPIO",
    "DEB",
    "MAKESELF",
    "PBZX",
    "PKG",
    "RPM",
    "XAR",
    "ArExtra",
    "CpioExtra",
    "DebExtra",
    "MakeselfExtra",
    "RpmExtra",
]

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


class ArExtra:
    """The keys of ``ArchiveInfo.extra`` for an ar archive. In a streaming pass both
    say what the pass has seen so far."""

    SYMBOL_TABLE: Final = ExtraKey[bool]("ar.symbol_table")
    """Whether the pass has seen a symbol table, which is not listed as a member."""
    DIALECT: Final = ExtraKey[str]("ar.dialect")
    """``"gnu"`` or ``"bsd"``. Absent until the pass has seen a name or a symbol table
    that shows it."""


class DebExtra:
    """The keys of ``ArchiveInfo.extra`` for a Debian package. They appear once the
    listing or iteration has read the control tar, on any source, and are absent right
    after ``open_archive``."""

    PACKAGE: Final = ExtraKey[str]("deb.package")
    """The control file's ``Package`` field."""
    VERSION: Final = ExtraKey[str]("deb.version")
    """The control file's ``Version`` field."""
    ARCHITECTURE: Final = ExtraKey[str]("deb.architecture")
    """The control file's ``Architecture`` field."""


class CpioExtra:
    """The keys of ``ArchiveInfo.extra`` for a CPIO archive."""

    VARIANT: Final = ExtraKey[str]("cpio.variant")
    """The variant, by the name GNU cpio's ``-H`` option gives it: ``"bin"``,
    ``"odc"``, ``"newc"`` or ``"crc"``. ``"bin-be"`` is a binary archive in
    big-endian order."""


class RpmExtra:
    """The keys of ``ArchiveInfo.extra`` for an RPM package."""

    NAME: Final = ExtraKey[str]("rpm.name")
    """The package's name, when its header has one, as for the other text keys."""
    VERSION: Final = ExtraKey[str]("rpm.version")
    """The version of the software in the package."""
    RELEASE: Final = ExtraKey[str]("rpm.release")
    """The release: which packaging of that version this is."""
    ARCH: Final = ExtraKey[str]("rpm.arch")
    """The architecture, such as ``"x86_64"`` or ``"noarch"``."""
    EPOCH: Final = ExtraKey[int]("rpm.epoch")
    """The epoch, which rpm compares before the version. Absent when the package has
    none."""
    SOURCE: Final = ExtraKey[bool]("rpm.source")
    """Whether this is a source package."""
    SIGNED: Final = ExtraKey[bool]("rpm.signed")
    """Whether the package carries a signature. archivey does not check it."""
    PAYLOAD_COMPRESSOR: Final = ExtraKey[str]("rpm.payload_compressor")
    """What the payload is compressed with, as the header names it, or ``"none"`` when it
    names nothing. ``"none"``, ``"identity"`` and ``"ufdio"`` mean not compressed."""


class MakeselfExtra:
    """The keys of ``ArchiveInfo.extra`` for a makeself installer."""

    LABEL: Final = ExtraKey[str]("makeself.label")
    """The label the archive was made with."""
    SCRIPT: Final = ExtraKey[str]("makeself.script")
    """The command the installer runs once it has unpacked."""
    TARGET_DIR: Final = ExtraKey[str]("makeself.target_dir")
    """The directory the installer unpacks to."""
    COMPRESSION: Final = ExtraKey[str]("makeself.compression")
    """What the payloads are compressed with: ``"gzip"``, ``"bzip2"``, ``"xz"``,
    ``"zstd"``, ``"lz4"``, ``"lzop"``, ``"bzip3"``, ``"compress"`` or ``"none"``."""
    ENCRYPTION: Final = ExtraKey[str]("makeself.encryption")
    """The encoding or encryption over the payloads: ``"base64"``, ``"openssl"`` or
    ``"gpg"``. Absent when there is none."""
    PAYLOADS: Final = ExtraKey[int]("makeself.payloads")
    """How many payloads the file holds."""
    SIGNED: Final = ExtraKey[bool]("makeself.signed")
    """Whether the script carries a signature. archivey does not check it."""
