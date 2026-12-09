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
  `if not self._call_lock.acquire(False): <busy path>`, runs, releases the lock, and
  then reads `_close_pending` (§3.2 says why the read comes after the release).
- K2: after acquiring, the call checks `ReaderState.closing()` (a plain attribute
  read, no lock), as the checkpoints already do.
- **The busy path** (Q1). The stream is in a call already: on another thread (a
  caller broke the rule "one thread at a time per stream"), or on this thread (a
  callback, or a logging handler, reads the stream whose read called it). Both are
  undefined today: the calls interleave inside a decoder that is not thread-safe.
  Recommended: raise `ArchiveyUsageError` in both cases. Waiting instead has two
  costs. It needs the holder's thread to tell the two cases apart, which is a store
  per call (the cost `HandleLock` pays now), or a scope-stack test on the busy path
  only. And it adds a deadlock that does not exist today: thread A reads S1 and its
  callback reads S2, while thread B reads S2 and its callback reads S1; each waits
  for the other's call lock for ever. Raising has neither cost.

The reader-wide `_stream_calls` count goes, with `enter_stream_call`,
`exit_stream_call` and `enter_stream_close`. `_running_locked` no longer counts stream
calls.

### 3.2 Closing a stream

All closers use one function, `_close_or_hand_off()`:

1. If the inner close is done, return.
2. `self._call_lock.acquire(False)`. On success: close (scope push, `_close`), release.
3. On failure the stream is busy. Take one **hand-off lease** from `ReaderState` (the
   same count as a live stream's lease), then set `_close_pending`, then try
   `acquire(False)` once more. On success, close as in step 2.

The running call's side, after it releases `_call_lock`: if `_close_pending` is set,
it tries `acquire(False)`; on success it closes as in step 2. Whoever closes clears
`_close_pending` and drops the hand-off lease, both under `_call_lock`, so the lease
is dropped once.

**Why no close is lost.** The closer sets `_close_pending` before its second try, and
the running call reads `_close_pending` after its release. Take the interleaving
that loses the close when the check comes before the release: the running call reads
`False` while it holds the lock; the closer sets the flag and fails its second try,
because the lock is still held; the running call releases. With the order above,
the running call releases first and then reads the flag. So either the closer's
second try comes after the release and succeeds, or it comes before the release and
the flag was set before the release, so the running call's read after the release
sees it. In both cases one side holds the lock with the flag set, and closes. If a
third call takes the lock between the release and the running call's try, that call
in turn sees the flag after its own release. The implementation PR proves this with
a test that forces each order with two `threading.Event`s around the release.

**The teardown hook.** Today the last stream call out passes the exception it was
entered with (`sys.exception()`, read at entry) to the teardown hook, so the hook
can tell "this call is raising" from "this call returns inside its caller's
`except`". With §3.1 a read no longer records it. The side that drops the hand-off
lease reads `sys.exception()` when it starts the close and passes that. Only the
hand-off path pays for it.

K3 holds: only the holder of `_call_lock` runs the inner close. K4 holds: the inner
close runs under `_call_lock`, and step 1 runs again under it; `claim_stream_close`
and `_close_claimed` go. K8 holds: a busy stream's hand-off lease holds teardown back
until its inner close, as a live stream's lease does today. K1 holds: no closer
waits.

The callers:

- `close()` from the caller: K5 check first (§3.3), then `_close_or_hand_off()`.
- The reader's stream shutdown (`live_streams()` at the close transition) and a
  pass's wind-down: `_close_or_hand_off()` for each stream.
- A running pass moving on: `_close_or_hand_off()`. The acquire succeeds unless a
  caller is reading the pass's stream on another thread, and then the hand-off
  covers it.

### 3.3 Same-thread checks from the scope stack

Every stream call already pushes the stream's diagnostic scope on the thread's scope
stack (`DiagnosticsCollector.scope_stack()`), and every reader call that can run a
callback pushes the reader's scopes. So "is this thread inside a call of this
reader" can be answered by walking that stack, which is short (usually one to three
entries), and only where the answer is needed.

**Which reader.** A collector can serve more than one reader: a nested reader gets
its outer reader's collector (`format_adapter.py`, `member_ids_from`), and a caller
can pass one collector to two readers. A `DiagnosticScope` names only its collector.
So each scope gets one more slot, `owner`: the `ReaderState` of the reader whose call
entered it, set when the scope is built, never per read. The walk compares `owner`
with the reader asking.

**When to walk.** Only when the thread's stack for this collector is not empty. A
plain `close()` from the caller's own code finds it empty and skips the walk. A
callback and a logging handler both run inside a scoped call, so both find it
non-empty. (Gating on `callback_depth()` would miss a logging handler, which runs at
depth 0 and is refused today.)

The checks that use the walk:

- K5: `close()` refuses when the stack holds a scope whose `owner` is this reader.
- K6: `resume` refuses when the stack holds a scope whose `owner` is this reader
  (a read of one of its streams, or a live `info`).
- `enter_info`'s "inside a call" test, `_inside_call_locked` and
  `defer_implicit_close` (§3.4) use the same walk in place of `_stream_calls`.

A stream built without a collector (`calls is None`: codec streams outside a reader)
has no reader to protect and takes none of these paths, as today.

This needs one fact the review must confirm: every place a callback or a logging
handler can run inside a member-stream call is under that stream's scope. Task 2.1
writes the test that proves it for each before the code changes.

### 3.4 The collector

A dropped stream's `__del__` runs on whatever thread the collector runs on, maybe
inside a read of another stream (K7). Its inner close can take locks that thread may
hold: the process-wide `_LEVEL_LOCK` (`verification.raise_member_level`, which every
backend's `_close` reaches through `_sync_member_level`), TAR's `_level_lock`, RAR's
spool lock, the plugin adapter's `_data_walk_lock`, and the shared handle lock. Only
the last has `HandleLock.defer`.

So the collector-close queue stays: `__del__` queues the close when the scope-stack
walk (§3.3) finds the thread inside a call of this reader, and the thread's way out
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

- Make that case an error: `resume` refuses to move a pass on while its current
  stream is in a call on another thread (a `_call_lock.locked()` test, one C call
  per member, not per read).
- Keep the wrapper.

The first saves about 140 operations per member, the largest single cache-miss
source left. Recommended: the first. `stream_after_end()` seeks outside the lock
today (`tar_reader.py`, before its `with`); task 2.4 looks at it in the same PR.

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
- **Q2's refusal** goes in `ReaderState.resume`, which every pass runs before it
  moves on, so `next()` raises `ArchiveyUsageError` in every format and mode while
  the current stream is in a call on another thread. That also closes the ZIP race
  above, which has no lock today.
- **Q2's wrapper drop** applies to both readers that wrap only for this race: the
  streaming TAR reader and the plugin adapter's streaming walk, each without
  `concurrent_operations`. Under `concurrent_operations` both keep the lock, which
  there also serializes `open()` streams that share the handle.

One behaviour differs today and is not part of these rulings: a read after the pass
has moved on raises `ValueError` in TAR and ZIP, and `ArchiveyUsageError` in the
plugin adapter. Task 2.6 asks the maintainer which one all formats use.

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
  the read.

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
  - each order of the hand-off of §3.2, forced with two events.

## 7. Out of scope

New feature costs measured on the same pass and left for their own PRs after this
change: the TAR salvage hooks while salvage is off (`_read_chain` +76 operations net,
`_Charger` built per member), `_member_draws`, `_reports_member_read`,
`_apply_recovery_level`, the member and span dataclass fields. Each is under 1% of a
pass.
