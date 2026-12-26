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

import copy
import functools
import importlib.machinery
import importlib.util
import sys
import weakref
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from archivey.exceptions import CorruptionError
from archivey.internal import logs
from archivey.internal.excluded_libraries import (
    LibrariesOff,
    is_excluded_module,
)
from archivey.internal.kernels import speedups_of
from archivey.internal.overrides import override
from archivey.internal.plugin_errors import codec_plugin_error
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
    per handler class: the path, the isolation floor, the error names, the speed-up
    modules (:attr:`~archivey.formats.CodecHandler.speedups`), and what the path
    names, imported at the first build in this process. A stream of many small
    frames builds one object per frame, and each would otherwise read and import them
    again.

    ``origin`` is the file of the module :attr:`path` names when that module is the
    installed package's own: a decoder child runs that file, and imports nothing by the
    module's name. ``load`` imports it in this process, with the package's own check."""

    __slots__ = ("_built", "_load", "errors", "floor", "origin", "path", "speedups")

    def __init__(
        self,
        path: str,
        floor: str,
        errors: frozenset[str],
        speedups: tuple[str, ...] = (),
        origin: str | None = None,
        load: Callable[[str], Any] | None = None,
    ) -> None:
        self.path = path
        self.origin = origin
        self._load = load
        self.floor = floor
        self.errors = errors
        self.speedups = speedups
        self._built: Callable[..., Any] | None = None

    def build(self) -> Callable[..., Any]:
        """What :attr:`path` names, imported on first use."""
        built = self._built
        if built is None:
            # Resolved by the code the child runs, so the two cannot disagree on a
            # path.
            load = self._load
            built = self._built = (
                _load_native(self.child_path) if load is None else load(self.path)
            )
        return built

    @property
    def child_path(self) -> str:
        """:attr:`path` as a decoder child is asked for it."""
        return self.path if self.origin is None else f"{self.path}|{self.origin}"

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        return (
            NativeTarget,
            (self.path, self.floor, self.errors, self.speedups, self.origin),
        )


def build_native(
    call: CodecCall,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    optional: bool = False,
) -> Any:
    """``CodecCall.native(*args, **kwargs)``: the handler's native object, or its
    child stand-in, tracked by the call's lease so the stream gives the child back.
    With ``optional``, ``None`` when none of the handler's speed-ups can be used, else
    the object built with ``libraries=`` those that can."""
    speedups = speedups_of(call)
    native = speedups.native
    if native is None:
        raise codec_plugin_error(
            "CodecCall.native() is for a codec whose handler declares "
            "CodecHandler.native"
        )
    errors = native.errors
    if optional:
        if not native.speedups:
            raise codec_plugin_error(
                "CodecCall.native(optional=True) is for a codec whose handler lists "
                "CodecHandler.speedups"
            )
        if "libraries" in kwargs:
            raise codec_plugin_error(
                "CodecCall.native(optional=True) passes libraries= itself"
            )
        in_child = isolates(speedups.isolation, native.floor)
        allowed = usable_speedups(native.speedups, speedups.excluded, in_child=in_child)
        if not allowed:
            return None
        kwargs = {**kwargs, "libraries": allowed}
    if isolates(speedups.isolation, native.floor):
        built: Any = _child_native(
            native.child_path,
            speedups.isolation,
            native.floor,
            errors,
            args,
            kwargs,
            optional=optional,
            stream=speedups.stream,
        )
        if built is None:
            return None
    else:
        target = _guarded(native.build(), errors, args, kwargs, None)
        built = (
            InProcessDecompressor(target, errors)
            if callable(getattr(target, "decompress", None))
            else InProcessNative(target, errors)
        )
    if optional:
        try:
            used = _note_libraries_used(call, built, kwargs["libraries"])
        except BaseException:
            # Neither returned nor on the lease yet: nothing else would give back
            # its child.
            built.close()
            raise
        if not used:
            built.close()
            return None
    # A child stand-in is on the lease, to give its child back; an object here only
    # when it has its own ``close`` to run.
    if isinstance(built, ChildNative) or callable(
        getattr(built._target, "close", None)  # this module's class
    ):
        speedups.lease.add(built)
    return built


def _note_libraries_used(
    call: CodecCall, built: Any, allowed: tuple[str, ...]
) -> tuple[str, ...]:
    """The speed-ups an object built with ``libraries=allowed`` uses, noted in the
    reader's ``backends_used``: those of ``allowed`` its ``libraries_used()``
    returns, in ``allowed``'s order, or all of ``allowed`` for an object without
    that method. A name it was not passed (one a policy turned off, or the letters
    of a bare string) is not noted. A detection probe's decode notes nothing, as
    core's do not."""
    failed = getattr(built, "libraries_failed", None)
    if failed is not None:
        _note_failed_imports(failed(), allowed, in_child=isinstance(built, ChildNative))
    method = getattr(built, "libraries_used", None)
    if method is None:
        used = allowed
    else:
        answer = method()
        if isinstance(built, ChildNative):
            # The handler often asks again; a child round trip costs about as much
            # as building a small stream's other objects.
            built.keep_answer("libraries_used", answer)
        returned = set(answer)
        used = tuple(name for name in allowed if name in returned)
    speedups = speedups_of(call)
    if speedups.usage is not None and call.probe_bound is None:
        for name in used:
            speedups.usage.note_backend("library", name, speedups.label)
    return used


def usable_speedups(
    names: tuple[str, ...],
    excluded: LibrariesOff,
    *,
    in_child: bool = False,
) -> tuple[str, ...]:
    """Those of ``names`` that are installed and that ``excluded`` leaves on, found
    without importing them: a library a decoder child runs need not load here. One
    an object reported it failed to import where this object runs, in a decoder
    child (``in_child``) or here (:func:`_note_failed_imports`), is left out."""
    return tuple(
        name
        for name in names
        if (name, in_child) not in _FAILED
        and not is_excluded_module(name, excluded)
        and module_installed(name)
    )


# The speed-ups an optional object found installed but failed to import, with why,
# by name and by whether the import ran in a decoder child: kept for the process, as
# ``deps.LazyOptional`` keeps a failed import, so each is warned about once and not
# offered again where it failed. A child imports on its own, so a library that
# fails there may still work here, and the other way round.
_FAILED: dict[tuple[str, bool], str] = {}


def _note_failed_imports(
    failed: object, allowed: tuple[str, ...], *, in_child: bool
) -> None:
    """Record and warn about the libraries an object's ``libraries_failed()`` names,
    here in the caller's process: a decoder child's own log goes nowhere. Only names
    the object was passed count."""
    if not isinstance(failed, Mapping):
        return
    for name, reason in failed.items():
        key = (name, in_child)
        if name in allowed and key not in _FAILED:
            _FAILED[key] = str(reason)
            logs.streams.warning(
                "%r is installed but failed to import%s (%s); archivey reads as if "
                "it were absent there.",
                name,
                " in a decoder child" if in_child else "",
                reason,
            )


# What :func:`module_installed` found for a module not yet imported, kept for the
# process as ``deps.LazyOptional`` keeps it: a search of ``sys.path`` on every stream
# cost more than decoding a small one.
_INSTALLED: dict[str, bool] = {}


def module_installed(name: str) -> bool:
    """Whether ``name`` can be imported, found without importing anything: a dotted
    name is looked up through its packages' search paths, so no package's
    ``__init__`` runs here (it may load a native extension, which belongs in the
    decoder process). Importing it, and any error that raises, is left to the code
    that uses it."""
    if name in sys.modules:
        return sys.modules[name] is not None
    found = _INSTALLED.get(name)
    if found is None:
        found = _find_without_importing(name)
        _INSTALLED[name] = found
    return found


def _find_without_importing(name: str) -> bool:
    parts = name.split(".")
    try:
        spec = importlib.util.find_spec(parts[0])  # a top-level name imports nothing
        for at, part in enumerate(parts[1:], start=1):
            if spec is None or spec.submodule_search_locations is None:
                return False
            parent = ".".join(parts[:at])
            loaded = sys.modules.get(parent)
            if loaded is not None:
                # Already imported: its finder knows paths a package may add itself.
                spec = importlib.util.find_spec(f"{parent}.{part}")
            else:
                spec = importlib.machinery.PathFinder.find_spec(
                    f"{parent}.{part}", list(spec.submodule_search_locations)
                )
    except Exception:  # noqa: BLE001  # a broken path entry or install = missing
        return False
    return spec is not None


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
    *,
    optional: bool,
    stream: object,
) -> ChildNative | None:
    """The object in a decoder child. When no child can start: ``None`` for an
    ``optional`` speed-up, which then cannot run (the handler decodes in Python, as
    when ``call.speedup()`` gives ``None``), else ``ResourceUnavailableError``."""
    codec = NATIVE_PREFIX + path
    unless_none = floor == "known_crashes"
    reason = decoder_child_unavailable_reason(path)
    if reason is not None:
        if optional:
            _no_child(codec, reason)
            return None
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
            stream=stream,
        )
    except DecoderChildStartError as exc:
        if optional:
            _no_child(codec, exc)
            return None
        raise isolation_error(
            str(exc), setting, isolated_unless_none=unless_none
        ) from exc
    return ChildNative(child)


def _no_child(codec: str, reason: object) -> None:
    """Log why an optional speed-up falls back to Python, as core's kernels do."""
    logs.streams.debug(
        "%s cannot run in a decoder process (%s), so the handler decodes in Python",
        codec,
        reason,
    )


class _FloorChild(DecoderChild):
    """A child for an object whose floor is ``known_crashes``: only
    ``ProcessIsolation.NONE`` runs it in this process, which the advice names."""

    isolated_unless_none = True


class ChildNative:
    """A package codec's native object in a decoder child: each method call goes to
    the child, except one whose answer archivey kept (:meth:`keep_answer`), which is
    answered here, after a panic too; ``eof`` and ``needs_input`` come from the last
    reply, and ``unused_data`` and ``unconsumed_tail`` from the parent's copy of the
    input.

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
        # Answers of argument-less methods archivey already asked for, by name
        # (:meth:`keep_answer`).
        self._kept: dict[str, Any] = {}

    def keep_answer(self, name: str, answer: Any) -> None:
        """Answer later ``name()`` calls with a copy of ``answer`` here, without a
        round trip to the child. For ``libraries_used``, whose answer
        ``CodecCall.native`` documents as fixed once the object is built."""
        self._kept[name] = answer

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._kept:
            kept = self._kept[name]
            return lambda: copy.copy(kept)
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
