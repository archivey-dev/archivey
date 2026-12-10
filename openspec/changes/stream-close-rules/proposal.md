## Why

0.6.0 reads members 10 to 25% slower than 0.5.1 (TAR and ZIP passes, many small
members). An instruction bisect (thread "Cut the 0.6.0 per-member slowdown",
2026-12-08) put most of the cost on the close rules of the concurrency cut (PR 1834),
then on the TAR salvage hooks and small additions since. PRs 2007, 2008 and 2009 cut
what could be cut without changing a rule: a 2,000-member TAR pass went from 1,128M
to 954M instructions (0.5.1: 936M). Wall time is still about 10% slower than 0.5.1:
the new code makes more distinct calls and takes more locks, and so misses the
caches more often (0.5.1: 13.7M I1 and 12.4M D1 misses per pass; now 15.6M and
14.3M).

What is left is the price of the rules themselves. Measured by bytecode operations
per member against 0.5.1 (sys.settrace, opcode events):

| cost | ops per member |
|---|---|
| `enter_stream_call` + `exit_stream_call` (reader lock, dict by thread ident, `sys.exception()`) | 83 |
| `HandleLock.__enter__` / `__exit__` (streaming TAR wraps every read) | 81 |
| `LockedStream.read` / `close`, `DelegatingStream.__init__` | about 60 |
| `_close_owned`, `claim_stream_close`, `_inner_closed`, `_stop_if_closed`, `__del__` check | 71 |
| `_close_scoped` / `_in_scope` (diagnostic scope push and pop) | 64 |
| `caller_stop.boundary` | 18 |

The maintainer chose to redesign these rules rather than trim around them
(2026-12-09), and does not want to ship 0.6.0 significantly slower than 0.5.1.

## What Changes

- Member streams: a per-stream call lock replaces the reader-wide stream-call count.
  `close()`, the reader's stream shutdown and a pass's wind-down take it without
  waiting, and a busy stream is closed by its own running call after it releases the
  lock. A call on a busy stream raises `ArchiveyUsageError` (Q1).
- `ReaderState`: `_stream_calls`, `enter_stream_call`, `exit_stream_call`,
  `enter_stream_close` and `claim_stream_close` go. The collector-close queue stays,
  decided in `__del__` only. `_running_locked` no longer
  looks at stream calls: a stream holds teardown back through its lease.
- The same-thread checks (a callback or logging handler closes a stream of the
  reader whose call it runs in, or moves a pass on) find a member-stream call by
  walking the thread's diagnostic scope stack when they run (a member stream's
  scope names its reader); their other tests (pass token, live `info`, callback
  depth) stay as today.
- Streaming TAR without `concurrent_operations`: no `LockedStream`, and a pass
  refuses to move on while another thread reads its stream (Q2).
- Tests: every close-rule test stays. New tests cover the busy-stream hand-off on
  free-threaded CPython and the collector finalizing a stream inside a sibling's read.

## Capabilities

### Modified Capabilities

- `reader-concurrency`: the "Member-stream closes" and "Collector closes"
  paragraphs (how a `close()` from another thread meets a running read), and three
  misuse cases that are undefined today and raise `ArchiveyUsageError` after
  (design.md §4).

## Impact

- `src/archivey/internal/reader_state.py`, `streams/archive_stream.py`,
  `streams/streamtools/locked.py`, `base_reader.py`, `backends/tar_reader.py`,
  `format_adapter.py` (only where it wraps streams in `LockedStream`).
- No public API change. No plugin contract change: plugins still need no lock of
  their own (maintainer, 2026-11-24).
