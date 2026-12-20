"""Sweep S81 (NEST): nested archives and the bytes kept so a member stream can seek.

Each test asserts the promised behaviour. It stays ``xfail(strict=True)`` until
the bug it names is fixed. Base commit ``8a7e7a96e457cebb71f3e7537878709930333d17``.
"""

from __future__ import annotations

import io
import zipfile

import pytest

import archivey
from archivey import ArchiveyUsageError
from archivey.types import SourceProgress


def _zip(files: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "S81-NEST-1: closing the outer reader from open_nested's on_source_read "
        "raises ValueError, not ArchiveyUsageError"
    ),
)
def test_s81_NEST_1_callback_close_during_open_nested_raises_usage_error() -> None:
    """🟡 Closing the outer reader from ``open_nested``'s ``on_source_read`` raises
    ``ValueError: I/O operation on closed file.``

    The callback runs while ``open_nested`` detects the inner archive. Closing the
    outer reader closes the member stream under that read. The closed-stream
    ``ValueError`` then leaves ``open_nested``. A caller that catches
    ``ArchiveyError`` does not catch it.

    Spec: ``openspec/specs/archive-reading/spec.md``, "Context-manager and close
    lifecycle", "From a callback": ``close()`` from ``on_source_read`` stops the
    call at the next checkpoint and raises ``ArchiveyUsageError``. The same
    requirement's nested-reader rule says a call after the outer reader closes
    raises ``ArchiveyUsageError``.

    Bug lives in ``BaseArchiveReader.open_nested``
    (``src/archivey/internal/base_reader.py:5522`` at the base commit): the inner
    ``open_archive`` reads the kept-ranges source, and ``KeptRangesStream._checkClosed``
    (``src/archivey/internal/streams/kept_ranges.py:232``) raises ``ValueError`` when
    that source's member stream is already closed.

    Suggested fix: after the callback returns, stop ``open_nested`` with the
    closed-reader ``ArchiveyUsageError`` before the next read of the member stream.
    """
    inner = _zip({"a.txt": b"hello-nested"})
    outer = _zip({"inner.zip": inner}, zipfile.ZIP_BZIP2)
    reader = archivey.open_archive(io.BytesIO(outer))

    def close_outer(progress: SourceProgress) -> None:
        del progress
        reader.close()

    try:
        with pytest.raises(ArchiveyUsageError):
            reader.open_nested(
                "inner.zip",
                on_source_read=close_outer,
                source_read_step=1,
            )
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
    finally:
        reader.close()
