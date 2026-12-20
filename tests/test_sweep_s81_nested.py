"""Regression tests for sweep S81 of nested archives and kept-range seeking (NEST).

Each test asserts the promised behaviour that the finding in its name broke, and stays
``xfail(strict=True)`` until its fix lands.
"""

from __future__ import annotations

import io
import zipfile

import pytest

import archivey
from archivey.exceptions import ArchiveyUsageError
from archivey.types import SourceProgress


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "S81-NEST-1: closing the outer reader during open_nested() raises "
        "ValueError instead of ArchiveyUsageError"
    ),
)
def test_s81_NEST_1_close_during_open_nested_raises_usage_error() -> None:
    """CONFIRMED. Severity: 🟡 important.

    When ``outer.close()`` runs while ``outer.open_nested()`` is executing
    ``open_archive(source, ...)`` (e.g. from ``on_source_read`` or another thread),
    ``outer.close()`` closes the outer member stream ``source._inner``. The next read
    in ``open_archive`` hits ``KeptRangesStream._checkClosed()`` and raises
    ``ValueError('I/O operation on closed file.')`` instead of ``ArchiveyUsageError``.

    Breaks ``src/archivey/reader.py`` (``ArchiveReader.close``): "From then on every
    call on the reader raises ``ArchiveyUsageError``. A call already running, on another
    thread or the one whose callback (...) called ``close()``, stops at its next check
    and raises it too".

    Bug lives in ``BaseArchiveReader.open_nested``
    (``src/archivey/internal/base_reader.py:5521-5540`` at ``8a7e7a9``).
    Suggested fix: in the ``except BaseException`` block around ``open_archive(...)``,
    raise ``closed_reader_error(call)`` when ``not self._state.lifecycle_is_open()``.
    """
    inner = _zip_bytes({"a.txt": b"hello"})
    outer = _zip_bytes({"inner.zip": inner})
    reader = archivey.open_archive(io.BytesIO(outer))

    def close_outer(_progress: SourceProgress) -> None:
        reader.close()

    with pytest.raises(ArchiveyUsageError, match="has been closed"):
        reader.open_nested("inner.zip", on_source_read=close_outer)
