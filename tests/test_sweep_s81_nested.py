"""Bug-finding sweep S81 for nested archives and kept seek ranges (AREA = NEST).

Each test asserts the promised behaviour from the specs, docs, or invariants and
stays ``xfail(strict=True)`` until its bug is fixed. Recorded against main
commit ``8a7e7a96e457cebb71f3e7537878709930333d17`` (``8a7e7a9``).

Combined from four sweep runs of this area (PRs 2173-2176). Each test was run again
with ``--runxfail`` and fails for the reason its docstring gives.
"""

from __future__ import annotations

import gc
import io
import threading
import weakref
import zipfile

import pytest

import archivey
from archivey.config import ArchiveyConfig, FormatPolicy, SalvageLimits, SpoolLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyUsageError, UnsupportedFeatureError
from archivey.types import ArchiveFormat, ContainerFormat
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
    ``src/archivey/internal/base_reader.py``.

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
    raises=ValueError,
    reason=(
        "S81-NEST-1: outer.close() from another thread during open_nested() raises "
        "raw ValueError instead of ArchiveyUsageError"
    ),
)
def test_s81_NEST_1_outer_close_from_thread_during_open_nested_raises_usage_error() -> (
    None
):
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
    ``src/archivey/internal/base_reader.py`` and ``KeptRangesStream._checkClosed`` in
    ``src/archivey/internal/streams/kept_ranges.py``. Suggested fix: in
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
            proceed.wait(timeout=10.0)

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
        assert entered.wait(timeout=10.0), "open_nested did not enter inner source read"
        outer.close()
    finally:
        proceed.set()
        thread.join(timeout=10.0)

    assert not thread.is_alive(), "open_nested thread hung after outer.close()"
    assert len(caught) == 1, f"expected one exception, got {caught!r}"
    if not isinstance(caught[0], ArchiveyUsageError):
        raise caught[0]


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

    Breaks: ``BaseArchiveReader._nested_readers`` (a ``WeakSet`` so dropped or
    closed inner readers are collected) and the no-cycle lifetime invariant in
    ``tests/test_kept_errors.py``.

    Bug location: ``BaseArchiveReader.open_nested`` in
    ``src/archivey/internal/base_reader.py`` and ``BaseArchiveReader._teardown`` in
    ``src/archivey/internal/base_reader.py``.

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


@pytest.mark.parametrize(
    ("salvage", "kwargs"),
    [
        pytest.param(
            False,
            {"streaming": True, "concurrent_operations": True},
            id="streaming-concurrent",
        ),
        pytest.param(False, {"format": ArchiveFormat.UNKNOWN}, id="format-unknown"),
        pytest.param(False, {"format": ArchiveFormat.DIRECTORY}, id="format-directory"),
        pytest.param(False, {"password": 0}, id="password-wrong-type"),
        pytest.param(True, {"streaming": True}, id="streaming-under-salvage"),
    ],
)
def test_s81_NEST_3_refused_open_nested_validates_args_before_opening_member(
    salvage: bool, kwargs: dict[str, object]
) -> None:
    """S81-NEST-3: ``open_nested()`` refuses its bad arguments before it opens the
    member: the outer password callback is not called (INV-14, DR-15b).
    """
    outer_bytes = build_zipcrypto_zip(b"pw", b"inner.zip", b"not a zip")
    provider_calls: list[object] = []

    def provider(request: object) -> str:
        provider_calls.append(request)
        return "pw"

    config = ArchiveyConfig(salvage=SalvageLimits()) if salvage else None
    with archivey.open_archive(
        io.BytesIO(outer_bytes), password=provider, config=config
    ) as outer:
        with pytest.raises(ArchiveyUsageError):
            outer.open_nested("inner.zip", **kwargs)  # type: ignore[call-overload]  # bad kwargs on purpose
        assert provider_calls == []


def test_s81_NEST_3_a_format_the_policy_turns_off_is_refused_before_opening() -> None:
    """S81-NEST-3: ``format=`` naming a format the call's ``config.formats`` turns
    off can never open, so ``open_nested()`` refuses it before it opens the member,
    with the same error ``open_archive()`` gives."""
    outer_bytes = build_zipcrypto_zip(b"pw", b"inner.zip", b"not a zip")
    provider_calls: list[object] = []

    def provider(request: object) -> str:
        provider_calls.append(request)
        return "pw"

    no_zip = ArchiveyConfig(formats=FormatPolicy(exclude={ContainerFormat.ZIP}))
    with archivey.open_archive(io.BytesIO(outer_bytes), password=provider) as outer:
        with pytest.raises(UnsupportedFeatureError, match="does not allow ZIP") as info:
            outer.open_nested("inner.zip", format=ArchiveFormat.ZIP, config=no_zip)
        assert provider_calls == []
    assert info.value.archive_name == "inner.zip"


def _seven_zip(name: str, data: bytes) -> bytes:
    py7zr = pytest.importorskip("py7zr")
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w") as archive:
        archive.writestr(data, name)
    return buf.getvalue()


@pytest.mark.parametrize("outer_kind", ["zip-bzip2", "7z"])
def test_s81_NEST_4_open_nested_rewind_diagnostic_names_max_seek_bytes(
    outer_kind: str,
) -> None:
    """S81-NEST-4: when the ``max_seek_bytes`` allowance ran out, the rewind
    report from a reader ``open_nested()`` made names ``max_seek_bytes``
    (public-open-nested design D2). In a ZIP the
    member stream decodes and reports; in a 7z the solid folder's stream under it
    does.
    """
    inner_zip = _make_zip(
        {"a.bin": b"A" * 1_100_000, "b.bin": b"B" * 1_100_000},
        compression=zipfile.ZIP_STORED,
    )
    outer_zip = (
        _make_zip({"inner.zip": inner_zip}, compression=zipfile.ZIP_BZIP2)
        if outer_kind == "zip-bzip2"
        else _seven_zip("inner.zip", inner_zip)
    )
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


def test_s81_NEST_4_a_reader_a_rewind_callback_uses_reports_its_own_allowance() -> None:
    """S81-NEST-4: a reader that an ``on_diagnostic`` callback uses while a nested
    reader's allowance has run out reports its own rewind: without the
    ``max_seek_bytes`` sentence when its own allowance did not run out."""
    inner_zip = _make_zip(
        {"a.bin": b"A" * 1_100_000, "b.bin": b"B" * 1_100_000},
        compression=zipfile.ZIP_STORED,
    )
    outer_zip = _make_zip({"inner.zip": inner_zip}, compression=zipfile.ZIP_BZIP2)
    other_zip = _make_zip({"c.bin": b"C" * 1_100_000}, compression=zipfile.ZIP_BZIP2)
    other_rewinds: list[str] = []
    outer_rewinds: list[str] = []

    def use_another_reader(diagnostic: archivey.Diagnostic) -> None:
        if diagnostic.code is not DiagnosticCode.STREAM_REWIND_REDECOMPRESSES:
            return
        outer_rewinds.append(diagnostic.message)
        if other_rewinds:
            return

        def keep(other: archivey.Diagnostic) -> None:
            if other.code is DiagnosticCode.STREAM_REWIND_REDECOMPRESSES:
                other_rewinds.append(other.message)

        other_cfg = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=0))
        with (
            archivey.open_archive(
                io.BytesIO(other_zip),
                config=other_cfg,
                on_diagnostic=keep,
                seekable_members=True,
            ) as other,
            other.open("c.bin") as stream,
        ):
            stream.read()
            stream.seek(0)

    cfg = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=100))
    with (
        archivey.open_archive(
            io.BytesIO(outer_zip), config=cfg, on_diagnostic=use_another_reader
        ) as outer,
        outer.open_nested("inner.zip") as inner,
    ):
        assert inner.read("b.bin") == b"B" * 1_100_000
        assert inner.read("a.bin") == b"A" * 1_100_000

    assert any("max_seek_bytes" in message for message in outer_rewinds)
    assert other_rewinds, "the other reader reported no rewind"
    assert not any("max_seek_bytes" in message for message in other_rewinds)


def test_s81_NEST_4_a_reader_a_source_read_uses_reports_its_own_allowance() -> None:
    """S81-NEST-4: a reader that the outer archive's own file object uses in its
    ``read()``, after the outer reader's allowance ran out, reports its own rewind:
    without the ``max_seek_bytes`` sentence when its own allowance did not run out."""
    inner_zip = _make_zip(
        {"a.bin": b"A" * 1_100_000, "b.bin": b"B" * 1_100_000},
        compression=zipfile.ZIP_STORED,
    )
    outer_zip = _make_zip({"inner.zip": inner_zip}, compression=zipfile.ZIP_BZIP2)
    other_zip = _make_zip({"c.bin": b"C" * 1_100_000}, compression=zipfile.ZIP_BZIP2)
    other_rewinds: list[str] = []
    outer_rewinds: list[str] = []

    def keep(other: archivey.Diagnostic) -> None:
        if other.code is DiagnosticCode.STREAM_REWIND_REDECOMPRESSES:
            other_rewinds.append(other.message)

    class _Source(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            if outer_rewinds and not other_rewinds:
                other_cfg = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=0))
                with (
                    archivey.open_archive(
                        io.BytesIO(other_zip),
                        config=other_cfg,
                        on_diagnostic=keep,
                        seekable_members=True,
                    ) as other,
                    other.open("c.bin") as stream,
                ):
                    stream.read()
                    stream.seek(0)
            return super().read(size)

    def note(diagnostic: archivey.Diagnostic) -> None:
        if diagnostic.code is DiagnosticCode.STREAM_REWIND_REDECOMPRESSES:
            outer_rewinds.append(diagnostic.message)

    cfg = ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=100))
    with (
        archivey.open_archive(
            _Source(outer_zip), config=cfg, on_diagnostic=note
        ) as outer,
        outer.open_nested("inner.zip") as inner,
    ):
        assert inner.read("b.bin") == b"B" * 1_100_000
        assert inner.read("a.bin") == b"A" * 1_100_000

    assert any("max_seek_bytes" in message for message in outer_rewinds)
    assert other_rewinds, "the other reader reported no rewind"
    assert not any("max_seek_bytes" in message for message in other_rewinds)
