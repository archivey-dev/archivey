## 1. Plan

- [x] 1.1 Q1: a call on a busy stream raises `ArchiveyUsageError`, on any thread
  (design.md §5; maintainer, 2026-12-09)
- [x] 1.2 Q2: no `LockedStream` on a streaming reader without `concurrent_operations`;
  a pass refuses to move on while another thread is in a call of its stream
  (design.md §3.5; maintainer, 2026-12-09)
- [x] 1.3 Q3: two implementation PRs (design.md §5)
- [x] 1.4 Q4: the call claim held during callbacks inside a read (design.md §3.5b;
  maintainer, 2026-12-09: yes)

## 2. Checks before code (test-first)

- [x] 2.1 A test per callback that can run inside a member-stream call (source read,
  diagnostic, log handler, password provider) proving it runs under the stream's
  diagnostic scope; plus K5/K6/collector-queue tests for callbacks inside `open()`,
  a listing, a pass step and `info`, and `extract_all()` / `verify_all()` on ZIP and
  TAR moving on and closing streams with no refusal (design.md §3.3). Done in
  `tests/test_stream_close_orders.py`; callbacks inside `open()` and `info` were
  already covered by `test_close_deferred.py`, and a pass step's own re-entry is
  refused by the generator. Open: a listing's callback. No test found a member stream
  of a reader open while that reader's listing runs a callback (the gated plugin and
  ZIP/TAR list at open, before any stream exists), so that case has no test
- [x] 2.2 The busy-path test: `reader.close()` from another thread while a read is in
  its inner layer; inner close after the read, teardown after that, 1,000 runs,
  CPython and free-threaded CPython (design.md §6)
- [x] 2.3 Per backend: every lock a dropped stream's close can take
  (`_LEVEL_LOCK`, TAR `_level_lock`, RAR spool lock, adapter `_data_walk_lock`, the
  handle lock), each with a collector test inside a sibling's read (design.md §3.4).
  ZIP, TAR, 7z, RAR (`compressed.rar`, whose member close takes the spool lock; needs
  `unrar`, which CI's Linux `all` legs install) and the plugin adapter
- [x] 2.4 The orders of design.md §3.2, each forced with `threading.Event`s: one
  closer against a running call; two closers against a running call (one lease
  taken, none leaked); a closer against a closer (stream `close()` while the
  reader's shutdown closes it, retry before and after the first closer's release:
  no lease left, teardown runs); a third call during a close (closed error, `closed`
  True); a call and `next()` during an inline `close()` on another thread (closed
  error; `next()` waits and goes on); `next()` while a read runs on another thread
  (`ArchiveyUsageError`, no hand-off). Known failure before PR 2 (review K6): a
  seekable TAR with `concurrent_operations=True`, `next()` on thread A while thread B
  is inside the current stream's `read()`, raises `CorruptionError` (the next member
  header "does not parse") on a valid archive. The `next()` refusal and the refused
  `next()` of 2.4a are PR 2's (`tests/test_pass_move_on.py`); 2.4a uses the plugin's
  solid pass (`is_solid`) in place of a 7z one, as the gated plugin can block a read
- [x] 2.4a Pass cleanup (design.md §3.2, C1): with a read of a 7z solid pass's
  current stream held open on another thread by an event, `reader.close()`, an
  explicit pass close and a refused `next()` each return with `source_closer()` not
  yet run and the folder open; when the gate opens, the decoder finishes its
  operation and the read raises the reader's closed error after `reader.close()`
  (K2, as `test_close_beside_a_blocked_yielded_stream_defers_the_wind_down` asserts
  today) or returns its bytes after a pass-only close or a refused `next()`; then
  the cleanup runs, then teardown. Plus the K19 orders: `s.close()` then an early
  `break`; `s.close()` then `reader.close()`; `s.close()` inline on B while
  `reader.close()` runs on C; `s.close()` handed off to a read, then
  `reader.close()`. Each: cleanup runs once, teardown runs. And an early `break`
  on an open reader whose cleanup raises, with the stream idle: the error comes out
  of `gen.close()` and the following `reader.close()` raises nothing (K30)
- [x] 2.4b Shared handle (design.md §3.2, C4): under `concurrent_operations`, a read
  on stream A holds the `HandleLock`; `reader.close()` on another thread returns at
  once; B's inner close runs on A's way out, teardown after it; A's read raises the
  reader's closed error once its handle operation ends (K2). B's own `close()` on
  an open reader instead waits for A's one handle operation and raises B's close
  error if it fails (spec "Member-stream closes"). The queue (C6): a closer paused
  after picking the queue while the drainer empties it; both closes and both lease
  drops run once. Also (C10) a refused call on B between B's queued close returning
  and the drainer's release takes no obligation; B finishes once, after the
  release, with its failure recorded first. And (C11) with the reader open, the
  collector finalizing B on the thread that holds the handle queues, on another
  thread waits one operation; a lone `LockedStream` layer's `(None, close)` entry
  runs once;
  also the closer's retry succeeding (no double close, the lease count drops once),
  and both of B's tries failing while A is still in the read (`reader.close()`
  returns at once, B's `_close` runs once, each lease drops once, after A leaves the
  handle); and the queued close raising (B's `_close` ran once, each lease drops
  once, teardown runs, and the failure comes out with any teardown failure as the
  matrix's `ExceptionGroup`, C8)
- [x] 2.4c `verify()` (C2) in seekable and forward-only modes reaches its level on a
  fresh member of each format; a callback inside the verify that reads the stream
  gets `ArchiveyUsageError`
- [x] 2.4d Close reason (C5): read after a successful `next()` raises
  `ArchiveyUsageError` in TAR, ZIP, plugin and random-access passes; read after an
  explicit `close()` (before `next()`) raises the closed error; a reader close after
  `next()` keeps `ArchiveyUsageError`; and the move-on under
  `concurrent_operations` with a sibling's read holding the handle (the move-on
  waits for that one operation) still gives `ArchiveyUsageError`
- [x] 2.5 `stream_after_end()`'s seek outside the lock (design.md §3.5)
- [x] 2.6 One error type for a read after the pass moved on (`ValueError` in TAR
  and ZIP, `ArchiveyUsageError` in the plugin adapter; design.md §3.5a). RULED
  2026-12-09: `ArchiveyUsageError` everywhere

## 3. PR 1: per-stream call lock (deep tier)

- [x] 3.1 `ArchiveStreamImpl._call_lock`, `_close_pending`, `_hand_off_leased`;
  `_close_locked()` and `_release()` as the only close and release paths;
  `_close_or_hand_off()`; `_close_pending` never cleared once set (task 2.4's
  closer-against-closer order, retry after the first release, is its red test);
  hand-off lease in `ReaderState`; the teardown hook gets the
  raising exception from the exit path (design.md §3.2); `_close_reason` (§3.1);
  `_inner` states and `_finish()` with the three run-once obligations (test: close
  a stream, then `read()` it three times; the reader's lease count drops once);
  the pass cleanup as the `then` tail of the current stream's close (§3.2)
- [x] 3.1a Composite calls: list every public stream method that calls another
  public method of the same stream (`verify()` first; IOBase `readline`,
  `readlines`, iteration); each takes the claim once and uses private operations
  (design.md §3.1); a test calls each public method once on a fresh stream; and a
  complete subclass of `ArchiveStream` that defines only the abstract API still
  verifies (C7)
- [x] 3.1b `HandleLock`: one stable deque, release-then-check deferred closes from
  the shutdown and the collector, on any thread; member `close()` and the move-on
  keep the blocking take; deferred failures join the close-time failures
  (design.md §3.2, C4, C6, C8); the layer queues when this thread holds the lock or
  the reader is closing (`HandleLock` given `ReaderState.closing`), else blocks; a
  lone `LockedStream` layer closed on the thread that holds the lock queues
  (`test_a_close_under_its_own_handle_lock_waits_for_the_release` stays, K29)
- [x] 3.2 Remove `_stream_calls`, `enter_stream_call`, `exit_stream_call`,
  `enter_stream_close`, `claim_stream_close`, `_close_claimed`; `_running_locked`
  without stream calls
- [x] 3.3 `DiagnosticScope.owner` on member-stream scopes only; the walk replaces
  only `ident in _stream_calls` in K5, `resume`, `enter_info`, `_inside_call_locked`
  and `defer_implicit_close`, walked only when the stack is not empty; the token,
  info and `callback_depth()` parts stay
- [x] 3.4 The collector-close queue kept, decided from `__del__` by the scope walk,
  drained by the outermost call's way out
- [x] 3.5 `openspec/specs/reader-concurrency/spec.md`, same commit as the code:
  "Member-stream closes" (a stream `close()` no longer counts as a running call; the
  hand-off of design.md §3.2), "Collector closes" (queued as before, decided in
  `__del__`), the misuse cases of design.md §4, and both "Callbacks
  and lock scope" sentences quoted in design.md §3.5b
- [x] 3.6 Measure (design.md §6) and put the numbers in the PR body (PR 2011 body:
  TAR 957M before, 960M after, neutral; the gain is PR 2)

## 4. PR 2: the streaming path

- [x] 4.1 `LockedStream` dropped on the streaming TAR reader and the plugin
  adapter's streaming walk without `concurrent_operations`, per Q2; the move-on
  refusal tested in TAR, ZIP, plugin and random-access passes, with the read on the
  other thread blocked before the walk steps, so the test fails if the acquire comes
  after the walk moves (design.md §3.2, §3.5a)
- [x] 4.1a A read after the pass moved on raises `ArchiveyUsageError` in TAR and ZIP
  (was `ValueError`), as in the plugin adapter (task 2.6); CHANGELOG Breaking line
- [x] 4.2 ~~`_stop_if_closed` folded into the call exit~~ (measured under 0.3% of a
  pass: left out under the readability rule); scope push inlined into `read()` by
  PR 2020, with the lifecycle check
- [x] 4.3 Measure; the instruction and benchmark rows of the gate of design.md §6 pass
  on TAR and ZIP. The wall-time A/B row (`curve.sh`) was not run: the release
  benchmark-compare run below took its place. Instructions per
  pass at the v0.6.0 tag, 2,000 members of 1 KiB: TAR 833M (0.5.1 936M, −11%), stored
  ZIP 992M (1,058M, −6%), deflate ZIP 1,042M (1,107M, −6%). The ZIP gap the maintainer
  accepted on 2026-12-10 (+6%) was closed by PRs 2018 to 2020. The release
  benchmark-compare run against v0.5.1 on the final release head flagged nothing
  slower beyond noise

## 5. Close

- [x] 5.1 Tell the release thread to rerun the benchmark and gates (2026-12-10; 0.6.0
  shipped with this change)
- [x] 5.2 Archive this change
