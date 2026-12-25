"""Core data types for the Archivey public API.

The values a caller gets back from a reader or passes to one: formats
(:class:`ArchiveFormat` and the two names it is built from), members
(:class:`ArchiveMember` and its ``extra``), archive-level :class:`ArchiveInfo`,
format availability, and the extraction policies, progress and results. Readers build
these values; nothing here reads an archive. :mod:`archivey` re-exports the names a
caller uses, and callers should import them from there. The few it leaves out
(:class:`MemberStreams`, :class:`MagicSignature` and :class:`TrailerSignature`) are
used by archivey's own readers and detector, not by callers.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from enum import Enum, Flag, IntEnum, StrEnum, auto
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Final,
    Generic,
    Literal,
    NamedTuple,
    NoReturn,
    TypeVar,
    cast,
    overload,
)

from archivey.cost import CostReceipt, StreamCapability
from archivey.exceptions import ArchiveyError
from archivey.internal.dataclass_copy import copy_with
from archivey.internal.open_names import (
    OpenName,
    OpenValue,
    coerce_name,
    core_name,
    is_core_name,
    moved_constant,
    moved_name,
)
from archivey.internal.overrides import override

if TYPE_CHECKING:
    from archivey.diagnostics import Diagnostic

_V = TypeVar("_V")
_D = TypeVar("_D")


class MemberStreams(Flag):
    """The member-stream capabilities a reader was opened with.

    Callers declare these as booleans —
    ``open_archive(..., seekable_members=True, concurrent_operations=True)`` — and never
    construct a ``MemberStreams`` value. This flag set is the internal representation
    those booleans map to at the entry point, and what every backend receives. It is
    importable from :mod:`archivey.types` for backends and tests, not re-exported from
    ``archivey`` and not on the API page. It is **not** carried on
    :class:`~archivey.cost.CostReceipt` or in diagnostics, and no public reader attribute
    exposes it.

    Default (no bits set — ``MemberStreams(0)``) is the cheap contract:

    - at most one live member stream at a time
    - streams are forward-only (``seek()`` raises)

    ``CONCURRENT``
        Multiple overlapping ``open()`` calls are allowed. First-touch member
        materialization is coordinated (one build; waiters share the snapshot).
        ``close()`` does not wait for calls in flight: they raise
        ``ArchiveyUsageError`` at their next checkpoint. Callers still synchronize
        any *shared* stream objects they hand around. A pass (``__iter__``,
        ``stream_members``, ``extract_all``, ``verify_all``) has the reader to
        itself, as without the flag.
        Does **not** remove solid open-order cost — see :class:`~archivey.cost.AccessCost`.

    ``SEEKABLE``
        Member streams from random ``open()`` support ``seek()``. Without this
        flag, seek raises. A backward seek may re-decompress from the start
        (loud-slow-rewind) when there is no index or accelerator. This is a
        guarantee, not a request mask: a backend that can list a file member
        must also seek it when the flag is set. ``stream_members()`` yields
        never seek, with or without this flag: a pass is a single-pass
        decode on every format.
    """

    CONCURRENT = auto()
    SEEKABLE = auto()


class ContainerFormat(OpenName):
    """The archive format that holds the members, the first half of an
    :class:`~archivey.ArchiveFormat`: a constant for each one archivey ships, or any
    other name, such as a plugin's (``ContainerFormat("ace")``).

    A string, equal to a plain string of the same spelling. Building one checks the
    spelling only (ASCII letters, digits, ``.``, ``_`` and ``-``); a name no format
    goes by raises :class:`~archivey.ArchiveyUsageError` when a call uses it. Code that
    matches on one needs a default case.
    """

    __slots__ = ()

    ZIP: ClassVar[ContainerFormat] = core_name("zip")
    TAR: ClassVar[ContainerFormat] = core_name("tar")
    RAR: ClassVar[ContainerFormat] = core_name("rar")
    SEVEN_Z: ClassVar[ContainerFormat] = core_name("7z")
    ISO: ClassVar[ContainerFormat] = moved_name(
        "iso", package="archivey-disk-images", instead='ContainerFormat("iso")'
    )
    """Deprecated: the package ``archivey-disk-images`` reads CD and DVD images and has
    their constant, ``archivey_disk_images.ISO``. Write ``ContainerFormat("iso")``
    here."""
    AR: ClassVar[ContainerFormat] = moved_name(
        "ar", package="archivey-package-formats", instead='ContainerFormat("ar")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads ar archives and has
    their constant, ``archivey_package_formats.AR``. Write ``ContainerFormat("ar")``
    here."""
    DEB: ClassVar[ContainerFormat] = moved_name(
        "deb", package="archivey-package-formats", instead='ContainerFormat("deb")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads Debian packages and has
    their constant, ``archivey_package_formats.DEB``. Write ``ContainerFormat("deb")``
    here."""
    CPIO: ClassVar[ContainerFormat] = moved_name(
        "cpio", package="archivey-package-formats", instead='ContainerFormat("cpio")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads CPIO archives and has
    their constant, ``archivey_package_formats.CPIO``. Write ``ContainerFormat("cpio")``
    here."""
    RPM: ClassVar[ContainerFormat] = moved_name(
        "rpm", package="archivey-package-formats", instead='ContainerFormat("rpm")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads RPM packages and has
    their constant, ``archivey_package_formats.RPM``. Write ``ContainerFormat("rpm")``
    here."""
    MAKESELF: ClassVar[ContainerFormat] = moved_name(
        "makeself",
        package="archivey-package-formats",
        instead='ContainerFormat("makeself")',
    )
    """Deprecated: the package ``archivey-package-formats`` reads makeself archives and
    has their constant, ``archivey_package_formats.MAKESELF``. Write
    ``ContainerFormat("makeself")`` here."""
    SQUASHFS: ClassVar[ContainerFormat] = moved_name(
        "squashfs",
        package="archivey-disk-images",
        instead='ContainerFormat("squashfs")',
    )
    """Deprecated: the package ``archivey-disk-images`` reads SquashFS images and has
    their constant, ``archivey_disk_images.SQUASHFS``. Write
    ``ContainerFormat("squashfs")`` here."""
    XAR: ClassVar[ContainerFormat] = moved_name(
        "xar", package="archivey-package-formats", instead='ContainerFormat("xar")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads XAR archives and has
    their constant, ``archivey_package_formats.XAR``. Write ``ContainerFormat("xar")``
    here."""
    PKG: ClassVar[ContainerFormat] = moved_name(
        "pkg", package="archivey-package-formats", instead='ContainerFormat("pkg")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads macOS installer
    packages and has their constant, ``archivey_package_formats.PKG``. Write
    ``ContainerFormat("pkg")`` here."""
    CAB: ClassVar[ContainerFormat] = moved_name(
        "cab", package="archivey-package-formats", instead='ContainerFormat("cab")'
    )
    """Deprecated: the package ``archivey-package-formats`` reads Microsoft cabinets and
    has their constant, ``archivey_package_formats.CAB``. Write
    ``ContainerFormat("cab")`` here."""
    LHA: ClassVar[ContainerFormat] = moved_name(
        "lha", package="archivey-legacy-formats", instead='ContainerFormat("lha")'
    )
    """Deprecated: the package ``archivey-legacy-formats`` reads LHA archives and has
    their constant, ``archivey_legacy_formats.LHA``. Write ``ContainerFormat("lha")``
    here."""
    ARJ: ClassVar[ContainerFormat] = moved_name(
        "arj", package="archivey-legacy-formats", instead='ContainerFormat("arj")'
    )
    """Deprecated: the package ``archivey-legacy-formats`` reads ARJ archives and has
    their constant, ``archivey_legacy_formats.ARJ``. Write ``ContainerFormat("arj")``
    here."""
    DMG: ClassVar[ContainerFormat] = moved_name(
        "dmg", package="archivey-dmg", instead='ContainerFormat("dmg")'
    )
    """Deprecated: the package ``archivey-dmg`` reads Apple disk images and has their
    constant, ``archivey_dmg.DMG``. Write ``ContainerFormat("dmg")`` here."""
    DIRECTORY: ClassVar[ContainerFormat] = core_name("directory")
    """A folder on disk, read as if it were an archive."""
    RAW_STREAM: ClassVar[ContainerFormat] = core_name("raw_stream")
    """No container: a single compressed file, such as a ``.gz``. The
    :class:`~archivey.StreamFormat` says which compressor."""
    UNKNOWN: ClassVar[ContainerFormat] = core_name("unknown")
    """What detection reports when no format matches. Passing a format with this
    container to ``open_archive()`` or ``open_stream()`` raises
    :class:`~archivey.ArchiveyUsageError`."""


class StreamFormat(OpenName):
    """The compression around the whole container, the second half of an
    :class:`~archivey.ArchiveFormat`. Each value is the format's file extension.

    A constant for each one archivey ships, or any other name, such as a plugin
    codec's (``StreamFormat("lzham")``), as for :class:`~archivey.ContainerFormat`.
    """

    __slots__ = ()

    UNCOMPRESSED: ClassVar[StreamFormat] = core_name("uncompressed")
    """No compression around the container. ZIP, 7z, RAR, ISO and a plain TAR use this;
    their members can still be compressed inside."""
    GZIP: ClassVar[StreamFormat] = core_name("gz")
    BZIP2: ClassVar[StreamFormat] = core_name("bz2")
    XZ: ClassVar[StreamFormat] = core_name("xz")
    ZSTD: ClassVar[StreamFormat] = core_name("zst")
    LZ4: ClassVar[StreamFormat] = moved_name(
        "lz4", package="archivey-compressors", instead='StreamFormat("lz4")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes LZ4. Write
    ``StreamFormat("lz4")`` here."""
    LZIP: ClassVar[StreamFormat] = core_name("lz")
    LZMA_ALONE: ClassVar[StreamFormat] = core_name("lzma")
    """The legacy ``.lzma`` file format, also called LZMA Alone."""
    ZLIB: ClassVar[StreamFormat] = core_name("zz")
    BROTLI: ClassVar[StreamFormat] = moved_name(
        "br", package="archivey-compressors", instead='StreamFormat("br")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes Brotli. Write
    ``StreamFormat("br")`` here."""
    UNIX_COMPRESS: ClassVar[StreamFormat] = moved_name(
        "Z", package="archivey-legacy-formats", instead='StreamFormat("Z")'
    )
    """Deprecated: the package ``archivey-legacy-formats`` decodes Unix ``compress``
    files. Write ``StreamFormat("Z")`` here."""
    LZOP: ClassVar[StreamFormat] = moved_name(
        "lzo", package="archivey-compressors", instead='StreamFormat("lzo")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes ``lzop``'s ``.lzo``
    files. Write ``StreamFormat("lzo")`` here."""
    BZIP3: ClassVar[StreamFormat] = moved_name(
        "bz3", package="archivey-compressors", instead='StreamFormat("bz3")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes ``.bz3`` files. Write
    ``StreamFormat("bz3")`` here."""
    MOZLZ4: ClassVar[StreamFormat] = moved_name(
        "mozlz4", package="archivey-compressors", instead='StreamFormat("mozlz4")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes Firefox's
    mozlz4 files. Write ``StreamFormat("mozlz4")`` here."""
    SNAPPY: ClassVar[StreamFormat] = moved_name(
        "sz", package="archivey-compressors", instead='StreamFormat("sz")'
    )
    """Deprecated: the package ``archivey-compressors`` decodes Snappy's
    ``.sz`` files. Write ``StreamFormat("sz")`` here."""
    PBZX: ClassVar[StreamFormat] = moved_name(
        "pbzx", package="archivey-package-formats", instead='StreamFormat("pbzx")'
    )
    """Deprecated: the package ``archivey-package-formats`` decodes pbzx. Write
    ``StreamFormat("pbzx")`` here."""
    UU: ClassVar[StreamFormat] = core_name("uu")
    """uuencoded files (``.uu``, ``.uue``), including the ``begin-base64`` variant
    ``uuencode -m`` writes. Text before the ``begin`` line (a mail or news post's
    headers) is skipped."""
    BASE64: ClassVar[StreamFormat] = core_name("b64")
    """Bare base64 text (``.b64``, ``.base64``), in lines of one length or one long
    line. Detected without such a name only when it decodes to a known format's
    magic."""


@dataclass(frozen=True)
class ArchiveFormat:
    """A ``(container, stream)`` pair identifying how an archive is packaged.

    Prefer the named class attributes (``ArchiveFormat.ZIP``, ``ArchiveFormat.TAR_GZ``,
    …) over constructing pairs by hand. Those names are assigned immediately below
    the class body; the ``ClassVar`` declarations exist so type checkers see them
    without per-use suppressions. ``_FORMAT_NAMES`` is built from the same
    assignments so ``repr`` / ``display_name`` stay in sync automatically.

    A pair built by hand from strings, such as ``ArchiveFormat("tar", "gz")`` from a
    config file, is converted to the two name types at construction. A string that
    spells a constant in any case gives that constant, and any other well-formed one is
    kept as written: a plugin's format is ``ArchiveFormat("ace")``. Whether a format
    goes by the name is checked when a call uses it, which raises
    :class:`~archivey.ArchiveyUsageError` if none does.
    """

    container: ContainerFormat
    """The archive format, such as ``ZIP`` or ``TAR``."""

    stream: StreamFormat = StreamFormat.UNCOMPRESSED
    """The compression around the archive, such as ``GZIP`` for a ``.tar.gz``, or
    ``UNCOMPRESSED``."""

    if TYPE_CHECKING:
        # The constructor's input types, wider than the fields: a plain string is
        # converted in ``__post_init__``. ``@dataclass`` does not replace an
        # ``__init__`` the class body defines, and this one exists only for type
        # checkers, so the runtime keeps the generated one.
        # ``tests/test_api_surface.py`` fails if the two differ in anything but these
        # annotations.
        def __init__(
            self,
            container: ContainerFormat | str,
            stream: StreamFormat | str = ...,
        ) -> None: ...

    def __post_init__(self) -> None:
        # Converted, not only checked: a string pair would compare and hash equal to
        # the named format, while the code that decides behaviour tests ``container is
        # ContainerFormat.RAW_STREAM`` and would take the other branch for it. A name
        # of the other half's type is refused.
        if type(self.container) is not ContainerFormat:
            container = coerce_name(
                self.container,
                ContainerFormat,
                call="ArchiveFormat()",
                param="container=",
            )
            object.__setattr__(self, "container", container)
        if type(self.stream) is not StreamFormat:
            stream = coerce_name(
                self.stream, StreamFormat, call="ArchiveFormat()", param="stream="
            )
            object.__setattr__(self, "stream", stream)

    ZIP: ClassVar[ArchiveFormat]
    TAR: ClassVar[ArchiveFormat]
    TAR_GZ: ClassVar[ArchiveFormat]
    TAR_BZ2: ClassVar[ArchiveFormat]
    TAR_XZ: ClassVar[ArchiveFormat]
    TAR_ZST: ClassVar[ArchiveFormat]
    TAR_LZ4: ClassVar[ArchiveFormat]
    GZ: ClassVar[ArchiveFormat]
    BZ2: ClassVar[ArchiveFormat]
    XZ: ClassVar[ArchiveFormat]
    ZST: ClassVar[ArchiveFormat]
    LZ4: ClassVar[ArchiveFormat]
    LZIP: ClassVar[ArchiveFormat]
    LZMA_ALONE: ClassVar[ArchiveFormat]
    ZLIB: ClassVar[ArchiveFormat]
    BROTLI: ClassVar[ArchiveFormat]
    Z: ClassVar[ArchiveFormat]
    LZOP: ClassVar[ArchiveFormat]
    MOZLZ4: ClassVar[ArchiveFormat]
    SNAPPY: ClassVar[ArchiveFormat]
    PBZX: ClassVar[ArchiveFormat]
    BZIP3: ClassVar[ArchiveFormat]
    UU: ClassVar[ArchiveFormat]
    BASE64: ClassVar[ArchiveFormat]
    SEVEN_Z: ClassVar[ArchiveFormat]
    RAR: ClassVar[ArchiveFormat]
    ISO: ClassVar[ArchiveFormat]
    AR: ClassVar[ArchiveFormat]
    DEB: ClassVar[ArchiveFormat]
    CPIO: ClassVar[ArchiveFormat]
    RPM: ClassVar[ArchiveFormat]
    MAKESELF: ClassVar[ArchiveFormat]
    SQUASHFS: ClassVar[ArchiveFormat]
    XAR: ClassVar[ArchiveFormat]
    PKG: ClassVar[ArchiveFormat]
    CAB: ClassVar[ArchiveFormat]
    LHA: ClassVar[ArchiveFormat]
    ARJ: ClassVar[ArchiveFormat]
    DMG: ClassVar[ArchiveFormat]
    DIRECTORY: ClassVar[ArchiveFormat]
    UNKNOWN: ClassVar[ArchiveFormat]

    def file_extension(self) -> str:
        """The on-disk file extension for this format, without a leading dot.

        Used for extension-based naming and detection — e.g. choosing the output
        filename when converting between formats, or matching by extension in the
        detector. Examples: ``ZIP`` -> ``"zip"``, ``TAR_GZ`` -> ``"tar.gz"``,
        ``GZ`` -> ``"gz"``. Formats with no on-disk file representation
        (``DIRECTORY``, ``UNKNOWN``) return ``""``.
        """
        if self.container in (ContainerFormat.DIRECTORY, ContainerFormat.UNKNOWN):
            return ""
        if self.container == ContainerFormat.RAW_STREAM:
            # A bare single-file compressed stream (no container): the extension is
            # just the codec's own — GZ -> "gz", not "raw_stream.gz".
            return self.stream.value
        if self.stream == StreamFormat.UNCOMPRESSED:
            return self.container.value
        return f"{self.container.value}.{self.stream.value}"

    @property
    def outer_stream(self) -> StreamFormat | None:
        """The compression around the whole file, which
        :func:`~archivey.open_stream` removes: ``GZIP`` for a ``.gz`` and for a
        ``.tar.gz``. ``None`` when there is none, as for a ZIP, whose members are
        compressed one by one, or a plain TAR."""
        from archivey.internal.format_args import outer_stream_format

        stream = outer_stream_format(self)
        return None if stream is StreamFormat.UNCOMPRESSED else stream

    @property
    def display_name(self) -> str:
        """Human-readable name for this format, e.g. ``"ZIP"``, ``"TAR_GZ"``.

        Uses the predefined named-instance attribute name (``ZIP``, ``TAR_GZ``, …).
        A pair with no named constant, such as ``tar.lz``, gets ``CONTAINER_STREAM``
        from its two names (``"TAR_LZIP"``), or one of them alone when the other says
        nothing: the container's for an ``UNCOMPRESSED`` stream, the stream's for a
        ``RAW_STREAM`` container. A registered plugin's name is shown in capitals
        (``"ACE"``), and one no format goes by as it is written.
        """
        name = _FORMAT_NAMES.get(self)
        if name is not None:
            return name
        if self.stream is StreamFormat.UNCOMPRESSED:
            return _shown_name(self.container)
        if self.container is ContainerFormat.RAW_STREAM:
            return _shown_name(self.stream)
        return f"{_shown_name(self.container)}_{_shown_name(self.stream)}"

    @override
    def __repr__(self) -> str:
        name = _FORMAT_NAMES.get(self)
        if name is not None:
            return f"ArchiveFormat.{name}"
        return f"ArchiveFormat({self.container!r}, {self.stream!r})"


def _shown_name(name: ContainerFormat | StreamFormat) -> str:
    """``name`` as :attr:`ArchiveFormat.display_name` shows it."""
    if not is_core_name(name):
        # Imported here: the registry sits above this module. Only a name archivey has
        # no constant for asks it.
        from archivey.internal.registry import get_registry

        if not get_registry().knows_name(name):
            return str(name)
    return name.name


# Predefined named instances, assigned as class attributes.
ArchiveFormat.ZIP = ArchiveFormat(ContainerFormat.ZIP, StreamFormat.UNCOMPRESSED)
ArchiveFormat.TAR = ArchiveFormat(ContainerFormat.TAR, StreamFormat.UNCOMPRESSED)
ArchiveFormat.TAR_GZ = ArchiveFormat(ContainerFormat.TAR, StreamFormat.GZIP)
ArchiveFormat.TAR_BZ2 = ArchiveFormat(ContainerFormat.TAR, StreamFormat.BZIP2)
ArchiveFormat.TAR_XZ = ArchiveFormat(ContainerFormat.TAR, StreamFormat.XZ)
ArchiveFormat.TAR_ZST = ArchiveFormat(ContainerFormat.TAR, StreamFormat.ZSTD)
ArchiveFormat.TAR_LZ4 = moved_constant(
    "ArchiveFormat.TAR_LZ4",
    ArchiveFormat(ContainerFormat.TAR, StreamFormat("lz4")),
    package="archivey-compressors",
    instead='ArchiveFormat(ContainerFormat.TAR, StreamFormat("lz4"))',
)
ArchiveFormat.GZ = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.GZIP)
ArchiveFormat.BZ2 = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.BZIP2)
ArchiveFormat.XZ = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.XZ)
ArchiveFormat.ZST = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.ZSTD)
ArchiveFormat.LZ4 = moved_constant(
    "ArchiveFormat.LZ4",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("lz4")),
    package="archivey-compressors",
    instead="archivey_compressors.LZ4",
)
ArchiveFormat.LZIP = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.LZIP)
ArchiveFormat.LZMA_ALONE = ArchiveFormat(
    ContainerFormat.RAW_STREAM, StreamFormat.LZMA_ALONE
)
ArchiveFormat.ZLIB = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.ZLIB)
ArchiveFormat.BROTLI = moved_constant(
    "ArchiveFormat.BROTLI",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("br")),
    package="archivey-compressors",
    instead="archivey_compressors.BROTLI",
)
ArchiveFormat.Z = moved_constant(
    "ArchiveFormat.Z",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("Z")),
    package="archivey-legacy-formats",
    instead="archivey_legacy_formats.Z",
)
ArchiveFormat.LZOP = moved_constant(
    "ArchiveFormat.LZOP",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("lzo")),
    package="archivey-compressors",
    instead="archivey_compressors.LZOP",
)
ArchiveFormat.MOZLZ4 = moved_constant(
    "ArchiveFormat.MOZLZ4",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("mozlz4")),
    package="archivey-compressors",
    instead="archivey_compressors.MOZLZ4",
)
ArchiveFormat.SNAPPY = moved_constant(
    "ArchiveFormat.SNAPPY",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("sz")),
    package="archivey-compressors",
    instead="archivey_compressors.SNAPPY",
)
ArchiveFormat.BZIP3 = moved_constant(
    "ArchiveFormat.BZIP3",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("bz3")),
    package="archivey-compressors",
    instead="archivey_compressors.BZIP3",
)
ArchiveFormat.PBZX = moved_constant(
    "ArchiveFormat.PBZX",
    ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("pbzx")),
    package="archivey-package-formats",
    instead="archivey_package_formats.PBZX",
)
ArchiveFormat.UU = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.UU)
ArchiveFormat.BASE64 = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat.BASE64)
ArchiveFormat.SEVEN_Z = ArchiveFormat(
    ContainerFormat.SEVEN_Z, StreamFormat.UNCOMPRESSED
)
ArchiveFormat.RAR = ArchiveFormat(ContainerFormat.RAR, StreamFormat.UNCOMPRESSED)
ArchiveFormat.ISO = moved_constant(
    "ArchiveFormat.ISO",
    ArchiveFormat("iso"),
    package="archivey-disk-images",
    instead="archivey_disk_images.ISO",
)
ArchiveFormat.AR = moved_constant(
    "ArchiveFormat.AR",
    ArchiveFormat("ar"),
    package="archivey-package-formats",
    instead="archivey_package_formats.AR",
)
ArchiveFormat.DEB = moved_constant(
    "ArchiveFormat.DEB",
    ArchiveFormat("deb"),
    package="archivey-package-formats",
    instead="archivey_package_formats.DEB",
)
ArchiveFormat.CPIO = moved_constant(
    "ArchiveFormat.CPIO",
    ArchiveFormat("cpio"),
    package="archivey-package-formats",
    instead="archivey_package_formats.CPIO",
)
ArchiveFormat.RPM = moved_constant(
    "ArchiveFormat.RPM",
    ArchiveFormat("rpm"),
    package="archivey-package-formats",
    instead="archivey_package_formats.RPM",
)
ArchiveFormat.MAKESELF = moved_constant(
    "ArchiveFormat.MAKESELF",
    ArchiveFormat("makeself"),
    package="archivey-package-formats",
    instead="archivey_package_formats.MAKESELF",
)
ArchiveFormat.SQUASHFS = moved_constant(
    "ArchiveFormat.SQUASHFS",
    ArchiveFormat("squashfs"),
    package="archivey-disk-images",
    instead="archivey_disk_images.SQUASHFS",
)
ArchiveFormat.XAR = moved_constant(
    "ArchiveFormat.XAR",
    ArchiveFormat("xar"),
    package="archivey-package-formats",
    instead="archivey_package_formats.XAR",
)
ArchiveFormat.PKG = moved_constant(
    "ArchiveFormat.PKG",
    ArchiveFormat("pkg"),
    package="archivey-package-formats",
    instead="archivey_package_formats.PKG",
)
ArchiveFormat.CAB = moved_constant(
    "ArchiveFormat.CAB",
    ArchiveFormat("cab"),
    package="archivey-package-formats",
    instead="archivey_package_formats.CAB",
)
ArchiveFormat.LHA = moved_constant(
    "ArchiveFormat.LHA",
    ArchiveFormat("lha"),
    package="archivey-legacy-formats",
    instead="archivey_legacy_formats.LHA",
)
ArchiveFormat.ARJ = moved_constant(
    "ArchiveFormat.ARJ",
    ArchiveFormat("arj"),
    package="archivey-legacy-formats",
    instead="archivey_legacy_formats.ARJ",
)
ArchiveFormat.DMG = moved_constant(
    "ArchiveFormat.DMG",
    ArchiveFormat("dmg"),
    package="archivey-dmg",
    instead="archivey_dmg.DMG",
)
ArchiveFormat.DIRECTORY = ArchiveFormat(
    ContainerFormat.DIRECTORY, StreamFormat.UNCOMPRESSED
)
ArchiveFormat.UNKNOWN = ArchiveFormat(
    ContainerFormat.UNKNOWN, StreamFormat.UNCOMPRESSED
)

# Reverse map (instance -> attribute name) for __repr__, derived by introspecting the
# class attributes above so the names live in exactly one place.
_FORMAT_NAMES: dict[ArchiveFormat, str] = {
    value: name
    for name, value in vars(ArchiveFormat).items()
    if isinstance(value, ArchiveFormat)
}


class OptionalLibrary(OpenName):
    """A package that archivey or a plugin can decode with, by its import name.

    A constant for each one archivey uses, or any other import name, such as a plugin's
    (``OptionalLibrary("numpy")``). It is a string, equal to the plain one. Building
    one checks the spelling only: whether archivey knows the package is checked when a
    call uses it. ``archivey.core.list_known_libraries()`` lists the known ones.

    :attr:`MissingComponent.name` holds one of the constants when the missing component
    is one of archivey's own packages.
    """

    __slots__ = ()
    _listing: ClassVar[str] = "archivey.core.list_known_libraries() lists the packages"

    PYPPMD: ClassVar[OptionalLibrary] = core_name("pyppmd")
    """PPMd members in 7z and ZIP. archivey-speedups decodes them too, and is used
    instead when it is installed and allowed."""
    INFLATE64: ClassVar[OptionalLibrary] = core_name("inflate64")
    """Deflate64 members in ZIP and 7z."""
    BROTLI: ClassVar[OptionalLibrary] = core_name("brotli")
    """Brotli streams and 7z members. archivey-speedups decodes them too, and is used
    first when installed: turn off both to refuse Brotli."""
    LZ4: ClassVar[OptionalLibrary] = core_name("lz4")
    """LZ4 streams and 7z members."""
    BACKPORTS_ZSTD: ClassVar[OptionalLibrary] = core_name("backports.zstd")
    """Zstandard before Python 3.14."""
    COMPRESSION_ZSTD: ClassVar[OptionalLibrary] = core_name("compression.zstd")
    """Zstandard from Python 3.14, part of the standard library when the build has it."""
    RAPIDGZIP: ClassVar[OptionalLibrary] = core_name("rapidgzip")
    """The gzip, zlib, Deflate and bzip2 accelerator."""
    CRYPTOGRAPHY: ClassVar[OptionalLibrary] = core_name("cryptography")
    """AES decryption in ZIP, 7z and RAR."""
    COMPRESS_UTILS: ClassVar[OptionalLibrary] = core_name("compress_utils")
    """``compress-utils``: LZO1X in ``.lzo`` files and SquashFS images, and Snappy raw
    blocks in ``.sz`` files (chosen over cramjam when both are installed). archivey
    decodes both in Python without it, more slowly."""
    BZIP3: ClassVar[OptionalLibrary] = core_name("bz3")
    """The ``bzip3`` package (imported as ``bz3``): ``.bz3`` files."""
    CRAMJAM: ClassVar[OptionalLibrary] = core_name("cramjam")
    """Snappy raw blocks in ``.sz`` files. archivey decodes them in Python without it,
    more slowly."""
    GOOGLE_CRC32C: ClassVar[OptionalLibrary] = core_name("google_crc32c")
    """``google-crc32c``: the CRC-32C of ``.sz`` files. archivey computes it in Python
    without it, more slowly."""
    CRC32C: ClassVar[OptionalLibrary] = core_name("crc32c")
    """``crc32c``: the CRC-32C of ``.sz`` files, used when ``google-crc32c`` is not
    installed."""
    ARCHIVEY_SPEEDUPS: ClassVar[OptionalLibrary] = core_name("archivey_speedups")
    """``archivey-speedups``: archivey's own Rust decoders, faster and safer than the
    ones it runs otherwise: PPMd in 7z and ZIP (else pyppmd, in a child process), Brotli
    (else brotli), and, in place of Python decoders, CAB's LZX, Unix ``compress``
    (``.Z``), LZO, 7z's BCJ2, ARM64 and RISC-V filters, traditional ZIP encryption, the
    CRC-16 of LHA archives, and the LZFSE and LZVN of DMG images. The results are
    the same either way."""


BackendKindStr = Literal["reader", "codec", "library", "program"]
"""What a :class:`BackendUse` names: see :attr:`BackendUse.kind`."""


@dataclass(frozen=True)
class BackendUse:
    """One piece of code, package or program a reader ran to read its archive.

    ``reader.backends_used`` lists them. Experimental: any release may add a kind or
    change what a name holds.
    """

    kind: BackendKindStr
    """``"reader"``: the format reader, built in or a plugin. ``"codec"``: a plugin
    codec. ``"library"``: an optional package (an :class:`OptionalLibrary` value), or a
    module a plugin's ``requires`` names. ``"program"``: an external program."""

    name: str
    """``"archivey"`` for a built-in reader; a plugin's handler class, as
    ``module.QualName``; the package's import name; or the program's name, such as
    ``"unrar"``."""

    used_for: str
    """What it read: the format (``"RAR"``), or what a package or codec decoded
    (``"ppmd"``, ``"AES decryption"``)."""

    path: str | None = None
    """The absolute path of a program that ran, else ``None``."""


@dataclass(frozen=True)
class MissingComponent:
    """A package, extra, or external tool required for a format (or a codec inside it).

    Appears on :class:`~archivey.types.FormatAvailability` when something is absent, and as
    the ``requirement`` on internal codec/backend descriptors. Defined in this leaf
    module (not the registry) so codec descriptors can reference it without a
    registry ↔ codecs import cycle.
    """

    name: str
    """The package or program, such as ``"pyppmd"``, ``"brotli"`` or ``"unrar"``. For
    one of archivey's own packages it is the :class:`OptionalLibrary` member, which is
    a ``str``."""

    install_hint: str
    """For a package, the command that installs it, such as
    ``"pip install archivey[recommended]"``. For a program such as ``unrar``, the whole
    message a read raises without it. Empty for a plugin package that is
    installed and not loaded, or in use without the format asked for."""

    unlocks: tuple[str, ...] = ()
    """The codecs or features it enables, such as ``("ppmd",)``."""

    reason: str = ""
    """Why archivey does not use the package on this interpreter, where installing it
    would not help, such as ``"archivey does not use lz4 under PyPy, where its frame
    decoder crashes the interpreter"``. Empty when installing it is the fix."""

    @property
    def advice(self) -> str:
        """What a report of this component says to do: ``reason`` when set, otherwise
        ``install_hint``."""
        return self.reason or self.install_hint

    def message(self, purpose: str, *, note: str = "") -> str:
        """Text for the ``PackageNotInstalledError`` raised when this component is absent.

        Every raise site builds its message here so the advice a caller gets when a
        *read* fails cannot drift from the ``install_hint`` that listing and
        :class:`~archivey.types.FormatAvailability` report. The two used to be independent
        strings, and the extras consolidation updated the hints while every ``raise``
        kept advertising extras that no longer exist.

        ``note`` appends a sentence for cases where the bare hint would mislead (e.g.
        a backport that is pointless on a Python version shipping the module).

        When ``reason`` is set it replaces the install advice, which would not help.

        For package entries only: a program entry's ``install_hint`` is already a
        complete message.
        """
        # ``str()`` first: an OptionalLibrary's repr is its constant
        # (``OptionalLibrary.LZ4``), not the quoted name.
        name = str(self.name)
        if self.reason:
            text = f"The {name!r} package is required for {purpose}, but {self.reason}."
        else:
            text = (
                f"The {name!r} package is required for {purpose} ({self.install_hint})."
            )
        return f"{text} {note}" if note else text


class FormatSupport(Enum):
    """How much of a known format this installation can read."""

    FULL = "full"
    """The format can be read, with every optional codec and program it can use."""
    PARTIAL = "partial"
    """Archives in the common methods open, list and read, but an optional codec or
    program is missing."""
    NONE = "none"
    """The format cannot be read: its reader is missing, or for a single-file format,
    its only codec."""


@dataclass(frozen=True)
class FormatAvailability:
    """The support level of a format plus the components needed to raise it."""

    format: ArchiveFormat
    """The format this answer is about."""

    support: FormatSupport
    """How much of the format can be read."""

    missing: tuple[MissingComponent, ...] = ()
    """What to install to read more of the format. Empty when ``support`` is
    ``FULL``."""

    required_source: StreamCapability = StreamCapability.SEEKABLE
    """The weakest source shape this format can be read from.

    ``StreamCapability`` is ordered, so this is a *minimum*: a source is strong enough
    when ``availability.required_source <= reader.cost.stream_capability``. It exists so
    that "can I pipe this straight in, or must I buffer it to disk first?" is a query
    rather than a `StreamNotSeekableError` to catch.

    Independent of ``support`` — a format whose optional dependency is missing still
    answers the question. The ``SEEKABLE`` default is the conservative answer, and is
    what a format with no registered backend at all reports.
    """

    faster_with: tuple[MissingComponent, ...] = ()
    """Optional packages that are not installed and would make reading this format
    faster. Without them archivey reads the same data, more slowly: it decodes LZO and
    Snappy in Python, and gzip, zlib, DEFLATE and bzip2 without parallel decoding.

    Never changes ``support``. Empty when the format cannot be read, and when every
    package that would speed it up is installed. A package that ``config.formats``
    turns off, or that archivey does not use on this interpreter, is listed with its
    ``reason``, as in ``missing``. A package the ``config`` would not use even when
    installed is left out: rapidgzip under ``use_rapidgzip=OFF``, or under
    ``ProcessIsolation.NONE``.
    """


class MagicSignature(NamedTuple):
    """Exact magic-byte match declared by a backend/codec descriptor (not end-user API).

    Detection accepts a match on the byte comparison alone. Formats too unspecific
    for an exact magic (zlib's 2-byte CMF/FLG header) or with no signature (Brotli)
    use a content probe instead — see codec ``content_probe`` and ``format-detection``.
    """

    offset: int
    magic: bytes
    format: ArchiveFormat


class TrailerSignature(NamedTuple):
    """Exact magic at the start of a fixed-length block at the end of the source.

    ``preempts`` lists near-magic formats this trailer outranks. A UDIF image's
    first block is a real bzip2 or xz stream, so that hit is a block of the
    image and the trailer is the file.
    """

    length: int
    magic: bytes
    format: ArchiveFormat
    preempts: tuple[ArchiveFormat, ...] = ()


class MemberType(Enum):
    """Kind of archive entry."""

    FILE = "file"
    """A regular file. A device, FIFO or socket entry that carries data is a ``FILE``
    too, with ``extra["special_file_type"]`` saying what the archive called it."""
    DIRECTORY = "directory"
    SYMLINK = "symlink"
    """A symbolic link. ``link_target`` holds the target as stored."""
    HARDLINK = "hardlink"
    """A hard link to another member, whose data it shares. ``link_target`` is that
    member's listed name, and ``link_target_member`` is the member when the archive
    has it."""
    OTHER = "other"
    """An entry with no data that is not a file, directory or link, such as a device,
    FIFO or socket. Extraction refuses it under every policy."""
    ANTI = "anti"
    """A deletion marker from a 7z incremental update, saying that a file was removed.
    It is not a file (``is_file`` is false), and extraction skips it."""


# ``StrEnum`` because the member is a ``str``: ``str()`` and f-strings return the
# value. A public enum that does not subclass ``str``, such as ``MemberType``
# above, stays a plain ``Enum``, and ``str()`` of a member is ``Class.NAME``.
# ``tests/test_str_enums.py`` lists the ``StrEnum`` classes.
class HashAlgorithm(StrEnum):
    """Digest algorithms that may appear as keys in :attr:`ArchiveMember.hashes`."""

    CRC32 = "crc32"
    """CRC-32, as four big-endian bytes."""
    BLAKE2SP = "blake2sp"
    """BLAKE2sp, 32 bytes. Only RAR5 stores it."""
    MD5 = "md5"
    """MD5, 16 bytes. A Debian package's ``md5sums`` lists one per installed file, and
    a XAR archive may check its files with it."""
    SHA1 = "sha1"
    """SHA-1, 20 bytes. What a XAR archive checks its files with by default."""
    SHA224 = "sha224"
    """SHA-224, 28 bytes. A XAR archive may check its files with it."""
    SHA256 = "sha256"
    """SHA-256, 32 bytes. A XAR archive may check its files with it."""
    SHA384 = "sha384"
    """SHA-384, 48 bytes. A XAR archive may check its files with it."""
    SHA512 = "sha512"
    """SHA-512, 64 bytes. A XAR archive may check its files with it."""


class Verification(IntEnum):
    """How much of a member stream's data has been checked, from least to most.

    ``verified`` is the level reached so far on a member or its stream, and
    ``verifiable`` the most a read from the start to the end can reach. Above
    ``NONE``, ``verified == verifiable`` means every check the member carries has
    passed. At ``NONE`` nothing was proved, not even that the data is complete; after
    ``reader.verify_all()``, the members that failed are the ones it returns,
    whatever their levels. The levels are ordered, so
    ``member.verified >= Verification.LENGTH`` reads as "at least the length was
    checked".

    Experimental: any release, a patch included, may change or remove the levels, their
    names or what they mean.
    """

    NONE = 0
    """Nothing is proved: the member is encrypted and its password is not confirmed,
    not yet or only by a check that a wrong password can pass by chance, such as the
    one-byte check of old ZIP encryption."""
    UNLOCKED = 1
    """Nothing stands between the reader and the member's real bytes: the member is
    not encrypted, or its password passed a check a wrong password cannot pass by
    chance."""
    LENGTH = 2
    """As ``UNLOCKED``, and a read reached the end with the length and every
    end-of-data check passing: all the data is there, though its bytes are not
    proved."""
    CHECKSUM = 3
    """As ``LENGTH``, and every byte of the member passed a checksum stored with the
    data, at whatever layer it sits: the member's CRC-32 or BLAKE2sp, the WinZip AES
    authentication code, the checksum of a gzip, bzip2, lzip or zlib stream, or the
    checks of an xz, zstd or LZ4 file whose every stream or frame carries one, read
    from its start. A checksum over several members, such as a ``.tar.gz`` trailer or
    a 7z folder CRC, raises them all once it passes, read or not."""


class CompressionAlgorithm(OpenValue):
    """A compression method or filter in a member's :class:`CompressionMethod` chain.

    A constant for each one archivey names, or any other well-formed name, such as a
    plugin's method (``CompressionAlgorithm("oodle")``). Later versions may add
    constants. It is not a string: ``CompressionAlgorithm.XZ`` is unequal to ``"xz"``
    and to ``StreamFormat.XZ``, because :attr:`FormatPolicy.exclude
    <archivey.FormatPolicy.exclude>` takes both and they turn different things off.
    ``value`` is the name as a string.
    """

    __slots__ = ()
    _listing: ClassVar[str] = "The class's documentation lists the constants"

    STORED: ClassVar[CompressionAlgorithm] = core_name("stored")
    """No compression."""
    DEFLATE: ClassVar[CompressionAlgorithm] = core_name("deflate")
    DEFLATE64: ClassVar[CompressionAlgorithm] = core_name("deflate64")
    BZIP2: ClassVar[CompressionAlgorithm] = core_name("bzip2")
    LZMA: ClassVar[CompressionAlgorithm] = core_name("lzma")
    LZMA2: ClassVar[CompressionAlgorithm] = core_name("lzma2")
    ZSTD: ClassVar[CompressionAlgorithm] = core_name("zstd")
    LZ4: ClassVar[CompressionAlgorithm] = core_name("lz4")
    BROTLI: ClassVar[CompressionAlgorithm] = core_name("brotli")
    PPMD: ClassVar[CompressionAlgorithm] = core_name("ppmd")
    XZ: ClassVar[CompressionAlgorithm] = core_name("xz")
    """A complete ``.xz`` stream, with its own header and checks, as a ZIP member with
    method 95 stores it."""
    BCJ: ClassVar[CompressionAlgorithm] = core_name("bcj")
    """A filter that makes x86 executable code compress better. It does not compress
    by itself."""
    BCJ2: ClassVar[CompressionAlgorithm] = core_name("bcj2")
    """7z's variant of ``BCJ``, which splits the code into four streams."""
    DELTA: ClassVar[CompressionAlgorithm] = core_name("delta")
    """A filter that stores the difference between bytes a fixed distance apart. It
    does not compress by itself."""
    SHRINK: ClassVar[CompressionAlgorithm] = core_name("shrink")
    """ZIP method 1, an LZW variant from PKZIP 1.x. No current tool writes it."""
    IMPLODE: ClassVar[CompressionAlgorithm] = core_name("implode")
    """ZIP method 6, LZ77 with Shannon-Fano codes, from PKZIP 1.x. No current tool
    writes it."""
    REDUCE: ClassVar[CompressionAlgorithm] = core_name("reduce")
    """ZIP methods 2 to 5, a byte predictor with an LZ77 layer, from PKZIP 0.9x. No
    current tool writes it."""
    DCL_IMPLODE: ClassVar[CompressionAlgorithm] = core_name("dcl_implode")
    """ZIP method 10, the stream format of PKWARE's Data Compression Library (DCL),
    which is not the same as ``IMPLODE``. Old installers and games use it too."""
    LZO: ClassVar[CompressionAlgorithm] = core_name("lzo")
    """Raw LZO1X with no header, as SquashFS stores a block. Not the ``.lzo`` file
    format, which is ``StreamFormat("lzo")``."""
    LZX: ClassVar[CompressionAlgorithm] = core_name("lzx")
    """Microsoft's LZX, as cabinets store it: LZ77 with Huffman codes over a window
    of 32 KiB to 2 MiB."""
    LZH: ClassVar[CompressionAlgorithm] = core_name("lzh")
    """LHA's LZ77 methods: with Huffman codes, ``-lh1-`` to ``-lh7-`` and their kin,
    and without, LArc's ``-lzs-`` and ``-lz5-``; ARJ's methods 1 to 3; and Zoo's LZH.
    ``ArchiveMember.extra["lha.method"]`` or ``["arj.method"]`` names the exact
    method."""
    ARJ_FAST: ClassVar[CompressionAlgorithm] = core_name("arj_fast")
    """ARJ's method 4, "fastest": LZ77 with no Huffman codes."""
    QUANTUM: ClassVar[CompressionAlgorithm] = core_name("quantum")
    """Quantum, an older cabinet method. archivey lists its members but cannot read
    them."""
    RAR: ClassVar[CompressionAlgorithm] = core_name("rar")
    """RAR's own compression, any version. Not the same as ``ContainerFormat.RAR``,
    which is the archive format."""
    LZW: ClassVar[CompressionAlgorithm] = core_name("lzw")
    """LZW as the Unix ``compress`` tool writes it, the method of a ``.Z`` file
    (``StreamFormat("Z")``)."""
    BZIP3: ClassVar[CompressionAlgorithm] = core_name("bzip3")
    """bzip3's block-sorting compression, the method of a ``.bz3`` file
    (``StreamFormat("bz3")``). Not the same as ``BZIP2``."""
    SNAPPY: ClassVar[CompressionAlgorithm] = core_name("snappy")
    """Snappy, the method of a ``.sz`` file (``StreamFormat("sz")``)."""
    LZFSE: ClassVar[CompressionAlgorithm] = core_name("lzfse")
    """Apple's LZFSE, as macOS disk images (``ULFO``) store their data. A stream may
    hold LZVN blocks too, so excluding ``LZVN`` excludes LZFSE as well."""
    LZVN: ClassVar[CompressionAlgorithm] = core_name("lzvn")
    """Apple's LZVN with no LZFSE framing, as HFS+ and APFS transparent compression
    stores a file (decmpfs types 7 and 8)."""
    ADC: ClassVar[CompressionAlgorithm] = core_name("adc")
    """Apple Data Compression, a small LZ77 that old disk images (``UDCO``) use."""
    UNKNOWN: ClassVar[CompressionAlgorithm] = core_name("unknown")
    """A method archivey does not recognise. Listing still works."""


@dataclass(frozen=True)
class CompressionMethod:
    """One codec in a member's filter chain.

    Members store ``tuple[CompressionMethod, ...]``. Order matches the compress /
    pack direction: pre-filters first, packing codec last (closest to the stored
    bytes). Example: 7z ``(BCJ2, LZMA2)`` — decompress by applying LZMA2, then BCJ2.
    """

    algo: CompressionAlgorithm
    """The method or filter."""

    level: int | None = None
    """RAR only: the compression level, from 1 (fastest) to 5 (best), as ``rar -m1``
    to ``-m5`` set it. A stored RAR member is ``STORED`` with no level, and other
    formats leave it ``None``."""

    properties: bytes | None = None
    """7z only: the coder's properties as stored, such as LZMA's dictionary size.
    Other formats leave it ``None``."""


class CreateSystem(Enum):
    """The operating system that wrote a member, in :attr:`ArchiveMember.create_system`.

    The values are ZIP's "version made by" host numbers. Other formats map their own
    host field onto them:

    - ZIP: any of these values, and ``UNKNOWN`` for a number not listed here. A pass
      over a pipe leaves it ``None`` until it reaches the central directory.
    - RAR 1.5 to 4: ``FAT`` (MS-DOS), ``OS2_HPFS``, ``WINDOWS_NTFS``, ``UNIX``,
      ``MACINTOSH`` or ``BEOS``; ``UNKNOWN`` for any other host byte.
    - RAR5: ``WINDOWS_NTFS`` or ``UNIX``.
    - ARJ: ``FAT`` (MS-DOS), ``UNIX`` (and NeXT), ``AMIGA``, ``MACINTOSH``,
      ``OS2_HPFS``, ``ATARI_ST``, ``OPENVMS``, ``VFAT`` (Windows 95) or
      ``WINDOWS_NTFS`` (Win32); ``UNKNOWN`` for any other host byte.
    - 7z records no host. archivey reports ``UNIX`` when the member stores a Unix mode,
      and ``WINDOWS_NTFS`` otherwise.
    - TAR, ISO, a directory and a single-file format such as ``.gz`` leave
      ``create_system`` as ``None``.
    """

    FAT = 0
    AMIGA = 1
    OPENVMS = 2
    UNIX = 3
    VM_CMS = 4
    ATARI_ST = 5
    OS2_HPFS = 6
    MACINTOSH = 7
    Z_SYSTEM = 8
    CPM = 9
    WINDOWS_NTFS = 10
    MVS = 11
    VSE = 12
    ACORN_RISC = 13
    VFAT = 14
    ALTERNATE_MVS = 15
    BEOS = 16
    TANDEM = 17
    OS_400 = 18
    OS_X_DARWIN = 19
    UNKNOWN = 255


class ExtraKey(str, Generic[_V]):
    """A key of ``ArchiveMember.extra`` or ``ArchiveInfo.extra`` that knows the type of
    its value.

    ``extra[ZipExtra.COMPRESS_TYPE]`` is an ``int`` to a type checker, and
    ``extra.get(ZipExtra.COMPRESS_TYPE)`` an ``int | None``. The key is a string equal
    to its spelling, so ``extra["zip.compress_type"]`` finds the same value, typed
    ``object``. A format plugin makes its own::

        class AceExtra:
            GENERATION: Final = ExtraKey[int]("ace.generation")

    and lists them in its handler's ``extra_keys``. The type is for the type checker:
    archivey does not check the value.

    At run time ``ExtraKey[int]("ace.generation")`` is the plain string. The readers use
    these constants as dictionary keys, and some serializers (``orjson``, ``PyYAML``'s
    ``safe_dump``) refuse a key that is a subclass of ``str``.
    """

    __slots__ = ()

    if not TYPE_CHECKING:

        def __new__(cls, key: str) -> str:
            return str(key)


EXTRA_IS_JUNCTION: Final = ExtraKey[bool]("is_junction")
"""Key in ``ArchiveMember.extra`` marking a member as a Windows NTFS junction. The formats
ZIP, 7z and RAR can all describe a junction, so this key is deliberately NOT
namespaced under a single format like "zip.". Which readers actually set it is a
narrower list: see ``ArchiveMember.is_junction``."""

EXTRA_IS_REPARSE_POINT: Final = ExtraKey[bool]("is_reparse_point")
"""Key in ``ArchiveMember.extra`` marking a member that the archive recorded as a Windows
reparse point — a Windows symlink or a junction, as opposed to a POSIX symlink. Set
whenever the archive says so: the FILE_ATTRIBUTE_REPARSE_POINT bit for ZIP and 7z,
the redirect type for RAR5, and the live entry for a directory scan on Windows. Not
namespaced, for the same reason as EXTRA_IS_JUNCTION.

Every junction is a reparse point, but not every reparse point is a junction, and the
two keys answer different questions from different places: this one comes off metadata
the archive always carries, while EXTRA_IS_JUNCTION needs the reparse *tag*, which
lives in the member's data and which 7-Zip does not store for a directory reparse
point. So a junction written by 7-Zip carries this key and not that one."""

EXTRA_IS_FILE_COPY: Final = ExtraKey[bool]("is_file_copy")
"""Key in ``ArchiveMember.extra`` marking a FILE member whose bytes the archive stores once,
under an earlier member: a RAR5 "file reference" (``rar -oi``). The member reads and
extracts as an independent file; ``link_target`` names the source as stored and
``link_target_member`` is the source member. Only RAR sets it today; not namespaced,
as the idea is not RAR's alone."""

EXTRA_ALTERNATE_RAW_NAME: Final = ExtraKey[bytes]("alternate_raw_name")
"""Key in ``ArchiveMember.extra`` holding the other stored spelling of a member's name, as
bytes, when the archive stores the name twice and ``raw_name`` is the spelling
``name`` was decoded from. ZIP sets it when an Info-ZIP Unicode Path extra field
(0x7075) names the member: the field's UTF-8 bytes are ``raw_name`` and the header's
legacy bytes are here. Not namespaced, as other formats store a name twice too."""

EXTRA_SIZE_MOD_2_32: Final = ExtraKey[int]("size_mod_2_32")
"""Key in ``ArchiveMember.extra`` holding the member's size modulo 2**32, when the archive
stores only that and ``size`` is None until a read counts it. ZIP sets it for a member
of a macOS Archive Utility ZIP whose size past 4 GiB the format cannot settle. Not
namespaced: other formats store a 32-bit size too (gzip's ISIZE)."""

SpecialFileType = Literal["fifo", "char_device", "block_device", "socket", "unknown"]
"""Values of ``extra["special_file_type"]``: the stored type of a device, FIFO or socket
entry as the format recorded it, or ``"unknown"`` for file-type bits no Unix type uses."""

EXTRA_SPECIAL_FILE_TYPE: Final = ExtraKey[SpecialFileType]("special_file_type")
"""What the archive called a member whose stored type is a device, FIFO, socket or an
unknown file type: set on every such member, the stream-less ``OTHER`` and the
data-bearing ``FILE`` alike (design rule DR-25). Not namespaced: TAR, ZIP, 7z, RAR
and ISO all carry one."""


# The keys of one format each. A format that moves to a package of its own takes its
# class along (openspec/changes/plugin-platform).


class ZipExtra:
    """The ``extra`` keys of ZIP."""

    COMPRESS_TYPE: Final = ExtraKey[int]("zip.compress_type")
    AES_VENDOR_VERSION: Final = ExtraKey[int]("zip.aes_vendor_version")
    AES_STRENGTH: Final = ExtraKey[int]("zip.aes_strength")
    AES_ACTUAL_METHOD: Final = ExtraKey[int]("zip.aes_actual_method")
    EXTRA_FIELDS: Final = ExtraKey[dict[int, bytes]]("zip.extra_fields")
    VOLUME_COUNT: Final = ExtraKey[int]("zip.volume_count")


class TarExtra:
    """The ``extra`` keys of TAR."""

    TYPE: Final = ExtraKey[bytes]("tar.type")
    PAX_HEADERS: Final = ExtraKey[Mapping[str, str]]("tar.pax_headers")
    DEVMAJOR: Final = ExtraKey[int]("tar.devmajor")
    DEVMINOR: Final = ExtraKey[int]("tar.devminor")


class RarExtra:
    """The ``extra`` keys of RAR."""

    EXTRACT_VERSION: Final = ExtraKey[int]("rar.extract_version")
    FILE_VERSION: Final = ExtraKey[int]("rar.file_version")
    TWEAKED_CRC32: Final = ExtraKey[int]("rar.tweaked_crc32")
    TWEAKED_BLAKE2SP: Final = ExtraKey[bytes]("rar.tweaked_blake2sp")
    VOLUME_COUNT: Final = ExtraKey[int]("rar.volume_count")


class SevenZExtra:
    """The ``extra`` keys of 7z."""

    VOLUME_COUNT: Final = ExtraKey[int]("7z.volume_count")


class GzipExtra:
    """The ``extra`` keys of gzip."""

    ORIGINAL_FILENAME: Final = ExtraKey[str]("gzip.original_filename")
    ISIZE: Final = ExtraKey[int]("gzip.isize")


class LzopExtra:
    """The ``extra`` keys of lzop."""

    ORIGINAL_FILENAME: Final = ExtraKey[str]("lzop.original_filename")


class UuExtra:
    """The ``extra`` keys of uuencode."""

    ORIGINAL_FILENAME: Final = ExtraKey[str]("uu.original_filename")


class IsoExtra:
    """The ``extra`` keys of ISO."""

    VERSION: Final = ExtraKey[int]("iso.version")
    NAMESPACE: Final = ExtraKey[str]("iso.namespace")


class ArExtra:
    """The ``extra`` keys of ar."""

    SYMBOL_TABLE: Final = ExtraKey[bool]("ar.symbol_table")
    DIALECT: Final = ExtraKey[str]("ar.dialect")


class DebExtra:
    """The ``extra`` keys of deb."""

    PACKAGE: Final = ExtraKey[str]("deb.package")
    VERSION: Final = ExtraKey[str]("deb.version")
    ARCHITECTURE: Final = ExtraKey[str]("deb.architecture")


class CpioExtra:
    """The ``extra`` keys of CPIO."""

    VARIANT: Final = ExtraKey[str]("cpio.variant")


class RpmExtra:
    """The ``extra`` keys of RPM."""

    NAME: Final = ExtraKey[str]("rpm.name")
    VERSION: Final = ExtraKey[str]("rpm.version")
    RELEASE: Final = ExtraKey[str]("rpm.release")
    ARCH: Final = ExtraKey[str]("rpm.arch")
    EPOCH: Final = ExtraKey[int]("rpm.epoch")
    SOURCE: Final = ExtraKey[bool]("rpm.source")
    SIGNED: Final = ExtraKey[bool]("rpm.signed")
    PAYLOAD_COMPRESSOR: Final = ExtraKey[str]("rpm.payload_compressor")


class MakeselfExtra:
    """The ``extra`` keys of makeself."""

    LABEL: Final = ExtraKey[str]("makeself.label")
    SCRIPT: Final = ExtraKey[str]("makeself.script")
    TARGET_DIR: Final = ExtraKey[str]("makeself.target_dir")
    COMPRESSION: Final = ExtraKey[str]("makeself.compression")
    ENCRYPTION: Final = ExtraKey[str]("makeself.encryption")
    PAYLOADS: Final = ExtraKey[int]("makeself.payloads")
    SIGNED: Final = ExtraKey[bool]("makeself.signed")


class SquashfsExtra:
    """The ``extra`` keys of SquashFS."""

    COMPRESSOR: Final = ExtraKey[str]("squashfs.compressor")
    BLOCK_SIZE: Final = ExtraKey[int]("squashfs.block_size")


class LhaExtra:
    """The ``extra`` keys of LHA."""

    METHOD: Final = ExtraKey[str]("lha.method")
    HEADER_LEVEL: Final = ExtraKey[int]("lha.header_level")
    OS_ID: Final = ExtraKey[str]("lha.os_id")
    MAC_TYPE: Final = ExtraKey[bytes]("lha.mac_type")
    MAC_CREATOR: Final = ExtraKey[bytes]("lha.mac_creator")


class ArjExtra:
    """The ``extra`` keys of ARJ."""

    METHOD: Final = ExtraKey[int]("arj.method")
    FILE_TYPE: Final = ExtraKey[int]("arj.file_type")


class ZooExtra:
    """The ``extra`` keys of Zoo."""

    METHOD: Final = ExtraKey[int]("zoo.method")
    GENERATION: Final = ExtraKey[int]("zoo.generation")
    DELETED: Final = ExtraKey[bool]("zoo.deleted")
    DELETED_COUNT: Final = ExtraKey[int]("zoo.deleted_count")


class DmgExtra:
    """The ``extra`` keys of DMG."""

    XATTRS: Final = ExtraKey[dict[str, bytes | None]]("dmg.xattrs")
    RESOURCE_FORK_SIZE: Final = ExtraKey[int]("dmg.resource_fork_size")
    FILESYSTEM: Final = ExtraKey[str]("dmg.filesystem")
    VOLUME_NAME: Final = ExtraKey[str]("dmg.volume_name")
    VOLUMES: Final = ExtraKey[list[str]]("dmg.volumes")
    APFS_VOLUMES: Final = ExtraKey[list[str]]("dmg.apfs_volumes")
    PARTITION_SCHEME: Final = ExtraKey[str]("dmg.partition_scheme")
    RUN_CODECS: Final = ExtraKey[list[str]]("dmg.run_codecs")
    CODE_SIGNATURE: Final = ExtraKey[bool]("dmg.code_signature")
    ENCRYPTION: Final = ExtraKey[str]("dmg.encryption")


EXTRA_RAR_EXTRACT_VERSION: Final = RarExtra.EXTRACT_VERSION
"""RAR3 FILE-header ``UNP_VER`` byte as stored (unvalidated); RAR5 reports 50
because RAR5 records no per-file unpack version. Lives here, not on
CompressionMethod.level, which carries the method-byte offset instead."""


class _ReadOnlyDict(dict[str, str]):
    """A ``dict`` that refuses changes, the value of ``extra["tar.pax_headers"]``.

    Members that carry only a TAR archive's PAX global records share one of these, so
    a change made through one member would show on the others. Every method that
    changes it raises ``TypeError``. It stays a ``dict``, so ``json.dumps`` and
    ``isinstance(value, dict)`` accept it. A copy, a deep copy or a pickle round trip
    gives a plain ``dict``, which the caller owns and may change.
    """

    __slots__ = ()

    def _refuse(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("extra['tar.pax_headers'] is read-only; copy it with dict()")

    @override
    def __setitem__(self, key: str, value: str, /) -> NoReturn:
        self._refuse()

    @override
    def __delitem__(self, key: str, /) -> NoReturn:
        self._refuse()

    @override
    def __ior__(self, value: object, /) -> NoReturn:
        self._refuse()

    @override
    def clear(self) -> NoReturn:
        self._refuse()

    @override
    def pop(self, key: object, /, *default: object) -> NoReturn:
        self._refuse()

    @override
    def popitem(self) -> NoReturn:
        self._refuse()

    @override
    def setdefault(self, key: str, default: str = "", /) -> NoReturn:
        self._refuse()

    @override
    def update(self, *args: object, **kwargs: object) -> NoReturn:
        self._refuse()

    @override
    def __reduce__(self) -> tuple[type[dict[str, str]], tuple[dict[str, str]]]:
        return (dict, (dict(self),))

    def __copy__(self) -> dict[str, str]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, object]) -> dict[str, str]:
        return dict(self)


class _ExtraBag(dict[str, object]):
    """A ``dict[str, object]`` in which an :class:`ExtraKey` reads as its value's type."""

    __slots__ = ()

    # For type checkers only, so a read at runtime is ``dict``'s own. An ``ExtraKey`` is
    # a ``str`` too, so its overloads come first. ``get`` takes any ``object`` as its
    # key, as ``dict.get`` does. Measured on pyright, mypy, pyrefly and ty: none reports
    # a caller's subscript or ``get``. pyright and mypy --strict report the ``get``
    # override itself, which a caller does not see.
    if TYPE_CHECKING:

        @overload
        def __getitem__(self, key: ExtraKey[_V], /) -> _V: ...
        @overload
        def __getitem__(self, key: str, /) -> object: ...
        @override
        def __getitem__(self, key: str, /) -> object: ...

        @overload
        def get(self, key: ExtraKey[_V], default: None = None, /) -> _V | None: ...
        @overload
        def get(self, key: ExtraKey[_V], default: _D, /) -> _V | _D: ...
        @overload
        def get(self, key: object, default: object = None, /) -> object: ...
        @override
        def get(self, key: object, default: object = None, /) -> object: ...


class MemberExtra(_ExtraBag):
    """Per-member format-specific metadata on :class:`~archivey.ArchiveMember`.

    A ``dict[str, object]``. A key constant (:class:`ExtraKey`) gives the value's type
    to a type checker, from a subscript and from ``.get()``:
    ``extra[ZipExtra.COMPRESS_TYPE]`` is an ``int``. A plain string finds the same
    value, typed ``object``. Each format has a class of constants in this module
    (:class:`ZipExtra`, :class:`TarExtra`, …): the part of the key after the dot, in
    capitals. The ``EXTRA_*`` constants name the keys several formats share.

    Writes are not type-checked. Assign a ``MemberExtra({...})`` (or mutate the
    existing bag); a bare dict is not assignable to the field.

    Known keys:

    * ``is_junction`` (``bool``) — ZIP, 7z, RAR, directory. A Windows NTFS
      junction; ZIP and 7z set it only when the writer stored the junction's
      reparse data, and 7-Zip does not. Implies ``is_reparse_point``.
    * ``is_reparse_point`` (``bool``) — ZIP, 7z, RAR, directory. The weaker,
      metadata-only sibling of ``is_junction``: a Windows symlink or junction
      rather than a POSIX one.
    * ``is_file_copy`` (``bool``) — RAR. A ``FILE`` member whose bytes the archive
      stores once under an earlier member (a RAR5 file reference, ``rar -oi``).
      ``link_target`` names that source and ``link_target_member`` is it.
    * ``special_file_type`` (``"fifo" | "char_device" | "block_device" | "socket" |
      "unknown"``) — every format. What the entry's stored Unix mode (ZIP, 7z, RAR,
      Rock Ridge) or TAR typeflag named when that is a device, FIFO or socket;
      ``"unknown"`` is a mode whose file-type bits no Unix type uses. Set whatever type
      the member ends up with: the stream-less ``OTHER`` such an entry usually is, the
      ``FILE`` it becomes when it carries data (its bytes are the content, as unzip,
      7-Zip, bsdtar and ``zipfile`` deliver them), a RAR file copy, or the
      ``DIRECTORY`` or ``SYMLINK`` a structural marker made of it (a ZIP name ending
      in ``/``, an ISO directory record, a reparse-point bit) over such a mode. The
      key says what the mode named; the type says what the archive's structure
      decided. Absent on an ``OTHER`` member that is not a special file (a GNU
      dumpdir in TAR). TAR keeps ``tar.type`` as well.
    * ``alternate_raw_name`` (``bytes``) — ZIP. The other stored spelling of the
      name, when the archive stores two and ``raw_name`` is the one ``name`` was
      decoded from: for a ZIP name taken from its Info-ZIP Unicode Path extra
      field (0x7075), the header's legacy bytes.
    * ``size_mod_2_32`` (``int``) — ZIP. The member's size modulo 2³², when that is
      all the archive stores: a large member of a ZIP macOS Archive Utility wrote
      without ZIP64, whose real size only a read can tell. Set when ``size`` is
      listed as ``None``; a read to the end checks the length against it and fills
      in ``size``, and the key stays.
    * ``rar.extract_version`` (``int``)
    * ``rar.file_version`` (``int``)
    * ``rar.tweaked_crc32`` (``int``)
    * ``rar.tweaked_blake2sp`` (``bytes``)
    * ``zip.compress_type`` (``int``)
    * ``zip.aes_vendor_version`` (``int``)
    * ``zip.aes_strength`` (``int``)
    * ``zip.aes_actual_method`` (``int``)
    * ``zip.extra_fields`` (``dict[int, bytes]``) — the central directory extra
      fields archivey took nothing from, by tag (the first of several with one tag),
      such as a vendor's own field or one archivey knows but found malformed. Absent
      when there are none, which is the usual case. When a later version learns to
      read a field, it leaves this dict. A pass over a pipe sets it once it reaches
      the central directory, at the end.
    * ``tar.type`` (``bytes``)
    * ``tar.pax_headers`` (``Mapping[str, str]``) — the member's PAX records, the
      global ones in force included. Read-only: a change raises ``TypeError``, and
      ``dict(...)`` gives a copy to change. It is a ``dict`` subclass, so
      ``json.dumps`` takes it.
    * ``tar.devmajor`` (``int``) — set only for a character or block device
      (typeflag ``3`` or ``4``) in a ustar or GNU header whose field is a number;
      absent for a FIFO, for a v7 header, and for a device whose field is not a
      number (that member carries ``MEMBER_HEADER_RECORD_SKIPPED``).
    * ``tar.devminor`` (``int``) — present exactly when ``tar.devmajor`` is.
    * ``gzip.original_filename`` (``str``)
    * ``gzip.isize`` (``int``) — the gzip trailer's ISIZE field: the last four
      bytes of the file, read only when its end is cheap to reach (not from a
      pipe or a deflated member of another archive). For a file of one gzip member with
      nothing after it, this is the uncompressed size modulo 2**32. It is not the
      size for a file of several members (it covers only the last; a bgzip file
      ends with an empty member and reads 0) or with bytes after the last one.
      ``size`` stays ``None`` until a full read fills it in.
    * ``lzop.original_filename`` (``str``) — the name the lzop header stores, as
      ``gzip.original_filename`` is for gzip.
    * ``uu.original_filename`` (``str``) — the name a uuencode ``begin`` line
      stores, decoded as UTF-8 (other bytes kept as surrogates). The member keeps the
      name it gets from the file's own name; ``raw_name`` holds the stored bytes.
    * ``iso.version`` (``int``) — plain ISO 9660 and Joliet: the ``;N`` file version
      stripped from the name. Versions of one name share it; the highest is
      listed last and is the current one.
    * ``lha.method`` (``str``) — the LHA method id as stored (``"-lh5-"``), or
      ``"-lk7-"`` for LHARK's own ``-lh7-``.
    * ``lha.header_level`` (``int``) — the LHA header level, 0 to 3.
    * ``lha.os_id`` (``str``) — the one-character OS id an LHA header names
      (``"U"`` for LHa for UNIX, ``"M"`` for DOS), when it has one.
    * ``lha.mac_type`` (``bytes``) — the Mac file type code (``b"TEXT"``) of a MacLHA
      member whose MacBinary wrapper archivey strips; the member then reads as its
      data fork, or as its resource fork when the data fork is empty.
    * ``lha.mac_creator`` (``bytes``) — that member's Mac creator code (``b"ttxt"``).
    * ``arj.method`` (``int``) — the ARJ method, 0 (stored) to 4.
    * ``arj.file_type`` (``int``) — the ARJ file type: 0 binary, 1 text, 3 directory,
      4 volume label, 5 chapter label, 6 Unix special file.
    * ``zoo.method`` (``int``) — the Zoo method: 0 stored, 1 LZW, 2 LZH.
    * ``zoo.generation`` (``int``) — the generation number of a Zoo member that has one.
    * ``zoo.deleted`` (``bool``) — ``True`` on a member the Zoo archive marks deleted,
      listed only with ``archivey_legacy_formats.ZooOptions(include_deleted=True)``.
    * ``dmg.xattrs`` (``dict[str, bytes | None]``) — DMG. The extended attributes of
      the HFS+ or APFS file, by name, with each value up to 1 KiB; a longer value, or
      one APFS stores apart from the record, is ``None``. Absent when the file has
      none. Extraction does not write them. A transparently compressed file's
      ``com.apple.decmpfs`` holds its data and is not listed, nor are APFS's
      ``com.apple.fs.symlink`` (the symlink target) and ``com.apple.ResourceFork``
      (the resource fork).
    * ``dmg.resource_fork_size`` (``int``) — DMG. The size of the file's resource
      fork, when it has one; its bytes are not read. Absent on a compressed file,
      whose resource fork holds its data.
    """

    __slots__ = ()


class ArchiveInfoExtra(_ExtraBag):
    """Archive-level format-specific metadata on :class:`~archivey.ArchiveInfo`.

    Same shape as :class:`~archivey.types.MemberExtra` over a separate key set — do not merge
    the two bags.

    Known keys:

    * ``iso.namespace`` (``str``)
    * ``zip.volume_count`` (``int``)
    * ``rar.volume_count`` (``int``)
    * ``7z.volume_count`` (``int``)
    * ``ar.symbol_table`` (``bool``)
    * ``ar.dialect`` (``str``)
    * ``deb.package`` (``str``) — the ``Package`` field of the package's control file.
      The three ``deb.*`` keys appear once the listing or iteration has read the
      control tar, on any source; they are absent right after ``open_archive``.
    * ``deb.version`` (``str``) — its ``Version`` field.
    * ``deb.architecture`` (``str``) — its ``Architecture`` field.
    * ``cpio.variant`` (``str``)
    * ``squashfs.compressor`` (``str``)
    * ``squashfs.block_size`` (``int``)
    * ``rpm.name`` (``str``)
    * ``rpm.version`` (``str``)
    * ``rpm.release`` (``str``)
    * ``rpm.arch`` (``str``)
    * ``rpm.epoch`` (``int``)
    * ``rpm.source`` (``bool``)
    * ``rpm.signed`` (``bool``)
    * ``rpm.payload_compressor`` (``str``)
    * ``makeself.label`` (``str``)
    * ``makeself.script`` (``str``)
    * ``makeself.target_dir`` (``str``)
    * ``makeself.compression`` (``str``)
    * ``makeself.encryption`` (``str``)
    * ``makeself.payloads`` (``int``)
    * ``makeself.signed`` (``bool``)
    * ``dmg.filesystem`` (``str``) — ``"HFS+"``, ``"HFSX"`` or ``"APFS"``, the first
      volume's.
    * ``dmg.apfs_volumes`` (``list[str]``) — the names of the APFS volumes archivey
      lists, in container order; absent when the image holds none.
    * ``dmg.volume_name`` (``str``) — the volume's name, when the image holds one.
    * ``dmg.volumes`` (``list[str]``) — every volume's name, in partition order. With
      more than one, each volume's members are under a top-level directory named
      after it (``Untitled`` for an empty name, `` 1``, `` 2``, ... after a name
      already taken, as macOS names its mount points).
    * ``dmg.partition_scheme`` (``str``) — ``"GPT"``, ``"APM"`` or ``"none"``: where
      the partitions were found (``"none"``: the image's run tables).
    * ``dmg.run_codecs`` (``list[str]``) — the codecs of the runs that store bytes,
      sorted: ``"raw"``, ``"adc"``, ``"zlib"``, ``"bzip2"``, ``"lzfse"``, ``"xz"``.
    * ``dmg.code_signature`` (``bool``) — the image carries a code signature (not
      checked).
    * ``dmg.encryption`` (``str``) — ``"AES-128"``, ``"AES-192"`` or ``"AES-256"``
      for an encrypted image (``hdiutil`` writes 128 and 256); absent otherwise.
    * ``zoo.deleted_count`` (``int``) — how many members a Zoo archive marks deleted,
      once it has been listed.
    """

    __slots__ = ()


def _as_utc(dt: datetime | None, tz_for_naive: tzinfo | None) -> datetime | None:
    """``dt`` in UTC; a naive ``dt`` first gets ``tz_for_naive``, else the local zone."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        if tz_for_naive is not None:
            dt = dt.replace(tzinfo=tz_for_naive)
        else:
            dt = dt.astimezone()  # naive -> assume local timezone
    return dt.astimezone(UTC)


@dataclass(slots=True)
class ArchiveMember:
    """One archive entry.

    Mutable on purpose: backends fill late-bound fields in place after the member
    is first constructed (``link_target_member``, digests, attached diagnostics).
    Callers must treat instances as read-only — use :meth:`replace` for edits.
    """

    type: MemberType
    """What kind of entry this is (file, directory, symlink, …).

    A ZIP member read under ``pipe=True`` gets its type from the index at the end of the
    archive. Until a pass reaches that index, a symlink, a special entry or a directory
    whose name has no trailing ``/`` is a ``FILE``. Check
    :attr:`~archivey.ArchiveMember.member_state_final` before you act on this field.
    """

    name: str
    """Normalized member path, ``/``-separated, decoded for display and lookup."""

    raw_name: bytes | None = None
    """The member name exactly as stored in the archive, undecoded. ``None`` when the
    format has no name field for this member or the bytes cannot be recovered from the
    decoded name; ``b""`` when the format has the field and the member left it empty
    (7z).

    ``name`` is ``raw_name`` decoded and normalized, then put through the format's own
    naming rules. Where the archive stores the name twice, ``raw_name`` is the spelling
    the name was decoded from: a ZIP name taken from its Info-ZIP Unicode Path extra
    field (0x7075) has that field's UTF-8 bytes here, and the header's bytes in
    ``extra["alternate_raw_name"]``.

    The naming rules that make ``name`` differ from ``raw_name`` decoded:

    - ISO: in a plain ISO 9660 or Joliet listing, ``name`` drops the ``;N`` version
      suffix (and the ``.`` before an empty extension) that ``raw_name`` keeps; the
      version is in ``extra["iso.version"]``. A superseded version keeps its stored
      spelling. A Rock Ridge name that is not UTF-8 and takes its Joliet name keeps the
      Rock Ridge bytes here.
    - A gzip file's member is named after the archive source (``"data"`` when the
      source has no file name); ``raw_name`` holds the original file name from the
      gzip header (``FNAME``), and ``extra["gzip.original_filename"]`` holds those
      bytes decoded as Latin-1.
    - A ``.lzo`` file's member is named after the archive source in the same way;
      ``raw_name`` holds the name the lzop header stores, and
      ``extra["lzop.original_filename"]`` holds those bytes decoded.
    - A 7z member stored with no name is named after the archive source, and
      ``raw_name`` is ``b""``.
    - A RAR5 file-version-history member gets a ``;n`` suffix in ``name`` (as
      WinRAR and ``unrar`` show it); ``raw_name`` is the stored name without it.
    - LHA: ``raw_name`` is the directory record and the name joined with ``/``, with
      ``0xFF`` separators turned into ``/``, without an Amiga file note (the bytes
      after a NUL, which go to ``comment``) and, for a symlink, without the
      ``|target`` after the name (kept when a ``0x7C`` byte in the name is the
      second byte of a cp932 character, as the cut cannot be placed in the bytes)."""

    size: int | None = None
    """Uncompressed size in bytes, or ``None`` if unknown (e.g. a streaming entry).

    A single-file member (``.gz``, ``.bz2``, …) whose format records no size gets
    one from a read: a read from the start to the end that skips no byte, which the
    decoder finishes without error sets it to the bytes it returned. A large member
    of a macOS ZIP, whose size the archive stores only modulo 2**32, is listed with
    ``None`` and filled the same way, by a read whose length and CRC-32 check out.
    Until then ``member_state_final`` is ``False``."""

    compressed_size: int | None = None
    """Compressed size in bytes, or ``None`` if unknown."""

    modified: datetime | None = None
    """Last-modified time, if recorded."""

    accessed: datetime | None = None
    """Last-access time, if recorded."""

    created: datetime | None = None
    """The birth (creation) time, if recorded (rare; most formats store only mtime).

    Never Unix ``st_ctime`` (inode change), in any format. Where a writer stores
    ``st_ctime``, or may, that time is :attr:`ctime` instead: a creation slot filled
    on Unix (a RAR or 7z made there, a ZIP from any host but FAT, OS/2, NTFS or
    VFAT, an unknown host too) and the Rock Ridge and PAX change times. A TAR gets
    ``created`` only from libarchive's PAX ``LIBARCHIVE.creationtime``. Directory
    listing uses ``st_birthtime`` only. Extraction restores it on Windows and macOS;
    Linux has no way to set a birth time.
    """

    ctime: datetime | None = None
    """The Unix inode change time (``st_ctime``), if recorded, or a time that may be it.

    From an archive: the Rock Ridge attribute-change time (ISO), the PAX ``ctime``
    record (TAR), or a creation slot whose writer fills it from ``st_ctime`` or
    cannot be shown not to (RAR, 7z, ZIP; see :attr:`created`). It is what the
    archive stored, so a Windows writer can put a birth time here: libarchive on
    Windows fills the PAX ``ctime`` with it and stamps its ZIP and 7z members as
    Unix. A format with a single creation slot (RAR, 7z, ZIP) fills at most one of
    ``created`` and ``ctime``. Rock Ridge and libarchive's PAX records store both
    times separately and so can fill both, as can a directory listing.
    ``member.created or member.ctime`` prefers the birth time when there is one. A
    directory listing reports ``st_ctime`` on every OS but Windows, where Python's
    ``st_ctime`` was the creation time before 3.12.

    Extraction cannot restore it: every OS sets a file's ``st_ctime`` itself.
    """

    mode: int | None = None
    """Unix permission bits, or ``None`` if the format/entry carries no mode."""

    uid: int | None = None
    """Owner user id, if recorded."""

    gid: int | None = None
    """Owner group id, if recorded."""

    uname: str | None = None
    """Owner user name, if recorded."""

    gname: str | None = None
    """Owner group name, if recorded."""

    link_target: str | None = None
    """For a symlink, the target path string as stored. For a hard link, the name of
    the member it links to, normalized in every format as member names are
    (``./b`` lists as ``b``), so it equals that member's ``name``. A hard-link
    target that ends in ``/`` keeps the ``/``: it names a directory, and does not
    refer to a file of the same name. A target that names only the archive root
    (``./``, ``/``) lists as ``.``, as such a member name does, and names no
    member. For a ``FILE`` that is a stored copy of an earlier member
    (``extra["is_file_copy"]``), the source's path as stored."""

    # compare=False: identity is path/type/metadata, not the resolved peer object
    # (resolution is late-bound and would make equality order-dependent).
    link_target_member: ArchiveMember | None = field(default=None, compare=False)
    """For a link, the resolved target member within this archive, if found. For a
    ``FILE`` that is a stored copy (``extra["is_file_copy"]``), the member whose bytes
    it repeats."""

    compression: tuple[CompressionMethod, ...] = field(default_factory=tuple)
    """Codec chain in compress order — pre-filters first, packing codec last."""

    is_encrypted: bool = False
    """Whether this member's data is encrypted.

    ``True`` also when the backend could not rule encryption out. A RAR5 member
    whose header stopped part-way through its optional records is reported this
    way, because answering "not encrypted" from a header nobody finished reading
    would be a wrong answer rather than a missing one; the member then carries a
    ``MEMBER_HEADER_RECORD_SKIPPED`` diagnostic saying the header was cut short.
    A member with no such diagnostic is a definite answer.
    """

    is_current: bool = True
    """Last-entry-wins: ``True`` for the live final state of this path.

    Duplicate names keep earlier rows with ``is_current=False`` (history /
    superseded). :meth:`~archivey.ArchiveReader.get` returns the current one.

    The current copy is the one the archive's own index makes current: the last
    one listed, except in a ZIP whose central directory lists the copies in another
    order than their data. Members are listed in data order there, and the copy the
    directory lists last is current.

    Stamped when the listing is complete. A ``stream_members()`` pass sets it after
    its last member; one that went past ``ListingLimits`` stamps only the members it
    kept, so a copy it yields after the limit cannot mark an earlier one superseded.
    A ZIP read from a file whose directory lists copies out of data order sets it
    before the first member is listed.
    """

    is_sparse: bool = False
    """Whether this member is stored as a sparse file."""

    comment: str | None = None
    """Per-member comment, if the format records one."""

    create_system: CreateSystem | None = None
    """The operating system that wrote the entry. For ZIP and RAR it decides how the
    stored mode and attributes are read. ``None`` for formats that do not record one;
    see :class:`CreateSystem` for what each format sets."""

    windows_attrs: int | None = None
    """Raw Windows file-attribute bitmask, if recorded."""

    # compare=False: digests may be filled after first construction; equality is
    # about the entry identity, not verification state (see
    # dev-docs/topics/member-model.md).
    hashes: Mapping[HashAlgorithm, bytes] = field(default_factory=dict, compare=False)
    """Stored content digests keyed by :class:`HashAlgorithm` (values always ``bytes``).

    CRC-32 is four big-endian bytes: a CRC you computed yourself compares as
    ``zlib.crc32(data).to_bytes(4, "big")``. Excluded from equality.
    """

    # compare=False: format-specific bags must not affect logical identity.
    extra: MemberExtra = field(default_factory=MemberExtra, compare=False)
    """Format-specific extra fields (e.g. ``extra["is_junction"]``). Excluded from equality.

    Known keys and their value types are :class:`~archivey.types.MemberExtra`. Unknown keys
    (third-party or future) stay legal and read as ``object``. The ``EXTRA_*``
    constants on this module remain the names for the keys they cover; they import from
    here but are not in ``__all__``, so the compatibility promise covers the keys, not
    the constants' names.
    """

    name_encoding: str | None = None
    """The fallback codec that decoded ``name``, or ``None`` when no fallback did.

    A fallback decodes a name whose stored bytes are not valid UTF-8 and either
    declare no encoding or break the one they declare (a ZIP name with its UTF-8 flag
    set whose bytes are not UTF-8): the codec is the caller's ``fallback_encoding``,
    the format's own fallback (``cp437`` for a ZIP name), or ``"surrogateescape"``
    (UTF-8, each byte that is not valid UTF-8 kept as an escape). ``None`` for a name
    read as UTF-8 or in an encoding the bytes keep, and for a name no decode of the
    stored bytes produced (an ISO Rock Ridge name taken from the Joliet tree). A
    format that decodes a path one component at a time gives the codec of the
    deepest component a fallback decoded, so the joined bytes may decode differently.

    The member also gets a ``MEMBER_NAME_FALLBACK_ENCODING`` report naming the same
    codec, subject to the diagnostic policy and
    ``ArchiveyConfig.max_retained_diagnostic_references`` like every report: the field
    is set whether or not the report is kept on the member. A ZIP member listed from its
    local header alone (no central directory, damage before it, or a pipe cut before
    it) carries the field without the report. A RAR5 name that is not valid UTF-8 is
    ``"surrogateescape"`` too, but ``fallback_encoding`` does not apply to it and it
    gets no fallback report: RAR5 declares UTF-8, so it gets
    ``MEMBER_NAME_ENCODING_MISMATCH`` instead, except for the forms RAR's own
    ``WideToUtf`` writes (a lone surrogate in three bytes, WinRAR's form for an NTFS
    name; a value above U+10FFFF in four bytes, which RAR for Linux keeps), which get
    no report."""

    # Private internal fields (not part of the public contract)
    _member_id: int | None = field(default=None, repr=False, compare=False)
    _archive_id: str | None = field(default=None, repr=False, compare=False)
    _raw: object = field(default=None, repr=False, compare=False)
    """Opaque backend handle carried on the member (e.g. the stdlib ``ZipInfo`` /
    ``TarInfo``), so a backend can open the member's data straight from the member without
    a separate name/id lookup table. Not part of the public contract. Typed ``object``:
    each backend narrows it with an ``isinstance`` check on its own handle type before
    use."""
    # Typed ``object`` rather than ``Diagnostic``: ``archivey.diagnostics`` imports this
    # module, so the name cannot be imported here at runtime, and an unresolvable field
    # annotation would make ``typing.get_type_hints(ArchiveMember)`` raise. The
    # ``diagnostics`` property below restores the precise type.
    _diagnostics: tuple[object, ...] = field(default=(), repr=False, compare=False)
    """Library-retained diagnostic attachments (bounded by the collector budget)."""
    _link_target_resolved: bool = field(default=False, repr=False, compare=False)
    """Set once a backend has looked for this link's target, found or not.

    ``link_target is None`` alone cannot say whether the target is missing or merely
    not looked for yet, so without this the lookup repeats on every access — re-reading
    the member's data and re-emitting its diagnostic. Not part of the public contract."""
    _listing_pending: bool = field(default=False, repr=False, compare=False)
    """Set while the listing that holds this member has not completed.

    A forward pass hands each member to the caller before it has seen the rest of the
    archive, so a later member can still change it (``is_current`` is stamped when the
    walk ends). Cleared only when that listing completes: its links are resolved and its
    walk reached the archive's end without damage, or the archive's index showed the
    member is not in it (``_drop_listed``). Not when the walk ends, since a peek ends it
    before any link is resolved; not when a walk is left early, fails, or the reader
    closes, which stop the listing without completing it. A :meth:`replace` copy keeps
    it. Read it through the public :attr:`~archivey.ArchiveMember.member_state_final`.
    Not part of the public contract."""
    _link_target_unread: bool = field(default=False, repr=False, compare=False)
    """Set while this symlink's target is stored as member data nobody has read yet.

    Reading it can set ``link_target`` and, for a Windows reparse point whose data is
    not a link buffer, change ``type``. Cleared once a read has looked and found a
    target or found that there is none; a read that fails (damaged data, a method
    this install cannot decode) leaves it set. Read it through
    :attr:`~archivey.ArchiveMember.member_state_final`. Not part of the public
    contract."""
    _superseded_by_name: bool = field(default=False, repr=False, compare=False)
    """Set when ``is_current`` is false because a later member has the same name (a
    duplicate name the listing reports), not because the backend keeps it as an older
    version (a RAR file version, an older ISO 9660 version). An outer listing that
    takes this member from a nested reader still compares it by name
    (``_earlier_same_name``). Not part of the public contract."""
    _name_fallback_reported: bool = field(default=False, repr=False, compare=False)
    """Set once a reader has settled what to report about this member's name: it
    reported ``MEMBER_NAME_FALLBACK_ENCODING``, or it decided that none applies (a RAR5
    name, to which ``fallback_encoding`` does not apply). A listing that hands the
    member on (a TAR inside a makeself, a RAR inside a plugin) then adds no report of
    its own. Kept apart from ``diagnostics``, which a zero retention cap leaves empty.
    Not part of the public contract."""
    _size_unread: bool = field(default=False, repr=False, compare=False)
    """Set while ``size`` is ``None`` and a full read of the member would fill it in.

    Cleared only when a read fills the size (or the archive's index gives it). Not
    when a ``streaming=True`` pass ends or fails, nor when the reader closes: they
    stop the read without counting the bytes. Read it through
    :attr:`~archivey.ArchiveMember.member_state_final`. Not part of the public contract."""
    _link_target_absent: bool = field(default=False, repr=False, compare=False)
    """Set when the archive itself records no target for this link.

    A lookup that came back empty has two causes that look identical from here. The
    archive may carry no target at all — a writer that stored none, a reparse buffer
    naming nothing — or it may carry one this reader could not reach, because the bytes
    are compressed, split across volumes or encrypted. Only the first is the archive's
    omission, and only the first is an extraction outcome rather than a failure, so the
    backend that knows which it is says so here. Read it through the public
    :attr:`link_target_unrecorded`."""
    _link_target_unreadable: bool = field(default=False, repr=False, compare=False)
    """Set once reading this link's target data has failed and been reported.

    The read failed its integrity check, or used a method or codec this install cannot
    decode. The fault itself is not kept: opening or extracting the link reads the
    target again and raises it. This only stops a second report, when a ``stream_members()`` pass
    read the target as it reached the link and its listing then resolves links. Not
    part of the public contract."""
    _verified: Verification = field(
        default=Verification.NONE, repr=False, compare=False
    )
    """The highest level a read has proved for this member's data, raised in place
    under the level lock (``raise_member_level``). Read it through ``verified``.
    Not part of the public contract."""
    _verifiable: Verification | None = field(default=None, repr=False, compare=False)
    """The most a read can prove, settled when a stream of this member first opens
    its data; ``None`` until then. Read it through ``verifiable``. Not part of
    the public contract."""
    _frame_unchecked: bool = field(default=False, repr=False, compare=False)
    """Whether a read of this member found a frame with no check, for a codec whose
    check is optional per frame (zstd, LZ4, xz). Set once, never cleared: no read can
    then reach ``CHECKSUM`` through those checks, and a later stream that sees only
    checked frames counts it (``note_frame_unchecked``). Not part of the public
    contract."""
    _spanning_checksum: bool = field(default=False, repr=False, compare=False)
    """Whether a check over several members covers this member's bytes: a 7z folder
    CRC for a member with no CRC of its own, or the checksum of the compressed stream
    a TAR, CPIO or ar archive is read from. Its ``verifiable`` is ``CHECKSUM`` while
    this holds (``mark_spanning_checksum``). Cleared only when a frame with no check
    shows that the check cannot cover every byte (``drop_spanning_ceiling``), never
    for damage. Not part of the public contract."""
    _listing_checksum: bool = field(default=False, repr=False, compare=False)
    """Whether the listing expects a read to the end to check every byte, though
    ``hashes`` holds no checksum: a single-file member whose codec checks its data
    (``StreamCodec.checks_content``) or whose frames may each carry a check
    (``StreamCodec.checks_frames``). Only the listing's estimate of ``verifiable``
    reads it. Not part of the public contract."""

    @override
    def __getstate__(self) -> tuple[dict[str, object] | None, dict[str, object]]:
        """The state of a pickle or a copy: the default one, a subclass's own
        attributes included, but for ``_raw``, which belongs to the open reader and may
        hold its locks and closures. The reader gives it back when the copy is
        opened."""
        attributes, slots = cast(
            "tuple[dict[str, object] | None, dict[str, object]]",
            object.__getstate__(self),
        )
        return attributes, {**slots, "_raw": None}

    # Mutable members are intentionally unhashable. ``@dataclass`` (``eq=True``, not
    # frozen) sets ``__hash__ = None``, which is what makes ``isinstance(m, Hashable)``
    # False. Do not add a ``__hash__`` method that raises: it makes the class claim to
    # be hashable while every hash fails.

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        """Read-only tuple of diagnostics attached to this member (may be empty)."""
        return cast("tuple[Diagnostic, ...]", self._diagnostics)

    @property
    def member_id(self) -> int:
        if self._member_id is None:
            raise AttributeError("member_id not set; member not yet registered")
        return self._member_id

    def modified_utc(self, tz_for_naive: tzinfo | None = None) -> datetime | None:
        """The modification time as a timezone-aware UTC ``datetime``, or ``None``.

        ``modified`` itself is faithful to what the archive stores: **naive** when the
        format records local wall-clock time (ZIP's DOS field, RAR4), **aware** when it
        records UTC or an offset — so naive and aware values from one archive cannot be
        compared or sorted directly. This helper makes that usable: an aware value is
        converted to UTC; a naive one first gets ``tz_for_naive`` attached (the caller's
        explicit assumption about where the archive was created), defaulting to the
        local timezone when not given. Whether the stored value was wall-clock remains
        visible on the field itself: ``member.modified.tzinfo is None``.
        """
        return _as_utc(self.modified, tz_for_naive)

    def accessed_utc(self, tz_for_naive: tzinfo | None = None) -> datetime | None:
        """:attr:`accessed` as a timezone-aware UTC ``datetime``, or ``None``.

        Converted as :meth:`modified_utc` converts ``modified``.
        """
        return _as_utc(self.accessed, tz_for_naive)

    def created_utc(self, tz_for_naive: tzinfo | None = None) -> datetime | None:
        """:attr:`created` as a timezone-aware UTC ``datetime``, or ``None``.

        Converted as :meth:`modified_utc` converts ``modified``.
        """
        return _as_utc(self.created, tz_for_naive)

    def ctime_utc(self, tz_for_naive: tzinfo | None = None) -> datetime | None:
        """:attr:`ctime` as a timezone-aware UTC ``datetime``, or ``None``.

        Converted as :meth:`modified_utc` converts ``modified``.
        """
        return _as_utc(self.ctime, tz_for_naive)

    @property
    def is_file(self) -> bool:
        """``type`` is ``MemberType.FILE``.

        A ZIP member read under ``pipe=True`` gets its type from the index at the end of
        the archive. Until a pass reaches that index, a symlink, a special entry or a
        directory whose name has no trailing ``/`` has ``type`` ``FILE``. Check
        :attr:`~archivey.ArchiveMember.member_state_final` before you act on this.
        """
        return self.type == MemberType.FILE

    @property
    def is_dir(self) -> bool:
        """``type`` is ``MemberType.DIRECTORY``.

        ``False`` for a ZIP directory whose name has no trailing ``/``, read under
        ``pipe=True``, until a pass reaches the index; its ``name`` gains the ``/``
        then.

        A ZIP member read under ``pipe=True`` gets its type from the index at the end of
        the archive. Until a pass reaches that index, a symlink, a special entry or a
        directory whose name has no trailing ``/`` has ``type`` ``FILE``. Check
        :attr:`~archivey.ArchiveMember.member_state_final` before you act on this.
        """
        return self.type == MemberType.DIRECTORY

    @property
    def is_link(self) -> bool:
        """``type`` is ``MemberType.SYMLINK`` or ``MemberType.HARDLINK``.

        A ZIP member read under ``pipe=True`` gets its type from the index at the end of
        the archive. Until a pass reaches that index, a symlink, a special entry or a
        directory whose name has no trailing ``/`` has ``type`` ``FILE``. Check
        :attr:`~archivey.ArchiveMember.member_state_final` before you act on this.
        """
        return self.type in (MemberType.SYMLINK, MemberType.HARDLINK)

    @property
    def is_other(self) -> bool:
        """``type`` is ``MemberType.OTHER`` (a device, FIFO or socket).

        A ZIP member read under ``pipe=True`` gets its type from the index at the end of
        the archive. Until a pass reaches that index, a symlink, a special entry or a
        directory whose name has no trailing ``/`` has ``type`` ``FILE``. Check
        :attr:`~archivey.ArchiveMember.member_state_final` before you act on this.
        """
        return self.type == MemberType.OTHER

    @property
    def is_anti(self) -> bool:
        return self.type == MemberType.ANTI

    @property
    def is_junction(self) -> bool:
        """The archive recorded this symlink as a Windows NTFS junction.

        ``False`` means no junction was detected, not that the entry is not one:

        - RAR names the link kind in a header field, so a RAR junction is reported
          while listing.
        - A directory source asks the filesystem (``os.DirEntry.is_junction``), so a
          scan on Windows reports junctions under Python 3.12 and later; under 3.11
          a junction is listed as a symlink and reads ``False``.
        - ZIP and 7z keep the junction's reparse *tag* in the member's data, so they
          report one only when the writer stored that reparse buffer. 7-Zip stores
          none for a directory reparse point, and a junction is always one, so a
          junction in an archive 7-Zip wrote reads ``False`` here.
        - TAR and ISO have no junction concept and always read ``False``.

        :attr:`is_reparse_point` comes from metadata the archive always carries, and
        is the check to use when a Windows link of either kind matters.
        """
        return self.type == MemberType.SYMLINK and bool(
            self.extra.get(EXTRA_IS_JUNCTION)
        )

    @property
    def is_reparse_point(self) -> bool:
        """The archive recorded this entry as a Windows symlink or junction.

        Deliberately not gated on :attr:`type` the way :attr:`is_junction` is: a member
        the archive flags as a reparse point whose data turns out not to be a link
        buffer is presented as an ordinary file or directory, and the flag still records
        what the archive said about it.
        """
        return bool(self.extra.get(EXTRA_IS_REPARSE_POINT))

    @property
    def verified(self) -> Verification:
        """How much of this member's data a read has checked so far, as a ``Verification``.

        ``UNLOCKED`` from the listing when the member is not encrypted, ``NONE`` while
        an encrypted member's password is not confirmed. Any read that proves more
        raises it in place: a stream of this member read to its end,
        :meth:`~archivey.ForwardArchiveReader.verify_all`, or a read of a whole 7z
        folder whose checksum covers this member. A stream opened from a
        ``replace()`` copy raises the reader's own member, not the copy. It never goes
        down. Not part of equality, and not covered by
        :attr:`~archivey.ArchiveMember.member_state_final`: it can still rise after that
        is ``True``.

        Experimental: any release, a patch included, may change or remove this property,
        its levels or what they mean.
        """
        if self._verified is Verification.NONE and not self.is_encrypted:
            return Verification.UNLOCKED
        return self._verified

    @property
    def verifiable(self) -> Verification:
        """The most :attr:`~archivey.ArchiveMember.verified` can reach if the archive is
        not damaged.

        ``CHECKSUM`` when a checksum archivey can compute covers the member's data,
        ``LENGTH`` when none does, and ``NONE`` for an encrypted member whose password
        nothing can prove. A member with no data of its own (a link, a special entry,
        a directory that declares no data) has nothing to read, so it is ``verified``
        already. When ``verified`` is below it,
        :meth:`~archivey.ForwardArchiveReader.verify_all` either brings it up or
        returns the member as a failure.

        Every member has a value from the listing, and that value is provisional. It
        may settle once, at the first open of the member's data, lower or higher: a
        weak password check is found only then, and for some members only the open
        shows that the data carries a checksum. A single-file member whose codec
        checks its data, or may check each stream or frame (an ``.xz``, ``.zst`` or
        ``.lz4`` file), is ``CHECKSUM`` from the listing, and its first open does not
        change it. So is a member covered by a checksum over several members (a 7z
        folder CRC, for a file with no CRC of its own; the checksum of a compressed
        TAR, CPIO or ar archive's stream): that checksum runs only when all of them
        are read, so a read of this member alone can end at ``LENGTH`` below it, and
        ``verify_all()`` reaches it.

        After that it falls only when the format shows, late, that no read can check
        every byte: a stream or frame of an ``.xz``, ``.zst`` or ``.lz4`` file, or of
        the stream a compressed TAR, CPIO or ar archive is read from, that carries no
        check, which each says only in its own header. Damage never lowers it: a
        checksum that fails, or one that damage keeps from running, leaves the member
        below it, and ``verify_all()`` returns the member as a failure. It rises when
        another member's checksum confirms the password.

        Experimental: any release, a patch included, may change or remove this property,
        its levels or what they mean.
        """
        settled = self._verifiable
        if settled is None:
            if not (
                self.is_file or (self.type is MemberType.DIRECTORY and bool(self.size))
            ):
                return self.verified
            checksum = (
                bool(self.hashes) or self._listing_checksum or self._spanning_checksum
            )
            settled = Verification.CHECKSUM if checksum else Verification.LENGTH
        return max(settled, self.verified)

    @property
    def member_state_final(self) -> bool:
        """Archivey has finished resolving this member's metadata: no field of it will
        change from here on, and the caller can rely on what it reports.

        Check this flag before you act on a member's fields in a way you cannot take
        back, such as an upload or a database row. While it is ``False``, archivey may
        still change the member in place: under ``pipe=True`` a ZIP symlink can have
        ``is_file`` ``True``, and an old copy of a repeated name can have
        ``is_current`` ``True``. The user docs ("Reading once") say when each
        field settles.

        ``False`` while a resolution the member waits on has not completed, which
        happens in three cases:

        - A member of a listing that has not completed. That listing completes, and
          the member settles, when a call that resolves links returns after a walk
          that reached the archive's end: ``members()``, ``members_report()`` or
          ``get()``, or the end of a ``stream_members()`` pass or of iterating the
          reader. Until then a later member with the same name can still make this
          one ``is_current=False``, and links get ``link_target_member``. A ZIP read
          under ``pipe=True`` also gets each member's type, permissions and link
          target, and the ``/`` of a directory name, from its index, which the pass
          reaches at its end. A ``streaming=True`` pass yields every member before
          that point, in every format. A
          ``members_report_if_available()`` peek resolves no links, so its members
          read ``False`` until a later call or pass does. A random-access pass with
          no listing call first yields from a complete listing in some formats and
          walks as it goes in others, so read the flag rather than assume. A listing
          that ends on damage (its report carries an ``error``; salvage mode
          included) never completes: what it lost could have changed its members.
        - A symlink whose target is stored as member data (ZIP, 7z, a RAR 4 symlink)
          that no read has resolved yet, which is the case under
          ``ArchiveyConfig.read_link_targets=False``. Reading it sets
          :attr:`link_target`, or finds that the archive records none, and a Windows
          reparse point whose data is not a link buffer becomes a ``FILE``.
          :meth:`~archivey.ArchiveReader.open` and
          :meth:`~archivey.ForwardArchiveReader.extract_all` read it when they reach
          the link, on the member they are given, a copy included. A read that fails
          (damaged data, a method this install cannot decode, a target encrypted
          with no usable password) leaves it ``False``.
        - A member whose ``size`` is ``None`` until a full read fills it in: a
          single-file member (``.gz``, ``.bz2``, …) whose format records no size, read
          from the start to the end without skipping a byte; or a large member of a
          macOS ZIP whose size the archive stores only modulo 2**32, read to the end
          with a matching CRC-32. A read that skips bytes, stops early or fails leaves
          it ``False``.

        Everywhere else it is ``True``, and once ``True`` it stays ``True``.

        Only completing a resolution makes it ``True``. Anything that merely stops
        one leaves it ``False``, for good if nothing completes it later: closing the
        reader, leaving a pass early, a loop body that raises, a pass that fails or
        hits a limit, and the end of a ``streaming=True`` pass for a size no read
        filled. So a member can stay provisional permanently, after the reader has
        closed. If another call later completes the resolution (``members()`` after a
        random-access pass left early), the same member object turns ``True``.

        A copy made with :meth:`replace` is a snapshot: it reads what its member read
        when it was copied, and nothing settles it afterwards, except that reading an
        unread link target through the copy fills the copy in place. A read fills a
        late ``size`` into the reader's own member, never into a copy, so a copy of a
        member waiting on its size stays ``False``. The copy ``extract_all`` hands a
        ``filter`` reads like the member it came from; while the walk can still
        change that member, the filter may be called again for it.

        It says nothing about the member's data: it does not wait for
        :attr:`~archivey.ArchiveMember.verified`, for the data to be read, or for the
        archive to be free of damage, and attached ``diagnostics`` are not fields and
        can still grow. Which fields change in practice is listed per format in the user
        docs.
        """
        return not (
            self._listing_pending or self._link_target_unread or self._size_unread
        )

    @property
    def link_target_unrecorded(self) -> bool:
        """The archive records no target for this link.

        Some writers store a link with nowhere to point: 7-Zip writes a directory
        symlink or junction this way, and a Windows reparse buffer can name nothing.
        Such a link has :attr:`link_target` ``None``, :meth:`~archivey.ArchiveReader.open`
        raises :class:`~archivey.exceptions.LinkTargetNotFoundError` with ``reason``
        ``NOT_RECORDED`` for it, and extraction records it as
        ``ExtractionStatus.LINK_TARGET_UNAVAILABLE`` rather than as a failure.

        ``False`` does not mean the target is known. :attr:`link_target` can also be
        ``None`` because the archive stores a target this read could not produce
        (damaged, encrypted, or out of reach), or because the target is stored as
        member data that nothing has read yet (``ArchiveyConfig.read_link_targets``
        is ``False``). This property is ``True`` only when the archive itself left
        the target out.
        """
        return self.is_link and self.link_target is None and self._link_target_absent

    def replace(self, **kwargs: object) -> ArchiveMember:
        """Return a copy with the given fields changed; never mutates self.

        ``object`` is not a check: neither the keyword names nor the value types are
        verified statically. A misspelled field is still a ``TypeError`` from
        ``dataclasses.replace`` at runtime; a wrongly typed value is accepted, and
        shows up only where it is used. Typing the names would need a per-field
        ``TypedDict``, which is deliberately deferred.

        No listing holds the copy, so nothing stamps ``is_current`` on it or resolves
        its links to members. Its ``member_state_final`` is the original's at the time
        of the copy, whatever fields the copy replaces: copying does not certify
        provisional metadata. Only reading an unread link target through the copy
        changes it, in place. A read fills a late ``size`` into the reader's own
        member, never into a copy.
        """
        # Extraction copies each member several times; ``copy_with`` is
        # ``dataclasses.replace``, a few times faster.
        return copy_with(self, **kwargs)


@dataclass(frozen=True)
class ArchiveInfo:
    """Archive-level metadata, available immediately after ``open_archive()`` without
    a full member scan."""

    format: ArchiveFormat
    """The detected ``(container, stream)`` format of the archive."""

    format_version: str | None
    """Format version string, e.g. ``"4.5"`` for ZIP or ``"5"`` for RAR5; ``None`` if unknown."""

    is_solid: bool
    """Whether decompressing one member may require decompressing earlier ones."""

    member_count: int | None
    """Number of members, or ``None`` when a count would require scanning the whole archive.

    Also ``None`` when the archive cannot supply a count: a ZIP whose central directory
    is damaged, or holds more entries than ``ListingLimits.max_members``. Then
    ``members()`` raises too. A ZIP's count comes from walking its central directory,
    which reading this field runs if the listing has not.
    """

    comment: str | None
    """Archive-level comment, if the format records one."""

    is_encrypted: bool
    """Whether the list of members itself is encrypted, so that listing the archive
    needs the password: a 7z or RAR with encrypted headers, an encrypted disk image, an
    encrypted makeself archive. ``False`` when only members' data is encrypted, in
    every format. To know whether any member is, ask the members, which reads the whole
    list: ``any(member.is_encrypted for member in archive.members())``. A streaming
    reader has no ``members()``: check each member that ``stream_members()`` yields."""

    is_multivolume: bool
    """Whether the archive spans multiple volumes."""

    cost: CostReceipt
    """Listing/access cost receipt for the archive."""

    extra: ArchiveInfoExtra = field(default_factory=ArchiveInfoExtra, compare=False)
    """Format-specific archive-level metadata, keyed by namespaced strings (mirrors
    ``ArchiveMember.extra``). For example the ISO backend records the auto-selected
    namespace as ``extra["iso.namespace"]``. Excluded from ``__eq__``. Known keys
    and their value types are :class:`~archivey.types.ArchiveInfoExtra`; unknown keys stay legal
    and read as ``object``."""


# ---------------------------------------------------------------------------------------
# Extraction value types: the ``ExtractionPolicy`` / ``OverwritePolicy`` / ``OnError`` /
# ``AbortOn`` / ``ExtractionStatus`` enums, the ``ExtractionProgress`` /
# ``ExtractionResult`` dataclasses, and the ``members`` / ``filter`` type aliases. Pure
# data, shared by the public ``reader.py`` / ``core.py`` signatures and the internal
# ``ExtractionCoordinator``; the extraction logic lives in ``internal/extraction.py`` and
# ``internal/filters.py``.
# ---------------------------------------------------------------------------------------

# Shared selector / filter aliases, used by both the public reader.py signature and the
# internal coordinator.
#
# ``MemberSelectorArg`` — which members to extract: an iterable of names / ArchiveMembers
# (read once, so a generator works), a predicate, or ``None`` (= all).
# ``archivey.reader.MemberSelector`` is the same alias, under its public name; internal
# modules annotate with this one. The iterable form is normalized to a predicate by the
# shared ``normalize_member_selector`` helper (also used by ``stream_members``).
MemberSelectorArg = (
    Iterable["str | ArchiveMember"] | Callable[[ArchiveMember], bool] | None
)
# ``MemberFilter`` — a per-member sanitize/rename hook run after the policy transform and
# before the safety checks, so it sees unsafe members too and can rename them; the
# safety checks run on what it returns. From a ZIP read from a pipe the checks also run
# on each member's local-header name before its data is staged, so a member they refuse
# there fails whatever name the filter gives it. Returns a ``.replace()``d copy, or
# ``None`` to skip the member. ``archivey.paths.sanitize_names`` is a ready-made one.
MemberFilter = Callable[[ArchiveMember], "ArchiveMember | None"]


class ExtractionPolicy(Enum):
    """How much of an archive member to trust when writing it to the destination.

    The policy decides how names and permissions are written. Some checks hold under
    every policy, because the write itself would be unsafe or would differ by OS: a name
    that leads outside the destination, a symlink whose target climbs out of it with
    ``..``, a write through a link that leads outside it, a name with a NUL, a device
    node, and a symlink target with a Windows drive letter or UNC root (``C:/Windows``,
    ``//server/share``), which Windows refuses and so is refused on every OS. A hardlink
    is refused when the member it takes its data from is. The one exception is a symlink
    whose target starts at ``/``: ``STRICT`` and ``STANDARD`` refuse it, and ``TRUSTED``
    writes it as stored, pointing outside the destination, and writes nothing through
    it.
    """

    # Design records: dev-docs/decisions/0013-cross-platform-name-safety-policies.md and
    # 0017-bidi-override-rejection-is-policy-keyed.md.

    STRICT = "strict"
    """The default, for archives from anywhere. A name is rewritten to a spelling every
    supported OS stores the same way, or refused when that is not possible: absolute
    names, Windows reserved names such as ``CON``, names with ``:``, names with
    characters that reorder how they display, and names another OS or reader takes
    differently (a ``\\``, a control character, bytes that are not UTF-8) are refused.
    Files keep their permissions
    without the setuid, setgid and sticky bits and without write access for group and
    others, and a file its owner cannot execute is executable by nobody. Directories
    are ``rwxr-xr-x``, and owners are not applied."""
    STANDARD = "standard"
    """For archives you mostly trust, such as your own. As ``STRICT``, but trailing dots
    and spaces are kept (a folder named only dots or spaces, such as ``...``, is still
    refused), a ``\\``, a control character or bytes that are not UTF-8 are written in
    a portable spelling (``a\\b`` as ``a/b``, ``caf\\xe9`` as ``caf%E9``), an absolute
    name is extracted inside the destination (``/etc/x`` as ``etc/x``, as tar and unzip
    do), and permissions are kept as stored
    without the setuid, setgid and sticky bits."""
    TRUSTED = "trusted"
    """For archives you trust, to reproduce them faithfully. Names are written as
    stored, except that an absolute name is extracted inside the destination.
    Permissions are kept as stored, and owners too when running as root. A name built to
    display as something else is extracted, where the other policies refuse it: it lands
    inside the destination under its stored bytes, so the risk is to a person reading
    the directory, not to the file system."""


# The string spellings of ``ExtractionPolicy``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts: coercion also takes the member *name* and ignores
# case, and a literal can express neither, so this is the canonical spelling.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
ExtractionPolicyStr = Literal["strict", "standard", "trusted"]


class OverwritePolicy(Enum):
    """What to do when a destination entry already exists where a member would be written."""

    ERROR = "error"
    """The default. The member fails with :class:`~archivey.exceptions.ExtractionError`, and
    :class:`OnProblem` decides whether extraction goes on."""
    SKIP = "skip"
    """The existing entry stays, and the member's result is ``NOT_OVERWRITTEN``. This is
    not a failure, so :class:`OnProblem` does not apply."""
    REPLACE = "replace"
    """The existing entry is deleted, then the member is written, so it is never written
    through a link that was there. A directory member merges into an existing directory.
    Any other member replaces an existing directory only if it is empty, and otherwise
    fails."""
    RENAME = "rename"
    """The member is written next to it, with a number before the extension:
    ``a.txt`` becomes ``a (1).txt``."""


# The string spellings of ``OverwritePolicy``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts: coercion also takes the member *name* and ignores
# case, and a literal can express neither, so this is the canonical spelling.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
OverwritePolicyStr = Literal["error", "skip", "replace", "rename"]


class OnError(Enum):
    """Deprecated since 0.6.0: pass ``on_problem=`` (:class:`OnProblem`) instead. archivey
    0.7.0 removes it.

    What to do when an individual member cannot be extracted.

    It covers failures only: damaged data, a write error, an existing entry under
    ``OverwritePolicy.ERROR``. A member refused by a safety check is recorded as
    ``BLOCKED`` and extraction goes on under either value; :class:`OnBlocked` says what
    happens once it ends, and ``AbortOn.BLOCKED_MEMBER`` stops at the first one instead.
    """

    STOP = "stop"
    """The default. The first failure raises, and extraction stops there."""
    CONTINUE = "continue"
    """The failure is recorded in the report as ``FAILED``, its partial output is
    removed, and extraction goes on with the next member."""
    KEEP_PARTIAL = "keep_partial"
    """As ``CONTINUE``, except that a file whose data fails part-way stays on disk,
    holding the bytes its data gave before the failure, as ``unrar x -kb``, 7-Zip and
    GNU tar leave it. A member whose only damage is a failed CRC or size check keeps
    every byte, unless the decoder makes that check itself (gzip's trailer CRC), which
    can lose the last bytes it decoded: the member is read as under
    ``PartialDataRecovery.ALL``, whatever the config says. The result is
    ``FAILED`` with the error, and its ``path`` names the partial file. The file lands
    as a complete one would, so under ``OverwritePolicy.REPLACE`` it replaces an entry
    already at its name.

    When the same damage also ends the archive's list of members (a cut TAR), the call
    raises instead of returning a report, and a note on that error names each partial
    file the run kept.

    Nothing is kept when no byte was written, when the member failed before its data
    was read (an existing entry under ``OverwritePolicy.ERROR``), when a limit refused
    it, in a dry run, or for a hard link. The partial file gets none of the member's
    metadata: its modification time is when it was written, and its mode is the one
    archivey creates files with (``0o600``, or ``0o666`` less the umask for a member
    with no stored mode under ``TRUSTED``)."""


# The string spellings of ``OnError``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts: coercion also takes the member *name* and ignores
# case, and a literal can express neither, so this is the canonical spelling.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
OnErrorStr = Literal["stop", "continue", "keep_partial", "keep-partial"]


class OnBlocked(StrEnum):
    """Deprecated since 0.6.0: pass ``on_problem=`` (:class:`OnProblem`) instead. archivey
    0.7.0 removes it.

    What ``extract_all()`` does when a safety check refused a member.

    A refused member is never written, and the members after it are still extracted
    under either value. The difference is how the call ends. To stop at the first
    refused member instead, pass ``abort_on=["blocked_member"]``.
    """

    RAISE = "raise"
    """The default. Once every member has been processed, the call raises
    :class:`~archivey.exceptions.FilterRejectionError` instead of returning the report. The
    exception carries the full report as its ``report`` attribute, and its message
    names the first refused member. As GNU tar does: it extracts what it can, and
    then exits with an error."""
    SKIP = "skip"
    """The call returns the report normally, and the refused members are in it as
    ``BLOCKED``. Check ``report.ok`` or call ``report.raise_for_failure()``."""


# The string spellings of ``OnBlocked``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts: coercion also takes the member *name* and ignores
# case, and a literal can express neither, so this is the canonical spelling.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
OnBlockedStr = Literal["raise", "skip"]


class AbortOn(StrEnum):
    """Deprecated since 0.6.0: ``on_problem="stop"`` stops at the first refused member, and
    ``ExtractionResult.rewrites`` in the report names every rewritten name. archivey
    0.7.0 removes it.

    Events that abort the whole extraction the first time they occur.

    Passed as ``abort_on=`` to ``extract_all()`` (a collection; empty by
    default). Independent of :class:`OnError` and of ``DiagnosticPolicy``: an event named
    here aborts whatever those are set to, and one not named here never aborts.

    The abort is immediate. The triggering member's partial output is removed, no later
    member is processed, and no ``ExtractionReport`` is returned. Output already written
    for earlier members stays on disk, as with ``OnError.STOP``: an abort stops the run,
    it does not roll it back. The exception is a ZIP read from a pipe, whose pass stops
    before the central directory says which members are links: it removes the files it
    wrote that could still be links (see "A ZIP from a pipe" in the extraction guide).

    There is no member for extraction failures, because ``OnError.STOP`` already raises
    on the first one.
    """

    BLOCKED_MEMBER = "blocked_member"
    """A member is refused by a safety check or by the policy. Raises the
    :class:`~archivey.exceptions.FilterRejectionError` that refused it."""
    NAME_COLLISION = "name_collision"
    """Two members of the archive would be written to the same path. Raises
    :class:`~archivey.exceptions.NameCollisionError` before ``overwrite`` is applied, so even
    with ``OverwritePolicy.RENAME`` the second member is not written. Not checked under
    ``ExtractionPolicy.TRUSTED``."""
    NAME_SANITIZED = "name_sanitized"
    """A name is rewritten to its portable spelling, or an absolute name is extracted
    inside the destination. Raises :class:`~archivey.exceptions.NameRewrittenError`. Under
    ``ExtractionPolicy.STRICT`` an absolute name is refused instead, so
    ``BLOCKED_MEMBER`` is the one that catches it. No policy implies this: it is for
    callers who refuse any name on disk that differs from the archive's, such as
    mirroring tools. To list rewrites without stopping, read
    ``ExtractionResult.rewrites``."""


# The string spellings of ``AbortOn``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts: coercion also takes the member *name* and ignores
# case, and a literal can express neither, so this is the canonical spelling,
# plus the dash form of each underscored value, which is what the CLI's own
# ``--help`` advertises and so the spelling most likely to be pasted into a script.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
AbortOnStr = Literal[
    "blocked_member",
    "blocked-member",
    "name_collision",
    "name-collision",
    "name_sanitized",
    "name-sanitized",
]


class OnProblem(StrEnum):
    """What ``extract_all()`` does when a member fails or a safety check refuses it.

    Passed as ``on_problem=``. A member fails when its data is damaged, when writing it
    fails, or when an entry is already at its path under ``OverwritePolicy.ERROR``. A
    member is refused (``BLOCKED``) when a safety check of the extraction policy will
    not write it, such as a path that leaves the destination. Under every value, a
    limit on the whole run (:class:`~archivey.ResourceLimitError` for the total size
    or entry count in ``limits``, or the whole archive expanding too much) and damage
    that ends the archive's list of members (a cut TAR) stop the call at once, and
    output already written stays on disk: no value rolls a run back. A single member
    that expands too much fails like any other member.
    """

    STOP = "stop"
    """The first failed or refused member raises its error at once. No later member
    is processed and no report is returned. The failed member's partial output is
    removed."""
    FINISH = "finish"
    """The default. Every member is tried. When one failed or was refused, the call
    then raises instead of returning the report, and the report is the error's
    ``report`` attribute. When the first problem is a failure, the error is that
    member's own (a :class:`~archivey.CorruptionError` for damaged data, for example);
    when it is a refusal, it is a :class:`~archivey.exceptions.FilterRejectionError`
    naming the first refused member, with the refusal as its ``__cause__``. As GNU tar,
    ``unrar x`` and ``7z x`` do: they extract what they can, then exit with an
    error."""
    CONTINUE = "continue"
    """Every member is tried and the call returns the report, with each failed member
    as ``FAILED`` and each refused one as ``BLOCKED``. Check ``report.ok`` or call
    ``report.raise_for_failure()``."""
    KEEP_PARTIAL = "keep_partial"
    """As ``CONTINUE``, except that a file whose data fails part way stays on disk,
    holding the bytes its data gave before the failure, as ``unrar x -kb``, 7-Zip and
    GNU tar leave it. A member whose only damage is a failed CRC or size check keeps
    every byte, unless the decoder makes that check itself (gzip's trailer CRC), which
    can lose the last bytes it decoded: the member is read as under
    ``PartialDataRecovery.ALL``, whatever the config says. The result is ``FAILED``
    with the error, and its ``path`` names the partial file. The file lands as a
    complete one would, so under ``OverwritePolicy.REPLACE`` it replaces an entry
    already at its name.

    When the same damage also ends the archive's list of members (a cut TAR), the call
    raises instead of returning a report, and a note on that error names each partial
    file the run kept.

    Nothing is kept when no byte was written, when the member failed before its data
    was read (an existing entry under ``OverwritePolicy.ERROR``), when a limit refused
    it, in a dry run, or for a hard link. The partial file gets none of the member's
    metadata: its modification time is when it was written, and its mode is the one
    archivey creates files with (``0o600``, or ``0o666`` less the umask for a member
    with no stored mode under ``TRUSTED``)."""


# The string spellings of ``OnProblem``, so a type checker flags a bad one at the
# call rather than leaving it to the runtime. Deliberately narrower than what
# ``internal.enum_args`` accepts (it also takes the member *name* and ignores case),
# plus the dash form of the underscored value, which is what the CLI advertises.
# Keep it beside the enum — ``tests/test_enum_arguments.py`` fails if the two drift.
OnProblemStr = Literal["stop", "finish", "continue", "keep_partial", "keep-partial"]


class ExtractionStatus(StrEnum):
    """The outcome recorded for a single member in its :class:`ExtractionResult`."""

    EXTRACTED = "extracted"
    """Written to ``path``."""
    NOT_OVERWRITTEN = "not_overwritten"
    """Not written, because an entry was already at the destination and ``overwrite``
    is ``OverwritePolicy.SKIP``."""
    SUPERSEDED = "superseded"
    """Not written, because a later member with the same name replaces it."""
    OVERWRITTEN = "overwritten"
    """Written, then replaced by a later member under ``OverwritePolicy.REPLACE``. The
    result changes to this when the later member arrives, so two members never both
    report ``EXTRACTED`` at one path, as when two names differ only in case. Under
    ``ExtractionPolicy.TRUSTED``, which takes each name as spelled, that is so only
    where the disk holds the two names as one file (``README`` and ``readme`` on a
    case-insensitive disk)."""
    BLOCKED = "blocked"
    """Refused by a safety check or by the policy."""
    FAILED = "failed"
    """Extraction failed: damaged data, a limit such as the expansion ratio, or a write
    error. Nothing of the member is left at its destination, except the partial file
    that ``on_problem="keep_partial"`` keeps, which ``path`` then names."""
    LINK_TARGET_UNAVAILABLE = "link_target_unavailable"
    """A symlink whose target the archive never recorded, so it cannot be written. Not a
    failure: extraction goes on whatever ``on_problem`` says. The archive is reported with
    the ``SYMLINK_TARGET_UNAVAILABLE`` diagnostic, which ``DiagnosticPolicy.STRICT``
    raises."""


class NameRewrite(StrEnum):
    """A safety rewrite that changed a member's name before it reached disk.

    ``ExtractionResult.rewrites`` holds one value per rewrite that ran on the member,
    and ``ExtractionResult.presented_name`` holds the name before them.
    Both can run on one member: under ``STANDARD``, ``/a/what?.txt`` is re-rooted to
    ``a/what?.txt`` and then written ``a/what%3F.txt``.
    """

    REROOTED = "rerooted"
    """An absolute name was moved inside the destination by dropping its root
    (``/etc/x`` extracts as ``etc/x``). ``STRICT`` refuses such a name instead."""

    PORTABLE_NAME = "portable_name"
    """The name was respelled so that every supported OS stores it the same way: a
    character Windows refuses (``<>"|?*``) written as ``%XX``; under ``STANDARD`` a
    ``\\`` written as ``/`` and a byte that is not UTF-8 or a control character
    0x01-0x1F written as ``%XX`` (``STRICT`` refuses those names); and, under ``STRICT``
    only, a trailing dot or space removed from each segment. ``TRUSTED`` never rewrites
    a name."""


@dataclass
class ExtractionProgress:
    """Progress snapshot for the ``on_progress`` callback.

    For FILE members the callback MAY fire multiple times as bytes are written
    (about once per copy chunk); each member still gets a terminal report with
    ``member_bytes_written`` equal to the member's size (or the final observed
    byte count when size is unknown). Directories, symlinks, and hardlinks
    produce a single report with ``member_bytes_written == 0``.
    """

    member: ArchiveMember
    """The member being extracted."""

    bytes_written: int
    """Bytes written so far in the whole call."""

    total_bytes_estimated: int | None
    """An estimate of the bytes the whole call writes, or ``None`` if the archive
    records no sizes."""

    members_done: int
    """Members processed so far, whatever their outcome."""

    members_total: int | None
    """Members the call processes, or ``None`` when counting them would need a scan of
    the whole archive."""

    member_bytes_written: int
    """Bytes written so far for the current member."""

    members_extracted: int
    """Members written so far. Like ``members_blocked``, it leaves out a member still in
    progress."""

    members_blocked: int
    """Members refused so far by a safety check or by the policy."""


@dataclass(frozen=True)
class SourceProgress:
    """Progress snapshot for ``open_archive(on_source_read=)``: how far archivey has
    read the archive's own file.

    A local file or stream reports about once per MiB read
    (``open_archive(source_read_step=)``), or for every read. A URL source
    (an ``fsspec.core.OpenFile``) reports before and after each range request, and over
    HTTP about once per MiB of the answer as it comes in; only then are the
    ``request_*`` fields and :attr:`requests` set.
    """

    name: str | None
    """The source's name as archivey shows it: a path, or a URL without credentials.
    ``None`` for a stream with no name."""

    size: int | None
    """The file's size in bytes (the sum of the parts for a volume set), or ``None``
    when it is not known, as for a pipe."""

    bytes_read: int
    """Bytes taken from the file so far. A part read twice counts twice, so this may
    pass :attr:`size`. For a URL source, the bytes the requests returned, the current
    request's so far included."""

    position: int
    """Where in the file the latest read ended. It moves backward when a format reads
    out of order (ZIP reads its directory at the end first), so it is a percentage of
    :attr:`size` only for a start-to-end read."""

    requests: int | None = None
    """For a URL source, the range requests so far, the current one included."""

    request_start: int | None = None
    """For a URL source, the first byte the current request asks for."""

    request_end: int | None = None
    """For a URL source, the end (exclusive) of the range the current request asks
    for."""

    request_received: int | None = None
    """For a URL source, the bytes the current request has returned so far."""

    request_done: bool | None = None
    """For a URL source, whether the current request has returned."""

    read_start: int | None = None
    """For a local file or stream, where in the file the latest read started: that
    read took the bytes from here to :attr:`position`. With ``source_read_step=0``
    every read is reported, so these ranges are every read of the file, except where
    archivey's own thread reads (the RAR volume feeder): those reports merge, and only
    the latest range is kept, while :attr:`bytes_read` still counts every byte.
    ``None`` for a URL source, whose ``request_*`` fields give each request's
    range."""

    nest_level: int = 0
    """Which archive's reads these are: 0 for the file the caller opened, 1 for an
    archive opened from one of its members with ``open_archive(parent=…)``, and so on.
    A nested reader that shares its parent's callback reports there too, so a caller
    that wants only the file on disk keeps the reports at level 0."""


OnSourceRead = Callable[[SourceProgress], None]
"""The ``on_source_read=`` callback of :func:`~archivey.open_archive` and
:func:`~archivey.open_stream`."""


@dataclass(frozen=True)
class ExtractionResult:
    """One entry per member processed, returned from ``extract_all()``."""

    member: ArchiveMember
    """The member this result is about. It is the reader's own member, so fields that
    are filled in late may still change; treat it as read-only."""

    path: Path | None
    """Where the member was written, or ``None`` if it was not. On a ``FAILED``
    result it is ``None``, except under ``on_problem="keep_partial"``, where it names
    the partial file kept for the member. Where the disk makes two spellings of a name
    one entry, it has the spelling this run used first: ``docs/b`` after ``Docs/a`` is
    at ``Docs/b`` on a case-insensitive disk."""

    status: ExtractionStatus
    """What happened to the member."""

    error: ArchiveyError | OSError | None = None
    """Why the member failed or was blocked, when extraction went on past it. An
    ``OSError`` for a file system error on this member, otherwise an
    :class:`~archivey.ArchiveyError`."""

    requested_path: Path | None = None
    """Where the member was to be written before ``overwrite`` settled a collision.

    Usually the same as ``path``, also when the member landed under an earlier spelling
    of its name. Under ``OverwritePolicy.RENAME`` the two differ when the
    member, or a directory it is in, was renamed (``dd/f`` written at ``dd (1)/f``).
    After a collision settled by ``SKIP`` or ``ERROR``, this is set and ``path`` is
    ``None``. On an ``OVERWRITTEN`` result it keeps the path this member wrote to, which
    a later member then took over. That later member's ``collided_with`` equals this
    path, whether this member wrote a file or a directory (outside
    ``ExtractionPolicy.TRUSTED``), so join the two through ``collided_with``: the later
    member's own ``path`` can differ from this one in case on a case-insensitive file
    system, or in spelling through a symlink of the archive's. ``None`` for a member
    refused or failed before its destination was settled."""

    presented_name: str | None = None
    """The member's name before a safety rewrite changed it on disk, or ``None`` when
    none did; ``rewrites`` says which ones ran.

    After a re-root this is the stored name. When a ``filter`` renamed the member, it is
    the filter's name, which neither ``member.name`` (the archive's spelling) nor
    ``path`` (the final one) shows."""

    rewrites: frozenset[NameRewrite] = frozenset()
    """The safety rewrites that changed the name. Empty exactly when ``presented_name``
    is ``None``."""

    failure_group_id: str | None = None
    """Set when one failed hardlink source makes several link results fail: those
    results share this id. Compare ids for equality only; their format and order mean
    nothing, and they differ between runs."""

    failure_group_size: int | None = None
    """How many results share ``failure_group_id``."""

    collided_with: Path | None = None
    """The destination an earlier member of this run wrote, which this member collided
    with, whatever ``overwrite`` then did. ``None`` when no member of this run held the
    name: an entry already on disk before the run started is not counted, and stays in
    ``requested_path``. The member it collided with is the result whose ``path`` equals
    this, or whose ``requested_path`` does once that result is ``OVERWRITTEN``.

    A directory this run created on disk, from a ``DIRECTORY`` member or as the parent
    of an earlier member, holds its name too: a file landing on it records the
    directory's path. A directory that was only created as a parent has no result of its
    own. A directory that was already in ``dest`` is not counted, even when a
    ``DIRECTORY`` member of this run merged into it and reports it."""

    kept_mode: int | None = None
    """On a ``DIRECTORY`` result whose directory existed before the run, such as the
    destination itself for a ``./`` member: the mode that directory kept, when the member
    asked for another one. On Windows only the read-only attribute is compared.

    ``None`` otherwise. Such a directory keeps its times too, so ``None`` does not mean
    the member's times were applied."""


# Public as ``archivey.formats.BlockStart``, defined here for the reason given for
# ``PasswordConfirmVerdict`` below: archivey's own codecs under ``archivey.internal``
# report it, and ``archivey.formats`` imports them.
@dataclass(frozen=True)
class BlockStart:
    """A block a codec's decompressor began, or the block a new one starts at
    (:class:`archivey.formats.RestartableDecompressor`).

    In a report (``block_starts()``), the offsets count from the reporting
    decompressor's first input byte and first output byte, a decompressor built at a
    block included. As :attr:`archivey.formats.CodecCall.restart`, they are the block's
    offsets in the whole data, and the decompressor's first input byte is the block's
    first byte. ``state`` is what a decompressor needs to start at the block that the
    block's own bytes do not hold (lzop: the file's header; ``None`` when nothing is
    needed). Two reports of one block, from any two decodes, carry equal states. A
    plugin codec's state is ``None``, a ``bool``, ``int``, ``float``, ``str`` or
    ``bytes``, or a tuple of those, taking at most 256 bytes of memory by a fixed charge
    at least what CPython spends (a ``bytes`` of up to 223, an ASCII ``str`` of up to
    207, another ``str`` of up to 44 characters) and holding no NaN ``float`` (it is not
    equal to itself), so that it pickles with its :class:`~archivey.formats.CodecCall`
    and archivey can keep one per block.
    """

    input_offset: int
    output_offset: int
    state: Hashable = None


# Public as ``archivey.formats.PasswordConfirmVerdict``. It is defined here, in a
# public module, so its ``__module__`` (which ``pickle`` records) is a stable path, and
# here rather than in ``archivey.formats`` because the password code under
# ``archivey.internal`` uses it and ``archivey.formats`` imports that code.
class PasswordConfirmVerdict(Enum):
    """How sure a check is that one password is the right one.

    A plugin's password check returns one (:class:`archivey.formats.NeedsPassword`),
    and the ZIP, 7z and RAR readers' confirmation probes use the same levels.
    ``CONFIRMED`` needs evidence at least as strong as a CRC-32 over 4 or more decoded
    bytes (a wrong password passes it no more often than 1 time in 2**32), or a
    cryptographic check of that strength. Anything weaker (a magic number, padding, a
    CRC over fewer bytes) may reject a password, and otherwise is ``INCONCLUSIVE``.
    """

    #: This password is not the one: try the next.
    REJECTED = "rejected"
    #: The check proves this password.
    CONFIRMED = "confirmed"
    #: This password passed every check run so far, and could still be wrong.
    INCONCLUSIVE = "inconclusive"


# The public names of this module; the most used are also re-exported at the package
# root (``archivey.__all__``). Importable names left out on purpose: the
# ``EXTRA_*`` key constants (``ArchiveMember.extra`` says why) and the ``…Str`` literal
# aliases of the enums, which spell out the strings a signature accepts and are typing
# aids rather than API; ``BackendKindStr`` is listed because ``BackendUse.kind`` holds one.
__all__ = [
    "EXTRA_ALTERNATE_RAW_NAME",
    "EXTRA_IS_FILE_COPY",
    "EXTRA_IS_JUNCTION",
    "EXTRA_IS_REPARSE_POINT",
    "EXTRA_RAR_EXTRACT_VERSION",
    "EXTRA_SIZE_MOD_2_32",
    "EXTRA_SPECIAL_FILE_TYPE",
    "AbortOn",
    "ArExtra",
    "ArchiveFormat",
    "ArchiveInfo",
    "ArchiveInfoExtra",
    "ArchiveMember",
    "ArjExtra",
    "BackendKindStr",
    "BackendUse",
    "CompressionAlgorithm",
    "CompressionMethod",
    "ContainerFormat",
    "CpioExtra",
    "CreateSystem",
    "DebExtra",
    "DmgExtra",
    "ExtraKey",
    "ExtractionPolicy",
    "ExtractionProgress",
    "ExtractionResult",
    "ExtractionStatus",
    "FormatAvailability",
    "FormatSupport",
    "GzipExtra",
    "HashAlgorithm",
    "IsoExtra",
    "LhaExtra",
    "LzopExtra",
    "MakeselfExtra",
    "MemberExtra",
    "MemberFilter",
    "MemberType",
    "MissingComponent",
    "NameRewrite",
    "OnBlocked",
    "OnError",
    "OnProblem",
    "OnSourceRead",
    "OptionalLibrary",
    "OverwritePolicy",
    "RarExtra",
    "RpmExtra",
    "SevenZExtra",
    "SourceProgress",
    "SquashfsExtra",
    "StreamFormat",
    "TarExtra",
    "UuExtra",
    "Verification",
    "ZipExtra",
    "ZooExtra",
]
