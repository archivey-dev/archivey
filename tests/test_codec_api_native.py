"""``CodecCall.native``: a codec's native decoder object, built in this process or in
a decoder child (plugin platform ruling R4), with every error the library raises
reaching ``translate_exception`` as one ``NativeError`` in both places (R25).

The handlers here decode bzip2 through ``bz2.BZ2Decompressor``, a native object every
Python has, named by its dotted path as a package names its own library."""

from __future__ import annotations

import bz2
import io
from collections.abc import Iterator
from typing import Any, ClassVar

import pytest

from archivey import (
    ArchiveyConfig,
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    open_stream,
)
from archivey.config import ProcessIsolation
from archivey.exceptions import ResourceUnavailableError
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Decompressor,
    NativeError,
    PluginStream,
    register_codec,
)
from archivey.internal import native_codec
from archivey.internal.format_adapter import registration_scope
from archivey.types import ArchiveFormat, ContainerFormat

_TEXT = b"the native object decodes this\n" * 200


class _NativeStream(PluginStream):
    NBZ = "nbz"
    NBZ_FLOOR = "nbzk"
    NBZ_PLAIN = "nbzp"


class _Bz2Handler(CodecHandler):
    """bzip2 through ``call.native()``: the plain shape of a native codec."""

    stream_format = _NativeStream.NBZ
    native = "bz2:BZ2Decompressor"
    native_errors = ("OSError",)
    made: ClassVar[list[Any]] = []
    seen: ClassVar[list[Exception]] = []

    def decompressor(self, call: CodecCall) -> Decompressor:
        decoder = call.native()
        type(self).made.append(decoder)
        return decoder

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        type(self).seen.append(exc)
        if isinstance(exc, NativeError):
            return CorruptionError(f"bad nbz data: {exc.message}")
        return None


class _FloorHandler(_Bz2Handler):
    """The same, isolated under ``KNOWN_CRASHES`` too, as bzip3 is."""

    stream_format = _NativeStream.NBZ_FLOOR
    native_isolation = "known_crashes"


class _PlainHandler(CodecHandler):
    """A codec with no native object."""

    stream_format = _NativeStream.NBZ_PLAIN

    def decompressor(self, call: CodecCall) -> Decompressor:
        return call.native()

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        return None


@pytest.fixture(autouse=True)
def _registered() -> Iterator[None]:
    _Bz2Handler.made.clear()
    _Bz2Handler.seen.clear()
    with registration_scope():
        register_codec(_Bz2Handler)
        register_codec(_FloorHandler)
        register_codec(_PlainHandler)
        yield


def _read(
    stream: _NativeStream, data: bytes, isolation: ProcessIsolation | None = None
) -> bytes:
    config = None if isolation is None else ArchiveyConfig(process_isolation=isolation)
    fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, stream)
    with open_stream(io.BytesIO(data), format=fmt, config=config) as out:
        return out.read()


def _in_child(decoder: object) -> bool:
    return bool(getattr(type(decoder), "holds_decoder_child", False))


@pytest.mark.parametrize(
    ("isolation", "child"),
    [
        (ProcessIsolation.NONE, False),
        (None, False),
        (ProcessIsolation.NATIVE_DECODERS, True),
    ],
    ids=["none", "default", "native-decoders"],
)
def test_the_native_object_runs_where_the_setting_puts_it(
    isolation: ProcessIsolation | None, child: bool
) -> None:
    assert _read(_NativeStream.NBZ, bz2.compress(_TEXT), isolation) == _TEXT
    (decoder,) = _Bz2Handler.made
    assert _in_child(decoder) is child


@pytest.mark.parametrize(
    ("isolation", "child"),
    [(ProcessIsolation.NONE, False), (None, True)],
    ids=["none", "default"],
)
def test_a_codec_may_ask_for_a_child_under_known_crashes(
    isolation: ProcessIsolation | None, child: bool
) -> None:
    assert _read(_NativeStream.NBZ_FLOOR, bz2.compress(_TEXT), isolation) == _TEXT
    (decoder,) = _FloorHandler.made
    assert _in_child(decoder) is child


@pytest.mark.parametrize(
    "isolation",
    [ProcessIsolation.NONE, ProcessIsolation.NATIVE_DECODERS],
    ids=["in-process", "child"],
)
def test_a_listed_library_error_is_one_native_error_in_both_places(
    isolation: ProcessIsolation,
) -> None:
    damaged = bytearray(bz2.compress(_TEXT))
    damaged[20:40] = bytes(20)
    with pytest.raises(CorruptionError, match="bad nbz data: Invalid data stream"):
        _read(_NativeStream.NBZ, bytes(damaged), isolation)
    native = [exc for exc in _Bz2Handler.seen if isinstance(exc, NativeError)]
    assert native
    assert (native[0].type_name, native[0].message) == (
        "OSError",
        "Invalid data stream",
    )
    if isolation is ProcessIsolation.NONE:
        assert isinstance(native[0].__cause__, OSError)


def test_a_native_error_is_a_plain_exception() -> None:
    error = NativeError("LZ4BlockError", "corrupt input")
    assert not isinstance(error, ArchiveyError)
    assert (error.type_name, error.message, str(error)) == (
        "LZ4BlockError",
        "corrupt input",
        "LZ4BlockError: corrupt input",
    )


def test_a_codec_without_a_native_object_cannot_ask_for_one() -> None:
    with pytest.raises(ArchiveyUsageError, match="native"):
        _read(_NativeStream.NBZ_PLAIN, b"x")


def test_the_in_process_object_keeps_its_surface() -> None:
    _read(_NativeStream.NBZ, bz2.compress(_TEXT), ProcessIsolation.NONE)
    (decoder,) = _Bz2Handler.made
    assert decoder.eof
    assert decoder.unused_data == b""
    assert not decoder.needs_input


def test_the_child_is_given_back_when_the_stream_closes() -> None:
    _read(_NativeStream.NBZ, bz2.compress(_TEXT), ProcessIsolation.NATIVE_DECODERS)
    (decoder,) = _Bz2Handler.made
    assert decoder._child._lease.process is None


def test_the_child_stand_in_has_only_the_objects_methods() -> None:
    _read(_NativeStream.NBZ, bz2.compress(_TEXT), ProcessIsolation.NATIVE_DECODERS)
    (decoder,) = _Bz2Handler.made
    assert callable(decoder.decompress)
    assert not hasattr(decoder, "flush")
    assert not hasattr(decoder, "block_starts")


@pytest.mark.parametrize(
    ("stream", "advice"),
    [
        (_NativeStream.NBZ, "ProcessIsolation.KNOWN_CRASHES"),
        (_NativeStream.NBZ_FLOOR, "ProcessIsolation.NONE"),
    ],
    ids=["default-floor", "known-crashes-floor"],
)
def test_no_child_names_the_setting_that_helps(
    monkeypatch: pytest.MonkeyPatch, stream: _NativeStream, advice: str
) -> None:
    monkeypatch.setattr(
        native_codec, "decoder_child_unavailable_reason", lambda name: "no child here"
    )
    with pytest.raises(ResourceUnavailableError, match=advice):
        _read(stream, bz2.compress(_TEXT), ProcessIsolation.NATIVE_DECODERS)


# --- errors and results that must not depend on where the object runs ----------------

_FAKE = "archivey_test_fakenative"
_FAKE_SOURCE = '''
class PanicException(BaseException):
    """What PyO3 raises for a Rust panic: a BaseException, by name."""


class LibError(Exception):
    pass


class Obj:
    class Error(Exception):
        """Nested: its __qualname__ is "Obj.Error", its __name__ "Error"."""

    def __init__(self, mode=""):
        if mode == "panic":
            raise PanicException("boom at build")
        if mode == "error":
            raise LibError("bad header")
        self.eof = False
        self.needs_input = True
        self.unused_data = b""
        self.unconsumed_tail = b""

    def decompress(self, data, max_length=-1):
        if data.startswith(b"P"):
            raise PanicException("boom")
        if data.startswith(b"E"):
            raise Obj.Error("bad block")
        if data.startswith(b"U"):
            raise UnicodeDecodeError("utf-8", b"\\xf2bad", 0, 1, "invalid")
        return bytes(data)

    def reset(self):
        return None

    def take_two(self, data):
        """Decode two bytes, keep the rest for the next call."""
        self.unconsumed_tail = bytes(data[2:])
        return bytes(data[:2])

    def set_dict(self, data):
        """Take bytes that are not input: the tail stays as it was."""
        return None

    def keep_last_two(self, data):
        """Replace unused_data with the input's last two bytes, as lz4.frame
        does for a new frame after reset()."""
        self.unused_data = bytes(data[-2:])
        return b""

    def close(self):
        import os

        if getattr(self, "fail_close", False):
            raise LibError("close failed")
        with open(os.path.join(os.path.dirname(__file__), "closed"), "a") as marker:
            marker.write("x")
        if getattr(self, "fail_after_mark", False):
            raise LibError("close failed after its side effect")

    def failing_close(self):
        self.fail_close = True

    def failing_close_after_mark(self):
        self.fail_after_mark = True

    def probe(self):
        return True
'''


@pytest.fixture
def fake_native(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A native module of a package, importable here and in a fresh child."""
    import sys

    from archivey.internal.streams.codecs.decoder_child import POOL

    (tmp_path / f"{_FAKE}.py").write_text(_FAKE_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    POOL.close_idle()  # children started before this cannot import it
    yield
    POOL.close_idle()
    sys.modules.pop(_FAKE, None)


def _call(isolation: str, errors: tuple[str, ...] = ("LibError", "Error")) -> CodecCall:
    from archivey.internal.kernels import CallSpeedups
    from archivey.internal.native_codec import NativeTarget

    speedups = CallSpeedups(
        frozenset(),
        isolation=isolation,
        native=NativeTarget(f"{_FAKE}:Obj", "native_decoders", frozenset(errors)),
    )
    return CodecCall(_speedups=speedups)


_PLACES = pytest.mark.parametrize(
    "isolation", ["NONE", "NATIVE_DECODERS"], ids=["here", "child"]
)


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_panic_is_corruption_and_the_object_is_not_used_again(
    isolation: str,
) -> None:
    call = _call(isolation)
    decoder = call.native()
    try:
        assert decoder.decompress(b"fine") == b"fine"
        with pytest.raises(CorruptionError, match="panicked"):
            decoder.decompress(b"P")
        with pytest.raises(CorruptionError, match="panicked"):
            decoder.decompress(b"fine")
    finally:
        from archivey.internal.kernels import speedups_of

        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_the_constructors_errors_follow_the_same_rules(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        with pytest.raises(NativeError) as listed:
            call.native("error")
        assert (listed.value.type_name, listed.value.message) == (
            "LibError",
            "bad header",
        )
        with pytest.raises(CorruptionError, match="panicked"):
            call.native("panic")
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_nested_error_class_is_matched_by_its_own_name(isolation: str) -> None:
    """``native_errors`` names a class by its ``__name__``, here and in a child:
    ``Obj.Error`` is listed as ``"Error"``."""
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        with pytest.raises(NativeError) as listed:
            call.native().decompress(b"E")
        assert (listed.value.type_name, listed.value.message) == ("Error", "bad block")
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_unicode_error_over_bytes_is_the_same_runtime_error_in_both_places(
    isolation: str,
) -> None:
    """A library's message that is not UTF-8 reaches Python as ``UnicodeDecodeError``
    over its bytes; the child reports it as ``RuntimeError`` with that message, and
    this process does the same."""
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        with pytest.raises(RuntimeError) as raised:
            call.native().decompress(b"U")
        assert type(raised.value) is not UnicodeDecodeError
        assert str(raised.value) == "\ufffdbad"
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_unicode_error_over_bytes_is_listed_as_runtime_error(isolation: str) -> None:
    """Listed as ``"RuntimeError"``, as the docstring says, it is a ``NativeError``;
    listed as ``"UnicodeDecodeError"``, it stays a plain ``RuntimeError``."""
    from archivey.internal.kernels import speedups_of

    call = _call(isolation, ("RuntimeError",))
    try:
        with pytest.raises(NativeError) as raised:
            call.native().decompress(b"U")
        assert raised.value.type_name == "RuntimeError"
        assert raised.value.message == "\ufffdbad"
    finally:
        speedups_of(call).lease.release()
    call = _call(isolation, ("UnicodeDecodeError",))
    try:
        with pytest.raises(RuntimeError) as plain:
            call.native().decompress(b"U")
        assert type(plain.value) is RuntimeError
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_the_input_suffix_is_the_last_calls_whatever_way_it_was_passed(
    isolation: str,
) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        native = call.native()
        assert native.take_two(b"ab") == b"ab"
        assert native.take_two(data=b"cdef") == b"cd"
        assert native.unconsumed_tail == b"ef"
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_bytes_that_are_not_input_are_not_taken_for_the_tail(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        native = call.native()
        native.take_two(b"abcdef")
        native.set_dict(b"XYZW")
        assert native.unconsumed_tail == b"cdef"
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_unused_data_that_replaced_the_last_is_not_rebuilt_from_it(
    isolation: str,
) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        native = call.native()
        native.keep_last_two(b"zz")
        native.keep_last_two(b"abcd")
        assert native.unused_data == b"cd"
        native.keep_last_two(b"xyzz")
        assert native.unused_data == b"zz"
    finally:
        speedups_of(call).lease.release()


@pytest.mark.usefixtures("fake_native")
def test_closing_after_an_interrupt_gives_the_child_back_and_raises_nothing() -> None:
    from archivey.internal.kernels import speedups_of

    call = _call("NATIVE_DECODERS")
    native = call.native()
    native._child._abandon()  # what an interrupt part-way through a reply leaves
    native.close()
    assert native._child._lease.process is None
    speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_close_that_fails_still_lets_the_lease_release_the_rest(
    isolation: str, tmp_path: Any
) -> None:
    """Teardown runs every object's ``close`` and gives every child back; an error
    from an object's own ``close`` is dropped there, as it would only replace the
    error already in flight."""
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    first, second = call.native(), call.native()
    first.failing_close()
    speedups_of(call).lease.release()
    assert (tmp_path / "closed").read_text() == "x"
    if isolation == "NATIVE_DECODERS":
        assert first._child._lease.process is None
        assert second._child._lease.process is None


@_PLACES
@pytest.mark.usefixtures("fake_native")
@pytest.mark.parametrize("how", ["close", "lease"])
def test_the_objects_own_close_runs_once(
    isolation: str, how: str, tmp_path: Any
) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    native = call.native()
    try:
        if how == "close":
            native.close()
            native.close()
    finally:
        speedups_of(call).lease.release()
    assert (tmp_path / "closed").read_text() == "x"


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_method_that_returns_none_returns_none(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        assert call.native().reset() is None
    finally:
        speedups_of(call).lease.release()


def test_each_decompressor_of_one_decode_has_a_lease_of_its_own() -> None:
    """A file of many frames shares one call setup, but not one lease: closing one
    frame's decompressor gives back its child only, never the next frame's."""
    from archivey.internal.codec_adapter import HandlerCalls
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import CodecParams

    calls = HandlerCalls(
        _Bz2Handler(),
        CodecParams(),
        StreamConfig(process_isolation=ProcessIsolation.NATIVE_DECODERS),
    )
    first = calls.decompressor()
    second = calls.decompressor()
    try:
        first_child, second_child = _Bz2Handler.made[-2:]
        first.close()
        assert first_child._child._lease.process is None
        assert second_child._child._lease.process is not None
        assert second.decompress(bz2.compress(b"x")) == b"x"
    finally:
        second.close()
    assert second_child._child._lease.process is None


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_after_a_panic_no_method_runs(isolation: str) -> None:
    """``decompress``, a method of the in-process object's class, and the methods
    that pass through to the object share one record of the panic."""
    call = _call(isolation)
    decoder = call.native()
    try:
        with pytest.raises(CorruptionError, match="panicked"):
            decoder.decompress(b"P")
        with pytest.raises(CorruptionError, match="panicked"):
            decoder.reset()
    finally:
        from archivey.internal.kernels import speedups_of

        speedups_of(call).lease.release()


@pytest.mark.usefixtures("fake_native")
def test_a_failing_close_in_a_reused_child_runs_once(tmp_path: Any) -> None:
    """Teardown is not re-run in a fresh child: a close with a side effect that
    then fails has its side effect once, and the child is not reused."""
    from archivey.internal.kernels import speedups_of

    call = _call("NATIVE_DECODERS")
    first = call.native()
    first.reset()
    first.close()  # gives a clean child back to the pool
    (tmp_path / "closed").unlink()
    second = call.native()
    try:
        assert second._child.served_before
        second.failing_close_after_mark()
        second.close()
    finally:
        speedups_of(call).lease.release()
    assert (tmp_path / "closed").read_text() == "x"
    assert second._child._lease.process is None


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_an_object_the_codec_drops_is_closed(isolation: str, tmp_path: Any) -> None:
    """A temporary object (``call.native().probe()``) leaves the lease's weak set
    when it is dropped; its own ``close`` still runs, when it is collected."""
    import gc

    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        assert call.native().probe() is True
        gc.collect()
        assert (tmp_path / "closed").read_text() == "x"
    finally:
        speedups_of(call).lease.release()
    assert (tmp_path / "closed").read_text() == "x"


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_method_kept_past_its_object_keeps_it_open(
    isolation: str, tmp_path: Any
) -> None:
    import gc

    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        reset = call.native().reset
        gc.collect()
        assert not (tmp_path / "closed").exists()
        assert reset() is None
        del reset
        gc.collect()
        assert (tmp_path / "closed").read_text() == "x"
    finally:
        speedups_of(call).lease.release()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_an_object_dropped_after_a_panic_is_collected(isolation: str) -> None:
    """The kept panic is its message, not the raised error: the error's traceback
    holds the method's frame, and with it the stand-in, which its finalizer would
    then keep alive (and a child leased)."""
    import gc
    import weakref

    from archivey.internal.kernels import speedups_of

    call = _call(isolation)
    try:
        native = call.native()
        child = getattr(native, "_child", None)
        with pytest.raises(CorruptionError, match="panicked"):
            native.decompress(b"P")
        ref = weakref.ref(native)
        del native
        gc.collect()
        assert ref() is None
        if child is not None:
            assert child._lease.process is None
    finally:
        speedups_of(call).lease.release()
