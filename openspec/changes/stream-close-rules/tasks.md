## 1. Plan

- [ ] 1.1 Q1: a busy stream waits for another thread's call and refuses a callback's
  (design.md §5)
- [ ] 1.2 Q2: no `LockedStream` on a streaming reader without `concurrent_operations`
  (design.md §3.5)
- [ ] 1.3 Q3: two implementation PRs (design.md §5)

## 2. Checks before code (test-first)

- [ ] 2.1 A test per callback that can run inside a member-stream call (source read,
  diagnostic, log handler, password provider) proving it runs under the stream's
  diagnostic scope (design.md §3.3)
- [ ] 2.2 The busy-path test: `reader.close()` from another thread while a read is in
  its inner layer; inner close after the read, teardown after that, 1,000 runs,
  CPython and free-threaded CPython (design.md §6)
- [ ] 2.3 Per backend: does a dropped stream share state with a sibling's read outside
  the handle lock (solid 7z, RAR, codec streams)? Collector test for each
  (design.md §3.4)

## 3. PR 1: per-stream call lock (deep tier)

- [ ] 3.1 `ArchiveStreamImpl._call_lock`, `_close_pending`, `_close_or_hand_off()`;
  hand-off lease in `ReaderState`
- [ ] 3.2 Remove `_stream_calls`, `enter_stream_call`, `exit_stream_call`,
  `enter_stream_close`, `claim_stream_close`, `_close_claimed`; `_running_locked`
  without stream calls
- [ ] 3.3 Same-thread checks from the scope stack: `close()`, `resume`, `enter_info`,
  `_inside_call_locked`
- [ ] 3.4 Remove the collector-close queue (`defer_implicit_close`,
  `_implicit_closes`, `_drain_implicit_closes`, `finalized_after_close`)
- [ ] 3.5 `openspec/specs/reader-concurrency/spec.md` wording; the busy cases of Q1
- [ ] 3.6 Measure (design.md §6) and put the numbers in the PR body

## 4. PR 2: the streaming path

- [ ] 4.1 `LockedStream` dropped on a streaming reader without
  `concurrent_operations`, per Q2
- [ ] 4.2 `_stop_if_closed` folded into the call exit; scope push inlined into `read()`
- [ ] 4.3 Measure; the gate of design.md §6 passes on TAR and ZIP

## 5. Close

- [ ] 5.1 Tell the release thread to rerun the benchmark and gates
- [ ] 5.2 Archive this change
