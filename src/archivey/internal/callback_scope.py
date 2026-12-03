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

The module also says whose refusal an exception is, for code that recovers from
archivey's own limits (:func:`is_own_refusal`): :func:`own_refusal` stamps a refusal of
archivey's shared listing and decoder limits with the refusal stamp of the reader
whose limits made it (``NestDraws.refusal_stamp``: one per reader the caller opens,
shared with the readers archivey opens inside it). Marks on an exception
(:func:`set_mark`) are kept in its own ``__dict__``, read and written without any
attribute hook of its type, so a caller's exception propagates as itself (review C14, C17 on #1889).
"""

from __future__ import annotations

import threading
from types import TracebackType
from typing import TypeVar

_local = threading.local()

_E = TypeVar("_E", bound=BaseException)

# Set on an exception that left a caller's callback (:class:`user_callback`).
_FROM_USER_CALLBACK = "_archivey_raised_by_user_callback"
# Set on a refusal of archivey's shared limits, to the reader whose limits made it
# (:func:`own_refusal`).
_OWN_REFUSAL = "_archivey_own_refusal"


# BaseException's own ``__dict__`` slot: reading it through this descriptor runs no
# code of the exception's type, not even a ``__dict__`` the type redefines (review C17
# on #1889).
_EXCEPTION_DICT = BaseException.__dict__["__dict__"]


def _marks(exc: BaseException) -> dict[str, object]:
    """The exception's ``__dict__``, read without any attribute hook of its type."""
    return _EXCEPTION_DICT.__get__(exc, BaseException)


def has_mark(exc: BaseException, mark: str) -> bool:
    """Whether :func:`set_mark` marked ``exc`` with ``mark``."""
    # The unbound ``dict`` method: no method of a ``dict`` subclass the exception's
    # ``__dict__`` may be runs either (review K15 on #1889).
    return dict.get(_marks(exc), mark) is True


def set_mark(exc: BaseException, mark: str) -> None:
    """Mark ``exc`` with ``mark``, an attribute name, in its ``__dict__``, without
    calling any attribute hook of its type."""
    dict.__setitem__(_marks(exc), mark, True)


def own_refusal(exc: _E, owner: object | None) -> _E:
    """Stamp ``exc``, a ``ResourceLimitError`` that one of archivey's shared limits
    raises (the listing limits, the decoder bomb guard, the nest totals, a TAR
    member's header budget), with ``owner``, the refusal stamp of the reader whose
    limits refused (``NestDraws.refusal_stamp``), and return it
    (:func:`is_own_refusal`). The stamp is a bare token, so the exception still
    pickles and copies (review K16 on #1889). A pickled or deep-copied exception
    holds a new token and is no longer the reader's own; a shallow ``copy.copy``
    holds the same token and stays the reader's own (review C26). With no ``owner``
    (a limit checked outside any reader's nest) nothing is stamped, so no recovery
    takes it for its own."""
    if owner is not None:
        dict.__setitem__(_marks(exc), _OWN_REFUSAL, owner)
    return exc


def is_own_refusal(exc: BaseException, owner: object) -> bool:
    """Whether ``exc`` is a refusal that the limits of the reader whose refusal
    stamp is ``owner`` made (:func:`own_refusal`): the only exception that code
    recovering from its reader's limits recovers from. Anything else is not,
    whatever its type and whatever path it took: a ``ResourceLimitError`` a
    caller's code made, a limit a codec raises itself (archivey's or a plugin's),
    and a real refusal of another reader, of this nest or another, that a callback,
    a logging handler, a stream or a file system passes on (review C11, C13, C18,
    C21, C23, C24, C27 on #1889). An exception that left a caller's callback
    (:class:`user_callback`) is never the reader's own either, even one stamped
    with ``owner``: an exception out of a callback stops the operation (C25)."""
    marks = _marks(exc)
    return (
        owner is not None
        and dict.get(marks, _OWN_REFUSAL) is owner
        and dict.get(marks, _FROM_USER_CALLBACK) is not True
    )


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
            # Whatever it is, the caller's callback raised it, and an exception out
            # of a callback stops the operation (``on_diagnostic`` in the errors
            # page), even a refusal of the reader's own nest (review C25 on #1889).
            set_mark(exc, _FROM_USER_CALLBACK)
