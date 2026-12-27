"""TAR for the registry: what detection and an open ask before the archive is read.

The registry loads this module on the first use of archivey, for every format, so it
imports nothing heavy: the reader (``tar.reader``) is imported by the first open of a
TAR.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from archivey.config import ArchiveyConfig
from archivey.internal.base_reader import ReadBackend, open_at_script_payload
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.naming import COMPRESSED_TAR_SHORT_SUFFIXES
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.source import ArchiveSource
from archivey.types import ArchiveFormat, ContainerFormat, MagicSignature, MemberStreams

if TYPE_CHECKING:
    from archivey.internal.backends.tar.reader import TarReader

# TAR's own extensions. Its pair with each single-file codec (``.tar.gz``, ``.tar.lz``,
# ``.tar.brotli``) the registry makes from ``PAIR_EXTENSIONS`` and the codecs, so a
# codec registered later has one too; the short aliases (``.tgz``) and ``.cbt``
# (comic-book TAR) are listed here.
_TAR_EXTENSIONS: dict[str, ArchiveFormat] = {
    ".tar": ArchiveFormat.TAR,
    ".cbt": ArchiveFormat.TAR,
    **{
        suffix: ArchiveFormat(ContainerFormat.TAR, stream)
        for suffix, stream in COMPRESSED_TAR_SHORT_SUFFIXES.items()
    },
}


def _starts_with_header(prefix: bytes) -> bool:
    """``tar.parser.starts_with_header``, imported by the first file no signature names."""
    from archivey.internal.backends.tar.parser import starts_with_header

    return starts_with_header(prefix)


class TarReadBackend(ReadBackend):
    """Backend factory for TAR archives (plain and compressed)."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.TAR,)
    # TAR inside each single-file compression stream: TAR_GZ, TAR_XZ, and so on.
    STREAM_PAIRS = True
    PAIR_EXTENSIONS = (".tar",)
    EXTENSIONS: Mapping[str, ArchiveFormat] = _TAR_EXTENSIONS
    # Plain tar is recognized by the POSIX/GNU "ustar" magic at offset 257. Compressed
    # tars carry only their outer codec's magic; detection's inner-container probe (see
    # internal/detection.py) decompresses a prefix and finds this same signature, as
    # INNER_MAGIC, to report TAR_GZ etc.
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(257, b"ustar", ArchiveFormat.TAR),
    )
    INNER_MAGIC: tuple[MagicSignature, ...] = MAGIC
    # A v7 tar (``tar --format=v7``, old bsdtar, star) has no magic. Its first header's
    # checksum identifies it instead, as ``tarfile.is_tarfile`` and GNU tar take it.
    HEADER_CHECKS: tuple[tuple[ArchiveFormat, Callable[[bytes], bool]], ...] = (
        (ArchiveFormat.TAR, _starts_with_header),
    )
    # TAR is walkable front-to-back, so open_pipe() works on a non-seekable source
    # (random access always needs a seekable one — that side is format-independent).
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    # Salvage mode searches past damage for the next header (TarWalker.salvage_search).
    SUPPORTS_SALVAGE = True
    USES_ENCODING = True  # the fallback codec for names that are not valid UTF-8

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
    ) -> TarReader:
        from archivey.internal.backends.tar.reader import TarReader

        # A stream behind a ``#!`` script starts past it (detection's payload offset).
        open_at_script_payload(
            source, start_offset, format, archive_name, end_offset, program_resources
        )
        # `format` carries the concrete (TAR, <stream>) variant the detector/caller
        # resolved; the backend uses its stream to pick the codec to decompress with.
        return TarReader(
            source,
            format,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
