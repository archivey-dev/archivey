"""7z for the registry: what detection and an open ask before the archive is read.

The registry loads this module on the first use of archivey, for every format, so it
imports nothing heavy: the reader (``sevenzip.reader``) is imported by the first open of
a 7z.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from archivey.internal.base_reader import ReadBackend
from archivey.internal.open_request import OpenRequest
from archivey.internal.overrides import override
from archivey.internal.sfx import HitOutcome
from archivey.types import ArchiveFormat, MagicSignature

if TYPE_CHECKING:
    from archivey.internal.backends.sevenzip.reader import SevenZipReader


def _validate_signature_header(
    peek_more: Callable[[int], bytes], remaining: int | None
) -> HitOutcome:
    """``detect.validate_sevenzip_signature_header``, imported by the first file that holds
    the 7z signature behind a stub."""
    from archivey.internal.backends.sevenzip.detect import (
        validate_sevenzip_signature_header,
    )

    return validate_sevenzip_signature_header(peek_more, remaining)


class SevenZipReadBackend(ReadBackend):
    """Backend factory for 7z archives."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.SEVEN_Z,)
    EXTENSIONS: Mapping[str, ArchiveFormat] = {
        ".7z": ArchiveFormat.SEVEN_Z,
        ".cb7": ArchiveFormat.SEVEN_Z,
    }
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(0, b"7z\xbc\xaf'\x1c", ArchiveFormat.SEVEN_Z),
    )
    SFX_MAGIC: tuple[MagicSignature, ...] = MAGIC
    SFX_HIT_VALIDATOR = staticmethod(_validate_signature_header)
    SFX_PARSER_SCANS = True
    SUPPORTS_PASSWORD = True
    SUPPORTS_SALVAGE = True
    SUPPORTS_STREAMING_NON_SEEKABLE = False
    NON_SEEKABLE_REASON = "its index is at the end of the file"
    OPTIONAL_DEPENDENCY = None

    @override
    def open_read(self, request: OpenRequest) -> SevenZipReader:
        from archivey.internal.backends.sevenzip.reader import SevenZipReader

        return SevenZipReader(request)
