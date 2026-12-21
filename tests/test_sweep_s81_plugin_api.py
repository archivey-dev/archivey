"""Bug-finding sweep S81 for the public plugin API and its adapters (AREA = PLUGIN).

Each test asserts the promised behaviour for a finding recorded at base commit
``e6a5b697aa36ac1c7ae6135eba4b447ea2c91cd6`` and stays ``xfail(strict=True)`` until
its fix lands. Every input is built in memory or in ``tmp_path``.
"""

from __future__ import annotations

import io
import os
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest

import archivey
from archivey.config import ArchiveyConfig, ProcessIsolation
from archivey.diagnostics import DiagnosticPolicy
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ReadError,
)
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Decompressor,
    ForwardStream,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    MemberSpan,
    ReaderContext,
    ReaderSource,
    SequentialFormatHandler,
    SequentialReader,
    register_codec,
    register_format,
)
from archivey.internal.format_adapter import registration_scope
from archivey.internal.streams.codecs.decoder_child import POOL
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    MemberType,
    PluginContainer,
    PluginStream,
    StreamFormat,
)


class _TrackedBytesIO(io.BytesIO):
    """In-memory stream that records whether ``close()`` was called explicitly."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.was_closed = False

    def close(self) -> None:
        self.was_closed = True
        super().close()


def _make_tar_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


_PROTOCOL_WRITER = """
import gc, io, os, stat, struct


def protocol_pipe():
    # The pipe the worker writes its replies to: the open writer on a pipe
    # descriptor other than 1 and 2.
    for obj in gc.get_objects():
        if isinstance(obj, io.BufferedWriter) and not obj.closed:
            fd = obj.fileno()
            if fd > 2 and stat.S_ISFIFO(os.fstat(fd).st_mode):
                return obj
    raise AssertionError("no protocol pipe")


# An OK reply header whose 4-byte state is not marshal data.
BAD_REPLY = struct.pack("<BqQ", 1, 4, 4) + b"\\xff\\xff\\xff\\xff"


class Decoder:
    def __init__(self):
        self.eof = False
        self.needs_input = True
        self.unused_data = b""

    def decompress(self, data, max_length=-1):
        HOOK()
        self.eof = True
        return b"ok"
"""


def _read_through_native_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hook: str
) -> bytes:
    """Read a stream through a package codec whose native decoder runs ``hook`` (the
    body of a function, in the decoder child) before it returns ``b"ok"``."""
    mod_name = f"_s81_plugin_1_{abs(hash(hook)):x}"
    body = "\n".join("    " + line for line in hook.splitlines())
    (tmp_path / f"{mod_name}.py").write_text(
        _PROTOCOL_WRITER + f"\n\ndef HOOK():\n{body}\n", encoding="utf-8"
    )
    old_pp = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH", str(tmp_path) + (os.pathsep + old_pp if old_pp else "")
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    class _Stream(PluginStream):
        BADFRAME = "s81badframe"

    class _Handler(CodecHandler):
        stream_format = _Stream.BADFRAME
        magic = (Magic(0, b"BADF"),)
        native = f"{mod_name}:Decoder"
        native_isolation = "known_crashes"

        def decompressor(self, call: CodecCall) -> Decompressor:
            return call.native()

    try:
        with registration_scope():
            register_codec(_Handler)
            cfg = ArchiveyConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS)
            with archivey.open_stream(
                io.BytesIO(b"BADF1234"), format=_Stream.BADFRAME, config=cfg
            ) as stream:
                return stream.read()
    finally:
        sys.modules.pop(mod_name, None)


@pytest.mark.skipif(sys.platform == "win32", reason="the hook finds the pipe by fstat")
def test_s81_PLUGIN_1_native_decoder_writing_to_stdout_leaves_replies_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package's native decoder runs in the decoder child, where the parent reads
    replies off a pipe. What the decoder prints, or writes to descriptor 1, must not
    land in a reply: the worker keeps its replies off descriptor 1."""
    POOL.close_idle()
    try:
        hook = "print('hello')\nos.write(1, BAD_REPLY)"
        assert _read_through_native_child(tmp_path, monkeypatch, hook) == b"ok"
    finally:
        POOL.close_idle()


@pytest.mark.skipif(sys.platform == "win32", reason="the hook finds the pipe by fstat")
@pytest.mark.parametrize(
    "reply",
    ["BAD_REPLY", "struct.pack('<BqQ', 1, 0, 2**62)"],
    ids=["state-not-marshal", "size-past-any-reply"],
)
def test_s81_PLUGIN_1_a_reply_the_parent_cannot_read_is_an_archivey_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    """A reply whose state is not ``marshal`` data (INV-3: nothing but an
    ``ArchiveyError`` escapes) raises ``ReadError``, and the child, whose pipe is
    out of step, is not given back to the pool."""
    POOL.close_idle()
    try:
        hook = f"pipe = protocol_pipe()\npipe.write({reply})\npipe.flush()"
        with pytest.raises(ReadError, match="cannot read"):
            _read_through_native_child(tmp_path, monkeypatch, hook)
        assert POOL.idle_count() == 0
    finally:
        POOL.close_idle()


def test_s81_PLUGIN_2_spanning_check_error_under_pedantic_extension_only(
    tmp_path: Path,
) -> None:
    """🟡 important — CONFIRMED.

    What goes wrong: On an archive identified only by its extension (or a content
    probe) under ``DiagnosticPolicy.PEDANTIC``, raising the ``SpanningCheckError``
    returned by ``ReaderContext.spanning_check().failed()`` causes
    ``_emit_unconfirmed_failure`` to re-instantiate ``type(exc)`` with
    ``source_format=`` and without ``covers=``, crashing with a raw ``TypeError``
    instead of raising ``CorruptionError``.

    Breaks: ``dev-docs/invariants.md`` §Wrong answers (INV-3) and
    ``src/archivey/internal/format_provenance.py:248-251`` (under PEDANTIC,
    ``escalate_as`` keeps the typed ``CorruptionError``).

    Where: ``src/archivey/internal/format_provenance.py:265-274``
    (``_emit_unconfirmed_failure``).

    Suggested fix: Escalate ``SpanningCheckError`` (and other ``CorruptionError``
    subclasses whose ``__init__`` does not accept ``ArchiveyError`` kwargs) as
    ``CorruptionError`` or re-raise the already-stamped ``exc`` directly.
    """

    class _Container(PluginContainer):
        SPAN = "s81_span_pedantic"

    class _Reader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            check = self._context.spanning_check("payload")
            member = ArchiveMember(type=MemberType.FILE, name="a.txt", size=3)
            check.cover(member)
            yield MemberSpan(member, data_length=3)
            raise check.failed("payload checksum mismatch")

    class _Handler(SequentialFormatHandler):
        format = ArchiveFormat(_Container.SPAN, StreamFormat.UNCOMPRESSED)
        extensions = (".s81sp",)
        magic = (Magic(0, b"NEVERMATCH"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return _Reader(context)

    archive_path = tmp_path / "sample.s81sp"
    archive_path.write_bytes(b"abc")

    with registration_scope():
        register_format(_Handler)
        cfg = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.PEDANTIC)
        with (
            pytest.raises(CorruptionError),
            archivey.open_archive(archive_path, config=cfg) as reader,
        ):
            reader.members()


class _PluginCorruption(CorruptionError):
    """A plugin's own error type, with the inherited constructor."""


def test_s81_PLUGIN_2_a_plugins_own_error_keeps_its_type_under_pedantic(
    tmp_path: Path,
) -> None:
    """A plugin's own ``CorruptionError`` subclass, raised from a listing identified
    only by its extension, reaches the caller as itself under
    ``DiagnosticPolicy.PEDANTIC``, as it does by default."""

    class _Container(PluginContainer):
        OWN = "s81_own_pedantic"

    class _Reader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            yield MemberSpan(
                ArchiveMember(type=MemberType.FILE, name="a.txt", size=3),
                data_length=3,
            )
            raise _PluginCorruption("the plugin's own check failed")

    class _Handler(SequentialFormatHandler):
        format = ArchiveFormat(_Container.OWN, StreamFormat.UNCOMPRESSED)
        extensions = (".s81own",)
        magic = (Magic(0, b"NEVERMATCH"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return _Reader(context)

    archive_path = tmp_path / "sample.s81own"
    archive_path.write_bytes(b"abc")

    with registration_scope():
        register_format(_Handler)
        for policy in (DiagnosticPolicy(), DiagnosticPolicy.PEDANTIC):
            cfg = ArchiveyConfig(diagnostic_policy=policy)
            with (
                pytest.raises(_PluginCorruption),
                archivey.open_archive(archive_path, config=cfg) as reader,
            ):
                reader.members()


def test_s81_PLUGIN_3_indexed_open_nested_reopen_closes_passed_stream() -> None:
    """🟡 important — CONFIRMED.

    What goes wrong: When an ``IndexedReader.open_member()`` passes a stream (such as
    a ``DecompressorStream`` or ``ReaderSource.view``, as built-in ``PkgReader`` does
    at ``pkg_reader.py:333-336``) to ``ReaderContext.open_nested()``,
    ``_reopen_nested`` calls ``data.close()`` on the parked-walk reuse branch
    (line 1240) but never closes ``data`` on the fresh-walk branch (lines 1232-1237),
    leaving the stream open even after ``reader.close()``.

    Breaks: ``openspec/specs/format-plugins/spec.md`` §An indexed reader reads an
    archive stored inside its archive and ``CONTRIBUTING.md`` §Testing standards
    (no leaked OS resources / owning streams).

    Where: ``src/archivey/internal/format_adapter.py:1232-1240``
    (``_PluginAdapter._reopen_nested``) and ``:1314-1316``
    (``_PluginAdapter._nested_spans``).

    Suggested fix: Close ``data`` in ``_nested_spans``'s ``finally`` block when
    ``_reopen_nested`` owns it (or wrap ``data`` in a closing owner on the fresh-walk
    branch to match line 1240).
    """
    tar_bytes = _make_tar_bytes({"a.txt": b"hello", "b.txt": b"world"})
    reopen_streams: list[_TrackedBytesIO] = []

    class _Container(PluginContainer):
        NEST = "s81_nest_reopen_leak"

    class _Reader(IndexedReader[None]):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            self._source = source
            self._context = context

        def iter_members(self) -> Iterator[MemberRecord[None]]:
            with _TrackedBytesIO(tar_bytes) as listing_stream:
                for span in self._context.open_nested(
                    listing_stream, ArchiveFormat.TAR
                ):
                    yield MemberRecord(span.member, None)

        def open_member(self, member: ArchiveMember, locator: None) -> MemberData:
            stream = _TrackedBytesIO(tar_bytes)
            reopen_streams.append(stream)
            span = next(iter(self._context.open_nested(stream, ArchiveFormat.TAR)))
            assert span.data is not None
            return MemberData(span.data)

    class _Handler(IndexedFormatHandler):
        format = ArchiveFormat(_Container.NEST, StreamFormat.UNCOMPRESSED)
        magic = (Magic(0, b"NSTL"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> _Reader:
            return _Reader(source, context)

    with registration_scope():
        register_format(_Handler)
        with archivey.open_archive(
            io.BytesIO(b"NSTL"), format=_Handler.format
        ) as reader:
            assert reader.read("a.txt") == b"hello"
            assert reader.read("b.txt") == b"world"
        assert len(reopen_streams) == 2
        assert all(s.was_closed for s in reopen_streams)


def test_s81_PLUGIN_4_sequential_close_without_listing_closes_first_span_data() -> None:
    """🟡 important — CONFIRMED.

    What goes wrong: ``SequentialReaderAdapter._open_reader`` takes the first step of
    ``walk()`` at open and stores ``(walk, first)`` in ``self._open_walk``. If the
    archive is closed without ever calling ``members()`` or ``stream_members()``,
    ``_close_archive`` closes ``walk`` (the generator) but never closes
    ``first.data``, leaking the stream handle until garbage collection.

    Breaks: ``src/archivey/formats.py:448-450`` (``MemberSpan.data``: archivey owns
    and closes the yielded stream) and ``src/archivey/internal/format_adapter.py:3418``
    (archivey owns decoded data once yielded).

    Where: ``src/archivey/internal/format_adapter.py:4234-4242``
    (``SequentialReaderAdapter._close_archive``).

    Suggested fix: In ``SequentialReaderAdapter._close_archive``, if ``first`` in
    ``self._open_walk`` is a ``MemberSpan`` with ``first.data is not None``, close
    ``first.data`` before or alongside closing the walk generator.
    """
    yielded_streams: list[_TrackedBytesIO] = []

    class _Container(PluginContainer):
        SEQ = "s81_seq_first_leak"

    class _Reader(SequentialReader):
        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.read_exact(4)
            data = _TrackedBytesIO(b"abc")
            yielded_streams.append(data)
            yield MemberSpan(
                ArchiveMember(type=MemberType.FILE, name="a.txt", size=3),
                data=data,
            )

    class _Handler(SequentialFormatHandler):
        format = ArchiveFormat(_Container.SEQ, StreamFormat.UNCOMPRESSED)
        magic = (Magic(0, b"SQLK"),)

        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            return _Reader()

    with registration_scope():
        register_format(_Handler)
        with archivey.open_archive(io.BytesIO(b"SQLK"), format=_Handler.format):
            pass
        assert len(yielded_streams) == 1
        assert yielded_streams[0].was_closed


def test_s81_PLUGIN_5_yielding_same_member_object_twice_is_refused() -> None:
    """🟡 important — CONFIRMED.

    What goes wrong: When a plugin's ``iter_members()`` (or ``walk()``) yields the
    exact same ``ArchiveMember`` instance twice, archivey does not refuse it as a
    plugin bug. Instead, the second registration silently overwrites ``_member_id``
    and ``_raw`` on the shared object, ``_end_walk`` marks ``is_current=False`` on
    both list entries (leaving zero current members for that name), and
    ``reader.read(members[0])`` silently returns the second member's bytes.

    Breaks: ``dev-docs/design-rules.md`` DR-1 (a wrong answer is the worst failure)
    and ``src/archivey/formats.py:2106`` (``iter_members`` yields every member once).

    Where: ``src/archivey/internal/format_adapter.py:1760-1784``
    (``IndexedReaderAdapter._walk_records``) and ``:3533-3617``
    (``SequentialReaderAdapter._take_span_checked``).

    Suggested fix: Reject any ``ArchiveMember`` whose ``_member_id is not None`` or
    ``_archive_id is not None`` with ``_plugin_bug(ArchiveyUsageError(...))`` (or
    ``ValueError``) before mutating it in ``_walk_records`` and
    ``_take_span_checked``.
    """

    class _Container(PluginContainer):
        DUP = "s81_dup_member_obj"

    class _Reader(IndexedReader[bytes]):
        def iter_members(self) -> Iterator[MemberRecord[bytes]]:
            shared = ArchiveMember(type=MemberType.FILE, name="a.txt", size=3)
            yield MemberRecord(shared, b"AAA")
            yield MemberRecord(shared, b"BBB")

        def open_member(self, member: ArchiveMember, locator: bytes) -> MemberData:
            return MemberData(io.BytesIO(locator))

    class _Handler(IndexedFormatHandler):
        format = ArchiveFormat(_Container.DUP, StreamFormat.UNCOMPRESSED)
        magic = (Magic(0, b"DUPO"),)

        def open(self, source: ReaderSource, context: ReaderContext) -> _Reader:
            return _Reader()

    with registration_scope():
        register_format(_Handler)
        with archivey.open_archive(
            io.BytesIO(b"DUPO"), format=_Handler.format
        ) as reader:
            try:
                members = reader.members()
            except (ArchiveyUsageError, ValueError):
                return
            summary = [(m.name, m.is_current, m._member_id) for m in members]
            raise AssertionError(
                "expected ArchiveyUsageError or ValueError when yielding the same "
                f"ArchiveMember object twice; got {summary!r}"
            )
