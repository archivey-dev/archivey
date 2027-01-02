"""The request a test builds a reader with, without ``open_archive``."""

from __future__ import annotations

import io

from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.open_request import OpenRequest
from archivey.internal.source import ArchiveSource
from archivey.types import ArchiveFormat


def bare_request(
    format: ArchiveFormat,
    *,
    streaming: bool = False,
    archive_name: str | None = None,
    collector: DiagnosticCollector | None = None,
) -> OpenRequest:
    """A request for a reader that makes its members up: its source holds no bytes."""
    return OpenRequest(
        source=ArchiveSource.for_stream(io.BytesIO()),
        format=format,
        streaming=streaming,
        archive_name=archive_name,
        collector=collector,
    )
