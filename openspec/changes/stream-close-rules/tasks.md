## 1. Plan

- [x] 1.1 Q1: a call on a busy stream raises `ArchiveyUsageError`, on any thread
  (design.md §5; maintainer, 2026-12-09)
- [x] 1.2 Q2: no `LockedStream` on a streaming reader without `concurrent_operations`;
  a pass refuses to move on while another thread is in a call of its stream
  (design.md §3.5; maintainer, 2026-12-09)
- [ ] 1.3 Q3: two implementation PRs (design.md §5)

## 2. Checks before code (test-first)

- [ ] 2.1 A test per callback that can run inside a member-stream call (source read,
  diagnostic, log handler, password provider) proving it runs under the stream's
  diagnostic scope (design.md §3.3)
- [ ] 2.2 The busy-path test: `reader.close()` from another thread while a read is in
  its inner layer; inner close after the read, teardown after that, 1,000 runs,
  CPython and free-threaded CPython (design.md §6)
- [ ] 2.3 Per backend: every lock a dropped stream's close can take
  (`_LEVEL_LOCK`, TAR `_level_lock`, RAR spool lock, adapter `_data_walk_lock`, the
  handle lock), each with a collector test inside a sibling's read (design.md §3.4)
- [ ] 2.4 The orders of design.md §3.2, each forced with `threading.Event`s: one
  closer against a running call; two closers against a running call (one lease
  taken, none leaked); a closer against a closer (stream `close()` while the
  reader's shutdown closes it, retry before and after the first closer's release:
  no lease left, teardown runs); a third call during a close (closed error, `closed`
  True); a call and `next()` during an inline `close()` on another thread (closed
  error; `next()` waits and goes on); `next()` while a read runs on another thread
  (`ArchiveyUsageError`, no hand-off)
- [ ] 2.5 `stream_after_end()`'s seek outside the lock (design.md §3.5)
- [x] 2.6 One error type for a read after the pass moved on (`ValueError` in TAR
  and ZIP, `ArchiveyUsageError` in the plugin adapter; design.md §3.5a). RULED
  2026-12-09: `ArchiveyUsageError` everywhere

## 3. PR 1: per-stream call lock (deep tier)

- [ ] 3.1 `ArchiveStreamImpl._call_lock`, `_close_pending`, `_hand_off_leased`;
  `_close_locked()` and `_release()` as the only close and release paths;
  `_close_or_hand_off()`; `_close_pending` never cleared once set (task 2.4's
  closer-against-closer order, retry after the first release, is its red test);
  hand-off lease in `ReaderState`; the teardown hook gets the
  raising exception from the exit path (design.md §3.2)
- [ ] 3.2 Remove `_stream_calls`, `enter_stream_call`, `exit_stream_call`,
  `enter_stream_close`, `claim_stream_close`, `_close_claimed`; `_running_locked`
  without stream calls
- [ ] 3.3 `DiagnosticScope.owner`; same-thread checks from the scope stack, walked
  only when the stack is not empty: `close()`, `resume`, `enter_info`,
  `_inside_call_locked`, `defer_implicit_close`
- [ ] 3.4 The collector-close queue kept, decided from `__del__` by the scope walk,
  drained by the outermost call's way out
- [ ] 3.5 `openspec/specs/reader-concurrency/spec.md`, same commit as the code:
  "Member-stream closes" (a stream `close()` no longer counts as a running call; the
  hand-off of design.md §3.2), "Collector closes" (queued as before, decided in
  `__del__`), and the misuse cases of design.md §4
- [ ] 3.6 Measure (design.md §6) and put the numbers in the PR body

## 4. PR 2: the streaming path

- [ ] 4.1 `LockedStream` dropped on the streaming TAR reader and the plugin
  adapter's streaming walk without `concurrent_operations`, per Q2; the move-on
  refusal tested in TAR, ZIP, plugin and random-access passes, with the read on the
  other thread blocked before the walk steps, so the test fails if the acquire comes
  after the walk moves (design.md §3.2, §3.5a)
- [ ] 4.1a A read after the pass moved on raises `ArchiveyUsageError` in TAR and ZIP
  (was `ValueError`), as in the plugin adapter (task 2.6); CHANGELOG Breaking line
- [ ] 4.2 `_stop_if_closed` folded into the call exit; scope push inlined into `read()`
- [ ] 4.3 Measure; the gate of design.md §6 passes on TAR and ZIP

## 5. Close

- [ ] 5.1 Tell the release thread to rerun the benchmark and gates
- [ ] 5.2 Archive this change
