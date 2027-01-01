"""Lifecycle diagnostic collector and emission path.

Each detection run, reader, top-level extract and standalone stream owns one
:class:`DiagnosticCollector`. Format readers, codecs and the extraction path report a
condition by calling :meth:`DiagnosticCollector.emit`; the public ``diagnostics``
summaries are built from :meth:`DiagnosticCollector.snapshot` and
:meth:`DiagnosticScope.summary`.

The collector owns exact counts, bounded retention (aggregate + member attachments), watermark-based
ranged snapshots, per-operation scopes, policy resolution, logging/callback delivery,
and RAISE escalation.

Memory is bounded by design: the only lifetime-retained structure is ``_retained``, which
is capped at ``max_retained``. Exact counts are kept as a small fixed per-code ``Counter``.
Ranged snapshots are computed by differencing a cheap :class:`DiagnosticWatermark` (a
sequence number plus a per-code count snapshot) against the live counters, and an
operation's snapshot (a member stream's, an extraction's) comes from its
:class:`DiagnosticScope`, which its owner holds: a per-code count of its own, and a tag on
the retained entries. So nothing grows with the number of emitted diagnostics, and
a scope lives as long as its stream or a retained entry that names it.
"""

from __future__ import annotations

import itertools
import logging
import os
import secrets
import threading
from collections import Counter
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar, cast

from archivey.diagnostics import (
    _INFO_LOG_CODES,
    Diagnostic,
    DiagnosticCode,
    DiagnosticContext,
    DiagnosticGroup,
    DiagnosticPolicy,
    DiagnosticSummary,
    OnDiagnostic,
    _diagnostic_case,
    _DiagnosticCase,
    _validate_code_context,
)
from archivey.exceptions import ArchiveyUsageError, DiagnosticRaisedError
from archivey.internal import logs
from archivey.internal.callback_scope import user_callback
from archivey.internal.caller_stop import CallerStop, without_stop_iteration
from archivey.internal.streams.callers_source import mark_diagnostic_delivery
from archivey.internal.streams.kept_errors import unraised

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.types import ArchiveMember

T = TypeVar("T")

# A diagnostic's occurrence id: a per-process random prefix and a counter, about five
# times cheaper than uuid4 (0.07 s against 0.33 s for 262k ids), for an archive that
# reports a diagnostic per member. A forked child draws a new prefix (and gets a fresh
# counter and lock), so a pool's workers that share a log handler do not repeat the
# parent's ids; the public promise is only "unique within the process".
_occurrence_prefix = secrets.token_hex(6)
_occurrence_counter = itertools.count()
_occurrence_lock = threading.Lock()


def _reset_occurrence_ids_after_fork() -> None:
    global _occurrence_prefix, _occurrence_counter, _occurrence_lock
    _occurrence_prefix = secrets.token_hex(6)
    _occurrence_counter = itertools.count()
    # A lock another thread held at the fork stays held in the child for good.
    _occurrence_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_occurrence_ids_after_fork)


def new_occurrence_id() -> str:
    """A new id, unique within this process, for one diagnostic occurrence."""
    # ``next`` on a count is atomic under the GIL; the lock keeps ids unique on a
    # free-threaded build too.
    with _occurrence_lock:
        n = next(_occurrence_counter)
    return f"{_occurrence_prefix}-{n:x}"


@dataclass(frozen=True)
class DiagnosticWatermark:
    """Opaque collector position: the sequence number plus per-code counts at capture time.

    Creating one copies no diagnostics and costs no retention slots. Ranged snapshots
    difference two watermarks (or a watermark against "now"), so the collector needs no
    per-emission log to answer "what happened since here".
    """

    _sequence: int
    _total: int
    _counts: Mapping[DiagnosticCode, int]


@dataclass
class _RetainedEntry:
    """One diagnostic kept in full, tagged for ranged and scoped summaries."""

    sequence: int
    diagnostic: Diagnostic
    # The scopes open on the emitting thread, for :meth:`DiagnosticScope.summary`.
    scopes: tuple[DiagnosticScope, ...] = ()


class DiagnosticScope:
    """The emits one operation makes, whatever other threads emit meanwhile.

    A watermark answers "what happened since here" for the whole collector, so on a
    reader used from several threads it also catches the other threads' emits. A
    scope counts only the emits made on a thread while the scope is entered there
    (:meth:`DiagnosticCollector.scoped`, :meth:`DiagnosticCollector.inside`). A
    member stream enters its scope on every call, from whichever thread makes it;
    ``extract_all()`` enters one for the whole call. Scopes nest: an emit counts once
    in every scope entered on its thread, however many times that scope is entered
    (a scoped stream call inside another).
    """

    __slots__ = ("_collector", "_counts", "_total", "callback_depth", "owner")

    def __init__(self, collector: DiagnosticCollector) -> None:
        self._collector = collector
        # The reader state whose member stream this scope is, set when the reader
        # takes the stream on; ``None`` for every other scope (``extract_all()``'s
        # report scope included). Finding one on a thread's stack means the thread is
        # inside a call of that stream (``ReaderState.in_member_stream_call``).
        self.owner: object | None = None
        # How many callbacks the thread was running when the stream's call entered the
        # scope (``ReaderState.refuse_callback_read``).
        self.callback_depth = 0
        self._total = 0
        # A plain dict, not a Counter: every member stream builds a scope, and a
        # Counter costs over ten times as much to build.
        self._counts: dict[DiagnosticCode, int] = {}

    def summary(self) -> DiagnosticSummary:
        """The emits counted so far: exact counts, and those still retained."""
        with self._collector._lock:
            total = self._total
            retained = tuple(
                e.diagnostic
                for e in self._collector._retained
                if any(scope is self for scope in e.scopes)
            )
            return DiagnosticSummary(
                total_count=total,
                counts=dict(self._counts),
                retained=retained,
                dropped_count=total - len(retained),
            )


def joined_summaries(
    earlier: DiagnosticSummary, later: DiagnosticSummary
) -> DiagnosticSummary:
    """One summary of two that count different emits, ``earlier``'s emitted first."""
    if not earlier.total_count:
        return later
    if not later.total_count:
        return earlier
    counts = Counter(earlier.counts)
    counts.update(later.counts)
    return DiagnosticSummary(
        total_count=earlier.total_count + later.total_count,
        counts=dict(counts),
        retained=earlier.retained + later.retained,
    )


class _ScopeBlock:
    """The context manager :meth:`DiagnosticCollector.inside` returns."""

    __slots__ = ("_depth", "_scope", "_stack")

    def __init__(self, scope: DiagnosticScope) -> None:
        self._scope = scope
        self._stack: list[DiagnosticScope] = []
        self._depth: int | None = None

    def __enter__(self) -> DiagnosticScope:
        scope = self._scope
        self._stack = stack = scope._collector.scope_stack()
        self._depth = depth = len(stack)
        try:
            stack.append(scope)
            return scope
        except BaseException:
            # An interrupt before ``with`` took over: ``__exit__`` will not run. Only
            # what this call pushed goes: the scope may be on the stack already.
            if len(stack) > depth:
                leave_scope(stack, scope, depth)
            raise

    def __exit__(self, *exc_info: object) -> None:
        stack, depth = self._stack, self._depth
        try:
            leave_scope(stack, self._scope, depth)
        except BaseException:
            # An interrupt before ``leave_scope`` could answer it: one more try.
            if depth is not None and len(stack) > depth:
                leave_scope(stack, self._scope, depth)
            raise


def leave_scope(
    stack: list[DiagnosticScope], scope: DiagnosticScope, depth: int | None = None
) -> None:
    """Take ``scope`` off this thread's ``stack``, the last time it was entered.

    An interrupt (Ctrl-C) that lands in here is answered by one more try: a scope
    left on the stack makes every later ``close()`` of its stream look like one made
    from a callback. With ``depth``, the stack's length before the caller pushed, the
    retry runs only while the stack is still longer than that (the removal is one C
    call, so the length tells): a scope can be on the stack twice, and the second
    entry is an outer call's."""
    try:
        _leave_scope(stack, scope)
    except BaseException:
        if depth is None or len(stack) > depth:
            _leave_scope(stack, scope)
        raise


def _leave_scope(stack: list[DiagnosticScope], scope: DiagnosticScope) -> None:
    if stack and stack[-1] is scope:
        stack.pop()
        return
    for i in range(len(stack) - 1, -1, -1):
        if stack[i] is scope:
            del stack[i]
            return


@dataclass(slots=True)
class _EmitDetail:
    """What a repeat of a recorded emit returns, and whether it re-attaches it."""

    diagnostic: Diagnostic
    attached: bool


@dataclass(slots=True)
class EmitLog:
    """The emits one piece of repeatable work made, in order.

    ``DiagnosticCollector.replaying`` records into it the first time and replays it
    after. ``cases`` (each emit's code and the case of it its context reports) and
    ``raised`` (the exception an emit itself raised, by index) are what a replay
    matches and repeats. ``details`` keeps each emit's diagnostic and
    whether it was attached, for a repeat that must re-attach them, only until
    ``settle``: work whose result is kept, such as a member object a walk already
    built, carries its attachments itself and needs only the cases.
    """

    cases: list[_DiagnosticCase] = field(default_factory=list)
    raised: dict[int, BaseException] | None = None
    details: list[_EmitDetail] | None = field(default_factory=list)

    def settle(self) -> None:
        """Drop the diagnostics, keeping what a replay matches against."""
        self.details = None

    def _truncate(self, at: int) -> None:
        del self.cases[at:]
        if self.details is not None:
            del self.details[at:]
        if self.raised is not None:
            self.raised = {i: exc for i, exc in self.raised.items() if i < at} or None


@dataclass(slots=True)
class _Replay:
    """A ``replaying()`` block open on one thread: its log, and the index of the next
    recorded emit the work is expected to repeat."""

    log: EmitLog
    cursor: int = 0


class CollectorThreadState(threading.local):
    """Everything a :class:`DiagnosticCollector` keeps for one thread.

    A ``threading.local``: each thread that touches it gets its own fields, set by
    ``__init__`` on that thread's first access. Only the owning thread reads or writes
    them, so none of them needs the collector's lock.
    """

    def __init__(self) -> None:
        # The scopes entered on this thread, outermost first (``scope_stack``). A
        # member stream enters its scope on every read.
        self.stack: list[DiagnosticScope] = []
        # The sum of the open ``member_ids_from`` offsets, and how many are open.
        self.member_id_offset = 0
        self.nesting_depth = 0
        # How many ``muted()`` blocks are open.
        self.muted = 0
        # How many ``archive_reports_muted()`` blocks are open.
        self.archive_muted = 0
        # The innermost ``replaying()`` block's log and cursor; an inner block saves
        # the outer one and gives it back on exit.
        self.replay: _Replay | None = None
        # The raises the outermost ``deferring_raises()`` block holds back, or
        # ``None`` outside one.
        self.deferred: list[BaseException] | None = None
        # Inside an emit's delivery (log, callback, checkpoint): another emit here is
        # a callback driving the reader, which ``emit`` refuses.
        self.emitting = False

    def shifted(self, context: DiagnosticContext) -> DiagnosticContext:
        """``context`` with every member id it carries (``member_id``,
        ``earlier_member_id``) shifted by this thread's :meth:`member_ids_from`
        offset, so each names the member the caller sees."""
        offset = self.member_id_offset
        if not offset:
            return context
        shifted = {
            field: value + offset
            for field in _MEMBER_ID_FIELDS
            if (value := getattr(context, field, None)) is not None
        }
        if not shifted:
            return context
        # Every context with a member id field is a dataclass.
        return replace(cast(Any, context), **shifted)

    def raise_or_hold(self, exc: BaseException | None) -> None:
        """Raise ``exc``, or hold it for this thread's ``deferring_raises`` block.

        The one escalation step of every emit path. Does nothing for ``None``.
        """
        if exc is not None and not self.hold(exc):
            raise exc

    def hold(self, exc: BaseException) -> bool:
        """Hold ``exc`` for this thread's ``deferring_raises`` block, if one is open.

        A ``BaseException`` that is neither an ``Exception`` nor a ``CallerStop``
        (``KeyboardInterrupt``) is never held."""
        held = self.deferred
        if held is None or not isinstance(exc, (Exception, CallerStop)):
            return False
        held.append(exc)
        return True


class _ReplayingBlock:
    """The context manager :meth:`DiagnosticCollector.replaying` returns.

    It holds the thread-local, whose fields resolve to the thread that reads them, so
    the block must be exited on the thread that entered it, and must not span a
    ``yield`` that another thread could resume. Every caller opens and closes it in
    one plain function.
    """

    __slots__ = ("_log", "_outer", "_state")

    def __init__(self, state: CollectorThreadState, log: EmitLog) -> None:
        self._state = state
        self._log = log
        self._outer: _Replay | None = None

    def __enter__(self) -> None:
        state = self._state
        self._outer = state.replay
        state.replay = _Replay(self._log)

    def __exit__(self, *exc_info: object) -> None:
        # Give the thread back the block this one was nested in, if any (a nested
        # reader's walk inside an outer reader's step), so the outer step's later
        # emits are still recorded.
        self._state.replay = self._outer


def nothing_held() -> BaseException | None:
    """The pending-raise getter of a block that never holds anything."""
    return None


class _DeferringBlock:
    """The context manager :meth:`DiagnosticCollector.deferring_raises` returns.

    Exited on the thread that entered it, as :class:`_ReplayingBlock` is.
    """

    __slots__ = ("_held", "_state")

    def __init__(self, state: CollectorThreadState) -> None:
        self._state = state
        # This block's list when it is the outermost one; ``None`` when nested.
        self._held: list[BaseException] | None = None

    def __enter__(self) -> Callable[[], BaseException | None]:
        state = self._state
        if state.deferred is not None:
            # Nested this time, whatever an earlier entry of this object was: its
            # exit must leave the outer block's list in place.
            self._held = None
            return nothing_held
        self._held = state.deferred = []
        return self._first_held

    def _first_held(self) -> BaseException | None:
        held = self._held
        return held[0] if held else None

    def __exit__(self, *exc_info: object) -> None:
        if self._held is not None:
            self._state.deferred = None


# The context fields that name a member by its id (``CollectorThreadState.shifted``).
_MEMBER_ID_FIELDS = ("member_id", "earlier_member_id")


class DiagnosticCollector:
    """One collector per detection / reader / top-level extract / standalone stream."""

    def __init__(
        self,
        *,
        policy: DiagnosticPolicy | None = None,
        max_retained: int = 256,
        on_diagnostic: OnDiagnostic | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if max_retained < 0:
            raise ValueError("max_retained_diagnostic_references must be >= 0")
        self._policy = policy if policy is not None else DiagnosticPolicy()
        self._max_retained = max_retained
        self._on_diagnostic = on_diagnostic
        self._logger = logger if logger is not None else logs.diagnostics
        self._lock = threading.RLock()
        self._sequence = 0
        self._total_count = 0
        self._counts: Counter[DiagnosticCode] = Counter()
        # The first diagnostic of each ``DAMAGE`` code the policy does not ignore. Kept
        # apart from the retained ones, whose budget can run out (``first_damage``).
        self._first_damage: dict[DiagnosticCode, Diagnostic] = {}
        self._retained: list[_RetainedEntry] = []
        self._slots_used = 0
        # Per thread: scopes, member-id offset, muted, replay, deferred raises, and
        # whether an emit is delivering. Per thread, so another thread's emits never
        # replay, mute, shift or count as reentrancy; each thread touches only its own.
        self._local = CollectorThreadState()

    @contextmanager
    def member_ids_from(self, first: int) -> Generator[None]:
        """Number the members a nested reader reports on from ``first``, on this
        thread, while the block runs.

        A reader that reads an archive inside another one
        (``ReaderContext.open_nested``) counts its members from 0, while the outer
        listing gives them the ids after the members listed before them. A report's
        ``member_id`` is shifted by ``first`` so it names the member the caller sees.
        Blocks nest: the offsets add up, and :attr:`nesting_depth` counts the blocks
        open, so a reader made inside one knows how deep it reads.
        """
        local = self._local
        before = local.member_id_offset
        depth = local.nesting_depth
        local.member_id_offset = before + first
        local.nesting_depth = depth + 1
        try:
            yield
        finally:
            local.member_id_offset = before
            local.nesting_depth = depth

    @contextmanager
    def muted(self) -> Generator[None]:
        """Drop this thread's emits while the block runs: work repeated to reach a
        point it reached before, whose findings were all delivered then.

        For a reader reopened to reach one of its members again
        (``ReaderContext.open_nested`` from ``IndexedReader.open_member``): the emits
        on the way there are the ones the listing delivered, since its reader reads
        the same bytes the same way. An emit inside the block is not counted, retained,
        logged, called back or recorded in a :meth:`replaying` log, but it still raises
        where it would raise outside it. Blocks nest.
        """
        local = self._local
        before = local.muted
        local.muted = before + 1
        try:
            yield
        finally:
            local.muted = before

    @contextmanager
    def archive_reports_muted(self) -> Generator[None]:
        """Like :meth:`muted`, but only for emits that name no member: what they say is
        about the archive as a whole, and the listing read all of it and said it.

        For reading a member's data again through a decoder of its own, which may meet
        the end of the archive's stream a second time (``_NestedData``). What the read
        finds about the member is still delivered."""
        local = self._local
        before = local.archive_muted
        local.archive_muted = before + 1
        try:
            yield
        finally:
            local.archive_muted = before

    @property
    def nesting_depth(self) -> int:
        """How many :meth:`member_ids_from` blocks are open on this thread: how deep
        inside other archives a reader made now reads."""
        return self._local.nesting_depth

    def scope_stack(self) -> list[DiagnosticScope]:
        """This thread's entered scopes, for a caller that enters one on a hot path.

        Append the scope before the work and :func:`leave_scope` after it; that is
        what :meth:`inside` does, without the context manager object.
        """
        return self._local.stack

    def thread_state(self) -> CollectorThreadState:
        """The thread-local that holds each thread's state, scope stack (``stack``)
        included, for a reader that looks for its own scopes there without holding
        the collector."""
        return self._local

    def new_scope(self) -> DiagnosticScope:
        return DiagnosticScope(self)

    def inside(self, scope: DiagnosticScope) -> _ScopeBlock:
        """Count this thread's emits in ``scope`` while inside the block."""
        return _ScopeBlock(scope)

    def scoped(self) -> _ScopeBlock:
        """Count this thread's emits in a new :class:`DiagnosticScope` while inside.

        For a call whose result reports its own diagnostics, such as
        ``extract_all()``: on a reader opened with ``concurrent_operations=True`` other
        threads emit into the same collector meanwhile, and a watermark would hand
        their emits to this call too.
        """
        return _ScopeBlock(DiagnosticScope(self))

    def replaying(self, log: EmitLog) -> _ReplayingBlock:
        """Record this thread's emits into ``log``, or replay the ones it already holds.

        For work a reader may have to repeat, such as a random-access member walk
        started over after a failure: run each piece inside ``replaying`` with its own
        log. The first run records every emit. A repeat takes its emits from the log in
        order: nothing is counted, retained, logged or called back again, a recorded
        attachment is made to the member the repeat passes (while the log still has its
        details), and an emit that raised the first time raises the same exception
        again, so the repeat takes the path the first run took. Emits past the end of
        the log are new; they go through and are recorded. An emit whose code differs
        from the recorded one means the work is not repeating itself: the log is cut
        there, and that emit and the ones after it are recorded in its place, so the log
        always describes the latest run.

        Blocks nest on a thread (a nested reader's walk inside an outer reader's step):
        an inner block replaces the outer one while it runs and gives it back on exit,
        with the outer cursor where it was, so the outer work's later emits are still
        recorded.

        The block is a small class rather than a ``@contextmanager`` generator: a
        random-access member walk enters one per member, so on a large listing the
        generator machinery was a measurable share of the per-member cost.
        """
        return _ReplayingBlock(self._local, log)

    def call_replaying(self, log: EmitLog, work: Callable[[], T]) -> T:
        """Run ``work()`` inside :meth:`replaying` with ``log``, and return its result.

        The same block without a context manager object, for a caller that enters
        one per member of a large listing.
        """
        state = self._local
        outer = state.replay
        state.replay = _Replay(log)
        try:
            return work()
        finally:
            state.replay = outer

    def deferring_raises(self) -> _DeferringBlock:
        """Hold back this thread's emit raises until the caller can take them.

        For code that emits from the middle of a state change it cannot unwind, such as
        a decompressor stream whose decoder reports a degraded seek index halfway
        through a read. Inside the block, an emit that would raise (a ``RAISE``
        disposition, ``escalate_as``, or an ``Exception`` out of a log handler or
        ``on_diagnostic``) still counts, retains, logs and calls back, but hands the
        exception to the block instead of raising it. After a log handler's exception
        the callback is not called, and after either the emit stops there.
        :meth:`escalate_only` hands its raise over the same way.
        The block calls the yielded function once its state is consistent and raises
        what it returns, the first exception held. A block raises once: an exception
        held after the first is dropped, the occurrence behind it having been evaluated
        and, if recorded, delivered.

        Nested blocks on one thread share the outermost one's list: an inner block's
        function returns ``None``, so the raise waits for the outermost caller, the
        one whose state change encloses the others. A ``BaseException`` that is not an
        ``Exception`` (``KeyboardInterrupt``) is never held.

        A small class rather than a ``@contextmanager`` generator, for the same reason
        as :meth:`replaying`: a decompressor stream enters one on every ``read``.
        """
        return _DeferringBlock(self._local)

    @property
    def policy(self) -> DiagnosticPolicy:
        return self._policy

    @property
    def max_retained(self) -> int:
        return self._max_retained

    def first_damage(self) -> tuple[Diagnostic, ...]:
        """The first diagnostic of each ``DAMAGE`` code emitted so far, in the order
        they came. Codes the policy ignores are left out; the retention budget is not
        applied, so none is missing."""
        with self._lock:
            return tuple(self._first_damage.values())

    def watermark(self) -> DiagnosticWatermark:
        with self._lock:
            return DiagnosticWatermark(
                _sequence=self._sequence,
                _total=self._total_count,
                _counts=dict(self._counts),
            )

    def _summary_between(
        self,
        start_seq: int,
        start_total: int,
        start_counts: Mapping[DiagnosticCode, int],
        end_seq: int,
        end_total: int,
        end_counts: Mapping[DiagnosticCode, int],
    ) -> DiagnosticSummary:
        """Build a summary for the half-open range ``(start_seq, end_seq]``.

        Counts and totals are exact deltas of the two count snapshots; retained detail is
        filtered from the (bounded) retention list by sequence. The caller holds the lock.
        """
        total = end_total - start_total
        count_map: dict[DiagnosticCode, int] = {}
        for code, n in end_counts.items():
            delta = n - start_counts.get(code, 0)
            if delta:
                count_map[code] = delta
        retained = tuple(
            e.diagnostic for e in self._retained if start_seq < e.sequence <= end_seq
        )
        return DiagnosticSummary(
            total_count=total,
            counts=count_map,
            retained=retained,
            dropped_count=total - len(retained),
        )

    def snapshot(
        self, *, since: DiagnosticWatermark | None = None
    ) -> DiagnosticSummary:
        """Fresh immutable cumulative snapshot, or the delta since ``since``."""
        with self._lock:
            if since is None:
                return self._summary_between(
                    0, 0, {}, self._sequence, self._total_count, self._counts
                )
            return self._summary_between(
                since._sequence,
                since._total,
                since._counts,
                self._sequence,
                self._total_count,
                self._counts,
            )

    def emit(
        self,
        *,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
        member: ArchiveMember | None = None,
        attach_to_member: bool = False,
        logger: logging.Logger | None = None,
        escalate_as: Callable[..., BaseException] | None = None,
        escalate_kwargs: dict[str, object] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> Diagnostic:
        """Emit one diagnostic through the ordered policy matrix.

        Always increments exact counts. Under IGNORE, skips retention/log/callback.
        Under COLLECT/RAISE, retains (budget permitting), logs, and callbacks.
        Under RAISE (or when ``escalate_as`` is set), raises after delivery.

        ``escalate_as`` (e.g. :class:`~archivey.exceptions.CorruptionError` for a
        rejected TAR header) takes precedence over :class:`DiagnosticRaisedError` for the
        terminal exception after the delivery steps that ran for the disposition.

        It also raises **whatever the disposition is, ``IGNORE`` included**: it marks a
        condition the caller's policy cannot suppress, not merely a choice of exception
        type. Under ``IGNORE`` that means an exception with no log line and no callback
        behind it, only the count. A caller that wants the policy to decide should pass
        ``escalate_as`` only when the disposition is already ``RAISE``.

        ``checkpoint`` runs after delivery and before any raise this emit makes. An
        exception from it propagates in place of that raise; an exception from the
        log handler or the callback comes first and propagates unchanged. Inside
        :meth:`deferring_raises` that exception is held instead, and the emit returns
        at once: no checkpoint, no raise of its own. Either way the raise the policy
        asked for is recorded for a replay, which raises it at this emit. An emit that
        a replay repeats (:meth:`call_replaying`) does not run it: it repeats the
        first run's outcome without delivering. Inside :meth:`deferring_raises` its
        exception is not held: it propagates at once, while this emit's own raise
        would be held.
        """
        state, context = self._prepare(code, context)
        raising = code in self._policy.raise_on
        if state.muted or (
            state.archive_muted
            and member is None
            and getattr(context, "member_id", None) is None
        ):
            return self._muted_emit(
                state,
                code,
                message,
                context,
                raising,
                escalate_as,
                escalate_kwargs,
                checkpoint,
            )
        ignored = code in self._policy.ignore
        log = logger if logger is not None else self._logger

        with self._lock:
            replay = state.replay
            if replay is not None:
                replayed = self._repeat_recorded_emit(
                    replay, state, code, message, context, member
                )
                if replayed is not None:
                    return replayed
            if state.emitting:
                raise ArchiveyUsageError(
                    "Diagnostic callback/reentrancy: cannot drive another operation on "
                    "the same reader/stream while a diagnostic is being emitted."
                )
            diagnostic, attached = self._count_and_retain(
                state,
                code,
                message,
                context,
                member=member,
                attach_to_member=attach_to_member,
                ignored=ignored,
            )
            # Where this emit sits in the replay log, for a raise below to be recorded at.
            logged_at: int | None = None
            if replay is not None:
                emit_log = replay.log
                logged_at = len(emit_log.cases)
                emit_log.cases.append(_diagnostic_case(code, context))
                if emit_log.details is not None:
                    emit_log.details.append(_EmitDetail(diagnostic, attached))
                replay.cursor = logged_at + 1

        # Only the raise this emit makes is part of what a replay repeats; one out of
        # the logger or the callback, a KeyboardInterrupt included, is not. It is
        # recorded however delivery ends, so a retried walk still stops here.
        raised = _escalation(diagnostic, message, raising, escalate_as, escalate_kwargs)

        if not ignored:
            state.emitting = True
        try:
            if not ignored:
                try:
                    held = self._deliver(diagnostic, log, state)
                except BaseException:
                    _record_raise(replay, logged_at, raised)
                    raise
                if held:
                    # A deferring block holds the log's or the callback's error; as
                    # when it propagates, the rest of this emit does not run.
                    _record_raise(replay, logged_at, raised)
                    return diagnostic
            if checkpoint is not None:
                checkpoint()
            if raised is not None:
                _record_raise(replay, logged_at, raised)
                state.raise_or_hold(raised)
        finally:
            state.emitting = False

        return diagnostic

    def _prepare(
        self, code: DiagnosticCode, context: DiagnosticContext
    ) -> tuple[CollectorThreadState, DiagnosticContext]:
        """The first step of every emit path: check ``context`` fits ``code``, and
        shift its member ids by this thread's :meth:`member_ids_from` offset, so each
        names the member the caller sees. Returns this thread's state too."""
        _validate_code_context(code, context)
        state = self._local
        return state, state.shifted(context)

    def _muted_emit(
        self,
        state: CollectorThreadState,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
        raising: bool,
        escalate_as: Callable[..., BaseException] | None,
        escalate_kwargs: dict[str, object] | None,
        checkpoint: Callable[[], None] | None,
    ) -> Diagnostic:
        """An emit inside a :meth:`muted` block: nothing counted, retained, logged,
        called back or recorded for a replay. It raises as an emit outside the block
        would: a raise is control flow, not a record."""
        diagnostic = _new_diagnostic(code, message, context)
        if checkpoint is not None:
            checkpoint()
        state.raise_or_hold(
            _escalation(
                diagnostic,
                message,
                raising,
                escalate_as,
                escalate_kwargs,
            )
        )
        return diagnostic

    def _repeat_recorded_emit(
        self,
        replay: _Replay,
        state: CollectorThreadState,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
        member: ArchiveMember | None,
    ) -> Diagnostic | None:
        """Repeat the emit a :meth:`replaying` log recorded at this point, if it matches.

        Returns the recorded diagnostic (re-attached to ``member`` if it was attached
        the first time), or raises the exception the first run raised here (held
        instead for an open :meth:`deferring_raises` block, and the diagnostic
        returned). Returns ``None`` when the log holds no emit of this case of ``code``
        here: the log is cut there, and the caller records this emit as a new one. The
        caller holds the lock.
        """
        emit_log = replay.log
        at = replay.cursor
        if at >= len(emit_log.cases) or emit_log.cases[at] != _diagnostic_case(
            code, context
        ):
            emit_log._truncate(at)
            return None
        replay.cursor += 1
        if emit_log.details is not None:
            detail = emit_log.details[at]
            replayed = detail.diagnostic
            if (
                detail.attached
                and member is not None
                and replayed not in member._diagnostics
            ):
                _attach_diagnostic(member, replayed)
        else:
            # A settled log kept no diagnostic; this one is recorded nowhere.
            replayed = _new_diagnostic(code, message, context)
        if emit_log.raised is not None and at in emit_log.raised:
            # A copy (``_record_raise``). A replay re-runs the work up to this emit, so
            # the current path is where this raise happens, and it needs no cause that
            # shows the first one. (``ArchiveStreamImpl._raise_verdict`` raises a copy
            # caused by the first raise instead, because it short-circuits without
            # reaching the damage again.)
            state.raise_or_hold(unraised(emit_log.raised[at]))
        return replayed

    def _count_and_retain(
        self,
        state: CollectorThreadState,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
        *,
        member: ArchiveMember | None,
        attach_to_member: bool,
        ignored: bool,
    ) -> tuple[Diagnostic, bool]:
        """Build the diagnostic, count it here and in this thread's open scopes, and
        retain it while the budget allows.

        An ignored code is counted but not retained. A retained diagnostic is also
        attached to ``member`` when asked and a second slot is free. Returns the
        diagnostic and whether it was attached. The caller holds the lock.
        """
        self._sequence += 1
        sequence = self._sequence
        diagnostic = _new_diagnostic(code, message, context)
        self._total_count += 1
        self._counts[code] += 1
        open_scopes = state.stack
        scopes: tuple[DiagnosticScope, ...] = ()
        if open_scopes:
            scopes = tuple(open_scopes)
            if len(scopes) > 1:
                # A scope entered twice on this thread (a scoped stream call inside
                # another) counts and retains the emit once (``summary``).
                scopes = tuple({id(scope): scope for scope in scopes}.values())
            for scope in scopes:
                scope._total += 1
                scope._counts[code] = scope._counts.get(code, 0) + 1

        if ignored:
            return diagnostic, False
        if code.group is DiagnosticGroup.DAMAGE and not (
            # A link the archive records no target for, as 7-Zip writes some Windows
            # links: nothing is missing that the archive had. Not
            # ``link_target_unrecorded``, which is false for a member that turned out
            # to be a plain file flagged as a link and is listed as that file.
            code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
            and member is not None
            and member._link_target_absent
        ):
            self._first_damage.setdefault(code, diagnostic)
        if self._slots_used >= self._max_retained:
            return diagnostic, False
        self._retained.append(
            _RetainedEntry(sequence=sequence, diagnostic=diagnostic, scopes=scopes)
        )
        self._slots_used += 1
        if (
            not attach_to_member
            or member is None
            or self._slots_used >= self._max_retained
        ):
            return diagnostic, False
        _attach_diagnostic(member, diagnostic)
        self._slots_used += 1
        return diagnostic, True

    def _deliver(
        self, diagnostic: Diagnostic, log: logging.Logger, state: CollectorThreadState
    ) -> bool:
        """Log ``diagnostic`` and pass it to ``on_diagnostic``. True when an error
        was held.

        An ``Exception`` out of a log handler or the callback is marked as the caller's
        own (``mark_diagnostic_delivery``), then held for an open
        :meth:`deferring_raises` block, or raised. After a log handler's error the
        callback is not called, as when that error propagates.
        """
        code = diagnostic.code
        level = logging.INFO if code in _INFO_LOG_CODES else logging.WARNING
        try:
            # A log handler is the caller's code too: a public call it makes raises
            # its own stops as themselves (``caller_stop``).
            with user_callback():
                log.log(
                    level,
                    "%s",
                    diagnostic.message,
                    extra={
                        "diagnostic_code": code,
                        "diagnostic_occurrence_id": diagnostic.occurrence_id,
                    },
                    # The record names ``emit``, the collector's entry point, not
                    # this helper (``user_callback.__enter__`` adds no frame here).
                    stacklevel=2,
                )
            if self._on_diagnostic is not None:
                with user_callback():
                    self._on_diagnostic(diagnostic)
        except Exception as exc:  # noqa: BLE001 - carried, raised below
            # The caller's own stop: carried past every recovery to the public call
            # (``caller_stop``, S79-C15).
            # Rebinds ``exc``: a new name would outlive this arm and keep its frame
            # alive.
            exc = without_stop_iteration(exc)
            mark_diagnostic_delivery(exc)
            stop = CallerStop(exc)
        else:
            return False
        state.raise_or_hold(stop)
        return True

    def escalate_only(
        self,
        *,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
    ) -> None:
        """Evaluate ``code``'s policy and raise on ``RAISE`` — recording nothing.

        Inside a :meth:`deferring_raises` block the raise is handed to the block
        instead, which raises at most once.

        For a diagnostic that is *recorded* at most once per stream but whose policy must
        be honoured on every occurrence. Deduplication keeps the report bounded and
        readable; escalation is control flow for a caller who explicitly asked to be
        stopped, and a guard that disarms after firing once is not a guard.

        This is the rule for **every** once-per-stream code (see
        ``dev-docs/topics/diagnostics.md``), not a per-code exception. The dedup
        bookkeeping stays with the emitter, which is what knows the scope; this
        collector only knows the policy.

        Nothing is counted, retained, logged or called back, so a caller reading
        ``reader.diagnostics`` sees exactly the one record the first occurrence left. The
        raised error still carries a full :class:`Diagnostic` value describing *this*
        occurrence — the caller being stopped should see the seek that stopped them, not
        the first one. As in ``emit``, inside ``member_ids_from`` it names the member as
        the outer listing numbers it.
        """
        state, context = self._prepare(code, context)
        if code not in self._policy.raise_on:
            return
        state.raise_or_hold(
            _escalation(_new_diagnostic(code, message, context), message, raising=True)
        )


def _new_diagnostic(
    code: DiagnosticCode, message: str, context: DiagnosticContext
) -> Diagnostic:
    """A new occurrence of ``code``, with its own occurrence id."""
    return Diagnostic(
        occurrence_id=new_occurrence_id(),
        code=code,
        message=message,
        context=context,
    )


def _escalation(
    diagnostic: Diagnostic,
    message: str,
    raising: bool,
    escalate_as: Callable[..., BaseException] | None = None,
    escalate_kwargs: dict[str, object] | None = None,
) -> BaseException | None:
    """The exception a policy's ``RAISE`` makes for ``diagnostic``, or ``None``.

    An emitter's typed error (``escalate_as``, an exception class or what returns the
    exception, called with ``message``, the diagnostic's, and ``escalate_kwargs``) wins
    over the policy's standard :class:`DiagnosticRaisedError`. Made here only: the
    callers decide when it is raised, held or recorded for a replay."""
    if escalate_as is not None:
        return escalate_as(message, **(escalate_kwargs or {}))
    if raising:
        return DiagnosticRaisedError(message, diagnostic=diagnostic)
    return None


def _record_raise(
    replay: _Replay | None, logged_at: int | None, raised: BaseException | None
) -> None:
    """Record ``raised``, before it is raised, at index ``logged_at`` of the replay
    log, for a replay to raise at the same emit.

    A copy: the log outlives the call, and the raised instance's traceback would hold
    the caller's frames, with every member stream they dropped."""
    if raised is None or replay is None or logged_at is None:
        return
    if replay.log.raised is None:
        replay.log.raised = {}
    replay.log.raised[logged_at] = unraised(raised)


def _attach_diagnostic(member: ArchiveMember, diagnostic: Diagnostic) -> None:
    """Append a diagnostic to a member's attached tuple (library retention slot)."""
    current = member._diagnostics
    object.__setattr__(member, "_diagnostics", current + (diagnostic,))


def collector_from_config(config: ArchiveyConfig) -> DiagnosticCollector:
    """Build a collector from an :class:`~archivey.config.ArchiveyConfig`."""
    return DiagnosticCollector(
        policy=config.diagnostic_policy,
        max_retained=config.max_retained_diagnostic_references,
        on_diagnostic=config._on_diagnostic,
    )


def resolve_collector(collector: DiagnosticCollector | None) -> DiagnosticCollector:
    """Return ``collector``, or a throwaway collector built from library defaults.

    Used at emission sites that may not have a reader/stream-owned collector threaded
    through. What falls through to the throwaway:

    - is judged by the **library default** policy, not the caller's, so a caller on
      ``DiagnosticPolicy.STRICT`` does not get the raise it asked for;
    - never reaches ``reader.diagnostics`` or the caller's ``on_diagnostic`` callback.
      Only the log record survives.

    Codec streams get the caller's collector through ``StreamConfig.collector``, which
    :func:`~archivey.internal.streams.codecs.open_codec_stream` fills from its
    ``collector`` argument (except a stored stream source, whose codec emits nothing:
    there the collector reaches only the returned stream). A caller that builds a codec
    stream without one (the single-file reader's listing-time size probe, detection,
    direct stream tests) still lands here. Prefer passing the shared collector wherever
    one exists.

    The fallback logs at DEBUG on ``archivey.diagnostics`` with the caller's
    ``file:line`` (``stacklevel=2``). An application or test that enables DEBUG on
    that logger sees which site dropped the collector; with the default levels the
    record is not emitted.
    """
    if collector is not None:
        return collector
    logs.diagnostics.debug(
        "No diagnostic collector was passed; this emission uses a throwaway "
        "collector under the library default policy",
        stacklevel=2,
    )
    from archivey.config import DEFAULT_ARCHIVEY_CONFIG

    return collector_from_config(DEFAULT_ARCHIVEY_CONFIG)


__all__ = [
    "DiagnosticCollector",
    "DiagnosticWatermark",
    "collector_from_config",
    "resolve_collector",
]
