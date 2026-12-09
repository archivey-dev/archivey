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
- [ ] 2.4 The hand-off of design.md §3.2 in each order, forced with events: one
  closer against the running call; two closers (one lease taken, none leaked); a
  third call arriving during the close (closed error, `closed` is True); a pass
  moving on while a read runs on another thread (`ArchiveyUsageError`, no hand-off)
- [ ] 2.5 `stream_after_end()`'s seek outside the lock (design.md §3.5)
- [ ] 2.6 Ask the maintainer: one error type for a read after the pass moved on
  (`ValueError` in TAR and ZIP, `ArchiveyUsageError` in the plugin adapter; design.md
  §3.5a)

## 3. PR 1: per-stream call lock (deep tier)

- [ ] 3.1 `ArchiveStreamImpl._call_lock`, `_close_pending`, `_close_or_hand_off()`
  with the release-then-check order; hand-off lease in `ReaderState`; the hook's
  entry exception read on the hand-off path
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
  refusal tested in TAR, ZIP, plugin and random-access passes (design.md §3.5a)
- [ ] 4.2 `_stop_if_closed` folded into the call exit; scope push inlined into `read()`
- [ ] 4.3 Measure; the gate of design.md §6 passes on TAR and ZIP

## 5. Close

- [ ] 5.1 Tell the release thread to rerun the benchmark and gates
- [ ] 5.2 Archive this change
