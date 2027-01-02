"""The carrier for an exception a caller's callback raises, and the public boundaries
that unwrap it.

An exception that ``on_diagnostic``, a log handler, ``on_source_read`` or the password
provider raises is the caller's own stop: it ends the call that delivered it and reaches
the caller as itself (DR-0). Between the callback and the caller lie archivey's own
error boundaries, hundreds of ``except`` blocks that recover from, translate or record
archive damage. Each would take a caller's ``CorruptionError`` for damage. So the
callback's exception does not travel as itself: the dispatch site raises a
:class:`CallerStop` around it, a ``BaseException`` that no ``except Exception`` (nor any
narrower clause) catches, and the public entry point the caller called raises the
exception it carries (:func:`public_boundary`). A plugin's code in between sees the
carrier too, so a plugin's recovery leaves the stop alone as well.

Only the outermost public call on the stack unwraps: archivey's own code calls its
public methods (extraction reads its member streams, a nested listing pulls the
inner reader), and those calls must pass the carrier on. Any code of the caller's
that archivey runs is a caller too: a callback, a ``members=`` selector, the read of
a source object the caller passed. A public call it makes unwraps for it: counting
starts again at the first frame of the caller's code above the boundary, told by
its file (outside archivey, the standard library and installed packages), or at the
frame that called the callback (:func:`archivey.internal.callback_scope.user_callback`,
``caller_code``) for caller code that lives in an installed package. On a thread
archivey started nothing unwraps: the carrier is handed to the caller's thread.

Caller code that lets such a stop pass returns it into archivey's own work as
itself. Where that code is a source object (a wrapper the caller wrote around
another archive's member stream), ``ArchiveSource`` carries it again: the stop
keeps its mark (``from_source_callback``), and the source's reads and seeks raise a
marked exception in a new :class:`CallerStop` (:func:`raise_recarried`), so the
reader reading that source does not take it for damage of its own.

**A failed read of the caller's source** has the same problem and the other answer. The
caller's own object can raise ``CorruptionError`` too, and that says nothing about the
archive in it: the next read may work. An ``OSError`` from it is handled right
everywhere, so ``ArchiveSource`` raises a :class:`SourceFailure`, an ``OSError``, in its
place (:func:`raise_as_source_failure`), and the same public boundaries raise what it
carries. The exception is an error that archivey itself raised, below a wrapper that the
caller wrote around a member stream: that is damage, and it passes as it is. The public
boundaries mark each ``ArchiveyError`` they let through, which tells the two apart
(:func:`is_archiveys_own`).

**The rule for an ``except`` arm.** An arm that records damage or keeps an error to
raise later must not see a stop, and it does not. An arm whose work applies to any
exit (a note on the exception, a rewind, a seek back, closing the rest of a list)
catches ``(Exception, CallerStop)`` and writes on :func:`as_raised_to_caller`'s
result, never on the carrier, so the caller's exception gets the note.

Whether a boundary is the outermost is decided only when a carrier reaches it, by
walking the frames above it, so a call that raises nothing pays for one frame and a
``try`` block.
"""

from __future__ import annotations

import contextlib
import functools
import os
import site
import sys
import sysconfig
import threading
from collections.abc import Callable, Iterator
from types import FrameType
from typing import Any, ParamSpec, TypeVar, cast

from archivey.exceptions import ArchiveyError, ArchiveyUsageError
from archivey.internal.callback_scope import dispatcher_frame, has_mark, set_mark
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
    mark_source_callback,
    mark_source_read,
)

_P = ParamSpec("_P")
_R = TypeVar("_R")
_T = TypeVar("_T", bound=type)
_E = TypeVar("_E", bound=BaseException)


class CallerStop(BaseException):
    """Carries ``error``, raised by a caller's callback, to the public call that
    raises it as itself. Never seen by a caller: a carrier that reaches one is a
    boundary archivey missed, and its message says what it carries."""

    __slots__ = ("error",)

    def __init__(self, error: BaseException) -> None:
        super().__init__(error)
        self.error = error
        # The carrier answers the stop checks as the stop does, so code that keeps a
        # stop to raise it again (``KeptError``) keeps this one.
        mark_source_callback(self)

    @override
    def __str__(self) -> str:
        return (
            "a caller's callback raised "
            f"{type(self.error).__name__}: {self.error} "
            "(archivey failed to raise it as itself; please report this)"
        )


class ProviderStop(CallerStop):
    """A :class:`CallerStop` around what the password provider raised.

    It ends the call that asked, as any stop does. Unlike the others it is no answer
    about the archive (a prompt cancelled, a keyring out of reach), so a reader does not
    keep it: the next call asks the provider again."""

    __slots__ = ()


class SourceFailure(OSError):
    """Carries ``error``, an ``ArchiveyError`` that the caller's own source raised, to
    the public call that raises it as itself. In between it is what it means: a read of
    the source that failed, to be handled as any ``OSError`` of the source is."""

    def __init__(self, error: ArchiveyError) -> None:
        super().__init__(str(error))
        self.error = error
        mark_source_read(self)

    @override
    def __reduce__(self) -> tuple[Any, ...]:
        return (SourceFailure, (self.error,))


def as_raised_to_caller(exc: BaseException) -> BaseException:
    """The exception the caller will see for ``exc``: the one a carrier carries, or
    ``exc`` itself. For code that adds a note or a cause on the way out, or that hands
    the exception to the caller as a value."""
    return exc.error if isinstance(exc, (CallerStop, SourceFailure)) else exc


def without_carriers(exc: BaseException) -> BaseException:
    """``exc`` as the caller may see it, with no carrier that can be reached from it:
    :func:`as_raised_to_caller` of ``exc``, of each member of an exception group, and of
    each cause and context. A group with a carrier in it is built again, with its
    structure and its other members; other exceptions keep their identity."""
    shown = _with_members_shown(exc)
    seen: set[int] = set()
    left = [shown]
    while left:
        found = left.pop()
        if id(found) in seen:
            continue
        seen.add(id(found))
        if isinstance(found, BaseExceptionGroup):
            left.extend(found.exceptions)
        suppressed = found.__suppress_context__
        for link in ("__cause__", "__context__"):
            linked = getattr(found, link)
            if linked is None:
                continue
            new = _with_members_shown(linked)
            if new is not linked:
                # An error is not its own cause: its carrier can be, from the raise.
                setattr(found, link, None if new is found else new)
                found.__suppress_context__ = suppressed
            left.append(new)
    return shown


def _with_members_shown(exc: BaseException) -> BaseException:
    """:func:`as_raised_to_caller`, for the members of a group too."""
    exc = as_raised_to_caller(exc)
    if not isinstance(exc, BaseExceptionGroup):
        return exc
    members = [_with_members_shown(member) for member in exc.exceptions]
    if all(new is old for new, old in zip(members, exc.exceptions, strict=True)):
        return exc
    group = exc.derive(members).with_traceback(exc.__traceback__)
    group.__cause__, group.__context__ = exc.__cause__, exc.__context__
    group.__suppress_context__ = exc.__suppress_context__
    for note in getattr(exc, "__notes__", ()):
        group.add_note(note)
    return group


def is_interrupt(exc: BaseException) -> bool:
    """Whether ``exc`` is an interrupt (``KeyboardInterrupt``, ``SystemExit``...): not an
    ``Exception`` and not a :class:`CallerStop` carrier. For the arms that split errors
    from interrupts: a carried stop goes on the error side, to be kept and raised again.

    A ``KeyboardInterrupt`` that ``on_source_read`` raised is bare, not carried, so it
    counts as an interrupt here. That suits an arm that only puts state back. An arm
    that refuses to read on uses :func:`lost_bytes_on_interrupt`."""
    return not isinstance(exc, (Exception, CallerStop))


def lost_bytes_on_interrupt(exc: BaseException) -> bool:
    """Whether ``exc``, which stopped a forward read, may have cost bytes that nobody
    can ask for again: an interrupt (:func:`is_interrupt`) that can land between any
    two lines.

    Not a stop the caller's own callback or source raised, whatever its type (a
    ``KeyboardInterrupt`` that ``on_source_read`` raises): the layer it passed
    through keeps it and raises it again on every later read, so no read goes on
    past the lost bytes, and a refusal here would hide the caller's stop.
    """
    return is_interrupt(exc) and not from_callers_source(exc)


def release_left_held(lock: threading.Condition) -> None:
    """Let go of ``lock``, on an ``RLock``, if this thread still holds it.

    For the handler around a whole call that never starts under ``lock``. A ``with``
    does not promise a release after an interrupt: ``Condition`` enters and leaves in
    Python code, which a signal can stop with the lock taken, and on CPython 3.14 one
    can land between any lock's ``__enter__`` and its block (python/cpython#148874).
    The thread itself would not notice, and every other one would wait for good."""
    try:
        while True:
            lock.release()
    except RuntimeError:  # Not held, or not any more.
        pass


def refusal_after_interrupt(exc: BaseException) -> ArchiveyUsageError | None:
    """What every later read of a forward-only walk raises once ``exc`` stopped a read
    of it, or ``None`` if nothing was lost (:func:`lost_bytes_on_interrupt`)."""
    if not lost_bytes_on_interrupt(exc):
        return None
    return ArchiveyUsageError(
        "Cannot read on in this archive: an interrupt stopped a read part way, and "
        "nobody knows how many bytes that read took. Open the archive again."
    )


def combined(
    first: BaseException | None, second: BaseException, message: str
) -> BaseException:
    """``second`` added to ``first`` for a later raise: alone when there is no
    ``first``, a caller's stop alone with the other as a note on what it carries, else
    an ``ExceptionGroup``. A group would hide the stop from every public boundary."""
    if first is None:
        return second
    for stop, other in ((first, second), (second, first)):
        if isinstance(stop, CallerStop):
            shown = as_raised_to_caller(other)
            stop.error.add_note(f"{message}; also: {type(shown).__name__}: {shown}")
            return stop
    return BaseExceptionGroup(message, [first, second])


def raise_collected(failures: list[BaseException], message: str) -> None:
    """Raise what a cleanup loop collected, after every step ran: nothing for an empty
    list, the failure itself for one, else a group, unless a caller's stop is among
    them. A stop is raised alone, with the others as notes on what it carries: inside
    a group no public boundary would find it, and it is the call's answer anyway."""
    if not failures:
        return
    stop = next((f for f in failures if isinstance(f, CallerStop)), None)
    if stop is not None:
        for other in failures:
            if other is not stop:
                shown = as_raised_to_caller(other)
                stop.error.add_note(f"{message}; also: {type(shown).__name__}: {shown}")
        raise stop
    if len(failures) == 1:
        raise failures[0]
    raise BaseExceptionGroup(message, failures)


def without_stop_iteration(error: _E) -> _E | RuntimeError:
    """``error``, out of a caller's callback, or a ``RuntimeError`` it caused when it is a
    ``StopIteration``, as in a generator (PEP 479): raised out of one of archivey's
    iterators, it would end the caller's loop as if there were no more members."""
    if not isinstance(error, StopIteration):
        return error
    stopped = RuntimeError("a callback raised StopIteration")
    stopped.__cause__ = error
    return stopped


def carried(error: BaseException) -> BaseException:
    """What a dispatch site raises for ``error``, out of a caller's callback: an
    ``Exception`` in a :class:`CallerStop`; a ``BaseException`` that is not one
    (``KeyboardInterrupt``) as itself, which no recovery catches anyway."""
    if isinstance(error, Exception):
        return CallerStop(error)
    return error


def raise_recarried(exc: Exception) -> None:
    """Raise ``exc`` in a new :class:`CallerStop` when it carries the caller-stop mark
    (``from_source_callback``); return otherwise, for the caller to re-raise it.

    For the source's reads and seeks (``ArchiveSource``), and for detection's probe
    arms, which read a caller's stream that ``detect_format`` does not wrap in an
    ``ArchiveSource``. There a plain marked exception can only be one the caller's own
    source object let pass: archivey's own code raises a stop as the carrier, and a
    public boundary unwraps it only for caller code. Carried again, it passes the
    reader's recovery above the source."""
    if from_source_callback(exc):
        raise CallerStop(exc) from None


_ARCHIVEYS_OWN = "_archivey_raised_by_a_public_call"


def is_archiveys_own(exc: BaseException) -> bool:
    """Whether a public call of archivey raised ``exc``. An ``ArchiveyError`` from the
    caller's source without the mark was made by the caller's own code."""
    return has_mark(exc, _ARCHIVEYS_OWN)


def archiveys_own(exc: _E) -> _E:
    """``exc`` marked as archivey's own (:func:`is_archiveys_own`). For an
    ``ArchiveyError`` that archivey's own code raises below an ``ArchiveSource``, about
    the source, with no public call in between: a remote object that changed, a volume
    that ended early."""
    set_mark(exc, _ARCHIVEYS_OWN)
    return exc


def archivey_error_in(exc: BaseException) -> ArchiveyError | None:
    """The ``ArchiveyError`` the caller will see for ``exc``, for code that writes the
    archive and the member onto it: ``exc`` itself, or the one that a
    :class:`SourceFailure` carries. None for any other, a caller's stop too, which
    is raised as the caller made it."""
    if isinstance(exc, SourceFailure):
        return exc.error
    return exc if isinstance(exc, ArchiveyError) else None


def raise_as_source_failure(exc: Exception) -> None:
    """Raise ``exc``, out of a read or seek of the caller's source, in a
    :class:`SourceFailure` when it is an ``ArchiveyError`` that is not archivey's own
    (:func:`is_archiveys_own`); return otherwise."""
    if isinstance(exc, ArchiveyError) and not is_archiveys_own(exc):
        raise SourceFailure(exc) from None


def _library_dirs() -> tuple[str, ...]:
    """Where code that is not the caller's lives: archivey itself, the standard
    library and installed packages."""
    paths = sysconfig.get_paths()
    dirs = {os.path.dirname(os.path.abspath(__file__)).rsplit(os.sep, 1)[0]}
    dirs.update(paths[key] for key in ("stdlib", "platstdlib", "purelib", "platlib"))
    with contextlib.suppress(AttributeError):
        dirs.update(site.getsitepackages())
    with contextlib.suppress(AttributeError):
        dirs.add(site.getusersitepackages())
    return tuple(os.path.join(os.path.abspath(d), "") for d in dirs if d)


_LIBRARY_DIRS = _library_dirs()
# The folders of the plugin packages archivey found installed and loaded, each with a
# separator at its end: an editable install keeps its files outside the folders above.
_plugin_dirs: tuple[str, ...] = ()
_adding_plugin = threading.Lock()
_caller_files: dict[str, bool] = {}


def add_plugin_package(folder: str) -> None:
    """Count the code in ``folder``, an installed plugin package's own, as a library's:
    a stop passes its recovery as the carrier wherever the package is installed."""
    global _plugin_dirs
    folder = os.path.join(os.path.abspath(folder), "")
    with _adding_plugin:  # two threads may each load a package
        if folder not in _plugin_dirs:
            _plugin_dirs = (*_plugin_dirs, folder)
            _caller_files.clear()


def _is_caller_code(frame: FrameType) -> bool:
    """Whether ``frame`` runs the caller's own code: a file outside archivey, the
    standard library and installed packages. Library frames (``shutil``, ``io``,
    ``logging``) sit inside archivey's own calls and are never an edge."""
    filename = frame.f_code.co_filename
    known = _caller_files.get(filename)
    if known is None:
        if filename.startswith("<"):
            known = False  # frozen modules, generated code
        else:
            path = os.path.abspath(filename)
            known = not path.startswith(_LIBRARY_DIRS + _plugin_dirs)
        _caller_files[filename] = known
    return known


def _outermost(boundary: FrameType) -> bool:
    """Whether ``boundary``, a public boundary's frame, is the outermost one since the
    caller's code last called archivey: no boundary frame above it before a frame of
    the caller's code (a callback, a selector, a source object, any code of the
    caller's that archivey runs), the frame that called the innermost running
    callback, or the thread's first frame."""
    stop_at = dispatcher_frame()
    frame = boundary.f_back
    while frame is not None:
        if frame is stop_at:
            return True
        if frame.f_code is _BOUNDARY_CODE:
            return False
        if _is_caller_code(frame):
            return True
        frame = frame.f_back
    # The thread's first frame: the caller's, unless archivey started the thread.
    from archivey.internal.read_progress import on_archivey_thread

    return not on_archivey_thread()


def public_boundary(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """``fn`` as a public entry point: the outermost one on the stack raises the
    exception a :class:`CallerStop` or a :class:`SourceFailure` carries, also where the
    carrier is in an exception group or is a cause (:func:`without_carriers`). Every one
    marks an ``ArchiveyError`` that passes it as archivey's own
    (:func:`is_archiveys_own`).

    On a generator function the boundary covers only making the generator: the
    caller's loop runs its steps after the boundary returned. A generator whose steps
    can meet a stop returns :func:`each_step_public` over its steps instead
    (``ArchiveyFileSystem.walk``)."""

    @functools.wraps(fn)
    def boundary(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        try:
            return fn(*args, **kwargs)
        except BaseException as raised:
            if isinstance(raised, ArchiveyError):
                set_mark(raised, _ARCHIVEYS_OWN)
            if (
                raised.__cause__ is None
                and raised.__context__ is None
                and not isinstance(
                    raised, (CallerStop, SourceFailure, BaseExceptionGroup)
                )
            ):
                raise
            if not _outermost(sys._getframe(0)):
                raise
            # A failed close joins others in a group, or is the cause of an error.
            error = without_carriers(raised)
            if error is raised:
                del error
                raise
        # Raised outside the handler, so the carrier is not chained to it. This frame
        # joins the error's traceback, so it must not hold the error.
        try:
            raise error
        finally:
            del error

    setattr(boundary, "__archivey_public_boundary__", True)  # noqa: B010 - a mark
    return boundary


def _probe() -> None:
    return None


# The code every boundary runs: a frame running it is a public boundary's.
_BOUNDARY_CODE = getattr(public_boundary(_probe), "__code__")  # noqa: B009

# The dunder methods a caller calls on a public object.
_PUBLIC_DUNDERS = frozenset(
    {
        "__iter__",
        "__next__",
        "__enter__",
        "__exit__",
        "__contains__",
        "__len__",
        "__getitem__",
    }
)


def _wrap(value: Any) -> Any:
    """``value``, a class attribute, with its callables made public boundaries."""
    if isinstance(value, property):
        getter = value.fget
        if getter is None or getattr(getter, "__isabstractmethod__", False):
            return value
        if getattr(getter, "__archivey_public_boundary__", False):
            return value
        return property(public_boundary(getter), value.fset, value.fdel, value.__doc__)
    if isinstance(value, (staticmethod, classmethod)) or not callable(value):
        return value
    if not hasattr(value, "__code__"):
        return value
    if getattr(value, "__isabstractmethod__", False):
        return value
    if getattr(value, "__archivey_public_boundary__", False):
        return value
    return public_boundary(value)


def public_methods(
    cls: _T, *, private_too: bool = False, inherited: bool = False
) -> _T:
    """Make each public method and property ``cls`` defines a public boundary
    (:func:`public_boundary`): every name without a leading underscore, and the
    dunders a caller calls (iteration, indexing, ``with``, ``in``). With
    ``private_too``, the single-underscore names as well, for a class a framework's base
    calls through its own hooks (fsspec's ``_open``). With ``inherited``, the public
    names its base classes define and it does not, for a class whose framework base
    answers the caller itself (fsspec's ``isfile``, ``find``): each gets a boundary on
    ``cls``, so a stop from a call it makes on ``cls`` passes the base's own
    ``except Exception`` as a carrier."""
    for name, value in list(vars(cls).items()):
        if name.startswith("__"):
            if name not in _PUBLIC_DUNDERS:
                continue
        elif name.startswith("_") and not private_too:
            continue
        wrapped = _wrap(value)
        if wrapped is not value:
            setattr(cls, name, wrapped)
    if inherited:
        own = set(vars(cls))
        for base in cls.__mro__[1:]:
            if base is object:
                continue
            for name, value in list(vars(base).items()):
                if name in own or (
                    name.startswith("_") and name not in _PUBLIC_DUNDERS
                ):
                    continue
                own.add(name)
                wrapped = _wrap(value)
                if wrapped is not value:
                    setattr(cls, name, wrapped)
    return cls


_STEP_END = object()


@public_boundary
def _next_step(steps: Iterator[_R]) -> _R | object:
    """The next item of ``steps``, or ``_STEP_END``: one step as a public call."""
    return next(steps, _STEP_END)


def each_step_public(steps: Iterator[_R]) -> Iterator[_R]:
    """``steps``, a generator a public method returns, with each step a public call
    (:func:`public_boundary`): a boundary on the method covers only making the
    generator, and the caller's ``for`` loop runs every step after that."""
    while True:
        item = _next_step(steps)
        if item is _STEP_END:
            return
        yield cast("_R", item)
