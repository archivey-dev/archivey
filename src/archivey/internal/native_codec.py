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

import importlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from archivey.exceptions import ArchiveyUsageError, CorruptionError
from archivey.internal.kernels import speedups_of
from archivey.internal.streams.codecs.decoder_child import (
    DecoderChild,
    DecoderChildStartError,
    decoder_child_unavailable_reason,
    isolation_error,
)
from archivey.internal.streams.codecs.decoder_worker import NATIVE_PREFIX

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
    path, floor, errors = native
    if isolates(speedups.isolation, floor):
        return speedups.lease.track(_child_native)(
            path, speedups.isolation, floor, frozenset(errors), args, kwargs
        )
    target = _resolve(path)
    return speedups.lease.track(InProcessNative)(
        target(*args, **kwargs), frozenset(errors)
    )


def _resolve(path: str) -> Callable[..., Any]:
    """The object ``"module:Name"`` names, imported in this process."""
    module_name, _, name = path.partition(":")
    found: Any = importlib.import_module(module_name)
    for part in name.split("."):
        found = getattr(found, part)
    return found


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
        child = child_class(codec, args, kwargs, setting=setting, native_errors=errors)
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
    ``unused_data`` and ``unconsumed_tail`` from the parent's copy of the input."""

    # What ``release_decoder`` (decompressor_stream.py) looks for.
    holds_decoder_child = True

    def __init__(self, child: DecoderChild) -> None:
        self._child = child
        # The object's public methods, which the child sent once it was built.
        methods = child.result
        self._methods = frozenset(methods) if isinstance(methods, list) else frozenset()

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
            if args and isinstance(args[0], (bytes, bytearray, memoryview)):
                out = child.call(name, args[0], args[1:], kwargs)
            else:
                out = child.call(name, None, args, kwargs)
            result = child.result
            return out if result is None else result

        return method

    def spoil(self) -> None:
        """End the child at :meth:`close` instead of reusing it."""
        self._child.spoil()

    def close(self) -> None:
        """Give the child back."""
        self._child.close()


class InProcessNative:
    """A package codec's native object in this process, with the errors the handler
    lists raised as ``NativeError`` and a Rust panic as ``CorruptionError``, after
    which the object is not used again. Attributes pass through."""

    def __init__(self, target: Any, errors: frozenset[str]) -> None:
        self._target = target
        self._errors = errors
        self._panicked: CorruptionError | None = None

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._target, name)
        if not callable(value):
            return value

        def method(*args: Any, **kwargs: Any) -> Any:
            if self._panicked is not None:
                raise CorruptionError(str(self._panicked))
            try:
                return value(*args, **kwargs)
            except Exception as exc:
                if type(exc).__name__ in self._errors:
                    from archivey.formats import NativeError

                    raise NativeError(type(exc).__name__, str(exc)) from exc
                raise
            except BaseException as exc:
                if type(exc).__name__ != "PanicException":
                    raise
                self._panicked = CorruptionError(f"native decoder panicked: {exc}")
                raise self._panicked from None

        return method

    def close(self) -> None:
        """Nothing to give back; the lease calls it on every object it tracked."""
