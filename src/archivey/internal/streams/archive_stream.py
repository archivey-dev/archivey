"""``ArchiveStreamImpl``, archivey's ``ArchiveStream``: wraps a member/codec stream and
translates raw exceptions.

This is the carrier for the exception-translation contract (see ``topics/errors.md`` and
CONTRIBUTING). Any exception raised while opening or reading the wrapped stream is routed
through a per-library *translator* (raw third-party exception → ``ArchiveyError`` subclass
or ``None`` to let it propagate), then *stamped* with format/archive/member context.

It is the top of a member's stream stack, the object the caller reads. Under it sit,
from the top down: the member's checks (a ``MemberVerifier`` from ``verify.py``, held
on this handle in most cases; a ``VerifyingStream`` layer of its own holds it over an
accelerated codec, as a length backstop, and under ZIP's wrapper, for a ZipCrypto
member's CRC; and the ``MemberRatioCheck`` of a member a caller reads, which this
handle drives under the verifier, as no layer of its own); the codec stream, most often a
:class:`~archivey.internal.streams.decompressor_stream.DecompressorStream`, and none
for a stored member; a decrypt stage for an encrypted member (``crypto.py``); and the
member's bytes in the archive source, most often a slice of it (``streamtools``). A
codec stream opened on its own is an ``ArchiveStreamImpl`` as well; opening a member
collapses it into the member's handle, so the caller gets one wrapper, which hashes and
bounds the bytes in the same ``read()`` that translates errors.
"""

from __future__ import annotations

import contextlib
import io
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn, TypeVar, cast

from archivey.config import REWIND_REDECODE_WARN_BYTES
from archivey.diagnostics import DiagnosticCode, DiagnosticSummary
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
)
from archivey.internal.callback_scope import running
from archivey.internal.caller_stop import (
    CallerStop,
    archivey_error_in,
    lost_bytes_on_interrupt,
)
from archivey.internal.diagnostic_contexts import StreamRewindContext
from archivey.internal.diagnostics_collector import leave_scope, resolve_collector
from archivey.internal.logs import streams as logger
from archivey.internal.overrides import override
from archivey.internal.reader_state import (
    LifecycleState,
    closed_stream_error,
)
from archivey.internal.streams.callers_source import (
    from_source_callback,
    from_source_read,
)
from archivey.internal.streams.decompressor_stream import (
    DecompressorStream,
    retire_decoder_children,
)
from archivey.internal.streams.kept_errors import KeptError, cause_of_translated
from archivey.internal.streams.kept_ranges import quiet_seeks, seek_room_ran_out
from archivey.internal.streams.resume import ask_resume_offset, tell_expected_seek
from archivey.internal.streams.stream_level import StreamLevel, ceiling_of, level_of
from archivey.internal.streams.streamtools import (
    check_read_size,
    check_seek_args,
    is_closed_file_error,
    is_seekable,
    readinto_via_read,
)
from archivey.internal.streams.streamtools.binaryio import (
    OverReadError,
    ask_cheap_size,
    drop_reads,
    resolve_seek,
)
from archivey.internal.streams.streamtools.locked import (
    CLOSE_DEFERRED,
    CLOSE_DONE,
    CLOSE_NOT_STARTED,
    closing_on_this_thread,
)
from archivey.internal.streams.verification import (
    VerificationProofs,
    ask_verification_proofs,
)
from archivey.internal.streams.verify import (
    CustomDigests,
    MemberVerifier,
    build_member_verifier,
    deferrable_failure,
    needs_member_verifier,
    position_after_raised_seek,
    raised_from_corruption,
)
from archivey.reader import ArchiveStream
from archivey.terminal import quoted
from archivey.types import HashAlgorithm, Verification

_T = TypeVar("_T")

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.base_reader import BaseArchiveReader
    from archivey.internal.bomb_tracker import MemberRatioCheck
    from archivey.internal.diagnostics_collector import (
        DiagnosticCollector,
        DiagnosticScope,
    )
    from archivey.internal.reader_state import ReaderState
    from archivey.internal.source import ArchiveSource
    from archivey.types import ArchiveMember

# A translator maps a raw exception to an ArchiveyError, or returns None to signal "not
# mine — let it propagate unchanged" (the catch-all-free rule in CONTRIBUTING).
ExceptionTranslator = Callable[[Exception], ArchiveyError | None]
# A stamp attaches context (format/archive/member) to an already-translated error.
ErrorStamp = Callable[[ArchiveyError], None]
# Optional close hook (e.g. reader live-stream / lease release).
CloseHook = Callable[[], None]
# What a handle opens: a byte stream, or a member's parts (``MemberStreamParts``).
MemberOpener = Callable[[], "BinaryIO | MemberStreamParts"]

_OPEN = LifecycleState.OPEN
# Why a stream was closed (``_close_reason``): its pass moved on, or anything else.
_MOVED_ON = "moved on"
_CLOSED = "closed"
# What ``_release`` returns when it has no failure to hand back.
_NO_FAILURES: tuple[None, None] = (None, None)


@dataclass(frozen=True)
class RewindWarning:
    """How to phrase ``STREAM_REWIND_REDECOMPRESSES`` for this stream's codec.

    It does not decide *whether* a backward seek is reported: :class:`ArchiveStream`
    measures the decoded progress the seek discards, from the position before the seek
    back to the nearest resume point for the target, and reports it once that reaches
    ``REWIND_REDECODE_WARN_BYTES``. Every decompressing codec carries one, including
    those with resume points (a multi-block ``.xz``, a multi-member ``.lz``) and those
    with an engaged accelerator, because a seek can still land far past the nearest
    resume point. Only ``STORED``, which re-decodes nothing, carries none.

    ``codec_name`` names the format. When an ``accelerator`` package (the ``[seekable]``
    extra) can provide indexed random access, the report names it. ``suggest_install`` is
    True when that package is absent and installing it would help (tell the user to
    install it). ``unused_reason`` is set instead when archivey does not use the package
    on this interpreter (``deps.unused_reason``), and the report gives that reason. With
    neither, the package is present and the report says its index had no closer point.

    ``min_redecode_bytes`` is a cost floor the predicate maxes against. Use it when the
    carrier re-decodes bytes the member stream's own ``tell()`` does not contain (a
    subprocess that restarts a solid archive from member zero). Leave it 0 when the
    discarded member-stream progress is the whole cost.
    """

    codec_name: str
    accelerator: str | None = None
    suggest_install: bool = True
    min_redecode_bytes: int = 0
    unused_reason: str = ""


def _no_translation(_exc: Exception) -> None:
    return None


def _noop_stamp(_exc: ArchiveyError) -> None:
    return None


_ARCHIVE_SOURCE_CLOSED = "Cannot read this stream: its source has been closed."

# The step a ``read()`` under ``ArchiveStreamImpl.return_failed_chunks`` reads in.
_KEEPING_STEP = 1 << 20

# The step ``readline`` reads in. A check that fails withholds the step it fails in, and
# a line from a pipe waits for its step to fill, so it is small.
_LINE_STEP = 8192


def closed_source_error(member_name: str | None = None) -> ArchiveyUsageError:
    """The error for a read that found the source under it closed.

    It is a usage error, not damage: the archive bytes are fine. Raised from both error
    boundaries, inside a member stream (``ArchiveStreamImpl._raise_translated``) and in the
    reader's own work (``BaseArchiveReader._raise_translated``), so the two give the
    same answer. ``member_name`` is the member being read, or ``None`` when no member
    is involved (listing, or a bare stream from ``open_stream``); that wording names no
    archive, because ``open_stream`` has none.
    """
    if member_name is None:
        return ArchiveyUsageError(_ARCHIVE_SOURCE_CLOSED)
    return ArchiveyUsageError(
        f"Cannot read member {quoted(member_name)}: the archive source has been closed."
    )


def raise_if_closed_source(stream: object) -> None:
    """Refuse a caller's file object that is already closed, before anything probes it.

    Called where a caller's stream comes in (``ArchiveSource.for_stream``, each
    stream of a volume list, ``detect_format``), so that every way in gives
    :func:`closed_source_error`. ``closed`` decides, not the error of a probe: a probe
    of a closed ``io`` stream raises a bare ``ValueError``, and a closed
    ``gzip.GzipFile`` an ``AttributeError``.
    """
    if getattr(stream, "closed", False) is True:
        raise closed_source_error()


def as_closed_source_error(
    exc: BaseException, member_name: str | None
) -> ArchiveyUsageError | None:
    """The ``closed_source_error`` for ``exc``, or ``None`` if ``exc`` is not a closed source.

    Matches the ``io`` closed-handle ``ValueError`` itself, and also the no-member
    error that a boundary below this one already raised for it. A codec stream under a
    member (a ``.tar.gz`` decoder, a 7z folder) has no member name, so its boundary
    says "this stream"; the member boundary above it knows the member and names it.
    """
    if is_closed_file_error(exc):
        return closed_source_error(member_name)
    # Reachable because ArchiveyUsageError is not an ArchiveyError, so the callers'
    # already-typed arm does not claim it first.
    if (
        member_name is not None
        and type(exc) is ArchiveyUsageError
        and exc.raw_message == _ARCHIVE_SOURCE_CLOSED
    ):
        return closed_source_error(member_name)
    return None


class SmallMemberOpenError(Exception):
    """Carries ``error``, raised by a read of the source that the member's lazy handle
    makes in its open, to ``BaseArchiveReader._whole_small_member``."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


class CheckedBytes(io.BytesIO):
    """All the bytes of a small member, checked, as the inner of its stream.

    The stream reads it with ``ArchiveStreamImpl._read_checked``, which gives none of
    them once the caller has closed ``source``. It takes a seek past ``sys.maxsize``,
    which ``io.BytesIO`` refuses, and says where that is, as a stream that has nothing
    there does.
    """

    def __init__(self, data: bytes, source: ArchiveSource | None) -> None:
        super().__init__(data)
        self.source = source

    #: The position, while it is past what ``io.BytesIO`` takes.
    _past = 0

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        to = resolve_seek(
            offset, whence, pos=self.tell(), end=lambda: self.getbuffer().nbytes
        )
        past, at = self._past, super().tell()
        try:
            # In this order an interrupt between any two never leaves ``tell()`` past
            # the end while the bytes before it can be read.
            self._past = 0
            super().seek(min(to, sys.maxsize))
            if to > sys.maxsize:
                self._past = to
        except BaseException:
            super().seek(at)
            self._past = past
            raise
        return to

    @override
    def tell(self) -> int:
        return self._past or super().tell()


class _Opened:
    """An ``ArchiveStreamImpl`` opener that is a stream already open.

    Pass ``_Opened(stream)`` as ``open_fn`` with ``lazy=False``: the handle starts open
    on ``stream``, as it would by calling ``lambda: stream``, without the call or the
    diagnostic scope the call is made in (it emits nothing). An ``ArchiveStreamImpl`` is
    still opened by the call, which collapses it into the handle. Calling it returns
    ``stream``, so it is still an opener wherever one is expected.

    With ``settle_seekable``, the handle ignores its ``seekable`` argument and asks
    ``is_seekable(stream)`` on first use (``ArchiveStreamImpl._seek_allowed``) instead. Not
    for an ``ArchiveStreamImpl``, whose own declared seekability the collapse would drop.
    Only that subclass collapses: the collapse takes over its private state.
    """

    __slots__ = ("settle_seekable", "stream")

    def __init__(self, stream: BinaryIO, *, settle_seekable: bool = False) -> None:
        assert not (settle_seekable and isinstance(stream, ArchiveStreamImpl))
        self.stream = stream
        self.settle_seekable = settle_seekable

    def __call__(self) -> BinaryIO:
        return self.stream


class MemberStreamParts:
    """A member's opened data and how to serve it, before any handle serves it.

    What ``_open_member`` returns (built by ``BaseArchiveReader._member_parts``). A lazy
    handle takes them over on its first read (``ArchiveStreamImpl._adopt``), and
    ``reader.open()`` builds its handle from them (``BaseArchiveReader._member_stream``):
    one ``ArchiveStreamImpl`` per member either way, never one inside another.

    ``inner`` is owned here until a handle takes it: code that drops the parts without
    building or adopting them closes it. ``translate`` is a codec's translator, asked
    before the reader's, or ``None``. ``stamp`` is the reader's, called with the
    member's name. ``seekable`` is ``None`` to settle it on first use. The fields from
    ``collector`` on are ``build_member_verifier``'s arguments. ``return_failed`` is
    set after construction by a backend that checks the member's data itself, below
    the verifier: the handle calls it under ``return_failed_chunks``.
    """

    __slots__ = (
        "archive_name",
        "bounded",
        "checks_content",
        "collector",
        "custom_digests",
        "digest_error",
        "digest_transforms",
        "end_check",
        "expected_hashes",
        "expected_size",
        "fill_size",
        "inner",
        "member_name",
        "return_failed",
        "rewind_warning",
        "seekable",
        "size",
        "stamp",
        "translate",
        "verify_member",
    )

    def __init__(
        self,
        inner: BinaryIO,
        member_name: str | None,
        stamp: Callable[[ArchiveyError, str | None], None],
        translate: ExceptionTranslator | None,
        seekable: bool | None,
        size: int | None,
        rewind_warning: RewindWarning | None,
        checks_content: bool,
        collector: DiagnosticCollector | None,
        archive_name: str | None,
        expected_hashes: Mapping[HashAlgorithm, bytes] | None,
        expected_size: int | None,
        digest_transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]] | None,
        verify_member: ArchiveMember | None,
        end_check: Callable[[int], None] | None,
        fill_size: bool,
        custom_digests: CustomDigests | None,
        bounded: bool,
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
        /,
    ) -> None:
        self.inner = inner
        self.member_name = member_name
        self.stamp = stamp
        self.translate = translate
        self.seekable = seekable
        self.size = size
        self.rewind_warning = rewind_warning
        self.checks_content = checks_content
        self.collector = collector
        self.archive_name = archive_name
        self.expected_hashes = expected_hashes
        self.expected_size = expected_size
        self.digest_transforms = digest_transforms
        self.verify_member = verify_member
        self.end_check = end_check
        self.fill_size = fill_size
        self.custom_digests = custom_digests
        self.bounded = bounded
        self.digest_error = digest_error
        self.return_failed: Callable[[], None] | None = None

    def build_verifier(self) -> MemberVerifier | None:
        """The member's verifier, or ``None`` when there is nothing to check.

        Call it inside the scope of the handle that serves the member, so a digest the
        verifier cannot check is reported on that handle.
        """
        return build_member_verifier(
            self.expected_hashes,
            expected_size=self.expected_size,
            collector=self.collector,
            member=self.verify_member,
            archive_name=self.archive_name,
            digest_transforms=self.digest_transforms,
            end_check=self.end_check,
            fill_size=self.fill_size,
            custom_digests=self.custom_digests,
            bounded=self.bounded,
            digest_error=self.digest_error,
        )


def _consumed_by_verify_error() -> ArchiveyUsageError:
    return ArchiveyUsageError(
        "Cannot read this stream: verify() read it to the end, and it cannot seek "
        "back. Read the data itself to check it as you go, or get a stream that can "
        "seek: reader.open() on an archive opened with seekable_members=True, or "
        "open_stream(..., seekable=True). A stream from stream_members() never seeks."
    )


class ArchiveStreamImpl(ArchiveStream):
    """Archivey's own :class:`~archivey.ArchiveStream`: the one every reader and
    :func:`~archivey.open_stream` hands out.

    Responsibilities (one class, several optional knobs):

    1. **Translate + stamp** — raw codec/OS errors → ``ArchiveyError`` with archive
       context (``translate`` / ``stamp``).
    2. **Lazy open** — ``open_fn`` may run on first read; ``seekable`` is answered from
       the hint until then.
    3. **One handle per member** — a lazy member handle's opener returns the
       member's ``MemberStreamParts``, which ``_adopt`` takes over. An opener that
       returns another ``ArchiveStreamImpl`` (a codec stream) is collapsed:
       ``_collapse_nested`` flattens it into this handle while composing translators
       and adopting fused verification.
    4. **Fused verify** — optional ``MemberVerifier`` (digests / ``expected_size``) runs
       in ``read`` / ``close``. Distinct from bare ``size=`` (fsspec attribute only —
       does **not** enable length checks).
    5. **Lease** — ``on_close`` releases reader live-stream state, in ``close()``'s
       ``finally``. A stream the caller never closes is closed by ``IOBase.__del__``
       when it is collected, so the lease is released then.
    6. **Small files** — all of the above costs several times the decode of a file of a
       few hundred bytes. :meth:`for_small_member` builds a stream without it. Its
       first read asks the reader to decode and check the whole file in one step, and
       the inner stream is then the bytes (:class:`CheckedBytes`). Where the step gives no
       bytes, the stream takes the state of the member's lazy handle, and goes on as
       one (:meth:`_set_up`). Either happens inside the stream's call claim and before
       any byte is out.
    """

    # Per-stream state that starts the same on every stream, as class defaults: an
    # instance assigns one only when it changes, which keeps the constructor cheap
    # (``stream_members()`` builds a stream per member).
    # The error a failed lazy open raised, kept without its frames (``kept_errors``):
    # a retry raises it again instead of calling ``open_fn`` a second time.
    _open_error: KeptError | None = None
    _caller_stop: KeptError | None = None
    """A caller's stop (``CallerStop``) that ended a read, raised again by every later
    read, as an ``on_source_read`` stop is, a seek between them or not: the layers
    below may have dropped the bytes that read gathered (``caller_stop``)."""
    # The type of a ``BaseException`` (``KeyboardInterrupt``) that stopped the lazy
    # open. Not the stream's error, so it is not raised again; a retry names it.
    _open_interrupted_by: type[BaseException] | None = None
    # Reads, seeks and tells of the member's data go through ``_data(inner)``: a direct
    # call skips the ratio check (``_ratio``). Queries (proofs, resume offsets, size,
    # seekability) use ``_inner`` itself.
    _inner: BinaryIO | None = None
    _rewind_warned = False
    # Set while ``verify()`` seeks: its own rewinds are not the caller's access pattern.
    _rewind_quiet = False
    # Set by ``close()`` before it takes the inner down: a read that fails on another
    # thread because of that close raises the closed-file error
    # (``_fail_unless_closed``).
    _closing = False
    # The content verdict this stream raised, if any, kept without its frames
    # (``kept_errors``). Every later read and seek raises it again (see ``_fail``),
    # caused by its first raise, where the damage was found.
    _verdict: KeptError | None = None
    # An over-read this stream raised (``OverReadError``), kept for the stream's life:
    # the excess has left the inner, so every byte it returns after is shifted, and a
    # seek cannot be trusted to rebuild it (a layer below may count the lost bytes as
    # never read and take a seek to 0 as a no-op). Every later read raises it again;
    # reopening the member gives a fresh stream.
    _over_read: KeptError | None = None
    # The caller's position as this layer counts it: where the last seek put it, plus
    # the bytes that its calls returned since and those that ``verify()`` read. Every
    # path that moves the inner keeps it in step, because ``_settle`` seeks to it. Like
    # ``StreamLevel.uninterrupted``, it assumes the inner starts at 0.
    _delivered: int = 0
    # An interrupt (Ctrl-C) stopped a read, on any line of this layer or of one below.
    # A layer below may have counted bytes that never came out, so the inner can stand
    # past ``_delivered``: the next call moves it back or refuses (``_settle``).
    _unsettled = False
    # Bytes read from the inner that the caller has not received: what a step of
    # ``readline`` brought past its line, or what a ``readline`` or ``read`` had taken
    # when the source failed under it (``_return_before_failure``). The caller gets
    # those from ``_ahead_at`` on first, so the inner stands that much past the caller.
    _ahead: bytes = b""
    _ahead_at: int = 0
    # The caller's position while a raised content verdict stands, until a seek: the
    # bytes the caller received (``_delivered``). The read that raised may have taken
    # bytes from the inner and withheld them, which moved the inner past the caller.
    # The accelerated decoder moves itself back; this rule holds for every stream.
    _tell_after_verdict: int | None = None
    # What the verify() that consumed this forward-only stream raised, raised again by
    # every later verify() (``_verify_raise_again``).
    _verify_failure: KeptError | None = None
    # Whether the caller has seeked since the verdict last raised. A seek restarts the
    # decode, so the prefix reads again; the read that reaches the end raises.
    _verdict_rewound = False
    # How far the reads have verified the member, and its level sync: set first in
    # ``__init__`` (``StreamLevel``).
    _level: StreamLevel
    # Set when a call raises through ``_fail``, cleared by a seek the inner takes: a
    # seek in place after a failure still goes to the inner, which may restart a
    # spent decoder (``_seek``).
    _failed_since_seek = False
    # Set by ``verify()`` once it has read a forward-only stream to its end.
    _consumed_by_verify = False
    # ``close()`` reads these three as well: ``IOBase.__del__`` closes an instance whose
    # ``__init__`` raised before assigning them, or never ran, as when a deprecated
    # ``ArchiveStream(...)`` call has the wrong arguments. ``False`` because ``None``
    # would ask the inner whether it can seek.
    _seekable_hint: bool | None = False
    _verifier: MemberVerifier | None = None
    _on_close: CloseHook | None = None
    # Set by ``stream_members()`` on a pass's streams: raises the reader's closed error
    # once ``close()`` has come, so a read running on another thread (or the
    # extract_all()/verify_all() copy loop) stops within one chunk.
    _checkpoint: Callable[[], None] | None = None
    # Set on a reader's member streams (``open()`` and ``stream_members()``): the
    # reader's state. Each call that may reach the inner layers then takes the
    # stream's call claim (``_call_lock``, with ``acquire(False)``), so no close runs
    # the inner close under it; once the reader is closed it refuses new calls
    # (``_refuse_call``).
    _calls: ReaderState | None = None
    # The claim. Set first in ``__init__``; a half-built stream has ``_calls`` unset
    # and never takes it.
    _call_lock: threading.Lock
    # A close was asked for. Set by every closer before it tries the claim, never
    # cleared: a holder reads it after its release (``_release``).
    _close_pending = False
    # The inner close: ``CLOSE_NOT_STARTED``, ``CLOSE_DEFERRED`` (its shared-handle
    # part is queued on the handle lock) or ``CLOSE_DONE``.
    _close_state = CLOSE_NOT_STARTED
    # Why the stream was closed (``_MOVED_ON`` or ``_CLOSED``), written once, by the
    # closer that runs the inner close.
    _close_reason: str | None = None
    # The run-once obligations ``_finish()`` takes, each under the reader state's
    # lock: the pass's cleanup, the hand-off lease, the stream's own lease (the
    # reader's release of its live-stream entry; True from it: run teardown).
    _then: Callable[[], None] | None = None
    _hand_off_leased = False
    _lease_drop: Callable[[], bool] | None = None
    # Set by ``__del__``: the close is the collector's, not a callback's.
    _finalizing = False
    # Set by ``_hold_inner``: wraps the inner stream when a lazy handle opens it.
    _inner_wrap: Callable[[BinaryIO], BinaryIO] | None = None
    # Set by ``_hold_ratio``: the ratio check every read and seek of the inner goes
    # through (``_data``), attached to the inner when it opens.
    _ratio: MemberRatioCheck | None = None
    # ``PartialDataRecovery.ALL`` (``return_failed_chunks``): the member's verifier
    # returns the bytes of a read whose check fails, and the next read raises.
    _returns_failed_chunks = False
    # The error a ``read()`` under ``return_failed_chunks`` met after it had bytes to
    # return: the next read raises it, and a seek drops it.
    _pending_failure: ArchiveyError | None = None
    # A backend's own check below the verifier, told to return failed chunks too
    # (``MemberStreamParts.return_failed``).
    _failed_hook: Callable[[], None] | None = None
    # A size the inner reported to ``size``, kept for when it can no longer be asked.
    _inner_known_size: int | None = None
    # Allocated lazily on bare streams (``_calls is None``): reader streams already
    # serialize lazy open and close under ``_call_lock``. Unsynchronized on purpose:
    # a bare stream that opens lazily is never shared across threads before its first
    # open, and an eager bare stream allocates the lock in ``__init__`` on the
    # constructing thread before anyone else holds it. ``_close`` relies on this same
    # invariant when ``_open_lock_obj`` is still ``None``.
    _open_lock_obj: threading.Lock | None = None
    # Set on a stream from ``for_small_member`` until its first call that needs data:
    # the reader, the member, and what builds the member's lazy handle.
    _unread: (
        tuple[BaseArchiveReader, ArchiveMember, Callable[[], ArchiveStreamImpl]] | None
    ) = None
    # Whether what such a stream reads counts toward the reader's decode ratio. Set by
    # the pass.
    _counts_ratio = False
    # ``__init__`` sets these. A stream that serves kept bytes never runs it: nothing
    # was opened, nothing under it can fail or report, and the bytes are checked.
    _member_name: str | None = None
    _open_fn: MemberOpener | None = None
    _translate: ExceptionTranslator = staticmethod(_no_translation)
    _stamp: ErrorStamp = staticmethod(_noop_stamp)
    _rewind_warning: RewindWarning | None = None
    _size: int | None = None
    _diagnostics_collector: DiagnosticCollector | None = None
    _diagnostics_scope: DiagnosticScope | None = None
    _repeat_verdict = True

    @classmethod
    def for_small_member(
        cls,
        reader: BaseArchiveReader,
        member: ArchiveMember,
        lazy_handle: Callable[[], ArchiveStreamImpl],
        *,
        data: bytes | None = None,
        seekable: bool = False,
    ) -> ArchiveStreamImpl:
        """A stream of ``reader`` over ``member``, which may be small enough to be read
        in one step. ``lazy_handle`` builds the handle that reads it otherwise.
        ``data``: the member's bytes, all checked, when the step has run."""
        self = cls.__new__(cls)
        self._call_lock = threading.Lock()
        self._calls = reader._state
        self._member_name = member.name
        # As on the lazy handle: not a size that a full read may correct.
        self._size = None if member._size_unread else member.size
        self._unread = (reader, member, lazy_handle)
        if seekable:
            self._seekable_hint = True
        if data is not None:
            self._serve_from(data)
        return self

    def _serve_from(self, data: bytes) -> None:
        """Read on from ``data``, all of the member's bytes, checked by the step."""
        assert self._unread is not None
        reader, member, _ = self._unread
        level = StreamLevel(reader._SMALL_MEMBER_LEVEL is Verification.CHECKSUM)
        level.member = member
        level.refresh = reader._level_refresh_fn
        # The step raised the member to this level itself.
        level.ended_from_start = level.synced_final = True
        self._level = level
        self._inner = CheckedBytes(data, reader._source)
        # Last: after an interrupt above, the next read takes the step again.
        self._unread = None

    def _set_up(self) -> None:
        """Take the state of the member's lazy handle, to open and read it as one."""
        assert self._unread is not None
        reader, member, lazy_handle = self._unread
        handle = lazy_handle()
        if not self._seekable_hint:
            handle._make_forward_only()
        handle._bind_reader(reader._state)
        handle._level.member = member
        handle._level.refresh = reader._level_refresh_fn
        if self._counts_ratio:
            reader._hold_member_to_ratio(handle, member)
        # What this stream already has stands: its claim, its close, its lease.
        state = {**handle.__dict__, **self.__dict__, "_unread": None}
        # The handle's finalizer has nothing to close: the state goes to this stream.
        handle._close_pending = True
        # One call, so an interrupt leaves all of it or none.
        self.__dict__.update(state)

    def _begin(self, n: int | None, *, line: bool = False) -> None:
        """The first ``read(n)``, or ``readline(n)``, of a stream from
        ``for_small_member``: settle what serves it. Holds the call claim."""
        assert self._unread is not None
        reader, member, _ = self._unread
        if running.depth:
            reader._state.refuse_callback_read(running.depth)
        n = check_read_size(n)
        if n == 0:
            return  # It needs no data, so it settles nothing.
        size = member.size
        everything = not line and (n < 0 or (size is not None and n >= size))
        data: bytes | None = None
        # The step cannot return the bytes of a read that failed.
        if not self._returns_failed_chunks and (
            everything
            or (size is not None and size <= reader._small_member_keep(member))
        ):
            data = reader._whole_small_member(
                member,
                hold_to_ratio=self._counts_ratio,
                everything=everything,
                stream=self,
            )
        if data is None:
            self._set_up()
        else:
            self._serve_from(data)

    def fail_step(self, error: Exception, *, in_open: bool) -> NoReturn:
        """Raise ``error``, which the one step met in a read of the source, as the lazy
        handle does in its open (``in_open``) or in a read. The stream keeps what that
        one keeps, so a later read raises again or goes on as that one's does.

        An interrupt does not come here. It leaves the stream as it was, and the next
        read takes the step again: nothing is left half open, as it can be under a
        handle."""
        self._set_up()
        if in_open:
            self._open_fn = None
            self._fail_open(error)
        self._fail_unless_closed(error)

    @property
    def _open_lock(self) -> threading.Lock:
        lock = self._open_lock_obj
        if lock is None:
            lock = threading.Lock()
            self._open_lock_obj = lock
        return lock

    def __init__(
        self,
        open_fn: MemberOpener,
        *,
        translate: ExceptionTranslator,
        stamp: ErrorStamp | None = None,
        lazy: bool = False,
        seekable: bool = True,
        rewind_warning: RewindWarning | None = None,
        size: int | None = None,
        collector: DiagnosticCollector | None = None,
        on_close: CloseHook | None = None,
        expected_hashes: Mapping[HashAlgorithm, bytes] | None = None,
        expected_size: int | None = None,
        digest_transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]]
        | None = None,
        verify_member: ArchiveMember | None = None,
        end_check: Callable[[int], None] | None = None,
        fill_size: bool = False,
        archive_name: str | None = None,
        verifier: MemberVerifier | None = None,
        member_name: str | None = None,
        repeat_verdict: bool = True,
        checks_content: bool = False,
        custom_digests: CustomDigests | None = None,
        bounded: bool = False,
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
    ) -> None:
        self._call_lock = threading.Lock()
        self._level = StreamLevel(bool(checks_content))
        super().__init__()
        # Named in the closed-source error and returned by ``name``; ``None`` for a
        # stream of no member.
        self._member_name = member_name
        settle_seekable = False
        if type(open_fn) is _Opened:
            assert not lazy, "_Opened is the opener of an eager handle"
            settle_seekable = open_fn.settle_seekable
        if type(open_fn) is _Opened and not isinstance(
            open_fn.stream, ArchiveStreamImpl
        ):
            # A stream already open: the handle starts open on it, as an eager open of
            # ``lambda: stream`` would, without the call. An ``ArchiveStreamImpl`` is
            # opened the usual way, which collapses it (``_ensure_open``).
            self._inner = open_fn.stream
            self._open_fn = None
        else:
            self._open_fn = open_fn
        self._translate = translate
        self._stamp = stamp if stamp is not None else _noop_stamp
        # ``None``: whatever ``is_seekable(inner)`` answers, asked on first use. Only on
        # a handle built by ``_Opened(..., settle_seekable=True)``.
        self._seekable_hint = None if settle_seekable else seekable
        self._rewind_warning = rewind_warning
        self._size = size
        self._diagnostics_collector = collector
        self._on_close = on_close
        self._verifier = verifier
        # Whether a content verdict is kept and raised again (``_verdict``). False for
        # a stream that only a reader's own views read. A read seeks the shared handle
        # when it is not already there. Some reads still seek, and one seek is enough
        # to mark the stream rewound, so a short read that ends at the damage would
        # lose its prefix. The member streams over those views keep theirs.
        self._repeat_verdict = repeat_verdict
        # A stream's diagnostics are what its own calls emit, from this constructor on:
        # ``read``, ``seek`` and ``close`` enter this scope, on whichever thread calls.
        # Other threads' emits into the same collector stay out, as do the reader's
        # own emits between calls (a pass walking on to the next header).
        self._diagnostics_scope = (
            collector.new_scope() if collector is not None else None
        )
        # Only an eager open and a digest the verifier cannot check emit here, so a
        # lazy stream with no digest skips entering the scope: ``stream_members()``
        # builds one such stream per member. A stream built open (``_Opened``)
        # opens nothing.
        needs_open = not lazy and self._inner is None
        needs_verifier = verifier is None and needs_member_verifier(
            expected_hashes, expected_size, verify_member, fill_size, custom_digests
        )
        if not needs_open and not needs_verifier:
            return
        can_emit = needs_open or (bool(expected_hashes) and verifier is None)
        with (
            collector.inside(self._diagnostics_scope)
            if can_emit
            and collector is not None
            and self._diagnostics_scope is not None
            else contextlib.nullcontext()
        ):
            self._init_checks(
                expected_hashes,
                expected_size=expected_size,
                collector=collector,
                verify_member=verify_member,
                archive_name=archive_name,
                digest_transforms=digest_transforms,
                end_check=end_check,
                fill_size=fill_size,
                lazy=lazy,
                custom_digests=custom_digests,
                bounded=bounded,
                digest_error=digest_error,
            )

    def _init_checks(
        self,
        expected_hashes: Mapping[HashAlgorithm, bytes] | None,
        *,
        expected_size: int | None,
        collector: DiagnosticCollector | None,
        verify_member: ArchiveMember | None,
        archive_name: str | None,
        digest_transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]] | None,
        end_check: Callable[[int], None] | None,
        fill_size: bool,
        lazy: bool,
        custom_digests: CustomDigests | None = None,
        bounded: bool = False,
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
    ) -> None:
        """The part of the constructor that can emit: inside the stream's scope."""
        # Fused member verification (None when there is nothing to check). Prefer an
        # already-built ``verifier`` (collapse adoption); otherwise build from knobs.
        # ``expected_size`` here is the verify bound only — bare ``size=`` (fsspec
        # attribute) must not enable length checks on TAR/ISO/directory handles.
        if self._verifier is None:
            self._verifier = build_member_verifier(
                expected_hashes,
                expected_size=expected_size,
                collector=collector,
                member=verify_member,
                archive_name=archive_name,
                digest_transforms=digest_transforms,
                end_check=end_check,
                fill_size=fill_size,
                custom_digests=custom_digests,
                bounded=bounded,
                digest_error=digest_error,
            )
        if not lazy and self._inner is None:
            self._ensure_open()

    @property
    @override
    def name(self) -> str:
        if self._member_name is None:
            raise AttributeError("name")
        return self._member_name

    @property
    @override
    def diagnostics(self) -> DiagnosticSummary:
        scope = self._diagnostics_scope
        if scope is None:
            return DiagnosticSummary.empty()
        return scope.summary()

    @property
    @override
    def size(self) -> int | None:
        """The fsspec-style ``size`` convention (see ``source_byte_size``): the creator may
        supply it up front (a member stream knows ``member.size`` from the archive
        metadata), else an opened inner decompressor with a cheap ``try_get_size()``
        (a size it already knows, or a scan that reads only the index/trailer) is
        consulted. A BGZF stream reports ``None`` until a seek or a read finds its size:
        its index scan reads the whole file. That scan reads payload, so the
        rule for a static ratio denominator (``dev-docs/topics/extraction.md`` §6)
        requires ``None`` here; the live compressed-byte counter
        (``compressed_bytes_consumed``) or ``max_extracted_bytes`` then guards
        extraction instead. Lets a nested ``open_archive(reader.open("inner.zip"))``
        learn its source size — e.g. for the extraction bomb tracker — without an
        expensive end-seek. A lazy, still-unopened stream reports ``None`` rather than
        opening itself just to answer.
        """
        if self._size is not None:
            return self._size
        if self._inner is None:
            return None
        if self._inner_closed():
            # A closed inner still answers a size it already knows, with no I/O; one
            # it would have to look up is ``None``. Not the kept answer: the inner
            # may have withdrawn it since (a decode that contradicted an index).
            try:
                return self._inner_size_raw()
            except Exception:  # noqa: BLE001 - a closed source: nothing to report
                return None
        # ``try_get_size`` may read the source (an index scan), so this is a call on
        # the stream like ``read``: counted on a reader, inside this stream's
        # diagnostics scope, and its errors translated. On a closed reader, and in a
        # callback inside a call on the reader, it answers what it learned before and
        # leaves the inner alone.
        calls = self._calls
        if calls is None:
            return self._in_scope(self._inner_size)
        if not self._call_lock.acquire(False):
            if self._closing_now(calls):
                return self._inner_known_size
            self._refuse_busy("size")
        try:
            out = (
                self._in_scope(self._inner_size)
                if calls.lifecycle is _OPEN
                and not (running.depth and calls.in_own_callback(running.depth))
                else self._inner_known_size
            )
        except BaseException as e:
            self._release(e)
            raise
        self._release()
        return out

    def _inner_size(self) -> int | None:
        try:
            size = self._inner_size_raw()
        except Exception as e:  # noqa: BLE001 - re-raised via the translator
            self._fail_unless_closed(e)
        # What ``size`` answers once a close has started on the stream or its reader
        # (``_closing_now``). Every open query replaces it, ``None`` included: an inner's
        # size can change after it gave one (a decode that contradicts an index).
        self._inner_known_size = size
        return size

    def _inner_size_raw(self) -> int | None:
        """The inner's ``try_get_size()`` (or ``size``), as an int or ``None``."""
        return ask_cheap_size(self._inner)

    def drop_reads(self, change: int) -> None:
        """Passed on to the inner stream (:func:`drop_reads`)."""
        drop_reads(self._inner, change)

    def _ensure_open(self, *, defer_sync: bool = False) -> BinaryIO:
        """The inner stream, opened now if the handle is lazy. An open can prove the
        password and settle the member's ``verifiable`` (``_sync_member_level``).
        ``defer_sync``: the caller, ``_read``, tells the member itself when it
        returns or its inner read raises (``StreamLevel.sync_due``)."""
        if self._inner_closed():
            raise ValueError("I/O operation on closed file.")
        if self._inner is not None:
            return self._inner
        # Reader member streams (``_calls is not None``) already hold ``_call_lock``
        # across every call and close, so no concurrent open or close can race here.
        # Bare streams (``_calls is None``) claim and publish under ``_open_lock`` and
        # run ``open_fn`` outside it.
        open_fn: MemberOpener | None
        if self._calls is not None:
            open_fn = self._claim_open_fn()
        else:
            with self._open_lock:
                if self._inner is not None:
                    return self._inner
                open_fn = self._claim_open_fn()
        opened: object = None
        try:
            try:
                opened = open_fn()
                if isinstance(opened, MemberStreamParts):
                    # The opener of a lazy member handle is ``_open_member``: this
                    # handle serves the member itself.
                    opened = self._adopt(opened)
                # An opener may also return another ``ArchiveStreamImpl`` (a codec
                # stream, or a member a backend opened as a handle of its own). Collapse
                # here so the public handle is a single wrapper — but adopt the nested
                # translator/stamp/rewind_warning so codec errors stay typed.
                while isinstance(opened, ArchiveStreamImpl):
                    opened = self._collapse_nested(opened)
                if self._returns_failed_chunks:
                    # The open may have brought the verifier (``_adopt``, a collapse).
                    self.return_failed_chunks()
            except Exception as e:  # noqa: BLE001 - re-raised via the translator
                # _open_fn stays None (claimed above) so a retry raises rather than
                # re-entering a half-open backend. It raises what this open raised.
                self._fail_open(e)
            except BaseException as e:
                if self._calls is not None:
                    self._keep_open_failure(e)
                else:
                    with self._open_lock:
                        self._keep_open_failure(e)
                # An interrupt after ``open_fn`` returned: this open is spent, so
                # what it opened goes now, with nobody else to close it.
                _close_unpublished(opened)
                raise
            if self._calls is not None:
                inner = self._publish_inner(opened)
            else:
                with self._open_lock:
                    # ``_close`` sets ``_closing`` and reads ``_inner`` under this
                    # lock, so either it sees this publish and closes the inner, or
                    # this sees it.
                    inner = self._publish_inner(opened)
        except BaseException:
            # An interrupt on a line around the publish (``_publish_inner`` handles
            # the ones inside it), or between the open and the publish: what this
            # open made and nothing holds goes now. Closing it twice does no harm.
            if self._inner is None:
                _close_unpublished(opened)
            raise
        if inner is None:
            # Closed while ``open_fn`` ran: close what it opened outside the lock,
            # which may take a backend lock or emit a diagnostic (claim, call,
            # publish, as ``topics/concurrency.md`` asks).
            try:
                opened.close()
            except Exception:  # noqa: BLE001, S110 - best-effort; stream already closing
                pass
            raise ValueError("I/O operation on closed file.")
        # An open can prove the password (a reliable check value): tell the member.
        # Outside ``_open_lock``: the level lock is a leaf.
        if defer_sync:
            self._level.sync_due = self._level.member is not None
        else:
            self._sync_member_level()
        return inner

    def _keep_open_failure(self, e: BaseException) -> None:
        if lost_bytes_on_interrupt(e):
            # KeyboardInterrupt, SystemExit and the like propagate as they are (DR-15a).
            self._open_interrupted_by = type(e)
        else:
            # A caller's stop or translated open error: kept, so a retry raises it
            # again. That holds for a stop of an interrupt's type too (a
            # ``KeyboardInterrupt`` that ``on_source_read`` raised).
            self._open_error = KeptError.of(e)

    def _publish_inner(self, opened: BinaryIO) -> BinaryIO | None:
        if self._closing or self._inner_closed():
            return None
        wrap = self._inner_wrap
        inner = opened if wrap is None else wrap(opened)
        ratio = self._ratio
        try:
            # The check first: reads and the close go through it (``_data``), so a
            # published inner it does not hold yet would be one nothing can reach.
            if ratio is not None:
                ratio.attach(inner)
            self._inner = inner
        except BaseException as e:
            # An interrupt (Ctrl-C) before the publish: this open is spent
            # (``_claim_open_fn``), so the decoder goes now, with nobody to close it.
            if self._inner is not inner:
                self._open_interrupted_by = type(e)
                with contextlib.suppress(Exception):
                    inner.close()
            raise
        return inner

    def _claim_open_fn(self) -> MemberOpener:
        if self._closing:
            # ``close`` started: claiming now would run the open only to close
            # what it opened.
            raise ValueError("I/O operation on closed file.")
        open_fn = self._open_fn
        if open_fn is None:
            if self._inner_closed():
                raise ValueError("I/O operation on closed file.")
            failed = self._open_error
            if failed is not None:
                # The open already failed: this is the same open, so it fails
                # the same way, as a member's content verdict does (``_fail``).
                failed.raise_again()
            interrupted = self._open_interrupted_by
            if interrupted is not None:
                raise ArchiveyUsageError(
                    "Cannot open this member stream: an earlier attempt to open "
                    f"it was interrupted ({interrupted.__name__})."
                )
            if self._calls is not None:
                # A reader's member stream holds ``_call_lock`` across every call,
                # so no other caller can be in the open: an interrupt stopped an
                # earlier one on a line before anything recorded it.
                raise ArchiveyUsageError(
                    "Cannot open this member stream: an earlier attempt to open "
                    "it was interrupted."
                )
            # Another caller claimed the open and has not finished it.
            raise ArchiveyUsageError(
                "Cannot open this member stream: another caller is opening it. "
                "Concurrent operations on a single stream object require caller "
                "synchronization."
            )
        self._open_fn = None  # claim: only one caller proceeds to open_fn
        return open_fn

    def _adopt(self, parts: MemberStreamParts) -> BinaryIO:
        """Take over ``parts`` as a nested member handle's collapse would have.

        This handle was built lazily for the same member by the same reader, so it
        already has the reader's translator, the member's stamp and its size and
        seekability; ``parts`` adds a codec's translator, a rewind warning, the codec's
        own check and the verifier. A stamp for another member (a link's target opened
        under the link's handle) runs first, as the nested one did.
        """
        inner = parts.inner
        try:
            # Built here, in the scope of the call that opens this handle, so a digest
            # it cannot check is reported on this handle.
            verifier = parts.build_verifier()
        except BaseException:
            with contextlib.suppress(Exception):
                inner.close()
            raise
        if verifier is not None:
            # A lazy member handle has no checks of its own (``_lazy_member_stream``).
            assert self._verifier is None, "adopting would discard a verifier"
            if self._verifier is None:
                self._verifier = verifier
        if parts.return_failed is not None:
            self._failed_hook = parts.return_failed
        if parts.translate is not None:
            self._translate = compose_translators(parts.translate, self._translate)
        if parts.member_name != self._member_name:
            member_stamp = parts.stamp
            member_name = parts.member_name
            outer_stamp = self._stamp

            def composed_stamp(err: ArchiveyError) -> None:
                member_stamp(err, member_name)
                outer_stamp(err)

            self._stamp = composed_stamp
            if self._member_name is None:
                self._member_name = member_name
        if self._rewind_warning is None:
            self._rewind_warning = parts.rewind_warning
        level = self._level
        level.checks_content = level.checks_content or bool(parts.checks_content)
        return inner

    def _read_to_end_keeping(self) -> bytes:
        """``read()`` under ``return_failed_chunks``: read to the end in steps, and
        when a step raises after earlier steps gave bytes, return those bytes and keep
        the error for the next read. A layer below that reads to its end in one call
        (a verifier's sized drain) would lose them with the
        raise."""
        chunks: list[bytes] = []
        while True:
            try:
                chunk = self._read(_KEEPING_STEP)
            except ArchiveyError as exc:
                # Only a verdict on the data waits; a limit, a raised diagnostic or
                # the caller's own ``on_source_read`` exception stops the read now.
                if not chunks or not deferrable_failure(exc):
                    raise
                # Without its traceback: the frames it names hold the bytes returned.
                self._pending_failure = exc.with_traceback(None)
                if self._tell_after_verdict is not None:
                    # The verdict's position was taken before this call's chunks,
                    # which the caller now receives.
                    self._tell_after_verdict += sum(map(len, chunks))
                return b"".join(chunks)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)

    def return_failed_chunks(self) -> None:
        """Read at ``PartialDataRecovery.ALL``: a read whose checksum or size check
        fails returns its bytes, and the next read raises the check's error. Set by the
        reader for a caller's config at that level, and by extraction under
        ``OnProblem.KEEP_PARTIAL``; a lazy handle passes it to the verifier its open
        brings."""
        self._returns_failed_chunks = True
        verifier = self._verifier
        if verifier is not None:
            verifier.returns_failed_chunk = True
        hook = self._failed_hook
        if hook is not None:
            hook()

    def _fail_open(self, e: Exception) -> NoReturn:
        """``_fail`` for a lazy open, remembering the error for a retry to raise."""
        try:
            self._fail(e)
        except Exception as raised:
            if self._calls is not None:
                self._keep_open_failure(raised)
            else:
                with self._open_lock:
                    self._keep_open_failure(raised)
            raise
        finally:
            del e  # this frame is in the raise's traceback (raise_translated)

    def _collapse_nested(self, nested: ArchiveStreamImpl) -> BinaryIO:
        """Reduce a nested ``ArchiveStreamImpl`` to a bytes stream for this handle.

        If ``nested`` is still lazy, its opener is taken and invoked (this handle is
        opening *now*, so deferral transfers rather than being forced early). If it is
        already open, its inner is stolen. Either way the nested wrapper is neutralized
        and will not close the result.

        Codec streams (``open_codec_stream``) carry a library-specific translator;
        member wrappers often wrap those again. Adopting nested ``translate`` /
        ``stamp`` / ``rewind_warning`` keeps BadGzipFile / zlib.error / etc. typed
        after the collapse.
        """
        if nested._inner_closed():
            raise ValueError("I/O operation on closed file.")
        if nested._unread is not None:
            # This handle has something to do first (``_reporting_stream``), which the
            # one step cannot wait for: the lazy handle it is.
            nested._set_up()
        assert type(nested._inner) is not CheckedBytes, "no opener returns a read one"

        nested_translate = nested._translate
        nested_stamp = nested._stamp
        outer_translate = self._translate
        outer_stamp = self._stamp

        composed_translate = compose_translators(nested_translate, outer_translate)

        def composed_stamp(err: ArchiveyError) -> None:
            nested_stamp(err)
            outer_stamp(err)

        self._translate = composed_translate
        self._stamp = composed_stamp
        if self._member_name is None:
            self._member_name = nested._member_name
        if self._rewind_warning is None and nested._rewind_warning is not None:
            self._rewind_warning = nested._rewind_warning
        if self._failed_hook is None:
            self._failed_hook = nested._failed_hook
        # Adopt fused verification from the nested stream (a lazy outer has none).
        if self._verifier is None and nested._verifier is not None:
            self._verifier = nested._verifier
            nested._verifier = None
        # The codec's own check, and whether the nested stream was read from the start.
        level, nested_level = self._level, nested._level
        level.checks_content = level.checks_content or nested_level.checks_content
        level.uninterrupted = level.uninterrupted and nested_level.uninterrupted
        # Neutralizing ``nested`` below skips its close(), so a verifier left on it
        # would never run. No path fuses a verifier into both wrappers today.
        assert nested._verifier is None, "collapse would discard a nested verifier"

        with nested._open_lock:
            open_fn = nested._open_fn
            inner = nested._inner
            nested._open_fn = None
            nested._inner = None
        # Only the handle returned to the caller gets a lease hook; a nested wrapper
        # is backend-internal and never registered, so there is nothing to drop.
        assert nested._on_close is None, "collapse would discard a nested lease hook"
        assert nested._ratio is None, "collapse would discard a nested ratio check"
        assert not nested._ahead, "collapse would discard bytes readline read ahead"
        nested._on_close = None  # keeps the clear under ``python -O``
        # Mark closed without touching stolen opener/inner.
        super(ArchiveStreamImpl, nested).close()

        if inner is not None:
            return inner
        if open_fn is not None:
            opened = open_fn()
            if isinstance(opened, MemberStreamParts):
                opened = self._adopt(opened)
            while isinstance(opened, ArchiveStreamImpl):
                opened = self._collapse_nested(opened)
            # What the nested handle would have served its inner through.
            wrap = nested._inner_wrap
            return opened if wrap is None else wrap(opened)
        raise ArchiveyUsageError(
            "Cannot collapse nested ArchiveStreamImpl: it has no opener and no inner "
            "stream."
        )

    def _note_deferred(self, error: Exception) -> None:
        """Tell the layers that watch this stream's errors (``stamp``) about a check
        the verifier just failed and deferred (``return_failed_chunks``), as if it
        raised now. The caller may move on without the read that raises it, and a pass
        that has to know a member failed (``unrar``'s output may stop lining up after
        it) must still hear of it. The raise itself stays for the next read."""
        if isinstance(error, ArchiveyError):
            self._stamp(error)
            if raised_from_corruption(error) and self._inner is not None:
                retire_decoder_children(self._inner)

    def _fail_unless_closed(self, e: Exception) -> NoReturn:
        """``_fail``, unless this stream was closed while the call ran.

        On a ``CONCURRENT`` reader, ``reader.close()`` on one thread closes the member
        streams another thread may be reading. The inner then fails in whatever way
        its layer does (a closed pipe, a buffer gone), and translated that could read
        as damage. Raise the closed-file error a read after ``close()`` raises.
        """
        try:
            if self._closing or self._inner_closed():
                raise ValueError("I/O operation on closed file.") from e
            self._fail(e)
        finally:
            del e  # this frame is in the raise's traceback (raise_translated)

    def _fail(self, e: Exception) -> NoReturn:
        """Translate + stamp ``e`` and raise it, remembering a content verdict.

        A content verdict is an error that says the member's data is damaged: a
        ``CorruptionError`` or ``TruncatedError``, or an error raised from one (a
        ZipCrypto member's password-or-damage ``EncryptionError``). Until a seek, every
        later read raises it again. A seek restarts the decode, so the prefix reads
        again, and the read that reaches the end raises the verdict again, whether or
        not the seek forfeited the digest check: a caller who catches it and seeks back
        cannot re-read the damaged member as complete, clean data. A content error that
        a rewound read raises is that same verdict found again (a seek to 0 re-arms the
        verifier), so the stream raises the verdict it raised first again. A stream built
        with ``repeat_verdict=False`` remembers nothing and raises each error as it comes.
        """
        self._failed_since_seek = True
        try:
            try:
                self._raise_translated(e)
            except OverReadError as raised:
                if self._repeat_verdict:
                    self._over_read = KeptError.of(raised)
                raise
            except ArchiveyError as raised:
                if raised_from_corruption(raised) and self._inner is not None:
                    # A digest mismatch found here, above the decoder: a decoder process
                    # that produced the bad bytes must not serve another member.
                    retire_decoder_children(self._inner)
                if not self._repeat_verdict or not raised_from_corruption(raised):
                    raise
                self._tell_after_verdict = self._delivered
                repeat = self._verdict is not None and self._verdict_rewound
                if self._verdict is None:
                    self._verdict = KeptError.of(raised)
                self._verdict_rewound = False
                if not repeat:
                    raise
            # A rewind re-arms the verifier, so a rewound read finds the damage again and
            # raises a new error for it: raise the one this stream already raised.
            assert self._verdict is not None
            self._verdict.raise_again()
        finally:
            del e  # this frame is in the raise's traceback (raise_translated)

    def _reached_end(self, n: int, data: bytes) -> bool:
        """Whether a rewound read reached the end, where the damage was found.

        A short or empty return is the end. So is a full return that lands at the
        declared size: ``read(member.size)`` after ``seek(0)`` returns every byte and
        would otherwise hand the member over whole. The position the verdict was
        raised at is no guide: a read that withheld its bytes may not have moved it.
        """
        if n < 0 or len(data) < n:
            return True
        inner = self._inner
        if self._size is None or inner is None:
            return False
        try:
            return self._data(inner).tell() >= self._size
        except Exception:  # noqa: BLE001 - an unknown position leaves the short rule
            return False

    def _raise_verdict(self) -> None:
        """Raise the content verdict this stream already raised, if there is one: a
        fresh copy, caused by the first raise, where the damage was found
        (``kept_errors``)."""
        if self._verdict is not None:
            self._verdict.raise_again()

    def _raise_translated(self, e: Exception) -> NoReturn:
        """Translate + stamp ``e`` and raise, or re-raise it unchanged."""
        try:
            raise_translated(e, self._translate, self._stamp, self._member_name)
        finally:
            del e  # this frame is in the raise's traceback (raise_translated)

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        before = self._delivered
        try:
            calls = self._calls
            if calls is None:
                out = self._in_scope(self._read, n)
                self._delivered += len(out)
                return out
            # ``_counted``, written out: this is the hot path. Calling it costs 1.5 to
            # 1.7% of a 2,000-member pass (valgrind instructions, 2026-12-11). A copy by
            # hand stays only where it saves about 1% of such a pass or more.
            if not self._call_lock.acquire(False):
                self._refuse_busy("read()")
            try:
                if self._close_pending or calls.lifecycle is not _OPEN:
                    self._refuse_call()
                if self._unread is not None:
                    self._begin(n)
                inner = self._inner
                if type(inner) is CheckedBytes:
                    out = self._read_checked(inner, io.BytesIO.read, n)
                elif self._unread is None:
                    out = self._in_scope(self._read, n)
                else:
                    out = b""  # ``read(0)``: the next read still settles it.
                if calls.lifecycle is not _OPEN:
                    self._stop_if_closed(calls, "read()")
            except BaseException as e:
                self._release(e)
                raise
            self._release()
            self._delivered += len(out)
            return out
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    def _note_interrupt(self, e: BaseException, before: int) -> None:
        """A read that started at ``before`` raises ``e``, so the caller got nothing of
        it. An interrupt can land after the bytes were counted, here or below.

        It runs after the call claim was let go, as the count of a read's bytes does,
        because the interrupt can land there too. So a stream that two threads take
        turns on can lose this note, or have its count put back, when the other
        thread's call comes in these few lines. Accepted: it takes a Ctrl-C there, and
        the claim cannot be held to the ``return``."""
        if lost_bytes_on_interrupt(e):
            self._unsettled = True
            self._delivered = before
            if self._tell_after_verdict is not None:
                # A verdict this call left for the next read, with bytes it was about
                # to return.
                self._tell_after_verdict = before

    def _settle(self) -> None:
        """Put the inner back at the caller's position after an interrupt, or raise
        when it stands elsewhere and cannot seek. A handle that never seeks for the
        caller (``_make_forward_only``) still does here if its inner can."""
        inner = self._inner
        if (
            inner is None
            or self._inner_closed()
            or self._consumed_by_verify
            or self._caller_stop is not None
            or self._over_read is not None
            or self._tell_after_verdict is not None
        ):
            return  # The next read raises, or opens the inner, whatever is done here.
        at = self._delivered
        if not is_seekable(inner):
            try:
                here: int | None = self._inner_tell(inner)
            except Exception:  # noqa: BLE001 - it does not know where it stands
                here = None
            if here != at:
                raise ArchiveyUsageError(
                    "Cannot read on in this member stream: an interrupt stopped a read "
                    "part way, and the bytes that read took cannot be read again. Open "
                    "the archive again."
                )
        else:
            # Whatever ``tell()`` says: a layer that the interrupt stopped before it
            # counted what it took answers with the caller's position while the
            # decoder stands past it.
            self._ahead = b""
            verifier = self._verifier
            data = self._data(inner)
            try:
                with quiet_seeks():
                    if verifier is not None:
                        verifier.seek(data, at, io.SEEK_SET)
                    else:
                        data.seek(at)
            except Exception as e:  # noqa: BLE001 - re-raised via the translator
                self._fail_unless_closed(e)
            # Not ``StreamLevel.note_seek``: the layers below only went forward from
            # here, so this skips no byte that a check needs, and a run from the start
            # goes on.
        self._unsettled = False

    def _read(self, n: int | None) -> bytes:
        """``read`` inside the stream's diagnostic scope, already entered."""
        inner = self._inner
        if type(inner) is CheckedBytes:
            return self._read_checked(inner, io.BytesIO.read, n)
        # ``None`` reads to EOF, as on any ``io`` stream; a float or str is the caller's
        # TypeError, and an int too wide for ``Py_ssize_t`` their OverflowError, both
        # raised before anything is read. Passed inward, ``read(1.5)`` or ``read(2**70)``
        # fails inside a decoder after its compressed chunk has left the source, and the
        # member would then report damage on every later read, even after ``seek(0)``.
        n = check_read_size(n)
        if n == 0:
            # A no-op, as on any ``io`` stream: no lazy open (a password prompt), and
            # a waiting error or kept verdict stays for the next read that asks for
            # bytes. A closed or verify-consumed stream still refuses it.
            if self._inner_closed():
                raise ValueError("I/O operation on closed file.")
            if self._consumed_by_verify:
                raise _consumed_by_verify_error()
            return b""
        if self._unsettled:
            self._settle()
        if self._ahead:
            return self._read_from_ahead(n)
        if self._returns_failed_chunks and not self._inner_closed():
            pending = self._pending_failure
            if pending is not None:
                self._pending_failure = None
                raise pending
            if n < 0:
                return self._read_to_end_keeping()
        # _ensure_open is outside the try: its read-after-close ValueError is the
        # wrapper's own (plain file semantics, not translated), and a lazy open failure
        # is already routed through _fail inside it.
        # Full-count ``read(n)`` (ADR 0014): one ``inner.read(n)``, so
        # ``read(member.size)`` is a real verifying event when a verifier is fused and
        # the call returns all ``member.size`` bytes. On a truncated member it can
        # return short without raising (unless the decoder itself reports the cut): the
        # ``TruncatedError`` then comes from the next read, the one that sees EOF, so a
        # caller must read until ``b""``. The ``n``-or-terminal guarantee is the
        # inner's (fill-or-EOF); a short non-empty
        # return is a terminal signal to forward, not "ask again" — retrying it would
        # pull a decoder's deferred truncation into this call. An inner that shorts
        # mid-stream needs a full-count layer in front (the ``ArchiveSource`` at the
        # boundary is one), not a loop here.
        # A lazy open here leaves telling the member to the end of this read, which
        # syncs anyway when it reaches the end of the data (a small member's only
        # read): one walk of the layers instead of two. Until this read returns or its
        # inner read raises, the member shows its level from before the open: another
        # thread on a concurrent reader, or a callback during the read, sees that. A
        # reader closed under the call raises at the checkpoint below and leaves the
        # sync to this stream's close.
        inner = self._ensure_open(defer_sync=True)  # a closed stream's ValueError first
        checkpoint = self._checkpoint
        if checkpoint is not None:
            checkpoint()
        if self._consumed_by_verify:
            raise _consumed_by_verify_error()
        if self._caller_stop is not None:
            self._caller_stop.raise_again()
        if self._over_read is not None:
            self._over_read.raise_again()
        verdict = self._verdict
        if verdict is not None and not self._verdict_rewound:
            self._raise_verdict()
        verifier = self._verifier
        data_inner = self._data(inner)
        try:
            if verifier is not None:
                # A verdict this read deferred (``return_failed_chunks``), read off
                # the verifier's record of what is owed. The record is not bound
                # here: it may hold bytes a verdict raised below withholds, and the
                # raise's traceback holds this frame.
                waiting = None if verifier._owed is None else verifier._owed.deferred
                data = verifier.read(data_inner, n)
                deferred = None if verifier._owed is None else verifier._owed.deferred
                if waiting is None and deferred is not None:
                    self._note_deferred(deferred)
            else:
                data = data_inner.read(n)
                deferred = None
        except BaseException as e:
            if isinstance(e, CallerStop):
                self._caller_stop = KeptError.of(e)
            # However the opening read ends (an error, a caller's stop, Ctrl-C), the
            # open's proof is the member's when control returns: one place, so no
            # arm can skip it.
            if self._level.sync_due:
                self._sync_after_failed_read()
            # Errors are translated; a caller's stop and Ctrl-C go on as they are.
            if isinstance(e, Exception):
                self._fail_unless_closed(e)
            raise
        level = self._level
        if (
            verdict is None
            and (
                n < 0
                or not data
                # An exact-size read: the verifier's probe past the declared size
                # found the inner's end, where a checking codec ran its checksum.
                or (verifier is not None and verifier.inner_ended)
            )
            and level.uninterrupted
            and deferred is None
        ):
            # A read to the end, or one that found it (itself or through the
            # verifier's probe), from the start with no seek
            # between: every length and end-of-data check below it ran on all of it.
            # Not when a check failed and its error waits for the next read
            # (``return_failed_chunks``). ``StreamLevel.note_end``, inline.
            level.ended_from_start = True
        if level.member is not None:
            if not data or self._reached_end(n, data) or level.sync_due:
                # The read reached the end (EOF, a short return, or a full count landing
                # at the declared size), where the end-of-data checks run, or it
                # opened the stream: tell the member.
                self._sync_member_level()
            elif level.frames_pending:
                self._sync_frame_unchecked()
        if verdict is not None and self._reached_end(n, data):
            # A rewound stream reached its end: the damage is still there, and the
            # seek may have paused the check that found it (a seek back to its
            # frontier resumes it). Withhold the bytes, as the
            # verifier does with the chunk that fails; under ``return_failed_chunks``
            # return them, and the next read raises the verdict.
            self._verdict_rewound = False
            if not (self._returns_failed_chunks and data):
                self._tell_after_verdict = self._delivered
                self._raise_verdict()
        return data

    @override
    def readline(self, size: int | None = -1, /) -> bytes:
        # Not the base class's, which reads one byte a call. Iteration and
        # ``readlines()`` come here too.
        before = self._delivered
        try:
            calls = self._calls
            if calls is None:
                line = self._in_scope(self._readline, size)
                self._delivered += len(line)
                return line
            # ``_counted``, written out, as in ``read()``: the call costs 15% of a
            # walk over the lines of a small file.
            if not self._call_lock.acquire(False):
                self._refuse_busy("readline()")
            try:
                if self._close_pending or calls.lifecycle is not _OPEN:
                    self._refuse_call()
                if self._unread is not None:
                    self._begin(size, line=True)
                inner = self._inner
                if type(inner) is CheckedBytes:
                    line = self._read_checked(inner, io.BytesIO.readline, size)
                elif self._unread is None:
                    line = self._in_scope(self._readline, size)
                else:
                    line = b""  # ``readline(0)``, as in ``read()``.
                if calls.lifecycle is not _OPEN:
                    self._stop_if_closed(calls, "readline()")
            except BaseException as e:
                self._release(e)
                raise
            self._release()
            self._delivered += len(line)
            return line
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    @override
    def readlines(self, hint: int | None = -1, /) -> list[bytes]:
        # The base class's, which calls ``readline()`` for each line: an interrupt
        # drops every line of the call, not only the one it stopped.
        before = self._delivered
        try:
            return super().readlines(-1 if hint is None else hint)
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    def _read_checked(
        self,
        inner: CheckedBytes,
        take: Callable[[io.BytesIO, int], bytes],
        n: int | None,
    ) -> bytes:
        """``take(inner, n)``: what :meth:`_read` or :meth:`_readline` comes to for an
        inner that owes no check and reports nothing, at a fraction of the cost."""
        if running.depth and self._calls is not None:
            self._calls.refuse_callback_read(running.depth)
        n = check_read_size(n)
        if self._consumed_by_verify:
            raise _consumed_by_verify_error()
        if self._unsettled and n:
            self._settle()
        data = take(inner, n)
        if data and inner.source is not None and inner.source.caller_closed:
            # A decoder would have to read it now.
            inner.seek(-len(data), io.SEEK_CUR)
            raise closed_source_error(self._member_name)
        return data

    def _readline(self, size: int | None) -> bytes:
        """The next line, or its first ``size`` bytes, read in steps of
        ``_LINE_STEP``. What a step brings past the line waits in ``_ahead``."""
        size = check_read_size(size)
        if size == 0:
            return self._read(0)
        if self._unsettled:
            self._settle()
        line = self._line_in_ahead(size)
        if line is None:
            # What waited is the start of the line.
            start, self._ahead = self._ahead[self._ahead_at :], b""
            taken = [start] if start else []
            have = len(start)
            while True:
                try:
                    step = self._read(_LINE_STEP)
                except BaseException as e:
                    kept = b"".join(taken)
                    if self._return_before_failure(kept, e, sized=True):
                        line = kept
                        break
                    raise
                end = step.find(b"\n") + 1 or len(step)
                if size > 0:
                    end = min(end, size - have)
                have += end
                if end < len(step):
                    self._ahead, self._ahead_at = step, end
                    step = step[:end]
                taken.append(step)
                if not step or step.endswith(b"\n") or have == size:
                    line = b"".join(taken)
                    break
        return line

    def _line_in_ahead(self, size: int) -> bytes | None:
        """The next line, or its first ``size`` bytes, when ``_ahead`` holds all of
        it."""
        ahead, at = self._ahead, self._ahead_at
        end = ahead.find(b"\n", at) + 1
        if size > 0 and (end or len(ahead)) >= at + size:
            end = at + size
        if not end:
            return None
        self._move_in_ahead(end)
        return ahead[at:end]

    def _move_in_ahead(self, to: int) -> None:
        if to == len(self._ahead):
            self._ahead = b""
        else:
            self._ahead_at = to

    def _read_from_ahead(self, n: int) -> bytes:
        """``_read`` while ``_ahead`` holds bytes: those first, then the inner's."""
        ahead, at = self._ahead, self._ahead_at
        if 0 < n <= len(ahead) - at:
            self._move_in_ahead(at + n)
            return ahead[at : at + n]
        start, self._ahead = ahead[at:], b""
        try:
            rest = self._read(n if n < 0 else n - len(start))
        except BaseException as e:
            if self._return_before_failure(start, e, sized=n >= 0):
                return start
            raise
        if self._tell_after_verdict is not None:
            # A verdict left for the next read (``_read_to_end_keeping``).
            self._tell_after_verdict += len(start)
        return start + rest

    def _return_before_failure(
        self, taken: bytes, e: BaseException, *, sized: bool
    ) -> bool:
        """A read raised ``e`` after its call took ``taken``. Whether the call returns
        those bytes, with ``e`` left for the next read.

        They came from reads that raised nothing, so before a verdict on the data a
        caller who reads in chunks has them already. A ``sized`` call returns them
        too. A read to the end returns all of the data or raises, unless
        ``return_failed_chunks``.

        If not returned, they go when every later read raises too. After another error
        (the source's own), a later read may succeed: then they wait for it."""
        if (
            taken
            and self._returns_failed_chunks
            and isinstance(e, ArchiveyError)
            and deferrable_failure(e)
        ):
            self._pending_failure = e.with_traceback(None)
            if self._tell_after_verdict is not None:
                self._tell_after_verdict += len(taken)
            return True
        # A verdict a seek has rewound does not raise from the next read.
        verdict = self._verdict is not None and not self._verdict_rewound
        if verdict and taken and sized and isinstance(e, Exception):
            if self._tell_after_verdict is not None:
                self._tell_after_verdict += len(taken)
            return True
        if not verdict and self._caller_stop is None and not self._over_read:
            self._ahead, self._ahead_at = taken, 0
        return False

    @override
    def read_ahead(self, need: int, n: int, /) -> bytes:
        before = self._delivered
        try:
            out = self._counted(
                "read_ahead()", self._in_scope, self._read_ahead, need, n
            )
            self._delivered += len(out)
            return out
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    def _read_ahead(self, need: int, n: int) -> bytes:
        inner = self._ensure_open()
        if self._consumed_by_verify:
            raise _consumed_by_verify_error()
        if self._unsettled:
            self._settle()
        # A verdict raises again as ``read`` raises it. A verifier sees each byte in
        # ``read``, and bytes that skipped it would go out unchecked. No codec stream
        # under a reader's buffer has one, so this costs nothing; ``read(n)`` is still
        # right, it only waits for the whole ``n``. It also gives the bytes ``readline``
        # read ahead (``_ahead``), which come first.
        if (
            self._verifier is not None
            or self._verdict is not None
            or self._caller_stop is not None
            or self._over_read is not None
            or self._ahead
        ):
            return self._read(n)
        try:
            # Only a reader's buffer over a codec stream on a source that cannot seek
            # calls this, and that codec stream's inner is a ``DecompressorStream``.
            # No member stream with a ratio check held gets here today; ``_data`` is
            # kept so one would still be checked.
            data = cast("DecompressorStream", self._data(inner)).read_ahead(need, n)
        except CallerStop as stop:
            self._caller_stop = KeptError.of(stop)
            raise
        except Exception as e:  # noqa: BLE001 - re-raised via the translator
            self._fail_unless_closed(e)
        if not data:
            # The end, as ``_read`` notes it: the codec's whole-stream check ran over
            # a decode from the start (a streaming walk over a pipe, TAR or the format
            # adapter's, reads its tail here).
            self._level.note_end()
        return data

    @override
    def _verify_seek(self, pos: int) -> None:
        # Not on a stream whose reader closed: verify()'s unwind would seek and
        # re-decode a closed stream.
        calls = self._calls
        if calls is not None:
            self._stop_if_closed(calls, "verify()")
        self._rewind_quiet = True
        try:
            # verify()'s own return: no rewind report, and no reason to keep.
            with quiet_seeks():
                self._seek(pos, io.SEEK_SET)
        finally:
            self._rewind_quiet = False

    @override
    def _verify_consumed(self) -> bool:
        return self._consumed_by_verify

    @override
    def _verify_raise_again(self) -> None:
        # Whatever the consuming verify() raised, the content verdict or not (a
        # missing password is a failed open, not a verdict on the bytes).
        failed = self._verify_failure
        if failed is not None:
            failed.raise_again()
        self._raise_verdict()

    @override
    def _keep_verify_failure(self, exc: BaseException) -> None:
        self._verify_failure = KeptError.of(exc)

    @override
    def _mark_verify_consumed(self) -> None:
        self._consumed_by_verify = True
        # What a read of this verify() kept when the source failed (or, when it read
        # nothing, what ``readline`` had waiting) must not answer a later read, which
        # this stream refuses.
        self._ahead = b""

    @override
    def readall(self) -> bytes:
        # ``read()``, not the base class's loop: that loop reads again after the end
        # to find EOF, which at ``PartialDataRecovery.ALL`` raises the waiting verdict
        # and drops the bytes ``read()`` returns.
        return self.read(-1)

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # Always route through read() so the one-read / stop-on-short policy above
        # (and fused verify) stay consistent — inner.readinto may be up-to-n.
        before = self._delivered
        try:
            return readinto_via_read(self, b)
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        return self._counted("seek()", self._in_scope, self._seek, offset, whence)

    def _seek_allowed(self) -> bool:
        """The seekability this handle was built with, settled on first use."""
        hint = self._seekable_hint
        if hint is None:
            inner = self._inner
            hint = self._seekable_hint = inner is not None and is_seekable(inner)
        return hint

    def _seek(self, offset: int, whence: int) -> int:
        if not self._seek_allowed():
            raise io.UnsupportedOperation("seek")
        self._pending_failure = None
        # The arguments are checked after seekability, as a buffered reader over a pipe
        # does: ``seek(1.5)`` there is UnsupportedOperation, not TypeError. On a seekable
        # member a non-integer offset or whence (``1.5``, ``None``) is ``io.BytesIO``'s
        # TypeError, raised before anything moves: passed inward, a float makes some
        # backends consume a chunk before failing (wrong bytes after a later seek(0))
        # and others report damage that is not there. A bad position or whence is the
        # caller's ValueError, checked here because inside the try a backend translator
        # that reads ValueError as a corrupt offset (ZIP, ISO) would report an undamaged
        # archive as corrupt. Checked, not resolved: the inner gets the caller's whence,
        # and resolving a SEEK_END here would make a decompressor decode to its end for
        # a size this layer does not need.
        offset, whence = check_seek_args(offset, whence)
        after_verdict = self._tell_after_verdict
        if after_verdict is not None and whence == io.SEEK_CUR:
            # Relative to the caller's position, not to the inner's past withheld bytes.
            offset, whence = max(after_verdict + offset, 0), io.SEEK_SET
        unsettled = self._unsettled
        if unsettled:
            # The same for the bytes that an interrupted read lost. What waits in
            # ``_ahead`` may not lie next to them.
            if whence == io.SEEK_CUR:
                offset, whence = max(self._delivered + offset, 0), io.SEEK_SET
            self._ahead = b""
        if self._ahead:
            # The same for the bytes ``readline`` read ahead. A seek to one of them,
            # or back into the step they came in, needs no decoding. Not after a call
            # raised: that seek must reach the inner, as below.
            here = self._tell()
            if whence == io.SEEK_CUR:
                offset, whence = max(here + offset, 0), io.SEEK_SET
            to = self._ahead_at + offset - here
            if (
                whence == io.SEEK_SET
                and 0 <= to <= len(self._ahead)
                and not self._failed_since_seek
            ):
                self._move_in_ahead(to)
                self._delivered = offset
                return offset
            self._ahead = b""
        inner = self._data(self._ensure_open())  # outside the try, same as read()
        before: int | None = None
        verifier = self._verifier
        verifier_seeked = False
        try:
            before = inner.tell()
            # A seek to where the caller stands changes nothing, so it leaves every flag
            # as it is: the run from the start goes on (``StreamLevel``). The inner is
            # not asked, so it takes no shortcut past a trailer. Passed on still: any
            # seek after an interrupt, when the inner may stand elsewhere than it says
            # (``_settle``); a ``SEEK_END``, whose target only the inner knows; any seek
            # after a call raised (``_failed_since_seek``), since the inner restarts a
            # spent decoder on a seek, in place too, so the next read decodes again; and
            # any seek once a verdict is kept, which marks it rewound. The caller's
            # position is the verifier's while it holds a deferred seek
            # (``MemberVerifier.tell``).
            if (
                whence != io.SEEK_END
                and self._verdict is None
                and not self._failed_since_seek
                and not unsettled
            ):
                here = before if verifier is None else verifier.tell(inner)
                if offset == (here if whence == io.SEEK_SET else 0):
                    self._delivered = here
                    return here
            if verifier is not None:
                # The verifier may defer a forward seek to the next read, which then
                # hashes the skipped bytes (``MemberVerifier.seek``).
                verifier_seeked = True
                result = verifier.seek(inner, offset, whence)
            else:
                result = inner.seek(offset, whence)
        except Exception as e:  # noqa: BLE001 - re-raised via the translator
            self._fail_seek(e, inner, before, after_verdict, verifier_seeked)
        except BaseException:
            # Ctrl-C too: the verifier followed the inner, so the caller's position
            # does (``_fail_seek``'s rule, with no translator: an interrupt is no
            # verdict).
            moved_to = self._note_raised_seek(
                inner, before, after_verdict, verifier_seeked=verifier_seeked
            )
            if moved_to is not None and (
                after_verdict is None or self._inner_moved(inner, before)
            ):
                self._delivered = moved_to
                self._tell_after_verdict = None
            raise
        self._failed_since_seek = False
        caller_at = after_verdict
        if caller_at is None:
            caller_at = self._delivered if unsettled else before
        self._delivered = result
        self._unsettled = False
        self._tell_after_verdict = None
        if self._verdict is not None:
            self._verdict_rewound = True
        # Any other seek but one to 0 ends the run from the start (a size from an
        # index ends the stream without decoding).
        level = self._level
        level.note_seek(result)
        if level.frames_pending:
            # A seek decodes too, and may read a frame header with no check.
            self._sync_frame_unchecked()
        if not self._rewind_quiet:
            # A rewind is reported from where the caller stood: after a verdict that
            # withheld bytes, the inner is past that position (``_tell_after_verdict``),
            # and a seek back to it is no rewind of the caller's. The same goes for the
            # bytes an interrupted read lost.
            self._maybe_warn_rewind(caller_at, result)
        return result

    def _fail_seek(
        self,
        e: Exception,
        inner: BinaryIO,
        before: int | None,
        after_verdict: int | None,
        verifier_seeked: bool,
    ) -> NoReturn:
        """Raise the error a seek met, with the position bookkeeping true to where
        the seek left the inner. ``verifier_seeked``: the error came from the
        verifier's seek, which has already asked the inner where it is."""
        moved_to = self._note_raised_seek(
            inner, before, after_verdict, verifier_seeked=verifier_seeked
        )
        try:
            self._fail_unless_closed(e)
        except BaseException as raised:
            if (
                moved_to is not None
                and not raised_from_corruption(raised)
                and (after_verdict is None or self._inner_moved(inner, before))
            ):
                # A seek that failed on its own (the source's error, not a verdict)
                # left the caller where the inner stopped: count from there. While a
                # verdict stands, only if the inner moved: one that did not leaves
                # the caller behind it, where it was.
                self._delivered = moved_to
                self._tell_after_verdict = None
            raise

    @staticmethod
    def _inner_moved(inner: BinaryIO, before: int | None) -> bool:
        """Whether a seek that raised moved ``inner`` from ``before``."""
        if before is None:
            return False  # the tell() ahead of the seek raised: the seek never ran
        try:
            return inner.tell() != before
        except Exception:  # noqa: BLE001 - an unknown position: assume it moved
            return True

    def _note_raised_seek(
        self,
        inner: BinaryIO,
        before: int | None,
        caller_at: int | None = None,
        *,
        verifier_seeked: bool = False,
    ) -> int | None:
        """Keep the bookkeeping true to where a seek that raised left ``inner``.

        The verifier follows the inner itself (``MemberVerifier.seek``). The seek's
        own error is the one that propagates, so a rewind report that would raise
        here is dropped. ``caller_at`` is the caller's position when a verdict put it
        behind the inner (``_tell_after_verdict``): a rewind is reported from there.
        Returns the caller's position the seek left, or ``None`` when it is unknown.
        """
        after = position_after_raised_seek(
            self._verifier, inner, verifier_seeked=verifier_seeked
        )
        # ``before`` is ``None`` only when the ``tell()`` ahead of the seek raised, so
        # the seek never ran and the flag stands. Otherwise the rule of ``_seek``
        # applies, moved or not: the inner may have taken a shortcut before raising.
        if before is not None:
            self._level.note_seek(after)
        if after is None or self._rewind_quiet:
            return after
        if before is not None:
            try:
                # The inner's positions: ``after`` is the caller's, which is behind
                # the inner by any bytes the verifier holds for a retry.
                self._maybe_warn_rewind(
                    before if caller_at is None else caller_at, inner.tell()
                )
            except Exception:  # noqa: BLE001, S110 - the seek's own error propagates instead
                pass
        return after

    def _digest_intact(self) -> bool | None:
        """Whether the fused verifier's digest can still run (``ask_digest_intact``).

        ``None`` without a fused verifier: a codec-level stream has no member digest.
        """
        verifier = self._verifier
        return verifier.digest_intact if verifier is not None else None

    def _verification_proofs(self, *, frames: bool = True) -> VerificationProofs:
        """What this stream and the layers below it have proved (``verification``).

        ``frames=False`` leaves out a codec's per-frame checks
        (``StreamLevel.frame_verdict``).
        """
        return self._level.proofs_over(
            ask_verification_proofs(self._inner), self._verifier, frames=frames
        )

    @property
    @override
    def verified(self) -> Verification:
        return self._counted_query(self._verified, verifiable=False)

    def _verified(self) -> Verification:
        # No high-water mark is kept: every input to ``_level_now`` moves one way. The
        # stream's end flag and the verifier's and the HMAC stage's match flags are
        # only ever set, ``_inner`` is never cleared, and a password watch's doubt
        # only clears. A member stream answers with its member's level.
        if self._unread is not None:
            self._set_up()
        member = self._level.member
        if member is None:
            return self._level_now()
        self._sync_member_level()
        return member.verified

    @property
    @override
    def verifiable(self) -> Verification:
        return self._counted_query(self._verifiable, verifiable=True)

    def _verifiable(self) -> Verification:
        if self._unread is not None:
            self._set_up()
        member = self._level.member
        if member is None:
            return max(self._ceiling_now(), self._level_now())
        self._sync_member_level()
        return member.verifiable

    def _ceiling_now(self, *, frames: bool = True) -> Verification:
        """The most a read to the end can prove, from the layers' proofs (without a
        codec's per-frame checks with ``frames=False``)."""
        return ceiling_of(self._verification_proofs(frames=frames))

    def _sync_member_level(self) -> None:
        """Raise the member to what this stream has proved (``StreamLevel.sync``)."""
        self._level.sync(self._inner, self._verifier)

    def _sync_after_failed_read(self) -> None:
        """The open's sync, owed by a read that opened the stream and then failed:
        what the open proved (a password) stays on the member. Its own failure
        must not replace the read's."""
        with contextlib.suppress(Exception):
            self._sync_member_level()

    def _sync_frame_unchecked(self) -> None:
        """Tell the member when a read or seek found a frame with no check
        (``StreamLevel.sync_frame_unchecked``)."""
        self._level.sync_frame_unchecked(self._inner, self._verifier)

    def _level_now(self) -> Verification:
        """The level the layers' proofs add up to."""
        if self._inner is None:
            return Verification.NONE
        return level_of(self._verification_proofs())

    @override
    def nearest_resume_offset(self, target: int) -> int | None:
        # Asked of the inner: streams nest over each other.
        return self._counted(
            "nearest_resume_offset()", ask_resume_offset, self._inner, target
        )

    def expect_seek_to(self, offset: int) -> None:
        """Pass on where this stream's reader will seek (``tell_expected_seek``)."""
        if self._inner is not None:
            tell_expected_seek(self._inner, offset)

    def decode_to(self, target: int) -> int:
        """``binaryio.decode_to`` with its own seek back to the end unreported.

        A layer above asks for the end or for a stretch to be decoded. When the data
        ends inside the move, the seek back is this method's, not a rewind of the
        caller's.
        """
        return self._counted("decode_to()", self._in_scope, self._decode_to, target)

    def _decode_to(self, target: int) -> int:
        self._seek(target, io.SEEK_SET)
        if self._read(1):
            self._delivered = target + 1
            return target + 1
        quiet, self._rewind_quiet = self._rewind_quiet, True
        try:
            return self._seek(0, io.SEEK_END)
        finally:
            self._rewind_quiet = quiet

    def _maybe_warn_rewind(self, before: int, after: int) -> None:
        """Report a backward seek that discards an expensive amount of decoded progress.

        The predicate is the seek's actual cost, not the codec's identity. A format that
        *can* carry an index does not always *have* a useful one: a single-block ``.xz``
        has one seek point (the origin) and restarts from byte zero exactly like a codec
        with no index, and an engaged ``rapidgzip`` can hold an index sparse enough for
        the same thing. A rule keyed on the codec would report neither.

        **The cost is what the rewind throws away**, not what the seek call itself
        decodes: ``before - nearest_resume_offset(after)`` — the bytes that must be
        decoded again to get back to where the caller was. Over a layer that keeps
        decoded ranges (``KeptRangesStream``), ``redecode_resume(after, before)`` answers
        instead, since kept bytes are not decoded again. The seek call alone is a poor
        proxy; ``seek(10)`` after reading a gigabyte decodes ten bytes and destroys a
        gigabyte of progress, and it is the gigabyte that makes a seek loop quadratic.

        **Recorded once per stream, escalated every time.** Deduplication keeps the report
        bounded and readable; the policy is control flow for a caller who asked to be
        stopped, and a guard that disarms after firing once is not a guard.
        """
        warning = self._rewind_warning
        if warning is None or after >= before:
            return
        # A stream that cannot answer has no seek-point table to answer *from*, which for
        # a decompressing stream (the only kind that carries a RewindWarning at all — see
        # StoredCodec) means the decoder restarts at the origin. Falling back to 0 keeps
        # the index-less codecs — stdlib LZMA Alone, brotli, lz4 — reporting.
        kept_resume = getattr(self._inner, "redecode_resume", None)
        if kept_resume is not None:
            # A layer that keeps decoded ranges (``KeptRangesStream``): a seek back
            # into bytes it holds decodes nothing.
            resume = kept_resume(after, before)
            if resume is None:
                return
        else:
            resume = ask_resume_offset(self._inner, after) or 0
        distance = max(before - resume, warning.min_redecode_bytes)
        if distance < REWIND_REDECODE_WARN_BYTES:
            return
        context = StreamRewindContext(
            codec=warning.codec_name,
            from_offset=before,
            to_offset=after,
            accelerator=warning.accelerator,
        )
        message = self._rewind_message(warning, distance, resume, after)
        if getattr(self._inner, "room_short", False) is True or seek_room_ran_out(
            self._diagnostics_collector
        ):
            message += (
                " Some decoded bytes were not kept for seeking: the nest's "
                "SpoolLimits.max_seek_bytes allowance ran out."
            )
        collector = resolve_collector(self._diagnostics_collector)
        if self._rewind_warned:
            collector.escalate_only(
                code=DiagnosticCode.STREAM_REWIND_REDECOMPRESSES,
                message=message,
                context=context,
            )
            return
        self._rewind_warned = True
        collector.emit(
            code=DiagnosticCode.STREAM_REWIND_REDECOMPRESSES,
            message=message,
            context=context,
            logger=logger,
        )

    @staticmethod
    def _rewind_message(
        warning: RewindWarning, distance: int, resume: int, target: int
    ) -> str:
        """The rewind report's text.

        It says where decoding resumes (``resume``, at or before ``target``), not what
        the codec can do: a multi-block ``.xz`` has resume points, and a seek can still
        land far past the nearest one. A codec with an accelerator adds a sentence
        about it after that.
        """
        # A decoder seek decodes at the next read, so the cost is the read's: a seek
        # undone before any read costs nothing.
        cost = (
            f"Backward seek in a {warning.codec_name} stream: reading from the target "
            f"back to the previous position re-decompresses {distance} bytes"
        )
        if resume == 0:
            where = (
                "Decoding restarts from the start of the stream: no resume point is "
                "closer to the seek target."
            )
        elif resume == target:
            where = "Decoding restarts at the seek target, which is a resume point."
        else:
            where = (
                f"Decoding restarts from the nearest resume point, {target - resume} "
                f"bytes before the seek target."
            )
        if warning.accelerator is None:
            return f"{cost}. {where}"
        if warning.unused_reason:
            return (
                f"{cost}. {where} The '{warning.accelerator}' accelerator is not "
                f"available: {warning.unused_reason}."
            )
        if warning.suggest_install:
            return (
                f"{cost}. {where} Install the 'seekable' extra ({warning.accelerator}) "
                f"for indexed random access."
            )
        return (
            f"{cost}. {where} The '{warning.accelerator}' accelerator has no closer "
            f"resume point in its index (or was not engaged for this stream)."
        )

    @override
    def tell(self, /) -> int:
        return self._counted("tell()", self._tell)

    def _tell(self) -> int:
        if self._inner_closed():
            raise ValueError("I/O operation on closed file.")
        inner = self._inner
        if inner is None:
            return 0
        if self._unsettled and self._tell_after_verdict is None:
            return self._delivered
        # Asked even while a verdict stands: a given-up stream's tell() raises.
        here = self._inner_tell(inner)
        after_verdict = self._tell_after_verdict
        return here if after_verdict is None else after_verdict

    def _inner_tell(self, inner: BinaryIO) -> int:
        """The caller's position as the layers below count it."""
        data = self._data(inner)
        here = data.tell() if self._verifier is None else self._verifier.tell(data)
        if self._ahead:
            here -= len(self._ahead) - self._ahead_at
        return here

    def _hold_inner(self, wrap: Callable[[BinaryIO], BinaryIO]) -> None:
        """Serve the member through ``wrap(inner)`` (a budget draw, or the ratio guard of
        ``open_stream()``), before any read. A member's ratio check is no layer
        (``_hold_ratio``).

        A lazy handle wraps the inner stream when it opens it; an open one wraps it now.
        A second hold wraps outside the first.
        """
        assert self._ratio is None, "the ratio check reads the inner the caller reads"
        assert self._unread is None, "the one step reads past the layers of an inner"
        if self._inner is not None:
            self._inner = wrap(self._inner)
            return
        first = self._inner_wrap
        if first is None:
            self._inner_wrap = wrap
        else:
            self._inner_wrap = lambda inner: wrap(first(inner))

    def _hold_ratio(self, ratio: MemberRatioCheck) -> None:
        """Send every read and seek of the inner stream through ``ratio``, before any
        read: this stream's own, and its verifier's.

        Held last, as the outermost check: it sees what the caller reads. Unlike a
        wrapper stream from ``_hold_inner``, it is not a layer: what this stream asks
        of the data (proofs, resume offsets, size, seekability) goes to the inner.
        """
        assert self._ratio is None, "a member stream has one ratio check"
        assert self._unread is None, "the one step counts its bytes itself"
        if self._inner is not None:
            ratio.attach(self._inner)
        self._ratio = ratio

    def _data(self, inner: BinaryIO) -> BinaryIO:
        """What reads and seeks of ``inner`` go through: the ratio check, if held."""
        ratio = self._ratio
        return inner if ratio is None else cast("BinaryIO", ratio)

    def _make_forward_only(self) -> None:
        """Refuse ``seek()`` on this handle from now on, whatever it was built with.

        ``stream_members()`` calls this on every handle it yields: a pass owns the
        position, so its handles never seek for the caller, on any format, even when the
        reader declared ``seekable_members=True`` and the inner stream could seek. After
        an interrupt the handle itself may seek the inner back (``_settle``).
        """
        self._seekable_hint = False

    @override
    def seekable(self) -> bool:
        calls = self._calls
        if calls is None:
            return self._seekable()
        if not self._call_lock.acquire(False):
            if self._closing_now(calls):
                # A close has started: answer without the inner, which that close
                # (or the call it waits for) takes down.
                return bool(self._seekable_hint)
            self._refuse_busy("seekable()")
        try:
            out = (
                self._seekable()
                if calls.lifecycle is _OPEN
                else bool(self._seekable_hint)
            )
        except BaseException as e:
            self._release(e)
            raise
        self._release()
        return out

    def _seekable(self) -> bool:
        # readable()/writable()/write() come from ReadOnlyIOStream.
        # Undeclared SEEKABLE forces forward-only even when the inner handle could seek
        # (directory uniformity / declared-capabilities contract).
        if self._seekable_hint is None:
            # Settled now, by asking the inner: no need to ask it twice.
            return self._seek_allowed()
        if not self._seekable_hint:
            return False
        # A closed inner may refuse to say (the ``BytesIO`` of a small file does).
        if self._inner is not None and not self._inner_closed():
            return is_seekable(self._inner)
        return True

    @override
    def verify(self, *, password_only: bool = False) -> Verification:
        # One call, under one claim: its steps use the private operations (the
        # ``_verify_*`` hooks below), which do not take the claim again, and its
        # position restore and proof refresh stay inside it.
        # An interrupt leaves the restore out, so it is the next read's (``_settle``).
        before = self._delivered
        try:
            return self._counted(
                "verify()",
                self._in_scope,
                partial(super().verify, password_only=password_only),
            )
        except BaseException as e:
            self._note_interrupt(e, before)
            raise

    @override
    def _verify_read(self, n: int) -> bytes:
        # What ``read()`` does inside its claim: ``tell()`` counts these bytes too,
        # and a ``reader.close()`` that came during the chunk stops verify() here.
        out = self._read(n)
        self._delivered += len(out)
        calls = self._calls
        if calls is not None:
            self._stop_if_closed(calls, "verify()")
        return out

    @override
    def _verify_tell(self) -> int:
        return self._tell()

    @override
    def _verify_seekable(self) -> bool:
        return self._seekable()

    @override
    def _verify_verified(self) -> Verification:
        return self._verified()

    @override
    def _verify_verifiable(self) -> Verification:
        return self._verifiable()

    def _counted(self, op: str, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """``fn(*args)`` as one call ``op`` on a reader's stream, under the stream's
        call claim: a second call meanwhile raises (``_refuse_busy``), and a close
        meanwhile is left to this call's way out (``_release``). A call that a close
        overtook raises the closed error before it returns (``_stop_if_closed``)."""
        calls = self._calls
        if calls is None:
            return fn(*args, **kwargs)
        if not self._call_lock.acquire(False):
            self._refuse_busy(op)
        try:
            if self._close_pending or calls.lifecycle is not _OPEN:
                self._refuse_call()
            out = fn(*args, **kwargs)
            self._stop_if_closed(calls, op)
        except BaseException as e:
            self._release(e)
            raise
        self._release()
        return out

    def _stop_if_closed(self, calls: ReaderState, op: str) -> None:
        """The checkpoint before a call returns success: a ``reader.close()`` that
        came while it ran makes it raise instead of return its result. The stream is
        closed by then, so the closed-file ``ValueError``; a stream with a
        ``_checkpoint`` (a pass's, ``reader.read()``'s) raises the reader's closed
        error naming its call instead."""
        if calls.lifecycle is _OPEN:
            return
        checkpoint = self._checkpoint
        if checkpoint is not None:
            checkpoint()
        raise closed_stream_error()

    def _counted_query(self, fn: Callable[[], _T], *, verifiable: bool) -> _T:
        """A proof query, under the call claim while the reader is open. Once a close
        has started on the reader, or on this stream from a closer that holds the
        claim, the query answers what the member stored and touches neither the inner
        nor the reader's level refresh."""
        calls = self._calls
        if calls is None:
            return fn()
        if not self._call_lock.acquire(False):
            if self._closing_now(calls):
                return self._stored_level(fn, verifiable=verifiable)
            self._refuse_busy("verifiable" if verifiable else "verified")
        try:
            out = (
                fn()
                if calls.lifecycle is _OPEN
                else self._stored_level(fn, verifiable=verifiable)
            )
        except BaseException as e:
            self._release(e)
            raise
        self._release()
        return out

    def _stored_level(self, fn: Callable[[], _T], *, verifiable: bool) -> _T:
        member = self._level.member if self._unread is None else self._unread[1]
        if member is None:
            return fn()
        return cast("_T", member.verifiable if verifiable else member.verified)

    def _closing_now(self, calls: ReaderState) -> bool:
        """Whether a close has started, on this stream or on its reader."""
        return self._close_pending or calls.lifecycle is not _OPEN

    def _refuse_busy(self, op: str) -> NoReturn:
        """A call that found the claim held. A close holds it for the whole inner
        close, so a call during one gets the closed error. Otherwise the stream is
        in a call already, on another thread or on this one (a callback, or a
        logging handler, that calls the stream whose call runs it)."""
        calls = self._calls
        assert calls is not None
        if self._closing_now(calls) or self._inner_closed():
            self._refuse_call()
        raise ArchiveyUsageError(
            f"Cannot call {op} on this member stream: it is already in a call, on "
            "another thread or in a callback inside its own call. Use a member "
            "stream from one thread at a time."
        )

    def _refuse_call(self) -> NoReturn:
        """A call on a stream whose close has started, or whose reader is closed. A
        stream its pass moved on from raises ``ArchiveyUsageError``; a pass's stream
        raises the reader's closed error naming the pass's call (``_checkpoint``);
        any other the closed-file error."""
        if self._close_reason is _MOVED_ON:
            raise ArchiveyUsageError(
                "This member stream is no longer readable: its stream_members() pass "
                "has moved on to the next member."
            )
        checkpoint = self._checkpoint
        if checkpoint is not None and not self._inner_closed():
            checkpoint()
        raise closed_stream_error()

    @property
    @override
    def closed(self) -> bool:
        """Closed once a close has started on the stream, or on its reader:
        ``reader.close()`` closes every open member stream to the caller at once,
        though the inner close of one in a call waits for that call
        (``_inner_closed``)."""
        if super().closed or self._close_pending:
            return True
        calls = self._calls
        return calls is not None and calls.lifecycle is not _OPEN

    def _inner_closed(self) -> bool:
        """Whether this stream's own close has run (the inner close is done)."""
        return super().closed

    @override
    def close(self) -> None:
        calls = self._calls
        if calls is None:
            if not self._inner_closed():
                self._close_scoped()
            return
        if self._close_pending:
            return
        if self._finalizing:
            # The collector: never refused, on any thread, inside any call.
            if calls.defer_implicit_close(self):
                # Inside a call of this reader on this thread, which may hold a lock
                # the inner close takes: run when the thread's last call is out.
                return
            if calls.lifecycle is not _OPEN and not calls.finalized_after_close(self):
                # Handed to the stream shutdown, which is still to come.
                return
        else:
            # Raises from a callback inside a call of this reader on this thread.
            calls.refuse_callback_close()
        self._close_or_hand_off()

    def _bind_reader(self, state: ReaderState) -> None:
        """Make this stream a member stream of the reader ``state`` belongs to: its
        calls take the call claim, and its diagnostic scope marks a thread inside one
        of them (``ReaderState.in_member_stream_call``)."""
        self._calls = state
        scope = self._diagnostics_scope
        if scope is not None:
            scope.owner = state

    def _close_owned(self) -> None:
        """Close the stream as its owner: the reader's shutdown, a pass's own close of
        a stream it handed out, ``open()``'s close of a stream it never published. No
        callback check (``refuse_callback_close``): the owner is not a callback, and
        ``ReaderState.resume`` refuses a pass that a callback moves on."""
        calls = self._calls
        if calls is None:
            if not self._inner_closed():
                self._close_scoped()
            return
        self._close_or_hand_off()

    def _move_on(self) -> None:
        """A pass's close of its current stream as it moves on, before its walk moves
        (Q2, design §3.2): under the claim, so no read can start between the check
        and the close. A close of the stream already under way (its ``close()`` on
        another thread, or a read that a closer will close after) is waited for. A
        call on another thread refuses the move instead: the walk would read the
        handle under that call. A read of the stream after this raises
        ``ArchiveyUsageError`` (``_MOVED_ON``), unless a ``close()`` came first: the
        first close's reason stands (C5)."""
        lock = self._call_lock
        if not lock.acquire(False):
            if not self._close_pending:
                # A closer sets the flag before it tries the claim: the holder is a
                # call.
                raise ArchiveyUsageError(
                    "Cannot move this stream_members() pass on: another thread is in "
                    "a call of the member stream it handed out. Finish that call "
                    "first, or close the reader to stop it."
                )
            lock.acquire()
        # A close asked for before this one took the claim came first.
        reason = _CLOSED if self._close_pending else _MOVED_ON
        self._close_pending = True
        self._close_held(reason)

    def _close_or_hand_off(
        self, then: Callable[[], None] | None = None, reason: str = _CLOSED
    ) -> None:
        """Close the stream now if no call holds its claim, else hand the close to
        that call's way out (``_release``), holding teardown back with a hand-off
        lease. ``then`` (a pass's cleanup) runs once, after the inner close and with
        no lock of this stream held, by whoever finishes the close (``_finish``)."""
        calls = self._calls
        assert calls is not None
        if then is not None:
            calls.store_then(self, then)
        elif self._close_state is not CLOSE_NOT_STARTED:
            return
        # Before the first try: whoever holds the claim reads it after its release.
        self._close_pending = True
        lock = self._call_lock
        if not lock.acquire(False):
            calls.take_hand_off_lease(self)
            if not lock.acquire(False):
                # The holder's release comes after both stores: it closes.
                return
        self._close_held(reason)

    def _close_held(self, reason: str) -> None:
        """The inner close by a closer that holds the claim, then its release."""
        try:
            self._close_locked(reason)
        except Exception as e:  # noqa: BLE001 - raised with what the release raises
            self._raise_close_failures(e, *self._release(closer=True))
        except BaseException:
            self._release(closer=True)
            raise
        # ``_release(closer=True)``, written out, with the common case first: the
        # close is done and leaves nothing to run (a pass's stream moved past). The
        # call costs 1.1 to 1.6% of a 2,000-member pass (as for ``read()``'s copy).
        self._call_lock.release()
        calls = self._calls
        if (
            self._close_state is CLOSE_DONE
            and self._then is None
            and not self._hand_off_leased
            and self._lease_drop is None
            and (calls is None or not calls._implicit_closes)
        ):
            return
        then_exc, teardown_exc = self._after_release(None, closer=True)
        if then_exc is not None or teardown_exc is not None:
            self._raise_close_failures(None, then_exc, teardown_exc)

    @staticmethod
    def _raise_close_failures(*failed: BaseException | None) -> NoReturn:
        """Raise a closer's failures, in the slots ``(inner close, pass cleanup,
        teardown)``: one alone as it is, several as one group named by the slots
        that failed."""
        failures = [exc for exc in failed if exc is not None]
        inner, cleanup, _teardown = failed
        try:
            if len(failures) == 1:
                raise failures[0]
            if inner is None:
                message = "a pass's cleanup and archive teardown both failed"
            elif cleanup is None:
                message = "member-stream close and archive teardown both failed"
            else:
                message = "closing a member stream and its pass failed"
            # An ``ExceptionGroup`` unless the pass cleanup raised a caller's stop.
            raise BaseExceptionGroup(message, failures)
        finally:
            # This frame is in the raise's traceback: no local may keep the error.
            del failures, failed, inner, cleanup, _teardown

    def _close_locked(self, reason: str) -> None:
        """Run the inner close, once, holding the claim. Ends ``CLOSE_DONE``, also
        when the inner close raises, or ``CLOSE_DEFERRED`` when its shared-handle part
        is queued on the handle lock (``LockedStream``)."""
        if self._close_state is not CLOSE_NOT_STARTED:
            return
        self._close_reason = reason
        # Done before it runs: nobody else reads it while this closer holds the
        # claim, and a layer that queues its part on the handle lock sets it back to
        # ``CLOSE_DEFERRED``. A raising inner close stays done, as ``_close`` marks
        # the stream closed in a ``finally``.
        self._close_state = CLOSE_DONE
        calls = self._calls
        if not self._finalizing and (calls is None or calls.lifecycle is _OPEN):
            # A close that may wait for the shared handle (``LockedStream.close``).
            self._close_scoped()
            return
        # One that may not (the collector, the reader's shutdown): a layer that
        # queues its close on the handle lock names this stream as its owner.
        local = closing_on_this_thread
        outer = getattr(local, "stream", None)
        local.stream = self
        try:
            self._close_scoped()
        finally:
            local.stream = outer

    def _release(
        self, raising: BaseException | None = None, *, closer: bool = False
    ) -> tuple[BaseException | None, BaseException | None]:
        """Release the claim, the only place it is released (``_close_held`` has its
        own copy); then, if a close was asked for, finish it or run it
        (``_after_release``). ``raising``: what the call is raising, if anything. A
        ``closer`` gets back its pass cleanup's and teardown's failures; a call
        raises them, or puts them on ``raising``."""
        self._call_lock.release()
        calls = self._calls
        if self._close_pending or (calls is not None and calls._implicit_closes):
            return self._after_release(raising, closer=closer)
        return _NO_FAILURES

    def _after_release(
        self, raising: BaseException | None, *, closer: bool = False
    ) -> tuple[BaseException | None, BaseException | None]:
        """What a release does after it lets the claim go, when a close was asked for
        or a collector close is queued: read after the release, so a closer that set
        ``_close_pending`` before its try is never missed."""
        out = _NO_FAILURES
        if self._close_pending:
            out = self._release_closing(raising, closer=closer)
        calls = self._calls
        if calls is not None and calls._implicit_closes:
            calls._drain_implicit_closes()
        return out

    def _release_closing(
        self, raising: BaseException | None, *, closer: bool
    ) -> tuple[BaseException | None, BaseException | None]:
        lock = self._call_lock
        while self._close_state is CLOSE_NOT_STARTED:
            # A closer handed its close to this call: run it, if no other call or
            # closer took the claim since the release (that one then runs it).
            if not lock.acquire(False):
                return _NO_FAILURES
            try:
                self._close_locked(_CLOSED)
            except Exception as exc:  # noqa: BLE001 - belongs to no caller of this call
                calls = self._calls
                assert calls is not None
                calls.record_close_failure(exc)
            finally:
                lock.release()
        if self._close_state is CLOSE_DEFERRED:
            # The handle's drain finishes it (``_poke``).
            return _NO_FAILURES
        return self._finish(raising, closer=closer)

    def _finish(
        self, raising: BaseException | None, *, closer: bool
    ) -> tuple[BaseException | None, BaseException | None]:
        """Take and run the close's run-once obligations, holding no lock of this
        stream: the pass's cleanup, then the hand-off lease drop, then the own lease
        drop, each on its own, so a failing cleanup does not keep a lease. A second
        run takes nothing."""
        if (
            self._then is None
            and not self._hand_off_leased
            and self._lease_drop is None
        ):
            # Nothing to take (a pass's stream moved past): no lock. An obligation
            # set after this read belongs to a closer whose own release finishes it.
            return _NO_FAILURES
        calls = self._calls
        assert calls is not None
        then, leased, own = calls.take_obligations(self)
        then_exc: BaseException | None = None
        due = False
        try:
            if then is not None:
                try:
                    then()
                # A caller's stop too: the lease drops below still run.
                except (Exception, CallerStop) as exc:  # noqa: BLE001 - kept below
                    if closer:
                        # The closer that asked for the cleanup raises it: the end
                        # of a pass, an early break, the reader's shutdown.
                        then_exc = exc
                    else:
                        # Run on another call's way out: no caller asked for it.
                        calls.record_close_failure(exc)
        finally:
            if leased:
                due = calls.drop_hand_off_lease()
            if own is not None:
                due = own() or due
        if not due:
            return then_exc, None
        if closer:
            try:
                calls.run_teardown()
            except Exception as exc:  # noqa: BLE001 - the closer combines it
                return then_exc, exc
            return then_exc, None
        calls.run_teardown_after_call(raising)
        return then_exc, None

    def _poke(self) -> None:
        """Finish a close whose shared-handle part a drain just ran: now, if no call
        holds the claim, else on that call's way out, which comes after
        ``CLOSE_DONE`` was set."""
        if self._call_lock.acquire(False):
            self._release()

    @override
    def __del__(self) -> None:
        # A dropped stream may be collected on a thread inside another stream's call:
        # that is not a callback's close, so close() does not refuse it; it queues
        # the close for that thread's last call out (``defer_implicit_close``).
        # After reader.close() ``closed`` is True, so the base finalizer would skip
        # the close: the stream's own check (``_inner_closed``) decides instead, as
        # the cycle collector may have hidden the stream from the reader's shutdown.
        if self._inner_closed() or self._close_pending:
            # Nothing for the base finalizer to do either: it closes an open stream.
            return
        self._finalizing = True
        try:
            self.close()
        finally:
            super().__del__()

    def _in_scope(self, fn: Callable[..., _T], /, *args: object) -> _T:
        """``fn(*args)`` inside the stream's diagnostic scope, when it has one.

        A reader's stream refuses the call first when it comes from a callback inside
        another call on that reader (``ReaderState.refuse_callback_read``)."""
        depth_of_callbacks = running.depth
        if depth_of_callbacks and self._calls is not None:
            self._calls.refuse_callback_read(depth_of_callbacks)
        if self._unread is not None:
            # A call that no one step serves (``_begin``).
            self._set_up()
        scope = self._diagnostics_scope
        if scope is None:
            return fn(*args)
        scope.callback_depth = depth_of_callbacks
        stack = scope._collector.scope_stack()
        # The push is inside the ``try``: an interrupt (Ctrl-C) between the two would
        # leave the scope on the thread's stack for good, and ``close()`` would then
        # take every later call for one made from a callback.
        depth = len(stack)
        try:
            try:
                stack.append(scope)
                return fn(*args)
            finally:
                # Only what this call pushed: an interrupt before the push must not
                # take an outer call's entry for the same scope.
                if len(stack) > depth:
                    leave_scope(stack, scope, depth)
        except BaseException:
            # An interrupt on a line of the ``finally`` above, before
            # ``leave_scope`` could answer it: one more try from here.
            if len(stack) > depth:
                leave_scope(stack, scope, depth)
            raise

    def _close_scoped(self) -> None:
        inner = self._inner
        if self._unread is not None or type(inner) is CheckedBytes:
            # Nothing is open under it, and no read is owed a check.
            self._closing = True
            if inner is not None:
                inner.close()
            io.RawIOBase.close(self)
            return
        # Its own copy of ``_in_scope``: a half-built stream may lack the scope.
        scope = getattr(self, "_diagnostics_scope", None)
        if scope is None:
            self._close()
            return
        stack = scope._collector.scope_stack()
        depth = len(stack)
        try:
            try:
                stack.append(scope)
                self._close()
            finally:
                if len(stack) > depth:
                    leave_scope(stack, scope, depth)
        except BaseException:
            if len(stack) > depth:
                leave_scope(stack, scope, depth)
            raise

    def _close(self) -> None:
        self._ahead = b""
        try:
            level = self._level
        except AttributeError:
            # ``IOBase.__del__`` closes a stream whose ``__init__`` never ran (see
            # ``_seekable_hint``).
            level = None
        if (
            level is not None
            and level.member is not None
            and not (level.synced_final and level.refresh is None)
        ):
            # What the reads proved stays on the member after the stream is gone.
            try:
                self._sync_member_level()
            except Exception:  # noqa: BLE001, S110 - best-effort sync on close
                pass
        # First: a read failing on another thread because this close is taking the
        # inner down raises the closed-file error (``_fail_unless_closed``). Reader
        # streams already hold ``_call_lock`` across both open and close; bare streams
        # synchronize with ``_open_lock`` when one was allocated (see the invariant on
        # ``_open_lock_obj``).
        if self._calls is not None:
            self._closing = True
            inner = self._inner
        else:
            open_lock = getattr(self, "_open_lock_obj", None)
            if open_lock is not None:
                with open_lock:
                    self._closing = True
                    inner = getattr(self, "_inner", None)
            else:
                self._closing = True
                inner = getattr(self, "_inner", None)
        # The finally ensures the wrapper is marked closed even when the inner close
        # raises (which is re-raised translated): a half-open wrapper would hand out
        # further reads on a dead stream, and a retried close() would fail again
        # instead of no-opping (the guard above makes it a no-op instead).
        # Catch ``Exception`` (not ``BaseException``): KeyboardInterrupt/SystemExit must
        # still propagate; dual-failure grouping is for ordinary close/teardown errors.
        close_exc: Exception | None = None
        if self._seekable_hint is None:
            # Settled before the inner goes, so a seek after close() answers as it
            # would had the handle been asked when it was built.
            try:
                self._seek_allowed()
            except Exception:  # noqa: BLE001 - an inner that cannot say cannot seek
                self._seekable_hint = False
        try:
            verifier = self._verifier
            if inner is not None:
                inner = self._data(inner)
                try:
                    if verifier is not None:
                        # Teardown only: finish_on_close just closes the inner — every
                        # content verdict fires from a read (ADR 0014). A teardown error
                        # from inner.close() (e.g. a subprocess exit code) still
                        # propagates via the translator below.
                        verifier.finish_on_close(inner)
                    else:
                        inner.close()
                except Exception as e:  # noqa: BLE001 - re-raised via the translator
                    try:
                        self._fail(e)
                    except Exception as translated:  # noqa: BLE001 - may be ArchiveyError
                        close_exc = translated
            # Never-opened lazy handle: skip verify (solid unread members must not
            # probe / force positioning).
        finally:
            # The io base's close itself: ArchiveStream.close only documents it, and
            # its public boundary is for the caller's call, which came in above.
            io.RawIOBase.close(self)
            # A closed stream raises the closed-file error before it looks at the
            # errors it kept. Their tracebacks refer to this stream, so keeping them
            # would leave the stream for the cycle collector.
            self._open_error = None
            self._caller_stop = None
            self._verdict = None
            self._verify_failure = None
            on_close = self._on_close
            self._on_close = None
            teardown_exc: Exception | None = None
            if on_close is not None:
                try:
                    on_close()
                except Exception as e:  # noqa: BLE001 - combine with close failure below
                    teardown_exc = e
            # The errors are dropped as the raise leaves: its traceback holds this
            # frame, which holds the stream (kept_errors).
            try:
                if close_exc is not None and teardown_exc is not None:
                    raise ExceptionGroup(
                        "member-stream close and archive teardown both failed",
                        [close_exc, teardown_exc],
                    )
                if close_exc is not None:
                    raise close_exc
                if teardown_exc is not None:
                    raise teardown_exc
            finally:
                del close_exc, teardown_exc

    @override
    def __repr__(self) -> str:
        return f"<{type(self).__name__} inner={self._inner!r}>"


def raise_translated(
    e: Exception,
    translate: ExceptionTranslator,
    stamp: ErrorStamp = _noop_stamp,
    member_name: str | None = None,
) -> NoReturn:
    """Translate + stamp ``e`` and raise it, or re-raise it unchanged.

    The error boundary of :class:`ArchiveStream`, also for a caller that opens a codec
    before it builds the stream that will carry its translator
    (:func:`~archivey.internal.streams.codecs.registry.open_codec_raw`), so an open
    failure raises what the stream would have raised.

    No frame the raise passes through may keep the error it raises, or ``e``, which
    the raised error holds as its cause, in a local: the error's traceback holds those
    frames, so the local would make a cycle that only the garbage collector breaks,
    and until it runs the frames keep the stream and its decoder alive. This function
    and the stream's own boundaries delete their copy as the raise leaves them.
    """
    translated = _translation(e, translate, stamp, member_name)
    try:
        if translated is None:
            raise e
        raise translated from cause_of_translated(translated, e)
    finally:
        del e, translated


def _translation(
    e: Exception,
    translate: ExceptionTranslator,
    stamp: ErrorStamp,
    member_name: str | None,
) -> Exception | None:
    """The stamped error ``raise_translated`` raises for ``e``, or None to raise ``e``
    itself (stamped when it is an ``ArchiveyError``)."""
    if from_source_callback(e):
        # The caller's own, such as from ``on_source_read``: raised as itself, and not
        # stamped even when it is an ``ArchiveyError`` (the reader's boundary checks
        # the mark first too, ``base_reader``).
        return None
    typed = archivey_error_in(e)
    if typed is not None:
        stamp(typed)
        return None
    if isinstance(e, OverReadError):
        # A stream broke the read contract: a bug in the code behind it (a plugin's
        # stream, the caller's source), never damage in the data. Raised as itself,
        # before the per-library translator, whose ValueError mapping would call it
        # corruption or truncation.
        return None
    translated_closed = as_closed_source_error(e, member_name)
    if translated_closed is not None:
        # The *inner* stream hit a closed handle underneath it — typically the
        # caller closed the BinaryIO they passed in. Mapped here, before the
        # per-library translator, so a backend's generic ValueError mapping cannot
        # claim it. The wrapper's own read-after-close never reaches _fail (plain
        # ValueError from _ensure_open). BaseArchiveReader._raise_translated maps
        # the same error raised while a member opens, with the same message.
        logger.debug("Translated exception: %r -> %r", e, translated_closed)
        return translated_closed
    if from_source_read(e):
        return None
    translated = translate(e)
    if translated is not None:
        stamp(translated)
        logger.debug("Translated exception: %r -> %r", e, translated)
    return translated


def compose_translators(
    inner: ExceptionTranslator, outer: ExceptionTranslator
) -> ExceptionTranslator:
    """A translator that asks ``inner`` first and ``outer`` when ``inner`` declines.

    The order a collapsed nested stream uses: the codec's own taxonomy before the
    reader's.
    """

    def composed(exc: Exception) -> ArchiveyError | None:
        translated = inner(exc)
        if translated is not None:
            return translated
        return outer(exc)

    return composed


def _close_unpublished(opened: object) -> None:
    """Close what an open made and could not publish; errors are not the caller's."""
    if isinstance(opened, MemberStreamParts):
        # Not adopted yet, or the interrupt stopped ``_adopt`` part way: the parts
        # own their inner stream and have no ``close`` of their own.
        opened = opened.inner
    close = getattr(opened, "close", None)
    if close is not None:
        with contextlib.suppress(Exception):
            close()
