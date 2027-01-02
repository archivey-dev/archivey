"""ZIP for the registry: what detection and an open ask before the archive is read.

The registry loads this module on the first use of archivey, for every format, so it
imports nothing heavy: the reader (``zip.reader``) is imported by the first open of a
ZIP.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from archivey.internal.backends.zip.detect import validate_zip_local_header
from archivey.internal.base_reader import ReadBackend
from archivey.internal.open_request import OpenRequest
from archivey.internal.overrides import override
from archivey.types import ArchiveFormat, MagicSignature

if TYPE_CHECKING:
    from archivey.internal.backends.zip.reader import ZipReader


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
    def open_read(self, request: OpenRequest) -> ZipReader:
        if request.source.seekable():
            from archivey.internal.backends.zip.reader import ZipReader

            reader_cls = ZipReader
        else:
            # Only open_pipe() gets here with such a source.
            from archivey.internal.backends.zip.pipe_reader import ZipPipeReader

            reader_cls = ZipPipeReader
        return reader_cls(request)
