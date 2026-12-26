"""A native decoder in a child process: the parent's side of ``decoder_worker.py``.

:class:`DecoderChild` is one decoder object living in a child process. It forwards
each call to the child unchanged and keeps the state the child reported with its last
reply, so the codec that uses it cannot tell it from the native object, except that a
native crash costs the member and not the caller. The proxies in
``codecs/isolated.py`` give it each library's surface.

Children come from a small pool. A decoder takes a child of its own when it is built,
so a crash is charged to exactly the decoder whose request was in flight, and threads
decode in parallel. It gives the child back when it is closed or collected: the child
waits for the next decoder, which skips the 12 to 18 ms a start costs, unless the
decoder reported an error, died or was interrupted, or the codec is one whose known
fault is a corruption that need not crash at once (PPMd); that child is ended. Idle
children are ended at interpreter exit, and a forked process forgets its parent's.
"""

from __future__ import annotations

import atexit
import marshal
import os
import subprocess
import threading
import weakref
import zlib
from pathlib import Path
from typing import Any, cast

from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ReadError,
    ResourceUnavailableError,
)
from archivey.internal.streams.child_process import (
    describe_exit,
    is_crash,
    mark_no_verdict,
    outside_death_error,
    python_argv,
    reap,
    spawn,
    unavailable_reason,
)
from archivey.internal.streams.codecs.decoder_worker import (
    CALL,
    CLOSE,
    ERR,
    FRAME,
    GET,
    OK,
    OPEN,
    parse_error_payload,
    read_exact_or_none,
)
from archivey.internal.streams.kept_errors import unraised

WORKER = Path(__file__).with_name("decoder_worker.py")

# The most idle children the pool keeps for any stream to take. Members are mostly read
# one after another, so one or two are reused in turn; more than this serve only many
# threads at once. A search's own child (``_Process.bound``) is not counted.
MAX_IDLE = 4
# Decoders one child serves before it is ended. A fault that corrupts a child's memory
# without crashing it at once can surface on a later decoder; a bound on how many it
# serves bounds how long such a state can live. The decoders of one stream (a gzip
# file's members, one after another) count as one: they all decode the same input, and
# a file cut into many tiny units would otherwise start a process for every 64.
MAX_DECODERS_PER_CHILD = 64
# Input a decoder in a reused child records so that it can re-run in a fresh child (see
# ``DecoderChild``). Past it, the decoder moves to a fresh child at once.
REPLAY_LIMIT = 1 << 20
# More than any reply a request asks for: a frame claiming more is not one.
MAX_REPLY_BYTES = 1 << 40


class DecoderChildStartError(RuntimeError):
    """No working decoder child process could be started.

    The spawn failed (a sandbox that refuses ``fork``/``exec``, a process cap, a
    ``sys.executable`` that is not Python), the child died before its first reply, or it
    could not import the codec's library. The caller turns it into the error its
    setting calls for.
    """


class DecoderChildImportError(DecoderChildStartError):
    """The child started but could not import the codec's library: a package that is
    found but does not import (a broken wheel, a missing shared library)."""


class DecoderChildReportedError(RuntimeError):
    """The child reported an exception of a type the parent does not rebuild.

    No translator maps it, so it propagates: an unknown exception is a bug or an
    environment fault to map on purpose, not a verdict on the data.
    """


def start_error(reason: str) -> DecoderChildStartError:
    return DecoderChildStartError(f"cannot start the decoder process: {reason}")


def decoder_child_unavailable_reason(decoder: str) -> str | None:
    """Why no decoder child process can run, or ``None`` when one can (see
    :func:`~archivey.internal.streams.child_process.unavailable_reason`)."""
    return unavailable_reason(WORKER, decoder)


class _Process:
    """One worker process and its pipes. Not thread-safe: one decoder uses it at a
    time, and the pool hands it over under its lock."""

    def __init__(self) -> None:
        self.proc = spawn(
            python_argv(WORKER, start_error),
            start_error,
            stdin=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        # Whether a reply has ever come back: a death before that is a start failure.
        self.answered = False
        self.pid = os.getpid()
        # What this child finished and was given back from, counted as
        # ``MAX_DECODERS_PER_CHILD`` counts: a run of one stream's decoders is one.
        self.served = 0
        # The stream the last decoder belonged to, or ``None`` when it named none.
        self.stream: object | None = None
        # Whether a trial of ``stream`` failed here (``DecoderChild``'s ``trial``): the
        # child then serves no other stream, as one that reported any other error
        # serves nothing more.
        self.bound = False

    def owned(self) -> bool:
        """Whether this process started the child: a process created by ``fork``
        inherits the pipes, and must not write to them or reap the child."""
        return self.pid == os.getpid()

    def served_only(self, stream: object | None) -> bool:
        """Whether every decoder this child served belonged to ``stream``."""
        return stream is not None and self.stream is stream and self.served == 1

    def alive(self) -> bool:
        return self.owned() and self.proc.poll() is None

    def send(self, tag: int, arg: int, *parts: bytes) -> None:
        stdin = self.proc.stdin
        assert stdin is not None
        stdin.write(FRAME.pack(tag, arg, sum(len(part) for part in parts)))
        for part in parts:
            if part:
                stdin.write(part)
        stdin.flush()

    def receive(self) -> tuple[int, int, bytes, bytes]:
        """``(tag, argument, state bytes, output)`` of one reply. ``None`` halves are
        never returned: a pipe that ends raises ``EOFError``."""
        stdout = self.proc.stdout
        assert stdout is not None
        header = read_exact_or_none(stdout, FRAME.size)
        if header is None:
            raise EOFError
        tag, arg, size = FRAME.unpack(header)
        if tag not in (OK, ERR) or not 0 <= arg <= size or size > MAX_REPLY_BYTES:
            raise _NotAReply
        if tag == OK:
            state = read_exact_or_none(stdout, arg) if arg else b""
            output = read_exact_or_none(stdout, size - arg) if size > arg else b""
        else:
            state, output = b"", read_exact_or_none(stdout, size) if size else b""
        if state is None or output is None:
            raise EOFError
        self.answered = True
        return tag, arg, state, output

    def end(self, *, kill: bool = False) -> None:
        if self.owned():
            reap(self.proc, kill=kill)


class _Pool:
    """Idle worker processes, shared by every thread."""

    def __init__(self) -> None:
        # Reentrant: a decoder collected by the garbage collector gives its child back
        # from a finalizer, which can run inside any allocation, this lock's sections
        # included.
        self._lock = threading.RLock()
        self._idle: list[_Process] = []

    def take(self, *, fresh: bool = False, stream: object | None = None) -> _Process:
        """An idle child, or a new one; always a new one when ``fresh``. The child that
        last served ``stream`` is taken first, so two streams read in turn keep one
        each. One bound to another stream is never taken."""
        if fresh:
            return _Process()
        while True:
            with self._lock:
                process = self._pop_idle(stream)
            if process is None:
                return _Process()
            if process.alive():
                return process
            process.end()

    def _pop_idle(self, stream: object | None) -> _Process | None:
        """The idle child to take for ``stream``: called under the lock."""
        if stream is not None:
            for index, process in enumerate(self._idle):
                if process.stream is stream:
                    return self._idle.pop(index)
        for index in reversed(range(len(self._idle))):
            if not self._idle[index].bound:
                return self._idle.pop(index)
        return None

    def end_bound(self, stream: object) -> None:
        """End the idle children bound to ``stream``, which is done."""
        with self._lock:
            done = [p for p in self._idle if p.bound and p.stream is stream]
            self._idle = [p for p in self._idle if p not in done]
        for process in done:
            process.end()

    def give_back(self, process: _Process, stream: object | None = None) -> None:
        if not process.owned():
            return  # the parent's child, inherited through ``fork``: leave it alone
        if stream is None or process.stream is not stream:
            process.served += 1
            process.stream = stream
        if process.served >= MAX_DECODERS_PER_CHILD:
            process.end()
            return
        try:
            process.send(CLOSE, 0)
        except (OSError, ValueError):
            process.end()
            return
        except BaseException:
            # Interrupted part-way through the frame: no lease holds the child any
            # more, so it is ended here or never.
            process.end()
            raise
        with self._lock:
            if process.alive() and self._has_room(process):
                self._idle.append(process)
                return
        process.end()

    def _has_room(self, process: _Process) -> bool:
        """Whether the pool keeps ``process``: called under the lock. The children that
        serve one search each are apart from the others: with one limit for both, the
        open searches of other threads would leave no place for this one's child, and
        it would start a process for every trial."""
        if process.bound:
            return not any(p.bound and p.stream is process.stream for p in self._idle)
        return sum(not p.bound for p in self._idle) < MAX_IDLE

    def close_idle(self) -> None:
        """End every idle child. The pool stays usable."""
        with self._lock:
            idle, self._idle = self._idle, []
        for process in idle:
            process.end()

    def forget(self) -> None:
        """Drop the idle children without ending them: called in a forked child,
        whose copies of the pipes belong to its parent."""
        self._idle = []
        self._lock = threading.RLock()

    def idle_count(self) -> int:
        with self._lock:
            return len(self._idle)


POOL = _Pool()
atexit.register(POOL.close_idle)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=POOL.forget)


class _Lease:
    """A decoder's hold on its child, given back by :meth:`release` exactly once."""

    def __init__(self, process: _Process, reuse: bool, stream: object | None) -> None:
        self.process: _Process | None = process
        self.reusable = reuse
        self.stream = stream

    def release(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        if self.reusable:
            POOL.give_back(process, self.stream)
        else:
            process.end()


def _release(holder: list[_Lease]) -> None:
    holder[0].release()


def _unraised(exc: Exception) -> Exception:
    """A copy of ``exc`` that has never been raised (:func:`unraised`).

    A decoder keeps the error its child died with and raises it again on every later
    call (:class:`DecoderChild`), and the kept instance must never be the one raised
    (see :mod:`kept_errors`). When the raise comes from a decoder that the collector
    is finalizing (``PpmdDecoder.__del__`` sends its one-symbol decode at close), the
    new frames also reach, through ``f_back``, the code the collection interrupted,
    and the cycle keeps that code's locals alive past its return: a decoder there
    keeps its child process leased. A recorded death is built fresh and carries no
    notes.
    """
    return unraised(exc)


class _NotAReply(Exception):
    """The child's pipe held bytes that are not a reply frame."""


class _Died(Exception):
    """The child went away during a request (internal to :class:`DecoderChild`)."""

    def __init__(self, process: _Process, *, garbled: bool = False) -> None:
        super().__init__()
        self.answered = process.answered
        # A reply that is not a frame or carries a state ``marshal`` cannot read: the
        # pipe is out of step, and the child is ended (killed: it may be blocked on a
        # write) as if it had gone away.
        self.garbled = garbled
        process.end(kill=garbled)
        self.returncode = process.proc.returncode


# The exception types a child may report that are rebuilt as themselves, keyed by
# (module, qualified name) as ``decoder_worker.error_payload`` sends them.
_BUILTIN_ERRORS: dict[tuple[str, str], type[Exception]] = {
    ("builtins", cls.__qualname__): cls
    for cls in (
        ValueError,
        EOFError,
        MemoryError,
        OverflowError,
        OSError,
        RuntimeError,
        TypeError,
        SystemError,
        IndexError,
        KeyError,
        NotImplementedError,
    )
}


def rebuild_error(
    payload: bytes,
    known: dict[tuple[str, str], type[Exception]],
    unknown: type[Exception] = DecoderChildReportedError,
    native: frozenset[str] = frozenset(),
) -> Exception:
    """The exception an ``ERR`` payload reports: a ``NativeError`` when ``native``
    names its type (a package codec's ``CodecHandler.native_errors``, a builtin
    too), else the type ``known`` or the builtins table names, built from the
    message, else ``unknown`` naming the type."""
    module, name, _errno, message = parse_error_payload(payload)
    # The payload holds the qualified name (``Obj.Error``); a native error is named
    # by its class's own name, as in process (``native_codec._guarded``).
    own_name = name.rpartition(".")[2]
    if own_name in native:
        from archivey.formats import NativeError

        return NativeError(own_name, message)
    cls = (
        known.get((module, name))
        or known.get(("*", name))
        or _BUILTIN_ERRORS.get((module, name))
    )
    if cls is None:
        return unknown(f"{module}.{name}: {message}")
    return cls(message)


class DecoderChild:
    """One decoder object of ``codec`` in a child process.

    ``args`` and ``kwargs`` are the constructor's, sent with ``marshal``. ``known``
    maps the exception types the decoder raises to the types rebuilt here. ``reuse``
    lets the child serve another decoder after this one, if it ends cleanly.
    ``stateless`` says that no call needs an earlier one, so none is run again.
    ``setting`` names the ``process_isolation`` value that put this decoder in a child,
    for the error raised when a fresh child is needed part-way and none can start.
    ``stream`` stands for the stream this decoder decodes a part of: decoders built one
    after another with the same object count as one toward ``MAX_DECODERS_PER_CHILD``.
    ``trial`` is for a search that builds a decoder per candidate of one ``stream`` and
    expects most to fail: an error in ``known`` is the library's answer about the data,
    so the child goes on to the next candidate of the same search, and no other stream
    (``_Process.bound``; the search ends it with ``Natives.end_trials``). In a child
    that served nothing but this stream the error is taken without the re-run below.
    Otherwise every failed candidate would cost a new process or two, and hostile input
    chooses how many fail.

    A child that served earlier decoders may carry damage one of them left without
    crashing, so its crash or error is not blamed on this decoder at once: the decoder
    records what it sent (up to ``REPLAY_LIMIT`` bytes, then it moves to a fresh child
    straight away), re-runs it in a fresh child, and only that child's crash or error
    is the verdict. Decoders are deterministic, so the re-run reaches the same state.
    The output the caller already has is checked on the way: the re-run's output for
    each request must match it (CRC-32), or the call raises ``ReadError``, since the
    reused child gave wrong bytes that no later read can take back. Neither child's
    verdict is then charged to the data. A ``stateless`` decoder records nothing and
    stays in the reused child: only the call that failed runs again.

    After the child dies, every later call raises the same error again. After a request
    or its reply was interrupted (``KeyboardInterrupt`` part-way through), every later
    call raises ``ArchiveyUsageError``, and the child is ended at close (see
    :meth:`_abandon`): the rest of the request is still to be read, or the rest of the
    reply is still in the pipe.
    """

    # How a death during a request is reported: the subclass for PPMd keeps the
    # codec's own error types.
    describe = "decoder process"
    # Whether this decoder runs in a child under every setting but ``NONE``, which
    # decides the advice when no child can start (``isolation_error``).
    isolated_unless_none = False

    def __init__(
        self,
        codec: str,
        args: tuple[object, ...] = (),
        kwargs: dict[str, object] | None = None,
        *,
        known: dict[tuple[str, str], type[Exception]] | None = None,
        reuse: bool = True,
        stateless: bool = False,
        setting: str = "NATIVE_DECODERS",
        native_errors: frozenset[str] = frozenset(),
        stream: object | None = None,
        trial: bool = False,
    ) -> None:
        self._codec = codec
        self._stream = stream
        self._trial = trial
        self._setting = setting
        message: tuple[Any, ...] = (codec, args, kwargs or {})
        self._open_message = marshal.dumps(message)
        self._known = known or {}
        self._native_errors = native_errors
        self._reuse = reuse
        self._stateless = stateless
        self._state: dict[str, object] = {}
        self._input = b""
        self._unused = b""
        self._unused_stale = False
        self._interrupted = False
        # Never raise this instance: raise ``_unraised(self._death)`` (see there).
        self._death: Exception | None = None
        # True between the two replies to ``OPEN``: the library is imported and the
        # decoder is being built (see ``_death_error``).
        self._building = False
        # What was sent since ``OPEN``, while the child is a reused one (see the class
        # docstring); ``None`` in a fresh child. Each entry: the request, and the CRC-32
        # of the output it got.
        self._log: list[tuple[int, int, tuple[bytes, ...], int]] | None = None
        self._log_size = 0
        process = POOL.take(stream=stream)
        # A one-item list rather than the lease: the finalizer must not hold ``self``,
        # and ``_replace_process`` swaps in a new lease that the finalizer must release.
        self._holder = [_Lease(process, reuse, stream)]
        self._finalizer = weakref.finalize(self, _release, self._holder)
        try:
            if process.served and not (trial and process.served_only(stream)):
                self._log = []
            try:
                self._open()
            except Exception:
                if self._log is None or self._interrupted:
                    raise
                # The reused child failed to build the decoder: try a fresh one.
                self._log = None
                self._replace_process()
                self._open()
        except _Died as died:
            self._lease.reusable = False
            self.close()
            raise self._death_from(died) from None
        except BaseException:
            self._lease.reusable = False
            self.close()
            raise

    @property
    def _lease(self) -> _Lease:
        return self._holder[0]

    def _replace_process(self) -> None:
        """End the current child and take a fresh one."""
        self._lease.reusable = False
        self._lease.release()
        self._holder[0] = _Lease(POOL.take(fresh=True), self._reuse, self._stream)

    def _open(self) -> None:
        """Send ``OPEN`` and take its two replies (after the import, after the build)."""
        self._building = False
        tag, state, output = self._exchange(OPEN, 0, (self._open_message,))
        if tag != OK:
            exc = rebuild_error(output, self._known, native=self._native_errors)
            if isinstance(exc, KeyError):
                # No loader for this codec name: a bug in this process.
                raise start_error(str(exc))
            # Before its first reply the child runs only the library's import, so
            # any other error there is the import failing, whatever its type, as
            # ``deps.LazyOptional.load`` counts any exception here.
            raise DecoderChildImportError(
                "cannot start the decoder process: cannot import the "
                f"{self._codec} library: {exc}"
            )
        self._building = True
        tag, state, output = self._receive_raw()
        if tag != OK:
            raise rebuild_error(output, self._known, native=self._native_errors)
        self._building = False
        self._state = state

    # -- requests -------------------------------------------------------------------

    def _check_usable(self) -> _Process:
        """The current child, or raise why this decoder cannot send another request."""
        if self._death is not None:
            raise _unraised(self._death)
        if self._interrupted:
            raise ArchiveyUsageError(
                f"the {self.describe} was interrupted in the middle of a request "
                "or its reply, and this decoder cannot continue"
            )
        process = self._lease.process
        if process is None:
            raise ArchiveyUsageError("the decoder is closed")
        if not process.owned():
            raise ArchiveyUsageError(
                f"this decoder's {self.describe} belongs to the process this one was "
                "forked from; open the member again in this process"
            )
        return process

    def takes_requests(self) -> bool:
        """Whether :meth:`call` can still send a request (what :meth:`_check_usable`
        checks), so teardown asks nothing of a child that died, was interrupted or
        was given back."""
        try:
            self._check_usable()
        except Exception:  # noqa: BLE001 - whatever it raises, the answer is no
            return False
        return True

    def _exchange(
        self, tag: int, arg: int, parts: tuple[bytes, ...]
    ) -> tuple[int, dict[str, object], bytes]:
        """Send one request and take its reply. A child that goes away, or whose reply
        cannot be read, raises ``_Died``."""
        process = self._check_usable()
        try:
            process.send(tag, arg, *parts)
        except (OSError, ValueError):
            raise _Died(process) from None
        except BaseException:
            # Interrupted part-way through a request: the child is still reading it,
            # and would read the next frame as the rest of its payload.
            self._abandon()
            raise
        return self._receive_raw()

    def _receive_raw(self) -> tuple[int, dict[str, object], bytes]:
        """One reply: its tag, its state (decoded) and its output."""
        process = self._lease.process
        assert process is not None
        try:
            tag, _arg, raw, output = process.receive()
        except _NotAReply:
            raise _Died(process, garbled=True) from None
        except (EOFError, OSError, ValueError):
            raise _Died(process) from None
        except BaseException:
            # Interrupted part-way through a reply: the rest of it is still in the
            # pipe, and the next read would take its bytes for a reply header.
            self._abandon()
            raise
        try:
            state = marshal.loads(raw) if raw else {}
        except (EOFError, ValueError, TypeError):
            raise _Died(process, garbled=True) from None
        if not isinstance(state, dict):
            raise _Died(process, garbled=True)
        return tag, state, output

    def _abandon(self) -> None:
        """Give up on the child after an interrupt part-way through a frame: every
        later call refuses, and :meth:`close` ends the child instead of reusing it.
        The child is not ended here: ending it waits for it to exit (up to
        ``REAP_TIMEOUT``), and that wait must not run inside the interrupt."""
        self._interrupted = True
        self._lease.reusable = False

    def _request(self, tag: int, arg: int, *parts: bytes) -> bytes:
        """Send one request and return its output, re-running in a fresh child a crash
        or error from a reused one (see the class docstring)."""
        # Before the bound check: a move to a fresh child must not revive a decoder
        # that is closed, or one inherited through ``fork``.
        self._check_usable()
        if (
            self._log is not None
            and not self._stateless
            and self._log_size + sum(len(part) for part in parts) > REPLAY_LIMIT
        ):
            # Past the record's bound: move before sending, so the reused child never
            # gets a request the fresh one would have to run again.
            self._move_to_fresh_child()
        try:
            reply, state, output = self._exchange(tag, arg, parts)
        except _Died as died:
            if self._log is not None and is_crash(died.returncode):
                return self._rerun_fresh(tag, arg, parts)
            raise self._death_from(died) from None
        if reply != OK:
            if self._log is not None:
                return self._rerun_fresh(tag, arg, parts)
            exc = rebuild_error(output, self._known, native=self._native_errors)
            process = self._lease.process
            if (
                self._trial
                and process is not None
                and isinstance(exc, tuple(self._known.values()))
            ):
                process.bound = True
            else:
                self._lease.reusable = False
            raise exc
        self._state = state
        if self._log is not None and not self._stateless:
            self._log.append((tag, arg, parts, zlib.crc32(output)))
            self._log_size += sum(len(part) for part in parts)
        return output

    def _move_to_fresh_child(self) -> None:
        """Re-run everything sent so far in a fresh child, and go on there."""
        log, self._log, self._log_size = self._log, None, 0
        assert log is not None
        try:
            try:
                self._replace_process()
                self._open()
            except _Died as died:
                raise self._death_from(died) from None
        except Exception as exc:
            # Translated as when the decoder was opened: the same environment failure
            # must not reach the caller as a different error because it came later.
            self._lease.reusable = False
            self._lease.release()
            death = self._fresh_child_error(exc)
            self._death = _unraised(death)
            if death is exc:
                raise
            raise death from exc
        for tag, arg, parts, crc in log:
            if zlib.crc32(self._request(tag, arg, *parts)) != crc:
                self._lease.reusable = False
                raise ReadError(
                    f"the {self.describe} that had served earlier members gave output "
                    "that a fresh one does not reproduce, and part of it was already "
                    "returned; read this member again"
                )

    def _rerun_fresh(self, tag: int, arg: int, parts: tuple[bytes, ...]) -> bytes:
        self._move_to_fresh_child()
        return self._request(tag, arg, *parts)

    def _fresh_child_error(self, exc: Exception) -> Exception:
        """The error for a fresh child that could not be started and opened part-way
        through a member. PPMd overrides this for a model it cannot allocate."""
        if isinstance(exc, DecoderChildStartError):
            return isolation_error(
                str(exc), self._setting, isolated_unless_none=self.isolated_unless_none
            )
        return exc

    def _death_from(self, died: _Died) -> Exception:
        """Record the error for a child that went away, and return the error to raise,
        a copy where the type can be copied (:func:`_unraised`)."""
        self._lease.reusable = False
        self._lease.release()
        if died.garbled:
            self._death = ReadError(
                f"the {self.describe} sent a reply this process cannot read; "
                "the decoder may have written to the process's stdout"
            )
        elif not died.answered:
            # Never replied at all: it did not start, which says nothing about data.
            self._death = start_error(
                f"the {self.describe} exited before replying "
                f"({describe_exit(died.returncode)})"
            )
        else:
            self._death = self._death_error(died.returncode)
        return _unraised(self._death)

    def _death_error(self, returncode: int | None) -> Exception:
        """The error for a child that ended during a request (``returncode``): a crash
        is a verdict on the data, any other end is not. A death while the decoder is
        built (``_building``) is reported the same way: the constructor's arguments come
        from the archive. PPMd overrides this."""
        if is_crash(returncode):
            return CorruptionError(
                f"the {self.describe} crashed while decoding this data "
                f"({describe_exit(returncode)})"
            )
        what = f"the {self.describe} exited unexpectedly ({describe_exit(returncode)})"
        return outside_death_error(returncode, what)

    def call(
        self,
        method: str,
        data: bytes | bytearray | memoryview | None,
        args: tuple[object, ...] = (),
        kwargs: dict[str, object] | None = None,
    ) -> bytes:
        """Run ``method`` on the child's decoder, with ``data`` first when given;
        return its bytes (a non-bytes result is in :attr:`result`)."""
        request: tuple[Any, ...] = (method, args, kwargs or {}, data is not None)
        header = marshal.dumps(request)
        if data is None:
            # The input, if any, went another way (a keyword): the suffixes the
            # decoder keeps are fetched with ``GET``, not cut from an older input.
            self._input = b""
            out = self._request(CALL, len(header), header)
        else:
            if type(data) is not bytes:
                # The buffer's own bytes, as the in-process kernels and their twins
                # read them: never ``__bytes__``, which a subclass may override.
                data = memoryview(data).tobytes()
            self._input = data
            out = self._request(CALL, len(header), header, data)
        self._note_unused()
        return out

    def call_once(self, method: str) -> None:
        """Run ``method``, with no arguments, on the child's decoder at teardown: sent
        once and never re-run in a fresh child, as teardown may have side effects. A
        child whose reply is an error, or that went away, is not reused."""
        header = marshal.dumps((method, (), {}, False))
        try:
            reply, _state, output = self._exchange(CALL, len(header), (header,))
        except _Died as died:
            raise self._death_from(died) from None
        if reply != OK:
            self._lease.reusable = False
            raise rebuild_error(output, self._known, native=self._native_errors)

    def get(self, name: str) -> bytes:
        """The child decoder's ``name`` attribute, as bytes."""
        return self._request(GET, 0, name.encode("ascii"))

    # -- the state the last reply carried --------------------------------------------

    def flag(self, name: str) -> bool:
        value = self._state.get(name)
        if not isinstance(value, bool):
            # Stands in for the decoder lacking this attribute.
            raise AttributeError(name)  # noqa: TRY004
        return value

    def has(self, name: str) -> bool:
        return name in self._state

    def reported(self, name: str) -> object:
        """The kernel attribute ``name`` that archivey-speedups' host reported with the
        last reply (``decoder_worker._Codecs.report``)."""
        report = self._state.get("report")
        if not isinstance(report, dict) or name not in report:
            raise AttributeError(name)
        return cast("dict[str, object]", report)[name]

    @property
    def result(self) -> object:
        return self._state.get("result")

    def _note_unused(self) -> None:
        """Extend the copy of ``unused_data`` by what the last call added.

        What a decoder adds to ``unused_data`` is the end of the input it was just
        given, so the parent rebuilds it from its own copy. A length that does not
        fit that rule is fetched with ``GET`` when it is read.
        """
        size = self._state.get("unused_data")
        if isinstance(size, bytes):
            # Not a suffix of this call's input: the child sent the bytes.
            self._unused, self._unused_stale = size, False
            return
        if not isinstance(size, int) or size == len(self._unused):
            return
        grown = size - len(self._unused)
        if 0 < grown <= len(self._input) and not self._unused_stale:
            self._unused += self._input[len(self._input) - grown :]
        else:
            self._unused_stale = True

    def unused_data(self) -> bytes:
        if "unused_data" not in self._state:
            raise AttributeError("unused_data")
        if self._state["unused_data"] is None:
            return b""  # lz4.frame's None: every caller reads it as ``or b""``
        if self._unused_stale:
            self._unused = self.get("unused_data")
            self._unused_stale = False
        return self._unused

    def unconsumed_tail(self) -> bytes:
        size = self._state.get("unconsumed_tail")
        if isinstance(size, bytes):
            return size  # not a suffix of this call's input: the child sent it
        if not isinstance(size, int):
            # Stands in for the decoder lacking this attribute.
            raise AttributeError("unconsumed_tail")  # noqa: TRY004
        if size == 0:
            return b""
        if size <= len(self._input):
            return self._input[len(self._input) - size :]
        return self.get("unconsumed_tail")

    @property
    def served_before(self) -> bool:
        """Whether the child served another decoder before this one (tests)."""
        return self._log is not None

    def spoil(self) -> None:
        """End the child at :meth:`close` instead of giving it back: the decoder left
        the library in a state that must not serve another decoder."""
        self._lease.reusable = False

    def close(self) -> None:
        """Give the child back (or end it). Idempotent; raises only an interrupt (from
        ``reap``, which kills the child first)."""
        self._finalizer()


def isolation_error(
    reason: str, setting: str = "NATIVE_DECODERS", *, isolated_unless_none: bool = False
) -> ResourceUnavailableError:
    """The error for a decoder that ``process_isolation`` (``setting``) runs only in a
    child process, when no child can start. ``isolated_unless_none``: the decoder runs
    in a child under every setting but ``NONE`` (PPMd), so ``NONE`` is the only advice
    that helps."""
    instead = (
        "ProcessIsolation.KNOWN_CRASHES"
        if setting == "NATIVE_DECODERS" and not isolated_unless_none
        else "ProcessIsolation.NONE (not recommended for files you do not trust)"
    )
    error = ResourceUnavailableError(
        f"{reason}. process_isolation={setting} decodes this only in a child "
        f"process; use {instead} to decode it in this process."
    )
    mark_no_verdict(error)
    return error
