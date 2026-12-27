"""RAR for the registry: what detection and an open ask before the archive is read.

The registry loads this module on the first use of archivey, for every format, so it
imports nothing heavy: the reader (``rar.reader``) is imported by the first open of a
RAR.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from archivey.config import ArchiveyConfig, RarOptions
from archivey.internal.base_reader import ReadBackend
from archivey.internal.config import format_options_of
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.sfx import HitOutcome
from archivey.internal.source import ArchiveSource
from archivey.types import (
    ArchiveFormat,
    MagicSignature,
    MemberStreams,
    MissingComponent,
)

if TYPE_CHECKING:
    from archivey.internal.backends.rar.reader import RarReader


def _validate_main_header(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """``detect.validate_rar_main_header``, imported by the first file that holds
    the RAR signature behind a stub."""
    from archivey.internal.backends.rar.detect import validate_rar_main_header

    return validate_rar_main_header(peek_more, remaining)


class RarReadBackend(ReadBackend):
    """Backend factory for RAR archives."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.RAR,)
    EXTENSIONS: Mapping[str, ArchiveFormat] = {
        ".rar": ArchiveFormat.RAR,
        ".cbr": ArchiveFormat.RAR,
    }
    # ``headers.RAR5_ID`` and ``RAR_ID``, written out so that the registry's first use
    # does not import the header parser.
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(0, b"Rar!\x1a\x07\x01\x00", ArchiveFormat.RAR),
        MagicSignature(0, b"Rar!\x1a\x07\x00", ArchiveFormat.RAR),
    )
    # Both ids, so the scan resolves RAR4 vs RAR5 by which one comes first rather than
    # matching their shared `Rar!\x1a\x07` prefix and re-reading to disambiguate.
    SFX_MAGIC: tuple[MagicSignature, ...] = MAGIC
    SFX_HIT_VALIDATOR = staticmethod(_validate_main_header)
    SFX_PARSER_SCANS = True
    SUPPORTS_PASSWORD = True
    USES_ENCODING = True  # for RAR 1.5-4 names stored as 8-bit bytes
    # Salvage mode searches past damage for the next header (``rar.search``). It
    # needs a seekable source: ``RarForwardReader`` (an archive inside another one)
    # records SALVAGE_UNAVAILABLE instead.
    SUPPORTS_SALVAGE = True
    # Read front to back by ``RarForwardReader``, with RARLAB unrar 7.00 or later.
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    OPTIONAL_DEPENDENCY = None

    @classmethod
    @override
    def missing_programs(cls, config: ArchiveyConfig) -> tuple[MissingComponent, ...]:
        from archivey.internal.backends.rar.unrar import (
            program_path,
            rarlab_unrar_missing,
        )

        # Independent of ``RarOptions.decompressor``: the query answers for the default
        # ``AUTO``, which uses unrar when one is usable. ``unrar_path`` decides which
        # binary that is.
        return rarlab_unrar_missing(
            program_path(format_options_of(config, RarOptions).unrar_path)
        )

    @override
    def open_read(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        start_offset: int = 0,
        end_offset: int | None = None,
        program_resources: ProgramResources | None = None,
    ) -> RarReader:
        from archivey.internal.backends.rar.reader import RarReader

        del format
        reader_cls: type[RarReader] = RarReader
        if not source.seekable():
            # Only open_pipe() gets here with such a source (open_archive refuses
            # one in every other mode). Imported here, as the reader is above: only a
            # pipe needs it.
            from archivey.internal.backends.rar.forward_reader import (
                RarForwardReader,
            )

            reader_cls = RarForwardReader
        return reader_cls(
            source,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
            start_offset=start_offset,
            end_offset=end_offset,
            program_resources=program_resources,
        )
