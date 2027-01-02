"""Public read-only archive interface: the reader and member-stream classes.

:func:`~archivey.open_archive` returns an :class:`ArchiveReader` (random access) or a
:class:`ForwardArchiveReader` (one forward pass, from a pipe too), and member reads
return an :class:`ArchiveStream`. The classes here are abstract: they fix the public
methods and their docstrings, and archivey's implementations live under
``archivey.internal``. They are not built by callers: an :class:`ArchiveStream` or
:class:`MemberPass` comes from a reader or :func:`~archivey.open_stream`.
"""

from __future__ import annotations

import contextlib
import io
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, TypeVar, overload

from archivey.config import ArchiveyConfig, ExtractionLimits, PasswordInput
from archivey.cost import CostReceipt
from archivey.detection import FormatInfo
from archivey.diagnostics import (
    DiagnosticSummary,
    ExtractionReport,
    MemberListReport,
    OnDiagnostic,
    VerifyReport,
)
from archivey.exceptions import ArchiveyUsageError
from archivey.internal.arg_checks import check_bool
from archivey.internal.caller_stop import CallerStop, is_interrupt, public_methods
from archivey.internal.overrides import override
from archivey.internal.streams.streamtools.base import ReadOnlyIOStream
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    BackendUse,
    DataLayer,
    ExtractionPolicy,
    ExtractionPolicyStr,
    ExtractionProgress,
    MemberFilter,
    MemberSelectorArg,
    OnProblem,
    OnProblemStr,
    OnSourceRead,
    OverwritePolicy,
    OverwritePolicyStr,
    Verification,
)

# ``types.MemberSelectorArg`` is the one definition; this is its public name.
MemberSelector = MemberSelectorArg
"""Which members :meth:`~archivey.ForwardArchiveReader.stream_members` and
:meth:`~archivey.ForwardArchiveReader.extract_all` act on. One of:

- an iterable of member names (``str``) and :class:`~archivey.ArchiveMember` objects,
  read once, so a generator works. A name selects every member with exactly that name
  (a directory is ``"dir/"``); an ``ArchiveMember`` selects that member only, by
  identity. A bare ``str`` is refused: pass ``["name"]`` for one member;
- a predicate ``Callable[[ArchiveMember], bool]`` that returns ``True`` for the members
  to select;
- ``None``, for all members.
"""


_T_co = TypeVar("_T_co", covariant=True)


def _refuse_abstract(cls: type, get: str) -> None:
    """Raise ``TypeError`` for ``cls`` when it has an abstract method left: the public
    base itself, or an incomplete subclass. The message says where to get one
    instead."""
    missing = getattr(cls, "__abstractmethods__", None)
    if missing:
        raise TypeError(
            f"Can't instantiate abstract class {cls.__qualname__} with abstract "
            f"methods {', '.join(sorted(missing))}; get one from {get}"
        )


# How much ``ArchiveStream.verify()`` asks for per read: large enough that the call
# overhead is small, small enough that the discarded chunk costs little memory.
_VERIFY_CHUNK = 1024 * 1024
# The first read's size: enough to open the member and pass its key check.
_VERIFY_FIRST_CHUNK = 4096


class ArchiveStream(ReadOnlyIOStream):
    """A member's bytes, as a read-only binary file.

    :meth:`~archivey.ArchiveReader.open`, :meth:`~archivey.ForwardArchiveReader.stream_members`
    and :func:`~archivey.open_stream` return one; there is no need to build one yourself.
    It is an ``io.RawIOBase``, and ``seekable()`` says whether it can seek.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Each public method raises a caller's callback stop as itself (``caller_stop``).
        public_methods(cls)

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        # ``io.RawIOBase`` builds an instance without the abstract-method check that
        # ``object.__new__`` makes, so it is made here.
        _refuse_abstract(cls, "ArchiveReader.open(), stream_members() or open_stream()")
        return super().__new__(cls)

    @property
    @abstractmethod
    @override
    def name(self) -> str:  # pyrefly: ignore[bad-override]  # ty: ignore[invalid-property-type-override]  # base is Never; a member stream has a name
        """The member's name inside its archive, or raise ``AttributeError``.

        A member stream carries the name its archive gives it, as ``zipfile``'s
        ``ZipExtFile`` does, so ``open_archive(reader.open(member))`` can match the
        member's extension during detection (``.tar.br`` and other formats found only by
        name). It is a member name, not a filesystem path. A stream with no member
        (``open_stream``) has no name and raises, as ``io.BytesIO`` does.
        """

    @property
    @abstractmethod
    def diagnostics(self) -> DiagnosticSummary:
        """Diagnostic snapshot for events this stream's own calls emitted, or empty."""

    @property
    @abstractmethod
    def size(self) -> int | None:
        """Total decompressed byte length when cheaply known, else ``None``.

        A member stream knows its size from the archive's metadata. A stream from
        :func:`~archivey.open_stream` reports it when the format stores it where it can
        be read without decompressing, and ``None`` otherwise: a BGZF file reports
        ``None`` until a seek or a read finds its size. A stream from
        :meth:`~archivey.ForwardArchiveReader.stream_members` that has not opened yet
        reports ``None`` rather than opening itself just to answer.
        """

    @property
    @abstractmethod
    def verified(self) -> Verification:
        """How much of this stream's data has been checked so far, as a ``Verification``.

        A member stream answers with its member's :attr:`~archivey.ArchiveMember.verified`,
        whether or not it has opened its data, and what its reads prove raises the
        member: a stream of a member that :meth:`~archivey.ForwardArchiveReader.verify_all`
        already checked reports ``CHECKSUM`` before its first read. A stream from
        :func:`~archivey.open_stream` has no member and keeps its own level.

        ``UNLOCKED`` when nothing doubts the password (an unencrypted member starts
        there), ``LENGTH`` once a read has reached the end with the length checks
        passing, and ``CHECKSUM`` once a checksum stored with the data has matched every
        byte. It never goes down. A read that raises leaves it where it was.

        Compare it with ``verifiable``: a TAR member has no checksum, so ``LENGTH``
        is the most it can reach. Reading this property reads nothing from the archive.

        Experimental: any release, a patch included, may change or remove this property,
        its levels or what they mean.
        """

    @property
    @abstractmethod
    def verifiable(self) -> Verification:
        """The most ``verified`` can reach by a read from the start to the end.

        ``CHECKSUM`` when the data carries a checksum archivey can compute, ``LENGTH``
        when it carries none, and ``NONE`` for an encrypted member with no checksum
        whose password passed only a weak check. Each stream or frame of an ``.xz``,
        ``.zst`` or ``.lz4`` file says in its own header whether it carries a check,
        so such a file is ``CHECKSUM`` until a read finds one without a check. A
        member covered by a checksum over several members (a 7z folder CRC, a
        ``.tar.gz`` trailer) is ``CHECKSUM`` too, which this stream's read alone does
        not reach. A member stream answers with its member's
        :attr:`~archivey.ArchiveMember.verifiable`: the listing's estimate until a
        stream of the member first opens its data, which can settle it once, lower or
        higher.
        After that it falls only when a read finds such a stream or frame without a
        check, and it rises when another member's checksum confirms the password.
        Reading this property reads nothing from the archive.

        Experimental: any release, a patch included, may change or remove this property,
        its levels or what they mean.
        """

    def verify(self, *, password_only: bool = False) -> Verification:
        """Run the stream's checks, discarding the bytes; return ``verified``.

        The target is ``verifiable``, or ``UNLOCKED`` with ``password_only=True``
        (``verifiable`` when that is lower). It never reads past this stream's own
        member, so a check that covers several members (a ``.tar.gz`` trailer, a 7z
        folder CRC) is not reached here, and the result can stay ``LENGTH`` below a
        ``CHECKSUM`` target; :meth:`~archivey.ForwardArchiveReader.verify_all`
        reaches it.

        A member stream can seek only when its archive was opened with
        ``seekable_members=True``, and an ``open_stream()`` stream only with
        ``seekable=True``; ``stream_members()`` streams never can. By default, then,
        ``verify()`` consumes the stream (see below).

        On a stream that can seek, ``verify()`` is a probe: it reads as much of the
        data as the target needs, then leaves the stream as it was, at the same
        position, so a later ``read()`` returns the bytes it would have returned before.
        It reads and decodes nothing when ``verified`` has already reached the target
        and is above ``NONE``. A target of ``NONE`` (a password nothing can prove) is
        never reached this way, so the read still runs its length checks to the end.
        When a seek earlier kept a read from checking every byte, it reads the data
        again from the start. Going back to the middle of a compressed member with no
        index decodes it again up to that offset, so a call there can cost up to two
        decodes. Its own seeks report no ``STREAM_REWIND_REDECOMPRESSES``: they are not
        the caller's.

        On a stream that cannot seek, it cannot go back, so it reads the stream to the
        end whatever the target, unless ``verified`` already reached it (then it reads
        nothing), and any later ``read()`` raises ``ArchiveyUsageError``. So
        ``verify(password_only=True)`` costs a full read there; read the data itself
        instead when you need it. A later ``verify()`` reads nothing: it raises the
        first call's error again if that call failed, and otherwise returns
        ``verified``.

        A password is not always confirmed early either: a member with only a weak
        password check (ZipCrypto, or an encrypted stored member with no other check)
        reaches ``UNLOCKED`` only at its checksum, so ``verify(password_only=True)``
        reads it to the end. A failed check raises what the read raises
        (``CorruptionError``, ``TruncatedError``, ``EncryptionError``), and a seekable
        stream is still put back where it was. Otherwise compare the result with
        ``verifiable``: when they are equal, nothing more can be checked. A closed
        stream raises ``ValueError``, as every ``io`` method does, also after
        ``verify()`` consumed it. A ``password_only`` that is not a ``bool`` raises
        :class:`~archivey.ArchiveyUsageError` (also a ``TypeError``) before anything is
        read; on a closed stream the ``ValueError`` comes first. Which reads a target
        needs can get cheaper in a later release; the result and the errors stay the
        same.

        Experimental: any release, a patch included, may change or remove this method,
        its arguments or what it returns.
        """
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        check_bool(password_only, call="verify(password_only=…)")
        level = Verification.UNLOCKED if password_only else Verification.CHECKSUM
        if not self._verify_seekable():
            if self._verify_consumed():
                self._verify_raise_again()
            elif self._verify_done(level):
                self._mark_verify_consumed()
            else:
                try:
                    self._verify_read_on(None)
                except BaseException as exc:
                    # A Ctrl-C (or another BaseException) still consumes the stream:
                    # a later verify() names the interruption, as read() does, rather
                    # than answering NONE. The interruption itself is not kept.
                    if not is_interrupt(exc):
                        # An error, or a caller's stop (kept as the stop).
                        self._keep_verify_failure(exc)
                    else:
                        self._keep_verify_failure(
                            ArchiveyUsageError(
                                "Cannot verify this member stream: an earlier verify() "
                                f"of it was interrupted ({type(exc).__name__})."
                            )
                        )
                    raise
                finally:
                    self._mark_verify_consumed()
            return self._verify_verified()
        if self._verify_done(level):
            return self._verify_verified()
        start = self._verify_tell()
        try:
            self._verify_read_on(level)
            if not self._verify_done(level) and start > 0:
                # A seek may have skipped bytes before ``start``: read them too.
                self._verify_seek(0)
                self._verify_read_on(level)
        # A caller's stop too: the position is put back on any exit.
        except (Exception, CallerStop):
            with contextlib.suppress(Exception):
                self._verify_seek(start)
            raise
        self._verify_seek(start)
        return self._verify_verified()

    # The operations ``verify()`` runs, one hook each. These defaults call the public
    # methods, so a subclass that defines only the abstract API keeps a working
    # ``verify()``; a stream that guards each public call (archivey's own) overrides
    # them with its private operations, so ``verify()`` is one call of its own.

    def _verify_read(self, n: int) -> bytes:
        return self.read(n)

    def _verify_tell(self) -> int:
        return self.tell()

    def _verify_seekable(self) -> bool:
        return self.seekable()

    def _verify_verified(self) -> Verification:
        return self.verified

    def _verify_verifiable(self) -> Verification:
        return self.verifiable

    def _verify_seek(self, pos: int) -> None:
        """Seek for ``verify()``: a seek the caller did not make, so it reports nothing.

        A stream class that does not override it seeks as ``seek()`` does.
        """
        self.seek(pos)

    def _verify_consumed(self) -> bool:
        """Whether ``verify()`` has read this forward-only stream to its end."""
        return False

    def _verify_raise_again(self) -> None:
        """Raise again the failure the consuming ``verify()`` raised, if any.

        A stream class that does not override it raises nothing here.
        """

    def _keep_verify_failure(self, exc: BaseException) -> None:
        """Keep what the consuming ``verify()`` raised, for :meth:`_verify_raise_again`.

        A stream class that does not override it keeps nothing.
        """

    def _mark_verify_consumed(self) -> None:
        """Make later reads raise ``ArchiveyUsageError``: ``verify()`` used the bytes.

        A stream class that does not override it keeps answering reads at its end.
        """

    def _verify_done(self, level: Verification) -> bool:
        """Whether ``verified`` has reached ``level``, or the stream's ceiling below it.

        A ceiling of ``NONE`` (a weak password with nothing to confirm it) is never
        reached this way, so the read still runs its length checks to the end.
        """
        reached = self._verify_verified()
        return (
            reached >= min(level, self._verify_verifiable())
            and reached > Verification.NONE
        )

    def _verify_read_on(self, level: Verification | None) -> None:
        """Read and discard until ``level`` is reached or the stream ends (``None``: end).

        Reads start small, so a level the first bytes reach (``UNLOCKED``) costs little, and
        grow to ``_VERIFY_CHUNK`` so a read to the end pays little per call.
        """
        step = _VERIFY_FIRST_CHUNK
        while self._verify_read(step):
            if level is not None and self._verify_done(level):
                return
            step = min(step * 2, _VERIFY_CHUNK)

    @abstractmethod
    @override
    def read(self, n: int | None = -1, /) -> bytes:
        """Read up to ``n`` bytes of the member; ``-1`` or ``None`` reads to EOF.

        A stream that checks the member's length caps each read at the bytes left while
        it is still checking. Otherwise ``n`` goes to the decoder as given, so what a
        very large ``n`` costs is the decoder's: a TAR member's reader allocates a
        buffer of ``n`` bytes, and ``read(2**62)`` raises ``MemoryError`` there, as
        ``open(path, "rb").read(2**62)`` does on a plain file. The stream is still
        usable afterwards.
        """
        # A body, as on ``ReadOnlyIOStream.read``: on 3.11 a subclass that forgets
        # ``read`` can still be built, and would otherwise read as empty.
        raise NotImplementedError

    @abstractmethod
    def read_ahead(self, need: int, n: int, /) -> bytes:
        """At least ``need`` bytes, or fewer only at the end, and at most ``n``.

        For a reader's own buffer over a codec stream (the TAR walk on a source that
        cannot seek): the inner's ``read_ahead`` gives what the feed that completes
        ``need`` decoded, so the buffer does not wait for bytes nobody asked for yet.
        Errors are those of ``read(need)``. A stream that checks its bytes (a fused
        verifier), has a verdict to repeat or holds bytes that ``readline()`` read
        ahead answers with ``read(n)``.
        """

    @abstractmethod
    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        """Move to ``offset``, as on any ``io`` stream; raises when it can't seek.

        Moving backwards in compressed data can mean decompressing again from the
        nearest place the decoder can resume from, which
        :meth:`nearest_resume_offset` reports.
        """

    @abstractmethod
    @override
    def tell(self, /) -> int:
        """The current position in the member's decompressed bytes."""

    @abstractmethod
    @override
    def seekable(self) -> bool:
        """Whether :meth:`seek` works on this stream.

        ``False`` for a stream from :meth:`~archivey.ForwardArchiveReader.stream_members`,
        and for one from :meth:`~archivey.ArchiveReader.open` unless the archive was
        opened with ``seekable_members=True``.
        """

    @abstractmethod
    def nearest_resume_offset(self, target: int) -> int | None:
        """The offset, at or before ``target``, that the decoder resumes from for a
        seek to ``target``.

        ``None`` when the stream cannot say. Which offsets a stream can resume from
        depends on the decoder, so the answer for the same member can change between
        releases. A stream that keeps what it decoded (``seekable_members=True``,
        ``SpoolLimits.max_seek_bytes``) serves a seek into kept bytes without decoding,
        even when this names an earlier offset: the answer does not depend on what was
        read before.
        """

    @override
    def close(self) -> None:
        """Close the stream and release what it holds in the reader. Closing it
        again does nothing.

        Raises ``ArchiveyUsageError`` from a callback that runs inside a call on the
        same reader (an ``on_source_read`` inside a read of this stream or another
        one): the call may be using what this close releases. To stop that call,
        close the reader."""
        super().close()


class MemberPass(Iterator[_T_co]):
    """A pass over an archive's members: an iterator that can also be closed, directly
    or by a ``with`` block.

    :meth:`~ForwardArchiveReader.stream_members` returns one that yields
    ``(member, stream)`` pairs, and iterating the reader returns one that yields
    members. Iterate it as any iterator. Closing it ends the pass early and releases
    the reader: the current member stream, if any, is closed. Closing does not give a
    streaming reader a second pass: iterating it, :meth:`~ForwardArchiveReader.stream_members`
    and :meth:`~ForwardArchiveReader.extract_all` still raise ``ArchiveyUsageError``,
    and :meth:`~ForwardArchiveReader.members_report` finishes the interrupted walk.
    Closing an ended pass does nothing, and advancing a closed one ends the iteration.
    Closing a pass while it is executing (another thread inside ``next()``, or a
    selector closing its own pass) raises ``ArchiveyUsageError`` and leaves the pass
    running.

    A pass that runs to its end ends on its own, and so, on CPython, does one a
    ``for`` loop leaves with ``break``. Otherwise a pass stays alive while anything
    refers to it: a variable, the target of ``with … as``, or a traceback that holds
    the loop's frame while an error is handled. It also outlives the loop on an
    interpreter that does not free it at once, such as PyPy. Close it yourself in
    those cases. While a paused :meth:`~ForwardArchiveReader.stream_members` pass is
    alive, the reader refuses its other calls; a pass from iterating a random-access
    reader holds nothing between members::

        with reader.stream_members() as members:
            for member, stream in members:
                if member.is_file and stream is not None:
                    process(member, stream.read())

    At ``recover_partial_data=PartialDataRecovery.ALL``, that single ``stream.read()``
    returns a damaged member's bytes without raising: read until ``b""`` to hear
    the error.
    """

    __slots__ = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Each public method raises a caller's callback stop as itself (``caller_stop``).
        public_methods(cls)

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        # Without this, a call with arguments fails on ``object.__new__``'s "takes no
        # arguments" before its abstract-method check.
        _refuse_abstract(cls, "stream_members() or by iterating the reader")
        return super().__new__(cls)

    @override
    def __iter__(self) -> Self:
        return self

    @abstractmethod
    @override
    def __next__(self) -> _T_co: ...

    @abstractmethod
    def close(self) -> None:
        """End the pass: close the current member stream and release the reader.

        Raises ``ArchiveyUsageError`` while the pass is executing."""

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class ForwardArchiveReader(ABC):
    """An open archive that the code reads in one forward pass.

    It has every reader method except :meth:`~ArchiveReader.members`,
    :meth:`~ArchiveReader.get`, :meth:`~ArchiveReader.open` and
    :meth:`~ArchiveReader.read`, which need random access. Iterate it, call
    :meth:`stream_members` or :meth:`extract_all`, or call :meth:`members_report` for
    the member list.

    ``open_archive(..., streaming=True)`` returns this type, so a type checker flags
    those four calls, which would raise ``ArchiveyUsageError`` at run time. The default
    ``open_archive()`` returns :class:`ArchiveReader`, which adds the four, so a
    function annotated with ``ForwardArchiveReader`` accepts a reader of either mode.

    The check is static only: every reader is an ``ArchiveReader`` at run time. A
    second pass on a streaming reader still raises, and no type checker can see that.
    Use in a ``with`` block.

    **Listing APIs** (easy to mix up):

    - :meth:`~ArchiveReader.members` — complete list or raise; random-access only.
    - :meth:`members_report` — either mode. Returns a report on archive damage (check
      ``error is None`` for completeness); raises on limits and usage errors. On a
      streaming reader it uses up the forward pass (starting it, or finishing an
      interrupted one). For complete-or-raise there, raise ``report.error`` yourself.
    - :meth:`members_report_if_available` — never scans; ``None`` if not yet cached.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Each public method raises a caller's callback stop as itself (``caller_stop``).
        public_methods(cls)

    @property
    @abstractmethod
    def format(self) -> ArchiveFormat:
        """The detected ``(container, stream)`` format of the open archive."""
        ...

    @property
    @abstractmethod
    def format_info(self) -> FormatInfo | None:
        """How :func:`archivey.open_archive` identified the format, as
        :func:`archivey.detect_format` would report it.

        The result of the detection the open ran, kept rather than repeated: its
        ``confidence``, ``detected_by`` and ``payload_offset`` describe this reader's
        source. A directory reports ``DIRECTORY`` / ``CERTAIN`` / ``"directory"``.
        ``None`` when ``format=`` was passed, so no detection ran.
        """
        ...

    @property
    @abstractmethod
    def info(self) -> ArchiveInfo:
        """Archive-level metadata (format, solidity, counts, encryption, cost).

        Read from a callback that runs inside a call on this reader (``on_progress``,
        ``on_diagnostic``, ``on_source_read``, a password provider, ``filter=``), it
        is the last value read before, and reads nothing: a reader that fills its
        ``extra`` as it lists shows there what it had learned by then."""
        ...

    @property
    @abstractmethod
    def cost(self) -> CostReceipt:
        """The listing/access cost receipt for this archive."""
        ...

    @property
    @abstractmethod
    def backends_used(self) -> tuple[BackendUse, ...]:
        """The readers, packages and programs this reader has run so far, in the order
        each was first used.

        A snapshot: it grows as members are read. The format reader comes first
        (``BackendUse("reader", "archivey", "ZIP")``, or the plugin that reads the
        format), then each optional package the moment it decodes something (``pyppmd``
        for a PPMd member, ``rapidgzip`` when the accelerator runs), each plugin codec
        with the packages its ``requires`` names, and each external program with its
        path (``unrar`` at ``/usr/bin/unrar``). An archive a plugin reads through
        ``ReaderContext.open_nested`` adds its own reader and packages here. The
        standard library's codecs are not listed, except zstd, which names the module in
        use (``compression.zstd`` on Python 3.14 and later). Decodes made while
        detecting the format are not listed either. Experimental, as
        :class:`~archivey.types.BackendUse` is.
        """
        ...

    @property
    @abstractmethod
    def diagnostics(self) -> DiagnosticSummary:
        """Fresh immutable cumulative snapshot of diagnostics for this reader."""
        ...

    @abstractmethod
    def __iter__(self) -> MemberPass[ArchiveMember]:
        """Iterate members in archive order (served from cache once materialized).

        Returns a :class:`MemberPass` of members. On a streaming reader it is the
        reader's one pass and holds the reader while paused, as a
        :meth:`stream_members` pass does; close it, or use it in a ``with`` block, to
        end it early. On a random-access reader it holds nothing between members."""
        ...

    @abstractmethod
    def members_report(self) -> MemberListReport:
        """Materialize the member listing and return a report.

        ``report.ok`` (``report.error is None``) means ``report.members`` is complete.
        A non-``None`` error is terminal archive damage found while listing (a
        :class:`~archivey.exceptions.CorruptionError`, including
        :class:`~archivey.exceptions.TruncatedError`): the tuple is the recovered
        prefix. Only that damage is returned instead of raised. Every other failure
        raises, as it does from :meth:`~ArchiveReader.members`: a
        :class:`~archivey.exceptions.ResourceLimitError` when the listing exceeds
        :class:`~archivey.config.ListingLimits`, :class:`~archivey.ArchiveyUsageError`
        on misuse (closed reader, overlapping call), and other read failures (a password
        error, an escalated diagnostic, a pass that failed earlier, an I/O error).

        Random access: does not consume anything; the members are the ones
        :meth:`~ArchiveReader.members` returns. Streaming: runs the single forward pass
        to its end (from the start, or finishing one interrupted by an early
        ``break``), so no later pass is possible; after a completed pass it returns the
        cached report.

        A :meth:`stream_members` or ``for member in reader`` pass enforces
        ``ListingLimits`` too: it raises the same ``ResourceLimitError`` at the member
        that crosses a limit.

        For a complete-or-raise list on a streaming reader::

            report = reader.members_report()
            report.raise_for_failure()
        """
        ...

    @abstractmethod
    def members_report_if_available(self) -> MemberListReport | None:
        """A member-list report if available without scanning, else ``None``.
        Never scans or consumes the forward pass, so it is safe to call on any reader
        (including a streaming one).

        Inside a pass (a :meth:`stream_members` loop, :meth:`extract_all`,
        :meth:`verify_all`) it answers what it answered before the pass started and
        reads nothing. After a pass that reached its end it returns the full report;
        after one left part-way it returns what it returned before that pass."""
        ...

    @abstractmethod
    def __contains__(self, member: object) -> bool:
        """Whether ``member`` (an :class:`ArchiveMember`) was yielded by *this* reader.

        Identity-based and O(1) — no scan — so it is valid in any access mode; useful to
        disambiguate members when several readers are in play. Name lookup is
        :meth:`~ArchiveReader.get`, and a non-``ArchiveMember`` operand raises
        ``TypeError`` (this also keeps the ``in`` operator from silently falling back to
        a full iteration, which would consume a streaming reader's single forward
        pass)."""
        ...

    @abstractmethod
    def stream_members(
        self, members: MemberSelector = None, *, file_copy_streams: bool = True
    ) -> MemberPass[tuple[ArchiveMember, ArchiveStream | None]]:
        """Yield ``(member, stream)`` pairs in archive order with bounded memory.

        **A yielded member can still change.** The pass hands it over before archivey
        has read the rest of the archive, and it is updated in place when archivey
        learns more. In a pass that lists as it goes (every streaming reader, and TAR),
        a member whose name a later member reuses is yielded with ``is_current`` set to
        ``True``, and gets ``False`` when the pass reaches the archive's end. So act on
        ``is_current`` after the pass, not inside it, when you cannot take the action
        back (an upload, a database row, an event sent on). ``link_target_member`` of a
        link is set at the end too. A pass left early, or one
        that fails, does not update it. ``extract_all`` already waits. A ``size`` or
        ``link_target`` of ``None`` means that archivey does not know it, and a later
        read can still fill it in, unless ``link_target_unrecorded`` is true.

        ``members`` is an optional selector: a predicate, any iterable of names or
        members (read once, so a generator works), or ``None`` for all. A predicate is
        asked at most once for each member, in archive order. It may be asked about
        every member before the first one is yielded, as it is when
        :attr:`ArchiveyConfig.decode_threads <archivey.ArchiveyConfig.decode_threads>`
        applies; to decide at each member instead, skip it in your loop. The yielded
        stream is valid only until the iterator advances: a call on it after that raises
        :class:`~archivey.ArchiveyUsageError`. Advancing the iterator while another
        thread is in a call of that stream raises ``ArchiveyUsageError`` too, and ends
        the pass; a ``close()`` of it on another thread is waited for.

        The stream is ``None`` for every member that has no data of its own: links,
        special entries, tombstones and most directories. A directory that declares
        data (``MEMBER_DATA_IGNORED``, in ZIP, TAR and RAR) gets a stream
        with the bytes :meth:`~ArchiveReader.open` delivers for it, under the same
        checks, so a forward-only reader reaches them too. Data archivey
        cannot decode is refused on the first read, as ``open()`` refuses it. Test
        ``is_file``, not ``stream is not None``, to tell a file from such a
        directory.

        The returned :class:`MemberPass` can be closed, or used in a ``with`` block, to
        end the pass early; see there for when that matters.

        The pass enforces ``ListingLimits`` as ``members()`` does. A pass that lists
        as it goes (every streaming reader, and TAR) yields the members before the
        limit and then raises ``ResourceLimitError`` at the member that crosses it;
        the other readers list the whole archive first, so they raise before the first
        yield. An archive with more members than the default ``max_members`` needs a
        higher limit, or ``ListingLimits.UNLIMITED``, to be streamed; the reader then
        keeps every member until it closes.

        A member whose data is damaged raises from its own stream read and does not
        end the pass; on a solid archive the later members of its block fail the same
        way. The pass raises only when damage to the archive's structure stops it
        finding the next member, such as a TAR cut inside a member.

        Each stream is held to :attr:`~archivey.config.DecoderLimits.max_ratio` as
        extraction holds what it writes. A member that decodes past the ratio of its
        compressed size raises ``ResourceLimitError`` from its own read and does not end
        the pass; the reader's member reads together past the ratio of the archive's
        size raise one that does, as in ``extract_all``.

        ``file_copy_streams=False`` also yields ``None`` for a file that the archive
        stores as a copy of an earlier member (``extra["is_file_copy"]``, a RAR5 file
        copy). Its bytes and digests are its source's, ``link_target_member``, so a
        caller that records hashes can reuse the source's. A solid RAR pass then keeps
        nothing for the copies; by default it keeps each source until the pass is past
        its last copy, in memory or in a temporary file within
        ``SpoolLimits.max_bytes``.

        The yielded stream is forward-only on every format, with or without
        ``seekable_members=True``: ``seekable()`` is ``False``, ``seek()`` raises
        ``io.UnsupportedOperation``, and ``tell()`` works. A nested archive read from
        it is a non-seekable source: only ``open_pipe()`` opens one,
        and only for a format that reads forward
        (``format_availability(format).required_source`` is ``FORWARD_ONLY``). For a
        member you need to seek, nested archives included, use
        :meth:`~ArchiveReader.open` under ``seekable_members=True``.

        The pass has the reader to itself while it runs, with or without
        ``concurrent_operations=True``: :meth:`~ArchiveReader.open`,
        :meth:`~ArchiveReader.read`, :meth:`~ArchiveReader.get`,
        :meth:`~ArchiveReader.members`, :meth:`members_report`, iteration and another
        pass raise ``ArchiveyUsageError``, from the loop body or from another thread.
        ``info``, ``format``, ``cost``, ``diagnostics`` and
        :meth:`members_report_if_available` stay readable; the last answers what it
        answered before the loop.

        On a format with an upfront member index (a ZIP's central directory, 7z, RAR,
        ISO, CAB and others), a pass on a streaming reader reads the whole index before
        its first member, as :meth:`~ArchiveReader.members` would: a ``break`` after the
        first member has still paid for it.

        Raises:
            ArchiveyUsageError: The reader is closed; it is a streaming reader whose one
                pass has already started; another pass or call is running; or a member
                stream from :meth:`~ArchiveReader.open` is still open. On a closed
                reader it raises at the call; otherwise the pass raises it at its
                first ``next()``.
            ResourceLimitError: The listing exceeds :class:`~archivey.config.ListingLimits`.
            CorruptionError: Damage to the archive's structure stops the pass from
                finding the next member.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on, recorded
                while the pass lists the archive.

        Errors in a member's data raise from that member's stream, not from the pass:
        :class:`~archivey.CorruptionError` for damage,
        :class:`~archivey.EncryptionError`, :class:`~archivey.UnsupportedFeatureError`
        and :class:`~archivey.PackageNotInstalledError` for data archivey cannot decode,
        and :class:`~archivey.ResourceLimitError` for a member that asks a decoder for
        more memory than :class:`~archivey.config.DecoderLimits` allows.
        """
        ...

    @abstractmethod
    def verify_all(self) -> VerifyReport:
        """Read every member's data to run its checks; report what failed.

        Returns a :class:`~archivey.diagnostics.VerifyReport`. Its ``ok`` is ``True``
        only when no member failed, nothing stopped the walk through the archive, and
        nothing read since the archive was opened shows a sign of damage
        (``report.damage``). ``report.raise_for_failure()`` raises the first problem
        instead.

        Each member is read as :meth:`ArchiveStream.verify` reads one, with
        ``verifiable`` as the target, and a member that fails does not stop the call:
        it goes in ``report.failures`` with its error, and the next member is read. A
        failed check that covers several members (a 7z folder CRC) puts each member it
        covers in ``failures``, each paired with the same error object, whichever
        member's read reached the check; that error's ``member_name`` is the member
        whose read reached it, not the member it is paired with. Afterwards every
        listed member has ``verified == verifiable`` except the ones in ``failures``.
        A member whose password the password input did not supply is a failure with
        its ``EncryptionError``. The levels are raised on the members in place, so
        :meth:`~ArchiveReader.members` and :meth:`members_report` show them, and so do
        streams of those members opened later.

        Damage to the archive's structure that stops the walk (a ZIP cut inside its
        central directory, a TAR cut inside a member) ends the call without raising:
        it is ``report.structure_error``, the same error as
        ``members_report().error``, and ``ok`` is ``False``. A failed checksum over the
        whole compressed archive (the gzip trailer of a ``.tar.gz``) ends it the same
        way, and every listed file is a failure with that error too. The checksum may
        cover only some of the files (a concatenated ``.tar.gz``, a ``.tar.zst`` of
        several frames) and nothing says which, so all are failures rather than pass a
        damaged one. When damage keeps such a check from running at all (a 7z folder
        whose decode stops early, a ``.tar.gz`` cut before its trailer), each member
        only that check would prove is a failure too, with an error that says so:
        damage does not lower ``verifiable``.

        ``report.diagnostics`` holds the diagnostics the listing emitted, whether it ran
        before this call or during it, and the ones this call emitted. A member an
        earlier read already verified is not read again, so what that read emitted stays
        on ``reader.diagnostics`` only.

        Some damage fails no check. Archivey lists a TAR cut off exactly between two
        members as a shorter archive whose members all pass, and only the diagnostic
        ``ARCHIVE_EOF_MARKER_MISSING`` shows the cut. The first diagnostic of each code
        in :class:`~archivey.diagnostics.DiagnosticGroup` ``DAMAGE`` is in
        ``report.damage`` and makes ``ok`` ``False``. An intact TAR from a writer that
        leaves out the end marker is not ``ok`` either: to accept those, open with
        ``DiagnosticPolicy(ignore=[DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING])`` as the
        config's ``diagnostic_policy``. Diagnostics of other groups do not count toward
        ``ok``. A code the :class:`~archivey.DiagnosticPolicy` raises on stops the call
        with :class:`~archivey.exceptions.DiagnosticRaisedError`.

        On a random-access reader a second call reads again the members that failed
        (asking the password input again), the members whose ``verifiable`` is
        ``NONE``, and a ``.zst``, ``.lz4`` or ``.xz`` member read only past a jump whose
        frames may still prove ``CHECKSUM``; the others are skipped. On a streaming
        reader it is the one pass.

        Experimental: any release, a patch included, may change or remove this method,
        its arguments or what it returns.

        Raises:
            ArchiveyUsageError: The reader is closed, also when ``close()`` comes while
                the call runs; another pass or call is running; a member stream from
                :meth:`~ArchiveReader.open` is still open; or it is a streaming reader
                whose one pass has already started.
            ResourceLimitError: The listing exceeds :class:`~archivey.config.ListingLimits`.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on.
        """
        ...

    @abstractmethod
    def extract_all(
        self,
        dest: str | Path,
        *,
        members: MemberSelector = None,
        filter: MemberFilter | None = None,
        policy: ExtractionPolicy | ExtractionPolicyStr = ExtractionPolicy.STRICT,
        overwrite: OverwritePolicy | OverwritePolicyStr = OverwritePolicy.ERROR,
        on_problem: OnProblem | OnProblemStr | None = None,
        on_progress: Callable[[ExtractionProgress], None] | None = None,
        limits: ExtractionLimits | None = None,
        dry_run: bool = False,
    ) -> ExtractionReport:
        """Extract members to ``dest`` (safe-by-default; see ``docs/extracting.md``).

        ``members`` selects which members to extract: any iterable of names or
        ``ArchiveMember``s (read once, so a generator works), a predicate, or ``None``
        for all. ``filter`` runs after the ``policy`` transform and before the safety
        checks, so it sees unsafe members too; it may rename/sanitize a member (return
        a ``.replace()``d copy) or skip it (return ``None``), and the safety checks run
        on what it returns. The call runs under the config the reader was opened with;
        ``limits`` overrides its extraction limits for this call only. Returns an
        :class:`~archivey.ExtractionReport` whose diagnostic summary is the delta for
        this extraction call.

        ``on_problem`` says what a member that fails or that a safety check refuses
        does to the call: ``"stop"`` raises at the first one, ``"finish"`` (the
        default) tries every member and then raises the first problem's error with the
        report as its ``report`` attribute, ``"continue"`` returns the report, and
        ``"keep_partial"`` returns it and keeps what a damaged file held.
        ``"discard"`` raises at the first problem and removes everything the call
        wrote; it needs a ``dest`` that is missing or empty. See
        :class:`~archivey.OnProblem`. A refused member is never written.

        ``dry_run=True`` runs the same extraction into a private scratch directory and
        removes it afterwards. Every check runs and every member body is read and
        verified, but files are created empty and nothing is written under ``dest``.
        What ``dest`` holds already is read, and met as a real run meets it: the
        ``overwrite`` policy applies to it, and a file or symlink in the way is
        refused, skipped, replaced or renamed around in the same way. The report reads
        as the report of a real extraction into the same ``dest`` would, with paths
        under ``dest``.

        Raises:
            FilterRejectionError: A safety check refused a member. Under
                ``"finish"``, raised once every member has been processed, when the
                first problem is a refusal, with the full report as its ``report``
                attribute; under ``"stop"``, raised at the refusal, with ``report``
                set to ``None``.
            ExtractionError: A member could not be written, such as a file already
                at its destination under ``overwrite="error"``: at once under
                ``"stop"``, and at the end under ``"finish"`` when it is the first
                problem.
            ReadError: A member's data could not be read, at once under ``"stop"`` and
                at the end under ``"finish"``: a :class:`~archivey.CorruptionError` for
                damage, an :class:`~archivey.EncryptionError` for a missing or wrong
                password, a :class:`~archivey.exceptions.LinkTargetNotFoundError`.
            ResourceLimitError: The extraction exceeds
                :class:`~archivey.config.ExtractionLimits`: a total stops the extraction
                whatever ``on_problem`` says, and a single member over ``max_ratio``
                fails on its own, under ``on_problem``. A member that asks a decoder for
                more memory than :class:`~archivey.config.DecoderLimits` allows fails on
                its own too.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on, whatever
                ``on_problem`` says.
            ArchiveyUsageError: One argument has a type or value the call cannot use
                (then also a ``TypeError`` or ``ValueError``); the reader is closed,
                also when ``close()`` comes while the call runs (from another thread, or
                from ``on_progress`` or ``filter`` to cancel it); another pass or call
                is running; or a member stream from :meth:`~ArchiveReader.open` is still
                open, which raises before ``dest`` is created.
            OSError: ``dest`` cannot be created or written to. A member's own write
                error is raised as the other member errors are, and under
                ``"finish"`` it carries the report as its ``report`` attribute too.
        """
        ...

    @abstractmethod
    def close(self) -> None:
        """Close the reader and release what it holds. Closing it again does nothing.

        ``close()`` marks the reader closed and returns. It never waits for another
        thread and never raises because of one. From then on every call on the reader
        raises ``ArchiveyUsageError``. A call already running, on another thread or
        the one whose callback (``on_progress``, ``on_diagnostic``, a password
        provider) called ``close()``, stops at its next check and raises it too: this
        is how to cancel a long :meth:`extract_all` or :meth:`verify_all`. The archive
        file and helper processes are released when ``close()`` returns if no call was
        running, and otherwise when the last running call returns.

        **Member streams do not outlive the reader.** Any still open are closed with
        it, as ``tarfile.TarFile.close()`` closes its member files: ``closed`` is
        ``True`` at once, a call on one raises ``ValueError`` as on any closed file,
        also a read already running on another thread, and closing it again does
        nothing. The archive's own source is released after the last of them, never
        underneath a stream still reading through it.

        A :class:`MemberPass`, from :meth:`stream_members` or from iterating a
        streaming reader, that is still alive does not stop the close: the reader
        closes, and advancing that pass afterwards raises ``ArchiveyUsageError``."""
        ...

    @abstractmethod
    def __enter__(self) -> Self: ...

    @abstractmethod
    def __exit__(self, *args: object) -> None: ...


class ArchiveReader(ForwardArchiveReader):
    """The public, read-only interface to an archive opened for random access.

    Returned by :func:`archivey.open_archive` with the default ``streaming=False``.
    It has every :class:`ForwardArchiveReader` method and adds the ones for lookup and
    random member access: :meth:`members`, :meth:`get`, :meth:`open`, :meth:`read` and
    :meth:`open_nested`, and :meth:`header_offset` and :meth:`data_layers`, which say
    where a member is. Annotate against this type when the code needs those methods;
    concrete machinery lives in the internal ``BaseArchiveReader`` helper. Use in a
    ``with`` block.
    """

    @abstractmethod
    def members(self) -> list[ArchiveMember]:
        """All members as a list. May trigger a scan; raises ``ArchiveyUsageError``
        on a streaming reader (there, use :meth:`~ForwardArchiveReader.members_report`,
        which uses up the pass, or iterate :meth:`~ForwardArchiveReader.stream_members`
        and ignore the streams; both apply :class:`~archivey.config.ListingLimits`).
        Raises terminal archive-level listing errors instead of returning an
        incomplete list.

        Raises:
            CorruptionError: The archive is damaged partway through its member list
                (:meth:`~ForwardArchiveReader.members_report` returns the members found
                before the damage instead).
            ResourceLimitError: The listing exceeds :class:`~archivey.config.ListingLimits`.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on, recorded
                while the archive is listed.
            ArchiveyUsageError: The reader is closed or streaming.
        """
        ...

    @abstractmethod
    def get(
        self, name: str, default: ArchiveMember | None = None
    ) -> ArchiveMember | None:
        """Look up a member by its normalized name, returning ``default`` if absent.
        This is the name-lookup entry point; :meth:`open`/:meth:`read` also accept a
        name directly. May trigger a scan; on a streaming reader raises
        ``ArchiveyUsageError``, as does a ``name`` that is not a ``str`` (a ``bytes``
        name or an ``ArchiveMember``). With duplicate member names, returns the current
        one (``is_current``, the one extraction writes): the last listed, except in a
        ZIP whose central directory lists the copies in another order than their data,
        where the directory decides.

        Raises:
            ArchiveyUsageError: The reader is closed or streaming, or ``name`` is not a
                ``str``.
            CorruptionError: The member list is damaged, and ``name`` is not among the
                members found before the damage: it may be in the part that was lost.
            ResourceLimitError: The listing exceeds :class:`~archivey.config.ListingLimits`.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on, recorded
                while the archive is listed.
        """
        ...

    @abstractmethod
    def open(self, member: str | ArchiveMember) -> ArchiveStream:
        """Open a member as a binary stream, following symlinks/hardlinks. Accepts a
        member object or a name (an unknown name raises ``KeyError``; a member object
        that was not yielded by this reader raises ``ArchiveyUsageError`` — same identity
        rule as ``member in reader``). The caller is responsible for closing the returned
        stream. Returns an :class:`~archivey.ArchiveStream` (usable as ``BinaryIO``).

        A :meth:`~archivey.ArchiveMember.replace` copy opens the listed member it was
        made from: the type refusals and link following judge the copy, then the read
        uses that member's data, and the stream's ``name`` and the read's errors name
        that member. A size the read fills goes on that member, not on the copy.

        **Cost, when ``reader.cost.access_cost`` is ``SOLID``** (solid 7z/RAR, any
        compressed tar): members share one compression run, so opening one decodes
        every member before it. Doing that for each member in turn is quadratic in the
        archive size, except in archive order on most 7z archives read without
        ``seekable_members=True``: the reader keeps the last decoder, and goes on from
        it for a member further on in the same solid block (not in a block whose files
        share one checksum, or whose password no checksum confirmed). That decoder's
        memory (for LZMA, the dictionary, often 16 to 64 MiB) is held until another
        block is read or the reader closes. A block of up to 8 MiB that holds only small
        files is kept decoded instead, and its files can be read in any order. A large
        LZMA2 block that 7-Zip wrote with several threads (its default) is entered at
        the last restart point before the member. On a 7z or RAR reader, a call that
        decodes again what an earlier one decoded reports ``SOLID_OPEN_REDECOMPRESSES``
        (recorded once per reader, logged at INFO, raised on every such call if the
        policy raises on it), and a compressed tar's backward seeks report
        ``STREAM_REWIND_REDECOMPRESSES``. Prefer
        :meth:`~ForwardArchiveReader.stream_members`, which decodes the run once.

        Raises:
            KeyError: No member has that name.
            ArchiveyUsageError: The member has no data of its own (a directory whose
                header declares none, a tombstone, a special entry); the member object
                came from another reader; another member stream is open and the reader
                was opened without ``concurrent_operations=True``; or the reader is
                closed or streaming.
            LinkTargetNotFoundError: The member is a link whose target is not a member
                of the archive.
            EncryptionError: The member is encrypted and no password given decrypts it.
            CorruptionError: The member's data is damaged, raised by ``open()`` or by
                the read of the returned stream that finds the damage
                (:class:`~archivey.TruncatedError` when it seems to end early).
            UnsupportedFeatureError: The member uses a compression method or feature
                archivey cannot decode.
            PackageNotInstalledError: Decoding the member needs an optional package that
                is not installed.
            ResourceLimitError: The member asks a decoder for more memory than
                :class:`~archivey.config.DecoderLimits` allows, or a scan for the name exceeds
                :class:`~archivey.config.ListingLimits`; or, from a read of the returned
                stream, the member decodes past
                :attr:`~archivey.config.DecoderLimits.max_ratio` of its compressed size, or
                this reader's member reads together pass it of the archive's size.
            DiagnosticRaisedError: A diagnostic that the
                :class:`~archivey.DiagnosticPolicy` in the config raises on.
        """
        ...

    @abstractmethod
    def header_offset(self, member: str | ArchiveMember) -> int | None:
        """Where the member's header starts in the archive, or ``None`` when one offset
        does not say it or archivey does not know it.

        For a ZIP this is the local header, in front of the data, where the directory
        puts it. :meth:`data_layers` checks that a header is there, and this does not.
        For a TAR it is the first block that belongs to the member, a long name or PAX
        header in front of it included, as ``tarfile.TarInfo.offset`` is. A global PAX
        header belongs to no member.

        It reads nothing once the members are listed, except in a ZIP whose directory
        is not where its end record says: there the local header is read to see which of
        two places it is in.

        A member with no data of its own, such as a folder or a link, has an offset too.
        The answer is ``None`` for a format other than ZIP and TAR, for a compressed
        TAR, and for an archive read from several files.

        The offset counts from where :meth:`data_layers`'s first ones do, and ``member``
        is looked up the same way. Experimental, as that is.

        Raises:
            CorruptionError: The directory of a ZIP puts the header outside the archive,
                or the header had to be read and is missing or damaged.
            ArchiveyUsageError: The member came from another reader, the reader is
                closed or streaming, or a pass is running.
            ResourceLimitError: The listing exceeds
                :class:`~archivey.config.ListingLimits`.
            DiagnosticRaisedError: A diagnostic that the config's
                :class:`~archivey.DiagnosticPolicy` raises on.
            KeyError: No member has that name.
        """
        ...

    @abstractmethod
    def data_layers(self, member: str | ArchiveMember) -> tuple[DataLayer, ...] | None:
        """How to get from the archive file to the member's data, so that another tool
        can read, map or copy its bytes: a tuple of :class:`~archivey.types.DataLayer`,
        or ``None`` when archivey does not say.

        To follow the layers, start with the archive file. For each layer, take its
        :attr:`~archivey.types.DataLayer.runs` from what the layer before gave, decrypt
        them if it says so, and undo its :attr:`~archivey.types.DataLayer.methods`. What
        the last layer gives is the member's data. In a ZIP or a TAR there is one layer
        with one run::

            layer, = reader.data_layers("a.txt")
            run, = layer.runs  # the compressed bytes: run.size, from run.offset

        An offset in the first layer counts from the first byte of the source, data in
        front of the archive included: a self-extractor's program is part of it. For a
        file object, it counts from where the object stood when the archive was opened.

        In a ZIP or a TAR, the tuple is empty for a member that stores no data, such as
        a folder or, in a TAR, a link. An empty file there has a layer of size 0, whose
        run still holds bytes when the file is compressed or encrypted. A symlink in a
        ZIP has a run over its target. Two members may share the same bytes.

        Only ZIP and TAR answer so far. A later release may answer where this one gives
        ``None``, which is now the answer:

        - in every other format, for every member;
        - for a member that stores data in a compressed TAR, such as a ``.tar.gz``. To
          get the places in the decompressed TAR, open that one:
          ``open_archive(open_stream(source, seekable=True))``;
        - for a sparse file in a TAR;
        - for a member that stores data in an archive read from several files.

        It decodes nothing. In a ZIP, each call reads the member's local header and
        checks it as :meth:`open` does, reporting the same diagnostics. In a TAR it
        reports a member with a damaged header, as :meth:`open` does too, and reads
        nothing once the members are listed, with one exception: in a damaged TAR whose
        source does not know its size, such as a decompressing file object, it reads the
        end of a member's data to check that it is there, when listing did not get past
        it. Only the last member is such a one, unless salvage found others.

        ``member`` is a name or a member, as for :meth:`open`. A link is not followed.

        Experimental: any release, a patch included, may change or remove this method.

        Raises:
            CorruptionError: The member's header is missing or damaged, or its data
                runs into another member, as for :meth:`open`.
            TruncatedError: The member's data runs past the end of the archive.
            UnsupportedFeatureError: The member of a ZIP holds a patch to another file
                (compressed patched data), not its own data.
            ArchiveyUsageError: The member came from another reader, the reader is
                closed or streaming, or a pass is running. Also, in the one case above
                where a TAR is read, when a member stream is open on a reader without
                ``concurrent_operations``.
            ResourceLimitError: The listing exceeds
                :class:`~archivey.config.ListingLimits`.
            DiagnosticRaisedError: A diagnostic that the config's
                :class:`~archivey.DiagnosticPolicy` raises on.
            KeyError: No member has that name.
        """
        ...

    @overload
    def open_nested(
        self,
        member: str | ArchiveMember,
        *,
        format: ArchiveFormat | str | None = None,
        streaming: Literal[False] = False,
        seekable_members: bool = False,
        concurrent_operations: bool = False,
        password: PasswordInput = None,
        config: ArchiveyConfig | None = None,
        on_diagnostic: OnDiagnostic | None = None,
        on_source_read: OnSourceRead | None = None,
        source_read_step: int | None = None,
    ) -> ArchiveReader: ...

    @overload
    def open_nested(
        self,
        member: str | ArchiveMember,
        *,
        format: ArchiveFormat | str | None = None,
        streaming: bool,
        seekable_members: bool = False,
        concurrent_operations: bool = False,
        password: PasswordInput = None,
        config: ArchiveyConfig | None = None,
        on_diagnostic: OnDiagnostic | None = None,
        on_source_read: OnSourceRead | None = None,
        source_read_step: int | None = None,
    ) -> ForwardArchiveReader: ...

    @abstractmethod
    def open_nested(
        self,
        member: str | ArchiveMember,
        *,
        format: ArchiveFormat | str | None = None,
        streaming: bool = False,
        seekable_members: bool = False,
        concurrent_operations: bool = False,
        password: PasswordInput = None,
        config: ArchiveyConfig | None = None,
        on_diagnostic: OnDiagnostic | None = None,
        on_source_read: OnSourceRead | None = None,
        source_read_step: int | None = None,
    ) -> ForwardArchiveReader:
        """Open the archive stored in ``member`` and return a reader for it.

        ``member`` is taken as :meth:`open` takes it: an object this reader yielded, or
        a name. The new reader has joined this reader's nest, as
        ``open_archive(stream, parent=reader)`` does: it keeps its own limits, the
        nest's totals hold across both, and a chain holds at most nine archives. The
        keywords mean what they mean for :func:`~archivey.open_archive`; ``config=None``
        uses this reader's config. ``password=None`` tries no password: this reader's
        is not passed on, so give it again for an inner archive that uses it.

        This reader needs no ``seekable_members=True``: the member is read in place,
        and what its decoder produces is kept (the first 8 MiB in memory, the rest in a
        temporary file) so the inner reader can seek back without decoding it again.
        That counts toward ``SpoolLimits.max_seek_bytes``. A member stored as-is in
        the archive file keeps nothing; a member of a compressed TAR is kept, since a
        seek back in it decodes the archive stream again. When the allowance runs
        out, a seek back decodes the member again from a resume point, often its
        start; nothing raises. ``streaming=True`` reads
        from the same kind of stream, at the same cost: an inner ZIP still reads its
        index at the end first, so its member is kept whole.

        The format is detected from the member's content, then its name, as from the
        member extracted to a file; ``format=`` skips that.

        Close the returned reader: that closes the member stream and removes the
        temporary file. Until then it counts as an open member stream of this reader,
        so without ``concurrent_operations=True`` here a second :meth:`open` or
        ``open_nested`` raises ``ArchiveyUsageError``. Closing this reader closes the
        inner one too, with its member stream and kept bytes; a later call on it
        raises ``ArchiveyUsageError``.

        Raises:
            KeyError: No member has that name.
            FormatDetectionError: The member is not an archive archivey reads. The
                member stream is closed and any temporary file removed.
            ArchiveyUsageError: As :meth:`open` raises it, or a keyword has a type or
                value the call cannot use.
            ArchiveyError: As :meth:`open` and reading its stream raise it, for the
                member's own data, and as :func:`~archivey.open_archive` raises it, for
                the archive inside: ``CorruptionError``, ``EncryptionError``,
                ``UnsupportedFeatureError`` (a tenth archive in a chain too),
                ``ResourceLimitError`` (the nest's totals too).
        """
        ...

    @abstractmethod
    def read(
        self, member: str | ArchiveMember, *, max_bytes: int | None = None
    ) -> bytes:
        """Read a member's full contents as ``bytes``.

        ``max_bytes`` is the most the member may hold: a larger one raises
        :class:`~archivey.ResourceLimitError`, before anything is decoded when the
        archive records its size, and otherwise at the first byte past the cap. The
        result is always the whole member, never a part of it. With no ``max_bytes``
        only :attr:`~archivey.config.DecoderLimits.max_ratio` holds the read, so pass it
        for an archive you don't trust, or read in pieces with :meth:`open` or
        :meth:`~ForwardArchiveReader.stream_members`.

        Carries :meth:`open`'s solid-archive cost: on a ``SOLID`` archive this decodes
        every member preceding the requested one, so a loop over all members is
        quadratic. Use :meth:`~ForwardArchiveReader.stream_members` for that.

        Raises:
            KeyError: No member has that name.
            ArchiveyUsageError: As :meth:`open` raises it, or ``max_bytes`` is not a
                whole number of at least 0.
            ArchiveyError: As :meth:`open` and reading its stream raise it:
                :class:`~archivey.exceptions.LinkTargetNotFoundError`,
                :class:`~archivey.EncryptionError`, :class:`~archivey.CorruptionError`,
                :class:`~archivey.UnsupportedFeatureError`,
                :class:`~archivey.PackageNotInstalledError`,
                :class:`~archivey.ResourceLimitError` or
                :class:`~archivey.exceptions.DiagnosticRaisedError`.
        """
        ...


#: The public names of this module. The most used of them are also re-exported at
#: the package root (see archivey.__all__).
__all__ = [
    "ArchiveReader",
    "ArchiveStream",
    "ForwardArchiveReader",
    "MemberPass",
    "MemberSelector",
]


# The concrete methods the public bases define themselves (``caller_stop``).
for _base in (ArchiveStream, MemberPass, ForwardArchiveReader, ArchiveReader):
    public_methods(_base)
del _base
