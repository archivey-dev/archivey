"""What one reader is opened with: :class:`OpenRequest`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from archivey.config import DEFAULT_ARCHIVEY_CONFIG, ArchiveyConfig
from archivey.internal.salvage import NO_SALVAGE, SalvageRequest
from archivey.types import MemberStreams

if TYPE_CHECKING:
    from archivey.detection import FormatInfo
    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.format_provenance import FormatProvenance
    from archivey.internal.open_site import OpenSite
    from archivey.internal.password import _PasswordCandidates
    from archivey.internal.pe_resources import ProgramResources
    from archivey.internal.source import ArchiveSource
    from archivey.types import ArchiveFormat, OnSourceRead


@dataclass(frozen=True, kw_only=True)
class OpenRequest:
    """Everything a reader is told when it is built.

    ``open_archive`` makes one for the archive it opens, and
    ``ReaderContext.open_nested`` one for each inner archive. ``ReadBackend.open_read``
    takes it and hands it to the reader's constructor as it is, so a new fact for
    readers is one field here. A reader that needs a setting of the call reads it from
    ``config``: the encoding for names that are not UTF-8 is
    ``config.fallback_encoding``.
    """

    source: ArchiveSource
    """What the archive is read from. The reader owns it and closes it on teardown; a
    constructor that raises leaves it to the opener."""

    format: ArchiveFormat
    """The resolved format, which the registry selected the backend for: detected, or
    given by the caller. A backend of several formats picks its codec by it."""

    streaming: bool
    """Whether the reader is forward-only."""

    config: ArchiveyConfig = DEFAULT_ARCHIVEY_CONFIG

    archive_name: str | None = None

    passwords: _PasswordCandidates | None = None
    """The caller's ``password=``. ``open_archive`` has refused one for a format that
    takes none (``ReadBackend.SUPPORTS_PASSWORD``)."""

    collector: DiagnosticCollector | None = None
    """The reader's diagnostic collector, made before detection so that both count
    against one budget. Without one the reader makes its own from ``config``."""

    member_streams: MemberStreams = MemberStreams(0)

    open_site: OpenSite | None = None

    start_offset: int = 0
    """Where the archive begins inside ``source``: detection's
    ``FormatInfo.payload_offset``, nonzero only behind an executable stub or a script.
    A backend that accepts it must behave exactly as if it had been handed a view of
    ``source`` from there on: nothing before it belongs to the archive. (The one visible
    difference is that it may still give the original path to an external tool that
    finds the payload itself, ``unrar`` on an SFX file.) A backend whose format never
    has a stub refuses a nonzero value (``reject_start_offset``) rather than read from
    byte 0."""

    end_offset: int | None = None
    """Where the archive's region ends, when a signed executable's certificate table
    follows it. Detection reads it from the executable's headers
    (``FormatInfo.payload_end``), and ``open_archive`` reads it from the same headers
    under a forced ``format=``, so both open the same region. The promise is then a view
    of ``[start_offset, end_offset)``: nothing at or past it is read, or reported as
    data after the archive. A backend never looks for an end itself. One without
    ``SFX_MAGIC`` is never given one, and refuses it."""

    program_resources: ProgramResources | None = None
    """Where the resources of a PE program at the start of ``source`` sit, read lazily.
    ``open_archive`` gives one to every backend with ``SFX_MAGIC`` on a seekable source
    of known size, detected or forced alike. A backend may consult it only to decide
    that a non-zero byte after its archive belongs to the program: the archive is stored
    as a resource, and the byte follows that resource. It never changes what the archive
    holds, and it is the one place a backend learns about bytes before
    ``start_offset``. A backend without ``SFX_MAGIC`` refuses it."""

    parent: BaseArchiveReader | None = None
    """The reader named with ``open_archive(parent=)``, whose nest this one joins
    (:mod:`archivey.internal.nesting`)."""

    outer: BaseArchiveReader | None = None
    """The reader this one reads inside, for an archive a reader opens itself
    (``ReaderContext.open_nested``). Never set together with ``parent``."""

    salvage: SalvageRequest = NO_SALVAGE

    provenance: FormatProvenance | None = None
    """How the format was chosen, for an error or an empty listing under a format that
    the bytes never confirmed. ``None`` for an inner archive."""

    format_info: FormatInfo | None = None
    """What detection found, which the reader serves as ``format_info``. ``None`` under
    ``format=``."""

    source_reads: tuple[OnSourceRead, int] | None = None
    """The ``on_source_read`` callback and step that the source reports to, for a reader
    a later ``open_archive(parent=)`` opens without a callback of its own."""

    def __post_init__(self) -> None:
        # The two are different nests, with different limits.
        if self.parent is not None and self.outer is not None:
            raise AssertionError("a reader has a parent or an outer reader, not both")
