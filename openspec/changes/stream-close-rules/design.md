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

- **K1.** `close()` never waits and never raises because of another thread's call,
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
  `if not self._call_lock.acquire(False): <busy path>`, runs, and on its way out
  checks `_close_pending` while it still holds the lock. When it is set, the call does
  the inner close (§3.2) before it releases the lock.
- The busy path: the stream is in a call on another thread (a caller broke the rule
  "one thread at a time per stream"), or on this thread (a callback reads the stream
  whose read called it). Today both work or fail by accident of the inner layers.
  Proposal: the other-thread case waits (a blocking acquire), as two threads on one
  `io.BufferedReader` do; the same-thread case raises `ArchiveyUsageError`. This is
  question Q1 for the maintainer (§5).
- K2: after acquiring, the call checks `ReaderState.closing()` (a plain attribute
  read, no lock), as the checkpoints already do.

The reader-wide `_stream_calls` count goes, with `enter_stream_call`,
`exit_stream_call` and `enter_stream_close`. `_running_locked` no longer counts stream
calls.

### 3.2 Closing a stream

All closers use one function, `_close_or_hand_off()`:

1. If the inner close is done, return.
2. `self._call_lock.acquire(False)`. On success: close (scope push, `_close`), release.
3. On failure the stream is busy. Set `_close_pending`, take one **hand-off lease**
   from `ReaderState` (the same count as a live stream's lease), and try the acquire
   once more: if the running call left in between, close now and drop the lease.
   Otherwise the running call sees `_close_pending` on its way out, closes, and drops
   the lease.

K3 holds: only the holder of `_call_lock` runs the inner close. K4 holds: the inner
close runs under `_call_lock`, and step 1 runs again under it; `claim_stream_close`
and `_close_claimed` go. K8 holds: a busy stream's hand-off lease holds teardown back
until its inner close, as a live stream's lease does today. K1 holds: no closer waits.

The callers:

- `close()` from the caller: K5 check first (§3.3), then `_close_or_hand_off()`.
- The reader's stream shutdown (`live_streams()` at the close transition) and a
  pass's wind-down: `_close_or_hand_off()` for each stream.
- A running pass moving on: it is the only caller that can hold the stream
  (`resume` refuses a callback inside a read of it, K6), so the acquire succeeds;
  `_close_or_hand_off()` still covers a caller who broke the one-thread rule.

### 3.3 Same-thread checks from the scope stack

Every stream call already pushes the stream's diagnostic scope on the thread's scope
stack (`DiagnosticsCollector.scope_stack()`), and every reader call that can run a
callback pushes the reader's scopes. So "is this thread inside a call of this reader"
can be answered by walking that stack, which is short (usually one to three entries),
and only where the answer is needed:

- K5: `close()` with `callback_depth() > 0` walks the stack for a scope of this
  reader's collector. `callback_depth() == 0` (every close but a callback's) skips
  the walk.
- K6: `resume` with `callback_depth() > 0` walks the stack for the scope of a stream
  of this pass.
- `enter_info`'s "inside a call" test and `_inside_call_locked` use the same walk in
  place of `_stream_calls`.

A stream built without a collector (`calls is None`: codec streams outside a reader)
has no reader to protect and takes none of these paths, as today.

This needs one fact the review must confirm: every place a callback can run inside a
member-stream call is under that stream's scope. The source read callback
(`on_source_read`) runs under the read that pulled the bytes; a pass's
`on_progress` runs under the pass, not the stream. Task 2.1 writes the test that
proves it for each callback before the code changes.

### 3.4 The collector

A dropped stream's `__del__` runs on whatever thread the collector runs on, maybe
inside a read of another stream that holds the shared handle lock (K7). With §3.1 the
dropped stream's own `_call_lock` is free (nobody can be reading a stream nobody
holds), so its close takes the lock and runs. Its inner `LockedStream.close` meets the
handle lock this thread holds, and `HandleLock.defer` already runs it at the release.
So the collector-close queue (`defer_implicit_close`, `_implicit_closes`,
`_drain_implicit_closes`, `finalized_after_close`) goes.

The exception: a dropped stream whose inner layers share state with the running read
outside the handle lock. The candidates are solid 7z and RAR folders, where several
member streams read from one decoder. Task 2.3 checks each backend; a backend that
shares state keeps its close behind the handle lock (it already takes it, K9).

### 3.5 `LockedStream` in a streaming reader (question Q2)

A streaming TAR reader wraps each member's data in a `LockedStream` over the
`HandleLock` even without `concurrent_operations`. Its comment says this gives the
walk, member reads, the end check and close one critical-section shape. With §3.1 and
§3.2, a `close()` from another thread no longer touches a busy stream's inner layers,
and the walk only moves when the pass moves on, which K6 keeps away from a running
read. If nothing else can reach the handle during a read, the wrapper and its lock
can go on this path. That is about 140 operations per member, and the largest
single cache-miss source left. If the review finds a second user, it stays.

### 3.6 Smaller cuts on the same path

- `_stop_if_closed` folds into the exit of §3.1 (one `closing()` read).
- The scope push and pop: inlined into `read()`; the scope stack is fetched once per
  call.
- `caller_stop.boundary` on `read()`: kept (18 operations, needed for DR-0).

## 4. What a caller sees

Nothing changes for a caller who uses one stream from one thread at a time, which is
the documented rule. Two edge cases change, and both are Q1:

- Two threads reading one stream at once: today the reads interleave in the inner
  layers (a decoder is not thread-safe, so the result is undefined); with §3.1 the
  second waits.
- A callback that reads the stream whose read called it: today it reads through the
  same decoder in the middle of its own read (undefined); with §3.1 it raises
  `ArchiveyUsageError`.

## 5. Questions for the maintainer

- **Q1.** A stream call while the stream is busy: wait when the call is on another
  thread, raise `ArchiveyUsageError` when it is on the same thread (a callback)?
  Recommended: yes; both cases are undefined today.
- **Q2.** Drop the `LockedStream` and `HandleLock` on a streaming reader without
  `concurrent_operations` (§3.5), if the review finds no second user of the handle
  during a read? Recommended: yes.
- **Q3.** Land it as two PRs (§3.1 to §3.4, then §3.5 and §3.6), each with its
  measurement? Recommended: yes, so the riskier rule change is reviewed alone.

## 6. The gate

- Instructions per pass (§0 method): no more than 0.5.1 plus 2% on the TAR pass, and
  on the same pass over a 2,000-member ZIP (stored and deflate).
- Wall time: interleaved A/B on one runner (`curve.sh` in
  `/mnt/project-files/release-0.6.0/`), within 3% of 0.5.1 on both.
- The release thread's benchmark-compare run against v0.5.1 flags nothing.
- Every test under `tests/` that names a close rule passes. New tests:
  - a close from another thread while a read is in its inner layer (the busy path of
    §3.2), on CPython and on free-threaded CPython, run 1,000 times;
  - the collector finalizing a stream inside a sibling's read in each backend (§3.4);
  - K5 and K6 from each callback that can run inside a stream call (§3.3).

## 7. Out of scope

New feature costs measured on the same pass and left for their own PRs after this
change: the TAR salvage hooks while salvage is off (`_read_chain` +76 operations net,
`_Charger` built per member), `_member_draws`, `_reports_member_read`,
`_apply_recovery_level`, the member and span dataclass fields. Each is under 1% of a
pass.
