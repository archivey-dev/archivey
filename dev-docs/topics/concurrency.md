# Threads, passes and closing

**In one minute.** A reader belongs to one thread at a time, unless it was opened with
`concurrent_operations=True`. Then many threads can look members up and read them at
once, each on a stream of its own. A *pass* has the reader to itself in both modes:
`stream_members()`, `extract_all()`, `verify_all()`, and on a `streaming=True` reader
also iteration and `members_report()`. `close()` never waits: running calls stop at
their next check, and the last one out releases the file. `ReaderState`
(`internal/reader_state.py`) decides all of this and does no I/O. The guide's [readers
and members](../guide/04-readers-and-members.md#who-may-call-what-and-who-closes) page
draws the states, and users read
[`docs/reading.md`](../../docs/reading.md#several-members-at-once).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/reading.md` change only together with that page.
Everything else on this page describes how it works today and may change.

**Several threads**

| Guarantee | Why |
| --- | --- |
| With `concurrent_operations=True` (which `streaming=True` does not accept), any number of member streams from `open()` can be open at once and read from different threads, on every format. Each gives its own member's bytes. The archive's cost never makes a call illegal, it only makes it slow | A thread pool that works on a ZIP must work on a 7z. `reader.cost` tells the caller what it will pay |
| The lookup calls (`open()`, `read()`, `get()`, `members()`, `members_report()`, iteration) can run at the same time there. When several need the member list, one builds it and the others wait for it | Workers need no warm-up call and no lock of their own |
| One stream serves one thread at a time. A second call on a stream that is in a call raises `ArchiveyUsageError` at once, and the running call is untouched | A file object has one position, so two readers of it would each get part of the data. Waiting would hide the bug |
| None of this depends on the GIL | Free-threaded Python is supported, and a rule that holds by accident of the interpreter would break there |
| Without the flag, one member stream is open at a time and overlapping calls raise `ArchiveyUsageError` | Many open streams can be very slow on a solid archive or a remote file, so the caller asks for them. The mistake shows up in development, on any format |

**Passes**

| Guarantee | Why |
| --- | --- |
| A pass has the reader to itself, with or without the flag. Beside it, `open()`, `read()`, `get()`, `members()`, `members_report()`, iteration and a second pass raise `ArchiveyUsageError`, from the loop body, a callback or another thread, and the pass goes on | The same code gives the same result on every format. On some formats the call would work and on others it would move the pass's decoder |
| No pass starts beside a running call, and `stream_members()`, `extract_all()` and `verify_all()` do not start beside an open stream from `open()`. `extract_all()` checks before it creates anything | The same rule from the other side |
| `format`, `info`, `cost`, `diagnostics`, `member in reader` and `members_report_if_available()` work beside a pass, and `close()` too | They read nothing the pass is using, and a program needs them to show progress and to stop |
| Moving a pass on closes the stream it gave before, and a later call on that stream raises `ArchiveyUsageError`. If another thread is in a call on that stream, the pass raises `ArchiveyUsageError` and ends | A pass reads forward once, so an old stream has nothing left to read from |
| **What nothing refers to never blocks a call.** A pass left with `break`, or a stream never closed, is collected before archivey refuses a call because of it, on every Python | Otherwise the refusal would depend on when the garbage collector ran |

**Closing**

| Guarantee | Why |
| --- | --- |
| `close()` marks the reader closed and returns. It never waits for another thread and never raises because one is busy | It is how a program stops a long extraction, also from its own `on_progress`. A wait could deadlock, and a refusal would leave no way to stop |
| From then on every call on the reader raises `ArchiveyUsageError`, and a call on a member stream raises the closed-file `ValueError`, as for any Python file. A call that was running raises the same at its next check | One error to expect. A read can take as long as one call to the source or a plugin does, because nothing interrupts that |
| The archive file and any helper process are released exactly once: when `close()` returns if nothing was running, otherwise when the last running call returns | Join your threads and the file can be deleted, on Windows too |
| Closing a reader or a stream again does nothing | `with` blocks and cleanup code overlap |
| A failure to release is raised once (through `sys.unraisablehook` when the garbage collector does the release), and never replaces an error that is already on its way: it is attached to that one | The first error is the one that explains what happened |
| Closing a member stream releases what it holds even when its own close fails | A failed close must not keep the file open |

**The caller's functions**

| Guarantee | Why |
| --- | --- |
| A function the caller passed (`on_diagnostic`, `on_progress`, `on_source_read`, a password provider, `members=`, `filter=`) runs on the thread whose call needs it, before that call returns. Archivey never calls it from a thread it started. The one exception is a stream or pass the caller dropped without closing: Python closes it on whatever thread frees it | Code that uses thread-local state, a GUI or a database connection breaks on a foreign thread |
| Inside one, the reader's metadata is readable and the reader's `close()` works. A call that reads the archive raises `ArchiveyUsageError`, and so does the `close()` of a member stream: to stop the call, close the reader. That covers reads and seeks of the reader's other open streams, and the refused stream can still be read after the call. Inside a read of a member stream the lookups (`get()`, `members()`) work too | The call around it holds the reader, so reading would deadlock or move its position |
| One password request runs at a time per reader. A thread that needs another waits. A provider that reads the same reader raises instead of deadlocking, also through `asyncio.to_thread` or a copied context | A provider usually asks a person, and two prompts at once help nobody |

## 1. Limits worth knowing

- **A logging handler can run on a thread of archivey's.** The thread that feeds the
  volumes of a RAR set to `unrar` logs at DEBUG when it cannot remove a temporary file.
- **A plain helper thread cannot be recognised.** A password provider that starts a bare
  `threading.Thread`, lets it read the same reader and waits for it, deadlocks. Archivey
  sees an independent worker, which rightly waits for its turn.
- **A provider can be asked more than once** for the same password when threads touch
  several encrypted members first. A waiting thread does not look at what the call
  before it found.
- **Threads do not make every format faster.** TAR and ISO share one handle, so reads
  take turns, and a solid block can be decoded once per open stream.
- **A caller's stream closed by the caller** while archivey reads it gives a typed
  error, not empty data.

## 2. How it works

**Tokens.** Each call takes a token: a pass is the *root*, archivey's own calls under it
are *children*, and short lookups are *workers*. The scope of a pass covers only
archivey's own calls and is suspended around every caller function, which is what makes
a re-entrant call recognisable. A `read()` or `open()` of a small member can read it in
one step, before there is a member stream. Its token then counts as an open stream,
because the step moves the shared handle as a stream does. A refusal for an overlap runs
a garbage collection and tries once more. One that no collection can clear (a closed
reader, a callback) does not.

**The member list** is built in private state and published once, with links resolved. A
build that fails publishes nothing, and the next caller, or a waiting one, builds again.
`members()` returns a copy.

**Leases.** Each open stream holds a lease on the archive, and so does the reader. The
last lease to go runs the teardown, once and with no retry. The module docstring of
`reader_state.py` has the state diagram.

**`close()` beside a running call.** Each stream has a *call claim*. No call waits for
it, except a pass moving on, which waits for a close of its current stream that is
already under way. A close that finds a stream in a call leaves the inner close to that
call's way out. A pass suspended at a `yield` is wound down by the `close()`: the last
stream it gave, then the pass's own resources, then other open streams, then the
archive. Every step runs even when an earlier one fails. Two failures come out as an
`ExceptionGroup`. An interrupted `close()` leaves its step to the next one, or to the
collection of the pass.

**Closing one stream** on an idle reader is synchronous. From a callback inside a call
of the same reader it raises, because that call may hold the shared handle. A stream the
garbage collector frees inside such a call has its close queued until the call ends.

**Interrupts.** An interrupt (Ctrl-C) can land between any two steps of a call. What a
step of the reader puts on for its own length comes off on every way out: the mark that
the reader is listing, the listing's count of decoded bytes, and the scope of a listing
step or of a small member read in one step. Each goes on inside the `try` that takes
it off, and taking it off is safe to do twice, so an interrupt in the cleanup is
answered by one more try. A listing that was already published stays published when the
interrupt lands after that store, and a thread that waits for a listing is woken
whichever line of its completion the interrupt lands on. The claim on the listing
(`ReaderState.begin_materialization`) names its thread before the state says it is
taken, and is taken inside the `try` that gives it back, so a call interrupted while it
took the claim gives back its own and never another thread's. Giving the claim back is
safe to do twice, and a call that gives it back on its normal way out tries once more
after an interrupt.

Three things an interrupt can still leave, all of them a refusal or a late release and
never wrong bytes:

- **A token or a claim that the interrupted call just took or was about to give back.**
  A stream's call claim is a lock, so is the claim on a TAR's handle, and the token of a
  pass or of a worker is the answer of a function. The interrupt can land after the
  claim was taken and before the `try` that gives it back, or as the call gives it back.
  No handler can then tell "this call holds it" from "another thread took it since": a
  lock has no owner, and the answer of a function reaches the caller's frame after the
  point where a signal is checked. The stream or reader then refuses later calls as made
  from inside the first, a close of that stream waits for a call that is over, and the
  archive, with an `unrar` that still runs for it, is released when the reader is
  collected. Open the archive again to go on.
- **What a format's opener made before the interrupt.** The opener still owns it, and
  nothing else knows it. It is released when the reader closes.
- **A second interrupt inside the handler of the first.** Every handler is code that an
  interrupt can stop, so a retry there only moves the window.

**Locks.** Reader-state locks are taken in the order lifecycle and operation, member
list, password, and none is held while a key is derived or a decoder works. Two locks
can be held while a caller's function runs. One is the stream's call claim, which no
callback can wait for. The other is the lock on a shared handle, because the source
calls `on_source_read` inside a read. So a member stream refuses a read from such a
function before any of its layers runs (`ReaderState.refuse_callback_read`). A refusal
further down would pass through layers that take it for a failure of the source: one
holds it for the next read, and a decoder gives up for good. Below that, a thread that
already holds the lock is still refused where it would wait for itself or move the
handle under the read around it (`HandleLock`, `SharedSource`), because a logging
handler or the caller's own file object can come back in too, and archivey does not see
those start. One read still meets that lower refusal: a function called inside a read
of this reader that reads another reader, opened over a member stream of this one. The
outer reader refuses it, below the inner reader's decoders. A stream lets go of its
state lock before it closes its inner stream, cleans up in the format's reader or gives
its lease back, because each of these may take a handle lock or record a diagnostic.
The lock on a shared handle is a leaf: nothing else is taken under it. The walk lock
that orders a listing is the exception. It stays held while a password provider answers
for that listing.

**What a format must do.** Archivey's own readers give each stream a view with a
position of its own over one shared source. A library handle that seeks and then reads
(TAR, ISO) is used under one lock per reader, for its closes too. A random-access TAR
opened without the flag has no lock, because only one call at a time gets past the
live-stream gate. In the lock's place it holds a claim that raises `ArchiveyUsageError`
when it is already taken (`OverlapTripwire`): a shortcut that forgot the gate then
fails, where it would have returned another member's bytes. Opening a member keeps
nothing on the reader that another open could overwrite. What a plugin's reader may
assume is in [`docs/adding-a-format.md`](../../docs/adding-a-format.md).

## 3. Decisions

- **`close()` marks and returns** (maintainer, 2026-11-24). Waiting for workers and
  refusing beside them were both tried. The comparison is in
  [`investigations/close-under-concurrency/`](../investigations/close-under-concurrency/).
- **A pass is exclusive in both modes** (maintainer, 2026-11-24). Earlier rules allowed
  some lookups beside a pass on some formats.
- **One call at a time on a stream, refused and not queued** (maintainer, 2026-12-09).
- **The call claim stays a plain lock** (agent, 2026-12-29). A claim that records its
  owner in one step would let a handler give back exactly its own claim after an
  interrupt. It costs an allocation on every read and a rewrite of the close hand-off,
  to turn one refusal in a window of two bytecodes into a retry. A blocking `with` on
  the lock would close the window too, and would make a second call wait where it is
  refused today.
- **Inside a callback `info` is a snapshot** (maintainer, 2026-11-25), because a live
  answer would enter the format's reader in the middle of its own call.
- **The flag is about the number of streams, not their speed.** Archivey does not refuse
  a slow pattern on a solid archive: it reports it (`SOLID_OPEN_REDECOMPRESSES`).

## 4. Verify

```bash
./scripts/test.sh tests/test_reader_state.py tests/test_close_cancels.py \
    tests/test_close_deferred.py tests/test_stream_close_orders.py \
    tests/test_concurrent_*.py tests/test_pass_move_on.py
```

The interrupt rules are held by the tests named `test_an_interrupt_*` in
`tests/test_read_after_failure.py`, which interrupt every line of a call in turn.

CI runs the tests marked `concurrent_reader` on a free-threaded build as well.
