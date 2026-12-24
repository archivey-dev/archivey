"""Internal password candidate resolution for encrypted archive units.

The caller's ``password=`` (a value, a list, or a provider callable) becomes one
:class:`_PasswordCandidates` per reader. A backend that meets an encrypted unit (a
member, a 7z folder, an encrypted header) calls :meth:`_PasswordCandidates.attempt`
with a ``decrypt`` callable; ``attempt`` tries the passwords in order, promotes the one
that works so later units try it first (unless a confirmation probe keeps an
unconfirmed one out), and raises one ``EncryptionError`` when none does. The module
also holds the marks a backend puts on an ``EncryptionError``: the wrong-password mark
keeps a confirmed wrong-password message when the candidates run out, and the
unverified-data mark tells the link-target report that a wrong password and damaged
data are both still possible.
"""

from __future__ import annotations

import array
import threading
from collections.abc import Callable, Container, Iterator, Sequence as ABCSequence
from contextlib import AbstractContextManager, nullcontext
from contextvars import ContextVar
from typing import TypeGuard, TypeVar

from archivey.config import PasswordInput, PasswordProvider, PasswordRequest
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    EncryptionError,
    _UsageTypeError,
    _UsageValueError,
)
from archivey.internal.callback_scope import user_callback
from archivey.internal.caller_stop import ProviderStop, without_stop_iteration
from archivey.internal.streams.callers_source import mark_source_callback
from archivey.types import ArchiveMember

_T = TypeVar("_T")

# How many answers in a row the provider may repeat for one unit before it is taken to
# have no more. Structural, not a resource bound: a repeat costs one provider call and
# no decrypt, and only the provider's own repeats count, so no archive and no keyring
# length can reach it. It exists to end a provider stuck on one answer (a constant
# ``lambda request: "secret"``) while letting a person re-type a password they think
# they mistyped. Three lets them repeat twice and still be asked.
_MAX_CONSECUTIVE_OWN_REPEATS = 3

# The provider call running in this context, if any. The reentry check reads it as
# well as the thread: a provider that hands reader work to a helper thread which
# carries its context (``asyncio.to_thread``, ``contextvars.copy_context().run``, a
# thread that inherits context) is still recognized as reentering.
_PROVIDER_CALL: ContextVar[object | None] = ContextVar(
    "archivey_password_provider_call", default=None
)


class _PasswordCandidatesExhausted(EncryptionError):
    """Internal marker: candidate decrypts failed or no candidate was supplied.

    An exception the provider itself raises, an ``EncryptionError`` included, never
    reaches the code that catches this one (``ProviderStop``), so a backend can
    customize true candidate exhaustion without rewriting a provider-side failure.
    """

    def __init__(
        self, message: str, *, last_error: EncryptionError | None = None
    ) -> None:
        super().__init__(message)
        self.last_error = last_error


# Set on an ``EncryptionError`` by :func:`wrong_password_error`. An attribute, not a
# subclass, so the exception a caller catches, prints and names stays a plain
# ``EncryptionError`` (the error-handling spec's hierarchy has no private classes).
_WRONG_PASSWORD_MARK = "_archivey_wrong_password"


def wrong_password_error(message: str) -> EncryptionError:
    """Build the ``EncryptionError`` a backend raises when a password check fails.

    ``attempt`` keeps this message on exhaustion ("Wrong password for this ZIP
    member") and replaces any other ``EncryptionError`` text with a generic one. The
    decision reads the mark, not the wording, so rewording a backend's message cannot
    change what exhaustion reports. ``tests/test_password.py`` fails on an
    ``EncryptionError`` whose literal or f-string message says the password is wrong
    and that does not carry the mark.
    """
    error = EncryptionError(message)
    setattr(error, _WRONG_PASSWORD_MARK, True)
    return error


def is_wrong_password(error: BaseException | None) -> TypeGuard[EncryptionError]:
    """Whether ``error`` came from :func:`wrong_password_error`."""
    return (
        isinstance(error, EncryptionError)
        and getattr(error, _WRONG_PASSWORD_MARK, False) is True
    )


# Set on an ``EncryptionError`` by :func:`unverified_data_error` or
# :func:`mark_unverified_data`, as the wrong-password mark above is.
_UNVERIFIED_DATA_MARK = "_archivey_unverified_data"


def unverified_data_error(message: str) -> EncryptionError:
    """The ``EncryptionError`` for data that failed integrity under an unconfirmed password.

    Raised where nothing could confirm the password before the data was decrypted
    (ZipCrypto's one check byte, RAR 2.9-4's absent check), so the password may be
    wrong or the member damaged. A plain ``EncryptionError`` to the caller; the link
    target report reads the mark (``password_or_damage``), so it does not report a
    damaged target as a missing password.
    """
    error = EncryptionError(message)
    setattr(error, _UNVERIFIED_DATA_MARK, True)
    return error


def mark_unverified_data(error: EncryptionError) -> None:
    """Mark ``error``: its data failed its check under a password nothing confirmed."""
    setattr(error, _UNVERIFIED_DATA_MARK, True)


def is_unverified_data_error(error: BaseException) -> bool:
    """Whether ``error`` carries the mark (see :func:`mark_unverified_data`)."""
    return getattr(error, _UNVERIFIED_DATA_MARK, False) is True


def _to_bytes(password: str | bytes) -> bytes:
    """``password`` as the bytes every backend consumes.

    A ``str`` from ``sys.argv`` or ``os.fsdecode`` carries each byte that was not
    UTF-8 as a lone surrogate (``--password $'\\xe9'`` is ``'\\udce9'``);
    ``surrogateescape`` gives back the bytes the user typed, as ``os.fsencode``
    does, and a backend then judges them like any other ``bytes`` password. A lone
    surrogate outside that range stands for no byte and no character.
    """
    if isinstance(password, bytes):
        return password
    try:
        return password.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError:
        raise _UsageValueError(
            "The password contains a lone surrogate code point, which is neither "
            "text nor an escaped byte, so it cannot be encoded for any archive format."
        ) from None


def _describe_type(value: object) -> str:
    """Name the type of a password-shaped value for a usage error, never the value.

    ``describe_value`` prints the ``repr``, and a value passed as a password is
    likely to be one in the wrong type (a ``bytearray`` read from a keyring), so a
    message that echoes it would put the password into a log or a traceback.
    """
    if isinstance(value, type):
        return f"the {value.__name__} class itself"
    return f"a value of type {type(value).__name__}"


class _PasswordCandidates:
    """Per-archive password state: known-good list, remaining candidates, optional provider.

    Under ``MemberStreams.CONCURRENT`` the known-good snapshot/promotion and provider
    callback are synchronized: the provider is invoked with none of this class's locks
    held, one call at a time per reader (a reader's listing finalization may still hold
    its walk lock, which ``ProviderAwareRLock`` guards against the provider's own
    waits); a second thread waits for the first call to return. Reentry from inside
    the provider raises ``ArchiveyUsageError`` when it comes from the provider's own
    thread or from a thread carrying its context; a helper thread with neither cannot
    be told apart from an independent worker, so it waits, and a provider that blocks
    on such a thread deadlocks. Concurrent first-touch may call the provider /
    attempt a candidate more than once — promotion still converges.
    """

    __slots__ = (
        "_candidates",
        "_known_good",
        "_provider",
        "_provider_owner",
        "_provider_turn",
        "_state_lock",
    )

    def __init__(
        self,
        *,
        candidates: ABCSequence[bytes] = (),
        provider: PasswordProvider | None = None,
    ) -> None:
        self._known_good: list[bytes] = []
        # Immutable static list: callers cannot mutate our candidate order after open.
        self._candidates: tuple[bytes, ...] = tuple(candidates)
        self._provider = provider
        self._state_lock = threading.Lock()
        # The running provider call's thread and token, or None. Identified rather
        # than counted: a count cannot tell a provider calling back into archivey (a
        # deadlock if it waited, so refused) from a second worker that needs the
        # provider at the same moment (a correct program, so it waits).
        self._provider_turn = threading.Condition(threading.Lock())
        self._provider_owner: tuple[int, object] | None = None

    @classmethod
    def from_input(cls, password: PasswordInput) -> _PasswordCandidates:
        """Validate the caller's ``password=`` and build the reader's state from it."""
        if password is None:
            return cls()
        if isinstance(password, (str, bytes)):
            return cls(candidates=[_to_bytes(password)])
        if isinstance(password, (bytearray, memoryview, array.array)):
            # These buffers are ``ABCSequence``s of ints, so the loop below would take
            # each element as a candidate and report the first as a wrong-typed item.
            # The documented type is str or bytes; a buffer is refused as one value.
            raise _UsageTypeError(
                f"password= takes a str or bytes, not a {type(password).__name__}. "
                f"Pass bytes(password) instead."
            )
        if isinstance(password, ABCSequence) and not isinstance(password, (str, bytes)):
            candidates_list: list[bytes] = []
            for item in password:
                if not isinstance(item, (str, bytes)):
                    raise _UsageTypeError(
                        f"password= sequence items must be str or bytes, but one was "
                        f"{_describe_type(item)}."
                    )
                candidates_list.append(_to_bytes(item))
            return cls(candidates=candidates_list)
        if not callable(password):
            # Refused here, at open(), rather than stored as a provider: `password=0`
            # would otherwise surface at the first encrypted member as `'int' object
            # is not callable` — a raw TypeError, from a call the caller never wrote,
            # about an argument they passed several operations earlier.
            raise _UsageTypeError(
                f"password= takes a str, bytes, a sequence of those, a provider "
                f"callable, or None, but got {_describe_type(password)}."
            )
        return cls(provider=password)

    def has_passwords(self) -> bool:
        with self._state_lock:
            return bool(
                self._known_good or self._candidates or self._provider is not None
            )

    def has_concrete_passwords(self) -> bool:
        """Whether the caller gave a password value (a str, bytes or a list of them).

        A provider callable alone does not count: it offers a password only if asked,
        so a format that never asks has not been given one.
        """
        with self._state_lock:
            return bool(self._known_good or self._candidates)

    def has_provider(self) -> bool:
        """Whether a provider callable can be asked once the static candidates fail."""
        with self._state_lock:
            return self._provider is not None

    def is_ambiguous(self) -> bool:
        """Whether a weak password check needs confirmation before accepting a result.

        Duplicate static values count once. A provider is always potentially ambiguous:
        it is intentionally lazy and may return another value after a failed candidate,
        so a backend cannot soundly assume that its first answer is the only one.
        """
        with self._state_lock:
            distinct = set(self._known_good) | set(self._candidates)
            return len(distinct) > 1 or self._provider is not None

    def iter_provider_answers(
        self, member: ArchiveMember | None, tried: Container[bytes]
    ) -> Iterator[bytes]:
        """Yield the provider's answers for one unit that are not in ``tried``.

        Every password in ``tried`` has already failed for this unit, so an answer found
        there is skipped rather than decrypted again (that would re-run an expensive
        decrypt or key derivation), and the provider is asked again with the next
        ``attempt``. Skipping must not end the loop: a provider that leads with a
        password it already knows, often the one an earlier unit promoted to known-good,
        may have the right one next.

        A provider's own repeat is skipped the same way and does not end the loop on its
        own: a person at a prompt may type a password again because they think they
        mistyped it, or forgot they already gave it, and should be asked again. The loop
        ends when the provider returns ``None``, or after
        ``_MAX_CONSECUTIVE_OWN_REPEATS`` answers in a row that it had already given for
        this unit. A provider stuck on one answer stops on its fourth call with one
        decrypt, while a provider walking a list of any length is never cut off.
        Termination depends only on the provider's answers, not on the caller updating
        ``tried``.
        """
        answered: set[bytes] = set()
        own_repeats = 0
        attempt = 1
        while self._provider is not None:
            password = self._call_provider(member, attempt)
            attempt += 1
            if password is None:
                return
            if password in answered:
                own_repeats += 1
                if own_repeats >= _MAX_CONSECUTIVE_OWN_REPEATS:
                    return
                continue
            own_repeats = 0
            answered.add(password)
            if password in tried:
                continue
            yield password

    def _call_provider(
        self, member: ArchiveMember | None, attempt: int
    ) -> bytes | None:
        """One provider call, with the turn-taking and reentry guard.

        A password loop belongs in ``iter_provider_answers``, which skips an
        answer already tried and stops when the provider keeps repeating itself.
        """
        assert self._provider is not None
        me = threading.get_ident()
        token = object()
        with self._provider_turn:
            owner = self._provider_owner
            if owner is not None and (
                owner[0] == me or _PROVIDER_CALL.get() is owner[1]
            ):
                raise ArchiveyUsageError(
                    "Password provider reentered a password-requiring operation on the "
                    "same archive reader. Return a password (or None) without calling "
                    "back into archivey from the provider."
                )
            # Another thread's provider call is running: wait for it rather than
            # refuse, so callbacks stay serialized (reader-concurrency).
            while self._provider_owner is not None:
                self._provider_turn.wait()
            self._provider_owner = (me, token)
        context_token = _PROVIDER_CALL.set(token)
        try:
            # Provider runs with none of this class's locks held, as the caller's code
            # (a reader's walk lock may be held: see the class docstring).
            with user_callback():
                raw = self._provider(PasswordRequest(member=member, attempt=attempt))
        except Exception as exc:  # noqa: BLE001 - carried, raised below
            # The caller's own exception, carried past every recovery to the public
            # call (``caller_stop``): ``input()`` and ``getpass()`` raise ``EOFError``
            # at Ctrl-D, which a decoder raises for a cut stream too.
            # Rebinds ``exc``: a new name would outlive this arm and keep its frame
            # alive.
            exc = without_stop_iteration(exc)
            mark_source_callback(exc)
            if (
                isinstance(exc, ArchiveyError)
                and member is not None
                and exc.member_name is None
            ):
                exc.member_name = member.name
            raw, stop = None, ProviderStop(exc)
        else:
            stop = None
        finally:
            _PROVIDER_CALL.reset(context_token)
            with self._provider_turn:
                self._provider_owner = None
                self._provider_turn.notify()
        if stop is not None:
            try:
                raise stop
            finally:
                # Or this frame and the exception would hold each other.
                del stop
        if raw is None:
            return None
        if not isinstance(raw, (str, bytes)):
            # Checked here because the provider is the caller's code running inside
            # ours: without this, its return value would reach the cipher and fail
            # as `TypeError: a bytes-like object is required`, naming neither the
            # provider nor the password.
            raise _UsageTypeError(
                f"The password provider returned {_describe_type(raw)}; it must "
                f"return a str, bytes, or None."
            )
        return _to_bytes(raw)

    def in_provider_call_on(self, thread_ident: int | None) -> bool:
        """Whether this context is inside this reader's provider call, and that call
        runs on ``thread_ident``.

        A wait for an operation that thread owns (its listing, its member open) would
        then wait for the provider that is waiting for it: the caller raises
        ``ArchiveyUsageError`` instead. True on the provider's own thread, and on a
        thread that carries the provider call's context.
        """
        if thread_ident is None:
            return False
        with self._provider_turn:
            owner = self._provider_owner
        if owner is None or owner[0] != thread_ident:
            return False
        return threading.get_ident() == owner[0] or _PROVIDER_CALL.get() is owner[1]

    def record_success(self, password: bytes) -> None:
        """Move ``password`` to the front of the known-good list, so the next unit
        tries it first."""
        with self._state_lock:
            if password in self._known_good:
                self._known_good.remove(password)
            self._known_good.insert(0, password)

    def iter_candidates(self) -> Iterator[bytes]:
        """Yield passwords to try for one encrypted unit (known-good, then candidates)."""
        with self._state_lock:
            snapshot = (*self._known_good, *self._candidates)
        seen: set[bytes] = set()
        for password in snapshot:
            if password not in seen:
                seen.add(password)
                yield password

    def attempt(
        self,
        member: ArchiveMember | None,
        decrypt: Callable[[bytes], _T],
        *,
        on_failure: Callable[[bytes, Exception], EncryptionError | None] | None = None,
        promote: Callable[[_T], bool] | None = None,
        settled: Callable[[_T], bool] | None = None,
        settle: Callable[[bytes, _T], _T] | None = None,
        first: bytes | None = None,
        first_settles: bool = False,
        first_competes: bool = False,
        allow_provider: bool = True,
        unguarded: Callable[[], AbstractContextManager[object]] | None = None,
    ) -> _T:
        """Try passwords in order; consult the provider after static candidates fail.

        This is the password loop: the built-in readers call it directly or through
        ``attempt_with_confirm``, and a plugin's ``NeedsPassword`` request through
        ``resolve_request``. The one exception is ZIP's STORED ZipCrypto members
        (``ZipReader._open_stored_confirmed``): their survivors share one CRC pass, so
        that reader runs its own loop over ``iter_provider_answers``, with the same
        rules (every provider answer is checked against the member's CRC-32).

        ``decrypt`` must return a non-``None`` value on success: ``attempt`` uses
        ``None`` as its "wrong password, try the next candidate" sentinel, so a
        decrypt callable that returned ``None`` for a valid password would be treated
        as a failure and retried. Decrypt / key derivation runs outside password-state
        locks; only promotion and provider reentry bookkeeping take the locks.

        A successful password is promoted to known-good unless ``promote`` says
        otherwise for its result. A confirmation probe uses this to accept a candidate
        that survived without a deciding signal while keeping it out of known-good,
        where it would be tried first for every later unit.

        ``first`` is a password to try before all others: the one that won the same
        unit before (a plugin request's saved winner). A ``settled`` result wins at
        once. An unsettled one wins on ``decrypt`` alone, unless ``first_settles`` says
        that its earlier win needed ``settle`` too, in which case it is settled again;
        that is the replacement of a stream already unlocked, which must not change
        password. With ``first_competes`` (a fresh open of the unit) an unsettled
        result is instead the first survivor below, so a password another unit has
        confirmed since can still beat it. If it fails, the loop goes on without it.

        Without ``settled``, the first candidate ``decrypt`` accepts wins. With it, a
        result ``settled`` approves (a confirmed password) wins at once, and one it
        does not (a candidate that only survived a bounded probe) is set aside while
        the rest of the static candidates are probed:

        - **No survivor:** the provider is consulted, as without ``settled``.
        - **One survivor:** with no provider to ask, or no ``settle``, it wins: every
          other candidate was rejected, and the read's own check reports a wrong one.
          With a provider it is settled as several are, so a wrong one leads to the
          provider instead.
        - **Several:** ``settle(password, result)`` runs the full check on each in
          order. The first settled result wins; one that raises ``EncryptionError``
          is rejected. When none settles, the first that was not rejected wins, and
          when all were rejected the provider is consulted.

        The provider's answers are not gathered this way: it is asked one password at
        a time, and its first answer that ``decrypt`` accepts and, when it is not
        ``settled`` and there is a ``settle``, that ``settle`` does not reject, wins.
        With ``allow_provider=False`` (a replacement open inside a read) the provider
        is not asked. Each provider call runs inside ``unguarded()`` when given, which
        lets go of the caller's guards for it.
        """
        last_error: EncryptionError | None = None
        tried: set[bytes] = set()

        def note_failure(password: bytes, exc: EncryptionError) -> None:
            nonlocal last_error
            last_error = exc
            if on_failure is not None:
                mapped = on_failure(password, exc)
                if mapped is not None:
                    last_error = mapped

        def accept(password: bytes, result: _T) -> _T:
            if promote is None or promote(result):
                self.record_success(password)
            return result

        def try_password(password: bytes) -> _T | None:
            tried.add(password)
            try:
                return decrypt(password)
            except EncryptionError as exc:
                note_failure(password, exc)
                return None

        def settle_one(password: bytes, result: _T) -> _T | None:
            assert settle is not None
            try:
                return settle(password, result)
            except EncryptionError as exc:
                note_failure(password, exc)
                return None

        def needs_settle(result: _T) -> bool:
            return settle is not None and settled is not None and not settled(result)

        survivors: list[tuple[bytes, _T]] = []
        if first is not None:
            result = try_password(first)
            if result is not None:
                if settled is None or settled(result):
                    return accept(first, result)
                if first_competes:
                    survivors.append((first, result))
                elif not (first_settles and needs_settle(result)):
                    return accept(first, result)
                else:
                    full = settle_one(first, result)
                    if full is not None:
                        return accept(first, full)

        for password in self.iter_candidates():
            if password in tried:
                continue
            result = try_password(password)
            if result is None:
                continue
            if settled is None or settled(result):
                return accept(password, result)
            survivors.append((password, result))

        provider_left = allow_provider and self.has_provider()
        if survivors and (
            settle is None or (len(survivors) == 1 and not provider_left)
        ):
            return accept(*survivors[0])
        fallback: tuple[bytes, _T] | None = None
        for password, result in survivors:
            full = settle_one(password, result)
            if full is None:
                continue
            if settled is not None and settled(full):
                return accept(password, full)
            if fallback is None:
                fallback = (password, full)
        if fallback is not None:
            return accept(*fallback)

        if allow_provider:
            answers = self.iter_provider_answers(member, tried)
            while True:
                with nullcontext() if unguarded is None else unguarded():
                    password = next(answers, None)
                if password is None:
                    break
                result = try_password(password)
                if result is None:
                    continue
                if not needs_settle(result):
                    return accept(password, result)
                full = settle_one(password, result)
                if full is not None:
                    return accept(password, full)

        # ``last_error`` is set only for a password that was tried, so with nothing
        # tried (no candidate, no provider answer) the message asks for a password.
        if not tried:
            message = "Password required to read this encrypted member"
        elif is_wrong_password(last_error):
            message = last_error.message
        else:
            message = "Password(s) rejected for this encrypted member"
        exhausted = _PasswordCandidatesExhausted(message, last_error=last_error)
        if last_error is not None:
            raise exhausted from last_error
        raise exhausted
