"""``CodecCall.native``: a codec's native decoder object, built in this process or in
a decoder child (plugin platform ruling R4), with every error the library raises
reaching ``translate_exception`` as one ``NativeError`` in both places (R25).

The handlers here decode bzip2 through ``bz2.BZ2Decompressor``, a native object every
Python has, named by its dotted path as a package names its own library."""

from __future__ import annotations

import bz2
import io
import logging
import sys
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
    register_codec,
)
from archivey.internal import native_codec
from archivey.internal.format_adapter import registration_scope
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.types import ArchiveFormat, ContainerFormat, StreamFormat
from tests.memory_util import wait_for_finalizer

_TEXT = b"the native object decodes this\n" * 200


class _Bz2Handler(CodecHandler):
    """bzip2 through ``call.native()``: the plain shape of a native codec."""

    stream_format = StreamFormat("nbz")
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

    stream_format = StreamFormat("nbzk")
    native_isolation = "known_crashes"


class _PlainHandler(CodecHandler):
    """A codec with no native object."""

    stream_format = StreamFormat("nbzp")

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
    stream: StreamFormat, data: bytes, isolation: ProcessIsolation | None = None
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
    assert _read(StreamFormat("nbz"), bz2.compress(_TEXT), isolation) == _TEXT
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
    assert _read(StreamFormat("nbzk"), bz2.compress(_TEXT), isolation) == _TEXT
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
        _read(StreamFormat("nbz"), bytes(damaged), isolation)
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
        _read(StreamFormat("nbzp"), b"x")


def test_the_in_process_object_keeps_its_surface() -> None:
    _read(StreamFormat("nbz"), bz2.compress(_TEXT), ProcessIsolation.NONE)
    (decoder,) = _Bz2Handler.made
    assert decoder.eof
    assert decoder.unused_data == b""
    assert not decoder.needs_input


def test_the_child_is_given_back_when_the_stream_closes() -> None:
    _read(StreamFormat("nbz"), bz2.compress(_TEXT), ProcessIsolation.NATIVE_DECODERS)
    (decoder,) = _Bz2Handler.made
    assert decoder._child._lease.process is None


def test_the_child_stand_in_has_only_the_objects_methods() -> None:
    _read(StreamFormat("nbz"), bz2.compress(_TEXT), ProcessIsolation.NATIVE_DECODERS)
    (decoder,) = _Bz2Handler.made
    assert callable(decoder.decompress)
    assert not hasattr(decoder, "flush")
    assert not hasattr(decoder, "block_starts")


@pytest.mark.parametrize(
    ("stream", "advice"),
    [
        (StreamFormat("nbz"), "ProcessIsolation.KNOWN_CRASHES"),
        (StreamFormat("nbzk"), "ProcessIsolation.NONE"),
    ],
    ids=["default-floor", "known-crashes-floor"],
)
def test_no_child_names_the_setting_that_helps(
    monkeypatch: pytest.MonkeyPatch, stream: StreamFormat, advice: str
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


class Opt:
    """A speed-up object: it keeps the libraries it was allowed."""

    def __init__(self, tag="", libraries=()):
        self.tag = tag
        self.libraries = tuple(libraries)

    def libs(self):
        return [self.tag, *self.libraries]


class Fast:
    """A speed-up as a package writes one: it imports each library it may use, leaves
    out one that fails to import, and says which it uses. lz4 stands in for the
    library, which a policy can turn off; bz2 decodes."""

    def __init__(self, libraries=(), returns=None):
        import importlib

        self._returns = returns
        self._used = []
        self._decoder = None
        for name in libraries:
            try:
                module = importlib.import_module(name)
            except ImportError:
                continue
            if self._decoder is None:
                import bz2

                del module
                self._decoder = bz2.BZ2Decompressor()
                self._used.append(name)

    def libraries_used(self):
        if self._returns == "raise":
            raise RuntimeError("libraries_used failed")
        return self._used if self._returns is None else self._returns

    def decompress(self, data, max_length=-1):
        return self._decoder.decompress(data, max_length)

    def state(self):
        d = self._decoder
        return d.eof, d.needs_input, d.unused_data


class Broken:
    """A speed-up whose libraries in ``broken`` fail to import, and that says so."""

    def __init__(self, broken=(), libraries=()):
        self.passed = list(libraries)
        self._failed = {n: f"ImportError('{n} is broken')" for n in self.passed if n in broken}
        self._used = [n for n in self.passed if n not in broken]

    def libs(self):
        return self.passed

    def libraries_used(self):
        return self._used

    def libraries_failed(self):
        return self._failed


class Picky(Opt):
    """A speed-up object that uses the first library it may, or none for tag "none"."""

    def libraries_used(self):
        return [] if self.tag == "none" else list(self.libraries[:1])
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
        native=NativeTarget(f"{_FAKE}:Obj", "native_decoders", frozenset(errors), ()),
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


def _optional_call(
    isolation: str,
    speedups: tuple[str, ...],
    excluded: frozenset[str] = frozenset(),
    *,
    target: str = "Opt",
    usage: ResourceUsageRecorder | None = None,
    probe_bound: int | None = None,
) -> CodecCall:
    from archivey.internal.kernels import CallSpeedups
    from archivey.internal.native_codec import NativeTarget

    state = CallSpeedups(
        excluded,  # type: ignore[arg-type]  # plugin module names, as a policy holds them
        isolation=isolation,
        native=NativeTarget(
            f"{_FAKE}:{target}", "native_decoders", frozenset(), speedups
        ),
        usage=usage,
        label="fastz",
    )
    return CodecCall(probe_bound=probe_bound, _speedups=state)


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
        "nbz",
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
def test_an_optional_object_gets_the_libraries_it_may_use(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    call = _optional_call(isolation, ("zlib", "archivey_no_such_module", "bz2", "lzma"))
    try:
        speedup = call.native("t", optional=True)
        assert speedup.libs() == ["t", "zlib", "bz2", "lzma"]
        excluded = _optional_call(
            isolation, ("zlib", "bz2", "lzma"), frozenset({"bz2"})
        )
        assert excluded.native(optional=True).libs() == ["", "zlib", "lzma"]
        speedups_of(excluded).lease.release()
    finally:
        speedups_of(call).lease.release()


@pytest.mark.parametrize(
    ("speedups", "excluded"),
    [
        (("archivey_no_such_module",), frozenset()),
        (("zlib", "bz2"), frozenset({"zlib", "bz2"})),
        (("lzma.missing_part",), frozenset()),
    ],
    ids=["missing", "excluded", "missing-submodule"],
)
def test_an_optional_object_is_none_when_nothing_can_run(
    speedups: tuple[str, ...], excluded: frozenset[str]
) -> None:
    assert _optional_call("NONE", speedups, excluded).native(optional=True) is None


@pytest.mark.usefixtures("fake_native")
def test_an_optional_object_is_none_when_no_child_can_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A speed-up that must run in a child, when no child can (a frozen app), cannot
    run: ``None``, and the handler decodes in Python, as ``call.speedup()`` does. It
    raised ``ResourceUnavailableError`` for data Python decodes."""
    from archivey.internal import native_codec

    monkeypatch.setattr(
        native_codec, "decoder_child_unavailable_reason", lambda path: "frozen"
    )
    assert _optional_call("NATIVE_DECODERS", ("zlib",)).native(optional=True) is None


def test_an_optional_object_is_none_when_its_child_fails_to_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from archivey.internal import native_codec
    from archivey.internal.streams.codecs.decoder_child import DecoderChildStartError

    def no_start(*args: object, **kwargs: object) -> None:
        raise DecoderChildStartError("no interpreter")

    monkeypatch.setattr(native_codec.DecoderChild, "__init__", no_start)
    with caplog.at_level(logging.DEBUG, logger="archivey.streams"):
        assert (
            _optional_call("NATIVE_DECODERS", ("zlib",)).native(optional=True) is None
        )
    assert "cannot run in a decoder process (no interpreter)" in caplog.text


def test_a_speedup_whose_package_is_broken_is_found_without_running_it(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery does not import a dotted name's parent, so a parent that raises
    (a broken install) is found, and nothing of it runs here: the object's own
    ``try``/``except`` and ``libraries_failed()`` handle it where it is imported."""
    from archivey.internal import native_codec

    package = tmp_path / "archivey_test_brokenpkg"
    package.mkdir()
    (package / "__init__.py").write_text('raise RuntimeError("broken")\n')
    (package / "fast.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(native_codec, "_INSTALLED", {})
    assert native_codec.module_installed("archivey_test_brokenpkg.fast")
    assert not native_codec.module_installed("archivey_test_brokenpkg.slow")
    assert "archivey_test_brokenpkg" not in sys.modules


def test_finding_a_dotted_speedup_runs_none_of_its_packages_code(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery imports nothing: a package's ``__init__`` may load a native
    extension, which belongs in the decoder process, not in the caller."""
    from archivey.internal import native_codec

    package = tmp_path / "archivey_test_initpkg"
    (package / "inner").mkdir(parents=True)
    ran = tmp_path / "ran"
    for init in (package / "__init__.py", package / "inner" / "__init__.py"):
        init.write_text(f"open({str(ran)!r}, 'a').close()\n")
    (package / "inner" / "fast.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(native_codec, "_INSTALLED", {})
    assert native_codec.module_installed("archivey_test_initpkg.inner.fast")
    assert not native_codec.module_installed("archivey_test_initpkg.inner.slow")
    assert not native_codec.module_installed("archivey_test_initpkg.nothing.fast")
    assert not ran.exists()
    assert "archivey_test_initpkg" not in sys.modules


@pytest.mark.usefixtures("fake_native")
def test_a_child_stand_in_answers_libraries_used_without_the_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """archivey asks ``libraries_used()`` once when it builds an optional object; a
    handler that asks again gets that answer, with no round trip to the child."""
    from archivey.internal.kernels import speedups_of
    from archivey.internal.streams.codecs.decoder_child import DecoderChild

    call = _optional_call("NATIVE_DECODERS", ("zlib", "bz2"), target="Picky")
    native = call.native("t", optional=True)
    sent: list[str] = []
    real = DecoderChild.call

    def spy(self: DecoderChild, name: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(name)
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(DecoderChild, "call", spy)
    try:
        first = native.libraries_used()
        first.append("changed by the caller")
        assert native.libraries_used() == ["zlib"]
        assert native.libs() == ["t", "zlib", "bz2"]
    finally:
        speedups_of(call).lease.release()
    assert sent == ["libs"]


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_the_libraries_an_optional_object_uses_are_noted(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    usage = ResourceUsageRecorder()
    call = _optional_call(isolation, ("zlib", "bz2"), target="Picky", usage=usage)
    try:
        assert call.native("t", optional=True).libs() == ["t", "zlib", "bz2"]
    finally:
        speedups_of(call).lease.release()
    assert [(u.kind, u.name, u.used_for) for u in usage.backends()] == [
        ("library", "zlib", "fastz")
    ]
    # Without ``libraries_used``, every library passed is noted.
    usage = ResourceUsageRecorder()
    call = _optional_call(isolation, ("zlib", "bz2"), usage=usage)
    try:
        call.native(optional=True)
    finally:
        speedups_of(call).lease.release()
    assert [u.name for u in usage.backends()] == ["zlib", "bz2"]
    # A detection probe's decode notes nothing.
    usage = ResourceUsageRecorder()
    call = _optional_call(isolation, ("zlib",), usage=usage, probe_bound=100)
    try:
        call.native(optional=True)
    finally:
        speedups_of(call).lease.release()
    assert usage.backends() == ()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_an_optional_object_that_uses_nothing_is_none(isolation: str) -> None:
    from archivey.internal.kernels import speedups_of

    usage = ResourceUsageRecorder()
    call = _optional_call(isolation, ("zlib",), target="Picky", usage=usage)
    try:
        assert call.native("none", optional=True) is None
    finally:
        speedups_of(call).lease.release()
    assert usage.backends() == ()


@_PLACES
@pytest.mark.parametrize(
    "returns",
    ["zlib", ["lzma"]],
    ids=["bare-string", "not-passed"],
)
@pytest.mark.usefixtures("fake_native")
def test_only_passed_libraries_are_noted(isolation: str, returns: object) -> None:
    """``libraries_used()`` that returns a bare string noted each of its letters,
    and a name it was not passed (one a policy turned off) was noted as used."""
    from archivey.internal.kernels import speedups_of

    usage = ResourceUsageRecorder()
    call = _optional_call(isolation, ("zlib",), target="Fast", usage=usage)
    try:
        assert call.native(returns=returns, optional=True) is None
    finally:
        speedups_of(call).lease.release()
    assert usage.backends() == ()


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_an_object_whose_libraries_used_raises_is_closed(
    isolation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Built, but neither returned nor on the lease: its child was left to the
    garbage collector."""
    from archivey.internal.kernels import speedups_of

    closed: list[str] = []
    for kind in (native_codec.ChildNative, native_codec.InProcessNative):
        original = kind.close

        def close(self: Any, _original: Any = original) -> None:
            closed.append(type(self).__name__)
            _original(self)

        monkeypatch.setattr(kind, "close", close)
    call = _optional_call(isolation, ("zlib",), target="Fast")
    try:
        with pytest.raises(Exception, match="libraries_used failed"):
            call.native(returns="raise", optional=True)
    finally:
        speedups_of(call).lease.release()
    assert len(closed) == 1


@_PLACES
@pytest.mark.usefixtures("fake_native")
def test_a_library_that_failed_to_import_is_warned_about_once_and_not_offered_again(
    isolation: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """In a child, the object's own log is lost: archivey warns here instead, once
    per process, and no later object is offered the library."""
    from archivey.internal.kernels import speedups_of

    monkeypatch.setattr(native_codec, "_FAILED", {})
    passed = []
    with caplog.at_level(logging.WARNING, logger="archivey.streams"):
        for _ in range(2):
            call = _optional_call(isolation, ("zlib", "bz2"), target="Broken")
            try:
                passed.append(call.native(broken=("zlib",), optional=True).libs())
            finally:
                speedups_of(call).lease.release()
    assert passed == [["zlib", "bz2"], ["bz2"]]
    warned = [r.getMessage() for r in caplog.records if "zlib" in r.getMessage()]
    assert len(warned) == 1
    assert "zlib is broken" in warned[0]


@pytest.mark.usefixtures("fake_native")
def test_optional_needs_speedups_and_owns_libraries() -> None:
    with pytest.raises(ArchiveyUsageError, match="speedups"):
        _optional_call("NONE", ()).native(optional=True)
    with pytest.raises(ArchiveyUsageError, match="libraries= itself"):
        _optional_call("NONE", ("zlib",)).native(optional=True, libraries=("x",))


class _SpeedupHandler(CodecHandler):
    stream_format = StreamFormat("fastz")
    # lz4 stands in for an installed package a policy can turn off.
    speedups = ("lz4", "archivey_no_such_module")

    def decompressor(self, call: CodecCall) -> Decompressor:
        return bz2.BZ2Decompressor()


def test_a_missing_speedup_is_listed_in_faster_with() -> None:
    from archivey import format_availability
    from archivey.config import FormatPolicy
    from archivey.types import FormatSupport

    pytest.importorskip("lz4")
    fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("fastz"))
    with registration_scope():
        register_codec(_SpeedupHandler)
        found = format_availability(fmt)
        assert found.support is FormatSupport.FULL
        assert [c.name for c in found.faster_with] == ["archivey_no_such_module"]
        policy = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"lz4"}))
        excluded = format_availability(fmt, config=policy)
        assert [c.name for c in excluded.faster_with] == [
            "lz4",
            "archivey_no_such_module",
        ]
        assert excluded.faster_with[0].reason


@pytest.mark.parametrize(
    ("attrs", "match"),
    [
        ({"speedups": ["lz4"]}, "tuple of module names"),
        ({"speedups": ("",)}, "tuple of module names"),
        ({"speedups": ("lz4",), "requires": ("lz4",)}, "requires and speedups"),
    ],
    ids=["list", "empty-name", "both"],
)
def test_bad_speedups_are_refused_at_registration(
    attrs: dict[str, object], match: str
) -> None:
    bad = type("BadSpeedups", (_SpeedupHandler,), attrs)
    with registration_scope(), pytest.raises(ArchiveyUsageError, match=match):
        register_codec(bad)


def test_a_speedup_is_looked_up_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search of ``sys.path`` per stream cost more than decoding a small one."""
    import importlib.util

    assert not native_codec.module_installed("archivey_no_such_module_either")

    def searched(name: str) -> None:
        raise AssertionError(f"{name} looked up again")

    monkeypatch.setattr(importlib.util, "find_spec", searched)
    assert not native_codec.module_installed("archivey_no_such_module_either")


# --- a registered handler with speed-ups, read end to end ----------------------------


class _FastWrapper:
    """The handler's decoder around the speed-up object, whose state is a method."""

    def __init__(self, native: Any) -> None:
        self._native = native

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._native.decompress(data, max_length)

    @property
    def eof(self) -> bool:
        return bool(self._native.state()[0])

    @property
    def needs_input(self) -> bool:
        return bool(self._native.state()[1])

    @property
    def unused_data(self) -> bytes:
        return bytes(self._native.state()[2])


class _FastHandler(CodecHandler):
    stream_format = StreamFormat("fastbz")
    native = f"{_FAKE}:Fast"
    speedups = ("archivey_no_such_module", "lz4")
    used_python: ClassVar[int] = 0

    def decompressor(self, call: CodecCall) -> Decompressor:
        native = call.native(optional=True)
        if native is None:
            type(self).used_python += 1
            return bz2.BZ2Decompressor()
        return _FastWrapper(native)


@pytest.mark.parametrize(
    "isolation",
    [ProcessIsolation.NONE, ProcessIsolation.NATIVE_DECODERS],
    ids=["here", "child"],
)
@pytest.mark.parametrize("excluded", [False, True], ids=["allowed", "excluded"])
@pytest.mark.usefixtures("fake_native")
def test_a_registered_handler_with_speedups_reads_and_notes_them(
    isolation: ProcessIsolation, excluded: bool
) -> None:
    """The path a package takes: ``register_codec``, ``open_archive``. Every test
    built the call by hand, so dropping the speed-ups or the label from it passed."""
    from archivey import open_archive
    from archivey.config import FormatPolicy

    pytest.importorskip("lz4")
    _FastHandler.used_python = 0
    formats = FormatPolicy(exclude_libraries={"lz4"}) if excluded else FormatPolicy()
    config = ArchiveyConfig(process_isolation=isolation, formats=formats)
    fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("fastbz"))
    with registration_scope():
        register_codec(_FastHandler)
        with open_archive(
            io.BytesIO(bz2.compress(_TEXT)), format=fmt, config=config
        ) as reader:
            (member,) = list(reader)
            with reader.open(member) as stream:
                assert stream.read() == _TEXT
            used = [(u.kind, u.name, u.used_for) for u in reader.backends_used]
    noted = ("library", "lz4", "fastbz")
    if excluded:
        assert noted not in used
        assert _FastHandler.used_python >= 1
    else:
        assert noted in used
        assert _FastHandler.used_python == 0


def test_a_core_entry_reports_its_missing_speedups() -> None:
    """``core_handler_codec(missing_speedups=)`` reaches the registry's
    ``codec_missing_speedups`` with the caller's excluded libraries."""
    from archivey.internal.streams.codecs import Codec
    from archivey.internal.streams.codecs.core_handler import (
        LZ4_REQUIREMENT,
        core_handler_codec,
    )
    from archivey.types import OptionalLibrary, StreamFormat

    seen: list[frozenset[OptionalLibrary]] = []

    def missing(excluded: frozenset[OptionalLibrary]) -> tuple[Any, ...]:
        seen.append(excluded)
        return (LZ4_REQUIREMENT,)

    entry = core_handler_codec(
        f"{__name__}:_FastHandler",
        codec=Codec.LZ4,
        stream_format=StreamFormat.LZ4,
        magic=(b"\x04\x22\x4d\x18",),
        concatenated=False,
        restart_points=False,
        holds_back_errors=False,
        missing_speedups=missing,
    )
    excluded = frozenset({OptionalLibrary.LZ4})
    assert entry.missing_speedups(excluded, ArchiveyConfig()) == (LZ4_REQUIREMENT,)
    assert seen == [excluded]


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


def _closed_mark(folder: Any) -> str | None:
    """What the fake objects' closes have written so far."""
    mark = folder / "closed"
    return mark.read_text() if mark.exists() else None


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
        wait_for_finalizer(lambda: _closed_mark(tmp_path) == "x")
        assert _closed_mark(tmp_path) == "x"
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
        wait_for_finalizer(lambda: _closed_mark(tmp_path) == "x")
        assert _closed_mark(tmp_path) == "x"
    finally:
        speedups_of(call).lease.release()


@pytest.mark.usefixtures("fake_native")
def test_an_import_that_failed_in_a_child_is_still_offered_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decoder child imports on its own: a library that failed there may work in
    this process, and the other way round. Each place keeps its own record.

    Each object is held until the lease's release closes it: a dropped temporary is
    closed by its finalizer, which PyPy runs at some later collection, after the
    test's leak check has seen its decoder child still running."""
    from archivey.internal.kernels import speedups_of

    monkeypatch.setattr(native_codec, "_FAILED", {})
    passed = []
    for isolation, broken in [
        ("NATIVE_DECODERS", ("zlib",)),
        ("NONE", ()),
        ("NATIVE_DECODERS", ()),
    ]:
        call = _optional_call(isolation, ("zlib", "bz2"), target="Broken")
        native = None
        try:
            native = call.native(broken=broken, optional=True)
            passed.append(native.libs())
        finally:
            speedups_of(call).lease.release()
            del native
    assert passed == [["zlib", "bz2"], ["zlib", "bz2"], ["bz2"]]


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
