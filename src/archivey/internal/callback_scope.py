"""Whether this thread is running a caller's callback, and how deeply nested.

A library-internal open window (``ReaderState.begin_internal_opens``, the first-touch
link-data read) exempts the library's own stream opens from the live-stream gate. It
gives admission nothing: a pass, a worker call or a peek never looks at the window, so
code the library runs inside it that is not its own (a callback, an application's
logging handler) is refused as re-entry like any other call.

As a second guard, each dispatch site of a caller's callback (``on_diagnostic``,
``on_source_read``, the password provider, ``extract_all(on_progress=, filter=)``)
runs it inside :func:`user_callback`. A window records the depth it was entered at and
is active only at that depth, so a callback does not pass the gate either, while a
window that the callback's own calls open (a reader the callback opens) still works.

An application's logging handler runs in the same scope: the loggers in
:mod:`archivey.internal.logs` hand their records to the handlers inside
:class:`user_callback` (review C13 on #1889).

:class:`user_callback` also marks an exception that left the caller's code
(:func:`raised_by_callback`), for code that recovers from archivey's own limits. Marks
on an exception (:func:`set_mark`) are kept in its own ``__dict__``, read and written
without its type's attribute hooks, so a caller's exception that overrides them
propagates as itself (review C14 on #1889).
"""

from __future__ import annotations

import threading
from types import TracebackType

_local = threading.local()

# Set on an exception that left a caller's callback (:func:`raised_by_callback`).
_FROM_USER_CALLBACK = "_archivey_raised_by_user_callback"


def _marks(exc: BaseException) -> dict[str, object] | None:
    """The exception's ``__dict__``, without its type's ``__getattribute__``."""
    try:
        marks = object.__getattribute__(exc, "__dict__")
    except AttributeError:
        return None
    return marks if type(marks) is dict else None


def has_mark(exc: BaseException, mark: str) -> bool:
    """Whether :func:`set_mark` marked ``exc`` with ``mark``."""
    marks = _marks(exc)
    return marks is not None and marks.get(mark) is True


def set_mark(exc: BaseException, mark: str) -> None:
    """Mark ``exc`` with ``mark``, an attribute name, in its ``__dict__``, without
    calling its type's ``__setattr__``. An exception with no ``__dict__`` is not
    marked."""
    marks = _marks(exc)
    if marks is not None:
        marks[mark] = True


def raised_by_callback(exc: BaseException) -> bool:
    """Whether ``exc`` left a caller's callback or logging handler run in
    :class:`user_callback`: it is
    the caller's, even when its type is one archivey raises itself (a
    ``ResourceLimitError``), so code that recovers from archivey's own refusals
    lets it through."""
    return has_mark(exc, _FROM_USER_CALLBACK)


def callback_depth() -> int:
    """How many caller's callbacks this thread is running, nested."""
    return getattr(_local, "depth", 0)


class user_callback:
    """Context manager: the body is a caller's callback (see the module docstring)."""

    __slots__ = ()

    def __enter__(self) -> None:
        _local.depth = getattr(_local, "depth", 0) + 1

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _local.depth -= 1
        if exc is not None:
            set_mark(exc, _FROM_USER_CALLBACK)
