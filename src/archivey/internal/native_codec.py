""":meth:`archivey.formats.CodecCall.native`: a package codec's native decoder object,
built in this process (plugin platform rulings R4, R25, R26).

The handler names the object by dotted path (``CodecHandler.native``). An exception of
a type the handler lists (``native_errors``) reaches its ``translate_exception`` as one
public ``NativeError``.
"""

from __future__ import annotations

import functools
import importlib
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

if TYPE_CHECKING:
    from archivey.formats import CodecCall


class NativeTarget:
    """A handler's :attr:`~archivey.formats.CodecHandler.native` settings, read once
    per handler class: the path, the error names, the speed-up
    modules (:attr:`~archivey.formats.CodecHandler.speedups`), and what the path
    names, imported at the first build. A stream of many small
    frames builds one object per frame, and each would otherwise read and import them
    again.

    ``load`` imports it when the module is the installed package's own, with the
    package's check of its files (``PluginPackage.load``)."""

    __slots__ = ("_built", "_load", "errors", "path", "speedups")

    def __init__(
        self,
        path: str,
        errors: frozenset[str],
        speedups: tuple[str, ...] = (),
        load: Callable[[str], Any] | None = None,
    ) -> None:
        self.path = path
        self._load = load
        self.errors = errors
        self.speedups = speedups
        self._built: Callable[..., Any] | None = None

    def build(self) -> Callable[..., Any]:
        """What :attr:`path` names, imported on first use."""
        built = self._built
        if built is None:
            load = self._load or _load_native
            built = self._built = load(self.path)
        return built

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        return (
            NativeTarget,
            (self.path, self.errors, self.speedups, self._load),
        )


def _load_native(target: str) -> Callable[..., Any]:
    """What ``"module:Name"`` (``"bz3.backends:BZ3Decompressor"``) names (``Name`` may
    be dotted)."""
    module, _, name = target.partition(":")
    found: Any = importlib.import_module(module)
    for part in name.split("."):
        found = getattr(found, part)
    return found


def build_native(
    call: CodecCall,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    *,
    optional: bool = False,
) -> Any:
    """``CodecCall.native(*args, **kwargs)``: the handler's native object, tracked
    by the call's lease when it has a ``close``, so the stream closes it.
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
        allowed = usable_speedups(native.speedups, speedups.excluded)
        if not allowed:
            return None
        kwargs = {**kwargs, "libraries": allowed}
    target = _guarded(native.build(), errors, args, kwargs, None)
    built: InProcessNative = (
        InProcessDecompressor(target, errors)
        if callable(getattr(target, "decompress", None))
        else InProcessNative(target, errors)
    )
    if optional:
        try:
            used = _note_libraries_used(call, built, kwargs["libraries"])
        except BaseException:
            # Neither returned nor on the lease yet: nothing else would close it.
            built.close()
            raise
        if not used:
            built.close()
            return None
    if built.has_close:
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
        _note_failed_imports(failed(), allowed)
    method = getattr(built, "libraries_used", None)
    if method is None:
        used = allowed
    else:
        returned = set(method())
        used = tuple(name for name in allowed if name in returned)
    speedups = speedups_of(call)
    if speedups.usage is not None and call.probe_bound is None:
        for name in used:
            speedups.usage.note_backend("library", name, speedups.label)
    return used


def usable_speedups(names: tuple[str, ...], excluded: LibrariesOff) -> tuple[str, ...]:
    """Those of ``names`` that are installed and that ``excluded`` leaves on, found
    without importing them. One that an object reported it failed to import
    (:func:`_note_failed_imports`) is left out."""
    return tuple(
        name
        for name in names
        if name not in _FAILED
        and not is_excluded_module(name, excluded)
        and module_installed(name)
    )


# The speed-ups an optional object found installed but failed to import, with why: kept
# for the process, as ``deps.LazyOptional`` keeps a failed import, so each is warned
# about once and not offered again.
_FAILED: dict[str, str] = {}


def _note_failed_imports(failed: object, allowed: tuple[str, ...]) -> None:
    """Record and warn about the libraries an object's ``libraries_failed()`` names.
    Only names the object was passed count."""
    if not isinstance(failed, Mapping):
        return
    for name, reason in failed.items():
        if name in allowed and name not in _FAILED:
            _FAILED[name] = str(reason)
            logs.streams.warning(
                "%r is installed but failed to import (%s); archivey reads as if it "
                "were absent.",
                name,
                reason,
            )


# What :func:`module_installed` found for a module not yet imported, kept for the
# process as ``deps.LazyOptional`` keeps it: a search of ``sys.path`` on every stream
# cost more than decoding a small one.
_INSTALLED: dict[str, bool] = {}


def module_installed(name: str) -> bool:
    """Whether ``name`` can be imported, found without importing anything: a dotted
    name is looked up through its packages' search paths, so no package's
    ``__init__`` runs here (it may load a native extension). Importing it, and any
    error that raises, is left to the code that uses it."""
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
            # A library message that is not UTF-8: the error is the decoder's, so it is
            # reported as one, readable.
            name, message = "RuntimeError", exc.object.decode("utf-8", "replace")
            if name not in errors:
                raise RuntimeError(message) from exc
        if name in errors:
            from archivey.formats import NativeError

            raise NativeError(name, message) from exc
        return
    if name != "PanicException":
        return
    panic = CorruptionError(f"native decoder panicked: {exc}")
    if on_panic is not None:
        on_panic(str(panic))
    raise panic from None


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

    @property
    def has_close(self) -> bool:
        """Whether the object has a ``close`` of its own to run."""
        return self._teardown is not None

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
