"""Bug-finding sweep S81 for nested archives and kept seek ranges (AREA = NEST).

Each test asserts the promised behaviour from the specs, docs, or invariants and
stays ``xfail(strict=True)`` until its bug is fixed. Recorded against main
commit ``8a7e7a96e457cebb71f3e7537878709930333d17`` (``8a7e7a9``).
"""

from __future__ import annotations

import gc
import io
import weakref
import zipfile

import pytest

import archivey
from archivey.exceptions import ArchiveyUsageError
from tests.conftest import CPYTHON
from tests.zipcrypto import build_zipcrypto_zip


def _nested_zip_bytes() -> bytes:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", b"hello" * 2000)
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("inner.zip", inner.getvalue())
    return outer.getvalue()


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "S81-NEST-1: closing the outer reader during open_nested() raises raw "
        "ValueError instead of ArchiveyUsageError"
    ),
)
def test_s81_NEST_1_outer_close_during_open_nested_raises_usage_error() -> None:
    """🟡 important (CONFIRMED).

    When ``outer.close()`` runs while ``outer.open_nested()`` is in progress
    (from another thread or from an ``on_source_read`` callback), ``outer.close()``
    closes the outer member stream underneath ``open_archive(source, parent=self)``.
    ``KeptRangesStream._checkClosed()`` raises a plain
    ``ValueError("I/O operation on closed file.")`` and ``open_nested()`` lets
    that ``ValueError`` escape instead of raising ``ArchiveyUsageError``.

    Breaks: ``src/archivey/reader.py`` (``ArchiveReader.close``: "From then on
    every call on the reader raises ``ArchiveyUsageError``. A call already
    running, on another thread or the one whose callback ... called ``close()``,
    stops at its next check and raises it too"), ``docs/reading.md`` §"Several
    members at once", and ``dev-docs/invariants.md`` INV-9.

    Bug location: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py:5521-5540`` (base ``8a7e7a9``).

    Suggested fix: in ``open_nested()``'s ``except BaseException`` block, after
    closing ``source``, translate a closed-file ``ValueError`` to
    ``closed_reader_error(call)`` when ``not self._state.lifecycle_is_open()``.
    """
    outer_bytes = _nested_zip_bytes()
    with archivey.open_archive(io.BytesIO(outer_bytes)) as outer:
        closed_once = False

        def close_mid_open(_progress: object) -> None:
            nonlocal closed_once
            if not closed_once:
                closed_once = True
                outer.close()

        with pytest.raises(ArchiveyUsageError):
            outer.open_nested(
                "inner.zip",
                on_source_read=close_mid_open,
                source_read_step=0,
            )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S81-NEST-2: open_nested() attaches a self-referential _after_teardown "
        "lambda that pins the inner reader in a reference cycle"
    ),
)
def test_s81_NEST_2_closed_open_nested_reader_is_freed_without_gc() -> None:
    """🟡 important (CONFIRMED).

    ``BaseArchiveReader.open_nested()`` appends
    ``lambda: self._forget_nested_reader(reader)`` to ``reader._after_teardown``,
    and ``_teardown()`` never clears ``_after_teardown``. The closure captures a
    strong reference to ``reader``, creating a permanent reference cycle
    ``reader -> _after_teardown -> lambda -> reader``. Unlike a regular
    ``open_archive()`` reader, every ``open_nested()`` reader stays alive after
    ``close()`` until a cyclic GC runs (and an unclosed one dropped by a caller
    keeps its member stream, kept bytes, and temporary file until cyclic GC).

    Breaks: ``src/archivey/internal/base_reader.py:1252`` (``_nested_readers``
    is a ``WeakSet`` so dropped/closed inner readers are collected) and the
    no-cycle lifetime invariant in ``tests/test_kept_errors.py``.

    Bug location: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py:5556`` and ``BaseArchiveReader._teardown`` in
    ``src/archivey/internal/base_reader.py:1738-1739`` (base ``8a7e7a9``).

    Suggested fix: capture a ``weakref.ref(reader)`` in the teardown hook and
    clear ``self._after_teardown`` after running the hooks in ``_teardown()``.
    """
    if not CPYTHON:
        pytest.skip("only reference counting frees an object without the collector")

    outer_bytes = _nested_zip_bytes()
    gc.collect()
    gc.disable()
    try:
        with archivey.open_archive(io.BytesIO(outer_bytes)) as outer:
            with outer.open_nested("inner.zip") as inner:
                assert inner.read("a.txt") == b"hello" * 2000
            alive = weakref.ref(inner)
            del inner
            assert alive() is None
    finally:
        gc.enable()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S81-NEST-3: open_nested() opens the outer member before validating "
        "keyword arguments, invoking callbacks and decoding on a refused call"
    ),
)
def test_s81_NEST_3_refused_open_nested_validates_args_before_opening_member() -> None:
    """🟢 minor (CONFIRMED).

    ``BaseArchiveReader.open_nested()`` calls ``open_member()`` before calling
    ``open_archive()``, which is where keyword arguments such as
    ``streaming=True, concurrent_operations=True`` or an invalid ``format=`` are
    validated. A refused call therefore opens the outer member first — invoking
    the outer reader's password provider (and on a solid 7z archive, decoding
    the solid folder and emitting ``SOLID_OPEN_REDECOMPRESSES``) before raising
    ``ArchiveyUsageError``.

    Breaks: ``dev-docs/invariants.md`` INV-14 ("A refused call (overlap, misuse)
    fails before it changes state") and ``dev-docs/design-rules.md`` DR-15b
    ("Fail at open, but do no expensive work there").

    Bug location: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py:5518-5534`` (base ``8a7e7a9``).

    Suggested fix: run ``open_archive``'s cheap keyword validation before
    calling ``open_member()``.
    """
    outer_bytes = build_zipcrypto_zip(b"pw", b"inner.zip", b"not a zip")
    provider_calls: list[object] = []

    def provider(request: object) -> str:
        provider_calls.append(request)
        return "pw"

    with archivey.open_archive(io.BytesIO(outer_bytes), password=provider) as outer:
        with pytest.raises(ArchiveyUsageError):
            outer.open_nested(
                "inner.zip",
                streaming=True,
                concurrent_operations=True,
            )
        assert provider_calls == []
