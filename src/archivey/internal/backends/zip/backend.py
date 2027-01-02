"""ZIP for the registry: what detection and an open ask before the archive is read.

The registry loads this module on the first use of archivey, for every format, so it
imports nothing heavy: the reader (``zip.reader``) is imported by the first open of a
ZIP.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from archivey.config import ArchiveyConfig
from archivey.internal.backends.zip.detect import validate_zip_local_header
from archivey.internal.base_reader import ReadBackend
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.source import ArchiveSource
from archivey.types import ArchiveFormat, MagicSignature, MemberStreams

if TYPE_CHECKING:
    from archivey.internal.backends.zip.shared_reader import ZipReaderBase


class ZipReadBackend(ReadBackend):
    """Backend factory for ZIP archives."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.ZIP,)
    EXTENSIONS: Mapping[str, ArchiveFormat] = {
        ".zip": ArchiveFormat.ZIP,
        ".jar": ArchiveFormat.ZIP,
        ".pyz": ArchiveFormat.ZIP,
        ".whl": ArchiveFormat.ZIP,
        ".apk": ArchiveFormat.ZIP,
        ".cbz": ArchiveFormat.ZIP,
    }
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(
            0, b"\x50\x4b\x03\x04", ArchiveFormat.ZIP
        ),  # standard local header
        MagicSignature(
            0, b"\x50\x4b\x05\x06", ArchiveFormat.ZIP
        ),  # empty archive (EOCD)
        MagicSignature(0, b"\x50\x4b\x07\x08", ArchiveFormat.ZIP),  # spanned marker
        # APPNOTE 8.5.4: PKZIP may write PK00 ahead of the first local header of a set
        # that ended up as one segment. 7-Zip and unzip read it as an ordinary ZIP.
        MagicSignature(0, b"PK00PK\x03\x04", ArchiveFormat.ZIP),
    )
    # Local header only. The no-span marker needs no needle of its own: the local-header
    # search finds it at offset 4. The other two ZIP magics are not useful search
    # targets inside a stub window: PK\x05\x06 would precede a local header only for an
    # empty archive, and PK\x07\x08 is the spanning marker (7-Zip's -sfx -v keeps the
    # stub as a standalone executable, not concatenated with the volumes). Neither
    # carries fields SFX_HIT_VALIDATOR can cheaply confirm — see formats/zip.md §2.1.
    SFX_MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(0, b"\x50\x4b\x03\x04", ArchiveFormat.ZIP),
    )
    SFX_HIT_VALIDATOR = staticmethod(validate_zip_local_header)
    # The local headers give the names and the data. What a member is comes last, in the
    # directory (``zip.pipe_reader``).
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    PIPE_MEMBERS_COMPLETE = False
    # Searches the bytes nothing listed accounts for (``zip.salvage``).
    SUPPORTS_SALVAGE = True
    SUPPORTS_PASSWORD = True  # per-member ZipCrypto/AES encryption
    USES_ENCODING = True  # decodes unflagged names that are not valid UTF-8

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
    ) -> ZipReaderBase:
        # `format` is always ZIP here (single-format backend); accepted for the uniform
        # ReadBackend signature.
        if not source.seekable():
            # Only open_pipe() gets here with such a source.
            from archivey.internal.backends.zip.pipe_reader import ZipPipeReader

            return ZipPipeReader(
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
            )
        from archivey.internal.backends.zip.reader import ZipReader

        return ZipReader(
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
