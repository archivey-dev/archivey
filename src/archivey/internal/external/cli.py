"""Find and identify an external decompressor on ``PATH``, or at the one path the
caller pinned, once per binary.

A program on ``PATH`` with the right name is not proof that it is the right program, so
each candidate runs once with an identification argv, and its banner decides. The
answer is cached by absolute path and stat identity, so later reads do not spawn the
probe again, and a binary replaced on disk is probed afresh.

RARLAB ``unrar`` (:mod:`archivey.internal.backends.rar.unrar`) and ``unar``
(:mod:`archivey.internal.external.unar`) are each one :class:`CliToolFinder`.

Once found, a program runs with its output on a pipe: :func:`spawn_for_stdout` starts
it, and a :class:`ProcessOutputStream` subclass owns it until close. Both the ``unrar``
and the ``unar`` read paths use them.
"""

from __future__ import annotations

import errno
import os
import subprocess
import threading
from abc import abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, BinaryIO, cast

from archivey.exceptions import (
    ArchiveyError,
    PackageNotInstalledError,
    ReadError,
    ResourceUnavailableError,
)
from archivey.internal.external.which import which
from archivey.internal.overrides import override
from archivey.internal.streams.child_process import (
    describe_exit,
    is_system_kill,
    spawn,
    wait_or_kill,
)
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.streamtools import DelegatingStream
from archivey.internal.win32_errors import ERROR_FILENAME_EXCED_RANGE
from archivey.terminal import display_path
from archivey.types import MissingComponent

# Seconds each probe of one binary may run: the identification run, and the finder's
# ``verify`` check where it runs one (``unar``'s RAR5 check reads this too). A binary
# that has not answered by then is remembered as unusable (see ``CliToolFinder``). With
# both, the worst case for one binary is twice this.
PROBE_TIMEOUT_SECONDS: float = 10


@dataclass(frozen=True, slots=True)
class Banner:
    """What one identification banner says: the right program or not, and its version."""

    identified: bool
    version: tuple[int, ...] | None


@dataclass(frozen=True, slots=True)
class _Probe:
    """One binary's cached probe answer, valid while its stat identity holds."""

    banner: Banner
    identity: tuple[int, int, int, int]
    timed_out: bool
    # Why a binary that identified and met the floor failed the finder's ``verify``
    # check, or ``None``.
    rejected: str | None = None


def stat_identity(path: str) -> tuple[int, int, int, int]:
    """``(st_dev, st_ino, st_mtime_ns, st_size)``: the identity a replaced binary cannot keep."""
    st = os.stat(path)
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


class CliToolFinder:
    """Locate one program on ``PATH``, or at the one path the caller pinned, and accept
    it only if its banner identifies it.

    ``names`` are tried in order; the first candidate that identifies and meets
    ``version_floor`` wins, so a lookalike or too-old program does not hide a usable
    one. ``fallback_candidates`` names absolute paths to try after every name on
    ``PATH``; it is called only when none of those is usable. ``parse_banner``
    receives stdout and stderr of ``<candidate> <probe_args>`` decoded as UTF-8 with
    replacement.

    ``component`` is the name a refusal's ``missing`` entry carries, when it is not
    ``display_name``. ``not_found`` replaces the refusal for a program that was not
    found, for a finder with more to say than ``install_hint``.

    Cache rules:

    - A durable answer is stored per absolute path with the binary's stat identity, so a
      lookalike costs one process per process lifetime, not one per member read.
    - A probe that runs out of time is stored as unusable. Re-probing would cost the
      full timeout on every read; the refusal names the binary and the timeout, so the
      cause stays visible. A replaced binary changes the stat identity and is probed
      again.
    - A probe that could not *start* the binary (``OSError``) is not stored. A
      ``PATH`` search that found nothing is kept briefly by
      :func:`archivey.internal.external.which.which`, so a program installed later is
      found without a restart, within a few seconds at most.

    ``verify``, when given, runs once on a binary that identified and met the floor,
    and returns why the binary must not be used, or ``None``. Its answer is stored
    with the banner, under the same rules. An ``OSError`` it raises means the check
    could not run, which says nothing about the binary: it is not stored, and the
    refusal says the check could not run and includes the error.
    """

    def __init__(
        self,
        *,
        display_name: str,
        names: Sequence[str],
        probe_args: Sequence[str],
        parse_banner: Callable[[str], Banner],
        version_floor: tuple[int, ...],
        install_hint: str,
        setting: str,
        verify: Callable[[str], str | None] | None = None,
        component: str | None = None,
        fallback_candidates: Callable[[], Iterable[str]] | None = None,
        not_found: str | None = None,
    ) -> None:
        self._display_name = display_name
        self._component = display_name if component is None else component
        self._fallback_candidates = fallback_candidates
        self._not_found = not_found
        self._setting = setting
        self._names = tuple(names)
        self._probe_args = tuple(probe_args)
        self._parse_banner = parse_banner
        self._version_floor = version_floor
        self._install_hint = install_hint
        self._verify = verify
        self._cache: dict[str, _Probe] = {}
        self._lock = threading.Lock()

    def clear_cache(self) -> None:
        """Forget every probe answer. For tests that swap binaries on ``PATH``."""
        with self._lock:
            self._cache.clear()

    def version_of(self, path: str) -> tuple[int, ...] | None:
        """The version in the banner of ``path``, a program :meth:`find` returned."""
        with self._lock:
            probe = self._cache.get(path)
        return None if probe is None else probe.banner.version

    def _floor_text(self) -> str:
        return ".".join(str(part) for part in self._version_floor)

    def _probe(self, path: str) -> Banner:
        completed = subprocess.run(
            [path, *self._probe_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
        text = ((completed.stdout or b"") + (completed.stderr or b"")).decode(
            "utf-8", errors="replace"
        )
        return self._parse_banner(text)

    def _meets_floor(self, banner: Banner) -> bool:
        return (
            banner.identified
            and banner.version is not None
            and banner.version >= self._version_floor
        )

    def _candidates(self, program: str | None) -> Iterator[str]:
        """The absolute paths to try, best first, each once. Lazy, so the fallback
        places are looked at only when no ``PATH`` hit is usable."""
        if program is not None:
            yield program
            return
        # Sample PATH once, so a concurrent ``os.environ`` rewrite cannot mix two values.
        path_env = os.environ.get("PATH", "")
        seen: set[str] = set()
        for hit in self._unpinned_hits(path_env):
            candidate = os.path.abspath(hit)
            key = os.path.normcase(candidate)
            if key not in seen:
                seen.add(key)
                yield candidate

    def _unpinned_hits(self, path_env: str) -> Iterator[str]:
        for name in self._names:
            hit = which(name, path_env)
            if hit is not None:
                yield hit
        if self._fallback_candidates is not None:
            yield from self._fallback_candidates()

    def find(self, *, purpose: str, program: str | None = None) -> str:
        """Return the absolute path of a usable binary, or raise ``PackageNotInstalledError``.

        ``purpose`` completes "<program> is required …" in the refusal, so the caller
        can say which read needed the program. ``program``, when set, is the only
        binary tried (``PATH`` is not searched), under the same checks; the refusal
        names the config field that set it (the finder's ``setting``).
        """
        too_old: list[tuple[str, tuple[int, ...] | None]] = []
        timed_out: list[str] = []
        rejected: list[tuple[str, str]] = []
        unchecked: list[tuple[str, OSError]] = []
        cause: BaseException | None = None
        for candidate in self._candidates(program):
            try:
                identity = stat_identity(candidate)
            except OSError as exc:
                cause = exc
                continue
            with self._lock:
                cached = self._cache.get(candidate)
            if cached is None or cached.identity != identity:
                probe_timed_out = False
                try:
                    banner = self._probe(candidate)
                except subprocess.TimeoutExpired as exc:
                    cause = exc
                    probe_timed_out = True
                    banner = Banner(identified=False, version=None)
                except (OSError, subprocess.SubprocessError) as exc:
                    cause = exc
                    continue
                rejection = None
                if self._verify is not None and self._meets_floor(banner):
                    try:
                        rejection = self._verify(candidate)
                    except OSError as exc:
                        cause = exc
                        unchecked.append((candidate, exc))
                        continue
                cached = _Probe(banner, identity, probe_timed_out, rejection)
                with self._lock:
                    self._cache[candidate] = cached
            if cached.rejected is not None:
                rejected.append((candidate, cached.rejected))
                continue
            if self._meets_floor(cached.banner):
                return candidate
            if cached.banner.identified:
                too_old.append((candidate, cached.banner.version))
            elif cached.timed_out:
                timed_out.append(candidate)
        message = self._refusal(
            purpose, too_old, timed_out, rejected, unchecked, program=program
        )
        raise PackageNotInstalledError(
            message, missing=(MissingComponent(self._component, message),)
        ) from cause

    def _refusal(
        self,
        purpose: str,
        too_old: list[tuple[str, tuple[int, ...] | None]],
        timed_out: list[str],
        rejected: list[tuple[str, str]],
        unchecked: list[tuple[str, OSError]],
        *,
        program: str | None = None,
    ) -> str:
        name = self._display_name
        where = "on PATH" if program is None else f"at {self._setting}"
        # A pinned binary is the only one tried, so installing another on PATH changes
        # nothing: the advice is to point the setting elsewhere.
        hint = (
            self._install_hint
            if program is None
            else (
                f"archivey does not look on PATH when {self._setting} is set; point "
                f"it at {name} {self._floor_text()} or later."
            )
        )
        if rejected:
            # The reason carries its own advice: a generic install hint could name the
            # very package that was just rejected. Under a pin the reason's install
            # hint is swapped for the pin's advice.
            found = "; ".join(
                f"{display_path(path)} {reason}"
                if program is None
                else f"{display_path(path)} "
                f"{reason.removesuffix(self._install_hint).rstrip()} {hint}"
                for path, reason in rejected
            )
            return f"{name} is required {purpose}, but {found}"
        if unchecked:
            # The binary is the right program; the environment stopped the check. An
            # install hint would send the reader after the wrong problem.
            found = "; ".join(
                f"{display_path(path)} ({exc})" for path, exc in unchecked
            )
            return (
                f"{name} is required {purpose}. Found {found} {where} and identified "
                f"it, but archivey could not run its check on it. The check writes a "
                "small archive to the temporary directory, so check that it exists "
                "and has space. archivey tries the check again on the next lookup."
            )
        if too_old:
            found = "; ".join(
                f"{display_path(path)} reports version "
                + ".".join(str(part) for part in version)
                if version is not None
                else f"the version of {display_path(path)} could not be parsed"
                for path, version in too_old
            )
            return (
                f"{name} {self._floor_text()} or later is required {purpose}, but "
                f"{found}. {hint}"
            )
        if timed_out:
            shown = " and ".join(display_path(path) for path in timed_out)
            they = "it" if len(timed_out) == 1 else "they"
            return (
                f"{name} is required {purpose}. Found {shown} {where}, but {they} did not "
                f"answer the identification probe within {PROBE_TIMEOUT_SECONDS:g} "
                "seconds. archivey does not probe an unchanged binary again in this "
                f"process. {hint}"
            )
        if program is not None:
            return (
                f"{name} is required {purpose}, but {self._setting} names "
                f"{display_path(program)}, which could not be run, or is not {name}. "
                f"archivey does not look on PATH when {self._setting} is set."
            )
        if self._not_found is not None:
            return self._not_found
        return (
            f"{name} is required {purpose}, but it was not found on PATH (or the "
            f"program found under that name is not {name}). {self._install_hint}"
        )


def terminate_process(proc: subprocess.Popen[bytes] | None) -> bool:
    """Stop a child process if it is still running, and reap it.

    Returns whether archivey stopped it, so its exit status is archivey's doing.
    """
    if proc is None or proc.poll() is not None:
        return False
    proc.terminate()
    wait_or_kill(proc)
    return True


# The ``errno`` values that say the program itself cannot run: it is gone, or so is a
# script's interpreter (ENOENT), a part of its path is not a directory (ENOTDIR), it may
# not be executed (EACCES, EPERM), or the system does not run its format (ENOEXEC, which
# Python also gives for Windows' ERROR_BAD_EXE_FORMAT). The program is what to fix.
_PROGRAM_CANNOT_RUN = frozenset(
    (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.EPERM, errno.ENOEXEC)
)
# The system ran short: no descriptor for a pipe, no memory or process slot for a child.
_SYSTEM_SHORTAGE = frozenset((errno.EMFILE, errno.ENFILE, errno.ENOMEM, errno.EAGAIN))


class _SpawnFailed(Exception):
    """``spawn`` failed in :func:`spawn_for_stdout`; the ``OSError`` is the cause."""


def _start_error(
    exc: OSError, *, name: str, not_started: str, cwd: str | None = None
) -> ArchiveyError:
    """The error for ``exc``, the ``OSError`` that kept ``name`` from starting.

    Only a program that cannot run is :class:`PackageNotInstalledError`. A command
    line the system will not take, a working directory ``cwd`` the child could not
    enter, or a system short of resources, says nothing about the program, and a
    message that says to install it would send the caller the wrong way.
    """
    if cwd is not None and exc.filename == cwd:
        return ReadError(
            f"{name} could not be started in the directory {cwd!r} ({exc})."
        )
    if exc.errno == errno.E2BIG or (
        getattr(exc, "winerror", None) == ERROR_FILENAME_EXCED_RANGE
    ):
        return ReadError(
            f"{name} could not be started: its command line is longer than the "
            f"system allows ({exc})."
        )
    if exc.errno in _PROGRAM_CANNOT_RUN:
        return PackageNotInstalledError(not_started)
    if exc.errno in _SYSTEM_SHORTAGE:
        return ResourceUnavailableError(
            f"{name} could not be started: the system did not give a resource for "
            f"a new process ({exc}). The archive may be valid; read it again when "
            "the system has more file descriptors, memory or processes available."
        )
    return ReadError(f"{name} could not be started ({exc}).")


def spawn_for_stdout(
    cmd: Sequence[str | bytes],
    *,
    name: str,
    not_started: str,
    stdin: int | IO[bytes] = subprocess.DEVNULL,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    stderr: int = subprocess.DEVNULL,
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    """Start ``cmd`` with stdout on a pipe; return ``(proc, stdout)``.

    stderr is discarded unless ``stderr`` says otherwise (``subprocess.PIPE`` for a
    caller that reads it).

    A program that cannot run raises ``PackageNotInstalledError(not_started)``; any
    other start failure raises the error :func:`_start_error` gives for it. The
    caller owns the process until a :class:`ProcessOutputStream` takes it: nothing
    reaps it if the caller raises before that constructor's ``try`` is reached.
    ``env`` replaces the child's environment; ``None`` inherits this process's.
    ``cwd`` is the child's working directory; ``None`` inherits this process's. On
    POSIX a relative ``cmd[0]`` resolves against ``cwd``, so a caller that passes
    ``cwd`` passes an absolute program. An argument may be ``bytes`` on POSIX,
    where argv is bytes.
    """
    try:
        proc = spawn(
            cmd,
            _SpawnFailed,
            stdin=stdin,
            stderr=stderr,
            bufsize=1024 * 1024,
            env=env,
            cwd=cwd,
        )
    except _SpawnFailed as failed:
        cause = failed.__cause__
        assert isinstance(cause, OSError)
        raise _start_error(
            cause, name=name, not_started=not_started, cwd=cwd
        ) from cause
    if proc.stdout is None:
        terminate_process(proc)
        # Defensive: stdout=PIPE was asked for, so this should be unreachable. Typed
        # anyway, because every archive-read failure surfaces as an ArchiveyError.
        raise ReadError(f"{name} produced no stdout pipe")
    # typeshed types Popen[bytes].stdout as IO[bytes], not BinaryIO; the pipe is opened
    # in binary mode, so it is one at runtime.
    return proc, cast(BinaryIO, proc.stdout)


def signal_exit_error(
    name: str, returncode: int
) -> ReadError | ResourceUnavailableError:
    """The error for a program that a signal ended after it closed its output.

    Not a verdict on the archive, which is why this never raises ``CorruptionError``
    or ``TruncatedError``: SIGKILL comes from outside (most often the out-of-memory
    killer), and is a ``ResourceUnavailableError`` as in ``outside_death``
    (``archivey.internal.streams.child_process``), which classifies the end of the ppmd
    and rapidgzip decoder children. Any other signal is a ``ReadError``, the crash
    signals included: ``unar`` 1.10.1 crashes on some valid archives, so a crash of
    these programs does not condemn the data. That is where the two differ:
    ``outside_death`` handles only ends that are not crashes, because a decoder
    child's crash is a verdict on the data. Its messages also say "decoder" and "data"
    where these say "program" and "archive". A change to the SIGKILL classification
    belongs in both places.
    """
    how = describe_exit(returncode)
    if is_system_kill(returncode):
        return ResourceUnavailableError(
            f"{name} was killed ({how}) while reading data. SIGKILL comes from "
            "outside the program, most often the system's out-of-memory killer, so "
            "the archive may be valid; read it again with more memory available."
        )
    return ReadError(
        f"{name} stopped on a signal ({how}) while reading data; the archive may be "
        "valid, so try reading it again."
    )


class ProcessOutputStream(DelegatingStream):
    """A program's stdout that owns the program: close stops and reaps it.

    ``_raise_for_returncode`` maps the exit status once: on the read at end of file
    (``_at_eof``) if the program has exited by then, else on close. ``read(0)`` is not
    end of file. Close maps nothing for a caller who did not read to the end: that
    caller gets no verdict on the data, and whether the program has exited by then is
    chance. Nor does it map a program it has to stop, whose status reports archivey's
    signal. "The end" is the pipe's: a reader that takes each member by its size from a
    pipe with several (the solid pass) reaches it only when the output stops short, so a
    status after complete output is not mapped there. Each member's own length and digest
    checks cover that data. The stream owns the program from the ``try`` in ``__init__`` on: a
    raise from there stops the program first. A subclass's own assignments before
    ``super().__init__`` run before that, so they must not raise.
    """

    _SUBCLASS_CLOSES_INNER = True
    # read() counts and checks the exit; readinto must go through it.
    readinto_passthrough = False
    # Seconds the read at end of file waits for the program to exit. The program closed
    # its stdout, so it is exiting; one that takes longer is stopped on close, and its
    # status is not mapped.
    _EOF_EXIT_WAIT = 1.0

    def __init__(self, stdout: BinaryIO, proc: subprocess.Popen[bytes]) -> None:
        # Everything close() reads is assigned before DelegatingStream.__init__, which
        # can raise. A subclass assigns its own fields before it calls this.
        self._proc = proc
        self._bytes_read = 0
        self._saw_eof = False
        self._exit_checked = False
        # The error the exit status mapped to, raised again (a fresh copy) by every
        # later read at end of file: a retry after it must not see a clean end.
        self._exit_error: KeptError | None = None
        try:
            super().__init__(stdout)
        except BaseException:
            terminate_process(proc)
            raise

    @override
    def read(self, n: int = -1, /) -> bytes:
        data = super().read(n)
        self._bytes_read += len(data)
        if not data and n != 0:
            self._saw_eof = True
            self._at_eof()
        return data

    def _at_eof(self) -> None:
        """Map the exit status on the read at end of file, so a fault raises from read,
        and from every read at end of file after it."""
        if self._exit_error is not None:
            self._exit_error.raise_again()
        try:
            self._check_exit(wait_timeout=self._EOF_EXIT_WAIT)
        except Exception as exc:
            self._exit_error = KeptError.of(exc)
            raise

    @abstractmethod
    def _raise_for_returncode(self, rc: int) -> None:
        """Raise the error that exit status ``rc`` reports, or return when it is none."""

    def _check_exit(self, *, wait_timeout: float | None) -> None:
        """Map the exit status once, if the program has exited or exits in ``wait_timeout``."""
        if self._exit_checked:
            return
        if self._proc.poll() is None:
            if wait_timeout is None:
                return
            try:
                self._proc.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                return
        self._exit_checked = True
        self._raise_for_returncode(self._proc.returncode)

    @override
    def close(self) -> None:
        if self.closed:
            return
        close_error: BaseException | None = None
        try:
            try:
                self._inner.close()
            # BaseException: close must reap the program even on KeyboardInterrupt.
            except BaseException as exc:  # noqa: BLE001
                close_error = exc
            if terminate_process(self._proc) or not self._saw_eof:
                # archivey sent the signal: the status reports that, not the program.
                # This includes a program that closed its stdout but was slower to exit
                # than ``_EOF_EXIT_WAIT``, whose output was read in full. Before end of
                # file the program may have ended by itself, but nobody asked for the
                # data that its status is about.
                self._exit_checked = True
        finally:
            try:
                if self._proc.poll() is None:
                    # terminate_process raised before it started waiting (a Ctrl-C in
                    # terminate()); an interrupt during the wait already killed the
                    # program, and a second kill is harmless. The stream is about to be
                    # closed, so no later close() would stop it. subprocess reaps a
                    # killed child it drops.
                    self._proc.kill()
            except OSError:
                pass
            finally:
                # Marks this stream closed, also when stopping the program raised;
                # _SUBCLASS_CLOSES_INNER keeps it from closing inner.
                super().close()
        # Map the status now if the read at end of file could not: the program exited
        # after it.
        try:
            self._check_exit(wait_timeout=None)
        # BaseException: chain onto inner.close()'s error, do not replace it.
        except BaseException as mapped:
            if close_error is not None:
                raise close_error from mapped
            raise
        if close_error is not None:
            raise close_error
