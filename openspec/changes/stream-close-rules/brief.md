# stream-close-rules — pay for close safety when a close comes, not on every read

**Status:** Plan only. No spec deltas: the implementation PRs edit
`openspec/specs/reader-concurrency/spec.md` in place where a rule's wording changes.
The maintainer chose this redesign on 2026-12-09 ("Redesign the close rules"), and
ruled the same day that 0.6.0 does not ship significantly slower than 0.5.1. This
change is part of that work, after PRs 2007, 2008 and 2009.

**Why it matters:** each read of a member stream now pays for rules that only matter
when a close comes at the same time: a reader-wide count of running stream calls
(a lock, a dictionary keyed by thread, and the exception being handled), a claim
before each inner close, a shared-handle lock that records its holder, and a queue of
collector closes. On a TAR pass of 2,000 members of 1 KiB, these cost about 300 of
the 377 extra bytecode operations per member against 0.5.1, and most of the extra
cache misses. Their purpose stays: a `close()` from another thread never takes a
decoder down under a running read, and a callback never closes a stream under the
read that called it.

**What it does:**

- Each member stream gets a call lock of its own. A read holds it. A close takes it
  without waiting: a free stream closes at once; a busy one is marked, and its
  running call closes it on the way out. The reader-wide count of stream calls goes.
- "Is this thread inside a read of this reader?" is answered from the diagnostic
  scope stack that each read already enters, only when a callback closes a stream or
  moves a pass on. No read pays for the question.
- The stream's lease on the reader, which exists today, holds teardown back until
  its inner close is done. The last lease out tears down, as now.
- The collector-close queue goes: a dropped stream's close waits only for the shared
  handle lock, and `HandleLock.defer` already handles that.
- A streaming reader without `concurrent_operations` stops wrapping its member data
  in a `LockedStream`, if the review confirms nothing else can touch the handle
  during a read (design.md §3.5, a question for the maintainer).

**After it lands:** the TAR pass costs no more than 0.5.1 plus 2% in instructions, and
its wall time on one runner is within 3% of 0.5.1 (design.md §6). Every test of the
close rules passes unchanged, except where design.md §4 names a deliberate change.
