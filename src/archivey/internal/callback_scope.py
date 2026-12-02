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

The module also says where an exception came from, for code that recovers from
archivey's own limits (:func:`is_own_refusal`): :func:`own_refusal` marks a refusal of
archivey's shared listing and decoder limits, and :class:`user_callback` marks an
exception that left a caller's callback (:func:`raised_by_callback`). Marks on an
exception (:func:`set_mark`) are kept in its own ``__dict__``, read and written without
any attribute hook of its type, so a caller's exception propagates as itself (review
C14, C17 on #1889).
"""

from __future__ import annotations

import threading
from types import TracebackType
from typing import TypeVar

_local = threading.local()

_E = TypeVar("_E", bound=BaseException)

# Set on an exception that left a caller's callback (:func:`raised_by_callback`).
_FROM_USER_CALLBACK = "_archivey_raised_by_user_callback"
# Set on a refusal of archivey's shared limits (:func:`own_refusal`).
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


def own_refusal(exc: _E) -> _E:
    """Mark ``exc``, a ``ResourceLimitError`` that one of archivey's shared limits
    raises (the listing limits, the decoder bomb guard, the nest totals, a TAR
    member's header budget), as archivey's own, and return it (:func:`is_own_refusal`)."""
    set_mark(exc, _OWN_REFUSAL)
    return exc


def is_own_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is a refusal of archivey's shared limits (:func:`own_refusal`)
    that no caller's callback passed on: the only exception that code recovering
    from archivey's limits recovers from. Anything else is not, whatever its type:
    an exception from a callback, a logging handler or the caller's own source
    stream leaves the read at once (review C11, C13, C18 on #1889), and so does a
    limit a codec raises itself, whether the codec is archivey's or a plugin's."""
    return has_mark(exc, _OWN_REFUSAL) and not raised_by_callback(exc)


def raised_by_callback(exc: BaseException) -> bool:
    """Whether ``exc`` left a caller's callback run in :class:`user_callback`: it is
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
