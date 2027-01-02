"""Errors a stream keeps and raises again on every later call.

A stream that failed keeps its error, and every later read raises it again: a
child's recorded death (``RapidgzipChildStream``), a decompressor's deferred end error
(``DecompressorStream``), the Adler-32 verdict of the zlib accelerator path
(``zlib_codec``), a member stream's content verdict and its failed lazy open
(``ArchiveStreamImpl``), a failed stream segment's decode error, raised again for a
read past where it failed (``SegmentedStream``). A reader keeps the damage its listing
ended on the same way (:func:`without_frames`). The kept instance must never be the
one raised. A raise attaches a traceback, whose frames hold the stream, and the stream
holds the instance: a cycle that only the garbage collector breaks, and until it runs,
every local of those frames stays alive, a decoder holding a leased child process
among them. ``f_back`` extends that to the caller's frames.

So a stream keeps a :class:`KeptError`: a copy that was never raised, and the first
raise's traceback as text. Each later raise is a fresh copy whose cause is an
:class:`EarlierRaise` holding that text, so a printed error shows where it was first
raised and where it was raised again, and pins no frame.

The one exception is a stop that a caller's callback raised: ``on_source_read``, and
``on_diagnostic`` as the reader keeps it (``_abandon_walk``, ``_record_once``). It is
the caller's own object, raised again with the caller's fields and identity
(:attr:`KeptError.stop`). Each raise first puts back the traceback it had when it was
kept, so a retry adds one propagation's frames to that and the traceback does not grow
with every retry. The source's reporter keeps and raises that same instance the same way.
The cost is accepted: until the stream or the reader is freed (closing it is not
enough), that traceback keeps alive the frames of the call that first raised, the
caller's locals included. Only the caller's own exception can cause it, never the
archive.
"""

from __future__ import annotations

import copy
import traceback
from dataclasses import dataclass, field
from types import TracebackType
from typing import NoReturn, TypeVar

from archivey.exceptions import EncryptionError, StreamChecksumError
from archivey.internal.caller_stop import CallerStop, carried
from archivey.internal.streams.callers_source import (
    from_callers_source,
    from_source_callback,
    from_source_read,
    mark_callers_source,
    mark_source_read,
)

_E = TypeVar("_E", bound=BaseException)


def is_failed_check(exc: BaseException) -> bool:
    """Whether ``exc`` says that a checksum over the bytes a stream decoded so far
    failed. An ``EncryptionError`` for a password that may be wrong has the failed check
    as its cause. Another error with that cause says it of a part (a zisofs block), and
    is damage: the bytes before the part are good."""
    return isinstance(exc, StreamChecksumError) or (
        isinstance(exc, EncryptionError)
        and isinstance(exc.__cause__, StreamChecksumError)
    )


def cause_of_translated(translated: BaseException, exc: BaseException) -> BaseException:
    """What to raise ``translated``, made by a translator from ``exc``, from: ``exc``,
    or the failed check that the translator gave an ``EncryptionError`` as its cause,
    since :func:`is_failed_check` knows the error by it."""
    cause = translated.__cause__
    if isinstance(translated, EncryptionError) and isinstance(
        cause, StreamChecksumError
    ):
        return cause
    return exc


class EarlierRaise(Exception):
    """The cause of an error raised again: where it was first raised, as text."""


def unraised(exc: _E) -> _E:
    """A copy of ``exc`` that has never been raised, or ``exc`` itself when its type
    cannot be rebuilt from its arguments.

    The copy is shallow, except for its notes: any other mutable attribute is shared
    with ``exc``. It has no traceback, cause or context. Every archivey error copies
    (``ArchiveyError.__reduce__``); the fallback is for a third-party type whose
    ``__init__`` takes other arguments than its ``args``. It forfeits the guarantee:
    the stream keeps the raised instance, whose traceback holds the raising frames.
    ``exc`` is not changed here, since a caller may be raising it still;
    :meth:`KeptError.raise_again` clears the traceback of what it raises, so a
    retry's traceback does not grow with every raise.
    """
    try:
        again = copy.copy(exc)
    except Exception:  # noqa: BLE001 - a type copy cannot rebuild: keep the instance
        return exc
    notes = getattr(exc, "__notes__", None)
    if again is not exc and isinstance(notes, list):
        again.__notes__ = list(notes)
    return again


def _unraised_with_causes(exc: _E) -> tuple[_E, BaseException]:
    """:func:`unraised` of ``exc`` with copies of its explicit causes, and the last
    copy of that chain. It ends before the first cause that cannot be copied."""
    again = unraised(exc)
    last: BaseException = again
    if again is not exc:
        for cause in _causes(exc):
            cause_copy = unraised(cause)
            if cause_copy is cause:
                break
            last.__cause__ = cause_copy
            last = cause_copy
    return again, last


def without_frames(raised: _E) -> _E:
    """A copy of ``raised`` that pins no frame, for an object that outlives the call.

    For an error a reader keeps and hands to the caller as a value
    (``MemberListReport.error``), where :class:`KeptError` keeps one only to raise it.
    Its causes are copies too, of the same types, so ``__cause__`` is still the
    decoder's own exception. The last of them is caused by an :class:`EarlierRaise`
    that holds the whole traceback as text, so a printed error still shows where it
    was raised. An exception that cannot be copied ends the chain there. Contexts are
    only in the text: one can be an exception the caller is handling.

    Raise :func:`copy_to_raise` of it, never the copy itself. ``raised`` is unchanged.
    """
    first_raise = EarlierRaise(
        f"first raised here:\n{''.join(traceback.format_exception(raised))}"
    )
    kept, last = _unraised_with_causes(raised)
    if kept is not raised:
        last.__cause__ = first_raise
    return kept


def drop_frames(raised: BaseException) -> None:
    """Take the frames off ``raised`` and its causes, once nothing raises it any more.

    For an error whose copy (:func:`without_frames`) serves from now on, and which the
    code that raised it may have kept too (a parser that raises it again)."""
    for exc in (raised, *_causes(raised)):
        exc.__traceback__ = None
        # Cut, not cleaned: it can be an exception the caller is handling.
        exc.__context__ = None


def _causes(exc: BaseException) -> list[BaseException]:
    """The explicit causes of ``exc``, nearest first, up to a repeat or a group, which
    holds exceptions of its own."""
    found: list[BaseException] = []
    cause = exc.__cause__
    while (
        cause is not None
        and cause is not exc
        and not isinstance(cause, BaseExceptionGroup)
        and all(cause is not seen for seen in found)
    ):
        found.append(cause)
        cause = cause.__cause__
    return found


def copy_to_raise(kept: _E) -> _E:
    """A copy of ``kept`` (:func:`without_frames`) for one raise or for one caller.

    Its causes are copies too, the text of the first raise included: a caller can raise
    a cause or add a note to it, and nothing of that may reach ``kept``."""
    return _unraised_with_causes(kept)[0]


@dataclass(frozen=True)
class KeptError:
    """An error a stream raised, kept to raise again without its frames."""

    error: BaseException
    """A copy of the error that was never raised."""

    first_raise: str
    """The first raise's traceback, its causes included, as text."""

    callers_source: bool = False
    """The error came from the caller's source or ``on_source_read``
    (:func:`~archivey.internal.streams.callers_source.from_callers_source`)."""

    source_callback: bool = False
    """The error was raised by ``on_source_read``
    (:func:`~archivey.internal.streams.callers_source.from_source_callback`)."""

    source_read: bool = False
    """A read or seek of the caller's source raised the error
    (:func:`~archivey.internal.streams.callers_source.from_source_read`)."""

    stop: BaseException | None = field(default=None, compare=False, repr=False)
    """For a stop from ``on_source_read``, the caller's own instance, raised again. A
    copy would drop fields the caller set (a slot, say), and the caller may compare
    by identity. The reporter keeps this same instance and raises it on every later
    source read (``SourceReadReporter.raise_if_stopped``)."""

    stop_traceback: TracebackType | None = field(
        default=None, compare=False, repr=False
    )
    """:attr:`stop`'s traceback when it was kept, put back before each raise: a raise
    adds its frames to the traceback already on the instance, so without the reset
    every retry would make it longer and keep more frames alive."""

    @classmethod
    def of(cls, raised: BaseException) -> KeptError:
        """Keep ``raised``, which is being raised now (its traceback so far).

        The caller's marks are read off ``raised`` here, not off the copy: a type whose
        ``__copy__`` builds a fresh instance drops them.
        """
        carrier = isinstance(raised, CallerStop)
        if carrier:
            # A caller's callback stop, on its way to the public call: kept as the
            # stop it carries, and carried again on every raise.
            raised = raised.error
        first_raise = "".join(traceback.format_exception(raised))
        callback = carrier or from_source_callback(raised)
        return cls(
            unraised(raised),
            first_raise,
            callers_source=callback or from_callers_source(raised),
            source_callback=callback,
            source_read=from_source_read(raised),
            stop=raised if callback else None,
            stop_traceback=raised.__traceback__ if callback else None,
        )

    def raise_again(self) -> NoReturn:
        """Raise a fresh copy of the error, caused by where it was first raised.

        The traceback is cleared first: a copy has none, and the instance the
        fallback keeps would otherwise gain this raise's frames every time. The local
        goes as the raise leaves, or this frame and the caller's would stay tied to
        the error.

        A stop from ``on_source_read`` is the exception: the caller's own instance is
        raised again (:attr:`stop`), with the traceback it had when it was kept, as the
        reporter raises it.
        """
        if self.stop is not None:
            raise carried(self.stop.with_traceback(self.stop_traceback))
        again = unraised(self.error)
        again.__traceback__ = None
        # Each copy carries the caller's marks again, so every boundary above raises
        # it as itself (an exception from the caller's source, parked by a decoder
        # child, is not translated).
        if self.callers_source:
            mark_callers_source(again)
        if self.source_read:
            mark_source_read(again)
        try:
            raise again from EarlierRaise(f"first raised here:\n{self.first_raise}")
        finally:
            del again
