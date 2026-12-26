"""The mark on an exception that the caller's own source raised while a decoder read it.

A shared layer because the codec base (:meth:`StreamCodec.eof_truncation`), the
rapidgzip child, the public stream's error translation and the ``on_source_read``
reporter (which marks what the caller's callback raises) all need it.
"""

from __future__ import annotations

from archivey.internal.callback_scope import has_mark, set_mark

_FROM_SOURCE = "_archivey_raised_by_callers_source"


def from_callers_source(exc: BaseException) -> bool:
    """Whether ``exc`` came from the caller's own source, parked while a decoder read it
    (the rapidgzip child's reads), or raised by a file region's check before a call to
    the child (what reading that source would have raised; see ``file_region``).

    Such an exception is raised to the caller as itself, so a translator must leave it
    alone, including one whose types (``EOFError``) it would map for a decoder.
    """
    return has_mark(exc, _FROM_SOURCE)


def mark_callers_source(exc: BaseException) -> None:
    """Mark ``exc`` as raised by the caller's own source (see :func:`from_callers_source`)."""
    set_mark(exc, _FROM_SOURCE)


_FROM_READ = "_archivey_raised_by_a_source_read"


def from_source_read(exc: BaseException) -> bool:
    """Whether a read or seek of the caller's source raised ``exc`` in this process.

    The error boundaries raise such an exception as itself, and a decoder's stream does
    not take it for a verdict on the data: a ``zlib.error`` from a source that
    decompresses says nothing about the archive in it. Code below the boundaries that
    judges a decoder's or a codec hook's error by its type checks this first
    (``_TypedAfterSwitch``, ``_is_data_verdict``, ``_call_index_hook``). A reader's
    guard around a seek or a read at an offset that the archive gave does not: the mark
    is on what the source raises for an offset it cannot hold too, and the guard is what
    makes that an ``ArchiveyError``.

    Unlike :func:`from_callers_source`, it does not make a decoder keep the error and
    raise it again on every later read: a stall passes, and the next read goes on.
    """
    return has_mark(exc, _FROM_READ)


def mark_source_read(exc: BaseException) -> None:
    """Mark ``exc`` as raised by a read or seek of the caller's source (see
    :func:`from_source_read`)."""
    set_mark(exc, _FROM_READ)


_FROM_CALLBACK = "_archivey_raised_by_on_source_read"


def from_source_callback(exc: BaseException) -> bool:
    """Whether ``exc`` was raised by ``on_source_read``, by the password provider, or by
    ``on_diagnostic`` or a log handler while a diagnostic was delivered
    (:func:`mark_diagnostic_delivery`).

    Such an exception is also marked as the caller's own (:func:`from_callers_source`),
    so the codec translators leave it alone. This second mark is for the boundaries
    above them: the public stream's translation, the reader's, detection's probes and
    extraction's per-member handling raise it as itself. An exception the caller's
    source raised has a mark of its own (:func:`from_source_read`).
    """
    return has_mark(exc, _FROM_CALLBACK)


def mark_source_callback(exc: BaseException) -> None:
    """Mark ``exc`` as raised by ``on_source_read`` or the password provider (see
    :func:`from_source_callback`)."""
    mark_callers_source(exc)
    set_mark(exc, _FROM_CALLBACK)


def mark_diagnostic_delivery(exc: BaseException) -> None:
    """Mark ``exc``, raised by ``on_diagnostic`` or a log handler while a diagnostic was
    delivered, as the caller's own stop (see :func:`from_source_callback`).

    The same marks as ``on_source_read``'s: a diagnostic is delivered from inside a
    decoder's read, a listing or a member pass, so the exception passes the same
    boundaries, and each must raise it as itself, not translate it, stamp it or keep it
    as one member's failure.
    """
    mark_source_callback(exc)
