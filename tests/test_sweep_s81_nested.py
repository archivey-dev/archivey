"""Bug-finding sweep S81 for nested archives and kept seek ranges (AREA = NEST).

Each test asserts the promised behaviour from the specs, docs, or invariants and
stays ``xfail(strict=True)`` until its bug is fixed. Recorded against main
commit ``8a7e7a96e457cebb71f3e7537878709930333d17`` (``8a7e7a9``).

Combined from four sweep runs of this area (PRs 2173-2176). Each test was run again
with ``--runxfail`` and fails for the reason its docstring gives.
"""

from __future__ import annotations

import contextlib
import gc
import io
import threading
import weakref
import zipfile
from types import SimpleNamespace

import pytest

import archivey
from archivey.config import ArchiveyConfig, FormatPolicy, SalvageLimits, SpoolLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import ArchiveyUsageError, UnsupportedFeatureError
from archivey.internal import base_reader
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


def test_s81_NEST_1_outer_close_during_open_nested_raises_usage_error() -> None:
    """S81-NEST-1: ``close()`` from an ``on_source_read`` callback during
    ``open_nested()`` makes the call raise ``ArchiveyUsageError`` (INV-9), whatever
    the interrupted read raised.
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


class _CallerStopped(Exception):
    """A caller's own error, raised from its callback."""


@pytest.mark.parametrize("raised", [_CallerStopped, KeyboardInterrupt])
def test_s81_NEST_1_a_callback_that_closes_then_raises_keeps_its_error(
    raised: type[BaseException],
) -> None:
    """S81-NEST-1: a callback that closes the outer reader and then raises gets its
    own error (or interrupt) back from ``open_nested()``, as from a plain reader's
    call: the closed-reader error is for a read that the close broke."""
    with archivey.open_archive(io.BytesIO(_nested_zip_bytes())) as outer:

        def close_and_raise(_progress: object) -> None:
            outer.close()
            raise raised("stop")

        with pytest.raises(raised) as info:
            outer.open_nested(
                "inner.zip", on_source_read=close_and_raise, source_read_step=0
            )
    notes = getattr(info.value, "__notes__", [])
    assert any("also failed" in note for note in notes), notes


def test_s81_NEST_1_outer_close_from_thread_during_open_nested_raises_usage_error() -> (
    None
):
    """S81-NEST-1: ``close()`` on another thread while ``open_nested()`` reads the
    inner archive makes the call raise ``ArchiveyUsageError`` (INV-9), not the
    member stream's closed-file ``ValueError``.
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


def test_s81_NEST_1_a_close_right_after_registration_forgets_the_inner_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S81-NEST-1: ``close()`` on another thread that tears the inner reader down as
    soon as ``open_nested()`` registers it still drops it from the outer reader's
    registry: the hook that forgets it is in place before the registration."""
    outer = archivey.open_archive(io.BytesIO(_nested_zip_bytes()))
    registered: list[object] = []
    closers: list[threading.Thread] = []

    class _ClosingSet(weakref.WeakSet):  # type: ignore[type-arg]
        def add(self, item: object) -> None:
            super().add(item)
            registered.append(item)
            closer = threading.Thread(target=outer.close)
            closers.append(closer)
            closer.start()

    real_ref = weakref.ref

    def ref_after_close(obj: object, *args: object) -> object:
        # Lets the close finish first wherever the hooks are set after the add.
        if registered and obj is registered[0] and closers:
            closers[0].join(timeout=10.0)
        return real_ref(obj, *args)

    monkeypatch.setattr(outer, "_nested_readers", _ClosingSet())
    monkeypatch.setattr(
        base_reader,
        "weakref",
        SimpleNamespace(ref=ref_after_close, WeakSet=weakref.WeakSet),
    )
    try:
        with contextlib.suppress(ArchiveyUsageError):
            outer.open_nested("inner.zip").close()
    finally:
        for closer in closers:
            closer.join(timeout=10.0)
        outer.close()
    assert registered, "open_nested did not register the inner reader"
    assert registered[0] not in set(outer._nested_readers)


def test_s81_NEST_2_closed_open_nested_reader_is_freed_without_gc() -> None:
    """S81-NEST-2: a nested reader is freed by reference counting, closed or
    dropped without ``close()``: no teardown hook keeps it in a cycle.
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
            # Dropped without close(): freed the same way.
            unclosed = outer.open_nested("inner.zip")
            alive = weakref.ref(unclosed)
            del unclosed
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
