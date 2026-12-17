""":meth:`archivey.formats.CodecCall.native`: a package codec's native decoder object,
built in this process or in a decoder child (plugin platform rulings R4, R25, R26).

The handler names the object by dotted path (``CodecHandler.native``). Where the
caller's ``process_isolation`` and the handler's floor (``native_isolation``) put it
in a child, the child imports that path and nothing else, and :class:`ChildNative`
stands in for it with the same methods. Package codecs share core's one pool of
children under core's rules (``decoder_child.POOL``). Either way, an exception of a
type the handler lists (``native_errors``) reaches its ``translate_exception`` as one
public ``NativeError``, so a codec writes and tests one branch.
"""

from __future__ import annotations

import functools
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal import logs
from archivey.internal.kernels import speedups_of
from archivey.internal.overrides import override
from archivey.internal.streams.codecs.decoder_child import (
    DecoderChild,
    DecoderChildStartError,
    decoder_child_unavailable_reason,
    isolation_error,
)
from archivey.internal.streams.codecs.decoder_worker import NATIVE_PREFIX, _load_native

if TYPE_CHECKING:
    from archivey.formats import CodecCall

# The attributes a child's stand-in answers from the state of the last reply, with
# no round trip; every other name is a method the child runs.
_FLAGS = frozenset({"eof", "needs_input"})


def isolates(isolation: str, floor: str) -> bool:
    """Whether a native object with ``floor`` (``CodecHandler.native_isolation``)
    runs in a child under the setting named ``isolation``."""
    if isolation == "NATIVE_DECODERS":
        return True
    return isolation == "KNOWN_CRASHES" and floor == "known_crashes"


class NativeTarget:
    """A handler's :attr:`~archivey.formats.CodecHandler.native` settings, read once
    per handler class: the path, the isolation floor, the error names, and what the
    path names, imported at the first build in this process. A stream of many small
    frames builds one object per frame, and each would otherwise read and import them
    again."""

    __slots__ = ("_built", "errors", "floor", "path")

    def __init__(self, path: str, floor: str, errors: frozenset[str]) -> None:
        self.path = path
        self.floor = floor
        self.errors = errors
        self._built: Callable[..., Any] | None = None

    def build(self) -> Callable[..., Any]:
        """What :attr:`path` names, imported on first use."""
        built = self._built
        if built is None:
            # Resolved by the code the child runs, so the two cannot disagree on a
            # path.
            built = self._built = _load_native(self.path)
        return built

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        return (NativeTarget, (self.path, self.floor, self.errors))


def build_native(call: CodecCall, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """``CodecCall.native(*args, **kwargs)``: the handler's native object, or its
    child stand-in, tracked by the call's lease so the stream gives the child back."""
    speedups = speedups_of(call)
    native = speedups.native
    if native is None:
        raise ArchiveyUsageError(
            "CodecCall.native() is for a codec whose handler declares "
            "CodecHandler.native"
        )
    errors = native.errors
    if isolates(speedups.isolation, native.floor):
        return speedups.lease.add(
            _child_native(
                native.path, speedups.isolation, native.floor, errors, args, kwargs
            )
        )
    target = _guarded(native.build(), errors, args, kwargs, None)
    if callable(getattr(target, "decompress", None)):
        wrapped: InProcessNative = InProcessDecompressor(target, errors)
    else:
        wrapped = InProcessNative(target, errors)
    # On the lease only when the object has its own ``close`` to run: it holds no
    # child, so otherwise there is nothing to give back.
    if callable(getattr(target, "close", None)):
        speedups.lease.add(wrapped)
    return wrapped


class _NativePanic(CorruptionError):
    """A Rust panic in a package codec's native object, here or in a child (where
    the worker reports it as ``KernelPanic``)."""

    def __init__(self, message: str) -> None:
        super().__init__(f"native decoder panicked: {message}")


def _guarded(
    function: Callable[..., Any],
    errors: frozenset[str],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    on_panic: Callable[[str], None] | None,
) -> Any:
    """``function(*args, **kwargs)`` with the rules of ``CodecCall.native``: an
    exception of a type ``errors`` names raises as ``NativeError``, and a Rust panic
    as ``CorruptionError``, whose message ``on_panic`` keeps so the object is not used
    again. The constructor and every method go through it."""
    try:
        return function(*args, **kwargs)
    except BaseException as exc:
        _reraise_guarded(exc, errors, on_panic)
        raise


def _reraise_guarded(
    exc: BaseException,
    errors: frozenset[str],
    on_panic: Callable[[str], None] | None,
) -> None:
    """Raise what ``exc`` becomes by :func:`_guarded`'s rules: a listed type as
    ``NativeError``, a Rust panic as ``CorruptionError``; return for any other, which
    the caller re-raises as it is."""
    name = type(exc).__name__
    if isinstance(exc, Exception):
        message = str(exc)
        if isinstance(exc, UnicodeDecodeError) and isinstance(exc.object, bytes):
            # A library message that is not UTF-8: the child reports it as this
            # RuntimeError (``decoder_worker.error_payload``), so this process does too.
            name, message = "RuntimeError", exc.object.decode("utf-8", "replace")
            if name not in errors:
                raise RuntimeError(message) from exc
        if name in errors:
            from archivey.formats import NativeError

            raise NativeError(name, message) from exc
        return
    if name != "PanicException":
        return
    panic = _NativePanic(str(exc))
    if on_panic is not None:
        on_panic(str(panic))
    raise panic from None


def _child_native(
    path: str,
    setting: str,
    floor: str,
    errors: frozenset[str],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> ChildNative:
    codec = NATIVE_PREFIX + path
    unless_none = floor == "known_crashes"
    reason = decoder_child_unavailable_reason(path)
    if reason is not None:
        raise isolation_error(reason, setting, isolated_unless_none=unless_none)
    child_class = _FloorChild if unless_none else DecoderChild
    try:
        child = child_class(
            codec,
            args,
            kwargs,
            known={("*", "KernelPanic"): _NativePanic},
            setting=setting,
            native_errors=errors,
        )
    except DecoderChildStartError as exc:
        raise isolation_error(
            str(exc), setting, isolated_unless_none=unless_none
        ) from exc
    return ChildNative(child)


class _FloorChild(DecoderChild):
    """A child for an object whose floor is ``known_crashes``: only
    ``ProcessIsolation.NONE`` runs it in this process, which the advice names."""

    isolated_unless_none = True


class ChildNative:
    """A package codec's native object in a decoder child: each method call goes to
    the child; ``eof`` and ``needs_input`` come from the last reply, and
    ``unused_data`` and ``unconsumed_tail`` from the parent's copy of the input.

    Teardown (:meth:`close`) is a finalizer, so a stand-in the codec drops before the
    lease releases it is torn down the same way when it is collected."""

    # What ``release_decoder`` (decompressor_stream.py) looks for.
    holds_decoder_child = True

    def __init__(self, child: DecoderChild) -> None:
        self._child = child
        # The object's public methods, which the child sent once it was built.
        methods = child.result
        self._methods = frozenset(methods) if isinstance(methods, list) else frozenset()
        # The message of the panic that ended the object, in a list shared with the
        # finalizer, which must not hold the stand-in itself.
        self._panic: list[str] = []
        self._teardown = weakref.finalize(
            self, _close_child, child, "close" in self._methods, self._panic
        )

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        child = self._child
        if name in _FLAGS:
            return child.flag(name)
        if name == "unused_data":
            return child.unused_data()
        if name == "unconsumed_tail":
            return child.unconsumed_tail()
        if name not in self._methods:
            raise AttributeError(name)

        def method(*args: Any, **kwargs: Any) -> Any:
            # Through ``self``: a bound method keeps its stand-in, so the stand-in's
            # teardown cannot run before the call.
            panic = self._panic
            if panic:
                raise CorruptionError(panic[0])
            try:
                if args and isinstance(args[0], (bytes, bytearray, memoryview)):
                    out = child.call(name, args[0], args[1:], kwargs)
                else:
                    out = child.call(name, None, args, kwargs)
            except _NativePanic as exc:
                # The message only: the error's traceback holds this frame, and
                # with it the stand-in, which the finalizer would keep alive.
                panic.append(str(exc))
                raise
            if child.has("result_none"):
                return None
            result = child.result
            return out if result is None else result

        return method

    def spoil(self) -> None:
        """End the child at :meth:`close` instead of reusing it."""
        self._child.spoil()

    def close(self) -> None:
        """Run the object's own ``close``, if it has one and has not panicked, then
        give the child back. Only the first call does anything."""
        self._teardown()


def _close_child(child: DecoderChild, has_close: bool, panic: list[str]) -> None:
    """:meth:`ChildNative.close`. The object's ``close`` is sent once
    (``DecoderChild.call_once``): never re-run in a fresh child."""
    try:
        if has_close and not panic and child.takes_requests():
            _teardown_close(lambda: child.call_once("close"))
    finally:
        child.close()


class InProcessNative:
    """A package codec's native object in this process, with the errors the handler
    lists raised as ``NativeError`` and a Rust panic as ``CorruptionError``, after
    which the object is not used again. Attributes pass through."""

    def __init__(self, target: Any, errors: frozenset[str]) -> None:
        self._target = target
        self._errors = errors
        # The message of the panic that ended the object (never the error, whose
        # traceback holds a method's frame), in a list its methods share, so a method
        # kept on the instance holds no reference back to it: no cycle for the
        # collector per stream.
        self._panic: list[str] = []
        close = getattr(target, "close", None)
        # For an object with its own ``close``, teardown is a finalizer, so one the
        # codec drops before the lease releases it is closed when it is collected.
        self._teardown = (
            weakref.finalize(self, _close_in_process, close, errors, self._panic)
            if callable(close)
            else None
        )

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._target, name)
        if not callable(value):
            return value
        errors, panic = self._errors, self._panic

        def method(*args: Any, **kwargs: Any) -> Any:
            if panic:
                raise CorruptionError(panic[0])
            try:
                # Called here, not through ``_guarded``: a decoder's ``decompress``
                # runs on every read, and the extra call costs on each.
                return value(*args, **kwargs)
            except BaseException as exc:
                _reraise_guarded(exc, errors, panic.append)
                raise

        if self._teardown is not None:
            # Holding the stand-in, so a method kept past it keeps it alive and its
            # teardown cannot run before the call; not kept on the instance, where
            # that would be a cycle.
            return functools.partial(_held_by, self, method)
        # Kept, so the next lookup skips ``__getattr__``: a decoder's ``decompress``
        # is looked up on every read.
        self.__dict__[name] = method
        return method

    # The flags a stream reads after every call, as properties: a miss that falls
    # through to ``__getattr__`` costs several times more.
    @property
    def eof(self) -> Any:
        return self._target.eof

    @property
    def needs_input(self) -> Any:
        return self._target.needs_input

    @property
    def unused_data(self) -> Any:
        return self._target.unused_data

    def close(self) -> None:
        """Run the object's own ``close``, if it has one and has not panicked. Only
        the first call does anything; the lease calls it for an object that has a
        ``close`` (``build_native``)."""
        if self._teardown is not None:
            self._teardown()


def _held_by(
    stand_in: object, method: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    """``method(*args, **kwargs)``; ``stand_in`` is held by the caller's
    ``functools.partial`` (:meth:`InProcessNative.__getattr__`)."""
    return method(*args, **kwargs)


def _close_in_process(
    close: Callable[[], object], errors: frozenset[str], panic: list[str]
) -> None:
    """:meth:`InProcessNative.close`."""
    if not panic:
        _teardown_close(lambda: _guarded(close, errors, (), {}, panic.append))


class InProcessDecompressor(InProcessNative):
    """:class:`InProcessNative` for an object with a ``decompress`` method, which a
    stream calls on every read: a method of the class, not a closure that each
    object makes at its first call through ``__getattr__``."""

    def __init__(self, target: Any, errors: frozenset[str]) -> None:
        super().__init__(target, errors)
        self._decompress = target.decompress

    def decompress(self, *args: Any, **kwargs: Any) -> Any:
        if self._panic:
            raise CorruptionError(self._panic[0])
        try:
            return self._decompress(*args, **kwargs)
        except BaseException as exc:
            _reraise_guarded(exc, self._errors, self._panic.append)
            raise


def _teardown_close(close: Callable[[], object]) -> None:
    """Run a native object's own ``close`` at teardown. An error from it is logged
    and dropped: it would only replace the error already in flight, and the object
    is not used again. An interrupt goes through."""
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - teardown; see the docstring
        logs.streams.debug("a native object's close raised %r; ignored", exc)
