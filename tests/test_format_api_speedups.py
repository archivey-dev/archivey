"""``ReaderContext.speedup`` and ``CodecCall.speedup``: a plugin asks for one of
archivey-speedups' kernels by name. It gets the kernel when it can run, and ``None``
when it can't, so the plugin falls back to its own Python decoder. archivey gives back
the decoder child of every kernel object it handed out when the stream or the reader
closes."""

from __future__ import annotations

import dataclasses
import io
import pickle
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, get_args, get_type_hints

import pytest

from archivey import (
    ArchiveyConfig,
    ArchiveyError,
    CorruptionError,
    FormatPolicy,
    MemberType,
    TruncatedError,
    open_archive,
    open_stream,
)
from archivey.exceptions import PluginError
from archivey.formats import (
    CodecCall,
    ReaderContext,
    ReaderSource,
    register_codec,
    register_format,
)
from archivey.internal import kernels
from archivey.internal.format_adapter import registration_scope
from archivey.internal.kernels._select import MIN_REVISIONS
from archivey.internal.streams.codecs import deps
from archivey.speedups import SpeedupName
from tests.conftest import importorskip, requires
from tests.test_codec_api import TOY, ToyDecompressor, ToyHandler
from tests.test_format_api import ToyHandler as ToyaHandler, ToyReader, build_toya

_NAMES: tuple[SpeedupName, ...] = get_args(SpeedupName)
_OFF = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"archivey-speedups"}))


class _AskingReader(ToyReader):
    """A TOYA reader that asks for each kernel at open."""

    asked: ClassVar[dict[str, object]] = {}

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        super().__init__(source, context)
        _AskingReader.asked = {name: context.speedup(name) for name in _NAMES}


class _AskingToyaHandler(ToyaHandler):
    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return _AskingReader(source, context)


class _AskingToyHandler(ToyHandler):
    asked: ClassVar[dict[str, object]] = {}

    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        _AskingToyHandler.asked = {name: call.speedup(name) for name in _NAMES}
        return super().decompressor(call)


def _toya(tmp_path: Path) -> Path:
    path = tmp_path / "a.toya"
    path.write_bytes(build_toya([("a.txt", MemberType.FILE, b"alpha\n")]))
    return path


def _toy_stream() -> bytes:
    payload = b"hello"
    return (
        b"TOY1"
        + bytes([len(payload)])
        + payload
        + b"\x00"
        + zlib.crc32(payload).to_bytes(4, "big")
    )


def _installed(name: SpeedupName) -> bool:
    """Whether the installed archivey-speedups has the ``name`` kernel at a revision this
    archivey uses. The released package can be older than that."""
    package = deps.archivey_speedups.load()
    return package is not None and package.KERNELS.get(name, 0) >= MIN_REVISIONS[name]


@pytest.fixture
def plugins() -> Iterator[None]:
    with registration_scope():
        register_codec(_AskingToyHandler)
        register_format(_AskingToyaHandler)
        yield


@pytest.mark.parametrize("config", [None, _OFF], ids=["default", "speedups-off"])
def test_a_reader_gets_a_kernel_only_when_it_can_run(
    plugins: None, tmp_path: Path, config: ArchiveyConfig | None
) -> None:
    with open_archive(_toya(tmp_path), config=config) as archive:
        archive.members()
    for name, got in _AskingReader.asked.items():
        assert (got is not None) is (config is None and _installed(name)), name
        assert got is None or callable(got)


@pytest.mark.parametrize("config", [None, _OFF], ids=["default", "speedups-off"])
def test_a_codec_gets_a_kernel_only_when_it_can_run(
    plugins: None, config: ArchiveyConfig | None
) -> None:
    with open_stream(io.BytesIO(_toy_stream()), format=TOY, config=config) as stream:
        assert stream.read() == b"hello"
    for name, got in _AskingToyHandler.asked.items():
        assert (got is not None) is (config is None and _installed(name)), name


def test_an_unknown_kernel_name_is_a_usage_error() -> None:
    call = CodecCall()
    with pytest.raises(PluginError, match="'bcj2'"):
        # A name that is not a kernel, on purpose.
        call.speedup("bcj2")  # pyrefly: ignore[no-matching-overload]  # ty: ignore[no-matching-overload]


# --- giving back the decoder children ---------------------------------------------------


class _FakeChild:
    """A native object in a decoder child, as ``native_codec.ChildNative`` marks it."""

    holds_decoder_child = True
    made: ClassVar[list[_FakeChild]] = []

    def __init__(self, **_: Any) -> None:
        self.closed = 0
        _FakeChild.made.append(self)

    def close(self) -> None:
        self.closed += 1


def _hold_a_child(call: CodecCall) -> None:
    """Put a child on the lease ``call`` has, as ``CodecCall.native`` does."""
    kernels.speedups_of(call).lease.add(_FakeChild())


@pytest.fixture(autouse=True)
def _no_children_yet() -> None:
    _FakeChild.made = []


def test_the_kernel_types_are_public() -> None:
    import archivey.speedups as public

    for name in (
        "BlockDecompress",
        "Crc16",
        "SpeedupName",
        "LzwDecompressor",
        "LzwFactory",
        "LzxDecompressor",
        "LzxFactory",
    ):
        assert hasattr(public, name), name


# --- review round (Codex): ownership per decoder, setup failures, CRC, the record ---


class _Equal(ToyDecompressor):
    """A decoder wrapper with value equality: every one equals every other."""

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Equal)

    def __hash__(self) -> int:
        return 0


class _Unhashable(ToyDecompressor):
    __hash__ = None  # type: ignore[assignment]


class _EqualToyHandler(ToyHandler):
    made: ClassVar[type[ToyDecompressor]] = _Equal

    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        _hold_a_child(call)
        return type(self).made()


def test_two_equal_decoders_give_back_only_their_own_children() -> None:
    with registration_scope():
        register_codec(_EqualToyHandler)
        first = open_stream(io.BytesIO(_toy_stream()), format=TOY)
        second = open_stream(io.BytesIO(_toy_stream()), format=TOY)
        assert first.read() == second.read() == b"hello"
        first.close()
        assert [c.closed for c in _FakeChild.made] == [1, 0]
        second.close()
    assert [c.closed for c in _FakeChild.made] == [1, 1]


def test_an_unhashable_decoder_gives_back_its_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_EqualToyHandler, "made", _Unhashable)
    with registration_scope():
        register_codec(_EqualToyHandler)
        with open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream:
            assert stream.read() == b"hello"
    assert [c.closed for c in _FakeChild.made] == [1]


class _SetupError(Exception):
    pass


class _FailingToyHandler(ToyHandler):
    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        _hold_a_child(call)
        raise _SetupError("bad header")

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, _SetupError):
            return CorruptionError(str(exc))
        return None


def test_a_codec_whose_setup_fails_gives_back_its_children() -> None:
    with registration_scope():
        register_codec(_FailingToyHandler)
        with (
            pytest.raises(ArchiveyError) as raised,
            open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream,
        ):
            stream.read()
        # The traceback still holds the call; the children are back all the same.
        assert raised.value is not None
        assert _FakeChild.made
        assert all(c.closed == 1 for c in _FakeChild.made)


# ``CodecCall``'s documented fields.
_CALL_FIELDS = {
    "size",
    "properties",
    "limits",
    "probe_bound",
    "restart",
    "method_id",
    "method_flags",
}


def test_codec_call_stays_a_plain_record() -> None:
    call = CodecCall(size=5)
    assert pickle.loads(pickle.dumps(call)) == call
    # The documented fields only. archivey's state for ``speedup()`` is an init-only
    # argument, which ``dataclasses.replace`` still carries over.
    names = _CALL_FIELDS
    assert {f.name for f in dataclasses.fields(CodecCall)} == names
    assert set(dataclasses.asdict(call)) == names
    get_type_hints(CodecCall)


def test_a_stream_whose_setup_fails_closes_the_decoder_it_made() -> None:
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    class Source(io.BufferedReader):
        def seekable(self) -> bool:
            raise OSError("gone")

    closed: list[bool] = []

    class Decoder:
        def close(self) -> None:
            closed.append(True)

    with pytest.raises(OSError, match="gone"):
        DecompressorStream(
            Source(io.BytesIO(b"x")),
            make_decoder=lambda point, inner: Decoder(),  # type: ignore[arg-type,return-value]
        )
    assert closed == [True]


# A ``.Z`` stream of b"hello hello hello\n" (made with ncompress).
_DOT_Z = b"\x1f\x9d\x90h\xca\xb0a\xf3\x06D\xc0\x81\x05\x0f\x12T\x00"


class _LzwCodecDecompressor:
    """The adapter the plugin guide shows: an LZW speedup (or its Python twin) as a
    codec's decompressor, its ``flush()`` behind ``end_input()``."""

    def __init__(self, make: Any) -> None:
        self._lzw = make()
        self._ended = False

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if not self._ended:
            return self._lzw.decompress(data, max_length)
        out = self._lzw.flush(max_length)
        if not out and self._lzw.truncation is not None:
            raise EOFError(self._lzw.truncation)
        return out

    def end_input(self) -> None:
        self._ended = True

    @property
    def eof(self) -> bool:
        # A cut-short stream is not complete: the next call raises.
        return self._lzw.eof and self._lzw.truncation is None

    @property
    def needs_input(self) -> bool:
        return self._lzw.needs_input and not self._ended

    @property
    def unused_data(self) -> bytes:
        return self._lzw.unused_data


class _DotZHandler(ToyHandler):
    magic = ()  # archivey has ``.Z``'s own; the tests name the format
    checks_content = False

    def decompressor(self, call: CodecCall) -> _LzwCodecDecompressor:  # type: ignore[override]
        from archivey_legacy_formats import unix_compress_decoder as twin

        return _LzwCodecDecompressor(call.speedup("lzw") or twin.Decompressor)


@requires("archivey_legacy_formats")
def test_the_guides_lzw_adapter_reads_a_whole_stream() -> None:
    with registration_scope():
        register_codec(_DotZHandler)
        with open_stream(io.BytesIO(_DOT_Z), format=TOY) as stream:
            assert stream.read() == b"hello hello hello\n"


# --- review round 3 ---


class _CopyingToyHandler(ToyHandler):
    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        inner = dataclasses.replace(call, properties=call.properties)
        _hold_a_child(inner)
        return super().decompressor(call)


def test_a_copied_call_keeps_the_callers_lease() -> None:
    with registration_scope():
        register_codec(_CopyingToyHandler)
        with open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream:
            assert stream.read() == b"hello"
    assert [c.closed for c in _FakeChild.made] == [1]


class _ChildHolding(ToyDecompressor):
    holds_decoder_child = True
    closed = 0

    def close(self) -> None:
        type(self).closed += 1


class _ChildHoldingToyHandler(ToyHandler):
    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        return _ChildHolding()


def test_a_decompressor_holding_a_child_is_still_closed() -> None:
    _ChildHolding.closed = 0
    with registration_scope():
        register_codec(_ChildHoldingToyHandler)
        with open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream:
            assert stream.read() == b"hello"
    assert _ChildHolding.closed == 1


def test_the_codec_wrapper_copies_without_recursing() -> None:
    import copy

    from archivey.internal.codec_adapter import LeasedDecompressor
    from archivey.internal.kernels import KernelLease

    wrapper = LeasedDecompressor(ToyDecompressor(), KernelLease())  # type: ignore[arg-type]
    copied = copy.copy(wrapper)
    assert copied.eof is False
    # The copy is a wrapper of the same decompressor, not one holding its state.
    assert copied._plugin is wrapper._plugin
    assert copied._lease is wrapper._lease


# --- review round 5 ---


def test_a_failed_setup_closes_its_source_when_the_decoder_close_fails() -> None:
    from archivey.internal.streams.decompressor_stream import DecompressorStream

    closed: list[str] = []

    class Source(io.BufferedReader):
        def seekable(self) -> bool:
            raise OSError("gone")

        def close(self) -> None:
            closed.append("source")
            super().close()

    class Decoder:
        def close(self) -> None:
            closed.append("decoder")
            raise RuntimeError("decoder close failed")

    source = Source(io.BytesIO(b"x"))  # held, so no finalizer closes it instead
    with pytest.raises(OSError, match="gone"):
        DecompressorStream(
            source,
            make_decoder=lambda point, inner: Decoder(),  # type: ignore[arg-type,return-value]
            owns_inner=True,
        )
    assert closed == ["decoder", "source"]


@requires("archivey_legacy_formats")
@pytest.mark.parametrize("cut", [2, len(_DOT_Z) - 1], ids=["header", "last-code"])
def test_the_guides_lzw_adapter_reports_a_truncated_stream(cut: int) -> None:
    with registration_scope():
        register_codec(_DotZHandler)
        with (
            open_stream(io.BytesIO(_DOT_Z[:cut]), format=TOY) as stream,
            pytest.raises(TruncatedError),
        ):
            stream.read()


@requires("archivey_legacy_formats")
def test_the_guides_lzw_adapter_keeps_the_output_before_a_truncation() -> None:
    with registration_scope():
        register_codec(_DotZHandler)
        with open_stream(io.BytesIO(_DOT_Z[:-1]), format=TOY) as stream:
            assert stream.read(17) == b"hello hello hello"
            with pytest.raises(TruncatedError):
                stream.read()


class _CapturingToyHandler(ToyHandler):
    calls: ClassVar[list[CodecCall]] = []

    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        type(self).calls.append(call)
        return super().decompressor(call)


def test_a_real_call_converts_to_json() -> None:
    import json

    _CapturingToyHandler.calls = []
    with registration_scope():
        register_codec(_CapturingToyHandler)
        with open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream:
            assert stream.read() == b"hello"
    (call,) = _CapturingToyHandler.calls[-1:]
    as_dict = dataclasses.asdict(call)
    assert set(as_dict) == _CALL_FIELDS
    json.dumps(as_dict)


# --- review round (Fable, cold): real speedup objects, the reader's lease ------------

_HALF = 8  # bytes of _DOT_Z decoded before the stream or reader closes


def _after_close(decoder: Any) -> None:
    """A real object closed by archivey: closing does nothing, so it decodes the rest."""
    assert decoder.decompress(_DOT_Z[_HALF:]) + decoder.flush() == b"o hello hello\n"


class _RealLzwReader(ToyReader):
    made: ClassVar[list[Any]] = []

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        super().__init__(source, context)
        make = context.speedup("lzw")
        assert make is not None
        decoder = make()
        assert decoder.decompress(_DOT_Z[:_HALF]) == b"hell"
        _RealLzwReader.made.append(decoder)


class _RealLzwToyaHandler(ToyaHandler):
    def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
        return _RealLzwReader(source, context)


class _RealLzwToyHandler(ToyHandler):
    made: ClassVar[list[Any]] = []

    def decompressor(self, call: CodecCall) -> ToyDecompressor:
        make = call.speedup("lzw")
        assert make is not None
        decoder = make()
        assert decoder.decompress(_DOT_Z[:_HALF]) == b"hell"
        _RealLzwToyHandler.made.append(decoder)
        return super().decompressor(call)


def test_a_readers_real_speedup_is_closed_with_the_reader(tmp_path: Path) -> None:
    importorskip("archivey_speedups")
    _RealLzwReader.made = []
    with registration_scope():
        register_format(_RealLzwToyaHandler)
        with open_archive(_toya(tmp_path)) as archive:
            archive.members()
    (decoder,) = _RealLzwReader.made
    _after_close(decoder)


def test_a_codecs_real_speedup_is_closed_with_the_stream() -> None:
    importorskip("archivey_speedups")
    _RealLzwToyHandler.made = []
    with registration_scope():
        register_codec(_RealLzwToyHandler)
        with open_stream(io.BytesIO(_toy_stream()), format=TOY) as stream:
            assert stream.read() == b"hello"
    (decoder,) = _RealLzwToyHandler.made
    _after_close(decoder)


def test_the_guides_lzw_adapter_decodes_as_the_twin_does_with_a_real_speedup() -> None:
    importorskip("archivey_speedups")

    class Handler(_DotZHandler):
        def decompressor(self, call: CodecCall) -> _LzwCodecDecompressor:  # type: ignore[override]
            make = call.speedup("lzw")
            assert make is not None
            return _LzwCodecDecompressor(make)

    with registration_scope():
        register_codec(Handler)
        with open_stream(io.BytesIO(_DOT_Z), format=TOY) as stream:
            assert stream.read() == b"hello hello hello\n"
        with (
            open_stream(io.BytesIO(_DOT_Z[:-1]), format=TOY) as stream,
            pytest.raises(TruncatedError),
        ):
            stream.read()


def test_first_native_objects_made_at_once_are_all_given_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import types
    import weakref

    # The lease makes its set of tracked objects at the first object. Two threads that
    # make their first objects at once both see no set yet unless that step is locked;
    # the barrier holds each in the set's constructor until the other arrives, so an
    # unlocked lease makes two sets and forgets what the lost one tracked. On a locked
    # lease only one thread makes the set, so the barrier always waits out its timeout
    # and the test takes about a second: that wait is expected, and a shorter timeout
    # makes the unlocked run less sure to fail.
    barrier = threading.Barrier(2, timeout=1)

    class Racing(weakref.WeakSet[Any]):
        def __init__(self) -> None:
            super().__init__()
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass

    monkeypatch.setattr(kernels, "weakref", types.SimpleNamespace(WeakSet=Racing))
    lease = kernels.KernelLease()
    children = [_FakeChild(), _FakeChild()]
    threads = [threading.Thread(target=lease.add, args=(c,)) for c in children]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lease.release()
    assert [c.closed for c in _FakeChild.made] == [1, 1]


@requires("archivey_legacy_formats")
def test_the_stateful_speedups_and_their_twins_have_close() -> None:
    from archivey_legacy_formats import unix_compress_decoder as lzw_twin

    from archivey.speedups import LzwDecompressor, LzxDecompressor

    assert "close" in LzwDecompressor.__dict__
    assert "close" in LzxDecompressor.__dict__
    # LZX's twin is in the package that reads CAB, whose tests close it.
    twin = lzw_twin.Decompressor()
    twin.close()
    twin.close()


def test_a_reader_closes_its_real_speedup_early(tmp_path: Path) -> None:
    """A reader done with a member may close its decoder there."""
    importorskip("archivey_speedups")
    closed_early: list[Any] = []

    class Reader(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            make = context.speedup("lzw")
            assert make is not None
            decoder = make()
            assert decoder.decompress(_DOT_Z) + decoder.flush() == (
                b"hello hello hello\n"
            )
            decoder.close()
            closed_early.append(decoder)

    class Handler(ToyaHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    with registration_scope():
        register_format(Handler)
        with open_archive(_toya(tmp_path)) as archive:
            archive.members()
    assert len(closed_early) == 1
