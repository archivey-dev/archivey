# Design: stream close rules that cost nothing on a read

## 0. Numbers

TAR, 2,000 members of 1 KiB, `stream_members()` with `read()` of each stream.
Instructions per pass by valgrind (Ir of three passes minus one, halved,
`PYTHONHASHSEED=0`, a warm `.pyc` run first). Cache misses by cachegrind with the
cache simulation on.

| | 0.5.1 | main 5e23b37 | PR 2009 head |
|---|---|---|---|
| instructions per pass | 936M | 1,128M | 954M |
| I1 misses per pass | 13.7M | | 15.6M (PR 2008 head) |
| D1 misses per pass | 12.4M | | 14.3M (PR 2008 head) |
| wall time, one runner, interleaved | 171-184 ms | 248 ms | 189-200 ms |

Bytecode operations per member against 0.5.1 at the PR 2009 head: +377. About 300 of
them are the close rules (proposal.md, table). The rest is new features (the TAR
salvage hooks, more member fields) and is out of scope here (§7).

## 1. What the rules must keep

These are the guarantees the concurrency cut (PRs 1833, 1834, 1837, 1839) and its
reviews put in place. Each stays, and each keeps its tests.

- **K1.** `reader.close()` never waits and never raises because of another thread's call,
  in either mode (maintainer, 2026-11-24, option C).
- **K2.** After `close()` starts, a new call on a member stream raises the closed
  error. A call already running stops at its next checkpoint.
- **K3.** No inner close (decoder, subprocess, shared handle) runs under a read of the
  same stream on another thread. The running call's way out does it.
- **K4.** One inner close per stream, whoever asks for it: two `close()` calls, a
  `close()` and the reader's shutdown, a pass's wind-down, the collector.
- **K5.** A callback that runs inside a call of the reader (an `on_source_read`
  inside a read, an `on_diagnostic` inside a listing) and closes a member stream of
  that reader gets `ArchiveyUsageError`, before any lock is taken.
- **K6.** A callback inside a read of a pass's stream cannot move the pass on
  (`ReaderState.resume`, PR 2007).
- **K7.** The collector may finalize a dropped stream on any thread, inside any call,
  including a call that holds the shared handle lock. That close is never refused
  and never deadlocks.
- **K8.** Teardown runs once, after the last running call and the last stream's
  inner close.
- **K9.** One stream-close rule for all streams; the close runs under the shared
  handle lock where there is one; plugins need no lock of their own (maintainer,
  2026-11-24).

## 2. Where the cost goes now

A member stream's `read()` today:

1. `ReaderState.enter_stream_call()`: takes the reader's lock, checks the lifecycle,
   adds one to `_stream_calls[thread ident]`, reads `sys.exception()`.
2. `_in_scope`: pushes the stream's diagnostic scope on the thread's scope stack.
3. The read. In a streaming TAR reader, every read of the data goes through a
   `LockedStream` and takes the `HandleLock`, which records its holder.
4. `_stop_if_closed`.
5. `exit_stream_call()`: takes the reader's lock again, takes one off the count,
   checks whether teardown is due, checks the collector-close queue.

Its close, when a pass moves on (`_close_owned`): `claim_stream_close` (the reader's
lock again), the scope push and pop, the `LockedStream` close (the `HandleLock`
again), and the lease release (the reader's lock again).

So one member read and close takes the reader's lock four times and the handle lock
twice or more, and walks through about fifteen Python frames that 0.5.1 did not
have. K1 to K9 need none of this when no close comes at the same time, which is
every read of a pass.

## 3. The new rules

### 3.1 A call lock per stream

Each `ArchiveStreamImpl` gets `_call_lock`, a plain `threading.Lock`, and
`_close_pending`, a bool.

- A stream call (`read`, `readinto`, `seek`, `tell`, `verify`, `verified`,
  `verifiable`, `nearest_resume_offset`) does
  `if not self._call_lock.acquire(False): <busy path>`, runs, and leaves through
  `_release()`, which releases and then reads `_close_pending` (§3.2 says why the
  read comes after the release).
- K2: after acquiring, the call tests `_close_pending or calls.closing()` (two
  attribute reads, no lock). If either is set, it releases and raises the closed
  error, as `enter_stream_call`'s `REFUSED` does today (`_refuse_call`): a close has
  started, on the stream or on the reader.
- `closed` is also True while `_close_pending` is set. Every closer sets it before
  it tries the lock (§3.2), so `closed` is True from the moment a close starts, and
  a handed-off `close()` returns with `closed` True, as an inline close does today.
- **The busy path.** First the close tests: if `_close_pending`, `calls.closing()`
  or the inner close is done, the call raises the closed error, as above. A closer
  holds `_call_lock` for the whole inner close, so a call that comes during it lands
  here and must get the closed error, not a misuse error. `seekable()` and the proof
  queries (`_counted_query`) answer from the stream's hint and the member here, as
  they do on `REFUSED` today. Otherwise the stream is in a call already, on another
  thread or on this one (a callback or a logging handler that reads the stream whose
  read called it), and the call raises `ArchiveyUsageError` (Q1, ruled 2026-12-09).
  Waiting instead would need a per-call holder store, and could deadlock two threads
  whose callbacks read each other's streams.

- **Composite calls (C2).** `verify()` runs the stream's own `verified`, `verifiable`,
  `tell()`, `read()` and `seek()`. It takes `_call_lock` once, and its steps call the
  private operations (`_verified`, `_verifiable`, `_tell`, `_read`, `_seek`), which
  assume the lock is held; the public wrappers are only for callers.
  `ArchiveStream.verify` is written against hook methods (`_verify_verified()`,
  `_verify_read()` and so on) whose concrete defaults on `ArchiveStream` call the public
  operations, so a complete subclass of the public base class that defines only the
  abstract API keeps a working `verify()` (C7); `ArchiveStreamImpl` overrides the hooks
  with the private operations, so the two share one body. A callback that runs inside
  the verify (a password provider, `on_source_read`) and calls the stream goes through a
  public wrapper and gets Q1's error. The same applies to every public method that calls
  another public method of the same stream: task 3.1a lists them, and a test calls each
  public method once on a fresh stream of each format, so a method that re-enters its
  own lock fails.
- **Why a stream was closed (C5).** The closer that runs the inner close records the
  reason, in `_close_locked()`'s `NOT_STARTED` branch, under `_call_lock`, before the
  inner close starts: one writer, no race (K22), and a deferred close has its reason
  too (K27). A pass
  moving on records "moved on"; every other closer records "closed" (a handed-off close
  is never a move-on, which does not hand off). Until a closer reaches that branch the
  refusals read no reason and raise the closed error. The two refusals above (after the
  acquire, and on the busy path) raise by the reason: "moved on" raises
  `ArchiveyUsageError` naming the pass (ruled 2026-12-09, every format and pass,
  random-access passes included); "closed" raises as today (the closed-file
  `ValueError`, or the reader's closed error through `_checkpoint` for a pass's stream).
  So an explicit `close()` that ran before the move-on keeps the closed error (the
  move-on then finds the inner close done, or waits for it), and a reader close after
  the move-on does not hide it.

The reader-wide `_stream_calls` count goes, with `enter_stream_call`,
`exit_stream_call` and `enter_stream_close`. `_running_locked` no longer counts stream
calls.

### 3.2 Closing a stream

Fields on the stream: `_call_lock`; `_close_pending` (a close was asked for);
`_inner`, the inner close's state, one of `NOT_STARTED`, `DEFERRED` (queued on the
shared handle, below) and `DONE`; and three **run-once obligations**, each a flag
or slot that only a test-and-clear under `ReaderState`'s lock may take: `_then`
(the pass's cleanup, below; set at most once), `_hand_off_leased` (the hand-off
lease) and `_lease_held` (the stream's own lease, set when it is registered; today
`_on_close` drops it inside `_close`). `_close_pending` is never cleared once set:
`_release()`'s branches rely on it, and `closed` reads it.

Three helpers carry all the close logic, and every path that holds `_call_lock`
goes through them:

- `_close_locked()`, run while holding `_call_lock`: if `_inner` is `NOT_STARTED`,
  record the reason (§3.1), then run the inner close (scope push, `_close`). It ends
  `DEFERRED` if a `LockedStream` layer queued it on the handle, else `DONE`; `DONE`
  is set in a `finally`, so a raising inner close still reaches `_finish()`, and the
  error goes on to the closer, as today (`_close` marks closed in a `finally`). If
  `_inner` is `DEFERRED` or `DONE`, it does nothing.
- `_finish()`: take each run-once obligation (test and clear under `ReaderState`'s
  lock), then, holding no lock of this stream, run `_then`, drop the hand-off lease,
  drop the own lease, in that order, each in its own `try`, so a raising `_then`
  (`source_closer()`) does not skip the lease drops. Every failure is kept (C8). A
  `_then` failure raises from the closer that asked for it when that closer runs
  `_finish()` itself on an open reader (the generator's `finally`, with the stream
  idle), as `gen.close()` raises it today (K30). It joins the reader's close-time
  failures when the reader is closing, or when `_finish()` runs on another call's
  way out (a handed-off read, a poke from the handle drainer), where no caller
  asked for the cleanup; a cleanup failure and a later teardown failure then come
  out together as the matrix's `ExceptionGroup`, as today;
  a lease drop that runs teardown raises as teardown does today. Running it twice is
  harmless: the second run takes nothing.
- `_release()`, the only place `_call_lock` is released (a stream call's exit, a
  closer, a pass's move-on close): release; then, if `_close_pending` is set, by
  `_inner`:
  - `DONE`: `_finish()`;
  - `DEFERRED`: return; the poke after the queued close calls `_finish()` (below);
  - `NOT_STARTED`: try `acquire(False)`; on success, `_close_locked()` and
    `_release()` again.

Each stream's obligations run after **that stream's** claim and the handle lock
are released, by `_finish()` (K20, K25). They may run inside a sibling stream's
call, on the thread of a sibling's read that drains the handle; teardown cannot
start there, because the sibling's own lease holds it back until the sibling's
`_release()`. A refused call on a closed stream (`s.close()` then `s.read()`) goes
through `_release()` and `_finish()` again and takes nothing (K24).

A read that meets no close pays one attribute read after its release.

All closers but a pass moving on use `_close_or_hand_off()`:

1. If `then` is given, store it in `_then` (under `ReaderState`'s lock; a stream
   gets at most one). If `_inner` is not `NOT_STARTED` and no `then` was given,
   return.
2. Set `_close_pending`, then `acquire(False)`. On success: `_close_locked()`,
   `_release()`.
3. On failure the lock has a holder: a running call or another closer. Under
   `ReaderState`'s lock, and only if `_hand_off_leased` is not set, take a **hand-off
   lease** (the same count as a live stream's lease) and set `_hand_off_leased`. Then
   try `acquire(False)` once more. On success: `_close_locked()`, `_release()`.

Setting `_close_pending` before the first acquire (K13) means that from the moment a
close starts, every observer sees it: the busy path of §3.1 raises the closed error,
`closed` is True, and a pass moving on waits instead of raising (below).

**Why no close and no lease is lost.** The closer sets `_close_pending` before it
tries the lock, and every holder reads it after its release. Take the order that
loses the close when the read comes before the release: the holder reads `False`
while it holds the lock; the closer sets the flag and fails its try; the holder
releases. With the order above the holder releases first and then reads the flag. So
either the closer's try comes after the release and succeeds, or it comes before the
release, and then the flag was set before the release and the holder's read sees it.
In both cases one side holds the lock with the flag set and runs `_close_locked()`.
The holder can be a running call, a closer (K12: a stream `close()` against
`reader.close()`'s shutdown, or two `close()` calls), or a pass's move-on close: all
of them release through `_release()`, so the argument is the same.

For the lease: a closer takes it before its second try. If that try fails, some
holder had the lock at that moment and releases after the lease was set, so its
`_release()` finds the flag and either closes or, finding the close done, drops the
lease. If that try succeeds, the closer itself holds the lock, and its own
`_release()` drops the lease. A second closer finds `_hand_off_leased` set and takes
none. A third call that takes the lock between a release and the holder's retry
sees `_close_pending` after acquiring and raises the closed error (§3.1), and its
own `_release()` reads the flag in turn.

The implementation PR proves each order with a test that forces it (task 2.4).

**The teardown hook.** Today the last stream call out passes the exception it was
entered with to the teardown hook, which compares it with `sys.exception()` to tell
"this call is raising" from "this call returns inside its caller's `except`". A
snapshot taken when the close starts would always match, so a teardown failure would
replace the closed error instead of becoming its `__cause__`. Instead, the exit path
knows whether its call is raising: it is written as
`except BaseException as e: <exit>(raising=e); raise` and `else: <exit>(raising=None)`,
and the hook gets the propagating exception directly, with no `sys.exception()`
comparison. A closer that is not a stream call (`close()`, the shutdown) passes
`None`. The `except` clause runs only when the call raises, so a read that meets no
close pays nothing.

K3 holds: only the holder of `_call_lock` runs the inner close, except the
handle-level part of a deferred close, which runs under the `HandleLock` after
`_inner` is `DEFERRED`; no call on that stream reaches I/O then, because
`_close_pending` is set. K4 holds: the inner close runs under `_call_lock` (with the
same exception), and `_close_locked()` tests the done mark under it;
`claim_stream_close` and `_close_claimed` go. K8 holds: a busy stream's hand-off
lease holds teardown back until its inner close, as a live stream's lease does today.
K1 holds: `reader.close()` and the shutdown never wait, at this layer or at the shared
handle below it; a member's own `close()` and a pass moving on wait at the handle for
at most one sibling operation, as today (next).

**The shared handle (C4, K20, C6, C8).** Where a `LockedStream` stays (TAR and ISO
under `concurrent_operations`, `open()` streams that share the handle), an idle
stream's inner close takes the `HandleLock`, which a sibling stream's read on
another thread may hold. Today the reader's shutdown never meets this, because it
waits for the last stream call. Who may wait for the handle:

- **A member's own `close()` on an open reader, and a pass moving on** keep today's
  synchronous close: they take the `HandleLock` blocking, so they wait for at most
  one handle operation of a sibling, and the close's error reaches the closer, as
  the spec's "Member-stream closes" paragraph says. Neither is `reader.close()`, so
  K1 does not bind them. (A callback inside the sibling's read cannot close this
  stream: K5 refuses it first, so the wait cannot be on this thread's own hold.)
- **The reader's stream shutdown, and the collector on the thread that holds the
  handle,** must not wait (K1, K7: a blocking take there would deadlock on the
  thread's own hold). They queue the close on the handle, with the release-then-check
  protocol below. The collector on any other thread, with the reader open, waits
  for one sibling handle operation, as it does today (`with lock`); K7 promises no
  refusal and no deadlock, not no wait (C11).

How `LockedStream.close()` tells them apart (K29), at the layer, where the lock is
taken: it **queues, never blocks,** when this thread holds the `HandleLock` (today's
test, which also covers a layer the collector finalizes alone, with no outer
stream), or when the reader is closing. For the second, the `HandleLock` is built
with its reader's `ReaderState.closing` and asks it; the shutdown runs after the
close transition sets it. Otherwise it takes the lock blocking. The paths in: a
member `close()`, a move-on and a hand-off from either reach it through
`_close_locked()` → `_close` on an open reader (blocking); the shutdown and anything
after it find the reader closing (queue); the collector on the holding thread finds
the lock held by itself (queue); the never-opened file-copy stream that a pass step
closes (`EXTRA_IS_FILE_COPY` in `_iter_stream_members`) is a pass step on an open
reader (blocking).

The queue:

- An entry is a handle-level close: `(stream, close)`. A `LockedStream` layer the
  collector finalizes alone has no outer stream: its entry is `(None, close)`, which
  has no state to publish and no poke, and whose failure stays suppressed, as a
  collector close's does today (C11). The queue is one
  `collections.deque` per `HandleLock`, created once and never replaced (C6: a
  closer that has picked the queue and not yet appended cannot append to a
  detached one). `append` and `popleft` are atomic on both builds.
- A deferring closer tries `acquire(False)`. On success it runs its own close under
  the handle lock (no entry), releases, then sets `_inner` to `DONE`, and its error,
  if any, reaches it as today. On failure it sets the stream's `_inner` to `DEFERRED`,
  appends its entry, and tries `acquire(False)` once more.
- Whoever holds the `HandleLock` after a successful `acquire(False)` (the retrying
  closer, or a holder's exit that found the queue non-empty after its release)
  takes entries with `popleft` until the queue is empty, while holding the lock, and
  runs each entry's `close` in `try`, keeping each outcome. A popped entry belongs to
  that holder alone, so no entry runs twice, and an entry appended during the drain
  is popped by the same loop. Then it releases (in a `finally`). Only then, for each
  popped entry with a stream, whatever an entry raised: record its failure (below),
  set the stream's `_inner` to `DONE`, and **poke** it. Until that `DONE`, the stream
  stays `DEFERRED`, so a refused call meanwhile (`_release()` on `DEFERRED`) takes no
  obligation, and nothing finishes while the handle is held or before the failure is
  recorded (C10). Then it reads the queue again (release-then-check), and repeats
  while it is non-empty and `acquire(False)` succeeds.
- **Errors (C8).** A failure of the holder's own entry (the retrying closer's)
  reaches the holder, as a synchronous close's does. A failure of any other entry
  belongs to no call of the holder's thread: it is recorded with the reader's
  close-time failures (`ReaderState`, the list today's shutdown already keeps), and
  reported where the spec's lease / teardown matrix reports a close-time failure:
  with the teardown failure as one `ExceptionGroup` ("close-time cleanup and archive
  teardown both failed"), out of whichever call runs teardown, or `close()` when
  nothing runs. The collector's own failures stay suppressed, as today.
- A poke is `acquire(False)` on the stream's `_call_lock`; on success, `_release()`
  (which finds `DONE` and runs `_finish()`). On failure the stream's claim has a
  holder, which set or will read `_close_pending`, and whose `_release()` comes after
  `DONE` was set, so it runs `_finish()`. This is the same release-then-check argument
  as §3.2's, and it covers the retrying closer itself: it still holds its own claim
  inside `_close_locked()`, its poke fails, and its own `_release()` finishes.
- A holder's exit (`__exit__`, the hot path) releases first and then reads the
  queue: one attribute read, as today, now after the release.

This replaces today's same-thread `defer` with one rule for any thread (K7's
collector close is the same-thread case). While a stream is `DEFERRED`, a call on it
raises the closed error (`_close_pending` is set), its `_release()` returns without
finishing, and `_close_locked()` does not run the close again (K23).
`reader.close()` returns while the entry is queued.

The callers:

- `close()` from the caller: K5 check first (§3.3), then `_close_or_hand_off()`.
- The reader's stream shutdown (`live_streams()` at the close transition) and the
  collector drain: `_close_or_hand_off()` for each stream.
- **A pass's own cleanup (C1, K19).** A pass owns more than its current stream: the
  backend's iterator and what it holds (7z's solid folder, `_drive_pass_streams`'s
  cleanup), and the pass's protection (the wind-down lease). Today none of it runs
  while any stream call runs, because `_running_locked` counts stream calls. Without
  that count, the rule is: **the pass's cleanup runs once, after its current stream
  is out of every call, whatever closed that stream first.** `wind_down` (from
  `close()`), and the generator's `finally` (an explicit pass close, an early
  `break`, the end of the pass, and the `next()` refusal below, which ends the
  generator) all call `current._close_or_hand_off(then=cleanup)`, where `cleanup` is
  `source_closer()` followed by the release of the pass's protection. `cleanup` is
  its own obligation, in `_then`, not a tail of the inner close: step 1 stores it
  even when the caller already closed the stream (`s.close(); break`), and step 2
  still takes the claim, so whoever releases next runs it. `_release()` runs it after
  the release, holding no lock; the stream is closed by then, so a call that takes
  the claim meanwhile only raises the closed error. The orders: the stream idle (the
  closer runs it), the stream in a read (that read's `_release()` runs it), the
  stream already closed by the caller (step 2's own `_release()` runs it), the
  stream's close handed off to a read and then `wind_down` (the read runs both), and
  an inline `s.close()` on B while `wind_down` runs on C (whichever releases last
  after `_then` is set runs it, by the release-then-check argument above). With no
  current stream (before the first member, after the last), the cleanup runs at once.
- **A pass moving on**, in every format and mode (Q2, §3.5a). It does not hand off.
  The place is `_iter_stream_members` (`base_reader.py`), which every pass runs:
  right after `self._state.resume(token, ...)` returns at the yield, and **before**
  the loop steps `source`. Stepping `source` moves the walk (ZIP's `_leave_member`
  sets `passed` and drains; TAR reads the next header; `_drive_pass_streams` closes
  the previous stream inside that step), so a check placed where `_close_owned` runs
  today comes too late. There the pass runs `acquire(False)` on `current`:
  - success: set `_close_pending`, `_close_locked()`, `_release()`; the walk moves.
    The later `_close_owned` (and `_drive_pass_streams`'s close) finds it closed.
  - failure with `_close_pending` set: a closer owns the stream (or a call that a
    closer will close after it). The pass waits with a blocking `acquire()`, bounded
    by that call and one inner close; K1 binds only `reader.close()`. Then as on success.
  - failure without `_close_pending`: another thread is in a call of that stream, and
    `next()` raises `ArchiveyUsageError` before the walk moves. The raise ends the
    generator, and its `finally` hands the pass's cleanup to that read (C1 above):
    the read finishes, then the stream and the pass close on its way out.

  The acquire is the guard: a `locked()` test followed by a separate close could be
  raced. The generator does this itself; `resume` keeps no stream argument, and its
  other caller (iterating the reader, `base_reader.py`) has no stream.

### 3.3 Same-thread checks from the scope stack

Today four checks ask whether this thread is inside a call of the reader: K5 in
`enter_stream_close`, K6 in `resume`, `_inside_call_locked` (which `enter_info` and
`defer_implicit_close` use), and `enter_info`'s own test. Each combines two parts:

- **"inside a member-stream call of this reader"**: `ident in self._stream_calls`;
- **"inside another call of this reader"**: the same-thread pass token, a live
  `info` on this thread, and (for K5) `callback_depth() > 0`.

The plan replaces only the first part, because `_stream_calls` goes. The second
part stays exactly as it is today (P1): `open()`, a listing, a pass step and a live
`info` push no scope, and the token and `_info_calls` tests already cover them.

**The walk.** Every member-stream call already pushes the stream's diagnostic scope
on the thread's scope stack (`DiagnosticsCollector.scope_stack()`). So "inside a
member-stream call of this reader" is a walk of that stack, which is short (usually
one to three entries), looking for a **member-stream scope** of this reader.

**Which reader.** A collector can serve more than one reader: a nested reader gets
its outer reader's collector (`format_adapter.py`, `member_ids_from`), and a caller
can pass one collector to two readers. A `DiagnosticScope` names only its collector.
So a member stream's scope gets one more slot, `owner`: the `ReaderState` of its
reader, set when the scope is built, never per read. Other scopes keep `owner`
empty: in particular the report scopes that `extract_all()` and `verify_all()`
hold for their whole call (`collector.scoped()`), under which their own passes move
on and close streams with no callback involved (P2). Being inside a call of the
reader is not misuse; being inside a member-stream call or a callback of it is.

**When to walk.** Only when the thread's stack for this collector is not empty. A
plain `close()` from the caller's own code finds it empty and skips the walk. A
logging handler inside a member-stream read finds that stream's scope, as today's
`_stream_calls` test finds the read (gating on `callback_depth()` instead would miss
it: a logging handler runs at depth 0).

So each check becomes "walk finds a member-stream scope of this reader, or today's
second part": K5, K6, `_inside_call_locked`, and through it `enter_info` and
`defer_implicit_close` (§3.4). Each runs on a close, a resume or an `info`, never
per read.

A stream built without a collector (`calls is None`: codec streams outside a reader)
has no reader to protect and takes none of these paths, as today.

This needs one fact the review must confirm: every place a callback or a logging
handler can run inside a member-stream call is under that stream's scope. Task 2.1
writes the test that proves it for each before the code changes, and also covers
callbacks inside `open()`, a listing, a pass step and `info` (today's second part),
and `extract_all()` / `verify_all()` moving on and closing streams under their report
scopes (no refusal).

### 3.4 The collector

A dropped stream's `__del__` runs on whatever thread the collector runs on, maybe
inside a read of another stream (K7). Its inner close can take locks that thread may
hold: the process-wide `_LEVEL_LOCK` (`verification.raise_member_level`, which every
backend's `_close` reaches through `_sync_member_level`), TAR's `_level_lock`, RAR's
spool lock, the plugin adapter's `_data_walk_lock`, and the shared handle lock. Only
the last has `HandleLock.defer`.

So the collector-close queue stays: `__del__` queues the close when
`_inside_call_locked` (§3.3: the walk, the pass token or a live `info`) finds the
thread inside a call of this reader, and the thread's way out
of its outermost call drains the queue. The way out reads `self._implicit_closes`
once (one attribute read, no lock) and drains only when it is not empty. The second
job of the queue also stays: a stream that the cycle collector freed after its weak
registration was cleared is handed to the stream shutdown (`finalized_after_close`,
`live_streams()`).

What goes is the per-read cost of deciding: `defer_implicit_close` now asks the
scope stack, not `_stream_calls`, and is called only from `__del__`.

### 3.5 `LockedStream` in a streaming reader (question Q2)

A streaming TAR reader wraps each member's data in a `LockedStream` over the
`HandleLock` even without `concurrent_operations`. With §3.1 and §3.2, a `close()`
from another thread no longer touches a busy stream's inner layers. A traced review
of every other user of the handle on this path (the walk, the end check,
`_close_archive`, lookups, `info`) found one more: a caller who reads a pass's
stream on thread B while thread A moves the pass on. Today the lock makes
`_ForwardSlice`'s `in_place()` check and its read one critical section against the
walk's step, so B reads its bytes or gets "TAR member data is no longer readable".
Without the lock, B can pass the check while A's walk reads the same handle: B gets
bytes from the wrong offset with no error, and A's walk is misaligned.

Two ways to drop the wrapper safely:

- Make that case an error: before the walk moves, the pass takes the current
  stream's `_call_lock` with `acquire(False)` (§3.2, last bullet, gives the place).
  If that fails and no close is pending, a call on that stream is running on another
  thread and `next()` raises `ArchiveyUsageError`. If it succeeds, the pass closes
  the stream under the lock and then the walk moves. The acquire is the
  check, so no read can start between the check and the close (one C call per
  member, not per read). A pass moving on takes no hand-off lease: it closes
  under the lock itself, and waits only for a close already under way (§3.2).
- Keep the wrapper.

The first saves about 140 operations per member, the largest single cache-miss
source left. **Ruled (2026-12-09): the first**, with cross-thread `next()` refused.
`stream_after_end()` seeks outside the lock today (`tar_reader.py`, before its
`with`); task 2.5 looks at it in the same PR.

### 3.5a The same rules for every format

The maintainer asked (2026-12-09) that these rulings hold the same way for every
format. What each streaming pass does today when another thread moves the pass on
during a read of its current stream:

| pass | lock around member reads | outcome today |
|---|---|---|
| TAR, streaming | `LockedStream` over `HandleLock` | the read gets its bytes, or `ValueError` "no longer readable" |
| plugin adapter, streaming | `LockedStream` over `HandleLock` (`_open_streams`) | the read gets its bytes, or `ArchiveyUsageError` "no longer readable" |
| ZIP, streaming (`forward_reader._PassStream`) | none | the `passed` check and the read race: silent wrong bytes possible |
| random-access passes (all formats) | per backend | the pass closes the stream under the read (`_close_owned`) |

So the rulings apply as follows:

- **Q1** is per stream, in `ArchiveStreamImpl`, so it holds for every format and mode
  with no backend code.
- **Q2's refusal** is the acquire of §3.2's last bullet, in `_iter_stream_members`,
  which every pass runs, before the walk moves. It covers
  every reader and mode, `concurrent_operations` included, so `next()` raises
  `ArchiveyUsageError` in every format while the current stream is in a call on
  another thread. That also closes the ZIP race above, which has no lock today.
  `open()` streams are not the pass's current stream and are not touched. If the
  current stream is being closed (its `close()` on another thread), `next()` waits
  for that close and goes on, as today, where both reach `claim_stream_close` and
  the pass goes on. A reader close is refused in `resume`, before the acquire.
- **Q2's wrapper drop** applies to both readers that wrap only for this race: the
  streaming TAR reader and the plugin adapter's streaming walk, each without
  `concurrent_operations`. Under `concurrent_operations` both keep the lock, which
  there also serializes `open()` streams that share the handle.

One behaviour differs today and gets its own ruling: a read after the pass
has moved on raises `ValueError` in TAR and ZIP, and `ArchiveyUsageError` in the
plugin adapter. **Ruled (2026-12-09): `ArchiveyUsageError` in every format**
(task 2.6); TAR and ZIP change from `ValueError`, a Breaking line in the CHANGELOG.
The error comes from the stream's recorded close reason (§3.1, C5), at the shared
outer stream, so every format and pass raises it the same way, with no backend code.

### 3.5b Lock scope (C3)

The spec's "Callbacks and lock scope" paragraph (`reader-concurrency/spec.md`)
says callbacks and close hooks run with no Archivey lock held, and that individual
stream state "uses claim/call/publish" and is released before lazy `open_fn`, inner
I/O or close, backend operations, and lifecycle lease release. The rule exists so
that a callback cannot deadlock on a lock that Archivey holds.

`_call_lock` is a `threading.Lock` used as a claim: every call and every closer
takes it with `acquire(False)` and never waits for it. A callback that runs under it
(a password provider in a lazy folder open, a logging handler in a read) and calls
the same stream gets Q1's error at once; any other thread gets Q1's error or the
closed error at once. So holding it across `open_fn`, inner I/O and the inner close
cannot deadlock. The spec paragraph changes in two sentences (Q4, ruled yes); the
plan quotes both so the change is written in full:

- The callback sentence ("Password providers, …, logging handlers, … MUST execute
  without any Archivey lock held") gets an exception: "… without any Archivey lock
  held, except a member stream's call claim, which no callback can wait on."
- The stream-state sentence becomes: "Individual stream state uses a call claim
  that no call waits on (`acquire(False)`); the claim MAY be held across lazy
  `open_fn`, inner I/O and close; it MUST be released before backend/source
  cleanup outside the stream, lifecycle lease release and user-visible close hooks.
  The one blocking acquire is a pass moving on, which waits for a close of its
  current stream already under way."

What runs where:

- Under the claim: lazy `open_fn` (with any password provider it calls), inner
  I/O, logging handlers inside them, the inner close (except the handle-level part
  of a deferred close, which runs under the `HandleLock`, §3.2).
- After that stream's claim and the handle lock are released (`_finish()`, from
  `_release()` or a poke): the pass's cleanup (`source_closer()`, then the
  protection release), every lease drop, and user-visible close hooks. They may run
  inside a sibling stream's call (§3.2).
- The one wait on the claim is a pass moving on while a close of its current stream
  is under way (§3.2): it waits only when `_close_pending` is set, so for one inner
  close, or for a call on another thread that was already misuse (Q2) and closes on
  its way out.

If the maintainer says no to Q4, the claim must be released before `open_fn` and
inner I/O, which puts a claim/publish pair (two more lock operations per read)
back on the hot path; §6's gate would then likely fail on TAR.

The maintainer reviews this spec change with the plan.

### 3.6 Smaller cuts on the same path

- `_stop_if_closed` folds into the exit of §3.1 (one `closing()` read).
- The scope push and pop: inlined into `read()`; the scope stack is fetched once per
  call.
- `caller_stop.boundary` on `read()`: kept (18 operations, needed for DR-0).

## 4. What a caller sees

Nothing changes for a caller who uses one stream from one thread at a time, which is
the documented rule. Three misuse cases change, all undefined today:

- Two threads in a call of one stream at once: the second raises
  `ArchiveyUsageError` (Q1).
- A callback or logging handler that reads the stream whose read called it: raises
  `ArchiveyUsageError` (Q1).
- A pass moved on while another thread reads its current stream: raises
  `ArchiveyUsageError` from `next()` (Q2), in every format (§3.5a). Today TAR and
  plugin passes raise "no longer readable" in the reading thread or read the right
  bytes, ZIP may read wrong bytes, and random-access passes close the stream under
  the read. A `close()` of the current stream from another thread is not misuse:
  `next()` waits for it and goes on.

The spec's sentences on these cases change with the code.

## 5. Questions for the maintainer

- **Q1.** A stream call while the stream is busy, on any thread: raise
  `ArchiveyUsageError`? **Ruled yes (maintainer, 2026-12-09).** Waiting needs a
  per-call holder store and can deadlock two threads whose callbacks read each
  other's streams (§3.1).
- **Q2.** Drop the `LockedStream` and `HandleLock` on a streaming reader without
  `concurrent_operations`, and refuse to move a pass on while another thread is in a
  call of its current stream (§3.5)? **Ruled yes (maintainer, 2026-12-09).**
- **Q3.** Land it as two PRs (§3.1 to §3.4, then §3.5 and §3.6), each with its
  measurement? Recommended: yes, so the rule change is reviewed alone.
- **Q4.** May a member stream's call claim stay held while a password provider or a
  logging handler runs inside its read (an exception to the spec's "no Archivey lock
  held during callbacks", §3.5b)? Recommended: yes. No thread waits on the claim
  except a pass moving on during a close, so a callback cannot deadlock on it; the
  alternative puts a claim/publish pair back on every read. **Ruled yes (maintainer,
  2026-12-09):** the spec changes as quoted in §3.5b.

## 6. The gate

- Instructions per pass (§0 method): no more than 0.5.1 plus 2% on the TAR pass, and
  on the same pass over a 2,000-member ZIP (stored and deflate).
- Wall time: interleaved A/B on one runner (`curve.sh` in
  `/mnt/project-files/release-0.6.0/`), within 3% of 0.5.1 on both.
- The release thread's benchmark-compare run against v0.5.1 flags nothing.
- Every test under `tests/` that names a close rule passes. New tests:
  - a close from another thread while a read is in its inner layer (the busy path of
    §3.2), on CPython and on free-threaded CPython, run 1,000 times;
  - the collector finalizing a stream inside a sibling's read in each backend, with
    each lock of §3.4 held (§3.4);
  - K5 and K6 from each callback and from a logging handler that runs inside a
    stream call, and with two readers sharing one collector (a nested reader) (§3.3);
  - each order of §3.2 that task 2.4 lists, forced with events.

## 7. Out of scope

New feature costs measured on the same pass and left for their own PRs after this
change: the TAR salvage hooks while salvage is off (`_read_chain` +76 operations net,
`_Charger` built per member), `_member_draws`, `_reports_member_read`,
`_apply_recovery_level`, the member and span dataclass fields. Each is under 1% of a
pass.
