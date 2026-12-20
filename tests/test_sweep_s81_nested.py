"""Bug-finding sweep S81 for nested archives and kept seek ranges (AREA = NEST).

Each test asserts the promised behaviour from the specs or public docs and stays
``@pytest.mark.xfail(strict=True, ...)`` until its fix lands. Base commit on
``main``: ``8a7e7a96e457cebb71f3e7537878709930333d17``.
"""

from __future__ import annotations

import io
import threading
import zipfile

import pytest

import archivey
from archivey.config import ArchiveyConfig, SpoolLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyUsageError


def _make_zip(
    entries: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "S81-NEST-1: outer.close() during open_nested() raises raw ValueError "
        "instead of ArchiveyUsageError"
    ),
)
def test_s81_NEST_1_outer_close_during_open_nested_raises_usage_error() -> None:
    """CONFIRMED. Severity: important (🟡).

    When ``outer.close()`` runs on another thread while ``outer.open_nested()`` is
    still reading the inner archive (in format detection or backend open),
    ``outer.close()`` closes the underlying member stream and
    ``KeptRangesStream._checkClosed`` raises a bare ``ValueError("I/O operation on
    closed file.")``. ``BaseArchiveReader.open_nested`` re-raises that ``ValueError``
    instead of translating it to ``ArchiveyUsageError`` as it does when
    ``open_archive()`` completes after ``outer.close()``.

    Breaks: ``src/archivey/reader.py`` (``ForwardArchiveReader.close`` docstring),
    ``docs/reading.md`` ("Several members at once"), and ``dev-docs/invariants.md``
    (INV-9). Lives at: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py:5535-5540`` and
    ``KeptRangesStream._checkClosed`` in
    ``src/archivey/internal/streams/kept_ranges.py:229-232``. Suggested fix: in
    ``open_nested``'s ``except BaseException:`` block, if
    ``not self._state.lifecycle_is_open()`` and ``is_closed_file_error(exc)``, raise
    ``closed_reader_error(call)`` after closing ``source``.
    """
    inner_zip = _make_zip(
        {f"f{i}.txt": bytes(range(256)) * 500 for i in range(5)},
        compression=zipfile.ZIP_STORED,
    )
    outer_zip = _make_zip({"inner.zip": inner_zip}, compression=zipfile.ZIP_DEFLATED)

    entered = threading.Event()
    proceed = threading.Event()
    outer = archivey.open_archive(io.BytesIO(outer_zip))
    outer.members()

    def on_src_read(progress: object) -> None:
        if getattr(progress, "nest_level", None) == 1:
            entered.set()
            proceed.wait(timeout=2.0)

    caught: list[BaseException] = []

    def worker() -> None:
        try:
            outer.open_nested(
                "inner.zip",
                on_source_read=on_src_read,
                source_read_step=0,
            )
        except BaseException as exc:  # noqa: BLE001
            caught.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert entered.wait(timeout=2.0), "open_nested did not enter inner source read"
        outer.close()
    finally:
        proceed.set()
        thread.join(timeout=2.0)

    assert not thread.is_alive(), "open_nested thread hung after outer.close()"
    assert len(caught) == 1, f"expected one exception, got {caught!r}"
    if not isinstance(caught[0], ArchiveyUsageError):
        raise caught[0]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S81-NEST-2: STREAM_REWIND_REDECOMPRESSES on open_nested does not name "
        "max_seek_bytes when room ran out"
    ),
)
def test_s81_NEST_2_open_nested_rewind_diagnostic_names_max_seek_bytes() -> None:
    """CONFIRMED. Severity: minor (🟢).

    When ``open_nested()`` reads a compressed outer member (bzip2, over 1 MiB) with
    ``SpoolLimits(max_seek_bytes=100)`` and a backward seek re-decompresses the
    member because the allowance ran out, the outer reader's
    ``STREAM_REWIND_REDECOMPRESSES`` diagnostic omits ``max_seek_bytes`` from its
    message. ``open_nested()`` places ``KeptRangesStream.for_nested`` above
    ``ArchiveStreamImpl`` (with ``hold_kept=False``), so
    ``ArchiveStreamImpl._maybe_warn_rewind`` checks ``room_short`` on the raw
    decoder instead of on ``KeptRangesStream``.

    Breaks: ``openspec/changes/archive/2026-12-20-public-open-nested/design.md``
    (§D2 Reporting) and ``openspec/specs/archive-reading/spec.md`` (Capability gate
    matrix; "A member opens as an archive in its reader's nest").
    Lives at: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py:5502-5520``.
    Suggested fix: propagate ``room_short`` from ``KeptRangesStream.for_nested`` to
    the member stream's rewind reporter (or wrap ``KeptRangesStream`` inside
    ``ArchiveStreamImpl`` when the member stream is seekable).
    """
    inner_zip = _make_zip(
        {"a.bin": b"A" * 1_100_000, "b.bin": b"B" * 1_100_000},
        compression=zipfile.ZIP_STORED,
    )
    outer_zip = _make_zip({"inner.zip": inner_zip}, compression=zipfile.ZIP_BZIP2)
    cfg = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=100))

    with archivey.open_archive(io.BytesIO(outer_zip), config=cfg) as outer:
        with outer.open_nested("inner.zip") as inner:
            assert inner.read("b.bin") == b"B" * 1_100_000
            assert inner.read("a.bin") == b"A" * 1_100_000
        rewinds = [
            d
            for d in outer.diagnostics.retained
            if d.code is DiagnosticCode.STREAM_REWIND_REDECOMPRESSES
        ]

    assert rewinds, "expected STREAM_REWIND_REDECOMPRESSES diagnostic"
    assert any("max_seek_bytes" in d.message for d in rewinds), (
        f"expected 'max_seek_bytes' in rewind diagnostic, got: "
        f"{[d.message for d in rewinds]!r}"
    )
